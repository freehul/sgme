"""T-205 C2 测试：TTL 回填策略（ttl_policy 单一实现 + episodic/fact 规则）。

- 记忆级显式 ttl_days 永远优先；D21-33 起 ideas 不再强制 None
- episodic = min(维度默认, 30)：status 7d 维持、纯静态维 30d（不可一律 30）
- fact 案 A 变体：动态维随维度 TTL、静态维 90d
- persona/instruction 维持旧行为（动态随维度、静态 None）
- l3_adjudicate._store_memory / scene_aggregate 接线：委托后语义一致
"""
from __future__ import annotations

import pytest

from sgme.engine.ttl_policy import (
    EPISODIC_MAX_TTL_DAYS,
    FACT_STATIC_TTL_DAYS,
    backfill_ttl,
)


@pytest.fixture
def mem_conn_and_cfg(tmp_path):
    from sgme import config as sgme_config
    from sgme.data import db as db_mod, memory_dao

    cfg = sgme_config.load_config()
    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn, cfg
    conn.close()


DIMS = [
    {"id": "status", "ttl_days": 7},
    {"id": "focus", "ttl_days": 30},
    {"id": "goals", "ttl_days": 90},
    {"id": "identity", "ttl_days": None},
    {"id": "skills", "ttl_days": None},
    {"id": "preferences", "ttl_days": None},
    {"id": "ideas", "ttl_days": None},
]


def test_explicit_ttl_wins():
    assert backfill_ttl(14, ["status"], DIMS, memory_type="episodic") == 14


def test_ideas_special_case_removed():
    """D21-33：ideas 退出维度轴后，不再强制 TTL=None（按其它维度/类型正常推导）。"""
    assert backfill_ttl(None, ["ideas"], DIMS, memory_type="episodic") == EPISODIC_MAX_TTL_DAYS
    assert backfill_ttl(None, ["ideas", "goals"], DIMS, memory_type="fact") == 90
    assert backfill_ttl(14, ["ideas"], DIMS) == 14  # 显式值恢复优先


def test_episodic_takes_min_of_dim_and_30():
    # status 7d → 维持语义（不可一律 30 而延长污染）
    assert backfill_ttl(None, ["status"], DIMS, memory_type="episodic") == 7
    # status+goals → min(7, 90) = 7
    assert backfill_ttl(None, ["status", "goals"], DIMS, memory_type="episodic") == 7
    # 纯静态维度（无默认）→ 30 上限
    assert backfill_ttl(None, ["skills"], DIMS, memory_type="episodic") == EPISODIC_MAX_TTL_DAYS
    # focus 30 → min(30, 30) = 30
    assert backfill_ttl(None, ["focus"], DIMS, memory_type="episodic") == 30


def test_fact_case_a_variant():
    # 动态维随维度 TTL（fact 不享受特权）
    assert backfill_ttl(None, ["status"], DIMS, memory_type="fact") == 7
    assert backfill_ttl(None, ["goals"], DIMS, memory_type="fact") == 90
    # 静态维 → 90d 保底
    assert backfill_ttl(None, ["identity"], DIMS, memory_type="fact") == FACT_STATIC_TTL_DAYS
    assert backfill_ttl(None, ["skills"], DIMS, memory_type="fact") == FACT_STATIC_TTL_DAYS
    # 混合（静态+动态）→ 取最小（最严约束）
    assert backfill_ttl(None, ["identity", "status"], DIMS, memory_type="fact") == 7


def test_persona_instruction_legacy_behavior():
    # 动态维度默认照旧
    assert backfill_ttl(None, ["status"], DIMS, memory_type="persona") == 7
    assert backfill_ttl(None, ["status"], DIMS, memory_type="instruction") == 7
    # 静态维度 NULL（永不过期，长期资产）
    assert backfill_ttl(None, ["identity"], DIMS, memory_type="persona") is None
    assert backfill_ttl(None, ["skills"], DIMS, memory_type="instruction") is None


def test_unknown_type_legacy_behavior():
    assert backfill_ttl(None, ["status"], DIMS) == 7
    assert backfill_ttl(None, ["identity"], DIMS) is None


def test_l15_store_memory_wires_memory_type(mem_conn_and_cfg):
    """l3_adjudicate 落库链：episodic 打静态维 → 落库 ttl=30（C2 生效穿过 _store_memory）。"""
    conn, cfg = mem_conn_and_cfg
    from sgme.engine.l3_adjudicate import _store_memory

    mid = _store_memory(
        conn,
        {"content": "2026-09-20 部署了新版本网关", "memory_type": "episodic",
         "priority": 60, "time_velocity": "static",
         "dimensions": ["skills"]},
        cfg["dimensions"],
    )
    row = conn.execute(
        "SELECT ttl_days FROM memories WHERE memory_id=?", (mid,)
    ).fetchone()
    assert row[0] == EPISODIC_MAX_TTL_DAYS


# ---------- T-475：按 type_axis 分层（§10.11 TTL 按 type 分层） ----------

