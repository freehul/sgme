"""operations/skills.py：技能四级披露读侧操作（ST-36 M2，HTTP 与 MCP 共用唯一实现）。

承接入口
--------
- HTTP  ``GET  /v1/skills``                        → ``list_skills``（L0）
- HTTP  ``GET  /v1/skills/{name}/digest``          → ``skill_digest``（L1）
- HTTP  ``GET  /v1/skills/{name}?section=``        → ``skill_get``（L2）
- HTTP  ``POST /v1/skills/{name}/materialize``     → ``materialize``（L3）
- HTTP  ``GET  /v1/skills/{name}/package``         → ``package_skill``（跨机完整包，T-281）
- HTTP  ``GET  /v1/skills/{name}/files/{relpath}`` → ``read_skill_file``（跨机单文件，T-281）
- MCP   ``skill_search / skill_digest / skill_get / skill_materialize``
- 统一搜索 ``scopes=["skills"]``                    → ``search_skills``

三级结构（照抄 health.py 样板）：常量/私有工具 → 操作函数（OperationResult
信息超集）→ 无投影函数（新端点无历史契约，data 即响应）。

四级披露（设计 §三，token 纪律落地）
----------------------------------
- L0 索引：名称+简介+分类+标签，受 budget 截断（常驻上下文的最小集合）
- L1 摘要：frontmatter 字段 + 正文骨架（各标题行）+ uses 清单——审核媒介，
  agent 先看 L1 决定是否值得拉 L2
- L2 全文：正文全文注入上下文（显式调用）；section 为标题名时截取该节省 token
  （节名接受纯标题或 digest 骨架形态 `## 标题`，内部归一化后匹配）
- L3 物化：字节保真写盘 dest_dir/<name>/SKILL.md（不走 LLM 转写），遥测一条
- 跨机包通道（T-281）：包文件集与 L3 **同源同过滤**（``iter_package_files``，T-280 单一
  真相）——逐文件 sha256 → canonical manifest（相对基点 = 技能根）；入口层先枚举算哈希
  再开流，归档内全部为服务端生成的相对路径（无宿主路径）

数据源（2026-12-02 真源切库）：**库优先、盘回退**——``skills_conn`` 非 None 时按名读
``skills.db``（``skills`` 正文 + ``skill_uses`` 依赖边），与 list/search 同源；
未命中 / 空库 / 老库无表时回退 ``sgme.skills.index_all(source_dirs)`` 扫盘
（**仅作首次入库引导**——skills.db 是唯一真源，引导源文件不再承担版本/同步职责；
灾难恢复走备份快照，见 backup_manager 五库口径）。
2026-08-28 起 wiki 桥接已移除，技能唯一来源为 ``skills.source_dirs`` 的 SKILL.md；
``wiki_conn`` 形参在部分操作（cold_start 手册检索）中仍用于取 SGME 操作手册，
但不参与技能索引。本模块**不做索引缓存**（百条规模毫秒级重建，入口层可用 app.state
缓存 BM25 索引对象复用（原 routes_skills._ensure_index 已于 2026-11-02 移除）。

search_skills 融合：BM25 分数 + 向量余弦相似度简单加权和（0.6/0.4）；
向量不可达（未配置/网络失败/维度不符）自动降级纯 BM25——镜像统一搜索
「向量不可达不拖累主路」的容错语义。

依赖方向：operations → skills 包（业务层），engine 是禁区；本模块不认识协议。
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sgme.data.skill_gate import check_removal, validate_uses  # noqa: F401  T-402 门禁公开入口
from sgme.operations.errors import (
    ERR_INTERNAL,
    ERR_INVALID_ARGS,
    ERR_NOT_FOUND,
    InvalidArgs,
    OperationResult,
)
from sgme.skills.bm25 import SkillsBm25
from sgme.skills.indexer import SkillRecord, index_all, parse_skill_md, validate_name

logger = logging.getLogger("sgme.operations.skills")

# 搜索融合权重（任务定稿：BM25 主路 0.6 + 向量余弦 0.4）
W_BM25 = 0.6
W_VEC = 0.4

#: B0（2.1）原始字节指纹不一致的**拒绝服务**错误码。
#: 口径：``raw_sha256`` 对 ``raw_md`` 重算不符，或 ``content`` 与 raw_md 的正文投影
#: 不一致 → 拒绝返回正文（不是「标 drift 继续跑」）。入口层映射见 server/app.py。
ERR_SKILL_RAW_DRIFT = "ERR_SKILL_RAW_DRIFT"


class SkillRawDriftError(Exception):
    """raw 指纹与派生缓存不一致（operations 层抛出，公开操作翻成 ERR_SKILL_RAW_DRIFT）。"""

    error_code: str = ERR_SKILL_RAW_DRIFT

    def __init__(self, name: str, reason: str):
        super().__init__(f"技能原始字节校验失败: {name}——{reason}")
        self.name = name
        self.reason = reason


def raw_drift_result(err: SkillRawDriftError) -> OperationResult:
    """漂移拒绝的统一响应形态（前端/agent 可直接按 error_code 分支）。"""
    return OperationResult.fail(
        ERR_SKILL_RAW_DRIFT,
        f"技能「{err.name}」原始字节与派生缓存指纹不一致，拒绝返回正文——{err.reason}；"
        "请先跑 `python scripts/skills_backfill_raw_md.py`（默认 dry-run）复核该技能",
        details={"skill": err.name, "reason": err.reason},
    )


def _norm_name(s: str) -> str:
    """技能名/查询归一：小写，空白与下划线折成中划线（adapter-workbuddy 可被精确命中）。"""
    return re.sub(r"[\s_]+", "-", (s or "").strip().lower())


def _pin_exact_name(query: str, fused: dict[str, float], names) -> dict[str, float]:
    """name 直达：查询归一后等于技能名 → 钉到满分首位（T-215 收口）。

    检索层 BM25/向量对精确技能名（如 adapter-workbuddy）仍可能排不进 top，
    但 agent 场景「按名取包」必须直达；这里只加不减、不改其它排序语义。
    """
    qn = _norm_name(query)
    if not qn:
        return fused
    out = dict(fused)
    for n in names:
        if _norm_name(n) == qn:
            out[n] = max(out.get(n, 0.0), 1.0)
    return out

# 标题行（ATX 风格 # ~ ######）
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$", re.MULTILINE)


# ---------- 私有工具 ----------


def _load_records(cfg: dict, wiki_conn: sqlite3.Connection | None) -> list[SkillRecord]:
    """从 cfg['skills'] 解析并全量索引（每次现扫，纯函数无全局状态）。"""
    from sgme.skills.config import parse_skills_config

    sc = parse_skills_config(cfg)
    return index_all(sc.source_dirs, wiki_conn)


def _record_from_db(
    skills_conn: sqlite3.Connection | None, name: str
) -> SkillRecord | None:
    """按名从 skills.db 取一条技能记录（2.0「全存库」读路径的库优先入口）。

    字段语义**对齐 ``indexer.index_all`` 的扫盘产物**（不是凭空造记录）：
    - ``skills.content`` 存的是已剥离 frontmatter 的正文（frontmatter 拆成列），
      与 ``SkillRecord.content`` 同义 —— 直接取用，**不再解析 frontmatter**；
    - ``SkillRecord.sha256`` 的口径是「正文 strip 后的 sha256」：按正文现算，
      保证 sha 与返回的 content 恒一致（DB 列由同一正文算出，正常同步下相等）；
    - ``uses`` / ``use_strengths`` 来自 ``skill_uses`` 出边（扫盘路径解析
      frontmatter 得到）；附属表缺失时降级为空清单，不让它把整条记录判死。
    - B0（2.1）：随记录带出 ``raw_md`` / ``raw_mode`` / ``raw_source``，让
      materialize / package 的字节来源**库优先**（不再依赖文件树）。

    任何「组不出可信记录」的情形一律返回 ``None``，由调用方回退扫盘
    （冷启动空库、老库无表、API 写盘后未重建索引都靠这条兜底）：
    - 连接为 None / 查询异常（库不可用不该让读侧 500）；
    - 行不存在；
    - 正文缺失（非 str 或 strip 后为空）—— 空正文技能视为脏行；
    - 生命周期为 tombstone（已改名/废弃，不该再被按名读到）。

    Raises:
        SkillRawDriftError: 行内 ``raw_sha256`` / ``content`` 与 ``raw_md`` 不符
            （B0：**拒绝服务**，绝不返回可疑正文；调用方翻成 ERR_SKILL_RAW_DRIFT）。
    """
    if skills_conn is None:
        return None
    try:
        from sgme.data import skills_dao

        row = skills_dao.get_skill_row(skills_conn, name)
    except Exception as e:  # 容错隔离：库读失败 → 回退扫盘（老库无表也走这条）
        logger.info("技能库读取失败，回退扫盘: name=%s err=%s", name, e)
        return None
    if not row or not row.get("name"):
        return None
    if str(row.get("status") or "active") == "tombstone":
        return None
    # B0：两指纹校验（不通过即拒绝服务，不"标 drift 继续跑"）
    try:
        from sgme.data import skills_dao as _dao

        drift = _dao.raw_drift_reason_of(row)
    except Exception as e:  # 校验本身异常不该把读侧判死（按未漂移处理并告警）
        logger.warning("技能 raw 指纹校验异常（按未漂移处理）: name=%s err=%s", name, e)
        drift = None
    if drift:
        raise SkillRawDriftError(str(row["name"]), drift)
    content = row.get("content")
    if not isinstance(content, str) or not content.strip():
        return None  # 正文缺失 = 脏行；宁可回退扫盘取真身
    body = content.strip()

    tags = [str(t).strip() for t in (row.get("tags") or []) if str(t).strip()]
    if "skill" not in tags:
        tags.insert(0, "skill")  # 与 collect_from_dir 同口径：固定首标 skill

    uses: list[str] = []
    use_strengths: dict[str, str] = {}
    try:
        from sgme.data import skills_dao

        for edge in skills_dao.find_outgoing_edges(skills_conn, name):
            dst = str(edge.get("dst") or "").strip()
            if dst:
                uses.append(dst)
                use_strengths[dst] = str(edge.get("strength") or "weak")
    except Exception as e:  # 老库无 skill_uses：依赖清单降级为空，正文照读
        logger.info("技能依赖边读取失败（uses 降级为空）: name=%s err=%s", name, e)

    import hashlib

    # SkillRecord.sha256 的语义是「正文指纹」：按返回给调用方的正文现算，
    # 保证 digest/get 的 sha 与 content 恒一致（DB 列的 sha 由同一正文算出，
    # 正常同步下两者相等；手改过的脏行也不会让 sha 与正文对不上）。
    sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()
    raw_md = row.get("raw_md") or b""
    if isinstance(raw_md, str):
        raw_md = raw_md.encode("utf-8")
    return SkillRecord(
        name=str(row["name"]),
        description=str(row.get("description") or ""),
        tags=tags,
        category=str(row.get("category") or ""),
        version=str(row.get("version") or ""),
        pattern=str(row.get("pattern") or ""),
        uses=uses,
        use_strengths=use_strengths,
        content=body,
        sha256=sha256,
        source=str(row.get("source") or "git"),
        origin_path=str(row.get("origin_path") or ""),
        raw_md=bytes(raw_md),
        raw_mode=int(row.get("raw_mode") or 0o644) & 0o777,
        raw_source=str(row.get("raw_source") or ""),
    )


def _resolve_record(
    cfg: dict,
    wiki_conn: sqlite3.Connection | None,
    name: str,
    skills_conn: sqlite3.Connection | None = None,
) -> SkillRecord | None:
    """按名取技能记录：**库优先、盘回退**（读路径统一取记录入口）。

    优先级（保证 get/digest/materialize/package 与 list/search 同源）：
    1. ``skills_conn`` 非 None 且库内命中且记录可信 → 返回库记录；
    2. 否则 → ``index_all`` 现扫 ``source_dirs``（首次入库引导 / 老库无表 /
       库内脏行兜底；引导源不再承担真源职责，见模块头部「数据源」注释）。

    Raises:
        InvalidArgs: 名字非法（先校验再查，不对非法名扫盘）。
    """
    try:
        safe = validate_name(name)
    except ValueError as e:
        raise InvalidArgs(str(e)) from e
    rec = _record_from_db(skills_conn, safe)
    if rec is not None:
        return rec
    return _find_record(_load_records(cfg, wiki_conn), safe)


def _resolve_record_with_builtin(
    cfg: dict,
    wiki_conn: sqlite3.Connection | None,
    name: str,
    skills_conn: sqlite3.Connection | None = None,
) -> SkillRecord | None:
    """库优先/盘回退取记录，未命中再兜底内置《技能检索协议》（包通道与 L2 同语义）。"""
    rec = _resolve_record(cfg, wiki_conn, name, skills_conn)
    if rec is None:
        bp = _load_builtin_protocol()
        if bp is not None and bp.name == name:
            rec = bp
    return rec


def _find_record(records: list[SkillRecord], name: str) -> SkillRecord | None:
    """按名取记录：非法名抛 InvalidArgs（400）；不存在返回 None（调用方转 NOT_FOUND）。"""
    try:
        name = validate_name(name)
    except ValueError as e:
        raise InvalidArgs(str(e)) from e
    return next((rec for rec in records if rec.name == name), None)


def _find_record_with_builtin(records: list[SkillRecord], name: str) -> SkillRecord | None:
    """按名取记录，找不到时兜底内置《技能检索协议》（T-281 包通道与 skill_get 同语义）。"""
    rec = _find_record(records, name)
    if rec is None:
        bp = _load_builtin_protocol()
        if bp is not None and bp.name == name:
            rec = bp
    return rec


def _load_builtin_protocol() -> SkillRecord | None:
    """加载内置「技能检索协议」skill（sgme/skills/protocol/SKILL.md）。

    该技能随 sgme 包进镜像、不被 hub 同步覆盖，是 cold_start 唯一注入项；
    此处让其 skill_get/skill_digest 也能解析，避免协议本身 404（agent 从
    coldstart 读到摘要后，可再 skill_get 拉全文复核）。
    """
    from sgme.skills.indexer import _record_from_meta, parse_skill_md, validate_name

    p = Path(__file__).resolve().parent.parent / "skills" / "protocol" / "SKILL.md"
    if not p.is_file():
        return None
    text = p.read_text(encoding="utf-8")
    parsed = parse_skill_md(text)
    name = validate_name(str(parsed["meta"].get("name") or p.parent.name))
    return _record_from_meta(name, parsed["meta"], parsed["body"], "builtin", str(p))


def _skeleton(content: str) -> list[str]:
    """正文骨架 = 各标题行原文（含 # 前缀，保层级可读）。"""
    return [m.group(0).strip() for m in _HEADING_RE.finditer(content or "")]


