"""tests/test_audit_inject_profile.py：审计修复验收——注入入口可达性 + D-79 core 卡接线。

背景（审计 P0/P1）：
- A（P0）：设计总纲称「注入 I1~I3 已落地（profile=i1i2i3 可选）」，但 HTTP
  ``InjectRequest`` 与 MCP ``inject`` 都没有 profile 参数，外部调不到
  ``_inject_i1i2i3``——能力在库里有、协议面不可达。
- B（P1，D-79）：core 记忆卡「每次必注」只在旧 mode 分支调用 build_core_block；
  ``_inject_i1i2i3`` 既不注 core 卡，也不接 persona 块 / 记忆回指 / 预算收口。

覆盖：
A1. HTTP POST /v1/inject 传 profile="i1i2i3" → 200 且 stats.profile="i1i2i3"（新路径可达）
A2. HTTP 不传 profile → 默认 i1i2i3 三层（stats.profile，无 mode 字段；D21-31）
A3. HTTP 传非法 profile → 400 ERR_INVALID_ARGS（值域校验沿用 operations 单点，
    不是 500/422，两端错误语义一致）
A4. MCP inject 工具 schema 含可选 profile 参数（且非 required）
A5. MCP inject(profile="i1i2i3") → 新路径可达
B1. i1i2i3 路径 core 卡必注：排最前（kind=core_cards），stats.core_present/core_tokens，
    tokens_est 含 core（与旧路径同一构建/记账口径）
B2. 极小预算：core 与 I1 完整保留（core 永不裁 + G-P4 I1 不可截尾），budget_unmet 诚实标注
B3. 预算收口：persona 块超限时**整块先丢**（D-49 口径），core/I1 保留；与旧路径的
    差异见 ``test_persona_dropped_first_keeps_core_and_i1`` 注释——apply_inject_budget
    会把 i1/i2/i3 当 section 块裁，直接复用会裁掉 I1、违反 G-P4，故 i1i2i3 路径
    在原生预算装填上补齐同款可观测字段，不直接调用该函数。
B4. 记忆回指（D-70）接线：inject.last_mentions.enabled=true 时出现 kind=last_mentions 块；
    默认 off 时不出（避免改变默认行为）。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_card_dao, memory_dao
from sgme.operations.inject import I1I2I3_PROFILE
from sgme.operations.inject import inject as inject_operation
from sgme.profile import core_cards
from sgme.raw import store as raw_store
from sgme.server.app import create_app

AGENT_HEADERS = {"X-API-Key": "test-agent-key"}


# ---------- fixtures ----------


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
        data_dir=tmp_path / "data",
    )


@pytest.fixture
def client(app):
    return TestClient(app)


@pytest.fixture
def mcp_env(tmp_path, monkeypatch, raw_dir):
    """构建绑定隔离 app_state 的 MCP server（照 test_mcp_server.py）。"""
    from sgme.mcp_server import bind_app_state, build_mcp_server
    from sgme.server.app import AgentKeyStore

    monkeypatch.setenv("SGME_CONFIG_PATH", str(tmp_path / "sgme_test.yaml"))
    cfg = sgme_config.load_config()
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    bind_app_state({
        "cfg": cfg,
        "mem_conn": mem_conn,
        "session_conn": session_conn,
        "wiki_conn": wiki_conn,
        "key_store": AgentKeyStore(
            admin_key="test-admin-key", agent_key="test-agent-key",
            store_path=tmp_path / "agent_keys.json",
        ),
    })
    server = build_mcp_server()
    yield server, mem_conn, cfg
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


# ---------- 工具 ----------


def _insert(mem_conn: sqlite3.Connection, content: str, dims: list[str]) -> str:
    mid = memory_dao.insert_memory(
        mem_conn, content=content, memory_type="fact",
        priority=90, time_velocity="static", ttl_days=None,
        dimension_ids=dims,
    )
    mem_conn.execute("UPDATE memories SET scope='user' WHERE memory_id=?", (mid,))
    mem_conn.commit()
    return mid


def _seed_core_card(mem_conn: sqlite3.Connection) -> None:
    memory_card_dao.upsert_slot(mem_conn, "identity", "称呼", "寇豆码", changed_by="user")
    memory_card_dao.upsert_slot(mem_conn, "identity", "城市", "杭州", changed_by="user")


def _block_by_kind(blocks: list[dict], kind: str) -> dict | None:
    return next((b for b in blocks if b.get("kind") == kind), None)


def _call_mcp(mcp, name: str, args: dict) -> dict:
    raw = asyncio.run(mcp.call_tool(name, args))
    results, _meta = raw if isinstance(raw, tuple) else (raw, None)
    return json.loads("\n".join(c.text for c in results if getattr(c, "text", None)))


def _fake_persona(tokens: int = 100):
    """性格参考块替身（与 test_inject_budget.py 同款），用于验证预算先丢 persona。"""
    def _build(_conn, **_kwargs):
        return {
            "block": {
                "title": "性格参考",
                "items": [{"content": f"特质{i}"} for i in range(4)],
                "present": True,
            },
            "tokens": tokens,
        }
    return _build


# ---------- A. HTTP 入口 ----------


def test_http_inject_profile_i1i2i3_reaches_new_path(client, conns):
    """A1：HTTP 显式传 profile=i1i2i3 → 走 I1/I2/I3 三段路径（不再回落 daily）。"""
    mem_conn = conns[0]
    _insert(mem_conn, "我叫寇豆码，是一名工程师", ["identity"])

    resp = client.post(
        "/v1/inject", json={"profile": "i1i2i3"}, headers=AGENT_HEADERS,
    )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["stats"]["profile"] == I1I2I3_PROFILE
    assert _block_by_kind(data["blocks"], "i1") is not None


def test_http_inject_without_profile_uses_default_layered(client, conns):
    """A2：不传 profile → 默认 i1i2i3 三层（D21-31；不再回落 daily）。"""
    _insert(conns[0], "我叫寇豆码，是一名工程师", ["identity"])

    resp = client.post("/v1/inject", json={}, headers=AGENT_HEADERS)

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["stats"]["profile"] == I1I2I3_PROFILE
    assert "mode" not in data["stats"]
    assert _block_by_kind(data["blocks"], "i1") is not None


def test_http_inject_invalid_profile_rejected_as_invalid_args(client):
    """A3：非法 profile → ERR_INVALID_ARGS（400）；值域校验不复制到入口层。"""
    resp = client.post(
        "/v1/inject", json={"profile": "i1i2i3x"}, headers=AGENT_HEADERS,
    )

    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"]["code"] == "ERR_INVALID_ARGS"
    assert "未知的注入 profile" in body["error"]["message"]


# ---------- A. MCP 入口 ----------


def test_mcp_inject_schema_declares_optional_profile(mcp_env):
    """A4：MCP 工具 schema 含 profile，且为可选参数（默认 None=旧行为）。"""
    mcp, _mem_conn, _cfg = mcp_env

    tools = asyncio.run(mcp.list_tools())
    tool = next(t for t in tools if t.name == "inject")
    schema = tool.inputSchema
    props = schema.get("properties") if isinstance(schema, dict) else dict(schema.properties or {})
    required = schema.get("required") if isinstance(schema, dict) else list(schema.required or [])

    assert "profile" in props, props
    assert "profile" not in (required or [])


def test_mcp_inject_profile_i1i2i3_reaches_new_path(mcp_env):
    """A5：MCP 传 profile=i1i2i3 → 新路径可达（stats.profile/ i1 块）。"""
    mcp, mem_conn, _cfg = mcp_env
    _insert(mem_conn, "我叫寇豆码，是一名工程师", ["identity"])

    data = _call_mcp(mcp, "inject", {"profile": "i1i2i3"})

    assert "error" not in data, data
    assert data["stats"]["profile"] == I1I2I3_PROFILE
    assert _block_by_kind(data["blocks"], "i1") is not None


# ---------- B. D-79 core 卡 / 预算 / persona 回指 ----------


def test_i1i2i3_injects_core_card_first(conns, cfg):
    """B1：i1i2i3 路径每次必注 core 卡，排最前，tokens 记账与旧路径同口径。"""
    mem_conn = conns[0]
    _seed_core_card(mem_conn)
    _insert(mem_conn, "我叫寇豆码，是一名工程师", ["identity"])
    core_tokens = core_cards.build_core_block(mem_conn)["tokens"]

    res = inject_operation(mem_conn, cfg, profile=I1I2I3_PROFILE)

    assert res.ok is True, res.message
    data = res.data
    assert data["blocks"][0]["kind"] == "core_cards"  # 与旧路径一致：排最前
    assert data["blocks"][0]["title"] == "👤 关于你"
    assert "寇豆码" in data["blocks"][0]["items"][0]["content"]

    stats = data["stats"]
    assert stats["core_present"] is True
    assert stats["core_tokens"] == core_tokens
    assert stats["tokens_est"] == core_tokens + stats["i1_tokens"]
    # 默认 last_mentions=off：不改变既有 i1i2i3 块结构
    assert _block_by_kind(data["blocks"], "last_mentions") is None


def test_i1i2i3_tiny_budget_keeps_core_and_i1(conns, cfg):
    """B2：预算 1 时 core 与 I1 均完整保留（core 永不裁 + G-P4 I1 不可截尾）。"""
    mem_conn = conns[0]
    _seed_core_card(mem_conn)
    _insert(mem_conn, "我叫寇豆码，是一名工程师", ["identity"])
    full_core = core_cards.build_core_block(mem_conn)

    res = inject_operation(mem_conn, cfg, profile=I1I2I3_PROFILE, max_tokens=1)

    assert res.ok is True, res.message
    data = res.data
    stats = data["stats"]
    core = _block_by_kind(data["blocks"], "core_cards")
    i1 = _block_by_kind(data["blocks"], "i1")

    assert core is not None and len(core["items"]) == len(full_core["block"]["items"])
    assert i1 is not None and i1["present"] is True
    assert stats["i2_count"] == 0 and stats["i3_count"] == 0
    assert stats["tokens_est"] == stats["core_tokens"] + stats["i1_tokens"]
    assert stats["budget_unmet"] is True  # core+I1 自身超预算：诚实标注，不硬裁


def test_persona_dropped_first_keeps_core_and_i1(conns, cfg, monkeypatch):
    """B3：persona 超限整块先丢（D-49），core/I1 保留。

    取舍说明：旧路径 ``apply_inject_budget`` 把「无 kind 的模板 section 块」当可裁块，
    但 i1/i2/i3 带 kind 且不在其 ``NON_SECTION_KINDS`` 白名单——直接复用会把 I1
    当 section 裁掉（违反 G-P4「I1 先扣预算、不可截尾」）。因此 i1i2i3 路径不直接
    调用该函数，而是在原生 I1→I2→I3 预算装填之后补一个同口径收口：
    persona 先整块丢、core/I1 永不裁、stats 的 budget_* 字段与旧路径同名同义。
    """
    mem_conn = conns[0]
    _seed_core_card(mem_conn)
    _insert(mem_conn, "我叫寇豆码，是一名工程师", ["identity"])
    monkeypatch.setattr(
        "sgme.profile.persona_block.build_persona_block", _fake_persona(tokens=100),
    )

    # 先取无预算基线（persona 块存在 + i1/core tokens 记账）
    baseline = inject_operation(mem_conn, cfg, profile=I1I2I3_PROFILE)
    assert baseline.ok is True, baseline.message
    assert _block_by_kind(baseline.data["blocks"], "persona") is not None
    core_tokens = baseline.data["stats"]["core_tokens"]
    i1_tokens = baseline.data["stats"]["i1_tokens"]
    budget = core_tokens + i1_tokens + 5  # core+I1 装得下，persona(100) 装不下

    data = inject_operation(
        mem_conn, cfg, profile=I1I2I3_PROFILE, max_tokens=budget,
    ).data
    stats = data["stats"]

    assert stats["persona_dropped"] is True
    assert stats["persona_present"] is False
    assert _block_by_kind(data["blocks"], "persona") is None
    assert _block_by_kind(data["blocks"], "core_cards") is not None
    assert _block_by_kind(data["blocks"], "i1") is not None
    assert stats["budget_trimmed"] is True
    assert stats["tokens_est"] == core_tokens + i1_tokens
    assert stats["budget_unmet"] is False


def test_i1i2i3_attaches_last_mentions_when_enabled(conns, cfg):
    """B4：记忆回指块接线（D-70 开关）；默认 off 由 B1 覆盖。"""
    mem_conn = conns[0]
    _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])
    cfg["inject"]["last_mentions"]["enabled"] = True

    res = inject_operation(mem_conn, cfg, profile=I1I2I3_PROFILE)

    assert res.ok is True, res.message
    block = _block_by_kind(res.data["blocks"], "last_mentions")
    assert block is not None
    assert any("k8s 部署" in it["content"] for it in block["items"])
