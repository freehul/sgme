"""tests/test_wiki_supersession.py：wiki create supersession 取代机制测试（方案 v0.3 §5.1）。

覆盖：
1. create 同 title 同 content → 命中同一 page_id，status=updated，无 superseded 旧页
2. create 同 title 不同 content → 新 page_id，旧页 status='superseded' 且 supersedes=新 page_id
3. create 同 title 不同 category → 不触发 supersession
4. create 全新 title → 无 supersession
5. supersession 后 list_pages（status='active' 过滤）只返回新页，旧页不可见
6. category=None 的同 title 旧页也触发取代（category IS NULL 分支）
"""
from __future__ import annotations

import pytest

from sgme.data import db as db_mod
from sgme.data import wiki_dao
from sgme.operations.wiki import create_page

# SGME 2.1 §5.3.1：出处铁律——夹具统一补 origin（session_ids ≥1）
ORIGIN = {"session_ids": ["sess_test"]}


@pytest.fixture
def conn(tmp_path):
    c = db_mod.connect_wiki(tmp_path / "data")
    yield c
    db_mod.close(c)


# ---------- create supersession ----------

def test_create_same_title_same_content_is_updated(conn):
    """同 title 同 content → 同一 page_id。D21-30：改为出处追加（origin_appended），
    不重复建页、正文不动（旧断言 status=updated 随语义一并修订）。"""
    r1 = create_page(conn, title="手册", content="正文A", origin=ORIGIN)
    r2 = create_page(conn, title="手册", content="正文A", origin=ORIGIN)
    assert r1.data["page_id"] == r2.data["page_id"]
    assert r2.data["status"] == "origin_appended"  # D21-30 出处追加语义
    assert "superseded" not in r2.data
    assert wiki_dao.count_pages(conn) == 1  # 无重复建页、无旧页


def test_create_same_title_diff_content_supersedes(conn):
    """同 title 不同 content → 新 page_id，旧页 superseded 且 supersedes=新 page_id。"""
    r1 = create_page(conn, title="手册", content="正文A", origin=ORIGIN)
    old_id = r1.data["page_id"]
    r2 = create_page(conn, title="手册", content="正文B", origin=ORIGIN)
    new_id = r2.data["page_id"]
    assert new_id != old_id
    assert r2.data["status"] == "created"
    assert r2.data["superseded"] == old_id
    old = wiki_dao.get_page(conn, old_id)
    assert old["status"] == "superseded"
    assert old["supersedes"] == new_id
    new = wiki_dao.get_page(conn, new_id)
    assert new["status"] == "active"


def test_create_same_title_diff_category_no_supersession(conn):
    """同 title 不同 category → 不触发 supersession（category 不同不算同页）。"""
    r1 = create_page(conn, title="手册", content="正文A", category="cat1", origin=ORIGIN)
    old_id = r1.data["page_id"]
    r2 = create_page(conn, title="手册", content="正文B", category="cat2", origin=ORIGIN)
    assert "superseded" not in r2.data
    assert wiki_dao.get_page(conn, old_id)["status"] == "active"


def test_create_new_title_no_supersession(conn):
    """全新 title → 无 supersession。"""
    r = create_page(conn, title="全新手册", content="正文", origin=ORIGIN)
    assert r.data["status"] == "created"
    assert "superseded" not in r.data


def test_list_pages_hides_superseded(conn):
    """supersession 后 list_pages（status='active' 过滤）只返回新页。"""
    r1 = create_page(conn, title="手册", content="正文A", origin=ORIGIN)
    old_id = r1.data["page_id"]
    r2 = create_page(conn, title="手册", content="正文B", origin=ORIGIN)
    new_id = r2.data["page_id"]
    ids = [p["page_id"] for p in wiki_dao.list_pages(conn)]
    assert new_id in ids
    assert old_id not in ids


def test_create_same_title_none_category_supersedes(conn):
    """category=None 的同 title 旧页也触发取代（category IS NULL 分支）。"""
    r1 = create_page(conn, title="手册", content="正文A", origin=ORIGIN)  # category 缺省 None
    old_id = r1.data["page_id"]
    r2 = create_page(conn, title="手册", content="正文B", origin=ORIGIN)  # category 缺省 None
    assert r2.data["superseded"] == old_id
    assert wiki_dao.get_page(conn, old_id)["status"] == "superseded"
