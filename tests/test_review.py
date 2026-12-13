"""待审记忆队列操作层测试（设计决策 D-30，SGME 2.0；超期语义按 D21-22 改）。

L2 提炼会产出 needs_review=1 的记忆（D-23 待审闸门）：不进主注入、不进人格
证据，只在本队列可见，等待人工放行（approve）或拒绝（reject）。D21-22 起
「7 天保守直存」删除：超期未处理的只能按配置转 `inferred` 低权注入或丢弃，
**不得自动升格为已确认**。

测试策略：tmp 目录建真实 memory.db schema（db.connect_memory，含 2.0 迁移
补列 needs_review/notes 等），插入可控 created_at/needs_review 的记忆行，
对 operations.review 的各操作函数做行为断言（含 D2 批量拒绝）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from sgme.data import db
from sgme.operations import review
from sgme.operations.errors import InvalidArgs


# ---------- 夹具辅助 ----------

def _iso(days_ago: float = 0.0) -> str:
    """相对当前的 UTC ISO 时间戳（库内定宽格式，字典序 == 时间序）。"""
    dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_conn(tmp_path):
    """建真实 memory.db schema（connect_memory 负责建表 + 2.0 列迁移）。"""
    return db.connect_memory(tmp_path / "data")


def _insert_dim(conn, dim_id: str) -> None:
    """注册维度（memory_tags 外键要求 dimension_registry 先有行）。"""
    conn.execute(
        "INSERT OR IGNORE INTO dimension_registry"
        "(id, display_name, category, time_velocity, active, created_at) "
        "VALUES (?, ?, 'persona', 'static', 1, ?)",
        (dim_id, dim_id, _iso()),
    )


def _insert_memory(
    conn,
    memory_id: str,
    *,
    days_ago: float = 0.0,
    needs_review: int = 1,
    status: str = "active",
    notes: str | None = None,
    dimensions: tuple[str, ...] = (),
    priority: int = 50,
    certainty: str | None = None,
    evidence_count: int = 0,
) -> None:
    """按测试需要插入一条记忆（可选打维度标签，tag 前先注册维度）。"""
    conn.execute(
        "INSERT INTO memories(memory_id, content, memory_type, priority, time_velocity, "
        "created_at, updated_at, status, needs_review, notes, certainty, evidence_count) "
        "VALUES (?, ?, 'persona', ?, 'static', ?, ?, ?, ?, ?, ?, ?)",
        (
            memory_id, f"内容-{memory_id}", priority, _iso(days_ago), _iso(),
            status, needs_review, notes, certainty, evidence_count,
        ),
    )
    for dim in dimensions:
        _insert_dim(conn, dim)
        conn.execute(
            "INSERT INTO memory_tags(memory_id, dimension_id) VALUES (?, ?)",
            (memory_id, dim),
        )
    conn.commit()


# ---------- list_pending：待审列表 ----------

class TestListPending:
    def test_returns_only_pending_active_sorted_desc(self, tmp_path):
        """只返回 needs_review=1 且 status='active' 的记忆，按 created_at 倒序。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "old", days_ago=2.0)
        _insert_memory(conn, "new", days_ago=1.0)
        _insert_memory(conn, "approved", needs_review=0)    # 已放行 → 不在队列
        _insert_memory(conn, "rejected", status="rejected")  # 已拒绝 → 不在队列

        out = review.list_pending(conn)

        assert out.data["total"] == 2
        assert [it["memory_id"] for it in out.data["items"]] == ["new", "old"]

    def test_pagination_limit_offset(self, tmp_path):
        """limit/offset 分页：total 始终是过滤后总数，不受分页影响。"""
        conn = _make_conn(tmp_path)
        for i, age in enumerate((3.0, 2.0, 1.0)):
            _insert_memory(conn, f"m{i}", days_ago=age)

        page1 = review.list_pending(conn, limit=2, offset=0)
        page2 = review.list_pending(conn, limit=2, offset=2)

        assert page1.data["total"] == 3 and len(page1.data["items"]) == 2
        assert [it["memory_id"] for it in page1.data["items"]] == ["m2", "m1"]
        assert page2.data["total"] == 3 and len(page2.data["items"]) == 1
        assert page2.data["items"][0]["memory_id"] == "m0"

    def test_dimension_filter_via_memory_tags(self, tmp_path):
        """dimension 过滤走 memory_tags 关联；不过滤时全量返回。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "with_dim", dimensions=("identity",))
        _insert_memory(conn, "other", dimensions=("preferences",))

        out = review.list_pending(conn, dimension="identity")

        assert out.data["total"] == 1
        assert out.data["items"][0]["memory_id"] == "with_dim"

    def test_pending_items_include_dimensions(self, tmp_path):
        """B292：列表一次批量带出 dimensions（WebUI 不再逐条补全）。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "with_dim", dimensions=("identity",))
        _insert_memory(conn, "no_dim")
        out = review.list_pending(conn)
        by = {it["memory_id"]: it for it in out.data["items"]}
        assert by["with_dim"]["dimensions"] == ["identity"]
        assert by["no_dim"]["dimensions"] == []
        assert review.list_pending(conn).data["total"] == 2