_SECTION_PREFIX_RE = re.compile(r"^\s*#+\s*")


def _normalize_section_title(section: str) -> str:
    """节名归一化：剥掉 markdown 标题前缀（# / ## ...）与两侧空白。

    digest.sections 骨架给的是带 # 的原样行（`## 踩坑`），而匹配只比标题
    正文——两侧都归一化后 digest 骨架可原样回传（与 Hermes 适配器补丁对齐）。
    """
    return _SECTION_PREFIX_RE.sub("", str(section or "")).strip()


def _extract_section(body: str, section: str) -> str | None:
    """按标题名截取小节：从匹配标题行起至同级或更高级标题前。

    - 匹配规则：标题文本与 section **归一化后**精确相等（忽略级别 / # 前缀）；
    - 找不到返回 None（调用方转「小节不存在」）。
    """
    if not body or not section:
        return None
    want = _normalize_section_title(section)
    if not want:
        return None
    matches = list(_HEADING_RE.finditer(body))
    for i, m in enumerate(matches):
        title_text = m.group(2).strip()
        if title_text != want:
            continue
        level = len(m.group(1))
        end = len(body)
        for nxt in matches[i + 1:]:
            if len(nxt.group(1)) <= level:
                end = nxt.start()
                break
        return body[m.start():end].strip()
    return None


def _normalize_minmax(scores: dict[str, float]) -> dict[str, float]:
    """分数归一到 [0,1]（min-max；单元素或空档安全兜底）。"""
    if not scores:
        return {}
    lo, hi = min(scores.values()), max(scores.values())
    span = hi - lo
    if span <= 0:
        return {k: 1.0 for k in scores}
    return {k: (v - lo) / span for k, v in scores.items()}


def _fuse_scores(
    bm25: dict[str, float],
    vec: dict[str, float],
    w_bm25: float = W_BM25,
    w_vec: float = W_VEC,
) -> dict[str, float]:
    """两路归一化后加权和融合（各自 min-max 到 [0,1] 再加权）。"""
    nb, nv = _normalize_minmax(bm25), _normalize_minmax(vec)
    names = set(nb) | set(nv)
    out: dict[str, float] = {}
    for n in names:
        out[n] = w_bm25 * nb.get(n, 0.0) + w_vec * nv.get(n, 0.0)
    return out


def _query_embedding_safe(query: str, records: list[SkillRecord], cfg: dict) -> dict[str, float]:
    """查询向量 + 全库余弦 top（**永不抛异常**：向量路任何失败都降级空 dict）。"""
    try:
        from sgme.skills.vectors import build_vectors, cosine_topk, embed_texts

        qv_list = embed_texts([query[:2000]], cfg)
        qv = qv_list.get("0")
        if not qv:
            return {}
        cache_dir = Path((cfg.get("paths") or {}).get("data_dir") or ".") / "cache" / "skills"
        from sgme.skills.config import parse_skills_config

        policy = parse_skills_config(cfg).vector_cache_policy
        vectors = build_vectors(records, cfg, cache_dir, policy=policy)
        return cosine_topk(qv, vectors, top_k=max(len(records), 1))
    except Exception as e:  # 容错隔离：向量不可达 ≠ 技能搜索失败
        logger.info("skills 向量路降级（BM25 单路）: %s", e)
        return {}


# ---------- 操作函数（L0/L1/L2/L3 + 搜索） ----------


def list_skills(
    cfg: dict[str, Any],
    wiki_conn: sqlite3.Connection | None,
    offset: int = 0,
    limit: int | None = None,
    skills_conn: sqlite3.Connection | None = None,
) -> OperationResult:
    """L0 索引列表：name/description/category/tags（受 budget 截断，按名排序）。

    T-112 双写过渡：``skills_conn`` 非 None 时走库（支持 category 过滤的
    结构化查询、无需每次全量扫描目录），异常时回退内存索引路径。

    B0（2.1）热名单优先：``cfg['skills']['hot_names']`` 非空时，``offset == 0``
    的首屏先按名单顺序输出这批技能，再按名补足到 budget；配置为空 →
    与旧行为逐条一致（零回归）。``offset > 0`` 走纯字典序分页。

    Raises:
        InvalidArgs: skills.enabled=false（模块禁用不该走到读侧端点）。
    """
    from sgme.skills.config import parse_skills_config

    sc = parse_skills_config(cfg)
    if not sc.enabled:
        raise InvalidArgs("skills 模块未启用（skills.enabled=false）")
    effective_limit = limit if limit is not None else sc.budget
    # 库有数据才走库（空库=冷启动未同步，走内存索引避免返回空列表）
    if _db_ready(skills_conn):
        try:
            from sgme.data import skills_dao

            items = skills_dao.list_skills(
                skills_conn, offset=offset, limit=effective_limit,
                include_deprecated=False,
                # B0：热名单只影响首屏（offset==0），分页语义不受它干扰
                hot_first=list(sc.hot_names),
            )
            total = skills_dao.count_skills(skills_conn, include_deprecated=False)
            return OperationResult.succeed(
                {
                    "skills": items,
                    "total": total,
                    "returned": len(items),
                    "offset": offset,
                    "budget": sc.budget,
                }
            )
        except Exception as e:  # 容错隔离：库路径异常回退内存索引
            logger.warning("技能库内列表失败，回退内存索引: %s", e)
    all_records = index_all(sc.source_dirs, wiki_conn)
    # budget=L0 常驻预算；支持分页（offset/limit）浏览全量，limit 缺省=budget（PR-7：385 件迁移后全量列表需求）
    effective_limit = limit if limit is not None else sc.budget
    records = all_records[offset : offset + effective_limit]
    items = [
        {
            "name": r.name,
            "description": r.description,
            "category": r.category,
            "tags": list(r.tags),
            "source": r.source,
            "version": r.version,
        }
        for r in records
    ]
    return OperationResult.succeed({"skills": items, "total": len(all_records), "returned": len(items), "offset": offset, "budget": sc.budget})


def skill_digest(
    cfg: dict[str, Any],
    wiki_conn: sqlite3.Connection | None,
    *,
    name: str,
    skills_conn: sqlite3.Connection | None = None,
) -> OperationResult:
    """L1 摘要：frontmatter 字段 + 正文骨架（各标题行）+ uses 清单。审核媒介层。

    ``skills_conn`` 非 None 时**库优先**（与 list/search 同源）；未命中/传 None
    回退扫盘（向后兼容，冷启动路径不变）。

    Raises:
        InvalidArgs: 名字非法。
    Returns:
        raw 指纹与派生缓存不一致时返回 ``ERR_SKILL_RAW_DRIFT`` 失败（拒绝服务）。
    """
    try:
        rec = _resolve_record_with_builtin(cfg, wiki_conn, name, skills_conn)
    except SkillRawDriftError as err:  # B0：指纹不一致 → 拒绝服务
        return raw_drift_result(err)
    if rec is None:
        return not_found(name)
    return OperationResult.succeed(
        {
            "name": rec.name,
            "description": rec.description,
            "version": rec.version,
            "pattern": rec.pattern,
            "category": rec.category,
            "tags": list(rec.tags),
            "uses": list(rec.uses),
            "sections": _skeleton(rec.content),
            "sha256": rec.sha256,
            "source": rec.source,
            "origin_path": rec.origin_path,
        }
    )


