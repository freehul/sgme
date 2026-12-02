"""tests/test_inject_budget.py：注入预算门控（D-49）——I1/I2/I3 分层口径。

覆盖：
1. 不传 max_tokens → 无 budget_* 字段，tokens_est = core + I1 + I2
2. 足够大的预算 → 块结构与不传时一致
3. I2 超预算 → 从尾部截断，core/I1 保留
4. persona_block 优先整块丢弃（I2 一条不裁）
5. 预算 0 → core/I1 保留、I2 裁光、budget_unmet=True
6. I3 与 I2 撞同一条 → i3_deduped 记账、I3 让位
7. HTTP /v1/inject 透传 max_tokens
8. MCP inject 透传 max_tokens / profile（不再有 mode）
"""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.operations.errors import OperationResult
from sgme.operations.inject import inject as inject_operation
from sgme.raw import store as raw_store
from sgme.server.app import create_app

AGENT_HEADERS = {"X-API-Key": "test-agent-key"}


@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    rd = tmp_path / "raw"
    rd.mkdir()
    monkeypatch.setattr(sgme_config, "RAW_DIR", rd)
    monkeypatch.setattr(raw_store, "config", sgme_config)
    return rd


@pytest.fixture
def conns(tmp_path, cfg):
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    yield mem_conn, session_conn, wiki_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


@pytest.fixture
def app(conns, cfg, raw_dir, tmp_path, monkeypatch):
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)
    mem_conn, session_conn, wiki_conn = conns
    return create_app(
        cfg=cfg,
        mem_conn=mem_conn,
        session_conn=session_conn,
        wiki_conn=wiki_conn,
        admin_key="test-admin-key",
        agent_key="test-agent-key",
        bearer_token="",
        agent_store_path=tmp_path / "agent_keys.json",
    )


@pytest.fixture
def client(app):
    return TestClient(app)


def _insert(
    mem_conn,
    content: str,
    dims: list[str],
    priority: int = 90,
    ttl_days: int | None = None,
    time_velocity: str = "static",
) -> str:
    return memory_dao.insert_memory(
        mem_conn, content=content, memory_type="persona",
        priority=priority, time_velocity=time_velocity, ttl_days=ttl_days,
        dimension_ids=dims,
    )


def _block_by_kind(blocks: list[dict], kind: str) -> dict | None:
    return next((b for b in blocks if b.get("kind") == kind), None)


def _block_projection(data: dict) -> list[dict]:
    return [
        {
            "title": b.get("title"),
            "kind": b.get("kind"),
            "present": b.get("present"),
            "items": [i.get("content") for i in b.get("items") or []],
        }
        for b in data["blocks"]
    ]


def _no_persona(monkeypatch) -> None:
    monkeypatch.setattr(
        "sgme.profile.persona_block.build_persona_block", lambda *a, **k: None,
    )


def _fake_persona(tokens: int = 100, items: int = 4):
    def _build(_conn, **_kwargs):
        return {
            "block": {
                "title": "性格参考",
                "items": [{"content": f"特质{i}"} for i in range(items)],
                "present": True,
            },
            "tokens": tokens,
        }
    return _build


# ---------- 1. 不传 max_tokens ----------


def test_no_max_tokens_keeps_behavior(conns, cfg, monkeypatch):
    """不传 max_tokens：无 budget_* 字段；tokens_est = core + I1 + I2。"""
    _no_persona(monkeypatch)
    mem_conn, _s, _w = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])
    for i in range(3):
        _insert(mem_conn, f"近期焦点{i}", ["focus"])

    data = inject_operation(mem_conn, cfg).data
    stats = data["stats"]
    assert stats["tokens_est"] == (
        int(stats.get("core_tokens") or 0)
        + stats["i1_tokens"]
        + stats["i2_count"] * 30
    )
    assert stats["i2_count"] == 3
    assert "budget_max_tokens" not in stats
    assert "budget_trimmed" not in stats
    assert "persona_dropped" not in stats
    assert stats["dedupe_dropped"] == 0


def test_generous_budget_keeps_same_blocks(conns, cfg, monkeypatch):
    _no_persona(monkeypatch)
    mem_conn, _s, _w = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])
    _insert(mem_conn, "近期焦点", ["focus"])

    base = inject_operation(mem_conn, cfg).data
    generous = inject_operation(mem_conn, cfg, max_tokens=10**6).data

    assert _block_projection(generous) == _block_projection(base)
    assert generous["stats"]["tokens_est"] == base["stats"]["tokens_est"]
    assert generous["stats"]["budget_trimmed"] is False
    assert generous["stats"]["dropped_items"] == 0


# ---------- 2. I2 超预算 → 尾部截断，core/I1 保留 ----------


def test_budget_trims_i2_tail_and_keeps_core_and_i1(conns, cfg, monkeypatch):
    _no_persona(monkeypatch)
    mem_conn, _s, _w = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])
    for i in range(10):
        _insert(mem_conn, f"焦点{i}", ["focus"])

    base = inject_operation(mem_conn, cfg).data
    stats_before = base["stats"]
    assert stats_before["i2_count"] == 10
    budget = (
        int(stats_before.get("core_tokens") or 0)
        + stats_before["i1_tokens"]
        + 30  # 只装得下 1 条 I2
    )

    data = inject_operation(mem_conn, cfg, max_tokens=budget).data
    stats = data["stats"]
    assert stats["budget_max_tokens"] == budget
    assert stats["i2_count"] == 1
    assert stats["dropped_items"] == 9
    assert stats["budget_trimmed"] is True
    assert stats["budget_unmet"] is False
    assert stats["tokens_est"] <= budget
    assert _block_by_kind(data["blocks"], "core_cards") is None  # 无 core 卡
    assert _block_by_kind(data["blocks"], "i1") is not None
    assert len(_block_by_kind(data["blocks"], "i2")["items"]) == 1
    # D-47：裁剪不静默
    assert "注入预算裁剪" in stats["note"]
    assert "/v1/search" in stats["note"]


