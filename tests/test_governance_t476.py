# -*- coding: utf-8 -*-
"""tests/test_governance_t476.py：T-476 四模块治理（审计/迁移台账 + 六体检 + 统一管理面）。

覆盖：
1. ``audit_log`` / ``migration_log`` 表结构（§10.13 契约）；
2. 审计 before/after 快照写入与读取（JSON 结构化）；
3. ``migration_log`` 泛化写入 + ``route_migration_log`` 兼容双写；
4. 存量迁移脚本落通用 migration_log（batch_id + 前值快照）；
5. 六项体检：孤儿页 / 缺类页 / 无主记忆 / 僵尸候选 / 过期规则 / 元数据缺口；
6. ``scripts/governance_check.py --json`` 只读（DB hash 不变）；
7. 统一管理面读端点：wiki-pages / rules / memories 详情 / history / 鉴权。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import governance_dao
from sgme.data import memory_dao
from sgme.operations import governance as governance_ops
from sgme.server.app import create_app
from scripts import governance_check as check_script
from scripts import migrate_legacy_skill_methods as mig

ADMIN_KEY = "test-admin-key"
ADMIN = {"X-API-Key": ADMIN_KEY}


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_governance_tables_schema(tmp_path):
    conn = db_mod.connect_memory(tmp_path / "data")
    try:
        assert _cols(conn, "audit_log") == {
            "id", "asset_type", "asset_id", "action", "actor",
            "before_json", "after_json", "ts",
        }
        assert _cols(conn, "migration_log") == {
            "id", "asset_type", "asset_id", "old_state", "new_state",
            "batch_id", "reason", "ts",
        }
    finally:
        conn.close()


def test_governance_tables_migrate_on_reconnect(tmp_path):
    """老库缺表时 connect_memory 幂等补齐（不依赖 schema_versions 新版本号）。"""
    data = tmp_path / "data"
    conn = db_mod.connect_memory(data)
    for table in ("audit_log", "migration_log", "l1_sediment_log"):
        conn.execute(f"DROP TABLE {table}")
    conn.commit()
    conn.close()
    conn = db_mod.connect_memory(data)
    try:
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"audit_log", "migration_log", "l1_sediment_log"} <= tables
    finally:
        conn.close()


def test_record_audit_roundtrip(tmp_path):
    conn = db_mod.connect_memory(tmp_path / "data")
    try:
        assert governance_dao.record_audit(
            conn,
            asset_type="wiki", asset_id="page-1", action="update",
            actor="admin", before={"title": "旧"}, after={"title": "新"},
        )
        rows = governance_dao.list_audit(conn, asset_type="wiki", asset_id="page-1")
        assert len(rows) == 1
        assert rows[0]["action"] == "update"
        assert rows[0]["actor"] == "admin"
        assert rows[0]["before"] == {"title": "旧"}
        assert rows[0]["after"] == {"title": "新"}
    finally:
        conn.close()


def test_record_route_migration_dual_writes(tmp_path):
    conn = db_mod.connect_memory(tmp_path / "data")
    try:
        assert governance_dao.record_route_migration(
            conn,
            memory_id="m-1",
            old_route="skill_candidate",
            new_route="skill",
            old_dims=["skills", "goals"],
            batch_id="batch-1",
            reason="legacy_method_to_skill",
            ts="2026-12-02T00:00:00Z",
        )
        generic = conn.execute("SELECT * FROM migration_log").fetchone()
        assert generic["asset_type"] == "memory"
        assert generic["asset_id"] == "m-1"
        assert json.loads(generic["old_state"]) == {
            "route": "skill_candidate", "dimensions": ["skills", "goals"],
        }
        assert json.loads(generic["new_state"]) == {"route": "skill"}
        assert generic["batch_id"] == "batch-1"

        legacy = conn.execute("SELECT * FROM route_migration_log").fetchone()
        assert legacy["memory_id"] == "m-1"
        assert legacy["old_route"] == "skill_candidate"
        assert legacy["new_route"] == "skill"
        assert json.loads(legacy["old_dims"]) == ["skills", "goals"]
    finally:
        conn.close()


def test_memory_deletion_dual_audit(tmp_path):
    """memory 删除：deletion_audit 为主，同时写通用 audit_log（T-476）。"""
    conn = db_mod.connect_memory(tmp_path / "data")
    try:
        memory_dao.record_deletion_audit(
            conn, memory_id="m-del", mode="logical", triggered_by="admin",
            reason="test", snapshot_json=json.dumps({"content": "旧"}),
        )
        assert conn.execute("SELECT COUNT(*) FROM deletion_audit").fetchone()[0] == 1
        row = conn.execute(
            "SELECT * FROM audit_log WHERE asset_type='memory' AND asset_id='m-del'"
        ).fetchone()
        assert row is not None
        assert row["action"] == "delete_logical"
        assert json.loads(row["before_json"]) == {"content": "旧"}
    finally:
        conn.close()


def test_migrate_script_writes_generic_log(tmp_path):
    conn = db_mod.connect_memory(tmp_path / "data")
    cfg = sgme_config.load_config()
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    try:
        conn.execute(
            "INSERT INTO memories (memory_id, content, memory_type, priority,"
            " time_velocity, created_at, updated_at, status, route, lifecycle, inject_tier)"
            " VALUES ('m-method','先备份数据库，再执行迁移脚本，最后验证结果并确认退出码。',"
            " 'persona',50,'slow','2026-08-01T00:00:00Z','2026-08-01T00:00:00Z',"
            " 'active','skill_candidate',NULL,NULL)"
        )
        conn.commit()
        # trust_legacy_route=True：本用例验的是「迁移脚本写通用 migration_log」，
        # 与 2.1 判据无关。默认 judge_mode="content" 会走 decide_route，而 2.1 目标
        # 收缩（D-98）把「无人物主体」的纯技术正文判 discard——样例正文正是这类，
        # eligible 恒 0（见 test_build_plan_content_only_follows_2_1_shrink）。
        plan = mig.build_plan(conn, trust_legacy_route=True)
        assert plan["eligible"] == 1
        mig.apply_plan(conn, plan, batch_id="batch-t476", now="2026-12-02T00:00:00Z")
        row = conn.execute("SELECT * FROM migration_log").fetchone()
        assert row is not None
        assert row["asset_type"] == "memory"
        assert row["asset_id"] == "m-method"
        assert row["batch_id"] == "batch-t476"
        assert json.loads(row["old_state"])["route"] == "skill_candidate"
    finally:
        conn.close()


# ---------- 六项体检 ----------

@pytest.fixture
def conns(tmp_path):
    data = tmp_path / "data"
    mem = db_mod.connect_memory(data)
    wiki = db_mod.connect_wiki(data)
    skills = db_mod.connect_skills(data)
    yield mem, wiki, skills
    for c in (mem, wiki, skills):
        c.close()


def _seed_issue_rows(mem, wiki, skills):
    wiki.execute(
        "INSERT INTO wiki_pages (page_id,title,content,category,status,updated_at,"
        "origin_json,page_version) VALUES ('p-orphan','孤儿页','正文',NULL,'active',"
        "'2026-12-01T00:00:00Z',NULL,1)"
    )
    wiki.execute(
        "INSERT INTO wiki_pages (page_id,title,content,category,status,updated_at,"
        "origin_json,page_version) VALUES ('p-linked','有链页','正文','技术','active',"
        "'2026-12-01T00:00:00Z','{\"session_ids\":[\"s1\"]}',1)"
    )
    wiki.execute(
        "INSERT INTO wiki_links (source_id,target_id,rel_type,confidence,source,created_at)"
        " VALUES ('p-linked','p-linked','related',1.0,'test','2026-12-01T00:00:00Z')"
    )
    wiki.commit()

    mem.execute(
        "INSERT INTO memories (memory_id,content,memory_type,priority,time_velocity,"
        "created_at,updated_at,status,scope,owner_role_id,certainty)"
        " VALUES ('m-ownerless','无主代理记忆','persona',50,'slow',"
        "'2026-12-01T00:00:00Z','2026-12-01T00:00:00Z','active','agent',NULL,NULL)"
    )
    mem.commit()

    old = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
    skills.execute(
        "INSERT INTO skill_candidates (memory_id,name,description,content,confidence,"
        "status,source,created_at,updated_at) VALUES ('m-zombie','zombie-skill','',"
        "'正文',0.5,'pending','memory_route',?,?)",
        (old, old),
    )
    skills.execute(
        "INSERT INTO skills (name,sha256,content,updated_at,status) VALUES "
        "('missing-version','sha','正文','2026-12-01T00:00:00Z','active')"
    )
    skills.commit()


def test_run_checks_detects_six_issues_without_mutation(conns):
    mem, wiki, skills = conns
    _seed_issue_rows(mem, wiki, skills)
    rules_doc = {
        "version": 1,
        "levels": {"H": "硬约束", "C": "行为约定"},
        "rules": [
            {"id": "H-900", "level": "H", "statement": "缺 verify 的 H 级", "status": "active"},
            {"id": "C-900", "level": "C", "statement": "约定", "status": "active"},
        ],
    }
    before = {
        "wiki_pages": wiki.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0],
        "memories": mem.execute("SELECT COUNT(*) FROM memories").fetchone()[0],
        "skill_candidates": skills.execute("SELECT COUNT(*) FROM skill_candidates").fetchone()[0],
        "skills": skills.execute("SELECT COUNT(*) FROM skills").fetchone()[0],
    }

    report = governance_ops.run_checks(
        mem_conn=mem, wiki_conn=wiki, skills_conn=skills,
        rules_doc=rules_doc, sample_limit=50,
    )
    checks = {c["key"]: c for c in report["checks"]}
    assert checks["wiki_orphan_pages"]["count"] == 1
    assert checks["wiki_missing_category"]["count"] == 1
    assert checks["memory_ownerless"]["count"] == 1
    assert checks["skill_zombie_candidates"]["count"] == 1
    assert checks["rules_stale"]["count"] >= 1
    assert checks["metadata_gaps"]["count"] >= 3
    assert report["total_issues"] == sum(c["count"] for c in report["checks"])

    after = {
        "wiki_pages": wiki.execute("SELECT COUNT(*) FROM wiki_pages").fetchone()[0],
        "memories": mem.execute("SELECT COUNT(*) FROM memories").fetchone()[0],
        "skill_candidates": skills.execute("SELECT COUNT(*) FROM skill_candidates").fetchone()[0],
        "skills": skills.execute("SELECT COUNT(*) FROM skills").fetchone()[0],
    }
    assert after == before


def test_governance_script_json_is_read_only(tmp_path, capsys):
    data = tmp_path / "data"
    mem = db_mod.connect_memory(data)
    wiki = db_mod.connect_wiki(data)
    skills = db_mod.connect_skills(data)
    _seed_issue_rows(mem, wiki, skills)
    mem.close(); wiki.close(); skills.close()
    hashes = {name: _sha(data / name) for name in ("memory.db", "wiki.db", "skills.db")}

    code = check_script.main(["--data-dir", str(data), "--json"])
    assert code == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["total_issues"] >= 6
    assert {c["key"] for c in payload["checks"]} >= {
        "wiki_orphan_pages", "wiki_missing_category", "memory_ownerless",
        "skill_zombie_candidates", "rules_stale", "metadata_gaps",
    }
    assert {name: _sha(data / name) for name in hashes} == hashes


# ---------- 统一管理面（只读） ----------

@pytest.fixture
def app_client(tmp_path, monkeypatch):
    cfg = sgme_config.load_config()
    data = tmp_path / "data"
    mem, session, wiki = db_mod.init_databases(data)
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    wiki.execute(
        "INSERT INTO wiki_pages (page_id,title,content,category,status,updated_at,"
        "origin_json,page_version) VALUES ('p-1','统一页','正文','技术','active',"
        "'2026-12-01T00:00:00Z','{\"session_ids\":[\"s1\"]}',3)"
    )
    wiki.commit()
    mem.execute(
        "INSERT INTO memories (memory_id,content,memory_type,priority,time_velocity,"
        "created_at,updated_at,status) VALUES ('m-1','统一记忆','persona',50,'slow',"
        "'2026-12-01T00:00:00Z','2026-12-01T00:00:00Z','active')"
    )
    mem.commit()
    governance_dao.record_audit(
        mem, asset_type="memory", asset_id="m-1", action="update",
        actor="admin", before={"content": "旧"}, after={"content": "新"},
    )
    governance_dao.record_route_migration(
        mem, memory_id="m-1", old_route="memory", new_route="wiki",
        old_dims=["tech"], batch_id="b-1", reason="test",
    )
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)
    app = create_app(
        cfg=cfg, mem_conn=mem, session_conn=session, wiki_conn=wiki,
        data_dir=data, admin_key=ADMIN_KEY, agent_key="test-agent-key",
        bearer_token="", agent_store_path=tmp_path / "agent_keys.json",
    )
    client = TestClient(app)
    yield client
    db_mod.close(mem); db_mod.close(session); db_mod.close(wiki)


def test_wiki_write_records_audit(app_client):
    """wiki 写路径落统一审计（T-476）：create → audit_log → /history 可追。"""
    r = app_client.post(
        "/v1/wiki/pages",
        json={"title": "审计页", "content": "正文", "origin": {"session_ids": ["s1"]}},
        headers={"X-API-Key": "test-agent-key"},
    )
    assert r.status_code == 200, r.text
    page_id = r.json()["page_id"]
    h = app_client.get(f"/v1/admin/wiki-pages/{page_id}/history", headers=ADMIN)
    assert h.status_code == 200
    assert h.json()["audit"][0]["action"] == "create"
    assert h.json()["audit"][0]["after"]["page_id"] == page_id


def test_wiki_source_ref_records_sediment(app_client):
    """调用端提交 wiki 带 source_ref → 记 l1_sediment_log；raw 查不到 → orphan=1。"""
    r = app_client.post(
        "/v1/wiki/pages",
        json={
            "title": "沉淀页", "content": "正文",
            "origin": {"session_ids": ["s1"], "source_ref": "missing-raw-ref"},
        },
        headers={"X-API-Key": "test-agent-key"},
    )
    assert r.status_code == 200, r.text
    page_id = r.json()["page_id"]
    mem_conn = app_client.app.state.mem_conn
    row = mem_conn.execute(
        "SELECT * FROM l1_sediment_log WHERE source_ref='missing-raw-ref'"
    ).fetchone()
    assert row is not None
    assert row["asset_type"] == "wiki"
    assert row["asset_id"] == page_id
    assert row["orphan"] == 1


def test_governance_health_endpoint(app_client):
    """六项体检端点：返回结构齐全，只读（不要求全绿）。"""
    r = app_client.get("/v1/admin/governance/health", headers=ADMIN)
    assert r.status_code == 200
    body = r.json()
    assert {c["key"] for c in body["checks"]} == {
        "wiki_orphan_pages", "wiki_missing_category", "memory_ownerless",
        "skill_zombie_candidates", "rules_stale", "metadata_gaps",
    }
    assert "total_issues" in body


def test_unified_asset_read_surface(app_client):
    assert app_client.get("/v1/admin/wiki-pages").status_code == 403
    r = app_client.get("/v1/admin/wiki-pages", headers=ADMIN)
    assert r.status_code == 200
    assert r.json()["total"] == 1
    assert r.json()["pages"][0]["page_id"] == "p-1"

    r = app_client.get("/v1/admin/wiki-pages/p-1", headers=ADMIN)
    assert r.status_code == 200
    assert r.json()["page"]["title"] == "统一页"

    r = app_client.get("/v1/admin/rules", headers=ADMIN)
    assert r.status_code == 200
    assert r.json()["total"] >= 1
    rid = r.json()["rules"][0]["id"]
    assert app_client.get(f"/v1/admin/rules/{rid}", headers=ADMIN).status_code == 200

    r = app_client.get("/v1/admin/memories/m-1", headers=ADMIN)
    assert r.status_code == 200
    assert r.json()["memory"]["content"] == "统一记忆"

    r = app_client.get("/v1/admin/memories/m-1/history", headers=ADMIN)
    assert r.status_code == 200
    body = r.json()
    assert body["audit"][0]["action"] == "update"
    assert body["migrations"][0]["batch_id"] == "b-1"
    assert app_client.get("/v1/admin/wiki-pages/p-404", headers=ADMIN).status_code == 404

def test_build_plan_content_only_follows_2_1_shrink(tmp_path):
    """2.1 目标收缩（D-98）后：纯技术正文走 content 判定口径 → discard，不进迁移计划。

    背景（2026-12-10）：`build_plan` 默认 `judge_mode="content"` 会调 `decide_route`；
    D-98 把「无人物主体」的技术步骤判 `discard`（reason=no_person_subject），于是这类
    存量记忆不再被「迁移进 skill 路线」。本用例锁死这个交叉行为——判据再改就红，
    避免又出现「迁移脚本空跑而无人察觉」（T-476 用例曾因此静默失败）。
    """
    conn = db_mod.connect_memory(tmp_path / "data")
    cfg = sgme_config.load_config()
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    try:
        conn.execute(
            "INSERT INTO memories (memory_id, content, memory_type, priority,"
            " time_velocity, created_at, updated_at, status, route, lifecycle, inject_tier)"
            " VALUES ('m-tech','先备份数据库，再执行迁移脚本，最后验证结果并确认退出码。',"
            " 'persona',50,'slow','2026-08-01T00:00:00Z','2026-08-01T00:00:00Z',"
            " 'active','skill_candidate',NULL,NULL)"
        )
        conn.commit()
        plan = mig.build_plan(conn)  # 默认 content 口径

        assert plan["total_scanned"] == 1
        assert plan["eligible"] == 0
        assert plan["skipped"]["not_method"] == 1
        assert plan["decision_counts"].get("discard") == 1

        # 显式 trust_legacy_route 才绕过判据（存量迁移用「照旧迁」而不是「按新判据重判」）
        assert mig.build_plan(conn, trust_legacy_route=True)["eligible"] == 1
    finally:
        conn.close()
