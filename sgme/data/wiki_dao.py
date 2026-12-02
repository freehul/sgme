# -*- coding: utf-8 -*-
"""sgme/data/wiki_dao.py 补齐：wiki_pages / wiki_links CRUD（v0.7 §10 wiki 扩展模块）。

v0.7 三库拆分后本模块被清空（raw_files → session_dao，scenes 系列 → scene_readonly_dao）。
阶段 3（2026-08-08）补齐 wiki 扩展专用函数，对应 WIKI_DDL 收缩后的两张表。
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any

from sgme import wiki_classify

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    """UTC ISO 8601 时间戳。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seg(text: str | None) -> str | None:
    """jieba 分词（对称 memory_dao；jieba 不可用时原样返回）。"""
    if not text:
        return None
    try:
        import jieba

        return " ".join(jieba.cut(text))
    except Exception:
        return text


# ---------- 知识库 2.0（D-62 / §5.1）：分类注册表 / 修订史 ----------

def ensure_categories(conn: sqlite3.Connection) -> None:
    """确保 7 类默认分类注册（INSERT OR IGNORE 幂等）。"""
    now = _now_iso()
    for name, display, sort_order in wiki_classify.DEFAULT_CATEGORIES:
        conn.execute(
            "INSERT OR IGNORE INTO wiki_categories "
            "(name, display_name, sort_order, is_default, created_at) VALUES (?,?,?,1,?)",
            (name, display, sort_order, now),
        )


def list_categories(conn: sqlite3.Connection) -> list[dict]:
    """分类注册表（按 sort_order 升序）。"""
    rows = conn.execute(
        "SELECT name, display_name, sort_order, is_default FROM wiki_categories "
        "ORDER BY sort_order, name"
    ).fetchall()
    return [dict(r) for r in rows]


def _content_hash(text: str | None) -> str:
    """内容指纹（sha256 前 16 位；去重/变更检测用）。"""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def _next_revision_no(conn: sqlite3.Connection, page_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(revision_no), 0) FROM wiki_revisions WHERE page_id=?", (page_id,)
    ).fetchone()
    return int(row[0]) + 1


def add_revision(
    conn: sqlite3.Connection,
    page_id: str,
    *,
    title: str | None,
    content: str,
    change_kind: str = "update",
    author: str | None = None,
    summary: str | None = None,
) -> int:
    """追加一条修订史（append-only），返回 revision_no。不提交事务（调用方统一 commit）。"""
    rev_no = _next_revision_no(conn, page_id)
    conn.execute(
        "INSERT INTO wiki_revisions "
        "(page_id, revision_no, title, content, change_kind, author, summary, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (page_id, rev_no, title, content, change_kind, author, summary, _now_iso()),
    )
    return rev_no


def unclassified_stats(conn: sqlite3.Connection, *, active_only: bool = True) -> dict:
    """未分类占比（>5% 应告警，D-62 / D-47 不许静默）。

    口径：category_class 为未分类或 NULL（未回填）都算未分类——回填后 NULL 应清零。
    """
    where = " WHERE status='active'" if active_only else ""
    total = int(conn.execute(f"SELECT COUNT(*) FROM wiki_pages{where}").fetchone()[0])
    if total == 0:
        return {"total": 0, "unclassified": 0, "ratio": 0.0}
    unc = int(
        conn.execute(
            f"SELECT COUNT(*) FROM wiki_pages{where}{' AND' if where else ' WHERE'} "
            "(category_class IS NULL OR category_class = ?)",
            (wiki_classify.UNCLASSIFIED,),
        ).fetchone()[0]
    )
    return {"total": total, "unclassified": unc, "ratio": round(unc / total, 4)}


# ---------- 出处（SGME 2.1 §4.3 / §5.3.1 / D21-30）：origin / references 追加 ----------

def _load_json_obj(raw: Any, default: Any) -> Any:
    """JSON 字符串 → Python 对象（容错：坏 JSON 记 warning 并返回 default）。

    出入库的 origin_json / derived_from / conflict_json 均为 TEXT 列，
    手工改坏或历史脏数据不允许让读路径抛异常——降级为 default 并留痕。
    """
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as e:
        logger.warning("wiki JSON 列解析失败（返回默认值）: %s; raw=%r", e, raw)
        return default


