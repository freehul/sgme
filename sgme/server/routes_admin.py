"""server/routes_admin.py：Admin 端点（管理员 Key）。

- POST   /v1/admin/agents/register   签发 Agent Key
- DELETE /v1/admin/agents/{agent_id} 吊销 Agent Key
- GET    /v1/admin/agents            只读列出已注册 Agent（脱敏，SCSM 镜像同步用）
- GET    /v1/admin/stats             统计
- POST   /v1/admin/refine/trigger    手动触发提炼（batch / 指定文件）
- GET    /v1/admin/memories          记忆分页列表（0.8 T-15 / 契约 §5.3）
- GET    /v1/admin/scenes            场景分页列表（0.8 T-15 / 契约 §5.4）
- GET    /v1/admin/skill-candidates  技能候选池列表（2.0 D-67）
- GET    /v1/admin/skill-candidates/pending  未消费的 skill_candidate 记忆（D-67）
- POST   /v1/admin/skill-candidates/adopt    记忆→候选（D-67）/ 提名指针采纳（2.1 D-36，按 body 分流）
- PATCH  /v1/admin/skill-candidates/{memory_id} 候选审核 accepted/ignored（D-67，幂等）
- GET    /v1/admin/skill-nominations  提名指针队列（2.1 D-36，惰性过期清理）
- GET    /v1/admin/pending-route  PENDING_ROUTE 人工分类队列（2.1 F-4）
- POST   /v1/admin/pending-route/{entry_id}/resolve  人工判定落点（2.1 F-4）
- GET    /v1/admin/refine_runs       提炼记录分页（0.8 T-15 / 契约 §5.5）
- GET    /v1/admin/sessions          L0 会话列表（0.8 T-15 / 契约 §5.6.1）
- GET    /v1/admin/sessions/{file_id} L0 会话原文（0.8 T-15 / 契约 §5.6.2）
- GET    /v1/admin/stats/detail      token 成本/质量明细（0.8 T-15 / 契约 §5.7）
- GET    /v1/admin/templates         模板列表（§5.8.1，limit/offset 分页）
- POST   /v1/admin/templates         新建模板（§5.8.3，重名 409）
- PUT    /v1/admin/templates/{name}  更新模板（§5.8.2，校验失败 400）
- DELETE /v1/admin/templates/{name}  删除模板（§5.8.4，内置 400 / 不存在 404）

提炼链路：refine_file (L0→L1) → l3_adjudicate.resolve_conflicts (L1.5 落库)。
L1.5 LLM 不可用时降级直存（保守不丢数据）。
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from sgme.operations.browse import get_session_raw as get_session_raw_operation
from sgme.operations.browse import list_memories as list_memories_operation
from sgme.operations.graph import get_graph as get_graph_operation
from sgme.operations.browse import list_refine_runs as list_refine_runs_operation
from sgme.operations.browse import list_sessions as list_sessions_operation
from sgme.operations.browse import stats_detail as stats_detail_operation
from sgme.operations.scene import list_scenes as list_scenes_operation
from sgme.operations.template import create_template as create_template_operation
from sgme.operations.template import delete_template as delete_template_operation
from sgme.operations.template import list_templates as list_templates_operation
from sgme.operations.template import update_template as update_template_operation
from sgme.engine import dream as dream_mod

# 规范：operations 一律走完整子模块路径导入（包级不扁平导出操作函数）
# ——详见 operations/__init__.py「导入规范」。
from sgme.operations.stats import http_payload as stats_http_payload
from sgme.operations.stats import stats as stats_operation
from sgme.operations.usage import query_usage as query_usage_operation
from sgme.operations.refine import refine_trigger as refine_trigger_operation
from sgme.operations.refine import refine_trigger_async as refine_trigger_async_operation
from sgme.server.app import _now_iso, api_error, mark_deprecated, require_admin_key, run_operation
from sgme.security_log import (
    mask_key,
)  # T-265：admin_op 审计脱敏指纹（_mask_key 同款语义）
from sgme.data import stats_dao

logger = logging.getLogger("sgme.server.admin")

router = APIRouter()

# T-265（ST-55）安全观测端点参数口径（方案 §2.5）：
# date 严格形态校验（防路径穿越，非法 400）；limit 缺省 100、上限 1000（clamp）
_SECURITY_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EVENTS_LIMIT_DEFAULT = 100
_EVENTS_LIMIT_MAX = 1000


# ---------- T-265（ST-55）：admin 写操作审计（方案 §2.8-3，4 处明确 + config 采纳） ----------
#
# 五处点名：注册 /v1/admin/agents/register、吊销 DELETE /v1/admin/agents/{id}、
# backup restore、update request、config 更新。字段：操作者 key_ref（mask_key
# 脱敏，绝不落明文 key）/ 动作 op / 目标 target / 结果 result（success/fail）。
# 实现口径：实例从 request.app.state.security_log 取（T-262 接线）；缺失时跳过
# 审计不阻塞业务（fail-open，与安全侧 §2.0-5 口径一致）；写失败由 SecurityLog
# 内部 WARNING 兜底，同样不阻塞主请求。本助手供 routes_backup / routes_config
# 复用（backup_restore / config_update 两处审计同源，保证事件形态一致）。


def audit_admin_op(request: Request, op: str, *, target: str, result: str) -> None:
    """记一条 admin_op 审计事件（旁路：任何失败不影响主请求/不改变响应）。

    Args:
        request: FastAPI 请求（取 key_ref 脱敏所需 X-API-Key 与 app.state）。
        op: 动作名（register_agent / revoke_agent / backup_restore /
            update_request / config_update）。
        target: 操作目标（agent_id / snapshot_id / target_version / 配置段）。
        result: "success" | "fail"。
    """
    try:
        key = request.headers.get("X-API-Key")
        store = request.app.state.key_store
        if store.is_admin(key):
            agent_id = (
                "default"  # admin key（env 主 key）→ default（resolve_agent_id 同口径）
            )
        else:
            agent_id = store.resolve_agent_id(key) or "unknown"
        detail = (
            f"target={target};result={result};"
            f"key_ref={mask_key(key)};operator={agent_id}"
        )
        try:
            log = request.app.state.security_log  # type: ignore[attr-defined]
        except AttributeError:
            return  # T-262 未接线 → 跳过审计不阻塞业务（fail-open）
        log.record_admin_op(op, source=_audit_source(request), detail=detail)
    except Exception:  # (BLE001 豁免) 审计旁路：任何异常不得影响主请求（fail-open）
        logger.warning("admin_op 审计失败 op=%s", op, exc_info=True)


def _audit_source(request: Request) -> str:
    """审计来源（best-effort）：连接对端 host；缺失 → "unknown"（usage 同惯例）。

    注：XFF/trusted_proxies 解析归 T-262 SecurityGate 域，本处不重复解析。
    """
    client = getattr(request, "client", None)
    return getattr(client, "host", None) or "unknown"


# ---------- 请求模型 ----------

class RegisterAgentRequest(BaseModel):
    agent_id: str
    scope: list[str] | None = None
    agent_model: str | None = None  # T-43：声明的提炼模型（provider/model），提炼动态链跟随


class RefineTriggerRequest(BaseModel):
    file_id: str | None = None
    limit: int = 100


# ---------- POST /v1/admin/agents/register ----------

@router.post("/v1/admin/agents/register")
def register_agent(
    payload: RegisterAgentRequest,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """签发新 Agent API Key。"""
    store = request.app.state.key_store
    if store.agent_exists(payload.agent_id):
        # T-265（ST-55）：注册撞名失败也审计（fail 侧，§2.8-3 字段「结果」）
        audit_admin_op(
            request, "register_agent", target=payload.agent_id, result="fail"
        )
        raise api_error(
            "ERR_CONFLICT",
            f"Agent 已存在: {payload.agent_id}（如需新 Key 请先吊销后重签）",
        )
    key = store.register_agent(agent_id=payload.agent_id, scope=payload.scope,
                               agent_model=payload.agent_model)
    # T-265（ST-55）：admin_op 审计（§2.8-3）——key_ref 脱敏，绝不落明文 key
    audit_admin_op(request, "register_agent", target=payload.agent_id, result="success")
    return {
        "agent_id": payload.agent_id,
        "api_key": key,
        "role": "agent",
        "scope": payload.scope or [],
        "agent_model": payload.agent_model or "",
        "note": "密钥仅此一次返回，请妥善保存",
    }


@router.delete("/v1/admin/agents/{agent_id}")
def revoke_agent(
    agent_id: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """吊销 Agent Key（§6：删除即失效，随时吊销）。"""
    store = request.app.state.key_store
    if agent_id == "default":
        from sgme.server.app import api_error
        # T-265（ST-55）：default 不可吊销的拒绝也审计（fail 侧）
        audit_admin_op(request, "revoke_agent", target=agent_id, result="fail")
        raise api_error("ERR_INVALID_ARGS", "default（env 主 key）不可吊销，请改环境变量")
    revoked = store.revoke_agent(agent_id)
    if revoked == 0:
        from sgme.server.app import api_error
        # T-265（ST-55）：吊销不存在的 agent 也审计（fail 侧）
        audit_admin_op(request, "revoke_agent", target=agent_id, result="fail")
        raise api_error("ERR_NOT_FOUND", f"Agent 不存在或已吊销: {agent_id}")
    # T-265（ST-55）：admin_op 审计（§2.8-3）
    audit_admin_op(request, "revoke_agent", target=agent_id, result="success")
    logger.info("吊销 Agent: %s（%d 个 Key）", agent_id, revoked)
    return {"status": "ok", "agent_id": agent_id, "revoked": revoked}


# ---------- GET /v1/admin/agents ----------

def _last_seen_map(session_conn: sqlite3.Connection) -> dict[str, str]:
    """聚合每个 agent_id 的最后活跃时间。

    SQL：``MAX(COALESCE(ended_at, started_at)) GROUP BY agent_id``。

    ⚠️ 语义硬约定：这是「**该 Agent 最后一次 append 会话的时间**」，
    **不是心跳**。禁止把它文档化或改名为 heartbeat。

    查询与降级逻辑已收编进 stats_dao.agent_last_seen（模块化重构 B30）。
    """
    return stats_dao.agent_last_seen(session_conn)


def _parse_iso(ts: str | None) -> datetime | None:
    """解析 ISO8601 时间戳（容忍 'Z' 后缀与无时区形态）；失败返回 None。"""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_active_within(raw: str | None) -> int | None:
    """校验并解析 active_within_sec 查询参数。

    Args:
        raw: 原始查询串（FastAPI 传入）。None / 空串表示不过滤。

    Returns:
        非负整数，或 None（不过滤）。

    Raises:
        HTTPException: 非整数或负数 → 400 ERR_INVALID_ARGS。
    """
    if raw is None or raw == "":
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        raise api_error(
            "ERR_INVALID_ARGS", f"active_within_sec 必须是非负整数: {raw}"
        ) from None
    if val < 0:
        raise api_error("ERR_INVALID_ARGS", f"active_within_sec 必须 ≥ 0: {raw}")
    return val


@router.get("/v1/admin/agents")
def list_agents(
    request: Request,
    role: str | None = None,
    active_within_sec: str | None = None,
    _: str = Depends(require_admin_key),
):
    """只读列出已注册 Agent（脱敏 + 活跃度聚合）。

    供 SCSM `RegistryMirror` 自动同步「谁存在 / 是否活跃」使用，
    替代此前 config 手工维护 Agent 清单的做法。

    纯只读、幂等、无副作用。响应约定见 `SGME-接口契约-v0.1.md` §5.2：
    - 🔴 **绝不含明文 API Key**，只给脱敏指纹 key_ref
    - 过滤合成条目 agent_id="default"
    - `endpoint` 字段位恒为 null（SGME 不掌握 Agent 的回调端点）
    - `status` 恒为 "active"（revoke 是硬删除，无 tombstone）
    - `last_seen_at` 来自 raw_files 聚合，**不是心跳**；无记录为 null

    Args:
        request: FastAPI 请求（取 app.state.key_store / session_conn）。
        role: 可选，精确过滤 role。不匹配返回空列表而非 404。
        active_within_sec: 可选，仅返回 last_seen_at 在 N 秒内的 Agent；
            该参数存在时，last_seen_at=null 的条目会被过滤掉。

    Returns:
        {"agents": [...], "count": int, "generated_at": iso,
         "snapshot_at": iso, "source": "sgme.key_store"}
    """
    within = _parse_active_within(active_within_sec)

    store = request.app.state.key_store
    session_conn: sqlite3.Connection = request.app.state.session_conn

    agents = store.list_agents_public()          # 已聚合 + 已脱敏 + 已过滤 default
    last_seen = _last_seen_map(session_conn)     # 失败降级为 {}
    now = datetime.now(timezone.utc)

    out: list[dict] = []
    for a in agents:
        if role is not None and a.get("role") != role:
            continue
        ts = last_seen.get(a["agent_id"])
        if within is not None:
            dt = _parse_iso(ts)
            if dt is None:
                continue  # 无活跃记录 / 时间戳不可解析 → 在活跃过滤下剔除
            if (now - dt).total_seconds() > within:
                continue
        out.append({
            "agent_id": a["agent_id"],
            "role": a["role"],
            "scope": a["scope"],
            "endpoint": a["endpoint"],          # 恒 null，字段位为将来预留
            "status": a["status"],
            "registered_at": a["registered_at"],
            "last_seen_at": ts,                 # 可为 null
            "last_seen_source": "append" if ts else None,
            "key_count": a["key_count"],
            "key_ref": a["key_ref"],            # 脱敏指纹，非明文
        })

    generated_at = _now_iso()
    return {
        "agents": out,
        "count": len(out),
        "generated_at": generated_at,
        # snapshot_at 与 generated_at 同值，供两版契约命名同时兼容（见 §5.2 注）
        "snapshot_at": generated_at,
        "source": "sgme.key_store",
    }


# ---------- GET /v1/admin/stats ----------

@router.get("/v1/admin/stats")
def admin_stats(
    request: Request,
    _: str = Depends(require_admin_key),
):
    """统计：记忆/原始层计数、维度分布、水位。

    v0.7：业务逻辑已下沉 ``sgme.operations.stats``，本函数只做协议翻译——
    从 app.state 取依赖（含鉴权设施 key_store）→ 调 operation → 投影为
    HTTP 历史契约形态。响应体与 v0.6 逐字段等价（HTTP 与 MCP 的顶层键序、
    refinement 形态、有无 agents 均存在历史差异，故需 http_payload 投影）。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    session_conn: sqlite3.Connection = request.app.state.session_conn
    # 注册 agents 来自鉴权设施（非数据层），由入口层取出后显式传入 operations
    store = request.app.state.key_store

    data = run_operation(
        stats_operation, mem_conn, session_conn, agents=store.list_agents(),
    )
    return stats_http_payload(data)


