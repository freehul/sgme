# -*- coding: utf-8 -*-
"""tests/test_role_stream_inject.py：角色流水（memories scope=agent）读写接线。

背景（设计总纲 §30.8 第 3 步 / 台账「待立号-2」）：
- 提炼只写「角色流水」（scope=agent, owner_role_id），不写角色卡；
- care.py 装配时读最近 N 条角色流水，替代手写 role_experience / 演化层
  ``timeline``（手写 json 仍保留为无流水时的回退）；
- 全库唯一与角色绑定的业务表是 role_life_events，但它只承载「角色自己的生活」，
  不是本条流水（无 scope / owner_role_id）；角色流水落在 memories 的 agent 作用域。

本组用例锁住：
1. 代理侧最小写入钩子：scope=agent + owner_role_id 落库、角色不存在/空内容拒绝；
2. 装配优先读角色流水（最近 N 条、按时间正序渲染、手写 timeline 被替代）；
3. 角色隔离：别的角色 / scope=user 的条目不进装配；
4. 无流水时回退手写 timeline（不破坏旧行为）；
5. 关闭开关 / HTTP 写入端点。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.care import roles as roles_mod
from sgme.data import db
from sgme.data import memory_dao
from sgme.operations import care as care_ops
from sgme.server.app import create_app

AGENT_HEADERS = {"X-API-Key": "test-agent-key"}

SLOTS = {"情绪反应": "难过时话变少；示例：「我在，慢慢说。」禁忌：不追问。", "语言风格": "短句为主；示例：「先说结论。」"}


@pytest.fixture()
def roles_dir(tmp_path, monkeypatch):
    rd = tmp_path / "roles"
    rd.mkdir(exist_ok=True)
    monkeypatch.setattr(sgme_config, "ROLES_DIR", rd)
    monkeypatch.setattr(sgme_config, "PERSONA_DIR", tmp_path / "personas")
    monkeypatch.setattr(sgme_config, "ROLE_EVOLUTION_DIR", tmp_path / "data" / "role_evolution")
    return rd


def _create(role_id: str = "butler", *, slots=None):
    data = {"name": role_id, "description": "测试角色", "extensions": {"sgme_profile": {}}}
    if slots is not None:
        data["extensions"]["sgme_profile"]["personality_slots"] = slots
    res = care_ops.create_role(role_id, data)
    assert res.ok, res
    return role_id


@pytest.fixture()
def mem_conn(tmp_path):
    conn = db.connect_memory(tmp_path / "data")
    yield conn
    conn.close()


def _cfg_with(**role_stream):
    cfg = sgme_config.load_config()
    cfg["care"] = {
        **(cfg.get("care") or {}),
        "role_stream_inject": {"enabled": True, "items": 8, **role_stream},
    }
    return cfg


# ---------- 1. 写入钩子 ----------

def test_record_role_experience_persists_agent_scope(roles_dir, mem_conn):
    _create("butler")
    res = care_ops.record_role_experience(
        "butler", "主人夸我记得咖啡口味，我心里高兴了一下", mem_conn,
        occurred_at="2026-12-01T10:00:00Z",
    )
    assert res.ok, res
    row = mem_conn.execute(
        "select content, scope, owner_role_id, type_axis, memory_type, status "
        "from memories where memory_id=?",
        (res.data["memory_id"],),
    ).fetchone()
    assert row is not None
    assert row["scope"] == "agent"
    assert row["owner_role_id"] == "butler"
    assert row["type_axis"] == "episodic"
    assert row["memory_type"] == "episodic"
    assert row["status"] == "active"
    assert "咖啡口味" in row["content"]


def test_record_role_experience_rejects_bad_input(roles_dir, mem_conn):
    res = care_ops.record_role_experience("ghost", "孤儿经历", mem_conn)
    assert not res.ok
    assert res.error_code == "ERR_NOT_FOUND"

    _create("butler")
    res = care_ops.record_role_experience("butler", "   ", mem_conn)
    assert not res.ok
    assert res.error_code == "ERR_INVALID_ARGS"


# ---------- 2. 装配读取 ----------

def test_assemble_prefers_role_stream_and_limits(roles_dir, mem_conn):
    _create("butler", slots=SLOTS)
    for i, at in enumerate(
        ("2026-12-01T10:00:00Z", "2026-12-02T10:00:00Z", "2026-12-03T10:00:00Z"), start=1
    ):
        res = care_ops.record_role_experience(
            "butler", f"第{i}条角色经历", mem_conn, occurred_at=at,
        )
        assert res.ok, res
    # 手写演化层 timeline：有流水时必须被替代（不再注入）
    roles_mod.append_evolution(
        "butler", "timeline", {"event": "手写经历不该出现"},
        sgme_config.ROLE_EVOLUTION_DIR,
    )

    out = care_ops.assemble("butler", mem_conn, _cfg_with(items=2))

    assert out.ok, out
    sp = out.data["system_prompt"]
    assert "【近期经历】" in sp
    assert "第3条角色经历" in sp and "第2条角色经历" in sp
    assert "第1条角色经历" not in sp
    assert "手写经历不该出现" not in sp
    assert out.data["role_stream_items"] == 2
    assert out.data["role_stream_source"] == "memory"
    # 时间正序：第 2 条在前、第 3 条在后
    assert sp.index("第2条角色经历") < sp.index("第3条角色经历")


def test_role_stream_isolated_by_owner_role(roles_dir, mem_conn):
    _create("butler", slots=SLOTS)
    _create("friend", slots=SLOTS)
    for role_id, text in (
        ("butler", "管家自己的经历"),
        ("friend", "朋友自己的经历"),
    ):
        res = care_ops.record_role_experience(role_id, text, mem_conn)
        assert res.ok, res
    # scope=user 的条目即使 owner_role_id 留着也不能进角色装配
    memory_dao.insert_memory(
        mem_conn, content="用户本人的事实", memory_type="fact", priority=50,
        time_velocity="dynamic", ttl_days=None, dimension_ids=[],
        extra={"scope": "user", "owner_role_id": "butler", "route": "memory"},
    )

    sp = care_ops.assemble("butler", mem_conn, _cfg_with()).data["system_prompt"]

    assert "管家自己的经历" in sp
    assert "朋友自己的经历" not in sp
    assert "用户本人的事实" not in sp
    assert care_ops.assemble("butler", mem_conn, _cfg_with()).data["role_stream_items"] == 1


def test_without_role_stream_falls_back_to_handwritten_timeline(roles_dir, mem_conn):
    _create("butler", slots=SLOTS)
    roles_mod.append_evolution(
        "butler", "timeline", {"event": "旧的手写经历"},
        sgme_config.ROLE_EVOLUTION_DIR,
    )
    out = care_ops.assemble("butler", mem_conn, _cfg_with())
    assert out.ok, out
    assert "旧的手写经历" in out.data["system_prompt"]
    assert out.data["role_stream_items"] == 0
    assert out.data["role_stream_source"] == "evolution"


def test_role_stream_switch_off_uses_handwritten(roles_dir, mem_conn):
    _create("butler", slots=SLOTS)
    res = care_ops.record_role_experience("butler", "新的流水经历", mem_conn)
    assert res.ok, res
    roles_mod.append_evolution(
        "butler", "timeline", {"event": "旧的手写经历"},
        sgme_config.ROLE_EVOLUTION_DIR,
    )
    out = care_ops.assemble("butler", mem_conn, _cfg_with(enabled=False))
    assert "新的流水经历" not in out.data["system_prompt"]
    assert "旧的手写经历" in out.data["system_prompt"]
    assert out.data["role_stream_items"] == 0
    assert out.data["role_stream_source"] == "evolution"


def test_role_stream_survives_evolution_switch_off(roles_dir, mem_conn):
    """关掉手写演化层不应连带关掉角色流水（否则永远切不干净旧载体）。"""
    _create("butler", slots=SLOTS)
    res = care_ops.record_role_experience("butler", "流水里的新经历", mem_conn)
    assert res.ok, res
    cfg = _cfg_with()
    cfg["care"] = {**(cfg.get("care") or {}), "evolution_inject": {"enabled": False}}
    out = care_ops.assemble("butler", mem_conn, cfg)
    assert "流水里的新经历" in out.data["system_prompt"]
    assert out.data["role_stream_source"] == "memory"


# ---------- 3. HTTP 写入端点 ----------

@pytest.fixture()
def client(roles_dir, tmp_path):
    mem_conn, session_conn, wiki_conn = db.init_databases(tmp_path / "data")
    cfg = sgme_config.load_config()
    app = create_app(
        cfg=cfg,
        mem_conn=mem_conn,
        session_conn=session_conn,
        wiki_conn=wiki_conn,
        admin_key="test-admin-key",
        agent_key="test-agent-key",
        bearer_token="",
        agent_store_path=tmp_path / "agent_keys.json",
    )
    yield TestClient(app)
    db.close(mem_conn)
    db.close(session_conn)
    db.close(wiki_conn)


def test_http_record_experience_feeds_assemble(client):
    _create("butler")
    r = client.post(
        "/v1/admin/roles/butler/experience",
        json={"content": "今天被主人夸了一句，记了很久"},
        headers=AGENT_HEADERS,
    )
    assert r.status_code == 200, r.text
    assert r.json()["scope"] == "agent"
    assert r.json()["owner_role_id"] == "butler"

    r = client.get("/v1/admin/roles/butler/assemble", headers=AGENT_HEADERS)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "今天被主人夸了一句，记了很久" in body["system_prompt"]
    assert body["role_stream_items"] >= 1
