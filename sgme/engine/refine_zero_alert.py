# -*- coding: utf-8 -*-
"""sgme/engine/refine_zero_alert.py：提炼零产出告警（2026-12-08 事故教训）。

## 为什么需要这个模块

2026-12-06 16:47 ~ 12-08 12:00，生产提炼连续 **384 次运行、产出 0 条记忆**，
而 `refine_runs.status` 全是 `ok`、`error` 为空、health 的 `stalled=false`——
**整条链路一声没吭**，靠人偶然翻库才发现，两天的会话内容实质丢失。

根因是三层叠加（`refine.card_contract.enabled=true` → 强制钉 v030 提示词 →
模型输出的 stream 带 `scope=agent` 无 owner 被 scope_guard 全拒），但真正该
反思的是**可观测性**：产出量归零没有任何告警。

## 判据：区分两种「零产出」

- **合法空**（`action_counts.empty ≥ 1`）：会话本身没有值得记的内容 → 正常，不告警。
  这类在正常库里很常见（寒暄、工具回执、系统注入为主的会话）。
- **静默丢弃**（`memories_count=0` 但 `extracted` / `stream` / `card_patches` /
  `nominations` 任一 > 0）：**解析出了内容却没落库** → 这是事故形态，必须告警。

只按「产出=0」告警会被合法空淹没；只按「解析出内容」不看落库又会漏掉别的失败形态，
所以两者取交集。

## 口径

- 看最近 `WINDOW` 次 `status='ok'` 的 `l1_extraction` 运行；
- 其中 suspicious 达到 `MIN_SUSPICIOUS` 即发 `anomaly_warn`（source=`refine_zero_output`）；
- 同一天同一判据只发一次（按日期去重），避免每轮扫描都刷信号；
- 发布失败只记 warning，绝不阻塞提炼主流程。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime

logger = logging.getLogger("sgme.engine.refine_zero_alert")

#: 观察窗口：最近多少次 l1_extraction 运行
WINDOW = 10
#: 窗口内「有内容却零落库」达到这个数量即告警
MIN_SUSPICIOUS = 5

#: action_counts 里代表「解析出了内容」的键
_CONTENT_KEYS = ("extracted", "stream", "card_patches", "nominations")


def _loads(raw: object) -> dict:
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_suspicious(run: sqlite3.Row | dict) -> bool:
    """有内容解析痕迹、却一条没落库且**无法解释** → 可疑（事故形态）。

    T-511③（审查 2026-12-09）：2.1 目标收缩后，「解析出 N 条、落库 0 条」是**常态**
    而非事故——规则层会把技术内容判空（``route_discard``）、把判不了的送人工队列
    （``route_pending``，入 ``routing_inbox`` 不进池）。原判据只看
    ``memories_count == 0 且 extracted > 0``，会在收缩后持续误报。

    改守恒式：只追究**无法解释的差额**

        suspicious = extracted_raw > 0 且 (extracted_raw - discard - pending) > 0

    - 全判空（``discard + pending == raw``）→ 不告警（有意的）
    - 部分无法解释 → 告警（真丢数据）
    - **计数缺失按 0 处理**（``.get(...) or 0``）→ 回退原判据，**宁可误报不可漏报**（fail-closed）
    - 老 run（无 ``extracted_raw``）→ 用 ``extracted`` 兜底，行为与改造前一致
    """
    if int(run["memories_count"] or 0) > 0:
        return False
    ac = _loads(run["action_counts"])
    raw = int(ac.get("extracted_raw") or ac.get("extracted") or 0)
    explained = int(ac.get("route_discard") or 0) + int(ac.get("route_pending") or 0)
    if raw > 0:
        return (raw - explained) > 0
    # raw == 0：没有 extracted 类计数，仍按原「有内容键却零落库」判据
    return any(int(ac.get(k) or 0) > 0 for k in _CONTENT_KEYS)


def _has_sources(mem_conn: sqlite3.Connection, file_id: str | None) -> bool | None:
    """该 file 在 ``memory_sources`` 里是否已有来源（T-499 对账闸门）。

    背景（2026-12-09）：卡片契约通道（v030 ``stream`` / ``card_patches``）在
    ``l1_extraction`` 里以 ``_finish_run("ok", 0, ...)`` 收尾——**它本就不产
    memories**，落库发生在其下游。于是「memories_count=0 但 stream/card_patches>0」
    是该通道的正常形态，按原判据会被判成「静默丢弃」→ 误报（12-07 实证：runs 记 0
    而 memories 实写 176）。

    Returns:
        True 已有来源 / False 确认无来源 / **None 对账不可用**
        （表缺失、查询异常、file_id 为空）。None 时调用方必须回退原判据：
        宁可误报，不可漏报。
    """
    if not file_id:
        return None
    try:
        row = mem_conn.execute(
            "SELECT 1 FROM memory_sources WHERE source_ref LIKE ? LIMIT 1",
            (f"{file_id}%",),
        ).fetchone()
    except sqlite3.Error:
        return None
    return row is not None


def check_once(mem_conn: sqlite3.Connection, now: str | None = None) -> dict:
    """检查一次；命中阈值则写 signal_events 并返回统计。

    返回值恒为 dict（供日志/测试断言），不抛异常——定时器里调用，不能因
    统计失败影响其余任务。
    """
    day = (now or datetime.now(UTC).strftime("%Y-%m-%d"))
    stats: dict = {"window": 0, "suspicious": 0, "zero": 0, "alerted": False}
    try:
        rows = mem_conn.execute(
            """SELECT file_id, memories_count, action_counts, version, finished_at
                 FROM refine_runs
                WHERE stage='l1_extraction' AND status='ok'
                ORDER BY finished_at DESC LIMIT ?""",
            (WINDOW,),
        ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("零产出检查读取 refine_runs 失败（不阻塞）：%s", exc)
        return stats

    stats["window"] = len(rows)
    if not rows:
        return stats
    suspicious = []
    for r in rows:
        if not _is_suspicious(r):
            continue
        # T-499：零计数但下游已落库（契约通道正常形态）→ 不算可疑。
        # 对账不可用（None）时不豁免，保持原判据。
        try:
            fid = r["file_id"]
        except (IndexError, KeyError):
            fid = None
        if _has_sources(mem_conn, fid) is True:
            continue
        suspicious.append(r)
    stats["suspicious"] = len(suspicious)
    stats["zero"] = sum(1 for r in rows if int(r["memories_count"] or 0) == 0)
    if len(suspicious) < MIN_SUSPICIOUS:
        return stats

    # 同一天只发一次（按日期去重，避免每轮扫描重复刷信号）
    try:
        exists = mem_conn.execute(
            "SELECT 1 FROM signal_events WHERE type='anomaly_warn' "
            "AND source='refine_zero_output' AND payload LIKE ? LIMIT 1",
            (f"%{day}%",),
        ).fetchone()
    except sqlite3.Error:
        exists = None
    if exists:
        return stats

    versions = sorted({str(r["version"] or "?") for r in suspicious})
    payload = {
        "day": day,
        "window": len(rows),
        "suspicious": len(suspicious),
        "zero_output": stats["zero"],
        "versions": versions,
        "last_run_at": str(suspicious[0]["finished_at"] or ""),
        "hint": "有内容解析痕迹但零落库：查 refine.card_contract 开关与 scope_guard 拒绝计数",
    }
    try:
        from sgme.signal import engine as signal_engine
        signal_engine.publish(
            event_type="anomaly_warn", source="refine_zero_output",
            payload=payload, mem_conn=mem_conn,
        )
        stats["alerted"] = True
        logger.error(
            "提炼零产出告警：最近 %d 次里 %d 次「有内容未落库」（版本 %s）——%s",
            len(rows), len(suspicious), ",".join(versions), payload["hint"],
        )
    except Exception as exc:  # noqa: BLE001  告警失败不能影响提炼
        logger.warning("零产出告警发布失败（不阻塞）：%s", exc)
    return stats
