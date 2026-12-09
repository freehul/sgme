"""refine_gap_repair.py（T-501）单文件补提炼状态修复脚本测试。

被测脚本：scripts/refine_gap_repair.py
核心约束（四道闸 + 一前提）：
  G1 来源闸：memory_sources 中该 file_id 来源数必须为 0（兼容冒号 / 裸 UUID / 下划线三种分隔符）
  G2 缓存闸：refine.chunk_cache_store_empty 必须为 False（空结果不入缓存，重跑才真调模型）
  G3 自动化闸：raw frontmatter 不得带 metadata.background_automation=true（否则 refine.py:737 再次跳过）
  G4 状态闸：只接受 status in (refined, error)；必须显式给 file_id（禁止全量批量）
  P  前提：该 file_id 不得有 status='running' 的 refine_run

默认 dry-run 不写库；--apply 才写，并追加 JSONL 审计。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import refine_gap_repair as rg  # noqa: E402


# ── 夹具 ──────────────────────────────────────────────────────────────


def _mk(tmp_path: Path):
    """建最小 session.db / memory.db 与 raw 目录。"""
    raw = tmp_path / "raw"
    raw.mkdir()

    sconn = sqlite3.connect(tmp_path / "session.db")
    sconn.row_factory = sqlite3.Row
    sconn.execute(
        """
        CREATE TABLE raw_files (
            file_id TEXT PRIMARY KEY, path TEXT, session_key TEXT, agent_id TEXT,
            started_at TEXT, ended_at TEXT, refined_at TEXT, last_refined_seq INTEGER,
            status TEXT, size INTEGER, content_hash TEXT, agent_model TEXT,
            fail_count INTEGER DEFAULT 0, last_error TEXT, segment_starts TEXT
        )
        """
    )

    mconn = sqlite3.connect(tmp_path / "memory.db")
    mconn.row_factory = sqlite3.Row
    mconn.execute(
        "CREATE TABLE memory_sources (memory_id TEXT, source_ref TEXT, source_type TEXT)"
    )
    mconn.execute(
        "CREATE TABLE refine_runs (run_id TEXT, file_id TEXT, status TEXT, "
        "started_at TEXT, memories_count INTEGER)"
    )
    return sconn, mconn, raw


def _add_file(sconn, fid: str, *, status="refined", seq=80, fail=0, last_error=None, path=None):
    sconn.execute(
        "INSERT INTO raw_files (file_id, path, session_key, status, last_refined_seq, "
        "fail_count, last_error, refined_at) VALUES (?,?,?,?,?,?,?,?)",
        (fid, str(path) if path else None, "sk", status, seq, fail, last_error,
         "2026-12-08T17:35:00Z" if status == "refined" else None),
    )
    sconn.commit()


def _write_md(raw: Path, fid: str, *, background_automation: bool = False) -> Path:
    body = (
        "---\n"
        "format_version: 1\n"
        f"file_id: {fid}\n"
        "session_key: sk\n"
        "metadata:\n"
        f"  background_automation: {'true' if background_automation else 'false'}\n"
        "---\n"
        "# 2026-12-07T00:00:00Z user\n"
        "这条会话里有明确事实：用户决定把批扫间隔从 10 分钟改成 30 分钟。\n"
    )
    p = raw / f"{fid}.md"
    p.write_text(body, encoding="utf-8")
    return p


def _cfg(store_empty: bool = False) -> dict:
    return {"refine": {"chunk_cache_store_empty": store_empty}}


def _audit(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ── 1. dry-run 不写库 ───────────────────────────────────────────────


def test_dry_run_does_not_write(tmp_path):
    sconn, mconn, raw = _mk(tmp_path)
    fid = "aaaaaaaa-1111-2222-3333-444444444444"
    _write_md(raw, fid)
    _add_file(sconn, fid)

    decisions = rg.plan(sconn, mconn, [fid], _cfg(), raw, apply=False)

    assert decisions[0]["ok"] is True
    row = sconn.execute("SELECT status, last_refined_seq FROM raw_files WHERE file_id=?", (fid,)).fetchone()
    assert row["status"] == "refined"
    assert row["last_refined_seq"] == 80


# ── 2. apply 重置四字段 ─────────────────────────────────────────────


def test_apply_resets_state(tmp_path):
    sconn, mconn, raw = _mk(tmp_path)
    fid = "bbbbbbbb-1111-2222-3333-444444444444"
    _write_md(raw, fid)
    _add_file(sconn, fid, status="error", seq=80, fail=5, last_error="L1 分块失败")

    audit = tmp_path / "audit.jsonl"
    rg.plan(sconn, mconn, [fid], _cfg(), raw, apply=True, audit_path=audit)

    row = sconn.execute("SELECT * FROM raw_files WHERE file_id=?", (fid,)).fetchone()
    assert row["status"] == "new"
    assert row["last_refined_seq"] == 0          # 否则 refine.py:745 无增量直接收敛
    assert row["fail_count"] == 0                # 否则再失败立即回 error
    assert row["last_error"] is None
    assert row["refined_at"] is None


# ── 3. G1 来源闸：三种分隔符都要拦住 ─────────────────────────────────


@pytest.mark.parametrize("ref", [
    "cccccccc-1111-2222-3333-444444444444:0",   # 冒号前缀
    "cccccccc-1111-2222-3333-444444444444",     # 裸 UUID
    "cccccccc-1111-2222-3333-444444444444_2",   # 下划线旧格式
])
def test_g1_rejects_when_sources_exist(tmp_path, ref):
    sconn, mconn, raw = _mk(tmp_path)
    fid = "cccccccc-1111-2222-3333-444444444444"
    _write_md(raw, fid)
    _add_file(sconn, fid)
    mconn.execute("INSERT INTO memory_sources VALUES ('m1', ?, 'session')", (ref,))
    mconn.commit()

    decisions = rg.plan(sconn, mconn, [fid], _cfg(), raw, apply=True,
                        audit_path=tmp_path / "audit.jsonl")

    assert decisions[0]["ok"] is False
    assert decisions[0]["gate"] == "G1"
    row = sconn.execute("SELECT status FROM raw_files WHERE file_id=?", (fid,)).fetchone()
    assert row["status"] == "refined", "被闸门拒绝时不得改状态"


# ── 4. G2 缓存闸 ────────────────────────────────────────────────────


def test_g2_rejects_when_store_empty_enabled(tmp_path):
    sconn, mconn, raw = _mk(tmp_path)
    fid = "dddddddd-1111-2222-3333-444444444444"
    _write_md(raw, fid)
    _add_file(sconn, fid)

    decisions = rg.plan(sconn, mconn, [fid], _cfg(store_empty=True), raw, apply=True,
                        audit_path=tmp_path / "audit.jsonl")

    assert decisions[0]["ok"] is False
    assert decisions[0]["gate"] == "G2"


# ── 5. G3 自动化闸 ──────────────────────────────────────────────────


def test_g3_rejects_background_automation(tmp_path):
    sconn, mconn, raw = _mk(tmp_path)
    fid = "eeeeeeee-1111-2222-3333-444444444444"
    _write_md(raw, fid, background_automation=True)
    _add_file(sconn, fid)

    decisions = rg.plan(sconn, mconn, [fid], _cfg(), raw, apply=True,
                        audit_path=tmp_path / "audit.jsonl")

    assert decisions[0]["ok"] is False
    assert decisions[0]["gate"] == "G3"


# ── 6. G4 状态闸 ────────────────────────────────────────────────────


def test_g4_rejects_archived(tmp_path):
    sconn, mconn, raw = _mk(tmp_path)
    fid = "ffffffff-1111-2222-3333-444444444444"
    _write_md(raw, fid)
    _add_file(sconn, fid, status="archived")

    decisions = rg.plan(sconn, mconn, [fid], _cfg(), raw, apply=True,
                        audit_path=tmp_path / "audit.jsonl")

    assert decisions[0]["ok"] is False
    assert decisions[0]["gate"] == "G4"


def test_requires_explicit_file_id(tmp_path):
    """不传 file_id 时拒绝执行，禁止全量批量。"""
    sconn, mconn, raw = _mk(tmp_path)
    with pytest.raises(ValueError):
        rg.plan(sconn, mconn, [], _cfg(), raw, apply=True,
                audit_path=tmp_path / "audit.jsonl")


# ── 7. 悬挂 running 前提 ────────────────────────────────────────────


def test_rejects_when_running_run_exists(tmp_path):
    sconn, mconn, raw = _mk(tmp_path)
    fid = "11111111-2222-3333-4444-555555555555"
    _write_md(raw, fid)
    _add_file(sconn, fid)
    mconn.execute("INSERT INTO refine_runs VALUES ('r1', ?, 'running', '2026-12-09T00:00:00Z', 0)", (fid,))
    mconn.commit()

    decisions = rg.plan(sconn, mconn, [fid], _cfg(), raw, apply=True,
                        audit_path=tmp_path / "audit.jsonl")

    assert decisions[0]["ok"] is False
    assert decisions[0]["gate"] == "P"


# ── 8. 审计 JSONL ──────────────────────────────────────────────────


def test_audit_jsonl_appended(tmp_path):
    sconn, mconn, raw = _mk(tmp_path)
    fid = "22222222-3333-4444-5555-666666666666"
    _write_md(raw, fid)
    _add_file(sconn, fid)
    audit = tmp_path / "audit.jsonl"

    rg.plan(sconn, mconn, [fid], _cfg(), raw, apply=True, audit_path=audit)
    rg.plan(sconn, mconn, [fid], _cfg(), raw, apply=True, audit_path=audit)  # 第二次会被 G4 拦

    rows = _audit(audit)
    assert len(rows) == 2
    assert rows[0]["file_id"] == fid
    assert rows[0]["before"]["status"] == "refined"
    assert rows[0]["action"] == "reset_to_new"
    assert rows[1]["action"] == "rejected"


# ── 9. 原件缺失 ────────────────────────────────────────────────────


def test_missing_raw_file_rejected(tmp_path):
    sconn, mconn, raw = _mk(tmp_path)
    fid = "33333333-4444-5555-6666-777777777777"
    _add_file(sconn, fid)  # 不写 md

    decisions = rg.plan(sconn, mconn, [fid], _cfg(), raw, apply=True,
                        audit_path=tmp_path / "audit.jsonl")

    assert decisions[0]["ok"] is False
    assert decisions[0]["gate"] == "G0"


# ── 10. 不存在的 file_id ───────────────────────────────────────────


def test_unknown_file_id_rejected(tmp_path):
    sconn, mconn, raw = _mk(tmp_path)
    decisions = rg.plan(sconn, mconn, ["99999999-0000-0000-0000-000000000000"], _cfg(), raw,
                        apply=True, audit_path=tmp_path / "audit.jsonl")
    assert decisions[0]["ok"] is False
    assert decisions[0]["gate"] == "G0"
