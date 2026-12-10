# -*- coding: utf-8 -*-
"""scripts/eval_type_scope.py：type/scope 判对率评测（2026-12-10，按审查定稿）。

测什么
------
模型能否把一条记忆正文判对 `(type, scope)` 双轴。这是 `config.py:1067` 那条
「小模型 type/scope 判对率 57.7% 未达标（目标 75%+）不得切 enforce」的验收工具。

数据
----
`tmp/gold/gold_all.jsonl` 428 条，每条带 `gold: {"type","scope"}`（人工金标准）。
审查确认：与训练集零重叠；`prompt` 字段只含 5 个通用 few-shot，与测试条目零泄漏。

⚠️ 分层限制（审查结论）：`semantic 192 / state 142 / procedural 85` 可下结论；
`episodic 6 / convention 3` **只报数不下结论**；`agent` scope 样本为 0 不可测。

验收口径（审查定稿）
--------------------
- 主指标：type+scope **联合 ≥75%**（428 条，95% CI ±4.1%）
- 并列指标：**state 召回 ≥70%**（2026-11-27 交接 §16.3，原方案曾漏）
- 阻断指标：格式成功率 **≥99%**（不进准确率分母）、空输出 **≤1%**

用法
----
    # A1：当前生产模型基线（笔记本 LM Studio）
    python scripts/eval_type_scope.py --host http://<LAPTOP_IP>:1234/v1 \
        --model sgme-card-q8b --out tmp/eval_type_scope/a1_card_q8b.json

    # A2：v032 判定章节作 prompt（对比）
    python scripts/eval_type_scope.py --host ... --model ... --prompt-mode v032 \
        --out tmp/eval_type_scope/a2_v032.json

    # 先小样本验链路
    ... --limit 20
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics as st
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for extra in (str(ROOT), str(ROOT / "scripts")):
    if extra not in sys.path:
        sys.path.insert(0, extra)

GOLD_PATH = ROOT / "tmp" / "gold" / "gold_all.jsonl"

#: 最小判定规约（审查定稿：§10.2 双轴判据原文 + 5 个通用示例，
#: **不含 10 格路由表**——路由是判据的后果，判定任务不该看到答案）
_MINIMAL_PROMPT = """你是一个记忆单元标注器。给你一条记忆正文，判定它的 type 和 scope。

## type（5 值，任选其一）
- semantic：关于这个人 / 这个世界「是什么」——身份、偏好、价值、能力、客观事实
- episodic：一次经历（背景 / 行动 / 结果 / 教训）
- procedural：可复用做法，且脱离情境也成立
- convention：对 agent 行为的强制要求（用户习惯的外化）
- state：一次性中间态，只对本次有效

注意 semantic 与 convention 的唯一分界是**约束的对象**：约束「这个人是什么样」→ semantic；
约束「agent 必须怎么做」→ convention。

## scope（4 值，任选其一）
- user：关于主人本人或其世界（家人 / 同事 / 偏好 / 作息）
- agent：当前角色的 assistant 侧第一人称经历 / 态度 / 判断
- project：只在某项目语境成立、会变的状态 / 决策 / 进度
- none：脱离情境的事实 / 方法

## 输出
只输出一个 JSON 对象，不要解释、不要代码块：{"type": "...", "scope": "..."}