def test_type_axis_semantic_never_expires():
    """semantic（绑情境的事实/偏好）不随时间衰减，只被 supersede。"""
    assert backfill_ttl(None, ["status"], DIMS, memory_type="fact",
                        type_axis="semantic") is None
    assert backfill_ttl(None, ["goals"], DIMS, memory_type="persona",
                        type_axis="semantic") is None


def test_type_axis_episodic_keeps_dimension_rules():
    """episodic 仍按维度 TTL（status 7 / focus 30 / 静态维 30 上限）。"""
    assert backfill_ttl(None, ["status"], DIMS, memory_type="episodic",
                        type_axis="episodic") == 7
    assert backfill_ttl(None, ["focus"], DIMS, memory_type="episodic",
                        type_axis="episodic") == 30
    assert backfill_ttl(None, ["skills"], DIMS, memory_type="episodic",
                        type_axis="episodic") == EPISODIC_MAX_TTL_DAYS
    # type_axis 优先于 memory_type：fact + episodic 轴也走 30 上限，而不是静态 90
    assert backfill_ttl(None, ["skills"], DIMS, memory_type="fact",
                        type_axis="episodic") == EPISODIC_MAX_TTL_DAYS


def test_type_axis_procedural_and_convention_never_expire_by_time():
    """procedural 走证据门控、convention 走版本替换——都不按时间淘汰。"""
    for axis in ("procedural", "convention"):
        assert backfill_ttl(None, ["status"], DIMS, type_axis=axis) is None
        assert backfill_ttl(None, ["goals"], DIMS, type_axis=axis) is None


def test_explicit_ttl_still_wins_over_type_axis():
    """记忆级显式 ttl_days 永远优先（分层只在推导时生效）。"""
    assert backfill_ttl(14, ["status"], DIMS, memory_type="episodic",
                        type_axis="semantic") == 14
    assert backfill_ttl(14, ["status"], DIMS, type_axis="convention") == 14


def test_type_axis_unknown_or_missing_falls_back_to_legacy():
    """未分层（type_axis 缺失/未知/state）时行为不变：按 memory_type + 维度。"""
    assert backfill_ttl(None, ["status"], DIMS, memory_type="fact") == 7
    assert backfill_ttl(None, ["status"], DIMS, memory_type="fact", type_axis="状态") == 7
    assert backfill_ttl(None, ["status"], DIMS, memory_type="fact", type_axis="state") == 7


def test_type_axis_table_override_and_validation():
    """配置表可覆盖：整数=固定天数、inherit=随维度、None=不过期；非法值忽略。"""
    table = {
        "semantic": 45,
        "episodic": "inherit",
        "procedural": None,
        "convention": "bogus",
    }
    assert backfill_ttl(None, ["status"], DIMS, type_axis="semantic",
                        type_axis_days=table) == 45
    assert backfill_ttl(None, ["status"], DIMS, type_axis="episodic",
                        type_axis_days=table) == 7
    assert backfill_ttl(None, ["status"], DIMS, type_axis="procedural",
                        type_axis_days=table) is None
    # 非法值 → 回落旧行为，不当成 0 天立即过期
    assert backfill_ttl(None, ["status"], DIMS, memory_type="fact",
                        type_axis="convention", type_axis_days=table) == 7


def test_config_exposes_type_axis_ttl_table():
    """配置层：ttl.type_axis_days 缺省表必须可读，且与设计 §10.11 一致。"""
    from sgme.config import load_config

    table = load_config()["ttl"]["type_axis_days"]
    assert table["semantic"] is None
    assert table["episodic"] == "inherit"
    assert table["procedural"] is None
    assert table["convention"] is None


def test_l15_store_memory_wires_type_axis(mem_conn_and_cfg):
    """l3_adjudicate._store_memory 必须把 type_axis 传进 TTL 推导（不是只在单测里）。"""
    conn, cfg = mem_conn_and_cfg
    from sgme.engine.l3_adjudicate import _store_memory

    mid = _store_memory(
        conn,
        {"content": "用户的 NAS 部署了 SGME", "memory_type": "fact",
         "type_axis": "semantic", "priority": 60, "time_velocity": "static",
         "dimensions": ["status"]},
        cfg["dimensions"], cfg=cfg,
    )
    ttl = conn.execute("SELECT ttl_days FROM memories WHERE memory_id=?", (mid,)).fetchone()[0]
    assert ttl is None, "semantic 轴不得被 status 的 7d 维度 TTL 拉下水"

    mid2 = _store_memory(
        conn,
        {"content": "2026-09-20 部署了新版本网关", "memory_type": "fact",
         "type_axis": "episodic", "priority": 60, "time_velocity": "static",
         "dimensions": ["skills"]},
        cfg["dimensions"], cfg=cfg,
    )
    ttl2 = conn.execute("SELECT ttl_days FROM memories WHERE memory_id=?", (mid2,)).fetchone()[0]
    assert ttl2 == EPISODIC_MAX_TTL_DAYS
