"""operations/routing_inbox.py：三平面分流兜底队列的操作层（v0.3 S1，2026-11-14）。

三段式（照 operations/health.py、operations/config.py 样板）：
1. 操作函数返回协议无关的信息超集（OperationResult）
2. 投影函数把超集裁成各入口的历史契约形态
3. HTTP / MCP 入口层只做协议翻译

承接入口：
======================================  ==========================
HTTP GET  /v1/admin/inbox                list_inbox + http_payload
HTTP POST /v1/admin/inbox/{id}/route     resolve_inbox(routed)
HTTP POST /v1/admin/inbox/{id}/discard   resolve_inbox(discarded)
======================================  ==========================

为什么需要这一层：分流兜底是「不丢」的最后一道闸，处理动作要可审计
（谁在什么时候把它归到哪儿）——DAO 只记结果，操作层负责参数校验与错误码。

2.1 F-4（WP3，2026-11-25）：两个 PENDING 必须分开
------------------------------------------------
- ``PENDING_ROUTE``（pending_kind='route'）：**判不了该去哪**（分类失败）→
  人工分类队列（本模块 ``list_pending_route`` / ``resolve_route`` /
  ``count_pending_route``，WebUI 新页）；
- ``PENDING_EVIDENCE`` / 既有低置信兜底队列（pending_kind 为 NULL 或其它）：
  知道该去哪但证据不够 → 既有 ``list_inbox``。

两个队列**互不可见**：``list_inbox`` 排除 pending_kind='route' 的行，
``resolve_inbox`` 拒绝收尾 route 类条目（必须走 ``resolve_route``），反之亦然。
队列过滤 SQL 直接写在操作层（照 operations/review.py 的 D-30 先例——
routing_inbox_dao 属 WP1 冻结面，WP3 不扩 DAO 接口）。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from sgme.data import routing_inbox_dao as dao
from sgme.operations.errors import ERR_INVALID_ARGS, ERR_NOT_FOUND, OperationResult

#: PENDING_ROUTE 停靠类别（routing_inbox.pending_kind；F-4 人工分类队列唯一标记）
PENDING_KIND_ROUTE: str = "route"


def _utc_now() -> str:
    """UTC ISO 8601（与 data 层同格式；resolve_route 落 resolved_at 用）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_limit(limit: Any) -> int:
    """limit 归一：1..500，缺省 50；非法抛 ValueError（由调用方转 ERR_INVALID_ARGS）。"""
    try:
        value = int(limit if limit is not None else 50)
    except (TypeError, ValueError):
        raise ValueError("limit 必须为正整数")
    if value <= 0:
        raise ValueError("limit 必须为正整数")
    return min(value, 500)


def _parse_offset(offset: Any) -> int:
    try:
        value = int(offset if offset is not None else 0)
    except (TypeError, ValueError):
        raise ValueError("offset 必须为非负整数")
    if value < 0:
        raise ValueError("offset 必须为非负整数")
    return value


def list_inbox(
    mem_conn: sqlite3.Connection,
    *,
    status: str = "pending",
    limit: Any = 50,
    offset: Any = 0,
) -> OperationResult:
    """列待归类单元（既有低置信兜底队列）。

    2.1 F-4：**排除** pending_kind='route' 的行——那是人工分类队列（PENDING_ROUTE）
    的条目，与本队列互不可见，混进来会把「判据问题」和「置信度问题」两种案件
    塞满同一个审核面。过滤 SQL 直接写在操作层（review.py D-30 先例）。
    """
    if status not in dao.ALLOWED_STATUS:
        return OperationResult.fail(
            ERR_INVALID_ARGS,
            f"非法 status: {status}（可用: {list(dao.ALLOWED_STATUS)}）",
        )
    try:
        lim = _parse_limit(limit)
        off = _parse_offset(offset)
    except ValueError as e:
        return OperationResult.fail(ERR_INVALID_ARGS, str(e))
    rows = mem_conn.execute(
        "SELECT * FROM routing_inbox WHERE status = ? "
        "AND COALESCE(pending_kind, '') != ? "
        "ORDER BY created_at ASC, inbox_id ASC LIMIT ? OFFSET ?",
        (status, PENDING_KIND_ROUTE, lim, off),
    ).fetchall()
    items = [dict(r) for r in rows]
    total = mem_conn.execute(
        "SELECT COUNT(*) FROM routing_inbox WHERE status = ? "
        "AND COALESCE(pending_kind, '') != ?",
        (status, PENDING_KIND_ROUTE),
    ).fetchone()[0]
    return OperationResult.succeed({
        "items": items,
        "count": len(items),
        "total": int(total),
        "by_status": dao.count_all(mem_conn),
        "status": status,
        "limit": lim,
        "offset": off,
    })


