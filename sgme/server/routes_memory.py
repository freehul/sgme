"""server/routes_memory.py：MemoryHub 端点。

- POST /v1/append    L0 捕获（Agent Key）
- POST /v1/inject    记忆注入（Agent Key）
- POST /v1/search    检索（Agent Key）
- GET  /v1/memory/{memory_id}  单条记忆 + 溯源（Agent Key）
- GET  /v1/sessions/{file_id}  L0 原文读取（Agent Key，0.8 ST-9）
- GET  /v1/timeline   时间线视图（Agent Key，2.1 §7.4 / WP6）
- GET  /v1/health    健康检查（Bearer 即可，不强制 X-API-Key）
"""
from __future__ import annotations

import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

logger = logging.getLogger("sgme.server.routes_memory")

from sgme import config as sgme_config
# 规范：operations 一律走完整子模块路径导入（包级不扁平导出操作函数）
# ——详见 operations/__init__.py「导入规范」。
from sgme.operations.health import health as health_operation
from sgme.operations.health import http_payload as health_http_payload
from sgme.operations.memory import get_http_payload as memory_get_http_payload
from sgme.operations.memory import get_memory as get_memory_operation
from sgme.operations.memory import delete_memory as delete_memory_operation
from sgme.operations.memory import reject_memory as reject_memory_operation
from sgme.operations.memory import unreject_memory as unreject_memory_operation
from sgme.operations.append import append_l0 as append_l0_operation
from sgme.operations.inject import inject as inject_operation
from sgme.operations.answer import answer as answer_operation
from sgme.operations.search import http_payload as search_http_payload
from sgme.operations.search import search as search_operation
from sgme.operations.session import get_raw_file_content as get_raw_file_content_operation
from sgme.server.app import AgentKeyStore, api_error, require_agent_key, require_bearer, run_operation

router = APIRouter()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- 请求/响应模型 ----------

class AppendRequest(BaseModel):
    session_key: str
    agent_id: str | None = None
    agent_model: str | None = None  # T-43：声明的提炼模型（provider/model），未传则按 agent_id 反查
    started_at: str
    ended_at: str | None = None
    source_type: str = "session"
    content: str
    metadata: dict[str, Any] | None = None


class InjectRequest(BaseModel):
    # 2.1 注入分层（D21-31）：profile = I1/I2/I3 层组合，缺省 None → 服务端按
    # "i1i2i3" 三层注入。mode 入参已移除（旧值 daily/coding/work/full 不再接受，
    # 由 operations 层单点校验为 ERR_INVALID_ARGS）；旧客户端仍发 mode 时按
    # Pydantic 额外字段忽略（不再影响内容选择）。
    profile: str | None = None
    # D-49（2026-11-05）：注入预算（token 估算）——显式传入且超限时按
    # core > 模板 section > persona_block 裁剪；不传（None）= 不裁剪，行为完全不变
    max_tokens: int | None = None
    custom_filter: dict | None = None
    # D-72：可选会话历史（时间正序 {role, content}）——传入才判冷场并附加修复提示，
    # 不传保持既有响应完全不变
    history: list[dict] | None = None
    # D-72：调用方已消费过本次冷场修复提示 → 传 true 避免重复提示
    already_repaired: bool = False
    # D-100 / T-516 C3（2026-12-10）：显式传 project_id 时附带该项目卡（**不默认注入**；
    # 注入是读路径，不受 refine.project_card.enabled 影响——那个开关只管 C2 自动写入）。
    project_id: str | None = None


class SearchRequest(BaseModel):
    query: str
    scopes: list[str] = Field(default_factory=lambda: ["memory", "skills"])
    dimensions: list[str] | None = None
    match: str = "any"
    # T-463③：limit 曾有负值直通 data 层（SQLite LIMIT -1 = 无限制），一次检索
    # 可拉全库。入口收敛为 0..50；operations 层再做一次 clamp（直调/其他入口兜底）。
    limit: int = Field(default=10, ge=0, le=50)
    include_sources: bool = True
    # D-26 / T6（2026-11-13）：记忆层 occurred_at 绝对时间窗（ISO8601，不做相对时间）
    since: str | None = None
    until: str | None = None



class AnswerRequest(BaseModel):
    """T-149：聚合答案请求（question_type 缺省自动分派）。"""

    query: str
    question_type: str | None = None  # temporal / aggregate / generic / None=自动
    limit: int = 8


# ---------- POST /v1/append ----------

