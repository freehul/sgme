# -*- coding: utf-8 -*-
"""sgme/wiki/routes.py：wiki 知识库 HTTP 端点（v0.7 §10.2）。

扩展模块路由：wiki.enabled=true 时由 server/app.py 挂载。
鉴权：读/写均 require_agent_key（知识库是 Agent 可写资产，与记忆同权限级）。

端点：
- GET  /v1/wiki/pages                列表（category 过滤 + 分页）
- GET  /v1/wiki/pages/{page_id}      详情 JSON（?view=html → 渲染 HTML）
- GET  /v1/wiki/pages/{page_id}/export  自包含 HTML 导出
- GET  /v1/wiki/search               搜索（wiki_fts BM25 + LIKE 兜底）
- POST /v1/wiki/ingest               提交提炼任务（对接 refinery，PR-11 后启用）
- GET  /v1/wiki/ingest/{task_id}     任务进度（PR-11 后启用）
"""
from __future__ import annotations

import hashlib
import html
import logging
import threading
import uuid
import sqlite3
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from sgme.server.app import api_error, require_agent_key
from sgme.operations.errors import InvalidArgs
from sgme.sanitize import (
    sanitize_source_path,
    sanitize_source_ref,
    sanitize_source_url,
)
from sgme.wiki import fts as wiki_fts_mod
from sgme.data import db as db_mod
from sgme.data import ingest_dao
from sgme.data import wiki_dao

router = APIRouter()

logger = logging.getLogger("sgme.wiki.routes")

# T-13：ingest 任务持久化——原 `_TASKS` 内存字典 → SQLite ingest_tasks 表（wiki.db）。
# 任务创建/状态流转/查询全走 ingest_dao，进程重启后 queued/running 任务可恢复。
# `_RECOVERED` 为进程内「启动恢复」惰性开关：服务重启后首次触碰 ingest API 时
# 执行一次恢复（数据模型语义：running → error 标记中断 / queued 保留可重跑）。
_RECOVERED = False
_RECOVER_LOCK = threading.Lock()

# ---------- T-463①：ingest 写入并发上限 ----------
# 原实现每个 ingest 请求新建 daemon 线程，LLM 提炼耗时数十秒，突发请求可无界
# 创建线程/堆积任务。现在：进程级有界线程池（真正执行并发）+ in-flight 计数门
# （限制排队+执行总量与单调用方在飞数）。额度满时入口直接 429，不创建任务行，
# 不做阻塞等待（避免 HTTP 连接被排队拖死）。
_INGEST_MAX_WORKERS = 2
_INGEST_MAX_INFLIGHT = 8
_INGEST_MAX_INFLIGHT_PER_CALLER = 2


class _IngestGate:
    """ingest in-flight 计数门（线程安全）：全局总量 + 每调用方上限。

    ``try_acquire`` 不阻塞——满额即返回 False，由入口转 429。
    """

    def __init__(self, max_inflight: int, max_per_caller: int):
        self._max_inflight = max(1, int(max_inflight))
        self._max_per_caller = max(1, int(max_per_caller))
        self._lock = threading.Lock()
        self._total = 0
        self._by_caller: dict[str, int] = {}

    def try_acquire(self, caller: str) -> bool:
        caller = caller or "unknown"
        with self._lock:
            if self._total >= self._max_inflight:
                return False
            if self._by_caller.get(caller, 0) >= self._max_per_caller:
                return False
            self._total += 1
            self._by_caller[caller] = self._by_caller.get(caller, 0) + 1
            return True

    def release(self, caller: str) -> None:
        caller = caller or "unknown"
        with self._lock:
            n = self._by_caller.get(caller, 0)
            if n <= 1:
                self._by_caller.pop(caller, None)
            else:
                self._by_caller[caller] = n - 1
            if self._total > 0:
                self._total -= 1

    def snapshot(self) -> dict:
        with self._lock:
            return {"total": self._total, "by_caller": dict(self._by_caller)}


