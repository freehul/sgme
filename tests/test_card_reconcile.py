"""tests/test_card_reconcile.py：T-491 / D-31 手动档案对账（卡片化重定义，2026-12-03）。

七条规则的最小验收面：
1. 开关默认关 = 零调用、零落库（改卡/提炼晋升两条触发点都不动）
2. 改卡后：与卡槽「同主体 + 明确冲突」的 active 流水 → lifecycle='sleeping' + 审计
3. 三态判定：数值冲突 / 改口词表命中 = 冲突；不确定 = 不动手（保守）
4. 批量上限：单次 ≤ max_items 条 / max_chars 字符，游标记审计表可续查
5. 提炼晋升后：新流水与卡槽明确冲突 → needs_review=1 + 审计
6. 角色档案不参与：只对七卡 + 本人 subject 流水，scope=agent / 非七卡 card_id 不碰
7. 幂等重跑不重复软停用（审计去重 + lifecycle 谓词兜底）
"""

from __future__ import annotations

import json

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_card_dao as card_dao
from sgme.data import memory_dao
from sgme.data import reconcile_dao
from sgme.engine import card_reconcile as rec
from sgme.engine import pipeline
from sgme.operations import cards as cards_op

CFG_ON = {"reconcile": {"enabled": True}}
CFG_OFF = {"reconcile": {"enabled": False}}


@pytest.fixture
def conn(tmp_path):
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    yield mem_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


def _add_memory(
    conn,
    content: str,
    *,
    subject: str = "self",
    scope: str = "none",
    needs_review: int = 0,
    dims: list[str] | None = None,
) -> str:
    """插一条 2.0 口径的记忆流水（默认本人 / 非角色作用域）。

    测试库不跑注册表导入，用到维度标签时就地补 dimension_registry 种子。
    """
    dims = dims or []
    for dim_id in dims:
        conn.execute(
            "INSERT OR IGNORE INTO dimension_registry "
            "(id, display_name, category, time_velocity, created_at) VALUES (?,?,?,?,?)",
            (dim_id, dim_id, "test", "static", "2026-01-01T00:00:00Z"),
        )
    if dims:
        conn.commit()
    return memory_dao.insert_memory(
        conn,
        content=content,
        memory_type="episodic",
        priority=50,
        time_velocity="dynamic",
        ttl_days=90,
        dimension_ids=dims or [],
        extra={
            "subject": subject,
            "scope": scope,
            "needs_review": needs_review,
            "type_axis": "episodic",
        },
        write_2_0=True,
    )


def _row(conn, memory_id: str) -> dict:
    row = conn.execute(
        "SELECT lifecycle, needs_review, status FROM memories WHERE memory_id=?",
        (memory_id,),
    ).fetchone()
    return dict(row)


