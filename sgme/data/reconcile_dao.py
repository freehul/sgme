"""data/reconcile_dao.py：手动档案对账审计 DAO（T-491，2026-12-03）。

表结构唯一真源：`sgme/data/db.py::RECONCILE_AUDIT_DDL`。本模块只做读写，
判定/动作在 `sgme/engine/card_reconcile.py`。

只存元数据（规则 4）：snapshot_json 由调用方组装成 hash/长度/命中规则/游标等
可回溯字段，**不存档案或记忆正文**。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone

logger = logging.getLogger("sgme.data.reconcile")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def insert_audit(
    conn: sqlite3.Connection,
    *,
    card_id: str,
    slot: str,
    action: str,
    asset_type: str = "memory",
    asset_id: str | None = None,
    version: int | None = None,
    assertion_hash: str | None = None,
    snapshot: dict | None = None,
    reason: str | None = None,
    commit: bool = True,
) -> int:
    """写一条对账审计（append-only）。

    Args:
        action: ``sleep`` / ``needs_review`` / ``scan_cursor``。
        snapshot: 元数据字典（JSON 序列化）；不得含正文。
        commit: False = 调用方已开 ``memory_dao.transaction``，与处置动作同事务。

    Returns:
        reconcile_audit.id
    """
    cur = conn.execute(
        """
        INSERT INTO reconcile_audit
          (asset_type, asset_id, card_id, slot, version, assertion_hash,
           snapshot_json, action, reason, created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?)
        """,
        (
            asset_type,
            asset_id,
            card_id,
            slot,
            int(version) if version is not None else None,
            assertion_hash,
            json.dumps(snapshot or {}, ensure_ascii=False),
            action,
            reason,
            _now_iso(),
        ),
    )
    if commit:
        conn.commit()
    return int(cur.lastrowid or 0)


def find_disposition(
    conn: sqlite3.Connection,
    *,
    card_id: str,
    slot: str,
    asset_id: str,
    action: str,
    assertion_hash: str | None = None,
) -> dict | None:
    """查同一断言下某资产是否已处置过（幂等去重，规则 7）。"""
    sql = (
        "SELECT * FROM reconcile_audit "
        "WHERE card_id=? AND slot=? AND asset_id=? AND action=?"
    )
    params: list = [card_id, slot, asset_id, action]
    if assertion_hash is not None:
        sql += " AND assertion_hash=?"
        params.append(assertion_hash)
    sql += " ORDER BY id LIMIT 1"
    row = conn.execute(sql, tuple(params)).fetchone()
    return dict(row) if row is not None else None


def list_audit(
    conn: sqlite3.Connection,
    *,
    card_id: str | None = None,
    action: str | None = None,
    limit: int = 100,
) -> list[dict]:
    """审计列表（最新在前；排障 / 测试用）。"""
    sql = "SELECT * FROM reconcile_audit"
    where: list[str] = []
    params: list = []
    if card_id:
        where.append("card_id=?")
        params.append(card_id)
    if action:
        where.append("action=?")
        params.append(action)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, int(limit)))
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(r) for r in rows]
