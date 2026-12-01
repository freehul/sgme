"""T-458：append 联动提炼与 batch_scan/dream 共用提炼锁（RUN_LOCK）。

背景（0930 审查 P1-3，2026-12-02 对账登记 T-458）：
L3 落库前 ``_exact_dup_check`` 全池 SELECT、随后 ``_store_memory`` INSERT，两步之间
没有锁也没有唯一约束。batch_scan 持 ``dream.RUN_LOCK``，但 append 联动线程不取
该锁 → 与批扫并发时「查-插窗口」仍在：两边都查不到对方、都插入同内容。

修复：append 联动后台线程先非阻塞取 ``dream.RUN_LOCK``；被 batch_scan / dream
占用即跳过本轮（文件保持 status='new'，由 batch_scan 兜底重扫，不丢数据）。
"""

from __future__ import annotations

import copy

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.engine import dream as dream_mod
from sgme.engine import pipeline as pipeline_mod
from sgme.engine.refine import RefineResult


class _SyncThread:
    """start() 即同步执行（确定性断言；不真的起线程）。"""

    def __init__(self, target=None, daemon=None, **kwargs):
        self._target = target

    def start(self):
        self._target()


def _cfg_on() -> dict:
    cfg = copy.deepcopy(sgme_config.load_config())
    cfg["refine"]["refine_on_append"] = True
    cfg["refine"]["append_debounce_s"] = 0
    cfg["refine"]["append_min_new_messages"] = 0
    cfg["refine"]["paused"] = False
    return cfg


def test_append_thread_skips_when_refine_lock_held(monkeypatch):
    calls: list = []
    opened: list = []

    def fake_refine_one(file_id, mem_conn, session_conn, cfg):
        calls.append(file_id)
        return RefineResult(file_id=file_id), dict(pipeline_mod._ZERO_STATS)

    def fake_init(*a, **k):
        opened.append(1)
        return None, None, None

    monkeypatch.setattr(pipeline_mod, "refine_one", fake_refine_one)
    monkeypatch.setattr(db_mod, "init_databases", fake_init)
    monkeypatch.setattr(pipeline_mod.threading, "Thread", _SyncThread)

    with dream_mod.RUN_LOCK:  # 模拟 batch_scan / dream 正在执行（同一把锁）
        pipeline_mod._maybe_refine_on_append(_cfg_on(), None, None, "f-458-busy", new_messages=99)

    assert calls == [], "提炼锁被占用时 append 联动必须跳过（交给 batch_scan 兜底）"
    assert opened == [], "锁检查必须发生在建数据库连接之前（不浪费连接/不抢写）"


def test_append_thread_runs_under_refine_lock(monkeypatch):
    seen: dict = {}

    def fake_refine_one(file_id, mem_conn, session_conn, cfg):
        seen["file"] = file_id
        seen["lock_held"] = dream_mod.RUN_LOCK.locked()
        return RefineResult(file_id=file_id), dict(pipeline_mod._ZERO_STATS)

    monkeypatch.setattr(pipeline_mod, "refine_one", fake_refine_one)
    monkeypatch.setattr(db_mod, "init_databases", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(pipeline_mod.threading, "Thread", _SyncThread)

    pipeline_mod._maybe_refine_on_append(_cfg_on(), None, None, "f-458-free", new_messages=99)

    assert seen == {"file": "f-458-free", "lock_held": True}
    assert dream_mod.RUN_LOCK.locked() is False, "线程退出必须释放提炼锁"