def _merge_references(
    existing: list[dict] | None,
    new: list[dict] | None,
) -> list[dict]:
    """references 合并去重（出处追加语义，§4.3 / 用户裁定③）。

    去重键 = (type, value)：同类型同值不重复追加；ts 不参与去重（同一条
    引用首次落库的 ts 保持不变，天然留痕「第一次是什么时候被印证的」）。
    非法条目（非 dict 或缺 value）静默跳过，不阻塞写入。
    """
    merged: list[dict] = [r for r in (existing or []) if isinstance(r, dict)]
    seen = {(r.get("type"), r.get("value")) for r in merged}
    for ref in new or []:
        if not isinstance(ref, dict) or not ref.get("value"):
            continue
        key = (ref.get("type"), ref.get("value"))
        if key in seen:
            continue
        seen.add(key)
        merged.append(ref)
    return merged


def _build_origin_record(origin: dict | None, references: list[dict] | None) -> dict:
    """构造 origin_json 记录：{"session_ids": [...], "source_ref"?: ..., "references": [...]}。

    origin 缺省时给空骨架（session_ids 为空数组——铁律校验在 operations 层，
    DAO 不拦：routing.py 的草稿写入走的是「先落草稿后补出处」的合法旁路）。
    """
    rec: dict[str, Any] = {"session_ids": [], "references": []}
    if isinstance(origin, dict):
        sids = origin.get("session_ids")
        if isinstance(sids, list):
            rec["session_ids"] = [str(s) for s in sids if s]
        if origin.get("source_ref"):
            rec["source_ref"] = str(origin["source_ref"])
        legacy_refs = origin.get("references")
        if isinstance(legacy_refs, list):
            rec["references"] = [r for r in legacy_refs if isinstance(r, dict)]
    rec["references"] = _merge_references(rec["references"], references)
    return rec


def _project_page(d: dict) -> dict:
    """剥掉原始 JSON 列，换成解析后的结构化字段（对外契约，list/get 共用）。

    origin_json → origin（{session_ids, source_ref}）+ references（顶层数组）；
    derived_from → 列表；conflict_json → conflict（dict 或 None）。
    原始列名（origin_json/derived_from/conflict_json）不再出现在响应里——
    防止 JSON 字符串直接漏给端点调用方。
    """
    raw_origin = d.pop("origin_json", None)
    raw_derived = d.pop("derived_from", None)
    raw_conflict = d.pop("conflict_json", None)
    rec = _load_json_obj(raw_origin, None)
    if isinstance(rec, dict):
        sids = rec.get("session_ids")
        d["origin"] = {
            "session_ids": [str(s) for s in sids if s] if isinstance(sids, list) else [],
            "source_ref": rec.get("source_ref"),
        }
        refs = rec.get("references")
        d["references"] = refs if isinstance(refs, list) else []
    else:
        # 无出处（草稿页/历史页）或坏 JSON：origin 置 None，references 给空数组兜底
        d["origin"] = None
        d["references"] = []
    derived = _load_json_obj(raw_derived, [])
    d["derived_from"] = derived if isinstance(derived, list) else []
    conflict = _load_json_obj(raw_conflict, None)
    d["conflict"] = conflict if isinstance(conflict, dict) else None
    return d


