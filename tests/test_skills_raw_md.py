# -*- coding: utf-8 -*-
"""tests/test_skills_raw_md.py：B0（2.1）raw_md 单一真相 —— 写路径/读校验/回填 dry-run。

验收口径（方案 V2.2 D-35 + 技能整改 §七-B0）
--------------------------------------------
1. **写路径只写 raw_md**：入库后 ``raw_md`` 是完整 SKILL.md 字节，``raw_sha256``
   对**原字节**正确，``content`` 只是「剥 frontmatter 的正文投影」；
2. **只给正文的调用方**：按既有行为重建最小 frontmatter，标 ``reconstructed``，
   投影回来仍是同一份正文（可逆）；
3. **两指纹不一致 ⇒ 拒绝服务**：手改 ``raw_md``（或手改 ``content``）后，
   get/digest/materialize/package 一律返回 ``ERR_SKILL_RAW_DRIFT``，
   **不得**返回可疑正文，也不得静默回退扫盘；
4. ``get_skill`` 不把 BLOB 带出去（端点 JSON 序列化 500 的老坑），
   要字节走显式 ``get_skill_raw``；
5. 回填脚本 **dry-run** 只出报告：目标库 ``sha256`` 与 ``mtime`` 不变，
   三清单计数之和 == 总行数。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from sgme.data import db as db_mod
from sgme.data import skills_dao
from sgme.operations.errors import ERR_NOT_FOUND
from sgme.operations.skills import (
    ERR_SKILL_RAW_DRIFT,
    _record_to_dict,
    materialize,
    package_skill,
    skill_digest,
    skill_get,
    sync_index,
)

# 完整 SKILL.md（frontmatter + 正文）：raw_md 的真身
RAW_MD = (
    "---\n"
    "name: alpha\n"
    "description: 甲技能简介\n"
    "version: 1.2.3\n"
    "category: ops\n"
    "tags: [skill, ops]\n"
    "---\n"
    "\n"
    "# Alpha 标题\n"
    "\n"
    "正文第一行。\n"
)
# 正文投影（剥 frontmatter + strip）
RAW_BODY = "# Alpha 标题\n\n正文第一行。"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture()
def conn(tmp_path):
    c = db_mod.connect_skills(tmp_path)
    yield c
    c.close()


def _row(conn, name: str) -> dict:
    r = conn.execute("SELECT * FROM skills WHERE name=?", (name,)).fetchone()
    assert r is not None, f"技能不存在: {name}"
    return dict(r)


def _upsert_raw(conn, name: str = "alpha", raw: bytes = RAW_MD.encode("utf-8")) -> None:
    """按「写路径只写 raw_md」的形态入库（模拟 indexer 直传原字节）。"""
    skills_dao.upsert_skill(conn, {
        "name": name,
        "sha256": _sha(raw),  # 正文指纹在此不参与判定，仅占位
        "content": RAW_BODY,
        "raw_md": raw,
        "raw_mode": 0o755,
        "raw_source": "file",
        "source": "git",
        "origin_path": None,
    })
    conn.commit()


# ---------- 1. 写路径：raw_md 是真相，content 是投影 ----------


class TestWritePathWritesRawMd:
    def test_raw_md_raw_sha_content_projection(self, conn):
        _upsert_raw(conn)
        row = _row(conn, "alpha")
        assert row["raw_md"] == RAW_MD.encode("utf-8"), "raw_md 必须是完整原字节"
        assert row["raw_sha256"] == _sha(RAW_MD.encode("utf-8")), "raw_sha256 必须对原字节算"
        assert row["raw_mode"] == 0o755, "raw_mode 取调用方给的权限位（& 0o777）"
        assert row["raw_source"] == "file"
        # content 降级为「剥 frontmatter 的正文」——不是原字节，也不是整份 md
        assert row["content"] == RAW_BODY
        assert "---" not in row["content"] and "name: alpha" not in row["content"]
        # 元数据由 frontmatter 投影而来
        assert row["description"] == "甲技能简介"
        assert row["version"] == "1.2.3"
        assert row["category"] == "ops"
        assert json.loads(row["tags"]) == ["skill", "ops"]

    def test_body_only_call_reconstructs_frontmatter(self, conn):
        """只给正文（无 frontmatter）→ 重建最小 frontmatter，标 reconstructed。"""
        skills_dao.upsert_skill(conn, {
            "name": "beta",
            "sha256": _sha(b"# Beta\nbody"),
            "description": "乙技能简介",
            "tags": ["skill"],
            "content": "# Beta\nbody",
        })
        conn.commit()
        row = _row(conn, "beta")
        assert row["raw_source"] == "reconstructed"
        assert row["raw_md"], "重建路径也必须写 raw_md（单一真相不缺位）"
        assert row["raw_sha256"] == _sha(row["raw_md"]), "重建后指纹必须自洽"
        # 投影可逆：正文原样回来
        assert row["content"] == "# Beta\nbody"
        assert skills_dao.raw_drift_reason_of(row) is None, "重建行不该被判漂移"
        # 重建的 frontmatter 仍带元数据
        _, body = skills_dao.split_raw_md(row["raw_md"])
        assert body.strip() == "# Beta\nbody"
        assert "乙技能简介" in row["raw_md"].decode("utf-8")

    def test_get_skill_strips_blob_but_keeps_hints(self, conn):
        """端点安全：get_skill 不带 raw_md（BLOB），但保留标量留痕列。"""
        _upsert_raw(conn)
        got = skills_dao.get_skill(conn, "alpha")
        assert got is not None
        assert "raw_md" not in got, "BLOB 不得进端点投影（JSON 序列化会 500）"
        assert got["raw_sha256"] == _sha(RAW_MD.encode("utf-8"))
        assert got["raw_source"] == "file"
        assert got["raw_mode"] == 0o755
        # 要字节走显式出口
        assert skills_dao.get_skill_raw(conn, "alpha") == RAW_MD.encode("utf-8")
        assert skills_dao.get_skill_raw(conn, "nonexistent") is None

    def test_sync_index_persists_file_bytes(self, tmp_path, conn):
        """扫盘同步链路：indexer 携带原字节 → DAO 落 raw_md（不落「正文」当真相）。"""
        root = tmp_path / "skills"
        (root / "gamma").mkdir(parents=True)
        (root / "gamma" / "SKILL.md").write_bytes(RAW_MD.encode("utf-8"))
        cfg = {"skills": {"enabled": True, "source_dirs": [str(root)], "budget": 40}}
        res = sync_index(cfg, conn, embed=False)
        assert res.ok is True, res
        row = _row(conn, "gamma")
        assert row["raw_md"] == RAW_MD.encode("utf-8"), "同步后 raw_md 必须是文件原字节"
        assert row["raw_sha256"] == _sha(RAW_MD.encode("utf-8"))
        assert row["raw_source"] == "file"
        assert row["content"] == RAW_BODY


# ---------- 2. 读路径：两指纹不一致 ⇒ 拒绝服务 ----------


class TestReadPathRejectsDrift:
    def _tampered(self, conn, mode: str) -> None:
        _upsert_raw(conn)
        if mode == "raw":
            # 手改 raw_md（raw_sha256 未同步）→ 原始字节被改写
            conn.execute(
                "UPDATE skills SET raw_md=? WHERE name='alpha'",
                (sqlite3.Binary(RAW_MD.replace("正文第一行", "被人改过的一行").encode("utf-8")),),
            )
        elif mode == "content":
            # 手改 content（raw_md 与 raw_sha256 仍自洽）→ 派生缓存被污染
            conn.execute("UPDATE skills SET content='被偷偷改过的正文' WHERE name='alpha'")
        conn.commit()

    @pytest.mark.parametrize("mode", ["raw", "content"])
    def test_all_named_ops_reject(self, conn, tmp_path, mode):
        cfg = {"skills": {"enabled": True, "source_dirs": [], "budget": 40,
                          "materialize_roots": [str(tmp_path)]}}
        self._tampered(conn, mode)

        got = skill_get(cfg, None, name="alpha", skills_conn=conn)
        assert got.ok is False and got.error_code == ERR_SKILL_RAW_DRIFT
        assert got.data is None, "拒绝服务时不得带回任何正文"
        assert "alpha" in (got.message or "")

        digest = skill_digest(cfg, None, name="alpha", skills_conn=conn)
        assert digest.ok is False and digest.error_code == ERR_SKILL_RAW_DRIFT

        mat = materialize(cfg, None, name="alpha", dest_dir=str(tmp_path / "out"),
                          skills_conn=conn)
        assert mat.ok is False and mat.error_code == ERR_SKILL_RAW_DRIFT
        assert not (tmp_path / "out" / "alpha" / "SKILL.md").exists(), "拒绝服务必须零落盘"

        pkg = package_skill(cfg, None, name="alpha", skills_conn=conn)
        assert pkg.ok is False and pkg.error_code == ERR_SKILL_RAW_DRIFT

    def test_drift_does_not_fall_back_to_disk(self, tmp_path, conn):
        """漂移 ≠ 脏行：即使盘上有同名技能，也**不**回退扫盘（否则等于掩盖篡改）。"""
        root = tmp_path / "skills"
        (root / "alpha").mkdir(parents=True)
        (root / "alpha" / "SKILL.md").write_bytes(RAW_MD.encode("utf-8"))
        cfg = {"skills": {"enabled": True, "source_dirs": [str(root)], "budget": 40}}
        self._tampered(conn, "raw")
        got = skill_get(cfg, None, name="alpha", skills_conn=conn)
        assert got.ok is False and got.error_code == ERR_SKILL_RAW_DRIFT
        # 不传 conn（纯扫盘路径）仍可读盘——两条路径语义分明
        assert skill_get(cfg, None, name="alpha").ok is True

    def test_health_row_without_raw_is_not_drift(self, conn):
        """迁移期老行（raw_md 为 NULL）不算漂移：content 是唯一可用源，读侧不瘫痪。"""
        conn.execute(
            """
            INSERT INTO skills (name, sha256, description, content, content_len, status)
            VALUES ('legacy', 'x', '老行', '老正文', 3, 'active')
            """
        )
        conn.commit()
        cfg = {"skills": {"enabled": True, "source_dirs": [], "budget": 40}}
        got = skill_get(cfg, None, name="legacy", skills_conn=conn)
        assert got.ok is True and got.data["content"] == "老正文"
        assert skills_dao.verify_raw(conn, "legacy") is None

    def test_search_skips_drifted(self, conn, monkeypatch):
        """检索层同口径：漂移技能不参与召回（推荐一个被改写的技能同样是错）。"""
        from sgme.operations.skills import search_skills
        from sgme.skills import vectors as vectors_mod

        monkeypatch.setattr(vectors_mod, "embed_texts", lambda texts, cfg: {})
        _upsert_raw(conn)
        cfg = {"skills": {"enabled": True, "source_dirs": [], "budget": 40}}
        assert [h["name"] for h in search_skills("alpha", cfg, None, skills_conn=conn)
                ] == ["alpha"]
        self._tampered(conn, "raw")
        assert search_skills("alpha", cfg, None, skills_conn=conn) == []


# ---------- 3. 回填脚本 dry-run（默认不写库） ----------


def _load_script(name: str):
    """按文件路径加载 scripts/*.py（不是包，不能 import）。"""
    path = Path(__file__).resolve().parent.parent / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"scripts_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _file_trip(path: Path) -> tuple[str | None, int | None]:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest(), path.stat().st_mtime_ns


class TestBackfillDryRun:
    @pytest.fixture()
    def seeded(self, tmp_path):
        """三清单各造一条：complete / mismatch / missing_source。"""
        db_path = tmp_path / "skills.db"
        c = db_mod.connect_skills(tmp_path)
        try:
            src = tmp_path / "src" / "same"
            src.mkdir(parents=True)
            (src / "SKILL.md").write_bytes(RAW_MD.encode("utf-8"))
            # ① 文件与库一致
            skills_dao.upsert_skill(c, {
                "name": "same", "sha256": _sha(RAW_BODY.encode()), "content": RAW_BODY,
                "origin_path": str(src / "SKILL.md"), "source": "git",
            })
            # ② 文件与库不一致
            drift_src = tmp_path / "src" / "drifted"
            drift_src.mkdir(parents=True)
            (drift_src / "SKILL.md").write_bytes(RAW_MD.replace("正文第一行", "文件里新写的").encode())
            skills_dao.upsert_skill(c, {
                "name": "drifted", "sha256": "x", "content": "库内老正文",
                "origin_path": str(drift_src / "SKILL.md"), "source": "git",
            })
            # ③ 缺源（origin_path 指向不存在的文件）
            skills_dao.upsert_skill(c, {
                "name": "orphan", "sha256": "y", "content": "只在库里的正文",
                "origin_path": str(tmp_path / "src" / "gone" / "SKILL.md"),
                "source": "git",
            })
            c.commit()
        finally:
            c.close()
        return db_path

    def test_dry_run_report_and_no_write(self, seeded, tmp_path):
        script = _load_script("skills_backfill_raw_md")
        report_path = tmp_path / "report.json"
        before = _file_trip(seeded)

        assert script.main(["--db", str(seeded), "--report", str(report_path)]) == 0
        assert _file_trip(seeded) == before, "dry-run 不得改动目标库（sha256 + mtime 全等）"

        report = json.loads(report_path.read_text(encoding="utf-8"))
        counts = report["counts"]
        assert report["apply"] is False
        assert report["total"] == 3
        assert sum(counts.values()) == report["total"], "三清单计数之和必须等于总行数"
        assert counts["complete"] == 1
        assert counts["mismatch"] == 1
        assert counts["missing_source"] == 1
        assert [i["name"] for i in report["items"]["complete"]] == ["same"]
        assert [i["name"] for i in report["items"]["mismatch"]] == ["drifted"]
        assert [i["name"] for i in report["items"]["missing_source"]] == ["orphan"]
        # 逐条原因可读（运维据此裁决）
        for bucket in ("complete", "mismatch", "missing_source"):
            for item in report["items"][bucket]:
                assert item["reason"], f"{bucket} 明细缺原因"
        # 报告里不塞原始字节（体积）
        assert all("raw_bytes" not in i for b in report["items"].values() for i in b)

    def test_apply_requires_explicit_db_and_yes(self, seeded, tmp_path):
        script = _load_script("skills_backfill_raw_md")
        report_path = tmp_path / "report.json"
        before = _file_trip(seeded)
        # 缺 --yes
        assert script.main(["--db", str(seeded), "--report", str(report_path), "--apply"]) == 2
        # 含生产目录特征
        prod = tmp_path / "data" / "data" / "skills.db"
        prod.parent.mkdir(parents=True)
        prod.write_bytes(seeded.read_bytes())
        assert script.main([
            "--db", str(prod), "--report", str(report_path), "--apply", "--yes",
        ]) == 2
        assert _file_trip(seeded) == before, "被闸门拒绝时目标库不得有任何变化"


# ---------- 4. 错误码常量（入口层映射的契约锚点） ----------


def test_drift_error_code_is_stable():
    """错误码是跨层契约：改字串等于改协议，必须显式撞红。"""
    assert ERR_SKILL_RAW_DRIFT == "ERR_SKILL_RAW_DRIFT"


def test_record_to_dict_carries_raw_fields():
    """同步字典必须带货 raw 三件套（否则 DAO 只能走重建路径）。"""
    from sgme.skills.indexer import SkillRecord

    rec = SkillRecord(name="x", content="b", raw_md=b"raw", raw_mode=0o600, raw_source="file")
    d = _record_to_dict(rec)
    assert d["raw_md"] == b"raw" and d["raw_mode"] == 0o600 and d["raw_source"] == "file"


def test_not_found_still_not_found(conn):
    """回归护栏：不存在仍是 404，别把「拒绝服务」当万能失败。"""
    cfg = {"skills": {"enabled": True, "source_dirs": [], "budget": 40}}
    res = skill_get(cfg, None, name="ghost", skills_conn=conn)
    assert res.ok is False and res.error_code == ERR_NOT_FOUND
