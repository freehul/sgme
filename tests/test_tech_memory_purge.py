# -*- coding: utf-8 -*-
"""tests/test_tech_memory_purge.py：技术记忆清理脚本测试（scripts/tech_memory_purge.py）。

全部离线：临时 sqlite 库（tmp_path），零生产库连接、零网络。
覆盖：
1. dry-run 不写库（状态不变、不产生备份文件）；
2. apply 后 status='rejected' + reject_reason 正确、条数 = 判据并集（不是简单相加）；
3. 备份文件生成且可读回（memory_id/content/route/tags/created_at）；
4. 备份文件已存在拒绝覆盖；
5. 旁表对账报出孤儿行（skill_candidates / skill_nominations / memory_pages / wiki 间接）；
6. --limit 小批量试跑截断；
7. --purge-orphans 删指针行但保留 wiki 页正文（原件永不删）；
8. --db 缺省且无环境变量 → fail-closed 报错；
9. --apply 不带 --backup → 拒绝执行。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "tech_memory_purge.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("tech_memory_purge", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tech_memory_purge"] = mod
    spec.loader.exec_module(mod)
    return mod


mod = _load_script()

MEM_SCHEMA = """
CREATE TABLE memories (
  memory_id TEXT PRIMARY KEY, content TEXT NOT NULL, memory_type TEXT NOT NULL,
  priority INTEGER NOT NULL, time_velocity TEXT NOT NULL, ttl_days INTEGER,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active', rejected_at TEXT, reject_reason TEXT,
  route TEXT
);
CREATE TABLE memory_tags (
  memory_id TEXT NOT NULL, dimension_id TEXT NOT NULL,
  PRIMARY KEY (memory_id, dimension_id));
CREATE TABLE memory_sources (
  memory_id TEXT NOT NULL, source_ref TEXT NOT NULL, source_type TEXT NOT NULL);
CREATE TABLE memory_pages (
  memory_id TEXT NOT NULL, kind TEXT NOT NULL, ref_id TEXT NOT NULL,
  relation TEXT NOT NULL DEFAULT 'details', created_at TEXT NOT NULL,
  PRIMARY KEY (memory_id, kind, ref_id));
CREATE TABLE skill_nominations (
  nomination_id TEXT PRIMARY KEY, source_ref TEXT NOT NULL, chunk_id TEXT,
  content_hash TEXT, status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL, content_excerpt TEXT);
