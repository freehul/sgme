# -*- coding: utf-8 -*-
"""tests/test_t476_residual.py：T-476 残留三项（资产动作端点审计 / rules 发布审计 / 迁移回退执行器）。

覆盖：
1. skill 资产动作端点写审计：PUT /v1/admin/skills/{name}、DELETE /v1/admin/skills/{name}、
   POST /v1/admin/skill-candidates/adopt（断言 audit_log 真落行，不只是函数被调用）；
2. wiki 动作端点补审计：POST /v1/wiki/ingest（任务提交）、POST /v1/wiki/evolve/trigger、
   MCP wiki_page_update / wiki_page_add（HTTP 与 MCP 两条入口都收敛）；
3. rules 发布审计：scripts/sgme_rules_sync.py 真实发布后落 audit_log（before/after 区块版本）；
4. migration_log 回退执行器：dry-run 不动数据、--apply 只还原该 batch、三类拒绝
   （batch_not_found / already_rolled_back / modified_since）、台账行不删。
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import governance_dao
from sgme.data import memory_dao
from sgme.operations import governance as governance_ops
from sgme.server.app import create_app

ADMIN_KEY = "test-admin-key"
ADMIN = {"X-API-Key": ADMIN_KEY}
AGENT_KEY = "test-agent-key"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _audit_rows(mem_conn, asset_type: str, action: str | None = None) -> list[dict]:
    rows = governance_dao.list_audit(mem_conn, asset_type=asset_type, limit=200)
    if action is None:
        return rows
    return [r for r in rows if r["action"] == action]


# ---------- 1. skill 资产动作端点审计 ----------

def _run_git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


@pytest.fixture
def skill_repo(tmp_path: Path) -> Path:
    src = tmp_path / "skills_src"
    src.mkdir()
    _run_git(src, "init")
    _run_git(src, "config", "user.email", "test@sgme.local")
    _run_git(src, "config", "user.name", "SGME Test")
    (src / ".gitignore").write_text("*\n!*/\n!*/SKILL.md\n", encoding="utf-8")
    _run_git(src, "add", "-f", ".gitignore")
    _run_git(src, "commit", "-m", "chore: 初始化测试技能仓")
    return src


def _valid_content(name: str = "audit-skill") -> str:
    return (
        "---\n"
        f"name: {name}\n"
        "description: 审计测试技能\n"
        "version: 1.0.0\n"
        "pattern: manual\n"
        "category: testing\n"
        "triggers:\n  - 审计\n"
        "---\n# 标题\n\n正文\n"
    )


@pytest.fixture
def skills_app(tmp_path, skill_repo, monkeypatch):
    """skill 写端点可用的隔离 app（skills 启用 + git 源目录指向 tmp）。"""
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)
    cfg = sgme_config.load_config()
    cfg["skills"] = {
        "enabled": True,
        "source_dirs": [str(skill_repo)],
        "tombstone_registry": str(tmp_path / "data" / "skills" / "tombstones.json"),
    }
    data = tmp_path / "data"
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(data)
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    mem_conn.execute(
        "INSERT INTO memories (memory_id,content,memory_type,priority,time_velocity,"
        "created_at,updated_at,status,route) VALUES ('m-adopt','技能候选记忆','persona',50,"
        "'slow','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z','active','skill_candidate')"
    )
    mem_conn.commit()
    app = create_app(
        cfg=cfg, mem_conn=mem_conn, session_conn=session_conn, wiki_conn=wiki_conn,
        data_dir=data, admin_key=ADMIN_KEY, agent_key=AGENT_KEY,
        bearer_token="", agent_store_path=tmp_path / "agent_keys.json",
    )
    client = TestClient(app)
    yield client, mem_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


def test_skills_put_records_audit(skills_app):
    """PUT /v1/admin/skills/{name} 覆盖技能 → audit_log 落 put 行（before/after 快照）。"""
    client, mem_conn = skills_app
    before = len(_audit_rows(mem_conn, "skill"))
    r = client.put(
        "/v1/admin/skills/audit-skill", json={"content": _valid_content()},
        headers=ADMIN,
    )
    assert r.status_code == 200, r.text
    rows = _audit_rows(mem_conn, "skill", action="put")
    assert len(rows) == before + 1
    row = rows[0]
    assert row["asset_id"] == "audit-skill"
    assert row["actor"] == "admin"
    assert row["before"] == {"exists": False}
    assert row["after"]["name"] == "audit-skill"
    assert row["after"]["ok"] is True


def test_skills_delete_records_audit(skills_app):
    """DELETE /v1/admin/skills/{name} → audit_log 落 remove 行（幂等删除也留痕）。"""
    client, mem_conn = skills_app
    client.put(
        "/v1/admin/skills/audit-del", json={"content": _valid_content("audit-del")},
        headers=ADMIN,
    )
    before = len(_audit_rows(mem_conn, "skill", action="remove"))
    r = client.delete("/v1/admin/skills/audit-del", headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True  # source_dirs 主路径契约（软删）
    rows = _audit_rows(mem_conn, "skill", action="remove")
    assert len(rows) == before + 1
    assert rows[0]["before"] == {"exists": True}
    assert rows[0]["after"]["ok"] is True


def test_skill_candidate_adopt_records_audit(skills_app):
    """POST /v1/admin/skill-candidates/adopt（旧通道）→ audit_log 落 adopt 行。"""
    client, mem_conn = skills_app
    before = len(_audit_rows(mem_conn, "skill", action="adopt"))
    r = client.post(
        "/v1/admin/skill-candidates/adopt",
        json={"memory_id": "m-adopt"},
        headers=ADMIN,
    )
    assert r.status_code == 200, r.text
    rows = _audit_rows(mem_conn, "skill", action="adopt")
    assert len(rows) == before + 1
    # asset_id = 候选名（由正文派生）；旧通道 memory_id 兜底
    assert rows[0]["asset_id"]
    assert rows[0]["after"]["status"] in ("pending", "accepted", "promoted", "ignored")


# ---------- 2. wiki 动作端点补审计（HTTP + MCP） ----------

@pytest.fixture
def wiki_app(tmp_path, monkeypatch):
    """wiki 写端点可用的隔离 app（复用 test_governance_t476 的 app_client 范式）。"""
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)
    cfg = sgme_config.load_config()
    data = tmp_path / "data"
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(data)
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    wiki_conn.execute(
        "INSERT INTO wiki_pages (page_id,title,content,category,status,updated_at,"
        "origin_json,page_version) VALUES ('p-audit','审计页','正文','技术','active',"
        "'2026-12-01T00:00:00Z','{\\\"session_ids\\\":[\\\"s1\\\"]}',1)"
    )
    wiki_conn.commit()
    app = create_app(
        cfg=cfg, mem_conn=mem_conn, session_conn=session_conn, wiki_conn=wiki_conn,
        data_dir=data, admin_key=ADMIN_KEY, agent_key=AGENT_KEY,
        bearer_token="", agent_store_path=tmp_path / "agent_keys.json",
    )
    client = TestClient(app)
    yield client, mem_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


def test_wiki_ingest_submit_records_audit(wiki_app):
    """POST /v1/wiki/ingest 任务提交成功 → audit_log 落 ingest_submit 行（同步，不依赖后台）。"""
    client, mem_conn = wiki_app
    before = len(_audit_rows(mem_conn, "wiki", action="ingest_submit"))
    r = client.post(
        "/v1/wiki/ingest",
        json={"source_type": "text", "content": "一段待提炼文本", "title": "ingest-audit"},
        headers={"X-API-Key": AGENT_KEY},
    )
    assert r.status_code == 200, r.text
    task_id = r.json()["task_id"]
    rows = _audit_rows(mem_conn, "wiki", action="ingest_submit")
    assert len(rows) == before + 1
    assert rows[0]["asset_id"] == task_id
    assert rows[0]["after"]["status"] == "queued"
    assert rows[0]["after"]["source_type"] == "text"


def test_wiki_evolve_trigger_records_audit(wiki_app, monkeypatch):
    """POST /v1/wiki/evolve/trigger → audit_log 落 evolve_trigger 行（LLM 打桩）。"""
    from sgme.operations.errors import OperationResult

    def _fake_evolve(conn_wiki, conn_session, llm_cfg, **kwargs):
        return OperationResult.succeed({"status": "done", "processed": 0})

    monkeypatch.setattr(
        "sgme.operations.evolve.evolve_trigger", _fake_evolve, raising=True
    )
    client, mem_conn = wiki_app
    before = len(_audit_rows(mem_conn, "wiki", action="evolve_trigger"))
    r = client.post("/v1/wiki/evolve/trigger", json={}, headers={"X-API-Key": AGENT_KEY})
    assert r.status_code == 200, r.text
    rows = _audit_rows(mem_conn, "wiki", action="evolve_trigger")
    assert len(rows) == before + 1
    assert rows[0]["after"]["status"] == "done"


@pytest.fixture
def mcp_wiki(tmp_path, monkeypatch):
    """MCP server（绑定隔离 app_state；复用 test_mcp_wiki 范式）。"""
    import asyncio

    monkeypatch.setenv("SGME_CONFIG_PATH", str(tmp_path / "sgme_test.yaml"))
    cfg = sgme_config.load_config()
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    from sgme.data import wiki_dao
    from sgme.server.app import AgentKeyStore
    from sgme.mcp_server import bind_app_state, build_mcp_server

    wiki_dao.insert_page(
        wiki_conn, "p-audit", "审计页", "正文", category="技术", tags=["架构"],
    )
    wiki_conn.commit()

    bind_app_state({
        "cfg": cfg, "mem_conn": mem_conn,
        "session_conn": session_conn, "wiki_conn": wiki_conn,
        "key_store": AgentKeyStore(
            admin_key=ADMIN_KEY, agent_key=AGENT_KEY,
            store_path=tmp_path / "agent_keys.json",
        ),
    })
    server = build_mcp_server()

    def _call(name: str, args: dict):
        raw = asyncio.run(server.call_tool(name, args))
        results, _meta = raw if isinstance(raw, tuple) else (raw, None)
        return "\n".join(c.text for c in results if getattr(c, "text", None))

    yield _call, mem_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


def test_mcp_wiki_update_records_audit(mcp_wiki):
    """MCP wiki_page_update（PATCH 等价入口）→ audit_log 落 update 行（actor=mcp）。"""
    call, mem_conn = mcp_wiki
    before = len(_audit_rows(mem_conn, "wiki", action="update"))
    text = call("wiki_page_update", {"page_id": "p-audit", "content": "追加内容"})
    assert '"error"' not in text, text
    rows = _audit_rows(mem_conn, "wiki", action="update")
    assert len(rows) == before + 1
    assert rows[0]["asset_id"] == "p-audit"
    assert rows[0]["actor"] == "mcp"
    assert rows[0]["before"]["title"] == "审计页"


def test_mcp_wiki_add_records_audit(mcp_wiki):
    """MCP wiki_page_add（create 入口）→ audit_log 落 create 行。"""
    call, mem_conn = mcp_wiki
    before = len(_audit_rows(mem_conn, "wiki", action="create"))
    text = call("wiki_page_add", {
        "title": "MCP 审计页", "content": "正文",
        "origin": {"session_ids": ["s1"]},
    })
    assert '"error"' not in text, text
    rows = _audit_rows(mem_conn, "wiki", action="create")
    assert len(rows) == before + 1
    assert rows[0]["actor"] == "mcp"
    assert rows[0]["after"]["title"] == "MCP 审计页"


# ---------- 3. rules 发布审计 ----------

def _write_rules_doc(path: Path, version: int) -> None:
    """最小合法 rules 文档（validate_rules 口径：H 级 active 必带 verify）。"""
    path.write_text(
        "version: %d\nlevels:\n  H: 硬约束\n  C: 行为约定\nrules:\n"
        "  - id: H-001\n    level: H\n    statement: 发布审计测试规则\n"
        "    status: active\n    verify: 检索 rules.yaml 即可复核\n"
        "  - id: C-001\n    level: C\n    statement: 约定条款\n    status: active\n"
        % version,
        encoding="utf-8",
    )


def _old_block_text() -> str:
    """带旧版本受管区块的配置文件正文（发布前快照）。"""
    return (
        "# 测试配置文件\n\n"
        "<!-- SGME:RULES v1 BEGIN -->\n"
        "[SGME 铁律 v1 · 2 条生效 / 2 条] 旧区块\n"
        "<!-- SGME:RULES END -->\n"
    )


def test_rules_publish_records_audit(tmp_path, monkeypatch):
    """scripts/sgme_rules_sync.py 真实发布（v1→v2）→ audit_log 落 rule 发布行。"""
    from scripts import sgme_rules_sync as rules_sync_script

    data = tmp_path / "data"
    mem_conn = db_mod.connect_memory(data)
    try:
        rules = tmp_path / "rules.yaml"
        _write_rules_doc(rules, version=2)
        target = tmp_path / "AGENTS.md"
        target.write_text(_old_block_text(), encoding="utf-8")

        code = rules_sync_script.main([
            "--data-dir", str(data), "--rules", str(rules), str(target),
        ])
        assert code == 0
        rows = _audit_rows(mem_conn, "rule", action="publish")
        assert len(rows) == 1
        row = rows[0]
        assert row["asset_type"] == "rule"
        assert row["action"] == "publish"
        assert row["actor"] == "cli"
        assert row["before"] == {"block_version": 1}
        assert row["after"]["block_version"] == 2
        # 区块已被真实重写为 v2（发布生效的证据）
        assert "SGME:RULES v2 BEGIN" in target.read_text(encoding="utf-8")

        # 幂等重跑：区块已最新（unchanged）→ 不产生新审计行
        code2 = rules_sync_script.main([
            "--data-dir", str(data), "--rules", str(rules), str(target),
        ])
        assert code2 == 0
        assert len(_audit_rows(mem_conn, "rule", action="publish")) == 1
    finally:
        mem_conn.close()


# ---------- 4. migration_log 回退执行器 ----------

@pytest.fixture
def migrated_db(tmp_path):
    """一条已迁移的记忆 + migration_log 台账行（batch=mig-1）。"""
    data = tmp_path / "data"
    conn = db_mod.connect_memory(data)
    memory_dao.import_registry(conn, sgme_config.load_config()["dimensions"],
                              sgme_config.load_config()["aliases"])
    conn.execute(
        "INSERT INTO memories (memory_id,content,memory_type,priority,time_velocity,"
        "created_at,updated_at,status,route) VALUES ('m-mig','被迁移的记忆','persona',50,"
        "'slow','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z','active','skill')"
    )
    for dim in ("identity", "goals"):
        conn.execute(
            "INSERT INTO memory_tags (memory_id,dimension_id) VALUES ('m-mig',?)", (dim,)
        )
    conn.commit()
    governance_dao.record_route_migration(
        conn, memory_id="m-mig", old_route="memory", new_route="skill",
        old_dims=["goals"], batch_id="mig-1",
        reason="test_migration", ts="2026-12-02T00:00:00Z",
    )
    return conn


def test_rollback_dry_run_no_mutation(migrated_db, tmp_path):
    """plan_batch_rollback（dry-run）：出计划 + diff，且不动任何数据。"""
    conn = migrated_db
    before = _sha(tmp_path / "data" / "memory.db")
    plan = governance_ops.plan_batch_rollback(conn, "mig-1")
    assert plan["ok"] is True
    assert plan["dry_run"] is True
    assert plan["total"] == 1
    item = plan["rolled_back"][0]
    assert item["asset_id"] == "m-mig"
    assert item["diff"]["route"]["to"] == "memory"
    assert item["diff"]["dimensions"]["to"] == ["goals"]
    assert _sha(tmp_path / "data" / "memory.db") == before


def test_rollback_apply_restores_route_and_dims(migrated_db):
    """apply_batch_rollback：route + dimensions 写回旧值，审计留痕，台账行不删。"""
    conn = migrated_db
    result = governance_ops.apply_batch_rollback(conn, "mig-1", actor="ops")
    assert result["ok"] is True
    assert result["dry_run"] is False
    assert result["applied"] == ["m-mig"]
    mem = memory_dao.get_memory(conn, "m-mig")
    assert mem["route"] == "memory"
    assert mem["tags"] == ["goals"]  # ORDER BY dimension_id
    mig_rows = governance_dao.list_migrations(conn, batch_id="mig-1")
    assert len(mig_rows) == 1  # 迁移台账不删
    audit = _audit_rows(conn, "migration", action="rollback")
    assert len(audit) == 1
    assert audit[0]["asset_id"] == "mig-1"
    assert audit[0]["actor"] == "ops"


def test_rollback_second_apply_rejected(migrated_db, tmp_path):
    """二次回退：already_rolled_back 拒绝（审计面留痕防整批重放）。"""
    conn = migrated_db
    assert governance_ops.apply_batch_rollback(conn, "mig-1")["ok"] is True
    plan = governance_ops.plan_batch_rollback(conn, "mig-1")
    assert plan["ok"] is False
    assert plan["error"] == "already_rolled_back"
    code = _run_rollback_script(tmp_path, "mig-1", apply=True)
    assert code == 1


def test_rollback_missing_batch_rejected(migrated_db, tmp_path):
    """未找到 batch：batch_not_found 拒绝（dao 与脚本入口同口径）。"""
    plan = governance_ops.plan_batch_rollback(migrated_db, "no-such-batch")
    assert plan["ok"] is False
    assert plan["error"] == "batch_not_found"
    code = _run_rollback_script(tmp_path, "no-such-batch")
    assert code == 1


def test_rollback_modified_since_rejected(migrated_db):
    """迁移后目标被新链路改写（updated_at 前进）→ 该行 modified_since，不回退。"""
    conn = migrated_db
    conn.execute(
        "UPDATE memories SET updated_at='2026-12-03T00:00:00Z' WHERE memory_id='m-mig'"
    )
    conn.commit()
    plan = governance_ops.plan_batch_rollback(conn, "mig-1")
    assert plan["ok"] is True
    assert plan["rolled_back"] == []
    assert plan["rejected"][0]["reason"] == "modified_since"
    result = governance_ops.apply_batch_rollback(conn, "mig-1")
    assert result["applied"] == []
    assert memory_dao.get_memory(conn, "m-mig")["route"] == "skill"  # 未被动


def _run_rollback_script(tmp_path, batch_id: str, apply: bool = False) -> int:
    """跑 scripts/governance_migrate_rollback.py（隔离数据目录）。"""
    from scripts import governance_migrate_rollback as rollback_script

    argv = ["--batch-id", batch_id, "--data-dir", str(tmp_path / "data")]
    if apply:
        argv.append("--apply")
    return rollback_script.main(argv)


def test_rollback_script_dry_run_then_apply(tmp_path):
    """脚本入口：默认 dry-run 打印不动数据；--apply 只回退该 batch。"""
    data = tmp_path / "data"
    conn = db_mod.connect_memory(data)
    memory_dao.import_registry(conn, sgme_config.load_config()["dimensions"],
                              sgme_config.load_config()["aliases"])
    conn.execute(
        "INSERT INTO memories (memory_id,content,memory_type,priority,time_velocity,"
        "created_at,updated_at,status,route) VALUES ('m-script','脚本回退','persona',50,"
        "'slow','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z','active','wiki')"
    )
    conn.execute("INSERT INTO memory_tags (memory_id,dimension_id) VALUES ('m-script','identity')")
    conn.commit()
    governance_dao.record_route_migration(
        conn, memory_id="m-script", old_route="memory", new_route="wiki",
        old_dims=["identity", "goals"], batch_id="script-1",
        reason="script_test", ts="2026-12-02T00:00:00Z",
    )
    before = _sha(data / "memory.db")

    code = _run_rollback_script(tmp_path, "script-1")
    assert code == 0
    assert _sha(data / "memory.db") == before  # dry-run 零写入

    code = _run_rollback_script(tmp_path, "script-1", apply=True)
    assert code == 0
    mem = memory_dao.get_memory(conn, "m-script")
    assert mem["route"] == "memory"
    assert mem["tags"] == ["goals", "identity"]
    conn.close()