def append_origin(
    conn: sqlite3.Connection,
    page_id: str,
    new_references: list[dict] | None,
    session_id: str | None = None,
    *,
    session_ids: list[str] | None = None,
    derived_from: list[str] | None = None,
) -> dict:
    """出处追加（§4.3 / D21-30 / 用户裁定③）：references 合并去重 + version+1。

    语义要点：
    - **正文 content 不动**——追加出处不是修订结论（不做确认计数，
      references 数量天然就是「被印证了几次」）；
    - 同 type+value 不重复追加（``_merge_references``）；
    - session_id / session_ids 并入 session_ids[]（去重），页版本 +1；
    - derived_from（W4 归纳来源 page_id 数组，D21-23）：传入时与旧值取并集，
      不丢新的归纳来源（已过审 W4 页重放只追出处，归纳来源同样要追）；
    - 不写 wiki_revisions（修订史只记结论变更，出处追加不算）。

    Args:
        conn: wiki.db 连接。
        page_id: 目标页。
        new_references: 新出处列表（[{"type": "url"|"file"|..., "value": ..., "ts"?}]）。
        session_id: 单个来源会话（兼容单值调用方）。
        session_ids: 多个来源会话（批量追加时用，与 session_id 取并集）。
        derived_from: W4 归纳来源 page_id 数组（可选，与旧值并集）。

    Returns:
        {page_id, page_version, references, derived_from}（合并去重后的完整值）。

    Raises:
        ValueError: 页面不存在。
    """
    row = conn.execute(
        "SELECT origin_json, derived_from, page_version FROM wiki_pages WHERE page_id=?",
        (page_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"页面不存在: {page_id}")
    rec = _load_json_obj(row["origin_json"], None)
    if not isinstance(rec, dict):
        if row["origin_json"]:
            logger.warning("append_origin：页 %s origin_json 损坏，重建空骨架", page_id)
        rec = {}
    merged = _merge_references(
        rec.get("references") if isinstance(rec.get("references"), list) else None,
        new_references,
    )
    sids = [str(s) for s in (rec.get("session_ids") or []) if s]
    for s in list(session_ids or []) + ([session_id] if session_id else []):
        if s and s not in sids:
            sids.append(str(s))
    rec["session_ids"] = sids
    rec["references"] = merged
    old_derived = _load_json_obj(row["derived_from"], [])
    old_derived = old_derived if isinstance(old_derived, list) else []
    new_derived = [str(x) for x in (derived_from or []) if str(x).strip()]
    derived_merged = list(dict.fromkeys([str(x) for x in old_derived] + new_derived))
    version = int(row["page_version"] or 1) + 1
    conn.execute(
        "UPDATE wiki_pages SET origin_json=?, derived_from=?, page_version=?, updated_at=? "
        "WHERE page_id=?",
        (json.dumps(rec, ensure_ascii=False),
         json.dumps(derived_merged, ensure_ascii=False) if derived_merged else None,
         version, _now_iso(), page_id),
    )
    conn.commit()
    return {
        "page_id": page_id,
        "page_version": version,
        "references": merged,
        "derived_from": derived_merged,
    }


def get_origin(conn: sqlite3.Connection, page_id: str) -> dict | None:
    """读取页面出处（origin_json / derived_from / conflict_json 解析后的超集）。

    Returns:
        {page_id, session_ids, source_ref, references, derived_from, conflict,
        page_version}；页面不存在或 origin_json 坏 JSON（容错降级）→ None，
        不抛异常（坏 JSON 记 warning 留痕）。
    """
    row = conn.execute(
        "SELECT page_id, origin_json, derived_from, conflict_json, page_version "
        "FROM wiki_pages WHERE page_id=?",
        (page_id,),
    ).fetchone()
    if row is None:
        return None
    rec = _load_json_obj(row["origin_json"], None)
    if not isinstance(rec, dict):
        if row["origin_json"]:
            logger.warning("get_origin：页 %s origin_json 损坏，返回 None", page_id)
        return None
    refs = rec.get("references")
    derived = _load_json_obj(row["derived_from"], [])
    conflict = _load_json_obj(row["conflict_json"], None)
    return {
        "page_id": row["page_id"],
        "session_ids": [str(s) for s in (rec.get("session_ids") or []) if s],
        "source_ref": rec.get("source_ref"),
        "references": refs if isinstance(refs, list) else [],
        "derived_from": derived if isinstance(derived, list) else [],
        "conflict": conflict if isinstance(conflict, dict) else None,
        "page_version": int(row["page_version"] or 1),
    }


# ---------- wiki_pages CRUD ----------

def insert_page(
    conn: sqlite3.Connection,
    page_id: str,
    title: str,
    content: str,
    category: str | None = None,
    tags: list[str] | None = None,
    source_type: str | None = None,
    source_url: str | None = None,
    source_file: str | None = None,
    ingested_at: str | None = None,
    description: str | None = None,
    author: str | None = None,
    status: str | None = None,
    supersedes: str | None = None,
    page_type: str | None = None,
    updated_by: str | None = None,
    write_revision: bool = True,
    revision_summary: str | None = None,
    origin: dict | None = None,
    references: list[dict] | None = None,
    derived_from: list[str] | None = None,
    conflict: dict | None = None,
    occurred_at: str | None = None,
    time_kind: str | None = None,
) -> str:
    """插入 wiki 页面（按 page_id 幂等：已存在则更新内容与元数据）。

    W1 新增：description（L1 摘要，描述即索引）/ author / status / supersedes
    （多 agent 共享溯源，方案 v0.3 §5.1）。description_seg 由 _seg 计算。
    status 缺省 'active'。

    知识库 2.0（D-62 / §5.1，2026-11-04）：
    - 分类：category 入参按 7 类注册表归一（wiki_classify.classify_category）；
      原始路径（如 research/dsh）保留为 tag origin_category:<raw>，不丢溯源；
    - 页型 page_type：由分类/标题推断（entity / topic / log / index）；
    - 标题行 headline：正文首行（≤30 字），空则回退 title；
    - 内容指纹 content_hash：sha256 前 16 位；
    - write_revision=True 时写一条 wiki_revisions（新建=create / 覆盖=update）；
    - updated_by：user / agent_<id> / system（缺省回退 author）。

    知识库 2.1 出处（SGME 2.1 §5.3.1 / D21-30，2026-11-26）：
    - origin：出处记录（session_ids 必填 ≥1 的校验在 operations 层；DAO 只存）；
    - references：出处引用数组，**追加语义**——已有页 upsert 时与旧 references
      合并去重（同 type+value 不重复），不覆盖；
    - derived_from：W4 综合结论的归纳来源（page_id 数组，与旧值取并集）；
    - conflict：两页结论冲突标注 {a, b, reason}（传入则覆盖旧值，不阻塞落库）；
    - occurred_at / time_kind：页面事件时间轴（G-P1 口径②，timeline 排序键），
      time_kind ∈ {stated, ingested}，由 operations 层决定口径，DAO 只存；
    - 覆盖已存在页时 page_version +1（出处追加走 append_origin 亦是 +1）。

    Returns:
        page_id。
    """
    now = ingested_at or _now_iso()
    ensure_categories(conn)
    cls = wiki_classify.classify_category(category, title, content)
    ptype = page_type or wiki_classify.page_type_for(cls, title)
    head = wiki_classify.headline(content, title)
    chash = _content_hash(content)
    updater = updated_by or author or "system"
    exists = (
        conn.execute("SELECT 1 FROM wiki_pages WHERE page_id=?", (page_id,)).fetchone()
        is not None
    )
    # 2.1 出处合并：已有页 upsert 时 origin/references/derived_from/conflict
    # 与旧值合并（追加语义），不是整列覆盖。
    old_origin_raw: str | None = None
    old_derived_raw: str | None = None
    old_conflict_raw: str | None = None
    old_version = 1
    if exists:
        cur = conn.execute(
            "SELECT origin_json, derived_from, conflict_json, page_version "
            "FROM wiki_pages WHERE page_id=?",
            (page_id,),
        ).fetchone()
        old_origin_raw = cur["origin_json"] if cur else None
        old_derived_raw = cur["derived_from"] if cur else None
        old_conflict_raw = cur["conflict_json"] if cur else None
        old_version = int(cur["page_version"] or 1) if cur else 1
    old_rec = _load_json_obj(old_origin_raw, None)
    old_rec = old_rec if isinstance(old_rec, dict) else {}
    merged_refs = _merge_references(
        old_rec.get("references") if isinstance(old_rec.get("references"), list) else None,
        references,
    )
    origin_record = _build_origin_record(origin, None)
    origin_record["references"] = _merge_references(origin_record["references"], merged_refs)
    # session_ids 并集（旧页补 session 时不会因 upsert 丢失）
    old_sids = [str(s) for s in (old_rec.get("session_ids") or []) if s]
    for s in origin_record["session_ids"]:
        if s not in old_sids:
            old_sids.append(s)
    origin_record["session_ids"] = old_sids
    origin_json_val = (
        json.dumps(origin_record, ensure_ascii=False)
        if (origin is not None or merged_refs or old_origin_raw)
        else None
    )
    old_derived = _load_json_obj(old_derived_raw, [])
    old_derived = old_derived if isinstance(old_derived, list) else []
    derived_val = (
        json.dumps(list(dict.fromkeys([str(x) for x in old_derived + list(derived_from)])),
                   ensure_ascii=False)
        if (derived_from or old_derived) else None
    )
    conflict_val = (
        json.dumps(conflict, ensure_ascii=False) if conflict is not None
        else old_conflict_raw if old_conflict_raw is not None else None
    )
    page_version = old_version + 1 if exists else 1
    conn.execute(
        """
        INSERT INTO wiki_pages (page_id, title, content, category, tags,
                                source_type, source_url, source_file,
                                ingested_at, updated_at, content_seg,
                                description, description_seg, author, status, supersedes,
                                page_type, category_class, headline, content_hash, updated_by,
                                origin_json, derived_from, page_version,
                                conflict_json, occurred_at, time_kind)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(page_id) DO UPDATE SET
            title=excluded.title, content=excluded.content,
            category=excluded.category, tags=excluded.tags,
            source_type=excluded.source_type, source_url=excluded.source_url,
            source_file=excluded.source_file, updated_at=excluded.updated_at,
            content_seg=excluded.content_seg,
            description=excluded.description,
            description_seg=excluded.description_seg,
            author=excluded.author,
            status=excluded.status,
            supersedes=excluded.supersedes,
            page_type=excluded.page_type,
            category_class=excluded.category_class,
            headline=excluded.headline,
            content_hash=excluded.content_hash,
            updated_by=excluded.updated_by,
            origin_json=excluded.origin_json,
            derived_from=excluded.derived_from,
            page_version=excluded.page_version,
            conflict_json=excluded.conflict_json,
            occurred_at=excluded.occurred_at,
            time_kind=excluded.time_kind
        """,
        (
            page_id, title, content, category,
            json.dumps(tags, ensure_ascii=False) if tags else None,
            source_type, source_url, source_file,
            now, now, _seg(content),
            description, _seg(description),
            author, status if status is not None else "active", supersedes,
            ptype, cls, head, chash, updater,
            origin_json_val, derived_val, page_version,
            conflict_val, occurred_at, time_kind,
        ),
    )
    if write_revision:
        add_revision(
            conn, page_id, title=title, content=content,
            change_kind="update" if exists else "create",
            author=updater,
            summary=revision_summary or ("页面更新" if exists else "页面创建"),
        )
    conn.commit()
    return page_id


def _parse_tags(d: dict) -> dict:
    """tags 列是 JSON 字符串，解析为列表（get_page/list_pages 共用）。

    防御双重编码脏数据（2026-08-14 故障：部分页面 tags 被存成
    ``'"[\\"a\\", \\"b\\"]"'``——外层 loads 得到 str 而非 list，前端 v-for
    逐字符渲染）。规则：第一层得到 str 则再 loads 一次，仍非 list 视为空。
    """
    raw = d.get("tags")
    if not raw:
        d["tags"] = []
        return d
    try:
        val = json.loads(raw)
        if isinstance(val, str):  # 双重编码：再解一层
            val = json.loads(val)
        d["tags"] = val if isinstance(val, list) else []
    except (TypeError, ValueError):
        d["tags"] = []
    return d


def get_page(conn: sqlite3.Connection, page_id: str) -> dict | None:
    """单页查询（2.1：原始 JSON 列已剥掉，换解析后的 origin/references/derived_from/conflict）。"""
    row = conn.execute(
        "SELECT * FROM wiki_pages WHERE page_id=?", (page_id,)
    ).fetchone()
    if row is None:
        return None
    return _project_page(_parse_tags(dict(row)))


def list_pages(
    conn: sqlite3.Connection,
    category: str | None = None,
    limit: int = 50,
    offset: int = 0,
    status: str = "active",
) -> list[dict]:
    """页面列表（按 updated_at 降序；category 可选过滤；status 过滤）。

    status: 'active'（默认）只返 active；'all' 返全部（含 superseded 历史）；
    其余值按 status 列等值过滤（如 'superseded'）。status 过滤口径与
    count_pages 一致，避免 total 与返回集分裂。

    2.1：返回投影同 get_page——原始 JSON 列剥掉，换解析后的
    origin/references/derived_from/conflict 结构化字段。
    """
    clauses: list[str] = []
    params: list = []
    if category:
        clauses.append("category=?")
        params.append(category)
    if status and status != "all":
        clauses.append("status=?")
        params.append(status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"SELECT * FROM wiki_pages{where} ORDER BY updated_at DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    rows = conn.execute(sql, params).fetchall()
    return [_project_page(_parse_tags(dict(r))) for r in rows]


def update_page_content(
    conn: sqlite3.Connection,
    page_id: str,
    content: str,
    title: str | None = None,
    category: str | None = None,
    tags: list[str] | None = None,
    description: str | None = None,
    *,
    change_kind: str = "update",
    author: str | None = None,
    updated_by: str | None = None,
    write_revision: bool = True,
    summary: str | None = None,
    references: list[dict] | None = None,
    derived_from: list[str] | None = None,
    conflict: dict | None = None,
    occurred_at: str | None = None,
    time_kind: str | None = None,
) -> bool:
    """更新页面内容与可选元数据（title/category/tags/description 传 None 表示不修改）。

    W1：description 显式传入时同步重算 description_seg（API 层 PATCH 默认不动
    description，本函数仅数据层能力）。

    知识库 2.0（2026-11-04）：
    - category 显式传入时按 7 类注册表归一（未传入保持原值，不静默改用户的分类）；
    - page_type / headline / content_hash 每次更新都重算；
    - write_revision=True 时追加修订史（change_kind：update / merge / rollback）。

    知识库 2.1 出处（SGME 2.1 §4.3 / §5.3.1）：
    - references 传 None 不动 origin；传数组则与 origin_json.references **合并去重**
      （追加语义，同 type+value 不重复）；origin_json 不存在时新建空骨架；
    - derived_from 传入时与旧值取并集；conflict 传入时覆盖（不阻塞落库）；
    - occurred_at / time_kind 显式传入才更新（None 保持原值，G-P1 口径②）；
    - page_version **不在此处 +1**——版本号语义是「出处追加次数」（append_origin
      负责），内容修订由 wiki_revisions 记账，两个版本轴各管各的。
    """
    cur = conn.execute(
        "SELECT title, category, tags, description, origin_json, "
        "derived_from, conflict_json FROM wiki_pages WHERE page_id=?",
        (page_id,),
    )
    row = cur.fetchone()
    if row is None:
        return False
    new_title = title if title is not None else row["title"]
    new_cat = category if category is not None else row["category"]
    new_tags = json.dumps(tags, ensure_ascii=False) if tags is not None else row["tags"]
    cls = wiki_classify.classify_category(new_cat, new_title, content)
    ptype = wiki_classify.page_type_for(cls, new_title)
    head = wiki_classify.headline(content, new_title)
    chash = _content_hash(content)
    updater = updated_by or author or "system"
    # 2.1 出处合并（追加语义，None = 不动）
    new_origin_json = row["origin_json"]
    if references:
        rec = _load_json_obj(row["origin_json"], None)
        rec = rec if isinstance(rec, dict) else {}
        old_refs = rec.get("references") if isinstance(rec.get("references"), list) else None
        rec["references"] = _merge_references(old_refs, references)
        new_origin_json = json.dumps(rec, ensure_ascii=False)
    new_derived_json = row["derived_from"]
    if derived_from:
        old_derived = _load_json_obj(row["derived_from"], [])
        old_derived = old_derived if isinstance(old_derived, list) else []
        union = list(dict.fromkeys(
            [str(x) for x in old_derived] + [str(x) for x in derived_from]
        ))
        new_derived_json = json.dumps(union, ensure_ascii=False)
    new_conflict_json = row["conflict_json"]
    if conflict is not None:
        new_conflict_json = json.dumps(conflict, ensure_ascii=False)
    conn.execute(
        """
        UPDATE wiki_pages SET title=?, content=?, category=?, tags=?,
               updated_at=?, content_seg=?,
               description=COALESCE(?, description),
               description_seg=COALESCE(?, description_seg),
               page_type=?, category_class=?, headline=?, content_hash=?, updated_by=?,
               origin_json=COALESCE(?, origin_json),
               derived_from=COALESCE(?, derived_from),
               conflict_json=COALESCE(?, conflict_json),
               occurred_at=COALESCE(?, occurred_at),
               time_kind=COALESCE(?, time_kind)
        WHERE page_id=?
        """,
        (new_title, content, new_cat, new_tags, _now_iso(), _seg(content),
         description, _seg(description) if description is not None else None,
         ptype, cls, head, chash, updater,
         new_origin_json, new_derived_json, new_conflict_json,
         occurred_at, time_kind, page_id),
    )
    if write_revision:
        add_revision(
            conn, page_id, title=new_title, content=content,
            change_kind=change_kind, author=updater, summary=summary or "内容更新",
        )
    conn.commit()
    return True


def find_active_same_title(
    conn: sqlite3.Connection,
    title: str,
    category: str | None,
) -> dict | None:
    """查「同 title + 同 category + status='active'」的页（LIMIT 1）。

    category 匹配正确处理 None：category 为 None 时用 category IS NULL，
    否则 category=?（SQL 中 =? 无法命中 NULL 行）。命中返回 _parse_tags(dict(row))，
    否则 None。
    """
    if category is not None:
        row = conn.execute(
            "SELECT * FROM wiki_pages WHERE title=? AND category=? AND status='active' LIMIT 1",
            (title, category),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM wiki_pages WHERE title=? AND category IS NULL AND status='active' LIMIT 1",
            (title,),
        ).fetchone()
    if row is None:
        return None
    return _parse_tags(dict(row))


def mark_superseded(conn: sqlite3.Connection, page_id: str, supersedes_by: str) -> bool:
    """将旧页标记为已被取代：status='superseded' + supersedes=新 page_id。

    Returns:
        是否影响至少一行（rowcount > 0）。
    """
    cur = conn.execute(
        "UPDATE wiki_pages SET status='superseded', supersedes=? WHERE page_id=?",
        (supersedes_by, page_id),
    )
    conn.commit()
    return cur.rowcount > 0


def promote_page(conn: sqlite3.Connection, page_id: str, reviewer: str | None = None) -> bool:
    """草稿转正：status draft → active（v0.3 S4，2026-11-14）。

    为什么要草稿态：引擎自动写知识库时，误写会污染检索（D5 拍板：
    先落草稿、检索默认排除、评审转正）。检索侧的口径已经天然满足——
    `search_wiki_fts` 的 FTS 与 LIKE 两条路都写死 `status='active'`，
    所以草稿**不会**出现在 /v1/wiki/search 里，不需要额外过滤。

    只接受 draft → active 这一条转移：已 active 的重复转正返回 False（幂等），
    已 superseded 的不许复活（历史页转正会打乱取代链）。

    W4 待审（D21-23，2026-12-02）：W4 综合结论的草稿在此 compiled——
    - 审批留痕：``reviewer`` 写 ``updated_by``（时间走 updated_at），不新增列；
    - 取代在过审之后发生：同 title + 同 category 的其它 active 页置
      status='superseded' + supersedes=本页。写入时待审页不碰主库
      （operations/wiki.create_page 已把 supersession 延到这一步），否则未审
      结论会提前顶掉线上页。

    Returns:
        True = 本次真的从 draft 转成 active；False = 不存在 / 状态不是 draft。
    """
    row = conn.execute(
        "SELECT status, title, category FROM wiki_pages WHERE page_id = ?", (page_id,)
    ).fetchone()
    if row is None or str(row[0] or "") != "draft":
        return False
    title, category = row[1], row[2]
    cur = conn.execute(
        "UPDATE wiki_pages SET status='active', updated_at=?, "
        "updated_by=COALESCE(?, updated_by) WHERE page_id=? AND status='draft'",
        (_now_iso(), reviewer or None, page_id),
    )
    if not (cur.rowcount and cur.rowcount > 0):
        return False
    # 过审后取代同题旧页（category IS ?：SQLite 的 null-safe 等值）
    siblings = conn.execute(
        "SELECT page_id FROM wiki_pages WHERE status='active' AND title=? "
        "AND page_id != ? AND category IS ?",
        (title, page_id, category),
    ).fetchall()
    for s in siblings:
        conn.execute(
            "UPDATE wiki_pages SET status='superseded', supersedes=? WHERE page_id=?",
            (page_id, s[0]),
        )
    conn.commit()
    return True


def delete_page(conn: sqlite3.Connection, page_id: str) -> bool:
    """删除页面（级联删除关联链接）。"""
    cur = conn.execute("SELECT 1 FROM wiki_pages WHERE page_id=?", (page_id,))
    if cur.fetchone() is None:
        return False
    conn.execute("DELETE FROM wiki_links WHERE source_id=? OR target_id=?", (page_id, page_id))
    conn.execute("DELETE FROM wiki_pages WHERE page_id=?", (page_id,))
    conn.commit()
    return True


def count_pages(conn: sqlite3.Connection, status: str | None = None) -> int:
    """页面总数（status=None 全表；否则按 status 等值计数，与 list_pages 口径一致）。"""
    if status and status != "all":
        return conn.execute(
            "SELECT COUNT(*) FROM wiki_pages WHERE status=?", (status,)
        ).fetchone()[0]
    return conn.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0]


# ---------- wiki_links ----------

def _known_rel_types() -> frozenset[str]:
    """读取关系类型注册表，返回合法 rel_type 集合（T-14）。

    注册表权威：wiki_links.rel_type 枚举由 registry/relations.yaml 定义，
    DB 不做 CHECK 约束（支持热扩展）。注册表缺失/损坏时 fail-closed 拒绝写入。
    """
    from sgme import config as config_mod

    rels = config_mod.load_relations()
    return frozenset(r["id"] for r in rels)


def insert_link(
    conn: sqlite3.Connection,
    source_id: str,
    target_id: str,
    rel_type: str = "similar",
    confidence: float = 1.0,
    source: str = "manual",
) -> None:
    """建立页面关系（幂等：同三元组不重复）。

    T-14：写入前校验 rel_type 在 registry/relations.yaml 注册表内，
    未知类型抛 ValueError 拒绝（注册表权威，DB 无 CHECK 约束）。
    """
    known = _known_rel_types()
    if rel_type not in known:
        raise ValueError(
            f"未知关系类型 rel_type={rel_type!r}，"
            f"合法类型见 registry/relations.yaml（共 {len(known)} 种）"
        )
    conn.execute(
        """
        INSERT OR IGNORE INTO wiki_links (source_id, target_id, rel_type, confidence, source, created_at)
        VALUES (?,?,?,?,?,?)
        """,
        (source_id, target_id, rel_type, confidence, source, _now_iso()),
    )
    conn.commit()


def list_links(conn: sqlite3.Connection, page_id: str) -> list[dict]:
    """某页的全部关系（出向 + 入向）。"""
    rows = conn.execute(
        "SELECT * FROM wiki_links WHERE source_id=? OR target_id=? ORDER BY confidence DESC",
        (page_id, page_id),
    ).fetchall()
    return [dict(r) for r in rows]


def delete_links(conn: sqlite3.Connection, source_id: str) -> None:
    """删除某页全部出向关系。"""
    conn.execute("DELETE FROM wiki_links WHERE source_id=?", (source_id,))
    conn.commit()
