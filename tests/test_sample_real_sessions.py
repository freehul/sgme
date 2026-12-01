"""T-447③：真实会话采样器（只采 human 占比高、非 background_automation）。

背景（2026-11-24 实测）：按尺寸分位抽的 10 条里 2 条是 background_automation，
两个模型都判 []——这些会话本就该丢弃，不能据此判模型失效。采样器把过滤条件
固化成代码，保证重测口径可复跑。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.sample_real_sessions import (  # noqa: E402
    is_eligible,
    parse_session_text,
    sample_sessions,
)


def _session_text(metadata: dict | None, msgs: list[tuple[str, str]]) -> str:
    lines = [
        "---",
        "format_version: 1",
        "file_id: test-file",
        "session_key: test-session",
        "agent_id: test-agent",
        "source_type: session",
        "started_at: '2026-11-29T10:00:00Z'",
    ]
    if metadata is not None:
        lines.append("metadata:")
        for k, v in metadata.items():
            lines.append(f"  {k}: {str(v).lower() if isinstance(v, bool) else v}")
    lines += ["---", ""]
    for i, (role, content) in enumerate(msgs):
        lines.append(f"# 2026-11-29T10:00:{i:02d}Z {role}")
        lines.append(content)
        lines.append("")
    return "\n".join(lines)


def test_parse_session_reads_metadata_and_role_chars():
    text = _session_text(
        {"background_automation": False},
        [("user", "请帮我看一下这个 bug"), ("assistant", "好的，先定位日志"),
         ("tool", "x" * 500)],
    )
    parsed = parse_session_text(text)
    assert parsed["background_automation"] is False
    assert parsed["user_turns"] == 1
    assert parsed["user_chars"] > 0
    assert parsed["assistant_chars"] > 0
    assert parsed["tool_chars"] == 500
    # (user+assistant) / total
    assert 0 < parsed["human_ratio"] < 1


def test_background_automation_is_excluded():
    text = _session_text(
        {"background_automation": True},
        [("user", "x" * 1000), ("assistant", "y" * 1000)],
    )
    parsed = parse_session_text(text)
    assert parsed["background_automation"] is True
    assert is_eligible(parsed, min_chars=100) is False


def test_low_human_ratio_is_excluded():
    """工具回执占绝大多数 → 不是人类会话主体，采样必须跳过。"""
    text = _session_text(
        {"background_automation": False},
        [("user", "跑一下"), ("assistant", "ok"), ("tool", "z" * 5000),
         ("user", "再跑一下"), ("tool", "z" * 5000)],
    )
    parsed = parse_session_text(text)
    assert parsed["human_ratio"] < 0.6
    assert is_eligible(parsed, min_chars=100, min_human_ratio=0.6) is False


def test_human_session_is_eligible():
    text = _session_text(
        {"background_automation": False},
        [("user", "我在做记忆引擎的评测"), ("assistant", "先说结论：" + "内容" * 300),
         ("user", "继续"), ("assistant", "好"), ("tool", "t" * 200)],
    )
    parsed = parse_session_text(text)
    assert is_eligible(parsed, min_chars=100, min_human_ratio=0.6, min_user_turns=2)


def test_sample_sessions_filters_and_writes_probe_shape(tmp_path):
    good = _session_text(
        {"background_automation": False},
        [("user", "我在做记忆引擎的评测"), ("assistant", "内容" * 400),
         ("user", "继续"), ("assistant", "好")],
    )
    auto = _session_text(
        {"background_automation": True},
        [("user", "x" * 2000), ("assistant", "y" * 2000)],
    )
    tool_heavy = _session_text(
        {"background_automation": False},
        [("user", "跑一下"), ("assistant", "ok"), ("tool", "z" * 8000),
         ("user", "再跑一下"), ("tool", "z" * 8000)],
    )
    (tmp_path / "good.md").write_text(good, encoding="utf-8")
    (tmp_path / "auto.md").write_text(auto, encoding="utf-8")
    (tmp_path / "tool.md").write_text(tool_heavy, encoding="utf-8")

    report = sample_sessions(
        tmp_path, limit=10, min_chars=100, min_human_ratio=0.6, min_user_turns=2,
    )
    assert report["stats"]["scanned"] == 3
    assert report["stats"]["excluded_background_automation"] == 1
    assert report["stats"]["excluded_low_human_ratio"] == 1
    assert len(report["sessions"]) == 1
    row = report["sessions"][0]
    # 与 eval_real_chunk_probe.py 的输入契约一致
    assert {"file_id", "session_key", "agent_id", "size", "chars", "conversation"} <= set(row)
    assert row["background_automation"] is False
    assert row["conversation"].startswith("---")
    # 可落盘为探针直接消费的 JSON 数组
    out = tmp_path / "out.json"
    out.write_text(json.dumps(report["sessions"], ensure_ascii=False), encoding="utf-8")
    assert json.loads(out.read_text(encoding="utf-8"))[0]["session_key"] == "test-session"
