"""engine/health.py：提炼可观测性增强（v0.4 T15）。

职责：
- check_refinement_stalled：水位停滞检测（refined_at 距今超阈值 → stalled=True；
  T-12 起含 last_refined_seq 序号水位空转检测）
- check_seq_progression：序号水位推进检测（最近窗口内是否有 last_refined_seq 推进）
- check_llm_available：LLM 首链 provider 轻量 ping（/models 端点，12s 超时；T-125 加宽）
- check_heartbeat：综合心跳（LLM 可用 + 队列深度 + 最近提炼 + 停摆标记），异常发 anomaly_warn

设计依据：§3 / §11.1
- 异常时通过 signal.engine.publish('anomaly_warn', ...) 上报
- anomaly_warn 发布失败仅日志，不抛异常
- httpx 必须 trust_env=False（防 Clash 代理劫持 localhost 请求）
- T-125：发布前同状态去重（同源 health 窗口内重复告警抑制，防御性收口——
  设计上抑制窗口归消费端但实际无消费端做抑制，anomaly_warn 持续堆积）
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

logger = logging.getLogger("sgme.engine.health")


# ---------- T-119：LLM 探测 TTL 缓存（stale-while-revalidate） ----------
# 背景（B123 NAS 部署实录）：healthcheck 内层 urlopen timeout=3s < 探测实测 5.5s
# （agnes /models），health 每次同步探测必然把 healthcheck 拖到超时误判 unhealthy。
# 治本：探测结果缓存——TTL 内毫秒级返回；过期返回旧值（stale）并后台刷新；
# client 注入（测试形态）绕过缓存；首链 head 变化（配置热更新）强制失效。
_LLM_CACHE_TTL_DEFAULT = 30.0
_llm_cache: dict | None = None  # {"data": dict, "ts": monotonic, "head": tuple}
_llm_cache_lock = threading.Lock()
_llm_refreshing = threading.Event()  # 后台刷新防重入

# 心跳降噪（2026-11-05）：agnes 首链偶发网络抖动（>12s）会让单次 /models 探测超时。
# 单次失败不再翻转 available——连续 health_fail_threshold 次才判不可用并告警。
_LLM_PROBE_STREAK = 0
_LLM_PROBE_LAST_GOOD: dict | None = None
_LLM_PROBE_LOCK = threading.Lock()


def reset_llm_cache() -> None:
    """清空 LLM 探测缓存（测试隔离 / 配置热更新后可显式调用）。

    同时清除后台刷新防重入标记——否则上一个过期周期的刷新线程未结束时
    （如真实网络 5s 超时期间），新周期的刷新会被 Event 拦截，缓存永不更新。
    """
    global _llm_cache, _LLM_PROBE_STREAK, _LLM_PROBE_LAST_GOOD
    with _llm_cache_lock:
        _llm_cache = None
    with _LLM_PROBE_LOCK:
        _LLM_PROBE_STREAK = 0
        _LLM_PROBE_LAST_GOOD = None
    _llm_refreshing.clear()


def _probe_with_streak(cfg: dict) -> dict:
    """生产路径 LLM 探测（连续失败阈值降噪）。

    - 成功：清零连败计数，记录「上次可用」快照
    - 失败但未达阈值：沿用上次可用状态（error 置空，只记 warning 日志）——避免
      一次网络抖动就把 available 翻成 false 并产 anomaly_warn
    - 连续失败达到 health_fail_threshold（默认 2）：如实返回不可用
    测试注入 client 的路径不走本函数（jest 语义：立即返回真实探测结果）。
    """
    global _LLM_PROBE_STREAK, _LLM_PROBE_LAST_GOOD
    data = _probe_llm(cfg, None)
    rules = ((cfg.get("llm") or {}).get("rules") or {}) if isinstance(cfg, dict) else {}
    guard = (rules.get("primary_guard") or {}) if isinstance(rules, dict) else {}
    threshold = max(1, int(guard.get("health_fail_threshold", 2) or 2))
    with _LLM_PROBE_LOCK:
        if data.get("available"):
            _LLM_PROBE_STREAK = 0
            _LLM_PROBE_LAST_GOOD = dict(data)
            return data
        _LLM_PROBE_STREAK += 1
        if _LLM_PROBE_STREAK < threshold and _LLM_PROBE_LAST_GOOD is not None:
            logger.warning(
                "LLM 探测第 %d/%d 次失败（未达阈值，沿用上次可用状态）: %s",
                _LLM_PROBE_STREAK, threshold, data.get("error"),
            )
            return dict(_LLM_PROBE_LAST_GOOD)
        logger.warning(
            "LLM 探测连续 %d 次失败（阈值 %d）→ 判不可用: %s",
            _LLM_PROBE_STREAK, threshold, data.get("error"),
        )
        return data


def _now_dt() -> datetime:
    """当前 UTC aware datetime。"""
    return datetime.now(timezone.utc)


def _parse_iso(ts: str | None) -> datetime | None:
    """解析 ISO 8601 时间戳为 aware datetime；失败返回 None。

    无时区标记的时间戳（如 ``2026-10-31 05:43:09``，SQLite ``CURRENT_TIMESTAMP``
    与部分历史写入路径的产物）按 **UTC** 解释——否则与 ``_now_dt()`` 的 aware
    值比较会抛 ``TypeError: can't compare offset-naive and offset-aware datetimes``，
    整个 /v1/health 随之 500（2026-11-01 全量重建库实测 62 条触发）。
    """
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _now_iso() -> str:
    """UTC ISO 8601 时间戳。"""
    return _now_dt().strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- 水位停滞检测 ----------

def check_seq_progression(
    session_conn: sqlite3.Connection,
    window_hours: int = 24,
) -> dict:
    """检测最近 window_hours 小时内提炼序号水位（last_refined_seq）是否推进。

    水位 = (refined_at, last_refined_seq) 二元组：refined_at 只证明"跑过
    refine 动作"，last_refined_seq 才证明"有提炼产出"。若窗口内反复 refine
    （refined_at 新鲜）却没有任何一行推进 seq（全部 ≤ 0），说明提炼在空转
    （如人为停摆/解析异常空转）——这是 refined_at 时间水位检测不到的停摆形态。

    - 窗口内无 refine 动作 → progressed=False（是否停摆交由时间水位判定）
    - 窗口内至少一行 last_refined_seq > 0 → progressed=True（有推进）
    - 窗口内全部 last_refined_seq ≤ 0 → progressed=False（空转）

    返回字段：progressed / window_refined_count / window_max_seq / window_hours
    """
    # 时间戳统一在 Python 侧按 ISO 解析比较（兼容 Z / +00:00 混合格式，
    # 避免 SQL 字符串比较在格式不一致时误判窗口边界）
    window_start = _now_dt() - timedelta(hours=window_hours)
    rows = session_conn.execute(
        "SELECT refined_at, last_refined_seq FROM raw_files "
        "WHERE refined_at IS NOT NULL"
    ).fetchall()
    window_rows = [
        r for r in rows
        if (dt := _parse_iso(r["refined_at"])) is not None and dt >= window_start
    ]
    window_refined_count = len(window_rows)
    window_max_seq = (
        max((r["last_refined_seq"] or 0) for r in window_rows)
        if window_rows else 0
    )
    progressed = window_refined_count > 0 and window_max_seq > 0
    return {
        "progressed": progressed,
        "window_refined_count": window_refined_count,
        "window_max_seq": window_max_seq,
        "window_hours": window_hours,
    }


def check_refinement_stalled(
    session_conn: sqlite3.Connection,
    threshold_hours: int = 24,
    *,
    paused: bool = False,
) -> dict:
    """检测提炼水位是否停滞。

    - 时间水位：查 raw_files 表 MAX(refined_at)，计算距今小时数，超阈值 → stalled
    - 序号水位（T-12 补齐）：窗口内（最近 threshold_hours 小时）有 refine 动作
      但无任何 last_refined_seq 推进（全部 ≤ 0）→ 提炼空转，同样视为停摆
    - 空库（raw_files 无任何 refined 记录）→ **不算停摆**（T-144：全新库首启
      从未提炼即判停摆会让新手误以为装坏），状态标记 ``state="never_refined"``、
      ``stalled=False``；提炼一次后转常规时间/序号水位判定
    - **有意停机**（``refine.paused=true``，用户授权的变更冻结窗口，如换提示词版本前
      刻意停提炼以免重复烧 token）→ 不算停摆，``state="paused"``、``stalled=False``。
      否则健康检查每轮按水位判停摆，会刷出无意义的 anomaly_warn。
    - 返回字段（契约冻结：既有字段不得删改，仅 T-144 新增 ``state``）：
      stalled / last_refined_at / stalled_hours / threshold_hours / state
    - ``state`` 取值：``"never_refined"``（全空）／ ``"ok"``（水位正常）／
      ``"stalled"``（时间超阈值 / 时间戳解析失败 / 序号水位空转 任一停摆态）
    """
    cur = session_conn.execute(
        "SELECT MAX(refined_at) AS last FROM raw_files WHERE refined_at IS NOT NULL"
    )
    row = cur.fetchone()
    last_refined = row["last"] if row else None

    # 有意停机：水位再久也不算停摆（用户授权的变更冻结窗口）
    if paused:
        return {
            "stalled": False,
            "last_refined_at": last_refined,
            "stalled_hours": None,
            "threshold_hours": threshold_hours,
            "state": "paused",
        }

    if not last_refined:
        # 空库/从未提炼 → 不算停摆（T-144：全新库首启不误报装坏）
        return {
            "stalled": False,
            "last_refined_at": None,
            "stalled_hours": None,
            "threshold_hours": threshold_hours,
            "state": "never_refined",
        }

    last_dt = _parse_iso(last_refined)
    if last_dt is None:
        # 时间戳解析失败 → 视为停摆
        return {
            "stalled": True,
            "last_refined_at": last_refined,
            "stalled_hours": None,
            "threshold_hours": threshold_hours,
            "state": "stalled",
        }

    delta_hours = (_now_dt() - last_dt).total_seconds() / 3600.0
    stalled = delta_hours > threshold_hours

    # 序号水位（T-12）：窗口内有 refine 动作但全部未推进 seq → 空转停摆
    seq_info = check_seq_progression(session_conn, window_hours=threshold_hours)
    if seq_info["window_refined_count"] > 0 and not seq_info["progressed"]:
        stalled = True

    return {
        "stalled": stalled,
        "last_refined_at": last_refined,
        "stalled_hours": round(delta_hours, 2),
        "threshold_hours": threshold_hours,
        "state": "ok" if not stalled else "stalled",
    }


# ---------- LLM 可用性探测 ----------

def check_llm_available(
    cfg: dict, client: httpx.Client | None = None, ttl: float = _LLM_CACHE_TTL_DEFAULT,
) -> dict:
    """LLM 首链 provider 轻量 ping，带 TTL 缓存（T-119，stale-while-revalidate）。

    - 取 cfg["llm"]["chains"]["refinement"][0] 首链 provider/model/base_url
    - **缓存编排**（仅生产形态，client=None）：TTL 内返回缓存（毫秒级，healthcheck
      不再被 5s 探测拖超时）；过期返回旧值并后台 daemon 线程刷新（Event 防重入）；
      首链 head（provider/model/base_url）变化 → 强制失效重新探测
    - client 注入（测试形态）绕过缓存直连探测——既有 mock 测试零污染
    - rule 兜底链/未配置快速分支不缓存（零成本且需即时反映配置变更）
    - 返回字段不变：available / provider / model / error
    """
    global _llm_cache
    try:
        chain = cfg["llm"]["chains"]["refinement"]
        head = chain[0] if chain else {}
    except (KeyError, IndexError, TypeError):
        return {
            "available": False,
            "provider": None,
            "model": None,
            "error": "refinement 链未配置",
        }

    provider = head.get("provider")
    model = head.get("model")
    base_url = head.get("base_url")

    # rule 兜底链视为不可用（快速分支，不缓存）
    if not provider or provider == "rule" or not base_url:
        return {
            "available": False,
            "provider": provider,
            "model": model,
            "error": "无可 ping 的 provider（rule 兜底或 base_url 缺失）",
        }

    # 测试形态（client 注入）绕过缓存
    if client is not None:
        return _probe_llm(cfg, client)

    head_key = (provider, model, base_url)
    now = _time.monotonic()
    with _llm_cache_lock:
        snap = _llm_cache
    if snap is not None and snap["head"] == head_key:
        if now - snap["ts"] < ttl:
            return snap["data"]
        # 过期：返回旧值 + 后台刷新（不阻塞调用方）
        _spawn_llm_refresh(cfg, head_key)
        return snap["data"]

    # 无缓存 / head 变化：同步探测并写缓存（保持原首调行为）
    data = _probe_with_streak(cfg)
    with _llm_cache_lock:
        _llm_cache = {"data": data, "ts": _time.monotonic(), "head": head_key}
    return data


def _spawn_llm_refresh(cfg: dict, head_key: tuple) -> None:
    """后台 daemon 线程刷新 LLM 探测缓存（Event 防并发重入，永不抛异常）。"""
    if _llm_refreshing.is_set():
        return
    _llm_refreshing.set()

    def _bg() -> None:
        global _llm_cache
        try:
            data = _probe_with_streak(cfg)
            with _llm_cache_lock:
                _llm_cache = {"data": data, "ts": _time.monotonic(), "head": head_key}
        except Exception as e:  # 刷新失败保旧值，下轮过期再试
            logger.warning("LLM 探测缓存后台刷新失败（保留旧值）: %s", e)
        finally:
            _llm_refreshing.clear()

    threading.Thread(target=_bg, daemon=True, name="llm-health-refresh").start()


def _probe_llm(cfg: dict, client: httpx.Client | None) -> dict:
    """LLM 首链探测实体（原 check_llm_available 探测体，T-119 抽出复用）。

    - 对 lm-studio / deepseek 调 /models 端点（httpx GET，trust_env=False，timeout=12s；
      T-125 加宽 5s→12s——agnes /models 实测 0.19s 正常，但间歇网络抖动可达 5.5s
      （B123 记录），5s 超时触发误报）
    - 探测带首链鉴权（2026-08-08 修复）：api_key_env 缺失或 key 为空 → 不带头
    - 自建 client 用后即关；注入 client 由调用方管理
    """
    try:
        chain = cfg["llm"]["chains"]["refinement"]
        head = chain[0] if chain else {}
    except (KeyError, IndexError, TypeError):
        return {
            "available": False,
            "provider": None,
            "model": None,
            "error": "refinement 链未配置",
        }

    provider = head.get("provider")
    model = head.get("model")
    base_url = head.get("base_url")

    if not provider or provider == "rule" or not base_url:
        return {
            "available": False,
            "provider": provider,
            "model": model,
            "error": "无可 ping 的 provider（rule 兜底或 base_url 缺失）",
        }

    own_client = client is None
    cli = client
    if own_client:
        from sgme.llm.provider import make_client
        cli = make_client(timeout_s=12.0)  # T-125：5s→12s（间歇抖动实测 5.5s）

    try:
        url = base_url.rstrip("/") + "/models"
        # 探测带首链鉴权（2026-08-08 修复）：deepseek 等云端 /models 需
        # Bearer 认证，此前不带头导致 health 恒报 401（误判 LLM 不可用）。
        # api_key_env 缺失（如 lm-studio 本地端点）或 key 为空 → 不带头，保持兼容。
        headers = None
        api_key_env = head.get("api_key_env")
        if api_key_env:
            api_key = os.environ.get(api_key_env)
            if api_key:
                headers = {"Authorization": f"Bearer {api_key}"}
        resp = cli.get(url, timeout=12.0, headers=headers)  # T-125：与 make_client 同步加宽
        if resp.status_code == 200:
            return {
                "available": True,
                "provider": provider,
                "model": model,
                "error": None,
            }
        return {
            "available": False,
            "provider": provider,
            "model": model,
            "error": f"HTTP {resp.status_code}",
        }
    except httpx.TimeoutException as e:
        return {
            "available": False,
            "provider": provider,
            "model": model,
            "error": f"超时: {e}",
        }
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        return {
            "available": False,
            "provider": provider,
            "model": model,
            "error": f"连接错误: {e}",
        }
    except httpx.HTTPError as e:
        return {
            "available": False,
            "provider": provider,
            "model": model,
            "error": f"HTTP 错误: {e}",
        }
    except Exception as e:
        return {
            "available": False,
            "provider": provider,
            "model": model,
            "error": f"未知错误: {e}",
        }
    finally:
        if own_client and cli is not None:
            try:
                cli.close()
            except Exception:
                pass


# ---------- 综合心跳检查 ----------

def _is_duplicate_warn(
    mem_conn: sqlite3.Connection,
    stalled: bool,
    llm_available: bool,
) -> bool:
    """T-125：同源 health 最近一条 anomaly_warn 是否「同状态且在抑制窗口内」。

    - 设计上发布端不做合并过滤（抑制窗口归消费端，§18），但实际没有消费端做
      抑制，导致 anomaly_warn 每心跳重复堆积（08-30 实测 signal_events 已有
      1321 条）——在发布方做同状态去重是防御性收口：状态未变 + 窗口内
      （SUPPRESS_WINDOW_SECONDS=1800s）→ 抑制；状态变化或超窗口 → 照常发布
      （状态变化必须对消费端可见）
    - 查询走 signal_dao.get_recent_event（T-9 收口纪律：engine 层不写 SQL）
    - 任何异常按「不抑制」处理——宁可多发一次，不可漏报
    """
    try:
        from sgme.data import signal_dao
        from sgme.signal import engine as signal_engine

        row = signal_dao.get_recent_event(mem_conn, "anomaly_warn", "health")
        if row is None or not row.get("ts"):
            return False
        last_dt = _parse_iso(row["ts"])
        if last_dt is None:
            return False
        delta = (_now_dt() - last_dt).total_seconds()
        if delta < 0 or delta > signal_engine.SUPPRESS_WINDOW_SECONDS:
            return False
        try:
            last_payload = json.loads(row["payload"])
        except (ValueError, TypeError):
            return False
        return (
            last_payload.get("stalled") == stalled
            and last_payload.get("llm_available") == llm_available
        )
    except Exception as e:
        logger.warning("重复告警判定查询失败（按不抑制处理）: %s", e)
        return False


def _publish_health_anomaly(
    mem_conn: sqlite3.Connection,
    source: str,
    payload: dict[str, Any],
) -> None:
    """T-448：心跳侧 anomaly_warn 发布助手（refine_error_rate / refine_queue_backlog）。

    发布失败仅日志不抛异常；**发布侧 30min 窗口内同源直接跳过**（T-448 补遗：
    suppress_hint 只是消费端提示，心跳每次 /v1/health 都触发，不做发布侧去重
    会 15s 一条刷屏——2026-11-26 真实环境实测后补）。
    """
    try:
        from sgme.signal import engine as signal_engine
        from sgme.data import signal_dao

        last_ts = signal_dao.get_recent_event_ts(mem_conn, "anomaly_warn", source)
        if last_ts is not None:
            from sgme.signal.engine import SUPPRESS_WINDOW_SECONDS, _parse_iso, _now_iso

            last_dt = _parse_iso(last_ts)
            now_dt = _parse_iso(_now_iso())
            if last_dt and now_dt and 0 <= (now_dt - last_dt).total_seconds() <= SUPPRESS_WINDOW_SECONDS:
                return  # 抑制窗口内：跳过发布（不刷屏）
        signal_engine.publish(
            event_type="anomaly_warn", source=source, payload=payload,
            mem_conn=mem_conn,
        )
    except Exception as e:
        logger.warning("anomaly_warn 发布失败（source=%s，不阻塞）: %s", source, e)


# T-210：care 扫描产出水位阈值（小时）。默认 25h——日更扫描允许 1 小时抖动。
CARE_SCAN_STALE_HOURS_DEFAULT = 25


def check_care_scan(
    mem_conn: sqlite3.Connection,
    cfg: dict,
    now: datetime | None = None,
) -> dict:
    """关怀信号扫描产出水位检查（T-210：Dream 停摆/禁用时的独立可观测性）。

    - 数据源：``care_scan_state.last_scan_at``（Dream / 独立 care_scheduler 每次
      扫描写入）；无水位行时回退 ``signal_events`` 最近一条 care_* 事件 ts
      （老库升级后首日即生效，不依赖一次新扫描）
    - 超阈值（``care.scan_stale_hours``，默认 25h）→ ``stale=True``，由
      check_heartbeat 发 anomaly_warn（source=care_scan_stalled）
    - ``care.enabled=false`` → ``state="disabled"``，不告警
    - 从未扫描过（无水位且无 care 事件）→ ``state="never_scanned"``，不告警
      （对齐 T-144：新库首启不误报装坏）
    - 时间戳解析失败 → 视为停摆（对齐 check_refinement_stalled 口径）

    返回字段：enabled / state（ok|stale|never_scanned|disabled）/ stale /
    last_scan_at / age_hours / threshold_hours / watermark_source
    （care_scan_state | signal_events | None）。
    """
    care_cfg = (cfg or {}).get("care") or {}
    try:
        threshold = int(
            care_cfg.get("scan_stale_hours", CARE_SCAN_STALE_HOURS_DEFAULT)
            or CARE_SCAN_STALE_HOURS_DEFAULT
        )
    except (TypeError, ValueError):
        threshold = CARE_SCAN_STALE_HOURS_DEFAULT
    info: dict[str, Any] = {
        "enabled": bool(care_cfg.get("enabled", True)),
        "state": "ok",
        "stale": False,
        "last_scan_at": None,
        "age_hours": None,
        "threshold_hours": threshold,
        "watermark_source": None,
    }
    if not info["enabled"]:
        info["state"] = "disabled"
        return info

    from sgme.data import signal_dao

    last: str | None = None
    source: str | None = None
    try:
        state = signal_dao.get_care_scan_state(mem_conn)
        if state and state.get("last_scan_at"):
            last, source = str(state["last_scan_at"]), "care_scan_state"
    except Exception as e:  # noqa: BLE001——观测是增强，查询失败回退
        logger.warning("care 扫描水位读取失败（回退信号事件）: %s", e)
    if not last:
        try:
            last = signal_dao.get_last_care_signal_ts(mem_conn)
            if last:
                source = "signal_events"
        except Exception as e:  # noqa: BLE001
            logger.warning("care 最近信号查询失败（本次跳过水位判定）: %s", e)
    if not last:
        info["state"] = "never_scanned"
        return info

    info["last_scan_at"] = last
    info["watermark_source"] = source
    last_dt = _parse_iso(last)
    if last_dt is None:
        # 解析失败视为停摆（与 check_refinement_stalled 一致）
        info["state"] = "stale"
        info["stale"] = True
        return info
    age_hours = ((now or _now_dt()) - last_dt).total_seconds() / 3600.0
    info["age_hours"] = round(age_hours, 2)
    info["stale"] = age_hours > threshold
    info["state"] = "stale" if info["stale"] else "ok"
    return info


def check_research_pass(
    mem_conn: sqlite3.Connection,
    window_hours: int = 24,
) -> dict:
    """research pass 近 N 小时产出计数（T-439 §三.5 观测）。

    设计稿要求 health 增计数：从 ``refine_runs``（stage='l1_research'）的
    ``action_counts.research_pass`` 聚合 candidates/pages/merged/dropped。
    只读、带 try/except——refine_runs 缺失或单行 JSON 损坏不阻塞心跳。
    """
    try:
        hours = max(1, int(window_hours))
    except (TypeError, ValueError):
        hours = 24
    since = (
        datetime.now(timezone.utc) - timedelta(hours=hours)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = {
        "window_hours": hours,
        "runs": 0,
        "candidates": 0,
        "pages": 0,
        "merged": 0,
        "dropped": 0,
        "error": None,
    }
    try:
        rows = mem_conn.execute(
            "SELECT action_counts FROM refine_runs"
            " WHERE stage='l1_research' AND started_at >= ?",
            (since,),
        ).fetchall()
    except sqlite3.Error as e:
        out["error"] = str(e)
        return out
    for row in rows:
        try:
            data = json.loads(row[0] or "{}")
        except (TypeError, ValueError):
            continue
        rp = data.get("research_pass") if isinstance(data, dict) else None
        if not isinstance(rp, dict):
            continue
        try:
            out["runs"] += 1
            for key in ("candidates", "pages", "merged", "dropped"):
                out[key] += int(rp.get(key) or 0)
        except (TypeError, ValueError):
            # 单行脏数据只跳过该行的数值累加，不影响心跳
            continue
    return out


def check_heartbeat(
    mem_conn: sqlite3.Connection,
    session_conn: sqlite3.Connection,
    cfg: dict,
    client: httpx.Client | None = None,
) -> dict:
    """综合心跳：LLM 可用 + 队列深度 + 最近提炼时间 + 停摆标记。

    - 队列深度 = COUNT(*) FROM raw_files WHERE status='new'
    - 最近提炼时间 = MAX(refined_at) FROM raw_files WHERE refined_at IS NOT NULL
    - 调 check_refinement_stalled 和 check_llm_available
    - 任一异常（stalled=True 或 llm.available=False）→ 发布 anomaly_warn 信号
    - T-125：同状态且在抑制窗口内的重复告警跳过发布（仅日志），状态变化照常发布
    - anomaly_warn 发布失败仅日志，不抛异常
    - T-210：care 扫描产出水位超阈值（默认 25h）→ 额外发 source=care_scan_stalled
      的 anomaly_warn（不翻转 heartbeat_ok）
    - T-439：research_pass 附加字段 = 近 24h 二次提取产出计数（只观测，不翻转 heartbeat_ok）
    - 返回字段：llm / refinement / queue_depth / heartbeat_ok / stalled / care_scan / research_pass
    """
    llm_info = check_llm_available(cfg, client=client)
    # 有意停机（refine.paused）不算停摆：变更冻结窗口内不应刷 anomaly_warn
    refine_paused = bool(((cfg or {}).get("refine") or {}).get("paused"))
    refine_info = check_refinement_stalled(session_conn, paused=refine_paused)

    # T-12：序号水位细节（供 anomaly_warn 载荷与调用方观测，非 /v1/health 契约字段）
    seq_info = check_seq_progression(
        session_conn, window_hours=refine_info.get("threshold_hours", 24)
    )
    seq_stalled = (
        seq_info["window_refined_count"] > 0 and not seq_info["progressed"]
    )

    # 队列深度
    cur_q = session_conn.execute(
        "SELECT COUNT(*) AS c FROM raw_files WHERE status='new'"
    )
    q_row = cur_q.fetchone()
    queue_depth = q_row["c"] if q_row else 0

    # 最近提炼时间
    cur_r = session_conn.execute(
        "SELECT MAX(refined_at) AS last FROM raw_files WHERE refined_at IS NOT NULL"
    )
    r_row = cur_r.fetchone()
    last_refined = r_row["last"] if r_row else None

    stalled = bool(refine_info.get("stalled"))
    llm_ok = bool(llm_info.get("available"))
    heartbeat_ok = (not stalled) and llm_ok

    # ---- T-448②：错误率快通道告警 ----
    # 水位停摆阈值默认 24h 太迟钝（2026-11-25 chunk_time 瘫痪事故 24h 内零告警）：
    # 近 1h 窗口的 refine_runs error 率是「链路刚断」的最灵敏信号——最近 1h 内
    # error ≥5（半数失败）或 drop_batch ≥1（全链降级）即告警，不等 24h 水位超时。
    refine_error_rate: dict[str, Any] | None = None
    try:
        from sgme.data import refine_dao as _refine_dao

        runs_1h = _refine_dao.runs_summary(mem_conn, window_hours=1)
        err_w = int(runs_1h.get("error_window") or 0)
        drop_w = int(runs_1h.get("drop_batch_window") or 0)
        error_rate_hot = err_w >= 5 or drop_w >= 1
        refine_error_rate = {
            "error_window_1h": err_w,
            "drop_batch_window_1h": drop_w,
            "error_rate_hot": error_rate_hot,
        }
    except Exception as e:  # noqa: BLE001——观测是增强，查询失败不阻塞心跳
        logger.warning("错误率快通道查询失败（跳过）: %s", e)

    # ---- T-448④：队列积压告警 ----
    # queue_depth 高于阈值（refine.queue_alert_threshold 默认 20）时告警。
    # 昨晚事故 queue_depth 涨到 17 无任何信号，靠人工巡检发现。
    try:
        queue_threshold = int(
            ((cfg or {}).get("refine") or {}).get("queue_alert_threshold") or 20
        )
    except (TypeError, ValueError):
        queue_threshold = 20
    queue_backlog = queue_depth >= queue_threshold

    # B2/B4 任一命中 → 独立发布 anomaly_warn（发布侧 30min suppress_hint 自带去重；
    # 与下面的 stalled/llm 告警分 source，互不抑制）
    if refine_error_rate and refine_error_rate.get("error_rate_hot"):
        _publish_health_anomaly(
            mem_conn, "refine_error_rate",
            {
                **refine_error_rate,
                "queue_depth": queue_depth,
                "last_refined_at": last_refined,
                "note": "近 1h 提炼错误率超阈值（链路可能刚断，比水位停摆灵敏）",
            },
        )
    if queue_backlog:
        _publish_health_anomaly(
            mem_conn, "refine_queue_backlog",
            {
                "queue_depth": queue_depth,
                "threshold": queue_threshold,
                "last_refined_at": last_refined,
                "note": "提炼队列积压超阈值（可能消费端停摆或写入洪峰）",
            },
        )

    # ---- 审查🟡-B（2026-12-09，采纳 B2）：routing_inbox 积压告警 ----
    # T-511② 接通后，判不了的条目入 routing_inbox 等人判；该队列无 TTL，
    # 不告警就会悄悄堆积（T-448④ 队列积压事故同族）。独立 source，
    # **不翻转 heartbeat_ok**（积压≠服务不健康，避免 Docker healthcheck 误判）。
    try:
        inbox_threshold = int(
            ((cfg or {}).get("refine") or {}).get("inbox_pending_alert_threshold") or 20
        )
    except (TypeError, ValueError):
        inbox_threshold = 20
    inbox_pending_n = 0
    try:
        inbox_pending_n = int(
            mem_conn.execute(
                "SELECT COUNT(*) AS n FROM routing_inbox WHERE status = 'pending'"
            ).fetchone()["n"]
        )
    except Exception:  # noqa: BLE001——老库无表/查询失败按 0，不误报
        inbox_pending_n = 0
    if inbox_pending_n >= inbox_threshold:
        _publish_health_anomaly(
            mem_conn, "routing_inbox_backlog",
            {
                "inbox_pending": inbox_pending_n,
                "threshold": inbox_threshold,
                "note": "人工分类队列积压超阈值（判不了的条目在等人处理）",
            },
        )

    # ---- T-210：care 扫描产出水位 ----
    # Dream 停摆/禁用时 care_* 整体哑火且此前无独立告警；独立 care_scheduler
    # 正常运行才会持续推进水位。告警走独立 source（30min 抑制窗口自带），
    # 不并入 heartbeat_ok——避免 care 停摆把 Docker healthcheck 判成不健康。
    care_scan = check_care_scan(mem_conn, cfg)
    if care_scan.get("stale"):
        _publish_health_anomaly(
            mem_conn, "care_scan_stalled",
            {
                **care_scan,
                "note": "关怀信号扫描水位超阈值（Dream 停摆/禁用或 care 调度器未运行）",
            },
        )

    # ---- T-439：research pass 产出计数（只观测，不翻转 heartbeat_ok） ----
    research_pass = check_research_pass(mem_conn)

    # 异常时发布 anomaly_warn（不抛异常）
    if not heartbeat_ok:
        payload: dict[str, Any] = {
            "stalled": stalled,
            "stalled_hours": refine_info.get("stalled_hours"),
            "llm_available": llm_ok,
            "llm_error": llm_info.get("error"),
            "queue_depth": queue_depth,
            "last_refined_at": last_refined,
            "threshold_hours": refine_info.get("threshold_hours"),
            # T-12 新增：序号水位细节（窗口内空转 = 人为/异常停摆的可观测信号）
            "seq_stalled": seq_stalled,
            "refine_paused": refine_paused,
            "window_refined_count": seq_info["window_refined_count"],
            "window_max_seq": seq_info["window_max_seq"],
            "window_hours": seq_info["window_hours"],
        }
        # T-125：发布前同状态去重（防御性收口）——同状态 + 窗口内 → 抑制仅日志；
        # 状态变化/超窗口 → 照常发布；发布失败仍仅日志不抛异常
        if _is_duplicate_warn(mem_conn, stalled, llm_ok):
            logger.info(
                "已抑制重复告警: 同状态(stalled=%s, llm_available=%s) 在抑制窗口内，不重复发布",
                stalled, llm_ok,
            )
        else:
            try:
                from sgme.signal import engine as signal_engine
                signal_engine.publish(
                    event_type="anomaly_warn",
                    source="health",
                    payload=payload,
                    mem_conn=mem_conn,
                )
            except Exception as e:
                logger.warning("anomaly_warn 发布失败（不阻塞）: %s", e)

    return {
        "llm": llm_info,
        "refinement": refine_info,
        "queue_depth": queue_depth,
        "heartbeat_ok": heartbeat_ok,
        "stalled": stalled,
        # T-12 新增（附加字段，历史契约字段不动）：序号水位空转标记 + 明细
        "seq_stalled": seq_stalled,
        "seq_progression": seq_info,
        # T-448 新增（附加字段）：错误率快通道 + 队列积压观测（契约外增强）
        "refine_error_rate": refine_error_rate,
        "queue_backlog": queue_backlog,
        "queue_alert_threshold": queue_threshold,
        # T-210 新增（附加字段）：care 扫描产出水位（ok/stale/never_scanned/disabled）
        "care_scan": care_scan,
        # T-439 新增（附加字段）：research pass 近 24h 产出计数
        "research_pass": research_pass,
    }
