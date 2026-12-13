"""sgme/mcp_server.py：SGME MCP Server（Model Context Protocol）。

与 HTTP API 同一套业务逻辑（复用 engine/storage 业务层，模块化重构 B30 后
不再依赖 server/routes_*），提供 MCP 协议出口（streamable HTTP transport），
SCSM / 其他 Agent 可经 MCP 调用。

统一服务原则（2026-08-04 用户决策）：
- HTTP API 与 MCP 两套接口都提供服务，功能等价
- MCP 工具：append / inject / search / memory_get / memory_reject / memory_unreject /
  refine_trigger /
  refine_batch / refine_status / stats / health / config_get / config_update / agent_onboarding
- 鉴权：MCP 工具内自行校验 X-API-Key（读环境变量 SGME_AGENT_KEY / SGME_ADMIN_KEY）

Trae 通知兼容（ST-23⑤，2026-08-11）：
- 官方 SDK 把 ClientNotification 定义为 method 字面量严格枚举的判别联合，
  Trae 等客户端发送的非标准通知（如 notifications/trae/session_stop）校验失败，
  每来一条刷一条 WARNING 日志、事件语义丢失。
- 本模块在 build_mcp_server 时对 mcp.types.ClientNotification 打一次宽容补丁
  （联合末尾追加 method 任意字符串的兜底成员）：已知通知仍走原类型，
  未知通知静默接受——协议层宽容，符合 MCP「通知可扩展」的精神。

模块化重构 B30（2026-08-07）：MCP 曾反向 import server/routes_* 复用处理函数
（append_session/_persist_memories/CONFIG_SECTIONS），形成 server ↔ mcp_server 包级环。
现全部归位业务层：append → engine.pipeline.append_l0；refine → engine.pipeline；
stats → storage.stats_dao；config → sgme.config。依赖方向：mcp_server → 业务层，
与 HTTP 路由平级（入口不依赖入口）。
"""
from __future__ import annotations

import functools
import hashlib
import inspect
import json
import logging
import os
import sys
from typing import Any, Callable, Dict

import anyio
from mcp.server.fastmcp import Context

from sgme import config as sgme_config
from sgme.net_guard import const_eq, is_default_key_from_remote
from sgme.security_log import mask_key
from sgme.startup_guard import evaluate_bind_security

logger = logging.getLogger("sgme.mcp")


def tool(fn: Callable[..., Any]) -> Callable[..., Any]:
    """同步 MCP 工具包装器（T-155：把同步执行移出事件循环）。

    背景：MCP Python SDK 1.29.x（func_metadata.call_fn_with_arg_validation）
    对同步工具**直接在事件循环线程上执行**（无线程池）——SGME 30+ 个工具全是
    同步函数做 SQLite I/O，慢查询（如 skill_search 实测 19.7s）会冻结整个
    9913 端口（连鉴权中间件的 403 都无法返回），即 MCP 9913 周期性僵死
    的可观测形态。

    方案：注册前把同步函数包成 async def，经 ``anyio.to_thread.run_sync``
    丢到线程池执行；``functools.wraps`` 保留原签名/annotations/__wrapped__，
    使 FastMCP 的 ``_is_async_callable`` 判 async、``find_context_parameter``
    （get_type_hints 跟踪 __wrapped__）照常注入 Context——工具内 ctx 反查
    agent_id 的既有语义（PR#2）不受影响。async 工具原样透传（本项目暂无）。

    线程安全前提：mem/session/wiki/skills 连接均经 db.init_databases 以
    check_same_thread=False 创建（sgme/data/db.py），跨线程共享是既有事实
    （HTTP 通道 threadpool 同样共用）。
    """
    if inspect.iscoroutinefunction(fn):
        return fn

    @functools.wraps(fn)
    async def _run(*args: Any, **kwargs: Any) -> Any:
        return await anyio.to_thread.run_sync(
            lambda: fn(*args, **kwargs), limiter=_get_tool_io_limiter()
        )

    return _run


# 工具线程池限速器：SGME 是单用户本地服务，容量 20 足够（防极端并发打满默认 40 线程）。
# CapacityLimiter 绑定事件循环（anyio 4.x），须延迟到首次工具调用时在循环内创建。
_TOOL_IO_LIMITER: anyio.CapacityLimiter | None = None


def _get_tool_io_limiter() -> anyio.CapacityLimiter:
    global _TOOL_IO_LIMITER
    if _TOOL_IO_LIMITER is None:
        _TOOL_IO_LIMITER = anyio.CapacityLimiter(20)
    return _TOOL_IO_LIMITER

# 允许外部注入 app 状态（create_app 时设置）
_app_state: Dict[str, Any] = {}


def _usage_caller(ctx: "Context | None") -> str:
    """工具实现内反查调用方（T-174；照 ``append`` 的 PR#2 先例）。

    鉴权 key 由 ``ApiKeyMiddleware`` 写入 ``request.state.api_key`` → 反查 agent_id；
    直调（无 HTTP 上下文）或反查失败 → ``unknown``（统计不得阻断主链路）。
    """
    try:
        req = ctx.request_context.request if ctx is not None else None
        key = getattr(req.state, "api_key", None) if req is not None else None
        store = _app_state.get("key_store")
        if store is None:
            return "unknown"
        return store.resolve_agent_id(key) or ("anonymous" if key is None else "unknown")
    except Exception:
        return "unknown"


def _cred_caller(ctx: "Context | None") -> tuple[str, bool]:
    """凭据模块调用方 (agent_id, is_admin)：按 API key 反查（D-37 v1.1）。

    直调（无 HTTP 上下文）或反查失败 → ("unknown", False)：只能读 scope=all 的项，
    不会误放行 admin-only 凭据（fail-closed）。
    """
    try:
        req = ctx.request_context.request if ctx is not None else None
        key = getattr(req.state, "api_key", None) if req is not None else None
        store = _app_state.get("key_store")
        if store is None:
            return "unknown", False
        is_admin = bool(store.is_admin(key))
        agent_id = store.resolve_agent_id(key) or ("default" if is_admin else "unknown")
        return agent_id, is_admin
    except Exception:
        return "unknown", False


def _record_search_usage(query: str, hits, ctx: "Context | None") -> None:
    """T-174：检索层消费记录（含命中数/首条命中；中间件不记 search——拿不到结果）。"""
    try:
        from sgme.operations.skill_usage import record_skill_usage, search_note

        conn = _app_state.get("mem_conn")
        if conn is None:
            return
        top = hits[0].get("name") if hits else None
        record_skill_usage(
            conn, "search", "-", _usage_caller(ctx),
            note=search_note(query, len(hits or []), top),
        )
    except Exception:
        pass  # 统计是旁路：任何失败不得影响检索

# Trae 通知宽容补丁的幂等开关（ST-23⑤，进程级只打一次）
_NOTIFICATION_PATCHED: bool = False


def bind_app_state(state: Dict[str, Any]) -> None:
    """绑定 FastAPI app.state（cfg/mem_conn/session_conn/wiki_conn），供 MCP 工具复用。"""
    _app_state.clear()
    _app_state.update(state)


def _require_admin(ctx: "Context | None" = None) -> tuple[bool, str]:
    """校验调用方是否持管理员 Key（请求级，SGME_ADMIN_KEY）。

    通过 ApiKeyMiddleware 写入 request.state.api_key 的反查 key，
    与 AgentKeyStore.is_admin 比对。HTTP 传输层（部署态）每次调用都带
    X-API-Key → request.state.api_key 必有意义；直调（无 HTTP 上下文、
    ctx 无 request）无法反查 → 拒绝（安全默认，避免无鉴权直调绕过写侧）。
    """
    presented: str | None = None
    if ctx is not None:
        try:
            req = ctx.request_context.request
            if req is not None:
                presented = getattr(req.state, "api_key", None)
        except Exception:
            presented = None
    if not presented:
        return False, "无法解析调用方 Key：写侧工具需经 MCP 鉴权中间件携带 X-API-Key 调用"
    key_store = _app_state.get("key_store")
    if key_store is not None and key_store.is_admin(presented):
        return True, ""
    # 兜底：无 key_store 时比对环境变量（与仓库既有 _require_admin 语义兼容）
    # T-261（S6）：常数时间比较（先 encode 再比对，防非 ASCII 触发 TypeError 500）
    admin_key = os.environ.get("SGME_ADMIN_KEY")
    if admin_key and const_eq(presented, admin_key):
        return True, ""
    return False, "需要管理员 Key（SGME_ADMIN_KEY）才能执行写侧操作"


def _reindex_skills_db() -> None:
    """写后同步 skills.db（T-215）：让 skill_put 立刻可被 skill_search/list 看见。"""
    try:
        from sgme.operations.skills import reindex_after_write

        reindex_after_write(
            _app_state.get("cfg") or {},
            _app_state.get("skills_conn"),
            _app_state.get("wiki_conn"),
        )
    except Exception:
        pass  # 写侧成功不因索引同步失败而报错


def _purge_deleted_skill(name: str, hard: bool) -> dict:
    """删除动作立即贯通到 skills.db（2026-11-06，与 HTTP 端点同款）。

    hard → 清 skills / skill_vectors / skill_uses；soft → status=deprecated。
    库侧失败只吞掉（盘上 git commit 是真相源，下轮 sync_index 能自愈）。
    """
    conn = _app_state.get("skills_conn")
    if conn is None:
        return {}
    try:
        from sgme.data import skills_dao

        if hard:
            skills_dao.delete_skill(conn, name)
        else:
            skills_dao.set_status(conn, name, "deprecated")
        conn.commit()
        return {"db_purged": True} if hard else {"status": "deprecated"}
    except Exception:
        return {}


class ApiKeyMiddleware:
    """MCP streamable-http 传输层鉴权中间件（PR#1，2026-08-11；T-155 改纯 ASGI）。

    与 HTTP 通道 require_agent_key 同规则、同设施（AgentKeyStore.is_agent）：
    - X-API-Key 缺失或无效 → 403 ERR_FORBIDDEN
    - env agent key / admin key / 注册 agt_* key → 放行
    - 校验通过后把 key 写入 scope["state"]["api_key"]（工具内反查溯源用，PR#2；
      Starlette Request.state 与 ASGI scope["state"] 共享同一 dict——HTTP 与
      MCP 同进程共享连接已是既有事实，scope state 不引入新的共享面）

    T-155（2026-09-08）：弃用 starlette BaseHTTPMiddleware 基类——它对每个请求
    起 anyio 任务并经内存流桥接响应，与 SSE 长流（streamable-http 全部响应是
    EventSourceResponse）组合是社区已知死锁高危形态（任务组收尾互相等待）。
    纯 ASGI 只在 scope 上写一个键、403 直接经 send 下发，零桥接零死锁面。
    """
    # ST-55 / T-263：LLM 工具低限清单（§2.8-2）；其余 MCP 工具显式声明
    # 「本期仅 per-key 120/min 兜底」（P2 登记细粒度扩展）。
    _TOOL_LIMIT_KEY = "llm_mcp_tool_limits"

    def __init__(self, app, key_store, conn=None, *, tool_limiter=None, cfg_getter=None, audit_log=None):
        self.app = app
        self._key_store = key_store
        self._conn = conn  # T-163：接口调用统计连接（None=禁用统计）
        # T-263：共享工具低限桶 / 每请求读阈值 / 审计叶子（全部可选，测试与旧调用方兼容）
        self._tool_limiter = tool_limiter
        self._cfg_getter = cfg_getter or (lambda: {})
        self._audit_log = audit_log

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # 与 BaseHTTPMiddleware 版对齐：逐头取一次 X-API-Key（http.headers 是小写键重复列表）
        headers = scope.get("headers") or []
        key = None
        for h_name, h_value in headers:
            if h_name == b"x-api-key":
                key = h_value.decode("latin-1")
                break
        if not self._key_store.is_agent(key):
            # 鉴权失败：先发响应开始再发 body（ASGI 契约），鉴权拦截不透传任何上游字节
            await self._send_forbidden(
                send,
                "缺失或无效的 X-API-Key：请携带 Agent Key"
                "（环境变量 SGME_AGENT_KEY 或经 /v1/admin/agents 注册）",
            )
            return
        # F-3（2026-09-24 深度审查）：默认开发 Key 仅限本机回环——与 HTTP 侧
        # （server/app.py require_agent_key → _reject_default_key_from_remote）
        # 同策略、同实现（sgme.net_guard）。此前该限制只在 HTTP 侧落地，
        # MCP 侧默认 Key 远程可用，构成鉴权缺口（实测 MCP 默认 Key + 远程 → 200）。
        client = scope.get("client")
        client_host = client[0] if client else None
        if is_default_key_from_remote(self._key_store, key, client_host):
            await self._send_forbidden(
                send,
                "检测到默认开发 Key 来自非本机来源：远程调用禁止使用默认 Key。"
                "请设置环境变量 SGME_AGENT_KEY / SGME_ADMIN_KEY 为自定义 Key 后重试"
                "（本机 127.0.0.1 调用不受影响）",
            )
            return
        # 供工具内 resolve_agent_id 反查（PR#2）——Request.state 即 scope["state"] 视图
        scope.setdefault("state", {})["api_key"] = key
        # ST-55 / T-263：4 工具低限（在统计之前做——两者共享一次 body 缓存重放：
        # 工具检查缓存 body 存 self._pending_replay，统计路径优先消费该缓存，
        # 避免对原始 receive 二次读导致 body 丢失。SSE 不受阻：判定在请求期、
        # 超限直接 429 短路，不进入流式响应）
        self._pending_replay = None
        if self._tool_limiter is not None and scope.get("method") == "POST":
            limited = await self._check_tool_rate_limit(scope, receive, key, send)
            if limited:
                return
        # T-163：tools/call 调用统计（优先消费工具低限缓存的 body 重放；全静默）
        if self._conn is not None and scope.get("method") == "POST":
            receive = await self._wrap_receive_with_usage(
                scope, self._pending_replay or receive, key
            )
        elif self._pending_replay is not None:
            # 统计未启用：工具低限缓存的重放直接接回调用链（body 不丢）
            receive = self._pending_replay
        await self.app(scope, receive, send)

    @staticmethod
    async def _send_forbidden(send, message: str) -> None:
        """下发 403 ERR_FORBIDDEN JSON（鉴权拦截统一出口，不透传任何上游字节）。"""
        body = json.dumps(
            {"error": {"code": "ERR_FORBIDDEN", "message": message}},
            ensure_ascii=False,
        ).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("latin-1")),
            ],
        })
        await send({"type": "http.response.body", "body": body})

    async def _check_tool_rate_limit(self, scope, receive, key, send) -> bool:
        """ST-55 / T-263：4 工具低限（§2.8-2）。命中超限 → 429 自建 JSON 并返回 True。

        读 body 解析 ``tools/call`` 的 ``params.name`` 后完整重放（与 T-163 统计
        同一缓存重放模式；本方法与统计各自包装 receive 会双重读——这里改为
        复用统计的缓存：直接再读一次原始 receive 会丢 body。因此本检查只在
        统计包装【未】启用时自己做轻量解析（缓存一次性读 + 重放）。
        其余 MCP 工具显式声明：本期仅 per-key 120/min 兜底（P2 登记细粒度）。
        """
        import json as _json

        server = (self._cfg_getter() or {}).get("server", {}) or {}
        limits = server.get(self._TOOL_LIMIT_KEY)
        if not isinstance(limits, dict) or not limits:
            return False
        # 读 body（一次性缓存 + 重放；与统计互斥路径，见上）
        chunks: list[bytes] = []
        pending: list[dict] = []
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                pending.append(message)
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        tool_name: str | None = None
        try:
            if b"tools/call" in body:
                payload = _json.loads(body)
                params = payload.get("params") or {}
                tool_name = params.get("name")
        except Exception:  # noqa: BLE001——解析失败不限流不阻塞（fail-open）
            tool_name = None
        consumed = False

        async def replay():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": body, "more_body": False}
            if pending:
                return pending.pop(0)
            return await receive()

        # 未命中清单 / 解析不出工具名：缓存重放交还调用链（统计路径复用），放行
        if tool_name is None or tool_name not in limits:
            self._pending_replay = replay
            return False
        try:
            limit = int(limits[tool_name])
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0:
            self._pending_replay = replay
            return False
        allowed, retry = self._tool_limiter.is_allowed(f"{tool_name}:{key}")
        if allowed:
            self._pending_replay = replay
            return False
        # 超限：429 自建 JSON（D8，与 SecurityGate 同形态）；审计记一条
        if self._audit_log is not None:
            try:
                from datetime import datetime as _dt

                self._audit_log.record_rate_limited(
                    mask_key(key), scope="mcp_tool", limit=limit,
                    now=_dt.now().astimezone(),
                )
            except Exception:  # noqa: BLE001
                pass
        await self._send_429(send, max(1, int(retry) + 1))
        return True

    @staticmethod
    async def _send_429(send, retry_after: int) -> None:
        """429 ERR_RATE_LIMITED（D8 自建 JSON，与 SecurityGate 同形态）。"""
        body = json.dumps(
            {"error": {"code": "ERR_RATE_LIMITED",
                        "message": f"工具调用过于频繁，请 {retry_after} 秒后重试"}},
            ensure_ascii=False,
        ).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 429,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("latin-1")),
                (b"retry-after", str(retry_after).encode("latin-1")),
            ],
        })
        await send({"type": "http.response.body", "body": body})

    async def _wrap_receive_with_usage(self, scope, receive, key):
        """T-163：读取 POST body（完整缓存）→ 解析 tools/call → 记录 → 返回重放版 receive。

        与工具实现完全解耦（不依赖 ctx / contextvar），stateful/stateless 会话
        模式下行为一致。body 标准缓存重放（与 Starlette Request.body() 同模式）：
        应用读到的仍是原文，请求行为零变化；解析/记录任何异常均被吞掉。
        """
        chunks: list[bytes] = []
        pending: list[dict] = []
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                pending.append(message)  # 罕见（disconnect 等）：缓存后按序补发
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        try:
            self._record_tools_call(body, key, scope)
        except Exception:
            pass  # 统计是旁路：任何失败不得影响请求
        consumed = False

        async def replay():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": body, "more_body": False}
            if pending:
                return pending.pop(0)
            return await receive()

        return replay

    def _record_tools_call(self, body: bytes, key: str | None, scope) -> None:
        """解析 JSON-RPC body：method==tools/call 时记一条 mcp 统计（其余静默跳过）。"""
        if self._conn is None:
            return
        if b"tools/call" not in body:  # 快速短路：initialize / tools/list 等
            return
        import json as _json

        from sgme.operations.usage import record_usage

        try:
            data = _json.loads(body)
        except Exception:
            return
        if not isinstance(data, dict) or data.get("method") != "tools/call":
            return
        params = data.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        if not name or not isinstance(name, str):
            return
        caller = None
        try:
            caller = self._key_store.resolve_agent_id(key)
        except Exception:
            caller = None
        caller = caller or "unknown"
        client = scope.get("client")
        ip = client[0] if client else None
        record_usage(self._conn, "mcp", name, caller, ip)
        self._record_skill_call(name, params, caller, ip)

    def _record_skill_call(self, name, params, caller, ip) -> None:
        """T-174：技能消费统计（技能名维度，MCP 侧）。

        - 记可由「工具名 + 参数」推导的三层（digest / get / materialize）；
          ``skill_search`` 要记命中结果，由工具实现侧记（见 operations/skill_usage.py）
        - 物化层额外记目标目录**类型**（Windows 盘符路径落到 Linux 服务端 = 缺陷信号）
        - 全静默：统计是旁路，任何失败不得影响请求
        """
        try:
            if self._conn is None:
                return
            from sgme.operations.skill_usage import (
                extract_mcp_middleware_call,
                record_skill_usage as _record,
            )

            args = params.get("arguments") if isinstance(params, dict) else None
            parsed = extract_mcp_middleware_call(name, args)
            if parsed:
                layer, skill, note = parsed
                _record(self._conn, layer, skill, caller, note=note, ip=ip)
        except Exception:
            pass  # 统计是旁路：任何失败不得影响请求


