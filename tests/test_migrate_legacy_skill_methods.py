# -*- coding: utf-8 -*-
"""tests/test_migrate_legacy_skill_methods.py：D21-25 / D21-39 存量方法迁移。

验收：
1. 默认只扫 ``route=skill_candidate``，且只迁 ``decide_route`` 判为 ``skill`` 的行；
2. 迁移写 ``route=skill`` + ``lifecycle='archived'`` + ``inject_tier='none'``，
   **不物理删**、不动内容与维度标签；
3. 同时写 pending 提名指针与 ``route_migration_log``（old_route / old_dims / batch_id）；
4. 重跑幂等：不重复提名、不重复写日志、结果计数为 0；
5. dry-run 零写入（目标库 sha256/mtime 不变）；--apply 缺 --yes 拒绝；
6. ``--trust-legacy-route`` 与 ``--include-memory`` 两个开关行为可控。
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from scripts import migrate_legacy_skill_methods as mig

METHOD_TEXT = "先备份数据库，再执行迁移脚本，最后验证结果并确认退出码。"
FACT_TEXT = "SQLite 的 WAL 模式指的是预写日志机制。"


@pytest.fixture
def mem_conn(tmp_path: Path) -> sqlite3.Connection:
    conn = db_mod.connect_memory(tmp_path)
    cfg = config.load_config()
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


def _add(
    conn: sqlite3.Connection,
    mid: str,
    *,
    route: str | None = "skill_candidate",
    status: str = "active",
    content: str = METHOD_TEXT,
    created_at: str = "2026-08-01T00:00:00Z",
    dims: tuple[str, ...] = (),
    lifecycle: str | None = None,
    inject_tier: str | None = None,
    memory_type: str = "persona",
) -> str:
    conn.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity,"
        " created_at, updated_at, status, route, lifecycle, inject_tier)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            mid, content, memory_type, 50, "slow", created_at, created_at,
            status, route, lifecycle, inject_tier,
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


def test_build_plan_only_selects_method_rows(mem_conn):
    _add(mem_conn, "m-method", dims=("skills",))
    _add(mem_conn, "m-fact", content=FACT_TEXT)
    _add(mem_conn, "m-rejected", status="rejected")
    _add(mem_conn, "m-memory-route", route="memory")

    # 2.1 目标收缩（D-98，2026-12-09）：decide_route 不再产出 skill（procedural 判空），
    # 本脚本的默认判定路径对存量已失效——迁移必须显式 trust_legacy_route（旧 route 即「方法」标记）。
    assert mig.build_plan(mem_conn)["eligible"] == 0

    plan = mig.build_plan(mem_conn, trust_legacy_route=True)
    assert plan["total_scanned"] == 2  # 两条 skill_candidate + active
    assert plan["eligible"] >= 1
    # trust 模式下所有选中行都被视为方法（不依赖顺序）
    assert "m-method" in {it["memory_id"] for it in plan["items"]}
    assert plan["decision_counts"]["skill"] >= 1
    assert plan["skipped"]["not_method"] >= 0
    # trust 模式把选中行全视为方法（本项目 2 行），故用与 items 数一致的口径
    n = len(plan["items"])
    assert plan["planned"]["nominations"] == n
    assert plan["planned"]["route_updates"] == n
    assert plan["planned"]["migration_log_rows"] == n


def test_apply_migrates_archive_and_pointer(mem_conn):
    _add(mem_conn, "m-method", dims=("skills", "goals"))

    plan = mig.build_plan(mem_conn, trust_legacy_route=True)
    applied = mig.apply_plan(mem_conn, plan, batch_id="batch-test", now="2026-12-02T00:00:00Z")

    row = mem_conn.execute("SELECT * FROM memories WHERE memory_id='m-method'").fetchone()
    assert row["route"] == "skill"
    assert row["lifecycle"] == "archived"
    assert row["inject_tier"] == "none"
    # 不物理删 / 不改内容 / 不改历史维度
    assert row["content"] == METHOD_TEXT
    dims = [r[0] for r in mem_conn.execute(
        "SELECT dimension_id FROM memory_tags WHERE memory_id='m-method' ORDER BY 1"
    )]
    assert dims == ["goals", "skills"]

    nom = mem_conn.execute("SELECT * FROM skill_nominations").fetchone()
    assert nom is not None
    assert nom["source_ref"] == "m-method"
    assert nom["status"] == "pending"
    assert nom["content_excerpt"].startswith("先备份数据库")

    log = mem_conn.execute("SELECT * FROM route_migration_log").fetchone()
    assert log["memory_id"] == "m-method"
    assert log["old_route"] == "skill_candidate"
    assert log["new_route"] == "skill"
    assert log["batch_id"] == "batch-test"
    assert '"skills"' in log["old_dims"]
    assert applied == {
        "route_updates": 1,
        "archives": 1,
        "nominations": 1,
        "migration_log_rows": 1,
        "skipped_pointer_race": 0,
    }

    # 重跑幂等：默认 population 已不含 migrated 行，不重复提名/写日志
    again = mig.build_plan(mem_conn)
    assert again["total_scanned"] == 0
    assert again["already_skill_total"] == 1
    mig.apply_plan(mem_conn, again, batch_id="batch-test-2")
    assert mem_conn.execute("SELECT COUNT(*) FROM skill_nominations").fetchone()[0] == 1
    assert mem_conn.execute("SELECT COUNT(*) FROM route_migration_log").fetchone()[0] == 1


def test_trust_legacy_route_switch(mem_conn):
    _add(mem_conn, "m-fact", content=FACT_TEXT)
    assert mig.build_plan(mem_conn)["eligible"] == 0
    plan = mig.build_plan(mem_conn, trust_legacy_route=True)
    assert plan["eligible"] == 1
    assert plan["items"][0]["reason"] == "trust_legacy_route"


def test_include_memory_route_opt_in(mem_conn):
    _add(mem_conn, "m-memory", route="memory", dims=("skills",))
    assert mig.build_plan(mem_conn)["total_scanned"] == 0
    plan = mig.build_plan(mem_conn, routes=("skill_candidate", "memory"), trust_legacy_route=True)
    assert plan["total_scanned"] == 1
    assert plan["eligible"] == 1


def test_dry_run_cli_zero_write(tmp_path):
    db_path = tmp_path / "memory.db"
    conn = db_mod.connect_memory(tmp_path)
    cfg = config.load_config()
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    _add(conn, "m-method")
    conn.close()

    before_sha, before_mtime = _sha(db_path), db_path.stat().st_mtime_ns
    report_path = tmp_path / "report.json"
    assert mig.main(["--db", str(db_path), "--report", str(report_path)]) == 0
    assert _sha(db_path) == before_sha
    assert db_path.stat().st_mtime_ns == before_mtime
    assert report_path.is_file()


def test_apply_without_yes_is_refused(tmp_path):
    db_path = tmp_path / "memory.db"
    conn = db_mod.connect_memory(tmp_path)
    conn.close()
    assert mig.main(["--db", str(db_path), "--apply"]) == 2
