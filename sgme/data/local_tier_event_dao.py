# -*- coding: utf-8 -*-
"""sgme/data/local_tier_event_dao.py：本地提炼档护栏事件台账 + notes 追加通道。

背景（验收-本地提炼档-20261129 §七 已知缺口）：

- 口径 P1 的三类护栏计数（``local_decisions`` / ``precondition_downgraded`` /
  ``soft_skipped``）此前只在进程内变量与日志里——进程重启即归零，也无法按文件 /
  阶段 / 原因做事后统计。本模块把事件逐条落 ``local_tier_events``（append-only）。
- 软跳过（本地判 skip → needs_review=1 延迟入库）的理由只进 ``decisions.reason``，
  ``memories.notes`` 没有写入通道。本模块提供**追加式**写入方法，绝不覆盖既有备注。

纪律：

- **被动记录，不阻塞主链**：写台账失败只 log warning，绝不让提炼/裁决失败
  （台账是审计面，不是数据面）——与 ``l1_truncated_dao`` 同款。
- 只增不改不删；清理策略随 raw 冷归档，本模块不负责删除。
- ``notes`` 采用**追加**语义（换行衔接，旧内容原样保留），且**不触碰 updated_at**
  ——备注是审计信息，不该给记忆续期（TTL 起算口径见 AGENTS.md 第 4 条）。

模块归属说明：``memories.notes`` 的常规读写口在 ``memory_dao``，但本批改动边界
（2026-11-30 收尾）不含 ``memory_dao.py``；按「data 层唯一数据库操作层」原则，
notes 追加通道落在这里，后续若 memory_dao 收编，可整体迁移、本模块保留薄壳。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Iterable

logger = logging.getLogger("sgme.data.local_tier_event_dao")

#: 合法阶段（与 db.py 表 CHECK 约束一致；新增取值要同步 DDL 与表注释）。
STAGES: frozenset[str] = frozenset({"l1", "l3", "evolve"})

#: 合法事件类型（与 db.py 表 CHECK 约束一致）。
KINDS: frozenset[str] = frozenset({
    "local_decision",           # 本地档做出的裁决（L3 逐条；L1 按文件一次）
    "precondition_downgraded",  # 本地档 update/merge 被写动作硬前置降级为 store
    "soft_skipped",             # 本地判 skip 但 soft_skip=true → needs_review=1 落库
})

_INSERT_SQL = (
    "INSERT INTO local_tier_events"
    " (run_id, file_id, stage, kind, reason, memory_id, detail_json, created_at)"
    " VALUES (?,?,?,?,?,?,?,?)"
)


def _now_iso() -> str:
    from sgme.data.memory_dao import _now_iso as _memory_now_iso

    return _memory_now_iso()


def _dump_detail(detail: Any) -> str | None:
    """detail → JSON 文本。非 JSON 可序列化对象退化为 repr 包一层，绝不因此丢事件。"""
    if detail is None:
        return None
    if isinstance(detail, str):
        return detail
    try:
        return json.dumps(detail, ensure_ascii=False, default=str)
    except (TypeError, ValueError):  # pragma: no cover - 防御性兜底
        return json.dumps({"repr": repr(detail)}, ensure_ascii=False)


def _row_tuple(event: dict) -> tuple | None:
    """校验并规整一条事件；非法 stage/kind 返回 None（不写脏数据）。"""
    stage = str(event.get("stage") or "").strip()
    kind = str(event.get("kind") or "").strip()
    if stage not in STAGES or kind not in KINDS:
        logger.warning(
            "local_tier_events: 非法 stage=%r kind=%r（跳过该条，不阻塞主链）", stage, kind,
        )
        return None
    return (
        event.get("run_id"),
        event.get("file_id"),
        stage,
        kind,
        event.get("reason"),
        event.get("memory_id"),
        _dump_detail(event.get("detail")),
        event.get("created_at") or _now_iso(),
    )


def record(
    conn: sqlite3.Connection,
    *,
    stage: str,
    kind: str,
    reason: str | None = None,
    file_id: str | None = None,
    run_id: str | None = None,
    memory_id: str | None = None,
    detail: Any = None,
    created_at: str | None = None,
) -> int | None:
    """记一条本地档事件，返回 ``event_id``；失败返回 None（绝不抛穿主链）。

    Args:
        conn: memory.db 连接（表由 ``db.connect_memory`` 的幂等迁移建好）。
        stage: ``l1`` / ``l3`` / ``evolve``。
        kind: ``local_decision`` / ``precondition_downgraded`` / ``soft_skipped``。
        reason: 人可读原因 / 拒绝原因（similarity、dimension、no_candidate、batch_cap…）。
        file_id: 提炼文件 / bucket_key（按文件反查的锚点）。
        run_id: 预留关联 ``refine_runs.run_id``（当前写路径未接线，可为空）。
        memory_id: 关联记忆 id（软跳过=落库后的新 id；可空）。
        detail: 扩展信息（dict/list，落 ``detail_json``）。
        created_at: 覆盖写入时刻（测试 / 补录用；默认当前 UTC ISO）。
    """
    row = _row_tuple({
        "stage": stage, "kind": kind, "reason": reason, "file_id": file_id,
        "run_id": run_id, "memory_id": memory_id, "detail": detail,
        "created_at": created_at,
    })
    if row is None:
        return None
    try:
        cur = conn.execute(_INSERT_SQL, row)
        conn.commit()
        return int(cur.lastrowid) if cur.lastrowid is not None else None
    except sqlite3.Error:
        logger.warning(
            "local_tier_events: 事件写入失败（不阻塞主链）stage=%s kind=%s", stage, kind,
            exc_info=True,
        )
        return None


def record_many(conn: sqlite3.Connection, events: Iterable[dict]) -> int:
    """批量写事件（单次 commit），返回成功写入条数；失败返回 0（绝不抛穿主链）。

    每个 event 的键与 :func:`record` 的关键字参数一致。非法 stage/kind 的条目
    被跳过并告警，不影响同批其它条目——审计面不能因为一条坏数据全军覆没。
    """
    rows = [r for r in (_row_tuple(e) for e in events) if r is not None]
    if not rows:
        return 0
    try:
        conn.executemany(_INSERT_SQL, rows)
        conn.commit()
        return len(rows)
    except sqlite3.Error:
        logger.warning(
            "local_tier_events: 批量写入失败 %d 条（不阻塞主链）", len(rows), exc_info=True,
        )
        return 0


def counts_by_stage_kind(
    conn: sqlite3.Connection,
    *,
    stage: str | None = None,
    kind: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> list[dict]:
    """按 ``(stage, kind)`` 聚合计数（含最后一次事件时间），供看板/健康面取数。

    Args:
        conn: memory.db 连接。
        stage: 可选阶段过滤（l1 / l3 / evolve）。
        kind: 可选事件类型过滤。
        since / until: 作用于 ``created_at`` 的闭区间边界（ISO 字符串，字典序可比）。

    Returns:
        ``[{"stage": ..., "kind": ..., "count": int, "last_at": ISO|None}, ...]``，
        按 ``stage ASC, kind ASC`` 排序；表缺失（老库未迁移）返回 ``[]``，绝不抛。
    """
    where: list[str] = []
    params: list = []
    if stage:
        where.append("stage = ?")
        params.append(stage)
    if kind:
        where.append("kind = ?")
        params.append(kind)
    if since:
        where.append("created_at >= ?")
        params.append(since)
    if until:
        where.append("created_at <= ?")
        params.append(until)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    try:
        rows = conn.execute(
            "SELECT stage, kind, COUNT(*) AS cnt, MAX(created_at) AS last_at"
            f" FROM local_tier_events{where_sql}"
            " GROUP BY stage, kind ORDER BY stage ASC, kind ASC",
            params,
        ).fetchall()
    except sqlite3.Error:
        logger.debug("local_tier_events: 聚合查询失败（按空计）", exc_info=True)
        return []
    return [
        {
            "stage": r["stage"],
            "kind": r["kind"],
            "count": int(r["cnt"] or 0),
            "last_at": r["last_at"],
        }
        for r in rows
    ]


def append_memory_note(
    conn: sqlite3.Connection,
    memory_id: str,
    text: str,
    *,
    ts: str | None = None,
) -> bool:
    """向 ``memories.notes`` **追加**一条带时间戳的备注（不覆盖既有内容）。

    用途（2026-11-30）：软跳过理由持久化——此前只进 ``decisions.reason``，
    复核的人看不到「为什么这条被判 skip 却仍入库」。

    口径：
    - 追加语义：已有内容 → ``旧内容\\n[ISO] 新备注``；空 → ``[ISO] 新备注``；
    - **不更新 updated_at**——备注是审计信息，不能给记忆续期；
    - 记忆不存在 / 备注为空 → ``False``（调用方按「静默降级」处理）。

    Args:
        conn: memory.db 连接。
        memory_id: 目标记忆 id。
        text: 备注正文（人可读；调用方负责写清「软跳过：…」）。
        ts: 覆盖时间戳（测试 / 补录用；默认当前 UTC ISO）。

    Returns:
        是否写入成功。写库异常只告警返回 False，绝不抛穿主链。
    """
    mid = (memory_id or "").strip()
    note = (text or "").strip()
    if not mid or not note:
        return False
    try:
        row = conn.execute(
            "SELECT notes FROM memories WHERE memory_id = ?", (mid,)
        ).fetchone()
        if row is None:
            return False
        stamped = f"[{ts or _now_iso()}] {note}"
        existing = row["notes"]
        merged = f"{existing}\n{stamped}" if existing is not None and str(existing).strip() else stamped
        conn.execute(
            "UPDATE memories SET notes = ? WHERE memory_id = ?", (merged, mid)
        )
        conn.commit()
        return True
    except sqlite3.Error:
        logger.warning(
            "local_tier_events: notes 追加失败（不阻塞主链）memory_id=%s", mid, exc_info=True,
        )
        return False
