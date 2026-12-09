"""T-503：L1 单条/单回合超限硬切测试（先红后绿）。

覆盖两类缺陷（sgme/engine/l2_extraction.py）：
  A 单条消息自身 > chunk_size 时不切（cur 为空时判断短路）→ 整块撑爆模型窗口（400）
  B 切块后无条件保留上一条做重叠 → 大条叠加，块体积再翻倍

审查补强用例（2026-12-09 责任审查员裁定）：
  - [小, 小, 超限] 序列不得丢消息（原伪代码在硬切分支丢了已累积的 cur）
  - 内容守恒：所有块的 content 去标记后拼接 == 原拼接
  - hard_split=False 时与旧实现逐字节一致（回退闸）
  - 重叠只在「放得下」时保留
  - 病态 chunk_size（< 700）下段长不得反超 chunk_size
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sgme.engine import l2_extraction as l2  # noqa: E402

HEAD = l2._HARD_SPLIT_HEAD
TAIL = l2._HARD_SPLIT_TAIL


def msg(seq: int, role: str, content: str, ts: str = "2026-12-09T00:00:00Z"):
    return SimpleNamespace(seq=seq, role=role, timestamp=ts, content=content)


def fmt_size(msgs) -> int:
    """与生产 _size() 同口径：header + 4 + content。"""
    total = 0
    for m in msgs:
        header = f"[msg#{m.seq}] {m.timestamp} {m.role}:"
        total += len(header) + 4 + len(m.content or "")
    return total


def strip_marks(msgs) -> str:
    """去掉硬切标记后拼接 content，用于内容守恒断言。"""
    out = []
    for m in msgs:
        c = m.content or ""
        if c.startswith(HEAD):
            c = c[len(HEAD):]
        if c.endswith(TAIL):
            c = c[: -len(TAIL)]
        out.append(c)
    return "".join(out)


# ── 1. 单条超限必须被切，且每块不超 chunk_size ──────────────────────


def test_single_huge_message_is_split():
    chunk_size = 3000
    big = "啊" * 15000
    chunks = l2.chunk_messages_by_turn([msg(1, "user", big)], chunk_size=chunk_size)

    assert len(chunks) > 1, "单条 15000 字符必须被切成多块"
    for c in chunks:
        assert fmt_size(c) <= chunk_size, f"块格式化后 {fmt_size(c)} 超过 {chunk_size}"


# ── 2. 内容守恒（去标记后逐字相等，含中英文混排）────────────────────


def test_content_preserved_across_marks():
    body = ("中文段落。" * 400) + ("english sentence. " * 300)
    chunks = l2.chunk_messages_by_turn([msg(1, "user", body)], chunk_size=3000)
    rebuilt = strip_marks([m for c in chunks for m in c])
    assert rebuilt == body, "硬切后内容必须逐字守恒（不许丢字符）"


# ── 3. 标记与元信息保留 ────────────────────────────────────────────


def test_marks_and_metadata_kept():
    chunks = l2.chunk_messages_by_turn([msg(7, "assistant", "x" * 9000)], chunk_size=3000)
    flat = [m for c in chunks for m in c]
    assert len(flat) >= 3
    assert flat[0].content.endswith(TAIL)          # 首段有尾标
    assert flat[-1].content.startswith(HEAD)       # 末段有头标
    assert all(m.role == "assistant" for m in flat)
    assert all(m.seq == 7 and m.timestamp for m in flat)


# ── 4/5. 边界：恰好 limit 不切，limit+1 切两段 ─────────────────────


def test_boundary_not_split_and_split():
    """边界在 `_split_oversized` 层判：content 长度 > limit 才切。

    注：`chunk_messages_by_turn` 只在整块 > chunk_size×1.5 时才交给它，
    所以直接用 `_split_oversized` 验边界。
    """
    chunk_size, overhead = 3000, 200
    limit = chunk_size - overhead

    exact = l2._split_oversized([msg(1, "user", "a" * limit)], chunk_size, overhead=overhead)
    assert len(exact) == 1, "恰好等于 limit 时不应切分"

    over = l2._split_oversized([msg(1, "user", "a" * (limit + 1))], chunk_size, overhead=overhead)
    assert len(over) == 2, "超过 limit 一个字符应切成两段"
    for c in over:
        assert fmt_size(c) <= chunk_size


# ── 6. 正常（较小）消息行为不变 ────────────────────────────────────


def test_normal_turns_unchanged():
    msgs = [msg(i, "user" if i % 2 == 0 else "assistant", "短消息" * 20) for i in range(1, 7)]
    chunks = l2.chunk_messages_by_turn(msgs, chunk_size=3000)
    assert len(chunks) == 1
    assert [m.seq for m in chunks[0]] == [1, 2, 3, 4, 5, 6]


# ── 7. 重叠只在放得下时保留（缺陷 B 回归）──────────────────────────


def test_no_overlap_when_previous_too_large():
    # 两条都接近上限：旧实现会把上一条塞进下一块 → 叠加超限
    a = msg(1, "user", "a" * 2800)
    b = msg(2, "assistant", "b" * 2800)
    chunks = l2._split_oversized([a, b], 3000, hard_split=True, overhead=200)
    for c in chunks:
        assert fmt_size(c) <= 3000, f"重叠导致块超限：{fmt_size(c)}"
    # 不得出现「a、b 同时在两块里」
    ids = [[m.seq for m in c] for c in chunks]
    assert ids.count([1, 2]) == 0


# ── 8. 回退闸：hard_split=False 与旧实现逐字节一致（审查必改 #2）──


def test_legacy_behaviour_when_disabled():
    a = msg(1, "user", "a" * 6284)
    b = msg(2, "assistant", "b" * 4016)
    new_off = l2._split_oversized([a, b], 3000, hard_split=False)
    legacy = l2._split_oversized_legacy([a, b], 3000)
    assert [[m.seq for m in c] for c in new_off] == [[m.seq for m in c] for c in legacy]
    assert [m.content for c in new_off for m in c] == [m.content for c in legacy for m in c]


# ── 9. 空消息不炸 ─────────────────────────────────────────────────


def test_empty_messages_safe():
    chunks = l2.chunk_messages_by_turn([msg(1, "user", "")], chunk_size=3000)
    assert len(chunks) == 1
    assert l2.chunk_messages_by_turn([], chunk_size=3000) == []


# ── 10. 审查必改 #1：[小, 小, 超限] 不得丢消息 ────────────────────


def test_small_messages_not_dropped_before_huge_one():
    small1 = msg(1, "user", "小消息一" * 30)
    small2 = msg(2, "assistant", "小消息二" * 30)
    big = msg(3, "user", "大" * 9000)

    chunks = l2.chunk_messages_by_turn([small1, small2, big], chunk_size=3000)
    flat = [m for c in chunks for m in c]
    seqs = [m.seq for m in flat]

    # 两条小消息必须都在，且排在大消息段之前
    assert 1 in seqs and 2 in seqs, "硬切分支不得吞掉已累积的小消息"
    first_big = next(i for i, m in enumerate(flat) if m.seq == 3)
    assert max(i for i, m in enumerate(flat) if m.seq in (1, 2)) < first_big

    # 内容守恒（整链）
    rebuilt = strip_marks(flat)
    assert rebuilt == small1.content + small2.content + big.content


# ── 11. 病态 chunk_size 下段长不反超 ──────────────────────────────


def test_pathological_chunk_size_not_exceeded():
    chunks = l2._split_oversized([msg(1, "user", "z" * 5000)], 600, hard_split=True, overhead=200)
    assert len(chunks) > 1
    for c in chunks:
        assert fmt_size(c) <= 600, f"段长反超 chunk_size：{fmt_size(c)}"


# ── 12. 云端档块长（6000）同样受控 ────────────────────────────────


def test_cloud_chunk_size_6000():
    chunks = l2.chunk_messages_by_turn([msg(1, "user", "云" * 25000)], chunk_size=6000)
    assert len(chunks) >= 4
    for c in chunks:
        assert fmt_size(c) <= 6000


# ── 13. 生产组合回归：多块重叠后同 seq 段不重复入库（格式层可断言）──


def test_no_duplicate_chunks_scenario():
    """生产事故文件同款 [A(6284), B(4016)]：每块在窗内、内容守恒、A 的段不被重复嵌入。"""
    a = msg(1, "user", "A" * 6284)
    b = msg(2, "assistant", "B" * 4016)
    chunks = l2.chunk_messages_by_turn([a, b], chunk_size=3000)
    for c in chunks:
        assert fmt_size(c) <= 3000

    # 内容守恒（硬切会产生同 seq 的多段，这是预期的，不算重复入库）
    rebuilt = strip_marks([m for c in chunks for m in c])
    assert rebuilt == a.content + b.content

    # 关键：不得出现「某一条内容段被原样塞进两个块」（旧重叠策略的形态）
    contents = [m.content for c in chunks for m in c]
    assert len(contents) == len(set(contents)), "同一段内容不得在重叠里重复出现"


# ── 14. 配置层（审查 Q5：修复类开关 fail-closed 方向反转）──────────


def test_config_default_hard_split_enabled():
    """默认必须开：这是事故修复，不是灰度实验。"""
    from sgme import config as sgme_config

    cfg = sgme_config._merge_refine_config(None)
    assert cfg["hard_split"]["enabled"] is True
    assert cfg["hard_split"]["overhead_chars"] == 200


def test_config_invalid_value_keeps_fix_on():
    """非法值必须保持 True（修复生效）+ 不抛异常；绝不退回 False。"""
    from sgme import config as sgme_config

    for bad in ("yes", 1, [], {}, None):
        cfg = sgme_config._merge_refine_config({"hard_split": {"enabled": bad}})
        assert cfg["hard_split"]["enabled"] is True, f"非法值 {bad!r} 不得关掉修复"


def test_config_explicit_false_is_honoured():
    """显式 false 是唯一回退通道（事故应急闸），必须生效。"""
    from sgme import config as sgme_config

    cfg = sgme_config._merge_refine_config({"hard_split": {"enabled": False}})
    assert cfg["hard_split"]["enabled"] is False


def test_config_overhead_validation():
    from sgme import config as sgme_config

    assert sgme_config._merge_refine_config(
        {"hard_split": {"overhead_chars": 300}}
    )["hard_split"]["overhead_chars"] == 300
    # 非法（负数/字符串）→ 保持默认 200
    for bad in (-1, "200", 1.5):
        cfg = sgme_config._merge_refine_config({"hard_split": {"overhead_chars": bad}})
        assert cfg["hard_split"]["overhead_chars"] == 200


def test_config_non_dict_section_safe():
    from sgme import config as sgme_config

    cfg = sgme_config._merge_refine_config({"hard_split": "on"})
    assert cfg["hard_split"]["enabled"] is True
