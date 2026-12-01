# -*- coding: utf-8 -*-
"""T-463③：search limit 边界（负值/超大值）。

历史实现 HTTP SearchRequest.limit 无 ge/le，MCP 只 min(limit,20)（负值原样
下传），data 层 `LIMIT ?` 直传——limit=-1 在 SQLite 中是「无限制」，一次检索
可拉全库。本测试锁定：HTTP 422（ge=0/le=50）、MCP 夹取、operations/data 层
clamp，任何入口传入负值都不会变成无限制查询。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.data import search as search_mod
from sgme.data.search import init_fts
from sgme.data.search import vector as vector_mod
from sgme.mcp_server import bind_app_state, build_mcp_server
from sgme.operations.search import search
from sgme.server.app import create_app
from sgme.wiki.fts import init_wiki_fts


AGENT = {"X-API-Key": "test-agent-key"}


@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def conns(tmp_path, cfg, monkeypatch):
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    init_fts(mem_conn)
    init_wiki_fts(wiki_conn)
    # 隔离向量路（不触网，纯 BM25/LIKE）
    monkeypatch.setattr(vector_mod, "embed", lambda query, cfg, client=None: None)
    import sgme.skills.vectors as skills_vectors

    def _skills_vector_unavailable(texts, cfg, timeout=None):
        raise RuntimeError("mock: skills vector unavailable")

    monkeypatch.setattr(skills_vectors, "embed_texts", _skills_vector_unavailable)
    yield mem_conn, session_conn, wiki_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


@pytest.fixture
def client(conns, cfg, tmp_path, monkeypatch):
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)
    mem_conn, session_conn, wiki_conn = conns
    app = create_app(
        cfg=cfg, mem_conn=mem_conn, session_conn=session_conn, wiki_conn=wiki_conn,
        admin_key="test-admin-key", agent_key="test-agent-key",
        bearer_token="", agent_store_path=tmp_path / "agent_keys.json",
    )
    return TestClient(app)


@pytest.fixture
def mcp(conns, cfg):
    mem_conn, session_conn, wiki_conn = conns
    bind_app_state({
        "cfg": cfg, "mem_conn": mem_conn,
        "session_conn": session_conn, "wiki_conn": wiki_conn,
    })
    return build_mcp_server()


def _insert_memory(mem_conn, content="Python FastAPI 底座设计", mid="m-limit-1"):
    return memory_dao.insert_memory(
        mem_conn, content=content, memory_type="persona",
        priority=80, time_velocity="static", ttl_days=None,
        dimension_ids=["preferences"], memory_id=mid, sources=None,
    )


def _call_mcp(mcp_server, name, args):
    raw = asyncio.run(mcp_server.call_tool(name, args))
    results, _meta = raw if isinstance(raw, tuple) else (raw, None)
    return "\n".join(c.text for c in results if getattr(c, "text", None))


# ---------- HTTP 入口：422 ----------

@pytest.mark.parametrize("bad_limit", [-1, -100, 51])
def test_http_search_rejects_out_of_range_limit(client, conns, bad_limit):
    mem_conn, _, _ = conns
    _insert_memory(mem_conn)
    r = client.post(
        "/v1/search",
        json={"query": "Python", "limit": bad_limit},
        headers=AGENT,
    )
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "ERR_INVALID_ARGS"


def test_http_search_limit_zero_and_max_allowed(client, conns):
    mem_conn, _, _ = conns
    _insert_memory(mem_conn)
    r0 = client.post("/v1/search", json={"query": "Python", "limit": 0}, headers=AGENT)
    assert r0.status_code == 200
    assert r0.json()["results"] == []
    r50 = client.post("/v1/search", json={"query": "Python", "limit": 50}, headers=AGENT)
    assert r50.status_code == 200


# ---------- operations 层 clamp（直调，不经 pydantic） ----------

def test_operations_search_clamps_negative_limit(conns, cfg):
    mem_conn, session_conn, _ = conns
    _insert_memory(mem_conn)
    res = search(mem_conn, session_conn, cfg, query="Python", scopes=["memory"], limit=-1)
    assert res.ok is True
    assert res.data["results"] == [], "limit=-1 必须夹取为 0，不能变成 SQLite 的无限制"


def test_operations_search_clamps_oversized_limit(conns, cfg):
    mem_conn, session_conn, _ = conns
    _insert_memory(mem_conn)
    # 超上限不报错，按 50 处理（单条命中仍返回）
    res = search(mem_conn, session_conn, cfg, query="Python", scopes=["memory"], limit=10_000)
    assert res.ok is True
    assert len(res.data["results"]) == 1


# ---------- data 层兜底（直接调用也不能把 -1 送进 LIMIT） ----------

def test_data_layer_search_memories_clamps_negative_limit(conns):
    mem_conn, session_conn, _ = conns
    _insert_memory(mem_conn)
    rows = search_mod.search_memories(mem_conn, session_conn, "Python", limit=-1)
    assert rows == []


# ---------- MCP：负值不得原样下传 ----------

def test_mcp_search_clamps_negative_limit(mcp, conns):
    mem_conn, _, _ = conns
    _insert_memory(mem_conn)
    payload = json.loads(_call_mcp(mcp, "search", {"query": "Python", "limit": -1}))
    assert payload["results"] == []
