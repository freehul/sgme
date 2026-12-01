"""tests/test_append_segment_idempotent.py：T-459 append 分段幂等。

背景（2026-12-02 对账 T-459）：首段同参重试已幂等（``raw_files.started_at`` 比对
+ ``(session_key, started_at)`` 唯一索引），但「同 session_key、新 started_at」的
追加段此前无条件写入——客户端/网络重试同一段（同 t2）会在 L0 文件里重复落消息块，
L2 提炼随之重复。

修复口径：``raw_files.segment_starts``（JSON 数组）记录每个**已落盘的追加段**
起时刻；append 前先查（首段仍看 ``started_at`` 列），命中即整段跳过——不写盘、
不重置 status、不重跑 FTS 索引，返回 ``idempotent=True``。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao, session_dao
from sgme.operations.append import append_l0
from sgme.raw import store as raw_store

# ---------- fixtures（与 test_operations_append 同口径） ----------

@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    rd = tmp_path / "raw"
    rd.mkdir()
    monkeypatch.setattr(sgme_config, "RAW_DIR", rd)
    monkeypatch.setattr(raw_store, "config", sgme_config)
    return rd


@pytest.fixture
def conns(tmp_path, cfg):
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    yield mem_conn, session_conn, wiki_conn
    for c in (mem_conn, session_conn, wiki_conn):
        try:
            db_mod.close(c)
        except Exception:  # noqa: BLE001, S110 —— 清理阶段不掩盖原始测试结果
            pass


# ---------- 工具 ----------

def _make_content(text: str, ts: str = "2026-08-04T10:00:00Z") -> str:
    return f"# {ts} user\n{text}\n"


def _append(conns, cfg, *, session_key="seg-sess", started_at, content):
    mem_conn, session_conn, _ = conns
    return append_l0(
        session_key=session_key,
        started_at=started_at,
        content=content,
        cfg=cfg,
        mem_conn=mem_conn,
        session_conn=session_conn,
    )


def _raw_text(res) -> str:
    return raw_store.file_path(res.data["file_id"]).read_text(encoding="utf-8")


def _row(conns, session_key="seg-sess") -> dict:
    _, session_conn, _ = conns
    cur = session_conn.execute(
        "SELECT * FROM raw_files WHERE session_key=?", (session_key,)
    )
    row = cur.fetchone()
    assert row is not None
    return dict(zip([d[0] for d in cur.description], row))


# ---------- 1. 同段重试不重复追加 ----------

def test_retry_same_appended_segment_is_idempotent(conns, cfg, raw_dir):
    """t1 建文件 → t2 追加 → 同 t2 重试：消息只落一份，返回 idempotent。"""
    first = _append(conns, cfg, started_at="2026-08-04T10:00:00Z",
                    content=_make_content("第一条消息", "2026-08-04T10:00:00Z"))
    second = _append(conns, cfg, started_at="2026-08-04T11:00:00Z",
                     content=_make_content("第二条消息", "2026-08-04T11:00:00Z"))
    assert second.ok is True
    assert second.data["appended"] is True

    retry = _append(conns, cfg, started_at="2026-08-04T11:00:00Z",
                    content=_make_content("第二条消息", "2026-08-04T11:00:00Z"))

    assert retry.ok is True
    assert retry.data["idempotent"] is True
    assert retry.data["file_id"] == first.data["file_id"]
    assert "appended" not in retry.data
    text = _raw_text(first)
    assert text.count("第二条消息") == 1, "同段重试不得再次追加消息块"
    assert text.count("第一条消息") == 1


# ---------- 2. 历史段重试同样命中（不只最近一段） ----------

def test_retry_older_segment_after_newer_segments(conns, cfg, raw_dir):
    """t2、t3 依次追加后重试 t2：t2 段不重复，t3 段原样保留。"""
    first = _append(conns, cfg, started_at="2026-08-04T10:00:00Z",
                    content=_make_content("第一条消息", "2026-08-04T10:00:00Z"))
    _append(conns, cfg, started_at="2026-08-04T11:00:00Z",
            content=_make_content("第二条消息", "2026-08-04T11:00:00Z"))
    _append(conns, cfg, started_at="2026-08-04T12:00:00Z",
            content=_make_content("第三条消息", "2026-08-04T12:00:00Z"))

    retry = _append(conns, cfg, started_at="2026-08-04T11:00:00Z",
                    content=_make_content("第二条消息", "2026-08-04T11:00:00Z"))

    assert retry.data["idempotent"] is True
    assert retry.data["file_id"] == first.data["file_id"]
    text = _raw_text(first)
    assert text.count("第二条消息") == 1
    assert text.count("第三条消息") == 1


# ---------- 3. 段起时刻落库 + 重试不改状态/不扩列表 ----------

def test_segment_starts_recorded_and_status_untouched_on_retry(conns, cfg, raw_dir):
    """追加段落 segment_starts；重试不重置 status（不重跑 FTS/提炼联动）。"""
    first = _append(conns, cfg, started_at="2026-08-04T10:00:00Z",
                    content=_make_content("第一条消息", "2026-08-04T10:00:00Z"))
    _append(conns, cfg, started_at="2026-08-04T11:00:00Z",
            content=_make_content("第二条消息", "2026-08-04T11:00:00Z"))
    _append(conns, cfg, started_at="2026-08-04T12:00:00Z",
            content=_make_content("第三条消息", "2026-08-04T12:00:00Z"))

    row = _row(conns)
    assert json.loads(row["segment_starts"]) == [
        "2026-08-04T11:00:00Z", "2026-08-04T12:00:00Z",
    ]

    # 模拟该文件已被提炼完成：重试同段不得把 status 打回 new
    _, session_conn, _ = conns
    session_dao.mark_status(session_conn, first.data["file_id"], status="refined")
    retry = _append(conns, cfg, started_at="2026-08-04T12:00:00Z",
                    content=_make_content("第三条消息", "2026-08-04T12:00:00Z"))
    assert retry.data["idempotent"] is True
    assert _row(conns)["status"] == "refined"
    assert json.loads(_row(conns)["segment_starts"]) == [
        "2026-08-04T11:00:00Z", "2026-08-04T12:00:00Z",
    ]


# ---------- 4. 迁移：老库补列、幂等可重跑 ----------

_OLD_RAW_FILES_DDL = """
CREATE TABLE raw_files (
  file_id TEXT PRIMARY KEY, path TEXT NOT NULL, session_key TEXT NOT NULL,
  agent_id TEXT, agent_model TEXT, started_at TEXT, ended_at TEXT, refined_at TEXT,
  last_refined_seq INTEGER, status TEXT NOT NULL DEFAULT 'new', size INTEGER,
  content_hash TEXT, fail_count INTEGER NOT NULL DEFAULT 0, last_error TEXT);
