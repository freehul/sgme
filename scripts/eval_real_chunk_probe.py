# -*- coding: utf-8 -*-
"""真实 L0 会话的提炼测速探针（T-447）。

为什么单独写：评测集里都是一两句话的短对话，而生产 L0 是整段会话，
单块 prompt 会大得多（v026 模板 ~10k token + 块内容），单条耗时完全不同。

做法：把真实会话切成生产目标尺寸的窗口（默认 chunk_size=8000 字符、overlap=1500），
每会话抽样最多 N 个窗口，用与基线完全相同的提示词/归一化/解析链路跑一遍，
只测速度与解析成功率，不算 F1（真实会话没有人工标注）。

T-447①：``--context-window`` 会按上下文自动压块长（只降不升），16K ctx 下
8K 块不再 panic；T-447②：``--thinking-budget auto`` 按块字符数动态给预算，
短块少给、长块多给。重采样先跑 ``scripts/sample_real_sessions.py`` 过滤掉
background_automation 与工具回执主导的会话。

⚠️ 生产 chunk_conversation 只在消息边界切分，单条超长消息会整段不切；
本探针按字符窗口切，代表「修好分块之后」的测算口径。

用法：
  python scripts/sample_real_sessions.py --raw-dir <RAW_DIR>/sessions \
      --out tmp/real_sessions_clean.json --limit 10
  python scripts/eval_real_chunk_probe.py --sessions tmp/real_sessions_clean.json \
      --model Inkling-2-Mini-UD-Q3_K_XL --host http://127.0.0.1:8080/v1/chat/completions \
      --context-window 16384 --thinking-budget auto \
      --out tmp/real_probe_clean.json --max-per-session 6
"""
from __future__ import annotations

