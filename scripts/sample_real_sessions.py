# -*- coding: utf-8 -*-
"""真实 L0 会话采样器（T-447③）。

背景（2026-11-24 实测）：按尺寸分位抽的 10 条里有 2 条是 ``background_automation``，
两个模型都判 ``[]``——这些会话本就该丢弃，不能据此判模型失效。本脚本把过滤
条件固化成代码，产出 ``eval_real_chunk_probe.py`` 可直接消费的 JSON：

- 只采 ``metadata.background_automation`` 为 false（缺失视为 false）；
- 只采人类消息占比高的会话（默认 user+assistant 字符占比 ≥ 0.6，且 user 轮次 ≥ 2）；
- 按尺寸分位抽样，避免只采短会话或只采巨型会话；
- 零 LLM：只读 raw 文件。

用法（把 <RAW_DIR> 换成本机 raw 目录；不要提交真实路径）：
  python scripts/sample_real_sessions.py \
      --raw-dir <RAW_DIR>/sessions \
      --out tmp/real_sessions_clean.json \
      --limit 10 --min-human-ratio 0.6 --min-user-turns 2 --min-chars 2000

随后测速：
  python scripts/eval_real_chunk_probe.py \
      --sessions tmp/real_sessions_clean.json \
      --model <MODEL> --host http://127.0.0.1:8080/v1/chat/completions \
      --context-window 16384 --thinking-budget auto \
      --out tmp/real_probe_clean.json --max-per-session 6
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# L0 消息头：`# <ts> <role>`；部分渲染副本用 `##`/`###`，一并识别。
_MSG_HEAD_RE = re.compile(r"^#{1,3}\s+(\S+)\s+(user|assistant|tool)\s*$", re.MULTILINE)


def split_frontmatter(text: str) -> tuple[dict, str]:
    """拆 YAML frontmatter → (metadata, body)。缺失/格式坏 → ({}, 原文)。"""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            raw = "".join(lines[1:i])
            try:
                meta = yaml.safe_load(raw) or {}
            except yaml.YAMLError:
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            return meta, "".join(lines[i + 1:])
    return {}, text


def parse_session_text(text: str) -> dict:
    """解析一份 L0 会话：元数据 + 角色字符统计 + 人类消息占比。

    ``human_ratio`` = (user + assistant 字符) / 全部消息字符；tool 回执不计入
    「人类消息」。没有任何消息字符 → 0（不可采）。
    """
    text = (text or "").lstrip("\ufeff")
    meta, body = split_frontmatter(text)
    heads = list(_MSG_HEAD_RE.finditer(body))
    user_chars = assistant_chars = tool_chars = 0
    user_turns = 0
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(body)
        content = body[m.end():end].strip()
        role = m.group(2)
        n = len(content)
        if role == "user":
            user_chars += n
            if content:
                user_turns += 1
        elif role == "assistant":
            assistant_chars += n
        else:
            tool_chars += n
    total = user_chars + assistant_chars + tool_chars
    metadata_raw = meta.get("metadata")
    metadata = metadata_raw if isinstance(metadata_raw, dict) else {}
    raw_bg = metadata.get("background_automation", meta.get("background_automation", False))
    # 兼容 YAML 真布尔与字符串 "false"/"0"——bool("false") == True 会把该丢的会话留下
    if isinstance(raw_bg, str):
        background = raw_bg.strip().lower() in ("true", "1", "yes", "y")
    else:
        background = bool(raw_bg)
    return {
        "meta": meta,
        "chars": total,
        "user_chars": user_chars,
        "assistant_chars": assistant_chars,
        "tool_chars": tool_chars,
        "user_turns": user_turns,
        "human_ratio": (user_chars + assistant_chars) / total if total else 0.0,
        "background_automation": background,
    }


def eligibility_reason(
    parsed: dict,
    *,
    min_chars: int = 1000,
    max_chars: int = 0,
    min_human_ratio: float = 0.6,
    min_user_turns: int = 2,
) -> str | None:
    """不合格原因；None = 可采。顺序即统计口径（一条会话只记第一个原因）。"""
    if parsed["background_automation"]:
        return "background_automation"
    if parsed["chars"] < min_chars:
        return "too_small"
    if max_chars and parsed["chars"] > max_chars:
        return "too_large"
    if parsed["user_turns"] < min_user_turns:
        return "too_few_user_turns"
    if parsed["human_ratio"] < min_human_ratio:
        return "low_human_ratio"
    return None


def is_eligible(parsed: dict, **kwargs) -> bool:
    """便捷布尔版（测试与外部脚本用）。"""
    return eligibility_reason(parsed, **kwargs) is None


def _quantile_pick(rows: list[dict], limit: int) -> list[dict]:
    """按字符数排序后等距取 limit 条（尺寸分位，保持大小会话覆盖）。"""
    n = len(rows)
    if limit <= 0 or limit >= n:
        return rows
    if limit == 1:
        return [rows[n // 2]]
    step = (n - 1) / (limit - 1)
    idx = sorted({int(round(i * step)) for i in range(limit)})
    return [rows[i] for i in idx]


def sample_sessions(
    raw_dir: Path | str,
    *,
    limit: int = 10,
    min_chars: int = 1000,
    max_chars: int = 0,
    min_human_ratio: float = 0.6,
    min_user_turns: int = 2,
    pattern: str = "*.md",
) -> dict:
    """扫描 raw 目录 → 过滤 → 尺寸分位抽样。返回 {stats, sessions}。"""
    root = Path(raw_dir)
    files = sorted(root.glob(pattern)) if root.is_dir() else []
    stats = {
        "scanned": 0,
        "parse_error": 0,
        "excluded_background_automation": 0,
        "excluded_too_small": 0,
        "excluded_too_large": 0,
        "excluded_too_few_user_turns": 0,
        "excluded_low_human_ratio": 0,
        "eligible": 0,
        "selected": 0,
    }
    reason_key = {
        "background_automation": "excluded_background_automation",
        "too_small": "excluded_too_small",
        "too_large": "excluded_too_large",
        "too_few_user_turns": "excluded_too_few_user_turns",
        "low_human_ratio": "excluded_low_human_ratio",
    }
    eligible: list[dict] = []
    for path in files:
        stats["scanned"] += 1
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            stats["parse_error"] += 1
            continue
        parsed = parse_session_text(text)
        reason = eligibility_reason(
            parsed,
            min_chars=min_chars,
            max_chars=max_chars,
            min_human_ratio=min_human_ratio,
            min_user_turns=min_user_turns,
        )
        if reason:
            stats[reason_key[reason]] += 1
            continue
        meta = parsed["meta"]
        eligible.append({
            "file_id": meta.get("file_id") or path.stem,
            "session_key": meta.get("session_key") or path.stem,
            "agent_id": meta.get("agent_id"),
            "size": len(text.encode("utf-8")),
            "chars": parsed["chars"],
            "conversation": text,
            # 审计字段（探针忽略多余键）
            "background_automation": False,
            "human_ratio": round(parsed["human_ratio"], 4),
            "user_turns": parsed["user_turns"],
            "user_chars": parsed["user_chars"],
            "tool_chars": parsed["tool_chars"],
            "source_file": path.name,
        })
    stats["eligible"] = len(eligible)
    eligible.sort(key=lambda r: (r["chars"], r["session_key"]))
    picked = _quantile_pick(eligible, limit)
    stats["selected"] = len(picked)
    return {"stats": stats, "sessions": picked}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="真实 L0 会话采样（T-447③）")
    parser.add_argument("--raw-dir", default="",
                        help="raw 会话目录；缺省 = 配置 RAW_DIR/sessions")
    parser.add_argument("--out", required=True)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--min-chars", type=int, default=1000)
    parser.add_argument("--max-chars", type=int, default=0, help="0 = 不限")
    parser.add_argument("--min-human-ratio", type=float, default=0.6)
    parser.add_argument("--min-user-turns", type=int, default=2)
    parser.add_argument("--pattern", default="*.md")
    args = parser.parse_args(argv)

    raw_dir = Path(args.raw_dir) if args.raw_dir else None
    if raw_dir is None:
        from sgme import config as sgme_config

        raw_dir = Path(sgme_config.RAW_DIR) / "sessions"
    if not raw_dir.is_dir():
        print("错误: raw 目录不存在: " + str(raw_dir), file=sys.stderr)
        return 2

    report = sample_sessions(
        raw_dir,
        limit=args.limit,
        min_chars=args.min_chars,
        max_chars=args.max_chars,
        min_human_ratio=args.min_human_ratio,
        min_user_turns=args.min_user_turns,
        pattern=args.pattern,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(report["sessions"], ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(json.dumps(report["stats"], ensure_ascii=False, indent=2))
    print("saved: " + str(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