def _record_skill_use(
    mem_conn: sqlite3.Connection | None,
    skills_conn: sqlite3.Connection | None,
    skill: str,
    *,
    task_ref: str | None = None,
    caller: str | None = None,
    outcome: str = "success",
    note: str | None = None,
) -> None:
    """记录一次技能取用（D21-39 证据台账；统计旁路，失败不阻塞主流程）。

    挂点 = operations 层的 ``skill_get`` / ``materialize`` / ``package_skill``
    （HTTP 与 MCP 共用同一汇聚点，一处挂两面生效）。**不挂 search**（检索命中
    ≠ 使用）、**不挂 digest**（读摘要 ≠ 使用），与 ``skill_usage_daily`` 的分层
    不同，勿把两套表对齐时把 digest 也记进来。

    ``raw_sha256`` 在这里**统一从 skills.db 的 ``raw_sha256`` 取**（判据
    ``verified_evidence`` 比的就是这一列），不由调用方各自猜——materialize 的
    ``sha256`` 是落盘字节的哈希、package 的 ``sha256`` 是清单聚合哈希，都与
    正文版本锚点不是同一个值。

    ``evidence_ref`` 用**任务标识**（调用方传 ``task_ref``），不是正文指纹——
    判据按 ``(skill, raw_sha256)`` 过滤行集、再对 ``evidence_ref`` 全等去重，
    两个参数不同源；填成 sha 会让去重恒 ≤1、判据永远不满足（T-521 审查 R1）。

    outcome 口径（T-521 §1-A1）：本批三个成功取用点只记 ``success``；raw 漂移 / IO
    失败**不入证据台账**（留痕会永久否决且无重置通道）——它们是服务端与数据完整性
    问题，走 anomaly 告警排查。``failure`` 留给调用方显式上报（未来工具）。
    """
    if mem_conn is None:
        return
    raw_sha: str | None = None
    try:
        if skills_conn is not None:
            from sgme.data import skills_dao

            row = skills_dao.get_skill(skills_conn, skill)
            raw_sha = str((row or {}).get("raw_sha256") or "").strip() or None
    except Exception:  # noqa: BLE001——锚点取不到只影响判据，不影响记账留痕
        raw_sha = None
    try:
        from sgme.data import skill_usage_dao

        skill_usage_dao.record_skill_outcome(
            mem_conn,
            skill,
            outcome,
            evidence_ref=task_ref,
            raw_sha256=raw_sha,
            caller=caller,
            note=note,
        )
    except Exception:  # noqa: BLE001——统计是旁路，任何失败不得影响取用
        logger.warning("skill_usage 记账失败（不阻塞取用）: skill=%s", skill, exc_info=True)


def skill_get(
    cfg: dict[str, Any],
    wiki_conn: sqlite3.Connection | None,
    *,
    name: str,
    section: str | None = None,
    skills_conn: sqlite3.Connection | None = None,
    mem_conn: sqlite3.Connection | None = None,
    task_ref: str | None = None,
    caller: str | None = None,
) -> OperationResult:
    """L2 全文：正文全文；section 给定时只回该节（找不到该节 → NOT_FOUND）。

    ``skills_conn`` 非 None 时**库优先**（正文与检索/包同源）；未命中/传 None
    回退扫盘（向后兼容）。

    Returns:
        raw 指纹与派生缓存不一致时返回 ``ERR_SKILL_RAW_DRIFT`` 失败（拒绝服务，
        **不**返回可疑正文）；这也是与「扫盘回退取真身」的分界——那适用于脏行，
        不适用于「字节被改写」。
    """
    try:
        rec = _resolve_record_with_builtin(cfg, wiki_conn, name, skills_conn)
    except SkillRawDriftError as err:  # B0：指纹不一致 → 拒绝服务
        return raw_drift_result(err)
    if rec is None:
        return not_found(name)
    content = rec.content
    if section is not None and section.strip():
        seg = _extract_section(rec.content, section)
        if seg is None:
            # 节缺失 ≠ 技能缺失：文案不得误导排查方向
            return OperationResult.fail(
                ERR_NOT_FOUND,
                f"小节不存在: {section}（技能 {rec.name} 在；先 digest 看骨架确认节名）",
            )
        content = seg
    # D21-39：取用即记账（统计旁路；raw_sha256 由 helper 从 skills.db 取）
    _record_skill_use(
        mem_conn, skills_conn, rec.name, task_ref=task_ref, caller=caller
    )
    return OperationResult.succeed(
        {
            "name": rec.name,
            "content": content,
            "sha256": rec.sha256,
            "section": section or None,
            "truncated_by_section": bool(section),
            "source": rec.source,
        }
    )


def not_found(name: str, extra: str = "") -> OperationResult:
    """技能不存在/小节不存在 → 可预期业务失败（入口层映射 HTTP 404 / MCP error）。"""
    msg = f"技能不存在: {name}" + (f"——{extra}" if extra else "")
    return OperationResult.fail(ERR_NOT_FOUND, msg)


# ---------- T-280：包文件集（materialize 与跨机包通道的单一真相） ----------

# 包文件集 junk 清单：materialize 落盘与 GET /v1/skills/{name}/package 共用一套排除语义
# （任意深度生效）。.env 精确匹配、不放宽为 .env*——会误伤 .env.example 类合法模板。
_COMPANION_JUNK = {
    "__pycache__", ".env", ".git", ".gitignore", "node_modules",
    ".pytest_cache", ".tmp-events-test", "tests", "coverage", "htmlcov",
}
_COMPANION_JUNK_SUFFIXES = (".pyc", ".pyo", ".log")


def iter_package_files(skill_dir: Path | str | None) -> list[tuple[str, Path]]:
    """递归枚举技能目录的**包文件集**（T-280 共享真相；materialize 与包通道同用）。

    语义（钉死，调用侧勿二次过滤、勿改口径）：
    - 递归任意深度，排除 junk 名（:data:`_COMPANION_JUNK`）与 junk 后缀
      （``.pyc`` / ``.pyo`` / ``.log``）；``SKILL.md`` **属于**包文件集
      （其字节来源由调用方决定：materialize 另行按原文件字节写盘）；
    - **符号链接一律排除**（含指向目录的链接，不跟随、不打包）——防经链接逃逸出
      技能目录（安全动机）。行为变更声明：materialize 旧实现对链接为解引用复制，
      T-280 起统一为「排除 + WARNING」（生产全量扫描链接成员 = 0，影响面为零）；
    - 只产出**文件**（空目录不入包）；
    - 返回 ``[(relpath, 源路径)]``：relpath 相对技能根、以 ``/`` 分隔
      （如 ``scripts/x.py``），按每层名字序稳定排列；目录不可读等 OSError 逐项
      WARNING 跳过（不中断整包）。

    Args:
        skill_dir: 技能根目录；缺失/非法直接返回空列表（不抛异常）。

    Returns:
        包文件集（空列表 = 仅 SKILL.md 的单文件包）。
    """
    out: list[tuple[str, Path]] = []
    root = Path(skill_dir) if skill_dir else None
    if root is None or not root.is_dir():
        return out

    def _walk(d: Path, prefix: str) -> None:
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name)
        except OSError as e:
            logger.warning("skill package: 目录不可读已跳过 %s: %s", prefix or ".", e)
            return
        for entry in entries:
            rel = f"{prefix}{entry.name}"
            if entry.name in _COMPANION_JUNK or entry.name.endswith(_COMPANION_JUNK_SUFFIXES):
                continue
            if entry.is_symlink():
                logger.warning("skill package: 符号链接已排除（防目录逃逸）: %s", rel)
                continue
            try:
                if entry.is_dir():
                    _walk(entry, rel + "/")
                elif entry.is_file():
                    out.append((rel, entry))
            except OSError as e:  # 竞态/权限：逐项跳过，不中断整包
                logger.warning("skill package: 条目不可读已跳过 %s: %s", rel, e)

    _walk(root, "")
    return out


def _copy_skill_companions(src_dir: Path, target_dir: Path) -> list[str]:
    """把技能源目录随附文件拷到物化目标（T-280 起走 ``iter_package_files`` 单一真相）。

    返回形状**保持不变**（tests/test_operations_skills.py 形状断言依赖）：
    顶层条目名清单，目录带 ``/`` 后缀、按名排序；``SKILL.md`` 不入列
    （它由 materialize 按原文件字节单独写盘）；空目录（无包文件）不入列。
    """
    tops: set[str] = set()
    for rel, src in iter_package_files(src_dir):
        if rel == "SKILL.md":
            continue
        head, _, tail = rel.partition("/")
        tops.add(f"{head}/" if tail else head)
        dest = target_dir / rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                # 目录模式位随源（copy2 只保文件模式；旧 copytree 语义等价）
                shutil.copystat(src.parent, dest.parent)
            except OSError:
                pass
            shutil.copy2(src, dest)
        except OSError as e:
            logger.warning("skill materialize companion skip %s: %s", rel, e)
    return sorted(tops)


# ---------- B0（2.1）：SKILL.md 字节来源与包成员装载（材料化 / 组包共用） ----------

#: SKILL.md 默认权限位（0o644）；落盘 chmod 与 tar 成员 mode 都取它做兜底
DEFAULT_RAW_MODE = 0o644
#: 可信原始字节的 raw_source 取值——只有「真原字节」才允许优先于文件/正文
_TRUSTED_RAW_SOURCES = frozenset({"file", "drift"})


def _skill_md_source(rec: SkillRecord) -> tuple[bytes, int, Path | None]:
    """技能 SKILL.md 的**字节来源**（材料化与组包共用，顺序钉死）：

    1. ``raw_md``（库里存的 SKILL.md 完整原字节，``raw_source ∈ {file, drift}``）
       —— 单一真相，**不依赖文件树**；同名文件仍在且字节一致时顺带标注
       ``source_path``（包通道流式组包可少驻留一份内存）；
    2. ``origin_path`` 原文件字节（迁移期兜底：老行 raw_md 还是 NULL 时用）；
    3. ``content`` 正文编码（最后兜底：源文件缺失 / wiki 源 / 内置协议技能）。

    ⚠️ 刻意**不**用 ``raw_source='reconstructed'`` 的 raw_md 做字节源：那是「由列重建」
    的派生渲染（frontmatter 键序、空行都可能与原文不同），拿它落盘/组包会让
    「库内正文 → 落盘字节」凭空变形；此时正文本身就是等价真身。

    Returns:
        ``(字节, 权限位 & 0o777, 盘上源路径或 None)``
    """
    mode = int(getattr(rec, "raw_mode", 0) or 0) & 0o777 or DEFAULT_RAW_MODE
    raw = getattr(rec, "raw_md", b"") or b""
    source = str(getattr(rec, "raw_source", "") or "")
    origin = str(getattr(rec, "origin_path", "") or "")
    origin_path = Path(origin) if origin else None
    origin_bytes: bytes | None = None
    if origin_path is not None:
        try:
            if origin_path.is_file():
                origin_bytes = origin_path.read_bytes()
        except OSError as e:
            logger.warning("skill raw: origin_path 不可读已跳过 %s: %s", origin, e)
    if raw and source in _TRUSTED_RAW_SOURCES:
        same_as_disk = origin_bytes is not None and origin_bytes == raw
        return bytes(raw), mode, (origin_path if same_as_disk else None)
    if origin_bytes is not None:
        return origin_bytes, mode, origin_path
    return (rec.content or "").encode("utf-8"), mode, None


def _package_member_sources(
    rec: SkillRecord, skills_conn: sqlite3.Connection | None
) -> list[dict[str, Any]]:
    """附属文件成员（**不含** SKILL.md）：库内 ``skill_files`` 优先，缺行回退扫盘。

    返回 ``[{path, data|None, mode, source_path|None}]``：
    - 库内有行 → ``data`` 就地为字节（组包/落盘都不再碰文件树）；
    - 库内无行（迁移期 / 非库路径调用）→ 走 ``iter_package_files`` 扫盘，
      ``data=None`` + ``source_path``（保持 T-281「盘上成员只留路径」的流式口径）。

    ``SKILL.md`` 一律剔除：它的字节由 :func:`_skill_md_source` 负责，避免附属表里
    偶发的同名行覆盖真正文。
    """
    out: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    if skills_conn is not None:
        try:
            from sgme.data import skill_package_dao

            rows = skill_package_dao.iter_files(skills_conn, rec.name)
        except Exception as e:  # 老库无 skill_files 表 → 回退扫盘（不判死读路径）
            logger.info("技能附属文件读取失败（回退扫盘）: name=%s err=%s", rec.name, e)
            rows = []
    for row in rows:
        rel = str(row.get("path") or "")
        if not rel or rel == "SKILL.md":
            continue
        data = row.get("content")
        if isinstance(data, str):
            data = data.encode("utf-8")
        out.append(
            {
                "path": rel,
                "data": bytes(data or b""),
                "mode": int(row.get("mode") or 0) & 0o777 or DEFAULT_RAW_MODE,
                "source_path": None,
            }
        )
    if out:
        return out
    src_dir = _record_src_dir(rec)
    if src_dir is None:
        return out
    for rel, path in iter_package_files(src_dir):
        if rel == "SKILL.md":
            continue
        try:
            mode = path.stat().st_mode & 0o777 or DEFAULT_RAW_MODE
        except OSError as e:
            logger.warning("skill package: 成员属性不可读已跳过 %s: %s", rel, e)
            continue
        out.append({"path": rel, "data": None, "mode": mode, "source_path": path})
    return out


