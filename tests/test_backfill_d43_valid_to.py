# -*- coding: utf-8 -*-
"""tests/test_backfill_d43_valid_to.py：D-43 存量补齐工具的规划逻辑（T-520 收尾）。

工具本身默认 dry-run、只对副本操作；这里验证**规划规则**是否与 D-43 一致：
- wished → created_at + 90 天（不是「现在 + 90」——十个月前的愿望不能重新活 90 天）
- planned + 未来 occurred_at → 用计划日
- planned 其余 → 降级 inferred（notes 留原值）
- 已有 valid_to 的行、非 planned/wished 的行：一律不动
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from scripts import backfill_d43_valid_to as bf

NOW = datetime(2026, 12, 14, 0, 0, 0, tzinfo=timezone.utc)


def _row(**kw):
    base = {
        "memory_id": "m1",
        "modality": "planned",
        "occurred_at": None,
        "valid_to": None,
        "certainty": "confirmed",
        "notes": None,
        "created_at": "2026-06-01T00:00:00Z",
    }
    base.update(kw)
    return base


def test_wished_uses_created_at_not_now():
    """wished 的 90 天窗从写下那一刻起算。"""
    p = bf.plan_row(_row(modality="wished", created_at="2026-06-01T00:00:00Z"), now=NOW)
    assert p is not None
    assert p["valid_to"] == "2026-08-30T00:00:00Z", p
    assert p["certainty"] is None


def test_planned_future_gets_valid_to():
    future = (NOW + timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
    p = bf.plan_row(_row(occurred_at=future), now=NOW)
    assert p is not None and p["valid_to"] == future and p["certainty"] is None


def test_planned_without_future_date_downgrades():
    p = bf.plan_row(_row(occurred_at=None), now=NOW)
    assert p is not None
    assert p["certainty"] == "inferred"
    assert p["valid_to"] is None
    assert "原 certainty=confirmed" in p["note"], "必须留可还原的原值"


def test_planned_past_date_downgrades():
    past = (NOW - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    p = bf.plan_row(_row(occurred_at=past), now=NOW)
    assert p is not None and p["certainty"] == "inferred"


def test_existing_valid_to_untouched():
    assert bf.plan_row(_row(valid_to="2027-01-01T00:00:00Z"), now=NOW) is None


def test_other_modalities_untouched():
    for m in ("done", "quoted", "unknown", "", None):
        assert bf.plan_row(_row(modality=m), now=NOW) is None, m


def test_already_inferred_planned_untouched():
    """已是 inferred 的计划不用再降（避免刷一堆无意义 notes）。"""
    assert bf.plan_row(_row(certainty="inferred"), now=NOW) is None


def test_summarize_counts():
    plans = [
        {"memory_id": "a", "valid_to": "2027-01-01T00:00:00Z", "certainty": None, "note": ""},
        {"memory_id": "b", "valid_to": None, "certainty": "inferred", "note": ""},
        {"memory_id": "c", "valid_to": None, "certainty": "inferred", "note": ""},
    ]
    assert bf.summarize(plans) == {"total": 3, "set_valid_to": 1, "downgrade_inferred": 2}


def test_refuses_production_path(tmp_path):
    """护栏：生产路径必须被拒绝（与 backfill_2_1 同一口径）。"""
    rc = bf.main(["/data/data"])
    assert rc == 2


def test_apply_on_copy(tmp_path):
    """副本上真实跑一遍：wished 补有效期、planned 无日期降级且 notes 留痕。"""
    import sqlite3

    from sgme.data import db

    data_dir = tmp_path / "data"
    conn = db.connect_memory(data_dir)
    conn.execute(
        "INSERT INTO memories(memory_id, content, memory_type, priority, time_velocity,"
        " created_at, updated_at, status, modality, certainty, notes)"
        " VALUES ('w','愿望', 'fact', 50, 'static', '2026-06-01T00:00:00Z',"
        " '2026-06-01T00:00:00Z', 'active', 'wished', 'confirmed', NULL)"
    )
    conn.execute(
        "INSERT INTO memories(memory_id, content, memory_type, priority, time_velocity,"
        " created_at, updated_at, status, modality, certainty, notes)"
        " VALUES ('p','计划', 'fact', 50, 'static', '2026-06-01T00:00:00Z',"
        " '2026-06-01T00:00:00Z', 'active', 'planned', 'confirmed', '原备注')"
    )
    conn.commit()
    conn.close()

    assert bf.main([str(data_dir), "--apply"]) == 0

    check = sqlite3.connect(str(data_dir / "memory.db"))
    check.row_factory = sqlite3.Row
    w = check.execute("SELECT valid_to, certainty FROM memories WHERE memory_id='w'").fetchone()
    p = check.execute("SELECT valid_to, certainty, notes FROM memories WHERE memory_id='p'").fetchone()
    check.close()
    assert w["valid_to"] == "2026-08-30T00:00:00Z"
    assert w["certainty"] == "confirmed", "补有效期不该动 certainty"
    assert p["certainty"] == "inferred"
    assert "原备注" in str(p["notes"]) and "backfill-d43" in str(p["notes"])
