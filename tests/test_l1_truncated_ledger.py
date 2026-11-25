# -*- coding: utf-8 -*-
"""tests/test_l1_truncated_ledger.py：2.1 §6.0-2 逐条截断台账 + insert 不兜底。

验收口径：
1. ``l1_truncated_dao.record``：逐条落库，``reason`` 分桶计数正确；
2. 台账写失败不抛（审计面不阻塞主链）；
3. ``insert_memory(occurred_at=None)`` → 落库 NULL（2.1：不再 `or created_at` 兜底），
   且 ``evidence_count`` 默认 0（NOT NULL 列不收 None）；
4. 归档链不丢 2.1 字段（archive_memory 从 _EXTRA_COLUMNS 推导，新列自动同步）。
"""
from __future__ import annotations

import sqlite3

import pytest

from sgme.data import db as db_mod
from sgme.data import l1_truncated_dao
from sgme.data import memory_dao


@pytest.fixture()
def mem_conn(tmp_path):
    conn = db_mod.connect_memory(tmp_path)
    # memory_tags 有 FK 到 dimension_registry：种一个测试维度
    conn.execute(
        "INSERT OR IGNORE INTO dimension_registry"
        " (id, display_name, category, time_velocity, active, created_at)"
        " VALUES ('preferences', '偏好', 'static', 'static', 1,"
        " datetime('now'))"
    )
    conn.commit()
    yield conn
    conn.close()


class TestLedgerDao:
    def test_record_and_count_by_reason(self, mem_conn):
        ok1 = l1_truncated_dao.record(
            mem_conn, reason=l1_truncated_dao.REASON_TOOL_OUTPUT,
            session_key="f1", source_ref="f1", msg_seq=3, role="tool",
            original_chars=900, kept_chars=302,
        )
        ok2 = l1_truncated_dao.record(
            mem_conn, reason=l1_truncated_dao.REASON_CHUNK_TIME_MISSING,
            session_key="f1",
        )
        assert ok1 and ok2
        counts = l1_truncated_dao.count_by_reason(mem_conn, "f1")
        assert counts == {"tool_output": 1, "chunk_time_missing": 1}
        assert l1_truncated_dao.count_total(mem_conn, "f1") == 2
        assert l1_truncated_dao.count_total(mem_conn) == 2

    def test_unknown_reason_still_records(self, mem_conn):
        assert l1_truncated_dao.record(mem_conn, reason="weird_reason") is True

    def test_record_failure_never_raises(self, mem_conn, monkeypatch):
        """台账是审计面：写失败（如表不存在）只返回 False，不抛。"""
        bad = sqlite3.connect(":memory:")
        assert l1_truncated_dao.record(bad, reason="tool_output") is False
        bad.close()


class TestInsertNoFallback:
    def test_occurred_at_none_stays_null(self, mem_conn):
        mid = memory_dao.insert_memory(
            mem_conn, content="时间不明的记忆", memory_type="fact",
            priority=50, time_velocity="static", ttl_days=None,
            dimension_ids=["preferences"],
            occurred_at=None,
            extra={"occurred_at_source": "fallback", "stated_at": None, "seq": 1,
                   "type_axis": "episodic", "scope": "user"},
        )
        row = mem_conn.execute(
            "SELECT occurred_at, occurred_at_source, stated_at, seq, type_axis,"
            " scope, evidence_count FROM memories WHERE memory_id=?",
            (mid,),
        ).fetchone()
        assert row["occurred_at"] is None, "2.1：occurred_at 不再兜底写 created_at"
        assert row["occurred_at_source"] == "fallback"
        assert row["stated_at"] is None
        assert row["seq"] == 1
        assert row["type_axis"] == "episodic"
        assert row["scope"] == "user"
        assert row["evidence_count"] == 0, "NOT NULL 列：None 必须落 0"

    def test_archive_chain_keeps_2_1_fields(self, mem_conn):
        mid = memory_dao.insert_memory(
            mem_conn, content="归档链完整性", memory_type="fact",
            priority=50, time_velocity="static", ttl_days=None,
            dimension_ids=["preferences"],
            extra={"type_axis": "semantic", "scope": "user", "evidence_count": 2,
                   "occurred_at_source": "extracted", "occurred_precision": "day",
                   "occurred_range": None, "seq": 5},
        )
        assert memory_dao.archive_memory(mem_conn, mid, superseded_by="m-new") is True
        row = mem_conn.execute(
            "SELECT type_axis, scope, evidence_count, occurred_at_source,"
            " occurred_precision, seq FROM memory_archive WHERE memory_id=?",
            (mid,),
        ).fetchone()
        assert row["type_axis"] == "semantic", "归档链必须还原 2.1 字段（丢字段=归档即失忆）"
        assert row["evidence_count"] == 2
        assert row["occurred_precision"] == "day"
        assert row["seq"] == 5
