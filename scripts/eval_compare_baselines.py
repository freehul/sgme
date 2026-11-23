# -*- coding: utf-8 -*-
"""三方提炼基线对比（T-444）：共同样本集 + 配对 bootstrap + 失败成分。

输入是 scripts/eval_baseline_f1.py 产出的结果 JSON（含 rows / summary）。
只做统计，不发起任何模型调用。

用法：
  python scripts/eval_compare_baselines.py \
      --inputs Q3=tmp/eval-v2/eval_f1_q3_v2.json \
               IQ2=tmp/eval-v2/eval_f1_iq2xxs_v2.json \
               DS=tmp/eval-v2/eval_f1_ds_v2_8192.json \
      [--baseline Q3] [--boot 10000] [--out tmp/eval-v2/compare.md]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(path: str) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = {row["case_id"]: row for row in data.get("rows", [])}
    return {"summary": data.get("summary", {}), "rows": rows, "path": path}


def micro(case_ids, rows) -> dict:
    tp = fp = fn = 0
    for case_id in case_ids:
        row = rows[case_id]
        tp += row.get("tp") or 0
        fp += row.get("fp") or 0
        fn += row.get("fn") or 0
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"f1": round(f1, 4), "precision": round(precision, 4),
            "recall": round(recall, 4), "tp": tp, "fp": fp, "fn": fn,
            "n_cases": len(case_ids)}


def bootstrap(case_ids, rows_a, rows_b, rounds: int, seed: int = 7) -> dict:
    """配对 bootstrap：同一批 case 重采样，比两个模型的 micro F1 差。"""
    rng = random.Random(seed)
    deltas = []
    for _ in range(rounds):
        sample = [rng.choice(case_ids) for _ in case_ids]
        deltas.append(micro(sample, rows_a)["f1"] - micro(sample, rows_b)["f1"])
    deltas.sort()
    n = len(deltas)
    return {
        "rounds": rounds,
        "mean_delta": round(sum(deltas) / n, 4),
        "ci95_low": round(deltas[int(0.025 * n)], 4),
        "ci95_high": round(deltas[int(0.975 * n)], 4),
        "p_a_gt_b": round(sum(1 for d in deltas if d > 0) / n, 3),
    }


def per_case_tally(case_ids, rows_a, rows_b) -> dict:
    win = lose = tie = 0
    for case_id in case_ids:
        fa = rows_a[case_id].get("f1") or 0.0
        fb = rows_b[case_id].get("f1") or 0.0
        if abs(fa - fb) < 1e-9:
            tie += 1
        elif fa > fb:
            win += 1
        else:
            lose += 1
    return {"win": win, "lose": lose, "tie": tie}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="三方基线对比")
    parser.add_argument("--inputs", nargs="+", required=True,
                        help="形如 Q3=path/to.json 的若干输入")
    parser.add_argument("--baseline", default="", help="配对比较的基准标签（默认第一个）")
    parser.add_argument("--boot", type=int, default=10000)
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    models: dict[str, dict] = {}
    for item in args.inputs:
        if "=" not in item:
            print("输入格式应为 LABEL=path: " + item, file=sys.stderr)
            return 2
        label, path = item.split("=", 1)
        loaded = load(path)
        loaded["label"] = label
        models[label] = loaded

    labels = list(models)
    base_label = args.baseline or labels[0]
    if base_label not in models:
        print("基准标签不存在: " + base_label, file=sys.stderr)
        return 2

    all_ids = sorted(set.intersection(*[set(m["rows"]) for m in models.values()]))
    ok_ids = [case_id for case_id in all_ids
              if all(models[label]["rows"][case_id].get("status") == "ok" for label in labels)]

    lines: list[str] = []
    result: dict = {"labels": labels, "baseline": base_label,
                    "n_all": len(all_ids), "n_common_ok": len(ok_ids)}

    lines.append("# 三方基线对比（口径 v2）")
    lines.append("")
    lines.append("- 共同用例数：%d（全量） / %d（三方均解析成功）" % (len(all_ids), len(ok_ids)))
    lines.append("- 基准：%s" % base_label)
    lines.append("")

    lines.append("## 一、共同成功样本集（%d 条）" % len(ok_ids))
    lines.append("")
    lines.append("| 模型 | F1 | Precision | Recall | TP/FP/FN |")
    lines.append("|---|---|---|---|---|")
    for label in labels:
        stats = micro(ok_ids, models[label]["rows"])
        result.setdefault("common_ok", {})[label] = stats
        lines.append("| %s | %.4f | %.4f | %.4f | %d/%d/%d |"
                     % (label, stats["f1"], stats["precision"], stats["recall"],
                        stats["tp"], stats["fp"], stats["fn"]))
    lines.append("")

    lines.append("## 一之二、用例级维度覆盖（T-445：与记忆粒度解耦）")
    lines.append("")
    lines.append("| 模型 | hit_rate（GT 话题命中率） | jaccard | 命中/GT维度 |")
    lines.append("|---|---|---|---|")
    for label in labels:
        agg = models[label]["summary"].get("aggregate_all", {})
        lines.append("| %s | %.4f | %.4f | %s/%s |"
                     % (label, agg.get("dimension_hit_rate") or 0.0,
                        agg.get("dimension_jaccard") or 0.0,
                        agg.get("hit_dim_count"), agg.get("gt_dim_count")))
    lines.append("")
    result["common_ok_coverage"] = {
        label: {
            "hit_rate": models[label]["summary"].get("aggregate_all", {}).get("dimension_hit_rate"),
            "jaccard": models[label]["summary"].get("aggregate_all", {}).get("dimension_jaccard"),
        }
        for label in labels
    }
    lines.append("")
    lines.append("## 二、全量口径（失败按零预测计入）")
    lines.append("")
    lines.append("| 模型 | 成功/总数 | F1 | JSON 合规 | 平均秒/条 | 思考 token 中位 |")
    lines.append("|---|---|---|---|---|---|")
    for label in labels:
        rows = models[label]["rows"]
        summary = models[label]["summary"]
        reasoning = sorted((row.get("reasoning_tok") or 0) for row in rows.values())
        median_reasoning = reasoning[len(reasoning) // 2] if reasoning else 0
        status_counts = summary.get("status_counts", {})
        n_ok = summary.get("n_ok")
        lines.append("| %s | %s/%s | %.4f | %.2f | %s | %d |"
                     % (label, n_ok, summary.get("n_cases"),
                        summary.get("aggregate_all", {}).get("f1", 0.0),
                        summary.get("json_ok_rate", 0.0),
                        summary.get("avg_wall"), median_reasoning))
        if status_counts:
            lines.append("| | %s | | | | |"
                         % (" / ".join("%s=%d" % (k, v) for k, v in sorted(status_counts.items()))))
    lines.append("")

    lines.append("## 三、配对 bootstrap（共同成功样本，%d 次）" % args.boot)
    lines.append("")
    lines.append("| 对比 | ΔF1 均值 | 95% CI | P(基准更优) | 逐条 胜/负/平 |")
    lines.append("|---|---|---|---|---|")
    result["bootstrap"] = {}
    for label in labels:
        if label == base_label:
            continue
        stats = bootstrap(ok_ids, models[base_label]["rows"], models[label]["rows"], args.boot)
        tally = per_case_tally(ok_ids, models[base_label]["rows"], models[label]["rows"])
        result["bootstrap"]["%s_vs_%s" % (base_label, label)] = {**stats, **tally}
        lines.append("| %s − %s | %+.4f | [%+.4f, %+.4f] | %.3f | %d/%d/%d |"
                     % (base_label, label, stats["mean_delta"], stats["ci95_low"],
                        stats["ci95_high"], stats["p_a_gt_b"],
                        tally["win"], tally["lose"], tally["tie"]))
    lines.append("")

    lines.append("## 四、失败成分（全量，按 case 统计）")
    lines.append("")
    lines.append("| 模型 | 状态 | 条数 | 涉及 case |")
    lines.append("|---|---|---|---|")
    for label in labels:
        buckets: dict[str, list[str]] = {}
        for case_id in all_ids:
            status = models[label]["rows"][case_id].get("status", "unknown")
            if status == "ok":
                continue
            buckets.setdefault(status, []).append(case_id)
        result.setdefault("failures", {})[label] = {k: v for k, v in buckets.items()}
        for status in sorted(buckets):
            lines.append("| %s | %s | %d | %s |" % (label, status, len(buckets[status]),
                                                    ", ".join(buckets[status])))
    lines.append("")
    lines.append("## 五、辅助指标（v026 不输出 memory_type / priority，故通常为 —）")
    lines.append("")
    lines.append("| 模型 | type_acc | time_velocity_acc | priority MAE | GT 记忆数 | 有 priority 的对 |")
    lines.append("|---|---|---|---|---|---|")
    for label in labels:
        agg = models[label]["summary"].get("aggregate_all", {})

        def fmt(value):
            return "—" if value is None else "%.4f" % value

        lines.append("| %s | %s | %s | %s | %s | %s |"
                     % (label, fmt(agg.get("type_acc")), fmt(agg.get("time_velocity_acc")),
                        fmt(agg.get("pri_mae")), agg.get("subsidiary_gt_count"),
                        agg.get("priority_pair_count")))
    lines.append("")

    text = "\n".join(lines)
    print(text)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        json_out = out.with_suffix(".json")
        json_out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        print("\nsaved: " + str(out) + " / " + str(json_out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
