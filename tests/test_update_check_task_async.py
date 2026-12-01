# -*- coding: utf-8 -*-
"""T-466：update_check_task 刷新不得阻塞事件循环（TDD 红→绿）。

`update_check.refresh` 内部是同步 httpx 请求（timeout=10s），原实现直接在
async 任务里调用——每 24h 至少阻塞事件循环至多 10s。修复：`asyncio.to_thread`
卸载到工作线程。本测试用线程 id 证明 refresh 不在事件循环线程执行。
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from sgme.operations import update_check as update_check_mod
from sgme.server import app as app_mod


class _FakeApp:
    def __init__(self, cfg: dict):
        self.state = SimpleNamespace(cfg=cfg)


@pytest.mark.asyncio
async def test_update_check_task_offloads_refresh_to_worker_thread(monkeypatch):
    """refresh 必须在工作线程执行（旧实现 = 主事件线程 → 阻塞事件循环）。"""
    seen_threads: list[int] = []

    def fake_refresh(current, cfg=None):
        seen_threads.append(threading.get_ident())
        return {"update_available": False, "latest_version": current}

    monkeypatch.setattr(update_check_mod, "refresh", fake_refresh)

    # interval_hours=0 → 首轮立即执行（真实 24h 不必等）
    app = _FakeApp({"update_check": {"interval_hours": 0}})
    task = asyncio.create_task(app_mod.update_check_task(app))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2.0
    while not seen_threads and loop.time() < deadline:
        await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert seen_threads, "update_check_task 未调用 refresh"
    assert seen_threads[0] != threading.get_ident(), (
        "refresh 在主事件循环线程执行——同步 HTTP 会阻塞整个服务；"
        "应改为 await asyncio.to_thread(...)"
    )


@pytest.mark.asyncio
async def test_update_check_task_event_loop_responsive_during_refresh(monkeypatch):
    """refresh 在后台执行期间，事件循环仍可调度其它协程（阻塞检测：最大调度间隔）。"""
    started = threading.Event()
    release = threading.Event()

    def slow_refresh(current, cfg=None):
        started.set()
        release.wait(2.0)  # 模拟最长 10s 的同步 HTTP 请求
        return {"update_available": False, "latest_version": current}

    monkeypatch.setattr(update_check_mod, "refresh", slow_refresh)

    app = _FakeApp({"update_check": {"interval_hours": 0}})
    task = asyncio.create_task(app_mod.update_check_task(app))
    loop = asyncio.get_running_loop()
    gaps: list[float] = []

    async def probe():
        prev = loop.time()
        while True:
            await asyncio.sleep(0.01)
            now = loop.time()
            gaps.append(now - prev)
            prev = now

    probe_task = asyncio.create_task(probe())
    try:
        deadline = loop.time() + 3.0
        while not started.is_set() and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert started.is_set(), "refresh 未开始执行"
        await asyncio.sleep(0.2)  # 给事件循环留出可观测的调度窗口
    finally:
        release.set()
        probe_task.cancel()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(asyncio.CancelledError):
            await probe_task

    # 同步实现：refresh 阻塞期间事件循环停摆，gaps 出现 ≈release.wait 时长的尖峰
    assert gaps, "探针未调度"
    assert max(gaps) < 0.5, f"refresh 执行期间事件循环被阻塞（最大调度间隔 {max(gaps):.2f}s）"
