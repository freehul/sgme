# -*- coding: utf-8 -*-
"""tests/test_skill_nomination_channel.py：调用端显式提名通道（D21-34 / D21-39）。

覆盖三层：
1. operations 层 ``adopt_nomination``：答辩成功时**建技能候选**（D21-39「候选唯一
   来源 = adopt」），失败不落候选；
2. HTTP agent 通道：``GET /v1/skills/nominations``（含惰性过期）+
   ``POST /v1/skills/nominations/adopt``（agent key，非 admin）；
3. MCP 工具：``skill_nomination_list`` / ``skill_nomination_adopt`` 已注册，
   采纳后候选池可见、指针置 adopted。

adopt 六条契约（content 必填 / 过 gates / 禁 scripts / 句子重合 / 幂等 / 非 pending）
由 tests/test_skill_nominations.py 的 DAO 用例锁死；本文件只验通道与候选落库。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.data import skill_candidates_dao as cand_dao
from sgme.data import skill_nomination_dao as nom
from sgme.mcp_server import ONBOARDING_TOOLS, bind_app_state, build_mcp_server
from sgme.server.app import create_app

ADMIN_KEY = "test-admin-key"
AGENT_KEY = "test-agent-key"
ADMIN_HEADERS = {"X-API-Key": ADMIN_KEY}
AGENT_HEADERS = {"X-API-Key": AGENT_KEY}


def _excerpt() -> str:
    return "部署 SGME 前必须先检查磁盘余量。确认无残留进程。"


def _seed(conn, source_ref: str = "raw:seg-1", *, excerpt: str | None = None,
          hash_text: str = "部署 SGME 前必须先检查磁盘余量。") -> str:
    return nom.create(
        conn,
        source_ref=source_ref,
        chunk_id="chunk-1",
        content_hash=nom.normalize_content_hash(hash_text),
        content_excerpt=_excerpt() if excerpt is None else excerpt,
    )


def _skill_md(
    body: str = "部署 SGME 前必须先检查磁盘余量。确认无残留进程后再继续迁移。",
    name: str = "deploy-check",
) -> str:
    return (
        "---\n"
        f"name: {name}\n"
        "description: 部署前检查磁盘余量\n"
        "category: ops\n"
        "---\n\n"
        f"# 部署前检查\n\n{body}\n"
    )


def _make_cfg(tmp_path) -> dict:
    """技能模块启用、无源目录：adopt 只需要 skills.db（候选池）。"""
    cfg = sgme_config.load_config()
    cfg["skills"] = {"enabled": True, "source_dirs": []}
    return cfg


# ---------------- HTTP agent 通道 ----------------


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("SGME_CONFIG_PATH", str(tmp_path / "sgme_test.yaml"))
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)
    cfg = _make_cfg(tmp_path)
    mem, session, wiki = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    application = create_app(
        cfg=cfg,
        mem_conn=mem,
        session_conn=session,
        wiki_conn=wiki,
        admin_key=ADMIN_KEY,
        agent_key=AGENT_KEY,
        agent_store_path=tmp_path / "agent_keys.json",
        start_background_tasks=False,
    )
    yield application
    db_mod.close(mem)
    db_mod.close(session)
    db_mod.close(wiki)
    if getattr(application.state, "skills_conn", None) is not None:
        db_mod.close(application.state.skills_conn)


@pytest.fixture
def client(app):
    return TestClient(app)


def test_http_list_agent_key_and_lazy_expiry(client, app):
    """GET 提名队列 agent key 可达；查询时惰性过期（30 天）。"""
    stale = _seed(app.state.mem_conn, source_ref="raw:stale")
    app.state.mem_conn.execute(
        "UPDATE skill_nominations SET created_at=? WHERE nomination_id=?",
        ("2026-10-01T00:00:00Z", stale),
    )
    app.state.mem_conn.commit()
    fresh = _seed(app.state.mem_conn, source_ref="raw:fresh")

    r = client.get("/v1/skills/nominations", headers=AGENT_HEADERS)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["count"] == 1
    assert [it["nomination_id"] for it in data["items"]] == [fresh]
    assert data["by_status"] == {"pending": 1, "expired": 1}
    assert data["expired_this_call"] == 1
    assert data["retention_days"] == 30


def test_http_list_requires_key(client):
    assert client.get("/v1/skills/nominations").status_code == 403


def test_http_adopt_agent_key_creates_candidate(client, app):
    """调用端（agent key）采纳 → 指针 adopted + 技能候选 pending（D21-39）。"""
    nid = _seed(app.state.mem_conn)
    r = client.post(
        "/v1/skills/nominations/adopt",
        headers=AGENT_HEADERS,
        json={"nomination_id": nid, "content": _skill_md()},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    assert data["nomination_id"] == nid
    assert data["skill_name"] == "deploy-check"
    assert data["candidate_id"]
    assert data["candidate_created"] is True

    row = app.state.mem_conn.execute(
        "SELECT status FROM skill_nominations WHERE nomination_id=?", (nid,)
    ).fetchone()
    assert row["status"] == "adopted"

    candidate = cand_dao.get_candidate(
        app.state.skills_conn, f"nom:{nid}"
    )
    assert candidate is not None
    assert candidate["name"] == "deploy-check"
    assert candidate["status"] == "pending"
    assert candidate["source"] == "nomination"
    assert candidate["suggested_kind"] == "skill"
    assert candidate["suggested_domain"] == "ops"
    assert "部署 SGME 前必须先检查磁盘余量" in candidate["content"]


def test_http_nomination_candidate_can_be_promoted(app):
    """采纳产生的候选不是死数据：accepted → promoted 能真落 skills 主表。"""
    from sgme.data import skills_dao
    from sgme.operations.skill_candidates import review_skill_candidate

    nid = _seed(app.state.mem_conn)
    from sgme.operations.skill_nominations import adopt_nomination

    adopted = adopt_nomination(app.state.mem_conn, app.state.skills_conn, nid, _skill_md())
    assert adopted["ok"] is True

    class _Hub:
        root = ""

        def put_skill(self, name: str, content: str) -> str:
            self.saved = (name, content)
            return f"/tmp/{name}/SKILL.md"

    hub = _Hub()
    accepted = review_skill_candidate(
        app.state.mem_conn, app.state.skills_conn, f"nom:{nid}", "accepted"
    )
    assert accepted.ok, accepted.message
    promoted = review_skill_candidate(
        app.state.mem_conn, app.state.skills_conn, f"nom:{nid}", "promoted", hub=hub
    )
    assert promoted.ok, promoted.message
    assert promoted.data["name"] == "deploy-check"
    assert skills_dao.get_skill(app.state.skills_conn, "deploy-check") is not None


def test_http_adopt_idempotent_candidate_once(client, app):
    nid = _seed(app.state.mem_conn)
    body = {"nomination_id": nid, "content": _skill_md()}
    first = client.post("/v1/skills/nominations/adopt", headers=AGENT_HEADERS, json=body)
    assert first.status_code == 200, first.text
    cid = first.json()["candidate_id"]

    second = client.post("/v1/skills/nominations/adopt", headers=AGENT_HEADERS, json=body)
    assert second.status_code == 200, second.text
    assert second.json()["already_adopted"] is True
    assert second.json()["candidate_id"] == cid

    rows = app.state.skills_conn.execute(
        "SELECT COUNT(*) FROM skill_candidates WHERE memory_id=?", (f"nom:{nid}",)
    ).fetchone()
    assert rows[0] == 1


def test_http_adopt_scripts_forbidden_leaves_no_candidate(client, app):
    """禁 scripts（DS-B-3）：拒绝且不落候选、指针保持 pending。"""
    nid = _seed(app.state.mem_conn)
    content = _skill_md().replace("category: ops\n", "category: ops\nscripts:\n  - run.py\n")
    r = client.post(
        "/v1/skills/nominations/adopt",
        headers=AGENT_HEADERS,
        json={"nomination_id": nid, "content": content},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "ERR_SKILL_SCRIPTS_FORBIDDEN"
    assert nom.get(app.state.mem_conn, nid)["status"] == "pending"
    assert cand_dao.get_candidate(app.state.skills_conn, f"nom:{nid}") is None


def test_http_adopt_mismatch_leaves_no_candidate(client, app):
    nid = _seed(app.state.mem_conn)
    unrelated = _skill_md("完全无关的正文，与磁盘检查毫无关系，纯属另起炉灶的新内容。")
    r = client.post(
        "/v1/skills/nominations/adopt",
        headers=AGENT_HEADERS,
        json={"nomination_id": nid, "content": unrelated},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "ERR_SKILL_NOMINATION_MISMATCH"
    assert nom.get(app.state.mem_conn, nid)["status"] == "pending"
    assert cand_dao.get_candidate(app.state.skills_conn, f"nom:{nid}") is None


def test_http_adopt_gate_violation_leaves_no_candidate(client, app):
    nid = _seed(app.state.mem_conn)
    r = client.post(
        "/v1/skills/nominations/adopt",
        headers=AGENT_HEADERS,
        json={"nomination_id": nid, "content": _skill_md(name="Bad_Name")},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "ERR_INVALID_ARGS"
    assert cand_dao.get_candidate(app.state.skills_conn, f"nom:{nid}") is None


def test_http_admin_adopt_also_creates_candidate(client, app):
    """既有 admin 入口不回归：同样建候选（单一机制）。"""
    nid = _seed(app.state.mem_conn)
    r = client.post(
        "/v1/admin/skill-candidates/adopt",
        headers=ADMIN_HEADERS,
        json={"nomination_id": nid, "content": _skill_md()},
    )
    assert r.status_code == 200, r.text
    assert r.json()["candidate_id"]
    assert cand_dao.get_candidate(app.state.skills_conn, f"nom:{nid}") is not None


def test_candidate_dedupe_across_nominations(app):
    """同正文来自两条指针 → 复用既有候选，不重复建行。"""
    nid1 = _seed(app.state.mem_conn, source_ref="raw:seg-1")
    nid2 = _seed(app.state.mem_conn, source_ref="raw:seg-2")
    from sgme.operations.skill_nominations import adopt_nomination

    r1 = adopt_nomination(app.state.mem_conn, app.state.skills_conn, nid1, _skill_md())
    assert r1["ok"] is True and r1["candidate_created"] is True
    r2 = adopt_nomination(app.state.mem_conn, app.state.skills_conn, nid2, _skill_md())
    assert r2["ok"] is True
    assert r2["candidate_created"] is False
    assert r2["candidate_id"] == r1["candidate_id"]
    rows = app.state.skills_conn.execute(
        "SELECT COUNT(*) FROM skill_candidates"
    ).fetchone()
    assert rows[0] == 1


# ---------------- MCP 通道 ----------------


def _call(mcp, name: str, args: dict) -> str:
    raw = asyncio.run(mcp.call_tool(name, args))
    results, _meta = raw if isinstance(raw, tuple) else (raw, None)
    return "\n".join(c.text for c in results if getattr(c, "text", None))


@pytest.fixture
def mcp(tmp_path, monkeypatch):
    monkeypatch.setenv("SGME_CONFIG_PATH", str(tmp_path / "sgme_test.yaml"))
    cfg = _make_cfg(tmp_path)
    mem, session, wiki = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    skills = db_mod.connect_skills(tmp_path / "data")
    from sgme.server.app import AgentKeyStore

    key_store = AgentKeyStore(
        admin_key=ADMIN_KEY,
        agent_key=AGENT_KEY,
        store_path=tmp_path / "agent_keys.json",
    )
    bind_app_state({
        "cfg": cfg,
        "mem_conn": mem,
        "session_conn": session,
        "wiki_conn": wiki,
        "skills_conn": skills,
        "key_store": key_store,
    })
    server = build_mcp_server()
    yield server, mem, skills
    db_mod.close(mem)
    db_mod.close(session)
    db_mod.close(wiki)
    db_mod.close(skills)


def test_mcp_nomination_tools_declared_and_registered(mcp):
    server, _mem, _skills = mcp
    declared = {t["name"] for t in ONBOARDING_TOOLS}
    assert {"skill_nomination_list", "skill_nomination_adopt"} <= declared
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert {"skill_nomination_list", "skill_nomination_adopt"} <= names


def test_mcp_list_and_adopt(mcp):
    server, mem, skills = mcp
    nid = _seed(mem)

    listed = json.loads(_call(server, "skill_nomination_list", {"limit": 10}))
    assert listed["count"] == 1
    assert listed["items"][0]["nomination_id"] == nid

    adopted = json.loads(_call(server, "skill_nomination_adopt", {
        "nomination_id": nid,
        "content": _skill_md(),
    }))
    assert adopted["ok"] is True
    assert adopted["candidate_id"]
    assert nom.get(mem, nid)["status"] == "adopted"
    assert cand_dao.get_candidate(skills, f"nom:{nid}") is not None


def test_mcp_adopt_error_returns_flat_error(mcp):
    server, _mem, _skills = mcp
    data = json.loads(_call(server, "skill_nomination_adopt", {
        "nomination_id": "nom-nope",
        "content": _skill_md(),
    }))
    assert data["code"] == "ERR_NOT_FOUND"
    assert data["error"]
