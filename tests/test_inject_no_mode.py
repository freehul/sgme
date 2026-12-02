"""tests/test_inject_no_mode.py：/v1/inject 契约收口（D21-31）。

覆盖：
1. 不传 profile → 默认 I1/I2/I3 三层（stats.profile="i1i2i3"，响应无 mode 字段）
2. HTTP 请求模型不再有 mode 字段；旧客户端仍可发 mode（Pydantic 忽略额外字段），
   但 mode 不再影响内容选择
3. 单层 profile i1 / i2 / i3 各自只产出本层块
4. profile 组合按 i1→i2→i3 规范序输出，重复/未知值拒绝
5. I3 无 custom_filter 时给出可行动 note
"""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.operations.errors import ERR_INVALID_ARGS
from sgme.operations.inject import inject as inject_operation
from sgme.operations.inject import DEFAULT_INJECT_PROFILE
from sgme.raw import store as raw_store
from sgme.server.app import create_app
from sgme.server.routes_memory import InjectRequest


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
def client(conns, cfg, raw_dir, tmp_path, monkeypatch):
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)
    mem_conn, session_conn, wiki_conn = conns
    app = create_app(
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
    return TestClient(app)


def _insert(mem_conn: sqlite3.Connection, content: str, dims: list[str]) -> str:
    return memory_dao.insert_memory(
        mem_conn, content=content, memory_type="fact",
        priority=90, time_velocity="static", ttl_days=None,
        dimension_ids=dims,
    )


def _kinds(blocks: list[dict]) -> list[str]:
    return [b.get("kind") for b in blocks if b.get("kind") in ("i1", "i2", "i3")]


def _contents(blocks: list[dict]) -> list[str]:
    return [it.get("content", "") for b in blocks for it in b.get("items") or []]


# ---------- 1. 默认 profile ----------


def test_default_profile_is_i1i2i3_without_mode(conns, cfg):
    """不传 profile → 默认三层；响应不再有 stats.mode。"""
    mem_conn, _s, _w = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])
    _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])

    res = inject_operation(mem_conn, cfg)

    assert res.ok is True
    stats = res.data["stats"]
    assert stats["profile"] == DEFAULT_INJECT_PROFILE == "i1i2i3"
    assert "mode" not in stats
    assert stats["layers"] == ["i1", "i2", "i3"]
    assert set(_kinds(res.data["blocks"])) == {"i1", "i2"}
    assert "回落" not in str(stats.get("note") or "")


def test_mode_kwarg_removed_from_operations_signature(conns, cfg):
    """operations 层签名不再接受 mode（避免内部继续走模板选内容）。"""
    mem_conn, _s, _w = conns
    with pytest.raises(TypeError):
        inject_operation(mem_conn, cfg, mode="daily")


# ---------- 2. HTTP 契约 ----------


def test_inject_request_model_has_no_mode_field():
    assert "mode" not in InjectRequest.model_fields
    assert "profile" in InjectRequest.model_fields


def test_http_legacy_mode_payload_is_ignored(client, conns):
    """旧客户端仍可发 mode（额外字段忽略），但不再选择模板内容。"""
    mem_conn = conns[0]
    _insert(mem_conn, "我叫寇豆码", ["identity"])

    resp = client.post(
        "/v1/inject", json={"mode": "coding"}, headers=AGENT_HEADERS,
    )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["stats"]["profile"] == DEFAULT_INJECT_PROFILE
    assert "mode" not in data["stats"]
    assert set(_kinds(data["blocks"])) == {"i1"}


# ---------- 3. 单层 profile ----------


def test_profile_i1_only_emits_i1_layer(conns, cfg):
    mem_conn, _s, _w = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])
    _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])

    res = inject_operation(mem_conn, cfg, profile="i1")

    assert res.ok is True
    stats = res.data["stats"]
    assert stats["profile"] == "i1"
    assert stats["layers"] == ["i1"]
    assert _kinds(res.data["blocks"]) == ["i1"]
    assert stats["i2_count"] == 0 and stats["i3_count"] == 0


def test_profile_i2_only_emits_i2_layer(conns, cfg):
    mem_conn, _s, _w = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])
    _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])

    res = inject_operation(mem_conn, cfg, profile="i2")

    assert res.ok is True
    stats = res.data["stats"]
    assert stats["profile"] == "i2"
    assert stats["layers"] == ["i2"]
    assert _kinds(res.data["blocks"]) == ["i2"]
    assert stats["i1_tokens"] == 0
    assert stats["i1_cache_key"] is None


def test_profile_i3_only_emits_i3_layer(conns, cfg):
    mem_conn, _s, _w = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])
    _insert(mem_conn, "用户会 Rust 异步运行时调优", ["skills"])

    res = inject_operation(
        mem_conn, cfg, profile="i3",
        custom_filter={"dimensions": ["skills"], "limit": 5},
    )

    assert res.ok is True
    stats = res.data["stats"]
    assert stats["profile"] == "i3"
    assert stats["layers"] == ["i3"]
    assert _kinds(res.data["blocks"]) == ["i3"]
    assert stats["i2_count"] == 0
    assert "用户会 Rust 异步运行时调优" in _contents(res.data["blocks"])


def test_profile_combination_is_canonicalized(conns, cfg):
    """组合值按 i1→i2→i3 规范序输出，不随输入书写顺序变化。"""
    mem_conn, _s, _w = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])
    _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])

    res = inject_operation(mem_conn, cfg, profile="i2i1")

    assert res.ok is True
    assert res.data["stats"]["profile"] == "i1i2"
    assert _kinds(res.data["blocks"]) == ["i1", "i2"]


def test_profile_duplicate_or_unknown_rejected(conns, cfg):
    mem_conn, _s, _w = conns
    for bad in ("i1i1", "daily", "i4", "i1i2i3x"):
        res = inject_operation(mem_conn, cfg, profile=bad)
        assert res.ok is False, bad
        assert res.error_code == ERR_INVALID_ARGS
        assert "未知的注入 profile" in (res.message or "")


# ---------- 4. I3 空数据源提示 ----------


def test_i3_without_custom_filter_has_actionable_note(conns, cfg):
    mem_conn, _s, _w = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])

    res = inject_operation(mem_conn, cfg, profile="i3")

    assert res.ok is True
    note = str(res.data["stats"].get("note") or "")
    assert "custom_filter" in note
    assert "i3" in note.lower()
