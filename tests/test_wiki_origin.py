# -*- coding: utf-8 -*-
"""tests/test_wiki_origin.py：wiki 出处 + 追加（SGME 2.1 §4.3 / §5.3.1 / D21-30）回归。

覆盖（WP5b 验收口径）：
1. 无出处（session_ids/source_url/source_file 全空）→ 拒绝建页（ERR_WIKI_ORIGIN_REQUIRED）
2. 有 session_ids → 建页成功，origin_json 落库且 get_origin 解析正确
3. 旧形态（只有 source_url）→ 建页成功（兼容既有 W2 导入）
4. 同事实两次入库：1 页、references 去重后 2 条、page_version=2、content 逐字节不变
5. references 重复追加（同 type+value）→ 不重复计数
6. time_kind：会话页 stated / 导入页 ingested；occurred_at 相应落值
7. list/get 响应不含 origin_json 等原始列名，含解析后的 origin/references
8. 坏 JSON（手改 origin_json 为非法串）→ get_origin 返回 None 不抛
"""
from __future__ import annotations

import json

import pytest

from sgme.data import db as db_mod
from sgme.data import wiki_dao
from sgme.operations import wiki as wiki_ops
from sgme.operations.wiki import ERR_WIKI_ORIGIN_REQUIRED


@pytest.fixture
def conn(tmp_path):
    c = db_mod.connect_wiki(tmp_path / "data")
    yield c
    db_mod.close(c)


# ---------- 1. 铁律：没有出处不许建页 ----------

def test_create_rejects_without_origin(conn):
    """session_ids/source_url/source_file 三者全空 → 拒绝建页，错误码正确。"""
    res = wiki_ops.create_page(conn, title="无出处页", content="正文")
    assert not res.ok
    assert res.error_code == ERR_WIKI_ORIGIN_REQUIRED
    assert wiki_dao.count_pages(conn) == 0  # 没落库


def test_create_rejects_empty_session_ids(conn):
    """origin 给了但 session_ids 空数组、且无 source_url/source_file → 同样拒绝。"""
    res = wiki_ops.create_page(
        conn, title="空会话页", content="正文", origin={"session_ids": []},
    )
    assert not res.ok
    assert res.error_code == ERR_WIKI_ORIGIN_REQUIRED


# ---------- 2. session_ids 建页 + get_origin 解析 ----------

def test_create_with_session_ids_persists_origin(conn):
    """有 session_ids → 建页成功；origin_json 落库；get_origin 解析正确。"""
    refs = [{"type": "url", "value": "https://example.com/a", "ts": "2026-11-20T10:00:00Z"}]
    res = wiki_ops.create_page(
        conn, title="会话产物页", content="正文",
        origin={"session_ids": ["sess_1", "sess_2"], "source_ref": "L1#chunk-3"},
        references=refs,
    )
    assert res.ok
    assert res.data["status"] == "created"
    page_id = res.data["page_id"]
    # 原始列确实落库
    row = conn.execute(
        "SELECT origin_json, page_version, time_kind FROM wiki_pages WHERE page_id=?",
        (page_id,),
    ).fetchone()
    assert row["origin_json"] is not None
    assert row["page_version"] == 1
    origin = wiki_dao.get_origin(conn, page_id)
    assert origin is not None
    assert origin["page_id"] == page_id
    assert origin["session_ids"] == ["sess_1", "sess_2"]
    assert origin["source_ref"] == "L1#chunk-3"
    assert origin["references"] == refs
    assert origin["page_version"] == 1


# ---------- 3. 旧形态兼容（只有 source_url） ----------

def test_create_legacy_source_url_only(conn):
    """旧形态（只有 source_url，无 origin）→ 建页成功（兼容既有 W2 导入）。"""
    res = wiki_ops.create_page(
        conn, title="导入页", content="网页内容", source_url="https://example.com/legacy",
    )
    assert res.ok
    assert res.data["status"] == "created"
    origin = wiki_dao.get_origin(conn, res.data["page_id"])
    assert origin is not None
    # 旧口径来源合成为 url 引用，可追溯不缺位
    assert {"type": "url", "value": "https://example.com/legacy"} in [
        {"type": r["type"], "value": r["value"]} for r in origin["references"]
    ]


def test_create_legacy_source_file_only(conn):
    """旧形态（只有 source_file）→ 建页成功。"""
    res = wiki_ops.create_page(conn, title="文件页", content="文件内容", source_file="notes.md")
    assert res.ok


# ---------- 4. 同事实二次入库 → 出处追加（D21-30 / 用户裁定③） ----------