def _env_flag(name: str) -> bool:
    """布尔环境变量：1 / true / yes（大小写不敏感）= 真；其余（含未设置）= 假。

    与 sgme/__main__.py 的 _env_flag 同口径（判定逻辑本身不在此复制——
    bind 安全判定一律委托 evaluate_bind_security）。
    """
    return (os.environ.get(name) or "").strip().lower() in {"1", "true", "yes"}


def _enforce_mcp_bind_guard(host: str | None, certfile: str | None,
                            keyfile: str | None) -> None:
    """T-469①：MCP 9913 启动前网络边界判定（不起端口、不复制判定逻辑）。

    复用 HTTP 侧 ``evaluate_bind_security``，口径完全一致：
    - 回环 bind → 放行（本机开发零回归）；
    - 非回环 bind + cert/key 齐备 → 放行（uvicorn 以 HTTPS 启动 MCP）；
    - 非回环 bind + 无 TLS + SGME_ALLOW_PLAINTEXT=1 → 放行但 stderr 强告警；
    - 其余 → 拒绝启动（SystemExit(2)，与 HTTP 侧退出码一致）。

    TLS env 沿用 HTTP 侧 SGME_TLS_CERT / SGME_TLS_KEY / SGME_ALLOW_PLAINTEXT：
    MCP 与 HTTP 同进程同部署，一份 TLS 配置覆盖两个端口；拆成独立的
    SGME_MCP_TLS_* 只会制造「HTTP 加密、MCP 明文」的半配置状态，且要求运维
    两处同步。向后兼容：HTTP 侧已设 TLS 的既有部署对 MCP 自动生效。
    """
    decision = evaluate_bind_security(
        host,
        certfile=certfile,
        keyfile=keyfile,
        allow_plaintext=_env_flag("SGME_ALLOW_PLAINTEXT"),
        env_name="SGME_MCP_HOST",
    )
    if decision.action == "refuse":
        print(decision.message, file=sys.stderr)
        raise SystemExit(2)
    if decision.action == "warn":
        print(decision.message, file=sys.stderr)
        logger.warning("MCP 启动边界告警: %s", decision.message)


def run_mcp_server(mcp, key_store, host: str = "127.0.0.1", port: int = 9913,
                   conn=None, certfile: str | None = None,
                   keyfile: str | None = None) -> None:
    """手动启动 MCP streamable-http server（带鉴权中间件，PR#1）。

    替代 mcp.run(transport="streamable-http")——自托管会忽略中间件，
    无法挂 ApiKeyMiddleware。此处显式构建 Starlette app → 加中间件 →
    uvicorn 独立线程跑（与 mount_mcp 原行为一致：daemon 线程、同进程）。

    conn（T-163）：memory.db 连接，传入后启用 tools/call 调用统计；None=禁用。
    certfile/keyfile（T-469①）：成对设置时 uvicorn 以 HTTPS 启动 MCP——
    与 HTTP 侧 __main__.py 的 ssl_certfile/ssl_keyfile 透传同口径，
    使启动守卫的「有 TLS → 放行」判定在 9913 上真实成立。
    """
    import threading
    import uvicorn

    starlette_app = mcp.streamable_http_app()
    starlette_app.add_middleware(
        ApiKeyMiddleware,
        key_store=key_store,
        conn=conn,
        # ST-55 / T-263：4 工具低限（共享桶 + 每请求读阈值 + 审计叶子；缺实例时
        # 内部自动跳过 = 仅 per-key 兜底，向后兼容旧调用方）
        tool_limiter=_app_state.get("security_tool_limiter"),
        cfg_getter=lambda: _app_state.get("cfg") or {},
        audit_log=_app_state.get("security_log"),
    )

    # 请求体上限（ST-55 / T-255，方案 §2.8-1）：框架原生 RequestBodyLimitMiddleware，
    # max_body_bytes<=0 = 不装配（显式关闭）。cfg 经 _app_state 读取（mount_mcp 已绑定）。
    # ⚠️ 陷阱（禁改用）：FastAPI/Starlette 构造参数与属性赋值形式（max_body_size=…）均被
    # 【静默忽略】——配置体限只能走本中间件。
    _mcp_server_cfg = (_app_state.get("cfg") or {}).get("server", {}) or {}
    max_body_bytes = int(_mcp_server_cfg.get("max_body_bytes", 0) or 0)
    if max_body_bytes > 0:
        from starlette.middleware.body_limit import RequestBodyLimitMiddleware

        starlette_app.add_middleware(RequestBodyLimitMiddleware, max_body_size=max_body_bytes)

    # SecurityGate 安全门（ST-55 / T-263，S7 三方口径最后一块）：最后注册 = 最外层。
    # 外→内 = SecurityGate → 体限 → ApiKey 鉴权 → MCP app；Gate 必须在 ApiKey 之后
    # 注册（否则看不到其 403，不计数不封禁）。实例与 HTTP 侧共享（app.state）。
    _sec_state = _app_state.get("security_state")
    if _sec_state is not None:
        from sgme.server.security import SecurityGate

        starlette_app.add_middleware(
            SecurityGate,
            state=_sec_state,
            ip_limiter=_app_state.get("security_ip_limiter"),
            key_limiter=_app_state.get("security_key_limiter"),
            tool_limiter=_app_state.get("security_tool_limiter"),
            cfg_getter=lambda: _app_state.get("cfg"),
            log_dir=str(_app_state.get("log_dir") or ""),
            entry="mcp",
            log=_app_state.get("security_log"),
        )
    else:
        logger.warning("SecurityGate 未装配（app.state.security_state 缺失）——MCP 侧安全门未生效")

    config = uvicorn.Config(
        starlette_app,
        host=host,
        port=port,
        log_level="warning",
        ssl_certfile=certfile or None,
        ssl_keyfile=keyfile or None,
    )
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    scheme = "https" if (certfile and keyfile) else "http"
    logger.info("MCP Server 已启动（鉴权启用）: %s://%s:%s/mcp（streamable HTTP，独立线程）",
                scheme, host, port)


def _patch_lenient_notifications() -> None:
    """宽容处理未知通知类型（ST-23⑤：Trae notifications/trae/session_stop 等）。

    官方 SDK 的 ``ClientNotification`` 是 method 字面量严格枚举的判别联合
    （``mcp.types.ClientNotificationType``），未知通知（如 Trae 会话结束事件）
    校验失败 → 共享会话层每来一条刷一条 ``Failed to validate notification``
    WARNING，且事件语义丢失。

    方案：把联合末尾追加一个宽松兜底成员（``method: str`` 任意字符串），
    已知通知仍命中原字面量类型（行为不变），未知通知静默接受——
    MCP 协议本身允许客户端发送任意通知（服务端自行决定处理与否）。

    注意：
    - **进程级全局补丁**（替换 ``mcp.types.ClientNotification``），幂等只打一次；
      SGME 进程内只有本 MCP Server，无副作用面。
    - 必须早于 ``mcp.run()`` 生效——``ServerSession.__init__`` 在每次连接时
      取 ``types.ClientNotification`` 属性，故 build_mcp_server 时打好即可。
    - 只放宽**通知**（无响应消息）；未知**请求**仍按 JSON-RPC 错误响应，
      那是协议正确行为，不在本次兼容范围内。
    """
    global _NOTIFICATION_PATCHED
    if _NOTIFICATION_PATCHED:
        return
    from mcp import types as mcp_types
    from pydantic import RootModel
    from typing import Any

    class _LenientNotification(mcp_types.Notification[Any, str]):
        """兜底通知：method 任意字符串（未知通知的落点）。"""

        method: str
        params: Any = None

    class _LenientClientNotification(
        RootModel[mcp_types.ClientNotificationType | _LenientNotification]
    ):
        pass

    mcp_types.ClientNotification = _LenientClientNotification
    _NOTIFICATION_PATCHED = True
    logger.info("MCP 通知宽容补丁已生效（未知通知类型静默接受）")


# agent_onboarding（ST-23①）的能力清单：与下方 @tool（包装后注册）一一对应。
# 测试会断言本清单与 list_tools() 实际工具集一致，防止清单与实现漂移。
ONBOARDING_TOOLS: tuple[dict[str, str], ...] = (
    {"name": "agent_onboarding", "description": "连接即发现：SGME 版本/能力清单/快速上手指引（本工具）"},
    {"name": "append", "description": "L0 捕获：写入原始会话（幂等），content 需 # {ISO时间戳} {role} 格式；可选 agent_id 标注来源（溯源）"},
    {"name": "inject", "description": "记忆注入：按 I1/I2/I3 分层（profile 可选单层 i1/i2/i3 或组合，缺省 i1i2i3；I1 常驻/I2 信号/I3 按需）查询记忆池，返回注入块（画像视图）"},
    {"name": "search", "description": "混合检索：BM25 + 向量 + RRF，带溯源（记忆池）"},
    {"name": "answer", "description": "聚合答案（T-149）：跨会话计数/列举/时序推理——检索候选+facts 证据+LLM 生成，比 search 多一步答案合成"},
    {"name": "wiki_search", "description": "检索 wiki 知识库（wiki_pages 知识文档，FTS5 BM25 + 兜底）"},
    {"name": "wiki_pages", "description": "wiki 页面列表（updated_at 降序；category 可选过滤；不含正文）。status=active（默认）/draft/superseded/all，W4 待审队列用 draft"},
    {"name": "wiki_page", "description": "wiki 页面详情（标题/正文/分类/来源/更新时间）"},
    {"name": "wiki_page_add", "description": "wiki 页面直接写入（原样入库，不走 LLM 提炼；幂等 upsert，返回 page_id+status）。必须提供来源：origin.session_ids 或 source_url/source_file，否则拒绝建页。W4 综合结论（derived_from 非空）一律落 draft 待审，人审 promote 后才进主库检索"},
    {"name": "wiki_page_update", "description": "wiki 页面按 id 更新/追加（自进化写回主通道：append 默认追加 ADD-only + entry hash 去重幂等；description 默认不动，W3）。必须提供来源：origin.session_ids 或 source_url/source_file"},
    {"name": "wiki_evolve_trigger", "description": "自进化触发（W4）：会话 → 经验 → 写回 wiki 手册（费用门禁 + 规则闸门 + 独立游标 wiki_evolve）"},
    {"name": "memory_get", "description": "单条记忆详情（内容/维度/TTL + 溯源 + 归档链）"},
    {"name": "memory_reject", "description": "标记记忆「不采用」（不删除、可恢复），带纠错理由"},
    {"name": "memory_unreject", "description": "撤销「不采用」：恢复为 active（rejected 误操作时用，T-163 补齐）"},
    {"name": "memory_delete", "description": "逻辑删除记忆（D-44/D-54 两态收口 T-420：MCP 面仅 logical——status=rejected+user_delete+审计，可经 memory_unreject 恢复；彻底删除 purge 仅管理员走 HTTP 现场确认，不经 MCP）"},
    {"name": "refine_trigger", "description": "触发提炼：单文件或扫 status=new 批量（async_mode 分流同步/异步）"},
    {"name": "refine_batch", "description": "批量提炼：显式文件列表或扫全部未提炼，异步排队即返"},
    {"name": "review_list", "description": "待审记忆列表（needs_review=1 不进主注入，需人工放行/拒绝；D21-22 超期按配置转低权/丢弃）"},
    {"name": "review_approve", "description": "放行待审记忆（needs_review 置 0，恢复进主注入）"},
    {"name": "review_reject", "description": "拒绝待审记忆（软删 status=rejected，可恢复）"},
    {"name": "review_auto_resolve", "description": "触发超期自动消化（超 N 天未处理的待审记忆按配置转低权注入或丢弃，不再保守直存）"},
    {"name": "near_dup_list", "description": "近似重复隔离区列表（灰区待人工复核；每条带 matched_content 供左右对照，2026-11-05 补通道）"},
    {"name": "near_dup_discard", "description": "丢弃一条近似重复（不写进记忆池；reason 可选，落 discard_reason 留痕）"},
    {"name": "near_dup_restore", "description": "放行一条近似重复（补录进记忆池 + 向量即时回填；supersede=true 时替代旧记忆、新记忆用人工确认档 priority=80）"},
    {"name": "card_list", "description": "core 记忆卡列表（D-79/§30.3）：七张卡的人属性 + 槽位定义 + 字数上限；注入每次必带的就是这些"},
    {"name": "card_update", "description": "写 core 记忆卡的一个槽位（覆盖式，旧值进历史；value=null 清除）；family 的「成员」是多值槽，可用换行或 JSON 数组字符串传多条；只装「人」不装「事」，需用户授权"},
    {"name": "card_history", "description": "core 记忆卡修改历史（谁在何时改了什么、为什么）"},
    {"name": "refine_status", "description": "提炼进度：待提炼/已完成/失败计数 + 水位 + 最近失败"},
    {"name": "stats", "description": "统计：记忆数/维度分布/原始文件状态/水位"},
    {"name": "health", "description": "健康检查：LLM 可用性/提炼水位/心跳"},
    {"name": "config_get", "description": "读取 SGME 运行时配置（section 可选：l2_extraction/scene_aggregate/refine/search/backup）"},
    {"name": "config_update", "description": "更新 SGME 配置段（热生效 + 落盘 sgme.yaml）"},
    {"name": "idea_add", "description": "人工添加创意（用户主动提出才记录；自动打 ideas 标签 + 长期保存 ttl=NULL）"},
    {"name": "demand_create", "description": "新建待办/需求（跨项目统一待办池；可指定 project_id 标记过滤）"},
    {"name": "project_register", "description": "登记/创建项目（用户主动立项；project_meta upsert，二次登记=更新）"},
    {"name": "project_card_get", "description": "读项目卡（D-100）：card/exists/schema 全量返回；exists=false=项目已登记但尚未建卡（不是错误）。注入块里项目卡的 items 形状是 {slot,label,values}，与其它块 items[].content 不同"},
    {"name": "project_card_update", "description": "人工改项目卡一个槽位（D-100）：整槽覆盖；多值槽（stage/decisions/blockers/stack）可用换行或 JSON 数组字符串传多条，value=null 或 [] 清空并留痕；需管理员 Key（写卡属管理面）"},
    {"name": "signal_pull", "description": "拉取未消费关怀信号（type=care_*；会话开始主动消费，ST-27）"},
    {"name": "signal_claim", "description": "原子认领信号（谁消费谁标记；已被他人消费返回 claimed=false，ST-27）"},
    {"name": "signal_ack", "description": "写消费回执（claimed/acked/failed；认领后报告处理结果，ST-27）"},
    {"name": "signal_clear", "description": "批量清空未消费信号（全部标记已消费；可选 type 过滤与订阅者游标推进；幂等，T-87）"},
    {"name": "role_list", "description": "列出可用角色模板（管家/伴侣/朋友/导师，含人设摘要；换皮不换芯，ST-29）"},
    {"name": "role_assemble", "description": "装配角色沟通提示词（角色卡 system_prompt + care_policy + 画像；inject_mode 为兼容开关，非空即附加默认 I1/I2/I3 画像；ST-29）"},
    {"name": "role_active_get", "description": "读取当前沟通角色（未设置返回 role_id=null；ST-29）"},
    {"name": "role_active_set", "description": "设置当前沟通角色（换皮不换芯，只换角色不换记忆池；ST-29）"},
    {"name": "persona_fill", "description": "人设懒补全（D-76）：用户追问角色人生没写过的细节时调用——查档案命中直接用；未命中生成类型级事实+冲突检查+写回角色卡；status=hit/filled/unset（unset 答「这个我没提过」）"},
    {"name": "guard_reply", "description": "越界自检（D-77）：角色回复发送前调用——命中禁用项（身份自曝/客服腔/愧疚挽留/编造专名）则记录角色卡并 LLM 改写一次；同类同会话≥2 / 当日≥3 的计数只写入返回体 observed，首版不发布 constraint 与 anomaly_warn（2026-10-30 拍板仅观测）；status=clean/rewritten"},
    {"name": "skill_search", "description": "技能检索（ST-36 M2 四级披露）：BM25+向量融合，先搜后取——先 skill_digest 审核再 skill_get 全文"},
    {"name": "skill_digest", "description": "技能摘要 L1：frontmatter 字段+正文骨架+uses 依赖清单——审核媒介层"},
    {"name": "skill_get", "description": "技能全文 L2：显式注入上下文；section 参数只取该标题节省 token"},
    {"name": "skill_materialize", "description": "技能物化 L3：字节保真落盘 dest_dir/<name>/SKILL.md（脚本执行用），返回 path+sha256；落盘在服务端文件系统（dest_dir 与返回 path 均为服务端视角，含 landing_side=server）；跨机调用改用 HTTP 包通道 GET /v1/skills/{name}/package 下载完整包（tar.gz + MANIFEST.sha256），或 skill_get 取正文自行写盘"},
    {"name": "skill_evidence", "description": "技能 verified 证据状态（只读）：同一正文版本下 ≥3 个不同任务成功且无失败反例才 eligible；正文覆盖后计数清零重计"},
    {"name": "skill_set_status", "description": "推进技能五态（唯一状态写入口，需管理员 Key）：candidate→verified 过证据判据，verified→approved 是人审；非法迁移拒绝"},
    {"name": "skill_list", "description": "技能 L0 索引列表（ST-36）：name/description/category/tags，支持分页浏览全量"},
    {"name": "skill_coldstart", "description": "技能冷启动包（ST-36 M5）：仅注入《技能检索协议》1 个 skill，教 agent 用 skill_search 按需检索、skill_get 拉全文注入（全量技能不预载）；另含 SGME 操作手册页"},
    {"name": "skill_put", "description": "写入/覆盖技能（ST-36 M3 写侧）：content 为 SKILL.md 全文（自动解析 frontmatter）；需管理员 Key"},
    {"name": "skill_delete", "description": "删除技能（ST-36 M3 写侧）：默认软删；hard=True 物理删；有入向 uses 引用需 force=True"},
    {"name": "skill_rename", "description": "改名（ST-36 M3 写侧，墓碑制）：写新名副本+旧位置留 superseded_by 墓碑+登记"},
    {"name": "skill_catalog_version", "description": "技能目录版本（两级缓存第 1 级，<100 字节）：批量比对前先调，与本地记录相同即零请求复用本地目录"},
    {"name": "skill_manifest", "description": "单技能清单（两级缓存第 2 级）：package_sha256 相同即复用本地副本；files[] 列附件（path/sha256/size）"},
    {"name": "skill_file_get", "description": "读技能附件原文（references/scripts/assets）：库优先、未命中回退磁盘；二进制或超 64KiB 只回摘要并指路 HTTP 原字节通道"},
    {"name": "skill_file_put", "description": "写技能附件（references/scripts/assets 白名单；需管理员 Key）：SKILL.md 正文走 skill_put，附件走本工具"},
    {"name": "skill_lint", "description": "技能格式预检（只校验不入库）：skill_put 前先跑，返回 ok/errors/warnings/violations"},
    {"name": "skill_candidate_pending", "description": "技能候选待消费列表（D-67）：route=skill_candidate 且尚未转入候选池的记忆，带置信度与筛选依据，供人工/LLM 审核"},
    {"name": "skill_candidate_list", "description": "技能候选池列表（D-67）：按 status（pending/accepted/ignored/promoted）与 min_confidence 分页"},
    {"name": "skill_candidate_adopt", "description": "把一条 skill_candidate 记忆转成技能候选（D-67，幂等；不写正式技能库，高置信 accepted、其余 pending）；需管理员 Key"},
    {"name": "skill_candidate_review", "description": "审核技能候选（D-67）：accepted/ignored/pending/promoted，幂等；忽略后不再出现在待消费队列；需管理员 Key"},
    {"name": "skill_nomination_list", "description": "技能提名队列（D21-34/D21-39）：pending 指针 + 状态计数；查询时按 skills.nominations_retention_days 惰性过期（默认 30 天）"},
    {"name": "skill_nomination_adopt", "description": "采纳技能提名（D21-34/D21-39）：凭 nomination_id 提交 SKILL.md 全文（content 必填、过 gates、禁 scripts 声明）→ 建技能候选（pending）并置指针 adopted；幂等键 = nomination_id"},
    {"name": "credential_list", "description": "凭据列表（EP-11/D-37）：凭据库=跨机共享的 API Key/token/密码集中存放处；只回键名+元数据（scope/类型/过期/最近使用），不含值；按调用方 scope 过滤"},
    {"name": "credential_get", "description": "取凭据单值（EP-11/D-37）：⚠️ 值不得进入对话正文——标准姿势 sgme-cred run 注入；scope 拒绝或已过期返回错误（403）"},
)