def _audit(conn, action: str | None = None) -> list[dict]:
    if action:
        rows = conn.execute(
            "SELECT * FROM reconcile_audit WHERE action=? ORDER BY id", (action,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM reconcile_audit ORDER BY id").fetchall()
    return [dict(r) for r in rows]


# ---------- 1. 开关默认关 / 零调用 ----------


def test_config_switch_default_off():
    assert config.DEFAULT_RECONCILE_CONFIG["enabled"] is False
    assert config._merge_reconcile_config(None)["enabled"] is False
    merged = config._merge_reconcile_config({"enabled": True, "max_items": 5})
    assert merged["enabled"] is True and merged["max_items"] == 5
    # 非法上限回落默认（防 0 / 负数把扫描锁死）
    assert config._merge_reconcile_config({"max_items": 0})["max_items"] == 100
    assert config._merge_reconcile_config({"max_chars": -1})["max_chars"] == 100_000


def test_switch_off_zero_calls(conn, monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(
        rec, "reconcile_after_card_update", lambda *a, **k: calls.append(1) or {}
    )
    mid = _add_memory(conn, "用户每天服用优甲乐 100µg")

    res = cards_op.update_slot(
        conn, "health", "用药", "每天服用优甲乐 50µg", cfg=CFG_OFF,
    )

    assert res.ok
    assert calls == []  # 开关关 = 触发点零调用
    assert _row(conn, mid)["lifecycle"] is None
    assert _audit(conn) == []


# ---------- 2. 冲突判定三态（保守） ----------


def test_conflict_rules_numeric_change_uncertain():
    card = "每天服用优甲乐 50µg"
    # 数值冲突：同主体（优甲乐）+ 数值不同
    assert rec._conflicts(card, "用户每天服用优甲乐 100µg") is True
    assert rec._conflicts("年龄 15", "用户的年龄是 14") is True
    # 同数值 = 不冲突
    assert rec._conflicts("年龄 15", "用户的年龄是 15") is False
    # 改口词表命中（D-28 同源词表）+ 同主体
    assert rec._conflicts(card, "用户不再服用优甲乐") is True
    # 同槽同主体互斥（明确极性相反）
    assert rec._conflicts("喜欢咖啡", "用户不喜欢喝咖啡") is True
    # 不确定 = 不动手（不同主体 / 同值 / 无信号）
    assert rec._conflicts(card, "用户喜欢猫") is False
    assert rec._conflicts("喜欢咖啡", "用户喜欢喝咖啡") is False
    assert rec._conflicts(card, "") is False


def test_conflict_reason_labels():
    assert rec._conflict_reason("年龄 15", "用户的年龄是 14") == "numeric_conflict"
    assert rec._conflict_reason("每天服用优甲乐 50µg", "用户不再服用优甲乐") == "change_signal"
    assert rec._conflict_reason("喜欢咖啡", "用户不喜欢喝咖啡") == "mutual_exclusion"
    assert rec._conflict_reason("每天服用优甲乐 50µg", "用户喜欢猫") is None


# ---------- 3. 改卡触发：软停用 + 审计 ----------


def test_card_update_sleeps_conflicting_flow_and_audits(conn):
    mid = _add_memory(conn, "用户每天服用优甲乐 100µg", dims=["health"])

    res = cards_op.update_slot(
        conn, "health", "用药", "每天服用优甲乐 50µg", cfg=CFG_ON,
    )

    assert res.ok and (res.data or {}).get("value") == "每天服用优甲乐 50µg"
    assert _row(conn, mid)["lifecycle"] == "sleeping"
    audits = _audit(conn, "sleep")
    assert len(audits) == 1
    a = audits[0]
    assert a["asset_type"] == "memory"
    assert a["asset_id"] == mid
    assert a["card_id"] == "health" and a["slot"] == "用药"
    assert a["version"] == 1
    assert len(a["assertion_hash"]) == 64
    assert "numeric_conflict" in (a["reason"] or "")
    # 只存元数据：快照不得含档案/记忆全文
    snapshot = json.loads(a["snapshot_json"])
    assert snapshot["content_sha256"]
    assert "content" not in snapshot
    assert "优甲乐" not in json.dumps(snapshot, ensure_ascii=False)


def test_card_update_change_signal_sleeps(conn):
    mid = _add_memory(conn, "用户不再服用优甲乐", dims=["health"])
    rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, CFG_ON,
    )
    assert _row(conn, mid)["lifecycle"] == "sleeping"
    assert len(_audit(conn, "sleep")) == 1


def test_card_update_uncertain_leaves_memory_untouched(conn):
    mid = _add_memory(conn, "用户喜欢猫", dims=["health"])
    stats = rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, CFG_ON,
    )
    assert stats["slept"] == 0
    assert _row(conn, mid)["lifecycle"] is None
    assert _audit(conn, "sleep") == []


def test_trigger_failure_does_not_block_card_write(conn, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("reconcile exploded")

    monkeypatch.setattr(rec, "reconcile_after_card_update", boom)
    res = cards_op.update_slot(
        conn, "identity", "城市", "上海", cfg=CFG_ON,
    )
    assert res.ok
    assert card_dao.get_card(conn, "identity")["slots"]["城市"] == "上海"


def test_audit_failure_rolls_back_sleep(conn, monkeypatch):
    """「软停用 + 审计」同事务：审计写失败不得留下无审计的软停用。"""
    mid = _add_memory(conn, "用户不再服用优甲乐", dims=["health"])

    def boom(*a, **k):
        raise RuntimeError("audit table down")

    monkeypatch.setattr(reconcile_dao, "insert_audit", boom)
    with pytest.raises(RuntimeError):
        rec.reconcile_after_card_update(
            "health", "用药", "每天服用优甲乐 50µg", conn, CFG_ON,
        )
    assert _row(conn, mid)["lifecycle"] is None
    assert _audit(conn) == []


# ---------- 4. 批量上限与游标续查 ----------


def test_batch_item_cap_and_cursor_resume(conn):
    ids = [
        _add_memory(conn, f"用户每天服用优甲乐 {n}00µg", dims=["health"])
        for n in range(1, 6)
    ]
    cfg = {"reconcile": {"enabled": True, "max_items": 2, "max_chars": 100_000}}

    first = rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, cfg,
    )
    assert first["scanned"] == 2 and first["slept"] == 2
    cursor_rows = _audit(conn, "scan_cursor")
    assert len(cursor_rows) == 1
    meta = json.loads(cursor_rows[0]["snapshot_json"])
    assert meta["start_rowid"] == 0 and meta["next_rowid"] is not None

    second = rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, cfg,
        cursor=meta["next_rowid"],
    )
    assert second["scanned"] == 2 and second["slept"] == 2

    third = rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, cfg,
        cursor=second["next_cursor"],
    )
    assert third["scanned"] == 1 and third["slept"] == 1

    assert {_row(conn, mid)["lifecycle"] for mid in ids} == {"sleeping"}
    assert len(_audit(conn, "sleep")) == 5