def _record_src_dir(rec: SkillRecord) -> Path | None:
    """记录对应的技能**目录**（origin_path 的父目录）；文件不在或无 origin 返回 None。"""
    origin = str(getattr(rec, "origin_path", "") or "")
    if not origin:
        return None
    p = Path(origin)
    try:
        return p.parent if p.is_file() else None
    except OSError:
        return None


def _write_companions(
    rec: SkillRecord,
    skills_conn: sqlite3.Connection | None,
    target_dir: Path,
) -> list[str]:
    """把附属文件按 ``mode`` 落盘（库优先、盘回退），返回顶层条目名清单。

    返回形状与 :func:`_copy_skill_companions` 一致（目录带 ``/``、按名排序），
    materialize 的 ``companions`` 字段契约不变。
    """
    tops: set[str] = set()
    for member in _package_member_sources(rec, skills_conn):
        rel = member["path"]
        head, _, tail = rel.partition("/")
        dest = target_dir / rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = member["data"]
            if data is None and member["source_path"] is not None:
                data = Path(member["source_path"]).read_bytes()
            dest.write_bytes(bytes(data or b""))
            try:
                os.chmod(dest, int(member["mode"]) & 0o777 or DEFAULT_RAW_MODE)
            except OSError as e:  # Windows 语义缺失不得让落盘失败
                logger.info("附属文件 chmod 跳过 %s: %s", rel, e)
        except OSError as e:
            logger.warning("skill materialize companion skip %s: %s", rel, e)
            continue
        tops.add(f"{head}/" if tail else head)
    return sorted(tops)


# ---------- T-232：跨机物化语义（服务端落盘侧判别） ----------

# Windows 盘符形态：单字母 + 冒号 + 斜杠（X:/ 或 X:\）或裸盘符（X:），大小写不敏感
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:([\\/]|$)")


def _server_os() -> str:
    """服务端 OS 判别（封装 ``os.name``，单测可 monkeypatch 模拟 Linux 服务端）。"""
    return os.name


def _looks_like_windows_drive_path(s: str | None) -> bool:
    """dest_dir 是否形如 Windows 盘符路径：``X:/``、``X:\\`` 或裸 ``X:``（大小写不敏感）。

    跨机场景：Windows 侧 agent 把本机盘符路径传给 Linux 服务端，服务端按相对路径
    在容器内重建 ``C:/…`` 目录树——调用方拿不到产物却收到成功（T-232 假成功根因）。
    """
    if not isinstance(s, str):
        return False
    return bool(_WINDOWS_DRIVE_RE.match(s.strip()))


def _materialize_roots_from_cfg(cfg: dict[str, Any] | None) -> list[str]:
    """读取服务端物化白名单 ``skills.materialize_roots``（T-462）。

    - 缺省 / 空列表 = **deny**：未配置时拒绝一切物化落盘（服务端强制白名单）；
    - 配置非法（非列表 / 含非字符串 / 空串）→ InvalidArgs，不做静默降级。

    与调用方 ``allowed_roots`` 的关系：服务端白名单是**必要条件**，调用方声明的
    白名单只能进一步收窄（取交集）——调用方省略或传 ``["/"]`` 都不能放宽。
    """
    section = (cfg or {}).get("skills")
    if not isinstance(section, dict):
        return []
    roots = section.get("materialize_roots") or []
    if not isinstance(roots, (list, tuple)) or not all(
        isinstance(r, str) and r.strip() for r in roots
    ):
        raise InvalidArgs(
            "skills.materialize_roots 配置非法：必须为绝对路径字符串列表 "
            "（缺省空列表 = 拒绝一切物化）"
        )
    return [r.strip() for r in roots]


def _path_within(path: Path, roots: list[Path]) -> bool:
    """``path`` 是否等于 ``roots`` 之一或位于其下（均已 resolve，防 .. / 符号链接逃逸）。"""
    return any(path == root or root in path.parents for root in roots)


def materialize(
    cfg: dict[str, Any],
    wiki_conn: sqlite3.Connection | None,
    *,
    name: str,
    dest_dir: str,
    allowed_roots: list[str] | tuple[str, ...] | None = None,
    skills_conn: sqlite3.Connection | None = None,
    mem_conn: sqlite3.Connection | None = None,
    task_ref: str | None = None,
    caller: str | None = None,
) -> OperationResult:
    """L3 物化：SKILL.md 原字节写盘 dest_dir/<name>/SKILL.md（不走 LLM 转写）。

    - **服务端强制白名单（T-462）**：``skills.materialize_roots`` 必须配置且
      ``dest_dir`` 落在其一之内；**缺省空列表 = deny**。调用方 ``allowed_roots``
      只能进一步收窄（两者取交集），省略或传 ``["/"]`` 都不能绕过服务端配置；
    - ``skills_conn`` 非 None 时**记录解析库优先**（技能身份/元数据与检索同源），
      未命中/传 None 回退扫盘；
    - **B0（2.1）字节来源顺序（库优先，不再依赖文件树）**：
      ``raw_md``（库内 SKILL.md 完整原字节）→ ``origin_path``（迁移期兜底）→
      ``content``（最后兜底）。落盘后按 ``raw_mode``（缺省 0o644）``chmod``——
      权限位只取 ``& 0o777``，Windows 侧缺失不构成失败；
    - **A2 分发（2026-09-28）**：附属文件一并落盘，**库内 ``skill_files`` 优先**
      （逐个按 ``mode`` 落盘，缺省 0o644），库内无行时回退技能目录拷贝；
      junk（__pycache__/.env/tests 等）跳过；
    - **跨机语义（T-232）**：落盘发生在**服务端文件系统**——dest_dir 与返回 path
      均为服务端视角，产物不会出现在调用方机器上（成功响应记 ``landing_side="server"``）；
      非 Windows 服务端收到 Windows 盘符 dest_dir → InvalidArgs（400 / MCP error），
      不再按相对路径在服务端造出 ``C:/…`` 目录树造成假成功——跨机取**完整包**请用
      HTTP 包通道 ``GET /v1/skills/{name}/package``（T-281，tar.gz + MANIFEST.sha256），
      或 ``skill_get`` 取技能正文在本地自行写盘；
    - 成功记遥测日志一条（name/sha/ts），供使用统计与排障；
    - dest_dir 必填且非空（InvalidArgs）。

    Raises:
        InvalidArgs: dest_dir 缺失 / 跨机盘符路径 / 服务端未配置
            ``skills.materialize_roots``（缺省 deny）/ 不在服务端白名单或调用方
            ``allowed_roots`` 内。
        返回 ``ERR_SKILL_RAW_DRIFT`` 失败：raw 指纹与派生缓存不一致（拒绝服务）。
    """
    import hashlib

    if not isinstance(dest_dir, str) or not dest_dir.strip():
        raise InvalidArgs("dest_dir 不能为空（物化目标目录必填）")
    if _server_os() != "nt" and _looks_like_windows_drive_path(dest_dir):
        raise InvalidArgs(
            "dest_dir 是 Windows 盘符路径（如 C:/…），但 SGME 服务端为 Linux/类 Unix 系统，"
            "无法解释该路径。"
            "物化落盘发生在服务端文件系统，产物不会出现在调用方机器上；"
            "跨机取完整包请用 HTTP 包通道 GET /v1/skills/{name}/package（tar.gz + MANIFEST.sha256），"
            "或 skill_get 取技能正文，在本地自行写盘。"
        )
    # T-462：服务端强制白名单（缺省 deny）。先于任何路径解析/落盘动作，
    # 防「调用方省略 allowed_roots 或传 ['/']」绕过。
    server_roots = _materialize_roots_from_cfg(cfg)
    if not server_roots:
        raise InvalidArgs(
            "服务端未配置 skills.materialize_roots，已拒绝物化落盘（缺省 deny）。"
            "请在服务端配置允许落盘的根目录（绝对路径）后重试；跨机取技能请用 "
            "GET /v1/skills/{name}/package 下载完整包，或 skill_get 取正文自行写盘。"
        )
    resolved_dest = Path(dest_dir.strip()).resolve()
    server_resolved = [Path(r).expanduser().resolve() for r in server_roots]
    if not _path_within(resolved_dest, server_resolved):
        raise InvalidArgs(
            "dest_dir 不在服务端允许落盘的根目录内（skills.materialize_roots；"
            "resolve 后判前缀，防 .. 与符号链接逃逸）"
        )

    if allowed_roots is not None:
        # 调用方白名单（catalog 审核整改 2026-10，PR #143917）：只能**收窄**服务端
        # 白名单（T-462）；服务端 materialize_roots 才是强制防线。
        if not isinstance(allowed_roots, (list, tuple)) or not allowed_roots:
            raise InvalidArgs("allowed_roots 必须是非空路径列表（或省略以仅用服务端白名单）")
        allowed_resolved = [Path(str(r)).resolve() for r in allowed_roots]
        caller_resolved: list[Path] | None = allowed_resolved
        if not _path_within(resolved_dest, allowed_resolved):
            raise InvalidArgs(
                "dest_dir 不在调用方声明的 allowed_roots 白名单内；"
                "（服务端已另有 skills.materialize_roots 强制白名单）"
            )
    else:
        caller_resolved = None
    try:
        rec = _resolve_record(cfg, wiki_conn, name, skills_conn)
    except SkillRawDriftError as err:  # B0：指纹不一致 → 拒绝服务
        return raw_drift_result(err)
    if rec is None:
        return not_found(name)

    data_bytes, raw_mode, _src = _skill_md_source(rec)

    sha256 = hashlib.sha256(data_bytes).hexdigest()
    target_dir = Path(dest_dir.strip()) / rec.name
    # T-462 纵深防御：dest_dir 与技能名拼接后再次判前缀（防技能名/符号链接逃逸）。
    target_resolved = target_dir.resolve()
    if not _path_within(target_resolved, server_resolved) or (
        caller_resolved is not None and not _path_within(target_resolved, caller_resolved)
    ):
        raise InvalidArgs("dest_dir 与技能名拼接后逃逸出白名单，已拒绝落盘")
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "SKILL.md"
    target.write_bytes(data_bytes)
    try:
        os.chmod(target, int(raw_mode) & 0o777 or DEFAULT_RAW_MODE)
    except OSError as e:  # 权限位不可设（Windows/特殊挂载）不得让物化失败
        logger.info("skill materialize chmod 跳过 %s: %s", target, e)

    companion = _write_companions(rec, skills_conn, target_dir)

    # 遥测：一条 info（使用统计的原始素材，M3 写侧消费）
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    logger.info("skill materialize: name=%s sha=%s ts=%s dest=%s", rec.name, sha256[:12], ts, target)

    # D21-39：物化成功即记账（字节已按库内原字节落盘；锚点由 helper 取 raw_sha256）
    _record_skill_use(
        mem_conn, skills_conn, rec.name, task_ref=task_ref, caller=caller
    )
    return OperationResult.succeed({
        "name": rec.name,
        "path": str(target),
        "sha256": sha256,
        "companions": companion,
        # B0：落盘时复原的权限位（POSIX；Windows 侧忽略）
        "mode": int(raw_mode) & 0o777 or DEFAULT_RAW_MODE,
        # T-232：落盘侧标注——产物在服务端文件系统（跨机调用方本机拿不到）
        "landing_side": "server",
    })