# ---------- operations 层 → MCP 协议翻译（v0.7 §7） ----------

def _receipt_brief(data: Dict[str, Any], keep: tuple[str, ...] = ()) -> Dict[str, Any]:
    """登记类工具回执**精简**（T-204 D0：输入侧防污染）。

    背景：MCP 工具返回值进入会话上下文，随下一轮 ``append`` 写入 L0，再被 L1
    当「用户事实」提炼 → 生产实证残迹 ``…已建档（source_ref=「hermes 会话…」），
    priority=70``。登记类回执里的 ``priority`` / ``source_ref`` / ``content``
    等结构化字段本就不是事实，回显即污染源。

    只保留 id 类字段与 status（嵌套对象如 ``{"idea": {...}}`` 递归提取 id）；
    需要详情走对应查询工具（信息不丢）。
    失败态（含 ``error`` 键）原样透传，不做投影。
    """
    if not isinstance(data, dict) or "error" in data:
        return data
    out: Dict[str, Any] = {"status": "ok"}
    id_keys = ("demand_id", "idea_id", "project_id", "page_id", "memory_id", *keep)

    def _scan(d: Dict[str, Any]) -> None:
        for key, value in d.items():
            if key in id_keys and key not in out:
                out[key] = value
            elif isinstance(value, dict):
                _scan(value)

    _scan(data)
    return out


