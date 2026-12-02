"""tests/test_inject_i1_i2_i3.py：2.1 注入分层 I1/I2/I3（WP5a，方案 V2.2 §7.1-7.3）。

覆盖：
1. I1 缓存：同一 role 两次生成第二次命中缓存（_fetch_core_rows 调用计数=1、
   cache_key 一致）；行更新（updated_at 变）必失效
2. 换 role_id 必失效（G-P2）
3. I1 路径 LLM 调用次数 == 0（monkeypatch sgme.llm.provider 计数）
4. G-P4 锁：总预算压到极小（budget=1）时 I1 块仍完整出现，被截的是 I2/I3
5. N-7：无 active 角色 → stats.role_missing=true 且无「角色基线」行；
   有 active 角色 → 基线行出现且 role_missing=false
6. I2 窗口：focus 31 天前的行不出现（i2_focus_days=30）、status 8 天前的行
   不出现（i2_status_days=7）；窗口内行正常出现
7. I3：custom_filter 显式传入 → i3_count>0；未注册维度 → ERR_INVALID_ARGS
8. 未知 profile → ERR_INVALID_ARGS
"""
from __future__ import annotations

import sqlite3
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.engine import i1_gen
from sgme.operations.errors import ERR_INVALID_ARGS
from sgme.operations.inject import inject as inject_operation


# ---------- fixtures ----------


@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def conns(tmp_path, cfg):
    """memory.db 连接（隔离 tmp_path；注入路径不依赖 FTS）。"""
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    yield mem_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


@pytest.fixture(autouse=True)
def _reset_i1_cache(monkeypatch):
    """测试间重置 i1_gen 模块级 LRU 缓存（防跨测试脏命中）。"""
    monkeypatch.setattr(i1_gen, "_I1_CACHE", OrderedDict())


# ---------- 工具 ----------


def _insert(mem_conn: sqlite3.Connection, content: str, dims: list[str]) -> str:
    return memory_dao.insert_memory(
        mem_conn, content=content, memory_type="fact",
        priority=90, time_velocity="static", ttl_days=None,
        dimension_ids=dims,
    )


def _set_scope_user(mem_conn: sqlite3.Connection, mid: str) -> str:
    mem_conn.execute(
        "UPDATE memories SET scope='user' WHERE memory_id=?", (mid,),
    )
    mem_conn.commit()
    return mid


def _set_updated_at(mem_conn: sqlite3.Connection, mid: str, days_ago: int) -> None:
    ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    mem_conn.execute(
        "UPDATE memories SET updated_at=? WHERE memory_id=?", (ts, mid),
    )
    mem_conn.commit()
    return ts


def _block_by_kind(blocks: list[dict], kind: str) -> dict | None:
    return next((b for b in blocks if b.get("kind") == kind), None)


def _item_contents(block: dict | None) -> list[str]:
    if not block:
        return []
    return [it.get("content", "") for it in block.get("items") or []]


# ---------- 1. I1 缓存 ----------


def test_i1_cache_hit_same_role(conns, monkeypatch):
    """同一 role 两次生成：第二次命中缓存（内容查询计数=1、cache_key 一致）。"""
    mem_conn = conns
    _set_scope_user(mem_conn, _insert(mem_conn, "我叫寇豆码，是一名工程师", ["identity"]))

    calls = {"n": 0}
    orig = i1_gen._fetch_core_rows

    def counting(conn):
        calls["n"] += 1
        return orig(conn)

    monkeypatch.setattr(i1_gen, "_fetch_core_rows", counting)

    r1 = i1_gen.generate_i1(mem_conn, role_id=None)
    r2 = i1_gen.generate_i1(mem_conn, role_id=None)

    assert calls["n"] == 1  # 第二次走缓存，未再执行内容查询
    assert r1["cache_key"] == r2["cache_key"]
    assert r1["cache_key"] is not None
    assert r1["blocks"] == r2["blocks"]


