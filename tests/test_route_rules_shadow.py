"""tests/test_route_rules_shadow.py：decide_route 影子接线（2.1，方案 §12.4-1）。

覆盖：
1. 一致计数：规则判定与实际 route 一致 → shadow_total/shadow_agree 递增
2. 不一致计数：规则判定与实际 route 不一致 → shadow_mismatch 递增，
   且路由行为不被改写（不入队 PENDING_ROUTE、不产生任何分发副作用）
3. decide_route 抛异常不影响派发：dispatch 正常返回、无异常外溢
4. stats 键存在：空记忆 / 分发关闭时 shadow_* 三键恒在（值为 0）

shadow 语义：只记日志与计数，绝不改写路由；v027 激活前置条件 =
shadow 不一致率 <10% 连续 3 天（方案 §12.4-1 观察期口径）。
"""
from __future__ import annotations

import sqlite3

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.engine import routing as routing_mod


@pytest.fixture
def cfg():
    return config.load_config()


@pytest.fixture
def mem_conn(tmp_path):
    conn = db_mod.connect_memory(tmp_path)
    yield conn
    conn.close()


def _memory(
    memory_id: str,
    *,
    route: str | None = "memory",
    content: str | None = None,
    **extra,
) -> dict:
    """构造一条最小可用的记忆 dict（dispatch_after_persist 入参口径）。"""
    m: dict = {
        "memory_id": memory_id,
        "content": content or "用户喜欢深色主题",
        "route": route,
    }
    m.update(extra)
    return m


# ---------- 1. 一致计数 ----------


def test_shadow_agree_counted(mem_conn, cfg):
    """规则判定 == 实际 route：agree 计数，mismatch 为 0。"""
    memories = [
        _memory("m1", route="memory", content="用户喜欢深色主题", scope="user"),
        _memory("m2", route="memory", content="我叫寇豆码，上周三被抓去救火", scope="user"),
    ]
    stats = routing_mod.dispatch_after_persist(memories, mem_conn, cfg)
    assert stats["shadow_total"] == 2
    assert stats["shadow_agree"] == 2
    assert stats["shadow_mismatch"] == 0


# ---------- 2. 不一致计数 + 路由不被改写 ----------


def test_shadow_mismatch_counted_no_route_rewrite(mem_conn, cfg):
    """规则判 skill、实际 route=memory：mismatch 计数，且 route 原样不被改写。"""
    memories = [
        _memory(
            "m1", route="memory",
            content="先备份再迁移，最后重启服务验证，确认无报错才算成功",
        ),
    ]
    stats = routing_mod.dispatch_after_persist(memories, mem_conn, cfg)
    assert stats["shadow_total"] == 1
    assert stats["shadow_agree"] == 0
    assert stats["shadow_mismatch"] == 1
    # shadow 语义：绝不改写路由（入参 dict 原样）
    assert memories[0]["route"] == "memory"
    # 不入队 PENDING_ROUTE：无分发副作用（无候选、无提名、无 inbox）
    assert stats["candidates"] == 0
    assert stats["nominations"] == 0
    assert stats["inbox"] == 0


def test_shadow_runs_even_when_routing_disabled(mem_conn, cfg):
    """分发灰度关着（refine.routing_enabled 缺省 false）影子观察照跑。"""
    memories = [_memory("m1", route="memory", content="用户喜欢深色主题", scope="user")]
    stats = routing_mod.dispatch_after_persist(memories, mem_conn, cfg)
    assert stats["enabled"] is False
    assert stats["shadow_total"] == 1
    assert stats["shadow_agree"] == 1


# ---------- 3. decide_route 抛异常不影响派发 ----------


def test_shadow_exception_swallowed_dispatch_unaffected(mem_conn, cfg, monkeypatch):
    """decide_route 抛异常：吞掉并 debug 日志，dispatch 主流程不受任何影响。"""
    from sgme.engine import route_rules

    def _boom(item):
        raise RuntimeError("影子判定炸了也不许外溢")

    monkeypatch.setattr(route_rules, "decide_route", _boom)
    memories = [
        _memory("m1", route="memory", content="用户喜欢深色主题", scope="user"),
    ]
    stats = routing_mod.dispatch_after_persist(memories, mem_conn, cfg)
    # 该条计入失败不计数（total 不含异常条目），stats 键仍齐全、无异常外溢
    assert stats["shadow_total"] == 0
    assert stats["shadow_agree"] == 0
    assert stats["shadow_mismatch"] == 0
    assert memories[0]["route"] == "memory"


# ---------- 4. stats 键恒在 ----------


def test_shadow_stats_keys_always_present(mem_conn, cfg):
    """空记忆列表 / 非法入参：shadow_* 三键恒存在且为 0。"""
    stats = routing_mod.dispatch_after_persist([], mem_conn, cfg)
    assert stats["shadow_total"] == 0
    assert stats["shadow_agree"] == 0
    assert stats["shadow_mismatch"] == 0

    stats2 = routing_mod.dispatch_after_persist(
        ["not-a-dict", 42, None], mem_conn, cfg,
    )
    assert stats2["shadow_total"] == 0
    assert stats2["shadow_agree"] == 0
    assert stats2["shadow_mismatch"] == 0


# ---------- 5. T-472 遗忘请求 shadow 口径 ----------


def test_shadow_forget_request_agrees_with_actual_discard(mem_conn, cfg):
    """落库 forgot_request 行（memory_type/forget_topic 两列）→ 规则层判 discard。

    此前 `_shadow_item` 不传 forget 信号，规则层会把「用户要求忘记」判成
    memory/constraint，污染 shadow 不一致率；T-472 接线后应 agree。
    """
    memories = [
        _memory(
            "m-forget", route="discard", memory_type="forget_request",
            content="用户要求不再主动提及某主题（内容已按遗忘请求处理）",
            forget_topic="某个话题", forget_kind="detail",
        ),
    ]
    stats = routing_mod.dispatch_after_persist(memories, mem_conn, cfg)
    assert stats["shadow_total"] == 1
    assert stats["shadow_agree"] == 1
    assert stats["shadow_mismatch"] == 0
