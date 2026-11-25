# -*- coding: utf-8 -*-
"""operations/timeline.py：时间线视图操作层（2.1 方案 §7.4 / 附录 E-4 / §9，WP6）。

三段式（照 operations/routing_inbox.py 样板）：
1. 操作函数返回协议无关的信息超集（OperationResult）
2. HTTP / MCP 入口层只做协议翻译（``GET /v1/timeline`` 挂 routes_memory.py）

口径要点：
- ``scope`` 合法值 ``user / agent / project``（非法 → ``ERR_INVALID_ARGS``）；
- ``scope='agent'`` 时 ``owner_role_id`` **必填**（§9 / 附录 E-4：不返回空列表
  装作没数据——缺归属参数是调用方错误，明确报 ``ERR_INVALID_ARGS``，
  HTTP 入口层另做 422 预检，见 routes_memory.py 注释）；
- ``scope='user' / 'project'`` 时忽略 ``owner_role_id``（归属过滤只对 agent 视角生效）；
- ``occurred_precision='approx'`` 的条目展示字段加 ``occurred_display="约 YYYY"``
  （取 occurred_range 起点年；P-4：排序由 sort key 保证，展示不裸读 occurred_at
  当精确值——区间起点年是人可读的诚实形态）。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from sgme.data import timeline_dao
from sgme.operations.errors import ERR_INVALID_ARGS, OperationResult

#: scope 合法取值（§7.4 / 附录 E-4）
VALID_SCOPES: tuple[str, ...] = ("user", "agent", "project")

#: 分页钳制
LIMIT_DEFAULT: int = 100
LIMIT_MAX: int = 1000


def _parse_int(value: Any, default: int, *, name: str, lo: int, hi: int | None) -> int:
    """limit/offset 归一：非法抛 ValueError（由调用方转 ERR_INVALID_ARGS）。"""
    if value is None or value == "":
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须为整数: {value!r}") from None
    if num < lo:
        raise ValueError(f"{name} 必须 ≥ {lo}")
    if hi is not None and num > hi:
        raise ValueError(f"{name} 必须 ≤ {hi}")
    return num


def _approx_display(item: dict[str, Any]) -> str | None:
    """approx 条目的展示时间："约 YYYY"（取 occurred_range 起点年；P-4）。

    occurred_range 缺失/形态异常时回落 occurred_at 前四位（同为年粒度展示，
    仍不裸当精确值）；两者都取不到 → None（不编造）。
    """
    rng = str(item.get("occurred_range") or "").strip()
    if ".." in rng:
        start = rng.split("..", 1)[0].strip()
        if start.isdigit():
            return f"约 {start}"
    occurred = str(item.get("occurred_at") or "")
    if len(occurred) >= 4 and occurred[:4].isdigit():
        return f"约 {occurred[:4]}"
    return None


def list_timeline(
    mem_conn: sqlite3.Connection,
    wiki_conn: sqlite3.Connection | None,
    *,
    scope: str,
    owner_role_id: str | None = None,
    from_ts: str | None = None,
    to_ts: str | None = None,
    limit: Any = LIMIT_DEFAULT,
    offset: Any = 0,
) -> OperationResult:
    """时间线视图（记忆侧 + wiki 侧归并；§7.4 排序与 NULL 末尾规范）。

    Args:
        mem_conn: memory.db 连接。
        wiki_conn: wiki.db 连接（None = wiki 模块未启用，wiki 侧回空）。
        scope: user / agent / project（非法 → ERR_INVALID_ARGS）。
        owner_role_id: scope='agent' 时必填（缺 → ERR_INVALID_ARGS）；
            其余 scope 忽略。
        from_ts / to_ts: occurred_at 闭区间（ISO8601）。
        limit / offset: 分页（limit 1..1000 默认 100；offset ≥ 0）。

    Returns:
        成功 ``{events, count, total, scope, owner_role_id, limit, offset}``；
        失败 ``ERR_INVALID_ARGS``（scope 非法 / agent 缺归属 / 分页参数非法）。
    """
    scope = str(scope or "").strip()
    if scope not in VALID_SCOPES:
        return OperationResult.fail(
            ERR_INVALID_ARGS,
            f"非法 scope: {scope!r}（可用: {list(VALID_SCOPES)}）",
        )
    effective_owner = str(owner_role_id).strip() if owner_role_id else ""
    if scope == "agent" and not effective_owner:
        # §9 / E-4：agent 视角必须显式给归属，绝不返回空列表装作没数据
        return OperationResult.fail(
            ERR_INVALID_ARGS,
            "scope=agent 时 owner_role_id 必填（角色基线只返回该角色的条目）",
        )
    if scope != "agent":
        effective_owner = ""  # user / project 视角忽略归属参数

    try:
        lim = _parse_int(limit, LIMIT_DEFAULT, name="limit", lo=1, hi=LIMIT_MAX)
        off = _parse_int(offset, 0, name="offset", lo=0, hi=None)
    except ValueError as e:
        return OperationResult.fail(ERR_INVALID_ARGS, str(e))

    events = timeline_dao.list_events(
        mem_conn,
        scope=scope,
        owner_role_id=effective_owner or None,
        from_ts=from_ts,
        to_ts=to_ts,
        limit=lim,
        offset=off,
        wiki_conn=wiki_conn,
    )
    total = timeline_dao.count_events(
        mem_conn,
        scope=scope,
        owner_role_id=effective_owner or None,
        from_ts=from_ts,
        to_ts=to_ts,
        wiki_conn=wiki_conn,
    )

    # P-4：approx 条目加 occurred_display（"约 YYYY"，取区间起点年）
    for item in events:
        if item.get("occurred_precision") == "approx":
            display = _approx_display(item)
            if display:
                item["occurred_display"] = display

    return OperationResult.succeed({
        "events": events,
        "count": len(events),
        "total": total,
        "scope": scope,
        "owner_role_id": effective_owner or None,
        "limit": lim,
        "offset": off,
    })


__all__ = [
    "LIMIT_DEFAULT",
    "LIMIT_MAX",
    "VALID_SCOPES",
    "list_timeline",
]
