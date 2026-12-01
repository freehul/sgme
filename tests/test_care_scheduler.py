"""test_care_scheduler.py：关怀信号独立扫描定时器测试（T-210）。

背景（T-210）：care 信号扫描的唯一自动触发点内嵌在 Dream 夜间流水线，
Dream 停摆/禁用时 care_daily/care_overwork/care_todo_due 全部停发。本模块把
扫描解耦成独立常驻 daemon 线程（backup_scheduler 同款 lifespan 接入），Dream
内调用保留——两者共用「同一本地自然日只扫一次」的持久水位守卫。

覆盖：
- _seconds_until HH:MM 解析（正常 / 非法回退）
- 定时器到点自动扫描 → care_scan_state 水位写入
- care.enabled=false 到点跳过执行
- ensure_scheduler 幂等 / stop_event 可退出
- 当日去重：同一本地自然日二次自动扫描跳过（Dream 与调度器共用守卫）
- 跨日恢复扫描
- 服务启动接线（lifespan）：生产模式启动即拉起；care.enabled=false 不拉起
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sgme.data import signal_dao
from sgme.engine import care_scheduler as csch


# ---------- fixtures ----------

@pytest.fixture
def care_env(tmp_path):
    """隔离环境：tmp 三库 + care 配置（时间加速在用例内 monkeypatch）。"""
    from sgme.data import db as db_mod

    data_dir = tmp_path / "data"
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(data_dir)
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    cfg = {
        "paths": {"data_dir": str(data_dir), "raw_dir": str(raw_dir)},
        "care": {"enabled": True, "schedule": "03:00", "scan_stale_hours": 25},
    }
    yield cfg, mem_conn, session_conn, wiki_conn
    for c in (mem_conn, session_conn, wiki_conn):
        try:
            c.close()
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _stop_scheduler_after():
    """每个测试后停止 care 定时器线程（防跨测试/跨文件线程泄漏崩溃）。"""
    yield
    csch.stop_scheduler(timeout=2.0)


def _wait_until(fn, timeout=8.0, interval=0.05):
    """轮询等待条件成立（替代固定 sleep）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fn():
            return True
        time.sleep(interval)
    return False


def _state(mem_conn):
    return signal_dao.get_care_scan_state(mem_conn)


