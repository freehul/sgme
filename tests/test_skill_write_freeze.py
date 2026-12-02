# -*- coding: utf-8 -*-
"""T-478：技能写侧冻结闸——``skills.write_enabled=false`` 时 skill_put / store 写路径全拒。

背景：``write_enabled`` 此前只有 ``skill_candidates.promote`` 一个消费者，
``skill_put`` / store 写路径（新增/覆盖/资产/删除/改名）照常落盘——冻结闸不完整。
本组用例锁住：
1. store 五个写入口（write_skill / write_skill_file / remove_skill / rename_skill）
   在 ``write_enabled=false`` 时返回 ``ok=False, code='skill_frozen'``，且**零副作用**；
2. ``write_enabled=true`` / ``cfg=None``（旧调用方）行为不变；
3. HTTP ``PUT /v1/admin/skills/{name}`` 冻结 → 409 ``ERR_SKILL_FROZEN`` +
   恢复指引，盘上不产生文件；
4. promote 例外保持：``skill_candidates.promote`` 仍走自己的 ERR_SKILL_FROZEN
   （B4 既有闸），不被 store 闸改写。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.server.app import create_app
from sgme.skills import store as skills_store

ADMIN_KEY = "test-admin-key"
AGENT_KEY = "test-agent-key"
ADMIN_HEADERS = {"X-API-Key": ADMIN_KEY}


def valid_content(name: str = "frozen-skill", body: str = "# 标题\n\n正文") -> str:
    return (
        "---\n"
        f"name: {name}\n"
        "description: 合法技能描述\n"
        "version: 1.0.0\n"
        "pattern: manual\n"
        "category: testing\n"
        "triggers:\n"
        "  - 合法\n"
        "---\n"
        f"{body}\n"
    )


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


def _frozen_cfg(repo: Path, *, frozen: bool = True) -> dict:
    c = sgme_config.load_config()
    c["skills"] = {
        "enabled": True,
        "source_dirs": [str(repo)],
        "write_enabled": not frozen,
        "tombstone_registry": str(repo.parent / "data" / "skills" / "tombstones.json"),
    }
    return c


def _write_meta(name: str) -> dict:
    return {
        "name": name,
        "description": "合法技能描述",
        "version": "1.0.0",
        "pattern": "manual",
        "category": "testing",
        "triggers": ["合法"],
    }


# ---------- 1. store 写入口 ----------


class TestStoreGate:
    def test_write_skill_frozen(self, skill_repo):
        res = skills_store.write_skill(
            "frozen-skill", _write_meta("frozen-skill"), "# 正文",
            [str(skill_repo)], cfg=_frozen_cfg(skill_repo),
        )
        assert res["ok"] is False
        assert res["code"] == "skill_frozen"
        assert "write_enabled" in " ".join(res.get("violations") or [])
        assert not (skill_repo / "frozen-skill" / "SKILL.md").exists()

    def test_write_skill_enabled_ok(self, skill_repo):
        res = skills_store.write_skill(
            "frozen-skill", _write_meta("frozen-skill"), "# 正文",
            [str(skill_repo)], cfg=_frozen_cfg(skill_repo, frozen=False),
        )
        assert res["ok"] is True
        assert (skill_repo / "frozen-skill" / "SKILL.md").exists()

    def test_write_skill_none_cfg_backward_compatible(self, skill_repo):
        res = skills_store.write_skill(
            "legacy-skill", _write_meta("legacy-skill"), "# 正文",
            [str(skill_repo)],
        )
        assert res["ok"] is True
        assert (skill_repo / "legacy-skill" / "SKILL.md").exists()

    def test_write_skill_file_frozen(self, skill_repo):
        ok = skills_store.write_skill(
            "frozen-skill", _write_meta("frozen-skill"), "# 正文",
            [str(skill_repo)],
        )
        assert ok["ok"] is True
        res = skills_store.write_skill_file(
            "frozen-skill", "references/notes.md", "内容", [str(skill_repo)],
            cfg=_frozen_cfg(skill_repo),
        )
        assert res["ok"] is False
        assert res["code"] == "skill_frozen"
        assert not (skill_repo / "frozen-skill" / "references" / "notes.md").exists()

    def test_remove_skill_frozen(self, skill_repo):
        assert skills_store.write_skill(
            "frozen-skill", _write_meta("frozen-skill"), "# 正文", [str(skill_repo)]
        )["ok"] is True
        res = skills_store.remove_skill(
            "frozen-skill", source_dirs=[str(skill_repo)], cfg=_frozen_cfg(skill_repo)
        )
        assert res["ok"] is False
        assert res["code"] == "skill_frozen"
        assert (skill_repo / "frozen-skill" / "SKILL.md").exists()

    def test_rename_skill_frozen(self, skill_repo):
        assert skills_store.write_skill(
            "frozen-skill", _write_meta("frozen-skill"), "# 正文", [str(skill_repo)]
        )["ok"] is True
        res = skills_store.rename_skill(
            "frozen-skill", "renamed-skill", [str(skill_repo)],
            registry_path=skill_repo.parent / "data" / "tombstones.json",
            cfg=_frozen_cfg(skill_repo),
        )
        assert res["ok"] is False
        assert res["code"] == "skill_frozen"
        assert not (skill_repo / "renamed-skill").exists()


# ---------- 2. HTTP 端点 ----------


@pytest.fixture
def no_bearer(monkeypatch):
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)


@pytest.fixture
def client(skill_repo, tmp_path, no_bearer):
    cfg = _frozen_cfg(skill_repo)
    mem, session, wiki = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    app = create_app(
        cfg=cfg,
        mem_conn=mem,
        session_conn=session,
        wiki_conn=wiki,
        admin_key=ADMIN_KEY,
        agent_key=AGENT_KEY,
        agent_store_path=tmp_path / "agent_keys.json",
        start_background_tasks=False,
    )
    yield TestClient(app)
    for c in (mem, session, wiki):
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


class TestHttpGate:
    def test_put_skill_frozen_409(self, client, skill_repo):
        r = client.put(
            "/v1/admin/skills/frozen-skill",
            headers=ADMIN_HEADERS,
            json={"content": valid_content("frozen-skill")},
        )
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "ERR_SKILL_FROZEN"
        assert "write_enabled" in r.json()["error"]["message"]
        assert not (skill_repo / "frozen-skill" / "SKILL.md").exists()

    def test_put_skill_file_frozen_409(self, client):
        r = client.put(
            "/v1/admin/skills/frozen-skill/files/references/notes.md",
            headers=ADMIN_HEADERS,
            json={"content": "内容"},
        )
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "ERR_SKILL_FROZEN"
