"""server/routes_review.py：待审记忆队列端点（D-30 / T-318 后端）。

业务实现全部在 ``sgme.operations.review``，本文件只做协议翻译
（分层约定：入口层只取依赖 → 调 operation → run_operation 统一翻错误码）。

端点：
    GET  /v1/admin/review/pending            待审列表（needs_review=1）
    POST /v1/admin/review/{memory_id}/approve 放行（needs_review=0）
    POST /v1/admin/review/{memory_id}/reject  拒绝（status='rejected'）
    POST /v1/admin/review/batch-reject       批量拒绝（D2，一次请求处理整页）
    POST /v1/admin/review/auto-resolve       手工触发超期自动消化（D21-22：低权/丢弃）

鉴权：全部 Depends(require_agent_key)——与 memory_reject 同档（require_agent_key 同时接受
agent key 与 admin key，故 WebUI 用 admin key 亦可）。待审放行/拒绝属用户裁决，
agent 代用户操作时同样走这里。
"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request

from sgme.server.routes_admin import audit_admin_op
from sgme.operations.review import (
    bulk_discard_quarantine as bulk_discard_quarantine_operation,
    approve as approve_operation,
    auto_resolve_expired as auto_resolve_operation,
    batch_reject as batch_reject_operation,
    discard_quarantine as discard_quarantine_operation,
    list_pending as list_pending_operation,
    list_quarantine as list_quarantine_operation,
    reject as reject_operation,
    restore_quarantine as restore_quarantine_operation,
)
from sgme.server.app import require_admin_key, require_agent_key, run_operation

router = APIRouter()


@router.get("/v1/admin/review/pending")
def list_pending(
    request: Request,
    limit: str | None = None,
    offset: str | None = None,
    dimension: str | None = None,
    _: str = Depends(require_agent_key),
):
    """待审列表（只读）。

    参数一律以 ``str | None`` 收入，解析/校验下沉 operations 层
    （越界或非整数 → 400 ERR_INVALID_ARGS）。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    # HTTP query 一律是 str，operations 层要 int——在此转换（非法值回退默认，
    # 不把 "3" 这类字符串直接喂给 list_pending 的 _parse_limit，否则 400）
    def _int_or(raw: str | None, default: int) -> int:
        try:
            return int(raw) if raw is not None else default
        except (TypeError, ValueError):
            return default

    return run_operation(
        list_pending_operation,
        mem_conn,
        limit=_int_or(limit, 50),
        offset=_int_or(offset, 0),
        dimension=dimension,
    )


@router.post("/v1/admin/review/{memory_id}/approve")
def approve(
    request: Request,
    memory_id: str,
    body: dict | None = None,
    _: str = Depends(require_agent_key),
):
    """放行一条待审记忆（幂等）。

    Body：``note``（可选，追加到 memories.notes）。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    note = (body or {}).get("note")
    return run_operation(approve_operation, mem_conn, memory_id, note=note)


@router.post("/v1/admin/review/{memory_id}/reject")
def reject(
    request: Request,
    memory_id: str,
    body: dict | None = None,
    _: str = Depends(require_agent_key),
):
    """拒绝一条待审记忆（幂等，软删可恢复）。

    Body：``reason``（拒绝理由，写入 reject_reason）。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    reason = (body or {}).get("reason") or ""
    return run_operation(reject_operation, mem_conn, memory_id, reason=reason)