# ---------- T-281：跨机包通道（完整包枚举 + 单文件读；入口层只做组包/流式） ----------

#: 归档根清单名（与 ``<name>/`` 平级；**不收录自身**）
MANIFEST_NAME = "MANIFEST.sha256"

#: 包通道容量配额默认值（``skills.package_quota.*`` 可覆盖；与写侧 asset_quota **独立标定**）
DEFAULT_PACKAGE_MAX_FILE_BYTES = 2 * 1024 * 1024     # 单文件 2 MiB
DEFAULT_PACKAGE_MAX_TOTAL_BYTES = 8 * 1024 * 1024    # 整包合计 8 MiB
DEFAULT_PACKAGE_MAX_FILES = 512                      # 整包文件数 512


def _package_quota(cfg: dict | None) -> dict[str, int]:
    """包通道配额（``cfg.skills.package_quota``）；缺失/非法取默认（读侧不因此中断）。"""
    section = (cfg or {}).get("skills") or {}
    quota = section.get("package_quota") if isinstance(section, dict) else None
    quota = quota if isinstance(quota, dict) else {}

    def _int(key: str, default: int) -> int:
        try:
            return int(quota.get(key) or default)
        except (TypeError, ValueError):
            return default

    return {
        "max_file_bytes": _int("max_file_bytes", DEFAULT_PACKAGE_MAX_FILE_BYTES),
        "max_total_bytes": _int("max_total_bytes", DEFAULT_PACKAGE_MAX_TOTAL_BYTES),
        "max_files": _int("max_files", DEFAULT_PACKAGE_MAX_FILES),
    }


def _package_members(
    rec: SkillRecord, skills_conn: sqlite3.Connection | None = None
) -> list[dict[str, Any]]:
    """装载技能的**包成员**（与 materialize 单一真相：同源、同过滤、同回退口径）。

    - ``SKILL.md`` 字节走 :func:`_skill_md_source`：**库内 ``raw_md`` 优先** →
      ``origin_path``（迁移期兜底）→ 正文（最后兜底）；
    - 附属文件走 :func:`_package_member_sources`：**库内 ``skill_files`` 优先**
      （含 ``mode``，不再 ``path.stat()``）→ 库内无行时回退 ``iter_package_files``
      扫盘（junk 任意深度排除、链接排除）；
    - 成员列表**按 path 字节序排序**（与 ``_canonical_manifest`` 同口径）——归档
      成员序 == 清单行序，跨机校验不再因遍历序误报；
    - 逐成员算 sha256（canonical manifest 原料）；盘上成员字节不常驻（只留
      ``source_path``，由入口层组包时再读），库内成员字节就地携带（可复现组包）。

    Returns:
        ``[{"path", "sha256", "size", "mode", "source_path": Path|None, "data": bytes|None}]``
        —— ``data`` 在库内成员/SKILL.md/回退单文件包时有值；盘上附属成员为 None。
    """
    import hashlib

    def _entry(
        rel: str, data: bytes, mode: int, source_path: Path | None = None
    ) -> dict[str, Any]:
        return {
            "path": rel,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "mode": int(mode) & 0o777 or DEFAULT_RAW_MODE,
            "source_path": source_path,
            "data": data,
        }

    skill_bytes, skill_mode, skill_src = _skill_md_source(rec)
    members: list[dict[str, Any]] = [_entry("SKILL.md", skill_bytes, skill_mode, skill_src)]
    for member in _package_member_sources(rec, skills_conn):
        rel = member["path"]
        if rel == "SKILL.md":  # 防御：附属表里的同名行不得覆盖真正文
            continue
        data = member["data"]
        if data is None:
            src = member["source_path"]
            try:
                data = Path(src).read_bytes() if src is not None else b""
            except OSError as e:
                logger.warning("skill package: 成员不可读已跳过 %s: %s", rel, e)
                continue
            members.append(
                {**_entry(rel, data, member["mode"], Path(src) if src else None), "data": None}
            )
            continue
        members.append(_entry(rel, bytes(data), member["mode"]))
    members.sort(key=lambda m: str(m["path"]).encode("utf-8"))
    return members


def _canonical_manifest(members: list[dict[str, Any]]) -> str:
    """canonical manifest 文本（T-281 哈希口径钉死）。

    - 每行 ``<sha256 十六进制><两个空格><relpath>\\n``；
    - relpath **相对技能根**（行内不含 ``<name>/`` 前缀——归档成员名 = ``<name>/`` + relpath，
      客户端以技能根为基点校验）；
    - 按 relpath **字节序**（UTF-8）排序；UTF-8 编码；LF 换行；不收录 MANIFEST 自身。
    """
    rows = sorted(((m["path"], m["sha256"]) for m in members), key=lambda r: r[0].encode("utf-8"))
    return "".join(f"{sha}  {path}\n" for path, sha in rows)


def package_skill(
    cfg: dict[str, Any],
    wiki_conn: sqlite3.Connection | None,
    *,
    name: str,
    skills_conn: sqlite3.Connection | None = None,
    mem_conn: sqlite3.Connection | None = None,
    task_ref: str | None = None,
    caller: str | None = None,
) -> OperationResult:
    """跨机**完整包**（T-281）：枚举包文件集 → 逐文件 sha256 → canonical manifest。

    - ``skills_conn`` 非 None 时**记录解析库优先**（未命中/传 None 回退扫盘）；
    - **B0（2.1）成员来源全部库优先**：``SKILL.md`` 取库内 ``raw_md``（迁移期回退
      ``origin_path``，最后回退正文），附属文件取 ``skill_files``（含 ``mode``）；
      库内无行时才回退扫盘 —— 删不删 ``/app/cache/skills`` 都能组包；
    - 成员列表按 path **字节序**排序（== MANIFEST 行序），同一技能两次组包字节一致；
    - 聚合哈希 = canonical manifest 文本（UTF-8）的 sha256；文件数 = 清单行数
      （= ``<name>/`` 下文件数，不含 MANIFEST 自身）；
    - 容量：``skills.package_quota.*`` 单文件 / 整包 / 文件数三维（**独立于**写侧
      asset_quota，勿沿用写侧同值）；超限 → InvalidArgs（入口层 400）+ WARNING；
    - 返回 data 供入口层组包（``members`` 带 source_path/data，**先枚举算哈希再开流**）：
      ``{name, sha256, count, bytes, manifest, members}``。

    Raises:
        InvalidArgs: 配额超限。
        返回 ``ERR_SKILL_RAW_DRIFT`` 失败：raw 指纹与派生缓存不一致（拒绝服务）。
    """
    import hashlib

    try:
        rec = _resolve_record_with_builtin(cfg, wiki_conn, name, skills_conn)
    except SkillRawDriftError as err:  # B0：指纹不一致 → 拒绝服务
        return raw_drift_result(err)
    if rec is None:
        return not_found(name)

    members = _package_members(rec, skills_conn)
    quota = _package_quota(cfg)
    total = sum(int(m["size"]) for m in members)
    if quota["max_files"] and len(members) > quota["max_files"]:
        raise InvalidArgs(
            f"技能包文件数超限：{len(members)} > {quota['max_files']}"
            "（配置项 skills.package_quota.max_files）"
        )
    for m in members:
        if quota["max_file_bytes"] and int(m["size"]) > quota["max_file_bytes"]:
            raise InvalidArgs(
                f"技能包单文件超限：{m['path']} {m['size']} 字节 > {quota['max_file_bytes']} 字节"
                "（配置项 skills.package_quota.max_file_bytes）"
            )
    if quota["max_total_bytes"] and total > quota["max_total_bytes"]:
        raise InvalidArgs(
            f"技能包总量超限：{total} 字节 > {quota['max_total_bytes']} 字节"
            "（配置项 skills.package_quota.max_total_bytes）"
        )

    manifest = _canonical_manifest(members)
    aggregate = hashlib.sha256(manifest.encode("utf-8")).hexdigest()
    logger.info(
        "skill package: name=%s sha=%s files=%d bytes=%d",
        rec.name, aggregate[:12], len(members), total,
    )
    # D21-39：组包成功即记账（跨机取完整包也是「使用」；锚点由 helper 取 raw_sha256）
    _record_skill_use(
        mem_conn, skills_conn, rec.name, task_ref=task_ref, caller=caller
    )
    return OperationResult.succeed(
        {
            "name": rec.name,
            "sha256": aggregate,
            "count": len(members),
            "bytes": total,
            "manifest": manifest,
            "members": members,
        }
    )


def _normalize_member_relpath(relpath: str) -> str:
    """包成员路径归一内核（对齐 ``skills.store._validate_asset_relpath``，**去写侧首段白名单**）。

    - 必须相对：禁绝对路径与盘符（``/…``、``X:…``）；反斜杠归一为正斜杠；剥两侧空白；
    - 禁 ``..``（防路径穿越）；空段与 ``.`` 段归一丢弃；
    - **不套首段白名单**（读宽写严：``install.py`` / ``locales/**`` / ``package/**`` 等
      顶层成员是合法包成员，写侧三目录白名单会误拒）；
    - 读侧安全由**成员命中制**承担（必须命中 ``iter_package_files`` 的包文件集）。

    Raises:
        ValueError: 形态非法（调用方转 InvalidArgs → 400）。
    """
    raw = str(relpath or "").strip().replace("\\", "/")
    if not raw:
        raise ValueError("包成员路径不能为空")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError(f"包成员路径必须是相对路径: {relpath!r}")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts:
        raise ValueError(f"包成员路径非法: {relpath!r}")
    if ".." in parts:
        raise ValueError(f"包成员路径不得包含 ..（防路径穿越）: {relpath!r}")
    return "/".join(parts)


def read_skill_file(
    cfg: dict[str, Any],
    wiki_conn: sqlite3.Connection | None,
    *,
    name: str,
    relpath: str,
    skills_conn: sqlite3.Connection | None = None,
) -> OperationResult:
    """跨机**单文件读**（T-281）：返回包成员的**原始字节** + sha256（字节保真，不走转写）。

    - 校验 = 归一内核（``_normalize_member_relpath``）+ **成员命中制**：relpath 必须命中
      包文件集——junk（__pycache__/.env/…）、符号链接、不存在的成员一律 NOT_FOUND（404）；
      形态非法（绝对 / 盘符 / ``..``）→ InvalidArgs（400）；
    - ``skills_conn`` 非 None 时**记录库优先**（与 get/package 同源，B0 起成员字节也从库取）；
      不传（旧签名）→ 扫盘路径不变；
    - 状态码语义（入口层）：技能不存在 404 / 成员不存在 404 / 形态非法 400；
    - 本操作**不套整包配额**（单文件读是精确取用面，配额在 ``package_skill`` 把关）。

    Returns:
        raw 指纹与派生缓存不一致时返回 ``ERR_SKILL_RAW_DRIFT`` 失败（拒绝服务）。
    """
    import hashlib

    try:
        if skills_conn is not None:
            rec = _resolve_record_with_builtin(cfg, wiki_conn, name, skills_conn)
        else:
            rec = _find_record_with_builtin(_load_records(cfg, wiki_conn), name)
    except SkillRawDriftError as err:  # B0：指纹不一致 → 拒绝服务
        return raw_drift_result(err)
    if rec is None:
        return not_found(name)
    try:
        rel = _normalize_member_relpath(relpath)
    except ValueError as e:
        raise InvalidArgs(str(e)) from e

    hit = next((m for m in _package_members(rec, skills_conn) if m["path"] == rel), None)
    if hit is None:
        return OperationResult.fail(
            ERR_NOT_FOUND,
            f"包成员不存在: {rel}（技能 {rec.name} 在；完整包清单见 "
            f"GET /v1/skills/{rec.name}/package 的 MANIFEST.sha256）",
        )
    data = hit["data"]
    if data is None and hit["source_path"] is not None:
        try:
            data = hit["source_path"].read_bytes()
        except OSError as e:
            return OperationResult.fail(ERR_NOT_FOUND, f"包成员读取失败: {rel}（{e}）")
    body: bytes = data or b""
    return OperationResult.succeed(
        {
            "name": rec.name,
            "path": rel,
            "size": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "content": body,
            "source": "disk" if hit["source_path"] is not None else "index",
        }
    )


