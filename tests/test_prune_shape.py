# -*- coding: utf-8 -*-
"""tests/test_prune_shape.py：2.1 §6.0-1/2 剪枝形状（tool 保头 + user 豁免 + 逐条台账）。

验收口径：
1. tool drop 模式保留内容头 ``tool_keep_chars``（默认 300）字符——procedural
   提炼（哪些命令/什么参数）靠它，整段抹掉 = 技能库只知道"用过 bash"；
2. user 消息不截断（``user_msg_no_truncate=true``）——用户原话是语义锚；
3. 每次剪枝/截断经 ``ledger`` 回调逐条上报（refine.py 落 l1_truncated）；
4. 不传 ledger（旧调用点）行为不变——零回归。
"""
from __future__ import annotations

from types import SimpleNamespace

from sgme.engine import prune


def _msg(role="user", content="hello", seq=1, tool_name=None):
    return SimpleNamespace(seq=seq, timestamp="2026-11-25T00:00:00Z",
                           role=role, content=content, tool_name=tool_name)


class TestToolKeepHead:
    def test_tool_drop_keeps_head_not_empty(self):
        long_out = "cmd: convert a.mp4 -vf scale=1280:-2 out.mp4\n" + "x" * 900
        msgs = [_msg(role="tool", content=long_out, seq=3, tool_name="bash")]
        out = prune.prune_messages(msgs, {"tool_output": "drop"})
        kept = out[0].content
        assert kept, "drop 模式不再清空为空串（2.1 §6.0-1）"
        assert kept.startswith("cmd: convert"), "保留内容头（调用参数近似段）"
        assert len(kept) <= 300 + len("\n...[截断 N 字符]") + 20, "保留头 ≤ tool_keep_chars + 截断标记"

    def test_tool_drop_zero_keep_chars_legacy(self):
        msgs = [_msg(role="tool", content="output", seq=1, tool_name="bash")]
        out = prune.prune_messages(msgs, {"tool_output": "drop", "tool_keep_chars": 0})
        assert out[0].content == "", "tool_keep_chars=0 → 旧行为（全清空）"

    def test_tool_without_name_dropped_entirely(self):
        msgs = [_msg(role="tool", content="orphan output", seq=1, tool_name=None)]
        out = prune.prune_messages(msgs, {"tool_output": "drop"})
        assert out == []


class TestUserNoTruncate:
    def test_user_long_message_untouched(self):
        long_text = "用户原话：" + "很" * 6000
        msgs = [_msg(role="user", content=long_text, seq=1)]
        out = prune.prune_messages(msgs, {"max_msg_chars": 4000})
        assert out[0].content == long_text, "user 消息不截断（2.1 §6.0-2）"
        assert "截断" not in out[0].content

    def test_assistant_long_message_still_truncated(self):
        long_text = "a" * 6000
        msgs = [_msg(role="assistant", content=long_text, seq=1)]
        out = prune.prune_messages(msgs, {"max_msg_chars": 4000})
        assert len(out[0].content) < 6000

    def test_user_truncate_opt_out(self):
        long_text = "b" * 6000
        msgs = [_msg(role="user", content=long_text, seq=1)]
        out = prune.prune_messages(msgs, {"max_msg_chars": 4000, "user_msg_no_truncate": False})
        assert len(out[0].content) < 6000, "显式关闭豁免 → 旧截断行为"


