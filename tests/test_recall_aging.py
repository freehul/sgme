"""D-73 测试：召回加固的幂律有效期放大 + TTL 处置审计（recall_aging）。

- compute_ttl_multiplier：幂律放大、单调递增、上限 cap（默认 3×）、recall_count<=0 归一
- 放大逻辑由消费者内联调用 compute_ttl_multiplier（原公开函数已删除，2026-12-07 对齐审计）
- ensure_ttl_disposition_table：审计表建表幂等（重复建无害）
- record_disposition：五种合法处置写入；非法值抛 ValueError
"""
from __future__ import annotations

import math

import pytest

from sgme.engine.recall_aging import (
    compute_ttl_multiplier,
)

# 放大系数基准值（1 + log2(1+n) * 0.5 的关键锚点，用于 Green 后防公式漂移）
_CASES = {0: 1.0, 1: 1.5, 3: 2.0, 7: 2.5, 15: 3.0}


@pytest.mark.parametrize(("recall_count", "expected"), sorted(_CASES.items()))
def test_multiplier_formula_anchors(recall_count: int, expected: float):
    """锚点值：1 + log2(1+n)*0.5——n=1→1.5、n=7→2.5、n=15→3.0（恰好顶到上限）。"""
    assert compute_ttl_multiplier(recall_count) == pytest.approx(expected)


def test_multiplier_nonpositive_recall_is_one():
    """recall_count<=0（未命中/非法输入）→ 1.0（不放大也不缩小）。"""
    assert compute_ttl_multiplier(0) == 1.0
    assert compute_ttl_multiplier(-5) == 1.0


def test_multiplier_monotonically_increasing():
    """单调递增：命中越多放大越大，绝不回落。"""
    counts = [0, 1, 2, 3, 4, 5, 8, 13, 21, 50, 100, 1000]
    values = [compute_ttl_multiplier(n) for n in counts]
    assert all(b >= a for a, b in zip(values, values[1:]))
    # cap 之前严格递增；到达 cap 后恒等于 cap（平台期不再增）
    capped = [v for v in values if v >= 3.0]
    below = [v for v in values if v < 3.0]
    assert all(b > a for a, b in zip(below, below[1:]))
    assert capped and all(v == 3.0 for v in capped)
    assert below == values[: len(below)]  # cap 值只出现在序列尾部


def test_multiplier_capped_at_three():
    """上限 3×：无限命中也不会超过默认 cap=3.0。"""
    for n in (16, 63, 100, 10_000, 10**9):
        assert compute_ttl_multiplier(n) == pytest.approx(3.0)
        assert compute_ttl_multiplier(n) <= 3.0


def test_multiplier_custom_cap():
    """自定义 cap 同样封顶（cap=2.0 → 最大 2.0；cap=1.0 → 恒 1.0）。"""
    assert compute_ttl_multiplier(100, cap=2.0) == pytest.approx(2.0)
    assert compute_ttl_multiplier(0, cap=2.0) == pytest.approx(1.0)
    assert compute_ttl_multiplier(1, cap=1.0) == pytest.approx(1.0)
    assert compute_ttl_multiplier(1000, cap=1.0) == pytest.approx(1.0)


def test_multiplier_custom_coefficient_and_base():
    """D-73 标定参数可覆盖：coefficient/base 生效且仍受 cap 约束。"""
    # base=10、coefficient=1：n=99 → 1 + log10(100)*1 = 3.0（cap）
    assert compute_ttl_multiplier(99, cap=3.0, coefficient=1.0, base=10.0) == pytest.approx(3.0)
    # 同参数 n=9 → 1 + log10(10) = 2.0
    assert compute_ttl_multiplier(9, cap=3.0, coefficient=1.0, base=10.0) == pytest.approx(2.0)
    # 非法参数回落默认：base=1 不可用 → 退回 base=2、c=0.5
    assert compute_ttl_multiplier(7, base=1.0) == pytest.approx(2.5)


def test_resolve_params_defaults_and_override():
    """ttl.recall_aging 缺省 0.5/2/3.0；合法覆盖生效，非法值回落。"""
    from sgme.engine.recall_aging import resolve_params

    assert resolve_params(None) == {"coefficient": 0.5, "base": 2.0, "cap": 3.0}
    cfg = {"ttl": {"recall_aging": {"coefficient": 0.4, "base": 2.0, "cap": 2.5}}}
    assert resolve_params(cfg) == {"coefficient": 0.4, "base": 2.0, "cap": 2.5}
    bad = {"ttl": {"recall_aging": {"coefficient": -1, "base": 1, "cap": 0}}}
    assert resolve_params(bad) == {"coefficient": 0.5, "base": 2.0, "cap": 3.0}