def search_skills(
    query: str,
    cfg: dict[str, Any],
    wiki_conn: sqlite3.Connection | None,
    limit: int = 10,
    skills_conn: sqlite3.Connection | None = None,
) -> list[dict]:
    """技能检索：BM25 打分 + 向量余弦融合（0.6/0.4 加权和）→ [{name, score, source}]。

    - 向量不可达（未配置/网络失败）自动降级纯 BM25（_query_embedding_safe 吞异常）；
    - 本函数为统一搜索 skills 层与 MCP skill_search 的共用实现，**返回裸 list**
      （非 OperationResult：调用方在层内做容错隔离）；
    - 空 query 返回空列表（对齐 memory 层空 query 不报错语义）。

    T-112 双写过渡：``skills_conn`` 非 None 时优先走**库内检索**
    （FTS5 持久化索引 + skill_vectors 持久化向量 + 停用词过滤 + name 加权），
    库不可用/异常时自动回退内存索引路径，行为与改造前一致。

    **库优先、盘回退**（2.0 全存库）：库有数据即库内检索，检索语料与
    ``skill_get``/``skill_digest`` 同源；零命中不回退扫盘——统一搜索每层每次
    都要跑，miss 就全量扫 source_dirs 会把 /v1/search 拖成 IO 放大（库就绪后
    库即权威，未入库的技能由写后同步负责补）。库不可读/空库（冷启动）才扫盘。
    """
    if not isinstance(query, str) or not query.strip() or limit <= 0:
        return []
    # 库有数据才走库（空库=冷启动未同步，走内存索引避免返回空结果）
    if _db_ready(skills_conn):
        try:
            return search_skills_db(query, skills_conn, cfg, limit=limit)
        except Exception as e:  # 容错隔离：库路径异常不拖垮检索
            logger.warning("技能库内检索失败，回退内存索引: %s", e)
    records = _load_records(cfg, wiki_conn)
    if not records:
        return []
    bm25 = SkillsBm25(records).score(query)
    try:
        vec = _query_embedding_safe(query.strip(), records, cfg)
    except Exception as e:  # 容错隔离：向量路任何异常都不拖累 BM25 主路
        logger.info("skills 向量路异常降级（BM25 单路）: %s", e)
        vec = {}
    fused = _fuse_scores(bm25, vec)
    # name 直达（T-215）：查询=技能名时钉满分
    fused = _pin_exact_name(query, fused, [r.name for r in records])
    # 融合路径标记：向量路有贡献（任一命中与 BM25 命中交集非空）→ skills_rrf，
    # 否则视为纯 BM25 → skills_bm25
    routes = ["skills_rrf"] if (vec and set(fused) & set(vec)) else ["skills_bm25"]
    ranked = sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    by_name = {r.name: r for r in records}
    return [
        {
            "name": n,
            "score": round(s, 6),
            "source": by_name[n].source,
            "description": by_name[n].description,
            "category": by_name[n].category,
            "_routes": routes,
        }
        for n, s in ranked
        if n in by_name
    ]

# ---------------------------------------------------------------------------
# 冷启动包（T-106 M5）：新 agent 一次拉取即刻可用——仅注入技能检索协议 1 个 +
# 操作手册（全量技能不预载，hotset 恒空）


def cold_start(
    cfg: dict[str, Any],
    wiki_conn: sqlite3.Connection | None,
) -> OperationResult:
    """冷启动包：GET /v1/skills/coldstart 的业务实现（设计 §三「冷启动包」）。

    渐进式披露范式（2026-08-28 定稿）：coldstart **只注入 1 个技能**——技能检索协议
    （``sgme/skills/protocol/SKILL.md``），教 agent 用 SGME 的 ``skill_search`` 按需检索、
    挑合适的技能再 ``skill_get`` 注入上下文。全量 403 技能**不预载**，由 agent 运行时检索，
    既不占上下文、也无需维护热层。

    返回三件套：
    - index：仅含协议 skill 的索引（name/description/tags/category/pattern）
    - hotset：恒定空（单协议范式下无热集；按需检索取代热常驻）
    - manual：SGME 操作手册页（wiki 检索标题含「SGME操作手册」或 tags 含 onboarding；
      找不到返回 None，不阻塞——agent 仍可按 MCP onboarding 工具指引使用）
    """
    from pathlib import Path as _Path

    from sgme.data import wiki_dao
    from sgme.skills.indexer import _record_from_meta, parse_skill_md, validate_name

    if not (cfg.get("skills") or {}).get("enabled", False):
        raise InvalidArgs("skills 模块未启用（skills.enabled=false）")

    # 单一注入：技能检索协议 skill（内置源，随 sgme 包进镜像，不被 hub 同步覆盖）
    proto_path = _Path(__file__).resolve().parent.parent / "skills" / "protocol" / "SKILL.md"
    items: list[dict] = []
    if proto_path.is_file():
        text = proto_path.read_text(encoding="utf-8")
        parsed = parse_skill_md(text)
        name = validate_name(str(parsed["meta"].get("name") or proto_path.parent.name))
        rec = _record_from_meta(name, parsed["meta"], parsed["body"], "builtin", str(proto_path))
        items = [{
            "name": rec.name,
            "description": rec.description,
            "category": rec.category,
            "tags": list(rec.tags),
            "pattern": rec.pattern,
            "content": rec.content,
        }]
    else:
        logger.warning("cold_start: 协议 skill 缺失（%s），coldstart 将为空", proto_path)

    hotset: list[dict] = []

    manual: dict | None = None
    if wiki_conn is not None:
        try:
            pages = wiki_dao.list_pages(wiki_conn, limit=500)
        except Exception:
            pages = []
        hit = next((
            p for p in pages
            if ("onboarding" in (p.get("tags") or [])
                or "sgme操作手册" in str(p.get("title", "")).replace(" ", "").lower())
        ), None)
        if hit is not None:
            full = wiki_dao.get_page(wiki_conn, hit["page_id"]) or {}
            manual = {
                "page_id": full.get("page_id"),
                "title": full.get("title"),
                "content": full.get("content"),
            }

    return OperationResult.succeed(
        {
            "index": {"items": items, "total": len(items)},
            "hotset": hotset,
            "manual": manual,
        }
    )


# ---------- T-112：skills.db 同步与库内检索 ----------


def _record_to_dict(rec: SkillRecord | dict) -> dict:
    """SkillRecord（或等价字典）→ 库写入字典（tags/uses 原样，由 dao 序列化）。

    同时兼容 dataclass 与 dict：同步源既可能来自 indexer 的 SkillRecord，
    也可能来自测试/离线脚本构造的普通字典。
    B0（2.1）：带货 ``raw_md`` / ``raw_mode`` / ``raw_source``——DAO 是唯一写入方，
    只写 raw_md（content 由它投影）；记录没带原字节时 DAO 按正文重建并标
    ``reconstructed``。
    """
    if isinstance(rec, dict):
        get = lambda k, d="": rec.get(k, d)  # noqa: E731
        # T-402：强/弱依赖标记（dict 形态键名 uses_strength）
        use_strengths = rec.get("use_strengths")
        if use_strengths is None:
            use_strengths = rec.get("uses_strength") or {}
    else:
        get = lambda k, d="": getattr(rec, k, d)  # noqa: E731
        use_strengths = getattr(rec, "use_strengths", {}) or {}
    return {
        "name": get("name"),
        "sha256": get("sha256") or "",
        "description": get("description") or "",
        "tags": list(get("tags", []) or []),
        "category": get("category") or None,
        "version": get("version") or None,
        "pattern": get("pattern") or None,
        "source": get("source") or None,
        "origin_path": get("origin_path") or None,
        "status": get("status") or "active",
        "content": get("content") or "",
        "uses": list(get("uses", []) or []),
        "uses_strength": dict(use_strengths or {}),
        # B0：raw 单一真相随写（缺原字节时 DAO 走重建路径）
        "raw_md": get("raw_md", b"") or b"",
        "raw_mode": get("raw_mode", 0o644) or 0o644,
        "raw_source": get("raw_source", "") or "",
    }


def _fts_drifted(skills_conn: sqlite3.Connection) -> bool:
    """逐行短语探测 skills_fts 索引是否缺行（T-217）。

    ⚠️ 两个不能用count(*)/integrity-check 的原因（探针实测，2026-09-29）：
    - FTS5 外部内容表的非 MATCH 查询（含 count(*)/SELECT rowid）**直接读
      content 表（skills 主表）**，恒等于主表行数——是天生的假检测器；
    - ``VALUES('integrity-check', rank=1)`` 能对账 content，但需要 SQLite
      >= 3.43（NAS Debian bookworm 为 3.40.1），跨部署环境不可依赖。

    故用逐行短语探测：技能名唯一 → 每行 name_seg 整段作为短语从**索引侧**
    MATCH，必须能命中本行 rowid；命中不了即该行从未进索引（列表有、检索无）。
    451 条毫秒级/条，全量探测亚秒级。
    """
    for r in skills_conn.execute("SELECT rowid, name, name_seg FROM skills").fetchall():
        seg = (r["name_seg"] or "").strip()
        if not seg:
            continue
        phrase = " ".join(f'"{t}"' for t in seg.split())
        hit = skills_conn.execute(
            "SELECT 1 FROM skills_fts WHERE skills_fts MATCH ? AND rowid=? LIMIT 1",
            (phrase, r["rowid"]),
        ).fetchone()
        if hit is None:
            logger.warning(
                "skills_fts 缺行：name=%r（rowid=%s 短语不可达）→ 判定索引脱节（T-217）",
                r["name"], r["rowid"],
            )
            return True
    return False


def _fts_repair(skills_conn: sqlite3.Connection, force: bool, check: bool) -> dict:
    """skills_fts 与主表脱节自检（T-217）。

    外部内容 FTS5 表的同步完全依赖触发器——任何绕过触发器的历史写入都会造成
    「列表有、按名取有、检索没有」，且 sha 判重的增量 sync 永远不会重写这些行
    （2026-09-29 NAS 实况：adapter-* 六条全部脱节）。检出即全量重建外部内容
    索引（connect_skills 的 B156 迁移同款手法，451 条毫秒级，非热路径）。

    Args:
        force: True 时无条件重建（运维兜底，跳过探测）。
        check: True 时逐行短语探测；False 跳过（写后同步快速路径——dao 是
            唯一写入方，触发器保证同步，无需每次写入都探测）。

    Returns:
        {"drift": 是否检出索引缺行, "rebuilt": 是否执行了重建}
    """
    has_fts = skills_conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='skills_fts'"
    ).fetchone()
    if not has_fts:
        return {"drift": False, "rebuilt": False}
    drift = _fts_drifted(skills_conn) if (check and not force) else False
    if not (force or drift):
        return {"drift": False, "rebuilt": False}
    if drift:
        logger.warning("skills_fts 索引缺行 → 全量重建外部内容索引（T-217）")
    skills_conn.execute("INSERT INTO skills_fts(skills_fts) VALUES('rebuild')")
    skills_conn.commit()
    return {"drift": drift, "rebuilt": True}


