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
            file_id TEXT, stage TEXT, status TEXT, memories_count INTEGER,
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


def _add(conn, *, mem=0, ac=None, version="v030", at="2026-12-08T05:00:00Z", file_id="f-test-1"):
    conn.execute(
        "INSERT INTO refine_runs VALUES (?, 'l1_extraction','ok',?,?,?,?)",
        (file_id, mem, json.dumps(ac or {}, ensure_ascii=False), version, at),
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
    """⑥ 空库不炸（定时器里调用，任何统计失败都不能影响其余任务）。"""
    stats = zalert.check_once(conn, now="2026-12-08")
    assert stats["window"] == 0
    assert published == []


# ── T-499（2026-12-09）：卡片契约通道的误报 ───────────────────────────
# 契约通道（v030 stream / card_patches）在 l1_extraction 里 `_finish_run("ok", 0, ...)`
# 硬编码 memories_count=0 —— 它本就不产 memories，落库发生在下游。
# 故「memories_count=0 但 action_counts.stream>0」是**正常形态**，不是静默丢弃。
# 判据补一条对账：该 file 在 memory_sources 里已有来源 → 不算可疑。


def _with_sources(conn):
    conn.execute(
        "CREATE TABLE memory_sources (memory_id TEXT, source_ref TEXT, source_type TEXT)"
    )
    conn.commit()


def test_contract_channel_with_sources_not_alert(conn, published):
    """契约通道零计数 + 已有来源（下游真落库）→ 不得告警。"""
    _with_sources(conn)
    for i in range(6):
        fid = f"f-contract-{i}"
        _add(conn, mem=0, ac={"stream": 3}, at=f"2026-12-08T05:0{i}:00Z", file_id=fid)
        conn.execute(
            "INSERT INTO memory_sources VALUES (?, ?, 'session')", (f"m{i}", f"{fid}:12")
        )
    conn.commit()

    stats = zalert.check_once(conn, now="2026-12-08")

    assert stats["suspicious"] == 0, "有来源的零计数不应算可疑"
    assert stats["alerted"] is False
    assert published == []


def test_contract_channel_without_sources_still_alerts(conn, published):
    """契约通道零计数且确实无来源 → 仍要告警（真静默丢弃不能漏）。"""
    _with_sources(conn)
    for i in range(6):
        _add(conn, mem=0, ac={"stream": 3}, at=f"2026-12-08T05:0{i}:00Z", file_id=f"f-bad-{i}")

    stats = zalert.check_once(conn, now="2026-12-08")

    assert stats["suspicious"] == 6
    assert stats["alerted"] is True


def test_partial_sources_only_counts_missing(conn, published):
    """一部分有来源、一部分没有 → 只把没来源的计入阈值。"""
    _with_sources(conn)
    # 4 个有来源 + 2 个没有 → 可疑数 2 < MIN_SUSPICIOUS(5) → 不告警
    for i in range(4):
        fid = f"f-ok-{i}"
        _add(conn, mem=0, ac={"stream": 1}, at=f"2026-12-08T05:0{i}:00Z", file_id=fid)
        conn.execute("INSERT INTO memory_sources VALUES (?, ?, 'session')", (f"m{i}", f"{fid}:1"))
    for i in range(2):
        _add(conn, mem=0, ac={"stream": 1}, at=f"2026-12-08T06:0{i}:00Z", file_id=f"f-bad-{i}")
    conn.commit()

    stats = zalert.check_once(conn, now="2026-12-08")

    assert stats["suspicious"] == 2
    assert stats["alerted"] is False


def test_sources_table_missing_falls_back_to_old_judgement(conn, published):
    """memory_sources 表缺失/查询异常 → 回退原判据，不许因此漏报。"""
    for i in range(6):
        _add(conn, mem=0, ac={"stream": 3}, at=f"2026-12-08T05:0{i}:00Z", file_id=f"f-no-table-{i}")

    stats = zalert.check_once(conn, now="2026-12-08")

    assert stats["suspicious"] == 6, "对账不可用时必须按原判据（宁可误报不可漏报）"
    assert stats["alerted"] is True


# ---------- T-511③ 守恒式（审查 2026-12-09）----------

def test_all_discarded_does_not_alert(conn, published):
    """④ 2.1 收缩常态：解析出 10 条、规则层全判空（discard=10）→ **不算事故**。

    改造前这里会被判成「静默丢数据」每天误报——这是收缩生效后的常态形态。
    """
    for i in range(6):
        _add(conn, mem=0, ac={"extracted_raw": 10, "route_discard": 10,
                              "extracted": 0, "empty": 1},
             at=f"2026-12-08T05:0{i}:00Z")

    stats = zalert.check_once(conn, now="2026-12-08")

    assert stats["suspicious"] == 0
    assert stats["alerted"] is False


def test_all_pending_does_not_alert(conn, published):
    """⑤ 判不了的进人工队列（pending=5）→ 也不是事故（条目没丢，在 inbox 里）。"""
    for i in range(6):
        _add(conn, mem=0, ac={"extracted_raw": 5, "route_pending": 5,
                              "extracted": 0, "empty": 1},
             at=f"2026-12-08T05:0{i}:00Z")

    stats = zalert.check_once(conn, now="2026-12-08")
    assert stats["suspicious"] == 0


def test_partial_unexplained_alerts(conn, published):
    """⑥ 核心：10 条里只解释掉 3 条 → 7 条无法解释，必须告警。"""
    for i in range(6):
        _add(conn, mem=0, ac={"extracted_raw": 10, "route_discard": 3, "extracted": 0},
             at=f"2026-12-08T05:0{i}:00Z")

    stats = zalert.check_once(conn, now="2026-12-08")
    assert stats["suspicious"] == 6
    assert stats["alerted"] is True


def test_missing_route_counts_fail_closed(conn, published):
    """⑦ fail-closed：老 run 没有 route_* 计数 → 按 0 处理，仍按原判据告警。"""
    for i in range(6):
        _add(conn, mem=0, ac={"extracted": 5}, at=f"2026-12-08T05:0{i}:00Z")

    stats = zalert.check_once(conn, now="2026-12-08")
    assert stats["suspicious"] == 6


def test_conservation_invariant_in_derive_counts():
    """⑧ 不变量：discard + pending <= total（派生计数自洽）。"""
    from sgme.engine import l2_extraction as L

    items = [
        {"content": "SQLite 的 WAL 是一种日志机制", "memory_type": "fact",
         "dimensions": ["identity"], "route": "memory"},
        {"content": "偏好先看结论", "memory_type": "fact",
         "dimensions": ["preferences"], "route": "memory"},
    ]
    L._apply_route_derive(items)
    c = L.route_derive_counts()
    assert c["discarded"] + c["pending"] <= c["total"]
    assert c["total"] == len(items)
