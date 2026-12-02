"""tests/test_wiki_governance.py：T-479 wiki 分类治理三件套回归。

覆盖：
- category 归一迁移：dry-run 零写入 / apply 改写 + origin_category 溯源 / 幂等；
- category 索引页生成：dry-run 零建页 / apply 建页且 page_type=index / 幂等 /
  不覆盖非系统页；
- 体检报告：孤立页 / 缺类页 / tags 解析与受控词表（未知名提示）。
"""

from __future__ import annotations

import json

from sgme import wiki_governance
from sgme.data import db, wiki_dao


def _conn(tmp_path):
    return db.connect_wiki(tmp_path)


def _tags(conn, page_id):
    row = conn.execute(
        "SELECT tags FROM wiki_pages WHERE page_id=?", (page_id,)
    ).fetchone()
    raw = row["tags"] if row else None
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except (TypeError, ValueError):
        return []


def test_category_migration_dry_run_then_apply_and_idempotent(tmp_path):
    conn = _conn(tmp_path)
    wiki_dao.insert_page(
        conn, "p1", title="研究 DSH 插件", content="正文", category="research/dsh"
    )
    wiki_dao.insert_page(
        conn, "p2", title="另一篇研究", content="正文", category="research/dsh"
    )
    wiki_dao.insert_page(
        conn, "p3", title="操作手册", content="正文", category="操作手册"
    )
    conn.execute(
        "UPDATE wiki_pages SET tags=? WHERE page_id='p1'",
        (json.dumps(["dsh"], ensure_ascii=False),),
    )
    conn.commit()

    plan = wiki_governance.plan_category_migration(conn)
    assert plan["would_update"] == 2
    assert plan["mapping"] == [
        {"raw": "research/dsh", "target": "研究调研", "count": 2}
    ]
    # dry-run 零写入
    row = conn.execute("SELECT category FROM wiki_pages WHERE page_id='p1'").fetchone()
    assert row["category"] == "research/dsh"

    result = wiki_governance.apply_category_migration(conn)
    assert result["applied"] == 2
    row = conn.execute(
        "SELECT category, category_class FROM wiki_pages WHERE page_id='p1'"
    ).fetchone()
    assert row["category"] == "研究调研"
    assert row["category_class"] == "研究调研"
    tags = _tags(conn, "p1")
    assert "origin_category:research/dsh" in tags
    assert "dsh" in tags  # 原标签保留

    # 幂等：第二次无待迁移项
    again = wiki_governance.apply_category_migration(conn)
    assert again["applied"] == 0
    assert again["would_update"] == 0
    conn.close()


def test_category_migration_preserves_malformed_tags(tmp_path):
    """脏 tags 不静默清洗：category 照迁，tags 原样保留，交给体检报告。"""
    conn = _conn(tmp_path)
    wiki_dao.insert_page(
        conn, "p1", title="研究脏标签", content="正文", category="research/dsh"
    )
    conn.execute("UPDATE wiki_pages SET tags=? WHERE page_id='p1'", ('"{oops}"',))
    conn.commit()

    wiki_governance.apply_category_migration(conn)
    row = conn.execute(
        "SELECT category, tags FROM wiki_pages WHERE page_id='p1'"
    ).fetchone()
    assert row["category"] == "研究调研"
    assert row["tags"] == '"{oops}"'  # 原样保留
    report = wiki_governance.health_report(conn)
    assert any(i["page_id"] == "p1" for i in report["tag_issues"])
    conn.close()