def test_batch_char_cap_stops_before_row_and_resumes(conn):
    mid = _add_memory(conn, "用户每天服用优甲乐 100µg", dims=["health"])
    cfg_small = {"reconcile": {"enabled": True, "max_items": 100, "max_chars": 5}}

    first = rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, cfg_small,
    )
    assert first["slept"] == 0
    assert first["next_cursor"] is not None
    assert _row(conn, mid)["lifecycle"] is None
    meta = json.loads(_audit(conn, "scan_cursor")[0]["snapshot_json"])
    assert meta["next_rowid"] == first["next_cursor"]

    second = rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, cfg_small,
        cursor=first["next_cursor"],
    )
    # 仍受字符上限：本条都放不下（不可跳过）→ 继续停在同一游标
    assert second["slept"] == 0 and second["next_cursor"] == first["next_cursor"]

    cfg_big = {"reconcile": {"enabled": True, "max_items": 100, "max_chars": 100_000}}
    third = rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, cfg_big,
        cursor=first["next_cursor"],
    )
    assert third["slept"] == 1
    assert _row(conn, mid)["lifecycle"] == "sleeping"


# ---------- 5. 提炼晋升触发：新流水转待审 ----------


def test_persist_marks_conflicting_new_memory_needs_review(conn):
    card_dao.upsert_slot(conn, "health", "用药", "每天服用优甲乐 50µg", changed_by="user")
    mid = _add_memory(conn, "用户每天服用优甲乐 100µg", dims=["health"])

    stats = rec.reconcile_after_persist([mid], conn, CFG_ON)

    assert stats["needs_review"] == 1 and stats["audit"] == 1
    assert _row(conn, mid)["needs_review"] == 1
    audits = _audit(conn, "needs_review")
    assert len(audits) == 1 and audits[0]["asset_id"] == mid
    assert audits[0]["card_id"] == "health" and audits[0]["slot"] == "用药"


