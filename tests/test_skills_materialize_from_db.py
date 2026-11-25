# -*- coding: utf-8 -*-
"""tests/test_skills_materialize_from_db.py：B0-4/B0-5 —— 物化与打包的库优先字节源。

验收口径（技能整改 §七-B0-4/B0-5 + DS-Q3 + DS-P-6）：
1. **materialize 库优先**：``origin_path`` 指向不存在的路径也必须成功，
   产物 SKILL.md 与库内 ``raw_md`` **逐字节一致**；落盘后 ``chmod`` 回 ``raw_mode``；
2. **附属文件按 ``skill_files.mode`` 落盘**：``.sh`` 保 0755（Windows 侧忽略权限位、
   不得因权限位拒绝加载——本测试只验服务端 Linux 语义）；
3. **package 库优先**：``SKILL.md`` 取库内 ``raw_md``、附属取 ``skill_files``；
   成员按 path **字节序**排序（== canonical manifest 行序），两次组包字节一致；
4. **指纹不一致 ⇒ 拒绝服务**：手改 ``raw_md`` 不更新 ``raw_sha256`` →
   materialize / package 一律 ``ERR_SKILL_RAW_DRIFT``，不返回可疑正文。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import stat

import pytest

from sgme.data import db as db_mod
from sgme.data import skill_package_dao
from sgme.data import skills_dao
from sgme.operations.errors import ERR_INVALID_ARGS
from sgme.operations.skills import (
    ERR_SKILL_RAW_DRIFT,
    materialize,
    package_skill,
)

RAW_MD = (
    "---\n"
    "name: alpha\n"
    "description: 甲技能简介\n"
    "version: 1.0.0\n"
    "category: ops\n"
    "tags: [skill, ops]\n"
    "---\n"
    "\n"
    "# Alpha\n\n正文。\n"
)
RAW_BODY = "# Alpha\n\n正文。"
SCRIPT_SH = b"#!/usr/bin/env bash\necho hello\n"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture()
def conn(tmp_path):
    """skills 连接：alpha 的 origin_path 刻意指向**不存在**的路径（证库优先）。"""
    c = db_mod.connect_skills(tmp_path)
    skills_dao.upsert_skill(c, {
        "name": "alpha",
        "sha256": _sha(RAW_BODY.encode("utf-8")),
        "content": RAW_BODY,
        "raw_md": RAW_MD.encode("utf-8"),
        "raw_mode": 0o644,
        "raw_source": "file",
        "source": "git",
        # 迁移期兜底路径：文件树已删/丢失 → 库必须还能出字节
        "origin_path": str(tmp_path / "gone" / "alpha" / "SKILL.md"),
    })
    c.commit()
    yield c
    c.close()


@pytest.fixture()
def cfg():
    return {"skills": {"enabled": True, "source_dirs": [], "budget": 40}}


def _expect_mode(target_mode: int) -> int:
    """平台感知的期望权限位。

    POSIX：chmod 精确保留 0755/0644。Windows：只读位语义，可写文件一律呈现
    0o666——对应 DS-P-6 口径「Windows 侧忽略权限位，不得因权限位缺失拒绝加载」，
    服务端 Linux（生产环境）才是 0755 的真实落点（由打包 tar 的 mode 位带走）。
    """
    if os.name == "nt":
        return 0o666 if target_mode & 0o200 else 0o444
    return target_mode & 0o777


def _skill_md_path(dest_root, name="alpha"):
    p = dest_root / name / "SKILL.md"
    assert p.exists(), f"物化产物缺失: {p}"
    return p


# ---------- 1. materialize：库优先 + chmod ----------


class TestMaterializeFromDb:
    def test_materialize_uses_raw_md_when_origin_missing(self, conn, cfg, tmp_path):
        dest = tmp_path / "ws"
        res = materialize(cfg, None, name="alpha", dest_dir=str(dest), skills_conn=conn)
        assert res.ok, res.message
        p = _skill_md_path(dest)
        assert p.read_bytes() == RAW_MD.encode("utf-8"), "产物必须与 raw_md 逐字节一致"
        assert stat.S_IMODE(p.stat().st_mode) == _expect_mode(0o644), "落盘后 chmod 回 raw_mode"

    def test_materialize_chmod_from_skill_files_mode(self, conn, cfg, tmp_path):
        skill_package_dao.put_files(conn, "alpha", [
            {"path": "scripts/run.sh", "content": SCRIPT_SH, "mode": 0o755},
            {"path": "references/api.md", "content": b"# api\n", "mode": 0o644},
        ])
        conn.commit()
        dest = tmp_path / "ws2"
        res = materialize(cfg, None, name="alpha", dest_dir=str(dest), skills_conn=conn)
        assert res.ok, res.message
        sh = dest / "alpha" / "scripts" / "run.sh"
        assert sh.exists() and sh.read_bytes() == SCRIPT_SH
        assert stat.S_IMODE(sh.stat().st_mode) == _expect_mode(0o755), "scripts/.sh 权限位（POSIX 精确 0755；Windows 按 DS-P-6 只验可写）"
        md = dest / "alpha" / "references" / "api.md"
        assert stat.S_IMODE(md.stat().st_mode) == _expect_mode(0o644)


# ---------- 2. package：库优先 + 字典序 + 确定性 ----------


class TestPackageFromDb:
    def test_package_members_db_first_and_sorted(self, conn, cfg):
        skill_package_dao.put_files(conn, "alpha", [
            {"path": "scripts/run.sh", "content": SCRIPT_SH, "mode": 0o755},
            {"path": "references/api.md", "content": b"# api\n", "mode": 0o644},
        ])
        conn.commit()
        res = package_skill(cfg, None, name="alpha", skills_conn=conn)
        assert res.ok, res.message
        data = res.data
        paths = [m["path"] for m in data["members"]]
        assert paths == sorted(paths, key=lambda p: p.encode("utf-8")), \
            "tar 成员必须按 path 字节序排序（跨机校验不误报）"
        # MANIFEST 行序 == 成员序（T-281 对账锚点）
        manifest_paths = [line.split("  ", 1)[1] for line in
                          data["manifest"].strip().splitlines() if line.strip()]
        assert manifest_paths == paths
        # SKILL.md 成员取库内 raw_md（origin_path 已丢失）
        sk = next(m for m in data["members"] if m["path"] == "SKILL.md")
        assert sk["data"] == RAW_MD.encode("utf-8")
        # 权限位只记 & 0o777，不记 owner/group
        assert next(m for m in data["members"] if m["path"] == "scripts/run.sh")["mode"] & 0o777 == 0o755

    def test_package_deterministic_across_calls(self, conn, cfg):
        skill_package_dao.put_files(conn, "alpha", [
            {"path": "references/b.md", "content": b"b"},
            {"path": "references/a.md", "content": b"a"},
        ])
        conn.commit()
        r1 = package_skill(cfg, None, name="alpha", skills_conn=conn)
        r2 = package_skill(cfg, None, name="alpha", skills_conn=conn)
        assert r1.ok and r2.ok
        assert r1.data["sha256"] == r2.data["sha256"]
        assert r1.data["manifest"] == r2.data["manifest"]
        assert [m["path"] for m in r1.data["members"]] == [m["path"] for m in r2.data["members"]]

    def test_package_drift_rejected(self, conn, cfg):
        """手改 raw_md 不更新 raw_sha256 → 拒绝服务，不返回可疑正文。"""
        row = conn.execute("SELECT raw_md FROM skills WHERE name='alpha'").fetchone()
        tampered = bytes(row["raw_md"]).replace("正文".encode(), "被篡改正文".encode())
        conn.execute("UPDATE skills SET raw_md=? WHERE name='alpha'", (tampered,))
        conn.commit()
        res = package_skill(cfg, None, name="alpha", skills_conn=conn)
        assert not res.ok and res.error_code == ERR_SKILL_RAW_DRIFT
        mat = materialize(cfg, None, name="alpha", dest_dir=str(conn_dir := tmp_drift(conn)), skills_conn=conn)
        assert not mat.ok and mat.error_code == ERR_SKILL_RAW_DRIFT


def tmp_drift(conn: sqlite3.Connection):
    """drift 用例的落盘目录（借 conn 的临时目录不可得，用系统临时目录兜底）。"""
    import tempfile
    d = tempfile.mkdtemp(prefix="sgme_drift_ws_")
    return d
