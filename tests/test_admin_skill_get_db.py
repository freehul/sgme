"""tests/test_admin_skill_get_db.py：T-468 GET /v1/admin/skills/{name} 库优先（TDD）。

背景（D-97 读全走库残留）
--------------------------
旧端点走 ``skills_hub`` 扫盘取正文，而 MCP ``skill_get`` 与
``GET /v1/skills/{name}`` 已全存库（库优先、盘回退）——HTTP admin 面与 MCP
读到**不同内容**就是缺陷。本任务把 admin GET 切到
``operations.skills.skill_get``（与 MCP 同一数据源），响应契约保持
``{"name", "content"}``。

验收口径
--------
- 库有正文 → 返回库正文（不扫盘；磁盘无此技能也能 200 即证）；
- 库无但扫盘有 → 回退扫盘且留 WARNING（库/盘不同步需可见，不能静默）；
- 库内 tombstone → 404（墓碑不该被按名读到）；
- 库读取异常 → 不 500（操作层容错回退扫盘）；
- raw 指纹漂移 → ERR_SKILL_RAW_DRIFT 原样透出（不吞成 404）；
- 非法名 → 400 / 不存在 → 404（错误码语义不变）；
- skills_conn=None（技能模块未启用的老部署）→ 旧 hub 回退 + WARNING + 计数
  （T-467 同款；source_dirs 迁移收口后随 _legacy_hub 删除）。

fixture 范式：tests/test_routes_skills_admin.py（隔离三库 + create_app 注入）。
"""
from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.data import skills_dao
from sgme.server.app import create_app

ADMIN_KEY = "test-admin-key"
ADMIN_HEADERS = {"X-API-Key": ADMIN_KEY}

# 库内正文（A）与磁盘正文（B）：两版内容刻意不同，用于证明「返回的是库」
DB_BODY = "# 库内标题\n库内正文：来自 skills.db。\n"
DISK_BODY = "# 磁盘标题\n磁盘正文：来自 source_dirs 扫盘。\n"


def _disk_md(name: str, body: str) -> str:
    """磁盘版 SKILL.md（frontmatter name 必填，T-403 口径）。"""
    return (
        "---\n"
        f"name: {name}\n"
        "description: 磁盘版技能\n"
        "version: 1.0.0\n"
        "pattern: manual\n"
        "category: testing\n"
        "---\n"
        f"{body}\n"
    )


def _norm(text: str) -> str:
    """Windows 文本模式写盘把 \\n 翻成 \\r\\n：断言前归一，避免平台差异假失败。"""
    return text.replace("\r\n", "\n")


def _db_record(name: str, body: str, **meta) -> dict:
    """构造 skills_dao.upsert_skill 的写入字典（口径同 tests/test_skills_db_first_read）。"""
    import hashlib

    body = body.strip()  # indexer/SkillRecord 口径：正文入库前 strip
    return {
        "name": name,
        "sha256": meta.pop("sha256", hashlib.sha256(body.encode("utf-8")).hexdigest()),
        "description": meta.pop("description", "库内版技能"),
        "tags": meta.pop("tags", ["skill"]),
        "category": meta.pop("category", "testing"),
        "version": meta.pop("version", "1.0.0"),
        "pattern": meta.pop("pattern", "manual"),
        "source": meta.pop("source", "git"),
        "origin_path": meta.pop("origin_path", None),
        "content": body,
        "uses": meta.pop("uses", []),
        "uses_strength": meta.pop("uses_strength", {}),
    }


@pytest.fixture
def skill_tree(tmp_path: Path) -> Path:
    """磁盘技能根目录：预置 disk-skill（正文 B）。"""
    d = tmp_path / "skills_src"
    (d / "disk-skill").mkdir(parents=True)
    (d / "disk-skill" / "SKILL.md").write_text(_disk_md("disk-skill", DISK_BODY), encoding="utf-8")
    return d


@pytest.fixture
def cfg(tmp_path, skill_tree) -> dict:
    c = sgme_config.load_config()
    c["skills"] = {"enabled": True, "source_dirs": [str(skill_tree)]}
    return c