# ---------- approve：人工放行 ----------

class TestApprove:
    def test_approve_clears_needs_review(self, tmp_path):
        """放行 = 置 needs_review=0，记忆回到正常可见状态。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1")

        out = review.approve(conn, "m1")

        assert out.ok is True and out.data["memory_id"] == "m1"
        row = conn.execute(
            "SELECT needs_review, status FROM memories WHERE memory_id='m1'"
        ).fetchone()
        assert row["needs_review"] == 0 and row["status"] == "active"
        # 放行后退出待审队列
        assert review.list_pending(conn).data["total"] == 0

    def test_approve_with_note_appends_to_notes(self, tmp_path):
        """note 非空时写入 notes 列（含放行时间戳，可读回原文）。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1")

        out = review.approve(conn, "m1", note="用户确认过，放心")

        assert out.ok is True
        notes = conn.execute(
            "SELECT notes FROM memories WHERE memory_id='m1'"
        ).fetchone()[0]
        assert "用户确认过，放心" in notes

    def test_approve_without_note_leaves_notes_untouched(self, tmp_path):
        """note 为 None 时不写 notes（原值保持）。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1", notes="既有备注")

        review.approve(conn, "m1")

        notes = conn.execute(
            "SELECT notes FROM memories WHERE memory_id='m1'"
        ).fetchone()[0]
        assert notes == "既有备注"

    def test_approve_not_found(self, tmp_path):
        """不存在的记忆 → ok=False + error=not_found。"""
        conn = _make_conn(tmp_path)
        out = review.approve(conn, "ghost")

        assert out.ok is False and out.error_code == "ERR_NOT_FOUND"

    def test_approve_idempotent(self, tmp_path):
        """幂等：已放行的记忆再放行不报错、notes 不重复追加。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1")
        review.approve(conn, "m1", note="第一次放行")

        out = review.approve(conn, "m1", note="第二次放行")

        assert out.ok is True and out.data["memory_id"] == "m1"
        notes = conn.execute(
            "SELECT notes FROM memories WHERE memory_id='m1'"
        ).fetchone()[0]
        assert notes.count("第一次放行") == 1
        assert "第二次放行" not in notes


# ---------- batch_reject：批量拒绝（D2，2026-11-05） ----------

