# -*- coding: utf-8 -*-
"""tests/test_card_mode_ttl.py：波次 2 卡模式 TTL 灰度开关（T-488）。

开关 ``ttl.card_mode.enabled`` 默认关（现行行为字节不变）；开启后四项变更：
1. TTL 分档切 §30.12（semantic None / episodic 90 / procedural 30 /
   convention 7 / state 7；type_axis 缺失仍走旧规则，存量 NULL 不受影响）；
2. route_rules 放行 state（入流水 route=memory，不再 discard）；
3. 注入侧移除 TTL 硬过滤（lifecycle / inject_tier / 闸门 A 条件保留）；
4. record_inject 命中写 ttl_renewed_at（只对 ttl_days 非 NULL 的记忆，
   搜索命中链路保持只读不动）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from sgme import config as cfg_mod
from sgme.data import db as db_mod
from sgme.data import memory_dao, memory_stats_dao
from sgme.engine import route_rules
from sgme.engine.ttl_policy import CARD_MODE_TYPE_AXIS_DAYS, backfill_ttl


DIMS = [
    {"id": "status", "ttl_days": 7},
    {"id": "focus", "ttl_days": 30},
    {"id": "goals", "ttl_days": 90},
    {"id": "identity", "ttl_days": None},
]


def _iso(days_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _seed(
    conn,
    memory_id: str,
    *,
    ttl_days: int | None = 7,
    updated_days: float = 0,
    lifecycle: str | None = None,
    inject_tier: str | None = None,
    modality: str | None = None,
    valid_to: str | None = None,
) -> None:
    ts = _iso(updated_days)
    conn.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity,"
        " ttl_days, created_at, updated_at, status, lifecycle, inject_tier, modality, valid_to)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            memory_id, f"内容-{memory_id}", "episodic", 50, "dynamic",
            ttl_days, ts, ts, "active", lifecycle, inject_tier, modality, valid_to,
        ),
    )
    conn.execute(
        "INSERT INTO memory_tags (memory_id, dimension_id) VALUES (?, 'status')",
        (memory_id,),
    )


@pytest.fixture
def mem(tmp_path):
    """memory.db + 覆盖 TTL/生命周期/锚点/闸门A 五种形态的种子记忆。"""
    conn = db_mod.connect_memory(tmp_path)
    conn.execute(
        "INSERT INTO dimension_registry (id, display_name, category, time_velocity,"
        " ttl_days, created_at) VALUES ('status', '状态', '动态', 'dynamic', 7, ?)",
        (_iso(),),
    )
    _seed(conn, "m_fresh", ttl_days=7, updated_days=0)
    _seed(conn, "m_expired", ttl_days=7, updated_days=30)          # TTL 已到期
    _seed(conn, "m_forever", ttl_days=None, updated_days=365)      # 无 TTL，永不过期
    _seed(conn, "m_archived", ttl_days=7, updated_days=0, lifecycle="archived")
    _seed(conn, "m_anchor", ttl_days=7, updated_days=0, inject_tier="anchor")
    _seed(
        conn, "m_planned", ttl_days=7, updated_days=0,
        modality="planned", valid_to=_iso(5),
    )
    conn.commit()
    yield conn
    conn.close()


# ---------- 1. TTL 分档 ----------

def test_default_off_keeps_legacy_type_axis_table():
    """开关关：出厂配置表与 T-475 口径一致，state 未登记（走旧规则）。"""
    cfg = cfg_mod.load_config()
    assert cfg["ttl"]["card_mode"]["enabled"] is False
    assert cfg["ttl"]["type_axis_days"] == {
        "semantic": None,
        "episodic": "inherit",
        "procedural": None,
        "convention": None,
    }
    # state 不在旧表 → 按 memory_type + 维度推导（fact 打 status = 7d）
    assert backfill_ttl(None, ["status"], DIMS, memory_type="fact", type_axis="state") == 7


def test_card_mode_merge_switches_type_axis_table():
    """开关开：配置层整表替换为 §30.12 分档表。"""
    merged = cfg_mod._merge_ttl_config({"card_mode": {"enabled": True}})
    assert merged["card_mode"]["enabled"] is True
    assert merged["type_axis_days"] == CARD_MODE_TYPE_AXIS_DAYS
    # 开关关（缺省）仍用旧表
    assert cfg_mod._merge_ttl_config(None)["type_axis_days"]["episodic"] == "inherit"


def test_load_config_applies_card_mode_table(tmp_path):
    """生产加载链路：load_config(sgme_path=...) 读到开关后分档表随之切换。"""
    p = tmp_path / "sgme.yaml"
    p.write_text("ttl:\n  card_mode:\n    enabled: true\n", encoding="utf-8")
    cfg = cfg_mod.load_config(sgme_path=p)
    assert cfg["ttl"]["card_mode"]["enabled"] is True
    assert cfg["ttl"]["type_axis_days"]["episodic"] == 90
    assert cfg["ttl"]["type_axis_days"]["state"] == 7


def test_card_mode_backfill_days():
    """开关开：semantic 永久 / episodic 90 / procedural 30 / convention 7 / state 7。"""
    expected = {
        "semantic": None,
        "episodic": 90,
        "procedural": 30,
        "convention": 7,
        "state": 7,
    }
    for axis, days in expected.items():
        assert backfill_ttl(None, ["status"], DIMS, type_axis=axis, card_mode=True) == days


def test_card_mode_null_type_axis_keeps_legacy_and_explicit_ttl_wins():
    """存量 type_axis=NULL 不受影响；记忆级显式 ttl_days 永远优先。"""
    assert backfill_ttl(None, ["status"], DIMS, memory_type="episodic", card_mode=True) == 7
    assert backfill_ttl(14, ["status"], DIMS, type_axis="semantic", card_mode=True) == 14


def test_bundle_template_has_card_mode_off():
    """出厂模板同步：resources/config/sgme.yaml 带开关且默认 false。"""
    import yaml

    raw = yaml.safe_load(cfg_mod.BUNDLE_SGME_CONFIG.read_text(encoding="utf-8"))
    assert raw["ttl"]["card_mode"]["enabled"] is False


def test_card_mode_enabled_reads_cfg_dict():
    assert cfg_mod.card_mode_enabled({"ttl": {"card_mode": {"enabled": True}}}) is True
    assert cfg_mod.card_mode_enabled({"ttl": {"card_mode": {"enabled": False}}}) is False
    assert cfg_mod.card_mode_enabled({"ttl": {}}) is False


# ---------- 2. state 放行 ----------

def test_state_still_discard_when_switch_off():
    route, reason, _ = route_rules.decide_route(
        {"type": "state", "content": "这次临时用了 curl 而不是 python"},
        card_mode=False,
    )
    assert (route, reason) == ("discard", "state_not_longterm")


def test_state_routes_to_stream_when_switch_on():
    route, reason, _ = route_rules.decide_route(
        {"type": "state", "content": "这次临时用了 curl 而不是 python"},
        card_mode=True,
    )
    assert route == "memory"
    assert reason == "state_stream"


def test_forget_request_still_wins_in_card_mode():
    """S0 软遗忘短路先于 state 放行：用户要求忘记的 state 仍必须 discard。"""
    route, reason, _ = route_rules.decide_route(
        {"memory_type": "forget_request", "type_axis": "state", "content": "用户要求忘记刚才的偏好"},
        card_mode=True,
    )
    assert (route, reason) == ("discard", "forget_request")


def test_state_default_reads_switch_off_from_config():
    """不显式传 card_mode 时读配置（测试环境无配置文件 → 默认关）。"""
    route, _, _ = route_rules.decide_route(
        {"type": "state", "content": "这次临时用了 curl"}
    )
    assert route == "discard"


def test_state_default_reads_switch_on_from_config_file(tmp_path, monkeypatch):
    """配置链路接通：sgme.yaml 开开关后，不传参数的 decide_route 即放行 state。"""
    p = tmp_path / "sgme_switch_on.yaml"
    p.write_text("ttl:\n  card_mode:\n    enabled: true\n", encoding="utf-8")
    monkeypatch.setenv("SGME_CONFIG_PATH", str(p))
    route, reason, _ = route_rules.decide_route(
        {"type": "state", "content": "这次临时用了 curl"}
    )
    assert (route, reason) == ("memory", "state_stream")


def test_backfill_ttl_reads_switch_from_config_file(tmp_path, monkeypatch):
    """ttl_policy 不传表/开关时也读配置：开 → §30.12 分档生效。"""
    p = tmp_path / "sgme_switch_on.yaml"
    p.write_text("ttl:\n  card_mode:\n    enabled: true\n", encoding="utf-8")
    monkeypatch.setenv("SGME_CONFIG_PATH", str(p))
    assert backfill_ttl(None, ["status"], DIMS, type_axis="state") == 7
    assert backfill_ttl(None, ["status"], DIMS, type_axis="episodic") == 90


# ---------- 3. 注入侧 TTL 降权 ----------

def test_inject_dao_ttl_filter_default_off(mem):
    """开关关：到期记忆被 TTL 硬过滤排除（现行 SQL 不变）。"""
    rows = memory_dao.list_memories_by_dimension(mem, ["status"], include_expired=False, limit=50)
    ids = {r["memory_id"] for r in rows}
    assert "m_expired" not in ids
    assert "m_fresh" in ids and "m_forever" in ids


def test_inject_dao_card_mode_removes_ttl_filter(mem):
    """开关开：到期不再硬排除；lifecycle / inject_tier / 闸门 A 条件仍生效。"""
    rows = memory_dao.list_memories_by_dimension(
        mem, ["status"], include_expired=False, limit=50,
        skip_ttl_filter=True,
        lifecycle_active=True,
        exclude_anchor=True,
        exclude_valid_expired=True,
    )
    ids = {r["memory_id"] for r in rows}
    assert "m_expired" in ids           # 到期记忆降权保留（等 dream 置 lifecycle）
    assert "m_fresh" in ids
    assert "m_forever" in ids
    assert "m_archived" not in ids      # 生命周期谓词保留
    assert "m_anchor" not in ids        # 锚点档剥离保留
    assert "m_planned" not in ids       # 闸门 A 保留


# ---------- 4. 命中续期 ----------

def test_record_inject_does_not_renew_by_default(mem):
    ts = "2026-12-03T00:00:00Z"
    assert memory_stats_dao.record_inject(mem, "m_expired", injected_at=ts) is True
    renewed = mem.execute(
        "SELECT ttl_renewed_at FROM memories WHERE memory_id='m_expired'"
    ).fetchone()[0]
    assert renewed is None


def test_record_inject_renews_ttl_in_card_mode(mem):
    ts = "2026-12-03T00:00:00Z"
    assert memory_stats_dao.record_inject(
        mem, "m_expired", injected_at=ts, renew_ttl=True
    ) is True
    renewed = mem.execute(
        "SELECT ttl_renewed_at FROM memories WHERE memory_id='m_expired'"
    ).fetchone()[0]
    assert renewed == ts
    # 统计照常写入（续期不改变 memory_stats 语义）
    assert memory_stats_dao.get_stats(mem, "m_expired")["last_injected_at"] == ts


def test_record_inject_renew_skips_null_ttl(mem):
    """只对 ttl_days IS NOT NULL 的记忆写续期——永久记忆没有 TTL 可续。"""
    ts = "2026-12-03T00:00:00Z"
    assert memory_stats_dao.record_inject(
        mem, "m_forever", injected_at=ts, renew_ttl=True
    ) is True
    renewed = mem.execute(
        "SELECT ttl_renewed_at FROM memories WHERE memory_id='m_forever'"
    ).fetchone()[0]
    assert renewed is None


# ---------- 5. operations 注入链路（开关接线，非纯 DAO 单测） ----------

def test_inject_operation_card_mode_end_to_end(tmp_path):
    """开关开：I3 注入能取到到期记忆，且命中后写 ttl_renewed_at。"""
    from sgme.operations.inject import inject as inject_operation

    cfg = cfg_mod.load_config()
    cfg["ttl"]["card_mode"] = {"enabled": True}
    conn, _session_conn, _wiki_conn = db_mod.init_databases(tmp_path / "data")
    try:
        memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
        mid = memory_dao.insert_memory(
            conn, content="到期的临时状态", memory_type="episodic",
            priority=50, time_velocity="dynamic", ttl_days=7,
            dimension_ids=["status"],
        )
        old = _iso(30)
        conn.execute(
            "UPDATE memories SET updated_at=?, created_at=? WHERE memory_id=?",
            (old, old, mid),
        )
        conn.commit()
        res = inject_operation(
            conn, cfg, custom_filter={"dimensions": ["status"]}, profile="i3",
        )
        assert res.ok is True, res
        data = res.data or {}
        contents = [
            item["content"]
            for block in data.get("blocks", [])
            for item in block.get("items", [])
        ]
        assert "到期的临时状态" in contents
        renewed = conn.execute(
            "SELECT ttl_renewed_at FROM memories WHERE memory_id=?", (mid,)
        ).fetchone()[0]
        assert renewed is not None
    finally:
        conn.close()