# ---------- 3. persona 优先整块丢弃 ----------


def test_persona_dropped_before_layers(conns, cfg, monkeypatch):
    mem_conn, _s, _w = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])
    _insert(mem_conn, "近期焦点", ["focus"])
    monkeypatch.setattr(
        "sgme.profile.persona_block.build_persona_block", _fake_persona(tokens=100),
    )

    base = inject_operation(mem_conn, cfg).data
    assert base["stats"]["persona_present"] is True
    total = base["stats"]["tokens_est"]
    budget = total - 100 + 5  # persona 装不下，core/I1/I2 装得下

    data = inject_operation(mem_conn, cfg, max_tokens=budget).data
    stats = data["stats"]
    assert stats["persona_dropped"] is True
    assert stats["persona_present"] is False
    assert stats["dropped_items"] == 0
    assert stats["i2_count"] == 1
    assert stats["tokens_est"] == total - 100
    assert stats["budget_unmet"] is False
    assert "persona 块已整块丢弃" in stats["note"]


# ---------- 4. 预算 0 → core/I1 保留 ----------


def test_zero_budget_keeps_core_and_i1(conns, cfg, monkeypatch):
    _no_persona(monkeypatch)
    mem_conn, _s, _w = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])
    _insert(mem_conn, "近期焦点", ["focus"])

    for budget in (0, -5):
        data = inject_operation(mem_conn, cfg, max_tokens=budget).data
        stats = data["stats"]
        assert stats["budget_max_tokens"] == 0
        assert stats["i2_count"] == 0
        assert stats["dropped_items"] == 1
        assert _block_by_kind(data["blocks"], "i1") is not None
        assert stats["budget_unmet"] is True


# ---------- 5. I3 让位 I2 ----------


def test_i3_deduped_against_i2(conns, cfg, monkeypatch):
    _no_persona(monkeypatch)
    mem_conn, _s, _w = conns
    _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])

    data = inject_operation(
        mem_conn, cfg,
        custom_filter={"dimensions": ["focus"], "limit": 5},
    ).data

    assert data["stats"]["i2_count"] == 1
    assert data["stats"]["i3_count"] == 0
    assert data["stats"]["i3_deduped"] >= 1
    assert _block_by_kind(data["blocks"], "i3") is None


# ---------- 6. HTTP / MCP 透传 ----------


def test_route_passes_max_tokens(client):
    mem_conn = client.app.state.mem_conn
    _insert(mem_conn, "路由预算测试身份", ["identity"])

    r0 = client.post("/v1/inject", json={}, headers=AGENT_HEADERS)
    assert r0.status_code == 200, r0.text
    assert "budget_max_tokens" not in r0.json()["stats"]

    r1 = client.post(
        "/v1/inject", json={"max_tokens": 10}, headers=AGENT_HEADERS,
    )
    assert r1.status_code == 200, r1.text
    stats = r1.json()["stats"]
    assert stats["budget_max_tokens"] == 10
    assert stats["budget_unmet"] is True  # I1 自身已超 10


def _mcp_call(mcp, name: str, args: dict):
    raw = asyncio.run(mcp.call_tool(name, args))
    results, meta = raw if isinstance(raw, tuple) else (raw, None)
    text = "\n".join(c.text for c in results if getattr(c, "text", None))
    return text, meta


@pytest.fixture
def mcp(conns, cfg, tmp_path):
    from sgme.mcp_server import bind_app_state, build_mcp_server
    from sgme.server.app import AgentKeyStore

    mem_conn, session_conn, wiki_conn = conns
    key_store = AgentKeyStore(
        admin_key="test-admin-key", agent_key="test-agent-key",
        store_path=tmp_path / "agent_keys.json",
    )
    bind_app_state({
        "cfg": cfg, "mem_conn": mem_conn,
        "session_conn": session_conn, "wiki_conn": wiki_conn,
        "key_store": key_store,
    })
    return build_mcp_server()


def test_mcp_inject_passes_max_tokens_and_profile(mcp, monkeypatch):
    captured: dict = {}

    def _fake_inject(mem_conn, cfg, **kwargs):
        captured.update(kwargs)
        return OperationResult.succeed({"blocks": [], "stats": {}})

    monkeypatch.setattr("sgme.operations.inject.inject", _fake_inject)

    text, _meta = _mcp_call(
        mcp, "inject", {"profile": "i1", "max_tokens": 1200},
    )
    assert json.loads(text) == {"blocks": [], "stats": {}}
    assert captured["profile"] == "i1"
    assert "mode" not in captured
    assert captured["max_tokens"] == 1200

    captured.clear()
    _mcp_call(mcp, "inject", {})
    assert captured["profile"] is None
    assert captured["max_tokens"] is None
