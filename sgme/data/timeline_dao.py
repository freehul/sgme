# -*- coding: utf-8 -*-
"""sgme/data/timeline_dao.py：时间线视图读侧 DAO（2.1 方案 §7.4 / 附录 E-4，WP6）。

定位
----
把「记忆侧事件」与「wiki 侧事件」合成一条按事件发生时刻排序的时间线，
供 ``sgme/operations/timeline.py`` 与 ``GET /v1/timeline`` 消费。

口径（§7.4 规范）
----------------
1. **记忆侧事件**：``memories`` 表中 ``route`` 归一后仍属 memory（即
   ``COALESCE(route,'memory') NOT IN (skill/wiki/project/discard/constraint/
   skill_candidate/wiki_candidate)``，与 ``enum_alias.route_effective`` 语义等价，
   但过滤下沉 SQL 层避免逐行回 Python）且 ``status='active'``；
2. **排序键 = (occurred_at, seq)** 升序；``occurred_at IS NULL`` 的条目**恒排末尾**
   并标 ``time_unknown=true``（时间不明不参与时序，绝不编造）；
3. **wiki 侧事件**：``wiki_pages.occurred_at``（W3=stated 会话时间；
   W1/W2/W4=ingested），``time_kind`` 透传给调用方区分；
4. **分页在 SQL 层做**：每侧只取 ``offset + limit`` 条（双向归并分页的正确性
   论证：全局排名 < offset+limit 的条目，其侧内排名必然 < offset+limit，故两侧
   各取前 offset+limit 条再归并即可无损还原全局窗口）；``count_events`` 用
   SQL COUNT 给 total。索引 ``idx_mem_timeline`` / ``idx_wiki_occurred`` 新库已建，
   老库无索引也能跑（只是全表排序，量级在单人库下可接受）。

分层纪律：SQL 只在本层；scope/owner 过滤语义也定在本层（附录 E-4）——
``scope='agent'`` 时 wiki 侧无归属列，不参与该视角（角色基线只看自己的记忆流）。
"""
from __future__ import annotations

import sqlite3
from typing import Any

# ---------- 常量 ----------

#: 记忆侧排除的 route 原始值 —— 与 enum_alias.route_effective 归一后
#: 「非 memory」的取值集合等价（含 2.0 存量别名 skill_candidate / wiki_candidate）。
#: 写在 SQL 常量里避免逐行回 Python 归一（架构 v1.1 读路径性能口径）。
_EXCLUDED_ROUTES: tuple[str, ...] = (
    "skill",
    "wiki",
    "project",
    "discard",
    "constraint",
    "skill_candidate",
    "wiki_candidate",
)

#: 记忆正文截断长度（§7.4：时间线条目只给摘要，不回传全文）
CONTENT_SNIPPET_CHARS: int = 200

#: 归一后的 route 排除占位 SQL 片段
_ROUTE_FILTER_SQL = (
    "COALESCE(route,'memory') NOT IN "
    "(" + ",".join("?" for _ in _EXCLUDED_ROUTES) + ")"
)

#: wiki 事件 SQL（老库缺 occurred_at/time_kind 列时由调用方捕获 OperationalError 兜底）
_WIKI_SELECT_SQL = (
    "SELECT page_id, title, occurred_at, time_kind FROM wiki_pages "
    "WHERE COALESCE(status,'active')='active'"
)


def _is_unknown_time(occurred_at: str | None) -> bool:
    """occurred_at 为 NULL / 空串视为时间不明（§7.4：排末尾 + time_unknown=true）。"""
    return occurred_at is None or str(occurred_at).strip() == ""