_INGEST_GATE = _IngestGate(_INGEST_MAX_INFLIGHT, _INGEST_MAX_INFLIGHT_PER_CALLER)
_INGEST_POOL = ThreadPoolExecutor(
    max_workers=_INGEST_MAX_WORKERS, thread_name_prefix="wiki-ingest"
)


def _caller_tag(api_key: str) -> str:
    """调用方标识：哈希后入计数表，不在进程内结构保留明文 API Key。"""
    return hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]


def _recover_tasks_if_needed(conn: sqlite3.Connection) -> None:
    """进程内启动恢复（惰性触发，幂等）：首次调用 ingest API 时执行一次。

    T-13 语义（数据模型 §二 ingest_tasks「启动时恢复」）：status IN (queued, running)
    的任务置回 queued（可重跑）或 error（标记中断），由守护重试策略决定。
    恢复动作本身幂等，重复执行无副作用。
    """
    global _RECOVERED
    if _RECOVERED:
        return
    with _RECOVER_LOCK:
        if _RECOVERED:
            return
        ingest_dao.recover_interrupted_tasks(conn)
        _RECOVERED = True


class WikiIngestRequest(BaseModel):
    """ingest 请求：source_type + 三选一来源 + 可选元数据。"""

    source_type: str = "text"  # text / file / url
    content: str | None = None
    path: str | None = None
    url: str | None = None
    title: str | None = None
    category: str | None = None


class WikiPageUpdateRequest(BaseModel):
    """PATCH 请求（W3）：按 id 精确更新/追加，append 默认追加（ADD-only + hash 去重）。

    2.1 出处追加（§4.3 / §5.3.1）：origin（含 session_ids）或 references 传入时
    走出处追加（references 去重合并 + page_version+1，正文结论不动）；
    occurred_at / time_kind 显式传入时落时间轴列（G-P1 口径②）。
    """

    content: str
    append: bool = True
    title: str | None = None
    category: str | None = None
    tags: list[str] | None = None
    description: str | None = None
    author: str | None = None
    status: str | None = None  # PR-7：显式置 superseded（M4a 迁移原页归档；仅 active/superseded 两值）
    # T-393E（2026-11-16）：自指改指后继。不给则保持旧行为（supersedes_by=page_id 自指），
    # 给了就指向该页——修「同题组存在 active 后继但旧页自指」的链断裂。
    supersedes: str | None = None
    # SGME 2.1 出处透传（§5.3.1）：origin {session_ids, source_ref?}；references
    # 追加数组；occurred_at / time_kind ∈ {stated, ingested}
    origin: dict | None = None
    references: list[dict] | None = None
    occurred_at: str | None = None
    time_kind: str | None = None


class WikiEvolveRequest(BaseModel):
    """自进化触发请求（W4 方案 v0.3 §5.4）。"""

    session_key: str | None = None   # 指定会话；缺省扫未处理会话
    limit: int = 5                   # 缺省模式最大处理会话数
    min_rounds: int = 5              # 费用门禁：会话消息块下限


class WikiPageCreateRequest(BaseModel):
    """直接写入请求（T-55，不走提炼通道）：原样入库。

    2.1 出处铁律（§5.3.1）：没有出处不许建页——origin.session_ids ≥1 或
    source_url / source_file 三者至少其一，否则 422 ERR_WIKI_ORIGIN_REQUIRED。
    """

    title: str
    content: str
    category: str | None = None
    tags: list[str] | None = None
    source_type: str = "text"  # text / file / url
    source_url: str | None = None
    source_file: str | None = None
    description: str | None = None  # L1 摘要（描述即索引，W3 打通 create 链路）
    author: str | None = None
    status: str | None = None
    supersedes: str | None = None
    # SGME 2.1 出处透传（§5.3.1 / §4.3 / G-P1）
    origin: dict | None = None              # {session_ids: [...], source_ref?: ...}
    references: list[dict] | None = None    # 追加数组 [{"type","value","ts"?}]
    derived_from: list[str] | None = None   # W4：由哪些 page_id 归纳而来
    conflict: dict | None = None            # {a, b, reason}（结论冲突并存，不阻塞）
    occurred_at: str | None = None          # 页面事件时间（stated=会话时间 / ingested=入库）
    time_kind: str | None = None            # stated / ingested