def test_i1_cache_invalidated_by_row_update(conns, monkeypatch):
    """行更新（updated_at 变）必失效：第三次生成重新执行内容查询。"""
    mem_conn = conns
    mid = _set_scope_user(mem_conn, _insert(mem_conn, "我叫寇豆码", ["identity"]))

    calls = {"n": 0}
    orig = i1_gen._fetch_core_rows

    def counting(conn):
        calls["n"] += 1
        return orig(conn)

    monkeypatch.setattr(i1_gen, "_fetch_core_rows", counting)

    i1_gen.generate_i1(mem_conn, role_id=None)
    i1_gen.generate_i1(mem_conn, role_id=None)
    assert calls["n"] == 1

    # 更新身份行 → updated_at 变为与插入时刻不同的值 → 缓存必失效
    mem_conn.execute(
        "UPDATE memories SET updated_at=? WHERE memory_id=?",
        ("2026-01-02T00:00:00Z", mid),
    )
    mem_conn.commit()
    r3 = i1_gen.generate_i1(mem_conn, role_id=None)
    assert calls["n"] == 2
    assert r3["cache_key"] is not None


# ---------- 2. 换 role_id 必失效（G-P2） ----------


def test_i1_cache_invalidated_by_role_change(conns, monkeypatch):
    mem_conn = conns
    _set_scope_user(mem_conn, _insert(mem_conn, "我叫寇豆码", ["identity"]))

    calls = {"n": 0}
    orig = i1_gen._fetch_core_rows

    def counting(conn):
        calls["n"] += 1
        return orig(conn)

    monkeypatch.setattr(i1_gen, "_fetch_core_rows", counting)

    r1 = i1_gen.generate_i1(mem_conn, role_id="alpha")
    r2 = i1_gen.generate_i1(mem_conn, role_id="beta")

    assert calls["n"] == 2  # 换 role_id 必失效，不允许复用
    assert r1["cache_key"] != r2["cache_key"]


# ---------- 3. I1 路径零 LLM ----------


def test_i1_path_zero_llm_calls(conns, cfg, monkeypatch):
    """I1 生成与 profile="i1i2i3" 注入全程 LLM 调用次数 == 0。"""
    import sgme.llm.provider as llm_provider

    calls = {"n": 0}

    def _boom(*args, **kwargs):
        calls["n"] += 1
        raise AssertionError("I1 路径不得调用 LLM")

    monkeypatch.setattr(llm_provider, "call_openai_compatible", _boom)

    mem_conn = conns
    _set_scope_user(mem_conn, _insert(mem_conn, "我叫寇豆码", ["identity"]))

    r = i1_gen.generate_i1(mem_conn, role_id=None)
    assert r["blocks"]

    res = inject_operation(mem_conn, cfg, profile="i1i2i3")
    assert res.ok is True
    assert calls["n"] == 0


# ---------- 4. G-P4：I1 不可截尾 ----------


def test_i1_never_trimmed_under_tiny_budget(conns, cfg):
    """总预算压到 1：I1 块仍完整出现，被截的是 I2/I3（i2_count/i3_count=0）。"""
    mem_conn = conns
    _set_scope_user(mem_conn, _insert(mem_conn, "我叫寇豆码", ["identity"]))
    _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])  # I2 候选（窗口内）

    res = inject_operation(mem_conn, cfg, profile="i1i2i3", max_tokens=1)

    assert res.ok is True
    stats = res.data["stats"]
    i1_block = _block_by_kind(res.data["blocks"], "i1")
    assert i1_block is not None
    assert i1_block["present"] is True
    assert len(i1_block["items"]) == 1  # 唯一身份行完整保留
    assert stats["budget_left_after_i1"] == 0
    assert stats["i2_count"] == 0
    assert stats["i3_count"] == 0
    assert stats["budget_unmet"] is True
    assert _block_by_kind(res.data["blocks"], "i2") is None