"""


def test_migration_adds_segment_starts_column_idempotent():
    """老库无 segment_starts → 迁移补列（存量行默认 '[]'），重复执行安全。"""
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(_OLD_RAW_FILES_DDL)
        conn.execute(
            "INSERT INTO raw_files (file_id, path, session_key, started_at) "
            "VALUES ('f1', 'raw/sessions/f1.md', 's1', '2026-08-04T10:00:00Z')"
        )
        conn.commit()

        db_mod._migrate_raw_files_segment_starts(conn)
        db_mod._migrate_raw_files_segment_starts(conn)  # 重跑必须无副作用

        cols = [r[1] for r in conn.execute("PRAGMA table_info(raw_files)").fetchall()]
        assert "segment_starts" in cols
        val = conn.execute(
            "SELECT segment_starts FROM raw_files WHERE file_id='f1'"
        ).fetchone()[0]
        assert val == "[]", f"存量行应回填空数组，实际 {val!r}"
    finally:
        conn.close()


def test_new_db_schema_has_segment_starts(conns):
    """新库（SESSION_DDL）直接带 segment_starts 列，默认空数组。"""
    _, session_conn, _ = conns
    cols = [r[1] for r in session_conn.execute("PRAGMA table_info(raw_files)").fetchall()]
    assert "segment_starts" in cols
