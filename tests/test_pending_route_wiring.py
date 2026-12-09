# -*- coding: utf-8 -*-
"""tests/test_pending_route_wiring.py：PENDING_ROUTE 主链接线（T-511 第 ② 件）。

背景（2026-12-09）：
- `create_pending_route`（operations/routing_inbox.py）**主链零调用者**；
- `_apply_route_derive` 在 enforce 下把 `PENDING_ROUTE` 映射成 `memory`（静默入池），
  硬规则 1「判不了不许猜、不许 discard → 落 PENDING_ROUTE」在生产上不成立。

验收：
1. enforce 下判不了的条目保留哨兵值 `PENDING_ROUTE`（不再被改写成 memory）；
2. `normalize_memories` 把这类条目**入 routing_inbox（pending_kind='route'）且不入记忆池**；
3. 幂等：同一文件重复提炼不重复入队；
4. 入队失败只计数（`pending_route_failed`）不抛，不阻塞提炼主链。
"""

from __future__ import annotations

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_dao, routing_inbox_dao
from sgme.engine import l2_extraction, refine


@pytest.fixture
def mem_conn(tmp_path):
    conn = db_mod.connect_memory(tmp_path)
    cfg = config.load_config()
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    db_mod.close(conn)


def _dims() -> list[dict]:
    return config.load_config()["dimensions"]


def _pending_item(content: str = "判不了的条目内容") -> dict:
    """一条被判不了的原始记忆（形状同 _validate_item 输出 + 哨兵 route）。"""
    return {
        "content": content,
        "dimensions": ["identity"],
        "memory_type": "fact",
        "route": l2_extraction.PENDING_ROUTE if hasattr(l2_extraction, "PENDING_ROUTE") else "PENDING_ROUTE",
        "route_reason": "unclassified",
        "_pending_confidence": 0.5,
    }


def _normalize(conn, items):
    return refine.normalize_memories(
        items, _dims(), conn, file_id="file-pending-1", seq_ts={}, sunk_refs=[],
    )


# ---------- 1. 入队且不入池 ----------