# ---------- POST /v1/admin/refine/trigger ----------

@router.get("/v1/admin/refine/status")
def refine_status(
    request: Request,
    _: str = Depends(require_admin_key),
):
    """提炼进度（T-169）：待提炼/已完成/失败计数 + 提炼水位 + 最近失败。

    MCP 侧早有同名工具（refine_status），HTTP 端点此为补齐（T-168 对齐调研发现）——
    数据源同 MCP：stats_dao.raw_files_summary + health 水位口径 + refine_runs 最近失败。
    """
    from sgme.operations.refine import refine_status as refine_status_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    session_conn: sqlite3.Connection = request.app.state.session_conn
    return run_operation(refine_status_operation, mem_conn, session_conn)


@router.post("/v1/admin/refine/trigger")
def refine_trigger(
    payload: RefineTriggerRequest,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """手动触发提炼：指定 file_id 或扫 status=new 批量。

    v0.7：业务逻辑已下沉 ``sgme.operations.refine``，本函数只做协议翻译。
    同步执行（可能耗时数分钟，真实 LLM 分块）。需要立即返回用 /trigger-async。
    """
    cfg = request.app.state.cfg
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    session_conn: sqlite3.Connection = request.app.state.session_conn

    data = run_operation(
        refine_trigger_operation,
        mem_conn,
        session_conn,
        cfg,
        file_id=payload.file_id,
        limit=payload.limit,
    )
    # T-146①：单文件提炼业务失败（status=error，典型为 LLM 全链失败）→ HTTP 503，
    # 客户端只查状态码不再误判成功；失败详情仍在 error body（含 note 引导，T-143②）。
    # 批量路径保持 200（部分成功语义，每项自带 status）。
    if payload.file_id and data.get("status") == "error":
        raise api_error(
            "ERR_LLM_UNAVAILABLE",
            str(data.get("error") or "提炼失败（LLM 全链不可用）"),
        )
    return data


@router.post("/v1/admin/refine/trigger-async", operation_id="refine_trigger_async")
@router.post("/v1/admin/refine/trigger_async", operation_id="refine_trigger_async_legacy", deprecated=True)
def refine_trigger_async(
    payload: RefineTriggerRequest,
    request: Request,
    response: Response,
    _: str = Depends(require_admin_key),
):
    """异步触发提炼：后台线程执行，立即返回 queued（不是 202）。

    v0.7：业务逻辑已下沉 ``sgme.operations.refine``，本函数只做协议翻译。
    后台执行体在 engine/pipeline.async_refine_worker，
    失败由 SGME 批扫兜底（status=new 文件会被下次 trigger 拾起）。

    路径规范（接口对齐批次）：kebab-case 为规范路径 ``trigger-async``；
    旧下划线路径 ``trigger_async`` 保留为兼容别名（响应带 Deprecation 头）——
    已部署的适配器副本（dsh / hermes / zcode）仍在调旧路径，按纪律不摔碎。
    """
    if request.url.path.endswith("/trigger_async"):
        mark_deprecated(
            response,
            "underscore path is deprecated; use POST /v1/admin/refine/trigger-async",
        )
    cfg = request.app.state.cfg
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    session_conn: sqlite3.Connection = request.app.state.session_conn

    return run_operation(
        refine_trigger_async_operation,
        mem_conn,
        session_conn,
        cfg,
        file_id=payload.file_id,
        limit=payload.limit,
    )



# ---------- 三平面分流兜底队列 inbox（v0.3 S1，2026-11-14） ----------
#
# 定位：提炼产出「低置信 / 归类不了」时的停靠站。设计铁律是**先存后丢**——
# 分流先落库、成功后才允许 memory 不写；任何不确定都先进这里，绝不静默丢弃。
# 端点只做人工裁决（routed 指定落点 / discarded 明确不要），收尾必须留 resolved_by。

@router.get("/v1/admin/inbox")
def list_inbox(
    request: Request,
    status: str = "pending",
    limit: int = 50,
    offset: int = 0,
    _: str = Depends(require_admin_key),
):
    """列待归类单元（默认只看 pending）。"""
    from sgme.operations.routing_inbox import http_payload as inbox_payload
    from sgme.operations.routing_inbox import list_inbox as list_inbox_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    data = run_operation(
        list_inbox_operation, mem_conn,
        status=status, limit=limit, offset=offset,
    )
    return inbox_payload(data)


@router.post("/v1/admin/inbox/{inbox_id}/route")
def route_inbox_item(
    inbox_id: int,
    payload: dict,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """人工指定落点（payload: {"routed_to": "memory_id/page_id/技能名", "by": "user"}）。"""
    from sgme.operations.routing_inbox import http_payload as inbox_payload
    from sgme.operations.routing_inbox import resolve_inbox as resolve_inbox_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    data = run_operation(
        resolve_inbox_operation, mem_conn, inbox_id,
        action="routed",
        routed_to=(payload or {}).get("routed_to"),
        resolved_by=(payload or {}).get("by") or "user",
    )
    return inbox_payload(data)


@router.post("/v1/admin/inbox/{inbox_id}/discard")
def discard_inbox_item(
    inbox_id: int,
    request: Request,
    payload: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """明确不要（软收尾，行保留可溯源）。"""
    from sgme.operations.routing_inbox import http_payload as inbox_payload
    from sgme.operations.routing_inbox import resolve_inbox as resolve_inbox_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    data = run_operation(
        resolve_inbox_operation, mem_conn, inbox_id,
        action="discarded",
        resolved_by=(payload or {}).get("by") or "user",
    )
    return inbox_payload(data)


# ---------- 提炼总闸（2026-11-14）：POST pause / resume + GET 状态 ----------
#
# 背景（交接 2026-11-13 会话收尾）：此前**没有**停提炼的办法。refine_on_append 与
# batch_scan.enabled 只挡「自动触发」，挡不住 POST /v1/admin/refine/trigger-async
# ——dsh 适配器每 turn 结束无条件调一次（limit=50），所以重启 Gateway 只能停一下，
# 用户说一句话（turn 结束）队列又被点着，实测重启后 3 秒恢复跑批。
#
# 本组端点写的是 refine.paused，与上面两个入口开关的区别是**执行层**生效：
# refine_file / pipeline.async_refine_worker（含循环内复查）/ batch_scan /
# append 联动 四处都检查，**正在跑的批次也会在下一个文件前停下**。
# 语义沿用首链熔断的 deferred：文件保持 status=new、不计 fail_count、不调 LLM，
# 解除后自动接着跑，无需重新排队（不丢、不重复计费）。
#
# 配置写入复用 operations.config.update_config（配置唯一读写方在 sgme.config），
# 因此 paused 同时出现在 GET /v1/admin/config/refine 里，也支持直接
# PUT /v1/admin/config {"section":"refine","values":{"paused":true}}。


@router.post("/v1/admin/refine/pause", operation_id="refine_pause")
def refine_pause(request: Request, _: str = Depends(require_admin_key)):
    """暂停全部提炼：执行层生效，正在跑的批次在下一个文件前停下。"""
    from sgme.operations.config import update_config as config_update_operation

    return run_operation(
        config_update_operation,
        request.app.state.cfg,
        section="refine",
        values={"paused": True},
    )


@router.post("/v1/admin/refine/resume", operation_id="refine_resume")
def refine_resume(request: Request, _: str = Depends(require_admin_key)):
    """解除提炼暂停：队列里的 status=new 文件会在下次触发时照常提炼。"""
    from sgme.operations.config import update_config as config_update_operation

    return run_operation(
        config_update_operation,
        request.app.state.cfg,
        section="refine",
        values={"paused": False},
    )


@router.get("/v1/admin/refine/pause", operation_id="refine_pause_status")
def refine_pause_status(request: Request, _: str = Depends(require_admin_key)):
    """查询提炼总闸与队列水位（暂停/恢复前后核对用）。

    queue_depth 是当前 status='new' 的文件数——暂停期它只增不减（新会话照常
    落 L0），恢复后按这个数判断还需要跑多久。
    """
    from sgme.data import session_dao as session_dao_mod

    cfg = request.app.state.cfg
    session_conn: sqlite3.Connection = request.app.state.session_conn
    refine_cfg = cfg.get("refine") or {}
    batch_scan = refine_cfg.get("batch_scan") or {}
    try:
        queue_depth = session_dao_mod.count_by_status(session_conn, "new")
    except Exception:  # noqa: BLE001——水位是观测项，读不到不该让端点失败
        queue_depth = None
    return {
        "paused": bool(refine_cfg.get("paused", False)),
        "queue_depth": queue_depth,
        "refine_on_append": bool(refine_cfg.get("refine_on_append", False)),
        "batch_scan_enabled": bool(batch_scan.get("enabled", False)),
    }


# ---------- 场景写/治理端点：已全部下线（9.6 / D-53 / T-427） ----------
#
# POST /v1/admin/scenes/{scene_id}/status、GET /v1/admin/scene-gc/candidates 与
# POST /v1/admin/scene-gc/trigger 均已摘除路由；场景层只保留 GET /v1/admin/scenes
# 只读列表（四表 rename `_retired` 后由只读 DAO 自动回落）。
# 旧客户端打到这些路径：未开 compat.enforce_gone → 404（路由不存在），
# 开启后由 compat 守卫（GONE_RULES）回 410 + upgrade_hint。
# 场景数据本身不删（rename 观察期，数据保留可溯源）。


# ==================== /v1/admin/demands —— 需求池（0.8 ST-15） ====================
#
# 契约文档 §5 未定义需求池端点（属"图纸未覆盖"，经主控裁决按既有 admin 端点范式自拟）。
# 复用惯例：
#   - 鉴权：全部 Depends(require_admin_key)（403 缺失/非管理员，401 Bearer 缺失）
#   - 参数解析：分页/枚举/时间参数走 operations 手工解析（对齐 _parse_active_within 先例），
#     统一回 400 ERR_INVALID_ARGS，而非 FastAPI 默认的 422 校验体
#   - 分页信封：{items, count, total, page, limit, generated_at}（对齐 §5.3/§5.4）
#   - 请求体用裸 dict（对齐本文件 update_project / update_demand_status 先例）：错误信封可控，
#     且 PATCH 能区分「显式传 null（解绑）」与「未传该键（保持原值）」
#
# operations / data 依赖采用**函数内导入**（本文件既有先例：update_project 内
# `from sgme.operations.project import ...`），使本段成为文件尾部纯追加，
# 不触碰顶部 import 块——ST-14/ST-16 并行改本文件时冲突面最小。


@router.get("/v1/admin/demands")
def list_demands(
    request: Request,
    page: str | None = None,
    limit: str | None = None,
    status: str | None = None,
    project_id: str | None = None,
    q: str | None = None,
    since: str | None = None,
    until: str | None = None,
    sort: str | None = None,
    order: str | None = None,
    _: str = Depends(require_admin_key),
):
    """需求池分页列表（纯只读）。

    Query：
        page: 页码 ≥1，默认 1。
        limit: 页大小 1-200，默认 50（>200 → 400，不静默截断）。
        status: 逗号分隔多值（pending/planned/partial/done）；缺省不过滤。
        project_id: 精确匹配关联项目。
        q: 标题/内容子串（`%`/`_` 已转义）。
        since / until: ISO8601 闭区间，作用于 sort 时间列（sort=priority 时回落 updated_at）。
        sort: priority / updated_at / created_at，默认 updated_at。
        order: desc / asc，默认 desc。

    Returns:
        {items, count, total, page, limit, generated_at}
    """
    from sgme.operations.demand import list_demands as list_demands_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(
        list_demands_operation,
        mem_conn,
        page=page,
        limit=limit,
        status=status,
        project_id=project_id,
        q=q,
        since=since,
        until=until,
        sort=sort,
        order=order,
    )


@router.post("/v1/admin/demands")
def create_demand(
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """新建需求（支持从创意升格：传 origin_idea_id）。

    Body：
        title（必填）/ content / status（默认 pending）/ priority（0-100，默认 50）/
        project_id / origin_idea_id / source_ref。

    origin_idea_id 语义：来源创意的 memories.memory_id，**只存不校验**——
    创意侧 `custom_flag='promoted'` 标记归 ST-14，跨模块存在性校验留到集成阶段。
    """
    from sgme.operations.demand import create_demand as create_demand_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(create_demand_operation, mem_conn, body=body)


@router.get("/v1/admin/demands/{demand_id}")
def get_demand(
    demand_id: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """单条需求详情；不存在 → 404 ERR_NOT_FOUND。"""
    from sgme.operations.demand import get_demand as get_demand_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(get_demand_operation, mem_conn, demand_id)


@router.patch("/v1/admin/demands/{demand_id}")
def update_demand(
    demand_id: str,
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """编辑需求：title / content / priority / project_id / source_ref。

    只改传入字段；`project_id: null` = 解绑项目。
    status 不可经此端点修改（有 resolved_at 联动）→ 400，请用 PUT /status。
    """
    from sgme.operations.demand import update_demand as update_demand_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(update_demand_operation, mem_conn, demand_id, body=body)


@router.put("/v1/admin/demands/{demand_id}/status")
def update_demand_status(
    demand_id: str,
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """需求状态流转（核心端点）。Body：`{"status": "pending|planned|partial|done"}`。

    - 非法状态值 → 400 ERR_INVALID_ARGS；需求不存在 → 404 ERR_NOT_FOUND
    - 不限制流转方向（含 done→pending 回退），每次调用刷新 updated_at
    - 进入 done 落 resolved_at；转出 done 清空 resolved_at
    - planned 未带 project_id 时不拦截，回 warnings=["planned_without_project"]
    """
    from sgme.operations.demand import set_demand_status as set_demand_status_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(set_demand_status_operation, mem_conn, demand_id, body=body)

# ==================== 0.8 ST-16：项目注册表 /v1/admin/projects ====================
#
# 路径由 `SGME-数据模型设计-v0.1.md` §二 project_meta 定死（`POST /v1/admin/projects`）；
# 契约文档 §5 尚未收录本端点集，参数解析 / 分页信封 / 错误码严格复用 §5.2 agents 与
# §5.3 memories 惯例（page ≥ 1 默认 1；limit 1-200 默认 50；信封
# {items, count, total, page, limit, generated_at}）。
#
# 业务实现在 `sgme.operations.project`，本节只做协议翻译（v0.7 §7 分层）。
# operations 模块采用**函数内导入**：与本文件既有惯例一致（见 revoke_agent /
# update_project），且让本次改动是纯追加，压缩 0.8 并行任务的合并冲突面。


class RegisterProjectRequest(BaseModel):
    """POST /v1/admin/projects 请求体（登记项目，upsert 语义）。

    字段**全部可选**是刻意设计：必填校验交给 operations 层，
    从而返回契约规定的 400 `ERR_INVALID_ARGS`（Pydantic 必填会给 422，
    与 §5.3.4 错误码表不符）。
    """

    project_id: str | None = None
    name: str | None = None
    path: str | None = None
    git_repo: str | None = None
    last_active_at: str | None = None
    milestone: str | None = None


@router.post("/v1/admin/projects")
def register_project(
    payload: RegisterProjectRequest,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """登记项目到项目注册表（upsert：同 project_id 二次登记为更新，不报 409）。

    登记入口：`scripts/project_init.py` 六步之④（立项脚本可重跑，故须幂等）。

    Returns:
        {"project": {...}, "created": bool, "generated_at": iso}
    """
    from sgme.operations.project import register_project as register_project_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(
        register_project_operation,
        mem_conn,
        project_id=payload.project_id,
        name=payload.name,
        path=payload.path,
        git_repo=payload.git_repo,
        last_active_at=payload.last_active_at,
        milestone=payload.milestone,
    )


@router.get("/v1/admin/projects")
def list_projects(
    request: Request,
    q: str | None = None,
    milestone: str | None = None,
    sort: str | None = None,
    order: str | None = None,
    page: str | None = None,
    limit: str | None = None,
    _: str = Depends(require_admin_key),
):
    """项目注册表分页列表（纯只读）。

    Args:
        q: 名称子串过滤（同时匹配 project_id 与 name）。
        milestone: 里程碑精确过滤。
        sort: last_active_at / updated_at（默认）/ created_at。
        order: desc（默认）/ asc。
        page: 页码，≥ 1，默认 1。
        limit: 页大小，1-200，默认 50；>200 → 400 ERR_INVALID_ARGS。

    Returns:
        {"items": [...], "count": int, "total": int, "page": int,
         "limit": int, "generated_at": iso}

    Note:
        page / limit 声明为 str 而非 int，与本文件 `_parse_active_within` 同惯例——
        由 operations 层统一解析，非法值走 400 ERR_INVALID_ARGS
        （FastAPI 的 int 类型转换失败会给 422，不符契约）。
    """
    from sgme.operations.project import list_projects as list_projects_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(
        list_projects_operation,
        mem_conn,
        q=q,
        milestone=milestone,
        sort=sort,
        order=order,
        page=page,
        limit=limit,
    )


@router.get("/v1/admin/projects/{project_id}")
def get_project(
    project_id: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """项目注册表单条详情；不存在 → 404 ERR_NOT_FOUND。"""
    from sgme.operations.project import get_project as get_project_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(get_project_operation, mem_conn, project_id)


@router.patch("/v1/admin/projects/{project_id}")
def update_project(
    project_id: str,
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """更新项目元数据（path / git_repo / milestone / last_active_at / name）。

    PATCH 语义：body 里出现的键才更新；可空列（git_repo / last_active_at /
    milestone）显式传 null 表示清空。`updated_at` 恒刷新。
    未知字段或空 body → 400 ERR_INVALID_ARGS；项目不存在 → 404 ERR_NOT_FOUND。

    body 用 dict 而非 Pydantic 模型：PATCH 必须区分「未提供」与「显式 null」，
    dict 的键存在性天然表达这个语义（惯例同 update_project）。

    Returns:
        {"project": {...}, "updated_fields": [...], "generated_at": iso}
    """
    from sgme.operations.project import update_project as update_project_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(update_project_operation, mem_conn, project_id, body)


# ---------- 项目卡（D-100 / T-516 C1，2026-12-10） ----------
#
# 卡是 2.1 收缩后 project scope 的落脚点：自动写入走 C2 的提炼管线（append_item），
# 人工编辑走本节的 HTTP（set_slot，整槽覆盖）。入口层只做协议翻译，业务在
# sgme.operations.project（get_project_card / update_project_card）。
#
# 语义要点：卡不存在 → 200 + exists=false（不是 404，WebUI 要显示「尚未建卡」）；
# 项目不存在 → 404 ERR_NOT_FOUND；槽位/长度非法 → 400 ERR_INVALID_ARGS。


@router.get("/v1/admin/projects/{project_id}/card")
def get_project_card(
    project_id: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """读项目卡 + 槽位 schema；项目存在但未建卡时返回 `exists=false`。"""
    from sgme.operations.project import get_project_card as get_project_card_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(get_project_card_operation, mem_conn, project_id)


@router.patch("/v1/admin/projects/{project_id}/card")
def update_project_card(
    project_id: str,
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """人工改一个槽位（整槽覆盖；`value=null` 清空该槽，history 记旧值）。

    请求体：`{"slot_key": str, "value": str | list[str] | null, "reason": str?}`。
    ``value`` 为**字符串**时，多值槽（stage/decisions/blockers/stack）会先归一整：
    JSON 数组字符串按数组、含换行按行拆、其余按单元素；单值槽不拆。``[]`` 与 ``null`` 同效（清空）。

    一次性改多槽不支持（要多次调用，每次独立事务 → 非原子，请按槽显示保存状态）。

    Returns:
        {"card": {...}, "result": {changed, version, evicted, ...}, "generated_at": iso}
    """
    from sgme.operations.project import update_project_card as update_project_card_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    payload = body or {}
    return run_operation(
        update_project_card_operation,
        mem_conn,
        project_id,
        slot_key=payload.get("slot_key"),
        value=payload.get("value"),
        reason=payload.get("reason"),
    )


@router.get("/v1/admin/projects/{project_id}/card/history")
def get_project_card_history(
    project_id: str,
    request: Request,
    limit: str | None = None,
    _: str = Depends(require_admin_key),
):
    """项目卡修改历史（最新在前）；`limit` 默认 50，>200 静默封顶 200。

    未知项目 → 200 + 空列表（历史查询不做 404，避免前端在未登记项目上弹错误页）。
    """
    from sgme.operations.project import get_project_card_history as history_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(history_operation, mem_conn, project_id, limit)


# ==================== /v1/admin/templates —— 模板管理（0.8 T-16 / 契约 §5.8） ====================
#
# 业务逻辑在 sgme/operations/template.py，本节四个函数只做协议翻译
# （从 app.state 取 dimensions → 调 operation → run_operation 统一翻错误码）。
# 路由刻意挂在本文件而非新建 routes_templates.py：新文件需要在 app.py 里
# include_router，而 app.py 属受限文件——挂这里可做到 app.py 零改动。
#
# 写操作只落 templates/*.yaml，不入 DB、不动 DDL（契约 §5.8「零改动确认」）。


def _registered_dimensions(request: Request) -> list[dict]:
    """取运行时已注册维度（create_app 启动时已从 DB 回刷 cfg["dimensions"]）。

    传给 validate_template 用于「memory_types / section.dimensions 必须已注册」校验。
    """
    cfg = request.app.state.cfg
    return cfg.get("dimensions") or []


@router.get("/v1/admin/templates")
def list_templates(
    request: Request,
    limit: int = 50,
    offset: int = 0,
    _: str = Depends(require_admin_key),
):
    """模板列表（§5.8.1）。

    Query limit（默认 50）/ offset（默认 0），对齐 SCSM ``list_templates(limit, offset)``。
    items 含 name/display_name/memory_types/token_budget/sections/content（原始 YAML
    全文，编辑回填用）；外层 count/total/generated_at。

    单个模板文件损坏不会让本端点 500——该条目带 ``valid=false`` + ``error`` 返回，
    保证编辑器仍能拉到 content 并修复。

    非整数 limit/offset 由 FastAPI 参数校验拦为 422；范围非法（limit<1 / offset<0）
    由 operations 层拦为 400 ERR_INVALID_ARGS。
    """
    return run_operation(
        list_templates_operation,
        dimensions=_registered_dimensions(request),
        limit=limit,
        offset=offset,
    )


@router.post("/v1/admin/templates")
def create_template(
    payload: dict,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """新建模板（§5.8.3）。

    Body 同 PUT（``name`` 为新名，或用 ``content`` 提交 YAML 全文）。
    重名 → 409 ERR_CONFLICT。响应 ``{created, name, restart_required}``。
    """
    return run_operation(
        create_template_operation,
        None,  # POST 无路径参数，模板名从 body 推断
        payload,
        dimensions=_registered_dimensions(request),
    )


@router.put("/v1/admin/templates/{name}")
def update_template(
    name: str,
    payload: dict,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """更新模板（§5.8.2）。

    Body 为完整模板 JSON，``name`` 必须与路径一致（不一致 → 400）。
    校验复用 ``profile/template.py::validate_template``，失败 400 ERR_INVALID_ARGS
    且 message 带校验详情。写盘为原子写（临时文件 + os.replace）。

    ``restart_required`` 恒 false：实测 ``load_template`` 每请求读盘、无缓存，
    写盘即热加载生效（依据见 operations/template.py 模块 docstring）。
    """
    return run_operation(
        update_template_operation,
        name,
        payload,
        dimensions=_registered_dimensions(request),
    )


@router.delete("/v1/admin/templates/{name}")
def delete_template(
    name: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """删除模板（§5.8.4）。

    内置 4 模板（daily/coding/work/full）→ 400 ERR_INVALID_ARGS「内置模板不可删」；
    不存在 → 404 ERR_NOT_FOUND；成功 → ``{deleted: true, ...}``。
    """
    return run_operation(delete_template_operation, name)

# ---------- F1 浏览类只读端点（0.8 T-15 / 契约 §5.3~§5.7） ----------
#
# 六个端点共用一套形状：**查询参数一律以 ``str | None`` 收入**，不用 FastAPI 的
# int / bool 自动转换。理由：自动转换失败抛的是 422 + FastAPI 自己的
# ValidationError 结构，而契约 §5.3.4 要求参数非法一律 **400 + 统一 error 信封**。
# 解析与校验因此下沉 operations 层（InvalidArgs → run_operation → 400），
# 与本文件既有的 ``_parse_active_within`` 惯例一致。
#
# 全部纯只读、幂等、无副作用；业务逻辑零落在本层（只做取依赖 → 调 operation）。


@router.get("/v1/admin/memories")
def admin_list_memories(
    request: Request,
    page: str | None = None,
    limit: str | None = None,
    dimension_id: str | None = None,
    dimensions: str | None = None,
    status: str | None = None,
    sort: str | None = None,
    order: str | None = None,
    since: str | None = None,
    until: str | None = None,
    ttl_filter: str | None = None,
    _: str = Depends(require_admin_key),
):
    """记忆分页列表（契约 §5.3）。

    默认仅返回 ``status=active``；``limit`` 硬上限 200，超限 400。
    ``dimensions``（2026-08-13）：逗号分隔多维度过滤，OR 语义任一命中入选。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(
        list_memories_operation,
        mem_conn,
        page=page,
        limit=limit,
        dimension_id=dimension_id,
        dimensions=dimensions,
        status=status,
        sort=sort,
        order=order,
        since=since,
        until=until,
        ttl_filter=ttl_filter,
    )


@router.get("/v1/admin/scenes")
def admin_list_scenes(
    request: Request,
    page: str | None = None,
    limit: str | None = None,
    status: str | None = None,
    sort: str | None = None,
    order: str | None = None,
    since: str | None = None,
    until: str | None = None,
    _: str = Depends(require_admin_key),
):
    """场景分页列表（契约 §5.4）。默认仅 active，缺省按 heat 倒序。"""
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(
        list_scenes_operation,
        mem_conn,
        page=page,
        limit=limit,
        status=status,
        sort=sort,
        order=order,
        since=since,
        until=until,
    )


@router.get("/v1/admin/graph")
def admin_graph(
    request: Request,
    scene_limit: int = Query(200, ge=1, le=1000),
    wiki_limit: int = Query(200, ge=1, le=1000),
    memory_limit: int = Query(3000, ge=1, le=20000),
    _: str = Depends(require_admin_key),
):
    """知识图谱数据（ST-13）：nodes（wiki 页面）+ links（wiki 页面关联）。

    T-427（2026-11-20）：场景层退役，图谱不再返回 scene 节点 / scene_memory 边；
    scene_limit / memory_limit 仅为 HTTP 契约兼容保留（无作用）。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    wiki_conn: sqlite3.Connection | None = getattr(
        request.app.state, "wiki_conn", None
    )
    return run_operation(
        get_graph_operation,
        mem_conn,
        wiki_conn,
        scene_limit=scene_limit,
        wiki_limit=wiki_limit,
        memory_limit=memory_limit,
    )


@router.get("/v1/admin/refine_runs")
def admin_list_refine_runs(
    request: Request,
    page: str | None = None,
    limit: str | None = None,
    stage: str | None = None,
    status: str | None = None,
    since: str | None = None,
    until: str | None = None,
    _: str = Depends(require_admin_key),
):
    """提炼记录分页（契约 §5.5）。

    ⚠️ 与 memories/scenes 不同，本端点**不做 status 缺省过滤**——
    提炼监控必须默认可见 error / running。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(
        list_refine_runs_operation,
        mem_conn,
        page=page,
        limit=limit,
        stage=stage,
        status=status,
        since=since,
        until=until,
    )


@router.get("/v1/admin/sessions")
def admin_list_sessions(
    request: Request,
    page: str | None = None,
    limit: str | None = None,
    session_key: str | None = None,
    agent_id: str | None = None,
    status: str | None = None,
    since: str | None = None,
    until: str | None = None,
    _: str = Depends(require_admin_key),
):
    """L0 会话列表（契约 §5.6.1）。``session_key`` 为子串匹配。"""
    session_conn: sqlite3.Connection = request.app.state.session_conn
    return run_operation(
        list_sessions_operation,
        session_conn,
        page=page,
        limit=limit,
        session_key=session_key,
        agent_id=agent_id,
        status=status,
        since=since,
        until=until,
    )


@router.get("/v1/admin/sessions/{file_id}")
def admin_get_session(
    file_id: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """L0 会话原文（契约 §5.6.2，与 §4.7 同构的 Admin Key 版）。

    file_id 不存在或磁盘原文缺失 → 404 ``ERR_NOT_FOUND``。
    """
    session_conn: sqlite3.Connection = request.app.state.session_conn
    return run_operation(get_session_raw_operation, session_conn, file_id)


@router.get("/v1/admin/stats/detail")
def admin_stats_detail(
    request: Request,
    period: str | None = None,
    stage: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    _: str = Depends(require_admin_key),
):
    """token 成本 / 质量明细（契约 §5.7）。

    契约参数名为 ``from``（Python 保留字），故以 ``Query(alias="from")``
    映射到形参 ``from_``。聚合 SQL 在 ``stats_dao.refine_detail``（B30）。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(
        stats_detail_operation,
        mem_conn,
        # ST-58/T-296（D1）：传 cfg 以便 operations 层解析批预算（派生 batch_utilization）
        request.app.state.cfg,
        period=period,
        stage=stage,
        from_ts=from_,
        to_ts=to,
    )


# ---------- T-163：GET /v1/admin/usage（接口调用统计） ----------

@router.get("/v1/admin/usage")
def admin_usage(
    request: Request,
    days: int = 30,
    kind: str | None = None,
    _: str = Depends(require_admin_key),
):
    """接口调用统计（T-163）：近 N 天按「端点/工具 × 调用方」聚合。

    - days ∈ [1, 400]（默认 30）；kind ∈ {http, mcp}（缺省=全部）
    - 数据源 api_usage_daily：HTTP 中间件（9910 全部请求，route 模板归一化）
      + MCP 中间件（9913 tools/call，解析工具名）双端埋点，日粒度聚合
    - 用于「哪些接口从未被调用 / 谁在调用」的数据回答（此前无持久统计）
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(query_usage_operation, mem_conn, days=days, kind=kind)


# ---------- T-174：GET /v1/admin/skills/usage（技能消费统计） ----------
# ⚠️ 注册顺序：必须在 /v1/admin/skills/{name}（技能 CRUD，本文件下方）之前，
# 否则 "usage" 会被当成技能名命中动态路由（同 /v1/skills/search 先例）。


@router.get("/v1/admin/skills/usage")
def admin_skills_usage(
    request: Request,
    days: int = 30,
    layer: str | None = None,
    skill: str | None = None,
    caller: str | None = None,
    limit: int = 200,
    _: str = Depends(require_admin_key),
):
    """技能消费统计（T-174）：近 N 天按「层 × 技能 × 调用方」聚合（次数降序）。

    - days ∈ [1, 400]（默认 30）；layer ∈ {search, digest, get, materialize, package}
    - skill / caller 为精确过滤；limit ∈ [1, 1000]（默认 200）
    - 数据源 skill_usage_daily（memory.db 日聚合）：HTTP 中间件（digest/get）+
      HTTP 端点（search/materialize + 跨机包通道 package：完整包下载 / 单文件读）+
      MCP 中间件（digest/get/materialize）+ MCP 工具（search）四处埋点，回答
      「四级披露哪一层在被用、哪个技能被取用、谁在用」（api_usage_daily 只到
      端点/工具粒度，技能名被归一化丢弃）
    - item.note = 该组最近一次诊断摘要（检索词与命中数 / 物化目标目录类型 /
      包格式与文件数 / 单文件扩展名；真实路径不入库）
    """
    from sgme.operations.skill_usage import query_skill_usage as query_skill_usage_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(
        query_skill_usage_operation,
        mem_conn,
        days=days,
        layer=layer,
        skill=skill,
        caller=caller,
        limit=limit,
    )


# ---------- T-253：GET /v1/admin/memories/usage（记忆调用统计） ----------
# ⚠️ 注册顺序：当前 /v1/admin/memories 段只有静态路径（列表端点），不存在
# /v1/admin/memories/{...} 动态路由，本静态路径不会被吞；仍按「静态路径先于
# 动态路由」惯例集中在 usage 端点区（同 /v1/admin/skills/usage 先例）。


@router.get("/v1/admin/memories/usage")
def admin_memories_usage(
    request: Request,
    days: int = 30,
    source: str | None = None,
    caller: str | None = None,
    memory_id: str | None = None,
    limit: int = 200,
    order: str = "hits",
    unused: bool = False,
    _: str = Depends(require_admin_key),
):
    """记忆调用统计（T-253）：近 N 天按「记忆 × 来源」聚合 / 零调用清单两模式。

    - days ∈ [1, 400]（默认 30）；source ∈ {search, inject}（缺省=全部）；
      caller / memory_id 为精确过滤；limit ∈ [1, 1000]（默认 200，unused 模式 500）
    - order ∈ {hits, last_ts}（默认 hits=次数降序）；参数非法 → ERR_INVALID_ARGS
    - unused=true → 零调用模式：窗口内无调用记录的 active 记忆清单（「从未被用过」）
    - 数据源 memory_usage_daily（memory.db 日聚合）：检索命中（search）+ 画像注入
      （inject）双源埋点——前两层统计（api_usage_daily / skill_usage_daily）到不了
      单条记忆粒度，本端点回答「哪些记忆常被用 / 从未被用过」
    """
    from sgme.operations.memory_usage import (
        query_memory_usage as query_memory_usage_operation,
    )
    from sgme.operations.memory_usage import (
        query_unused_memories as query_unused_memories_operation,
    )

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    if unused:
        return run_operation(
            query_unused_memories_operation, mem_conn, days=days, limit=limit
        )
    return run_operation(
        query_memory_usage_operation,
        mem_conn,
        days=days,
        source=source,
        caller=caller,
        memory_id=memory_id,
        limit=limit,
        order=order,
    )


# ---------- POST /v1/admin/skills/sync（0.8 ST-11：skills-hub copy 模式真实同步） ----------

class SkillsSyncRequest(BaseModel):
    """skills 同步请求体（§5 触发：direction 三选一）。"""

    direction: str = "both"


class SkillsReindexRequest(BaseModel):
    """reindex 请求体（可选；T-217：rebuild_fts 运维兜底强制重建 FTS 索引）。"""

    rebuild_fts: bool = False


@router.post("/v1/admin/skills/reindex")
def skills_reindex(
    request: Request,
    payload: SkillsReindexRequest | None = None,
    _: str = Depends(require_admin_key),
):
    """把 source_dirs 现有技能增量同步进 skills.db（T-215）。

    写侧（skill_put 等）已自动调用；本端点供运维兜底——
    历史写入未进库、或 hub 同步后需强制刷新 list/search 可见性时调用。
    body 可选 ``{"rebuild_fts": true}``（T-217）：无条件全量重建 skills_fts
    外部内容索引；不带时仅当逐行探测检出索引缺行才自动重建。
    成功 → 200 + {inserted, updated, deleted, unchanged, total,
    fts_drift_detected, fts_rebuilt, pending_embed}
    """
    from sgme.operations.skills import sync_index

    cfg = request.app.state.cfg or {}
    skills_conn = getattr(request.app.state, "skills_conn", None)
    wiki_conn = getattr(request.app.state, "wiki_conn", None)
    if skills_conn is None:
        raise api_error("ERR_INVALID", "skills.db 不可用（技能模块未启用或连接失败）")
    r = sync_index(
        cfg, skills_conn, wiki_conn,
        max_embed=0, embed=False,
        rebuild_fts=bool(payload.rebuild_fts) if payload else False,
        fts_check=True,
        strict_gate=False,
    )
    if not r.ok:
        raise api_error("ERR_INTERNAL", r.message or "reindex 失败")
    return {"ok": True, **r.data}


@router.post("/v1/admin/skills/sync")
def skills_sync(
    payload: SkillsSyncRequest,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """触发 skills-hub copy 模式同步（远端权威仓 ↔ 本地 cache 工作区）。

    body: ``{"direction": "from_remote" | "to_remote" | "both"}``（默认 both）。

    - 成功 → 200 + 结果 JSON（方向/状态/新增/修改/删除/冲突报告路径/耗时，
      见 SGME-SkillsHub同步设计-v0.1.md §5）
    - mode≠copy / skills_hub 未启用 / direction 非法 / 配置非法 → 400
    - git 失败（远端不可达、超时、冲突策略中止等）→ 500 + stderr 摘要

    SCSM SkillManager「同步」按钮即消费本端点（SCSM 只消费 API，不碰 git）。
    """
    from sgme.skills_hub import GitSyncError, init as init_skills_hub

    direction = (payload.direction or "both").strip().lower()
    if direction not in ("from_remote", "to_remote", "both"):
        raise api_error(
            "ERR_INVALID_ARGS",
            f"未知同步方向: {payload.direction!r}（可选: from_remote / to_remote / both）",
        )
    try:
        hub = init_skills_hub(request.app.state.cfg)
    except ValueError as e:
        raise api_error("ERR_INVALID_ARGS", f"skills_hub 配置非法: {e}") from e
    if hub is None:
        raise api_error("ERR_INVALID_ARGS", "skills_hub 未启用（enabled=false），同步不可用")
    if hub.mode != "copy":
        raise api_error("ERR_INVALID_ARGS", "map 模式无远端语义，同步仅 copy 模式可用")
    try:
        if direction == "both":
            r1 = hub.sync_from_remote()
            r2 = hub.sync_to_remote()
            result = {
                "direction": "both",
                "status": (
                    "conflict_resolved"
                    if any(x.get("conflict") for x in (r1, r2))
                    else ("ok" if any(x["status"] != "noop" for x in (r1, r2)) else "noop")
                ),
                "warnings": r1.get("warnings", []) + r2.get("warnings", []),
                "duration_ms": r1.get("duration_ms", 0) + r2.get("duration_ms", 0),
                "results": [r1, r2],
            }
        else:
            result = (
                hub.sync_from_remote() if direction == "from_remote" else hub.sync_to_remote()
            )
    except GitSyncError as e:
        raise api_error(
            "ERR_INTERNAL",
            f"skills 同步失败: {e.message}",
            {"stderr": e.stderr_summary, "exit_code": e.exit_code},
        ) from e
    except ValueError as e:
        raise api_error("ERR_INVALID_ARGS", str(e)) from e
    return {"sync": result}


# ---------- D-67：技能候选池（route=skill_candidate 消费端） ----------

class SkillCandidateAdoptRequest(BaseModel):
    """把一条 skill_candidate 记忆转入候选池（D-67 旧通道）。"""

    memory_id: str
    status: str | None = None
    note: str | None = None
    dedupe: bool = True


class NominationAdoptRequest(BaseModel):
    """2.1 D-36：凭提名指针提交正文采纳（整改 §七-A5 / DS-B-3）。

    与 D-67 旧通道共用 ``POST /v1/admin/skill-candidates/adopt``——按 body 形态
    分流：``{nomination_id, content}`` → 提名指针采纳；``{memory_id, ...}`` →
    旧候选池通道。两模型字段均必填，Pydantic Union 校验不匹配 → 422。
    """

    nomination_id: str
    content: str


class SkillCandidateReviewRequest(BaseModel):
    """审核候选：accepted / ignored / pending / promoted。"""

    decision: str
    note: str | None = None
    reviewer: str | None = None


class SkillCandidatePromoteRequest(BaseModel):
    """T3 批量晋级（默认 dry-run）：apply=true 才真写技能库。"""

    limit: int = 20
    apply: bool = False
    reviewer: str | None = None


def _skill_candidates_conn(request: Request):
    """取 skills.db 连接（模块未启用 → 400）。"""
    conn = getattr(request.app.state, "skills_conn", None)
    if conn is None:
        raise api_error("ERR_INVALID_ARGS", "skills 模块未启用（skills.db 不可用）")
    return conn


@router.get("/v1/admin/skill-candidates")
def admin_skill_candidates(
    request: Request,
    status: str | None = None,
    min_confidence: float | None = Query(default=None, ge=0, le=1),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _: str = Depends(require_admin_key),
):
    """技能候选池分页列表（D-67）。

    返回 ``{items, count, total, summary}``；``status`` 可选
    pending/accepted/ignored/promoted，``min_confidence`` 过滤置信度下限。
    """
    from sgme.operations import skill_candidates as sc

    conn = _skill_candidates_conn(request)
    r = sc.list_skill_candidates(
        conn,
        status=status,
        min_confidence=min_confidence,
        limit=limit,
        offset=offset,
    )
    if not r.ok:
        raise api_error(r.error_code or "ERR_INTERNAL", r.message or "候选列表失败")
    summary = sc.candidate_summary(conn)
    return {**(r.data or {}), "summary": summary.data if summary.ok else {}}


@router.get("/v1/admin/skill-candidates/pending")
def admin_skill_candidates_pending(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    min_confidence: float | None = Query(default=None, ge=0, le=1),
    _: str = Depends(require_admin_key),
):
    """尚未消费的 route=skill_candidate 记忆（转入前的人工/LLM 审核队列）。"""
    from sgme.operations import skill_candidates as sc

    r = sc.list_pending_route_memories(
        request.app.state.mem_conn,
        _skill_candidates_conn(request),
        limit=limit,
        offset=offset,
        min_confidence=min_confidence,
    )
    if not r.ok:
        raise api_error(r.error_code or "ERR_INTERNAL", r.message or "待消费列表失败")
    return r.data


@router.post("/v1/admin/skill-candidates/adopt")
def admin_skill_candidate_adopt(
    payload: SkillCandidateAdoptRequest | NominationAdoptRequest,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """采纳入口（按 body 形态分流，缺字段 → 422 统一错误信封）。

    - ``{nomination_id, content}``（2.1 D-36 提名采纳）：调
      ``skill_nomination_dao.adopt``（幂等键 = nomination_id；scripts 禁声明 /
      gates 门禁 / 句子重合约束均在 DAO 内强制）；采纳成功只落指针状态
      （skill_name 从正文 frontmatter 解析返回，技能落库由既有 store/gates 流程承担）。
    - ``{memory_id, ...}``（D-67 旧通道）：把一条 skill_candidate 记忆转成技能候选
      （幂等，重复调用 created=false）。
    """
    # ---- 2.1 D-36：提名指针采纳通道 ----
    if isinstance(payload, NominationAdoptRequest):
        from sgme.operations.skill_nominations import adopt_nomination

        skills_conn = getattr(request.app.state, "skills_conn", None)
        res = adopt_nomination(
            request.app.state.mem_conn,
            skills_conn,
            payload.nomination_id.strip(),
            payload.content,
        )
        if not res.get("ok"):
            # 错误码 → HTTP 状态映射见 app.py::ERROR_CODES
            # （ERR_NOT_FOUND→404 / ERR_SKILL_SCRIPTS_FORBIDDEN→400 /
            #   ERR_SKILL_NOMINATION_NOT_PENDING→409 / MISMATCH→400 /
            #   ERR_INVALID_ARGS→400 / ERR_TOO_LARGE→413）
            raise api_error(
                str(res.get("error_code") or "ERR_INTERNAL"),
                str(res.get("message") or "采纳失败"),
                res.get("details"),
            )
        try:
            from sgme.data import governance_dao

            governance_dao.record_audit(
                request.app.state.mem_conn,
                asset_type="skill", asset_id=payload.nomination_id.strip(),
                action="nomination_adopt", actor="admin", before=None,
                after={"ok": True,
                       "candidate_status": str(res.get("candidate_status") or "")},
            )
        except Exception:  # noqa: BLE001——审计面不阻塞采纳
            logger.warning("提名采纳审计写入失败（忽略）", exc_info=True)
        return res

    # ---- D-67 旧通道：skill_candidate 记忆 → 候选池 ----
    from sgme.operations import skill_candidates as sc

    skills_conn = _skill_candidates_conn(request)
    # T-476：采纳前取旧态快照（审计 before；采纳前可能尚无候选行）
    try:
        from sgme.data import skill_candidates_dao

        before = skill_candidates_dao.get_candidate(skills_conn, payload.memory_id)
    except Exception:  # noqa: BLE001——快照失败按「无旧态」处理，不阻塞采纳
        before = None
    r = sc.adopt_skill_candidate(
        request.app.state.mem_conn,
        skills_conn,
        payload.memory_id,
        status=payload.status,
        note=payload.note,
        dedupe=payload.dedupe,
    )
    if not r.ok:
        raise api_error(r.error_code or "ERR_INTERNAL", r.message or "转入候选失败")
    try:
        from sgme.data import governance_dao, skill_candidates_dao

        after = skill_candidates_dao.get_candidate(skills_conn, payload.memory_id)
        asset_id = str((after or before or {}).get("name") or payload.memory_id)
        governance_dao.record_audit(
            request.app.state.mem_conn,
            asset_type="skill", asset_id=asset_id, action="adopt", actor="admin",
            before=before, after=after,
        )
    except Exception:  # noqa: BLE001——审计面不阻塞候选转入
        logger.warning("候选采纳审计写入失败（忽略）: %s", payload.memory_id, exc_info=True)
    return r.data


@router.patch("/v1/admin/skill-candidates/{memory_id}")
def admin_skill_candidate_review(
    memory_id: str,
    payload: SkillCandidateReviewRequest,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """标记候选 accepted / ignored / pending / promoted（幂等）。

    T3（三缺口补齐 2026-11-14）：promoted 真落成技能库（put_skill 真源 +
    skills 主表 upsert）；skills_hub 未启用时 promoted 明确失败（不降级）。
    """
    from sgme.operations import skill_candidates as sc

    skills_conn = _skill_candidates_conn(request)
    from sgme.data import governance_dao, skill_candidates_dao

    before = skill_candidates_dao.get_candidate(skills_conn, memory_id)
    r = sc.review_skill_candidate(
        request.app.state.mem_conn,
        skills_conn,
        memory_id,
        payload.decision,
        note=payload.note,
        reviewer=payload.reviewer,
        hub=_try_init_skills_hub(request),
    )
    if not r.ok:
        raise api_error(r.error_code or "ERR_INTERNAL", r.message or "审核候选失败")
    after = skill_candidates_dao.get_candidate(skills_conn, memory_id)
    asset_id = str((after or before or {}).get("name") or memory_id)
    governance_dao.record_audit(
        request.app.state.mem_conn,
        asset_type="skill", asset_id=asset_id, action=str(payload.decision),
        actor=payload.reviewer or "admin", before=before, after=after,
    )
    return r.data


@router.post("/v1/admin/skill-candidates/promote")
def admin_skill_candidates_promote(
    payload: SkillCandidatePromoteRequest,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """批量晋级 accepted 候选为正式技能（T3 批量入口）。

    **默认 dry-run**（只出清单零写入）；``apply: true`` 才真写。
    生产 accepted 存量大（1,041 条），必须先 dry-run 报数、再分批 limit 执行。
    """
    from sgme.operations import skill_candidates as sc

    hub = _try_init_skills_hub(request) if payload.apply else None
    r = sc.promote_skill_candidates(
        request.app.state.mem_conn,
        _skill_candidates_conn(request),
        hub,
        limit=payload.limit,
        apply=payload.apply,
        reviewer=payload.reviewer,
    )
    if not r.ok:
        raise api_error(r.error_code or "ERR_INTERNAL", r.message or "批量晋级失败")
    if payload.apply:
        try:
            from sgme.data import governance_dao

            governance_dao.record_audit(
                request.app.state.mem_conn,
                asset_type="skill", asset_id="__batch_promote__",
                action="promote_batch", actor=payload.reviewer or "admin",
                before=None, after=r.data,
            )
        except Exception:  # noqa: BLE001——审计面不阻塞批量晋级
            logger.warning("技能批量晋级审计写入失败（忽略）", exc_info=True)
    return r.data


def _try_init_skills_hub(request: Request):
    """按 cfg 初始化 skills_hub（T3）；未启用/配置非法返回 None，不抛。

    promoted 落成需要 hub；None 传入 operations 层会明确失败（不降级），
    这里只负责「尝试拿」，错误语义由 operations 层给。
    """
    try:
        from sgme.skills_hub import init as init_skills_hub

        return init_skills_hub(request.app.state.cfg)
    except Exception:  # noqa: BLE001——未启用/非法配置都按「无 hub」处理
        return None


# ---------- GET /v1/admin/skills（技能仓库基础信息 + 列表） ----------

def _get_skills_hub(request: Request):
    """按配置初始化 skills_hub；未启用或异常 → 抛 400 API 错误。"""
    try:
        from sgme.skills_hub import init as init_skills_hub

        hub = init_skills_hub(request.app.state.cfg)
    except ValueError as e:
        raise api_error("ERR_INVALID_ARGS", f"skills_hub 配置非法: {e}") from e
    if hub is None:
        raise api_error("ERR_INVALID_ARGS", "skills_hub 未启用（enabled=false）")
    return hub


@router.get("/v1/admin/skills")
def skills_list(
    request: Request,
    _: str = Depends(require_admin_key),
):
    """列出技能仓库全部技能名（只读）。

    2.1 技能整改 B0-7：**主口径改读 skills.db**——与 ``GET /v1/skills`` 同源
    （``skills_dao.list_skills`` / ``count_skills``），结束「hub 目录统计 vs
    库统计」两套口径并存（1,627 vs 1,612 分裂）。``total`` 精确等于
    ``SELECT COUNT(*) FROM skills WHERE COALESCE(status,'active')!='tombstone'``。

    兼容回落：技能模块未启用（skills_conn=None，如旧 hub map 模式部署）时按
    既有 hub 契约返回（enabled/mode/path），不摔碎存量客户端与旧契约测试。
    """
    skills_conn = getattr(request.app.state, "skills_conn", None)
    if skills_conn is not None:
        from sgme.data import skills_dao

        total = skills_dao.count_skills(skills_conn)  # 默认排除墓碑（B0-7 口径）
        rows = skills_dao.list_skills(skills_conn)
        return {
            "enabled": True,
            "source": "skills.db",
            "total": total,
            "skills": [str(r["name"]) for r in rows],
        }
    # 技能模块未启用 → hub 旧契约回落（同旧行为：未启用 → 400）
    hub = _get_skills_hub(request)
    names = hub.list_skills()
    return {
        "enabled": True,
        "mode": hub.mode,
        "path": str(hub.root),
        "total": len(names),
        "skills": names,
    }


# ---------- GET /v1/admin/skills/{name}（T-468：库优先，与 MCP skill_get 同源） ----------

# 技能域日志口径与 routes_skills / routes_skills_admin 同 logger（sgme.server.skills）
_skills_logger = logging.getLogger("sgme.server.skills")


@router.get("/v1/admin/skills/{name}")
def skills_get(
    name: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """读取单个技能（SKILL.md 全文）。

    - 成功 → 200 + ``{"name": "...", "content": "..."}``
    - 技能名非法 → 400；技能不存在 → 404

    T-468（D-97 读全走库残留）：正文改走 ``operations.skills.skill_get``
    **库优先**——与 MCP ``skill_get``、``GET /v1/skills/{name}`` 同一数据源，
    结束「admin 读 hub 扫盘 / MCP 读库」分裂。库未命中回退扫盘并留 WARNING；
    raw 指纹漂移原样透出 ``ERR_SKILL_RAW_DRIFT``（拒绝服务，不吞成 404）。
    """
    skills_conn = getattr(request.app.state, "skills_conn", None)
    if skills_conn is not None:
        from sgme.operations.skills import skill_get as get_skill_operation

        cfg = request.app.state.cfg or {}
        wiki_conn = getattr(request.app.state, "wiki_conn", None)
        # 库优先可观测性：库内未命中（将回退扫盘）留 WARNING——库与磁盘不同步
        # 是需要人工介入的状态，不能静默（与写侧 T-467 回退告警同口径）
        try:
            from sgme.data import skills_dao

            if skills_dao.get_skill(skills_conn, name) is None:
                _skills_logger.warning(
                    "技能 %s 库内未命中，GET /v1/admin/skills 回退扫盘"
                    "（skills.db 与磁盘可能不同步，请核查 sync_index）",
                    name,
                )
        except Exception:  # 库读取异常不拦读侧：操作层兜底回退扫盘（见下，不 500）
            pass
        data = run_operation(
            get_skill_operation, cfg, wiki_conn, name=name, skills_conn=skills_conn
        )
        # 响应契约保持 {"name", "content"}（UI getSkill / 存量脚本只消费这两键）
        return {"name": data["name"], "content": data["content"]}
    # 技能模块未启用（老部署：skills_hub map 模式，source_dirs 未迁移到位）→
    # 旧 hub 回退（T-467 同款 WARNING + 进程内计数）；迁移收口后随 _legacy_hub 删除
    from sgme.server.routes_skills_admin import _legacy_hub_fallback

    hub = _legacy_hub_fallback(request, f"GET {name}")
    try:
        content = hub.get_skill(name)
    except ValueError as e:
        raise api_error("ERR_INVALID_ARGS", str(e)) from e
    if content is None:
        raise api_error("ERR_NOT_FOUND", f"技能不存在: {name}")
    return {"name": name, "content": content}


class SkillWriteRequest(BaseModel):
    """技能写入请求体（SKILL.md 全文）。"""

    content: str


@router.put("/v1/admin/skills/{name}")
def skills_put(
    name: str,
    payload: SkillWriteRequest,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """写入/覆盖技能 SKILL.md（复用 SkillsHub.put_skill）。

    - 成功 → 200 + ``{"name": "...", "path": "..."}``
    - 技能名非法 / 内容为空 → 400
    """
    if not payload.content or not payload.content.strip():
        raise api_error("ERR_INVALID_ARGS", "技能内容不能为空")
    hub = _get_skills_hub(request)
    try:
        path = hub.put_skill(name, payload.content)
    except ValueError as e:
        raise api_error("ERR_INVALID_ARGS", str(e)) from e
    return {"name": name, "path": str(path)}


@router.delete("/v1/admin/skills/{name}")
def skills_delete(
    name: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """删除技能目录（复用 SkillsHub.remove_skill，幂等）。

    - 成功 → 200 + ``{"deleted": true/false}``
    - 技能名非法 / 目录含未预期子目录 → 400
    """
    hub = _get_skills_hub(request)
    try:
        deleted = hub.remove_skill(name)
    except ValueError as e:
        raise api_error("ERR_INVALID_ARGS", str(e)) from e
    return {"deleted": deleted}

# ---------- Dream 夜间整理（0.8 ST-10，SGME-Dream夜间整理设计-v0.1.md §5） ----------

@router.post("/v1/admin/dream/trigger")
def dream_trigger(
    request: Request,
    _: str = Depends(require_admin_key),
):
    """手动触发 Dream 夜间整理（202 异步；执行中重复触发 409 ERR_CONFLICT）。

    后台线程执行四步编排（抽取→判决→生命周期→日报），立即返回 202。
    触发时顺带幂等拉起常驻定时器（ensure_scheduler）——生产 Gateway 首次触发后
    即按 dream.schedule 到点自动执行（ST-10 铁律限制接线点，见 engine/dream.py docstring）。
    """
    cfg = request.app.state.cfg

    dream_mod.ensure_scheduler(
        cfg,
        data_dir=getattr(request.app.state, "data_dir", None),
    )
    if dream_mod.is_running():
        # 防重入：执行中重复触发 → 409（ERROR_CODES 已映射 ERR_CONFLICT）
        raise api_error("ERR_CONFLICT", "Dream 夜间整理正在执行中，请勿重复触发")
    try:
        threading.Thread(
            target=dream_mod.run_dream_safe,
            args=(getattr(request.app.state, "data_dir", None), cfg),
            daemon=True,
            name="sgme-dream-run",
        ).start()
    except Exception as e:
        raise api_error("ERR_INTERNAL", f"Dream 触发失败: {e}") from e
    return JSONResponse(status_code=202, content={
        "triggered": "async",
        "status": "queued",
        "note": "后台线程执行四步编排（抽取→判决→生命周期→日报），结果见 /v1/admin/dream/reports",
    })


@router.post("/v1/admin/raw-fts/rebuild")
def raw_fts_rebuild(
    request: Request,
    _: str = Depends(require_admin_key),
):
    """手动触发 raw 正文 FTS 重建（T-207 ①；202 异步，幂等增量）。

    - 启动时已有后台线程补建，本端点用于手动补跑 / 排障；
    - incremental：body_hash 未变的文件跳过（重跑幂等，秒级）；
    - 覆盖率查询：GET /v1/health 的 raw_fts 段（indexed 数）。
    """
    incremental = True
    data_dir = getattr(request.app.state, "data_dir", None)

    def _run() -> dict:
        from sgme import config as sgme_config
        from sgme.data import db as db_mod
        from sgme.data.search import raw_fts as raw_fts_mod

        conn = db_mod.connect_session(Path(data_dir)) if data_dir else None
        if conn is None:
            raise RuntimeError("data_dir 未配置，无法建立独立连接")
        try:
            return raw_fts_mod.rebuild_raw_fts(
                conn, Path(str(sgme_config.RAW_DIR)), incremental=incremental
            )
        finally:
            conn.close()

    try:
        threading.Thread(target=_run, daemon=True, name="raw-fts-rebuild-manual").start()
    except Exception as e:
        raise api_error("ERR_INTERNAL", f"raw_fts 重建触发失败: {e}") from e
    return JSONResponse(status_code=202, content={
        "triggered": "async",
        "incremental": incremental,
        "note": "后台线程幂等重建 raw 正文索引；统计见服务日志 raw_fts 重建完成",
    })


@router.get("/v1/admin/dream/reports")
def dream_reports_list(
    request: Request,
    page: int = 1,
    limit: int = 50,
    _: str = Depends(require_admin_key),
):
    """Dream 日报分页列表（date 倒序，page/limit 分页）——供 UI/SCSM 消费。"""
    if page < 1:
        raise api_error("ERR_INVALID_ARGS", "page 必须 ≥ 1")
    if not 1 <= limit <= 200:
        raise api_error("ERR_INVALID_ARGS", "limit 必须在 1..200")
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    rows, total = dream_mod.list_reports(mem_conn, page=page, limit=limit)
    return {"reports": rows, "total": total, "page": page, "limit": limit}


@router.get("/v1/admin/dream/reports/{date}")
def dream_report_detail(
    date: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """单日 Dream 日报内容（DB 行 + MD 正文）。日期不存在 → 404。"""
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    row = dream_mod.get_report(mem_conn, date)
    if row is None:
        raise api_error("ERR_NOT_FOUND", f"Dream 日报不存在: {date}")
    return {"report": row}


# ---------- POST /v1/admin/events/consume_all（T-87：信号批量清空） ----------
#
# 业务实现在 sgme/operations/events.py::events_consume_all（与 pull/stream 同模块），
# 本节只做协议翻译。挂本文件而非 routes_events.py 的原因：
#   - 本端点属管理操作（清空未消费信号），沿用 admin 鉴权 require_admin_key；
#     routes_events.py 全部端点走 require_agent_key（agent 拉取视角），
#     且任务约束「禁止改动 routes_events.py 现有端点行为」
#   - 查询参数 type 为可选类型过滤，subscriber_id 可选推进游标（pull 视角一并清空）
#
# operations 采用函数内导入（本文件既有惯例：demands/projects/dream 段），
# 使本次改动是文件尾部纯追加，不触碰顶部 import 块。


@router.post("/v1/admin/events/consume_all")
def consume_all_events(
    request: Request,
    type: str | None = Query(None, description="可选类型过滤（如 anomaly_warn）；None=全部类型"),
    subscriber_id: str | None = Query(None, description="可选订阅者：同步推进其持久游标到最新"),
    _: str = Depends(require_admin_key),
):
    """批量清空/全部消费信号（T-87）。

    - 全部未消费事件标记 consumed_at/consumed_by（幂等，二次调用 consumed=0）
    - type 过滤：只清空指定类型（如 anomaly_warn / care_daily）
    - subscriber_id：传则同步推进该订阅者持久游标（pull/SSE 视角一并清空）
    - consumed_by 从鉴权 key 反查（admin key → default；agent key 无权限）
    """
    from sgme.operations.events import events_consume_all as events_consume_all_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    agent_id = request.app.state.key_store.resolve_agent_id(request.headers.get("X-API-Key"))
    return run_operation(
        events_consume_all_operation, mem_conn,
        event_type=type, subscriber_id=subscriber_id, consumed_by=agent_id,
    )


# ---------- ST-34：自动更新意图文件端点 ----------
# WebUI「立即更新」确认 → POST 写 request.json（T-94 主机代理轮询执行）；
# WebUI 轮询更新状态 → GET 读 request.json。
# 业务实现在 sgme/operations/update_request.py；挂本文件（管理操作，admin 鉴权）。


class UpdateRequestModel(BaseModel):
    target_version: str


@router.post("/v1/admin/update/request")
def write_update_request(
    request: Request,
    body: UpdateRequestModel,
    _: str = Depends(require_admin_key),
):
    """写入自动更新意图文件（ST-34 T-93）：WebUI「立即更新」确认后调用。

    落 $SGME_HOME/update/request.json（原子写），供主机侧更新代理（T-94）轮询执行。
    幂等：重复调用覆盖为最新 target_version（status 重置 pending）。
    """
    from sgme.operations.update_request import write_update_request as write_update_request_op
    from sgme.config import USER_ROOT

    try:
        data = run_operation(
            write_update_request_op, USER_ROOT, target_version=body.target_version,
        )
    except Exception:
        # T-265（ST-55）：写意图文件失败也审计（fail 侧），异常继续上抛走统一 500
        audit_admin_op(
            request, "update_request", target=body.target_version, result="fail"
        )
        raise
    # T-265（ST-55）：admin_op 审计（§2.8-3）——更新意图落盘是管理面写操作
    audit_admin_op(
        request, "update_request", target=body.target_version, result="success"
    )
    return data


@router.get("/v1/admin/update/request")
def read_update_request(
    request: Request,
    _: str = Depends(require_admin_key),
):
    """读取自动更新意图文件（ST-34 T-93）：WebUI 轮询更新状态。

    无待执行请求 → 返回 {}（200）；有 → 返回 {target_version, requested_at, status}。
    """
    from sgme.operations.update_request import read_update_request as read_update_request_op
    from sgme.config import USER_ROOT

    result = read_update_request_op(USER_ROOT)
    if not result:
        return {"request": None}
    return {"request": result}


@router.post("/v1/admin/update/check")
def check_update_now(
    request: Request,
    _: str = Depends(require_admin_key),
):
    """强制刷新版本检测缓存（ST-34 扩展）：WebUI「检查更新」按钮调用。

    立即重查 GitHub/Gitee Releases 最新 tag，刷新模块级缓存，
    返回最新更新检测结果 {update_available, latest_version, update_checked_at, update_error}。
    永不抛异常：检测失败 → update_error 回填，update_available=False。
    """
    from sgme.operations import update_check as update_check_mod
    from sgme.operations.health import SGME_VERSION

    cfg = request.app.state.cfg
    result = update_check_mod.refresh(SGME_VERSION, cfg)
    return {
        "update_available": result.get("update_available"),
        "latest_version": result.get("latest_version"),
        "update_checked_at": result.get("update_checked_at"),
        "update_error": result.get("update_error"),
    }


# ---------- T-265（ST-55）：安全观测端点（S4 / 方案 §2.5，P0） ----------
#
# GET /v1/admin/security/events  安全事件审计分页读（SecurityLog.read_events）
# GET /v1/admin/security/status  安全状态快照（SecurityState.snapshot，纯读）
#
# ⚠️ 注册顺序确认（任务点 5）：本 router 内既有动态路由均为
# /v1/admin/<固定段>/{param} 形态（agents/{agent_id}、templates/{name}、
# skills/{name}、sessions/{file_id}、demands/{demand_id}、projects/{project_id}、
# dream/reports/{date}），路径前缀与 /v1/admin/security/... 无重叠，
# FastAPI 按注册序逐条匹配不会抢先命中；本 router 全部为静态路径，
# 不存在「静态路径被动态路由吞掉」风险（同 /v1/admin/skills/usage 先例结论）。
#
# ⚠️ 自锁说明（方案 §2.5）：封禁中的 IP 调不了任何端点（含本观测端点）——
# 唯一解法 = 重启进程（SecurityState 为进程内存态，重启即解封）。
# 部署前请用非封禁来源把 events/status 各演练一次。
#
# 依赖注入：security_log / security_state 实例由 T-262 在 create_app 接线挂到
# app.state；本卡（T-265）先于接线完成，实例缺失时观测端点回空数据不 5xx
# （观测是旁路，fail-open 与安全侧口径一致）。


def _security_log_of(request: Request):
    """取 app.state.security_log（T-262 接线；缺失返回 None，调用方自行兜底）。"""
    return getattr(request.app.state, "security_log", None)


@router.get("/v1/admin/security/events")
def security_events(
    request: Request,
    date: str | None = None,
    limit: str | None = None,
    _: str = Depends(require_admin_key),
):
    """安全事件审计查询（按日，时间升序，至多 limit 条）。

    - date 缺省 = 本地今天；非 ``YYYY-MM-DD`` 形态 → 400 ERR_INVALID_ARGS
      （严格正则校验，防路径穿越，D4）
    - limit 非整数 → 回退 100；整数 clamp 到 [1, 1000]（与 SecurityLog
      读接口钳制口径一致）
    - 日志文件不存在 → 200 空列表（read_events 内置语义）
    """
    # date 严格校验（^\d{4}-\d{2}-\d{2}$）：格式不符一律 400，不进入文件路径拼接
    qdate = date if date else datetime.now().astimezone().strftime("%Y-%m-%d")
    if not _SECURITY_DATE_RE.match(qdate):
        raise api_error("ERR_INVALID_ARGS", f"date 必须为 YYYY-MM-DD 形态: {date!r}")
    # limit：str 收入手工解析（本文件 _parse_active_within 同惯例）；
    # 非整数回退 100（缺省值），整数 clamp [1, 1000]
    qlimit = _EVENTS_LIMIT_DEFAULT
    if limit:
        try:
            qlimit = int(limit)
        except (TypeError, ValueError):
            qlimit = _EVENTS_LIMIT_DEFAULT
    qlimit = max(1, min(qlimit, _EVENTS_LIMIT_MAX))

    log = _security_log_of(request)
    events = log.read_events(qdate, limit=qlimit) if log is not None else []
    return {
        "events": events,
        "date": qdate,
        "limit": qlimit,
        "count": len(events),
        "generated_at": _now_iso(),
    }


@router.get("/v1/admin/security/status")
def security_status(
    request: Request,
    _: str = Depends(require_admin_key),
):
    """安全状态快照（S4）：活封禁列表 + 失败计数概览。纯读。

    响应 = SecurityState.snapshot(now) 透传（active_bans / fail_counts /
    fail_keys / ban_entries / size / max_entries）+ available 注记
    （security_state 未接线/缺失时 false + 空快照，不 5xx）。

    ⚠️ 自锁说明：封禁中的 IP 调不了本端点——唯一解 = 重启进程（= 解封）。
    """
    state = getattr(request.app.state, "security_state", None)
    if state is None:
        # T-262 未接线（或测试未注入）→ 空快照 + available=false，观测旁路不报错
        return {
            "active_bans": [],
            "fail_counts": {},
            "fail_keys": 0,
            "ban_entries": 0,
            "size": 0,
            "max_entries": 0,
            "available": False,
            "generated_at": _now_iso(),
        }
    snapshot = state.snapshot(time.time())
    snapshot["available"] = True
    snapshot["generated_at"] = _now_iso()
    return snapshot


# ---------- 2.1 WP6：提名指针队列 + PENDING_ROUTE 人工分类队列 ----------
#
# 提名指针（route=skill 的 D-36 停靠形态）：GET 列 pending（含 age_days）+
# 全量状态计数；采纳走 POST /v1/admin/skill-candidates/adopt（body 带
# nomination_id 时分流，见上方 admin_skill_candidate_adopt）。
# PENDING_ROUTE（pending_kind='route'，F-4 人工分类队列）：透传 WP3 的
# list_pending_route / resolve_route——业务与校验全在 operations 层，本节零逻辑。
#
# 路由注册顺序说明：本节路径均为静态段（/v1/admin/skill-nominations、
# /v1/admin/pending-route...），与既有动态路由 /v1/admin/skills/{name} 等无
# 前缀重叠（"skill-nominations" ≠ "skills/<name>"），注册在文件尾部不吞不被吞
# （同 /v1/admin/skills/usage 先例结论）。


@router.get("/v1/admin/skill-nominations")
def admin_skill_nominations(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    _: str = Depends(require_admin_key),
):
    """提名指针队列（D-36）：pending 列表（含 age_days，先来先处理）+ 状态计数。

    查询时惰性清理：响应前顺手调 ``expire_older_than(conn,
    cfg.skills.nominations_retention_days)``（默认 30 天未采纳自动过期，
    D-36）——不引后台任务，看过一次队列即完成一次清理。

    与 agent 通道 ``GET /v1/skills/nominations`` 共用
    ``operations.skill_nominations.list_nominations``（同一机制，仅鉴权级别不同）。
    """
    from sgme.operations.skill_nominations import (
        list_nominations,
        retention_days_from_cfg,
    )

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    cfg = request.app.state.cfg or {}
    return list_nominations(
        mem_conn,
        limit=limit,
        retention_days=retention_days_from_cfg(cfg),
    )


@router.get("/v1/admin/pending-route")
def admin_pending_route(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: str = Depends(require_admin_key),
):
    """PENDING_ROUTE 人工分类队列分页列表（2.1 F-4，WP3 队列的管理面出口）。

    与既有低置信兜底队列（GET /v1/admin/inbox）互不可见（F-4）——evidence 类
    条目不出现在本列表，反之亦然。
    """
    from sgme.operations.routing_inbox import list_pending_route as list_pending_route_op

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(list_pending_route_op, mem_conn, limit=limit, offset=offset)


@router.post("/v1/admin/pending-route/{entry_id}/resolve")
def admin_pending_route_resolve(
    entry_id: int,
    request: Request,
    payload: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """人工收尾一条 PENDING_ROUTE：判定落点。

    Body：``{"resolved_to": "memory|wiki|skill|project|discard|constraint|<去向>"}``
    （必填，缺省 → operations 层 ERR_INVALID_ARGS → 400）；可选
    ``{"reviewer": "..."}`` 留痕 resolved_by。已处理/不属于本队列 → 400 / 404。
    """
    from sgme.operations.routing_inbox import resolve_route as resolve_route_op

    body = payload or {}
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(
        resolve_route_op,
        mem_conn,
        entry_id,
        body.get("resolved_to"),
        reviewer=body.get("reviewer"),
    )