def test_same_fact_second_ingest_appends_origin(conn):
    """同事实两次入库：1 页、references 去重后 2 条、page_version=2、content 逐字节不变。"""
    content = "SQLite WAL 模式下读写不互斥"
    r1 = wiki_ops.create_page(
        conn, title="WAL 结论", content=content, category="tech/db",
        origin={"session_ids": ["s1"]},
        references=[{"type": "url", "value": "https://sqlite.org/wal", "ts": "2026-11-01T00:00:00Z"}],
    )
    assert r1.ok
    page_id = r1.data["page_id"]
    content_before = wiki_dao.get_page(conn, page_id)["content"]
    r2 = wiki_ops.create_page(
        conn, title="WAL 结论", content=content, category="tech/db",
        origin={"session_ids": ["s2"]},
        references=[
            {"type": "url", "value": "https://sqlite.org/wal"},   # 重复，应去重
            {"type": "url", "value": "https://sqlite.org/faq"},   # 新出处
        ],
    )
    assert r2.ok
    assert r2.data["status"] == "origin_appended"
    assert r2.data["page_id"] == page_id          # 仍是同一页，不建新页
    assert r2.data["page_version"] == 2
    assert len(r2.data["references"]) == 2        # 去重后 2 条
    assert wiki_dao.count_pages(conn) == 1        # 1 页
    # content 逐字节不变（追加出处不是修订结论）
    assert wiki_dao.get_page(conn, page_id)["content"] == content_before
    # session_ids 并集
    origin = wiki_dao.get_origin(conn, page_id)
    assert origin["session_ids"] == ["s1", "s2"]
    assert origin["page_version"] == 2


def test_same_fact_diff_content_still_supersedes(conn):
    """内容真的变了 → 走既有 update/取代流程，不误入出处追加分支。"""
    r1 = wiki_ops.create_page(conn, title="手册", content="旧结论",
                              origin={"session_ids": ["s1"]})
    old_id = r1.data["page_id"]
    r2 = wiki_ops.create_page(conn, title="手册", content="新结论",
                              origin={"session_ids": ["s1"]})
    assert r2.ok
    assert r2.data["status"] == "created"
    assert r2.data["superseded"] == old_id  # 既有 supersession 语义保留


# ---------- 5. references 去重 ----------

def test_append_origin_dedupes_same_type_value(conn):
    """references 重复追加（同 type+value）→ 不重复计数。"""
    wiki_dao.insert_page(
        conn, "p1", "页", "正文", origin={"session_ids": ["s1"]},
        references=[{"type": "url", "value": "https://x", "ts": "2026-11-01T00:00:00Z"}],
    )
    ref = {"type": "url", "value": "https://x", "ts": "2026-11-05T00:00:00Z"}  # 同 type+value，ts 不同
    ap1 = wiki_dao.append_origin(conn, "p1", [ref], session_id="s2")
    ap2 = wiki_dao.append_origin(conn, "p1", [ref], session_id="s3")
    assert len(ap1["references"]) == 1  # 不重复计数
    assert len(ap2["references"]) == 1
    assert ap2["page_version"] == 3     # version 随追加次数递增
    assert wiki_dao.get_origin(conn, "p1")["session_ids"] == ["s1", "s2", "s3"]


def test_append_origin_page_missing(conn):
    """append_origin 页面不存在 → ValueError。"""
    with pytest.raises(ValueError):
        wiki_dao.append_origin(conn, "nope", [{"type": "url", "value": "https://x"}])


# ---------- 6. time_kind / occurred_at（G-P1 口径②） ----------

def test_time_kind_stated_for_session_page(conn):
    """会话产物页：time_kind='stated'，occurred_at = 该次会话时间。"""
    res = wiki_ops.create_page(
        conn, title="会话事实", content="结论",
        origin={"session_ids": ["s1"], "stated_at": "2026-11-20T10:00:00Z"},
        time_kind="stated",
    )
    assert res.ok
    row = conn.execute(
        "SELECT occurred_at, time_kind FROM wiki_pages WHERE page_id=?",
        (res.data["page_id"],),
    ).fetchone()
    assert row["time_kind"] == "stated"
    assert row["occurred_at"] == "2026-11-20T10:00:00Z"


def test_time_kind_ingested_default_and_occurred_at_fallback(conn):
    """导入页：time_kind 缺省 'ingested'，occurred_at 缺省取入库时刻（非空）。"""
    res = wiki_ops.create_page(
        conn, title="导入结论", content="正文",
        source_url="https://example.com/x",
    )
    assert res.ok
    row = conn.execute(
        "SELECT occurred_at, time_kind, ingested_at FROM wiki_pages WHERE page_id=?",
        (res.data["page_id"],),
    ).fetchone()
    assert row["time_kind"] == "ingested"
    assert row["occurred_at"]  # 非空：timeline 排序键由此补齐
    assert row["occurred_at"] == row["ingested_at"]