def _memory_conditions(
    scope: str | None,
    owner_role_id: str | None,
    from_ts: str | None,
    to_ts: str | None,
) -> tuple[list[str], list[Any]]:
    """记忆侧 WHERE 条件与参数（附录 E-4 作用域视角口径）。

    - scope='user'：存量记忆 scope 为 NULL 按 user 处理（COALESCE 兜底）；
    - scope='project'：精确匹配 scope='project'；
    - scope='agent'：``COALESCE(scope,'agent')='agent' AND owner_role_id=?``
      （角色基线只看该角色的行——越权行不可见，§9）。
    """
    conds: list[str] = [_ROUTE_FILTER_SQL, "status='active'"]
    params: list[Any] = list(_EXCLUDED_ROUTES)
    if scope == "user":
        conds.append("COALESCE(scope,'user')='user'")
    elif scope == "project":
        conds.append("scope='project'")
    elif scope == "agent":
        conds.append("COALESCE(scope,'agent')='agent'")
        conds.append("owner_role_id=?")
        params.append(owner_role_id)
    if from_ts:
        conds.append("occurred_at>=?")
        params.append(from_ts)
    if to_ts:
        conds.append("occurred_at<=?")
        params.append(to_ts)
    return conds, params


def _wiki_conditions(
    from_ts: str | None, to_ts: str | None
) -> tuple[list[str], list[Any]]:
    """wiki 侧 WHERE 附加条件（时间窗；wiki 无 scope/owner 列，不做归属过滤）。"""
    conds: list[str] = []
    params: list[Any] = []
    if from_ts:
        conds.append("occurred_at>=?")
        params.append(from_ts)
    if to_ts:
        conds.append("occurred_at<=?")
        params.append(to_ts)
    return conds, params


def _fetch_wiki_rows(
    wiki_conn: sqlite3.Connection | None,
    where_extra: list[str],
    params: list[Any],
    fetch_n: int,
) -> list[dict[str, Any]]:
    """wiki 侧取数：wiki 模块未挂载 / 老库缺列 → 空列表兜底（时间线不能因 wiki 炸）。"""
    if wiki_conn is None:
        return []
    sql = _WIKI_SELECT_SQL
    if where_extra:
        sql += " AND " + " AND ".join(where_extra)
    # 时间不明恒排末尾（§7.4）：(occurred_at IS NULL) 作首排序键
    sql += " ORDER BY (occurred_at IS NULL OR occurred_at='') ASC, occurred_at ASC, page_id ASC"
    sql += " LIMIT ?"
    try:
        rows = wiki_conn.execute(sql, [*params, fetch_n]).fetchall()
    except sqlite3.OperationalError:
        # 老库 wiki_pages 尚未补 2.1 六列（occurred_at/time_kind）→ wiki 侧回空
        return []
    return [dict(r) for r in rows]


def _normalize_memory_row(row: sqlite3.Row) -> dict[str, Any]:
    """记忆行 → 时间线条目（§7.4 字段口径；content 截断 ≤200 字符）。"""
    item = dict(row)
    item["content"] = (item.get("content") or "")[:CONTENT_SNIPPET_CHARS]
    item["time_unknown"] = _is_unknown_time(item.get("occurred_at"))
    item["source"] = "memory"
    return item


def _normalize_wiki_row(item: dict[str, Any]) -> dict[str, Any]:
    """wiki 行 → 时间线条目（{page_id, title, occurred_at, time_kind} + time_unknown）。"""
    item["time_unknown"] = _is_unknown_time(item.get("occurred_at"))
    item["source"] = "wiki"
    return item


def _merge_sort_key(item: dict[str, Any]) -> tuple[int, str, int, str]:
    """归并排序键：时间不明恒排最后；有时间的按 (occurred_at, seq) 升序。

    seq 缺失（wiki 侧无该列 / 记忆侧 NULL）按 -1 兜底，不参与时间判序。
    """
    occurred = item.get("occurred_at")
    unknown = 1 if _is_unknown_time(occurred) else 0
    seq = item.get("seq")
    try:
        seq_val = int(seq) if seq is not None else -1
    except (TypeError, ValueError):
        seq_val = -1
    rid = str(item.get("memory_id") or item.get("page_id") or "")
    return (unknown, str(occurred or ""), seq_val, rid)


