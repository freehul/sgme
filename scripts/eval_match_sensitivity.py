# -*- coding: utf-8 -*-
"""记忆配对的相似度阈值敏感性扫描（T-445）。

维度 F1 的第 0 步是「预测记忆 ↔ GT 记忆」按内容相似度贪心配对，阈值为
eval/metrics.py 的 MATCH_THRESHOLD（默认 0.5）。该阈值换一个值，排名与差距都可能变，
所以横向比模型时必须报告敏感性——否则「某模型更强」可能只是「它写得更像 GT」。

只用结果 JSON 里落盘的 pred 重算，不调用任何模型。

用法：
  python scripts/eval_match_sensitivity.py --cases eval/cases/v003_baseline.yaml --inputs Q3=a.json DS=b.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.loader import load_cases                              # noqa: E402
from eval.metrics import _compute_dimension_tp_fp_fn, _content_similarity  # noqa: E402


def greedy_match(preds, gts, threshold):
    """与 eval.metrics._match_memories 同算法的可调阈值版本。"""
    candidates = []
    for i, pred in enumerate(preds):
        for j, gt in enumerate(gts):
            sim = _content_similarity(pred.get("content", ""), gt.content)
            if sim >= threshold:
                candidates.append((sim, i, j))
    candidates.sort(key=lambda x: x[0], reverse=True)
    used_p, used_g, matched = set(), set(), []
    for _sim, i, j in candidates:
        if i in used_p or j in used_g:
            continue
        used_p.add(i)
        used_g.add(j)
        matched.append((i, j))
    unmatched_preds = [i for i in range(len(preds)) if i not in used_p]
    unmatched_gts = [j for j in range(len(gts)) if j not in used_g]
    return matched, unmatched_preds, unmatched_gts


def micro_f1(model_rows, case_map, threshold):
    tp = fp = fn = 0
    for row in model_rows:
        preds = row.get("pred") or []
        gt = case_map[row["case_id"]].expected_l1.memories
        matched, unmatched_preds, unmatched_gts = greedy_match(preds, gt, threshold)
        a, b, c, _ = _compute_dimension_tp_fp_fn(
            matched, preds, gt, unmatched_preds, unmatched_gts,
        )
        tp += a
        fp += b
        fn += c
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return round(f1, 4), round(precision, 4), round(recall, 4)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="配对阈值敏感性扫描")
    parser.add_argument("--cases", required=True)
    parser.add_argument("--inputs", nargs="+", required=True, help="LABEL=path")
    parser.add_argument("--thresholds", default="0.30,0.35,0.40,0.45,0.50,0.55,0.60,0.70")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    case_map = {c.case_id: c for c in load_cases(args.cases)}
    models = {}
    for item in args.inputs:
        label, path = item.split("=", 1)
        models[label] = json.loads(Path(path).read_text(encoding="utf-8")).get("rows", [])

    thresholds = [float(x) for x in args.thresholds.split(",") if x.strip()]
    labels = list(models)

    lines = ["# 配对阈值敏感性（v026 维度 F1）", "",
             "| 阈值 | " + " | ".join(labels) + " |",
             "|---" * (len(labels) + 1) + "|"]
    result = {}
    for threshold in thresholds:
        row = {}
        for label in labels:
            f1, precision, recall = micro_f1(models[label], case_map, threshold)
            row[label] = {"f1": f1, "precision": precision, "recall": recall}
        result["%.2f" % threshold] = row
        lines.append("| %.2f | " % threshold
                     + " | ".join("%.4f" % row[label]["f1"] for label in labels) + " |")

    lines.append("")
    if len(labels) >= 2:
        a, b = labels[0], labels[1]
        spread = [result[k][a]["f1"] - result[k][b]["f1"] for k in result]
        lines.append("%s − %s 的差距区间：[%+.4f, %+.4f]（最小 / 最大）"
                     % (a, b, min(spread), max(spread)))
        lines.append("")
        lines.append("> 差距随阈值变动超过 2 倍时，不能只报单一阈值下的排名："
                     "排名稳定但幅度不可信，需同时披露「配对成功率」这一中间量。")

    text = "\n".join(lines)
    print(text)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        out.with_suffix(".json").write_text(json.dumps(result, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
        print("\nsaved: " + str(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
