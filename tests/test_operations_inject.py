"""tests/test_operations_inject.py：operations 层 inject 操作测试（D21-31 收口后）。

覆盖：
1. 缺省 profile → i1i2i3 三层（stats.profile/layers，无 mode 字段）
2. custom_filter 作为 I3 按需段的数据源（含 memory_types 别名）
3. custom_filter 无 dimensions / 含未注册维度 id → ERR_INVALID_ARGS
4. 未知 profile（含旧模板名 daily）→ ERR_INVALID_ARGS
5. pipeline 层意外异常 → ERR_INTERNAL
6. 空结果引导 note / 有结果不加 note
7. 单层 profile 只产出本层块（i1/i2/i3）
8. 签名不再接受 mode（防止内部继续走模板选内容）
"""
from __future__ import annotations

import sqlite3

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.operations.errors import ERR_INTERNAL, ERR_INVALID_ARGS, OperationResult
from sgme.operations.inject import DEFAULT_INJECT_PROFILE
from sgme.operations.inject import inject as inject_operation

# ---------- fixtures（照抄 test_operations_health.py，inject 不调 LLM） ----------


@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def conns(tmp_path, cfg):
    """三库连接（隔离 tmp_path）。"""
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    yield mem_conn, session_conn, wiki_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


# ---------- 工具 ----------


def _insert(
    mem_conn: sqlite3.Connection,
    content: str,
    dims: list[str],
    priority: int = 90,
    ttl_days: int | None = None,
    time_velocity: str = "static",
) -> str:
    """插入一条测试记忆（静态维度默认 priority DESC 排序）。"""
    return memory_dao.insert_memory(
        mem_conn, content=content, memory_type="persona",
        priority=priority, time_velocity=time_velocity, ttl_days=ttl_days,
        dimension_ids=dims,
    )


def _block_items(blocks: list[dict]) -> list[str]:
    """汇总所有 block 的 items 内容（用于断言命中集合）。"""
    return [item["content"] for b in blocks for item in b.get("items", [])]


def _block_by_kind(blocks: list[dict], kind: str) -> dict | None:
    return next((b for b in blocks if b.get("kind") == kind), None)


# ---------- 1. 缺省 profile ----------


def test_inject_default_profile_ok(conns, cfg):
    """缺省 → i1i2i3；不再有 mode 字段（D21-31）。"""
    mem_conn, _session_conn, _ = conns
    _insert(mem_conn, "我是测试用户", dims=["identity"])
    _insert(mem_conn, "最近在折腾 k8s 部署", dims=["focus"])

    res = inject_operation(mem_conn, cfg)

    assert isinstance(res, OperationResult)
    assert res.ok is True
    assert res.error_code is None
    data = res.data
    assert isinstance(data["blocks"], list) and len(data["blocks"]) >= 1
    assert data["stats"]["profile"] == DEFAULT_INJECT_PROFILE == "i1i2i3"
    assert data["stats"]["layers"] == ["i1", "i2", "i3"]
    assert "mode" not in data["stats"]
    assert "tier0" not in data
    assert "tier0_present" not in data["stats"]
    assert any("我是测试用户" in item for item in _block_items(data["blocks"]))


# ---------- 2. custom_filter = I3 ----------


def test_inject_custom_filter_feeds_i3(conns, cfg):
    """custom_filter 只喂 I3 段：不污染 I1/I2，stats.i3_count 记账。"""
    mem_conn, _session_conn, _ = conns
    _insert(mem_conn, "目标 A 进行中", dims=["goals"], time_velocity="dynamic", ttl_days=90)
    _insert(mem_conn, "我是测试用户", dims=["identity"])

    res = inject_operation(
        mem_conn, cfg, custom_filter={"dimensions": ["goals"]},
    )

    assert res.ok is True
    data = res.data
    assert data["stats"]["i3_count"] == 1
    assert data["stats"]["queries"] == 3  # I2 两查询 + I3 一查询
    i3 = _block_by_kind(data["blocks"], "i3")
    assert i3 is not None
    assert "目标 A 进行中" in _block_items([i3])
    # identity 只可能在 I1 段，不应出现在 I3
    assert "我是测试用户" not in _block_items([i3])
    # memory_types 别名
    res2 = inject_operation(
        mem_conn, cfg, custom_filter={"memory_types": ["identity"]},
    )
    assert res2.ok is True
    i3b = _block_by_kind(res2.data["blocks"], "i3")
    assert i3b is not None
    assert "我是测试用户" in _block_items([i3b])


def test_inject_custom_filter_missing_dimensions(conns, cfg):
    mem_conn, _session_conn, _ = conns
    res = inject_operation(mem_conn, cfg, custom_filter={"match": "any"})

    assert res.ok is False
    assert res.error_code == ERR_INVALID_ARGS
    assert res.message == "custom_filter 需指定 dimensions"


def test_inject_custom_filter_unregistered_dimension(conns, cfg):
    mem_conn, _session_conn, _ = conns
    res = inject_operation(mem_conn, cfg, custom_filter={"dimensions": ["not_a_dim"]})

    assert res.ok is False
    assert res.error_code == ERR_INVALID_ARGS
    assert res.message == "未注册的维度 id: not_a_dim"


def test_inject_explicit_empty_custom_filter_invalid(conns, cfg):
    """显式传空 custom_filter → 仍按参数非法拒绝（不是静默忽略）。"""
    mem_conn, _session_conn, _ = conns
    res = inject_operation(mem_conn, cfg, custom_filter={})

    assert res.ok is False
    assert res.error_code == ERR_INVALID_ARGS
    assert res.message == "custom_filter 需指定 dimensions"


