# -*- coding: utf-8 -*-
"""tests/test_wiki_w4_pending.py：wiki W4 综合结论走待审通道（D21-23，V2.2 §5.3.3）。

验收口径（设计总纲 §10.4 状态机 `outputs(draft) → compiled`、§10.6 来源类型表）：

1. W4（``derived_from`` 非空 = agent 自己归纳的跨文档结论）→ 落 ``status='draft'``
   （即设计里的 outputs 待审阶段）；待审队列 = ``status=draft`` 列表；检索不可见；
2. 即便调用方显式传 ``status='active'`` 也强制待审——但不静默：
   结果带 ``requested_status`` / ``status_forced``；
3. 待审页不进主链：不 supersede 同题 active 旧页（未审产物不得影响主库）；
4. 人审 promote → draft→active（compiled），reviewer 记入 ``updated_by``（留审批人）；
   转正时同题 active 旧页被 superseded（取代发生在过审之后，不是写入时）；
5. 已过审的 W4 同内容页重放 → 只追出处（origin_appended），不降级回 draft；
6. 已 superseded 的历史页不因 W4 重放复活；
7. W1–W3（无 derived_from）行为不变：默认 active，结果不带待审标记。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sgme import config
from sgme.data import db as db_mod
from sgme.data import wiki_dao
from sgme.operations import wiki as wiki_ops
from sgme.server.app import create_app

W4_ORIGIN = {"session_ids": ["sess_w4"]}
W4_REF = {"type": "url", "value": "https://example.com/doc-a"}


@pytest.fixture
def conn(tmp_path):
    c = db_mod.connect_wiki(tmp_path / "data")
    yield c
    db_mod.close(c)


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("SGME_CONFIG_PATH", str(tmp_path / "sgme_test.yaml"))
    mem = db_mod.connect_memory(tmp_path / "data")
    session = db_mod.connect_session(tmp_path / "data")
    wiki = db_mod.connect_wiki(tmp_path / "data")
    app = create_app(
        cfg=config.load_config(), mem_conn=mem, session_conn=session, wiki_conn=wiki,
        admin_key="test-admin", agent_key="test-agent",
        bearer_token="", agent_store_path=tmp_path / "agent_keys.json",
        start_background_tasks=False,
    )
    yield TestClient(app), wiki
    for c in (mem, session, wiki):
        db_mod.close(c)


def _h():
    return {"X-API-Key": "test-agent"}


# ---------- 1. W4 → 待审（draft），检索不可见、待审队列可见 ----------

def test_w4_create_lands_in_draft(conn):
    res = wiki_ops.create_page(
        conn, title="跨文档结论甲", content="结论正文 alphaunique",
        category="tech/deploy",
        origin=W4_ORIGIN, references=[W4_REF],
        derived_from=["page_a", "page_b"],
    )
    assert res.ok
    assert res.data["pending_review"] is True
    assert res.data["page_status"] == "draft"
    page = wiki_dao.get_page(conn, res.data["page_id"])
    assert page["status"] == "draft"
    assert page["derived_from"] == ["page_a", "page_b"]

    # 待审队列 = status='draft' 列表（人工审核入口）
    drafts = wiki_ops.list_pages(conn, status="draft")
    assert res.data["page_id"] in [p["page_id"] for p in drafts.data["pages"]]

    # 待审页不进检索主面（FTS/LIKE 两条路只认 active）
    assert wiki_ops.search(conn, "alphaunique").data["results"] == []


# ---------- 2. 强制待审但不静默 ----------

def test_w4_forces_draft_even_if_active_requested(conn):
    res = wiki_ops.create_page(
        conn, title="跨文档结论乙", content="结论正文 betaunique",
        origin=W4_ORIGIN, references=[W4_REF],
        derived_from=["page_c"], status="active",
    )
    assert res.ok
    assert res.data["page_status"] == "draft"
    assert res.data["pending_review"] is True
    assert res.data["requested_status"] == "active"
    assert res.data["status_forced"] is True
    assert wiki_dao.get_page(conn, res.data["page_id"])["status"] == "draft"


# ---------- 3. 待审页不 supersede 同题 active 旧页 ----------

def test_w4_does_not_supersede_active_page(conn):
    base = wiki_ops.create_page(
        conn, title="同题库页", content="旧结论 gammaunique",
        category="tech", origin=W4_ORIGIN,
    )
    old_id = base.data["page_id"]
    res = wiki_ops.create_page(
        conn, title="同题库页", content="新综合结论 deltaunique",
        category="tech", origin=W4_ORIGIN, references=[W4_REF],
        derived_from=[old_id],
    )
    assert res.ok and res.data["page_status"] == "draft"
    assert "superseded" not in res.data
    # 主库旧页不受未审产物影响
    assert wiki_dao.get_page(conn, old_id)["status"] == "active"
    assert wiki_dao.get_page(conn, res.data["page_id"])["status"] == "draft"


# ---------- 4. 人审 promote：过审后才 compiled + 取代同题旧页 + 留审批人 ----------

def test_promote_w4_draft_compiles_and_supersedes(conn):
    old = wiki_ops.create_page(
        conn, title="同题库页丙", content="旧结论 epsilonunique",
        category="tech", origin=W4_ORIGIN,
    )
    new = wiki_ops.create_page(
        conn, title="同题库页丙", content="新结论 zetaunique",
        category="tech", origin=W4_ORIGIN, references=[W4_REF],
        derived_from=[old.data["page_id"]],
    )
    assert wiki_dao.promote_page(conn, new.data["page_id"], reviewer="leo") is True
    new_page = wiki_dao.get_page(conn, new.data["page_id"])
    assert new_page["status"] == "active"
    assert new_page["updated_by"] == "leo"  # 审过留痕：审批人落 updated_by
    # 取代发生在过审之后：同题旧页此时才 superseded
    assert wiki_dao.get_page(conn, old.data["page_id"])["status"] == "superseded"


# ---------- 5. 已过审页重放：只追出处，不降级 ----------

def test_w4_replay_after_promote_keeps_active(conn):
    first = wiki_ops.create_page(
        conn, title="跨文档结论丁", content="结论正文 etaunique",
        origin=W4_ORIGIN, references=[W4_REF], derived_from=["page_d"],
    )
    pid = first.data["page_id"]
    assert wiki_dao.promote_page(conn, pid, reviewer="leo") is True

    replay = wiki_ops.create_page(
        conn, title="跨文档结论丁", content="结论正文 etaunique",
        origin=W4_ORIGIN,
        references=[{"type": "url", "value": "https://example.com/doc-b"}],
        derived_from=["page_d", "page_new"],
    )
    assert replay.ok
    assert replay.data["status"] == "origin_appended"
    assert replay.data["page_status"] == "active"
    page = wiki_dao.get_page(conn, pid)
    assert page["status"] == "active"  # 不因重放降级回待审
    assert len(page["references"]) == 2  # 出处追加生效
    assert page["derived_from"] == ["page_d", "page_new"]  # 归纳来源并集，不丢新来源


# ---------- 6. 已 superseded 历史页不因重放复活 ----------

def test_w4_replay_does_not_resurrect_superseded(conn):
    old = wiki_ops.create_page(
        conn, title="同题库页戊", content="被取代的旧结论 thetaunique",
        category="tech", origin=W4_ORIGIN,
    )
    new = wiki_ops.create_page(
        conn, title="同题库页戊", content="取代它的新结论 iotaunique",
        category="tech", origin=W4_ORIGIN, references=[W4_REF],
        derived_from=[old.data["page_id"]],
    )
    assert wiki_dao.promote_page(conn, new.data["page_id"], reviewer="leo") is True
    assert wiki_dao.get_page(conn, old.data["page_id"])["status"] == "superseded"

    replay = wiki_ops.create_page(
        conn, title="同题库页戊", content="被取代的旧结论 thetaunique",
        category="tech", origin=W4_ORIGIN, references=[W4_REF],
        derived_from=["page_e"],
    )
    assert replay.ok
    assert replay.data["status"] == "noop"
    assert replay.data["page_status"] == "superseded"
    assert wiki_dao.get_page(conn, old.data["page_id"])["status"] == "superseded"


# ---------- 7. W1–W3 行为不变 ----------

def test_non_w4_create_still_active(conn):
    res = wiki_ops.create_page(
        conn, title="普通知识页", content="会话产物 kappaunique", origin=W4_ORIGIN,
    )
    assert res.ok
    assert res.data["status"] == "created"
    assert "pending_review" not in res.data
    page = wiki_dao.get_page(conn, res.data["page_id"])
    assert page["status"] == "active"
    # 有出处的 W3 页立即可检索（不因本决策误伤）
    assert wiki_ops.search(conn, "kappaunique").data["results"]


# ---------- 8. HTTP 链路：写入 → 待审 → 人审 promote → 可检索 ----------

def test_http_w4_pending_then_promote(api):
    client, _ = api
    body = {
        "title": "HTTP 综合结论", "content": "跨文档归纳 lambdaunique",
        "category": "research/agent-memory",
        "origin": {"session_ids": ["sess_http"]},
        "references": [{"type": "url", "value": "https://example.com/x"}],
        "derived_from": ["page_1", "page_2"],
    }
    r = client.post("/v1/wiki/pages", json=body, headers=_h())
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["pending_review"] is True and data["page_status"] == "draft"
    pid = data["page_id"]

    assert client.get("/v1/wiki/search?q=lambdaunique", headers=_h()).json()["results"] == []

    pr = client.post(f"/v1/wiki/pages/{pid}/promote", json={"reviewer": "leo"}, headers=_h())
    assert pr.status_code == 200
    assert pr.json()["promoted"] is True and pr.json()["status"] == "active"

    hits = client.get("/v1/wiki/search?q=lambdaunique", headers=_h()).json()["results"]
    assert [p["page_id"] for p in hits] == [pid]