def resolve_inbox(
    mem_conn: sqlite3.Connection,
    inbox_id: Any,
    *,
    action: str,
    routed_to: str | None = None,
    resolved_by: str | None = None,
) -> OperationResult:
    """收尾一条待归类单元。action：routed / discarded。

    routed 必须给 routed_to（落到哪儿），否则无从溯源——这是硬校验。
    """
    try:
        iid = int(inbox_id)
    except (TypeError, ValueError):
        return OperationResult.fail(ERR_INVALID_ARGS, "inbox_id 必须为整数")
    if action not in ("routed", "discarded"):
        return OperationResult.fail(
            ERR_INVALID_ARGS, "action 只能是 routed 或 discarded"
        )
    if action == "routed" and not (routed_to or "").strip():
        return OperationResult.fail(ERR_INVALID_ARGS, "routed 必须提供 routed_to")
    row = dao.get(mem_conn, iid)
    if row is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"inbox 记录不存在: {iid}")
    # 2.1 F-4：route 类条目不在本队列收尾（互不可见）——必须走 resolve_route，
    # 让人工分类动作在独立队列留痕，避免两个审核面的审计流水互相污染。
    if (row.get("pending_kind") or "") == PENDING_KIND_ROUTE:
        return OperationResult.fail(
            ERR_INVALID_ARGS,
            "该条目属于 PENDING_ROUTE 人工分类队列，请走 resolve_route 收尾",
        )
    ok = dao.resolve(
        mem_conn, iid,
        status=action,
        routed_to=(routed_to or "").strip() or None,
        resolved_by=resolved_by,
    )
    if not ok:
        return OperationResult.fail(
            ERR_INVALID_ARGS,
            f"inbox 记录已处理（当前 status={row.get('status')}），不重复收尾",
        )
    return OperationResult.succeed({
        "inbox_id": iid,
        "status": action,
        "routed_to": (routed_to or "").strip() or None,
        "before_status": row.get("status"),
    })


def inbox_stats(mem_conn: sqlite3.Connection) -> OperationResult:
    """分组计数（health / 看板取数用）。"""
    return OperationResult.succeed({"by_status": dao.count_all(mem_conn)})


# ---------- 2.1 F-4：PENDING_ROUTE 人工分类队列（WP3） ----------
#
# decide_route（engine/route_rules.py）判不了该去哪的候选信息落 routing_inbox
# （pending_kind='route'），在本队列等人工分类。与既有低置信兜底队列互不可见。


def create_pending_route(
    conn: sqlite3.Connection,
    *,
    source_ref: str,
    source_type: str,
    content: str,
    route_reason: str | None = None,
    route_guess: str | None = None,
    confidence: float | None = None,
    reviewer_hint: str | None = None,
) -> int | None:
    """写入一条 PENDING_ROUTE 条目（pending_kind='route'，F-4 人工分类队列）。

    写链（L2 判定失败/ideas 等）用它入队：复用既有行字段（route_guess=判不了的
    候选落点、confidence=判定置信度、reason=人工可读原因），另落
    pending_kind='route' + route_reason（机器可读英文短语）。

    幂等沿用 DAO 口径（同源同前缀 pending 只留一条）——通过 ``dao.create`` 后
    补 UPDATE 两列实现（DAO 接口属 WP1 冻结面，WP3 不扩签名）。

    Returns:
        inbox_id；内容为空 / source_ref 为空返回 None（照 dao.create 口径）。
    """
    inbox_id = dao.create(
        conn,
        source_ref=source_ref,
        source_type=source_type,
        content=content,
        route_guess=route_guess,
        confidence=confidence if confidence is not None else 0.0,
        reason=reviewer_hint or route_reason,
    )
    if inbox_id is None:
        return None
    conn.execute(
        "UPDATE routing_inbox SET pending_kind=?, route_reason=? "
        "WHERE inbox_id=? AND status='pending'",
        (PENDING_KIND_ROUTE, route_reason, int(inbox_id)),
    )
    conn.commit()
    return inbox_id


