"""D-78 三个缺口回归（2026-12-02）：forget 豁免 / D-50 第五先验 / D-29 合并闸。

台账 D-78 记「缺 = forget_request 豁免无 + 未接 D-50 第五先验 + 未接 D-29 合并闸」。
本文件把三条缺口各自的**行为**锁住：

1. forget_request 永不计算惊讶度（落库 surprise 保持 NULL）；
2. 惊讶度作为 D-50 加分项：只加分、不加不减，权重可配；
3. 惊讶度作为 D-29 合并辅助判据：低惊讶才放行 merge，forget_request 恒拒绝。
"""
from __future__ import annotations

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.engine import l3_adjudicate
from sgme.engine import meaning_anchor as ma
from sgme.engine import surprise as surprise_mod


@pytest.fixture()
def conn(tmp_path):
    c = db_mod.connect_memory(tmp_path)
    cfg = sgme_config.load_config()
    memory_dao.import_registry(c, cfg["dimensions"], cfg["aliases"])
    yield c
    c.close()


def _store(conn, content: str, memory_type: str) -> str:
    return l3_adjudicate._store_memory(
        conn,
        {"content": content, "memory_type": memory_type, "dimension_ids": []},
        [],
        source_ref="sess-d78",
        cfg=None,
    )


# ---------- 1. forget_request 豁免 ----------


def test_forget_request_compute_returns_none(conn):
    """forget_request 永不计算：compute_for_store 直接返回 None（不是 0/1 分）。"""
    assert surprise_mod.compute_for_store(
        conn, "忘掉我上周说过的门禁密码", "forget_request"
    ) is None


def test_forget_request_store_keeps_surprise_null(conn):
    """落库链路同样不写 surprise（类型判断必须在落库钩子里也生效）。"""
    mid = _store(conn, "忘掉我上周说过的门禁密码", "forget_request")
    row = conn.execute(
        "SELECT surprise FROM memories WHERE memory_id=?", (mid,)
    ).fetchone()
    assert row[0] is None


def test_normal_type_store_still_writes_surprise(conn):
    """普通类型不受影响：冷启动也应有绝对值（旁路仍工作）。"""
    mid = _store(conn, "用户在学吉他", "fact")
    row = conn.execute(
        "SELECT surprise FROM memories WHERE memory_id=?", (mid,)
    ).fetchone()
    assert row[0] is not None


# ---------- 2. D-29 合并闸 ----------


def test_merge_gate_forget_request_always_denied():
    """forget_request 永不因低惊讶合并（阈值再宽也拒绝）。"""
    ok, reason = surprise_mod.merge_gate("forget_request", 0.0, max_surprise=1.0)
    assert ok is False
    assert "forget_request" in reason


def test_merge_gate_low_surprise_allows_high_surprise_denies():
    """低惊讶（与已有高度相似）放行；高惊讶（新内容）拒绝合并。"""
    ok, _ = surprise_mod.merge_gate("fact", 0.2, max_surprise=0.35)
    assert ok is True
    ok, reason = surprise_mod.merge_gate("fact", 0.9, max_surprise=0.35)
    assert ok is False
    assert "0.90" in reason


def test_merge_gate_none_surprise_fail_open():
    """惊讶度未计算（空内容/异常）不阻断原裁决——旁路语义。"""
    assert surprise_mod.merge_gate("fact", None)[0] is True


def test_surprise_merge_verdict_uses_stored_similarity(conn):
    """接线：高度相似内容放行；全新内容拒绝；forget_request 恒拒绝。"""
    cfg_on = {"l3": {"rules": {"surprise_merge_gate": {"enabled": True, "max_surprise": 0.35}}}}
    cfg_off = {"l3": {"rules": {"surprise_merge_gate": {"enabled": False}}}}

    conn.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity, "
        "created_at, updated_at, status) VALUES (?,?,?,?,?,?,?,?)",
        ("m-sim", "用户每天早上七点起床做早饭然后出门上班", "fact", 50, "static",
         "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "active"),
    )
    conn.commit()

    same = {"content": "用户每天早上七点起床做早饭然后出门上班", "memory_type": "fact"}
    novel = {"content": "量子计算机在低温下使用超导约瑟夫森结", "memory_type": "fact"}
    forget = {"content": "忘掉门禁密码", "memory_type": "forget_request"}

    assert l3_adjudicate._surprise_merge_verdict(conn, same, cfg_on)[0] is True
    assert l3_adjudicate._surprise_merge_verdict(conn, novel, cfg_on)[0] is False
    # 开关关：普通类型不拦，但 forget_request 硬拒绝
    assert l3_adjudicate._surprise_merge_verdict(conn, novel, cfg_off)[0] is True
    assert l3_adjudicate._surprise_merge_verdict(conn, forget, cfg_off)[0] is False
    assert l3_adjudicate._surprise_merge_verdict(conn, forget, cfg_on)[0] is False


# ---------- 3. D-50 第五先验（只加分） ----------


def test_compute_m_surprise_bonus_only_adds():
    """surprise=0 与不传等价；surprise 越高分越高；加分不超过配置权重。"""
    common = dict(
        content="周五下午开会",
        dimension_prior=0.5,
        occurred_at=None,
        updated_at=None,
        in_degree=0,
        max_in_degree=0,
    )
    base = ma.compute_m(**common)
    assert ma.compute_m(**common, surprise=0.0) == pytest.approx(base)
    high = ma.compute_m(**common, surprise=1.0)
    assert high > base
    assert high - base <= ma.DEFAULT_SURPRISE_BONUS + 1e-9


def test_recompute_reads_surprise_and_config_weight(conn):
    """回填读取 memories.surprise，并按 ttl.meaning_anchor.surprise_bonus 加权。"""
    mid = memory_dao.insert_memory(
        conn,
        content="用户是独立开发者，长期用 Python。",
        memory_type="fact",
        priority=50,
        time_velocity="static",
        ttl_days=None,
        dimension_ids=["identity"],
        occurred_at="2025-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        extra={"surprise": 1.0},
    )
    cfg_with = {"ttl": {"meaning_anchor": {"surprise_bonus": 0.10}}}
    cfg_without = {"ttl": {"meaning_anchor": {"surprise_bonus": 0.0}}}

    ma.recompute(conn, cfg=cfg_with)
    with_bonus = conn.execute(
        "SELECT meaning_anchor FROM memories WHERE memory_id=?", (mid,)
    ).fetchone()[0]

    ma.recompute(conn, cfg=cfg_without)
    without_bonus = conn.execute(
        "SELECT meaning_anchor FROM memories WHERE memory_id=?", (mid,)
    ).fetchone()[0]

    assert with_bonus - without_bonus == pytest.approx(0.10, abs=1e-6)
