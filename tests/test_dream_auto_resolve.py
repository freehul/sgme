# -*- coding: utf-8 -*-
"""T-519：梦境每日「待审超期自动消化」步骤（D21-22）。

背景：超期消化此前只有 MCP / HTTP 两个手动入口，后台没有定时器——生产待审
队列积压 43 天、`notes` 里连一条处置标记都没有（= 从没有人也没有进程消化过
一条）。T-519 把它挂进梦境每日步骤，并用 `dream.auto_resolve.enabled` 做灰度：

- **默认 False = 观察态**：只统计超期候选条数、写日志与日报，**一行不改**；
- True = 按 `l3_adjudicate.pending_evidence.expire_action` 真处置，且只碰
  `status='active'`（已软删的行不再动）。

为什么默认关：`low_weight` 不可精确还原——`certainty`/`priority`/`updated_at`
旧值不留痕，`unreject` 只恢复 status、不恢复 `needs_review`。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sgme import config as sgme_config
from sgme.data import db
from sgme.engine import dream


def _iso(days_ago: float = 0.0) -> str:
    """相对当前的 UTC ISO 时间戳（库内定宽格式，字典序 == 时间序）。"""
    dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_conn(tmp_path):
    """建真实 memory.db schema（connect_memory 负责建表 + 2.0 列迁移）。"""
    return db.connect_memory(tmp_path / "data")


def _insert(conn, memory_id: str, *, days_ago: float = 8.0, status: str = "active") -> None:
    conn.execute(
        "INSERT INTO memories(memory_id, content, memory_type, priority, time_velocity, "
        "created_at, updated_at, status, needs_review, certainty) "
        "VALUES (?, ?, 'persona', 50, 'static', ?, ?, ?, 1, 'stated')",
        (memory_id, f"内容-{memory_id}", _iso(days_ago), _iso(), status),
    )
    conn.commit()


def test_step_disabled_is_observe_only(tmp_path):
    """出厂默认（enabled=False）：只报候选数，库内一行不变。"""
    conn = _make_conn(tmp_path)
    _insert(conn, "old1", days_ago=10.0)
    _insert(conn, "old2", days_ago=8.0)
    _insert(conn, "young", days_ago=6.0)
    _insert(conn, "gone", days_ago=9.0, status="rejected")

    stats = dream._step_auto_resolve(conn, {"dream": {}})

    assert stats["enabled"] is False
    assert stats["candidates"] == 2, "候选 = active 且超期；不含 rejected、不含未超期"
    assert stats["resolved"] == 0
    assert conn.execute(
        "SELECT count(*) FROM memories WHERE needs_review = 1"
    ).fetchone()[0] == 4, "观察态不得清任何 needs_review"
    assert conn.execute(
        "SELECT count(*) FROM memories WHERE notes LIKE '%PENDING_EVIDENCE%'"
    ).fetchone()[0] == 0, "观察态不得写任何标记"


def test_step_enabled_disposes(tmp_path):
    """显式开启后真处置，且 rejected 行仍被跳过。"""
    conn = _make_conn(tmp_path)
    _insert(conn, "old", days_ago=8.0)
    _insert(conn, "gone", days_ago=8.0, status="rejected")

    stats = dream._step_auto_resolve(
        conn, {"dream": {"auto_resolve": {"enabled": True}}}
    )

    assert stats["enabled"] is True
    assert stats["resolved"] == 1
    row = conn.execute(
        "SELECT needs_review, certainty FROM memories WHERE memory_id='old'"
    ).fetchone()
    assert row["needs_review"] == 0
    assert row["certainty"] == "inferred", "low_weight = 转 inferred，绝不写 confirmed"
    assert conn.execute(
        "SELECT needs_review FROM memories WHERE memory_id='gone'"
    ).fetchone()[0] == 1, "已软删行不得被消化"


def test_step_reads_enabled_from_merged_config():
    """走真实配置合并链路：yaml/用户配置里的 auto_resolve.enabled 能到步骤手里。"""
    merged = sgme_config._merge_dream_config({"auto_resolve": {"enabled": True}})
    assert merged["auto_resolve"]["enabled"] is True

    fallback = sgme_config._merge_dream_config({"auto_resolve": {"enabled": "yes"}})
    assert (
        fallback["auto_resolve"]["enabled"]
        is sgme_config.DEFAULT_DREAM_CONFIG["auto_resolve"]["enabled"]
    ), "非 bool 回退默认（默认值可随定案调整，这里只断言「不采信非 bool」）"

    # 2026-12-13 收口：默认开（原默认关的顾虑「旧值不留痕」已由 notes 留痕解决）
    assert sgme_config.DEFAULT_DREAM_CONFIG["auto_resolve"]["enabled"] is True
