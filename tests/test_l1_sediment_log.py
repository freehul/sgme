# -*- coding: utf-8 -*-
"""tests/test_l1_sediment_log.py：T-473 L1 沉淀指针台账。

覆盖：
1. 新建库含 ``l1_sediment_log`` 六列 + 唯一键 + 索引；
2. 写入 / 幂等（同 source_ref + asset 只一行）/ 非法 asset_type 拒绝；
3. L1 提炼沉淀清单批量写入（SunkRef → 行）；
4. 按 ts 保留期清理（Dream 任务）与保留 0 天防误删；
5. Dream 配置默认 180 天 + 类型校验；
6. Dream 清理入口 ``_cleanup_sediment_log``。
"""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import l1_sediment_dao
from sgme.engine import dream as dream_mod
from sgme.engine import refine as refine_mod
from sgme.engine.sinking import SunkRef


@pytest.fixture
def mem_conn(tmp_path):
    conn = db_mod.connect_memory(tmp_path / "data")
    yield conn
    conn.close()


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _indexes(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}


def test_sediment_table_schema(mem_conn):
    """表结构 = V2.2 §6.0.5 + orphan 体检位；唯一键保证重提炼幂等。"""
    assert _cols(mem_conn, "l1_sediment_log") == {
        "id", "source_ref", "asset_type", "asset_id", "orphan", "ts",
    }
    idx = _indexes(mem_conn)
    assert {"idx_l1_sediment_ts", "idx_l1_sediment_orphan", "idx_l1_sediment_asset"} <= idx

    mem_conn.execute(
        "INSERT INTO l1_sediment_log (source_ref, asset_type, asset_id, ts) "
        "VALUES ('raw-1','wiki','page-1','2026-12-02T00:00:00Z')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        mem_conn.execute(
            "INSERT INTO l1_sediment_log (source_ref, asset_type, asset_id, ts) "
            "VALUES ('raw-1','wiki','page-1','2026-12-02T01:00:00Z')"
        )
    mem_conn.rollback()


def test_record_is_idempotent_and_supports_orphan(mem_conn):
    assert l1_sediment_dao.record(
        mem_conn, source_ref="raw-1", asset_type="wiki", asset_id="page-1"
    )
    # 重复写入不新增行（重提炼 / 重放安全）
    assert l1_sediment_dao.record(
        mem_conn, source_ref="raw-1", asset_type="wiki", asset_id="page-1"
    ) is False
    assert l1_sediment_dao.record(
        mem_conn, source_ref="raw-missing", asset_type="skill",
        asset_id="my-skill", orphan=True,
    )
    assert l1_sediment_dao.count_total(mem_conn) == 2
    assert l1_sediment_dao.count_orphans(mem_conn) == 1
    row = mem_conn.execute(
        "SELECT * FROM l1_sediment_log WHERE source_ref='raw-missing'"
    ).fetchone()
    assert row["asset_type"] == "skill"
    assert row["asset_id"] == "my-skill"
    assert row["orphan"] == 1


def test_record_rejects_unknown_asset_type(mem_conn):
    assert l1_sediment_dao.record(
        mem_conn, source_ref="raw-1", asset_type="memory", asset_id="m-1"
    ) is False
    assert l1_sediment_dao.record(
        mem_conn, source_ref="", asset_type="wiki", asset_id="page-1"
    ) is False
    assert l1_sediment_dao.count_total(mem_conn) == 0


def test_record_sunk_refs_batch(mem_conn):
    refs = [
        SunkRef("wiki", "page-1", "标题一"),
        SunkRef("skill", "my-skill"),
        SunkRef("wiki", "page-1", "重复页"),
    ]
    assert l1_sediment_dao.record_sunk_refs(
        mem_conn, source_ref="file-a", refs=refs
    ) == 2
    assert l1_sediment_dao.count_total(mem_conn) == 2
    kinds = {
        (r["asset_type"], r["asset_id"])
        for r in mem_conn.execute("SELECT asset_type, asset_id FROM l1_sediment_log")
    }
    assert kinds == {("wiki", "page-1"), ("skill", "my-skill")}


def test_purge_before_keeps_recent_rows(mem_conn):
    now = datetime(2026, 12, 2, tzinfo=UTC)
    old_ts = (now - timedelta(days=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
    new_ts = (now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mem_conn.execute(
        "INSERT INTO l1_sediment_log (source_ref, asset_type, asset_id, ts) VALUES (?,?,?,?)",
        ("raw-old", "wiki", "page-old", old_ts),
    )
    mem_conn.execute(
        "INSERT INTO l1_sediment_log (source_ref, asset_type, asset_id, ts) VALUES (?,?,?,?)",
        ("raw-new", "wiki", "page-new", new_ts),
    )
    mem_conn.commit()

    assert l1_sediment_dao.purge_before(mem_conn, retention_days=180, now=now) == 1
    remaining = [r["source_ref"] for r in mem_conn.execute("SELECT source_ref FROM l1_sediment_log")]
    assert remaining == ["raw-new"]
    # 保留期 <= 0 防误删全表
    assert l1_sediment_dao.purge_before(mem_conn, retention_days=0, now=now) == 0
    assert l1_sediment_dao.count_total(mem_conn) == 1


def test_dream_cleanup_entry_uses_retention(mem_conn):
    now = datetime.now(UTC)
    old_ts = (now - timedelta(days=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mem_conn.execute(
        "INSERT INTO l1_sediment_log (source_ref, asset_type, asset_id, ts) VALUES (?,?,?,?)",
        ("raw-old", "wiki", "page-old", old_ts),
    )
    mem_conn.commit()
    assert dream_mod._cleanup_sediment_log(mem_conn, retention_days=180) == 1
    assert l1_sediment_dao.count_total(mem_conn) == 0


def test_dream_config_retention_default_and_validation():
    assert config.DEFAULT_DREAM_CONFIG["sediment_retention_days"] == 180
    merged = config._merge_dream_config({"sediment_retention_days": 90})
    assert merged["sediment_retention_days"] == 90
    # 非法值（0 / 字符串）回退默认，避免误删日志
    assert config._merge_dream_config({"sediment_retention_days": 0})["sediment_retention_days"] == 180
    assert config._merge_dream_config(
        {"sediment_retention_days": "abc"}
    )["sediment_retention_days"] == 180


def test_source_ref_exists_checks_raw_files(mem_conn, tmp_path):
    """orphan 判定：source_ref 能按 file_id / session_key 在 raw_files 中定位。"""
    session = db_mod.connect_session(tmp_path / "data")
    try:
        session.execute(
            "INSERT INTO raw_files (file_id, path, session_key, status)"
            " VALUES ('file-1','/raw/sessions/a.md','sess-1','new')"
        )
        session.commit()
        assert l1_sediment_dao.source_ref_exists(session, "file-1") is True
        assert l1_sediment_dao.source_ref_exists(session, "sess-1") is True
        assert l1_sediment_dao.source_ref_exists(session, "missing") is False
        assert l1_sediment_dao.source_ref_exists(None, "file-1") is False
    finally:
        session.close()


def test_refine_helper_writes_sunk_refs(mem_conn):
    refs = [SunkRef("wiki", "page-1", "标题一"), SunkRef("skill", "my-skill")]
    assert refine_mod._record_sediment_refs(mem_conn, "file-a", refs) == 2
    rows = mem_conn.execute(
        "SELECT source_ref, asset_type, asset_id FROM l1_sediment_log ORDER BY asset_type"
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("file-a", "skill", "my-skill"),
        ("file-a", "wiki", "page-1"),
    ]
