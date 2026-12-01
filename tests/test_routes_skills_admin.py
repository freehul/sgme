"""tests/test_routes_skills_admin.py：ST-36 M3 技能写侧管理端点 测试（TDD）。

覆盖：
1. 鉴权：无 Key → 403；Agent Key → 403（Admin 专用）
2. PUT /v1/admin/skills/{name}：{content} 自动解析 frontmatter；lint 违规 →
   400 且 error.details.violations 带完整违规清单；成功 → 200 ok=true；
   body 为空/非法名 → 400
3. DELETE ?hard=&force=：入向引用未 force → 409 + 引用清单；软删/硬删成功 → 200
4. POST rename：成功 200；新名冲突 → 409；旧名不存在 → 404

fixture 范式参照 tests/test_demands.py（隔离三库 + create_app 注入）。
skills.source_dirs 指向 tmp 下真实 git 仓库。
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path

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

def valid_content(name: str = "put-ok", body: str = "# 标题\n\n正文") -> str:
    """构造合法 SKILL.md（T-403 起 frontmatter name 必填且与路径名一致）。"""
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


@pytest.fixture
def cfg(tmp_path, skill_repo):
    c = sgme_config.load_config()
    c["skills"] = {"enabled": True, "source_dirs": [str(skill_repo)]}
    # 墓碑登记目录指向测试临时区
    c["skills"]["tombstone_registry"] = str(tmp_path / "data" / "skills" / "tombstones.json")
    return c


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
    """清除 SGME_BEARER_TOKEN（create_app 的 setdefault 是进程级副作用）。"""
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


BASE = "/v1/admin/skills"


# ---------- 鉴权 ----------


class TestAuth:
    def test_no_key_403(self, client):
        assert client.put(f"{BASE}/some-skill", json={"content": valid_content("some-skill")}).status_code == 403
        assert client.delete(f"{BASE}/some-skill").status_code == 403
        assert client.post(f"{BASE}/some-skill/rename", json={"new_name": "x"}).status_code == 403

    def test_agent_key_403(self, client):
        assert client.put(
            f"{BASE}/some-skill", json={"content": valid_content("some-skill")}, headers=AGENT_HEADERS
        ).status_code == 403


# ---------- PUT 写入 ----------


class TestPutSkill:
    def test_put_content_ok(self, client, skill_repo):
        r = client.put(f"{BASE}/put-ok", json={"content": valid_content("put-ok")}, headers=ADMIN_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True
        assert (skill_repo / "put-ok" / "SKILL.md").exists()

    def test_put_meta_body_ok(self, client, skill_repo):
        body = {
            "meta": {
                "name": "meta-style",
                "description": "字段式写入",
                "version": "1.0.0",
                "pattern": "manual",
                "category": "testing",
            },
            "body": "# 字段式\n正文",
        }
        r = client.put(f"{BASE}/meta-style", json=body, headers=ADMIN_HEADERS)
        assert r.status_code == 200 and r.json()["ok"] is True

    def test_put_lint_violation_400_with_list(self, client, skill_repo):
        bad = valid_content("bad-lint").replace("description: 合法技能描述\n", "")  # 缺 description
        r = client.put(f"{BASE}/bad-lint", json={"content": bad}, headers=ADMIN_HEADERS)
        assert r.status_code == 400
        err = r.json()["error"]
        assert err["code"].startswith("ERR_")
        violations = err["details"]["violations"]
        assert isinstance(violations, list) and any("description" in v for v in violations)

    def test_put_empty_body_400(self, client):
        r = client.put(f"{BASE}/empty", json={}, headers=ADMIN_HEADERS)
        assert r.status_code == 400

    def test_put_invalid_name_400(self, client):
        # httpx 会把路径中的 .. 归一化掉（../escape → /escape）→ 路由不匹配；
        # 穿越形态经 URL 编码后到达路由层：无 SPA catch-all 时=白名单 400，
        # 有 catch-all（ui/dist 存在）时路径通配命中但方法不符 → 405。
        r = client.put(f"{BASE}/%2e%2e/escape", json={"content": valid_content("escape")},
                       headers=ADMIN_HEADERS)
        assert r.status_code in (400, 404, 405)
        r2 = client.put(f"{BASE}/Bad%5FName", json={"content": valid_content("Bad_Name")},
                        headers=ADMIN_HEADERS)
        assert r2.status_code == 400
        assert any("kebab" in v for v in r2.json()["error"]["details"]["violations"])

    def test_put_duplicate_rejected_409(self, client):
        assert client.put(
            f"{BASE}/dup-x", json={"content": valid_content("dup-x")}, headers=ADMIN_HEADERS
        ).status_code == 200
        r = client.put(f"{BASE}/dup-x", json={"content": valid_content("dup-x")}, headers=ADMIN_HEADERS)
        # 同名重复提交按查重拒绝（409 冲突）
        assert r.status_code == 409, r.text


# ---------- DELETE 删除 ----------


class TestDeleteSkill:
    def _seed_pair(self, client):
        """alpha 被 beta 的 frontmatter uses 引用。"""
        r1 = client.put(f"{BASE}/alpha-del", json={"content": valid_content("alpha-del")}, headers=ADMIN_HEADERS)
        assert r1.status_code == 200, r1.text
        uses_beta = (
            "---\n"
            "name: beta-user\n"
            "description: 依赖方技能\n"
            "version: 1.0.0\n"
            "pattern: manual\n"
            "category: testing\n"
            "uses:\n"
            "  - alpha-del\n"
            "---\n正文提及 alpha-del\n"
        )
        r2 = client.put(f"{BASE}/beta-user", json={"content": uses_beta}, headers=ADMIN_HEADERS)
        assert r2.status_code == 200, r2.text

    def test_delete_blocked_by_inbound_uses_409(self, client):
        self._seed_pair(client)
        r = client.delete(f"{BASE}/alpha-del", headers=ADMIN_HEADERS)
        assert r.status_code == 409
        refs = r.json()["error"]["details"]["referenced_by"]
        assert any("beta-user" in x for x in refs)

    def test_soft_delete_ok(self, client, skill_repo):
        self._seed_pair(client)
        r = client.delete(f"{BASE}/beta-user", headers=ADMIN_HEADERS)
        assert r.status_code == 200 and r.json()["ok"] is True
        text = (skill_repo / "beta-user" / "SKILL.md").read_text(encoding="utf-8")
        assert "deprecated: true" in text
        # 2026-11-06：软删立即在检索层生效——响应回执 + 库内 status 同步
        assert r.json().get("status") == "deprecated"

    def test_hard_delete_ok(self, client, skill_repo):
        self._seed_pair(client)
        r = client.delete(f"{BASE}/alpha-del?hard=true&force=true", headers=ADMIN_HEADERS)
        assert r.status_code == 200 and r.json()["ok"] is True
        assert not (skill_repo / "alpha-del").exists()
        # 2026-11-06：硬删立即清库，不等下一轮 sync_index
        assert r.json().get("db_purged") is True

    def test_delete_missing_404(self, client):
        r = client.delete(f"{BASE}/ghost-x", headers=ADMIN_HEADERS)
        assert r.status_code == 404


# ---------- PUT rename（HTTP 语义修正：改名 = 修改资源） ----------


class TestRenameSkill:
    def test_rename_put_ok_tombstone_written(self, client, skill_repo, tmp_path):
        assert client.put(
            f"{BASE}/old-nm", json={"content": valid_content("old-nm")}, headers=ADMIN_HEADERS
        ).status_code == 200
        r = client.put(
            f"{BASE}/old-nm/rename", json={"new_name": "new-nm"}, headers=ADMIN_HEADERS
        )
        assert r.status_code == 200, r.text
        assert "superseded_by: new-nm" in (
            skill_repo / "old-nm" / "SKILL.md"
        ).read_text(encoding="utf-8")
        # 墓碑登记文件（fixture 写入 cfg.skills.tombstone_registry 指定的测试路径）
        reg_path = tmp_path / "data" / "skills" / "tombstones.json"
        assert reg_path.exists()

    def test_rename_post_compat_alias_still_works(self, client):
        """迁移期兼容：旧 POST 仍可用，但响应头标注 deprecated（不摔碎存量客户端）。"""
        assert client.put(
            f"{BASE}/old-p", json={"content": valid_content("old-p")}, headers=ADMIN_HEADERS
        ).status_code == 200
        r = client.post(
            f"{BASE}/old-p/rename", json={"new_name": "new-p"}, headers=ADMIN_HEADERS
        )
        assert r.status_code == 200, r.text
        assert r.headers.get("deprecation", "").lower() == "true"
        assert "PUT" in r.headers.get("x-sgme-deprecation-note", "")

    def test_rename_to_existing_409(self, client):
        # 两个技能内容必须不同（同内容异名会被 SHA 查重拒绝）
        for n, body in (("r-a", "# 甲\n内容甲"), ("r-b", "# 乙\n内容乙")):
            payload = {
                "meta": {"name": n, "description": "改名冲突用", "version": "1.0.0",
                         "pattern": "manual", "category": "testing"},
                "body": body,
            }
            assert client.put(
                f"{BASE}/{n}", json=payload, headers=ADMIN_HEADERS
            ).status_code == 200
        r = client.put(f"{BASE}/r-a/rename", json={"new_name": "r-b"}, headers=ADMIN_HEADERS)
        assert r.status_code == 409

    def test_rename_missing_old_404(self, client):
        r = client.put(f"{BASE}/ghost-y/rename", json={"new_name": "zz"}, headers=ADMIN_HEADERS)
        assert r.status_code == 404

    def test_rename_requires_admin(self, client):
        assert client.put(
            f"{BASE}/x/rename", json={"new_name": "y"}, headers=AGENT_HEADERS
        ).status_code == 403


# ---------- GET lint（HTTP 语义修正：只读预检） ----------


class TestLintSkill:
    def test_lint_get_ok(self, client):
        # TestClient.get() 不接受 json（Starlette 包装层签名限制）；GET 带 body 用 request()
        r = client.request(
            "GET", f"{BASE}/lint-ok/lint",
            json={"content": valid_content("lint-ok")}, headers=ADMIN_HEADERS,
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ok"] is True and data["errors"] == []
        assert data["name"] == "lint-ok"

    def test_lint_get_violations(self, client):
        bad = valid_content("lint-bad").replace("description: 合法技能描述\n", "")
        r = client.request(
            "GET", f"{BASE}/lint-bad/lint", json={"content": bad}, headers=ADMIN_HEADERS
        )
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is False
        assert any("description" in v for v in data["violations"])

    def test_lint_get_query_content(self, client):
        """GET 不便带 body 的客户端可用 ?content= 传全文（等价语义）。"""
        r = client.get(
            f"{BASE}/lint-q/lint", params={"content": valid_content("lint-q")},
            headers=ADMIN_HEADERS,
        )
        assert r.status_code == 200 and r.json()["ok"] is True, r.text

    def test_lint_get_missing_body_400(self, client):
        r = client.get(f"{BASE}/lint-x/lint", headers=ADMIN_HEADERS)
        assert r.status_code == 400

    def test_lint_post_compat_alias(self, client):
        """旧 POST 保留（deprecated），保证既有脚本不因 method 修正而断。"""
        r = client.post(
            f"{BASE}/lint-p/lint", json={"content": valid_content("lint-p")},
            headers=ADMIN_HEADERS,
        )
        assert r.status_code == 200 and r.json()["ok"] is True
        assert r.headers.get("deprecation", "").lower() == "true"

    def test_lint_requires_admin(self, client):
        assert client.request(
            "GET", f"{BASE}/lint-a/lint",
            json={"content": valid_content("lint-a")}, headers=AGENT_HEADERS,
        ).status_code == 403


# ---------- 2.1 D-36：提名指针采纳（POST /v1/admin/skill-candidates/adopt 按 body 分流） ----------

ADOPT_URL = "/v1/admin/skill-candidates/adopt"


def _nomination_excerpt() -> str:
    """提名摘录（句子重合校验基准，§七-A5：≥10 字完整句子）。"""
    return "部署 SGME 前必须先检查磁盘余量。确认无残留进程。"


def _seed_nomination(conn, source_ref: str = "raw:seg-1") -> str:
    from sgme.data import skill_nomination_dao as nom

    return nom.create(
        conn,
        source_ref=source_ref,
        chunk_id="chunk-1",
        content_hash=nom.normalize_content_hash("部署 SGME 前必须先检查磁盘余量。"),
        content_excerpt=_nomination_excerpt(),
    )


def _nomination_skill_md(
    body: str = "部署 SGME 前必须先检查磁盘余量。确认无残留进程后再继续迁移。",
    name: str = "deploy-check",
) -> str:
    """最小合法 SKILL.md（frontmatter name/description/category 齐全，无 scripts）。"""
    return (
        "---\n"
        f"name: {name}\n"
        "description: 部署前检查磁盘余量\n"
        "category: ops\n"
        "---\n\n"
        f"# 部署前检查\n\n{body}\n"
    )


class TestNominationAdopt:
    def test_adopt_ok_pointer_adopted(self, client, app):
        nid = _seed_nomination(app.state.mem_conn)
        r = client.post(ADOPT_URL, headers=ADMIN_HEADERS,
                        json={"nomination_id": nid, "content": _nomination_skill_md()})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ok"] is True
        assert data["nomination_id"] == nid
        assert data["skill_name"] == "deploy-check"
        assert data["already_adopted"] is False
        assert data["adopted_at"]
        # 指针落库为 adopted
        row = app.state.mem_conn.execute(
            "SELECT status, adopted_at FROM skill_nominations WHERE nomination_id=?",
            (nid,),
        ).fetchone()
        assert row["status"] == "adopted" and row["adopted_at"]

    def test_adopt_idempotent(self, client, app):
        nid = _seed_nomination(app.state.mem_conn)
        body = {"nomination_id": nid, "content": _nomination_skill_md()}
        assert client.post(ADOPT_URL, headers=ADMIN_HEADERS, json=body).status_code == 200
        r2 = client.post(ADOPT_URL, headers=ADMIN_HEADERS, json=body)
        assert r2.status_code == 200
        assert r2.json()["already_adopted"] is True

    def test_adopt_missing_fields_422(self, client):
        """body 校验缺失 → 422（Union 两模型均不匹配 → 统一错误信封）。"""
        for bad in ({"nomination_id": "nom-x"}, {"content": "正文"}, {}):
            r = client.post(ADOPT_URL, headers=ADMIN_HEADERS, json=bad)
            assert r.status_code == 422, f"body={bad}: {r.text}"
            assert r.json()["error"]["code"] == "ERR_INVALID_ARGS"

    def test_adopt_scripts_declaration_400(self, client, app):
        """DS-B-3：采纳正文 frontmatter 声明 scripts → 400 ERR_SKILL_SCRIPTS_FORBIDDEN。"""
        nid = _seed_nomination(app.state.mem_conn)
        content = _nomination_skill_md().replace(
            "category: ops\n", "category: ops\nscripts:\n  - run.py\n"
        )
        r = client.post(ADOPT_URL, headers=ADMIN_HEADERS,
                        json={"nomination_id": nid, "content": content})
        assert r.status_code == 400, r.text
        assert r.json()["error"]["code"] == "ERR_SKILL_SCRIPTS_FORBIDDEN"
        # 指针保持 pending（不落 adopted）
        row = app.state.mem_conn.execute(
            "SELECT status FROM skill_nominations WHERE nomination_id=?", (nid,)
        ).fetchone()
        assert row["status"] == "pending"

    def test_adopt_not_found_404(self, client):
        r = client.post(ADOPT_URL, headers=ADMIN_HEADERS,
                        json={"nomination_id": "nom-nope",
                              "content": _nomination_skill_md()})
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "ERR_NOT_FOUND"

    def test_adopt_gate_violation_400(self, client, app):
        """gates 门禁（kebab-case 非法名）→ 400 ERR_INVALID_ARGS + violations。"""
        nid = _seed_nomination(app.state.mem_conn)
        r = client.post(ADOPT_URL, headers=ADMIN_HEADERS,
                        json={"nomination_id": nid,
                              "content": _nomination_skill_md(name="Bad_Name")})
        assert r.status_code == 400
        err = r.json()["error"]
        assert err["code"] == "ERR_INVALID_ARGS"
        assert any("kebab" in v for v in err["details"]["violations"])

    def test_legacy_candidate_adopt_body_still_accepted(self, client):
        """D-67 旧通道 {memory_id} 不被分流破坏：缺记忆 → 404（而非 422）。"""
        r = client.post(ADOPT_URL, headers=ADMIN_HEADERS, json={"memory_id": "nope"})
        assert r.status_code == 404


# ---------- 2.1 B0-7：GET /v1/admin/skills 改读库（total 与 SQL 计数同源） ----------


class TestSkillsListDb:
    def test_total_matches_sql_count(self, client, app):
        client.put(f"{BASE}/db-count-a", json={"content": valid_content("db-count-a")},
                   headers=ADMIN_HEADERS)
        skills_conn = app.state.skills_conn
        assert skills_conn is not None
        # 测试内同连接直接 SQL 断言：total == 排除墓碑的库内计数
        expected = skills_conn.execute(
            "SELECT COUNT(*) FROM skills WHERE COALESCE(status,'active')!='tombstone'"
        ).fetchone()[0]
        r = client.get(BASE, headers=ADMIN_HEADERS)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["source"] == "skills.db"
        assert data["total"] == expected
        assert "db-count-a" in data["skills"]
        names = data["skills"]
        assert names == sorted(names)  # list_skills 按名字典序

    def test_list_excludes_tombstone(self, client, app):
        client.put(f"{BASE}/db-count-b", json={"content": valid_content("db-count-b")},
                   headers=ADMIN_HEADERS)
        assert client.delete(f"{BASE}/db-count-b?hard=true&force=true",
                             headers=ADMIN_HEADERS).status_code == 200
        r = client.get(BASE, headers=ADMIN_HEADERS)
        data = r.json()
        assert "db-count-b" not in data["skills"]
        expected = app.state.skills_conn.execute(
            "SELECT COUNT(*) FROM skills WHERE COALESCE(status,'active')!='tombstone'"
        ).fetchone()[0]
        assert data["total"] == expected


# ---------- T-467：旧 hub 回退带 WARNING + 进程内计数（D-97 迁移期兼容） ----------


class TestLegacyHubFallbackWarning:
    """source_dirs 未配置时仍走旧 hub，但必须留 WARNING + 计数（T-467）。"""

    @pytest.fixture
    def no_dirs_client(self, cfg, conns, no_bearer, tmp_path):
        hub_dir = tmp_path / "legacy_hub"
        hub_dir.mkdir()
        cfg["skills"] = {"enabled": True, "source_dirs": []}
        # 旧回退依赖 skills_hub 可用；map 模式指向临时目录，避免写进仓库
        cfg["skills_hub"] = {"enabled": True, "mode": "map", "path": str(hub_dir)}
        mem, session, wiki = conns
        app = create_app(
            cfg=cfg,
            mem_conn=mem,
            session_conn=session,
            wiki_conn=wiki,
            admin_key=ADMIN_KEY,
            agent_key=AGENT_KEY,
            agent_store_path=tmp_path / "agent_keys_no_dirs.json",
            start_background_tasks=False,
        )
        return TestClient(app), hub_dir

    def test_put_fallback_warns_and_counts(self, no_dirs_client, monkeypatch, caplog):
        from sgme.server import routes_skills_admin as rsa

        client, hub_dir = no_dirs_client
        monkeypatch.setattr(rsa, "_LEGACY_HUB_FALLBACK_COUNT", 0)
        with caplog.at_level(logging.WARNING, logger="sgme.server.skills"):
            r = client.put(
                f"{BASE}/no-dirs",
                json={"content": valid_content("no-dirs")},
                headers=ADMIN_HEADERS,
            )
        assert r.status_code == 200, r.text
        assert (hub_dir / "no-dirs" / "SKILL.md").is_file()
        assert rsa._LEGACY_HUB_FALLBACK_COUNT == 1
        assert "旧 hub 回退路径命中" in caplog.text
        assert "第 1 次" in caplog.text

    def test_delete_fallback_warns_and_counts(self, no_dirs_client, monkeypatch, caplog):
        from sgme.server import routes_skills_admin as rsa

        client, _ = no_dirs_client
        # 先经回退写入，再删；计数从 0 重置后应各 +1
        client.put(
            f"{BASE}/no-dirs",
            json={"content": valid_content("no-dirs")},
            headers=ADMIN_HEADERS,
        )
        monkeypatch.setattr(rsa, "_LEGACY_HUB_FALLBACK_COUNT", 0)
        with caplog.at_level(logging.WARNING, logger="sgme.server.skills"):
            r = client.delete(f"{BASE}/no-dirs", headers=ADMIN_HEADERS)
        assert r.status_code == 200, r.text
        assert r.json()["deleted"] is True
        assert rsa._LEGACY_HUB_FALLBACK_COUNT == 1
        assert "DELETE no-dirs" in caplog.text
        assert "第 1 次" in caplog.text