def sync_index(
    cfg: dict,
    skills_conn: sqlite3.Connection,
    wiki_conn: sqlite3.Connection | None = None,
    max_embed: int | None = 20,
    embed: bool = True,
    rebuild_fts: bool = False,
    fts_check: bool = False,
    strict_gate: bool = True,
) -> OperationResult:
    """把 source_dirs 的技能增量同步进 skills.db（T-112）。

    ``strict_gate``（2026-11-02 新增）：uses 门禁的失败策略。
    - True（默认）：任一技能违规 → **整批拒绝不写**，用于单技能写入口。
    - False：违规技能**单独剔除并告警**，其余照常写入，用于批量同步。
      理由：库/目录里只要有一条脏依赖（如 frontmatter 写了个不存在的技能名），
      整批拒绝会让技能库**彻底无法同步**——2026-11-02 实测踩到：
      ``sgme-adapter-development`` 的 ``uses: coding-workflow``（该技能不存在）
      让 534 个技能的全量同步全部失败，写侧只看到 200 + 日志 warning。
    

    增量判据为 **内容 sha256**（对称向量缓存的失效语义）：
    - insert/update 的技能重写主表（分词随写入计算，FTS 由触发器同步）
    - delete 的技能连向量与 uses 边一并清理
    - 向量只补缺失的，且受 ``max_embed`` 限批（首次 403 条约 13 分钟，
      不能放在请求线程里一次跑完；剩余交后台预热逐轮补齐）
    - 可选 FTS 缺行探测（T-217）：检出「主表有、索引无」即自动全量重建，
      不依赖触发器纪律——任何历史写入路径造成的脱节都会自愈
    - uses 门禁（T-402）：整批先校验（悬空/环/自引用/强依赖阻断），未通过
      **一行不写**；weak 依赖目标被删除只告警（边不写回）

    Args:
        max_embed: 本次最多新嵌入多少条；None=不限（离线/后台场景用）。
        embed: False 时只同步结构化数据（跳过向量嵌入；pending_embed 照实上报）。
        rebuild_fts: True 时无条件全量重建 FTS 索引（运维兜底，跳过探测）。
        fts_check: True 时逐行短语探测索引缺行（启动引导与 reindex 端点开启；
            写后同步快速路径保持 False，dao 触发器已保证写侧同步）。

    Returns:
        OperationResult.data = {inserted, updated, deleted, unchanged,
        embedded, pending_embed, total, fts_drift_detected, fts_rebuilt,
        uses_warnings}；uses 门禁不通过 → fail ERR_INVALID_ARGS，
        details.violations 带完整中文清单。
    """
    from sgme.data import skills_dao

    records = _load_records(cfg, wiki_conn)
    dicts = [_record_to_dict(r) for r in records]
    # ⚠️ name→record 全量映射必须在 uses 门禁剔除之前构建：下方 zip 按位置
    # 配对，门禁从 dicts 删行后其后配对整体错位一位（2026-12-30 预热死循环根因）
    by_name = {d["name"]: r for r, d in zip(records, dicts)}

    # 真源保护（2026-12-02 定案：skills.db 唯一真源）：引导源扫描为空 + 库非空 →
    # 绝不按「源里没有」删除——空引导源是引导源异常（配置丢失/目录不可达），
    # 不是真源清空指令。（2026-12-01 事故：source_dirs 空配置把 534 行删光。）
    if not dicts:
        db_count = len(skills_dao.list_all_sha(skills_conn))
        if db_count > 0:
            logger.warning(
                "技能引导源扫描为空但库内已有 %d 条——跳过删除（真源保护，"
                "skills.db 是唯一真源）", db_count,
            )
            return OperationResult.succeed(
                data={
                    "inserted": 0, "updated": 0, "deleted": 0,
                    "unchanged": db_count, "total": db_count,
                    "embedded": 0, "pending_embed": 0,
                    "source_empty": True,
                },
            )

    # T-402 uses 门禁：先校验整批，未通过则**一行不写**（不得先写后校验）。
    # 允许「A 依赖同批新写入的 B」；目标将被本次删除时 strong 阻断、weak 告警。
    from sgme.data.skill_gate import validate_records_uses

    gate_errors, gate_warnings = validate_records_uses(skills_conn, dicts)
    for w in gate_warnings:
        logger.warning("技能 uses 弱依赖告警: %s", w)
    if gate_errors:
        if strict_gate:
            return OperationResult.fail(
                ERR_INVALID_ARGS,
                f"uses 依赖门禁拒绝写入（{len(gate_errors)} 项）: " + "；".join(gate_errors),
                details={"violations": gate_errors, "warnings": gate_warnings},
            )
        # 批量容错：逐技能校验，把违规的**整条剔除**（连正文一起不写，避免
        # 「正文进了库但依赖是脏的」这种半截状态），其余继续同步。
        bad: set[str] = set()
        for rec in dicts:
            if validate_uses(skills_conn, rec["name"], rec.get("uses") or []):
                bad.add(rec["name"])
        if bad:
            logger.warning(
                "uses 门禁：批量同步跳过 %d 个违规技能（%s）；违规项：%s",
                len(bad), ",".join(sorted(bad)[:5]), "；".join(gate_errors[:3]),
            )
            dicts = [r for r in dicts if r["name"] not in bad]

    diff = skills_dao.diff_records(skills_conn, dicts)

    for name in diff["delete"]:
        skills_dao.delete_skill(skills_conn, name)

    touched = set(diff["insert"]) | set(diff["update"])
    deleted = set(diff["delete"])
    # 兼容 SkillRecord / dict 两种源（_record_name 与 _record_to_dict 同款双形态处理）
    # by_name 已在门禁剔除前构建（zip 位置配对，剔除后整体错位一位——
    # 2026-12-30 实锤：错位的 by_name 让 _embed_into_db 把前一个技能的 sha256
    # 写进当前技能的向量行，pending 永不下降 → 预热死循环把机器敲死）
    dicts_by_name = {d["name"]: d for d in dicts}
    # 先 upsert 全部主表行，再写 uses——同批新技能可被任意顺序引用
    for name in touched:
        rec_dict = dicts_by_name.get(name)
        if rec_dict is None:
            continue
        skills_dao.upsert_skill(skills_conn, rec_dict)
    for name in touched:
        rec_dict = dicts_by_name.get(name)
        if rec_dict is None:
            continue
        # weak 依赖的目标本次被删除时只告警：该边不再写回（保持库内无悬空边）
        effective_uses = [u for u in rec_dict["uses"] if u not in deleted]
        skills_dao.replace_uses(
            skills_conn,
            name,
            effective_uses,
            strengths=rec_dict.get("uses_strength"),
        )
    skills_conn.commit()

    # T-217：FTS 缺行探测自愈（含 rebuild_fts 强制重建），必须在 commit 之后
    fts_state = _fts_repair(skills_conn, force=rebuild_fts, check=fts_check)

    # ⚠️ 待补向量必须按**全表**算，不能只算本次 touched——否则第二次调用时
    # 所有技能都是 unchanged，todo 恒为空 → 后台预热第一轮就退出 →
    # 向量永远补不上（2026-08-29 部署实测踩到）。
    # T-217：pending_embed 与 embed 解耦——embed=False（reindex/写后同步快速路径）
    # 也照实上报待补数，否则运维看到的恒为假 0（排查报告 9.2 实测撞上）。
    # T-287（2026-10-16）：判据版本化——旧判据只查向量行存在性，内容更新后
    # 不重嵌（生产实测 190/541 滞后）。现按「无行 ‖ 内容指纹不符 ‖ 模型不符」
    # 判待重嵌；存量行指纹为 NULL（迁移产物）→ 自然判待嵌，欠账自动补完。
    state = skills_dao.vector_state(skills_conn)
    want_model = _vector_model_name(cfg)
    todo = sorted(
        r["name"]
        for r in dicts
        if _vector_needs_refresh(
            state.get(r["name"]), r.get("sha256") or "", want_model
        )
    )
    pending = len(todo)
    embedded = 0
    if embed and todo:
        if max_embed is not None and max_embed > 0:
            todo = todo[:max_embed]
        embedded = _embed_into_db(cfg, skills_conn, by_name, todo)

    return OperationResult.succeed(
        {
            "inserted": len(diff["insert"]),
            "updated": len(diff["update"]),
            "deleted": len(diff["delete"]),
            "unchanged": len(diff["unchanged"]),
            "embedded": embedded,
            "pending_embed": pending,
            "total": len(records),
            "fts_drift_detected": fts_state["drift"],
            "fts_rebuilt": fts_state["rebuilt"],
            "uses_warnings": gate_warnings,
        }
    )


def _vector_model_name(cfg: dict) -> str:
    """当前配置的向量模型名——同步判据与写入同源（防两处取值漂移）。"""
    from sgme.data.search import vector as vector_mod

    return ((cfg.get("search") or {}).get("vector") or {}).get(
        "model", vector_mod._DEFAULT_EMBED_MODEL
    )


def _vector_needs_refresh(
    state: tuple[str | None, str] | None, sha256: str, want_model: str
) -> bool:
    """向量是否需（重）嵌（T-287）：无行 ‖ 内容指纹不符 ‖ 模型不符。"""
    if state is None:
        return True
    row_sha, row_model = state
    return (row_sha or "") != sha256 or row_model != want_model


def _embed_into_db(
    cfg: dict,
    skills_conn: sqlite3.Connection,
    by_name: dict[str, SkillRecord],
    names: list[str],
) -> int:
    """把指定技能嵌入并写入 skill_vectors（分批，失败批跳过）。

    Returns:
        成功写入的条数。
    """
    from sgme.data.search import vector as vector_mod
    from sgme.skills.vectors import embed_texts

    rec_dicts = {n: _record_to_dict(by_name[n]) for n in names}
    texts = [(rec_dicts[n]["content"] or "")[:2000] for n in names]
    try:
        embs = embed_texts(texts, cfg)
    except Exception as e:  # 容错：向量路失败不影响结构化同步
        logger.warning("技能向量嵌入失败（本次同步跳过向量）: %s", e)
        return 0

    model = _vector_model_name(cfg)
    items: list[tuple[str, list[float]]] = []
    for i, name in enumerate(names):
        vec = embs.get(str(i))
        if vec:
            items.append((name, vec))
    if not items:
        return 0
    # T-287：随写内容指纹——版本化判据的比对锚点
    shas = {n: (rec_dicts[n].get("sha256") or "") for n in names}
    return vector_mod.upsert_skill_vectors(
        skills_conn, items, model=model, content_shas=shas
    )


def reindex_after_write(
    cfg: dict,
    skills_conn: sqlite3.Connection | None,
    wiki_conn: sqlite3.Connection | None = None,
) -> OperationResult:
    """写后同步 skills.db（T-215 收口）：让 skill_put 立刻可被 list/search 看见。

    背景：list/search 在库有数据时走 skills.db；此前写侧只落盘 →
    新技能「skill_get 能读、skill_search 搜不到」。写后增量 sync（sha256 判重，
    默认不嵌向量，避免写请求被 embedding 拖死；向量交启动预热/后台补）。

    skills_conn 为 None 时跳过（内存索引路径无需库同步）。
    """
    if skills_conn is None:
        return OperationResult.succeed({"skipped": True, "reason": "no skills_conn"})
    return sync_index(cfg, skills_conn, wiki_conn, max_embed=0, embed=False, strict_gate=False)