# 2.1 wiki 本地错误码 → HTTP 状态映射（server/app.py::ERROR_CODES 不归 wiki 包改，
# 未知码会回落 500，故在 wiki 路由层自带映射；其余码仍走 api_error 既有表）。
_WIKI_ERROR_STATUS = {
    "ERR_WIKI_ORIGIN_REQUIRED": 422,  # §5.3.1 铁律：没有出处不许建页
}


def _raise_wiki_error(error_code: str, message: str, details: dict | None = None) -> None:
    """wiki 本地错误码 → HTTPException（本地映射优先，未登记码回落 api_error）。"""
    if error_code in _WIKI_ERROR_STATUS:
        raise HTTPException(
            status_code=_WIKI_ERROR_STATUS[error_code],
            detail={"error": {"code": error_code, "message": message,
                              **(details and {"details": details} or {})}},
        )
    raise api_error(error_code, message, details)


def _record_wiki_audit(
    request: Request,
    page_id: str | None,
    action: str,
    before: dict | None,
    after: dict | None,
) -> None:
    """T-476：wiki 写路径统一审计（before/after 快照）。失败不阻塞主写。"""
    if not page_id:
        return
    try:
        from sgme.data import governance_dao

        governance_dao.record_audit(
            getattr(request.app.state, "mem_conn", None),
            asset_type="wiki", asset_id=str(page_id), action=action,
            actor="admin", before=before, after=after,
        )
    except Exception:  # noqa: BLE001——审计面不阻塞 wiki 写入
        logger.warning("wiki 审计写入失败（忽略）: %s", page_id, exc_info=True)


def _record_wiki_sediment(
    request: Request,
    page_id: str | None,
    origin: dict | None,
) -> None:
    """T-473：调用端提交 wiki 带 ``origin.source_ref`` 时顺手记沉淀指针。

    被动记录、非门禁；source_ref 在 raw 中查不到 → orphan=1 进体检队列。
    """
    source_ref = str((origin or {}).get("source_ref") or "").strip()
    if not source_ref or not page_id:
        return
    try:
        from sgme.data import l1_sediment_dao

        mem_conn = getattr(request.app.state, "mem_conn", None)
        if mem_conn is None:
            return
        orphan = not l1_sediment_dao.source_ref_exists(
            getattr(request.app.state, "session_conn", None), source_ref
        )
        l1_sediment_dao.record(
            mem_conn,
            source_ref=source_ref, asset_type="wiki", asset_id=str(page_id),
            orphan=orphan,
        )
    except Exception:  # noqa: BLE001——指针是审计面，不阻塞 wiki 写入
        logger.warning("wiki 沉淀指针写入失败（忽略）: %s", page_id, exc_info=True)

# ---------- 渲染（最小安全实现，不引第三方） ----------


def render_markdown_simple(text: str) -> str:
    """极简 markdown → HTML：转义 + 代码块 + 标题 + 段落。

    定位：浏览/导出的可读性兜底，不追求完整 markdown 规范（v0.7 §10.1
    「浏览时实时渲染」的最小实现；复杂渲染归前端 WebUI）。
    行扫描状态机：``` 围栏间内容整体进 <pre>，不被段落拆分。
    """
    if not text:
        return ""
    out: list[str] = []
    in_code = False
    code_lang = ""
    code_buf: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            if not in_code:
                in_code = True
                code_lang = stripped[3:].strip()
            else:
                in_code = False
                code = html.escape("\n".join(code_buf))
                out.append(
                    f'<pre><code class="language-{html.escape(code_lang)}">{code}</code></pre>'
                )
                code_buf = []
            continue
        if in_code:
            code_buf.append(raw_line)
            continue
        line = html.escape(raw_line)
        if line.startswith("### "):
            out.append(f"<h3>{line[4:]}</h3>")
        elif line.startswith("## "):
            out.append(f"<h2>{line[3:]}</h2>")
        elif line.startswith("# "):
            out.append(f"<h1>{line[2:]}</h1>")
        elif line.strip() == "":
            out.append("<p></p>")
        else:
            out.append(f"<p>{line}</p>")
    if in_code:  # 未闭合围栏：兜底输出
        code = html.escape("\n".join(code_buf))
        out.append(f'<pre><code class="language-{html.escape(code_lang)}">{code}</code></pre>')
    return "".join(out)


