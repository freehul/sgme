"""operations/wiki.py：wiki 页面浏览/检索操作（T-22，MCP wiki 工具后端）。

三段式结构（照抄 memory.py 样板）：操作函数返回 ``OperationResult`` 信息超集，
入口层（MCP）只做协议翻译。

承接的入口
----------
========================================  ===================================
入口                                       操作
========================================  ===================================
MCP  ``wiki_search``                       ``search``（无投影，data 即响应）
MCP  ``wiki_pages``                        ``list_pages``（无投影，data 即响应）
MCP  ``wiki_page``                         ``get_page``（无投影，data 即响应）
========================================  ===================================

数据源边界（重要，2026-08-13 查证）：wiki 扩展的知识页面（``wiki_pages`` 表，
经 ingest 提炼入库）与记忆引擎的 L2 场景（``scenes`` 表）是**两个不同数据源**——
本模块操作 wiki_pages（对应 HTTP ``/v1/wiki/*``）；L2 场景检索走
``operations.search`` 的 wiki 层（scopes=["wiki"]），互不混淆。

说明：wiki 扩展模块的 HTTP 路由（``wiki/routes.py``）历史直连 ``wiki_dao``/
``wiki_fts``，未迁移到本层（扩展模块按 config 开关挂载，核心零影响优先）；
本模块是 MCP 通道的 operations 化入口。
"""
from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from typing import Any

from sgme.data import wiki_dao
from sgme import net_guard
from sgme.operations.errors import ERR_INTERNAL, ERR_INVALID_ARGS, ERR_NOT_FOUND, InvalidArgs, OperationResult
from sgme.wiki import fts as wiki_fts

# 列表投影剔除的大字段（content 全文 / content_seg 分词列），避免响应臃肿
_LIST_SKIP_FIELDS = ("content", "content_seg", "description_seg")

# SGME 2.1 §5.3.1 铁律：没有出处不许建页（错误码定义在本模块并 export）。
# HTTP 侧由 sgme/wiki/routes.py 本地映射为 422（server/app.py::ERROR_CODES
# 不归本包改，未知码会回落 500，故 wiki 路由自带状态映射表）；MCP 侧由
# _op_json 翻译为 {"error": ...}（error_code 附在 data 不适用，走扁平 error）。
ERR_WIKI_ORIGIN_REQUIRED = "ERR_WIKI_ORIGIN_REQUIRED"  # → HTTP 422（入口语义）

_TIME_KINDS = ("stated", "ingested")

# SGME 2.1 §5.3.3（D21-23）：W4 综合结论是**唯一需要人工审核的来源**，必须先进
# 「待审」状态再 compiled。复用既有草稿态（status='draft'）而不是另建
# wiki_outputs 表——设计状态机 `outputs(draft) → compiled` 的 outputs 阶段与
# research_pass/routing 的 draft 待审机制同构，检索侧两条路都只认 active，
# 草稿天然不进主库视图（见 data/wiki_dao.promote_page 的转正口径）。
WIKI_PENDING_STATUS = "draft"


