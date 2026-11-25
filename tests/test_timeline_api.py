# -*- coding: utf-8 -*-
"""tests/test_timeline_api.py：GET /v1/timeline 时间线视图（2.1 §7.4 / 附录 E-4 / §9，WP6）。

覆盖：
1. 20 条混合（18 条有 occurred_at + 2 条 NULL + 1 条 approx + 1 条 route=skill
   排除样本）→ 严格有序（(occurred_at, seq)）+ NULL 恒排尾并标 time_unknown
2. scope=agent 缺 owner_role_id → 422（§9/E-4：不返回空列表装作没数据）
3. agent 视角归属过滤：越权行不可见（返回行 owner_role_id 全匹配）
4. scope 非法 → 400 ERR_INVALID_ARGS；user 视角忽略 owner_role_id
5. wiki 事件按 time_kind 正确落值；agent 视角不掺 wiki 侧条目
6. from/to 时间窗过滤；content 截断 ≤200 字符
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
AGENT_HEADERS = {"X-API-Key": AGENT_KEY}


# ---------------- 夹具（范式参照 tests/test_routes_skills_admin.py） ----------------


@pytest.fixture
def cfg():
    c = sgme_config.load_config()
    c["skills"] = {"enabled": False}  # timeline 不依赖技能库，禁用避免 bootstrap 干扰
    return c


@pytest.fixture
def conns(tmp_path, cfg):
    mem, session, wiki = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    yield mem, session, wiki
    db_mod.close(mem)
    db_mod.close(session)
    db_mod.close(wiki)


@pytest.fixture
def no_bearer(monkeypatch):
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)


@pytest.fixture
def app(cfg, conns, no_bearer, tmp_path):
    mem, session, wiki = conns
    return create_app(
        cfg=cfg,
        mem_conn=mem,
        session_conn=session,
        wiki_conn=wiki,
        admin_key=ADMIN_KEY,
        agent_key=AGENT_KEY,
        agent_store_path=tmp_path / "agent_keys.json",
        start_background_tasks=False,
    )


@pytest.fixture
def client(app):
    return TestClient(app)


def _seed_memory(
    conn,
    memory_id: str,
    *,
    occurred_at: str | None = None,
    seq: int | None = None,
    scope: str = "user",
    owner_role_id: str | None = None,
    precision: str | None = None,
    rng: str | None = None,
    route: str | None = None,
    content: str = "记忆正文",
    stated_at: str | None = None,
) -> None:
    """直插一条记忆（时间线测试只关心 occurred/seq/scope/route 列）。"""
    conn.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity,"
        " created_at, updated_at, status, occurred_at, stated_at, seq, occurred_precision,"
        " occurred_range, type_axis, scope, owner_role_id, route)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            memory_id, content, "fact", 50, "static",
            "2024-06-01T00:00:00Z", "2024-06-01T00:00:00Z", "active",
            occurred_at, stated_at, seq, precision, rng, "episodic",
            scope, owner_role_id, route,
        ),
    )
    conn.commit()


# ---------------- 排序 / NULL 末尾 / approx 展示 / route 排除 ----------------


class TestTimelineOrder:
    def test_mixed_20_events_strict_order_null_last(self, client, conns):
        mem = conns[0]
        # 16 条单日时间戳 + 2 条同刻不同 seq（校验 seq 次序键）+ 1 条 approx
        for i in range(1, 17):
            _seed_memory(
                mem, f"m-{i:02d}",
                occurred_at=f"2024-01-{i:02d}T08:00:00Z",
                seq=i, content=f"事件{i}的正文内容",
            )
        _seed_memory(mem, "m-tie-a", occurred_at="2024-01-20T08:00:00Z", seq=2)
        _seed_memory(mem, "m-tie-b", occurred_at="2024-01-20T08:00:00Z", seq=1)
        # approx：区间 2019..2021（展示取起点年；occurred_at 仅作排序锚）
        _seed_memory(mem, "m-approx", occurred_at="2019-01-01T00:00:00Z",
                     precision="approx", rng="2019..2021", seq=0)
        # 2 条时间不明（NULL）→ 恒排末尾
        _seed_memory(mem, "m-null-1", seq=1)
        _seed_memory(mem, "m-null-2", seq=2)
        # route=skill 的提名记忆不进时间线（route_effective ≠ memory）
        _seed_memory(mem, "m-skill", occurred_at="2024-02-01T00:00:00Z",
                     route="skill", scope="user")
        # 超长正文截断 ≤200 字符
        _seed_memory(mem, "m-long", occurred_at="2023-12-31T00:00:00Z",
                     content="长" * 300)

        r = client.get("/v1/timeline", params={"scope": "user", "limit": 100},
                       headers=AGENT_HEADERS)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["scope"] == "user"
        assert data["owner_role_id"] is None
        assert data["count"] == 22 and data["total"] == 22  # 22 条记忆事件（skill 排除、wiki 未启用）

        events = data["events"]
        assert len(events) == 22
        # 所有 skill 提名 / wiki 外来源不混入
        assert all(e["memory_id"] != "m-skill" for e in events)

        # 严格有序：有时间的按 (occurred_at, seq) 升序
        timed = [e for e in events if not e["time_unknown"]]
        keys = [(e["occurred_at"], e["seq"] if e["seq"] is not None else -1) for e in timed]
        assert keys == sorted(keys)
        # 同刻 seq 次序：seq=1 先于 seq=2
        tie_ids = [e["memory_id"] for e in timed if e["occurred_at"] == "2024-01-20T08:00:00Z"]
        assert tie_ids == ["m-tie-b", "m-tie-a"]

        # NULL 恒排末尾并标 time_unknown=true
        assert [e["memory_id"] for e in events[-2:]] == ["m-null-1", "m-null-2"]
        unknown = [e for e in events if e["time_unknown"]]
        assert {e["memory_id"] for e in unknown} == {"m-null-1", "m-null-2"}
        assert all(e["occurred_at"] is None for e in unknown)

        # approx 条目：occurred_display = "约 <区间起点年>"（P-4）
        approx = next(e for e in events if e["memory_id"] == "m-approx")
        assert approx["occurred_precision"] == "approx"
        assert approx["occurred_display"] == "约 2019"
        # 非 approx 条目不带展示字段（不裸读 occurred_at 当精确值）
        plain = next(e for e in timed if e["memory_id"] == "m-01")
        assert "occurred_display" not in plain

        # content 截断 ≤200 字符
        long_ev = next(e for e in events if e["memory_id"] == "m-long")
        assert len(long_ev["content"]) == 200

    def test_required_fields_present(self, client, conns):
        mem = conns[0]
        _seed_memory(mem, "m-fields", occurred_at="2024-05-05T08:00:00Z",
                     seq=3, stated_at="2024-05-05T09:00:00Z",
                     precision="day", rng=None)
        r = client.get("/v1/timeline", params={"scope": "user"}, headers=AGENT_HEADERS)
        ev = r.json()["events"][0]
        for key in ("memory_id", "content", "occurred_at", "stated_at", "seq",
                    "occurred_precision", "occurred_range", "type_axis", "scope",
                    "owner_role_id", "time_unknown"):
            assert key in ev
        assert ev["memory_id"] == "m-fields"
        assert ev["time_unknown"] is False


# ---------------- scope 校验与归属过滤（§9 / 附录 E-4） ----------------


class TestTimelineScope:
    def test_agent_without_owner_role_id_422(self, client):
        r = client.get("/v1/timeline", params={"scope": "agent"}, headers=AGENT_HEADERS)
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "ERR_INVALID_ARGS"

    def test_invalid_scope_400(self, client):
        r = client.get("/v1/timeline", params={"scope": "galaxy"}, headers=AGENT_HEADERS)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "ERR_INVALID_ARGS"

    def test_agent_scope_owner_isolation(self, client, conns):
        mem = conns[0]
        for i in range(3):
            _seed_memory(mem, f"role-a-{i}", occurred_at=f"2024-03-0{i + 1}T08:00:00Z",
                         scope="agent", owner_role_id="role-A", seq=i)
        for i in range(2):
            _seed_memory(mem, f"role-b-{i}", occurred_at=f"2024-03-0{i + 1}T08:00:00Z",
                         scope="agent", owner_role_id="role-B", seq=i)

        r = client.get("/v1/timeline",
                       params={"scope": "agent", "owner_role_id": "role-A"},
                       headers=AGENT_HEADERS)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["owner_role_id"] == "role-A"
        assert data["total"] == 3
        # 越权行不可见：返回行全部 owner_role_id 匹配
        assert {e["owner_role_id"] for e in data["events"]} == {"role-A"}
        assert all(not e["memory_id"].startswith("role-b-") for e in data["events"])

    def test_user_scope_ignores_owner_role_id(self, client, conns):
        mem = conns[0]
        _seed_memory(mem, "u-1", occurred_at="2024-04-01T08:00:00Z")
        r = client.get("/v1/timeline",
                       params={"scope": "user", "owner_role_id": "role-X"},
                       headers=AGENT_HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 1
        assert data["events"][0]["memory_id"] == "u-1"


# ---------------- wiki 侧事件 / 时间窗 ----------------


class TestTimelineWiki:
    @staticmethod
    def _seed_wiki(wiki_conn, page_id, occurred_at, time_kind, ingested_at):
        wiki_conn.execute(
            "INSERT INTO wiki_pages (page_id, title, content, status, ingested_at,"
            " occurred_at, time_kind) VALUES (?,?,?,?,?,?,?)",
            (page_id, f"页面{page_id}", "wiki 正文", "active", ingested_at,
             occurred_at, time_kind),
        )
        wiki_conn.commit()

    def test_wiki_events_time_kind(self, client, conns):
        mem, wiki = conns[0], conns[2]
        _seed_memory(mem, "u-early", occurred_at="2024-02-01T08:00:00Z", seq=1)
        self._seed_wiki(wiki, "w-stated", "2024-02-03T08:00:00Z", "stated",
                        "2024-02-09T00:00:00Z")
        self._seed_wiki(wiki, "w-ingested", "2024-02-04T08:00:00Z", "ingested",
                        "2024-02-09T00:00:00Z")
        self._seed_wiki(wiki, "w-unknown", None, None, "2024-02-09T00:00:00Z")

        r = client.get("/v1/timeline", params={"scope": "user"}, headers=AGENT_HEADERS)
        assert r.status_code == 200, r.text
        data = r.json()
        # total = 记忆 1 + wiki 3
        assert data["total"] == 4
        wiki_events = {e["page_id"]: e for e in data["events"] if e.get("source") == "wiki"}
        assert set(wiki_events) == {"w-stated", "w-ingested", "w-unknown"}
        # time_kind 正确落值（W3=stated 会话时间；W1/W2/W4=ingested）
        assert wiki_events["w-stated"]["time_kind"] == "stated"
        assert wiki_events["w-ingested"]["time_kind"] == "ingested"
        assert wiki_events["w-unknown"]["time_unknown"] is True
        # 归并排序：记忆(02-01) → stated(02-03) → ingested(02-04) → unknown 殿后
        seq_ids = [e.get("memory_id") or e.get("page_id") for e in data["events"]]
        assert seq_ids == ["u-early", "w-stated", "w-ingested", "w-unknown"]

    def test_agent_scope_excludes_wiki(self, client, conns):
        mem, wiki = conns[0], conns[2]
        _seed_memory(mem, "a-1", occurred_at="2024-02-01T08:00:00Z",
                     scope="agent", owner_role_id="role-A", seq=1)
        self._seed_wiki(wiki, "w-x", "2024-02-02T08:00:00Z", "stated",
                        "2024-02-09T00:00:00Z")
        r = client.get("/v1/timeline",
                       params={"scope": "agent", "owner_role_id": "role-A"},
                       headers=AGENT_HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 1
        assert all(e.get("source") == "memory" for e in data["events"])

    def test_from_to_window(self, client, conns):
        mem = conns[0]
        _seed_memory(mem, "w1", occurred_at="2024-01-01T08:00:00Z", seq=1)
        _seed_memory(mem, "w2", occurred_at="2024-01-05T08:00:00Z", seq=2)
        _seed_memory(mem, "w3", occurred_at="2024-01-10T08:00:00Z", seq=3)
        r = client.get("/v1/timeline",
                       params={"scope": "user", "from": "2024-01-05T00:00:00Z",
                               "to": "2024-01-07T00:00:00Z"},
                       headers=AGENT_HEADERS)
        assert r.status_code == 200
        data = r.json()
        assert data["total"] == 1
        assert data["events"][0]["memory_id"] == "w2"

    def test_auth_agent_key_required(self, client):
        # 无 key → 403；admin key 是 agent key 的超集（is_agent 对主/admin key 放行）
        assert client.get("/v1/timeline", params={"scope": "user"}).status_code == 403
        assert client.get("/v1/timeline", params={"scope": "user"},
                          headers=ADMIN_HEADERS).status_code == 200