def build_page_html(page: dict) -> str:
    """完整自包含 HTML 文档（导出/渲染共用）。"""
    title = html.escape(page.get("title") or page.get("page_id") or "wiki")
    body = render_markdown_simple(page.get("content") or "")
    tags = page.get("tags") or []
    tag_html = "".join(f'<span class="tag">{html.escape(str(t))}</span>' for t in tags)
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>{title}</title>
<style>
 body {{ font-family: system-ui, sans-serif; max-width: 860px; margin: 2rem auto; padding: 0 1rem; line-height: 1.7; }}
 h1,h2,h3 {{ margin-top: 1.6em; }}
 pre {{ background: #f6f8fa; padding: 1em; border-radius: 6px; overflow-x: auto; }}
 .meta {{ color: #666; font-size: .9em; margin-bottom: 1.5em; }}
 .tag {{ display: inline-block; background: #eef; padding: 2px 8px; border-radius: 10px; margin-right: 6px; font-size: .85em; }}
</style></head><body>
<h1>{title}</h1>
<div class="meta">category: {html.escape(str(page.get('category') or ''))} | updated: {html.escape(str(page.get('updated_at') or ''))}</div>
<div class="tags">{tag_html}</div>
{body}
</body></html>"""


# ---------- 端点 ----------

@router.get("/v1/wiki/pages")
def list_wiki_pages(
    request: Request,
    category: str | None = Query(default=None),
    status: str = Query(default="active", pattern="^(active|all|superseded|draft)$"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _: str = Depends(require_agent_key),
):
    """wiki 页面列表（updated_at 降序；category/status 可选过滤）。

    status: active（默认，只返 active）/ all（含 superseded 历史）/ superseded /
    draft（W4 待审队列：D21-23 起 W4 综合结论先落 draft，人审 promote 才 compiled）。
    total 跟随 status 过滤，与返回集一致——修复此前 total 报全表 579、
    而 active 仅 160 导致「翻不到尾页」的误导（B113）。
    """
    conn: sqlite3.Connection = request.app.state.wiki_conn
    pages = wiki_dao.list_pages(conn, category=category, status=status, limit=limit, offset=offset)
    return {
        "pages": pages,
        "total": wiki_dao.count_pages(conn, status=status),
        "limit": limit,
        "offset": offset,
        "status": status,
    }


@router.get("/v1/wiki/pages/{page_id}")
def get_wiki_page(
    page_id: str,
    request: Request,
    view: str | None = Query(default=None),
    _: str = Depends(require_agent_key),
):
    """详情：默认 JSON；?view=html → 渲染 HTML。"""
    conn: sqlite3.Connection = request.app.state.wiki_conn
    page = wiki_dao.get_page(conn, page_id)
    if page is None:
        raise HTTPException(status_code=404, detail={"error": {"code": "ERR_NOT_FOUND", "message": f"页面不存在: {page_id}"}})
    if view == "html":
        return HTMLResponse(build_page_html(page))
    # 关联页面（2026-08-18 自动关联：wiki_auto_link 建链 + 本端点展示）
    links = wiki_dao.list_links(conn, page_id)
    related = []
    for lk in links:
        other_id = lk["target_id"] if lk["source_id"] == page_id else lk["source_id"]
        other = wiki_dao.get_page(conn, other_id)
        if other:
            related.append({
                "page_id": other["page_id"],
                "title": other.get("title") or other["page_id"],
                "rel_type": lk["rel_type"],
            })
    page["links"] = related
    return page


@router.get("/v1/wiki/pages/{page_id}/export")
def export_wiki_page(
    page_id: str,
    request: Request,
    _: str = Depends(require_agent_key),
):
    """导出自包含 HTML（下载附件）。"""
    conn: sqlite3.Connection = request.app.state.wiki_conn
    page = wiki_dao.get_page(conn, page_id)
    if page is None:
        raise HTTPException(status_code=404, detail={"error": {"code": "ERR_NOT_FOUND", "message": f"页面不存在: {page_id}"}})
    doc = build_page_html(page)
    filename = f"wiki_{page_id}.html"
    return HTMLResponse(
        content=doc,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/v1/wiki/search")
def search_wiki(
    request: Request,
    q: str = Query(default="", min_length=0),
    limit: int = Query(default=10, ge=1, le=50),
    _: str = Depends(require_agent_key),
):
    """wiki 检索：wiki_fts BM25 + LIKE 兜底（空 query 返回空结果）。"""
    if not q.strip():
        return {"results": []}
    conn: sqlite3.Connection = request.app.state.wiki_conn
    results = wiki_fts_mod.search_wiki_fts(conn, q, limit=limit)
    return {"results": results}


@router.post("/v1/wiki/evolve/trigger")
def evolve_trigger_endpoint(
    payload: WikiEvolveRequest,
    request: Request,
    _: str = Depends(require_agent_key),
):
    """自进化触发（W4）：会话 → 经验 → 写回 wiki 手册。

    流程：费用门禁（消息块 ≥ min_rounds）→ LLM 提炼（结构化 JSON）
    → 规则闸门 → 写入（append 踩坑记录 / create 新手册页）→ 审计。
    """
    from sgme.operations.evolve import evolve_trigger as evolve_operation

    conn: sqlite3.Connection = request.app.state.wiki_conn
    session_conn: sqlite3.Connection = request.app.state.session_conn
    data_dir = request.app.state.cfg.get("paths", {}).get("data_dir")
    # 传 llm 段（含顶层 chains）：降级链 call_with_fallback 读 cfg["chains"]，完整 cfg 的 chains 在 cfg["llm"] 下
    result = evolve_operation(
        conn, session_conn, request.app.state.cfg["llm"],
        session_key=payload.session_key, limit=payload.limit,
        min_rounds=payload.min_rounds, data_dir=data_dir,
    )
    if not result.ok:
        raise api_error(result.error_code or "ERR_INTERNAL", result.message or "自进化失败")
    # T-476：自进化是批量写回动作（多页），按动作级留审计（页面级审计在写页端点）
    try:
        from sgme.data import governance_dao

        governance_dao.record_audit(
            getattr(request.app.state, "mem_conn", None),
            asset_type="wiki", asset_id="evolve", action="evolve_trigger",
            actor="admin", before=None, after=result.data,
        )
    except Exception:  # noqa: BLE001——审计面不阻塞自进化
        logger.warning("自进化审计写入失败（忽略）", exc_info=True)
    return result.data


@router.patch("/v1/wiki/pages/{page_id}")
def update_wiki_page(
    page_id: str,
    payload: WikiPageUpdateRequest,
    request: Request,
    _: str = Depends(require_agent_key),
):
    """按 page_id 精确更新/追加（自进化写回主通道，W3 方案 v0.3 §5.3）。

    append=true（默认）：content 追加到现有正文末尾，带「来源+hash」标记，
    entry hash 已存在则 noop（幂等）；description 默认不动。
    PR-7：status="superseded" 显式置原页归档（M4a 迁移收尾），优先于 content 更新执行。
    """
    from sgme.data import wiki_dao
    from sgme.operations.wiki import update_page as update_page_operation

    conn: sqlite3.Connection = request.app.state.wiki_conn
    before_page = wiki_dao.get_page(conn, page_id)
    # PR-7：显式 superseded 归档（M4a）——在内容更新前执行，独立生效
    if payload.status == "superseded":
        target = (payload.supersedes or "").strip() or page_id
        wiki_dao.mark_superseded(conn, page_id, supersedes_by=target)
        _record_wiki_audit(
            request, page_id, "supersede", before_page,
            wiki_dao.get_page(conn, page_id),
        )
        _record_wiki_sediment(request, page_id, payload.origin)
        return {"page_id": page_id, "status": "superseded", "supersedes": target}
    result = update_page_operation(
        conn, page_id,
        content=payload.content, append=payload.append,
        title=payload.title, category=payload.category, tags=payload.tags,
        description=payload.description, author=payload.author,
        # SGME 2.1 出处透传（§4.3）：origin/references → 出处追加；时间轴落列
        origin=payload.origin, references=payload.references,
        occurred_at=payload.occurred_at, time_kind=payload.time_kind,
    )
    if not result.ok:
        _raise_wiki_error(result.error_code or "ERR_INTERNAL", result.message or "更新失败")
    _record_wiki_audit(
        request, page_id, "update", before_page, wiki_dao.get_page(conn, page_id)
    )
    _record_wiki_sediment(request, page_id, payload.origin)
    return result.data


@router.post("/v1/wiki/pages")
def create_wiki_page(
    payload: WikiPageCreateRequest,
    request: Request,
    _: str = Depends(require_agent_key),
):
    """直接写入 wiki 页面（T-55：原样入库，不走 LLM 提炼；幂等 upsert）。

    与 POST /v1/wiki/ingest 并列——ingest 走 refinery 提炼改写，本端点原样写入。
    page_id 由「标题 slug + 内容哈希」自动生成；同 title+content 重复提交 →
    命中同一 page_id 更新（status=updated），不重复建页。
    写入后立即可被 /v1/wiki/search 检索（FTS 触发器 + 幂等 init 兜底）。

    W4 待审（D21-23，V2.2 §5.3.3）：``derived_from`` 非空 = W4 综合结论
    （agent 自己归纳的跨文档结论），**一律落 status='draft' 待审**，响应带
    ``pending_review=true`` / ``page_status='draft'``；待审队列 =
    ``GET /v1/wiki/pages?status=draft``，人审 ``POST .../promote`` 后才进主库检索。
    """
    from sgme.operations.wiki import create_page as create_page_operation

    conn: sqlite3.Connection = request.app.state.wiki_conn
    try:
        result = create_page_operation(
            conn,
            title=payload.title, content=payload.content,
            category=payload.category, tags=payload.tags,
            source_type=payload.source_type,
            source_url=payload.source_url, source_file=payload.source_file,
            description=payload.description, author=payload.author,
            status=payload.status, supersedes=payload.supersedes,
            # SGME 2.1 出处透传（§5.3.1）：铁律校验在 operations 层，
            # origin 缺失 → ERR_WIKI_ORIGIN_REQUIRED（下方映射 422）
            origin=payload.origin, references=payload.references,
            derived_from=payload.derived_from, conflict=payload.conflict,
            occurred_at=payload.occurred_at, time_kind=payload.time_kind,
        )
    except InvalidArgs as e:
        _raise_wiki_error("ERR_INVALID_ARGS", e.message, e.details)
    if not result.ok:
        _raise_wiki_error(result.error_code or "ERR_INTERNAL", result.message or "写入失败")
    page_id = (result.data or {}).get("page_id")
    _record_wiki_audit(
        request, page_id, "create", None,
        wiki_dao.get_page(conn, page_id) if page_id else None,
    )
    _record_wiki_sediment(request, page_id, payload.origin)
    return result.data


# ---------- 草稿态转正（v0.3 S4，2026-11-14） ----------
#
# 背景：D5 拍板「wiki/skills 自动写入先落草稿态」——引擎自动写知识库的误写会污染
# 检索，所以自动写入一律 status=draft，由评审转正。检索侧不用改：
# search_wiki_fts 的 FTS / LIKE 两条路都写死 status='active'，草稿天然不出现。


@router.post("/v1/wiki/pages/{page_id}/promote")
def promote_wiki_page(
    page_id: str,
    request: Request,
    payload: dict | None = None,
    _: str = Depends(require_agent_key),
):
    """草稿转正：draft → active（评审通过后调用）。

    只接受 draft → active；已 active 的重复调用返回 promoted=false（幂等）；
    superseded 历史页不许复活（会打乱取代链）→ 409。

    W4 待审（D21-23）：W4 综合结论在此 compiled——``reviewer`` 落
    ``updated_by`` 留审批人（时间走 updated_at），同 title+category 的其它
    active 旧页在过审这一刻才置 superseded（写入时待审页不碰主库）。
    """
    from sgme.data import wiki_dao

    conn: sqlite3.Connection = request.app.state.wiki_conn
    reviewer = str((payload or {}).get("reviewer") or "") or None
    page = wiki_dao.get_page(conn, page_id)
    if page is None:
        raise api_error("ERR_NOT_FOUND", f"页面不存在: {page_id}")
    current = str(page.get("status") or "")
    if current == "superseded":
        raise api_error("ERR_INVALID_ARGS", "已 superseded 的历史页不能转正（会打乱取代链）")
    promoted = wiki_dao.promote_page(conn, page_id, reviewer=reviewer)
    if promoted:
        _record_wiki_audit(
            request, page_id, "promote", page, wiki_dao.get_page(conn, page_id)
        )
    return {
        "page_id": page_id,
        "promoted": promoted,
        "status_before": current,
        "status": "active" if promoted else current,
        "reviewer": reviewer,
    }


# ---------- ingest（对接 refinery，v0.7 §9/§10.2；T-13 任务落库 ingest_tasks） ----------

@router.post("/v1/wiki/ingest")
def ingest_wiki_source(
    payload: WikiIngestRequest,
    request: Request,
    auth_key: str = Depends(require_agent_key),
):
    """提交知识提炼任务：text/file/url → refinery → wiki_pages。

    同步排队 + 后台执行（LLM 提取可能耗时数十秒，不阻塞 HTTP）。
    任务创建即落库 ingest_tasks（重启后状态可恢复）；进度查询 GET /v1/wiki/ingest/{task_id}。
    T-463①：后台执行改为进程级有界线程池（2 worker），并按调用方限制在飞任务数；
    额度满时返回 429 ERR_RATE_LIMITED，且不创建任务行。
    """
    if payload.source_type not in ("text", "file", "url"):
        raise api_error("ERR_INVALID_ARGS", f"source_type 必须是 text/file/url，收到: {payload.source_type}")
    source = payload.content or payload.path or payload.url
    if not source:
        raise api_error("ERR_INVALID_ARGS", "需提供 content/path/url 之一")

    # T-461：入口同步校验（失败不创建任务）——本地文件走 wiki.ingest_roots 白名单，
    # URL 走公网目标校验（私网/回环/link-local/云元数据拒绝）。后台线程内仍会再校验一次
    # （纵深防御：不信任入口校验结果）。
    from sgme.refinery.ingest import IngestError, validate_file_path, validate_url_target

    wiki_cfg = (request.app.state.cfg or {}).get("wiki") or {}
    ingest_roots = list(wiki_cfg.get("ingest_roots") or [])
    try:
        if payload.source_type == "file" and payload.path:
            validate_file_path(payload.path, ingest_roots)
        elif payload.source_type == "url" and payload.url:
            validate_url_target(payload.url)
    except IngestError as e:
        raise api_error("ERR_INVALID_ARGS", str(e))

    conn = request.app.state.wiki_conn
    _recover_tasks_if_needed(conn)

    # T-463①：先占 in-flight 额度再建任务——被拒请求不落 ingest_tasks 行。
    caller = _caller_tag(auth_key)
    if not _INGEST_GATE.try_acquire(caller):
        raise api_error(
            "ERR_RATE_LIMITED",
            f"ingest 并发已达上限（单调用方 {_INGEST_MAX_INFLIGHT_PER_CALLER} 个 / "
            f"全局 {_INGEST_MAX_INFLIGHT} 个），请等待进行中的任务完成后再试",
        )

    task_id = uuid.uuid4().hex[:12]
    try:
        ingest_dao.create_task(
            conn,
            task_id,
            source_type=payload.source_type,
            # T-464/T-470：来源标识落盘前去敏感——URL 去 userinfo/query/fragment，
            # 本地路径只留 basename，text 落内容指纹（sha256 前 16 位 + 字节数，不存正文）。
            source_ref=sanitize_source_ref(payload.source_type, source),
            title=payload.title,
        )
    except Exception:
        _INGEST_GATE.release(caller)
        raise
    # T-476：任务提交即落审计（ingest 是资产动作端点；提炼结果页由既有写路径留痕）
    try:
        from sgme.data import governance_dao

        governance_dao.record_audit(
            getattr(request.app.state, "mem_conn", None),
            asset_type="wiki", asset_id=task_id, action="ingest_submit",
            actor="admin", before=None,
            after={"task_id": task_id, "status": "queued",
                   "source_type": payload.source_type},
        )
    except Exception:  # noqa: BLE001——审计面不阻塞任务提交
        logger.warning("ingest 提交审计写入失败（忽略）: %s", task_id, exc_info=True)

    def run() -> None:
        conn = None
        try:
            # 线程内新开连接（sqlite 连接默认禁跨线程）
            data_dir = request.app.state.cfg.get("paths", {}).get("data_dir")
            conn = db_mod.connect_wiki(data_dir) if data_dir else db_mod.connect_wiki()

            from sgme.refinery import refine
            from sgme.refinery.output import to_wiki_page

            result = refine(source, ingest_roots=ingest_roots)
            if not result.ok:
                ingest_dao.update_status(conn, task_id, status="error", error=result.error)
                return
            # T-464：wiki_pages 来源字段同口径脱敏（URL 去 userinfo/query，路径只留 basename）
            page = to_wiki_page(
                result,
                source_url=sanitize_source_url(payload.url) if payload.url else None,
                source_file=sanitize_source_path(payload.path) if payload.path else None,
            )
            if payload.title:
                page["title"] = payload.title
            if payload.category:
                page["category"] = payload.category
            # content_seg/updated_at 由 insert_page 内部计算，剔除
            page_row = {k: v for k, v in page.items() if k not in ("content_seg", "updated_at")}
            wiki_dao.insert_page(conn, **page_row)
            wiki_fts_mod.init_wiki_fts(conn)
            ingest_dao.update_status(conn, task_id, status="done", page_id=page["page_id"])
        except NotImplementedError as e:
            if conn is not None:
                ingest_dao.update_status(conn, task_id, status="error", error=f"暂不支持的来源类型: {e}")
        except Exception as e:
            if conn is not None:
                ingest_dao.update_status(conn, task_id, status="error", error=str(e))
        finally:
            if conn is not None:
                db_mod.close(conn)
            # T-463①：任务结束（成功/失败/异常）必须归还 in-flight 额度
            _INGEST_GATE.release(caller)

    try:
        _INGEST_POOL.submit(run)
    except Exception as e:
        # 线程池已关闭等提交失败：任务标 error 并归还额度，不留下永久 queued 行
        _INGEST_GATE.release(caller)
        ingest_dao.update_status(conn, task_id, status="error", error=f"ingest 线程池提交失败: {e}")
        raise api_error("ERR_INTERNAL", "ingest 任务提交失败，请稍后重试")
    return {"task_id": task_id, "status": "queued"}


@router.get("/v1/wiki/ingest/{task_id}")
def get_wiki_ingest_status(
    task_id: str,
    request: Request,
    _: str = Depends(require_agent_key),
):
    """查询 ingest 任务进度（T-13：读库；result_page_id 列映射为对外 page_id 字段）。"""
    conn = request.app.state.wiki_conn
    _recover_tasks_if_needed(conn)
    task = ingest_dao.get_task(conn, task_id)
    if task is None:
        raise api_error("ERR_NOT_FOUND", f"任务不存在: {task_id}")
    # 契约兼容：表列 result_page_id ↔ 端点字段 page_id（既有端点契约零破坏）
    if task.get("result_page_id"):
        task["page_id"] = task["result_page_id"]
    task.pop("result_page_id", None)
    return task