## 示例
1. 正文「我不吃辣」→ {"type": "semantic", "scope": "user"}
2. 正文「上次 500 是端口冲突」→ {"type": "episodic", "scope": "none"}
3. 正文「部署前必须跑全量测试」→ {"type": "procedural", "scope": "none"}
4. 正文「回复必须结论先行」→ {"type": "convention", "scope": "user"}
5. 正文「这次临时用了 curl」→ {"type": "state", "scope": "none"}
"""

def _load_v032_judgement() -> str:
    """从 v032 提示词里抽「## 判定」段（不含路由表与示例），作对照规约。

    审查要点：**不喂 v032 全文**——它是「会话 → 单元数组」的提炼提示词，
    喂给分类任务是换了个任务；这里只取它对 type/scope 的定义段。
    """
    p = ROOT / "sgme/resources/prompts/versions/l1_extraction/v032.txt"
    txt = p.read_text(encoding="utf-8")
    m = re.search(r"## 判定(.*?)## 示例", txt, re.S)
    body = (m.group(1).strip() if m else "")
    return (
        "你是一个记忆单元标注器。给你一条记忆正文，判定它的 type 和 scope。\n\n"
        + body
        + "\n\n## 输出\n只输出一个 JSON 对象，不要解释、不要代码块："
          '{"type": "...", "scope": "..."}\n'
    )


TYPE5 = ("semantic", "episodic", "procedural", "convention", "state")
SCOPE4 = ("user", "agent", "project", "none")


# ---------------------------------------------------------------- 读数据


def load_gold(path: Path, limit: int | None = None) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            g = r.get("gold") or {}
            t = str(g.get("type") or "").strip().lower()
            s = str(g.get("scope") or "").strip().lower()
            if t not in TYPE5 or s not in SCOPE4:
                continue  # 无金标准或非法值 → 不进分母
            rows.append({
                "pool": r.get("pool"),
                "content": r.get("content") or "",
                "gold_type": t,
                "gold_scope": s,
                "note": r.get("note"),
            })
    if limit:
        rows = rows[: int(limit)]
    return rows


# ---------------------------------------------------------------- 调模型


def _http_chat(base_url: str, payload: dict, api_key: str, timeout: float = 120.0) -> dict:
    """标准库 HTTP 调 /v1/chat/completions。

    刻意不用 openai SDK：① 项目 venv 未装该包，② 本地模型必须绕代理
    （项目纪律 trust_env=False 的等价物 = 显式构造空 ProxyHandler opener）。
    """
    import urllib.request

    url = base_url.rstrip("/") + "/chat/completions"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def call_model(base_url: str, api_key: str, model: str, content: str,
               max_tokens: int, retries: int = 1, system_prompt: str | None = None) -> dict:
    """返回 {raw, parsed, status, latency}；status ∈ ok / parse_fail / empty / error。"""
    user = f"正文：「{content}」\n请判定 type 与 scope。"
    last_err = None
    for attempt in range(retries + 1):
        t0 = time.time()
        try:
            resp = _http_chat(base_url, {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt or _MINIMAL_PROMPT},
                    {"role": "user", "content": user},
                ],
                "temperature": 0,
                "max_tokens": max_tokens,
            }, api_key)
            raw = (resp["choices"][0]["message"].get("content") or "").strip()
            latency = time.time() - t0
        except Exception as e:  # noqa: BLE001
            last_err = str(e)[:120]
            latency = time.time() - t0
            continue

        if not raw:
            if attempt < retries:
                continue
            return {"raw": "", "parsed": None, "status": "empty", "latency": latency}

        parsed = _parse_json_obj(raw)
        if parsed is None:
            if attempt < retries:
                continue
            return {"raw": raw, "parsed": None, "status": "parse_fail", "latency": latency}

        t = str(parsed.get("type") or "").strip().lower()
        s = str(parsed.get("scope") or "").strip().lower()
        if t not in TYPE5 or s not in SCOPE4:
            return {"raw": raw, "parsed": {"type": t, "scope": s},
                    "status": "parse_fail", "latency": latency}
        return {"raw": raw, "parsed": {"type": t, "scope": s},
                "status": "ok", "latency": latency}

    return {"raw": "", "parsed": None, "status": "error", "latency": 0.0,
            "error": last_err}


def _parse_json_obj(raw: str) -> dict | None:
    """从模型输出里抠出 JSON 对象（容忍 ```json 围栏与前后废话）。"""
    s = raw.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I | re.S).strip()
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except (json.JSONDecodeError, TypeError):
        pass
    m = re.search(r"\{[^{}]*\}", s, flags=re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except (json.JSONDecodeError, TypeError):
        return None


# ---------------------------------------------------------------- 统计


def summarize(results: list[dict]) -> dict:
    total = len(results)
    ok = [r for r in results if r["status"] == "ok"]
    joint = sum(1 for r in ok if r["pred_type"] == r["gold_type"] and r["pred_scope"] == r["gold_scope"])
    type_ok = sum(1 for r in ok if r["pred_type"] == r["gold_type"])
    scope_ok = sum(1 for r in ok if r["pred_scope"] == r["gold_scope"])

    fmt_ok = total - sum(1 for r in results if r["status"] in ("parse_fail", "empty", "error"))
    empty_n = sum(1 for r in results if r["status"] == "empty")
    err_n = sum(1 for r in results if r["status"] == "error")

    # state 召回（2026-11-27 交接 §16.3 并列指标）
    state_all = [r for r in results if r["gold_type"] == "state"]
    state_hit = sum(1 for r in state_all if r["status"] == "ok" and r["pred_type"] == "state")

    # per gold type 分层
    per_type: dict[str, dict] = {}
    for t in TYPE5:
        rows = [r for r in results if r["gold_type"] == t]
        if not rows:
            continue
        okrows = [r for r in rows if r["status"] == "ok"]
        hit = sum(1 for r in okrows if r["pred_type"] == t)
        per_type[t] = {
            "n": len(rows),
            "type_recall": round(hit / len(okrows), 4) if okrows else None,
            # 审查：样本 <10 只报数不下结论
            "conclusion": "可下结论" if len(rows) >= 10 else "样本不足·只报数",
        }

    # 混淆：gold_type → pred_type
    confusion = Counter(
        (r["gold_type"], r["pred_type"]) for r in ok
    )

    # per pool
    per_pool = {}
    for p in sorted({str(r["pool"]) for r in results if r.get("pool")}):
        rows = [r for r in results if r.get("pool") == p]
        okrows = [r for r in rows if r["status"] == "ok"]
        hit = sum(1 for r in okrows if r["pred_type"] == r["gold_type"] and r["pred_scope"] == r["gold_scope"])
        per_pool[p] = {"n": len(rows), "joint_acc": round(hit / len(okrows), 4) if okrows else None}

    lat = [r["latency"] for r in results if r.get("latency")]
    return {
        "total": total,
        "ok": len(ok),
        "joint_acc": round(joint / len(ok), 4) if ok else None,
        "type_acc": round(type_ok / len(ok), 4) if ok else None,
        "scope_acc": round(scope_ok / len(ok), 4) if ok else None,
        "state_recall": round(state_hit / len(state_all), 4) if state_all else None,
        "state_n": len(state_all),
        "format_rate": round(fmt_ok / total, 4) if total else None,
        "empty_rate": round(empty_n / total, 4) if total else None,
        "error_rate": round(err_n / total, 4) if total else None,
        "latency_avg_s": round(st.mean(lat), 2) if lat else None,
        "per_type": per_type,
        "per_pool": per_pool,
        "confusion_gold_to_pred": {f"{k[0]}->{k[1]}": v for k, v in confusion.most_common(12)},
        "verdict": _verdict(joint / len(ok) if ok else 0,
                            state_hit / len(state_all) if state_all else 1.0,
                            fmt_ok / total if total else 0),
    }


def _verdict(joint: float, state_recall: float, fmt: float) -> dict:
    """按审查定稿的三档门槛给结论。"""
    checks = {
        "联合≥75%": joint >= 0.75,
        "state召回≥70%": state_recall >= 0.70,
        "格式≥99%": fmt >= 0.99,
    }
    return {"checks": checks, "pass": all(checks.values())}


# ---------------------------------------------------------------- 主流程


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="type/scope 判对率评测")
    ap.add_argument("--host", required=True, help="OpenAI 兼容 base_url，如 http://<IP>:1234/v1")
    ap.add_argument("--model", required=True)
    ap.add_argument("--api-key-env", default=None, help="密钥环境变量名（本地模型通常不需要）")
    ap.add_argument("--gold", default=str(GOLD_PATH))
    ap.add_argument("--limit", type=int, default=None, help="先跑前 N 条验链路")
    ap.add_argument("--max-tokens", type=int, default=200)
    ap.add_argument("--sleep", type=float, default=0.0)
    ap.add_argument("--retries", type=int, default=1)
    ap.add_argument("--out", required=True)
    ap.add_argument("--prompt-mode", default="minimal", choices=("minimal", "v032"),
                    help="minimal=最小规约（§10.2 判据+5示例）；v032=用 v032 的判定段作规约")
    args = ap.parse_args(argv)

    api_key = os.environ.get(args.api_key_env, "not-needed") if args.api_key_env else "not-needed"
    system_prompt = _MINIMAL_PROMPT if args.prompt_mode == "minimal" else _load_v032_judgement()

    gold = load_gold(Path(args.gold), args.limit)
    if not gold:
        sys.exit(f"零条可用金标准：{args.gold}（检查 gold.type/scope 是否合法）")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    results: list[dict] = []
    t_start = time.time()
    for i, g in enumerate(gold, 1):
        r = call_model(args.host, api_key, args.model, g["content"],
                       args.max_tokens, args.retries, system_prompt=system_prompt)
        parsed = r.get("parsed") or {}
        results.append({
            "i": i,
            "pool": g["pool"],
            "content": g["content"][:200],
            "gold_type": g["gold_type"],
            "gold_scope": g["gold_scope"],
            "pred_type": parsed.get("type"),
            "pred_scope": parsed.get("scope"),
            "status": r["status"],
            "raw": r.get("raw", "")[:400],
            "latency": r.get("latency", 0.0),
        })
        if i % 20 == 0 or i == len(gold):
            done = summarize(results)
            print(f"[{i}/{len(gold)}] 联合 {done['joint_acc']} 格式 {done['format_rate']} "
                  f"用时 {time.time()-t_start:.0f}s", flush=True)
        if args.sleep:
            time.sleep(args.sleep)

    summary = summarize(results)
    payload = {
        "meta": {
            "host": args.host,
            "model": args.model,
            "gold": str(args.gold),
            "limit": args.limit,
            "prompt_mode": args.prompt_mode,
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "elapsed_s": round(time.time() - t_start, 1),
            "note": (
                "分层限制：semantic/state/procedural 可下结论；episodic(6)/convention(3) "
                "只报数不下结论；agent scope 样本为 0 不可测"
            ),
        },
        "summary": summary,
        "results": results,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    print("\n===== 结果 =====")
    for k in ("total", "ok", "joint_acc", "type_acc", "scope_acc", "state_recall",
              "format_rate", "empty_rate", "error_rate", "latency_avg_s"):
        print(f"  {k}: {summary[k]}")
    print(f"  判定: {'✅ 达标' if summary['verdict']['pass'] else '❌ 未达标'} "
          f"{summary['verdict']['checks']}")
    print(f"  写入: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