def list_events(
    conn: sqlite3.Connection,
    *,
    scope: str,
    owner_role_id: str | None = None,
    from_ts: str | None = None,
    to_ts: str | None = None,
    limit: int = 100,
    offset: int = 0,
    wiki_conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """取时间线一页（记忆侧 + wiki 侧归并，§7.4 排序与 NULL 末尾规范）。

    Args:
        conn: memory.db 连接（memories 表）。
        scope: user / agent / project（合法性由 operations 层校验）。
        owner_role_id: scope='agent' 时的角色归属过滤（其余 scope 忽略）。
        from_ts / to_ts: occurred_at 闭区间（ISO8601 字典序比较）。
        limit: 页大小（1..1000，越界钳制）。
        offset: 页偏移（≥0）。
        wiki_conn: wiki.db 连接（None = wiki 模块未启用，wiki 侧回空）。

    Returns:
        条目列表（≤ limit 条）。记忆侧条目字段：
        ``{memory_id, content(≤200), occurred_at, stated_at, seq,
        occurred_precision, occurred_range, type_axis, scope, owner_role_id,
        time_unknown, source}``；wiki 侧条目字段：
        ``{page_id, title, occurred_at, time_kind, time_unknown, source}``。
    """
    lim = max(1, min(int(limit), 1000))
    off = max(0, int(offset))
    fetch_n = off + lim  # 双向归并分页：每侧取前 offset+limit 条（见模块 docstring 论证）

    # ---- 记忆侧（SQL 层过滤 + 排序 + 截断）----
    conds, params = _memory_conditions(scope, owner_role_id, from_ts, to_ts)
    mem_sql = (
        "SELECT memory_id, SUBSTR(content,1,?) AS content, occurred_at, stated_at, seq, "
        "occurred_precision, occurred_range, type_axis, scope, owner_role_id "
        "FROM memories WHERE " + " AND ".join(conds) +
        " ORDER BY (occurred_at IS NULL OR occurred_at='') ASC, occurred_at ASC, "
        "COALESCE(seq,-1) ASC, memory_id ASC LIMIT ?"
    )
    mem_rows = conn.execute(mem_sql, [CONTENT_SNIPPET_CHARS, *params, fetch_n]).fetchall()
    events: list[dict[str, Any]] = [
        _normalize_memory_row(r) for r in mem_rows
    ]

    # ---- wiki 侧（scope='agent' 不参与：wiki 无归属列，角色基线只看自己的记忆流）----
    if scope != "agent":
        w_conds, w_params = _wiki_conditions(from_ts, to_ts)
        for row in _fetch_wiki_rows(wiki_conn, w_conds, w_params, fetch_n):
            events.append(_normalize_wiki_row(row))

    # ---- 归并：排序（时间不明恒排末尾）→ 切全局窗口 [offset, offset+limit) ----
    events.sort(key=_merge_sort_key)
    return events[off : off + lim]


def count_events(
    conn: sqlite3.Connection,
    *,
    scope: str,
    owner_role_id: str | None = None,
    from_ts: str | None = None,
    to_ts: str | None = None,
    wiki_conn: sqlite3.Connection | None = None,
) -> int:
    """时间线条目总数（记忆侧 + wiki 侧；过滤口径与 ``list_events`` 完全一致）。"""
    conds, params = _memory_conditions(scope, owner_role_id, from_ts, to_ts)
    total = int(
        conn.execute(
            f"SELECT COUNT(*) FROM memories WHERE {' AND '.join(conds)}", params
        ).fetchone()[0]
    )
    if scope != "agent":
        w_conds, w_params = _wiki_conditions(from_ts, to_ts)
        if wiki_conn is not None:
            sql = "SELECT COUNT(*) FROM wiki_pages WHERE COALESCE(status,'active')='active'"
            if w_conds:
                sql += " AND " + " AND ".join(w_conds)
            try:
                total += int(wiki_conn.execute(sql, w_params).fetchone()[0])
            except sqlite3.OperationalError:
                pass  # 老库缺列 → wiki 侧计 0
    return total


__all__ = [
    "CONTENT_SNIPPET_CHARS",
    "count_events",
    "list_events",
]
