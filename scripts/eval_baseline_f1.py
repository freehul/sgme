# -*- coding: utf-8 -*-
"""SGME 50 条金标准 L1 维度 F1 基线评测（口径 v2，T-444）。

口径（与 eval/runner.py 对齐）：
  1. eval/cases/v001_baseline.yaml 50 条
  2. 生产提示词 l1_extraction/v026.txt
  3. 模型 JSON → parse → registry/alias 归一化（复刻生产链路）
  4. eval/metrics.compute_l1_f1 + aggregate_l1_metrics（含 T-443 辅助指标口径 v2）

与历史随手脚本（散在会话目录的 eval_f1_inkling.py）的四点差异：
  1. memory_type / priority / time_velocity 只透传模型真实输出，**绝不写死常量**。
     v026 提示词明令不输出 memory_type / priority，故这三项在 v026 口径下为 None（不适用），
     而不是 persona / 85 编出来的假数字。
  2. 落盘完整 raw 与 finish_reason，用于区分「真空 / 被 max_tokens 截断 / 解析失败」。
  3. --retries：空输出或解析失败时重试，逐条记录 attempts 与失败分类。
  4. 传输失败不再从分母里剔除（旧脚本 continue 掉了），所有 50 条一律计入 aggregate_all；
     另给 aggregate_ok（仅成功用例）供对照。

用法：
  python scripts/eval_baseline_f1.py --model M --host URL --out out.json \
      --max-tokens 8192 --retries 2 [--api-key-env DEEPSEEK_API_KEY_SGME] [--sleep 0]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.loader import load_cases                            # noqa: E402
from eval.metrics import aggregate_l1_metrics, compute_l1_f1  # noqa: E402
from sgme import config as sgme_config                        # noqa: E402
from sgme.engine.normalize import normalize_batch             # noqa: E402

PROMPT_DIR = ROOT / "sgme" / "resources" / "prompts" / "versions" / "l1_extraction"
CASES_FILE = ROOT / "eval" / "cases" / "v001_baseline.yaml"
RAW_KEEP = 20000


def build_registry(registry_names_mode: str = "identity"):
    """返回 (维度 id 列表, alias → id, name → id)。

    identity 模式与历史基线同口径（只匹配 id）；display 模式与 eval/runner.py 一致
    （display_name 也参与匹配，归一化更宽松）。
    """
    dims = sgme_config.load_dimensions()
    aliases_by_dim = sgme_config.load_aliases()
    alias_map = {a: d for d, aliases in aliases_by_dim.items() for a in aliases}
    if registry_names_mode == "display":
        names = {d["id"]: d.get("display_name", d["id"]) for d in dims}
    else:
        names = {d["id"]: d["id"] for d in dims}
    return [d["id"] for d in dims], alias_map, names


def make_prompt(conversation: str, dims: list[str], prompt_version: str) -> str:
    tpl = (PROMPT_DIR / (prompt_version + ".txt")).read_text(encoding="utf-8")
    return (tpl.replace("{{dimensions}}", "\n".join("- " + d for d in dims))
               .replace("{{sunk_refs}}", "（无）")
               .replace("{{conversation}}", conversation))


def parse_output(text: str):
    """返回 (list | None, 失败原因)。先直接 loads，再退化到提取首尾中括号。"""
    s = (text or "").strip()
    if not s:
        return None, "empty"
    try:
        value = json.loads(s)
        return (value, None) if isinstance(value, list) else (None, "not_array")
    except Exception:
        pass
    match = re.search(r"\[.*\]", s, re.S)
    if not match:
        return None, "no_array"
    try:
        value = json.loads(match.group(0))
    except Exception:
        return None, "bad_json"
    return (value, None) if isinstance(value, list) else (None, "not_array")


def to_predictions(units, alias_map, registry_names) -> list[dict]:
    """模型 JSON → 评测 predictions（不补任何常量字段，T-443）。"""
    preds: list[dict] = []
    for unit in units or []:
        if not isinstance(unit, dict):
            continue
        if unit.get("route") == "discard":
            continue
        event = unit.get("main_event")
        content = event.get("content") if isinstance(event, dict) else None
        if not content:
            continue
        raw_dims: list[str] = []
        dimensions = unit.get("dimensions")
        if isinstance(dimensions, dict):
            primary = dimensions.get("primary")
            if primary:
                raw_dims.append(str(primary))
            for item in (dimensions.get("secondary") or []):
                raw_dims.append(str(item))
        elif isinstance(dimensions, list):
            raw_dims.extend(str(item) for item in dimensions)
        normalized, _stats = normalize_batch(raw_dims, alias_map, registry_names)
        pred: dict = {"content": content, "dimension_ids": normalized}
        for field in ("memory_type", "priority", "time_velocity"):
            value = unit.get(field)
            if value is not None:
                pred[field] = value
        preds.append(pred)
    return preds


def reasoning_tokens(usage: dict) -> int:
    """思考型模型的思考 token 数（与正文共用 max_tokens 预算，T-444）。"""
    details = usage.get("completion_tokens_details") or {}
    return int(details.get("reasoning_tokens") or 0)


def is_local(host: str) -> bool:
    return any(token in host for token in ("127.0.0.1", "localhost", "0.0.0.0", "[::1]"))


def call(host, model, prompt, api_key, max_tokens, temperature, timeout, extra=None):
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    if extra:
        payload.update(extra)
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    request = urllib.request.Request(host, data=body, headers=headers)
    # 本机端点必须绕开系统代理（Clash 会劫持 localhost）
    handlers = [urllib.request.ProxyHandler({})] if is_local(host) else []
    opener = urllib.request.build_opener(*handlers)
    start = time.time()
    with opener.open(request, timeout=timeout) as response:
        payload = json.load(response)
    wall = time.time() - start
    choice = (payload.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    return (message.get("content") or "").strip(), payload.get("usage") or {}, wall, choice.get("finish_reason")


def run_case(case, args, prompt, alias_map, registry_names):
    """跑一条用例；失败按 --retries 重试，返回 (row, metric_or_None)。"""
    attempts = 0
    last: dict = {}
    while attempts <= args.retries:
        attempts += 1
        try:
            text, usage, wall, finish = call(
                args.host, args.model, prompt, args.api_key,
                args.max_tokens, args.temperature, args.timeout, args.extra,
            )
        except Exception as exc:                      # 传输层（SSL / 429 / 超时）
            last = {"status": "transport", "error": str(exc)[:200],
                    "prompt_tok": 0, "completion_tok": 0, "wall": None,
                    "finish_reason": None, "raw_len": 0}
            time.sleep(min(2.0 * attempts, 10.0))
            continue
        units, reason = parse_output(text)
        if units is not None:
            preds = to_predictions(units, alias_map, registry_names)
            metric = compute_l1_f1(preds, case.expected_l1)
            row = {
                "status": "ok",
                "attempts": attempts,
                "f1": metric.dimension_micro_f1,
                "precision": metric.dimension_micro_precision,
                "recall": metric.dimension_micro_recall,
                "tp": metric.total_tp, "fp": metric.total_fp, "fn": metric.total_fn,
                "type_acc": metric.memory_type_accuracy,
                "pri_mae": metric.priority_mae,
                "n_pred": len(preds),
                "n_gt": len(case.expected_l1.memories),
                "hit_rate": metric.dimension_hit_rate,
                "jaccard": metric.dimension_jaccard,
                "pred": [
                    {"content": (item.get("content") or "")[:200],
                     "dimension_ids": list(item.get("dimension_ids") or [])}
                    for item in preds
                ],
                "json_ok": True,
                "finish_reason": finish,
                "wall": round(wall, 2),
                "prompt_tok": usage.get("prompt_tokens", 0),
                "completion_tok": usage.get("completion_tokens", 0),
                "reasoning_tok": reasoning_tokens(usage),
                "raw_len": len(text),
            }
            return row, metric
        # 解析失败：分类后决定是否重试
        if finish == "length":
            status = "truncated"
        elif reason == "empty":
            status = "empty"
        else:
            status = "parse_error"
        last = {
            "status": status, "error": reason, "finish_reason": finish,
            "wall": round(wall, 2),
            "prompt_tok": usage.get("prompt_tokens", 0),
            "completion_tok": usage.get("completion_tokens", 0),
            "reasoning_tok": reasoning_tokens(usage),
            "raw_len": len(text),
            "raw": text[:RAW_KEEP],
        }
        time.sleep(0.5)
    # 全部失败：计为「零预测」（全 FN），仍留在分母里
    metric = compute_l1_f1([], case.expected_l1)
    row = {
        "status": last.get("status", "unknown"),
        "attempts": attempts,
        "f1": metric.dimension_micro_f1,
        "precision": metric.dimension_micro_precision,
        "recall": metric.dimension_micro_recall,
        "tp": metric.total_tp, "fp": metric.total_fp, "fn": metric.total_fn,
        "type_acc": metric.memory_type_accuracy,
        "pri_mae": metric.priority_mae,
        "n_pred": 0,
        "n_gt": len(case.expected_l1.memories),
        "hit_rate": metric.dimension_hit_rate,
        "jaccard": metric.dimension_jaccard,
        "pred": [],
        "json_ok": False,
        "error": last.get("error"),
        "finish_reason": last.get("finish_reason"),
        "wall": last.get("wall"),
        "prompt_tok": last.get("prompt_tok", 0),
        "completion_tok": last.get("completion_tok", 0),
        "raw_len": last.get("raw_len", 0),
        "raw": last.get("raw", ""),
    }
    return row, metric


def metrics_dict(metric) -> dict:
    return {
        "f1": metric.dimension_micro_f1,
        "precision": metric.dimension_micro_precision,
        "recall": metric.dimension_micro_recall,
        "tp": metric.total_tp, "fp": metric.total_fp, "fn": metric.total_fn,
        "type_acc": metric.memory_type_accuracy,
        "time_velocity_acc": metric.time_velocity_accuracy,
        "pri_mae": metric.priority_mae,
        "subsidiary_gt_count": metric.subsidiary_gt_count,
        "priority_pair_count": metric.priority_pair_count,
        "dimension_hit_rate": metric.dimension_hit_rate,
        "dimension_jaccard": metric.dimension_jaccard,
        "hit_dim_count": metric.hit_dim_count,
        "gt_dim_count": metric.gt_dim_count,
        "n_cases": None,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="SGME L1 基线 F1 评测（口径 v2）")
    parser.add_argument("--model", required=True)
    parser.add_argument("--host", default="http://127.0.0.1:8080/v1/chat/completions")
    parser.add_argument("--out", required=True)
    parser.add_argument("--prompt-version", default="v026")
    parser.add_argument("--cases", default=str(CASES_FILE))
    parser.add_argument("--max-tokens", type=int, default=2500)
    parser.add_argument("--retries", type=int, default=0, help="失败重试次数（不含首次）")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--sleep", type=float, default=0.0, help="请求间隔秒数")
    parser.add_argument("--api-key", default="", help="直接给 key（不推荐，会进进程表）")
    parser.add_argument("--api-key-env", default="", help="从该环境变量读 key")
    parser.add_argument("--registry-names", choices=["identity", "display"], default="identity")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条（冒烟用）")
    parser.add_argument("--extra-json", default="",
                        help="额外请求体字段（JSON 对象），如关闭思考：{\"thinking\": {\"type\": \"disabled\"}}")
    args = parser.parse_args(argv)
    args.extra = json.loads(args.extra_json) if args.extra_json else {}
    if not isinstance(args.extra, dict):
        print("错误: --extra-json 必须是 JSON 对象", file=sys.stderr)
        return 2

    if not args.api_key and args.api_key_env:
        args.api_key = os.environ.get(args.api_key_env, "")
        if not args.api_key:
            print("错误: 环境变量 " + args.api_key_env + " 为空", file=sys.stderr)
            return 2

    dims, alias_map, registry_names = build_registry(args.registry_names)
    cases = load_cases(args.cases)
    if args.limit:
        cases = cases[: args.limit]
    print("model=%s cases=%d dims=%d aliases=%d max_tokens=%d retries=%d names=%s"
          % (args.model, len(cases), len(dims), len(alias_map), args.max_tokens,
             args.retries, args.registry_names))

    rows: list[dict] = []
    metrics: list = []
    started = time.time()
    for index, case in enumerate(cases, 1):
        prompt = make_prompt(case.conversation, dims, args.prompt_version)
        row, metric = run_case(case, args, prompt, alias_map, registry_names)
        row["case_id"] = case.case_id
        row["difficulty"] = case.difficulty
        row.setdefault("sample", (row.get("raw") or "")[:200])
        rows.append(row)
        metrics.append(metric)
        print("[%02d/%d] %-9s %-9s f1=%s pred=%d/%d wall=%ss attempts=%d%s"
              % (index, len(cases), case.case_id, row["status"],
                 ("%.3f" % row["f1"]) if row["f1"] is not None else "-",
                 row["n_pred"], row["n_gt"], row.get("wall"), row.get("attempts", 1),
                 (" finish=" + str(row.get("finish_reason"))) if row.get("finish_reason") else ""),
              flush=True)
        if args.sleep:
            time.sleep(args.sleep)

    ok_metrics = [m for m, r in zip(metrics, rows) if r["status"] == "ok"]
    agg_all = aggregate_l1_metrics(metrics)
    agg_ok = aggregate_l1_metrics(ok_metrics) if ok_metrics else None
    status_counts: dict = {}
    for row in rows:
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1

    summary = {
        "model": args.model,
        "host": args.host,
        "prompt_version": args.prompt_version,
        "cases_file": str(args.cases),
        "max_tokens": args.max_tokens,
        "retries": args.retries,
        "temperature": args.temperature,
        "extra": args.extra,
        "registry_names": args.registry_names,
        "n_cases": len(cases),
        "n_ok": sum(1 for row in rows if row["status"] == "ok"),
        "status_counts": status_counts,
        "json_ok_rate": round(sum(1 for row in rows if row.get("json_ok")) / max(len(rows), 1), 4),
        "attempts_total": sum(row.get("attempts", 1) for row in rows),
        "avg_wall": round(sum(row["wall"] or 0 for row in rows) / max(len(rows), 1), 2),
        "elapsed": round(time.time() - started, 1),
        "aggregate_all": metrics_dict(agg_all),
        "aggregate_ok": metrics_dict(agg_ok) if agg_ok is not None else None,
    }
    summary["aggregate_all"]["n_cases"] = len(rows)
    if agg_ok is not None:
        summary["aggregate_ok"]["n_cases"] = len(ok_metrics)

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
