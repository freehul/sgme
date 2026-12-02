"""tests/test_skill_candidates_cleanup.py：T-480 候选池 P2-3 清理方案回归。

口径（整改稿 P2-3）：
- remaining 唯一真源 = 候选表 pending 数，derived_total 只作对账；
- 默认 dry-run，零写入；--apply 只把 pending 置 ignored（不物理删）；
- ignored 留察，promoted/accepted 属历史，不动。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from scripts import plan_skill_candidates_cleanup as cleanup
from sgme.data import db, skill_candidates_dao


def _iso(days_ago: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seed(conn) -> None:
    rows = [
        {
            "memory_id": "w1",
            "name": "wiki-one",
            "content": "wiki body",
            "status": "pending",
            "suggested_kind": "wiki",
            "confidence": 0.5,
        },
        {
            "memory_id": "s1",
            "name": "skill-one",
            "content": "skill body",
            "status": "pending",
            "suggested_kind": "skill",
            "confidence": 0.8,
        },
        {
            "memory_id": "d1",
            "name": "discard-one",
            "content": "discard body",
            "status": "pending",
            "suggested_kind": "discard",
            "confidence": 0.2,
        },
        {
            # 过期 pending（无三分类）：应按保留期处置为丢弃
            "memory_id": "old1",
            "name": "old-one",
            "content": "old body",
            "status": "pending",
            "suggested_kind": None,
            "confidence": 0.9,
        },
        {
            "memory_id": "ig1",
            "name": "ignored-one",
            "content": "ignored body",
            "status": "ignored",
            "confidence": 0.1,
        },
        {
            "memory_id": "pr1",
            "name": "promoted-one",
            "content": "promoted body",
            "status": "promoted",
            "confidence": 0.9,
        },
        {
            "memory_id": "ac1",
            "name": "accepted-one",
            "content": "accepted body",
            "status": "accepted",
            "confidence": 0.9,
        },
    ]
    for rec in rows:
        skill_candidates_dao.create_candidate(conn, rec)
    conn.execute(
        "UPDATE skill_candidates SET created_at=?, updated_at=? WHERE memory_id='old1'",
        (_iso(45), _iso(45)),
    )
    conn.commit()


def test_plan_dry_run_counts_and_no_writes(tmp_path):
    conn = db.connect_skills(tmp_path)
    _seed(conn)
    before = conn.execute(
        "SELECT status FROM skill_candidates WHERE memory_id='d1'"
    ).fetchone()["status"]

    plan = cleanup.build_plan(conn, stale_days=30)
    assert plan["totals"]["total"] == 7
    assert plan["totals"]["by_status"]["pending"] == 4
    assert plan["totals"]["by_status"]["ignored"] == 1
    assert plan["totals"]["by_status"]["promoted"] == 1
    assert plan["totals"]["by_status"]["accepted"] == 1
    assert plan["pending"]["total"] == 4
    assert plan["pending"]["stale"] == 1
    assert plan["plan"] == {
        "to_wiki": 1,
        "to_merge": 1,
        "to_discard": 2,  # d1(显式 discard) + old1(过期)
        "keep": 0,
        "ignored_watch": 1,
        "accepted_watch": 1,
        "history": 1,
    }
    assert (
        conn.execute(
            "SELECT status FROM skill_candidates WHERE memory_id='d1'"
        ).fetchone()["status"]
        == before
        == "pending"
    )
    assert plan["physical_deleted"] == 0
    conn.close()


def test_apply_only_ignores_pending_and_never_deletes(tmp_path):
    conn = db.connect_skills(tmp_path)
    _seed(conn)

    result = cleanup.run_path(conn, apply=True, stale_days=30)
    assert result["apply"] is True
    assert result["applied"] == 2
    assert result["physical_deleted"] == 0

    statuses = {
        r["memory_id"]: r["status"]
        for r in conn.execute("SELECT memory_id, status FROM skill_candidates")
    }
    assert statuses["d1"] == "ignored"
    assert statuses["old1"] == "ignored"
    assert statuses["w1"] == "pending"  # 转 wiki 需人工/批量确认
    assert statuses["s1"] == "pending"  # 合并需人工/批量确认
    assert statuses["ig1"] == "ignored"
    assert statuses["pr1"] == "promoted"
    assert statuses["ac1"] == "accepted"
    assert len(statuses) == 7  # 零物理删除

    # 复跑幂等：没有新的待丢弃 pending
    again = cleanup.run_path(conn, apply=True, stale_days=30)
    assert again["applied"] == 0
    assert (
        conn.execute("SELECT COUNT(*) AS n FROM skill_candidates").fetchone()["n"] == 7
    )
    conn.close()


def test_plan_reports_duplicate_clusters(tmp_path):
    conn = db.connect_skills(tmp_path)
    for i, mid in enumerate(("dup1", "dup2")):
        skill_candidates_dao.create_candidate(
            conn,
            {
                "memory_id": mid,
                "name": f"dup-{i}",
                "content": "same body",
                "status": "pending",
                "suggested_kind": "skill",
                "confidence": 0.7,
                "content_sha256": "f" * 64,
            },
        )
    conn.commit()
    plan = cleanup.build_plan(conn, stale_days=30)
    clusters = plan["duplicate_sha_clusters"]
    assert len(clusters) == 1
    assert clusters[0]["count"] == 2
    assert set(clusters[0]["memory_ids"]) == {"dup1", "dup2"}
    conn.close()


def test_export_plan_writes_all_items(tmp_path):
    conn = db.connect_skills(tmp_path)
    _seed(conn)
    out = tmp_path / "plan.json"
    result = cleanup.run_path(conn, export_plan=out)
    assert result["export_plan"] == str(out)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["totals"]["total"] == 7
    assert len(data["items"]) == 7
    assert {"candidate_id"} & set(data["items"][0])  # 元数据项，不含正文
    assert "content" not in data["items"][0]
    conn.close()


def test_derived_total_is_readonly_reconciliation(tmp_path):
    conn = db.connect_skills(tmp_path)
    _seed(conn)
    conn.close()

    mem_conn = db.connect_memory(tmp_path)
    mem_conn.execute(
        """INSERT INTO memories
           (memory_id, content, memory_type, priority, time_velocity, ttl_days,
            status, route, created_at, updated_at)
           VALUES ('m1', 'x', 'fact', 50, 'slow', 90,
                   'active', 'skill_candidate', ?, ?)""",
        (_iso(), _iso()),
    )
    mem_conn.commit()
    mem_conn.close()

    result = cleanup.run_path(
        conn=db.connect_skills(tmp_path),
        apply=False,
        stale_days=30,
        memory_db_path=tmp_path / "memory.db",
    )
    assert result["derived_total"] == 1
    assert result["totals"]["total"] == 7
    assert result["reconciliation_note"]