class TestLedger:
    def test_ledger_records_tool_drop(self):
        entries: list[dict] = []
        msgs = [_msg(role="tool", content="x" * 900, seq=7, tool_name="bash")]
        prune.prune_messages(msgs, {"tool_output": "drop"}, ledger=entries.append)
        assert len(entries) == 1
        e = entries[0]
        assert e["seq"] == 7 and e["role"] == "tool"
        assert e["reason"] == "tool_output"
        assert e["original_chars"] == 900 and e["kept_chars"] > 0

    def test_ledger_records_user_truncation_exempt_only_when_enabled(self):
        entries: list[dict] = []
        msgs = [_msg(role="assistant", content="c" * 6000, seq=2)]
        prune.prune_messages(msgs, {"max_msg_chars": 4000}, ledger=entries.append)
        assert entries[0]["reason"] == "max_msg_chars"
        entries.clear()
        msgs = [_msg(role="user", content="d" * 6000, seq=3)]
        prune.prune_messages(msgs, {"max_msg_chars": 4000}, ledger=entries.append)
        assert entries == [], "user 豁免时不产生台账"

    def test_no_ledger_is_zero_regression(self):
        msgs = [_msg(role="tool", content="y" * 900, seq=1, tool_name="bash"),
                _msg(role="assistant", content="z" * 6000, seq=2)]
        out = prune.prune_messages(msgs, {"tool_output": "drop", "max_msg_chars": 4000})
        assert len(out) == 2  # 不抛错、条数不变（旧调用点不传 ledger）


class TestPlatformInjectionPrefixes:
    """2026-12-07 400 事故回归：平台注入前缀必须匹配**实际格式**。

    背景：旧清单写 ``[PRIOR CONTEXT]`` / ``[ASYNC DELEGATION]``（带闭括号），而平台
    实际写 ``[CONTEXT COMPACTION — REFERENCE ONLY]`` / ``[ASYNC DELEGATION BATCH
    COMPLETE — ...``，前缀全匹配不上 → 47k~192k 字符的压缩块整条进分块，撑爆模型
    上下文窗口（LM Studio 返回 400 exceed_context_size_error）。
    """

    def test_context_compaction_block_dropped(self):
        """上下文压缩块必须整条丢弃（实测最长 192286 字符，100% 超 4000）。"""
        block = "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted\n" + "x" * 50000
        msgs = [_msg(role="user", content=block, seq=4261)]
        out = prune.prune_messages(msgs, None)  # 不传配置 = 走默认清单
        assert out == [], "压缩块必须被默认前缀拦掉"

    def test_async_delegation_variants_dropped(self):
        """三个 ASYNC DELEGATION 变体都要拦住（带内容头的实际格式）。"""
        for head in (
            "[ASYNC DELEGATION BATCH COMPLETE — deleg_c4a18289]",
            "[ASYNC DELEGATION TASK FAILED — deleg_x]",
            "[ASYNC DELEGATION COMPLETE — deleg_y]",
        ):
            msgs = [_msg(role="user", content=head + "\n" + "y" * 8000, seq=1)]
            out = prune.prune_messages(msgs, None)
            assert out == [], f"{head} 应被丢弃"

    def test_user_real_content_never_dropped(self):
        """用户真话前缀不得误伤：OUT-OF-BAND / STILL IN PROGRESS 内含原文，老格式是时间戳头。"""
        for content in (
            "[OUT-OF-BAND USER MESSAGE — a direct message from the user]\nqwen3.8",
            "[STILL IN PROGRESS — the active request restated]\n把这条做完",
            "[Sat 2026-08-15 18:11:30 CST] 可能是因为我的电脑没开机。",
            "[Thu 2026-08-06 08:39:47 CST] 收到消息没有？",
        ):
            msgs = [_msg(role="user", content=content, seq=1)]
            out = prune.prune_messages(msgs, None)
            assert len(out) == 1, f"用户真话被误删：{content[:40]}"

    def test_background_notice_kept(self):
        """[IMPORTANT: Background process …] 保留：1487 条里仅 1 条超 4000，价值高于体积。"""
        content = "[IMPORTANT: Background process proc_x completed normally (exit code 0).]"
        msgs = [_msg(role="user", content=content, seq=1)]
        out = prune.prune_messages(msgs, None)
        assert len(out) == 1

    def test_dropped_injection_not_in_ledger(self):
        """系统注入是整条丢弃，不进 l1_truncated 台账（台账只记截断）。"""
        entries: list[dict] = []
        msgs = [_msg(role="user", content="[CONTEXT COMPACTION — REFERENCE ONLY]\n" + "z" * 9000, seq=5)]
        prune.prune_messages(msgs, None, ledger=entries.append)
        assert entries == []