def test_pending_route_enqueued_not_stored(mem_conn):
    """判不了的条目 → routing_inbox（pending_kind='route'），记忆池零新增。"""
    normalized, stats = _normalize(mem_conn, [_pending_item()])

    assert normalized == []
    assert stats.pending_route == 1
    assert stats.pending_route_failed == 0
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 0

    rows = mem_conn.execute(
        "SELECT source_ref, source_type, route_reason, pending_kind, status "
        "FROM routing_inbox"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["pending_kind"] == "route"
    assert rows[0]["status"] == "pending"
    assert rows[0]["source_type"] == "l1_extraction"
    assert rows[0]["source_ref"] == "file-pending-1:pending"
    assert rows[0]["route_reason"] == "unclassified"


def test_normal_items_still_stored(mem_conn):
    """对照：正常 memory 条目照常归一入池，不受接线影响。"""
    item = {
        "content": "用户偏好先看结论",
        "dimensions": ["preferences"],
        "memory_type": "fact",
        "priority": 50,
        "time_velocity": "static",
        "route": "memory",
    }
    normalized, stats = _normalize(mem_conn, [item])
    assert len(normalized) == 1
    assert stats.pending_route == 0


# ---------- 2. 幂等 ----------

def test_pending_route_enqueue_is_idempotent(mem_conn):
    """同一文件重复提炼（重试）不重复入队。"""
    _normalize(mem_conn, [_pending_item("同一条内容")])
    _normalize(mem_conn, [_pending_item("同一条内容")])
    n = mem_conn.execute("SELECT COUNT(*) AS n FROM routing_inbox").fetchone()["n"]
    assert n == 1


def test_pending_route_different_content_both_enqueued(mem_conn):
    """同文件不同内容 → 各入各的（source_ref 共用前缀，靠正文前缀区分）。"""
    _normalize(mem_conn, [_pending_item("第一条内容甲"), _pending_item("第二条内容乙")])
    n = mem_conn.execute("SELECT COUNT(*) AS n FROM routing_inbox").fetchone()["n"]
    assert n == 2


# ---------- 3. 入队失败只计数不抛 ----------

def test_enqueue_failure_counted_not_raised(mem_conn, monkeypatch):
    """入队抛异常 → 只 WARNING + 计数，绝不打断提炼。"""
    import sgme.operations.routing_inbox as inbox_mod

    def boom(*a, **k):
        raise RuntimeError("inbox 写失败（模拟）")

    monkeypatch.setattr(inbox_mod, "create_pending_route", boom)
    normalized, stats = _normalize(mem_conn, [_pending_item()])

    assert normalized == []
    assert stats.pending_route == 0
    assert stats.pending_route_failed == 1


def test_enqueue_without_conn_is_counted(mem_conn):
    """mem_conn 为空（无库上下文）→ 计失败，不抛。"""
    stats = refine.normalize.NormalizeStats()
    refine._enqueue_pending_route(None, "file-x", _pending_item(), stats)
    assert stats.pending_route_failed == 1


# ---------- 3.5 discard 真实丢弃落点（审查 2026-12-09 🔴-1） ----------

def test_discard_route_really_dropped(mem_conn):
    """`route=discard` 必须真的丢弃，而不是只换标签照常入池。

    审查实证：`_apply_route_derive` 只把 route 改成 'discard'，下游无任何过滤，
    唯一 drop 点在 derive 之前的 `_flatten_unit`——切 enforce 后技术内容仍会落库，
    且 search 只滤 status 不滤 route → 能被检出、占 active_total、稀释 person_ratio。
    """
    items = [
        {"content": "SQLite 的 WAL 模式指的是一种日志机制", "dimensions": ["identity"],
         "memory_type": "fact", "priority": 50, "time_velocity": "static",
         "route": "discard", "route_reason": "no_person_subject"},
        {"content": "偏好先看结论", "dimensions": ["preferences"],
         "memory_type": "fact", "priority": 50, "time_velocity": "static",
         "route": "memory"},
    ]
    normalized, stats = _normalize(mem_conn, items)

    assert stats.discarded_route == 1
    assert len(normalized) == 1
    assert normalized[0]["content"] == "偏好先看结论"


def test_discard_all_returns_empty(mem_conn):
    """全部判空 → 归一化为空列表，统计计数等于输入数。"""
    items = [
        {"content": "uvicorn 跑在 9119 端口", "dimensions": ["identity"],
         "memory_type": "fact", "priority": 50, "time_velocity": "static",
         "route": "discard", "route_reason": "no_person_subject"},
        {"content": "先备份再迁移", "dimensions": ["identity"],
         "memory_type": "fact", "priority": 50, "time_velocity": "static",
         "route": "discard", "route_reason": "no_person_subject"},
    ]
    normalized, stats = _normalize(mem_conn, items)
    assert normalized == []
    assert stats.discarded_route == 2


# ---------- 4. enforce 下保留哨兵值 ----------

def test_apply_route_derive_enforce_keeps_pending_sentinel(monkeypatch):
    """enforce：判不了的条目保留 `PENDING_ROUTE` 哨兵，不再被改写成 memory。"""
    monkeypatch.setattr(
        "sgme.config.load_config",
        lambda: {"refine": {"route_derive": {"mode": "enforce"}}},
    )
    # 无 type/scope、四条判据全命中 → 判不了
    items = [{"content": "GET /api/v1/users 200 12ms", "route": "memory"}]
    out = l2_extraction._apply_route_derive(items)

    assert out[0]["route"] == "PENDING_ROUTE"
    assert out[0]["route_reason"]
    assert out[0]["_pending_confidence"] is not None


def test_apply_route_derive_shadow_does_not_rewrite(monkeypatch):
    """shadow：只计数不改写（模型原值保持 memory）。"""
    monkeypatch.setattr(
        "sgme.config.load_config",
        lambda: {"refine": {"route_derive": {"mode": "shadow"}}},
    )
    items = [{"content": "GET /api/v1/users 200 12ms", "route": "memory"}]
    out = l2_extraction._apply_route_derive(items)
    assert out[0]["route"] == "memory"
    assert "_pending_confidence" not in out[0]