def test_time_kind_invalid_rejected(conn):
    """time_kind 非法值 → InvalidArgs。"""
    with pytest.raises(wiki_ops.InvalidArgs):
        wiki_ops.create_page(
            conn, title="x", content="y", origin={"session_ids": ["s1"]},
            time_kind="yesterday",
        )


def test_conflict_recorded_not_blocking(conn):
    """conflict {a,b,reason} 落 conflict_json，不阻塞落库。"""
    res = wiki_ops.create_page(
        conn, title="冲突页", content="结论甲",
        origin={"session_ids": ["s1"]},
        conflict={"a": "p_old", "b": "p_new", "reason": "两个出处结论相反"},
    )
    assert res.ok
    origin = wiki_dao.get_origin(conn, res.data["page_id"])
    assert origin["conflict"]["reason"] == "两个出处结论相反"


# ---------- 7. 投影：原始 JSON 列不出现在响应 ----------

def test_projection_strips_raw_json_columns(conn):
    """list/get 响应不含 origin_json/derived_from/conflict_json 原始列名，
    含解析后的 origin/references/derived_from/conflict。"""
    wiki_dao.insert_page(
        conn, "p1", "页", "正文",
        origin={"session_ids": ["s1"]},
        references=[{"type": "url", "value": "https://x"}],
        derived_from=["p0"],
        conflict={"a": "a", "b": "b", "reason": "r"},
    )
    page = wiki_dao.get_page(conn, "p1")
    for raw_col in ("origin_json", "conflict_json"):
        assert raw_col not in page
    assert page["origin"]["session_ids"] == ["s1"]
    assert page["references"] == [{"type": "url", "value": "https://x"}]
    # derived_from 列名保留（解析后的列表取代原始 JSON 串，非 raw 泄漏）
    assert page["derived_from"] == ["p0"] and isinstance(page["derived_from"], list)
    assert page["conflict"] == {"a": "a", "b": "b", "reason": "r"}
    pages = wiki_dao.list_pages(conn)
    assert pages
    for p in pages:
        for raw_col in ("origin_json", "conflict_json"):
            assert raw_col not in p
        assert "origin" in p and "references" in p
    # operations 层列表投影同样干净（对称 MCP wiki_pages）
    op = wiki_ops.list_pages(conn)
    assert op.ok
    for p in op.data["pages"]:
        assert "origin_json" not in p
        assert "origin" in p


# ---------- 8. 坏 JSON 容错 ----------

def test_get_origin_bad_json_returns_none(conn):
    """手改 origin_json 为非法串 → get_origin 返回 None，不抛。"""
    wiki_dao.insert_page(conn, "p1", "页", "正文", origin={"session_ids": ["s1"]})
    conn.execute("UPDATE wiki_pages SET origin_json='{bad json!!' WHERE page_id='p1'")
    conn.commit()
    assert wiki_dao.get_origin(conn, "p1") is None  # 不抛


def test_get_page_bad_json_degrades_not_raises(conn):
    """get_page 遇坏 origin_json/derived_from/conflict_json → 结构化兜底，不抛。"""
    wiki_dao.insert_page(conn, "p1", "页", "正文", origin={"session_ids": ["s1"]})
    conn.execute(
        "UPDATE wiki_pages SET origin_json='oops', derived_from='[1, ', conflict_json='{x' "
        "WHERE page_id='p1'",
    )
    conn.commit()
    page = wiki_dao.get_page(conn, "p1")
    assert page["origin"] is None      # 坏 JSON → None
    assert page["references"] == []    # 兜底空数组
    assert page["derived_from"] == []
    assert page["conflict"] is None


# ---------- 出处追加走 update_page（PATCH / MCP update 通道） ----------

def test_update_page_appends_origin_without_content_change(conn):
    """entry hash 命中 noop 时传 origin/references → 出处照常追加。"""
    wiki_dao.insert_page(conn, "p1", "页", "正文", origin={"session_ids": ["s1"]})
    r1 = wiki_ops.update_page(conn, "p1", "经验X", append=True)
    assert r1.data["status"] == "appended"
    r2 = wiki_ops.update_page(
        conn, "p1", "经验X", append=True,
        origin={"session_ids": ["s2"]},
        references=[{"type": "url", "value": "https://y"}],
    )
    assert r2.data["status"] == "noop"
    assert r2.data["origin_appended"] is True
    assert r2.data["page_version"] == 2
    content = wiki_dao.get_page(conn, "p1")["content"]
    assert content.count("经验X") == 1  # 正文没动
    origin = wiki_dao.get_origin(conn, "p1")
    assert origin["session_ids"] == ["s1", "s2"]
    assert len(origin["references"]) == 1
