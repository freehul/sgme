"""T-488 残余：ttl 配置段纳入 admin 可写白名单（CONFIG_SECTIONS + SECTION_KEYS）。

覆盖：
1. ``ttl`` 进入可写段白名单，GET /v1/admin/config 整体读含 ttl 段；
2. admin PUT ``ttl.card_mode`` 成功、内存生效、落盘生效、热重载读回生效
   （含 dict 与裸 bool 两种写法）；
3. 未知顶层键被 filter_keys 过滤（200 但不落盘、不进内存）；
4. 非法值（card_mode 给非布尔/非 dict）行为 = 既有其它段口径：
   写路径容忍（同 refine 等段），读路径/重载按关处理；
5. 嵌套未知键（disposition.bogus）写路径容忍、重载时被 _merge_ttl_config 丢弃；
6. 合法嵌套值（type_axis_days.episodic=30）重载后保留；非法值保留默认。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.config import card_mode_enabled
from sgme.raw import store as raw_store
from sgme.data import db as db_mod
from sgme.data import memory_dao

ADMIN_HEADERS = {"X-API-Key": "test-admin-key"}


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    """隔离 raw/ 目录（同 test_config_api.py 口径）。"""
    rd = tmp_path / "raw"
    rd.mkdir()
    monkeypatch.setattr(sgme_config, "RAW_DIR", rd)
    monkeypatch.setattr(raw_store, "config", sgme_config)
    return rd


@pytest.fixture
def app(tmp_path, monkeypatch, raw_dir):
    """隔离 FastAPI 应用（tmp data/ + raw/ + 配置落盘隔离）。"""
    monkeypatch.setenv("SGME_CONFIG_PATH", str(tmp_path / "sgme_test.yaml"))

    cfg = sgme_config.load_config()
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])

    from sgme.server.app import create_app

    application = create_app(
        cfg=cfg,
        mem_conn=mem_conn,
        session_conn=session_conn,
        wiki_conn=wiki_conn,
        admin_key="test-admin-key",
        agent_key="test-agent-key",
        agent_store_path=tmp_path / "agent_keys.json",
    )
    yield application
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


@pytest.fixture
def client(app):
    return TestClient(app)


def _read_yaml(tmp_path):
    import yaml

    return yaml.safe_load((tmp_path / "sgme_test.yaml").read_text(encoding="utf-8"))


# ---------- 1. 白名单与整体读 ----------

def test_ttl_in_writable_sections():
    """ttl 进入可写段白名单与字段白名单（顶层键精确集合）。"""
    assert "ttl" in sgme_config.CONFIG_SECTIONS
    assert sgme_config.SECTION_KEYS["ttl"] == {
        "card_mode", "type_axis_days", "disposition", "meaning_anchor", "recall_aging",
    }


def test_get_config_exposes_ttl_section(app, client):
    """GET /v1/admin/config 整体读含 ttl 段；单段读 ttl 可用。"""
    resp = client.get("/v1/admin/config", headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    assert "ttl" in resp.json()["config"]
    assert resp.json()["writable_sections"] == sorted(sgme_config.CONFIG_SECTIONS)

    resp = client.get("/v1/admin/config/ttl", headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["section"] == "ttl"
    assert body["config"]["card_mode"]["enabled"] is False


# ---------- 2. card_mode 经 admin 写入并生效 ----------

def test_update_ttl_card_mode_dict_form(app, client, tmp_path):
    """PUT ttl.card_mode（dict 形态）→ 200、内存生效、落盘生效。"""
    resp = client.put("/v1/admin/config", json={
        "section": "ttl",
        "values": {"card_mode": {"enabled": True}},
    }, headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["section"] == "ttl"
    assert body["config"]["card_mode"]["enabled"] is True
    # 内存生效（app.state.cfg 就地更新）
    assert app.state.cfg["ttl"]["card_mode"]["enabled"] is True
    assert card_mode_enabled(app.state.cfg) is True
    # 读接口回读生效
    resp = client.get("/v1/admin/config/ttl", headers=ADMIN_HEADERS)
    assert resp.json()["config"]["card_mode"]["enabled"] is True
    # 落盘（隔离文件含新值）
    data = _read_yaml(tmp_path)
    assert data["ttl"]["card_mode"]["enabled"] is True


def test_update_ttl_card_mode_bare_bool_then_reload(app, client, tmp_path):
    """裸 bool 写法（card_mode: true）→ 热重载后读回生效（磁盘→内存全链）。"""
    resp = client.put("/v1/admin/config", json={
        "section": "ttl",
        "values": {"card_mode": True},
    }, headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    data = _read_yaml(tmp_path)
    assert data["ttl"]["card_mode"] is True

    resp = client.post("/v1/admin/config/reload", headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    # 重载走 _merge_ttl_config：裸 bool 兼容 + type_axis_days 整表切 §30.12 分档
    assert card_mode_enabled(app.state.cfg) is True
    assert app.state.cfg["ttl"]["type_axis_days"]["episodic"] == 90
    assert app.state.cfg["ttl"]["type_axis_days"]["procedural"] == 30


# ---------- 3. 未知键过滤（既有机制，不改） ----------

def test_update_ttl_unknown_top_key_filtered(app, client, tmp_path):
    """未知顶层键被 filter_keys 过滤：200 但不进内存、不落盘。"""
    resp = client.put("/v1/admin/config", json={
        "section": "ttl",
        "values": {
            "card_mode": {"enabled": True},
            "bogus_top_key": {"evil": True},
        },
    }, headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    assert "bogus_top_key" not in resp.json()["config"]
    assert "bogus_top_key" not in app.state.cfg["ttl"]
    assert "bogus_top_key" not in _read_yaml(tmp_path)["ttl"]


# ---------- 4. 非法值行为 = 既有其它段口径 ----------

def test_update_ttl_invalid_card_mode_treated_off(app, client):
    """card_mode 给非布尔/非 dict：写路径容忍（同其它段），读路径按关。"""
    resp = client.put("/v1/admin/config", json={
        "section": "ttl",
        "values": {"card_mode": "yes"},
    }, headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    # 写路径不校验（与 refine 等段一致）：原值入内存
    assert app.state.cfg["ttl"]["card_mode"] == "yes"
    # 读路径 _card_mode_flag：非 dict 非 bool 一律 False（非法按关）
    assert card_mode_enabled(app.state.cfg) is False


def test_update_ttl_invalid_card_mode_reload_back_to_default(app, client):
    """非法 card_mode 热重载后回落默认 False（_merge_ttl_config 只认 bool/dict）。"""
    client.put("/v1/admin/config", json={
        "section": "ttl",
        "values": {"card_mode": "yes"},
    }, headers=ADMIN_HEADERS)
    resp = client.post("/v1/admin/config/reload", headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    assert card_mode_enabled(app.state.cfg) is False
    assert app.state.cfg["ttl"]["card_mode"] == {"enabled": False}


# ---------- 5. 嵌套未知键与嵌套合法值 ----------

def test_update_ttl_nested_unknown_key_dropped_on_reload(app, client):
    """嵌套未知键（disposition.bogus）写路径容忍，重载被 _merge_ttl_config 丢弃。"""
    resp = client.put("/v1/admin/config", json={
        "section": "ttl",
        "values": {"disposition": {"bogus": 1, "enabled": False}},
    }, headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    assert app.state.cfg["ttl"]["disposition"]["bogus"] == 1  # 写路径容忍
    resp = client.post("/v1/admin/config/reload", headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    assert "bogus" not in app.state.cfg["ttl"]["disposition"]  # 重载丢弃
    assert app.state.cfg["ttl"]["disposition"]["enabled"] is False  # 合法值保留


def test_update_ttl_valid_and_invalid_nested_values(app, client):
    """type_axis_days 合法值重载保留；非法值重载回落默认。"""
    client.put("/v1/admin/config", json={
        "section": "ttl",
        "values": {
            "type_axis_days": {"episodic": 30, "semantic": "garbage"},
        },
    }, headers=ADMIN_HEADERS)
    resp = client.post("/v1/admin/config/reload", headers=ADMIN_HEADERS)
    assert resp.status_code == 200, resp.text
    assert app.state.cfg["ttl"]["type_axis_days"]["episodic"] == 30
    assert app.state.cfg["ttl"]["type_axis_days"]["semantic"] is None  # 非法回落默认


# ---------- 6. 未知段仍 404（白名单外不受影响） ----------

def test_update_ttl_unknown_section_still_404(app, client):
    """白名单外段（llm）仍 404——ttl 入白名单不改变既有拒绝口径。"""
    resp = client.put("/v1/admin/config", json={
        "section": "llm",
        "values": {"foo": 1},
    }, headers=ADMIN_HEADERS)
    assert resp.status_code == 404