import argparse
import json
import statistics as st
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for extra in (str(ROOT), str(ROOT / "scripts")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import eval_baseline_f1 as base  # noqa: E402


def windows(text: str, size: int, overlap: int) -> list[str]:
    """按字符切窗（stride = size - overlap），最后一段短于 size 也保留。"""
    if len(text) <= size:
        return [text]
    stride = max(1, size - overlap)
    out = []
    for start in range(0, len(text), stride):
        piece = text[start:start + size]
        if not piece:
            break
        out.append(piece)
        if start + size >= len(text):
            break
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="真实会话提炼测速")
    parser.add_argument("--sessions", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--host", default="http://127.0.0.1:8080/v1/chat/completions")
    parser.add_argument("--out", required=True)
    parser.add_argument("--chunk-size", type=int, default=8000, help="块长上界（--context-window 只会往下压）")
    parser.add_argument("--overlap", type=int, default=1500)
    parser.add_argument("--max-per-session", type=int, default=6)
    parser.add_argument("--max-tokens", type=int, default=2500)
    parser.add_argument("--limit-sessions", type=int, default=0, help="只用前 N 个会话（冒烟）")
    parser.add_argument("--timeout", type=float, default=900.0)
    # T-447①：按上下文自动压块长（0 = 关闭，保持旧口径）
    parser.add_argument("--context-window", type=int, default=0,
                        help="服务端 ctx 上限；给了就按提示词+输出预算自动压块长")
    parser.add_argument("--context-safety-tokens", type=int, default=1024)
    parser.add_argument("--min-chunk-size", type=int, default=3000)
    # T-447②：思考预算 off | auto | 固定整数（复现 512/2048/6144 旧档用）
    parser.add_argument("--thinking-budget", default="off",
                        help="off=不传 | auto=按块长动态 | 整数=固定预算")
    parser.add_argument("--thinking-budget-min", type=int, default=512)
    parser.add_argument("--thinking-budget-max", type=int, default=8192)
    parser.add_argument("--thinking-budget-chars-per-token", type=float, default=1.5)
    parser.add_argument("--thinking-budget-reserve", type=int, default=512,
                        help="预算 ≤ max_tokens - reserve，给正文留空间")
    parser.add_argument("--dry-run", action="store_true",
                        help="只算块长/预算，不调模型（校验采样与配平用）")
    args = parser.parse_args(argv)

    sessions = json.loads(Path(args.sessions).read_text(encoding="utf-8"))
    if args.limit_sessions:
        sessions = sessions[: args.limit_sessions]
    dims, alias_map, names = base.build_registry("identity")

    # ---- T-447①：上下文配平（与生产 l2_extraction.fit_chunk_size_for_context 同公式） ----
    chunk_size = args.chunk_size
    prompt_tokens = 0
    if args.context_window > 0:
        from sgme.engine import l2_extraction as l2_mod

        prompt_text = base.make_prompt("", dims, "v026")
        prompt_tokens = l2_mod.estimate_tokens(prompt_text)
        chunk_size = l2_mod.fit_chunk_size_for_context(
            args.chunk_size,
            context_window=args.context_window,
            output_tokens=args.max_tokens,
            prompt_tokens=prompt_tokens,
            safety_tokens=args.context_safety_tokens,
            chars_per_token=1.5,
            min_chunk_size=args.min_chunk_size,
        )
        print("ctx=%d prompt≈%d tok → chunk %d → %d 字符"
              % (args.context_window, prompt_tokens, args.chunk_size, chunk_size),
              flush=True)

    # ---- T-447②：思考预算策略 ----
    budget_policy = None
    fixed_budget = None
    if args.thinking_budget == "auto":
        from sgme.engine import local_tier

        budget_policy = {
            **local_tier.DEFAULT_THINKING_BUDGET,
            "min": args.thinking_budget_min,
            "max": args.thinking_budget_max,
            "chars_per_token": args.thinking_budget_chars_per_token,
            "max_tokens_reserve": args.thinking_budget_reserve,
        }
    elif args.thinking_budget not in ("", "off"):
        fixed_budget = int(args.thinking_budget)

    rows = []
    started = time.time()
    total_windows = 0
    for sess in sessions:
        pieces = windows(sess["conversation"], chunk_size, args.overlap)
        total_windows += len(pieces)
        n = len(pieces)
        if n <= args.max_per_session:
            picks = list(range(n))
        elif args.max_per_session <= 1:
            picks = [0]
        else:
            step = (n - 1) / (args.max_per_session - 1)
            picks = sorted({int(round(i * step)) for i in range(args.max_per_session)})
        for idx in picks:
            prompt = base.make_prompt(pieces[idx], dims, "v026")
            # 思考预算：固定档 / 按块长动态 / 不传
            if fixed_budget is not None:
                budget = fixed_budget
            elif budget_policy is not None:
                from sgme.engine import local_tier

                budget = local_tier.thinking_budget_for_chars(
                    len(pieces[idx]), budget_policy, args.max_tokens,
                )
            else:
                budget = None
            extra = {"thinking_budget": budget} if budget else {}
            if args.dry_run:
                rows.append({
                    "session_key": sess["session_key"], "window": idx,
                    "chars": len(pieces[idx]), "status": "dry_run",
                    "thinking_budget": budget,
                })
                print("  %-26s w%-3d dry-run chars=%5d budget=%4s"
                      % (sess["session_key"][:26], idx, len(pieces[idx]),
                         budget if budget else "-"), flush=True)
                continue
            wall = None
            try:
                text, usage, wall, finish = base.call(
                    args.host, args.model, prompt, "", args.max_tokens, 0.0,
                    args.timeout, extra or None,
                )
            except Exception as exc:
                rows.append({"session_key": sess["session_key"], "window": idx,
                             "chars": len(pieces[idx]), "status": "transport",
                             "thinking_budget": budget,
                             "error": str(exc)[:160]})
                print("  %-26s w%-3d ERR %s" % (sess["session_key"][:26], idx, str(exc)[:60]), flush=True)
                continue
            units, reason = base.parse_output(text)
            preds = base.to_predictions(units, alias_map, names) if units is not None else []
            status = "ok" if units is not None else ("truncated" if finish == "length" else "parse_error")
            rows.append({
                "session_key": sess["session_key"], "window": idx,
                "chars": len(pieces[idx]), "status": status, "finish": finish,
                "thinking_budget": budget,
                "wall": round(wall, 2),
                "prompt_tok": usage.get("prompt_tokens", 0),
                "completion_tok": usage.get("completion_tokens", 0),
                "reasoning_tok": base.reasoning_tokens(usage),
                "n_pred": len(preds),
            })
            print("  %-26s w%-3d %-10s chars=%5d budget=%4s wall=%6.1fs ptok=%6d ctok=%4d pred=%d"
                  % (sess["session_key"][:26], idx, status, len(pieces[idx]),
                     budget if budget else "-",
                     wall, usage.get("prompt_tokens", 0),
                     usage.get("completion_tokens", 0), len(preds)), flush=True)

    walls = sorted(r["wall"] for r in rows if r.get("wall"))
    ok = [r for r in rows if r["status"] == "ok"]
    summary = {
        "model": args.model,
        "n_sessions": len(sessions),
        "n_windows_total": total_windows,
        "n_windows_tested": len(rows),
        "n_ok": len(ok),
        # T-447①②：让结果自带口径，复跑时不用猜块长/预算怎么来的
        "chunk_size": chunk_size,
        "context_window": args.context_window or None,
        "prompt_tokens_est": prompt_tokens or None,
        "thinking_budget_mode": args.thinking_budget,
        "dry_run": bool(args.dry_run),
        "avg_wall": round(sum(walls) / len(walls), 2) if walls else None,
        "median_wall": round(st.median(walls), 2) if walls else None,
        "p90_wall": round(walls[int(len(walls) * 0.9) - 1], 2) if len(walls) >= 10 else (walls[-1] if walls else None),
        "max_wall": walls[-1] if walls else None,
        "median_prompt_tok": round(st.median([r["prompt_tok"] for r in ok])) if ok else None,
        "median_completion_tok": round(st.median([r["completion_tok"] for r in ok])) if ok else None,
        "median_reasoning_tok": (
            round(st.median([r.get("reasoning_tok") or 0 for r in ok])) if ok else None
        ),
        "median_thinking_budget": (
            round(st.median([r.get("thinking_budget") or 0 for r in ok])) if ok else None
        ),
        "avg_pred": round(sum(r["n_pred"] for r in ok) / len(ok), 2) if ok else None,
        "elapsed": round(time.time() - started, 1),
    }
    if summary["avg_wall"]:
        for n in (1000, 2000, 3000):
            summary["projected_hours_%d_chunks" % n] = round(n * summary["avg_wall"] / 3600, 1)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print("\n=== SUMMARY ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("saved: " + str(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