@router.post("/v1/append")
def append_session(
    payload: AppendRequest,
    request: Request,
    auth_key: str = Depends(require_agent_key),
):
    """L0 捕获：写 raw 文件 + raw_files 索引。

    v0.7：业务逻辑已下沉 ``sgme.operations.append``，本函数只做协议翻译。
    幂等：同 session_key + 同 started_at → 不重复生成文件段，返回既有 file_id。
    同 session_key + 不同 started_at → 追加到既有文件（status 重置为 new）。

    B35 溯源兜底（2026-08-11）：body.agent_id 缺省时按鉴权 key 反查——
    注册 agt_* key → 绑定 agent_id；env 主 key/admin key → "default"。
    关掉「HTTP 调用不报 agent_id 就落 NULL」的口子。
    """
    cfg = request.app.state.cfg
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    session_conn: sqlite3.Connection = request.app.state.session_conn
    store: AgentKeyStore = request.app.state.key_store

    agent_id = payload.agent_id or store.resolve_agent_id(auth_key)
    # T-43：agent_model 显式传 → 用之；未传 → 按 agent_id 反查注册声明
    agent_model = payload.agent_model or store.resolve_agent_model(agent_id)

    return run_operation(
        append_l0_operation,
        session_key=payload.session_key,
        started_at=payload.started_at,
        content=payload.content,
        source_type=payload.source_type,
        ended_at=payload.ended_at,
        agent_id=agent_id,
        metadata=payload.metadata,
        agent_model=agent_model,
        cfg=cfg,
        mem_conn=mem_conn,
        session_conn=session_conn,
    )


# ---------- POST /v1/inject ----------

@router.post("/v1/inject")
def inject_memories(
    payload: InjectRequest,
    request: Request,
    auth_key: str = Depends(require_agent_key),
):
    """记忆注入：按 I1/I2/I3 分层拼装 blocks（D21-31，mode 已移除）。

    v0.7：业务逻辑已下沉 ``sgme.operations.inject``，本函数只做协议翻译。
    T-252：按鉴权 key 反查请求方 agent_id（与 search 路由同款反查）→ 传 caller，
    供记忆调用统计（source='inject'）记录；未注册 key → None（操作层回落 unknown）。
    D-49（2026-11-05）：max_tokens 显式透传操作层做预算门控（缺省 None → 不裁剪）。
    D21-31（2026-12-02）：``profile`` 缺省 None → 服务端按 ``i1i2i3`` 三层注入；
    单层/组合由 operations 层解析，未知值（含旧模板名）→ 400 ERR_INVALID_ARGS。
    """
    cfg = request.app.state.cfg
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    store: AgentKeyStore = request.app.state.key_store

    return run_operation(
        inject_operation,
        mem_conn,
        cfg,
        custom_filter=payload.custom_filter,
        # 2.1 注入分层（D21-31）：None=默认 i1i2i3；值域校验在 operations 层
        profile=payload.profile,
        caller=store.resolve_agent_id(auth_key),
        # D-72：历史/修补状态仅在请求体显式携带时透传（缺省 None/False → 行为不变）
        history=payload.history,
        already_repaired=payload.already_repaired,
        # D-49：注入预算门控（缺省 None → 不裁剪，行为完全不变）
        max_tokens=payload.max_tokens,
        # D-100 C3：显式传项目卡（None → 与今天字节级一致）
        project_id=payload.project_id,
    )


# ---------- POST /v1/search ----------

@router.post("/v1/search")
def search_memories(
    payload: SearchRequest,
    request: Request,
    auth_key: str = Depends(require_agent_key),
):
    """检索：四层（memory 记忆 + wiki 场景 + wiki_pages 知识库），标签过滤 + FTS5 BM25 + 向量 + RRF。

    v0.7：业务逻辑已下沉 ``sgme.operations.search``，本函数只做协议翻译；
    响应经 ``search_http_payload`` 投影为 HTTP 历史契约形态。
    T-34：wiki_pages 层经 wiki_conn 注入（wiki 扩展未挂载时为空结果，不影响整体）。
    T-140：按鉴权 key 反查请求方 agent_id（多 Agent scope 隔离；默认全通）。
    """
    cfg = request.app.state.cfg
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    session_conn: sqlite3.Connection = request.app.state.session_conn
    wiki_conn: sqlite3.Connection | None = getattr(request.app.state, "wiki_conn", None)
    store: AgentKeyStore = request.app.state.key_store

    data = run_operation(
        search_operation,
        mem_conn,
        session_conn,
        cfg,
        query=payload.query,
        scopes=payload.scopes,
        dimensions=payload.dimensions,
        match=payload.match,
        limit=payload.limit,
        include_sources=payload.include_sources,
        since=payload.since,
        until=payload.until,
        wiki_conn=wiki_conn,
        # T-112：技能层走 skills.db（FTS5 + 持久化向量）；禁用时为 None，操作层回退内存索引
        skills_conn=getattr(request.app.state, "skills_conn", None),
        # T-140：鉴权 key → 绑定 agent_id（未注册/主 key → "default"）
        agent_id=store.resolve_agent_id(auth_key),
    )
    return search_http_payload(data)