class TestBatchReject:
    def test_all_success_counts_and_statuses(self, tmp_path):
        """一次调用全部拒绝：逐条 ok + rejected/failed 计数，理由落到每行。"""
        conn = _make_conn(tmp_path)
        for mid in ("m1", "m2", "m3"):
            _insert_memory(conn, mid)

        out = review.batch_reject(conn, ["m1", "m2", "m3"], "批量清理")

        assert out.ok is True
        assert out.data["rejected"] == 3 and out.data["failed"] == 0
        assert [r["memory_id"] for r in out.data["results"]] == ["m1", "m2", "m3"]
        assert all(r["ok"] for r in out.data["results"])
        rows = conn.execute(
            "SELECT memory_id, status, reject_reason FROM memories ORDER BY memory_id"
        ).fetchall()
        assert [(r["status"], r["reject_reason"]) for r in rows] == [
            ("rejected", "批量清理"), ("rejected", "批量清理"), ("rejected", "批量清理"),
        ]

    def test_partial_failure_does_not_abort_batch(self, tmp_path):
        """中间一条不存在：其余照常拒绝，失败条目带 error/error_code。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1")
        _insert_memory(conn, "m2")

        out = review.batch_reject(conn, ["m1", "ghost", "m2"], "x")

        by_id = {r["memory_id"]: r for r in out.data["results"]}
        assert out.data["rejected"] == 2 and out.data["failed"] == 1
        assert by_id["ghost"]["ok"] is False
        assert by_id["ghost"]["error_code"] == "ERR_NOT_FOUND"
        assert conn.execute(
            "SELECT COUNT(*) FROM memories WHERE status='rejected'"
        ).fetchone()[0] == 2

    def test_empty_or_missing_list_raises_invalid_args(self, tmp_path):
        """空数组 / None / 字符串 → InvalidArgs（入口层翻 400），不做部分成功。"""
        conn = _make_conn(tmp_path)
        for bad in ([], None, "m1"):
            try:
                review.batch_reject(conn, bad, "x")
            except InvalidArgs:
                continue
            raise AssertionError(f"应抛 InvalidArgs: {bad!r}")

    def test_over_limit_raises_invalid_args(self, tmp_path, monkeypatch):
        """超过 MAX_BATCH_REJECT → InvalidArgs（防单请求放大）。"""
        conn = _make_conn(tmp_path)
        monkeypatch.setattr(review, "MAX_BATCH_REJECT", 2)
        try:
            review.batch_reject(conn, ["a", "b", "c"], "x")
        except InvalidArgs as e:
            assert "2" in e.message
        else:
            raise AssertionError("超上限应抛 InvalidArgs")

    def test_invalid_items_reported_per_item(self, tmp_path):
        """数组里夹空串/数字：只记该条失败，合法条目照常拒绝。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1")

        out = review.batch_reject(conn, ["m1", "", 123], "x")

        assert out.data["rejected"] == 1 and out.data["failed"] == 2
        assert all(
            r["error_code"] == "ERR_INVALID_ARGS"
            for r in out.data["results"] if not r["ok"]
        )

    def test_idempotent_second_call_keeps_first_reason(self, tmp_path):
        """幂等：重复拒绝同一 id 仍算成功，但不覆盖首次理由（与单条同口径）。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1")
        review.batch_reject(conn, ["m1"], "第一次")

        out = review.batch_reject(conn, ["m1"], "第二次")

        assert out.data["rejected"] == 1 and out.data["failed"] == 0
        assert conn.execute(
            "SELECT reject_reason FROM memories WHERE memory_id='m1'"
        ).fetchone()[0] == "第一次"


# ---------- reject：人工拒绝 ----------

class TestReject:
    def test_reject_sets_status_and_reason(self, tmp_path):
        """拒绝 = status='rejected' + reject_reason（软删，可溯源可恢复）。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1")

        out = review.reject(conn, "m1", "事实有误")

        assert out.ok is True and out.data["memory_id"] == "m1"
        row = conn.execute(
            "SELECT status, reject_reason, rejected_at FROM memories WHERE memory_id='m1'"
        ).fetchone()
        assert row["status"] == "rejected"
        assert row["reject_reason"] == "事实有误"
        assert row["rejected_at"]  # 留痕：拒绝时刻
        # 拒绝后退出待审队列
        assert review.list_pending(conn).data["total"] == 0

    def test_reject_not_found(self, tmp_path):
        """不存在的记忆 → ok=False + error=not_found。"""
        conn = _make_conn(tmp_path)
        out = review.reject(conn, "ghost", "原因")

        assert out.ok is False and out.error_code == "ERR_NOT_FOUND"

    def test_reject_idempotent(self, tmp_path):
        """幂等：已拒绝的记忆再拒绝不报错、reason 不被覆盖（保留首次理由）。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1")
        review.reject(conn, "m1", "第一次理由")

        out = review.reject(conn, "m1", "第二次理由")

        assert out.ok is True and out.data["memory_id"] == "m1"
        reason = conn.execute(
            "SELECT reject_reason FROM memories WHERE memory_id='m1'"
        ).fetchone()[0]
        assert reason == "第一次理由"


# ---------- auto_resolve_expired：超期转低权注入 / 丢弃（D21-22） ----------
#
# D21-22 删除「7 天保守直存」：超期不得把 needs_review 直接清零当成已放行
# （那等于自动升格为已确认）。只能按配置转 `inferred` 低权注入或丢弃。

class TestAutoResolveExpired:
    def test_six_days_not_resolved(self, tmp_path):
        """6 天前的待审记忆：未超 7 天期限，不消化。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1", days_ago=6.0)

        out = review.auto_resolve_expired(conn, days=7)

        assert out.ok is True and out.data["resolved"] == 0
        row = conn.execute(
            "SELECT needs_review, notes FROM memories WHERE memory_id='m1'"
        ).fetchone()
        assert row["needs_review"] == 1
        assert row["notes"] is None  # 未动 notes

    def test_eight_days_default_low_weight(self, tmp_path):
        """8 天前的待审记忆：默认转 inferred 低权注入，不是「保守直存放行」。"""
        conn = _make_conn(tmp_path)
        _insert_memory(
            conn, "m1", days_ago=8.0, notes="既有备注",
            priority=80, certainty="stated",
        )

        out = review.auto_resolve_expired(conn, days=7)

        assert out.ok is True
        assert out.data["resolved"] == 1
        assert out.data["action"] == "low_weight"
        assert out.data["low_weight"] == 1 and out.data["discarded"] == 0
        row = conn.execute(
            "SELECT needs_review, status, certainty, priority, notes "
            "FROM memories WHERE memory_id='m1'"
        ).fetchone()
        assert row["needs_review"] == 0, "转低权后离开待审队列"
        assert row["status"] == "active", "低权注入不是丢弃"
        assert row["certainty"] == "inferred", "超期只能转 inferred，不得升格 confirmed"
        assert row["priority"] == review.DEFAULT_LOW_WEIGHT_PRIORITY
        assert review.PENDING_EVIDENCE_MARK in row["notes"]
        assert "既有备注" in row["notes"]
        assert "保守直存" not in row["notes"], "旧语义不得残留"

    def test_explicit_discard_action(self, tmp_path):
        """显式 action=discard：超期待审行软删（status=rejected），可恢复。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1", days_ago=8.0, certainty="tentative")

        out = review.auto_resolve_expired(conn, days=7, action="discard")

        assert out.ok is True
        assert out.data["resolved"] == 1
        assert out.data["action"] == "discard"
        assert out.data["discarded"] == 1 and out.data["low_weight"] == 0
        row = conn.execute(
            "SELECT needs_review, status, reject_reason, certainty, notes "
            "FROM memories WHERE memory_id='m1'"
        ).fetchone()
        assert row["needs_review"] == 0
        assert row["status"] == "rejected", "丢弃 = 软删，不物理删除"
        assert review.PENDING_EVIDENCE_MARK in row["reject_reason"]
        assert review.PENDING_EVIDENCE_MARK in row["notes"]
        assert row["certainty"] == "tentative", "丢弃不改 certainty（保留原值可审计）"

    def test_action_read_from_config(self, tmp_path):
        """未显式传 action 时读配置 l3_adjudicate.pending_evidence.expire_action。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1", days_ago=8.0)
        cfg = {"l3_adjudicate": {"pending_evidence": {"expire_action": "discard"}}}

        out = review.auto_resolve_expired(conn, days=7, cfg=cfg)

        assert out.data["action"] == "discard"
        assert out.data["discarded"] == 1

    def test_invalid_action_rejected(self, tmp_path):
        """非法 action（如 approve）必须显式报错，不许静默按默认执行。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1", days_ago=8.0)

        with pytest.raises(InvalidArgs):
            review.auto_resolve_expired(conn, days=7, action="approve")

        row = conn.execute(
            "SELECT needs_review FROM memories WHERE memory_id='m1'"
        ).fetchone()
        assert row["needs_review"] == 1, "参数非法时不得动任何行"

    def test_resolves_only_expired_among_mixed_ages(self, tmp_path):
        """混合时长：只消化超期行，6 天的保持待审；返回计数为超期行数。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "old1", days_ago=10.0)
        _insert_memory(conn, "old2", days_ago=8.0)
        _insert_memory(conn, "young", days_ago=6.0)

        out = review.auto_resolve_expired(conn, days=7)

        assert out.ok is True and out.data["resolved"] == 2
        remaining = review.list_pending(conn)
        assert remaining.data["total"] == 1
        assert remaining.data["items"][0]["memory_id"] == "young"
        # 已消化行不再出现在任何过滤结果的待审队列
        assert review.list_pending(conn, dimension=None).data["items"]

    def test_mark_is_deduped(self, tmp_path):
        """标记去重：notes 已含 PENDING_EVIDENCE 超期串时不再重复追加。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1", days_ago=8.0, notes="既有备注")
        conn.execute(
            "UPDATE memories SET notes = ? WHERE memory_id = 'm1'",
            (f"既有备注\n[{_iso()}] {review.PENDING_EVIDENCE_MARK} 超期：转 inferred 低权注入",),
        )
        conn.commit()

        out = review.auto_resolve_expired(conn, days=7)

        assert out.ok is True and out.data["resolved"] == 1
        notes = conn.execute(
            "SELECT notes FROM memories WHERE memory_id='m1'"
        ).fetchone()[0]
        assert notes.count(review.PENDING_EVIDENCE_MARK) == 1
        assert "既有备注" in notes

    def test_rerun_is_noop(self, tmp_path):
        """幂等：消化完成后重跑返回 {"resolved": 0}，notes 不变。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1", days_ago=8.0, notes="既有备注")

        first = review.auto_resolve_expired(conn, days=7)
        notes_after_first = conn.execute(
            "SELECT notes FROM memories WHERE memory_id='m1'"
        ).fetchone()[0]
        second = review.auto_resolve_expired(conn, days=7)

        assert first.ok is True and first.data["resolved"] == 1 and second.data["resolved"] == 0
        assert conn.execute(
            "SELECT notes FROM memories WHERE memory_id='m1'"
        ).fetchone()[0] == notes_after_first

    def test_default_days_is_seven(self, tmp_path):
        """days 缺省 = 7（契约默认值）。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "m1", days_ago=8.0)

        out = review.auto_resolve_expired(conn)

        assert out.ok is True and out.data["resolved"] == 1

    def test_skips_rejected_rows(self, tmp_path):
        """T-519 R2：只处置 status='active' —— 已软删的超期待审行不许再被动一次。

        旧 SQL 只按 needs_review + created_at 取行，生产超期 89 条里 12 条已是
        rejected；对它们改 certainty/priority 会把「已删行」再动一遍且不可还原。
        """
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "live", days_ago=8.0)
        _insert_memory(conn, "gone", days_ago=8.0, status="rejected")

        out = review.auto_resolve_expired(conn, days=7)

        assert out.ok is True
        assert out.data["resolved"] == 1
        assert out.data["candidates"] == 1, "候选口径不含 rejected 行"
        row = conn.execute(
            "SELECT needs_review, certainty, status FROM memories WHERE memory_id='gone'"
        ).fetchone()
        assert row["needs_review"] == 1, "已软删行不得被消化"
        assert row["status"] == "rejected"

    def test_dry_run_counts_without_writing(self, tmp_path):
        """T-519 观察态：dry_run=True 只报候选数，一行都不改。"""
        conn = _make_conn(tmp_path)
        _insert_memory(conn, "old1", days_ago=10.0)
        _insert_memory(conn, "old2", days_ago=8.0)
        _insert_memory(conn, "young", days_ago=6.0)

        out = review.auto_resolve_expired(conn, days=7, dry_run=True)

        assert out.ok is True
        assert out.data["dry_run"] is True
        assert out.data["candidates"] == 2
        assert out.data["resolved"] == 0
        still_pending = review.list_pending(conn).data["total"]
        assert still_pending == 3, "观察态不得清任何 needs_review"
        assert conn.execute(
            "SELECT count(*) FROM memories WHERE notes LIKE '%PENDING_EVIDENCE%'"
        ).fetchone()[0] == 0, "观察态不得写任何标记"


def test_auto_resolve_records_old_values_in_notes(tmp_path):
    """处置必须把被覆盖字段的原值写进 notes（灰度默认开的前提）。

    2026-12-13：`dream.auto_resolve.enabled` 与 `dream.skill_verified.enabled` 由
    「出厂关」改「默认开」。之所以能开，是因为 `low_weight` 会覆盖
    certainty / priority / updated_at——原实现旧值不留痕、`unreject` 只恢复 status，
    等于不可逆；现在两条处置路径都把原值追加进 notes，可手工还原。
    """
    conn = _make_conn(tmp_path)
    _insert_memory(
        conn, "aging", days_ago=30.0, priority=88,
        certainty="confirmed", notes="原始备注",
    )

    out = review.auto_resolve_expired(conn, days=7, action="low_weight")
    assert out.data["low_weight"] == 1

    row = conn.execute(
        "SELECT certainty, priority, notes FROM memories WHERE memory_id='aging'"
    ).fetchone()
    assert row["certainty"] == "inferred"
    assert row["priority"] <= 88, "只降不升"
    notes = str(row["notes"])
    assert "原始备注" in notes, "原 notes 不得被丢弃"
    assert "原值 certainty=confirmed" in notes, f"缺原 certainty 留痕：{notes}"
    assert "priority=88" in notes, f"缺原 priority 留痕：{notes}"
    assert "updated_at=" in notes, f"缺原 updated_at 留痕：{notes}"


def test_auto_resolve_discard_records_old_values(tmp_path):
    """discard 路径同样留原值痕（软删可恢复，但恢复前得知道原 certainty/priority）。"""
    conn = _make_conn(tmp_path)
    _insert_memory(conn, "drop", days_ago=20.0, priority=70, certainty="confirmed")

    out = review.auto_resolve_expired(conn, days=7, action="discard")
    assert out.data["discarded"] == 1

    row = conn.execute(
        "SELECT status, reject_reason, notes FROM memories WHERE memory_id='drop'"
    ).fetchone()
    assert row["status"] == "rejected"
    notes = str(row["notes"])
    assert "原值 certainty=confirmed" in notes and "priority=70" in notes
