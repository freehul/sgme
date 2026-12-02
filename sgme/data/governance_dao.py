# -*- coding: utf-8 -*-
"""sgme/data/governance_dao.py：四模块治理台账（T-476，SGME 设计总纲 §10.13）。

三张表的分工：

- ``audit_log``：所有「会改变线上状态」的操作写 before/after 快照。
  审计是回滚的依据，不是日志的副产品——没有 before 快照不许执行破坏性动作。
- ``migration_log``：批量迁移的通用台账（asset_type / old_state / new_state /
  batch_id），按 batch_id 可整批回退。
- ``route_migration_log``：2.1 既有窄表，保留为**兼容镜像**（旧回滚脚本与旧
  测试仍读它）；新写入统一走 ``record_route_migration`` 双写，通用表为主口径。

纪律：治理台账是审计面，失败只 log warning、返回 False，绝不阻塞主链。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("sgme.data.governance_dao")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_text(value: Any) -> str | None:
    """快照 → TEXT：dict/list 转 JSON；字符串原样保留（调用方已带 JSON）。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_value(raw: Any) -> Any:
    """TEXT → 结构化值；坏 JSON / 非字符串原样返回（读侧容错，不抛）。"""
    if raw is None or not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (name,)
    ).fetchone()
    return row is not None


def record_audit(
    conn: sqlite3.Connection | None,
    *,
    asset_type: str,
    asset_id: str,
    action: str,
    actor: str | None = None,
    before: Any = None,
    after: Any = None,
    ts: str | None = None,
    commit: bool = True,
) -> bool:
    """写一条统一审计。失败不抛（审计面不阻塞主链），返回是否落库。"""
    if conn is None:
        return False
    asset_type = str(asset_type or "").strip()
    asset_id = str(asset_id or "").strip()
    action = str(action or "").strip()
    if not asset_type or not asset_id or not action:
        logger.warning("audit_log: asset_type/asset_id/action 为空，跳过")
        return False
    try:
        conn.execute(
            "INSERT INTO audit_log"
            " (asset_type, asset_id, action, actor, before_json, after_json, ts)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                asset_type, asset_id, action, actor,
                _json_text(before), _json_text(after), ts or _now_iso(),
            ),
        )
        if commit:
            conn.commit()
        return True
    except sqlite3.Error:
        logger.warning("audit_log: 审计写入失败（不阻塞主链）", exc_info=True)
        return False


def record_migration(
    conn: sqlite3.Connection | None,
    *,
    asset_type: str,
    asset_id: str,
    old_state: Any,
    new_state: Any,
    batch_id: str,
    reason: str | None = None,
    ts: str | None = None,
    commit: bool = True,
) -> bool:
    """写一条通用迁移台账（batch_id + 前/后状态快照）。失败不抛。"""
    if conn is None:
        return False
    asset_type = str(asset_type or "").strip()
    asset_id = str(asset_id or "").strip()
    batch_id = str(batch_id or "").strip()
    if not asset_type or not asset_id or not batch_id:
        logger.warning("migration_log: asset_type/asset_id/batch_id 为空，跳过")
        return False
    try:
        conn.execute(
            "INSERT INTO migration_log"
            " (asset_type, asset_id, old_state, new_state, batch_id, reason, ts)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                asset_type, asset_id, _json_text(old_state), _json_text(new_state),
                batch_id, reason, ts or _now_iso(),
            ),
        )
        if commit:
            conn.commit()
        return True
    except sqlite3.Error:
        logger.warning("migration_log: 迁移台账写入失败（不阻塞主链）", exc_info=True)
        return False


def record_route_migration(
    conn: sqlite3.Connection,
    *,
    memory_id: str,
    old_route: str | None,
    new_route: str | None,
    old_dims: Any,
    batch_id: str,
    reason: str | None = None,
    ts: str | None = None,
    commit: bool = True,
) -> bool:
    """route 批量迁移：写通用 ``migration_log`` + 兼容镜像 ``route_migration_log``。

    通用表是主口径（§10.13）；窄表保留到旧回滚执行器下线。写入在调用方事务内
    完成时传 ``commit=False``（迁移脚本需整体 ROLLBACK 语义）。
    """
    ts = ts or _now_iso()
    ok = record_migration(
        conn,
        asset_type="memory",
        asset_id=memory_id,
        old_state={"route": old_route, "dimensions": old_dims},
        new_state={"route": new_route},
        batch_id=batch_id,
        reason=reason,
        ts=ts,
        commit=False,
    )
    if _table_exists(conn, "route_migration_log"):
        try:
            old_dims_text = (
                old_dims if isinstance(old_dims, str)
                else json.dumps(old_dims, ensure_ascii=False)
            )
            conn.execute(
                "INSERT INTO route_migration_log"
                " (memory_id, old_route, new_route, old_dims, batch_id, reason, ts)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    memory_id, old_route, new_route,
                    old_dims_text,
                    batch_id, reason, ts,
                ),
            )
        except sqlite3.Error:
            logger.warning(
                "route_migration_log: 兼容镜像写入失败（通用表已写）", exc_info=True
            )
    if commit:
        conn.commit()
    return ok


def list_audit(
    conn: sqlite3.Connection | None,
    *,
    asset_type: str | None = None,
    asset_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """按资产读审计（ts 倒序）；before/after 解析为结构化值。"""
    if conn is None:
        return []
    conds: list[str] = []
    params: list[Any] = []
    if asset_type:
        conds.append("asset_type=?")
        params.append(asset_type)
    if asset_id:
        conds.append("asset_id=?")
        params.append(asset_id)
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    rows = conn.execute(
        f"SELECT id, asset_type, asset_id, action, actor, before_json, after_json, ts"
        f" FROM audit_log{where} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
        (*params, max(1, int(limit)), max(0, int(offset))),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["before"] = _json_value(item.pop("before_json", None))
        item["after"] = _json_value(item.pop("after_json", None))
        out.append(item)
    return out


def list_migrations(
    conn: sqlite3.Connection | None,
    *,
    asset_type: str | None = None,
    asset_id: str | None = None,
    batch_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """按资产/批次读迁移台账（ts 倒序）；状态快照解析为结构化值。"""
    if conn is None:
        return []
    conds: list[str] = []
    params: list[Any] = []
    if asset_type:
        conds.append("asset_type=?")
        params.append(asset_type)
    if asset_id:
        conds.append("asset_id=?")
        params.append(asset_id)
    if batch_id:
        conds.append("batch_id=?")
        params.append(batch_id)
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    rows = conn.execute(
        f"SELECT id, asset_type, asset_id, old_state, new_state, batch_id, reason, ts"
        f" FROM migration_log{where} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
        (*params, max(1, int(limit)), max(0, int(offset))),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["old_state"] = _json_value(item.pop("old_state", None))
        item["new_state"] = _json_value(item.pop("new_state", None))
        out.append(item)
    return out


def count_audit(conn: sqlite3.Connection | None) -> int:
    if conn is None:
        return 0
    return int(conn.execute("SELECT COUNT(*) AS n FROM audit_log").fetchone()["n"])


def count_migrations(conn: sqlite3.Connection | None) -> int:
    if conn is None:
        return 0
    return int(conn.execute("SELECT COUNT(*) AS n FROM migration_log").fetchone()["n"])