@router.post("/v1/admin/review/batch-reject")
def batch_reject(
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_agent_key),
):
    """批量拒绝待审记忆（D2，2026-11-05）：一次请求拒绝整页，不用循环 N 次单条。

    Body：``memory_ids``（必填，非空数组，≤500 条）、``reason``（可选，空则落默认理由）。

    与单条 reject 同语义（幂等软删、理由非必填）；单条失败不打断整批，
    返回逐条结果 + 汇总计数，前端据此显示「成功 n / 失败 m」。
    鉴权与单条端点同档（require_agent_key，admin key 亦可）。

    Returns：{"results": [{"memory_id", "ok", "error"?}], "rejected": n, "failed": m}
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    b = body or {}
    return run_operation(
        batch_reject_operation,
        mem_conn,
        b.get("memory_ids"),
        reason=b.get("reason"),
    )


@router.post("/v1/admin/review/auto-resolve")
def auto_resolve(
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_agent_key),
):
    """手工触发超期自动消化（D21-22：转低权注入 / 丢弃，**不再保守直存**）。

    Body：
    - ``days``（可选，默认 7）；
    - ``action``（可选，``low_weight`` / ``discard``；缺省读
      ``l3_adjudicate.pending_evidence.expire_action``，出厂默认 low_weight）；
    - ``dry_run``（可选，默认 false；true = 只统计候选条数、不写库）。

    只处置 ``status='active'`` 的超期行（已软删的不再动）。

    梦境每日步骤也会调用本操作（T-519），但受 ``dream.auto_resolve.enabled``
    控制，出厂默认关（关 = 观察态只统计）。鉴权与待审队列其余端点同档。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    b = body or {}
    raw_days = b.get("days", 7)
    try:
        days = int(raw_days)
    except (TypeError, ValueError):
        days = 7
    action = b.get("action")
    if action is not None and not isinstance(action, str):
        action = str(action)
    # dry_run（T-519）：显式 true 时只统计候选条数、不写库——与梦境观察态同一机制，
    # 运维想先看「本该处置多少条」时用。非 bool 输入按常见真值串解析，其余一律 False
    # （默认 False = 与改造前行为完全一致）。
    raw_dry = b.get("dry_run", False)
    if isinstance(raw_dry, bool):
        dry_run = raw_dry
    else:
        dry_run = str(raw_dry).strip().lower() in ("1", "true", "yes", "on")
    return run_operation(
        auto_resolve_operation, mem_conn, days=days,
        action=action, cfg=request.app.state.cfg, dry_run=dry_run,
    )


# ---------- 近似重复隔离区人工批复（2026-11-05，B313） ----------
#
# 端点作用域刻意独立于 /v1/admin/review/{memory_id}/*：后者带路径参数，
# 混排容易把 "near-dup" 当成 memory_id 吃掉。语义上同属「人工复核」，
# WebUI 挂同一个菜单，但路径分开更安全。

@router.get("/v1/admin/near-dup/quarantine")
def list_quarantine(
    request: Request,
    status: str = "pending",
    limit: str | None = None,
    offset: str | None = None,
    _: str = Depends(require_agent_key),
):
    """近似重复隔离区列表（只读）。每行带 matched_content 供左右对照。"""
    mem_conn: sqlite3.Connection = request.app.state.mem_conn

    def _int_or(raw: str | None, default: int) -> int:
        try:
            return int(raw) if raw is not None else default
        except (TypeError, ValueError):
            return default

    return run_operation(
        list_quarantine_operation,
        mem_conn,
        status=status,
        limit=_int_or(limit, 50),
        offset=_int_or(offset, 0),
    )


@router.post("/v1/admin/near-dup/bulk-discard")
def bulk_discard_quarantine(
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """批量丢弃 pending 近似重复（admin；默认 dry-run，apply=true 才写）。

    Body：{min_score?: number=0.92, reason?: str, apply?: bool=false}
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    b = body or {}
    try:
        data = run_operation(
            bulk_discard_quarantine_operation,
            mem_conn,
            min_score=b.get("min_score", 0.92),
            reason=b.get("reason"),
            apply=bool(b.get("apply", False)),
        )
    except Exception:
        audit_admin_op(request, "near_dup_bulk_discard", target="near_dup", result="fail")
        raise
    audit_admin_op(request, "near_dup_bulk_discard", target="near_dup", result="success")
    return data


@router.post("/v1/admin/near-dup/{qid}/discard")
def discard_quarantine(
    request: Request,
    qid: str,
    body: dict | None = None,
    _: str = Depends(require_agent_key),
):
    """丢弃一条近似重复（不写进记忆池）。

    Body：reason（可选，非空时落 discard_reason 留痕）。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    reason = (body or {}).get("reason")
    return run_operation(discard_quarantine_operation, mem_conn, qid, reason=reason)


@router.post("/v1/admin/near-dup/{qid}/restore")
def restore_quarantine(
    request: Request,
    qid: str,
    body: dict | None = None,
    _: str = Depends(require_agent_key),
):
    """放行一条近似重复（补录进记忆池 + 向量即时回填）。

    Body：reason（可选，落 restore_reason）。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    cfg = getattr(request.app.state, "cfg", None) or {}
    b = body or {}
    reason = b.get("reason")
    # supersede 默认 True（替代旧记忆）；显式传 false 则两条并存
    supersede = b.get("supersede", True)
    if isinstance(supersede, str):
        supersede = supersede.strip().lower() not in ("false", "0", "no")
    return run_operation(
        restore_quarantine_operation, mem_conn, qid,
        reason=reason, cfg=cfg, supersede=bool(supersede),
    )
