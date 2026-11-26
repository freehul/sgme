# -*- coding: utf-8 -*-
"""tests/test_refine_alerts.py：T-448 提炼失败告警盲区治理（四子项）。

验收口径（2026-11-26 登记条目）：
1. B1 ① 块级失败 → ``commit_with_chunk_queue`` 必发 ``anomaly_warn``
   （source=refine_block_failures）；零失败不发；
2. B2 ② 错误率快通道——近 1h runs error ≥5 或 drop_batch ≥1 → 心跳发
   ``refine_error_rate``；无失败不发（不再等 24h 水位超时）；
3. B4 ④ 队列积压——queue_depth ≥ refine.queue_alert_threshold（默认 20）→
   心跳发 ``refine_queue_backlog``；低于不发；
4. B3 ③ 日志双写——setup(output="both:<path>") 同时挂 stdout + 文件两个 handler。
"""
from __future__ import annotations

import logging
import sqlite3
from types import SimpleNamespace

import pytest

from sgme.engine import health as health_mod
from sgme.engine import pipeline
from sgme.engine.refine import RefineResult
from sgme.log import setup, _MANAGED_HANDLERS


def _mem_conn() -> sqlite3.Connection:
    """内存库：只建 signal_events（B1/B2/B4 的告警落点）。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    # 列结构与生产 signal_dao 一致（event_id/type/source/payload/ts/consumed_at）
    conn.execute(
        "CREATE TABLE signal_events ("
        " event_id TEXT PRIMARY KEY, type TEXT NOT NULL, source TEXT NOT NULL,"
        " payload TEXT NOT NULL, ts TEXT NOT NULL, consumed_at TEXT)"
    )
    return conn


def _signals(conn: sqlite3.Connection, source: str | None = None) -> list[dict]:
    if source:
        rows = conn.execute(
            "SELECT type, source, payload FROM signal_events WHERE source=? AND type='anomaly_warn'",
            (source,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT source, payload FROM signal_events").fetchall()
    return [dict(r) for r in rows]


# ---------- B1：块级失败告警 ----------


def _failed_result(file_id: str = "f1", failed: int = 3, total: int = 6) -> RefineResult:
    r = RefineResult(file_id=file_id, memories=[])
    r.status = "ok"
    r.failed_chunks = failed
    r.chunk_total = total
    return r


class TestB1BlockFailureAlert:
    def test_failed_chunks_publish_anomaly(self):
        """failed>0 → commit_with_chunk_queue 发 refine_block_failures。"""
        conn = _mem_conn()
        result = _failed_result(failed=3, total=6)
        cfg = {
            "refine": {"chunk_replay_enabled": False},
            "l2_extraction": {},
        }
        pipeline.commit_with_chunk_queue(result, conn, None, cfg)
        sigs = _signals(conn, "refine_block_failures")
        assert len(sigs) == 1, "块失败必须发一条 anomaly_warn"
        import json

        payload = json.loads(sigs[0]["payload"])
        assert payload["file_id"] == "f1"
        assert payload["failed_chunks"] == 3

    def test_zero_failed_no_signal(self):
        """零失败 → 不发（避免每文件噪音）。"""
        conn = _mem_conn()
        result = _failed_result(failed=0, total=4)
        cfg = {"refine": {}, "l2_extraction": {}}
        pipeline.commit_with_chunk_queue(result, conn, None, cfg)
        assert _signals(conn) == [], "零失败不应有告警"

    def test_publish_failure_never_blocks_commit(self):
        """signal 表缺失（发布抛错）→ 提交照常完成，不阻塞主链。"""
        conn = sqlite3.connect(":memory:")  # 无 signal_events 表
        result = _failed_result(failed=2, total=4)
        cfg = {"refine": {"chunk_replay_enabled": False}, "l2_extraction": {}}
        # 不抛异常即通过（告警是旁路）
        pipeline.commit_with_chunk_queue(result, conn, None, cfg)

    def test_none_conn_skips_publish(self):
        """mem_conn=None（单文件直调路径无连接）→ 跳过发布不抛错。"""
        result = _failed_result(failed=1, total=3)
        cfg = {"refine": {"chunk_replay_enabled": False}, "l2_extraction": {}}
        pipeline.commit_with_chunk_queue(result, None, None, cfg)


# ---------- B2：错误率快通道 ----------


class TestB2ErrorRateAlert:
    def _run_heartbeat(self, monkeypatch, runs_1h: dict, new_files: int = 0):
        conn = _mem_conn()
        cfg = {"refine": {}, "providers": []}
        monkeypatch.setattr(
            health_mod, "check_llm_available",
            lambda cfg, client=None: {"available": True, "error": None},
        )
        monkeypatch.setattr(
            health_mod, "check_refinement_stalled",
            lambda sc, threshold_hours=24, paused=False: {
                "stalled": False, "last_refined_at": None,
                "stalled_hours": None, "threshold_hours": 24, "state": "never_refined",
            },
        )
        monkeypatch.setattr(
            health_mod, "check_seq_progression",
            lambda sc, window_hours=24: {
                "window_refined_count": 0, "progressed": True,
                "window_max_seq": 0, "window_hours": 24,
            },
        )
        monkeypatch.setattr(
            "sgme.data.refine_dao.runs_summary",
            lambda conn, window_hours=24: runs_1h,
        )
        # session_conn 用内存库（raw_files 队列计数）
        sc = conn.cursor()
        session_conn = sqlite3.connect(":memory:")
        session_conn.row_factory = sqlite3.Row
        session_conn.execute(
            "CREATE TABLE raw_files (file_id TEXT, status TEXT, refined_at TEXT, last_refined_seq INTEGER)"
        )
        for i in range(new_files):
            session_conn.execute(
                "INSERT INTO raw_files VALUES (?, 'new', NULL, NULL)", (f"f{i}",)
            )
        session_conn.commit()
        return health_mod.check_heartbeat(conn, session_conn, cfg), conn

    def test_hot_error_rate_publishes(self, monkeypatch):
        """1h 内 error≥5 → 发 refine_error_rate。"""
        result, conn = self._run_heartbeat(
            monkeypatch,
            {"error_window": 6, "drop_batch_window": 0, "error_total": 6,
             "drop_batch_total": 0, "error_files_total": 0, "error_files_window": 0,
             "window_hours": 1},
        )
        sigs = _signals(conn, "refine_error_rate")
        assert len(sigs) == 1, "错误率超阈值必须告警"
        assert result["refine_error_rate"]["error_rate_hot"] is True

    def test_drop_batch_publishes(self, monkeypatch):
        """1h 内 drop_batch≥1 → 告警（全链降级是最重信号）。"""
        result, conn = self._run_heartbeat(
            monkeypatch,
            {"error_window": 1, "drop_batch_window": 1, "error_total": 1,
             "drop_batch_total": 1, "error_files_total": 0, "error_files_window": 0,
             "window_hours": 1},
        )
        assert len(_signals(conn, "refine_error_rate")) == 1

    def test_healthy_no_signal(self, monkeypatch):
        """无失败 → 不发。"""
        result, conn = self._run_heartbeat(
            monkeypatch,
            {"error_window": 0, "drop_batch_window": 0, "error_total": 0,
             "drop_batch_total": 0, "error_files_total": 0, "error_files_window": 0,
             "window_hours": 1},
        )
        assert _signals(conn) == []
        assert result["refine_error_rate"]["error_rate_hot"] is False


# ---------- B4：队列积压告警 ----------


class TestB4QueueBacklogAlert:
    def test_backlog_publishes(self, monkeypatch):
        """queue_depth ≥ 阈值（默认 20）→ 发 refine_queue_backlog。"""
        conn = _mem_conn()
        cfg = {"refine": {}, "providers": []}
        monkeypatch.setattr(
            health_mod, "check_llm_available",
            lambda cfg, client=None: {"available": True, "error": None},
        )
        monkeypatch.setattr(
            health_mod, "check_refinement_stalled",
            lambda sc, threshold_hours=24, paused=False: {
                "stalled": False, "last_refined_at": None,
                "stalled_hours": None, "threshold_hours": 24, "state": "never_refined",
            },
        )
        monkeypatch.setattr(
            health_mod, "check_seq_progression",
            lambda sc, window_hours=24: {
                "window_refined_count": 0, "progressed": True,
                "window_max_seq": 0, "window_hours": 24,
            },
        )
        monkeypatch.setattr(
            "sgme.data.refine_dao.runs_summary",
            lambda conn, window_hours=24: {"error_window": 0, "drop_batch_window": 0},
        )
        session_conn = sqlite3.connect(":memory:")
        session_conn.row_factory = sqlite3.Row
        session_conn.execute(
            "CREATE TABLE raw_files (file_id TEXT, status TEXT, refined_at TEXT, last_refined_seq INTEGER)"
        )
        for i in range(25):
            session_conn.execute(
                "INSERT INTO raw_files VALUES (?, 'new', NULL, NULL)", (f"f{i}",)
            )
        session_conn.commit()
        result = health_mod.check_heartbeat(conn, session_conn, cfg)
        assert result["queue_backlog"] is True
        assert len(_signals(conn, "refine_queue_backlog")) == 1

    def test_below_threshold_no_signal(self, monkeypatch):
        """queue_depth 低于阈值 → 不发。"""
        conn = _mem_conn()
        cfg = {"refine": {}, "providers": []}
        monkeypatch.setattr(
            health_mod, "check_llm_available",
            lambda cfg, client=None: {"available": True, "error": None},
        )
        monkeypatch.setattr(
            health_mod, "check_refinement_stalled",
            lambda sc, threshold_hours=24, paused=False: {
                "stalled": False, "last_refined_at": None,
                "stalled_hours": None, "threshold_hours": 24, "state": "never_refined",
            },
        )
        monkeypatch.setattr(
            health_mod, "check_seq_progression",
            lambda sc, window_hours=24: {
                "window_refined_count": 0, "progressed": True,
                "window_max_seq": 0, "window_hours": 24,
            },
        )
        monkeypatch.setattr(
            "sgme.data.refine_dao.runs_summary",
            lambda conn, window_hours=24: {"error_window": 0, "drop_batch_window": 0},
        )
        session_conn = sqlite3.connect(":memory:")
        session_conn.row_factory = sqlite3.Row
        session_conn.execute(
            "CREATE TABLE raw_files (file_id TEXT, status TEXT, refined_at TEXT, last_refined_seq INTEGER)"
        )
        session_conn.commit()
        result = health_mod.check_heartbeat(conn, session_conn, cfg)
        assert result["queue_backlog"] is False
        assert _signals(conn) == []


# ---------- B3：日志双写 ----------


class TestB3LogDualOutput:
    def teardown_method(self):
        # 摘掉本测试安装的 handler，还原根 logger 干净态
        root = logging.getLogger()
        for h in list(_MANAGED_HANDLERS):
            root.removeHandler(h)
        _MANAGED_HANDLERS.clear()

    def test_both_output_installs_two_handlers(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SGME_LOG_OUTPUT", raising=False)  # conftest 隔离注入会覆盖显式 output
        log_file = tmp_path / "logs" / "test.log"
        setup(level="INFO", format="console", output=f"both:{log_file}")
        root = logging.getLogger()
        managed = [h for h in root.handlers if getattr(h, "_sgme_managed", False)]
        assert len(managed) == 2, "both:<path> 必须同时挂 stdout + 文件两个 handler"
        kinds = {type(h).__name__ for h in managed}
        assert kinds == {"StreamHandler", "FileHandler"}
        # 文件确实被创建且可写
        logging.getLogger("t448test").warning("dual write probe")
        for h in managed:
            h.flush()
        assert log_file.exists() and "dual write probe" in log_file.read_text(encoding="utf-8")

    def test_plain_file_still_single_handler(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SGME_LOG_OUTPUT", raising=False)
        log_file = tmp_path / "single.log"
        setup(level="INFO", output=str(log_file))
        managed = [h for h in logging.getLogger().handlers if getattr(h, "_sgme_managed", False)]
        assert len(managed) == 1, "普通文件路径行为不变（单 handler，零回归）"

    def test_stdout_still_single_handler(self, monkeypatch):
        monkeypatch.delenv("SGME_LOG_OUTPUT", raising=False)
        setup(level="INFO", output=None)
        managed = [h for h in logging.getLogger().handlers if getattr(h, "_sgme_managed", False)]
        assert len(managed) == 1
        assert isinstance(managed[0], logging.StreamHandler)