@pytest.fixture
def conn(tmp_path: Path) -> object:
    """预置 skills.db：db-skill（库内正文 A，无磁盘对应目录）。"""
    c = db_mod.connect_skills(tmp_path / "skills.db")
    skills_dao.upsert_skill(c, _db_record("db-skill", DB_BODY))
    c.commit()
    yield c
    c.close()


@pytest.fixture
def no_bearer(monkeypatch):
    """清除 SGME_BEARER_TOKEN（create_app 的 setdefault 是进程级副作用）。"""
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)


@pytest.fixture
def app(cfg, conn, no_bearer, tmp_path):
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    a = create_app(
        cfg=cfg,
        mem_conn=mem_conn,
        session_conn=session_conn,
        wiki_conn=wiki_conn,
        admin_key=ADMIN_KEY,
        agent_key="test-agent-key",
        agent_store_path=tmp_path / "agent_keys.json",
        start_background_tasks=False,
    )
    # create_app 自建空 skills.db；换成预置「库 A」的连接——正是要验证入口层
    # 把 app.state.skills_conn 透传给操作层（与 MCP 同一数据源）
    own_skills_conn = a.state.skills_conn
    a.state.skills_conn = conn
    a.state._own_skills_conn = own_skills_conn
    yield a
    if own_skills_conn is not None:
        own_skills_conn.close()
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


@pytest.fixture
def client(app):
    return TestClient(app)


BASE = "/v1/admin/skills"


# ---------- 库优先：正文与检索/包同源 ----------


class TestSkillGetDbFirst:
    def test_db_content_returned_without_disk(self, client):
        """库有正文、磁盘无此技能 → 200 库正文（纯扫盘路径必然 404，即证未扫盘）。"""
        r = client.get(f"{BASE}/db-skill", headers=ADMIN_HEADERS)
        assert r.status_code == 200, r.text
        data = r.json()
        assert set(data.keys()) == {"name", "content"}  # 契约不变
        assert data["name"] == "db-skill"
        assert data["content"] == DB_BODY.strip()

    def test_db_beats_disk_when_both_present(self, client, skill_tree):
        """库与磁盘都有、内容不同 → 返回库版本（与 MCP skill_get 同源）。"""
        (skill_tree / "db-skill").mkdir()
        (skill_tree / "db-skill" / "SKILL.md").write_text(
            _disk_md("db-skill", DISK_BODY), encoding="utf-8"
        )
        r = client.get(f"{BASE}/db-skill", headers=ADMIN_HEADERS)
        assert r.status_code == 200, r.text
        assert "库内正文" in r.json()["content"]
        assert "磁盘正文" not in r.json()["content"]

    def test_db_miss_falls_back_to_disk_with_warning(self, client, caplog):
        """库无但扫盘有 → 回退扫盘成功，且必须留 WARNING（不同步需可见）。"""
        with caplog.at_level(logging.WARNING, logger="sgme.server.skills"):
            r = client.get(f"{BASE}/disk-skill", headers=ADMIN_HEADERS)
        assert r.status_code == 200, r.text
        assert _norm(r.json()["content"]) == DISK_BODY.strip()
        assert "回退扫盘" in caplog.text
        assert "disk-skill" in caplog.text

    def test_tombstone_returns_404(self, client, conn):
        """库内 tombstone（已改名/硬删）→ 404，墓碑不该被按名读到。"""
        conn.execute("UPDATE skills SET status='tombstone' WHERE name='db-skill'")
        conn.commit()
        r = client.get(f"{BASE}/db-skill", headers=ADMIN_HEADERS)
        assert r.status_code == 404, r.text
        assert r.json()["error"]["code"] == "ERR_NOT_FOUND"

    def test_db_read_error_no_500(self, client, monkeypatch):
        """库读取异常 → 不 500：操作层容错回退扫盘（磁盘有 → 200 磁盘正文）。"""
        import sgme.data.skills_dao as dao

        def _boom(*args, **kwargs):
            raise RuntimeError("模拟 skills.db 读故障")

        monkeypatch.setattr(dao, "get_skill", _boom)
        monkeypatch.setattr(dao, "get_skill_row", _boom)
        r = client.get(f"{BASE}/disk-skill", headers=ADMIN_HEADERS)
        assert r.status_code == 200, r.text
        assert _norm(r.json()["content"]) == DISK_BODY.strip()

    def test_raw_drift_passes_through_not_404(self, client, conn):
        """raw 指纹漂移 → ERR_SKILL_RAW_DRIFT 原样透出（不得吞成 404/200）。"""
        conn.execute(
            "UPDATE skills SET raw_sha256=? WHERE name='db-skill'",
            ("0" * 64,),
        )
        conn.commit()
        r = client.get(f"{BASE}/db-skill", headers=ADMIN_HEADERS)
        assert r.status_code != 404, "漂移不得伪装成不存在"
        assert r.json()["error"]["code"] == "ERR_SKILL_RAW_DRIFT"

    def test_invalid_name_400(self, client):
        """非法名（空格不在白名单）→ 400 ERR_INVALID_ARGS（同旧语义）。"""
        r = client.get(f"{BASE}/bad%20name", headers=ADMIN_HEADERS)
        assert r.status_code == 400, r.text
        assert r.json()["error"]["code"] == "ERR_INVALID_ARGS"

    def test_missing_404(self, client):
        """库与磁盘都没有 → 404 ERR_NOT_FOUND。"""
        r = client.get(f"{BASE}/ghost-z", headers=ADMIN_HEADERS)
        assert r.status_code == 404, r.text
        assert r.json()["error"]["code"] == "ERR_NOT_FOUND"