# ---------- 3. 旧 mode 值 / 未知 profile ----------


def test_legacy_mode_value_rejected_as_profile(conns, cfg):
    """旧模板名作为 profile 传入 → 自解释错误（不是静默回落）。"""
    mem_conn, _session_conn, _ = conns
    for legacy in ("daily", "coding", "work", "full"):
        res = inject_operation(mem_conn, cfg, profile=legacy)
        assert res.ok is False, legacy
        assert res.error_code == ERR_INVALID_ARGS
        assert "未知的注入 profile" in res.message


def test_mode_kwarg_no_longer_accepted(conns, cfg):
    mem_conn, _session_conn, _ = conns
    with pytest.raises(TypeError):
        inject_operation(mem_conn, cfg, mode="daily")


# ---------- 4. pipeline 异常 ----------


def test_inject_pipeline_error_is_internal(conns, cfg, monkeypatch):
    """core 卡构建抛意外异常 → ERR_INTERNAL（非参数问题不落 ERR_INVALID_ARGS）。"""
    mem_conn, _session_conn, _ = conns

    def _boom(_conn):
        raise RuntimeError("模拟拼装层崩溃")

    monkeypatch.setattr("sgme.profile.core_cards.build_core_block", _boom)

    res = inject_operation(mem_conn, cfg)

    assert res.ok is False
    assert res.error_code == ERR_INTERNAL
    assert "模拟拼装层崩溃" in res.message


# ---------- 5. 空结果 / 非空 note ----------


def test_inject_empty_result_has_note(conns, cfg):
    """空库 + 无 core 卡片 → 全空 block + stats.note 引导。"""
    mem_conn, _session_conn, _ = conns
    res = inject_operation(mem_conn, cfg)

    assert res.ok is True
    data = res.data or {}
    assert all(b["present"] is False for b in data["blocks"])
    assert "note" in data["stats"]
    assert "POST /v1/append" in data["stats"]["note"]


def test_inject_custom_filter_empty_result_has_note(conns, cfg):
    mem_conn, _session_conn, _ = conns
    res = inject_operation(mem_conn, cfg, custom_filter={"dimensions": ["goals"]})

    assert res.ok is True
    assert "note" in (res.data or {})["stats"]


def test_inject_nonempty_no_note(conns, cfg, monkeypatch):
    """有结果且 Key 齐全 → 不加 note。"""
    monkeypatch.setenv("AGNESAI_API_KEY", "test-key")
    monkeypatch.setenv("SILICONFLOW_API_KEY", "test-key")
    monkeypatch.setenv("ZHIPU_API_KEY", "test-key")
    mem_conn, _session_conn, _ = conns
    _insert(mem_conn, "我是测试用户", dims=["identity"])

    res = inject_operation(mem_conn, cfg)

    assert res.ok is True
    assert "note" not in (res.data or {})["stats"]


# ---------- 6. 单层 profile ----------


def test_single_layer_profiles(conns, cfg):
    """i1/i2/i3 各自只产出本层块（stats.i2_count/i3_count 同步归零）。"""
    mem_conn, _session_conn, _ = conns
    _insert(mem_conn, "我叫寇豆码", ["identity"])
    _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])
    _insert(mem_conn, "用户会 Rust 异步运行时调优", ["skills"])

    r1 = inject_operation(mem_conn, cfg, profile="i1")
    assert r1.ok is True
    assert [
        b.get("kind") for b in r1.data["blocks"] if b.get("kind") in ("i1", "i2", "i3")
    ] == ["i1"]
    assert r1.data["stats"]["i2_count"] == 0 and r1.data["stats"]["i3_count"] == 0

    r2 = inject_operation(mem_conn, cfg, profile="i2")
    assert r2.ok is True
    assert [
        b.get("kind") for b in r2.data["blocks"] if b.get("kind") in ("i1", "i2", "i3")
    ] == ["i2"]
    assert r2.data["stats"]["i1_tokens"] == 0

    r3 = inject_operation(
        mem_conn, cfg, profile="i3",
        custom_filter={"dimensions": ["skills"]},
    )
    assert r3.ok is True
    assert [
        b.get("kind") for b in r3.data["blocks"] if b.get("kind") in ("i1", "i2", "i3")
    ] == ["i3"]
    assert r3.data["stats"]["i2_count"] == 0
    assert "用户会 Rust 异步运行时调优" in _block_items(r3.data["blocks"])


# ---------- 7. §30.3 七卡注入：health 卡进 core 块 ----------


def test_health_card_injected_via_core_block(conns, cfg):
    """health 卡写库后，注入返回的 core_cards 块必须带出健康信息。"""
    from sgme.data import memory_card_dao

    mem_conn, _session_conn, _ = conns
    memory_card_dao.upsert_slot(
        mem_conn, "health", "慢病", "甲减", changed_by="user",
    )
    memory_card_dao.upsert_slot(
        mem_conn, "health", "用药", "每天早晨服优甲乐 50µg", changed_by="user",
    )

    res = inject_operation(mem_conn, cfg, profile="i1i2i3")

    assert res.ok is True
    assert res.data is not None
    core = _block_by_kind(res.data["blocks"], "core_cards")
    assert core is not None and core["present"] is True
    contents = [it["content"] for it in core["items"]]
    assert any("甲减" in c for c in contents)
    assert any("优甲乐" in c for c in contents)
    assert core["items"][0]["card_id"] == "health"