def list_pending_route(
    mem_conn: sqlite3.Connection,
    limit: Any = 50,
    offset: Any = 0,
) -> OperationResult:
    """PENDING_ROUTE 人工分类队列分页列表（created_at 升序先来先处理）。

    只返回 pending_kind='route' 且 status='pending' 的行——证据队列（既有
    list_inbox）与本队列互不可见（F-4）。
    """
    try:
        lim = _parse_limit(limit)
        off = _parse_offset(offset)
    except ValueError as e:
        return OperationResult.fail(ERR_INVALID_ARGS, str(e))
    rows = mem_conn.execute(
        "SELECT * FROM routing_inbox WHERE status='pending' AND pending_kind=? "
        "ORDER BY created_at ASC, inbox_id ASC LIMIT ? OFFSET ?",
        (PENDING_KIND_ROUTE, lim, off),
    ).fetchall()
    items = [dict(r) for r in rows]
    return OperationResult.succeed({
        "items": items,
        "count": len(items),
        "total": count_pending_route(mem_conn),
        "limit": lim,
        "offset": off,
    })


def resolve_route(
    mem_conn: sqlite3.Connection,
    entry_id: Any,
    resolved_to: str | None,
    reviewer: str | None = None,
) -> OperationResult:
    """人工收尾一条 PENDING_ROUTE：判定落点（route 六值或人工指定去向）。

    - ``resolved_to`` 必填（人工分类不留落点等于没分类，硬校验照 resolve_inbox）；
    - 仅 pending_kind='route' 且 status='pending' 可收尾；已处理/不属于本队列
      分别回 ERR_INVALID_ARGS / ERR_NOT_FOUND；
    - 处理动作留痕：resolved_at / resolved_by（reviewer）永久保留，可溯源。

    Returns:
        ``{entry_id, status, resolved_to, before_status}``。
    """
    try:
        eid = int(entry_id)
    except (TypeError, ValueError):
        return OperationResult.fail(ERR_INVALID_ARGS, "entry_id 必须为整数")
    target = (resolved_to or "").strip()
    if not target:
        return OperationResult.fail(ERR_INVALID_ARGS, "resolved_to 必填（人工判定的落点）")
    row = dao.get(mem_conn, eid)
    if row is None or (row.get("pending_kind") or "") != PENDING_KIND_ROUTE:
        # 不属于本队列（含 pending_kind 为空的旧兜底条目）→ 对本队列而言即不存在
        # （F-4 互不可见的另一面：本队列也看不见证据队列的条目）
        return OperationResult.fail(ERR_NOT_FOUND, f"PENDING_ROUTE 条目不存在: {eid}")
    cur = mem_conn.execute(
        "UPDATE routing_inbox SET status='routed', routed_to=?, resolved_at=?, "
        "resolved_by=? WHERE inbox_id=? AND status='pending' AND pending_kind=?",
        (target, _utc_now(), reviewer, eid, PENDING_KIND_ROUTE),
    )
    mem_conn.commit()
    if cur.rowcount == 0:
        return OperationResult.fail(
            ERR_INVALID_ARGS,
            f"条目已处理（当前 status={row.get('status')}），不重复收尾",
        )
    return OperationResult.succeed({
        "entry_id": eid,
        "status": "routed",
        "resolved_to": target,
        "before_status": row.get("status"),
    })


def count_pending_route(mem_conn: sqlite3.Connection) -> int:
    """PENDING_ROUTE 队列计数（health / 看板 / 体检告警用）。"""
    row = mem_conn.execute(
        "SELECT COUNT(*) FROM routing_inbox WHERE status='pending' AND pending_kind=?",
        (PENDING_KIND_ROUTE,),
    ).fetchone()
    return int(row[0]) if row else 0


def http_payload(data: dict[str, Any]) -> dict[str, Any]:
    """HTTP 形态：操作层信息超集即响应体（与 v0.7 三段式一致，恒等投影）。"""
    return data