def test_merge_ttl_config_accepts_calibrated_keys():
    """配置合并层认 ttl.recall_aging 与 meaning_anchor.weights（D-73/D-50）。"""
    from sgme.config import _merge_ttl_config

    merged = _merge_ttl_config({
        "recall_aging": {"coefficient": 0.4, "base": 2.0, "cap": 2.5},
        "meaning_anchor": {"weights": {"stability": 0.1, "bogus": 9}},
    })
    assert merged["recall_aging"] == {"coefficient": 0.4, "base": 2.0, "cap": 2.5}
    assert merged["meaning_anchor"]["weights"]["stability"] == 0.1
    assert "bogus" not in merged["meaning_anchor"]["weights"]
    # 默认权重表不被用户配置原地污染
    from sgme.config import DEFAULT_TTL_CONFIG

    assert DEFAULT_TTL_CONFIG["meaning_anchor"]["weights"]["stability"] == 0.20


def test_multiplier_returns_float():
    """契约：返回 float。"""
    assert isinstance(compute_ttl_multiplier(7), float)


# ============ 测试 fixture（供下方 TTL 处置测试用） ============


@pytest.fixture
def mem_conn(tmp_path):
    from sgme.data import db as db_mod

    conn = db_mod.connect_memory(tmp_path)
    yield conn
    conn.close()


# ============ ensure_ttl_disposition_table / record_disposition ============


def test_ensure_ttl_disposition_table_creates_schema(mem_conn):
    """建表：ttl_disposition 存在且含契约约定的全部列。"""
    from sgme.engine.recall_aging import ensure_ttl_disposition_table

    ensure_ttl_disposition_table(mem_conn)
    row = mem_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='ttl_disposition'"
    ).fetchone()
    assert row is not None
    cols = {r[1] for r in mem_conn.execute("PRAGMA table_info(ttl_disposition)")}
    # 2026-11-04：D-73 加固来源列 reason 随迁移阶段 1 进正式表
    assert cols == {"id", "memory_id", "disposition", "reason", "m_score", "renew_count",
                    "old_expire_at", "new_expire_at", "created_at"}


def test_ensure_ttl_disposition_table_idempotent(mem_conn):
    """重复建表无害：连调两次不抛错、结构不变。"""
    from sgme.engine.recall_aging import ensure_ttl_disposition_table

    ensure_ttl_disposition_table(mem_conn)
    ensure_ttl_disposition_table(mem_conn)  # 第二次必须安静通过
    assert mem_conn.execute(
        "SELECT COUNT(*) FROM ttl_disposition"
    ).fetchone()[0] == 0


@pytest.mark.parametrize("disposition", ["valid_expired", "renewed", "anchor", "sleeping", "archived"])
def test_record_disposition_accepts_valid(mem_conn, disposition):
    """五种合法处置各写一行，字段完整落库。"""
    from sgme.engine.recall_aging import ensure_ttl_disposition_table, record_disposition

    ensure_ttl_disposition_table(mem_conn)
    record_disposition(
        mem_conn, "mem-x", disposition,
        old_expire_at="2026-10-25T00:00:00Z", new_expire_at="2026-12-25T00:00:00Z",
        m_score=0.75, renew_count=2,
    )
    row = mem_conn.execute(
        "SELECT memory_id, disposition, m_score, renew_count, old_expire_at, new_expire_at "
        "FROM ttl_disposition WHERE disposition=?",
        (disposition,),
    ).fetchone()
    assert row is not None
    assert tuple(row) == ("mem-x", disposition, 0.75, 2,
                          "2026-10-25T00:00:00Z", "2026-12-25T00:00:00Z")
    created = mem_conn.execute(
        "SELECT created_at FROM ttl_disposition WHERE disposition=?", (disposition,)
    ).fetchone()[0]
    assert created  # 落库时自动补 created_at


def test_record_disposition_defaults(mem_conn):
    """m_score/renew_count 缺省 0.0/0；old/new_expire_at 允许 None。"""
    from sgme.engine.recall_aging import ensure_ttl_disposition_table, record_disposition

    ensure_ttl_disposition_table(mem_conn)
    record_disposition(mem_conn, "mem-y", "sleeping", None, None)
    row = mem_conn.execute(
        "SELECT m_score, renew_count, old_expire_at, new_expire_at "
        "FROM ttl_disposition WHERE memory_id='mem-y'"
    ).fetchone()
    assert tuple(row) == (0.0, 0, None, None)


@pytest.mark.parametrize("bad", ["deleted", "purge", "", "RENEWED", "expired"])
def test_record_disposition_rejects_invalid(mem_conn, bad):
    """非法 disposition 一律 ValueError（大小写敏感、不静默纠错）。"""
    from sgme.engine.recall_aging import ensure_ttl_disposition_table, record_disposition

    ensure_ttl_disposition_table(mem_conn)
    with pytest.raises(ValueError):
        record_disposition(mem_conn, "mem-z", bad, None, None)
    # 拒绝后不落任何行
    assert mem_conn.execute("SELECT COUNT(*) FROM ttl_disposition").fetchone()[0] == 0


def test_multiplier_log_math_sanity():
    """公式数学自检：log2(1+1)=1 → 1.5（防实现偏离幂律定义）。"""
    assert compute_ttl_multiplier(1) == pytest.approx(1 + math.log2(2) * 0.5)
