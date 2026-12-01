# -*- coding: utf-8 -*-
"""T-463①：wiki ingest 写入并发上限。

原实现每个 ingest 请求新建一个 daemon 线程（LLM 提炼耗时数十秒），突发请求
可无界创建线程、打满内存。本测试锁定：进程级有界线程池 + in-flight 门，
同一调用方超过在飞上限时入口直接 429，且不创建 ingest_tasks 任务行。
"""
from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from sgme.data import db as db_mod
from sgme.server.app import create_app


AGENT = {"X-API-Key": "test-agent"}


@pytest.fixture
def app(tmp_path):
    mem = db_mod.connect_memory(tmp_path / "data")
    session = db_mod.connect_session(tmp_path / "data")
    wiki = db_mod.connect_wiki(tmp_path / "data")
    cfg = {"paths": {"data_dir": str(tmp_path / "data")}, "dimensions": {}, "aliases": {}}
    application = create_app(
        cfg=cfg, mem_conn=mem, session_conn=session, wiki_conn=wiki,
        admin_key="test-admin", agent_key="test-agent",
        bearer_token="", agent_store_path=tmp_path / "agent_keys.json",
    )
    yield application
    db_mod.close(mem)
    db_mod.close(session)
    db_mod.close(wiki)


@pytest.fixture
def client(app):
    return TestClient(app)


def _wait_until(predicate, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _wait_task_finished(client, task_id, timeout=10.0):
    state = {"status": "queued"}

    def _done():
        nonlocal state
        state = client.get(f"/v1/wiki/ingest/{task_id}", headers=AGENT).json()
        return state["status"] not in ("queued", "running")

    assert _wait_until(_done, timeout), f"任务未在 {timeout}s 内结束: {state}"
    return state


def test_ingest_rejects_when_caller_inflight_limit_hit(client, app, monkeypatch):
    """同调用方在飞数达上限 → 429 且不创建任务；任务结束后额度释放。"""
    from sgme.wiki import routes as wiki_routes

    per_caller = getattr(wiki_routes, "_INGEST_MAX_INFLIGHT_PER_CALLER", 2)
    assert per_caller >= 1

    # 用阻塞的假 refine 让任务保持 in-flight（不真调 LLM）
    started = {"n": 0}
    lock = threading.Lock()
    release = threading.Event()

    class FakeResult:
        ok = False
        error = "blocked by test"

    def fake_refine(source, *args, **kwargs):
        with lock:
            started["n"] += 1
        release.wait(10)
        return FakeResult()

    import sgme.refinery as refinery_mod
    monkeypatch.setattr(refinery_mod, "refine", fake_refine)

    # 填满该调用方的 in-flight 额度
    task_ids = []
    for _ in range(per_caller):
        r = client.post(
            "/v1/wiki/ingest",
            json={"source_type": "text", "content": "并发测试材料"},
            headers=AGENT,
        )
        assert r.status_code == 200, r.text
        task_ids.append(r.json()["task_id"])

    assert _wait_until(lambda: started["n"] >= per_caller), "假 refine 未全部启动"

    # 再发一个 → 应被入口拒绝，且不落任务行
    over = client.post(
        "/v1/wiki/ingest",
        json={"source_type": "text", "content": "超额请求"},
        headers=AGENT,
    )
    assert over.status_code == 429, over.text
    assert over.json()["error"]["code"] == "ERR_RATE_LIMITED"
    count = client.app.state.wiki_conn.execute(
        "SELECT COUNT(*) FROM ingest_tasks"
    ).fetchone()[0]
    assert count == per_caller, f"被拒请求不应创建任务行，实际 {count}"

    # 放行后台任务 → 额度释放后新请求可再次入队
    release.set()
    for task_id in task_ids:
        _wait_task_finished(client, task_id)

    again = client.post(
        "/v1/wiki/ingest",
        json={"source_type": "text", "content": "额度释放后的请求"},
        headers=AGENT,
    )
    assert again.status_code == 200, again.text
    _wait_task_finished(client, again.json()["task_id"])


def test_ingest_gate_global_cap_is_bounded():
    """全局 in-flight 门也是硬上限（不同调用方共享）。"""
    from sgme.wiki.routes import _IngestGate

    gate = _IngestGate(max_inflight=1, max_per_caller=5)
    assert gate.try_acquire("caller-a") is True
    assert gate.try_acquire("caller-b") is False
    gate.release("caller-a")
    assert gate.try_acquire("caller-b") is True
    gate.release("caller-b")
    assert gate.snapshot()["total"] == 0