def _now_iso() -> str:
    """UTC ISO 8601 时间戳（与 wiki_dao._now_iso 同格式，避免引私有成员）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_w4(derived_from: list[str] | None) -> bool:
    """W4 来源判定（§5.3.1 来源类型表 / §5.3.3 页面元数据）。

    W4 = agent 自己归纳的跨文档结论，出处字段为
    ``origin.session_ids[] + references[] + derived_from[]``——三者中
    ``derived_from``（由哪些页 / 资料归纳而来）是 W4 独有标记，非空即 W4。
    W1（委托调研）/ W2（外部资料）/ W3（会话产物）都不带 derived_from。
    """
    return bool([str(x).strip() for x in (derived_from or []) if str(x).strip()])


def _has_origin(
    origin: dict | None,
    source_url: str | None,
    source_file: str | None,
) -> bool:
    """出处判定（§5.3.1 铁律的最终口径，用户 2026-11-25 定）。

    出处 = 可追溯的来源标识，**不要求原件可访问**。三者满足其一即有出处：
    1. ``origin.session_ids`` 至少 1 个（W1/W2/W3/W4 通用）；
    2. ``source_url`` 非空（W2 导入旧口径，兼容既有调用方）;
    3. ``source_file`` 非空（W2 文件导入旧口径）。
    三者全无 → 无出处，拒绝建页（ERR_WIKI_ORIGIN_REQUIRED）。
    """
    sids = (origin or {}).get("session_ids")
    return bool(sids) or bool(source_url) or bool(source_file)


def search(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 10,
) -> OperationResult:
    """wiki 知识库检索（wiki_fts BM25 + LIKE 兜底，对称 HTTP /v1/wiki/search）。

    返回 [{page_id, title, snippet}]（snippet 为 content 前 200 字符）。
    """
    if not query or not query.strip():
        return OperationResult.succeed({"results": []})
    results = wiki_fts.search_wiki_fts(conn, query, limit=limit)
    return OperationResult.succeed({"results": results})


def list_pages(
    conn: sqlite3.Connection,
    *,
    category: str | None = None,
    limit: int = 50,
    offset: int = 0,
    status: str = "active",
) -> OperationResult:
    """wiki 页面列表（updated_at 降序；category/status 可选过滤）。

    返回轻量字段（page_id/title/category/tags/source_*/ingested_at/updated_at），
    不含正文——正文走 ``get_page`` 按需取。total 跟随 status 过滤，与返回集一致。
    """
    pages = wiki_dao.list_pages(conn, category=category, limit=limit, offset=offset, status=status)
    light = [
        {k: v for k, v in p.items() if k not in _LIST_SKIP_FIELDS}
        for p in pages
    ]
    return OperationResult.succeed(
        {"pages": light, "total": wiki_dao.count_pages(conn, status=status)}
    )


def get_page(conn: sqlite3.Connection, page_id: str) -> OperationResult:
    """wiki 页面详情（含 content 正文全文，剔除 content_seg 分词列）。"""
    page = wiki_dao.get_page(conn, page_id)
    if page is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"页面不存在: {page_id}")
    page.pop("content_seg", None)
    return OperationResult.succeed({"page": page})


def update_page(
    conn: sqlite3.Connection,
    page_id: str,
    content: str,
    append: bool = True,
    title: str | None = None,
    category: str | None = None,
    tags: list[str] | None = None,
    description: str | None = None,
    author: str | None = None,
    origin: dict | None = None,
    references: list[dict] | None = None,
    occurred_at: str | None = None,
    time_kind: str | None = None,
) -> OperationResult:
    """按 page_id 更新/追加 wiki 页面（自进化写回主通道，W3 方案 v0.3 §5.3）。

    append=True（默认）：content 追加到现有正文末尾（ADD-only），追加片段自带
    「来源 + entry hash」标记；入口查重（现有 content 检索 hash，已存在 → noop，
    幂等）。append=False：整体替换 content。
    description 默认不动（显式传才更新——追加经验不改页级摘要，P2 修订）。

    出处追加（SGME 2.1 §4.3 / §5.3.1，2026-11-26）：origin（含 session_ids）或
    references 传入时，在内容更新之外走 ``wiki_dao.append_origin``——references
    合并去重 + page_version+1；entry hash 已命中 noop 时同样追加出处（同一结论
    被新出处再次印证，正是追加语义要覆盖的场景）。occurred_at / time_kind 显式
    传入时随内容更新一并落列（G-P1 口径②）。
    """
    page = wiki_dao.get_page(conn, page_id)
    if page is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"页面不存在: {page_id}")
    entry_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:8]
    marker = f"hash: {entry_hash}"
    # 出处追加是否需要执行（origin 带 session_ids 或 references 非空）
    sids = [str(s) for s in ((origin or {}).get("session_ids") or []) if s]
    need_append_origin = bool(sids) or bool(references)
    if append and marker in (page.get("content") or ""):
        if need_append_origin:
            ap = wiki_dao.append_origin(
                conn, page_id, references,
                session_ids=sids or None,
            )
            return OperationResult.succeed(
                {"page_id": page_id, "status": "noop",
                 "reason": "entry hash 已存在，幂等跳过",
                 "origin_appended": True,
                 "page_version": ap["page_version"],
                 "references": ap["references"]}
            )
        return OperationResult.succeed(
            {"page_id": page_id, "status": "noop", "reason": "entry hash 已存在，幂等跳过"}
        )
    source = f"来源: {author or 'agent'}"
    if append:
        new_content = (page.get("content") or "").rstrip() + f"\n\n> {source} | {marker}\n{content}"
    else:
        new_content = content
    ok = wiki_dao.update_page_content(
        conn, page_id, new_content,
        title=title, category=category, tags=tags, description=description,
        # 知识库 2.0：append → merge（追加段自带来源标记）；整体替换 → update
        change_kind="merge" if append else "update",
        author=author or "agent",
        updated_by=author or "agent",
        summary=(f"追加经验（hash {entry_hash}）" if append else "整体替换正文"),
        occurred_at=occurred_at,
        time_kind=time_kind,
    )
    if not ok:
        return OperationResult.fail(ERR_INTERNAL, "页面更新失败")
    result: dict[str, Any] = {"page_id": page_id, "status": "appended" if append else "updated"}
    if need_append_origin:
        ap = wiki_dao.append_origin(
            conn, page_id, references,
            session_ids=sids or None,
        )
        result["origin_appended"] = True
        result["page_version"] = ap["page_version"]
        result["references"] = ap["references"]
    return OperationResult.succeed(result)


def _synth_refs(
    references: list[dict] | None,
    source_url: str | None,
    source_file: str | None,
) -> list[dict]:
    """构造「本次新增出处」引用数组：显式 references + 旧口径来源合成。

    只有 source_url / source_file 而没给 references 时，按
    {"type": "url"|"file", "value": ..., "ts": now} 合成一条引用——旧口径
    （W2 导入）的来源不能因为 2.1 升级而在 references 里失踪。
    """
    refs = [r for r in (references or []) if isinstance(r, dict)]
    now = _now_iso()
    if source_url:
        refs.append({"type": "url", "value": source_url, "ts": now})
    if source_file:
        refs.append({"type": "file", "value": source_file, "ts": now})
    return refs


def create_page(
    conn: sqlite3.Connection,
    *,
    title: str,
    content: str,
    category: str | None = None,
    tags: list[str] | None = None,
    source_type: str = "text",
    source_url: str | None = None,
    source_file: str | None = None,
    description: str | None = None,
    author: str | None = None,
    status: str | None = None,
    supersedes: str | None = None,
    origin: dict | None = None,
    references: list[dict] | None = None,
    derived_from: list[str] | None = None,
    conflict: dict | None = None,
    occurred_at: str | None = None,
    time_kind: str | None = None,
) -> OperationResult:
    """wiki 页面直接写入（原样入库，不走 LLM 提炼；T-55）。

    幂等语义：page_id 由「标题 slug + 内容哈希」决定——同 title+content 重复
    写入命中同一 page_id → upsert 更新（status=updated），不会重复建页。

    出处铁律（SGME 2.1 §5.3.1，2026-11-26）：**没有出处不许建页**。
    判定见 ``_has_origin``：origin.session_ids ≥1 或 source_url 或 source_file
    非空；三者全无 → ``ERR_WIKI_ORIGIN_REQUIRED``（入口层 422 语义）。

    时间轴口径（G-P1 口径②，timeline 的 wiki 侧排序键）：
    - W3（会话产物）页：time_kind='stated'，occurred_at = 该次会话时间
      （调用方显式传；origin 里带 stated_at 时兜底取它；都没有 → None，不许
      用入库时间冒充事件时间）；
    - W1/W2/W4（导入/剪藏/聚合）页：time_kind='ingested'（缺省），occurred_at
      缺省取 ingested_at（入库时刻）。

    同事实二次入库（§4.3 出处追加，用户裁定③）：同 category + 同 title 的
    active 页已存在且 **content 逐字节相同** → 不建新页、不覆盖，改走
    ``wiki_dao.append_origin``：references 合并去重 + page_version+1，正文不动，
    返回 status='origin_appended'。内容真的变了才走下方既有写入/取代流程。

    supersession（方案 v0.3 §5.1）：同 title 但 content 不同（生成新 page_id）且
    存在「同 category + 同 title」的 active 旧页时，旧页置 status='superseded' +
    supersedes=新 page_id，返回 data 额外带 superseded 字段（旧 page_id）。

    conflict（§5.3.1 {a, b, reason}）：两页结论冲突时由调用方传入，落
    conflict_json，**不阻塞落库**（并存 + 进人工）。

    W4 待审通道（D21-23，V2.2 §5.3.3，2026-12-02）：``derived_from`` 非空即
    W4（agent 自己归纳的跨文档结论，唯一需要人工审核的来源）。W4 写入一律落
    ``status='draft'``（= 设计状态机的 outputs 阶段）——待审队列 =
    ``list_pages(status='draft')``，检索侧只认 active 故不泄漏；人审
    ``POST /v1/wiki/pages/{page_id}/promote`` 才转 compiled（active）。
    配套口径：待审页**不** supersede 同题 active 旧页（取代延到过审时）；
    已过审的同内容页重放只追出处、不降级回待审；已 superseded 页不因重放复活。

    分类 + 标签组织（2.1 §5.3.2 口径不变，本层不做改造）：category 单值树形
    路径照旧（一页只属一类，目录导航/面包屑）；tags 多值扁平照旧（跨类检索、
    项目关联 project:SGME）。

    索引保证：先 ``init_wiki_fts``（幂等，确保虚拟表与触发器就位）再
    ``insert_page``（FTS 触发器自动同步）——冷启动库（FTS 未初始化）写入后
    也立即可被 wiki_search 检索，不存在「有页面无索引」状态。
    """
    if not title or not title.strip():
        raise InvalidArgs("title 不能为空")
    if not content or not content.strip():
        raise InvalidArgs("content 不能为空")

    # T-470②：出处收窄——source_url 域名校验（仅 http/https + 禁内网段/localhost）、
    # source_file 路径归一化（拒绝对径/盘符/UNC/..）。HTTP（POST /v1/wiki/pages）
    # 与 MCP（wiki_page_add）共用本操作层，两入口同时生效；拒绝 → InvalidArgs（422）。
    if source_url:
        try:
            source_url = net_guard.check_source_url(source_url)
        except ValueError as e:
            raise InvalidArgs(str(e))
    if source_file:
        try:
            source_file = net_guard.normalize_source_file(source_file)
        except ValueError as e:
            raise InvalidArgs(str(e))

    # 铁律：没有出处不许建页（§5.3.1）
    if not _has_origin(origin, source_url, source_file):
        return OperationResult.fail(
            ERR_WIKI_ORIGIN_REQUIRED,
            "没有出处不许建页：需提供 origin.session_ids（≥1）或 source_url/source_file 之一",
            details={"title": title, "rule": "SGME2.1 §5.3.1"},
        )

    time_kind_val = time_kind or "ingested"
    if time_kind_val not in _TIME_KINDS:
        raise InvalidArgs(f"time_kind 必须是 stated/ingested，收到: {time_kind_val}")

    from sgme.refinery.output import _gen_page_id  # 与提炼链路 page_id 格式一致

    page_id = _gen_page_id(title, content)
    existing_page = wiki_dao.get_page(conn, page_id)
    exists = existing_page is not None
    pending = _is_w4(derived_from)  # W4：待审（D21-23）
    # 本次新增出处（references 显式 + 旧口径 source_url/source_file 合成）
    append_refs = _synth_refs(references, source_url, source_file)
    sids = [str(s) for s in ((origin or {}).get("session_ids") or []) if s]
    effective_origin = dict(origin) if isinstance(origin, dict) else {}
    # 旧口径（只有 source_url/source_file）合成 origin 记录，让 origin_json 不缺位
    if not sids:
        effective_origin = {"session_ids": [], **effective_origin}
    if "session_ids" not in effective_origin:
        effective_origin["session_ids"] = sids
    effective_origin.setdefault("references", [])
    effective_origin["references"] = wiki_dao._merge_references(
        effective_origin["references"], append_refs
    )

    # W4 待审页重放（D21-23）：已过审的同内容页只追出处、不降级回待审；
    # 已 superseded 的历史页不因重放复活（否则会打乱取代链，与 promote 口径一致）。
    if pending and existing_page is not None:
        current_status = str(existing_page.get("status") or "")
        if current_status == "active":
            ap = wiki_dao.append_origin(
                conn, page_id, append_refs,
                session_ids=sids or None,
                derived_from=derived_from,  # 归纳来源同样并集，重放不丢
            )
            return OperationResult.succeed({
                "page_id": page_id,
                "status": "origin_appended",
                "page_status": "active",
                "pending_review": False,
                "page_version": ap["page_version"],
                "references": ap["references"],
                "derived_from": ap["derived_from"],
            })
        if current_status == "superseded":
            return OperationResult.succeed({
                "page_id": page_id,
                "status": "noop",
                "page_status": "superseded",
                "pending_review": False,
                "reason": "页面已 superseded，W4 重放不复活（需另立新结论再由人审放行）",
            })

    # 同事实二次入库（§4.3）：同 title+category 的 active 页已存在且内容相同
    # → 出处追加（references 去重合并 + version+1），不覆盖结论、不建新页。
    # （page_id 相同 ⇒ exists 为真，同样走本分支：正文不动，只追出处。）
    # W4 待审页不参与：未审结论不得把出处追加进主库 active 页。
    old_page = None if pending else wiki_dao.find_active_same_title(conn, title, category)
    if old_page is not None and (old_page.get("content") or "") == content:
        ap = wiki_dao.append_origin(
            conn, old_page["page_id"], append_refs,
            session_ids=sids or None,
        )
        return OperationResult.succeed({
            "page_id": old_page["page_id"],
            "status": "origin_appended",
            "page_version": ap["page_version"],
            "references": ap["references"],
        })

    # supersession（方案 v0.3 §5.1）：存在「同 category + 同 title」的 active 旧页且
    # content 不同（page_id 由 title+content 哈希决定，content 不同 ⇒ page_id 不同）→
    # 新页为新版本（新 page_id），旧页置 status='superseded' + supersedes=新 page_id。
    # W4 待审页不触发：未审结论不得提前顶掉线上页，取代延到人审 promote 时（D21-23）。
    superseded = None
    if not pending and not exists and old_page is not None and old_page["page_id"] != page_id:
        wiki_dao.mark_superseded(conn, old_page["page_id"], page_id)
        superseded = old_page["page_id"]

    # 时间轴口径（G-P1 口径②）：stated = 会话事件时间；ingested = 入库时刻。
    if time_kind_val == "stated":
        # W3：occurred_at = stated_at（该次会话时间）；调用方没传且 origin 带了 stated_at 时兜底；
        # 都没有则保持 None（允许 null，不许拿入库时间冒充事件时间）。
        occurred_val = occurred_at or effective_origin.get("stated_at") or None
    else:
        # W1/W2/W4：occurred_at 缺省取 ingested_at（= 本次入库时刻）
        occurred_val = occurred_at or _now_iso()
    effective_origin.pop("stated_at", None)  # 内部兜底字段不落 origin_json

    # W4 强制待审（D21-23）：未经人审不得 compiled（=active）。调用方显式传
    # status='active' 也不放行——把「要求被改写」写进返回值，不静默吞掉。
    effective_status = WIKI_PENDING_STATUS if pending else status

    wiki_fts.init_wiki_fts(conn)  # 幂等：触发器先就位，插入即索引
    wiki_dao.insert_page(
        conn, page_id,
        title=title, content=content,
        category=category, tags=tags,
        source_type=source_type, source_url=source_url, source_file=source_file,
        description=description, author=author, status=effective_status, supersedes=supersedes,
        # 知识库 2.0（D-62 / §5.1）：分类归一、页型/标题行/指纹、修订史首条快照
        updated_by=author or "system",
        revision_summary="页面创建（直接写入）",
        # 知识库 2.1（§5.3.1 / §4.3）：出处、归纳来源、冲突标注、时间轴
        origin=effective_origin,
        derived_from=derived_from,
        conflict=conflict,
        occurred_at=occurred_val,
        time_kind=time_kind_val,
    )
    result: dict[str, Any] = {"page_id": page_id, "status": "updated" if exists else "created"}
    if pending:
        result["page_status"] = WIKI_PENDING_STATUS
        result["pending_review"] = True
        if status and status != WIKI_PENDING_STATUS:
            result["requested_status"] = status
            result["status_forced"] = True
    if superseded is not None:
        result["superseded"] = superseded
    return OperationResult.succeed(result)

