# -*- coding: utf-8 -*-
"""tests/test_execute_candidates_migration.py：T-486 候选三分类执行通道回归。

覆盖（对齐 T-480 计划结构）：
1. 转 wiki：按计划生成 ``wiki_pages`` **草稿**（status=draft、origin 溯源、
   ``wiki-candidate`` 标签），同源候选已生成页 → 跳过（幂等）；
2. 合并：按重复簇/已落技能把待合并候选标 ``ignored`` + ``merged_into`` 指向目标；
3. 默认 dry-run 零写（三个库文件 sha256 均不变）；
4. ``--apply`` 需显式 ``--db`` + ``--yes``，生产路径（含 ``data/data``）拒绝；
5. audit_log / migration_log 逐条落行（governance_dao）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

import pytest

from scripts import execute_candidates_migration as ex
from scripts import plan_skill_candidates_cleanup as cleanup
from sgme.data import db, skill_candidates_dao, wiki_dao


def _iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seed(tmp_path) -> None:
    """候选池夹具（pending 三分类 + 已落技能同名）。"""
    conn = db.connect_skills(tmp_path)
    rows = [
        {
            "memory_id": "w1",
            "name": "exp-w1",
            "content": "路由器中继模式导致 NAS 断网，已物理+配置回退到 AP 模式原拓扑",
            "status": "pending",
            "suggested_kind": "wiki",
            "suggested_domain": "network",
            "category": "environment",
            "confidence": 0.7,
            "created_at": _iso(),
        },
        {
            # 与 w1 同正文：应复用同一 wiki 页、追加出处
            "memory_id": "w2",
            "name": "exp-w2",
            "content": "路由器中继模式导致 NAS 断网，已物理+配置回退到 AP 模式原拓扑",
            "status": "pending",
            "suggested_kind": "wiki",
            "suggested_domain": "network",
            "category": "environment",
            "confidence": 0.6,
            "created_at": _iso(),
        },
        {
            # 正文为空：转 wiki 无法建页，应跳过
            "memory_id": "w3",
            "name": "exp-w3",
            "content": "",
            "status": "pending",
            "suggested_kind": "wiki",
            "suggested_domain": "other",
            "confidence": 0.3,
            "created_at": _iso(),
        },
        {
            # 重复簇代表（置信度高，保留 pending 待 promote）
            "memory_id": "s1",
            "name": "exp-s1",
            "content": "same skill body",
            "status": "pending",
            "suggested_kind": "skill",
            "suggested_name": "dup-skill",
            "confidence": 0.9,
            "content_sha256": "a" * 64,
            "created_at": _iso(),
        },
        {
            # 重复簇成员：合并进 s1
            "memory_id": "s2",
            "name": "exp-s2",
            "content": "same skill body",
            "status": "pending",
            "suggested_kind": "skill",
            "suggested_name": "dup-skill",
            "confidence": 0.5,
            "content_sha256": "a" * 64,
            "created_at": _iso(),
        },
        {
            # 单条无重复目标：跳过
            "memory_id": "s3",
            "name": "exp-s3",
            "content": "unique skill body",
            "status": "pending",
            "suggested_kind": "skill",
            "suggested_name": "unique-skill",
            "confidence": 0.8,
            "content_sha256": "b" * 64,
            "created_at": _iso(),
        },
        {
            # suggested_name 已在技能库：合并进 skill:<name>
            "memory_id": "s4",
            "name": "exp-s4",
            "content": "landed body",
            "status": "pending",
            "suggested_kind": "skill",
            "suggested_name": "already-in-library",
            "confidence": 0.6,
            "content_sha256": "c" * 64,
            "created_at": _iso(),
        },
        {
            # 同正文已有 promoted 候选：合并进该记忆
            "memory_id": "s6",
            "name": "exp-s6",
            "content": "promoted body",
            "status": "pending",
            "suggested_kind": "skill",
            "suggested_name": "landed-body",
            "confidence": 0.4,
            "content_sha256": "d" * 64,
            "created_at": _iso(),
        },
        {
            "memory_id": "s7",
            "name": "landed-body",
            "content": "promoted body",
            "status": "promoted",
            "suggested_kind": "skill",
            "suggested_name": "landed-body",
            "confidence": 0.9,
            "content_sha256": "d" * 64,
            "created_at": _iso(),
        },
    ]
    for rec in rows:
        skill_candidates_dao.create_candidate(conn, rec)
        if rec.get("suggested_name"):
            # create_candidate 不写 T5c 命名三件套（历史遗留），夹具直接补列
            conn.execute(
                "UPDATE skill_candidates SET suggested_name=? WHERE memory_id=?",
                (rec["suggested_name"], rec["memory_id"]),
            )
    conn.execute(
        "INSERT INTO skills (name, sha256, content) VALUES (?,?,?)",
        ("already-in-library", "e" * 64, "landed skill markdown"),
    )
    conn.commit()
    conn.close()


def _export_plan(tmp_path):
    """按 T-480 --export-plan 的真实结构落一份计划 JSON。"""
    conn = db.connect_skills(tmp_path)
    plan = cleanup.build_plan(conn, stale_days=30)
    conn.close()
    payload = {
        "generated_at": plan["generated_at"],
        "stale_days": plan["stale_days"],
        "totals": plan["totals"],
        "plan": plan["plan"],
        "items": plan["_all_items"],
    }
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _dbs(tmp_path):
    return (
        tmp_path / "skills.db",
        tmp_path / "wiki.db",
        tmp_path / "memory.db",
    )


def _seed_all(tmp_path) -> None:
    _seed(tmp_path)
    db.connect_wiki(tmp_path).close()  # 建 wiki.db（wiki_pages）
    db.connect_memory(tmp_path).close()  # 建 memory.db（audit_log / migration_log）


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_dry_run_zero_writes_and_reconciliation(tmp_path):
    _seed_all(tmp_path)
    plan_path = _export_plan(tmp_path)
    skills_db, wiki_db, memory_db = _dbs(tmp_path)
    before = {p.name: _sha(p) for p in (skills_db, wiki_db, memory_db)}

    result = ex.run(
        db_path=skills_db,
        wiki_db_path=wiki_db,
        memory_db_path=memory_db,
        plan_path=plan_path,
        apply=False,
    )

    assert result["apply"] is False
    assert result["planned_total"] == 8  # 3 to_wiki + 5 to_merge
    assert result["to_wiki"]["planned"] == 3
    assert result["to_wiki"]["create"] == 1  # w1 建页
    assert result["to_wiki"]["origin_append"] == 1  # w2 同正文追加出处
    assert result["to_wiki"]["skipped"] == 1  # w3 正文为空
    assert result["to_merge"]["planned"] == 5
    assert result["to_merge"]["executed"] == 3  # s2 / s4 / s6
    assert result["to_merge"]["skipped"] == 2  # s1 簇代表 / s3 无目标
    assert result["physical_deleted"] == 0

    # dry-run 零写：三库 sha256 完全不变
    assert {p.name: _sha(p) for p in (skills_db, wiki_db, memory_db)} == before

    conn = db.connect_skills(tmp_path)
    try:
        statuses = {
            r["memory_id"]: r["status"]
            for r in conn.execute("SELECT memory_id, status FROM skill_candidates")
        }
        assert statuses["w1"] == statuses["w2"] == statuses["w3"] == "pending"
        assert statuses["s2"] == statuses["s4"] == statuses["s6"] == "pending"
        assert conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 1
    finally:
        conn.close()
    wiki = db.connect_wiki(tmp_path)
    mem = db.connect_memory(tmp_path)
    try:
        assert wiki.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] == 0
        assert mem.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
        assert mem.execute("SELECT COUNT(*) FROM migration_log").fetchone()[0] == 0
    finally:
        wiki.close()
        mem.close()


def test_apply_creates_wiki_draft_with_origin(tmp_path):
    _seed_all(tmp_path)
    plan_path = _export_plan(tmp_path)
    skills_db, wiki_db, memory_db = _dbs(tmp_path)

    result = ex.run(
        db_path=skills_db,
        wiki_db_path=wiki_db,
        memory_db_path=memory_db,
        plan_path=plan_path,
        apply=True,
        yes=True,
        no_backup=True,
    )
    assert result["to_wiki"]["executed"] == 2
    assert result["to_wiki"]["skipped"] == 1
    assert result["physical_deleted"] == 0

    wiki = db.connect_wiki(tmp_path)
    try:
        pages = [dict(r) for r in wiki.execute("SELECT * FROM wiki_pages")]
        assert len(pages) == 1  # w1/w2 同正文复用同一页
        page = pages[0]
        assert page["status"] == "draft"
        assert page["category"] == "network"
        assert "wiki-candidate" in page["tags"]
        assert "skill-candidate" not in page["tags"]
        origin = json.loads(page["origin_json"])
        assert origin["source_ref"].startswith("skill_candidate:")
        refs = {r["value"] for r in origin["references"]}
        assert refs == {"w1", "w2"}
        assert "memory_id=w1" in page["content"]
        assert "## 溯源" not in page["content"]  # A-5 R3：旧格式不残留
    finally:
        wiki.close()

    conn = db.connect_skills(tmp_path)
    try:
        rows = {
            r["memory_id"]: dict(r)
            for r in conn.execute("SELECT * FROM skill_candidates")
        }
        assert rows["w1"]["status"] == "ignored"
        assert rows["w2"]["status"] == "ignored"
        assert rows["w3"]["status"] == "pending"
        assert "page_id=" in (rows["w1"]["note"] or "")
    finally:
        conn.close()

    mem = db.connect_memory(tmp_path)
    try:
        audits = mem.execute(
            "SELECT asset_type, asset_id, action FROM audit_log ORDER BY id"
        ).fetchall()
        # 2 条转 wiki + 3 条合并
        assert len(audits) == 5
        assert {r["asset_type"] for r in audits} == {"skill_candidate"}
    finally:
        mem.close()


def test_apply_idempotent_second_run(tmp_path):
    _seed_all(tmp_path)
    plan_path = _export_plan(tmp_path)
    skills_db, wiki_db, memory_db = _dbs(tmp_path)

    first = ex.run(
        db_path=skills_db,
        wiki_db_path=wiki_db,
        memory_db_path=memory_db,
        plan_path=plan_path,
        apply=True,
        yes=True,
        no_backup=True,
    )
    assert first["executed_total"] > 0

    conn = db.connect_skills(tmp_path)
    wiki = db.connect_wiki(tmp_path)
    mem = db.connect_memory(tmp_path)
    try:
        status_before = {
            r["memory_id"]: r["status"]
            for r in conn.execute("SELECT memory_id, status FROM skill_candidates")
        }
        pages_before = wiki.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0]
        audit_before = mem.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        mig_before = mem.execute("SELECT COUNT(*) FROM migration_log").fetchone()[0]
    finally:
        conn.close()
        wiki.close()
        mem.close()

    second = ex.run(
        db_path=skills_db,
        wiki_db_path=wiki_db,
        memory_db_path=memory_db,
        plan_path=plan_path,
        apply=True,
        yes=True,
        no_backup=True,
    )
    assert second["executed_total"] == 0
    assert second["skipped_total"] == second["planned_total"]

    conn = db.connect_skills(tmp_path)
    wiki = db.connect_wiki(tmp_path)
    mem = db.connect_memory(tmp_path)
    try:
        assert {
            r["memory_id"]: r["status"]
            for r in conn.execute("SELECT memory_id, status FROM skill_candidates")
        } == status_before
        assert (
            wiki.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0]
            == pages_before
        )
        assert (
            mem.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == audit_before
        )
        assert (
            mem.execute("SELECT COUNT(*) FROM migration_log").fetchone()[0]
            == mig_before
        )
    finally:
        conn.close()
        wiki.close()
        mem.close()


def test_existing_page_for_same_candidate_is_skipped(tmp_path):
    """幂等：同源候选已生成页 → 跳过（不重复建页、不改候选状态）。"""
    _seed_all(tmp_path)
    plan_path = _export_plan(tmp_path)
    skills_db, wiki_db, memory_db = _dbs(tmp_path)

    ex.run(
        db_path=skills_db,
        wiki_db_path=wiki_db,
        memory_db_path=memory_db,
        plan_path=plan_path,
        apply=True,
        yes=True,
        no_backup=True,
    )
    # 模拟崩溃窗口：页面已在，候选状态被回滚为 pending
    conn = db.connect_skills(tmp_path)
    conn.execute(
        "UPDATE skill_candidates SET status='pending' WHERE memory_id IN ('w1','w2')"
    )
    conn.commit()
    conn.close()

    result = ex.run(
        db_path=skills_db,
        wiki_db_path=wiki_db,
        memory_db_path=memory_db,
        plan_path=plan_path,
        apply=True,
        yes=True,
        no_backup=True,
    )
    # w1/w2 页面与出处均已存在 → 跳过；w3 正文空 → 跳过
    assert result["to_wiki"]["executed"] == 0
    assert result["to_wiki"]["skipped"] == 3
    wiki = db.connect_wiki(tmp_path)
    try:
        assert wiki.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] == 1
    finally:
        wiki.close()


def test_apply_requires_explicit_db_yes_and_rejects_prod_path(tmp_path):
    _seed_all(tmp_path)
    plan_path = _export_plan(tmp_path)
    skills_db, wiki_db, memory_db = _dbs(tmp_path)

    # 1) 缺 --yes
    with pytest.raises(ex.GuardRefused):
        ex.run(
            db_path=skills_db,
            wiki_db_path=wiki_db,
            memory_db_path=memory_db,
            plan_path=plan_path,
            apply=True,
            yes=False,
        )
    # 2) 生产路径（data/data）
    prod = tmp_path / "data" / "data" / "skills.db"
    with pytest.raises(ex.GuardRefused):
        ex.run(
            db_path=prod,
            wiki_db_path=wiki_db,
            memory_db_path=memory_db,
            plan_path=plan_path,
            apply=True,
            yes=True,
            no_backup=True,
        )
    # 3) 闸门函数本身可单独断言
    problems = ex.apply_guards(
        db_path=prod,
        wiki_db_path=wiki_db,
        memory_db_path=memory_db,
        explicit_db=True,
        assume_yes=True,
    )
    assert any("data/data" in p for p in problems)


def test_plan_path_absent_replans_from_db(tmp_path):
    _seed_all(tmp_path)
    skills_db, wiki_db, memory_db = _dbs(tmp_path)
    result = ex.run(
        db_path=skills_db,
        wiki_db_path=wiki_db,
        memory_db_path=memory_db,
        plan_path=None,
        apply=False,
        stale_days=30,
    )
    assert result["planned_total"] == 8
    assert result["to_wiki"]["create"] == 1
    assert result["to_merge"]["executed"] == 3


def test_same_title_page_skips_wiki_conversion(tmp_path):
    """A-5 R5：同题预查（active + draft）撞题 → 跳过，绝不自动建页。"""
    content = "T486 同题预查测试正文"
    conn = db.connect_skills(tmp_path)
    skill_candidates_dao.create_candidate(
        conn,
        {
            "memory_id": "t1",
            "name": "exp-t1",
            "content": content,
            "status": "pending",
            "suggested_kind": "wiki",
            "suggested_domain": "other",
        },
    )
    conn.commit()
    conn.close()
    wiki = db.connect_wiki(tmp_path)
    wiki_dao.insert_page(
        wiki,
        "manual-existing-page",
        title=content,  # 与候选派生 title 完全相同
        content="既有页面不同正文",
        status="active",
        origin={"session_ids": ["s-manual"]},
    )
    wiki.close()
    db.connect_memory(tmp_path).close()

    result = ex.run(
        db_path=tmp_path / "skills.db",
        wiki_db_path=tmp_path / "wiki.db",
        memory_db_path=tmp_path / "memory.db",
        plan_path=None,
        apply=True,
        yes=True,
        no_backup=True,
    )
    assert result["to_wiki"]["create"] == 0
    assert result["to_wiki"]["executed"] == 0
    assert result["to_wiki"]["skipped"] == 1
    assert any("同题" in reason for reason in result["to_wiki"]["skip_reasons"])

    conn = db.connect_skills(tmp_path)
    try:
        assert (
            conn.execute(
                "SELECT status FROM skill_candidates WHERE memory_id='t1'"
            ).fetchone()["status"]
            == "pending"
        )
    finally:
        conn.close()
    wiki = db.connect_wiki(tmp_path)
    try:
        assert wiki.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0] == 1
    finally:
        wiki.close()


def test_merge_target_chain_resolves_to_final_target(tmp_path):
    """簇代表本身也被合并时，成员指针链式解析到最终目标（不留指向已软置行）。"""
    conn = db.connect_skills(tmp_path)
    for rec in (
        {
            "memory_id": "c1",
            "name": "exp-c1",
            "content": "chain body",
            "status": "pending",
            "suggested_kind": "skill",
            "confidence": 0.9,
            "content_sha256": "f" * 64,
        },
        {
            "memory_id": "c2",
            "name": "exp-c2",
            "content": "chain body",
            "status": "pending",
            "suggested_kind": "skill",
            "confidence": 0.5,
            "content_sha256": "f" * 64,
        },
    ):
        skill_candidates_dao.create_candidate(conn, rec)
    conn.execute(
        "UPDATE skill_candidates SET suggested_name='already-in-library' "
        "WHERE memory_id='c1'"
    )
    conn.execute(
        "INSERT INTO skills (name, sha256, content) VALUES (?,?,?)",
        ("already-in-library", "e" * 64, "landed skill markdown"),
    )
    conn.commit()
    conn.close()
    db.connect_wiki(tmp_path).close()
    db.connect_memory(tmp_path).close()

    ex.run(
        db_path=tmp_path / "skills.db",
        wiki_db_path=tmp_path / "wiki.db",
        memory_db_path=tmp_path / "memory.db",
        plan_path=None,
        apply=True,
        yes=True,
        no_backup=True,
    )
    conn = db.connect_skills(tmp_path)
    try:
        rows = {
            r["memory_id"]: dict(r)
            for r in conn.execute("SELECT memory_id, merged_into FROM skill_candidates")
        }
        assert rows["c1"]["merged_into"] == "skill:already-in-library"
        assert rows["c2"]["merged_into"] == "skill:already-in-library"
    finally:
        conn.close()


def test_merge_ledger_rows_and_pointers(tmp_path):
    _seed_all(tmp_path)
    plan_path = _export_plan(tmp_path)
    skills_db, wiki_db, memory_db = _dbs(tmp_path)

    ex.run(
        db_path=skills_db,
        wiki_db_path=wiki_db,
        memory_db_path=memory_db,
        plan_path=plan_path,
        apply=True,
        yes=True,
        no_backup=True,
    )
    conn = db.connect_skills(tmp_path)
    try:
        rows = {
            r["memory_id"]: dict(r)
            for r in conn.execute(
                "SELECT memory_id, status, merged_into, note FROM skill_candidates"
            )
        }
        assert rows["s2"]["status"] == "ignored"
        assert rows["s2"]["merged_into"] == "s1"
        assert rows["s4"]["merged_into"] == "skill:already-in-library"
        assert rows["s6"]["merged_into"] == "s7"
        assert rows["s1"]["status"] == "pending"  # 簇代表保留待 promote
        assert rows["s1"]["merged_into"] is None
        assert rows["s3"]["status"] == "pending"  # 无重复目标
    finally:
        conn.close()

    mem = db.connect_memory(tmp_path)
    try:
        merge_rows = mem.execute(
            "SELECT * FROM migration_log WHERE new_state LIKE '%merged_into%'"
        ).fetchall()
        assert len(merge_rows) == 3
        assert all(r["batch_id"].startswith("t486-") for r in merge_rows)
        actions = [
            r["action"]
            for r in mem.execute("SELECT action FROM audit_log ORDER BY id").fetchall()
        ]
        assert actions.count("merge") == 3
        assert actions.count("to_wiki") == 2
    finally:
        mem.close()
