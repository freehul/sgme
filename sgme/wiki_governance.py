"""sgme/wiki_governance.py：wiki 分类治理三件套（T-479 / D-62）。

三件事都是**默认只读 / dry-run**，显式 ``apply=True`` 才写：

1. ``plan_category_migration`` / ``apply_category_migration``：
   旧自由文本 category（如 ``research/dsh``、``技术调研``）→ 7 类受控词表
   （``wiki_classify.CATEGORY_NAMES``）。原始值保留为 ``origin_category:<raw>``
   tag，不丢溯源；已是类名的页面不动 category。
2. ``generate_category_indexes``：每个一级分类生成一张 ``page_type='index'``
   的索引页（稳定 page_id），列出该类 active 页面；系统页不出现在自己的清单里。
3. ``health_report``：只读体检——孤立页（wiki_links 出入度均为 0）、缺类页
   （无 category 或未分类）、tags 解析错误 / 受控词表外标签 / 索引覆盖缺口。

设计口径：
- 分类受控词表 = ``wiki_categories``（D-62 已落地 7 类）；
- tags 受控词表 = 7 类名 + 结构前缀（``project:`` / ``origin_category:``）+
  系统标签（``category-index``）；词表外标签只作**提示**（历史自由标签量大，
  不静默改写、不硬失败），由 ``--fail-on-defects`` 决定是否让 CI 拦截；
- 所有写操作幂等：迁移后 category 已是类名 → 二次 apply=0；索引页内容未变 →
  二次生成 skipped。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from sgme import wiki_classify
from sgme.data import wiki_dao

AUTHOR = "system:wiki-governance"
INDEX_TAG = "category-index"
INDEX_TITLE_PREFIX = "分类索引："
INDEX_LIST_LIMIT = 500

#: 结构化标签前缀（不受词表约束，值由外部 id 决定）
STRUCTURAL_TAG_PREFIXES: tuple[str, ...] = (
    "project:",
    "origin_category:",
)

#: 系统生成标签
SYSTEM_TAGS: frozenset[str] = frozenset({INDEX_TAG})

#: 分类 → URL 安全的稳定 slug（索引页 page_id = category-index-<slug>）
_CATEGORY_SLUGS: dict[str, str] = {
    "研究调研": "research",
    "操作手册": "howto",
    "设计文档": "design",
    "运行日志": "log",
    "实体档案": "entity",
    "索引": "index",
    "未分类": "unclassified",
}


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_tags(raw: Any) -> tuple[list[str], str | None]:
    """tags 列 → (字符串列表, 解析错误)。兼容双重编码；错误不抛异常。"""
    if raw is None or raw == "":
        return [], None
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        return [], "invalid_json"
    if isinstance(val, str):  # 双重编码：再解一层
        try:
            val = json.loads(val)
        except (TypeError, ValueError):
            return [], "double_encoded_string"
    if not isinstance(val, list):
        return [], "not_a_list"
    if any(not isinstance(item, str) for item in val):
        return [item for item in val if isinstance(item, str)], "non_string_tag"
    return list(val), None


def _dump_tags(tags: list[str]) -> str | None:
    return json.dumps(tags, ensure_ascii=False) if tags else None


def category_index_page_id(category: str) -> str:
    """分类索引页的稳定 page_id（未知类用 sha1 前 8 位兜底）。"""
    slug = _CATEGORY_SLUGS.get(category)
    if not slug:
        slug = hashlib.sha1(category.encode("utf-8")).hexdigest()[:8]
    return f"category-index-{slug}"


def tag_vocabulary(conn: sqlite3.Connection) -> dict[str, Any]:
    """tags 受控词表：7 类名 + 系统标签 + 结构前缀。"""
    try:
        cats = [str(r["name"]) for r in wiki_dao.list_categories(conn)]
    except sqlite3.Error:
        cats = []
    if not cats:
        cats = list(wiki_classify.CATEGORY_NAMES)
    return {
        "categories": cats,
        "system_tags": sorted(SYSTEM_TAGS),
        "prefixes": list(STRUCTURAL_TAG_PREFIXES),
    }


# ---------- 1. 旧 category 归一迁移 ----------


def _collect_category_migration(
    conn: sqlite3.Connection,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    rows = conn.execute(
        "SELECT page_id, title, content, category, category_class, tags, page_type "
        "FROM wiki_pages ORDER BY page_id"
    ).fetchall()
    mapping: Counter[tuple[str, str]] = Counter()
    updates: list[dict[str, Any]] = []
    already = 0
    missing = 0

    for r in rows:
        page_id = str(r["page_id"])
        raw = str(r["category"] or "").strip()
        if not raw:
            missing += 1
            continue
        title = str(r["title"] or "")
        content = str(r["content"] or "")
        if raw in wiki_classify.CATEGORY_NAMES:
            if r["category_class"] == raw:
                already += 1
                continue
            # category 已是类名、category_class 落后：只补类别列
            tags, tag_err = _parse_tags(r["tags"])
            updates.append(
                {
                    "page_id": page_id,
                    "raw": raw,
                    "target": raw,
                    "tags_json": r["tags"] if tag_err else _dump_tags(tags),
                    "page_type": r["page_type"]
                    or wiki_classify.page_type_for(raw, title),
                    "reason": "class_backfill",
                }
            )
            continue

        target = str(r["category_class"] or "").strip()
        if (
            target not in wiki_classify.CATEGORY_NAMES
            or target == wiki_classify.UNCLASSIFIED
        ):
            # 已回填的合法类别优先（尊重既有分类结果）；未回填才跑规则
            target = wiki_classify.classify_category(raw, title, content)
        tags, tag_err = _parse_tags(r["tags"])
        if tag_err:
            # tags 脏数据：原样保留，不静默清洗；category 仍迁移，体检会报该页
            tags_json = r["tags"]
        else:
            marker = f"origin_category:{raw}"
            if marker not in tags:
                tags.append(marker)
            tags_json = _dump_tags(tags)
        mapping[(raw, target)] += 1
        updates.append(
            {
                "page_id": page_id,
                "raw": raw,
                "target": target,
                "tags_json": tags_json,
                "page_type": r["page_type"]
                or wiki_classify.page_type_for(target, title),
                "reason": "category_migration",
            }
        )

    report = {
        "total_pages": len(rows),
        "would_update": len(updates),
        "already_canonical": already,
        "missing_category_pages": missing,
        "mapping": [
            {"raw": raw, "target": target, "count": count}
            for (raw, target), count in mapping.most_common()
        ],
        "pages": [
            {
                "page_id": u["page_id"],
                "raw": u["raw"],
                "target": u["target"],
                "reason": u["reason"],
            }
            for u in updates[:100]
        ],
    }
    return report, updates


def plan_category_migration(conn: sqlite3.Connection) -> dict[str, Any]:
    """只读：旧自由文本 category → 7 类的迁移计划（不写库）。"""
    report, _ = _collect_category_migration(conn)
    report["apply"] = False
    return report


def apply_category_migration(conn: sqlite3.Connection) -> dict[str, Any]:
    """执行 category 归一迁移（幂等；原名保留为 origin_category tag）。"""
    report, updates = _collect_category_migration(conn)
    for u in updates:
        conn.execute(
            "UPDATE wiki_pages SET category=?, category_class=?, tags=?, "
            "page_type=?, updated_by=? WHERE page_id=?",
            (
                u["target"],
                u["target"],
                u["tags_json"],
                u["page_type"],
                AUTHOR,
                u["page_id"],
            ),
        )
    conn.commit()
    report["apply"] = True
    report["applied"] = len(updates)
    return report


# ---------- 2. category 索引页生成 ----------


def _category_index_content(
    conn: sqlite3.Connection, category: str, *, limit: int = INDEX_LIST_LIMIT
) -> tuple[str, int, int]:
    """生成某分类的索引页正文 → (content, 列出条数, 总条数)。确定性输出。"""
    rows = conn.execute(
        "SELECT page_id, title, headline, description FROM wiki_pages "
        "WHERE status='active' "
        "  AND COALESCE(category_class, category)=? "
        "  AND page_id NOT LIKE 'category-index-%' "
        "ORDER BY updated_at DESC, page_id ASC",
        (category,),
    ).fetchall()
    total = len(rows)
    shown = rows[:limit]
    lines = [
        f"# {INDEX_TITLE_PREFIX}{category}",
        "",
        (
            "> 本页由 SGME 自动生成（T-479 / D-62），列出该分类下的 active 页面；"
            "请勿手工编辑。"
        ),
        f"> 共 {total} 页。",
        "",
    ]
    for r in shown:
        headline = str(r["headline"] or r["description"] or "").strip()
        suffix = f" — {headline}" if headline else ""
        lines.append(f"- **{r['title']}**（{r['page_id']}）{suffix}")
    if total > len(shown):
        lines.extend(
            ["", f"（仅列出前 {len(shown)} 页，另有 {total - len(shown)} 页未展开）"]
        )
    return "\n".join(lines).rstrip() + "\n", len(shown), total


def generate_category_indexes(
    conn: sqlite3.Connection, *, apply: bool = False, limit: int = INDEX_LIST_LIMIT
) -> dict[str, Any]:
    """为每个一级分类生成/刷新索引页（默认 dry-run，只报计划）。"""
    try:
        cats = [str(r["name"]) for r in wiki_dao.list_categories(conn)]
    except sqlite3.Error:
        cats = []
    if not cats:
        cats = list(wiki_classify.CATEGORY_NAMES)

    planned: list[dict[str, Any]] = []
    written = skipped = conflicts = 0
    pending_migration = plan_category_migration(conn)["would_update"]

    for cat in cats:
        page_id = category_index_page_id(cat)
        content, shown, total = _category_index_content(conn, cat, limit=limit)
        existing = conn.execute(
            "SELECT content, tags, page_type, category, status FROM wiki_pages "
            "WHERE page_id=?",
            (page_id,),
        ).fetchone()

        if existing is not None:
            old_tags, _ = _parse_tags(existing["tags"])
            if INDEX_TAG not in old_tags:
                # 同 id 用户页：绝不覆盖（索引页只能管自己生成的页）
                conflicts += 1
                planned.append(
                    {
                        "category": cat,
                        "page_id": page_id,
                        "action": "conflict",
                        "reason": "同 page_id 已存在且非系统索引页",
                    }
                )
                continue
            unchanged = (
                existing["content"] == content
                and existing["page_type"] == "index"
                and existing["category"] == cat
                and existing["status"] == "active"
            )
            if unchanged:
                skipped += 1
                planned.append(
                    {
                        "category": cat,
                        "page_id": page_id,
                        "action": "skip",
                        "listed": shown,
                        "total": total,
                    }
                )
                continue

        action = "write"
        planned.append(
            {
                "category": cat,
                "page_id": page_id,
                "action": action,
                "listed": shown,
                "total": total,
            }
        )
        if apply:
            wiki_dao.insert_page(
                conn,
                page_id,
                title=f"{INDEX_TITLE_PREFIX}{cat}",
                content=content,
                category=cat,
                tags=[INDEX_TAG],
                source_type="system",
                page_type="index",
                author=AUTHOR,
                updated_by=AUTHOR,
                origin={"source_ref": f"system:wiki-governance:{page_id}"},
                revision_summary="分类索引自动生成（T-479）",
            )
            written += 1

    return {
        "apply": bool(apply),
        "categories": len(cats),
        "pending_category_migration": pending_migration,
        "would_write": sum(1 for p in planned if p["action"] == "write"),
        "written": written,
        "skipped": skipped,
        "conflicts": conflicts,
        "items": planned,
    }


# ---------- 3. 只读体检 ----------


def health_report(conn: sqlite3.Connection, *, top_n: int = 50) -> dict[str, Any]:
    """wiki 分类治理体检（只读）：分布 / 孤立页 / 缺类页 / tags / 索引覆盖。"""
    rows = conn.execute(
        "SELECT page_id, title, category, category_class, tags, page_type, status "
        "FROM wiki_pages ORDER BY page_id"
    ).fetchall()
    active = [r for r in rows if str(r["status"] or "active") == "active"]

    degree: Counter[str] = Counter()
    links_total = int(
        conn.execute("SELECT COUNT(*) AS n FROM wiki_links").fetchone()["n"]
    )
    for link in conn.execute("SELECT source_id, target_id FROM wiki_links"):
        degree[str(link["source_id"])] += 1
        degree[str(link["target_id"])] += 1

    system_index_ids = {
        str(r["page_id"]) for r in active if INDEX_TAG in _parse_tags(r["tags"])[0]
    }
    orphans = [
        r
        for r in active
        if degree[str(r["page_id"])] == 0 and str(r["page_id"]) not in system_index_ids
    ]
    missing_category = [r for r in active if not str(r["category"] or "").strip()]
    unclassified = [
        r
        for r in active
        if str(r["category_class"] or "") in ("", wiki_classify.UNCLASSIFIED)
    ]

    vocab = tag_vocabulary(conn)
    allowed = set(vocab["categories"]) | set(vocab["system_tags"])
    prefixes = tuple(vocab["prefixes"])
    unknown: Counter[str] = Counter()
    issues: list[dict[str, Any]] = []
    for r in active:
        raw = r["tags"]
        tags, err = _parse_tags(raw)
        if raw not in (None, "") and err:
            issues.append(
                {
                    "page_id": str(r["page_id"]),
                    "title": str(r["title"] or ""),
                    "reason": err,
                    "value": str(raw)[:120],
                }
            )
            continue
        seen: set[str] = set()
        for tag in tags:
            text = tag.strip()
            if not text:
                issues.append(
                    {
                        "page_id": str(r["page_id"]),
                        "title": str(r["title"] or ""),
                        "reason": "empty_tag",
                        "value": tag,
                    }
                )
                continue
            if text in seen:
                issues.append(
                    {
                        "page_id": str(r["page_id"]),
                        "title": str(r["title"] or ""),
                        "reason": "duplicate_tag",
                        "value": text,
                    }
                )
                continue
            seen.add(text)
            if len(text) > 64:
                issues.append(
                    {
                        "page_id": str(r["page_id"]),
                        "title": str(r["title"] or ""),
                        "reason": "tag_too_long",
                        "value": text[:80],
                    }
                )
                continue
            if text in allowed or (prefixes and text.startswith(prefixes)):
                continue
            unknown[text] += 1

    cats = [str(r["name"]) for r in wiki_dao.list_categories(conn)] or list(
        wiki_classify.CATEGORY_NAMES
    )
    index_ids = {category_index_page_id(c) for c in cats}
    missing_index = [
        c for c in cats if category_index_page_id(c) not in system_index_ids
    ]

    unclassified_ratio = round(len(unclassified) / len(active), 4) if active else 0.0
    warning = None
    if unclassified_ratio > 0.05:
        warning = (
            f"未分类占比 {unclassified_ratio:.1%} > 5%，"
            f"请补分类规则或人工归类（{len(unclassified)} / {len(active)} 页 active）"
        )

    return {
        "total_pages": len(rows),
        "active_pages": len(active),
        "by_status": dict(Counter(str(r["status"] or "active") for r in rows)),
        "by_category": dict(
            Counter(
                str(r["category_class"] or r["category"] or "<none>") for r in active
            )
        ),
        "by_page_type": dict(Counter(str(r["page_type"] or "<null>") for r in active)),
        "links_total": links_total,
        "orphan_count": len(orphans),
        "orphan_page_ids": [str(r["page_id"]) for r in orphans[:top_n]],
        "missing_category_count": len(missing_category),
        "missing_category": [
            {"page_id": str(r["page_id"]), "title": str(r["title"] or "")}
            for r in missing_category[:top_n]
        ],
        "unclassified_count": len(unclassified),
        "unclassified": [
            {"page_id": str(r["page_id"]), "title": str(r["title"] or "")}
            for r in unclassified[:top_n]
        ],
        "tag_issue_count": len(issues),
        "tag_issues": issues[:top_n],
        "unknown_tag_count": len(unknown),
        "unknown_tags": dict(unknown.most_common(top_n)),
        "tag_vocabulary": vocab,
        "unclassified_ratio": unclassified_ratio,
        "warning": warning,
        "index_coverage": {
            "categories": cats,
            "present": [c for c in cats if c not in missing_index],
            "missing": missing_index,
            "system_index_pages": len(system_index_ids & index_ids),
        },
    }