# ---------- 5. N-7：角色缺失 / 角色基线 ----------


def test_role_missing_no_baseline_line(conns, cfg):
    """无 active 角色：stats.role_missing=true 且 I1 无「角色基线」行。"""
    mem_conn = conns
    _set_scope_user(mem_conn, _insert(mem_conn, "我叫寇豆码", ["identity"]))

    res = inject_operation(mem_conn, cfg, profile="i1i2i3")

    assert res.ok is True
    stats = res.data["stats"]
    assert stats["role_missing"] is True
    lines = _item_contents(_block_by_kind(res.data["blocks"], "i1"))
    assert lines
    assert all(not line.startswith("角色基线：") for line in lines)


def test_role_baseline_line_when_active_role(conns, cfg):
    """有 active 角色：I1 含「角色基线」行（取角色卡 description 第一句）。"""
    from sgme.care.roles import save_role, set_active_role

    mem_conn = conns
    save_role(
        sgme_config.ROLES_DIR, "testa",
        {
            "spec": "chara_card_v2",
            "spec_version": "2.0",
            "data": {"name": "小艾", "description": "用户的AI工程师伙伴。负责写代码。"},
        },
    )
    set_active_role("testa", data_dir=sgme_config.DATA_DIR)
    _set_scope_user(mem_conn, _insert(mem_conn, "我叫寇豆码", ["identity"]))

    res = inject_operation(mem_conn, cfg, profile="i1i2i3")

    assert res.ok is True
    stats = res.data["stats"]
    assert stats["role_missing"] is False
    lines = _item_contents(_block_by_kind(res.data["blocks"], "i1"))
    baseline = [line for line in lines if line.startswith("角色基线：")]
    assert len(baseline) == 1
    assert "用户的AI工程师伙伴" in baseline[0]


# ---------- 6. I2 窗口（G-S2 TTL 对齐） ----------


def test_i2_focus_and_status_windows(conns, cfg):
    """focus 31 天前的行不出现（窗口 30 天）；status 8 天前的行不出现（窗口 7 天）。"""
    mem_conn = conns
    mid_focus_recent = _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])
    mid_focus_old = _insert(mem_conn, "上个月还在研究虚拟化方案", ["focus"])
    _set_updated_at(mem_conn, mid_focus_old, days_ago=31)
    mid_status_stale = _insert(mem_conn, "服务器状态：磁盘告警已处理完毕", ["status"])
    _set_updated_at(mem_conn, mid_status_stale, days_ago=8)

    res = inject_operation(mem_conn, cfg, profile="i1i2i3")

    assert res.ok is True
    stats = res.data["stats"]
    i2_block = _block_by_kind(res.data["blocks"], "i2")
    contents = _item_contents(i2_block)
    assert "最近在折腾 k8s 部署" in contents  # 窗口内
    assert "上个月还在研究虚拟化方案" not in contents  # 31 天 > i2_focus_days=30
    assert "服务器状态：磁盘告警已处理完毕" not in contents  # 8 天 > i2_status_days=7
    assert stats["i2_count"] == 1


# ---------- 7. I3 按需（custom_filter） ----------


def test_i3_from_custom_filter(conns, cfg):
    mem_conn = conns
    _insert(mem_conn, "用户会 Rust 异步运行时调优", ["skills"])

    res = inject_operation(
        mem_conn, cfg, profile="i1i2i3",
        custom_filter={"dimensions": ["skills"], "limit": 5},
    )

    assert res.ok is True
    stats = res.data["stats"]
    assert stats["i3_count"] == 1
    i3_block = _block_by_kind(res.data["blocks"], "i3")
    assert "用户会 Rust 异步运行时调优" in _item_contents(i3_block)


def test_i3_custom_filter_unregistered_dimension_rejected(conns, cfg):
    res = inject_operation(
        mem_conn := conns, cfg, profile="i1i2i3",
        custom_filter={"dimensions": ["not_a_dimension"]},
    )
    assert res.ok is False
    assert res.error_code == ERR_INVALID_ARGS


