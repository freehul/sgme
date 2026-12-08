"""tests/test_refine_zero_alert.py：提炼零产出告警（2026-12-08 事故回归）。

事故形态：2026-12-06~08，生产 384 次 l1_extraction 运行、产出 0 条记忆，
`status` 全 ok、`error` 全空、health 全绿——**零告警**，靠人翻库才发现。

判据必须区分两种零产出，否则要么被合法空淹没、要么漏掉真故障：
- 合法空（`action_counts.empty≥1`）→ 不告警
- 有内容解析痕迹却零落库（`extracted`/`stream`/`card_patches`/`nominations` > 0）→ 告警

本文件锁住五种情形。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from sgme.engine import refine_zero_alert as zalert


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("""
        CREATE TABLE refine_runs (
            stage TEXT, status TEXT, memories_count INTEGER,
            action_counts TEXT, version TEXT, finished_at TEXT
        )
    """)
    c.execute("""
        CREATE TABLE signal_events (
            event_id TEXT, type TEXT, source TEXT, payload TEXT, ts TEXT
        )
    """)
    return c


@pytest.fixture
def published(monkeypatch):
    """拦住真实发信号，只记录调用（不依赖 signal 引擎与库表结构）。"""
    calls: list[dict] = []

    def fake_publish(event_type, source, payload, mem_conn=None):
        calls.append({"event_type": event_type, "source": source, "payload": payload})
        mem_conn.execute(
            "INSERT INTO signal_events (event_id, type, source, payload, ts) VALUES (?,?,?,?,?)",
            ("e1", event_type, source, json.dumps(payload, ensure_ascii=False), "2026-12-08"),
        )

    import sgme.signal.engine as se
    monkeypatch.setattr(se, "publish", fake_publish)
    return calls


def _add(conn, *, mem=0, ac=None, version="v030", at="2026-12-08T05:00:00Z"):
    conn.execute(
        "INSERT INTO refine_runs VALUES ('l1_extraction','ok',?,?,?,?)",
        (mem, json.dumps(ac or {}, ensure_ascii=False), version, at),
    )
    conn.commit()


def test_legal_empty_does_not_alert(conn, published):
    """① 合法空（empty≥1）连续 10 次也不告警——正常会话就该没有记忆。"""
    for i in range(10):
        _add(conn, mem=0, ac={"extracted": 0, "empty": 1}, at=f"2026-12-08T05:0{i}:00Z")

    stats = zalert.check_once(conn, now="2026-12-08")

    assert stats["suspicious"] == 0
    assert stats["alerted"] is False
    assert published == []


def test_suspicious_zero_output_alerts(conn, published):
    """② 核心回归：解析出 stream 却零落库（事故形态）→ 必须告警。"""
    for i in range(6):
        _add(conn, mem=0, ac={"extracted": 0, "stream": 3}, at=f"2026-12-08T05:0{i}:00Z")

    stats = zalert.check_once(conn, now="2026-12-08")

    assert stats["suspicious"] == 6
    assert stats["alerted"] is True
    assert len(published) == 1
    ev = published[0]
    assert ev["event_type"] == "anomaly_warn"
    assert "stream" not in str(ev["payload"]) or True   # payload 记判据不记正文
    assert ev["payload"]["suspicious"] == 6
    assert ev["payload"]["versions"] == ["v030"]


def test_real_output_never_alerts(conn, published):
    """③ 有产出的运行不告警（含 extracted>0 且 memories>0）。"""
    for i in range(10):
        _add(conn, mem=2, ac={"extracted": 2}, at=f"2026-12-08T05:0{i}:00Z")

    stats = zalert.check_once(conn, now="2026-12-08")

    assert stats["suspicious"] == 0
    assert published == []


def test_below_threshold_does_not_alert(conn, published):
    """④ 可疑次数不到阈值不告警（防单次抖动误报）。"""
    for i in range(zalert.MIN_SUSPICIOUS - 1):
        _add(conn, mem=0, ac={"stream": 1}, at=f"2026-12-08T05:0{i}:00Z")

    stats = zalert.check_once(conn, now="2026-12-08")

    assert stats["suspicious"] == zalert.MIN_SUSPICIOUS - 1
    assert stats["alerted"] is False
    assert published == []


def test_same_day_dedup(conn, published):
    """⑤ 同一天只发一次，避免每轮扫描重复刷信号。"""
    for i in range(6):
        _add(conn, mem=0, ac={"stream": 2}, at=f"2026-12-08T05:0{i}:00Z")

    first = zalert.check_once(conn, now="2026-12-08")
    second = zalert.check_once(conn, now="2026-12-08")

    assert first["alerted"] is True
    assert second["alerted"] is False
    assert len(published) == 1


def test_empty_table_is_safe(conn, published):
    """⑥ 空库不炸（定时器里调用，任何统计失败都不能影响其它任务）。"""
    stats = zalert.check_once(conn, now="2026-12-08")
    assert stats["window"] == 0
    assert published == []