def _iso(hours_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _run_loop(cfg, stop, name="test-care-scheduler"):
    t = threading.Thread(
        target=csch._scheduler_loop,
        args=(cfg, stop, Path(cfg["paths"]["data_dir"])),
        daemon=True,
        name=name,
    )
    t.start()
    return t


# ---------- 单元测试 ----------

def test_seconds_until_normal():
    """正常 HH:MM 解析返回正秒数。"""
    assert csch._seconds_until("03:00") > 0


def test_seconds_until_invalid_fallback():
    """非法格式回退 1 小时（到点重试，不退出线程）。"""
    assert csch._seconds_until("not-a-time") == 3600.0


def test_scheduler_loop_triggers_scan(care_env, monkeypatch):
    """定时器到点自动执行关怀信号扫描并写入扫描水位（时间加速）。"""
    cfg, mem_conn, _, _ = care_env
    monkeypatch.setattr(csch, "_seconds_until", lambda s: 0.05)
    stop = threading.Event()
    t = _run_loop(cfg, stop)
    assert _wait_until(lambda: _state(mem_conn) is not None)
    # 验收①：不依赖 Dream 也产生 care 信号（care_daily 每次扫描必产生）
    assert mem_conn.execute(
        "SELECT COUNT(*) FROM signal_events WHERE type='care_daily'"
    ).fetchone()[0] == 1
    stop.set()
    t.join(timeout=5)
    assert not t.is_alive()


def test_scheduler_runs_when_dream_disabled(care_env, monkeypatch):
    """验收①：dream.enabled=false 不阻断 care 扫描（与 Dream 解耦）。"""
    cfg, mem_conn, _, _ = care_env
    cfg["dream"] = {"enabled": False}
    monkeypatch.setattr(csch, "_seconds_until", lambda s: 0.05)
    stop = threading.Event()
    t = _run_loop(cfg, stop, name="test-care-dream-disabled")
    assert _wait_until(lambda: _state(mem_conn) is not None)
    stop.set()
    t.join(timeout=5)


def test_scheduler_disabled_skips(care_env, monkeypatch):
    """care.enabled=false 到点跳过执行（开关可运行时切换）。"""
    cfg, mem_conn, _, _ = care_env
    cfg["care"]["enabled"] = False
    monkeypatch.setattr(csch, "_seconds_until", lambda s: 0.05)
    stop = threading.Event()
    t = _run_loop(cfg, stop, name="test-care-disabled")
    time.sleep(0.5)  # 等待多轮到点
    stop.set()
    t.join(timeout=5)
    assert _state(mem_conn) is None
    assert mem_conn.execute(
        "SELECT COUNT(*) FROM signal_events WHERE type LIKE 'care_%'"
    ).fetchone()[0] == 0


def test_ensure_scheduler_idempotent(care_env):
    """ensure_scheduler 幂等：二次调用不重复启动。"""
    cfg, _, _, _ = care_env
    data_dir = Path(cfg["paths"]["data_dir"])
    first = csch.ensure_scheduler(cfg, data_dir=data_dir)
    second = csch.ensure_scheduler(cfg, data_dir=data_dir)
    assert first is True
    assert second is False
    assert csch.stop_scheduler(timeout=2.0) is True


def test_scheduler_loop_stop_event_exits(care_env):
    """stop_event 置位 → 线程退出并关闭自建连接。"""
    cfg, _, _, _ = care_env
    stop = threading.Event()
    t = _run_loop(cfg, stop, name="test-care-stopevent")
    stop.set()
    t.join(timeout=5)
    assert not t.is_alive()


# ---------- 当日去重（Dream 内调用 + 独立调度器共存） ----------

def test_daily_guard_skips_second_scan_same_day(care_env, monkeypatch):
    """同一本地自然日第二次自动扫描 → 跳过（不重复扫描）。"""
    from sgme.care import signals as signals_mod

    cfg, mem_conn, _, _ = care_env
    calls: list[int] = []

    def fake_scan(conn, cfg_):
        calls.append(1)
        # 生产路径 scan_care_signals 末尾会写水位；桩同步模拟
        signal_dao.set_care_scan_state(conn, signals_mod._now_iso())
        return {t: 1 for t in signals_mod.CARE_TYPES}

    monkeypatch.setattr(signals_mod, "scan_care_signals", fake_scan)
    first = signals_mod.scan_care_signals_daily(mem_conn, cfg)
    second = signals_mod.scan_care_signals_daily(mem_conn, cfg)

    assert first == {t: 1 for t in signals_mod.CARE_TYPES}
    assert second == {t: 0 for t in signals_mod.CARE_TYPES}
    assert len(calls) == 1


def test_daily_guard_scans_again_next_day(care_env, monkeypatch):
    """水位是前一天的本地自然日 → 照常扫描（跨日恢复）。"""
    from sgme.care import signals as signals_mod

    cfg, mem_conn, _, _ = care_env
    signal_dao.set_care_scan_state(mem_conn, _iso(48))
    calls: list[int] = []

    def fake_scan(conn, cfg_):
        calls.append(1)
        signal_dao.set_care_scan_state(conn, signals_mod._now_iso())
        return {t: 1 for t in signals_mod.CARE_TYPES}

    monkeypatch.setattr(signals_mod, "scan_care_signals", fake_scan)
    stats = signals_mod.scan_care_signals_daily(mem_conn, cfg)

    assert stats == {t: 1 for t in signals_mod.CARE_TYPES}
    assert len(calls) == 1


def test_scan_care_signals_writes_watermark(care_env):
    """真实的 scan_care_signals 执行后写入扫描水位（heartbeat 数据源）。"""
    from sgme.care import signals as signals_mod

    cfg, mem_conn, _, _ = care_env
    assert _state(mem_conn) is None

    signals_mod.scan_care_signals(mem_conn, cfg)

    state = _state(mem_conn)
    assert state is not None
    last_dt = datetime.fromisoformat(state["last_scan_at"].replace("Z", "+00:00"))
    assert abs((datetime.now(timezone.utc) - last_dt).total_seconds()) < 60


# ---------- 服务启动接线（lifespan，T-210） ----------
# 修复前：care 扫描唯一自动触发点内嵌 Dream 03:00 流水线，Dream 停摆/禁用
# 则 care_* 全部停发。修复：接入 app.py lifespan，care.enabled=true 时启动
# 即拉起独立 daemon 线程，与 Dream 解耦。

_ADMIN_KEY = "test-admin-key"
_AGENT_KEY = "test-agent-key"


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    """完整配置（load_config 基底）+ 全落点隔离到 tmp。"""
    from sgme import config as sgme_config
    from sgme.data import db as db_mod
    from sgme.data import memory_dao

    raw = tmp_path / "raw"
    raw.mkdir()
    monkeypatch.setattr(sgme_config, "RAW_DIR", raw)

    cfg = sgme_config.load_config()
    cfg["paths"]["data_dir"] = str(tmp_path / "data")

    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    yield cfg, mem_conn, session_conn, wiki_conn
    for c in (mem_conn, session_conn, wiki_conn):
        try:
            c.close()
        except Exception:
            pass


def _make_app(cfg, conns, tmp_path, *, enabled: bool):
    """构造生产模式（start_background_tasks=True）的 app。"""
    from sgme.server.app import create_app

    mem_conn, session_conn, wiki_conn = conns
    cfg["care"]["enabled"] = enabled
    return create_app(
        cfg=cfg,
        mem_conn=mem_conn,
        session_conn=session_conn,
        wiki_conn=wiki_conn,
        data_dir=tmp_path / "data",
        admin_key=_ADMIN_KEY,
        agent_key=_AGENT_KEY,
        agent_store_path=tmp_path / "agent_keys.json",
        start_background_tasks=True,
    )


def test_lifespan_starts_care_scheduler_without_api_call(app_env, tmp_path):
    """生产模式启动即拉起 care 定时器（无需触碰任何 care API）；关停后停止。"""
    from fastapi.testclient import TestClient

    assert csch._scheduler_thread is None, "前置：不应有残留 care 调度线程"
    cfg, mem_conn, session_conn, wiki_conn = app_env
    app = _make_app(cfg, (mem_conn, session_conn, wiki_conn), tmp_path, enabled=True)
    with TestClient(app):
        assert csch._scheduler_thread is not None
        assert csch._scheduler_thread.is_alive()
    assert csch._scheduler_thread is None or not csch._scheduler_thread.is_alive()


def test_lifespan_skips_care_scheduler_when_disabled(app_env, tmp_path):
    """care.enabled=false → 服务启动不拉起 care 定时器（门控对齐 backup/batch_scan）。"""
    from fastapi.testclient import TestClient

    cfg, mem_conn, session_conn, wiki_conn = app_env
    app = _make_app(cfg, (mem_conn, session_conn, wiki_conn), tmp_path, enabled=False)
    with TestClient(app):
        assert csch._scheduler_thread is None
