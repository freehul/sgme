# -*- coding: utf-8 -*-
"""tests/test_audit_ideas_dimension.py：D21-33 存量 ideas 维度行审计。

验收：
1. 只读：审计前后目标库 sha256/mtime 不变；
2. 两份清单按 ``created_at < cutoff`` 切分（自动打标期 / 人工期），缺时间单列；
3. 计数自洽（两清单 + 缺时间 + 悬挂 == 去重记忆数）；
4. 分布（status/lifecycle/route/type/月/共现维度）与 ideas 池匹配可解释；
5. 不删行、不改标签。
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import idea_dao, memory_dao
from scripts import audit_ideas_dimension as audit

CUTOFF = "2026-08-13"


@pytest.fixture
def mem_conn(tmp_path: Path) -> sqlite3.Connection:
    conn = db_mod.connect_memory(tmp_path)
    cfg = config.load_config()
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    # D21-33：ideas 已从 YAML 移除；本测试要模拟存量历史标签 → 手工补注册表行（active=0）
    conn.execute(
        "INSERT OR IGNORE INTO dimension_registry "
        "(id, display_name, category, time_velocity, active, created_at)"
        " VALUES ('ideas','创意','动态','dynamic',0,'2026-08-03T00:00:00Z')"
    )
    conn.commit()
    yield conn
    conn.close()


def _add(
    conn: sqlite3.Connection,
    mid: str,
    *,
    content: str,
    created_at: str | None,
    status: str = "active",
    lifecycle: str = "active",
    route: str = "memory",
    dims: tuple[str, ...] = ("ideas", "goals"),
    memory_type: str = "fact",
) -> str:
    conn.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity,"
        " created_at, updated_at, status, route, lifecycle)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            mid, content, memory_type, 50, "slow",
            created_at or "", created_at or "", status, route, lifecycle,
        ),
    )
    for dim in dims:
        conn.execute(
            "INSERT OR IGNORE INTO memory_tags (memory_id, dimension_id) VALUES (?,?)",
            (mid, dim),
        )
    conn.commit()
    return mid


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_build_report_buckets_and_distribution(mem_conn, tmp_path):
    _add(mem_conn, "auto-1", content="做一个自动浇花机器人", created_at="2026-06-01T00:00:00Z")
    mem_conn.execute(
        "INSERT INTO memory_sources (memory_id, source_ref, source_type) VALUES (?,?,?)",
        ("auto-1", "20260601_120000_abcdef:0", "session"),
    )
    _add(mem_conn, "auto-2", content="想要一个个人知识库", created_at="2026-08-12T23:59:59Z")
    _add(mem_conn, "human-1", content="创意：记忆可视化", created_at="2026-08-14T00:00:00Z")
    mem_conn.execute(
        "INSERT INTO memory_sources (memory_id, source_ref, source_type) VALUES (?,?,?)",
        ("human-1", "20260814_090000_abcdef:0", "session"),
    )
    _add(mem_conn, "missing-1", content="时间不明的想法", created_at=None)
    _add(
        mem_conn, "rejected-1", content="被否决的创意",
        created_at="2026-07-01T00:00:00Z", status="rejected",
    )
    # 独立创意池已有同内容行 → 转池状态应命中
    idea_dao.add_idea(
        mem_conn, "创意：记忆可视化", priority=50, source_ref="seed",
    )
    mem_conn.commit()

    report = audit.build_report(tmp_path / "memory.db", cutoff=CUTOFF)
    assert report["total_tag_rows"] == 5
    assert report["total_distinct_memories"] == 5
    assert report["counts"] == {
        "auto_generated": 1,
        "human_created": 1,
        "unknown_time": 3,
    }
    assert report["counts_sum_matches_total"] is True
    assert report["distribution"]["by_status"]["rejected"] == 1
    assert report["distribution"]["by_route"]["memory"] == 5
    assert report["timestamp_evidence"]["source_ref_dated_rows"] == 2
    assert report["created_at_only_distribution"]["human_created"] == 1
    assert report["distribution"]["co_dimensions"]["goals"] == 5
    assert report["ideas_pool"]["legacy_rows_already_in_pool"] == 1
    assert report["content"]["duplicate_groups"] == 0

    md_path = tmp_path / "ideas_dimension_audit.md"
    audit._write_markdown(report, md_path)
    assert "自动生成" in md_path.read_text(encoding="utf-8")


def test_build_report_empty_db(tmp_path):
    db_path = tmp_path / "memory.db"
    conn = db_mod.connect_memory(tmp_path)
    conn.close()
    report = audit.build_report(db_path, cutoff=CUTOFF)
    assert report["total_tag_rows"] == 0
    assert report["counts_sum_matches_total"] is True
    assert sum(report["counts"].values()) == 0


def test_cli_dry_run_zero_write_and_report_files(tmp_path):
    db_path = tmp_path / "memory.db"
    conn = db_mod.connect_memory(tmp_path)
    cfg = config.load_config()
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    conn.execute(
        "INSERT OR IGNORE INTO dimension_registry "
        "(id, display_name, category, time_velocity, active, created_at)"
        " VALUES ('ideas','创意','动态','dynamic',0,'2026-08-03T00:00:00Z')"
    )
    _add(conn, "auto-1", content="旧创意", created_at="2026-06-01T00:00:00Z")
    conn.close()

    before_sha, before_mtime = _sha(db_path), db_path.stat().st_mtime_ns
    out_dir = tmp_path / "reports"
    assert audit.main(["--db", str(db_path), "--out-dir", str(out_dir)]) == 0
    assert _sha(db_path) == before_sha
    assert db_path.stat().st_mtime_ns == before_mtime
    assert (out_dir / "ideas_dimension_audit.json").is_file()
    assert (out_dir / "ideas_dimension_audit.md").is_file()
    # 审计不删行、不改标签
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_tags WHERE dimension_id='ideas'"
        ).fetchone()[0] == 1
    finally:
        conn.close()
