# -*- coding: utf-8 -*-
"""scripts/backfill_2_1.py 回填编排脚本测试（T2）。

fixture 用 T1 的 init_db 建库后手工插 5 页：
- 2 页有来源（source_url / source_file）→ 合成 references 型 origin_json；
- 2 页无来源（其一 ingested_at 缺失 → occurred_at 回退 updated_at 进 warning）；
- 1 页已回填（time_kind + origin_json 均非空）→ 幂等谓词排除，永不改动。

覆盖：
1. dry-run：报 4 条待回填 + 零写入（wiki_pages 各列原样）；
2. --apply：缺口补齐、已回填页不动、备份文件生成、重跑变更 0；
3. skills 委托断言（monkeypatch 被委托函数验证**被调用**而非复制逻辑）；
4. 连接监视：全程未打开 memory.db（memory 硬排除）；
5. 护栏：SGME_HOME 目录拒绝；--wiki-only/--skills-only 互斥。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from scripts import backfill_2_1
from scripts import init_db
from scripts import skills_backfill_raw_md as sbr
from scripts import wiki_backfill_2_1 as wb

_TS_INGESTED_A = "2026-11-20T10:00:00Z"
_TS_INGESTED_B = "2026-11-21T09:00:00Z"
_TS_UPDATED_FALLBACK = "2026-11-22T08:00:00Z"


def _wiki_conn(target: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(target / "wiki.db"))
    conn.row_factory = sqlite3.Row
    return conn


def _fetch_page(target: Path, page_id: str) -> dict:
    """读取单页回填相关列（独立连接，避免连接复用干扰断言）。"""
    conn = _wiki_conn(target)
    try:
        row = conn.execute(
            "SELECT page_id, source_url, source_file, ingested_at, updated_at, "
            "origin_json, occurred_at, time_kind FROM wiki_pages WHERE page_id=?",
            (page_id,),
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


@pytest.fixture()
def sgme_home(tmp_path: Path) -> Path:
    """用 T1 init_db 建库 → 手工插 5 页（2 有来源 / 2 无来源 / 1 已回填）。"""
    target = tmp_path / "sgme-home"
    assert init_db.main([str(target)]) == 0

    conn = _wiki_conn(target)
    try:
        rows = [
            # ① 有来源（url）
            ("p-src-url", "https://docs.example.com/page-a", None,
             _TS_INGESTED_A, _TS_INGESTED_A),
            # ② 有来源（file）
            ("p-src-file", None, "raw/manual-b.md",
             _TS_INGESTED_B, _TS_INGESTED_B),
            # ③ 无来源、时间齐备 → origin_json 留 NULL 标 legacy
            ("p-legacy-1", None, None, _TS_INGESTED_A, _TS_INGESTED_A),
            # ④ 无来源且 ingested_at 缺失 → occurred_at 回退 updated_at（warning）
            ("p-legacy-2", None, None, None, _TS_UPDATED_FALLBACK),
        ]
        for pid, url, file_, ingested, updated in rows:
            conn.execute(
                "INSERT INTO wiki_pages (page_id, title, content, source_url, "
                "source_file, ingested_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (pid, f"标题 {pid}", f"正文 {pid}", url, file_, ingested, updated),
            )
        # ⑤ 已回填页（谓词双非空 → 永不触碰）
        conn.execute(
            "INSERT INTO wiki_pages (page_id, title, content, ingested_at, "
            "updated_at, origin_json, occurred_at, time_kind) "
            "VALUES ('p-done','已回填','正文',?,?,?,?,'stated')",
            (_TS_INGESTED_A, _TS_INGESTED_A,
             json.dumps({"session_ids": ["s1"], "references": []}),
             "2026-11-01T00:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()
    return target


# ---------- 1. dry-run：报 4 条 + 零写入 ----------


def test_dry_run_reports_four_and_zero_writes(sgme_home: Path, capsys):
    rc = backfill_2_1.main([str(sgme_home)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "待回填页: 4" in out
    assert "零写入" in out
    # warning 清单：p-legacy-2（ingested_at 缺失 → 回退 updated_at）
    assert "p-legacy-2" in out and "回退" in out

    # 零写入：五页各列原样
    for pid in ("p-src-url", "p-src-file", "p-legacy-1", "p-legacy-2", "p-done"):
        page = _fetch_page(sgme_home, pid)
        assert page["origin_json"] is None or pid == "p-done", f"{pid} dry-run 不得写 origin_json"
        assert page["time_kind"] in (None, "stated"), f"{pid} dry-run 不得写 time_kind"
    assert _fetch_page(sgme_home, "p-done")["time_kind"] == "stated"


def test_dry_run_origin_format_matches_operations_synth_refs(sgme_home: Path, capsys):
    """dry-run 规划里合成的 origin_json 逐字段对齐 operations/wiki._synth_refs。"""
    rc = backfill_2_1.main([str(sgme_home), "--wiki-only"])
    assert rc == 0
    conn = _wiki_conn(sgme_home)
    try:
        plan = wb.plan_wiki_backfill(conn)
    finally:
        conn.close()
    by_id = {p["page_id"]: p for p in plan["pages"]}
    rec = json.loads(by_id["p-src-url"]["origin_json"])
    # 结构对齐 wiki_dao._build_origin_record：{"session_ids": [], "references": [...]}
    assert rec["session_ids"] == []
    # 引用条目对齐 operations/wiki._synth_refs：{"type": "url", "value": ..., "ts": ...}
    assert rec["references"] == [
        {"type": "url", "value": "https://docs.example.com/page-a", "ts": _TS_INGESTED_A}
    ]
    rec_f = json.loads(by_id["p-src-file"]["origin_json"])
    assert rec_f["references"][0]["type"] == "file"
    assert rec_f["references"][0]["value"] == "raw/manual-b.md"


# ---------- 2. --apply：补齐 + 已回填页不动 + 备份 + 幂等 ----------


def test_apply_backfills_gaps_and_keeps_done_page(sgme_home: Path, capsys):
    rc = backfill_2_1.main([str(sgme_home), "--apply"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "更新 4 行" in out
    assert "p-legacy-2" in out  # warning 清单在 apply 前也打印

    # 有来源页：合成 origin_json + time_kind='ingested' + occurred_at=ingested_at
    page = _fetch_page(sgme_home, "p-src-url")
    rec = json.loads(page["origin_json"])
    assert rec["references"][0] == {
        "type": "url", "value": "https://docs.example.com/page-a", "ts": _TS_INGESTED_A,
    }
    assert page["time_kind"] == "ingested"
    assert page["occurred_at"] == _TS_INGESTED_A

    page = _fetch_page(sgme_home, "p-src-file")
    assert json.loads(page["origin_json"])["references"][0]["type"] == "file"
    assert page["time_kind"] == "ingested"
    assert page["occurred_at"] == _TS_INGESTED_B

    # 无来源页：origin_json 留 NULL（legacy），时间列补齐，绝不编造出处
    page = _fetch_page(sgme_home, "p-legacy-1")
    assert page["origin_json"] is None
    assert page["time_kind"] == "ingested"
    assert page["occurred_at"] == _TS_INGESTED_A

    # ingested_at 缺失页：occurred_at 回退 updated_at（主理人拍板口径）
    page = _fetch_page(sgme_home, "p-legacy-2")
    assert page["origin_json"] is None
    assert page["time_kind"] == "ingested"
    assert page["occurred_at"] == _TS_UPDATED_FALLBACK

    # 已回填页：一个字节都不动
    page = _fetch_page(sgme_home, "p-done")
    assert page["time_kind"] == "stated"
    assert page["occurred_at"] == "2026-11-01T00:00:00Z"
    assert json.loads(page["origin_json"]) == {"session_ids": ["s1"], "references": []}

    # --apply 前自动备份：wiki.db.bak-<时间戳> 存在
    baks = list(sgme_home.glob("wiki.db.bak-*"))
    assert len(baks) == 1


def test_apply_is_idempotent_on_rerun(sgme_home: Path, capsys):
    """重跑 --apply：谓词全不命中 → 更新 0 行、退出码 0。"""
    assert backfill_2_1.main([str(sgme_home), "--apply"]) == 0
    rc = backfill_2_1.main([str(sgme_home), "--apply"])
    assert rc == 0
    assert "更新 0 行" in capsys.readouterr().out


def test_apply_rollback_on_failure(sgme_home: Path):
    """单事务原子性：写入中途炸 → 整体 ROLLBACK，wiki_pages 无半回填状态。

    手工复演 apply_wiki_backfill 的事务骨架（BEGIN → 首行抛异常 → rollback），
    验证 catch-rollback 语义；随后用真实现确认正常路径可用。
    """
    def failing_update_apply(conn, plan):
        conn.execute("BEGIN")
        try:
            for page in plan["pages"]:
                if page["page_id"] == "p-src-url":
                    raise RuntimeError("boom on first row")
                conn.execute(
                    "UPDATE wiki_pages SET time_kind='ingested' WHERE page_id=?",
                    (page["page_id"],),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    conn = _wiki_conn(sgme_home)
    try:
        plan = wb.plan_wiki_backfill(conn)
        with pytest.raises(RuntimeError):
            failing_update_apply(conn, plan)
        # ROLLBACK 生效：所有行 time_kind 仍为 NULL
        n = conn.execute(
            "SELECT COUNT(*) FROM wiki_pages WHERE time_kind IS NOT NULL"
        ).fetchone()[0]
        assert n == 1  # 只有 fixture 里已回填的 p-done
        plan = wb.plan_wiki_backfill(conn)
        assert plan["counts"]["total"] == 4
        # 正常路径仍然可用（真实现未被破坏）
        result = wb.apply_wiki_backfill(conn, plan)
        assert result["updated"] == 4
    finally:
        conn.close()


# ---------- 3. skills 委托断言（被调用，而非复制逻辑） ----------


def test_skills_delegation_is_called_not_copied(sgme_home: Path, monkeypatch, capsys):
    """monkeypatch 被委托函数：dry-run 与 --apply 都走 skills_backfill_raw_md 的实现。"""
    calls: list[str] = []
    real_build = sbr.build_report
    real_apply = sbr.apply_backfill

    def spy_build(db_path, *, apply=False):
        calls.append(f"build_report:{apply}")
        return real_build(db_path, apply=apply)

    def spy_apply(db_path, report):
        calls.append("apply_backfill")
        return real_apply(db_path, report)

    monkeypatch.setattr(backfill_2_1, "build_report", spy_build)
    monkeypatch.setattr(backfill_2_1, "apply_backfill", spy_apply)

    rc = backfill_2_1.main([str(sgme_home), "--skills-only"])
    assert rc == 0
    assert calls == ["build_report:False"]

    rc = backfill_2_1.main([str(sgme_home), "--skills-only", "--apply"])
    assert rc == 0
    assert calls == ["build_report:False", "build_report:True", "apply_backfill"]
    assert "委托 skills_backfill_raw_md" in capsys.readouterr().out


def test_skills_scope_on_fresh_db_reports_zero(sgme_home: Path, capsys):
    """全新库 skills 表空 → 委托实现报 0 行、退出码 0（真实现未被 mock 的冒烟）。"""
    rc = backfill_2_1.main([str(sgme_home), "--skills-only"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "总行数: 0" in out


# ---------- 4. memory 硬排除：连接监视 ----------


def test_never_opens_memory_db(sgme_home: Path, monkeypatch):
    """monkeypatch sqlite3.connect：dry-run 与 --apply 全程未打开 memory.db。"""
    real_connect = sqlite3.connect
    opened: list[str] = []

    def spy(path, *a, **k):
        opened.append(str(path))
        return real_connect(path, *a, **k)

    monkeypatch.setattr(sqlite3, "connect", spy)

    assert backfill_2_1.main([str(sgme_home), "--wiki-only"]) == 0
    assert backfill_2_1.main([str(sgme_home), "--wiki-only", "--apply"]) == 0
    # 默认双范围（含 skills 委托）也不许碰 memory.db
    assert backfill_2_1.main([str(sgme_home), "--apply"]) == 0

    offenders = [p for p in opened if Path(p).name == "memory.db"]
    assert offenders == [], f"回填脚本打开了 memory.db: {offenders}"
    # 打开过的应是 wiki.db / skills.db（sanity：监视真的在工作）
    names = {Path(p).name for p in opened}
    assert "wiki.db" in names and "skills.db" in names


# ---------- 5. 护栏 ----------


def test_sgme_home_target_rejected(sgme_home: Path, tmp_path: Path, monkeypatch, capsys):
    """目标目录 == $SGME_HOME → 拒绝 exit 2（与 init_db 同一护栏实现）。"""
    monkeypatch.setenv("SGME_HOME", str(sgme_home))
    rc = backfill_2_1.main([str(sgme_home)])
    assert rc == 2
    assert "SGME_HOME" in capsys.readouterr().err


def test_missing_wiki_db_rejected(tmp_path: Path):
    """wiki.db 不存在 → exit 2（目标目录不是 2.1.0 布局）。"""
    (tmp_path / "empty").mkdir()
    assert backfill_2_1.main([str(tmp_path / "empty"), "--wiki-only"]) == 2


def test_wiki_and_skills_only_are_mutually_exclusive(sgme_home: Path):
    """--wiki-only 与 --skills-only 同时给 → argparse 用法错误（SystemExit）。"""
    with pytest.raises(SystemExit) as exc:
        backfill_2_1.main([str(sgme_home), "--wiki-only", "--skills-only"])
    assert exc.value.code == 2
