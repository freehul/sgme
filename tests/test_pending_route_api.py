# -*- coding: utf-8 -*-
"""tests/test_pending_route_api.py：PENDING_ROUTE 人工分类队列端点（2.1 F-4，WP6）。

覆盖：
1. GET /v1/admin/pending-route：create_pending_route 入队后可见；evidence 类
   条目（既有低置信兜底队列）不在本列表——两个队列互不可见
2. POST /v1/admin/pending-route/{id}/resolve：resolve 后从 list 消失且
   status='routed'、resolved_to / resolved_by 落库可溯源
3. 缺 resolved_to → 400；收尾 evidence 条目 / 不存在条目 → 404
4. 鉴权：无 Key / Agent Key → 403（Admin 专用）
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.operations.routing_inbox import create_pending_route
from sgme.server.app import create_app

ADMIN_KEY = "test-admin-key"
AGENT_KEY = "test-agent-key"
ADMIN_HEADERS = {"X-API-Key": ADMIN_KEY}
AGENT_HEADERS = {"X-API-Key": AGENT_KEY}

BASE = "/v1/admin/pending-route"


# ---------------- 夹具（范式参照 tests/test_routes_skills_admin.py） ----------------


@pytest.fixture
def cfg():
    c = sgme_config.load_config()
    c["skills"] = {"enabled": False}
    return c


@pytest.fixture
def conns(tmp_path, cfg):
    mem, session, wiki = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    yield mem, session, wiki
    db_mod.close(mem)
    db_mod.close(session)
    db_mod.close(wiki)


@pytest.fixture
def no_bearer(monkeypatch):
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)


@pytest.fixture
def app(cfg, conns, no_bearer, tmp_path):
    mem, session, wiki = conns
    return create_app(
        cfg=cfg,
        mem_conn=mem,
        session_conn=session,
        wiki_conn=wiki,
        admin_key=ADMIN_KEY,
        agent_key=AGENT_KEY,
        agent_store_path=tmp_path / "agent_keys.json",
        start_background_tasks=False,
    )


@pytest.fixture
def client(app):
    return TestClient(app)


# ---------------- 鉴权 ----------------


def test_requires_admin_key(client):
    assert client.get(BASE).status_code == 403
    assert client.get(BASE, headers=AGENT_HEADERS).status_code == 403
    assert client.post(f"{BASE}/1/resolve", json={"resolved_to": "memory"}).status_code == 403


# ---------------- 列表：队列互不可见（F-4） ----------------


class TestPendingRouteList:
    def test_route_entry_visible_evidence_invisible(self, client, conns):
        mem = conns[0]
        rid = create_pending_route(
            mem, source_ref="raw:r1", source_type="session",
            content="判不了该去哪的内容", route_reason="unclassified",
        )
        assert rid is not None
        # evidence 类条目（pending_kind 为空的既有兜底队列）→ 不出现在 route 列表
        from sgme.data import routing_inbox_dao

        eid = routing_inbox_dao.create(
            mem, source_ref="raw:e1", source_type="session", content="低置信兜底内容"
        )
        assert eid is not None

        r = client.get(BASE, headers=ADMIN_HEADERS)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["total"] == 1
        assert [it["inbox_id"] for it in data["items"]] == [rid]
        assert all(it["pending_kind"] == "route" for it in data["items"])
        # evidence 条目在兜底队列可见（互不可见的另一面）
        r2 = client.get("/v1/admin/inbox", headers=ADMIN_HEADERS)
        assert r2.status_code == 200
        assert rid not in [it["inbox_id"] for it in r2.json()["items"]]
        assert eid in [it["inbox_id"] for it in r2.json()["items"]]

    def test_pagination(self, client, conns):
        mem = conns[0]
        for i in range(3):
            assert create_pending_route(
                mem, source_ref=f"raw:p{i}", source_type="session",
                content=f"待分类内容{i}", route_reason="unclassified",
            ) is not None
        r = client.get(BASE, params={"limit": 2, "offset": 1}, headers=ADMIN_HEADERS)
        data = r.json()
        assert data["count"] == 2 and data["total"] == 3
        assert [it["source_ref"] for it in data["items"]] == ["raw:p1", "raw:p2"]


# ---------------- resolve：收尾落痕 ----------------


class TestPendingRouteResolve:
    def test_resolve_flow(self, client, conns):
        mem = conns[0]
        rid = create_pending_route(
            mem, source_ref="raw:r9", source_type="session",
            content="待人工分类", route_reason="unclassified",
        )
        # 收尾前可见
        assert client.get(BASE, headers=ADMIN_HEADERS).json()["total"] == 1

        r = client.post(
            f"{BASE}/{rid}/resolve",
            headers=ADMIN_HEADERS,
            json={"resolved_to": "memory", "reviewer": "user"},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["entry_id"] == rid
        assert data["status"] == "routed"
        assert data["resolved_to"] == "memory"
        assert data["before_status"] == "pending"

        # resolve 后从 list 消失
        assert client.get(BASE, headers=ADMIN_HEADERS).json()["total"] == 0
        # 落库留痕：status/routed_to/resolved_by 可溯源
        row = mem.execute(
            "SELECT status, routed_to, resolved_by, resolved_at FROM routing_inbox "
            "WHERE inbox_id=?",
            (rid,),
        ).fetchone()
        assert row["status"] == "routed"
        assert row["routed_to"] == "memory"
        assert row["resolved_by"] == "user"
        assert row["resolved_at"]

    def test_resolve_missing_resolved_to_400(self, client, conns):
        rid = create_pending_route(
            conns[0], source_ref="raw:r10", source_type="session",
            content="待分类", route_reason="unclassified",
        )
        r = client.post(f"{BASE}/{rid}/resolve", headers=ADMIN_HEADERS, json={})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "ERR_INVALID_ARGS"

    def test_resolve_evidence_entry_404(self, client, conns):
        """evidence 类条目对本队列而言即不存在（F-4 互不可见的另一面）。"""
        from sgme.data import routing_inbox_dao

        eid = routing_inbox_dao.create(
            conns[0], source_ref="raw:e2", source_type="session", content="兜底内容"
        )
        r = client.post(
            f"{BASE}/{eid}/resolve", headers=ADMIN_HEADERS, json={"resolved_to": "memory"}
        )
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "ERR_NOT_FOUND"

    def test_resolve_missing_entry_404(self, client):
        r = client.post(
            f"{BASE}/999999/resolve", headers=ADMIN_HEADERS, json={"resolved_to": "memory"}
        )
        assert r.status_code == 404

    def test_resolve_twice_400(self, client, conns):
        rid = create_pending_route(
            conns[0], source_ref="raw:r11", source_type="session",
            content="待分类", route_reason="unclassified",
        )
        url = f"{BASE}/{rid}/resolve"
        assert client.post(url, headers=ADMIN_HEADERS,
                           json={"resolved_to": "wiki"}).status_code == 200
        r = client.post(url, headers=ADMIN_HEADERS, json={"resolved_to": "memory"})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "ERR_INVALID_ARGS"