# ---------- POST /v1/answer（T-149） ----------

@router.post("/v1/answer")
def answer_question(
    payload: AnswerRequest,
    request: Request,
    _: str = Depends(require_agent_key),
):
    """聚合答案：检索 + 题型分派 + LLM 生成（跨会话聚合/时序推理）。

    v0.7 分层：业务在 ``sgme.operations.answer``，本端点只做协议翻译。
    LLM 全链不可用时 operations 返回 ERR_LLM_UNAVAILABLE（503 语义）。
    """
    cfg = request.app.state.cfg
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    session_conn: sqlite3.Connection = request.app.state.session_conn
    return run_operation(
        answer_operation,
        mem_conn,
        session_conn,
        cfg,
        query=payload.query,
        question_type=payload.question_type,
        limit=min(payload.limit, 20),
    )


# ---------- GET /v1/memory/{memory_id} ----------

@router.get("/v1/memory/{memory_id}")
def get_memory(
    memory_id: str,
    request: Request,
    _: str = Depends(require_agent_key),
):
    """单条记忆 + 溯源 + 归档链 + 事件上下文。

    v0.7：业务逻辑已下沉 ``sgme.operations.memory``，本函数只做协议翻译。
    响应体与 v0.6 逐字段等价（HTTP 是包裹体，与 MCP 的裸记忆对象存在
    历史差异，故需 ``get_http_payload`` 投影）。

    W06（2026-11-08）：顶层新增 ``context``（main_event/facts/causes/
    parent_memory_id/edges），记忆对象顶层新增 facts/causes——纯增量键。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    data = run_operation(get_memory_operation, mem_conn, memory_id)
    return memory_get_http_payload(data)


# ---------- POST /v1/memory/{memory_id}/reject ----------

@router.post("/v1/memory/{memory_id}/reject")
def reject_memory(
    memory_id: str,
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_agent_key),
):
    """用户纠错「不采用」：标记记忆为 rejected（不删除、可恢复）。

    2026-08-06 新增（用户明确：删除会造成更多问题，打标记以后不加载显示）。
    - 数据完整保留，仅 status='rejected'；查询/搜索/候选池一律过滤
    - body: {"reason": "用户说明的纠错原因"}（可选，默认"用户纠错"）
      + {"my_notes": "人工备注"}（D-30 · T-423 可选；None 保留既有备注）
    - 幂等：重复 reject 更新 reason

    v0.7：业务逻辑已下沉 ``sgme.operations.memory``；本端点无 MCP 对端，
    操作 data 即响应体，无需投影。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(
        reject_memory_operation, mem_conn, memory_id,
        reason=(body or {}).get("reason"),
        my_notes=(body or {}).get("my_notes"),
    )


# ---------- POST /v1/memory/{memory_id}/unreject ----------

@router.post("/v1/memory/{memory_id}/unreject")
def unreject_memory(
    memory_id: str,
    request: Request,
    _: str = Depends(require_agent_key),
):
    """撤销「不采用」：恢复为 active（rejected 误操作时用）。

    v0.7：业务逻辑已下沉 ``sgme.operations.memory``；本端点无 MCP 对端，
    操作 data 即响应体，无需投影。
    """
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(unreject_memory_operation, mem_conn, memory_id)


# ---------- POST /v1/memory/{memory_id}/delete（D-44 / D-54 两态删除） ----------

@router.post("/v1/memory/{memory_id}/delete")
def delete_memory(
    memory_id: str,
    request: Request,
    body: dict | None = None,
    key: str = Depends(require_agent_key),
):
    """删除两态（D-44）：logical（默认，可恢复）/ purge（不可恢复）。

    - body: {"mode": "logical"|"purge", "reason": "...", "confirm": "彻底删除"}
    - agent key 只能 logical；purge 必须 admin key + 确认词（WebUI 现场确认的
      服务端强制面），且结果带「剩余副本」清单（备份/L0 原件）。
    """
    body = body or {}
    mode = str(body.get("mode") or "logical")
    store: AgentKeyStore = request.app.state.key_store
    is_admin = store.is_admin(key)
    if mode == "purge" and not is_admin:
        raise api_error(
            "ERR_FORBIDDEN", "彻底删除只能由管理员触发（agent 只能逻辑删除）"
        )
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    return run_operation(
        delete_memory_operation, mem_conn, memory_id,
        mode=mode,
        reason=body.get("reason"),
        triggered_by="user",
        agent_id=store.resolve_agent_id(key),
        admin=is_admin,
        confirm_phrase=body.get("confirm"),
    )