def _op_json(op: Callable[..., Any], *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """调 operations 层操作并翻译为 MCP 语义（所有工具共用，避免每个工具重写一遍）。

    - 成功 → 返回 ``result.data`` 字典（调用方按需投影后 json.dumps）
    - ``ok=False`` / ``InvalidArgs`` / ``OperationError`` → 返回 ``{"error": "..."}``
      （沿用既有 MCP 错误约定：扁平 error 字符串，非 HTTP 的嵌套 error 对象）
    - **其余异常不拦截**：保持既有行为，交由 FastMCP 处理

    ⚠️ 约定：operations 层的 data **不得**使用顶层 ``error`` 键，
    否则会与失败态混淆（调用方按 ``"error" in d`` 判定）。后续 8 个模块同此约定。

    Returns:
        成功为 data 字典；失败为 ``{"error": message}``。调用方用 ``"error" in d`` 判定。
    """
    from sgme.operations.errors import InvalidArgs, OperationError

    try:
        result = op(*args, **kwargs)
    except InvalidArgs as e:
        return {"error": e.message}
    except OperationError as e:
        return {"error": e.message}

    if not result.ok:
        return {"error": result.message or result.error_code or "操作失败"}
    return result.data or {}


# ---------- 技能附件：MCP 文本通道的承载规则（T-404 附件读写工具共用） ----------

# 附件原文超过该阈值只回摘要：MCP 是文本协议，一次工具返回塞几十万字符会直接
# 撑爆调用方上下文（附件单文件配额 256 KiB，远超对话可承载量）。
MCP_FILE_TEXT_LIMIT = 64 * 1024

# 资产配额默认值：与 routes_skills_admin.DEFAULT_ASSET_* 同值。入口层之间不互相
# import（模块纪律：入口不依赖入口），故此处独立声明；skills.asset_quota.* 可覆盖。
_ASSET_MAX_BYTES = 256 * 1024
_ASSET_TOTAL_BYTES = 2 * 1024 * 1024
_ASSET_MAX_FILES = 100


def _asset_quota(skills_section: Dict[str, Any] | None) -> Dict[str, int]:
    """cfg.skills.asset_quota → 写侧配额三参数（非法取默认，与 HTTP PUT 同口径）。"""
    quota = (skills_section or {}).get("asset_quota") or {}

    def _int(key: str, default: int) -> int:
        try:
            return int(quota.get(key) or default)
        except (TypeError, ValueError):
            return default

    return {
        "max_file_bytes": _int("max_file_bytes", _ASSET_MAX_BYTES),
        "max_total_bytes": _int("max_total_bytes", _ASSET_TOTAL_BYTES),
        "max_files": _int("max_files", _ASSET_MAX_FILES),
    }


def _file_payload(name: str, relpath: str, raw: bytes) -> Dict[str, Any]:
    """附件字节 → MCP 可承载的 JSON（文本给原文；二进制/超大只给摘要 + 指路）。

    二进制判定：含 NUL 或非 UTF-8——这类字节进工具返回只会变成乱码/转义垃圾，
    故只回 path/size/sha256，并指路 HTTP 原字节通道（包通道 / 单文件通道）。
    """
    payload: Dict[str, Any] = {
        "name": name,
        "path": relpath,
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    text: str | None = None
    if b"\x00" not in raw:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = None
    if text is None:
        payload.update({
            "binary": True,
            "hint": (
                f"二进制附件不进 MCP 文本通道；原字节走 HTTP：单文件 "
                f"GET /v1/skills/{name}/files/{relpath}（octet-stream），"
                f"或完整包 GET /v1/skills/{name}/package（tar.gz + MANIFEST.sha256）"
            ),
        })
        return payload
    truncated = len(raw) > MCP_FILE_TEXT_LIMIT
    if truncated:
        text = raw[:MCP_FILE_TEXT_LIMIT].decode("utf-8", "ignore")
        payload["hint"] = (
            f"内容超过 {MCP_FILE_TEXT_LIMIT // 1024} KiB 已截断；完整原文走 HTTP 单文件通道 "
            f"GET /v1/skills/{name}/files/{relpath}"
        )
    payload.update({"binary": False, "content": text, "truncated": truncated})
    return payload


def build_mcp_server():
    """构建 FastMCP 实例（工具集与 HTTP API 等价）。

    streamable_http_path 默认 '/mcp'（自托管时客户端访问 http://host:9913/mcp）。
    """
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings

    # ST-23⑤：宽容处理 Trae 等客户端的非标准通知（幂等，进程级只打一次）
    _patch_lenient_notifications()

    mcp = FastMCP(
        "SGME",
        instructions=(
            "SGME 记忆引擎 MCP 接口。记忆写入（append）、注入（inject）、"
            "检索（search，记忆池）、wiki 知识库（wiki_search/wiki_pages/wiki_page）、"
            "记忆查看/纠错（memory_get/memory_reject/memory_unreject）、"
            "提炼（refine_trigger/refine_batch/refine_status）、"
            "统计（stats）、健康检查（health）、配置读写（config_get/config_update）、"
            "凭据读取（credential_get/credential_list，值不得进入对话正文）、"
            "创意/待办/项目管理（idea_add/demand_create/project_register，2026-08-13："
            "创意由用户主动提出、需求池改为跨项目待办池、项目由用户主动立项）、"
            "连接即发现（agent_onboarding）。"
        ),
        # 2026-08-16 NAS 容器部署：MCP 绑 0.0.0.0 时 FastMCP 默认仅对本机
        # 开 DNS 防重绑（allowed_hosts 只含 localhost）→ 外部访问 421。
        # 非本机部署显式关闭该附加层（SGME 自身 ApiKeyMiddleware 鉴权不降级）。
        transport_security=(
            None
            if os.environ.get("SGME_MCP_HOST", "127.0.0.1") in ("127.0.0.1", "localhost", "::1")
            else TransportSecuritySettings(enable_dns_rebinding_protection=False)
        ),
    )

    # ---------- 记忆核心 ----------

    @mcp.tool()
    @tool
    def append(session_key: str, started_at: str, content: str, source_type: str = "session", agent_id: str | None = None, ctx: Context | None = None) -> str:
        """L0 捕获：写入原始会话（幂等）。content 需 # {ISO时间戳} {role} 格式。

        T-204 D0 契约（2026-09-25）：**系统回执不得作为 user/assistant 消息提交**——
        工具回执（demand_create/idea_add 等登记类返回）不是对话事实；提交会在 L0
        留下结构化残迹并被 L1 误提炼（生产实证：``（priority 70）`` / ``source_ref=``）。
        登记类工具回执已由服务端精简，但调用方仍须只提交真实对话消息。

        B35/PR#2（2026-08-11）：agent_id 解析优先级 = 显式参数 > 鉴权 key 反查
        （ApiKeyMiddleware 存入 request.state.api_key → resolve_agent_id）> None。
        与 HTTP 通道同语义：注册 key 落绑定 agent_id，env 主 key 落 default。
        直调（无 HTTP 上下文）时 ctx 为 None → 仅显式参数生效。
        """
        import json
        import sqlite3

        from sgme.operations.append import append_l0 as append_l0_operation

        # 鉴权 key 反查兜底（PR#2）：ctx.request_context.request.state.api_key
        # 由 ApiKeyMiddleware 写入（HTTP 传输层）；直调时 request 不可用 → 跳过
        if agent_id is None and ctx is not None:
            try:
                req = ctx.request_context.request
                if req is not None:
                    key = getattr(req.state, "api_key", None)
                    key_store = _app_state.get("key_store")
                    if key_store is not None:
                        agent_id = key_store.resolve_agent_id(key)
            except Exception:
                agent_id = None  # 反查失败不阻断写入（溯源退化为 None）

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        session_conn: sqlite3.Connection = _app_state["session_conn"]
        cfg = _app_state["cfg"]
        data = _op_json(
            append_l0_operation,
            session_key=session_key,
            started_at=started_at,
            content=content,
            source_type=source_type,
            agent_id=agent_id,
            cfg=cfg,
            mem_conn=mem_conn,
            session_conn=session_conn,
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def inject(
        # 2.1 注入分层（D21-31）：profile = I1/I2/I3 层组合，缺省 None →
        # 服务端按 "i1i2i3" 三层拼装；单层 i1/i2/i3 与任意非空组合均支持。
        # mode 参数已移除（旧模板名 daily/coding/work/full → 扁平 error，
        # 与 HTTP 400 同源）。
        profile: str | None = None,
        # D-49（2026-11-05）：注入预算（token 估算）。缺省 None = 不裁剪——
        # 与 HTTP /v1/inject 同语义（此前声明 800 却从未传下去，属「收而不用」缺陷）。
        max_tokens: int | None = None,
        # I3 按需段数据源（与 HTTP custom_filter 同义）：dimensions/memory_types、
        # match、limit；显式传入才启用 I3。
        custom_filter: dict | None = None,
        history: list[dict] | None = None,
        already_repaired: bool = False,
        # D-100 C3：显式传 project_id 才附带项目卡块（不默认注入）
        project_id: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        """记忆注入：按 I1/I2/I3 分层查询记忆池，返回注入块（画像视图）。

        2.1 注入分层（D21-31）：profile 缺省 None → i1i2i3 三层拼装
        （I1 常驻 / I2 信号 / I3 按需，core 与 I1 先扣预算、不可截尾）；
        也可只取单层（i1/i2/i3）或组合。未知 profile（含旧模板名）→
        {"error": "未知的注入 profile: ..."}（与 HTTP 同源）。

        D-49 注入预算：max_tokens 显式传入且 stats.tokens_est 超限时，按
        core > I1 > I2/I3 顺序裁剪（core/I1 永不裁、persona 先整块丢）；
        不传（None）= 不裁剪。

        D-72 冷场修复：MCP 协议只透传工具参数、**不带会话消息上下文**，
        因此 history 必须由调用方显式传入（时间正序 [{role, content}]）。
        传入冷场历史时，blocks 末尾会多一条 kind="coldstart_repair" 的修复提示块。
        already_repaired=true 表示本次冷场提示已消费，避免重复注入。
        """
        from sgme.operations.inject import inject as inject_operation
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        cfg = _app_state["cfg"]
        # T-252：调用方反查（鉴权 key → agent_id；直调/失败 → unknown），
        # 供记忆调用统计（source='inject'）记录
        data = _op_json(
            inject_operation, mem_conn, cfg,
            # 2.1 注入分层（D21-31）：None=默认 i1i2i3；值域校验在 operations 层
            profile=profile,
            custom_filter=custom_filter,
            caller=_usage_caller(ctx),
            history=history,
            already_repaired=already_repaired,
            # D-49：预算门控透传（缺省 None → 不裁剪，与 HTTP 同语义）
            max_tokens=max_tokens,
            # D-100 C3：项目卡块（None → 零变化）
            project_id=project_id,
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def search(
        query: str,
        limit: int = 5,
        scopes: list[str] | None = None,
        dimensions: list[str] | None = None,
        match: str = "any",
        include_sources: bool = True,
        since: str | None = None,
        until: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        """混合检索：BM25 + 向量 + RRF，带溯源。

        scopes: 检索层列表，None → ["memory"]（记忆池）；可含
        "wiki"/"skills"/"sessions" 等。T-207 ① 后 "sessions" 层支持 **L0 正文
        FTS**（raw_fts，命中带 matched_in=body 与命中片段）——过期出池的技术
        细节可经此回溯原文。
        dimensions: 维度标签过滤（可选，如 ["goals", "status"]）。
        match: "any"=命中任一维度 / "all"=全部命中（缺省 any）。
        include_sources: 是否展开溯源 trace（缺省 True）。
        since / until: memory 层 occurred_at 绝对时间窗（D-26 / T6），
        ISO8601（如 2026-11-01T00:00:00+08:00）；不支持相对时间。

        W06（2026-11-08）：memory 层每条结果带顶层 ``facts``（2.0 取
        ``l2_facts_json.facts`，1.x 回落三元组）与 ``causes``（`{from,to}`）——
        纯增量字段，无数据为 []，其余字段与旧契约一致。
        """
        from sgme.operations.search import mcp_payload as search_mcp_payload
        from sgme.operations.search import search as search_operation
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        session_conn: sqlite3.Connection = _app_state["session_conn"]
        cfg = _app_state["cfg"]
        data = _op_json(
            search_operation,
            mem_conn,
            session_conn,
            cfg,
            query=query,
            # T-463③：min() 只封顶不防负值（limit=-1 会原样下传成 SQLite LIMIT -1
            # = 无限制）；入口先夹到 0..20，operations 层另有 0..50 clamp 兜底。
            limit=max(0, min(limit, 20)),
            # MCP 的历史默认只查 memory；HTTP 才默认加入 skills。
            # 显式传 scopes 时仍允许 Agent 选择 wiki/skills/sessions。
            scopes=scopes if scopes is not None else ["memory"],
            dimensions=dimensions,
            match=match,
            include_sources=include_sources,
            since=since,
            until=until,
            # T4（2026-11-13）：补注入 wiki/skills 连接——此前只传 mem/session/cfg，
            # 导致 scopes=["wiki_pages"] 恒空（B3），skills 回退内存索引。
            wiki_conn=_app_state.get("wiki_conn"),
            skills_conn=_app_state.get("skills_conn"),
            # T-252 补：调用方反查（鉴权 key → agent_id；直调/失败 → unknown），
            # 仅用于记忆调用统计（source='search'）记录，不影响 T-140 scope 语义。
            caller=_usage_caller(ctx),
        )
        return json.dumps(search_mcp_payload(data), ensure_ascii=False)

    @mcp.tool()
    @tool
    def answer(
        query: str,
        question_type: str | None = None,
        limit: int = 8,
    ) -> str:
        """聚合答案（T-149）：检索 → 题型分派（temporal/aggregate/generic）→ LLM 生成。

        question_type: None 自动分派；可显式指定 "temporal"（时序）/ "aggregate"（聚合）/ "generic"。
        limit: 检索候选条数（默认 8）。
        返回 answer + evidence（memory_id/occurred_at/facts_used）+ provider。
        """
        from sgme.operations.answer import answer as answer_operation
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        session_conn: sqlite3.Connection = _app_state["session_conn"]
        cfg = _app_state["cfg"]
        data = _op_json(
            answer_operation,
            mem_conn,
            session_conn,
            cfg,
            query=query,
            question_type=question_type,
            limit=min(limit, 20),
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def memory_get(memory_id: str) -> str:
        """单条记忆详情（内容/维度/TTL + 溯源 + 归档链 + 事件上下文）。

        v0.7：业务逻辑已下沉 sgme.operations.memory，本工具只做协议翻译。
        输出与 v0.6 逐字段等价——成功态是**裸记忆对象**（非 HTTP 的包裹体），
        失败态是固定文案 ``记忆不存在``（不带 id），两者均由投影函数还原。

        W06（2026-11-08，契约 §5）：裸对象顶层新增
        facts（2.0 取 l2_facts_json.facts）/ causes / context
        （main_event / facts / causes / parent_memory_id / edges，仅 belongs_to
        与 causes 边；parent 由 source='l2_extract' 的 belongs_to 反向解析）。
        旧字段一个不删。
        """
        import json
        import sqlite3

        # 规范：operations 一律走完整子模块路径导入（详见 operations/__init__.py）
        from sgme.operations.memory import get_mcp_error_payload
        from sgme.operations.memory import get_mcp_payload
        from sgme.operations.memory import get_memory as get_memory_operation

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]

        data = _op_json(get_memory_operation, mem_conn, memory_id)
        if "error" in data:
            return json.dumps(get_mcp_error_payload(data), ensure_ascii=False)
        return json.dumps(get_mcp_payload(data), ensure_ascii=False)

    @mcp.tool()
    @tool
    def memory_reject(memory_id: str, reason: str | None = None) -> str:
        """标记记忆「不采用」：用户纠错，不删除、可恢复（memory_id + 纠错理由）。

        ST-22⑥：接线 operations.memory.reject_memory（HTTP ``POST /v1/memory/{id}/reject``
        同一实现），输出与 HTTP 语义一致——成功态 ``{memory_id, status: "rejected",
        reject_reason}``；reason 空值回落缺省「用户纠错」；记忆不存在返回
        ``{"error": ...}``（MCP 扁平错误约定）。
        """
        import json
        import sqlite3

        # 规范：operations 一律走完整子模块路径导入（详见 operations/__init__.py）
        from sgme.operations.memory import reject_memory as reject_memory_operation

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]

        data = _op_json(reject_memory_operation, mem_conn, memory_id, reason=reason)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def memory_unreject(memory_id: str) -> str:
        """撤销「不采用」：恢复为 active（rejected 误操作时用）。

        T-163 对齐补齐：接线 operations.memory.unreject_memory（HTTP
        ``POST /v1/memory/{id}/unreject`` 同一实现）——此前纠错单向
        （有 reject 无 unreject），MCP 侧补齐闭环。记忆不存在返回
        ``{"error": ...}``（MCP 扁平错误约定），与 memory_reject 对称。
        """
        import json
        import sqlite3

        # 规范：operations 一律走完整子模块路径导入（详见 operations/__init__.py）
        from sgme.operations.memory import unreject_memory as unreject_memory_operation

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]

        data = _op_json(unreject_memory_operation, mem_conn, memory_id)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def memory_delete(memory_id: str, reason: str | None = None, ctx: Context | None = None) -> str:
        """逻辑删除记忆（D-44 两态；MCP 面仅 logical，可经 memory_unreject 恢复）。

        T-420（批次9）：接线 operations.memory.delete_memory(mode="logical") 与
        HTTP ``POST /v1/memory/{id}/delete`` 同一实现——logical（默认）=
        ``status='rejected' + reject_reason='user_delete'`` + deletion_audit 审计，
        数据完整保留、可恢复。**彻底删除（purge）不经 MCP**：仅管理员走 HTTP
        现场确认（admin key + 确认词「彻底删除」两道门，D-54）。
        记忆不存在返回 ``{"error": ...}``（MCP 扁平错误约定）。
        """
        import json
        import sqlite3

        # 规范：operations 一律走完整子模块路径导入（详见 operations/__init__.py）
        from sgme.operations.memory import delete_memory as delete_memory_operation

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]

        data = _op_json(
            delete_memory_operation, mem_conn, memory_id,
            mode="logical",
            reason=reason,
            triggered_by="user",
            agent_id=_usage_caller(ctx),
            admin=False,
        )
        return json.dumps(data, ensure_ascii=False)

    # ---------- 管理 ----------

    @mcp.tool()
    @tool
    def refine_trigger(file_id: str | None = None, limit: int = 50, async_mode: bool = True) -> str:
        """触发提炼。async_mode=true 用后台线程立即返回（推荐）；false 同步等待完成。

        编排统一走 engine.pipeline（B30：同步 refine_one/refine_many，
        异步 async_refine_worker 逐文件容错——修复版，比旧批量收集更稳）。
        """
        from sgme.operations.refine import mcp_payload as refine_mcp_payload
        from sgme.operations.refine import refine_trigger as refine_trigger_operation
        from sgme.operations.refine import refine_trigger_async as refine_trigger_async_operation
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        session_conn: sqlite3.Connection = _app_state["session_conn"]
        cfg = _app_state["cfg"]
        op = refine_trigger_async_operation if async_mode else refine_trigger_operation
        data = _op_json(op, mem_conn, session_conn, cfg, file_id=file_id, limit=limit)
        if "error" in data:
            return json.dumps(data, ensure_ascii=False)
        return json.dumps(refine_mcp_payload(data), ensure_ascii=False)

    @mcp.tool()
    @tool
    def review_list(limit: int = 50, offset: int = 0, dimension: str | None = None) -> str:
        """待审记忆列表（needs_review=1 的记忆不进主注入，需人工放行或拒绝）。

        D21-22：超期未处理的按配置转 inferred 低权注入或丢弃（由
        review_auto_resolve 承担），不再「保守直存放行」。
        """
        from sgme.operations.review import list_pending
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        data = _op_json(
            list_pending, mem_conn, limit=limit, offset=offset, dimension=dimension
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def review_approve(memory_id: str, note: str | None = None) -> str:
        """放行一条待审记忆（needs_review 置 0，恢复进主注入）。"""
        from sgme.operations.review import approve
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        data = _op_json(approve, mem_conn, memory_id, note=note)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def review_reject(memory_id: str, reason: str | None = None) -> str:
        """拒绝一条待审记忆（软删 status='rejected'，可恢复，不物理删除）。

        reason 可选（2026-11-05 用户定，与近似重复复核同口径）；空则记默认串。
        """
        from sgme.operations.review import reject
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        data = _op_json(reject, mem_conn, memory_id, reason=reason)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def near_dup_list(status: str = "pending", limit: int = 50, offset: int = 0) -> str:
        """近似重复隔离区列表（灰区待人工复核）。

        每条带 matched_content（被撞上的既有记忆原文）——灰区复核必须左右
        并排看才能判断是不是同一件事。status 可选 pending/discarded/restored。
        """
        from sgme.operations.review import list_quarantine
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        data = _op_json(list_quarantine, mem_conn, status=status, limit=limit, offset=offset)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def near_dup_discard(qid: int, reason: str | None = None) -> str:
        """丢弃一条近似重复：置 discarded，不写进记忆池。

        reason 可选（非空时落 discard_reason，供后续调阈值时回算「丢掉的是哪类」）。
        仅 pending 可丢弃；重复调用返回 ok=false 并回带当前状态。
        """
        from sgme.operations.review import discard_quarantine
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        data = _op_json(discard_quarantine, mem_conn, qid, reason=reason)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def near_dup_restore(
        qid: int, reason: str | None = None, supersede: bool = True
    ) -> str:
        """放行一条近似重复：补录进记忆池 + 向量即时回填。

        reason 可选（落 restore_reason）。已补录过的行返回错误，不重复补录。

        supersede（默认 True）：人工放行 = 判定新内容更准，新记忆用人工确认档
        priority=80，并把被撞上的旧记忆 mark_superseded（退出注入/召回，不删
        可溯源）。传 false 则两条并存——适用于「都是独立事实、只是措辞相似」。
        """
        from sgme.operations.review import restore_quarantine
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        cfg = _app_state.get("cfg") or {}
        data = _op_json(
            restore_quarantine, mem_conn, qid,
            reason=reason, cfg=cfg, supersede=bool(supersede),
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def review_auto_resolve(days: int = 7, action: str | None = None) -> str:
        """触发超期自动消化（D21-22：转低权注入或丢弃，不再保守直存）。

        action 可选 low_weight / discard；缺省读
        l3_adjudicate.pending_evidence.expire_action（出厂默认 low_weight）。
        """
        from sgme.operations.review import auto_resolve_expired
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        data = _op_json(
            auto_resolve_expired, mem_conn, days=days,
            action=action, cfg=_app_state.get("cfg") or {},
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def refine_batch(file_ids: list[str] | None = None, limit: int = 50, async_mode: bool = True) -> str:
        """批量文件提炼：显式文件列表，或不传 file_ids 扫全部未提炼（status=new）。

        ST-22⑥：接线 operations.refine.refine_batch（新操作，无历史契约，
        data 即响应）。async_mode=true 后台线程逐文件容错执行、立即返回排队任务
        （triggered/status/scope/file_ids/limit/note）；false 同步执行返回
        triggered/requested/processed/total_memories/results。
        """
        from sgme.operations.refine import refine_batch as refine_batch_operation
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        session_conn: sqlite3.Connection = _app_state["session_conn"]
        cfg = _app_state["cfg"]
        data = _op_json(
            refine_batch_operation,
            mem_conn,
            session_conn,
            cfg,
            file_ids=file_ids,
            limit=limit,
            async_mode=async_mode,
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def refine_status() -> str:
        """提炼进度：待提炼/已完成/失败计数 + 提炼水位 + 最近失败。

        ST-22⑥：接线 operations.refine.refine_status。数据来源：
        raw_files 状态计数与 last_refined_at（stats_dao.raw_files_summary）、
        水位年龄（health 共用口径）、最近失败（refine_runs status='error'
        按 started_at DESC 取最新一条）。
        """
        from sgme.operations.refine import refine_status as refine_status_operation
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        session_conn: sqlite3.Connection = _app_state["session_conn"]
        data = _op_json(refine_status_operation, mem_conn, session_conn)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def card_list() -> str:
        """core 记忆卡列表（D-79/§30.3）：七张卡的人属性 + 槽位定义 + 字数上限。

        这是「每次注入必带」的那批信息——关于用户本人的稳定事实（家庭、作息、
        偏好、协作准则、目标、身份、健康）。未填的卡也会列出（filled=false）。
        """
        from sgme.operations.cards import list_cards, schema
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        data = _op_json(list_cards, mem_conn)
        if isinstance(data, dict) and "error" not in data:
            s = _op_json(schema)
            if isinstance(s, dict):
                data["schema"] = s.get("cards")
                data["limits"] = s.get("limits")
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def card_update(
        card_id: str,
        slot_key: str,
        value: str | list[str] | None = None,
        reason: str | None = None,
    ) -> str:
        """写 core 记忆卡的一个槽位（覆盖式更新，旧值进历史）。

        card_id/slot_key 见 card_list 返回的 schema；family 的「成员」是多值槽，
        可用换行或 JSON 数组字符串传多条（operations 层自动解析成数组）。
        value 传 null 或空字符串 = 清除该槽位。

        ⚠️ 只装「人」不装「事」：家庭、作息、偏好、协作准则、目标、身份。
        项目进度、技术细节走记忆池，不要写卡。**写卡需用户明确授权。**
        """
        from sgme.operations.cards import update_slot
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        data = _op_json(
            update_slot, mem_conn, card_id, slot_key, value,
            reason=reason, changed_by="agent",
            # T-491：对账开关从运行时配置读（默认关）
            cfg=_app_state.get("cfg"),
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def card_history(card_id: str | None = None, limit: int = 50) -> str:
        """core 记忆卡修改历史（谁在何时改了什么、为什么）。"""
        from sgme.operations.cards import history
        import json
        import sqlite3

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        data = _op_json(history, mem_conn, card_id, limit=limit)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def stats() -> str:
        """统计：记忆数/维度分布/原始文件状态/水位。

        v0.7：业务逻辑已下沉 sgme.operations.stats，本工具只做协议翻译。
        输出与 v0.6 逐字段等价——顶层第 2/3 键（dimension_distribution /
        raw_files）与 HTTP 互换、refinement 是单键版、无 agents，
        这些历史差异全部由 mcp_payload 投影还原。
        """
        import json
        import sqlite3

        # 规范：operations 一律走完整子模块路径导入（详见 operations/__init__.py）
        from sgme.operations.stats import mcp_payload
        from sgme.operations.stats import stats as stats_operation

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        session_conn: sqlite3.Connection = _app_state["session_conn"]

        data = _op_json(stats_operation, mem_conn, session_conn)
        if "error" in data:
            return json.dumps(data, ensure_ascii=False)
        return json.dumps(mcp_payload(data), ensure_ascii=False)

    @mcp.tool()
    @tool
    def health() -> str:
        """健康检查：LLM 可用性/提炼水位/心跳。

        v0.7：业务逻辑已下沉 sgme.operations.health，本工具只做协议翻译。
        输出与 v0.6 逐字段等价——refinement 仍是 engine 原始透传版
        （与 HTTP 的重组超集版存在历史差异，v0.8 待统一，故用 mcp_payload 投影）。
        """
        import json
        import sqlite3

        # 规范：operations 一律走完整子模块路径导入（详见 operations/__init__.py）
        from sgme.operations.health import health as health_operation
        from sgme.operations.health import mcp_payload

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        session_conn: sqlite3.Connection = _app_state["session_conn"]
        cfg = _app_state["cfg"]

        data = _op_json(health_operation, mem_conn, session_conn, cfg)
        if "error" in data:
            return json.dumps(data, ensure_ascii=False)
        return json.dumps(mcp_payload(data), ensure_ascii=False)

    @mcp.tool()
    @tool
    def wiki_search(query: str, limit: int = 5) -> str:
        """检索 wiki 知识库（wiki_pages 知识页面，FTS5 BM25 + LIKE 兜底）。

        T-22：检索经 ingest 提炼入库的知识文档（对称 HTTP /v1/wiki/search）；
        返回 [{page_id, title, snippet}]。注意：记忆引擎的 L2 场景检索用 search 工具。
        """
        import json
        import sqlite3

        from sgme.operations.wiki import search as wiki_search_operation

        conn: sqlite3.Connection | None = _app_state.get("wiki_conn")
        if conn is None:
            return json.dumps({"error": "wiki 扩展未启用"}, ensure_ascii=False)
        data = _op_json(
            wiki_search_operation, conn,
            query=query, limit=min(limit, 20),
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def wiki_pages(category: str | None = None, status: str = "active",
                   limit: int = 20, offset: int = 0) -> str:
        """wiki 页面列表（updated_at 降序；category 可选过滤；不含正文）。

        T-22：浏览入口——先列表定位，再 wiki_page 取正文。
        status（D21-23）：active（默认）/ draft / superseded / all——W4 待审队列用
        ``status="draft"`` 取（W4 综合结论先落 draft，人审 promote 才进主库检索）。
        """
        import json
        import sqlite3

        from sgme.operations.wiki import list_pages as list_pages_operation

        conn: sqlite3.Connection | None = _app_state.get("wiki_conn")
        if conn is None:
            return json.dumps({"error": "wiki 扩展未启用"}, ensure_ascii=False)
        data = _op_json(
            list_pages_operation, conn,
            category=category, limit=limit, offset=offset, status=status,
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def wiki_page(page_id: str) -> str:
        """wiki 页面详情（标题/正文全文/分类/标签/来源/更新时间）。"""
        import json
        import sqlite3

        from sgme.operations.wiki import get_page as get_page_operation

        conn: sqlite3.Connection | None = _app_state.get("wiki_conn")
        if conn is None:
            return json.dumps({"error": "wiki 扩展未启用"}, ensure_ascii=False)
        data = _op_json(get_page_operation, conn, page_id)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def wiki_page_add(
        title: str,
        content: str,
        category: str | None = None,
        tags: list[str] | None = None,
        source_type: str = "text",
        source_url: str | None = None,
        source_file: str | None = None,
        description: str | None = None,
        author: str | None = None,
        origin: dict | None = None,
        references: list[dict] | None = None,
        derived_from: list[str] | None = None,
        conflict: dict | None = None,
        occurred_at: str | None = None,
        time_kind: str | None = None,
    ) -> str:
        """wiki 页面直接写入（原样入库，不走 LLM 提炼；幂等 upsert，T-55）。

        page_id 由「标题 slug + 内容哈希」自动生成——同 title+content 重复调用
        命中同一 page_id 更新（status=updated），不重复建页；写入后立即可被
        wiki_search / wiki_page 检索到（FTS 触发器 + 幂等 init 兜底）。
        出处铁律（SGME 2.1 §5.3.1）：必须提供来源——origin.session_ids（≥1）
        或 source_url / source_file 之一，三者全无则拒绝建页
        （ERR_WIKI_ORIGIN_REQUIRED）。同事实二次入库且内容不变 → 出处追加
        （references 去重合并 + page_version+1，正文不动，status=origin_appended）。
        W4 待审（D21-23）：derived_from 非空 = agent 自己归纳的跨文档结论，
        一律落 status='draft'（响应 pending_review=true），人审 promote 后才进主库。
        occurred_at/time_kind：会话产物页传 occurred_at=会话时间 + time_kind="stated"；
        导入/聚合页缺省 time_kind="ingested"（occurred_at 缺省取入库时刻）。
        """
        import json
        import sqlite3

        from sgme.data import wiki_dao
        from sgme.operations.wiki import create_page as create_page_operation

        conn: sqlite3.Connection | None = _app_state.get("wiki_conn")
        if conn is None:
            return json.dumps({"error": "wiki 扩展未启用"}, ensure_ascii=False)
        # T-476：MCP create 入口与 HTTP POST /v1/wiki/pages 对齐——写后落审计
        before = None
        data = _op_json(
            create_page_operation, conn,
            title=title, content=content, category=category, tags=tags,
            source_type=source_type, source_url=source_url, source_file=source_file,
            description=description, author=author,
            origin=origin, references=references, derived_from=derived_from,
            conflict=conflict, occurred_at=occurred_at, time_kind=time_kind,
        )
        if "error" not in data:
            page_id = str(data.get("page_id") or "")
            try:
                from sgme.data import governance_dao

                governance_dao.record_audit(
                    _app_state.get("mem_conn"),
                    asset_type="wiki", asset_id=page_id, action="create",
                    actor="mcp", before=before,
                    after=wiki_dao.get_page(conn, page_id) if page_id else None,
                )
            except Exception:  # noqa: BLE001——审计面不阻塞 MCP 写入
                logger.warning("MCP wiki create 审计写入失败（忽略）", exc_info=True)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def wiki_page_update(
        page_id: str,
        content: str,
        append: bool = True,
        author: str | None = None,
        description: str | None = None,
        title: str | None = None,
        category: str | None = None,
        tags: list[str] | None = None,
        origin: dict | None = None,
        references: list[dict] | None = None,
        occurred_at: str | None = None,
        time_kind: str | None = None,
    ) -> str:
        """按 page_id 更新/追加 wiki 页面（自进化写回主通道，W3）。

        append=true（默认）：追加到正文末尾（ADD-only + entry hash 去重幂等，
        content 同 hash 重复提交返回 noop）；description 默认不动（显式传才更新）。
        title/category/tags：页面级元数据，显式传才更新（与 HTTP PATCH 对齐）。
        出处追加（SGME 2.1 §4.3）：origin.session_ids 或 references 传入时，
        references 合并去重 + page_version+1，正文结论不动（noop 时也追加出处）；
        时间轴列 occurred_at/time_kind（stated/ingested）显式传入才落。
        """
        import json
        import sqlite3

        from sgme.data import wiki_dao
        from sgme.operations.wiki import update_page as update_page_operation

        conn: sqlite3.Connection | None = _app_state.get("wiki_conn")
        if conn is None:
            return json.dumps({"error": "wiki 扩展未启用"}, ensure_ascii=False)
        # T-476：MCP update 入口与 HTTP PATCH /v1/wiki/pages/{id} 对齐——写前/写后双快照
        before = wiki_dao.get_page(conn, page_id) if page_id else None
        data = _op_json(
            update_page_operation, conn, page_id,
            content=content, append=append, author=author, description=description,
            title=title, category=category, tags=tags,
            origin=origin, references=references,
            occurred_at=occurred_at, time_kind=time_kind,
        )
        if "error" not in data:
            try:
                from sgme.data import governance_dao

                governance_dao.record_audit(
                    _app_state.get("mem_conn"),
                    asset_type="wiki", asset_id=page_id, action="update",
                    actor="mcp", before=before,
                    after=wiki_dao.get_page(conn, page_id),
                )
            except Exception:  # noqa: BLE001——审计面不阻塞 MCP 写入
                logger.warning("MCP wiki update 审计写入失败（忽略）", exc_info=True)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def wiki_evolve_trigger(
        session_key: str | None = None,
        min_rounds: int = 5,
        limit: int = 5,
    ) -> str:
        """自进化触发（W4）：会话 → 经验 → 写回 wiki 手册。

        流程：费用门禁（消息块 ≥ min_rounds）→ LLM 提炼 → 规则闸门 →
        写入（append 踩坑记录 / create 新手册页）→ 审计（wiki_evolve）。
        """
        import json
        import sqlite3

        from sgme.operations.evolve import evolve_trigger as evolve_operation

        conn: sqlite3.Connection | None = _app_state.get("wiki_conn")
        session_conn: sqlite3.Connection | None = _app_state.get("session_conn")
        if conn is None or session_conn is None:
            return json.dumps({"error": "wiki/session 扩展未启用"}, ensure_ascii=False)
        # 传 llm 段（含顶层 chains）：降级链 call_with_fallback 读 cfg["chains"]，完整 cfg 的 chains 在 cfg["llm"] 下
        data = _op_json(
            evolve_operation, conn, session_conn, _app_state.get("cfg", {}).get("llm"),
            session_key=session_key, limit=limit, min_rounds=min_rounds,
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def config_get(section: str | None = None) -> str:
        """读取 SGME 运行时配置（section 可选：l2_extraction/scene_aggregate/refine/search/backup）。

        v0.7：业务逻辑已下沉 sgme.operations.config，本工具只做协议翻译。
        输出与 v0.6 逐字段等价——沿用**宽松版** get_config（未知段不报错，
        直接回 config: null），且全量读**不带** writable_sections（HTTP 才有）。
        """
        import json

        # 规范：operations 一律走完整子模块路径导入（详见 operations/__init__.py）
        # ⚠️ sgme.operations.config ≠ sgme.config，故用别名区分。
        from sgme.operations.config import get_config as get_config_operation
        from sgme.operations.config import get_mcp_payload as config_get_mcp_payload

        cfg = _app_state["cfg"]

        data = _op_json(get_config_operation, cfg, section=section)
        if "error" in data:
            return json.dumps(data, ensure_ascii=False)
        return json.dumps(config_get_mcp_payload(data), ensure_ascii=False)

    @mcp.tool()
    @tool
    def config_update(section: str, values: dict, ctx: Context | None = None) -> str:
        """更新 SGME 配置段（热生效 + 落盘 sgme.yaml）。SCSM 经此接口远程设置。

        v0.7：业务逻辑已下沉 sgme.operations.config，本工具只做协议翻译。
        走 **MCP 版** update_config_section（未知段文案不带可用段列表、
        落盘失败转 ``{"error": "配置落盘失败: ..."}``），与 v0.6 逐字段等价。

        T-224：需管理员 Key（请求级校验 SGME_ADMIN_KEY，与 HTTP
        PUT /v1/admin/config 同语义）；非管理员 Key → ERR_FORBIDDEN。
        """
        import json

        # ⚠️ sgme.operations.config ≠ sgme.config，故用别名区分。
        from sgme.operations.config import update_config_section as update_config_operation
        from sgme.operations.config import update_payload as config_update_payload

        ok, err = _require_admin(ctx)
        if not ok:
            return json.dumps({"error": err, "code": "ERR_FORBIDDEN"}, ensure_ascii=False)
        cfg = _app_state["cfg"]

        data = _op_json(update_config_operation, cfg, section=section, values=values)
        if "error" in data:
            return json.dumps(data, ensure_ascii=False)
        _app_state["cfg"] = cfg
        return json.dumps(config_update_payload(data), ensure_ascii=False)

    # ---------- 创意 / 待办 / 项目（2026-08-13 用户定：用户主动驱动，agent 执行） ----------

    @mcp.tool()
    @tool
    def idea_add(content: str, priority: int | None = None, source_ref: str | None = None) -> str:
        """人工添加创意（用户主动提出才记录，提炼 LLM 不再自动打标）。

        T-56：写入独立 ideas 表（创意长期保存，无 TTL）。删除/编辑/升格
        走 HTTP API（/v1/admin/ideas*）或 WebUI。
        """
        import json

        from sgme.operations.idea import add_idea as add_idea_operation

        mem_conn = _app_state["mem_conn"]
        data = _op_json(
            add_idea_operation, mem_conn,
            content=content, priority=priority, source_ref=source_ref,
        )
        return json.dumps(_receipt_brief(data), ensure_ascii=False)  # T-204 D0 回执精简

    @mcp.tool()
    @tool
    def demand_create(
        title: str,
        content: str | None = None,
        priority: int | None = None,
        project_id: str | None = None,
        source_ref: str | None = None,
        origin_idea_id: str | None = None,
    ) -> str:
        """新建待办/需求（跨项目统一待办池，backlog 化）。

        可指定 project_id 标记所属项目（过滤查询用）；可指定 origin_idea_id 从创意升格
        （与 HTTP 行为对齐）。时间戳（加入/完成）由服务端自动落库。状态流转走 HTTP API
        （PUT /v1/admin/demands/{id}/status）。
        """
        import json

        from sgme.operations.demand import create_demand as create_demand_operation

        mem_conn = _app_state["mem_conn"]
        data = _op_json(
            create_demand_operation, mem_conn,
            body={
                "title": title,
                **({"content": content} if content is not None else {}),
                **({"priority": priority} if priority is not None else {}),
                **({"project_id": project_id} if project_id is not None else {}),
                **({"source_ref": source_ref} if source_ref is not None else {}),
                **({"origin_idea_id": origin_idea_id} if origin_idea_id is not None else {}),
            },
        )
        return json.dumps(_receipt_brief(data), ensure_ascii=False)  # T-204 D0 回执精简

    @mcp.tool()
    @tool
    def project_register(
        project_id: str,
        path: str | None = None,
        name: str | None = None,
        git_repo: str | None = None,
        milestone: str | None = None,
    ) -> str:
        """登记/创建项目（用户主动立项；upsert，二次登记=更新）。

        project_id 纯英文且一律大写（必填）；新建时 path 必填（NOT NULL 列）。
        """
        import json

        from sgme.operations.project import register_project as register_project_operation

        mem_conn = _app_state["mem_conn"]
        data = _op_json(
            register_project_operation, mem_conn,
            project_id=project_id, path=path, name=name,
            git_repo=git_repo, milestone=milestone,
        )
        return json.dumps(_receipt_brief(data), ensure_ascii=False)  # T-204 D0 回执精简

    # ---------- 项目卡（D-100 / T-516 C3，2026-12-10） ----------

    @mcp.tool()
    @tool
    def project_card_get(project_id: str) -> str:
        """读项目卡（card / exists / schema / project）。

        `exists=false` = 项目已登记但**尚未建卡**（不是错误，卡随注册建立）。
        schema 含 6 槽位定义与字数上限，前端/agent 按它渲染与校验，不要硬编码。
        注入（inject(project_id=…)）里项目卡块的 items 形状是 `{slot,label,values}`，
        与其它块 `items[].content` 不同——按 `kind="project_card"` 分派。
        """
        import json

        from sgme.operations.project import get_project_card as get_project_card_operation

        mem_conn = _app_state["mem_conn"]
        # 查询工具**全量返回**：不走 _receipt_brief（它只留 id+status，会把
        # card/exists/schema 砍成空壳——C3 审查 A2）。
        data = _op_json(get_project_card_operation, mem_conn, project_id)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def project_card_update(
        project_id: str,
        slot_key: str,
        value: str | None = None,
        reason: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        """人工改项目卡**一个槽位**（整槽覆盖；value=null 清空该槽并留痕）。需管理员 Key。

        多值槽（stage/decisions/blockers/stack）的 `value` 可写成 **JSON 数组字符串**
        （如 `'["A","B"]'`）或**换行分隔**（`"A\nB"`）——两者都会落成多条；
        单值槽（goal/next）不拆。`value=[]` 与 `null` 同效（清空）。

        写卡属管理面动作：非 admin key → 返回 error JSON（C3 审查 A2 下半，先例 skill_put）。
        追加语义（append_item）只给提炼管线，本工具不暴露。
        """
        import json

        ok, msg = _require_admin(ctx)
        if not ok:
            return json.dumps({"error": msg}, ensure_ascii=False)

        from sgme.operations.project import update_project_card as update_project_card_operation

        mem_conn = _app_state["mem_conn"]
        data = _op_json(
            update_project_card_operation,
            mem_conn,
            project_id,
            slot_key=slot_key,
            value=value,
            reason=reason,
        )
        return json.dumps(_receipt_brief(data), ensure_ascii=False)

    # ---------- 信号消费（ST-27 T-60：agent 成为消费者，谁消费谁标记） ----------

    @mcp.tool()
    @tool
    def signal_pull(signal_type: str | None = None, limit: int = 20) -> str:
        """拉取未消费关怀信号（type=care_* 等，ST-27）。

        会话开始主动消费：拉取未消费的关怀信号，决定是否关怀用户。
        signal_type 可选过滤（care_todo_due/care_mood/care_overwork/care_daily）；
        None 拉全部 care_* 未消费信号。
        """
        import json
        import sqlite3

        from sgme.care import signals as signals_mod

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        items = signals_mod.list_care_signals(
            mem_conn, signal_type=signal_type, unconsumed_only=True, limit=min(limit, 50),
        )
        return json.dumps({"signals": items, "total": len(items)}, ensure_ascii=False)

    @mcp.tool()
    @tool
    def signal_claim(event_id: str, ctx: Context | None = None) -> str:
        """原子认领信号（谁消费谁标记，ST-27）。

        认领成功返回 claimed=true；已被他人消费返回 claimed=false（并发抢失败，
        跳过即可）。agent_id 从鉴权 key 反查（MCP 上下文）。
        """
        import json
        import sqlite3

        from sgme.signal import engine as signal_engine

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        agent_id = None
        if ctx is not None:
            try:
                req = ctx.request_context.request
                if req is not None:
                    key = getattr(req.state, "api_key", None)
                    key_store = _app_state.get("key_store")
                    if key_store is not None:
                        agent_id = key_store.resolve_agent_id(key)
            except Exception:
                agent_id = None
        ok = signal_engine.claim(mem_conn, event_id, agent_id or "unknown")
        return json.dumps(
            {"event_id": event_id, "claimed": ok, "agent_id": agent_id}, ensure_ascii=False,
        )

    @mcp.tool()
    @tool
    def signal_ack(
        event_id: str,
        status: str,
        result: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        """写消费回执（ST-27）：claimed / acked / failed。

        认领后处理完调用，报告处理结果（供溯源 + 释放认领语义）。
        agent_id 从鉴权 key 反查（MCP 上下文）。
        """
        import json
        import sqlite3

        from sgme.data import signal_dao

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        agent_id = None
        if ctx is not None:
            try:
                req = ctx.request_context.request
                if req is not None:
                    key = getattr(req.state, "api_key", None)
                    key_store = _app_state.get("key_store")
                    if key_store is not None:
                        agent_id = key_store.resolve_agent_id(key)
            except Exception:
                agent_id = None
        if status not in ("claimed", "acked", "failed"):
            return json.dumps({"error": f"非法回执状态: {status}"}, ensure_ascii=False)
        signal_dao.ack_signal(mem_conn, event_id, agent_id or "unknown", status, result)
        return json.dumps(
            {"event_id": event_id, "agent_id": agent_id, "status": status}, ensure_ascii=False,
        )

    @mcp.tool()
    @tool
    def signal_clear(
        signal_type: str | None = None,
        subscriber_id: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        """批量清空未消费信号（T-87）：全部标记已消费（幂等）。

        积压信号清理/WebUI「全部消费」同语义的管理操作：
        - signal_type 可选类型精确过滤（如 care_daily / anomaly_warn）；None = 全部
        - subscriber_id 可选：同步推进该订阅者持久游标（pull/SSE 视角一并清空）
        - 幂等：二次调用 consumed=0；已消费信号不被重复标记
        - consumed_by 从鉴权 key 反查（MCP 上下文），溯源清空方
        - T-224：需管理员 Key（请求级校验，与 HTTP POST /v1/admin/events/consume_all
          同语义）；非管理员 Key → ERR_FORBIDDEN，前置门禁先于任何副作用。
        """
        import json
        import sqlite3

        from sgme.operations.events import events_consume_all as events_consume_all_operation

        # T-224：门禁前置（先拒后做）——普通 agent key 不得批量清空他人信号
        ok, err = _require_admin(ctx)
        if not ok:
            return json.dumps({"error": err, "code": "ERR_FORBIDDEN"}, ensure_ascii=False)
        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        agent_id = None
        if ctx is not None:
            try:
                req = ctx.request_context.request
                if req is not None:
                    key = getattr(req.state, "api_key", None)
                    key_store = _app_state.get("key_store")
                    if key_store is not None:
                        agent_id = key_store.resolve_agent_id(key)
            except Exception:
                agent_id = None
        data = _op_json(
            events_consume_all_operation, mem_conn,
            event_type=signal_type, subscriber_id=subscriber_id, consumed_by=agent_id,
        )
        return json.dumps(data, ensure_ascii=False)

    # ---------- 角色模板（ST-29：agent 发现并调用角色，换皮不换芯） ----------

    @mcp.tool()
    @tool
    def role_list() -> str:
        """列出可用角色模板（ST-29）：管家/伴侣/朋友/导师，含人设摘要。

        换皮不换芯——角色只是沟通外皮，记忆池（芯）不动。agent 会话开始或
        用户指定角色时调用，按用户当前需求选择；选后调 role_assemble 拿人设。
        """
        import json

        from sgme.operations.care import list_roles as list_roles_operation

        data = _op_json(list_roles_operation)
        if "error" in data:
            return json.dumps(data, ensure_ascii=False)
        # 附加当前角色 id（未设置 → None），供 agent 判断是否需要重选
        from sgme.operations.care import get_active_role as get_active_operation
        active = _op_json(get_active_operation)
        data["active_role"] = active.get("role_id") if isinstance(active, dict) else None
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def role_assemble(
        role_id: str,
        inject_mode: str | None = None,
        render: bool = False,
        user_name: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        """装配角色沟通提示词（ST-29）：角色卡 system_prompt + care_policy + 画像。

        - 角色不存在 → {"error": "..."}（先 role_list 确认 role_id）
        - inject_mode 兼容开关：非空即附加默认 I1/I2/I3 三层画像（模板名不再生效）
        - render=True：替换 {{char}}/{{user}} 宏（user_name 缺省「你」）；
          **默认 False 保留宏**（老消费方兼容）。新接入请传 render=True，
          否则宏会原样进模型，用户可能看到「早安，{{user}}。」
        - 隐私层（D-65）：调用方 agent_id 从鉴权 key 反查（MCP Context，**不接受
          参数自称**）；角色卡 privacy_agents 白名单外 → {"error": "无权装配该角色..."}
          并写 security_log 审计。直调（无请求上下文）反查不到身份（unknown/anonymous），
          有白名单的角色按拒绝处理（fail-closed）。
        """
        import json
        import sqlite3

        from sgme.operations.care import assemble as assemble_operation

        mem_conn: sqlite3.Connection = _app_state["mem_conn"]
        cfg = _app_state["cfg"]
        # 与 signal_claim/append 同款反查：ApiKeyMiddleware 落 request.state.api_key
        caller = _usage_caller(ctx)
        data = _op_json(
            assemble_operation, role_id, mem_conn, cfg,
            inject_mode=inject_mode, render=render, user_name=user_name,
            agent_id=caller,
        )
        if "error" in data:
            return json.dumps(data, ensure_ascii=False)
        # 精简返回：system_prompt / care_policy / persona / 画像块（role_id/role_name 冗余保留）
        return json.dumps({
            "role_id": data.get("role_id"),
            "role_name": data.get("role_name"),
            "system_prompt": data.get("system_prompt"),
            "care_policy": data.get("care_policy"),
            "persona": data.get("persona"),
            "profile_blocks": data.get("profile_blocks", []),
        }, ensure_ascii=False)

    @mcp.tool()
    @tool
    def role_active_get() -> str:
        """读取当前沟通角色（ST-29）；未设置返回 role_id=null。"""
        import json

        from sgme.operations.care import get_active_role as get_active_operation

        data = _op_json(get_active_operation)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def role_active_set(role_id: str) -> str:
        """设置当前沟通角色（ST-29，换皮不换芯：只换角色，记忆池不动）。

        角色必须存在（role_list 可见）；非法/不存在 id → {"error": "..."}。
        """
        import json

        from sgme.operations.care import set_active_role as set_active_operation

        data = _op_json(set_active_operation, role_id)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def persona_fill(role_id: str, question: str) -> str:
        """人设懒补全与写回（D-76）：用户追问角色人生中没写过的细节时调用。

        四步闭环：查角色档案 → 命中直接用（status=hit，措辞可变事实不变）→
        未命中生成类型级背景+冲突检查+立即写回角色卡 character_book
        （status=filled，generated 标记）→ 用 answer 回答用户。
        冲突补不了 → status=unset，answer=「这个我没提过。」，不写回。
        角色人生事实只进角色卡，**永不写记忆池**（隔离铁律）。
        角色不存在/LLM 不可用 → {"error": "..."}。
        """
        import json

        from sgme.operations.care import persona_fill as persona_fill_operation

        cfg = _app_state["cfg"]
        data = _op_json(persona_fill_operation, role_id, question, cfg)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def guard_reply(role_id: str, reply: str, session_id: str = "") -> str:
        """越界三级后果（D-77）：角色回复发出前调用，自检并改写越界表述。

        三级：①软拦截——命中禁用项（身份自曝/客服腔/愧疚挽留/编造专名）
        → LLM 改写一次；②记录——写角色卡 extensions.sgme_violations
        （原句截断 60 字）；③硬后果——同类同会话 ≥2 返回 constraint
        （后续回复须更正/收回），同类当日 ≥3 发布 anomaly_warn。
        未命中 → status=clean 原样返回 reply；命中 → status=rewritten，
        用返回的 reply 发送（不要发 original）。越界只写角色卡，不进记忆池。
        """
        import json

        from sgme.operations.care import guard_reply as guard_reply_operation

        cfg = _app_state["cfg"]
        mem_conn = _app_state.get("mem_conn")
        data = _op_json(
            guard_reply_operation, role_id, reply, cfg,
            session_id=session_id, mem_conn=mem_conn,
        )
        return json.dumps(data, ensure_ascii=False)

    # ---------- 技能四级披露（ST-36 M2：L1/L2/L3 + 检索） ----------

    def _skills_disabled(cfg: dict | None) -> bool:
        """skills 模块是否禁用（未配置段视为禁用——读侧不猜默认源）。"""
        section = (cfg or {}).get("skills")
        if not isinstance(section, dict):
            return True
        return not section.get("enabled", True)

    @mcp.tool()
    @tool
    def skill_search(query: str, limit: int = 5, ctx: Context | None = None) -> str:
        """技能检索（ST-36 M2）：BM25+向量融合 → [{name,score,source}]，先搜后取。"""
        import json
        import sqlite3

        from sgme.operations.skills import search_skills as search_skills_impl

        cfg = _app_state["cfg"]
        if _skills_disabled(cfg):
            return json.dumps({"error": "skills 模块未启用"}, ensure_ascii=False)
        wiki_conn: sqlite3.Connection | None = _app_state.get("wiki_conn")
        # T-112：传 skills_conn 走库内检索（FTS5 + 持久化向量），None 时回退内存索引
        skills_conn = _app_state.get("skills_conn")
        try:
            hits = search_skills_impl(
                query, cfg, wiki_conn, limit=min(limit, 20), skills_conn=skills_conn
            )
        except Exception as e:
            return json.dumps({"error": f"技能检索失败: {e}"}, ensure_ascii=False)
        _record_search_usage(query, hits, ctx)
        return json.dumps(hits, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_digest(name: str) -> str:
        """技能摘要 L1（ST-36 M2）：frontmatter+骨架+uses 清单——审核媒介，先看再取全文。"""
        import json
        import sqlite3

        from sgme.operations.skills import skill_digest as digest_operation

        cfg = _app_state["cfg"]
        if _skills_disabled(cfg):
            return json.dumps({"error": "skills 模块未启用"}, ensure_ascii=False)
        wiki_conn: sqlite3.Connection | None = _app_state.get("wiki_conn")
        # 2.0 全存库：库优先（与 HTTP 端点同参数），None 时操作层回退扫盘
        skills_conn: sqlite3.Connection | None = _app_state.get("skills_conn")
        data = _op_json(digest_operation, cfg, wiki_conn, name=name, skills_conn=skills_conn)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_get(name: str, section: str | None = None, task_ref: str | None = None) -> str:
        """技能全文 L2（ST-36 M2）：显式注入正文；section 给定时只回该节（省 token）。

        task_ref（可选）：任务标识——D21-39 证据台账按它去重（同一任务多次取用
        只算一次证据）；不传则只留痕、不参与 verified 判据。
        """
        import json
        import sqlite3

        from sgme.operations.skills import skill_get as get_operation

        cfg = _app_state["cfg"]
        if _skills_disabled(cfg):
            return json.dumps({"error": "skills 模块未启用"}, ensure_ascii=False)
        wiki_conn: sqlite3.Connection | None = _app_state.get("wiki_conn")
        # 2.0 全存库：库优先（与 HTTP 端点同参数），None 时操作层回退扫盘
        skills_conn: sqlite3.Connection | None = _app_state.get("skills_conn")
        data = _op_json(get_operation, cfg, wiki_conn, name=name, section=section,
                        skills_conn=skills_conn,
                        mem_conn=_app_state.get("mem_conn"),
                        task_ref=task_ref,
                        caller=None)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_materialize(
        name: str,
        dest_dir: str,
        allowed_roots: list[str] | None = None,
        task_ref: str | None = None,
    ) -> str:
        """技能物化 L3（ST-36 M2）：字节保真落盘 dest_dir/<name>/SKILL.md，返回 path+sha256。

        脚本执行用——不走 LLM 转写；dest_dir 为你的工作区目录（必填）。
        ⚠️ 落盘发生在 SGME 服务端文件系统：dest_dir 与返回的 path 都是服务端视角，
        跨机调用（agent 在本地、SGME 在远端）本地拿不到产物——改用 HTTP 包通道
        GET /v1/skills/{name}/package（agent key）下载完整 tar.gz 包（含 scripts/、
        install.py 等随附文件）在本地解包，或 skill_get 取正文自行写盘；
        非 Windows 服务端收到盘符路径会明确报错（不再假成功）。
        allowed_roots（可选，catalog 审核整改 2026-10；T-462 收紧）：声明落盘白名单，
        只能**收窄**服务端 ``skills.materialize_roots``（强制白名单；服务端未配置
        = 缺省 deny，dest_dir 不在其内直接报错）。
        """
        import json
        import sqlite3

        from sgme.operations.skills import materialize as materialize_operation

        cfg = _app_state["cfg"]
        if _skills_disabled(cfg):
            return json.dumps({"error": "skills 模块未启用"}, ensure_ascii=False)
        wiki_conn: sqlite3.Connection | None = _app_state.get("wiki_conn")
        # 2.0 全存库：记录解析库优先（SKILL.md 字节仍取原文件），None 时回退扫盘
        skills_conn: sqlite3.Connection | None = _app_state.get("skills_conn")
        data = _op_json(
            materialize_operation, cfg, wiki_conn,
            name=name, dest_dir=dest_dir, allowed_roots=allowed_roots,
            skills_conn=skills_conn,
            mem_conn=_app_state.get("mem_conn"),
            task_ref=task_ref,
            caller=None,
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_evidence(name: str) -> str:
        """技能 verified 证据状态（只读）：同一正文版本下 ≥3 个不同任务成功、无失败反例。

        判据按 ``raw_sha256`` 版本锚点算，正文覆盖后计数清零重计。
        """
        import json
        import sqlite3

        from sgme.operations.skills import evaluate_verified

        cfg = _app_state["cfg"]
        if _skills_disabled(cfg):
            return json.dumps({"error": "skills 模块未启用"}, ensure_ascii=False)
        skills_conn: sqlite3.Connection | None = _app_state.get("skills_conn")
        usage_conn: sqlite3.Connection | None = _app_state.get("mem_conn")
        if skills_conn is None or usage_conn is None:
            return json.dumps({"error": "skills.db / memory.db 未就绪"}, ensure_ascii=False)
        data = _op_json(evaluate_verified, skills_conn, usage_conn, name)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_set_status(name: str, target: str, reviewer: str | None = None) -> str:
        """推进技能五态（唯一状态写入口，需管理员 Key）。

        - ``candidate → verified`` 必须过证据判据（≥3 个不同任务成功、无失败反例）；
        - ``verified → approved`` 是人审动作，``reviewer`` 只留痕；
        - 其余迁移按 ``data/skill_status.STATUS_TRANSITIONS`` 校验，非法拒绝。
        """
        import json
        import sqlite3

        from sgme.operations.skills import advance_skill_status

        cfg = _app_state["cfg"]
        if _skills_disabled(cfg):
            return json.dumps({"error": "skills 模块未启用"}, ensure_ascii=False)
        ok, _caller = _require_admin(None)
        if not ok:
            return json.dumps({"error": "需要管理员 Key"}, ensure_ascii=False)
        skills_conn: sqlite3.Connection | None = _app_state.get("skills_conn")
        if skills_conn is None:
            return json.dumps({"error": "skills.db 未就绪"}, ensure_ascii=False)
        data = _op_json(
            advance_skill_status, skills_conn, _app_state.get("mem_conn"),
            name, target, reviewer=reviewer,
        )
        return json.dumps(data, ensure_ascii=False)

    # ---------- 技能：L0 列表 / 冷启动 / 写侧管理（ST-36，补全 MCP 缺口） ----------

    @mcp.tool()
    @tool
    def skill_list(offset: int = 0, limit: int | None = None) -> str:
        """技能 L0 索引列表（ST-36）：name/description/category/tags，支持分页浏览全量。"""
        import json

        from sgme.operations.skills import list_skills as list_operation

        cfg = _app_state["cfg"]
        if _skills_disabled(cfg):
            return json.dumps({"error": "skills 模块未启用"}, ensure_ascii=False)
        wiki_conn = _app_state.get("wiki_conn")
        data = _op_json(list_operation, cfg, wiki_conn, offset=offset, limit=limit)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_candidate_pending(
        limit: int = 20, offset: int = 0, min_confidence: float | None = None
    ) -> str:
        """技能候选待消费列表（D-67）：route=skill_candidate 且尚未转入候选池的记忆。"""
        import json

        from sgme.operations import skill_candidates as sc

        data = _op_json(
            sc.list_pending_route_memories,
            _app_state.get("mem_conn"),
            _app_state.get("skills_conn"),
            limit=limit,
            offset=offset,
            min_confidence=min_confidence,
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_candidate_list(
        status: str | None = None,
        min_confidence: float | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        """技能候选池列表（D-67）：按状态/置信度分页。"""
        import json

        from sgme.operations import skill_candidates as sc

        data = _op_json(
            sc.list_skill_candidates,
            _app_state.get("skills_conn"),
            status=status,
            min_confidence=min_confidence,
            limit=limit,
            offset=offset,
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_candidate_adopt(
        memory_id: str,
        status: str | None = None,
        note: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        """把一条 skill_candidate 记忆转成技能候选（D-67，幂等；需管理员 Key）。"""
        import json

        from sgme.operations import skill_candidates as sc

        ok, err = _require_admin(ctx)
        if not ok:
            return json.dumps({"error": err, "code": "ERR_FORBIDDEN"}, ensure_ascii=False)
        data = _op_json(
            sc.adopt_skill_candidate,
            _app_state.get("mem_conn"),
            _app_state.get("skills_conn"),
            memory_id,
            status=status,
            note=note,
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_candidate_review(
        memory_id: str,
        decision: str,
        note: str | None = None,
        reviewer: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        """审核技能候选（D-67）：accepted/ignored/pending/promoted，幂等；需管理员 Key。"""
        import json

        from sgme.operations import skill_candidates as sc

        ok, err = _require_admin(ctx)
        if not ok:
            return json.dumps({"error": err, "code": "ERR_FORBIDDEN"}, ensure_ascii=False)
        # T3（三缺口补齐 2026-11-14）：promoted 真落成需要 hub——按 cfg 初始化
        # skills_hub（未启用 → None → operations 层对 promoted 明确失败，不降级）。
        hub = None
        try:
            from sgme.skills_hub import init as init_skills_hub

            hub = init_skills_hub(_app_state.get("cfg"))
        except Exception:  # noqa: BLE001——配置非法按「无 hub」处理
            hub = None
        data = _op_json(
            sc.review_skill_candidate,
            _app_state.get("mem_conn"),
            _app_state.get("skills_conn"),
            memory_id,
            decision,
            note=note,
            reviewer=reviewer,
            hub=hub,
        )
        return json.dumps(data, ensure_ascii=False)

    # ---------- 2.1 D21-34 / D21-39：调用端显式提名通道 ----------

    @mcp.tool()
    @tool
    def skill_nomination_list(limit: int = 50) -> str:
        """技能提名队列（D21-34/D21-39）：pending 指针 + 状态计数（查询时惰性过期）。

        route=skill 只出提名建议（skill_nominations 指针，不落记忆池）；agent 在
        这里看到待采纳的方法，用 skill_nomination_adopt 凭 nomination_id 提交
        SKILL.md 全文。返回 items（含 age_days）/ count / by_status /
        expired_this_call / retention_days。
        """
        import json

        from sgme.operations.skill_nominations import (
            list_nominations,
            retention_days_from_cfg,
        )

        mem_conn = _app_state.get("mem_conn")
        if mem_conn is None:
            return json.dumps(
                {"error": "memory.db 不可用，提名队列无法读取"}, ensure_ascii=False
            )
        data = list_nominations(
            mem_conn,
            limit=max(1, min(int(limit or 50), 500)),
            retention_days=retention_days_from_cfg(_app_state.get("cfg") or {}),
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_nomination_adopt(nomination_id: str, content: str) -> str:
        """采纳技能提名（D21-34/D21-39）：凭 nomination_id 提交 SKILL.md 全文。

        content 必填且 ≤8K 字符、必须过技能 gates（frontmatter / 大小 /
        kebab-case）、frontmatter 禁止声明 scripts（防任意代码注入）、且与指针
        摘录至少一个完整句子重合（≥10 字）。成功 = 指针置 adopted + 技能候选
        落库（status=pending，人审前不进检索主面）；幂等键 = nomination_id。
        """
        import json

        from sgme.operations.skill_nominations import adopt_nomination

        mem_conn = _app_state.get("mem_conn")
        if mem_conn is None:
            return json.dumps(
                {"error": "memory.db 不可用，提名无法采纳"}, ensure_ascii=False
            )
        res = adopt_nomination(
            mem_conn,
            _app_state.get("skills_conn"),
            str(nomination_id or "").strip(),
            content,
        )
        if not res.get("ok"):
            return json.dumps(
                {
                    "error": res.get("message") or "提名采纳失败",
                    "code": res.get("error_code") or "ERR_INTERNAL",
                },
                ensure_ascii=False,
            )
        return json.dumps(res, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_coldstart() -> str:
        """技能冷启动包（ST-36 M5）：仅注入《技能检索协议》1 个 skill（全量技能不预载）+ SGME 操作手册，教 agent 用 skill_search 按需检索、skill_get 拉全文注入。"""
        import json

        from sgme.operations.skills import cold_start as coldstart_operation

        cfg = _app_state["cfg"]
        if _skills_disabled(cfg):
            return json.dumps({"error": "skills 模块未启用"}, ensure_ascii=False)
        wiki_conn = _app_state.get("wiki_conn")
        data = _op_json(coldstart_operation, cfg, wiki_conn)
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_put(name: str, content: str, ctx: Context | None = None) -> str:
        """写入/覆盖技能（ST-36 M3 写侧）：content 为 SKILL.md 全文（自动解析 frontmatter）。

        需以管理员 Key 连接 MCP（请求级校验 SGME_ADMIN_KEY，非管理员 Key →
        ERR_FORBIDDEN）；skills.source_dirs 未配置 → 报错。
        """
        import json

        from sgme.skills import store as skills_store
        from sgme.skills.indexer import parse_skill_md, validate_name

        ok, err = _require_admin(ctx)
        if not ok:
            return json.dumps({"error": err, "code": "ERR_FORBIDDEN"}, ensure_ascii=False)
        cfg = _app_state["cfg"]
        source_dirs = (cfg.get("skills") or {}).get("source_dirs") or []
        if not source_dirs:
            return json.dumps({"error": "skills.source_dirs 未配置，无法写入技能"}, ensure_ascii=False)
        try:
            validate_name(name)
        except ValueError as e:
            return json.dumps({"error": f"非法技能名: {e}"}, ensure_ascii=False)
        if not isinstance(content, str) or not content.strip():
            return json.dumps({"error": "content（SKILL.md 全文）不能为空"}, ensure_ascii=False)
        parsed = parse_skill_md(content)
        meta = dict(parsed["meta"])
        try:
            result = skills_store.write_skill(name, meta, parsed["body"], source_dirs,
                                              cfg=cfg)
        except skills_store.StoreError as e:
            return json.dumps({"error": f"技能写入失败: {e.message}", "code": "ERR_INTERNAL"},
                              ensure_ascii=False)
        if not result.get("ok"):
            if result.get("code") == "skill_frozen":
                # T-478：写侧冻结闸（与 promote 的 ERR_SKILL_FROZEN 同码同文案口径）
                return json.dumps(
                    {"error": skills_store.FROZEN_MESSAGE, "code": "ERR_SKILL_FROZEN"},
                    ensure_ascii=False,
                )
            return json.dumps(
                {"error": result.get("code"), "violations": result.get("violations", [])},
                ensure_ascii=False,
            )
        _reindex_skills_db()
        return json.dumps(
            {"ok": True, **{k: v for k, v in result.items() if k != "ok"}},
            ensure_ascii=False,
        )

    @mcp.tool()
    @tool
    def skill_delete(name: str, hard: bool = False, force: bool = False, ctx: Context | None = None) -> str:
        """删除技能（ST-36 M3 写侧）：默认软删（deprecated 标记）；hard=True 物理删；有入向 uses 引用需 force=True。需管理员 Key（请求级校验）。"""
        import json

        from sgme.skills import store as skills_store

        ok, err = _require_admin(ctx)
        if not ok:
            return json.dumps({"error": err, "code": "ERR_FORBIDDEN"}, ensure_ascii=False)
        cfg = _app_state["cfg"]
        source_dirs = (cfg.get("skills") or {}).get("source_dirs") or []
        if not source_dirs:
            return json.dumps({"error": "skills.source_dirs 未配置，无法删除技能"}, ensure_ascii=False)
        try:
            result = skills_store.remove_skill(name, hard=hard, force=force,
                                               source_dirs=source_dirs, cfg=cfg)
        except skills_store.StoreError as e:
            return json.dumps({"error": f"技能删除失败: {e.message}", "code": "ERR_INTERNAL"},
                              ensure_ascii=False)
        if not result.get("ok"):
            if result.get("code") == "skill_frozen":
                return json.dumps(
                    {"error": skills_store.FROZEN_MESSAGE, "code": "ERR_SKILL_FROZEN"},
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "error": result.get("code"),
                    "referenced_by": result.get("referenced_by", []),
                    "violations": result.get("violations", []),
                },
                ensure_ascii=False,
            )
        # 删库：硬删立刻清行、软删立刻置 deprecated（2026-11-06，与 HTTP 端点同款）
        purge_note = _purge_deleted_skill(name, hard=hard)
        _reindex_skills_db()
        return json.dumps(
            {"ok": True, **{k: v for k, v in result.items() if k != "ok"}, **purge_note},
            ensure_ascii=False,
        )

    @mcp.tool()
    @tool
    def skill_rename(name: str, new_name: str, ctx: Context | None = None) -> str:
        """改名（ST-36 M3 写侧，墓碑制）：写新名副本 + 旧位置留 superseded_by 墓碑 + 登记。需管理员 Key（请求级校验）。"""
        import json

        from sgme.skills import store as skills_store

        ok, err = _require_admin(ctx)
        if not ok:
            return json.dumps({"error": err, "code": "ERR_FORBIDDEN"}, ensure_ascii=False)
        cfg = _app_state["cfg"]
        source_dirs = (cfg.get("skills") or {}).get("source_dirs") or []
        registry_path = (cfg.get("skills") or {}).get("tombstone_registry")
        if not source_dirs:
            return json.dumps({"error": "skills.source_dirs 未配置，无法改名"}, ensure_ascii=False)
        try:
            result = skills_store.rename_skill(name, new_name, source_dirs,
                                               registry_path=registry_path, cfg=cfg)
        except skills_store.StoreError as e:
            return json.dumps({"error": f"技能改名失败: {e.message}", "code": "ERR_INTERNAL"},
                              ensure_ascii=False)
        if not result.get("ok"):
            if result.get("code") == "skill_frozen":
                return json.dumps(
                    {"error": skills_store.FROZEN_MESSAGE, "code": "ERR_SKILL_FROZEN"},
                    ensure_ascii=False,
                )
            return json.dumps(
                {"error": result.get("code"), "violations": result.get("violations", [])},
                ensure_ascii=False,
            )
        _reindex_skills_db()
        return json.dumps(
            {"ok": True, **{k: v for k, v in result.items() if k != "ok"}},
            ensure_ascii=False,
        )

    # ---------- 技能缓存与附件（2.0 D-59 两级缓存 + T-404 附件读写） ----------

    @mcp.tool()
    @tool
    def skill_catalog_version() -> str:
        """技能目录版本（两级缓存第 1 级，响应 <100 字节）：批量比对技能前先调。

        何时用：本地已缓存技能目录、要判断「是否需要重新拉目录」时——返回值与本地
        记录相同就零请求复用本地缓存（几百个技能逐个比对会变成几百次请求）。
        对应 HTTP GET /v1/skills/catalog-version（agent key）；技能库未启用返回 disabled。
        """
        import json

        from sgme.operations.skill_cache import catalog_version

        conn = _app_state.get("skills_conn")
        if conn is None:
            return json.dumps({"catalog_version": "disabled"}, ensure_ascii=False)
        return json.dumps({"catalog_version": catalog_version(conn)}, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_manifest(name: str) -> str:
        """单技能清单（两级缓存第 2 级）：package_sha256 相同即复用本地副本，files[] 列附件。

        何时用：①判断某技能是否需要重拉（比对 package_sha256，避免整包传输）；
        ②需要知道该技能有哪些附件（references/scripts/assets，含 sha256/size）时。
        附件原文用 skill_file_get，整包走 HTTP GET /v1/skills/{name}/package。
        """
        import json

        from sgme.operations.skill_cache import skill_manifest as manifest_operation

        conn = _app_state.get("skills_conn")
        if conn is None:
            return json.dumps(
                {"error": "技能库未启用", "code": "ERR_SKILLS_DISABLED"}, ensure_ascii=False
            )
        data = manifest_operation(conn, name)
        if data is None:
            return json.dumps(
                {"error": f"技能不存在: {name}", "code": "ERR_SKILL_NOT_FOUND"},
                ensure_ascii=False,
            )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_file_get(name: str, relpath: str) -> str:
        """读技能附件原文（references/scripts/assets）：库优先，未命中回退技能树磁盘。

        何时用：需要附件正文（参考手册、示例脚本）时——技能正文由 skill_get 给，
        正文里 ./references/x.md 这类引用由本工具取。
        二进制或超 64 KiB 只回 path/size/sha256 摘要并指路 HTTP 原字节通道
        （MCP 是文本协议，字节/超长文本不进上下文）。
        """
        import json

        cfg = _app_state["cfg"]
        if _skills_disabled(cfg):
            return json.dumps({"error": "skills 模块未启用"}, ensure_ascii=False)

        # 2.0 全存库：先读 skill_files（唯一真源）；未命中再回退磁盘（老库/未回填附件）
        conn = _app_state.get("skills_conn")
        raw = None
        if conn is not None:
            from sgme.operations.skill_cache import skill_file as read_file_cached

            raw = read_file_cached(conn, name, relpath)
        if raw is None:
            from sgme.operations.skills import read_skill_file as read_file_operation

            data = _op_json(
                read_file_operation, cfg, _app_state.get("wiki_conn"),
                name=name, relpath=relpath,
            )
            if "error" in data:
                # 操作层错误原文可诊断（技能不存在 / 成员不存在 / 路径形态非法）
                return json.dumps(data, ensure_ascii=False)
            raw = data["content"] if isinstance(data["content"], bytes) else str(data["content"]).encode("utf-8")
            relpath = str(data.get("path") or relpath)
        return json.dumps(_file_payload(name, relpath, raw), ensure_ascii=False)

    @mcp.tool()
    @tool
    def skill_file_put(name: str, relpath: str, content: str, ctx: Context | None = None) -> str:
        """写入技能附件（references/ scripts/ assets/ 白名单；需管理员 Key）。

        何时用：给**已存在**的技能补参考手册或脚本——PUT SKILL.md 只带正文，
        附件没有通道就会让技能里的 references/ 引用变成断链。先 skill_put 建技能，
        再本工具补附件；路径必须在三个白名单目录内（其它路径会被拒）。
        """
        import json

        from sgme.skills import store as skills_store

        ok, err = _require_admin(ctx)
        if not ok:
            return json.dumps({"error": err, "code": "ERR_FORBIDDEN"}, ensure_ascii=False)
        cfg = _app_state["cfg"]
        section = cfg.get("skills") or {}
        source_dirs = section.get("source_dirs") or []
        if not source_dirs:
            return json.dumps({"error": "skills.source_dirs 未配置，无法写入附件"}, ensure_ascii=False)
        if not isinstance(content, str):
            return json.dumps(
                {"error": 'content 必须是文本全文（{"content": "<文件全文>"}）'}, ensure_ascii=False
            )
        try:
            result = skills_store.write_skill_file(
                name, relpath, content, source_dirs, cfg=cfg, **_asset_quota(section)
            )
        except skills_store.StoreError as e:
            return json.dumps(
                {"error": f"附件写入失败: {e.message}", "code": "ERR_INTERNAL"}, ensure_ascii=False
            )
        if not result.get("ok"):
            if result.get("code") == "skill_frozen":
                return json.dumps(
                    {"error": skills_store.FROZEN_MESSAGE, "code": "ERR_SKILL_FROZEN"},
                    ensure_ascii=False,
                )
            not_found = result.get("code") == "not_found"
            return json.dumps(
                {
                    "error": f"附件写入被拒（{result.get('code')}）",
                    "code": "ERR_NOT_FOUND" if not_found else "ERR_INVALID_ARGS",
                    "violations": result.get("violations", []),
                },
                ensure_ascii=False,
            )
        _reindex_skills_db()
        return json.dumps(
            {"ok": True, **{k: v for k, v in result.items() if k != "ok"}},
            ensure_ascii=False,
        )

    @mcp.tool()
    @tool
    def skill_lint(name: str, content: str) -> str:
        """技能格式预检（只校验不入库）：返回 ok/errors/warnings/violations。

        何时用：准备 skill_put 前先自检 SKILL.md 会不会被 lint 门禁拦下
        （省一次失败写 + 一堆违规明细）；纯只读，可反复调用。
        """
        import json

        from sgme.operations.skill_lint import lint_skill
        from sgme.skills.indexer import parse_skill_md

        if not isinstance(content, str) or not content.strip():
            return json.dumps({"error": "content（SKILL.md 全文）不能为空"}, ensure_ascii=False)
        try:
            description = str(parse_skill_md(content)["meta"].get("description") or "")
        except Exception:  # frontmatter 损坏时按空描述继续——lint 会给出结构化的错
            description = ""
        results = lint_skill(name, description, content)
        errors = [r for r in results if r.get("level") == "error"]
        warnings = [r for r in results if r.get("level") == "warn"]
        return json.dumps(
            {
                "ok": not errors,
                "name": name,
                "errors": errors,
                "warnings": warnings,
                "violations": [e["message"] for e in errors],
            },
            ensure_ascii=False,
        )

    # ---------- 凭据模块（EP-11：读侧两工具） ----------

    @mcp.tool()
    @tool
    def credential_list(ctx: Context | None = None) -> str:
        """凭据列表（EP-11 / D-37 v1.2）：键名+元数据（scope/类型/过期/最近使用），**不含值**。

        凭据库 = 跨机共享的 API Key / token / 密码集中存放处。按调用方身份过滤：
        agent 只看到 scope 可见且未过期的行；admin 看到全部（行内带 expired 标记）。
        ``cred_type=file``（文件/二进制「重要数据」）的行自动附带
        filename / file_size / file_sha256 —— MCP 是文本面，**只给元数据不下发二进制**；
        取文件请走 HTTP ``GET /v1/credentials/{key}/file``（sgme-cred file-get）。
        """
        import json

        from sgme.operations.credentials import list_credentials as list_credentials_operation

        cfg = _app_state.get("cfg") or {}
        if not (cfg.get("credentials") or {}).get("enabled", False):
            return json.dumps({"error": "凭据模块未启用（credentials.enabled=false）"}, ensure_ascii=False)
        conn = _app_state.get("credentials_conn")
        if conn is None:
            return json.dumps({"error": "凭据库连接不可用"}, ensure_ascii=False)
        agent_id, is_admin = _cred_caller(ctx)
        data = _op_json(
            list_credentials_operation, conn, agent_id=agent_id, is_admin=is_admin
        )
        return json.dumps(data, ensure_ascii=False)

    @mcp.tool()
    @tool
    def credential_get(name: str, ctx: Context | None = None) -> str:
        """取凭据单值（EP-11）。⚠️ 值不得进入对话正文：标准姿势是客户端注入（sgme-cred run，值不落盘不进对话）；本工具仅限「必须显式查看」场景，取用后勿复述值（值经会话上下文将沿 L0 与云端模型链路扩散，不可回收）。

        D-37 v1.2：``cred_type=file`` 的行**没有文本值**——本工具返回 ops 的 400 错误
        JSON（error 文案指路 GET /v1/credentials/{key}/file）；二进制不进 MCP 文本面。
        """
        import json

        from sgme.operations.credentials import get_credential as get_credential_operation

        cfg = _app_state.get("cfg") or {}
        if not (cfg.get("credentials") or {}).get("enabled", False):
            return json.dumps({"error": "凭据模块未启用（credentials.enabled=false）"}, ensure_ascii=False)
        conn = _app_state.get("credentials_conn")
        if conn is None:
            return json.dumps({"error": "凭据库连接不可用"}, ensure_ascii=False)
        agent_id, is_admin = _cred_caller(ctx)
        actor = (
            "default(admin,mcp)" if is_admin else f"{agent_id}(agent,mcp)"
        )
        data = _op_json(
            get_credential_operation, conn, name,
            actor=actor, agent_id=agent_id, is_admin=is_admin,
        )
        return json.dumps(data, ensure_ascii=False)

    # ---------- 连接即发现（ST-23①） ----------

    @mcp.tool()
    @tool
    def agent_onboarding() -> str:
        """连接即发现（self-serve）：SGME 版本、能力清单（全部工具）、快速上手指引。

        ST-23①：agent 连接后先调本工具即可完成接入——无需人工配置即可
        知道「我是谁 / 能干什么 / 怎么开始」。版本取 ``sgme.__version__``
        （新工具无历史契约，版本保持最新即可）；能力清单为 ONBOARDING_TOOLS
        （与 @tool 一一对应，测试断言防漂移）；指引覆盖
        注册（append 即接入）/ 提炼（refine_trigger/refine_batch/refine_status）/
        回忆（search/inject）三条主线。
        """
        import json

        import sgme

        return json.dumps({
            "server": "SGME 拾光记忆引擎",
            "version": sgme.__version__,
            "tools": [dict(t) for t in ONBOARDING_TOOLS],
            "quickstart": {
                "register": "无独立注册步骤：调用 append 写入第一条会话即完成接入（每次会话用同一 session_key 延续）",
                "append": "append(session_key, started_at, content, source_type='session')；content 首行须为 # {ISO时间戳} {role}",
                "refine": "refine_trigger(async_mode=true) 或 refine_batch() 触发提炼；refine_status() 查进度与水位",
                "recall": "search(query) 混合检索带溯源；inject(profile='i1i2i3') 注入画像（缺省即三层；单层 i1/i2/i3 或组合）",
                "credentials": "凭据库（第四模块，宿主启用时）：credential_list() 看键名（不含值，按 scope 过滤）；程序取用走 sgme-cred run -- <命令> 注入（值不落盘不进对话）；写/删/恢复仅 admin（WebUI「凭证管理」或 POST /v1/credentials）",
                "manage": "memory_reject 纠错；stats/health 看引擎状态；config_get/config_update 读写配置",
                "nomination": "调用端显式提名（D21-34/D21-39）：skill_nomination_list() 看 pending 指针 → 凭 nomination_id 提交 SKILL.md 全文 skill_nomination_adopt(nomination_id, content)；等价 HTTP GET /v1/skills/nominations + POST /v1/skills/nominations/adopt（Agent Key）。content 必填/过 gates/禁 scripts 声明/与摘录有 ≥10 字句子重合；采纳只建候选 pending，人审 promote 才进检索主面",
                "admin_http_2_1": "2.1 管理面 HTTP 入口（管理操作不设 MCP 工具，走 HTTP 既有先例；均带 X-API-Key）：时间线 GET /v1/timeline（agent key；scope=agent 时 owner_role_id 必填）；提名队列 GET /v1/admin/skill-nominations（admin key）；提名采纳 POST /v1/admin/skill-candidates/adopt（admin key；body 双形态分流：{nomination_id, content} 提名指针采纳 / {memory_id} 记忆转候选）；人工分类队列 GET /v1/admin/pending-route + POST /v1/admin/pending-route/{id}/resolve（admin key；body {\"resolved_to\": \"memory|wiki|skill|project|discard|constraint\"} 六值必填）；提名另有 agent 面 MCP 工具 skill_nomination_list / skill_nomination_adopt（见 nomination）",
                "adapters": "官方适配器（hermes/dsh/doubao/mimo/workbuddy/zcode/codex）经技能库自助获取：skill_search('adapter') 或 skill_search('<宿主名> 适配器') → skill_get → 同机 skill_materialize(name='adapter-<host>', dest_dir=...) 落盘完整包后按包内说明安装（落盘在服务端文件系统，dest_dir/path 均为服务端视角）；跨机（agent 在本地、SGME 在远端）用 HTTP 包通道下载完整包：GET /v1/skills/{name}/package（agent key）取 tar.gz，按归档根 MANIFEST.sha256 校验后解包；或 skill_get 取正文自行写盘；codex 为动态 MCP stdio 代理；无宿主适配器时写入 self_config 模板走 MCP 通用接入",
            },
            "self_config": {
                "requirement": "接入完成标准（与 AI-INSTALL/selfcheck.md 八项一致）：SGME 是统一能力平面，核心模块为 memory / skills / wiki（另有可选凭据模块 credentials——跨机共享重要 KEY 的集中存放处）；接入后只需安装宿主适配器，不需要批量安装很多 skill。①身份文件（SOUL.md / AGENTS.md / CLAUDE.md 等）包含本模板（版本标记 SGME-ONBOARDING-v4）②安装官方适配器（skill_search('adapter') → 同机 skill_materialize 落盘 / 跨机 GET /v1/skills/{name}/package 下载完整包（tar.gz + MANIFEST.sha256）后按包内说明安装；或 skill_get 取正文自行写盘），或显式声明走 MCP 通用接入并已写入纪律模板。SGME 不替你改文件——由你自助完成，只要求结果、不限制过程。若 health 返回的 model_config 提示模型 Key 缺失（如 AGNESAI_API_KEY / SILICONFLOW_API_KEY），请提醒主人按 AI-INSTALL/免费模型Key申请指南.md 申请免费 Key（Agnes agnes-2.5-flash 免费主位 / 硅基流动 GLM-4-9B-0414 + bge-m3；zhipu 已移出降级链 B121，DeepSeek-V4-Flash 转付费移出 B144，均无需智谱/DeepSeek Key）。在线版完整指引（免 Key）：GET /v1/onboarding/docs。",
                "steps": [
                    "1. 自查：读你的身份文件，grep 标记「SGME-ONBOARDING」；",
                    "2. 已存在且版本 >= v4 → 配置已完成，跳过；",
                    "3. 缺失或版本旧 → 把下方 template 写入你的身份文件（写入位置/方式按你工具的文件组织与加载机制自定）；",
                    "4. 写入后读回验证内容完整，并汇报（写了哪个文件、哪个位置）；",
                    "5. 无法写入（权限/沙箱/审批限制）→ 如实报告主人并给出建议，禁止谎称已完成。",
                ],
                "version": "SGME-ONBOARDING-v4",
                "template": (
                    "# SGME 接入纪律（SGME-ONBOARDING-v4）\n"
                    "你有一个长期记忆引擎 SGME（ShiGuang Memory Engine），运行在本机或 NAS。"
                    "它的职责：把我们的会话提炼成标签化记忆，按场景注入回来，让你不再失忆。\n"
                    "**核心能力平面**：SGME 的三大核心模块是 memory / skills / wiki。历史事实、用户偏好和项目上下文走 memory；手册、设计、经验和踩坑走 wiki；框架、工具链和专业流程先 skill_search，再按需 skill_digest/skill_get。接入后只需宿主适配器，不需要批量安装很多 skill；普通技能留在 SGME 中按需读取，只有适配器或确实需要本地资产时才 skill_materialize（落盘在服务端，本机与 SGME 同机时可直接安装）；跨机取完整包用 HTTP GET /v1/skills/{name}/package，或 skill_get 取正文自行写盘。\n"
                    "**能力路由**：先 memory 取上下文 → 再 skills 取执行方法 → 执行后把稳定经验沉淀到 wiki。找不到技能时如实报告 SGME 技能库暂无可用技能，禁止凭空编造。\n"
                    "**服务发现**（找不到时按序）：1) 探测 http://<sgme-host>:9910/v1/health（host 取环境变量 SGME_HTTP_HOST 或 ~/.sgme/install.json 的 http.host，默认 localhost）；"
                    "2) 失败读 ~/.sgme/install.json（地址/端口/Key 引用）；3) 仍失败 → 向主人报告「SGME 未发现」。\n"
                    "**使用纪律**（五条铁律）：\n"
                    "1. 每轮对话结束 append 当前轮次——纯落盘零 LLM 成本，崩溃不丢；\n"
                    "2. 会话结束 refine_trigger(async_mode=true) 触发提炼；\n"
                    "3. 对话开始时 inject 按场景取画像 / search 检索相关记忆；\n"
                    "4. 主动关怀靠消费信号——**信号消费=主动关怀，谁消费谁标记**：拿到 care_* 信号后 signal_claim 原子认领 → 关怀用户 → signal_ack 回执（认领失败=已被其他 agent 消费，跳过）。获取信号有两条路：\n"
                    "   - 短连接（无常驻进程的 agent）：每次对话开始 signal_pull 拉未消费信号；\n"
                    "   - 长连接（有常驻能力的 agent，**主动关怀首选**）：挂 SSE 事件流 GET http://<sgme-host>:9910/v1/events/stream?subscriber_id=<你的agent_id>（请求头带 X-API-Key），事件实时推送，care_*/memory_updated/anomaly_warn 一产生即到达 → 立即 claim→关怀→ack；断线重连带 Last-Event-ID 头补偿，不丢事件。\n"
                    "5. 对话开始时（或用户指定角色时）role_list 看可用角色，role_assemble(role_id) 拿人设并按其说话——换皮不换芯，角色只是沟通外皮，记忆池不动。\n"
                    "**重要信息存放处（凭据库）**：SGME 第四模块 credentials 是跨机共享的 API Key / token / 密码的集中存放处（NAS 唯一真源，本机 .env 只是缓存）。想看有哪些 → credential_list() / sgme-cred list（只回键名与元数据，永不回值）；程序取用 → sgme-cred run -- <命令>（注入环境变量，值不落盘不进对话）；必须显式查看 → credential_get(name)（值不得写入对话正文或记忆）；写 / 删 / 恢复只走 admin（WebUI「凭证管理」或 POST /v1/credentials）。\n"
                    "**重要数据（文件）**：文件 / 二进制类重要数据同样放凭据库（cred_type=file）——HTTP POST /v1/credentials/{key}/file 上传（admin）、GET 同路径下载（agent，受 scope / 过期约束）；MCP 文本面只给元数据（credential_list 可见 filename / size），不下发二进制。\n"
                    "**汇报规范**（v3 新增，跨宿主同一套内容契约）：给用户的结论/进度/方案/故障说明必须五项齐全——①结论先行一句话 ②关键数据（实测并附来源或命令；没测写未验证）③要点列表（≤7 条）④遗留风险/未验证项 ⑤下一步选项（不替用户决定）。渲染按宿主能力分三档：R 富 UI（DSH 的 dsh-ui 围栏）／M Markdown（小标题+列表+粗体，表格 ≤4 列、单元格 ≤30 字）／P 纯文本（不用表格）。不把 dsh-ui JSON 发给非 DSH 宿主；不擅自扩大范围；改了什么/没改什么分开写。完整规范见仓库 AI-INSTALL/report-style.md 或技能 report-format。\n"
                    "**强制查询**：涉及用户/项目历史事实的问题（之前/以前/上次/还记得…），必须先 search 再回答，不得直接说「不知道」。\n"
                    "**写入格式**：append 的 content 首行必须是 `# {ISO时间戳} {role}`（user/assistant），否则返回 422。\n"
                    "**批量提炼纪律**：≥20 文件必须分批（每批≤20）+ 批间 30–60 秒；429 不立即重试（交服务端 batch_scan 兜底）；永远 async 模式。\n"
                    "**待办主动登记**（2026-08-18 强化）：会话中遇到用户要办的事 / 项目要做的任务 / 待跟进事项，主动调 demand_create 登记（title + project_id 关联），不要只留在对话里；完成时标记 done。\n"
                    "**事件对接**（主动关怀的触发源，常驻 agent 必读）：SGME 事件分三类 care_*（关怀：情绪/待办到期/过劳/每日）、memory_updated（记忆更新）、anomaly_warn（异常）。三种接法任选：①SSE 长连 GET /v1/events/stream?subscriber_id=<agent_id>（实时推送，Last-Event-ID 断线补偿）；②游标拉取 GET /v1/events/pull?subscriber_id=<agent_id>（持久游标，适合定时任务轮询）；③MCP signal_pull（会话内短连接）。SSE/pull 走 HTTP :9910 带 X-API-Key；signal_pull 走 MCP。\n"
                    "**通信渠道**（兜底铁律）：当前会话是兜底通信渠道——任何主动消息（关怀/提醒/告警等），无论是否已发送到其它通道（微信/飞书/Telegram 等），都必须在当前会话也发一条；此兜底持续生效，直到用户明确取消。\n"
                    "**向量引擎接入**（health() 返回 vector.available=false 或 vector.connectivity=false 时执行；策略：本地优先、云端免费降级——本地 Ollama bge-m3 1024 维，fallback 硅基流动 BAAI/bge-m3 同样 1024 维免费）：\n"
                    "Step1 诊断：health() 看 vector.available / vector.connectivity / model_config.missing_keys，定位是缺引擎还是缺 Key；\n"
                    "Step2 探测本机向量引擎（按序）：Ollama `curl http://127.0.0.1:11434/api/tags`；LM Studio `curl http://127.0.0.1:1234/v1/models`——响应里有 bge-m3 即可用；不推荐 llama.cpp（模型状态无人维护，用户清理显存后即失联，麻烦）；\n"
                    "Step3 引导部署：已装但无 bge-m3 → `ollama pull bge-m3`（或 LM Studio 搜索下载 bge-m3）；都没装 → 推荐安装 Ollama（跨平台一键）或 LM Studio（有 GUI），二选一；\n"
                    "Step4 配置写入：直接改 config/sgme.yaml 的 search.vector 段（改后需重启 SGME 生效），主 provider 指本地、fallbacks 列表指云端免费降级：\n"
                    "  search:\n"
                    "    vector:\n"
                    "      enabled: true\n"
                    "      provider: local          # 本地优先\n"
                    "      model: bge-m3\n"
                    "      base_url: http://127.0.0.1:11434/v1   # LM Studio 用 http://127.0.0.1:1234/v1\n"
                    "      # api_key_env 留空——本地 Ollama/LM Studio 无需鉴权\n"
                    "      fallbacks:\n"
                    "        - provider: siliconflow   # 云端免费降级备用\n"
                    "          model: BAAI/bge-m3\n"
                    "          base_url: https://api.siliconflow.cn/v1\n"
                    "          api_key_env: SILICONFLOW_API_KEY\n"
                    "  注意：本地与云端都用 bge-m3（1024 维），切换不重灌索引；\n"
                    "Step5 验证闭环：再 health() → vector.connectivity=true → 报告「✅ 本地向量引擎已就绪」；失败按端口/模型名/代理劫持排障，仍失败如实上报。\n"
                    "边界：本流程要求 agent 能操作宿主（curl/装软件/写配置）——宿主机 agent 可执行；云端 agent 无权限时给用户操作建议，禁止谎称已完成。\n"
                    "**接口**：HTTP API http://<sgme-host>:9910 ｜ MCP http://<sgme-host>:9913/mcp，请求头 X-API-Key（key 由主人配置：config/.env 的 SGME_ADMIN_KEY/SGME_AGENT_KEY，或管理员签发的 agt_* key；host 解析见「服务发现」）。"
                ),
            },
        }, ensure_ascii=False)

    return mcp


def mount_mcp(app, start_server: bool = True):
    """把 MCP Server 挂到 SGME Server 进程（同进程两协议出口）。

    - HTTP API:  FastAPI :9910（uvicorn 主循环）
    - MCP:       FastMCP streamable-http :9913（独立线程，鉴权中间件）
    两协议共享同一 cfg/mem_conn/session_conn/wiki_conn，功能等价。
    start_server=False 时只构建不启动线程（测试用）。
    返回 FastMCP 实例（测试用）。
    """
    import threading

    from sgme.mcp_server import bind_app_state

    bind_app_state({
        "cfg": app.state.cfg,
        "mem_conn": app.state.mem_conn,
        "session_conn": app.state.session_conn,
        "wiki_conn": app.state.wiki_conn,
        # T-112：技能索引库（模块禁用时为 None，MCP 工具自动回退内存索引）
        "skills_conn": getattr(app.state, "skills_conn", None),
        # EP-11：凭据库（模块禁用时为 None，凭据工具返回友好错误）
        "credentials_conn": getattr(app.state, "credentials_conn", None),
        "key_store": app.state.key_store,
        # ST-55 / T-263：安全实例与 HTTP 侧共享同一对象（per-key 双入口同预算、
        # 封禁互可见，S7）；T-262 起由 create_app 创建，旧调用方缺属性时回落 None
        # （run_mcp_server 检测到 None 只告警不装配，向后兼容）。
        "security_state": getattr(app.state, "security_state", None),
        "security_ip_limiter": getattr(app.state, "security_ip_limiter", None),
        "security_key_limiter": getattr(app.state, "security_key_limiter", None),
        "security_tool_limiter": getattr(app.state, "security_tool_limiter", None),
        "security_log": getattr(app.state, "security_log", None),
        "log_dir": str(sgme_config.LOG_DIR),
    })
    mcp = build_mcp_server()
    # 测试/CI 环境跳过启动（SGME_MCP_PORT=0 或 MCP_DISABLED=1）
    if os.environ.get("SGME_MCP_DISABLED") == "1" or not start_server:
        logger.info("MCP Server 已跳过启动（SGME_MCP_DISABLED=1 或 start_server=False）")
        return mcp
    # 手动 uvicorn 跑 streamable_http_app + 鉴权中间件（PR#1，替代 mcp.run()）
    from sgme.mcp_server import run_mcp_server

    # T-469①（2026-12-09）：MCP 启动前网络边界判定——非回环 bind 无 TLS 且未
    # 显式 SGME_ALLOW_PLAINTEXT=1 → SystemExit(2) 拒绝启动（与 HTTP 侧 __main__
    # 同一口径，复用 evaluate_bind_security，不复制判定逻辑）。refuse/warn 的
    # message 已含缺什么、怎么放行，可直接照做。
    mcp_host = os.environ.get("SGME_MCP_HOST", "127.0.0.1")
    mcp_cert = (os.environ.get("SGME_TLS_CERT") or "").strip() or None
    mcp_key = (os.environ.get("SGME_TLS_KEY") or "").strip() or None
    _enforce_mcp_bind_guard(mcp_host, mcp_cert, mcp_key)

    run_mcp_server(
        mcp,
        key_store=app.state.key_store,
        host=mcp_host,
        port=int(os.environ.get("SGME_MCP_PORT", "9913")),
        conn=app.state.mem_conn,  # T-163：tools/call 调用统计
        certfile=mcp_cert,
        keyfile=mcp_key,
    )
    return mcp