def test_persist_idempotent(conn):
    card_dao.upsert_slot(conn, "health", "用药", "每天服用优甲乐 50µg", changed_by="user")
    mid = _add_memory(conn, "用户每天服用优甲乐 100µg", dims=["health"])

    rec.reconcile_after_persist([mid], conn, CFG_ON)
    rec.reconcile_after_persist([mid], conn, CFG_ON)

    assert _row(conn, mid)["needs_review"] == 1
    assert len(_audit(conn, "needs_review")) == 1


def test_persist_switch_off_zero_changes(conn):
    card_dao.upsert_slot(conn, "health", "用药", "每天服用优甲乐 50µg", changed_by="user")
    mid = _add_memory(conn, "用户每天服用优甲乐 100µg", dims=["health"])

    rec.reconcile_after_persist([mid], conn, CFG_OFF)

    assert _row(conn, mid)["needs_review"] == 0
    assert _audit(conn) == []


def test_pipeline_helper_wiring(conn, monkeypatch):
    class _R:
        memories = [{"memory_id": "m-1"}, {"memory_id": "m-2"}]

    calls: list[list[str]] = []
    monkeypatch.setattr(
        rec, "reconcile_after_persist",
        lambda ids, c, cfg: calls.append(list(ids)) or {},
    )

    pipeline._reconcile_after_persist_safe(_R(), conn, CFG_OFF)
    assert calls == []
    pipeline._reconcile_after_persist_safe(_R(), conn, CFG_ON)
    assert calls == [["m-1", "m-2"]]


# ---------- 6. 角色档案不参与 / 只认七卡 ----------


def test_role_scoped_and_role_card_not_reconciled(conn):
    role_mid = _add_memory(
        conn, "用户每天服用优甲乐 100µg", scope="agent", dims=["health"],
    )

    stats = rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, CFG_ON,
    )
    assert stats["slept"] == 0
    assert _row(conn, role_mid)["lifecycle"] is None

    # 非七卡 card_id（角色卡等）直接不参与
    stats2 = rec.reconcile_after_card_update(
        "role_card_x", "用药", "每天服用优甲乐 50µg", conn, CFG_ON,
    )
    assert stats2["slept"] == 0
    assert _audit(conn) == []


def test_other_subject_memory_not_reconciled(conn):
    """他人事实（subject=others:*）不进本人档案对账。"""
    mid = _add_memory(
        conn, "朋友的年龄是 59", subject="others:friend", dims=["health"],
    )
    rec.reconcile_after_card_update(
        "identity", "称呼", "年龄 58", conn, CFG_ON,
    )
    assert _row(conn, mid)["lifecycle"] is None


# ---------- 7. 幂等重跑 + 召回退出（规则 6 验证，不造新机制） ----------


def test_rerun_does_not_duplicate_sleep_or_audit(conn):
    mid = _add_memory(conn, "用户不再服用优甲乐", dims=["health"])
    rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, CFG_ON,
    )
    assert _row(conn, mid)["lifecycle"] == "sleeping"
    assert len(_audit(conn, "sleep")) == 1

    # 最坏情况：人工把 lifecycle 恢复 active 后重跑——审计去重必须拦住重复处置
    conn.execute("UPDATE memories SET lifecycle=NULL WHERE memory_id=?", (mid,))
    conn.commit()
    stats = rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, CFG_ON,
    )
    assert stats["slept"] == 0
    assert len(_audit(conn, "sleep")) == 1


def test_sleeping_exits_recall_predicate(conn):
    """规则 6：软停用天然退出注入，不新增过滤机制，只验证既有谓词。"""
    mid = _add_memory(conn, "用户每天服用优甲乐 100µg", dims=["health"])
    before = memory_dao.list_memories_by_dimension(
        conn, ["health"], lifecycle_active=True,
    )
    assert any(m["memory_id"] == mid for m in before)

    rec.reconcile_after_card_update(
        "health", "用药", "每天服用优甲乐 50µg", conn, CFG_ON,
    )
    after = memory_dao.list_memories_by_dimension(
        conn, ["health"], lifecycle_active=True,
    )
    assert all(m["memory_id"] != mid for m in after)