def _db_ready(skills_conn: sqlite3.Connection | None) -> bool:
    """skills.db 是否已有数据（冷启动空窗期判据）。

    ⚠️ 必要性：容器重启后库文件可能是新建的空库，而同步在**后台线程**跑
    （首次结构化同步 1-3 秒，向量预热更久）。若此时读侧直接走库，
    L0 列表与检索会**返回空**——用户看到「技能库空了」。故库内无数据时
    一律回退内存索引（内存索引每次现扫，立即可用）。
    """
    if skills_conn is None:
        return False
    try:
        from sgme.data import skills_dao

        return skills_dao.count_skills(skills_conn) > 0
    except Exception:
        return False


def search_skills_db(
    query: str,
    skills_conn: sqlite3.Connection,
    cfg: dict,
    limit: int = 10,
    category: str | None = None,
) -> list[dict]:
    """库内技能检索：FTS5 BM25（加权 + 停用词）∪ 向量余弦，0.6/0.4 融合。

    与内存版 ``search_skills`` 的差别（T-112 的收益所在）：
    - 全文索引**持久化**（重启不重建），且支持 ``category`` 结构化过滤；
    - 向量**持久化**在 skill_vectors（sqlite-vec 加速 + numpy 降级）；
    - BM25 对技能名列加权 10×，并对查询做停用词过滤（长句不再被虚词稀释）。

    Returns:
        [{name, score, source, description, category, _routes}]（按融合分降序）
    """
    from sgme.data import skills_dao
    from sgme.data.search import vector as vector_mod
    from sgme.skills.vectors import embed_texts

    if not isinstance(query, str) or not query.strip() or limit <= 0:
        return []

    # 路 1：FTS5 BM25。⚠️ bm25() 返回**负值、越小越相关**（fts_search 按 score ASC
    # 排序取最相关在前）——必须先取反变成「越大越相关」再 min-max，否则最优匹配
    # 归一成 0 分、整条库路径排序反转（T-217 根因：NAS adapter-*「列表有、检索无」
    # 的实锤成因；单技能命中/精确名钉顶场景长期掩蔽）。
    fts_hits = skills_dao.fts_search(skills_conn, query, limit=limit * 3, category=category)
    bm25_raw = {h["name"]: -h["score"] for h in fts_hits}
    bm25 = _normalize_minmax(bm25_raw)

    # 路 2：向量余弦（查询串单独 embed，1 条不触发分批）
    vec: dict[str, float] = {}
    try:
        qv_list = embed_texts([query[:2000]], cfg)
        qv = qv_list.get("0")
        if qv:
            rows = vector_mod.skill_vector_search(skills_conn, qv, limit=limit * 3)
            vec = {r["name"]: r["score"] for r in rows}
    except Exception as e:  # 容错隔离：向量路任何失败都不拖累 FTS 主路
        logger.info("技能向量路降级（FTS 单路）: %s", e)

    fused = _fuse_scores(bm25, vec)
    # name 直达（T-215）：查询=技能名 → 钉满分；FTS/向量未召回时仍按名查库补入
    name_pool = set(bm25) | set(vec) | {h["name"] for h in fts_hits}
    fused = _pin_exact_name(query, fused, name_pool)
    qn = _norm_name(query)
    if qn:
        for cand in {query.strip(), qn, qn.replace("-", "_")}:
            try:
                row = skills_dao.get_skill(skills_conn, cand)
            except Exception:
                row = None
            if row and row.get("name"):
                n = row["name"]
                fused[n] = max(fused.get(n, 0.0), 1.0)
                name_pool.add(n)
                if n not in {h["name"] for h in fts_hits}:
                    fts_hits = list(fts_hits) + [{
                        "name": n,
                        "score": 1.0,
                        "source": row.get("source") or "git",
                        "description": row.get("description") or "",
                        "category": row.get("category"),
                        "status": row.get("status"),
                    }]
                break
    routes = ["skills_rrf"] if (vec and set(fused) & set(vec)) else ["skills_bm25"]
    ranked = sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]

    meta = {h["name"]: h for h in fts_hits}
    # 读盘点补齐：向量路 / name 直达命中的技能可能不在 FTS 结果集里（meta 缺行 →
    # source/description/category 只能退默认值，与 digest/get 的库内元数据不一致）。
    # 这些名字同样在主表里，逐条补读一次行（≤limit，代价可忽略）。
    for name, _score in ranked:
        if name in meta:
            continue
        try:
            row = skills_dao.get_skill(skills_conn, name)
        except Exception:
            row = None
        if row:
            meta[name] = row
    out: list[dict] = []
    for name, score in ranked:
        row = meta.get(name)
        # 生命周期过滤：向量路 / 名字直达都可能带回已停用（软删）的技能，
        # 与 FTS 路同口径排除；skill_get 仍可按名取全文，不影响恢复与追溯。
        # T-477：改为「在役态白名单」——active / verified / approved 可召回，
        # candidate（草稿）与 rejected（失败反例）同样不召回（D-89）。
        from sgme.data import skill_status

        if not skill_status.is_retrievable((row or {}).get("status")):
            continue
        # B0：raw 指纹不一致的技能不进召回（拒绝服务口径落到检索层 = 不推荐）
        if _raw_drifted(skills_conn, name):
            continue
        out.append(
            {
                "name": name,
                "score": round(score, 6),
                "source": (row or {}).get("source") or "git",
                "description": (row or {}).get("description") or "",
                "category": (row or {}).get("category"),
                "_routes": routes,
            }
        )
    return out


def _raw_drifted(skills_conn: sqlite3.Connection | None, name: str) -> bool:
    """检索层漂移过滤（B0）：raw 指纹不符 → 该技能本轮不给召回。

    与 ``skill_get``/``package`` 的「拒绝服务」同源：命中一个字节被改写的技能，
    召回结果本身就是错的。判定异常按未漂移处理（检索不该因校验炸掉）。
    """
    if skills_conn is None:
        return False
    try:
        from sgme.data import skills_dao

        reason = skills_dao.verify_raw(skills_conn, name)
    except Exception as e:
        logger.info("技能 raw 校验失败（检索按未漂移处理）: name=%s err=%s", name, e)
        return False
    if reason:
        logger.warning("技能 raw 指纹不一致，跳过召回: name=%s reason=%s", name, reason)
        return True
    return False


# ---------- T-477：五态状态机（verified 判据可计算） ----------


def evaluate_verified(
    skills_conn: sqlite3.Connection,
    usage_conn: sqlite3.Connection,
    name: str,
) -> OperationResult:
    """计算某技能当前正文版本的 verified 证据状态（跨库只读）。

    设计总纲「Skill 状态机」：``verified`` 判据 = 同一 ``raw_sha256`` 正文版本在
    ≥3 次**不同任务**（``evidence_ref`` 全等去重）中被使用且结果正确，期间无失败
    反例；统计对象 = ``raw_sha256``，正文覆盖后 sha 变 → 计数清零重计。

    Args:
        skills_conn: skills.db 连接（读 ``raw_sha256`` / 当前 status）。
        usage_conn: memory.db 连接（读 ``skill_usage`` 证据台账）。
        name: 技能名。

    Returns:
        OperationResult(ok=True)，data = ``skill_usage_dao.verified_evidence`` 结果
        + ``status``（当前生命周期态）。技能不存在 → ERR_NOT_FOUND。
    """
    from sgme.data import skill_status, skill_usage_dao, skills_dao

    skill = str(name or "").strip()
    if not skill:
        return OperationResult.fail(ERR_INVALID_ARGS, "技能名不能为空")
    row = skills_dao.get_skill(skills_conn, skill)
    if row is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"技能不存在: {skill}")
    raw_sha = str(row.get("raw_sha256") or "").strip() or None
    try:
        stats = skill_usage_dao.verified_evidence(usage_conn, skill, raw_sha256=raw_sha)
    except sqlite3.Error as e:
        # 老库未跑 T-477 迁移（无 skill_usage 表）→ 明确报错，不假装「判据 0」
        return OperationResult.fail(ERR_INTERNAL, f"skill_usage 台账不可读: {e}")
    stats["status"] = skill_status.normalize_status(row.get("status"))
    return OperationResult.succeed(stats)


def advance_skill_status(
    skills_conn: sqlite3.Connection,
    usage_conn: sqlite3.Connection | None,
    name: str,
    target: str,
    *,
    reviewer: str | None = None,
) -> OperationResult:
    """按五态状态机推进技能状态（唯一状态写入口）。

    - 迁移合法性由 ``data.skill_status.validate_transition`` 判定，非法 → ERR_INVALID_ARGS；
    - ``candidate → verified`` **必须**过判据：``usage_conn`` 非空 + 当前
      ``raw_sha256`` 证据 eligible（≥3 个不同任务成功、无失败反例）；
      否则拒绝且状态不变（verified 不是人工口头授予的）；
    - ``verified → approved`` 是人审动作（reviewer 仅回执留痕，不改库——审批人列
      属后续 WebUI 台账）；
    - ``approved → deprecated`` 退役；``candidate/verified/approved → rejected``
      失败反例。

    Returns:
        OperationResult(ok=True)：``{name, from, to, changed, evidence?}``；
        技能不存在 → ERR_NOT_FOUND；迁移非法/证据不足 → ERR_INVALID_ARGS。
    """
    from sgme.data import skill_status, skill_usage_dao, skills_dao

    skill = str(name or "").strip()
    if not skill:
        return OperationResult.fail(ERR_INVALID_ARGS, "技能名不能为空")
    row = skills_dao.get_skill(skills_conn, skill)
    if row is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"技能不存在: {skill}")
    current = skill_status.normalize_status(row.get("status"))
    try:
        target_n = skill_status.validate_transition(current, target)
    except ValueError as e:
        return OperationResult.fail(ERR_INVALID_ARGS, str(e))
    if current == target_n:
        return OperationResult.succeed(
            {"name": skill, "from": current, "to": target_n, "changed": False}
        )

    evidence: dict[str, Any] | None = None
    if target_n == skill_status.STATUS_VERIFIED:
        if usage_conn is None:
            return OperationResult.fail(
                ERR_INVALID_ARGS,
                "candidate → verified 需要 memory.db 连接统计使用证据（skill_usage）",
            )
        raw_sha = str(row.get("raw_sha256") or "").strip() or None
        try:
            evidence = skill_usage_dao.verified_evidence(
                usage_conn, skill, raw_sha256=raw_sha
            )
        except sqlite3.Error as e:
            return OperationResult.fail(ERR_INTERNAL, f"skill_usage 台账不可读: {e}")
        if not evidence.get("eligible"):
            return OperationResult.fail(
                ERR_INVALID_ARGS,
                "verified 判据不足：需 ≥3 个不同任务成功且无失败反例（当前 "
                f"{evidence.get('distinct_evidence')} 个 / 失败 {evidence.get('failure_count')} 次）",
                details=evidence,
            )

    changed = skills_dao.set_status(
        skills_conn, skill, target_n, enforce_transition=False
    )
    if not changed:
        return OperationResult.fail(ERR_NOT_FOUND, f"技能不存在或状态列不可写: {skill}")
    skills_conn.commit()
    data: dict[str, Any] = {
        "name": skill,
        "from": current,
        "to": target_n,
        "changed": True,
    }
    if evidence is not None:
        data["evidence"] = evidence
    if reviewer:
        data["reviewer"] = reviewer
    return OperationResult.succeed(data)