def test_category_index_dry_run_apply_and_idempotent(tmp_path):
    conn = _conn(tmp_path)
    wiki_dao.insert_page(
        conn, "r1", title="研究甲", content="正文甲", category="研究调研"
    )
    # 旧自由文本 category：category_class 已是 7 类，索引页应按 category_class 收录
    wiki_dao.insert_page(
        conn, "r2", title="研究乙", content="正文乙", category="research/dsh"
    )
    wiki_dao.insert_page(
        conn, "h1", title="手册甲", content="正文", category="操作手册"
    )
    # 旧索引页（page_type=index）应被分类索引收录，只有 category-index-* 自生成页排除
    wiki_dao.insert_page(
        conn,
        "idx1",
        title="旧目录页",
        content="正文",
        category="研究调研",
        page_type="index",
    )
    wiki_dao.insert_page(
        conn,
        "draft1",
        title="草稿研究",
        content="正文",
        category="研究调研",
        status="draft",
    )

    dry = wiki_governance.generate_category_indexes(conn)
    assert dry["apply"] is False
    assert dry["would_write"] == 7  # 7 类默认分类各一页
    assert dry["written"] == 0
    assert (
        conn.execute(
            "SELECT COUNT(*) AS n FROM wiki_pages WHERE page_id LIKE 'category-index-%'"
        ).fetchone()["n"]
        == 0
    )

    res = wiki_governance.generate_category_indexes(conn, apply=True)
    assert res["written"] == 7
    page_id = wiki_governance.category_index_page_id("研究调研")
    page = wiki_dao.get_page(conn, page_id)
    assert page is not None
    assert page["page_type"] == "index"
    assert page["category"] == "研究调研"
    assert "category-index" in page["tags"]
    assert "研究甲" in page["content"]
    assert "研究乙" in page["content"]
    assert "旧目录页" in page["content"]  # 旧 index 页应被收录
    assert "草稿研究" not in page["content"]  # 只列 active
    assert f"（{page_id}）" not in page["content"]  # 不把自己列进清单

    again = wiki_governance.generate_category_indexes(conn, apply=True)
    assert again["written"] == 0
    assert again["skipped"] == 7
    conn.close()


def test_category_index_refuses_to_overwrite_non_system_page(tmp_path):
    conn = _conn(tmp_path)
    page_id = wiki_governance.category_index_page_id("研究调研")
    wiki_dao.insert_page(
        conn,
        page_id,
        title="用户自己的索引页",
        content="手写内容",
        category="研究调研",
    )
    res = wiki_governance.generate_category_indexes(conn, apply=True)
    assert res["conflicts"] == 1
    page = wiki_dao.get_page(conn, page_id)
    assert page["content"] == "手写内容"
    assert "category-index" not in page["tags"]
    conn.close()


def test_health_report_flags_orphans_missing_category_and_tags(tmp_path):
    conn = _conn(tmp_path)
    wiki_dao.insert_page(
        conn,
        "a",
        title="甲",
        content="正文",
        category="研究调研",
        tags=["研究调研", "project:ABC"],
    )
    wiki_dao.insert_page(conn, "b", title="乙", content="正文", category="操作手册")
    wiki_dao.insert_link(conn, "a", "b", rel_type="similar")
    wiki_dao.insert_page(conn, "c", title="丙", content="正文", category="研究调研")
    conn.execute(
        "UPDATE wiki_pages SET category=NULL, category_class=NULL WHERE page_id='c'"
    )
    wiki_dao.insert_page(conn, "d", title="丁", content="正文", category="研究调研")
    conn.execute("UPDATE wiki_pages SET tags=? WHERE page_id='d'", ('"{not a list}"',))
    wiki_dao.insert_page(
        conn,
        "e",
        title="戊",
        content="正文",
        category="研究调研",
        tags=["从未出现过的标签", "研究调研"],
    )
    conn.commit()

    report = wiki_governance.health_report(conn)
    assert report["total_pages"] == 5
    assert report["links_total"] == 1
    assert report["unclassified_ratio"] == 0.2
    assert report["warning"] and "未分类占比" in report["warning"]
    assert set(report["orphan_page_ids"]) == {"c", "d", "e"}
    assert report["orphan_count"] == 3
    assert report["missing_category_count"] == 1
    assert report["missing_category"][0]["page_id"] == "c"
    assert report["tag_issue_count"] >= 1
    assert any(i["page_id"] == "d" for i in report["tag_issues"])
    assert report["unknown_tags"]["从未出现过的标签"] == 1
    assert "project:ABC" not in report["unknown_tags"]
    assert "研究调研" not in report["unknown_tags"]
    # 索引覆盖：尚未生成时 7 类全部缺失
    assert len(report["index_coverage"]["missing"]) == 7
    conn.close()
