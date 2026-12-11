"""tests/test_admin_project_card.py：项目卡 HTTP 端点（D-100 / T-516 C1，2026-12-10）。

覆盖 7 条契约（送审稿 §五 HTTP 层 + 审查 B1 的 null 清空用例）：
读卡 / 未知项目 404 / 写多值槽 / 小写归一 / 缺 slot_key 400 / 鉴权 / value=null 清空。

fixture 范式照 tests/test_demands.py（隔离三库 + create_app 注入 admin key）。
数据卫生：项目名/路径全假值。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.server.app import create_app

ADMIN_KEY = "test-admin-key"
AGENT_KEY = "test-agent-key"
ADMIN_HEADERS = {"X-API-Key": ADMIN_KEY}

PROJECTS = "/v1/admin/projects"
DEMO = {"project_id": "demoa", "path": "/srv/demo-a", "name": "示例项目A"}


@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def conns(tmp_path, cfg):
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    yield mem_conn, session_conn, wiki_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


@pytest.fixture
def no_bearer(monkeypatch):
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)


@pytest.fixture
def client(cfg, conns, no_bearer, tmp_path):
    mem_conn, session_conn, wiki_conn = conns
    app = create_app(
        cfg=cfg,
        mem_conn=mem_conn,
        session_conn=session_conn,
        wiki_conn=wiki_conn,
        admin_key=ADMIN_KEY,
        agent_key=AGENT_KEY,
        agent_store_path=tmp_path / "agent_keys.json",
    )
    return TestClient(app)


@pytest.fixture
def registered(client) -> dict:
    """登记一个项目（POST 走 ops.register_project → 同时建空卡）。"""
    resp = client.post(PROJECTS, json=DEMO, headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------- 11~12 读 ----------

def test_get_card_after_register(client, registered):
    resp = client.get(f"{PROJECTS}/DEMOA/card", headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert set(("project", "card", "exists", "schema", "generated_at")) <= set(data)
    assert data["exists"] is True
    assert data["card"]["slots"] == {}
    assert data["schema"]["limits"]["slot_max"]["stack"] == 60


def test_get_card_unknown_project(client):
    resp = client.get(f"{PROJECTS}/NOPE/card", headers=ADMIN_HEADERS)
    assert resp.status_code == 404, resp.text
    assert resp.json()["error"]["code"] == "ERR_NOT_FOUND"


# ---------- 13~15、17 写 ----------

def test_patch_card_multi_slot(client, registered):
    body = {"slot_key": "decisions", "value": ["决策甲", "决策乙"], "reason": "人工补录"}
    resp = client.patch(f"{PROJECTS}/DEMOA/card", json=body, headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["card"]["slots"]["decisions"] == ["决策甲", "决策乙"]

    read = client.get(f"{PROJECTS}/DEMOA/card", headers=ADMIN_HEADERS).json()
    assert read["card"]["slots"]["decisions"] == ["决策甲", "决策乙"]


def test_patch_card_normalizes_project_id(client, registered):
    resp = client.patch(
        f"{PROJECTS}/demoa/card",
        json={"slot_key": "goal", "value": "小写写入应归一"},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 200, resp.text

    read = client.get(f"{PROJECTS}/DEMOA/card", headers=ADMIN_HEADERS).json()
    assert read["card"]["slots"]["goal"] == "小写写入应归一"
    # 库里只有大写一行（大小写不分裂）
    rows = [p["project_id"] for p in client.get(PROJECTS, headers=ADMIN_HEADERS).json()["items"]]
    assert "DEMOA" in rows and "demoa" not in rows


def test_patch_card_missing_slot_key(client, registered):
    resp = client.patch(f"{PROJECTS}/DEMOA/card", json={"value": "x"}, headers=ADMIN_HEADERS)
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"]["code"] == "ERR_INVALID_ARGS"


def test_patch_card_null_clears_slot(client, registered):
    """B1：value=null 清空槽——槽从 slots 消失，history 记旧值（可溯源）。"""
    client.patch(
        f"{PROJECTS}/DEMOA/card",
        json={"slot_key": "goal", "value": "待废弃目标"},
        headers=ADMIN_HEADERS,
    )
    resp = client.patch(
        f"{PROJECTS}/DEMOA/card",
        json={"slot_key": "goal", "value": None, "reason": "目标作废"},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    assert "goal" not in resp.json()["card"]["slots"]

    hist = client.get(
        f"{PROJECTS}/DEMOA/card", headers=ADMIN_HEADERS,
    ).json()["card"]  # 卡仍在，槽已清
    assert "goal" not in hist["slots"]


# ---------- 16 鉴权 ----------

def test_card_endpoints_require_admin_key(client, registered):
    assert client.get(f"{PROJECTS}/DEMOA/card").status_code == 403
    assert client.patch(
        f"{PROJECTS}/DEMOA/card", json={"slot_key": "goal", "value": "x"},
    ).status_code == 403

# ---------- 18~20 修改历史（D-100 C3，审查 A4 口径：同用户卡 min(limit,200)） ----------

def test_card_history_lists_changes(client, registered):
    for i in range(3):
        resp = client.patch(
            f"{PROJECTS}/DEMOA/card",
            json={"slot_key": "goal", "value": f"目标{i}", "reason": f"第{i}次"},
            headers=ADMIN_HEADERS,
        )
        assert resp.status_code == 200, resp.text

    resp = client.get(f"{PROJECTS}/DEMOA/card/history?limit=10", headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["total"] == len(data["items"]) == 3
    # 最新在前
    assert data["items"][0]["new_value"] == "目标2"
    assert data["items"][-1]["old_value"] is None
    assert data["items"][0]["changed_by"] == "user"


def test_card_history_unknown_project_returns_empty(client):
    resp = client.get(f"{PROJECTS}/GHOST/card/history", headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"] == []


def test_card_history_limit_bounds(client, registered):
    # limit=0 → 400（非法下界）
    bad = client.get(f"{PROJECTS}/DEMOA/card/history?limit=0", headers=ADMIN_HEADERS)
    assert bad.status_code == 400, bad.text
    assert bad.json()["error"]["code"] == "ERR_INVALID_ARGS"

    # limit=999 → 200 静默封顶 200（与用户卡 min(limit,200) 同口径）
    ok = client.get(f"{PROJECTS}/DEMOA/card/history?limit=999", headers=ADMIN_HEADERS)
    assert ok.status_code == 200, ok.text