"""
SKILLS_SCHEMA = """
CREATE TABLE skill_candidates (
  candidate_id INTEGER PRIMARY KEY AUTOINCREMENT,
  memory_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
  reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
"""
WIKI_SCHEMA = """
CREATE TABLE wiki_pages (
  page_id TEXT PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL,
  category TEXT, status TEXT DEFAULT 'active', derived_from TEXT);
"""


def _mkdb(tmp_path: Path) -> Path:
    """造 memory.db + skills.db + wiki.db，返回 memory.db 路径。"""
    mem = tmp_path / "memory.db"
    conn = sqlite3.connect(mem)
    conn.executescript(MEM_SCHEMA)
    skills = tmp_path / "skills.db"
    skills_conn = sqlite3.connect(skills)
    skills_conn.executescript(SKILLS_SCHEMA)
    wiki = tmp_path / "wiki.db"
    wiki_conn = sqlite3.connect(wiki)
    wiki_conn.executescript(WIKI_SCHEMA)
    return mem


def _mem(conn, mid, *, route="memory", status="active", tags=(), created="2026-01-01T00:00:00Z"):
    conn.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity,"
        " created_at, updated_at, status, route) VALUES (?,?,?,?,?,?,?,?,?)",
        (mid, f"content-{mid}", "fact", 50, "normal", created, created, status, route),
    )
    for d in tags:
        conn.execute(
            "INSERT INTO memory_tags (memory_id, dimension_id) VALUES (?,?)", (mid, d)
        )


def _seed_full(conn) -> None:
    """标准数据集（判据并集 5 条：m1/m2 A∩B、m3 B、m4 A、m7 A 但已 rejected）。"""
    _mem(conn, "m1", route="skill_candidate", tags=["tech_stack"])
    _mem(conn, "m2", route="wiki_candidate", tags=["environment"])
    _mem(conn, "m3", route="memory", tags=["tech_stack"])
    _mem(conn, "m4", route="skill", tags=["identity"])
    _mem(conn, "m5", route="memory", tags=["identity"])   # 保留
    _mem(conn, "m6", route="memory")                      # 保留（无 tags）
    _mem(conn, "m7", route="skill", status="rejected",
         tags=[])                                          # 命中 A 但已 rejected
    # 旁表
    conn.execute(
        "INSERT INTO memory_sources (memory_id, source_ref, source_type)"
        " VALUES ('m3', 'src-m3', 'session')"
    )
    conn.execute(
        "INSERT INTO skill_nominations (nomination_id, source_ref, content_hash,"
        " created_at) VALUES ('nom-1', 'm4', 'h1', '2026-01-01T00:00:00Z')"
    )  # source_ref 直配 memory_id（routing.py 回退口径）
    conn.execute(
        "INSERT INTO skill_nominations (nomination_id, source_ref, content_hash,"
        " created_at) VALUES ('nom-2', 'src-m3', 'h2', '2026-01-01T00:00:00Z')"
    )  # source_ref 经 memory_sources 匹配
    conn.execute(
        "INSERT INTO memory_pages (memory_id, kind, ref_id, created_at)"
        " VALUES ('m1', 'wiki', 'page-x', '2026-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO memory_pages (memory_id, kind, ref_id, created_at)"
        " VALUES ('m5', 'skill', 'skill-1', '2026-01-01T00:00:00Z')"
    )


def _skills_row(mem_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(mem_path.parent / "skills.db")


def _wiki_row(mem_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(mem_path.parent / "wiki.db")


# ---------- 1. dry-run 不写库 ----------

def test_dry_run_no_write(tmp_path, capsys):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    conn.commit()
    conn.close()

    rc = mod.main(["--db", str(mem)])
    assert rc == 0
    out = capsys.readouterr().out

    conn = sqlite3.connect(mem)
    rows = conn.execute(
        "SELECT memory_id, status, reject_reason FROM memories ORDER BY memory_id"
    ).fetchall()
    conn.close()
    assert rows == [
        ("m1", "active", None), ("m2", "active", None), ("m3", "active", None),
        ("m4", "active", None), ("m5", "active", None), ("m6", "active", None),
        ("m7", "rejected", None),
    ]
    assert "DRY-RUN" in out
    assert "并集" in out or "目标集" in out
    # dry-run 不产生备份文件
    assert not list(tmp_path.glob("*.json"))


# ---------- 2. apply：并集条数 + reject 字段 ----------

def test_apply_marks_union_count(tmp_path):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    # m7 改为 active：全部命中且未 rejected，标记数应等于并集 5
    conn.execute("UPDATE memories SET status='active' WHERE memory_id='m7'")
    conn.commit()
    backup = tmp_path / "backup.json"
    rc = mod.main(["--db", str(mem), "--apply", "--backup", str(backup)])
    assert rc == 0
    rows = conn.execute(
        "SELECT memory_id, status, reject_reason FROM memories ORDER BY memory_id"
    ).fetchall()
    conn.close()
    marked = {r[0] for r in rows if r[1] == "rejected"}
    assert marked == {"m1", "m2", "m3", "m4", "m7"}  # 并集 5，不是 4+3=7
    for mid in marked:
        row = next(r for r in rows if r[0] == mid)
        assert row[2] == "tech_content_not_person"
    assert ("m5", "active", None) in rows
    assert ("m6", "active", None) in rows


def test_apply_skips_already_rejected(tmp_path):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    conn.commit()
    backup = tmp_path / "backup.json"
    rc = mod.main(["--db", str(mem), "--apply", "--backup", str(backup)])
    assert rc == 0
    row = conn.execute(
        "SELECT status, reject_reason FROM memories WHERE memory_id='m7'"
    ).fetchone()
    conn.close()
    assert row[0] == "rejected"  # 原本已 rejected，跳过不覆写
    assert row[1] in (None, "tech_content_not_person")  # 不覆写他人拒绝原因


# ---------- 3. 备份文件 ----------

def test_backup_created_readable(tmp_path):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    conn.commit()
    conn.close()
    backup = tmp_path / "backup.json"
    rc = mod.main(["--db", str(mem), "--apply", "--backup", str(backup)])
    assert rc == 0
    data = json.loads(backup.read_text(encoding="utf-8"))
    assert len(data["memories"]) == 5
    item = next(m for m in data["memories"] if m["memory_id"] == "m1")
    assert item["route"] == "skill_candidate"
    assert "tech_stack" in item["tags"]
    assert item["content"].startswith("content-m1")
    assert item["created_at"] == "2026-01-01T00:00:00Z"
    # 保留项不在备份里
    assert {m["memory_id"] for m in data["memories"]} == {"m1", "m2", "m3", "m4", "m7"}


def test_backup_refuses_overwrite(tmp_path):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    conn.commit()
    conn.close()
    backup = tmp_path / "backup.json"
    backup.write_text('{"old": true}', encoding="utf-8")
    with pytest.raises(SystemExit):
        mod.main(["--db", str(mem), "--apply", "--backup", str(backup)])
    assert json.loads(backup.read_text(encoding="utf-8")) == {"old": True}


# ---------- 4. 旁表对账 ----------

def test_orphan_report_counts(tmp_path):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    conn.commit()
    ro = sqlite3.connect(f"{mem.as_uri()}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    try:
        targets = mod.compute_targets(ro)
        assert len(targets["ids"]) == 5  # 并集
        orphans = mod.orphan_report(
            ro, mem.parent / "skills.db", mem.parent / "wiki.db", targets["ids"]
        )
    finally:
        ro.close()
    conn.close()

    assert orphans["skill_candidates"]["available"] is True
    assert orphans["skill_candidates"]["orphan_rows"] == 0  # skills.db 还没造孤儿行
    assert orphans["skill_nominations"]["total"] == 2
    assert orphans["skill_nominations"]["match_via_memory_id"] == 1
    assert orphans["skill_nominations"]["match_via_source_ref"] == 1
    assert orphans["memory_pages"]["total"] == 1
    assert orphans["memory_pages"]["by_kind"] == {"wiki": 1}
    assert orphans["wiki_pages"]["referenced_pages"] == 0  # wiki.db 未造 page-x


def test_orphan_report_with_skills_wiki_orphans(tmp_path):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    conn.commit()
    # skills.db 造孤儿候选行；wiki.db 造 page-x
    sc = _skills_row(mem)
    sc.execute(
        "INSERT INTO skill_candidates (memory_id, name, status, created_at, updated_at)"
        " VALUES ('m1', 'exp-skill', 'pending', '2026-01-01T00:00:00Z',"
        " '2026-01-01T00:00:00Z')"
    )
    sc.commit()
    sc.close()
    wiki = _wiki_row(mem)
    wiki.execute(
        "INSERT INTO wiki_pages (page_id, title, content, status)"
        " VALUES ('page-x', '页', '正文', 'active')"
    )
    wiki.commit()
    wiki.close()

    ro = sqlite3.connect(f"{mem.as_uri()}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    try:
        targets = mod.compute_targets(ro)
        orphans = mod.orphan_report(
            ro, mem.parent / "skills.db", mem.parent / "wiki.db", targets["ids"]
        )
    finally:
        ro.close()
    conn.close()

    assert orphans["skill_candidates"]["orphan_rows"] == 1
    assert orphans["wiki_pages"]["referenced_pages"] == 1


def test_dry_run_reports_orphans(tmp_path, capsys):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    conn.commit()
    sc = _skills_row(mem)
    sc.execute(
        "INSERT INTO skill_candidates (memory_id, name, status, created_at, updated_at)"
        " VALUES ('m1', 'exp-skill', 'pending', '2026-01-01T00:00:00Z',"
        " '2026-01-01T00:00:00Z')"
    )
    sc.commit()
    sc.close()
    conn.close()

    rc = mod.main(["--db", str(mem)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "skill_candidates" in out
    assert "skill_nominations" in out
    assert "memory_pages" in out
    assert "wiki_pages" in out


# ---------- 5. 交集去重（并集而非简单相加） ----------

def test_union_dedup_not_sum(tmp_path):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    conn.commit()
    ro = sqlite3.connect(f"{mem.as_uri()}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    try:
        t = mod.compute_targets(ro)
    finally:
        ro.close()
    conn.close()
    # A=4（m1,m2,m4,m7）、B=3（m1,m2,m3）、交集=2 → 并集 5，不是 7
    assert len(t["set_a"]) == 4
    assert len(t["set_b"]) == 3
    assert len(t["intersection"]) == 2
    assert len(t["set_a"]) + len(t["set_b"]) - len(t["intersection"]) == 5
    assert t["total_full"] == 5
    assert t["by_route"]["skill_candidate"] == 1
    assert t["by_route"]["wiki_candidate"] == 1
    assert t["by_route"]["skill"] == 2
    assert t["by_route"]["memory"] == 1  # m3：route=memory 但命中维度 B
    assert t["by_dim"]["tech_stack"] == 2  # m1 + m3
    assert t["by_dim"]["environment"] == 1  # m2


# ---------- 6. --limit ----------

def test_limit(tmp_path):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    conn.execute("UPDATE memories SET status='active' WHERE memory_id='m7'")
    conn.commit()
    backup = tmp_path / "backup.json"
    rc = mod.main(["--db", str(mem), "--apply", "--backup", str(backup), "--limit", "2"])
    assert rc == 0
    rows = conn.execute(
        "SELECT memory_id FROM memories WHERE status='rejected' ORDER BY memory_id"
    ).fetchall()
    conn.close()
    assert [r[0] for r in rows] == ["m1", "m2"]  # 确定性顺序前 2 条


# ---------- 7. --purge-orphans ----------

def test_purge_orphans_keeps_wiki_content(tmp_path):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    conn.commit()
    sc = _skills_row(mem)
    sc.execute(
        "INSERT INTO skill_candidates (memory_id, name, status, created_at, updated_at)"
        " VALUES ('m1', 'exp-skill', 'pending', '2026-01-01T00:00:00Z',"
        " '2026-01-01T00:00:00Z')"
    )
    sc.commit()
    sc.close()
    wiki = _wiki_row(mem)
    wiki.execute(
        "INSERT INTO wiki_pages (page_id, title, content, status)"
        " VALUES ('page-x', '页', '正文', 'active')"
    )
    wiki.commit()
    wiki.close()
    conn.close()

    backup = tmp_path / "backup.json"
    rc = mod.main(
        ["--db", str(mem), "--apply", "--backup", str(backup), "--purge-orphans"]
    )
    assert rc == 0

    conn = sqlite3.connect(mem)
    assert conn.execute("SELECT COUNT(*) FROM skill_nominations").fetchone()[0] == 0
    # 指向目标记忆的指针行已删；m5（非目标）的行保留
    assert conn.execute(
        "SELECT COUNT(*) FROM memory_pages WHERE memory_id IN ('m1','m2','m3','m4','m7')"
    ).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM memory_pages").fetchone()[0] == 1
    conn.close()
    sc = _skills_row(mem)
    assert sc.execute("SELECT COUNT(*) FROM skill_candidates").fetchone()[0] == 0
    sc.close()
    # wiki 页正文是原件：不删
    wiki = _wiki_row(mem)
    assert wiki.execute("SELECT content FROM wiki_pages WHERE page_id='page-x'").fetchone()[0] == "正文"
    wiki.close()
    # 备份含 orphan_rows 回退锚点
    data = json.loads(backup.read_text(encoding="utf-8"))
    assert "orphan_rows" in data


# ---------- 8/9. fail-closed ----------

def test_no_db_arg_fails(tmp_path, monkeypatch):
    monkeypatch.delenv(mod.DB_ENV_VAR, raising=False)
    with pytest.raises(SystemExit):
        mod.main(["--apply"])


def test_apply_without_backup_refuses(tmp_path):
    mem = _mkdb(tmp_path)
    conn = sqlite3.connect(mem)
    _seed_full(conn)
    conn.commit()
    conn.close()
    rc = mod.main(["--db", str(mem), "--apply"])
    assert rc == 2
    conn = sqlite3.connect(mem)
    assert conn.execute("SELECT COUNT(*) FROM memories WHERE status='rejected'").fetchone()[0] == 1
    conn.close()  # 只有 m7 原本 rejected，未新增