# ---------- skills_conn=None：旧 hub 回退（T-467 同款 WARNING + 计数） ----------


@pytest.fixture
def no_conn_client(cfg, conn, no_bearer, tmp_path):
    """技能模块未启用（skills_conn=None）的老部署：hub map 模式指向临时目录。"""
    hub_dir = tmp_path / "legacy_hub"
    (hub_dir / "hub-skill").mkdir(parents=True)
    (hub_dir / "hub-skill" / "SKILL.md").write_text(
        _disk_md("hub-skill", "# hub 正文\n来自旧 skills_hub。\n"), encoding="utf-8"
    )
    cfg["skills"] = {"enabled": False, "source_dirs": []}
    cfg["skills_hub"] = {"enabled": True, "mode": "map", "path": str(hub_dir)}
    mem, session, wiki = db_mod.init_databases(tmp_path / "data2")
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    a = create_app(
        cfg=cfg,
        mem_conn=mem,
        session_conn=session,
        wiki_conn=wiki,
        admin_key=ADMIN_KEY,
        agent_key="test-agent-key",
        agent_store_path=tmp_path / "agent_keys_no_conn.json",
        start_background_tasks=False,
    )
    assert a.state.skills_conn is None
    yield TestClient(a), hub_dir
    db_mod.close(mem)
    db_mod.close(session)
    db_mod.close(wiki)


class TestLegacyHubFallback:
    def test_get_fallback_warns_and_counts(self, no_conn_client, monkeypatch, caplog):
        from sgme.server import routes_skills_admin as rsa

        client, hub_dir = no_conn_client
        monkeypatch.setattr(rsa, "_LEGACY_HUB_FALLBACK_COUNT", 0)
        with caplog.at_level(logging.WARNING, logger="sgme.server.skills"):
            r = client.get(f"{BASE}/hub-skill", headers=ADMIN_HEADERS)
        assert r.status_code == 200, r.text
        assert "来自旧 skills_hub" in r.json()["content"]
        assert rsa._LEGACY_HUB_FALLBACK_COUNT == 1
        assert "旧 hub 回退路径命中" in caplog.text
        assert "GET hub-skill" in caplog.text
        assert (hub_dir / "hub-skill" / "SKILL.md").is_file()
