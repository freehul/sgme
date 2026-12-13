# -*- coding: utf-8 -*-
"""tests/test_rules_agent_api.py：规则拉取与版本上报（D21-26 / T-521）。

契约见设计总纲 §10.10.1。这两个端点是受管区块文案能点开的前提——在本批之前
`rules_sync.render_managed_block` 渲染的 `GET /v1/rules?since=1` 是 404。

覆盖：
1. Agent 面全量拉取（无 since）：返回全部 active + revoked + validation_errors；
2. since 增量：只回条目级 `since` 严格晚于请求版本的条目（点分数字段比较）；
3. 鉴权：无 Key / 错 Key → 403；
4. 版本上报：只能写自己的 id（Agent Key），Admin Key 可代报；version 必须正整数；
5. 上报落 audit_log（asset_type='rule_report'，声明型事件，不改状态）。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.server.app import create_app

ADMIN_KEY = "test-admin-key"
AGENT_KEY = "test-agent-key"
ADMIN = {"X-API-Key": ADMIN_KEY}
AGENT = {"X-API-Key": AGENT_KEY}


@pytest.fixture()
def client(tmp_path):
    cfg = sgme_config.load_config()
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    mem, session, wiki = db_mod.init_databases(data)
    app = create_app(
        cfg=cfg, mem_conn=mem, session_conn=session, wiki_conn=wiki,
        data_dir=data, admin_key=ADMIN_KEY, agent_key=AGENT_KEY,
        bearer_token="", agent_store_path=tmp_path / "agent_keys.json",
    )
    c = TestClient(app)
    yield c
    db_mod.close(mem)
    db_mod.close(session)
    db_mod.close(wiki)


# ---------- C1：GET /v1/rules ----------

def test_agent_rules_full_without_since(client):
    """无 since：返回全部 active 条目 + revoked 明细 + 结构自检。"""
    r = client.get("/v1/rules", headers=AGENT)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["version"] == 1
    assert data["since"] is None
    assert data["total"] >= data["active"] >= 1
    assert data["changed"] == data["active"], "无 since 时 changed 应等于 active"
    assert all(str(x.get("status") or "") == "active" for x in data["rules"])
    assert isinstance(data["revoked"], list)
    assert data["validation_errors"] == []
    # 契约字段一个不少（总纲 §10.10.1 表）
    assert set(data) >= {
        "version", "updated_at", "total", "active", "since",
        "changed", "rules", "revoked", "validation_errors",
    }


def test_agent_rules_since_returns_only_newer(client):
    """since=1：只回条目级 since 晚于 1.0.0 的条目；要到最高版本 → 空。

    rules.yaml 的 since 是混合形态（1.0.0 / 1.1.0 / 1.x / 2.0.x / "2.1"），
    契约口径（总纲 §10.10.1）= 点分数字段逐段数值比较、非数字段与缺失段按 0，
    所以 1.x == 1.0.0、2.0.x == 2.0.0、2.1 == 2.1.0。
    """
    from sgme.server.routes_governance import _version_gt

    full = client.get("/v1/rules", headers=AGENT).json()
    inc = client.get("/v1/rules", params={"since": "1"}, headers=AGENT).json()

    assert inc["since"] == "1"
    assert inc["changed"] == len(inc["rules"]) <= full["active"]
    assert inc["changed"] < full["active"], "存在 1.0.0 / 1.x 条目，增量应更少"
    assert all(_version_gt(x.get("since"), "1") for x in inc["rules"]), \
        "所有返回条目的 since 必须严格晚于请求版本"
    assert all(not _version_gt(x.get("since"), "1") or x in inc["rules"] for x in full["rules"])

    empty = client.get("/v1/rules", params={"since": "2.1"}, headers=AGENT).json()
    assert empty["changed"] == 0 and empty["rules"] == []
    # revoked 不按版本过滤：两次都应给全量明细
    assert len(empty["revoked"]) == len(full["revoked"])


def test_agent_rules_requires_agent_key(client):
    assert client.get("/v1/rules").status_code == 403
    assert client.get("/v1/rules", headers={"X-API-Key": "wrong"}).status_code == 403


# ---------- C2：POST /v1/admin/agents/{id}/rules-report ----------

def test_rules_report_own_id_ok_and_audited(client):
    """Agent Key 上报自身 id：200 且落 audit_log（声明型事件）。"""
    r = client.post(
        "/v1/admin/agents/default/rules-report",
        headers=AGENT,
        json={"version": 1, "config_path": "AGENTS.md"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["agent_id"] == "default" and body["version"] == 1
    assert body["recorded"] is True

    conn = client.app.state.mem_conn
    row = conn.execute(
        "SELECT asset_type, asset_id, action, actor, after_json FROM audit_log"
        " WHERE asset_type='rule_report'"
    ).fetchone()
    assert row is not None
    assert row["asset_id"] == "default" and row["action"] == "report"
    assert '"version": 1' in row["after_json"]


def test_rules_report_other_id_forbidden_for_agent(client):
    """总纲 §10.10：只允许写自己的版本。"""
    r = client.post(
        "/v1/admin/agents/someone-else/rules-report",
        headers=AGENT, json={"version": 1},
    )
    assert r.status_code == 403
    assert "只能上报自己的版本" in r.text


def test_rules_report_admin_can_report_any(client):
    r = client.post(
        "/v1/admin/agents/dsh/rules-report",
        headers=ADMIN, json={"version": 1, "note": "代报"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["agent_id"] == "dsh"


def test_rules_report_rejects_bad_version(client):
    for bad in (0, -1, True, "1", None):
        r = client.post(
            "/v1/admin/agents/default/rules-report",
            headers=AGENT, json={"version": bad},
        )
        assert r.status_code == 400, f"version={bad!r} 应被拒: {r.text}"