# ---------- 9. 跨段去重（I3 让位 I2，QA 建议） ----------


def test_i3_yields_to_i2_on_collision(conns, cfg):
    """I3 与 I2 撞同一条记忆：I3 侧剔除，stats.i3_deduped≥1，i3_count 不含该条。"""
    mem_conn = conns
    # 同一条记忆同时命中 I2（focus 窗口内）与 I3（custom_filter 同维度）
    _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])

    res = inject_operation(
        mem_conn, cfg, profile="i1i2i3",
        custom_filter={"dimensions": ["focus"], "limit": 5},
    )

    assert res.ok is True
    stats = res.data["stats"]
    assert stats["i2_count"] == 1
    assert stats["i3_count"] == 0  # I3 让位：撞键整条剔除
    assert stats["i3_deduped"] >= 1
    # 内容只出现在 I2 段，不重复出现在 I3 段
    i2_block = _block_by_kind(res.data["blocks"], "i2")
    i3_block = _block_by_kind(res.data["blocks"], "i3")
    assert "最近在折腾 k8s 部署" in _item_contents(i2_block)
    assert i3_block is None


def test_no_collision_behavior_unchanged(conns, cfg):
    """不撞时行为不变：I2/I3 各自条目齐全，i3_deduped=0。"""
    mem_conn = conns
    _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])          # I2 候选
    _insert(mem_conn, "用户会 Rust 异步运行时调优", ["skills"])      # 仅 I3 候选

    res = inject_operation(
        mem_conn, cfg, profile="i1i2i3",
        custom_filter={"dimensions": ["skills"], "limit": 5},
    )

    assert res.ok is True
    stats = res.data["stats"]
    assert stats["i2_count"] == 1
    assert stats["i3_count"] == 1
    assert stats["i3_deduped"] == 0
    i2_block = _block_by_kind(res.data["blocks"], "i2")
    i3_block = _block_by_kind(res.data["blocks"], "i3")
    assert "最近在折腾 k8s 部署" in _item_contents(i2_block)
    assert "用户会 Rust 异步运行时调优" in _item_contents(i3_block)


# ---------- 8. 未知 profile ----------


def test_unknown_profile_rejected(conns, cfg):
    res = inject_operation(conns, cfg, profile="legacy_mode")
    assert res.ok is False
    assert res.error_code == ERR_INVALID_ARGS
    assert "未知的注入 profile" in (res.message or "")


# ---------- 10. D21-31：4 模板降为维度白名单 ----------


def test_i2_respects_template_dimension_whitelist(conns, cfg, monkeypatch):
    """I2 只查模板 memory_types 并集内的维度（白名单剔除 status → 不出现）。"""
    from sgme.profile import template as template_mod

    mem_conn = conns
    _insert(mem_conn, "最近在折腾 k8s 部署", ["focus"])
    _insert(mem_conn, "服务器状态：磁盘告警已处理完毕", ["status"])

    monkeypatch.setattr(
        template_mod, "load_dimension_whitelist", lambda dimensions=None: {"focus"},
    )

    res = inject_operation(mem_conn, cfg, profile="i2")

    assert res.ok is True
    contents = _item_contents(_block_by_kind(res.data["blocks"], "i2"))
    assert "最近在折腾 k8s 部署" in contents
    assert "服务器状态：磁盘告警已处理完毕" not in contents
    assert res.data["stats"]["i2_count"] == 1


def test_template_whitelist_union_covers_i2_dimensions():
    """内置 4 模板的维度白名单并集覆盖 I2 的 focus/status（D21-31）。"""
    from sgme import config as sgme_config
    from sgme.profile import template as template_mod

    cfg = sgme_config.load_config()
    whitelist = template_mod.load_dimension_whitelist(cfg["dimensions"])
    assert {"focus", "status"} <= whitelist