# ---------- GET /v1/sessions/{file_id} ----------

@router.get("/v1/sessions/{file_id}")
def get_session_raw(
    file_id: str,
    request: Request,
    _: str = Depends(require_agent_key),
):
    """L0 原文读取：按 file_id 取回会话原文全文（契约 §4.7，0.8 ST-9）。

    纯只读，无副作用。响应 ``{file_id, session_key, agent_id, content}``——
    元数据取自 session.db 的 raw_files，正文从磁盘 ``raw/sessions/{file_id}.md`` 读。

    **不做鉴权归属校验**：单用户语义下 agent key 可读任何 file_id
    （与 SCSM 契约一致，多租户留待 v2）——这是契约 §4.7 的明确要求，不是遗漏。

    业务逻辑在 ``sgme.operations.session``（与 admin 版 §5.6.2 共用同一实现），
    本函数只做协议翻译：取依赖 → 调 operation → run_operation 翻译错误码。
    file_id 不存在 → ERR_NOT_FOUND → HTTP 404。
    """
    session_conn: sqlite3.Connection = request.app.state.session_conn

    return run_operation(
        get_raw_file_content_operation,
        session_conn,
        file_id,
        sgme_config.RAW_DIR,
    )


# ---------- GET /v1/timeline（2.1 §7.4 时间线视图，WP6） ----------

@router.get("/v1/timeline")
def list_timeline_view(
    request: Request,
    scope: str = "user",
    owner_role_id: str | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    limit: str | None = None,
    offset: str | None = None,
    _: str = Depends(require_agent_key),
):
    """时间线视图：记忆侧 + wiki 侧事件按 occurred_at 归并排序（2.1 §7.4 / 附录 E-4）。

    - 查询参数 ``scope/owner_role_id/from/to/limit/offset``；``from`` 是 Python
      保留字，以 ``Query(alias="from")`` 映射（同 /v1/admin/stats/detail 先例）；
    - ``scope=agent`` 时 ``owner_role_id`` **必填**：这里在入口层先做 422 预检
      （§9 / E-4「不返回空列表装作没数据」；operations 层同口径校验给
      ERR_INVALID_ARGS，供 MCP 等无 HTTP 状态码语义的入口消费——HTTP 侧的
      422 语义由本预检保证，ERROR_CODES 无 422 映射属既有事实，不改）；
    - ``occurred_at IS NULL`` 的条目恒排末尾并标 ``time_unknown=true``；
    - ``occurred_precision=approx`` 的条目带 ``occurred_display="约 YYYY"``（P-4）。
    """
    # 入口预检：agent 视角缺归属 → 422（统一 error 信封，ST-22④ 结构）
    if (scope or "").strip() == "agent" and not (owner_role_id or "").strip():
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "ERR_INVALID_ARGS",
                    "message": "scope=agent 时 owner_role_id 必填（角色基线只返回该角色的条目）",
                }
            },
        )
    from sgme.operations.timeline import list_timeline as list_timeline_operation

    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    wiki_conn: sqlite3.Connection | None = getattr(request.app.state, "wiki_conn", None)
    return run_operation(
        list_timeline_operation,
        mem_conn,
        wiki_conn,
        scope=scope,
        owner_role_id=owner_role_id,
        from_ts=from_,
        to_ts=to,
        limit=limit,
        offset=offset,
    )


# ---------- GET /v1/health ----------

@router.get("/v1/health")
def health_check(request: Request):
    """健康检查：Bearer 即可（不强制 X-API-Key）。

    返回提炼水位 watermark_age_sec + queue_depth + 心跳字段（stalled / heartbeat_ok）。

    v0.7：业务逻辑已下沉至 ``sgme.operations.health``，本函数只做协议翻译——
    从 app.state 取依赖 → 调 operation → 投影为 HTTP 历史契约形态。
    响应体与 v0.6 逐字段等价（HTTP 的 refinement 是重组超集，与 MCP 原始透传版
    存在历史差异，故需 http_payload 投影；统一属 v0.8 议题，详见 operations/health.py）。
    """
    require_bearer(request)
    cfg = request.app.state.cfg
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    session_conn: sqlite3.Connection = request.app.state.session_conn

    credentials_conn = getattr(request.app.state, "credentials_conn", None)
    data = run_operation(
        health_operation, mem_conn, session_conn, cfg, credentials_conn=credentials_conn
    )
    return health_http_payload(data)
