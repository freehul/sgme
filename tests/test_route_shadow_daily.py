# -*- coding: utf-8 -*-
"""tests/test_route_shadow_daily.py：影子观察按日聚合与 enforce 门槛判定（T-511🔴-2）。

背景（审查 2026-12-09）：`routing._shadow_compare` 的三计数被调用方丢弃，
设计文档写死的「shadow 不一致率 <10% 连续 3 天」无法计算。本表补上落点。

验收：
1. `bump` 按日累加（同一天多次调用累加而非覆盖），total=0 不写行；
2. `mismatch_rate` 无样本返回 None（**不当作 0**）；
3. `consecutive_ok` 四态判定：ok / missing（断档）/ short_sample（样本不足）/ over_threshold；
4. pipeline 接线：`dispatch_after_persist` 返回有样本的 stats → 当天行被累加；
5. 老库迁移幂等：重复 init 不报错、表存在。
"""

from __future__ import annotations

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_dao, route_shadow_dao


@pytest.fixture
def conn(tmp_path):
    c = db_mod.connect_memory(tmp_path)
    cfg = config.load_config()
    memory_dao.import_registry(c, cfg["dimensions"], cfg["aliases"])
    yield c
    db_mod.close(c)


# ---------- 1. bump 累加 ----------

def test_bump_accumulates_same_day(conn):
    route_shadow_dao.bump(conn, total=10, agree=9, mismatch=1, day="2026-12-09")
    row = route_shadow_dao.bump(conn, total=20, agree=18, mismatch=2, day="2026-12-09")
    assert row is not None
    assert row["total"] == 30
    assert row["agree"] == 27
    assert row["mismatch"] == 3


def test_bump_zero_total_writes_nothing(conn):
    assert route_shadow_dao.bump(conn, total=0, agree=0, mismatch=0, day="2026-12-09") is None
    assert conn.execute("SELECT COUNT(*) AS n FROM route_shadow_daily").fetchone()["n"] == 0


def test_bump_separate_days(conn):
    route_shadow_dao.bump(conn, total=10, agree=10, mismatch=0, day="2026-12-08")
    route_shadow_dao.bump(conn, total=10, agree=9, mismatch=1, day="2026-12-09")
    assert conn.execute("SELECT COUNT(*) AS n FROM route_shadow_daily").fetchone()["n"] == 2


# ---------- 2. mismatch_rate ----------

def test_mismatch_rate_none_when_no_sample(conn):
    """无样本必须是 None，不能当 0——否则断档日会被误判为「完美达标」。"""
    assert route_shadow_dao.mismatch_rate(conn, day="2026-12-09") is None


def test_mismatch_rate_value(conn):
    route_shadow_dao.bump(conn, total=100, agree=95, mismatch=5, day="2026-12-09")
    assert route_shadow_dao.mismatch_rate(conn, day="2026-12-09") == 0.05


# ---------- 3. consecutive_ok 四态 ----------

def _fill(conn, day: str, total: int, mismatch: int) -> None:
    route_shadow_dao.bump(conn, total=total, agree=total - mismatch, mismatch=mismatch, day=day)


def test_consecutive_ok_passes(conn):
    for d in ("2026-12-07", "2026-12-08", "2026-12-09"):
        _fill(conn, d, 100, 5)  # 5% < 10%
    res = route_shadow_dao.consecutive_ok(conn, days=3, today="2026-12-09")
    assert res["ok"] is True
    assert [s["verdict"] for s in res["series"]] == ["ok", "ok", "ok"]


def test_consecutive_ok_missing_day_fails(conn):
    """观察期断档 → 不算连续（缺 12-08）。"""
    _fill(conn, "2026-12-09", 100, 5)
    _fill(conn, "2026-12-07", 100, 5)
    res = route_shadow_dao.consecutive_ok(conn, days=3, today="2026-12-09")
    assert res["ok"] is False
    assert res["series"][1]["verdict"] == "missing"


def test_consecutive_ok_short_sample_fails(conn):
    """日样本不足（< min_total）→ 比率不可信，判不达标。"""
    for d in ("2026-12-07", "2026-12-08", "2026-12-09"):
        _fill(conn, d, 10, 0)
    res = route_shadow_dao.consecutive_ok(conn, days=3, min_total=30, today="2026-12-09")
    assert res["ok"] is False
    assert all(s["verdict"] == "short_sample" for s in res["series"])


def test_consecutive_ok_over_threshold_fails(conn):
    """某天 20% ≥ 10% → 不达标（其余两天达标也不行）。"""
    _fill(conn, "2026-12-07", 100, 5)
    _fill(conn, "2026-12-08", 100, 20)
    _fill(conn, "2026-12-09", 100, 5)
    res = route_shadow_dao.consecutive_ok(conn, days=3, today="2026-12-09")
    assert res["ok"] is False
    assert res["series"][1]["verdict"] == "over_threshold"


# ---------- 4. pipeline 接线 ----------

def test_pipeline_writes_shadow_counts(conn, monkeypatch):
    """dispatch_after_persist 返回有样本的 stats → 当天行被累加。"""
    from sgme.engine import routing as routing_mod

    monkeypatch.setattr(
        routing_mod, "dispatch_after_persist",
        lambda *a, **k: {"shadow_total": 7, "shadow_agree": 6, "shadow_mismatch": 1},
    )
    result = type("R", (), {"memories": [{"memory_id": "m1"}], "file_id": "f1"})()
    from sgme.engine import pipeline

    pipeline._dispatch_after_persist_safe(result, conn, {"refine": {}})

    row = route_shadow_dao.get_day(conn, route_shadow_dao._utc_day())
    assert row is not None
    assert row["total"] == 7
    assert row["mismatch"] == 1


def test_pipeline_ignores_zero_sample(conn, monkeypatch):
    """无样本批次不写行（避免每天刷空行）。"""
    from sgme.engine import routing as routing_mod

    monkeypatch.setattr(
        routing_mod, "dispatch_after_persist",
        lambda *a, **k: {"shadow_total": 0, "shadow_agree": 0, "shadow_mismatch": 0},
    )
    result = type("R", (), {"memories": [], "file_id": "f2"})()
    from sgme.engine import pipeline

    pipeline._dispatch_after_persist_safe(result, conn, {"refine": {}})
    assert conn.execute("SELECT COUNT(*) AS n FROM route_shadow_daily").fetchone()["n"] == 0


# ---------- 5. 老库迁移幂等 ----------

def test_migration_idempotent(tmp_path):
    db_mod.init_databases(tmp_path)
    db_mod.init_databases(tmp_path)  # 重复初始化不报错
    c = db_mod.connect_memory(tmp_path)
    tables = {r["name"] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    assert "route_shadow_daily" in tables
    db_mod.close(c)
