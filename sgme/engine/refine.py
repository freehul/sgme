"""engine/refine.py：提炼调度入口。

- refine_file(file_id): Session 级增量提炼
  - 读 raw 文件 → 增量段提取 → L1 提取 → 归一化 → 返回记忆列表
  - 失败路径递增 raw_files.fail_count / last_error（E3 失败熔断；达
    refine.max_file_attempts → status='error'）；体积闸超限（E4）直接标 error
  - 成功路径由 commit_refine 推进 last_refined_seq/refined_at/status 并清零失败计数
- refine_batch(): 扫 status=new 的文件批量提炼
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Iterator

from sgme import config
from sgme.engine import card_contract as card_contract_mod
from sgme.engine import l2_extraction, local_tier, normalize
from sgme.llm import provider as llm_provider
from sgme.prompts import BucketCtx
from sgme.raw import store
from sgme.data import memory_dao, session_dao

logger = logging.getLogger("sgme.engine.refine")

#: drop_batch 告警节流窗口（秒）：同进程每窗口最多发 1 条，防 429 风暴刷屏
DROP_BATCH_ALERT_INTERVAL_S = 3600.0
_drop_batch_alert_last_at: float = 0.0

#: 本地档单块「空结果」默认最多问几次（缺口三，2026-11-30）。
#: = l2_extraction 现行 max_attempts（3）→ 不配置时行为与改造前完全一致。
DEFAULT_LOCAL_L1_MAX_RETRIES = 3

#: V3 形态守门（§10.5，2026-12-01）：occurred_at 归一后必须为 UTC ...Z 形态；
#: 脏串（"昨天下午"等）过 _to_utc_z 原样返回，此正则拦住 → 按时间不明处理。
_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _local_empty_retry_attempts(lm: dict | None) -> int:
    """读 ``refine.local_model.l1_max_retries``：本地档空结果最多问几次。

    真链路实测（验收 §四.2）：4B 对部分块连返 ``[]``，现网每轮都加提示重问，
    单块耗时 ×3。有效范围 1..3（与 l2_extraction 的解析重试循环上限一致）；
    缺省 / 非法 / 越界 → 3（零行为变化）。
    """
    val = (lm or {}).get("l1_max_retries")
    if isinstance(val, int) and not isinstance(val, bool) and 1 <= val <= 3:
        return val
    return DEFAULT_LOCAL_L1_MAX_RETRIES


#: 本地档空块回退云端默认最多试几次（2026-11-30）。
#: 生产实锤：回退只给一次机会，agnes 一次空响应就整块判死；而云端链自身有
#: 3 次重试预算。有效范围 1..3，缺省 / 非法 / 越界 → 3（零行为变化）。
DEFAULT_FALLBACK_MAX_ATTEMPTS = 3


def _local_fallback_max_attempts(lm: dict | None) -> int:
    """读 ``refine.local_model.fallback_max_attempts``：空块回退云端最多试几次。

    有效范围 1..3（与云端链重试预算同量级）；缺省 / 非法 / 越界 → 3。
    仅 ``fallback_on_empty=true`` 时生效；开关关闭时不产生任何云端调用。
    """
    val = (lm or {}).get("fallback_max_attempts")
    if isinstance(val, int) and not isinstance(val, bool) and 1 <= val <= 3:
        return val
    return DEFAULT_FALLBACK_MAX_ATTEMPTS


def _latest_l1_run_id(mem_conn: sqlite3.Connection, file_id: str) -> str | None:
    """取本文件最近一条 ``l1_extraction`` run 的 run_id（拿不到返回 None，绝不抛）。

    2026-11-30 收尾：``local_tier_events.run_id`` 预留列此前没有任何写路径填值，
    事件与 ``refine_runs`` 无法互查（按 run 回算「这条事件是哪次调用产生的」做不到）。
    逐块记账在 ``l2_extraction`` 内部（每块一条 run），本层只读一次：按
    ``(file_id, started_at)`` 索引取最新一条——多块文件落到「最后一块」的 run，
    单块文件就是它本身。

    为什么直接读 SQL：``refine_dao`` 没有按 bucket 取 run 的读口，而本批改动边界
    （收尾口子）不含 data 层；只读、带索引、单行 LIMIT 1，风险面最小。
    任何异常（表缺失 / 老库 / 并发）只 DEBUG——审计面不阻塞提炼主链。
    """
    try:
        row = mem_conn.execute(
            "SELECT run_id FROM refine_runs"
            " WHERE stage='l1_extraction' AND file_id=?"
            " ORDER BY started_at DESC, rowid DESC LIMIT 1",
            (file_id,),
        ).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        logger.debug("L1 run_id 反查失败（不阻塞）: file=%s", file_id, exc_info=True)
        return None


def _record_local_l1_event(
    mem_conn: sqlite3.Connection,
    file_id: str,
    local_lm: dict,
    result: "RefineResult",
    memories_count: int,
) -> None:
    """2026-11-30：本地档 L1 抽提事件落库（stage=l1 / kind=local_decision）。

    背景：L3 侧已有逐条护栏账，L1 侧此前**完全没有落库观测**——「本地模型这次抽了
    几条 / 多少块失败 / 输出是否被截」只能翻日志，重启即散。按文件记一行，
    空结果（0 条）同样记：本地小模型连返 ``[]`` 正是要盯的形态。

    审计面纪律：任何异常只 DEBUG（不阻塞提炼主链，也不污染告警）。
    """
    try:
        from sgme.data import local_tier_event_dao

        local_tier_event_dao.record(
            mem_conn,
            stage="l1",
            kind="local_decision",
            file_id=file_id,
            run_id=_latest_l1_run_id(mem_conn, file_id),
            reason="local_l1_extraction",
            detail={
                "provider": local_lm.get("provider"),
                "model": local_lm.get("model"),
                "memories_count": memories_count,
                "chunk_total": result.chunk_total,
                "failed_chunks": result.failed_chunks,
                "truncated_chunks": result.truncated_chunks,
                "prompt_versions": dict(result.prompt_versions or {}),
            },
        )
    except Exception:  # noqa: BLE001 —— 审计面不阻塞主链
        logger.debug(
            "本地档 L1 事件落库异常（不阻塞）: file=%s", file_id, exc_info=True,
        )


def _record_sediment_refs(
    mem_conn: sqlite3.Connection,
    file_id: str,
    sunk_refs: list[Any],
) -> int:
    """L1 沉淀指针落库（T-473 / V2.2 §6.0.5）：被动记录，失败不阻塞提炼。

    ``source_ref`` 用本文件的 raw ``file_id``——它就是「这段内容从哪来」的锚；
    提炼时该文件一定存在于 raw_files，故 orphan=0。调用端提交路径若带外部
    source_ref，可另调 ``l1_sediment_dao.record(orphan=...)`` 标记 orphan。
    """
    if not sunk_refs:
        return 0
    try:
        from sgme.data import l1_sediment_dao

        return l1_sediment_dao.record_sunk_refs(
            mem_conn, source_ref=file_id, refs=sunk_refs
        )
    except Exception:  # noqa: BLE001 - 台账是审计面，绝不阻塞提炼主链
        logger.warning("沉淀指针落库异常（忽略）: file=%s", file_id, exc_info=True)
        return 0


def _publish_drop_batch_alert(mem_conn: sqlite3.Connection, file_id: str, error: str) -> None:
    """drop_batch（LLM 全链失败、整块内容被丢弃）发布 anomaly_warn（R1）。

    背景：drop_batch 只写 refine_runs 的 error 行 + ``raw_files.last_error``，
    而 ``failed`` 计数只看 status='error' 的文件，导致「整批内容被丢」在健康面上
    表现为「没有失败」（A4）。节流窗口内只发 1 条，日志每次照常输出。
    告警是旁路：任何异常只记 warning，不影响提炼结果返回。
    """
    global _drop_batch_alert_last_at
    now = time.time()
    if now - _drop_batch_alert_last_at < DROP_BATCH_ALERT_INTERVAL_S:
        logger.warning(
            "drop_batch 告警节流中（窗口 %ss）：file_id=%s", DROP_BATCH_ALERT_INTERVAL_S, file_id,
        )
        return
    _drop_batch_alert_last_at = now
    try:
        from sgme.signal import engine as signal_engine
        signal_engine.publish(
            "anomaly_warn",
            "refine_drop_batch",
            {
                "message": "提炼 LLM 全链降级失败（drop_batch），整块内容被丢弃",
                "file_id": file_id,
                "error": str(error)[:300],
            },
            mem_conn,
        )
    except Exception as e:  # noqa: BLE001——告警是旁路，不影响提炼
        logger.warning("drop_batch 告警发布失败（不阻塞）: %s", e)


def apply_llm_override(cfg: dict) -> dict:
    """返回带 refine.llm_override 动态链的 cfg（幂等；未配置时原样返回）。

    修复（2026-11-06）：此前 llm_override 只在 refine_file 内、且仅当文件带
    agent_model 时才被 build_refinement_cfg 使用——没有 agent_model 的文件
    （如 hermes-* 历史会话）里 sgme.yaml 的 llm_override 被静默忽略（B121 同类）。
    现统一在入口层应用；已应用过（首链 provider 与 override 相同）则跳过，避免重复。
    """
    override = (cfg.get("refine") or {}).get("llm_override") or {}
    if not override:
        return cfg
    chain = (((cfg.get("llm") or {}).get("chains") or {}).get("refinement")) or [{}]
    head = (chain[0] or {}).get("provider")
    if head == override.get("provider"):
        return cfg
    from sgme.llm.resolve import build_refinement_cfg

    return build_refinement_cfg(cfg)


@dataclass
class RefineResult:
    """单次提炼结果。"""
    file_id: str
    memories: list[dict] = field(default_factory=list)  # 归一化后的记忆（含 dimension_ids）
    stats: normalize.NormalizeStats | None = None
    new_last_refined_seq: int | None = None
    status: str = "refined"
    anomaly_warn: bool = False
    error: str | None = None
    prompt_versions: dict = field(default_factory=dict)  # #33：{stage: {version, variant, ...}} 透传
    # T-223：本次提炼时 raw 文件的 SHA-256（含未变场景），供落库成功后的
    # commit_refine 同步到 raw_files.content_hash；哈希计算失败为 None。
    content_hash: str | None = None
    # 块级失败计数（2026-11-03）：>0 表示该文件内容有缺口，不得标 refined。
    failed_chunks: int = 0
    chunk_total: int = 0
    # D-80（2026-11-06）：失败块明细（块序 + 指纹 + 最终块文本 + 错误），供 pipeline
    # 入补跑队列；有明细时文件可以照常提交（成功块不陪葬），缺口由 queue 补。
    failed_chunk_details: list[dict] = field(default_factory=list)
    # D-80：本次随块送去的沉淀清单原文（补跑时保持同上下文，避免二次抽取差异）。
    sunk_refs_text: str = ""
    # E3 失败熔断（2026-11-05）：本次失败是否已计入 raw_files.fail_count——
    # batch_scan 据此避免对同一文件重复计数（只有 refine 入口之外的异常才由它记账）。
    failure_recorded: bool = False
    # 首链熔断延后（2026-11-05）：True = 本次没有真正提炼（LLM 首链熔断中，
    # 主动跳过以免降级烧付费模型）；文件保持 status=new、不计 fail_count，冷却后再试。
    deferred: bool = False
    # E5 截断计量（2026-11-05）：本次 L1 有多块输出被 max_tokens 截断
    # （finish_reason="length"）；**仅计量**，不参与提交闸/重试判定。
    # 明细随逐块 refine_runs.action_counts["l1_truncated_chunks"] 落库。
    truncated_chunks: int = 0
    # D1（2026-11-13，返工 1 收窄）：按 L0 metadata 跳过提炼的原因——
    # 仅 background_automation；playground 只打标、照常提炼（该常量已废弃）。
    # None = 正常提炼。跳过时游标照常推进（原件保留、不重复扫），但**不进记忆池**。
    skipped_reason: str | None = None
    # T-439（2026-12-02）：零记忆二次提取（research pass）统计；未触发为空 dict。
    # 键：enabled/skipped_reason/candidates/pages/merged/dropped/errors/chunks。
    research_pass: dict = field(default_factory=dict)
    # §30 第 2 步（2026-12-03）：v030 卡片契约通道产出（开关开才非 None）。
    # 直接复用解析层 CardContract 类型：pipeline 落库时不再二次解析字符串。
    card_contract: card_contract_mod.CardContract | None = None
    # 契约通道的块级时间锚（单块/多块同锚才非 None），落 stream 的 occurred_at。
    card_contract_chunk_time: str | None = None


#: 自注入画像块（dsh/hermes 把 Tier0 画像当 user 消息写进原件时的标记）
_PROFILE_START = "--- SGME 用户画像 ---"


def _strip_injected_profile(text: str, limit: int = 30000) -> str:
    """剥掉原件里的「自注入画像」块。

    2026-10-31 实测：186 个失败文件里 27/40 在开头带 `--- SGME 用户画像 --- [Tier0 摘要]`
    ——那是我们自己注入给 agent 的画像，被当成 user 消息记进了原件。模型读到后认为
    「这些我都知道」直接返回 []，整份会话（后面还有真实对话，如报价单、方案）被判空。
    剥掉它既止血，也符合数据卫生：注入内容不该回流成源数据。
    """
    if not text or _PROFILE_START not in text:
        return text
    i = text.find(_PROFILE_START)
    tail = text[i:]
    m = re.search(r"\n---\s*\n", tail[10:])
    end = i + 10 + m.start() if m else min(len(text), i + limit)
    return (text[:i] + "\n" + text[end:]).strip() or text[:i]


def _format_conversation(messages: list, file_id: str) -> str:
    """把消息列表格式化为 L1 prompt 的会话文本。"""
    lines = []
    for m in messages:
        lines.append(f"[msg#{m.seq}] {m.timestamp} {m.role}:")
        if m.role == "tool" and m.tool_name:
            lines.append(f"  (tool={m.tool_name})")
        lines.append(f"  {m.content}")
        lines.append("")
    return "\n".join(lines)


def _build_registry_names(dimensions: list[dict]) -> dict[str, str]:
    """{dimension_id: display_name}。"""
    return {d["id"]: d["display_name"] for d in dimensions}


# ======================================================================
# E3/E4（2026-11-05）：失败熔断 + 体积闸
# ======================================================================
# 背景（B312 待办 1/2）：块级失败的文件此前保持 status=new 无限重扫（实测同一批
# 超大文件空转 5 天 / 4.9 万次提炼）；>10MB 文件反复超时且 92% 落在 3 个超大文件。
# 口径：不新增 status 取值（保持 new/refined/error/archived），失败原因写 last_error，
# 连续失败次数写 fail_count，达 refine.max_file_attempts → status='error' 终止重试。

def _refine_section(cfg: dict) -> dict:
    """取 cfg 的 refine 段（缺失/非 dict → 空 dict）。"""
    section = (cfg or {}).get("refine")
    return section if isinstance(section, dict) else {}


def is_paused(cfg: dict) -> bool:
    """refine.paused（提炼总闸；2026-11-14 新增）。

    与 refine_on_append / batch_scan.enabled 的区别：那两个是**入口开关**
    （不再启动新的触发），本开关是**执行开关**——已经在跑的批次、每 turn 的
    trigger-async、批扫、append 联动，全都在下一个文件前停下。

    背景（交接 2026-11-13）：此前唯一停法是重启 Gateway，而 dsh 适配器每 turn
    结束无条件 POST /v1/admin/refine/trigger-async（limit=50），重启三秒后队列
    又被点着，等于停不住。

    语义：暂停期返回 deferred 结果（文件保持 status=new、不计 fail_count、
    不调 LLM），恢复后自动接着跑，无需重新排队。
    """
    return bool(_refine_section(cfg).get("paused", False))


def max_file_attempts(cfg: dict) -> int:
    """refine.max_file_attempts（失败熔断阈值；默认 5，非法 / <1 回退默认）。"""
    default = int(config.DEFAULT_REFINE_CONFIG.get("max_file_attempts", 5))
    try:
        value = int(_refine_section(cfg).get("max_file_attempts", default))
    except (TypeError, ValueError):
        return default
    return value if value >= 1 else default


def max_file_bytes(cfg: dict) -> int:
    """refine.max_file_bytes（单文件体积闸；默认 10 MiB，0 / 负数 = 关闭）。"""
    default = int(config.DEFAULT_REFINE_CONFIG.get("max_file_bytes", 10 * 1024 * 1024))
    try:
        return int(_refine_section(cfg).get("max_file_bytes", default))
    except (TypeError, ValueError):
        return default


def record_refine_failure(
    session_conn: sqlite3.Connection,
    file_id: str,
    error: str | None,
    cfg: dict,
    *,
    terminal: bool = False,
) -> None:
    """失败熔断统一入口（E3）：递增 fail_count / last_error，达上限转 status='error'。

    记账失败只告警不抛出——记账是旁路，绝不能反过来打断提炼主流程。终态失败
    （terminal=True）在记账失败时兜底 mark_status('error')，保持修复前语义。
    """
    attempts = max_file_attempts(cfg)
    try:
        state = session_dao.record_refine_failure(
            session_conn, file_id, error, max_attempts=attempts, terminal=terminal,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("失败熔断计数写入异常（不阻塞）: file=%s err=%s", file_id, e)
        state = None
    if state is None:
        if terminal:
            try:
                session_dao.mark_status(session_conn, file_id, "error")
            except Exception as e:  # noqa: BLE001
                logger.warning("终态 error 标记失败（不阻塞）: file=%s err=%s", file_id, e)
        return
    if state.get("status") == "error" and not terminal:
        logger.warning(
            "失败熔断触发：file=%s 连续失败 %s 次（阈值 %s），已标 status=error 终止重试；"
            "last_error=%s",
            file_id, state.get("fail_count"), attempts, str(error or "")[:200],
        )


def _gate_refine_size(rf: dict, cfg: dict) -> int | None:
    """E4 体积闸：返回超限字节数；未超限 / 闸关闭 / 无法判定 → None。

    size 优先用 raw_files.size（append 时写入）；缺失时读磁盘实际大小兜底。
    读盘失败不拦（交给正常链路，失败也会被 E3 熔断兜住）。
    """
    limit = max_file_bytes(cfg)
    if limit <= 0:
        return None
    size = rf.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        size = None
    if size is None:
        try:
            size = store.file_path(
                rf["file_id"], source_type=rf.get("source_type") or "session"
            ).stat().st_size
        except Exception:  # noqa: BLE001
            size = None
    if size is None or size <= limit:
        return None
    return int(size)


#: refine_cost 告警节流窗口（秒）：同进程同一 source 最多每窗口发布 1 条
#: （F2，2026-11-05：生产 10 小时 82 条属噪声；日志仍逐次输出，不丢线索）
REFINE_COST_ALERT_INTERVAL_S = 3600.0
#: 上次实际发布 refine_cost 告警的 monotonic 时刻（None = 本进程尚未发布）
_refine_cost_alert_last_at: float | None = None


def _throttle_refine_cost_alert(now: float | None = None) -> bool:
    """refine_cost 告警节流判定（F2）：窗口内返回 False（不发布），放行时记账。"""
    global _refine_cost_alert_last_at
    ts = time.monotonic() if now is None else now
    last = _refine_cost_alert_last_at
    if last is not None and ts - last < REFINE_COST_ALERT_INTERVAL_S:
        return False
    _refine_cost_alert_last_at = ts
    return True


def _enqueue_pending_route(
    mem_conn: sqlite3.Connection | None,
    file_id: str,
    rm: dict,
    stats,
    source_type: str = "l1_extraction",
) -> None:
    """T-511②（2026-12-09）：把判不了的条目（PENDING_ROUTE）写入人工分类队列。

    纪律：
    - **旁路**：任何异常只 WARNING，绝不打断提炼主链；
    - **不静默**：入队成功进 ``stats.pending_route``，失败进 ``stats.pending_route_failed``；
    - **幂等**：同 ``source_ref`` + 正文前缀相同只留一条（DAO 口径），重试提炼不重复入队。

    source_ref 用 ``{file_id}:pending``（同文件共用前缀，靠正文前缀区分不同条目）；
    不能用下标——重试时条目顺序可能变化，会导致重复入队。

    source_type（灰度 W1，2026-12-12）：常规通道固定 ``l1_extraction``；卡片契约
    通道传 ``card_contract``——两条通道的人工待判条目在队列里可区分来源。
    """
    try:
        if mem_conn is None:
            stats.pending_route_failed += 1
            return
        from sgme.operations.routing_inbox import create_pending_route

        inbox_id = create_pending_route(
            mem_conn,
            source_ref=f"{file_id}:pending",
            source_type=source_type,
            content=str(rm.get("content") or ""),
            route_reason=str(rm.get("route_reason") or "unclassified"),
            confidence=float(rm.get("_pending_confidence") or 0.0),
        )
        if inbox_id is None:
            stats.pending_route_failed += 1
            logger.warning("PENDING_ROUTE 入队被拒（内容或 source_ref 为空，file=%s）", file_id)
            return
        stats.pending_route += 1
        logger.info(
            "PENDING_ROUTE 入队 inbox_id=%s（file=%s，reason=%s）",
            inbox_id, file_id, rm.get("route_reason"),
        )
    except Exception as e:  # noqa: BLE001——入队是旁路，绝不阻塞提炼
        stats.pending_route_failed += 1
        logger.warning("PENDING_ROUTE 入队失败（跳过该条，不阻塞提炼）: %s", e)


def normalize_memories(
    raw_memories: list[dict],
    dimensions: list[dict],
    mem_conn: sqlite3.Connection,
    *,
    file_id: str,
    seq_ts: dict[int, str],
    sunk_refs: list,
) -> tuple[list[dict], normalize.NormalizeStats]:
    """L1 原始记忆 → 归一化记忆（维度 id / occurred_at / 2.0 字段透传 / 知识页关联）。

    D-80（2026-11-06）从 refine_file 内联块抽出：失败块补跑（chunk_replay）复用同一条
    归一化路径，避免两套白名单漂移（历史上「归一化白名单吃掉 facts/2.0 字段」已复发两次）。
    """
    # 函数内导入：sinking 会反向依赖本模块的常量，模块级导入会成环（2026-11-06 实测）
    from sgme.engine import sinking as sinking_mod

    alias_map = memory_dao.build_alias_map(mem_conn)
    registry_names = _build_registry_names(dimensions)

    normalized_memories: list[dict] = []
    batch_stats = normalize.NormalizeStats()
    for rm in raw_memories:
        # T-511②：判不了（PENDING_ROUTE）→ 落人工分类队列，**不进记忆池**。
        # 原实现下这类条目会被 _apply_route_derive 默认改写成 memory 静默入池，
        # 硬规则 1「判不了不许猜」在生产上不成立（§10.15 #26）。
        if str(rm.get("route") or "").strip().upper() == "PENDING_ROUTE":
            _enqueue_pending_route(mem_conn, file_id, rm, batch_stats)
            continue
        # 审查 2026-12-09 🔴-1：`route=discard` 必须有**真实丢弃落点**。
        # 此前 _apply_route_derive 只把 route 改成 'discard'，下游（normalize / L3 /
        # persist）均无过滤，唯一 drop 点在 derive 之前的 _flatten_unit——于是切 enforce
        # 后技术内容仍会落库（可被 search 检出、占 active_total、稀释 person_ratio）。
        # 这里补落点：计数后丢弃，不进记忆池。
        if str(rm.get("route") or "").strip().lower() == "discard":
            batch_stats.discarded_route += 1
            logger.debug(
                "route=discard 丢弃（reason=%s，file=%s）: %s",
                rm.get("route_reason"), file_id, str(rm.get("content"))[:40],
            )
            continue
        dim_ids, stats = normalize.normalize_batch(
            rm["dimensions"], alias_map, registry_names,
        )
        batch_stats.total += stats.total
        batch_stats.alias_hits += stats.alias_hits
        batch_stats.fuzzy_hits += stats.fuzzy_hits
        batch_stats.drops += stats.drops
        batch_stats.fuzzy_audit.extend(stats.fuzzy_audit)
        batch_stats.dropped_names.extend(stats.dropped_names)
        if not dim_ids:
            continue
        src_ids = rm.get("source_message_ids", [])
        # ---- 2.1 时间线（§7.4 / 附录 E-1，2026-11-25）----
        # stated_at = 消息级陈述时刻（该记忆引用的消息时间；取不到退块级 _chunk_ts，
        # 再取不到为 NULL）；seq = 同块内事件序（按 raw_memories 顺序单调递增）。
        # occurred_at_source 三值：模型明确抽出时间 → extracted（本次 v026 路径
        # 无抽出语义，先统一记 fallback；v027 激活后由 explicit/extracted 区分）。
        occ_raw = None
        if src_ids:
            ts_list = [seq_ts[s] for s in src_ids if s in seq_ts]
            if ts_list:
                # §10.5 V3（缺陷 2，2026-12-01）：入库前统一 UTC——L0 消息时间
                # 可能带 +08:00 偏移（历史导入/异构适配器），字符串排序会错序；
                # 归一化层转 Z 尾，stated_at 同源一并归一（chunk_t 提取侧已归一）。
                occ_raw = l2_extraction._to_utc_z(max(ts_list))
                # V3 形态守门：脏串（"昨天下午"）过 _to_utc_z 原样返回 → 时间不明
                if occ_raw and not _UTC_Z_RE.match(occ_raw):
                    occ_raw = None
        chunk_t = (rm.get("_chunk_ts") or "").strip() or None
        stated_at = occ_raw or chunk_t  # 消息级 → 块级，均为「陈述时刻」语义
        occ = occ_raw  # 2.1：occurred_at 只写「事件时间」，不再兜底写块时间
        # 兜底链（D-26）语义迁移：chunk_ts 不再写回 occurred_at（那会把"时间不明"
        # 污染成看似精确的假时间），改由 stated_at 承载，读时排序/展示兜底。
        occ_source = "extracted" if occ else "fallback"
        seq_no = len(normalized_memories) + 1  # 同会话内事件序（refine 生成，单调）
        mem = {
            "content": rm["content"],
            "memory_type": rm["memory_type"],
            "priority": rm["priority"],
            "time_velocity": rm["time_velocity"],
            "dimension_ids": dim_ids,
            "source_message_ids": src_ids,
            "stated_at": stated_at,
            "seq": seq_no,
            "occurred_at_source": occ_source,
            "file_id": file_id,
            "occurred_at": occ,
            "supersedes": rm.get("supersedes", []),
            "facts": rm.get("facts"),
            **{k: rm[k] for k in (
                "type", "subject", "certainty", "derivation", "modality", "route",
                "feeling", "trait", "scene_key", "needs_review", "l2_facts_json",
                # D-68 软遗忘：正文刻意不带 topic，forget_topic/forget_kind 是
                # 事后回溯「忘了什么」的唯一来源（2026-11-30 实测：2.0 链此处
                # 漏掉两字段 → memory_type=forget_request 已落库但两列全 NULL）。
                # 白名单**第五处连锁**：解析 → refine 归一化（本处）→ L3 extra →
                # 直存 extra → INSERT 列。前四处已修，此锁见
                # tests/test_l2_field_passthrough.py::test_refine_and_store_keeps_forget_fields
                "forget_topic", "forget_kind",
                # ---- 2.1 追加（2026-11-25）：双轴 + 时间线五字段 + 证据 ----
                # 白名单四连锁之一（refine 归一化）——任一路径丢字段即红
                # （历史上「白名单吃掉字段」已复发两次，机器锁见
                # tests/test_l2_field_passthrough.py）
                "type_axis", "scope", "owner_role_id", "evidence_count",
                "occurred_at_source", "occurred_precision", "occurred_range",
                # W01 §2（2026-11-08）：L2 单元上下文（ephemeral）必须透传到 L3 建
                # belongs_to / causes 边——漏在这里就是「白名单吃掉字段」第 N 次复发。
                # 它刻意**不在**落库白名单（memory_dao._EXTRA_COLUMNS）里。
                "_l2_unit",
            ) if rm.get(k) is not None},
            "_sunk_refs": [
                {"kind": r.kind, "ref_id": r.ref_id}
                for r in sinking_mod.link_targets(rm.get("content") or "", sunk_refs)
            ],
        }
        # V4（§10.5，2026-12-01）：occurred_at 空 = 时间不明 → precision 只能是
        # approx（模型给了约略区间则保留）或 unknown——day/exact 等精度不许留在
        # 空时间上（透传白名单会把模型原值带进来，这里统一收口）。
        if not occ and mem.get("occurred_precision") != "approx":
            mem["occurred_precision"] = "unknown"
        normalized_memories.append(mem)
    return normalized_memories, batch_stats


def refine_file(
    file_id: str,
    mem_conn: sqlite3.Connection,
    session_conn: sqlite3.Connection,
    cfg: dict,
    source_type: str = "session",
    client=None,
) -> RefineResult:
    """Session 级增量提炼单个文件。

    流程：
    1. 读 raw_files 行（取 last_refined_seq）
    2. 解析 L0 文件 → 提取增量段（seq > last_refined_seq）
    3. L1 提取（render + LLM + parse）
    4. 维度归一化（每条记忆的 dimensions → dimension_ids）
    5. 返回结果（不直接写 memories 表，由调用方决定落库时机）

    游标语义（T-223，2026-09-30 深度审查 P0-2）：
    本函数**不再推进游标/内容哈希**——原实现在此先 ``update_refine_cursor(
    status="refined")`` 并写内容哈希，而 L1.5 落库在其后由调用方执行；落库崩溃
    （并发错误/磁盘满）后文件已 refined、批扫不再拾起、重试走「无增量」分支
    → 该文件记忆永久丢失（探针实测复现）。现改为两阶段：调用方落库成功后显式调
    ``commit_refine(result, session_conn)`` 推进游标 + 哈希；失败时文件保持
    status=new 可重扫重试。
    error 路径（raw_files 无记录/L0 解析失败/L1 失败）语义不变：直接
    ``mark_status("error")``（error 是终态型业务结果，不是「可丢弃的中间态」）。

    E3 失败熔断（2026-11-05）：所有失败路径同时递增 raw_files.fail_count 并写
    last_error；可重试失败（块级缺口）累计达 refine.max_file_attempts 后转
    status='error' 终止重扫（见 record_refine_failure）。成功路径在 commit_refine 清零。
    E4 体积闸（2026-11-05）：文件超过 refine.max_file_bytes 时**在解析/LLM 之前**
    直接标 error + last_error='file_too_large'，不消耗模型额度。
    """
    result = RefineResult(file_id=file_id)

    rf = session_dao.get_raw_file(session_conn, file_id)
    if rf is None:
        result.status = "error"
        result.error = f"raw_files 表无记录: {file_id}"
        return result

    # 提炼总闸（2026-11-14）：refine.paused=true 时直接延后——不读体积、不解析、
    # 不调 LLM，文件保持 status=new、不计 fail_count；解除后自动接着跑。
    # 放在 E4 体积闸之前是刻意的：暂停期不该改动任何文件状态（含标 error）。
    if is_paused(cfg):
        result.status = "deferred"
        result.deferred = True
        result.error = "refine_paused"
        logger.info(
            "提炼已暂停（refine.paused=true），跳过（file=%s，保持 status=new）", file_id,
        )
        return result

    # 本地档判定（2026-11-29，口径 P1「内容零出本机」）：必须在
    # apply_llm_override **之前**定档。resolve 规则 1 是 llm_override 优先，
    # 生产 override 把提炼链钉死在云端——若先应用 override，本地档会被静默
    # 覆盖，而 mock 测试（不校验真实链）仍会全绿。本地档下显式跳过 override
    # 与 agent_model 分支：链只含本地单节点，绝不追加云端兜底。
    #
    # 位置早于「成本停摆 / 首链熔断」两道闸（2026-11-29 复核修正）：本地档不花
    # 云端钱、不依赖云端健康——云端熔断或成本拉闸时仍要能提炼，否则一次云端故障
    # 就把本地方案一起停掉，隐私目标反被云端状态绑架。
    local_lm: dict | None = None
    # 回退云端开关（2026-11-30）：回退要用**原始云端链**，必须在下面把 cfg["llm"]
    # 换成本地单节点之前留底。默认 false → 不读取、不产生任何云端调用（零回归）。
    cloud_llm_cfg: dict | None = None
    fallback_on_empty = False
    local_on, local_reason = local_tier.l1_status(cfg)
    if local_reason:
        # 点名要本地档但配置不完整：延后 + 告警，不猜、不计失败、不回退云端
        result.status = "deferred"
        result.deferred = True
        result.error = "local_tier_misconfigured"
        logger.error(
            "提炼本地档点名启用但配置不完整（file=%s）：%s；保持 status=new，"
            "不计失败、不降级云端", file_id, local_reason,
        )
        return result

    # 成本停摆开关（D-63 · T-421，2026-11-18）：拉闸期同暂停语义——不调 LLM、
    # 文件保持 status=new、不计 fail_count；解除后自动接着跑（同 is_paused 挂点）。
    # 本地档不受此闸约束（本地调用零云端成本）。
    from sgme.engine.cost_alert import is_refine_blocked

    if not local_on and is_refine_blocked(cfg):
        result.status = "deferred"
        result.deferred = True
        result.error = "cost_circuit_breaker"
        logger.info(
            "成本停摆开关开启（cost.circuit_breaker.enabled=true），跳过（file=%s，保持 status=new）",
            file_id,
        )
        return result

    # E4 体积闸（2026-11-05，B312 待办 2）：超限文件不进解析 / LLM——历史上
    # 16.7 / 25.4 / 12.4 MB 三个超大文件占失败风暴 92%，反复超时且耗尽重试预算。
    # 终态：status='error' + last_error='file_too_large'；不计入 E3 失败次数
    # （体积是静态事实，重试无意义；append 追加后 status 回 new 会重新过闸）。
    oversized = _gate_refine_size(rf, cfg)
    if oversized is not None:
        result.status = "error"
        result.error = "file_too_large"
        result.failure_recorded = True
        session_dao.mark_file_too_large(session_conn, file_id, size=oversized)
        logger.warning(
            "文件超过体积闸（file=%s size=%d > max_file_bytes=%d），不调 LLM 直接标 error",
            file_id, oversized, max_file_bytes(cfg),
        )
        return result

    # 首链熔断（2026-11-05）：熔断期内直接延后——不解析/不分块/不调 LLM，
    # 文件保持 status=new、不计失败；冷却后自动恢复。
    # 本地档跳闸（熔断的是云端首链，本地单节点链与之无关）。
    from sgme.llm import chain as llm_chain
    if not local_on and llm_chain.is_primary_open("refinement"):
        result.status = "deferred"
        result.deferred = True
        result.error = "primary_circuit_open"
        logger.warning("首链熔断中，跳过提炼（file=%s，保持 status=new）", file_id)
        return result

    if local_on:
        local_lm = local_tier.local_model_cfg(cfg)
        # 空/解析失败块回退云端（可选开关，默认关）：只有显式 true 才留底云端链；
        # 其它块仍走本地，回退仅针对失败的那一块（见 l2_extraction._try_cloud_fallback）。
        fallback_on_empty = local_lm.get("fallback_on_empty") is True
        if fallback_on_empty:
            cloud_llm_cfg = cfg.get("llm") or {}
        try:
            cfg = {
                **cfg,
                "llm": local_tier.build_local_llm_cfg(cfg.get("llm") or {}, local_lm),
            }
        except local_tier.LocalTierError as e:
            # provider 连接缺失等配置错误：同「配置不完整」处置，不抛穿、不降级
            result.status = "deferred"
            result.deferred = True
            result.error = "local_tier_misconfigured"
            logger.error(
                "提炼本地档配置不可用（file=%s）：%s；保持 status=new，"
                "不计失败、不降级云端", file_id, e,
            )
            return result
        logger.info(
            "提炼档位: tier=local provider=%s model=%s chunk_size上限=%s "
            "prompt_version=%s (file=%s)",
            local_lm.get("provider"), local_lm.get("model"),
            local_tier.local_chunk_size(
                local_lm,
                (cfg.get("l2_extraction") or {}).get("chunk_size", 6000),
            ),
            local_lm.get("prompt_version") or "跟随 manifest active",
            file_id,
        )
    else:
        # 动态提炼链（T-43 + 2026-11-06 修复）：llm_override 显式指定优先于
        # agent_model；无 agent_model 也必须生效（此前被静默忽略）。
        cfg = apply_llm_override(cfg)
        agent_model = rf.get("agent_model")
        override = (cfg.get("refine") or {}).get("llm_override") or {}
        if agent_model and not override:
            from sgme.llm.resolve import build_refinement_cfg

            cfg = build_refinement_cfg(cfg, agent_model=agent_model)
            logger.info("提炼动态链: agent_model=%s (file=%s)", agent_model, file_id)

    try:
        parsed = store.parse_file(file_id, source_type=rf.get("source_type") or "session")
    except Exception as e:
        result.status = "error"
        result.error = f"L0 解析失败: {e}"
        result.failure_recorded = True
        # E3：终态失败也记账（fail_count/last_error 供运维追溯），status 仍直接 error
        record_refine_failure(session_conn, file_id, result.error, cfg, terminal=True)
        return result

    # 内容哈希对比（§9.1 Dedup）：文件被修改 → 全量重提炼（游标视为 0）
    import hashlib
    from pathlib import Path

    try:
        raw_path = store.file_path(file_id, source_type=rf.get("source_type") or "session")
        current_hash = hashlib.sha256(Path(raw_path).read_bytes()).hexdigest()
    except Exception as e:
        logger.warning("raw 文件哈希计算失败（按未变处理）: %s", e)
        current_hash = None

    stored_hash = rf.get("content_hash")
    full_refine = False
    if stored_hash and current_hash and stored_hash != current_hash:
        logger.info("文件内容变化（哈希 %s → %s），全量重提炼 file=%s",
                    stored_hash[:8], current_hash[:8], file_id)
        full_refine = True

    # D1（2026-11-13 用户拍板，2026-11-13 返工 1 收窄）：后台自动化会话
    # **全量入库但打标**——L0 原件照常保留，但提炼侧按 metadata 过滤，
    # 不进记忆池（不调 LLM、不产记忆）。游标与哈希照常推进，避免重复扫描。
    # ⚠️ playground **不跳过**：实测 18/35 场 playground=1 是主要工作会话
    # （如「分析抖音视频」），跳过等于静默丢知识；该键只打标、照常提炼。
    # 常量 `metadata_playground` 已废弃，仅为兼容旧库/旧测试保留语义。
    meta = (parsed.frontmatter or {}).get("metadata") or {}
    if isinstance(meta, dict) and meta.get("background_automation"):
        reason = "metadata_background_automation"
        result.new_last_refined_seq = max((m.seq for m in parsed.messages), default=0)
        result.content_hash = current_hash
        result.skipped_reason = reason
        logger.info("按 metadata 跳过提炼（不进记忆池）: file=%s reason=%s", file_id, reason)
        return result

    last_seq = 0 if full_refine else (rf.get("last_refined_seq") or 0)
    incremental = store.extract_incremental(parsed, last_seq)
    if not incremental:
        # 无增量：不调 L1、不写库；游标/哈希推进交由调用方落库成功后的
        # commit_refine（T-223）——「无增量」同样收敛为 refined（设计选择：
        # 文件已全部提炼过，重复重扫无意义；且本分支无落库动作，不存在
        # 「先标记后落库」的丢失窗口）。
        result.new_last_refined_seq = last_seq
        result.content_hash = current_hash
        return result

    # 沉淀清单（2026-10-31 用户定）：**必须在剪枝之前抽**——知识库 page_id 绝大多数
    # 出现在 tool 回执里，剪枝会把 tool 输出整段抹掉，剪枝后再抽永远是空清单
    # （实测教训：端到端用例把 page_id 放在 assistant 消息里能过，真实会话全是 tool 回执 → 挂 0 条）。
    from sgme.engine import sinking as sinking_mod

    _raw_text = "\n".join(
        f"{getattr(m, 'role', '')}: {getattr(m, 'content', '') or ''}" for m in incremental
    )
    sunk_refs = sinking_mod.extract_sunk_refs(_raw_text)
    sunk_refs_text = sinking_mod.render_sunk_refs(sunk_refs)
    result.sunk_refs_text = sunk_refs_text
    if sunk_refs:
        logger.info("沉淀清单: 本会话命中 %d 条知识页/技能（%s）", len(sunk_refs),
                    ", ".join(f"{r.kind}:{r.ref_id[:24]}" for r in sunk_refs[:5]))
    # T-473（V2.2 §6.0.5）：被动记指针（source_ref=file_id → asset_id），
    # 非剪枝门禁；失败只告警，不影响提炼。
    _record_sediment_refs(mem_conn, file_id, sunk_refs)

    # 剪枝（先剪枝后分块）：tool 输出/系统注入/超长消息压缩，
    # 避免 95% 工具输出噪音撑爆分块并稀释 LLM 信噪比
    from sgme.engine import prune as prune_mod

    prune_cfg = (cfg.get("refine", {}) or {}).get("prune")
    # 2.1 §6.0-2 逐条台账（2026-11-25）：剪枝/截断明细写 l1_truncated（被动记账，
    # 失败不阻塞主链）。台账常驻 memory.db；连不上 mem_conn 时静默降级为无台账。
    def _prune_ledger(entry: dict) -> None:
        try:
            from sgme.data import l1_truncated_dao

            l1_truncated_dao.record(
                mem_conn,
                reason=str(entry.get("reason") or "tool_output"),
                session_key=file_id,
                source_ref=file_id,
                msg_seq=entry.get("seq"),
                role=entry.get("role"),
                original_chars=entry.get("original_chars"),
                kept_chars=entry.get("kept_chars"),
            )
        except Exception:  # noqa: BLE001 - 台账是审计面，绝不阻塞提炼主链
            logger.warning("剪枝台账落库异常（忽略）: file=%s", file_id, exc_info=True)

    incremental = prune_mod.prune_messages(incremental, prune_cfg, ledger=_prune_ledger)

    # 剥自注入画像（见 _strip_injected_profile 注释）：不剥会让模型直接返回 []，
    # 整份会话被判「全部分块失败」（实测 186 个文件栽在这上面）
    for _m in incremental:
        try:
            _m.content = _strip_injected_profile(_m.content or "")
        except Exception:  # noqa: BLE001
            pass

    # T-439（2026-12-02）：剪枝后正文长度——research pass 的「内容够不够」门槛。
    # 工具输出/系统注入已剔除，这里的字符数代表真正可供二次提取的会话正文。
    pruned_chars = sum(len(getattr(_m, "content", "") or "") for _m in incremental)

    # 回合感知分块：剪枝后消息按「user+回答」语义单元贪心填充分块，
    # 不拆散问答对（固定字符切块会切碎上下文导致提取无效）
    dimensions = cfg["dimensions"]
    l1_cfg = cfg.get("l2_extraction", {}) or {}
    chunk_size = l1_cfg.get("chunk_size", 6000)
    # 本地档块长（默认 3000，与训练/评测口径对齐）；云端档保持既有值
    if local_lm is not None:
        chunk_size = local_tier.local_chunk_size(local_lm, chunk_size)
    # 本地档钉版提示词（refine.local_model.prompt_version，如 v029）；云端档不钉版
    refine_cfg = _refine_section(cfg)
    # §30 第 2 步（2026-12-03）：卡片契约开关。默认关 = 现 v029 链路零变化。
    card_contract_enabled = card_contract_mod.is_enabled(refine_cfg)
    prompt_overrides = dict(
        local_tier.local_prompt_overrides(local_lm) if local_lm is not None else {}
    )
    # 契约开关开 + 未显式钉 l1_extraction 版本 → 默认注入 v030（candidate 不切
    # manifest active；仅在本次提炼按 overrides 钉用）。显式钉了别的版本时本处
    # 不覆盖，但 l2_extraction 侧为契约一致性仍会强制 v030（契约只能配 v030）。
    if card_contract_enabled and "l1_extraction" not in prompt_overrides:
        prompt_overrides["l1_extraction"] = l2_extraction.card_contract_prompt_version(refine_cfg)
    bucket_ctx = BucketCtx(bucket_key=file_id, overrides=prompt_overrides)
    # T-447①（2026-12-02）：按链首 provider context_window + 当前钉版提示词体积
    # 配平块长（只降不升）。16K ctx + v026（≈10.4k token）下 8K 块会 panic；
    # 这里自动压到 4K 量级。云端 / ctx 缺失 / 关开关 → 原块长不变。
    chunk_size = l2_extraction.fit_chunk_size_to_context(
        chunk_size,
        cfg.get("llm") or {},
        dimensions,
        bucket_ctx,
        l1_cfg.get("context_fit") or {},
    )
    msg_chunks = l2_extraction.chunk_messages_by_turn(
        incremental,
        chunk_size=chunk_size,
        # T-503（2026-12-09）：单条硬切。修复类开关，默认开；非法配置在 config 层已
        # 保底为 True（不在这里再判一次，避免两处口径漂移）。
        hard_split=bool((refine_cfg.get("hard_split") or {}).get("enabled", True)),
        overhead=int((refine_cfg.get("hard_split") or {}).get("overhead_chars", 200) or 200),
    )
    conversations = [
        _format_conversation(chunk_msgs, file_id) for chunk_msgs in msg_chunks
    ]
    # D-26 修复（2026-11-13）：2.0 提示词不再产出 source_message_ids，精确映射失效 →
    # 逐块记录「该块最大消息时间」，供归一化层兜底 occurred_at（否则退化成落库时刻）。
    chunk_ts: list[str | None] = [
        (max((getattr(m, "timestamp", "") or "" for m in chunk_msgs), default="") or None)
        for chunk_msgs in msg_chunks
    ]

    # L1 提取（多块逐块提炼 + 按 content 去重合并）
    # #33：bucket_ctx 携带 file_id（A/B 确定性分流）；mem_conn 记录 refine_run
    # 缺口三（2026-11-30）：本地档空结果最多问几次；云端档传 None（不动）。
    empty_retry_max_attempts = (
        _local_empty_retry_attempts(local_tier.local_model_cfg(cfg))
        if local_on else None
    )
    # 2026-11-30：空块回退云端的有界重试预算（默认 3）；开关关闭时不产生调用。
    fallback_max_attempts = (
        _local_fallback_max_attempts(local_tier.local_model_cfg(cfg))
        if local_on else DEFAULT_FALLBACK_MAX_ATTEMPTS
    )
    try:
        raw_memories, provider, prompt_meta = l2_extraction.extract_memories(
            conversations, dimensions, cfg["llm"], client=client,
            chunk_size=chunk_size,
            overlap=l1_cfg.get("overlap", 1200),
            bucket_ctx=bucket_ctx,
            mem_conn=mem_conn,
            sunk_refs_text=sunk_refs_text,
            chunk_retry_times=int((cfg.get("refine") or {}).get("chunk_retry_times", 2)),
            chunk_retry_backoff_s=float((cfg.get("refine") or {}).get("chunk_retry_backoff_s", 5.0)),
            # D-80：块级缓存默认开（refine.chunk_cache_enabled=false 可关）
            cache_enabled=bool((cfg.get("refine") or {}).get("chunk_cache_enabled", True)),
            cache_store_empty=bool((cfg.get("refine") or {}).get("chunk_cache_store_empty", False)),
            chunk_ts=chunk_ts,
            # 缺口三：本地档空结果最多问几次（None = 云端档/旧行为，3 次）
            empty_retry_max_attempts=empty_retry_max_attempts,
            # 2026-11-30：本地档空/解析失败块回退云端（默认关，最多
            # fallback_max_attempts 次）。仅本地档 + 开关 true + 云端链存在时才传；
            # 否则 None = 零行为变化。
            fallback_llm_cfg=(
                cloud_llm_cfg
                if (local_on and fallback_on_empty and cloud_llm_cfg)
                else None
            ),
            fallback_max_attempts=fallback_max_attempts,
            # §30 第 2 步（2026-12-03）：v030 卡片契约通道（默认关 = 零变化）
            card_contract_enabled=card_contract_enabled,
            refine_cfg=refine_cfg,
        )
        # 契约通道：从 meta 还原 CardContract 实例（不重复解析字符串），
        # 时间锚以兄弟键透传；prompt_versions 里不留契约正文（体积/隐私）。
        cc_payload = prompt_meta.pop("card_contract", None)
        cc_chunk_time = prompt_meta.pop("card_contract_chunk_time", None)
        if cc_payload is not None:
            # v034（D-100 / T-516 C2）：**第四数组必须一起还原**——这里漏一个字段，
            # 下游 `_persist_card_contract` 永远看不到 project_patches（静默丢、测试仍绿）。
            result.card_contract = card_contract_mod.CardContract(
                card_patches=list(cc_payload.get("card_patches") or []),
                stream=list(cc_payload.get("stream") or []),
                nominations=list(cc_payload.get("nominations") or []),
                project_patches=list(cc_payload.get("project_patches") or []),
            )
            result.card_contract_chunk_time = cc_chunk_time
            logger.info(
                "卡片契约通道产出: patches=%d stream=%d nominations=%d project_patches=%d (file=%s)",
                len(result.card_contract.card_patches),
                len(result.card_contract.stream),
                len(result.card_contract.nominations),
                len(result.card_contract.project_patches), file_id,
            )
        result.prompt_versions["l1_extraction"] = prompt_meta
        # 块级失败（2026-11-03）：单块失败被 continue 吞掉，整份仍会标 refined →
        # 静默缺内容。这里把失败数报到结果上，由 pipeline 的提交闸拦下（不推进游标）。
        result.failed_chunks = int(prompt_meta.get("chunk_failures") or 0)
        result.chunk_total = int(prompt_meta.get("chunk_total") or 0)
        result.failed_chunk_details = list(prompt_meta.get("chunk_failure_details") or [])
        # E5 截断计量（2026-11-05）：只计数（逐块明细已写 refine_runs.action_counts），
        # 不改提交/重试/判定——max_tokens 是否偏紧靠这批数据回算。
        result.truncated_chunks = int(prompt_meta.get("l1_truncated_chunks") or 0)
        if result.truncated_chunks:
            logger.warning(
                "L1 输出截断 %d/%d 块（finish_reason=length，file=%s）——仅计量，"
                "不改重试/判定", result.truncated_chunks, result.chunk_total or 0, file_id,
            )
        if result.failed_chunks:
            result.anomaly_warn = True
            logger.warning(
                "L1 块级失败 %d/%d（file=%s）：内容有缺口，本次不推进游标，文件保持待重跑",
                result.failed_chunks, result.chunk_total, file_id,
            )
    except llm_provider.PrimaryUnavailable as e:
        # 首链熔断（2026-11-05）：主动延后——不降级、不调备用模型、不计失败次数，
        # 文件保持 status=new（batch_scan/append 联动在冷却期后自动重试）。
        result.status = "deferred"
        result.deferred = True
        result.error = str(e)
        logger.warning(
            "首链熔断，本次提炼延后（file=%s，保持 status=new，不计失败）: %s",
            file_id, e,
        )
        # 每次「熔断打开」发布一条 anomaly_warn（source=llm_primary）；已打开期间不重复发。
        try:
            from sgme.llm import chain as llm_chain
            from sgme.signal import engine as signal_engine
            alert = llm_chain.take_primary_alert("refinement")
            if alert:
                signal_engine.publish("anomaly_warn", "llm_primary", alert, mem_conn)
        except Exception as e2:  # noqa: BLE001——告警是旁路，不影响延后语义
            logger.warning("首链熔断告警发布失败（不阻塞）: %s", e2)
        return result
    except l2_extraction.RefineError as e:
        result.status = "error"
        result.error = str(e)
        result.anomaly_warn = True
        result.failure_recorded = True
        # R1：根因是 LLM 全链失败（drop_batch）→ 发布 anomaly_warn（节流）
        if isinstance(e.__cause__, llm_provider.LLMUnavailable):
            _publish_drop_batch_alert(mem_conn, file_id, result.error)
        # E3：LLM 全链失败属终态结果（与修复前 mark_status("error") 一致）
        record_refine_failure(session_conn, file_id, result.error, cfg, terminal=True)
        return result

    # 归一化（每条记忆的 dimensions 标签）
    # 消息 seq → 真实时间戳映射（v0.5：occurred_at = 来源消息的最大发生时刻；
    # 注意剪枝后的 incremental 已保留原 seq，映射对得上）
    seq_ts: dict[int, str] = {}
    for m in incremental:
        if getattr(m, "timestamp", None):
            seq_ts[m.seq] = m.timestamp

    normalized_memories, batch_stats = normalize_memories(
        raw_memories, dimensions, mem_conn,
        file_id=file_id, seq_ts=seq_ts, sunk_refs=sunk_refs,
    )
    # T-439（2026-12-02）：零记忆二次提取（research pass）。
    # 触发条件全部满足才跑：开关开 + 本轮 0 记忆 + 剪枝后正文 ≥ min_chars +
    # 块失败 0。产出落 wiki_pages 草稿（category=research/status=draft），
    # **不进记忆池**——不放宽 memory 口径。旁路：任何异常只告警，不影响提炼结果。
    try:
        from sgme.engine import research_pass as research_pass_mod

        # §30 第 2 步：契约通道的 memories 恒空，不构成「零记忆」信号——
        # 否则开关开时每个文件都会误触发二次提取（research pass）；直接跳过。
        rp_stats = (
            {}
            if result.card_contract is not None
            else research_pass_mod.maybe_run(
                file_id=file_id,
                memories_count=len(normalized_memories),
                pruned_chars=pruned_chars,
                failed_chunks=result.failed_chunks,
                conversations=conversations,
                mem_conn=mem_conn,
                cfg=cfg,
                agent_tag=rf.get("agent_id"),
                client=client,
            )
        )
        result.research_pass = rp_stats
        if rp_stats.get("prompt_version"):
            result.prompt_versions["l1_research"] = {
                "stage": "l1_research", "version": rp_stats["prompt_version"],
            }
        if rp_stats.get("pages") or rp_stats.get("merged"):
            logger.info(
                "research pass file=%s：新建 %s 页 / 合并 %s 页 / 丢弃 %s（不进记忆池）",
                file_id, rp_stats.get("pages"), rp_stats.get("merged"),
                rp_stats.get("dropped"),
            )
    except Exception as e:  # noqa: BLE001 ——旁路，不阻塞提炼主链
        logger.warning("research pass 调用失败（不影响提炼）file=%s: %s", file_id, e)
    # 2.1（2026-11-25）：occurred_at 已不再兜底写回——「时间不明」= NULL +
    # occurred_at_source='fallback' 是**合法状态**，不再是需要告警的异常。
    # 该计数只留 DEBUG 级供排查（原 WARNING 对正常 fallback 每批必发，误导排障）。
    _missing_occ = sum(1 for _m in normalized_memories if not _m.get("occurred_at"))
    if _missing_occ:
        logger.debug("occurred_at 时间不明 %d/%d 条（fallback，2.1 合法状态，file=%s）",
                     _missing_occ, len(normalized_memories), file_id)

    result.memories = normalized_memories
    result.stats = batch_stats
    result.anomaly_warn = normalize.should_warn(batch_stats)
    # 2026-11-30：本地档 L1 抽提按文件留痕（stage=l1）——空结果也记，供事后统计
    # 「本地模型抽了几条 / 多少块失败」，不再只能翻日志。云端档零写入。
    if local_on and local_lm is not None:
        _record_local_l1_event(
            mem_conn, file_id, local_lm, result, len(normalized_memories),
        )

    # 2026-08-18（T-53 免费托底）：提炼走了付费备用模型（deepseek）→ 记 anomaly_warn，
    # 供用户发现「免费主链被跳过/降级在烧钱」——降级成功不报错，此前无任何告警
    # （refine_runs 5279 次 deepseek 消耗无人知晓的根因）。
    # F2（2026-11-05）：①文案对齐现行降级链 agnes→deepseek→rule（zhipu 已于
    # 2026-08-29 B121 移出，旧文案仍指向已删除 provider）；②signal 事件按进程内
    # 3600s 窗口节流（生产实测 10 小时 82 条属噪声），但**日志每次照常输出**，
    # 线索不丢——只有事件面收敛。
    if provider == "deepseek":
        logger.warning("提炼走 deepseek（付费备用）: file=%s memories=%d", file_id, len(normalized_memories))
        if _throttle_refine_cost_alert():
            try:
                from sgme.signal import engine as signal_engine
                signal_engine.publish(
                    event_type="anomaly_warn",
                    source="refine_cost",
                    payload={
                        "message": "提炼使用了付费备用模型 deepseek（预期 agnes 免费；"
                                   "链：agnes→deepseek→rule）——检查 llm_override / "
                                   "agent_model 是否被劫持",
                        "provider": provider,
                        "file_id": file_id,
                        "memories_count": len(normalized_memories),
                    },
                    mem_conn=mem_conn,
                )
            except Exception as e:
                logger.warning("deepseek 使用告警发布失败（不阻塞）: %s", e)

    # 提炼完成：不在本函数推进游标/哈希（T-223 两阶段——见 docstring 游标语义）。
    # 调用方必须在 L1.5 落库成功后执行 commit_refine(result, session_conn)。
    new_last_seq = max(m.seq for m in incremental) if incremental else last_seq
    result.new_last_refined_seq = new_last_seq
    result.content_hash = current_hash
    logger.info(
        "提炼完成 file=%s 增量=%d 条 记忆=%d 条 drops=%d warn=%s prompt=%s",
        file_id, len(incremental), len(normalized_memories),
        batch_stats.drops, result.anomaly_warn,
        result.prompt_versions.get("l1_extraction"),
    )

    # E3 失败熔断（2026-11-05）：块级缺口是可重试失败——未达 max_file_attempts 时保持
    # status=new 让下轮重扫；累计达上限 → status='error' 终止重试（历史教训：无上限
    # 重扫空转 5 天 / 4.9 万次）。放在归一化全部完成之后记账：此前若中途抛异常，
    # 由批扫侧兜底记账一次，避免同一轮被重复计数。成功提交时 commit_refine 清零。
    if result.failed_chunks:
        result.failure_recorded = True
        record_refine_failure(
            session_conn, file_id,
            f"块级失败 {result.failed_chunks}/{result.chunk_total}: 内容有缺口",
            cfg,
        )

    return result


def commit_refine(
    result: RefineResult,
    session_conn: sqlite3.Connection,
) -> bool:
    """落库成功后的显式收尾：推进提炼游标 + 同步内容哈希（T-223）。

    两阶段提炼的关键第二步：调用方在 L1.5 落库成功（``persist_memories`` 正常
    返回、未抛异常）**之后**调用本函数。落库崩溃/异常时本函数不被调用 → 文件
    保持 status=new → 批扫/重试可重新提取并落库（修复「先推游标后落库、
    崩溃即永久丢记忆」的 P0-2）。

    仅对 ``status="refined"`` 的结果生效（error 等非成功态返回 False 不推进——
    error 路径的状态流转在 refine_file 内已完成）。「无增量」结果同样走本函数
    （new_last_refined_seq=原游标值），语义上收敛为 refined。
    E3（2026-11-05）：成功推进游标的同时清零 raw_files.fail_count / last_error——
    失败计数只反映「连续失败」，一次成功即归零。

    Returns:
        True 表示已推进游标；False 表示未推进（非 refined 结果）。
    """
    if result.status != "refined":
        return False
    # refined 结果必带 new_last_refined_seq（refine_file 两条路径均赋值）；
    # 防御性回退 None → 0（宁可下次全量重提炼，也不把 None 写进游标列）。
    seq = result.new_last_refined_seq if result.new_last_refined_seq is not None else 0
    session_dao.update_refine_cursor(
        session_conn, result.file_id, seq, status="refined",
    )
    if result.content_hash:
        session_dao.update_content_hash(session_conn, result.file_id, result.content_hash)
    # E3（2026-11-05）：成功路径清零失败计数——避免历史失败残留让「一次成功之后的
    # 偶发失败」过早触发熔断。归零只在真正落库成功（本函数）做，refine_file 不碰。
    session_dao.clear_refine_failure(session_conn, result.file_id)
    return True


def finalize_refinement(
    result: RefineResult,
    mem_conn: sqlite3.Connection,
    cfg: dict,
    client=None,
) -> None:
    """L1.5 落库后的收尾：embedding + 信号发布。

    必须在 L1.5 落库（memory_id 已写回 result.memories）之后调用，
    否则 _ensure_persisted 会兜底重复落库（双写 bug，2026-08-04 修复）。
    失败不阻塞主路径，仅记日志。

    T-427（2026-11-20）：场景层正式退役，L2 场景聚合与场景信号发布已摘除；
    本函数只保留 embedding 回填与 source='refine' 记忆更新信号。
    """
    file_id = result.file_id
    if not result.memories or result.status != "refined":
        return

    # 为新记忆生成 embedding（失败不阻塞，向量检索层降级纯 BM25）
    try:
        from sgme.data.search import vector as vector_mod
        for m in result.memories:
            if m.get("memory_id"):
                vector_mod.upsert_memory_vector(
                    mem_conn, m["memory_id"], m["content"], cfg, client=client,
                )
    except Exception as e:
        logger.warning("embedding 生成失败（不阻塞）: %s", e)

    # 信号发布：提炼成功后发布 memory_updated
    try:
        from sgme.signal import engine as signal_engine
        signal_engine.publish(
            event_type="memory_updated",
            source="refine",
            payload={"file_id": file_id, "memories_count": len(result.memories)},
            mem_conn=mem_conn,
        )
    except Exception as e:
        logger.warning("信号发布失败（不阻塞）: %s", e)

    # ST-35 T-99：人格特质实时抽取（零 LLM 规则，失败不阻塞）
    try:
        from sgme.engine import persona_extract
        persona_extract.extract_and_store(result, mem_conn, cfg)
    except Exception as e:
        logger.warning("特质抽取异常（不阻塞）: %s", e)


def refine_batch(
    mem_conn: sqlite3.Connection,
    session_conn: sqlite3.Connection,
    cfg: dict,
    limit: int = 100,
    client=None,
) -> Iterator[RefineResult]:
    """批量扫描 status=new 的文件提炼（F-2 修复，2026-09-24：逐文件容错生成器）。

    2026-08-06 修复（崩溃丢数据）说明：调用方必须逐文件即时落库。
    2026-09-24 深度审查（F-2）：本函数原为「先全部提炼、返回列表」，
    唯一调用方 refine_many 再统一落库——中途异常导致前序文件已被标记 refined
    但记忆未落库（永久丢失；08-06 修复只覆盖了异步路径）。现改为**生成器**：
    逐文件 yield，单文件异常收成 status=error 的结果项并继续，批次不再中断。

    T-223（2026-09-30 深度审查 P0-2）：游标推进已从 refine_file 拆出为
    **落库成功后的 commit_refine**。本生成器只产结果、不碰 raw_files 状态；
    调用方必须「逐文件落库 → commit_refine」——落库失败的文件游标不推进，
    保持 status=new → 下批扫描自动重试（不丢）。

    Yields:
        RefineResult：每个 status=new 文件一个（正常=refined；异常=error）。
    """
    new_files = session_dao.list_by_status(session_conn, "new", limit=limit)
    for rf in new_files:
        file_id = rf["file_id"]
        try:
            yield refine_file(file_id, mem_conn, session_conn, apply_llm_override(cfg), client=client)
        except Exception as e:
            logger.warning("提炼异常（逐文件容错，继续下一文件）: file=%s error=%s", file_id, e)
            result = RefineResult(file_id=file_id)
            result.status = "error"
            result.error = str(e)
            yield result
