"""test_health_care_scan.py：heartbeat care 产出水位检查测试（T-210）。

背景：heartbeat（10 分钟）此前只查提炼水位，不查 care 产出——Dream 停摆/禁用
时 care_* 信号整体哑火且无独立告警。本模块给 check_heartbeat 补 care 扫描水位：
- 最近 care 扫描时间（care_scan_state，缺省回退 signal_events 最近 care_* 事件）
- 超阈值（care.scan_stale_hours，默认 25h）→ anomaly_warn（source=care_scan_stalled）
- 从未扫描过 / care.enabled=false → 不告警（对齐 T-144 空库首启不误报）
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import signal_dao
from sgme.engine import health as health_mod


@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def mem_conn(tmp_path, cfg):
    from sgme.data import memory_dao

    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


@pytest.fixture
def session_conn(tmp_path):
    conn = db_mod.connect_session(tmp_path)
    yield conn
    conn.close()


def _iso(hours_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _ok_client():
    def handler(req):
        return httpx.Response(200, json={"data": []})

    return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)


def _anomaly_count(mem_conn, source: str | None = None) -> int:
    sql = "SELECT COUNT(*) AS c FROM signal_events WHERE type='anomaly_warn'"
    params: list = []
    if source is not None:
        sql += " AND source=?"
        params.append(source)
    return mem_conn.execute(sql, params).fetchone()["c"]


# ---------- check_care_scan 单测 ----------

def test_care_scan_never_scanned_no_alert(mem_conn, session_conn, cfg):
    """从未扫描过 → never_scanned、不告警（新库首启不误报）。"""
    cli = _ok_client()
    result = health_mod.check_heartbeat(mem_conn, session_conn, cfg, client=cli)

    info = result["care_scan"]
    assert info["state"] == "never_scanned"
    assert info["stale"] is False
    assert info["last_scan_at"] is None
    assert _anomaly_count(mem_conn, "care_scan_stalled") == 0
    cli.close()


def test_care_scan_fresh_state_ok(mem_conn, cfg):
    """最近扫描水位新鲜 → state=ok、stale=False。"""
    signal_dao.set_care_scan_state(mem_conn, _iso(1))

    info = health_mod.check_care_scan(mem_conn, cfg)

    assert info["state"] == "ok"
    assert info["stale"] is False
    assert info["age_hours"] is not None and info["age_hours"] < 2


def test_care_scan_stale_state_warns(mem_conn, session_conn, cfg):
    """扫描水位超阈值（30h > 25h）→ stale + anomaly_warn（source=care_scan_stalled）。"""
    signal_dao.set_care_scan_state(mem_conn, _iso(30))

    info = health_mod.check_care_scan(mem_conn, cfg)
    assert info["stale"] is True
    assert info["state"] == "stale"

    cli = _ok_client()
    result = health_mod.check_heartbeat(mem_conn, session_conn, cfg, client=cli)
    cli.close()

    assert result["care_scan"]["stale"] is True
    # care 水位独立告警，不翻转提炼 heartbeat_ok（避免 healthcheck 误判不健康）
    assert result["heartbeat_ok"] is True
    assert _anomaly_count(mem_conn, "care_scan_stalled") == 1
    row = mem_conn.execute(
        "SELECT payload FROM signal_events WHERE source='care_scan_stalled'"
    ).fetchone()
    payload = json.loads(row["payload"])
    assert payload["threshold_hours"] == 25
    assert payload["last_scan_at"] is not None


def test_care_scan_disabled_skips_alert(mem_conn, cfg):
    """care.enabled=false → state=disabled、即使水位很旧也不告警。"""
    cfg2 = {**cfg, "care": {**cfg.get("care", {}), "enabled": False}}
    signal_dao.set_care_scan_state(mem_conn, _iso(100))

    info = health_mod.check_care_scan(mem_conn, cfg2)

    assert info["state"] == "disabled"
    assert info["stale"] is False


def test_care_scan_falls_back_to_signal_events(mem_conn, cfg):
    """无扫描水位行时回退 signal_events 最近 care_* 事件（老库升级即生效）。"""
    signal_dao.insert_event(
        mem_conn, "care-old", "care_daily", "care",
        json.dumps({"date": "2026-01-01"}), ts=_iso(30),
    )
    info = health_mod.check_care_scan(mem_conn, cfg)
    assert info["stale"] is True
    assert info["watermark_source"] == "signal_events"

    # 新事件写入后水位回新 → 不再 stale
    signal_dao.insert_event(
        mem_conn, "care-new", "care_daily", "care",
        json.dumps({"date": "2026-01-02"}), ts=_iso(1),
    )
    info2 = health_mod.check_care_scan(mem_conn, cfg)
    assert info2["stale"] is False
    assert info2["state"] == "ok"


def test_care_scan_threshold_configurable(mem_conn, cfg):
    """阈值可配置（care.scan_stale_hours=2 时 3h 前即告警）。"""
    cfg2 = {**cfg, "care": {**cfg.get("care", {}), "scan_stale_hours": 2}}
    signal_dao.set_care_scan_state(mem_conn, _iso(3))

    info = health_mod.check_care_scan(mem_conn, cfg2)

    assert info["threshold_hours"] == 2
    assert info["stale"] is True
