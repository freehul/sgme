# -*- coding: utf-8 -*-
"""sgme/data/l1_sediment_dao.py：L1 沉淀指针台账（V2.2 §6.0.5）。

语义（用户 2026-11-25 裁定）：

- skill / wiki 的产生是**调用端明确指令**的产物；SGME 只做被动溯源指针
  （``source_ref → asset_id``），**不是剪枝门禁**——查不到指针也照剪。
- ``orphan=1``：写入时 ``source_ref`` 在 raw 中查不到，进体检队列；
  不阻塞剪枝，``orphan`` 率 > 5% 时排查调用端。
- 清理：按 ``ts`` 保留 180 天，与 raw 冷归档同节奏（G-S1），由 Dream 定时执行。

纪律：被动记录，失败只 log warning，绝不让提炼主链失败（同 l1_truncated_dao）。
表为 append-only；本模块只负责写入/读取/按保留期清理。
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any, Iterable

logger = logging.getLogger("sgme.data.l1_sediment_dao")

#: 允许的资产类型（V2.2 §6.0.5：调用端提交 skill / wiki）
ASSET_TYPES = frozenset({"wiki", "skill"})

#: 默认保留天数（与 raw 冷归档同节奏；Dream 配置可覆盖）
DEFAULT_RETENTION_DAYS = 180


def _now_iso() -> str:
    from sgme.data.memory_dao import _now_iso as memory_now_iso

    return memory_now_iso()


def record(
    conn: sqlite3.Connection,
    *,
    source_ref: str,
    asset_type: str,
    asset_id: str,
    orphan: bool = False,
    ts: str | None = None,
) -> bool:
    """记一条沉淀指针。重复写入幂等（唯一键冲突静默忽略）。

    Returns:
        True = 新行落库；False = 参数非法 / 已存在 / 写库失败（均不抛）。
    """
    source_ref = str(source_ref or "").strip()
    asset_id = str(asset_id or "").strip()
    asset_type = str(asset_type or "").strip()
    if not source_ref or not asset_id:
        logger.warning("l1_sediment: source_ref/asset_id 为空，跳过记录")
        return False
    if asset_type not in ASSET_TYPES:
        logger.warning("l1_sediment: 未知 asset_type=%s，跳过记录", asset_type)
        return False
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO l1_sediment_log"
            " (source_ref, asset_type, asset_id, orphan, ts) VALUES (?,?,?,?,?)",
            (source_ref, asset_type, asset_id, int(bool(orphan)), ts or _now_iso()),
        )
        conn.commit()
        return cur.rowcount > 0
    except sqlite3.Error:
        logger.warning("l1_sediment: 台账写入失败（不阻塞主链）", exc_info=True)
        return False


def record_sunk_refs(
    conn: sqlite3.Connection,
    *,
    source_ref: str,
    refs: Iterable[Any],
    orphan: bool = False,
    ts: str | None = None,
) -> int:
    """批量记录 L1 沉淀清单（``SunkRef`` 对象或含 kind/ref_id 的 dict）。

    Returns:
        实际新增行数（重复条目/非法条目不计）。
    """
    inserted = 0
    now = ts or _now_iso()
    try:
        for ref in refs or []:
            if isinstance(ref, dict):
                asset_type = ref.get("kind") or ref.get("asset_type")
                asset_id = ref.get("ref_id") or ref.get("asset_id")
            else:
                asset_type = getattr(ref, "kind", None)
                asset_id = getattr(ref, "ref_id", None)
            asset_type = str(asset_type or "").strip()
            asset_id = str(asset_id or "").strip()
            if asset_type not in ASSET_TYPES or not asset_id:
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO l1_sediment_log"
                " (source_ref, asset_type, asset_id, orphan, ts) VALUES (?,?,?,?,?)",
                (source_ref, asset_type, asset_id, int(bool(orphan)), now),
            )
            inserted += max(0, cur.rowcount)
        conn.commit()
        return inserted
    except sqlite3.Error:
        logger.warning("l1_sediment: 批量台账写入失败（不阻塞主链）", exc_info=True)
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return 0


def count_total(conn: sqlite3.Connection, asset_type: str | None = None) -> int:
    """台账总行数（asset_type 缺省 = 全量）。"""
    if asset_type:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM l1_sediment_log WHERE asset_type=?",
            (asset_type,),
        ).fetchone()
    else:
        row = conn.execute("SELECT COUNT(*) AS n FROM l1_sediment_log").fetchone()
    return int(row["n"] if row is not None else 0)


def count_orphans(conn: sqlite3.Connection) -> int:
    """orphan=1 行数（体检 / P3 验收指标）。"""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM l1_sediment_log WHERE orphan=1"
    ).fetchone()
    return int(row["n"] if row is not None else 0)


def source_ref_exists(session_conn: sqlite3.Connection | None, source_ref: str) -> bool:
    """``source_ref`` 是否能在 raw_files 中定位（file_id 或 session_key）。

    用于调用端提交时计算 ``orphan``；session.db 不可用/查询失败一律返回 False
    （宁记 orphan 进体检队列，不假装有出处）。
    """
    ref = str(source_ref or "").strip()
    if session_conn is None or not ref:
        return False
    try:
        row = session_conn.execute(
            "SELECT 1 FROM raw_files WHERE file_id=? OR session_key=? LIMIT 1",
            (ref, ref),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def recent(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    """最近 N 条（管理面/排障只读）。"""
    rows = conn.execute(
        "SELECT id, source_ref, asset_type, asset_id, orphan, ts"
        " FROM l1_sediment_log ORDER BY ts DESC, id DESC LIMIT ?",
        (max(1, int(limit)),),
    ).fetchall()
    return [dict(r) for r in rows]


def purge_before(
    conn: sqlite3.Connection,
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: datetime | None = None,
) -> int:
    """删除 ``ts`` 早于保留期的行，返回删除行数。

    ``retention_days <= 0`` 视为配置错误，直接返回 0（绝不删全表）。
    """
    days = int(retention_days or 0)
    if days <= 0:
        logger.warning("l1_sediment: 非法保留天数 %s，跳过清理", retention_days)
        return 0
    base = now or datetime.now(UTC)
    cutoff = (base - timedelta(days=days)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        cur = conn.execute("DELETE FROM l1_sediment_log WHERE ts < ?", (cutoff,))
        conn.commit()
        return max(0, cur.rowcount)
    except sqlite3.Error:
        logger.warning("l1_sediment: 保留期清理失败（不阻塞 Dream）", exc_info=True)
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return 0
