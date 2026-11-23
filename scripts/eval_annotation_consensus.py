# -*- coding: utf-8 -*-
"""双标一致性（IAA）与合议集生成（T-446）。

输入：对话文件 + 两名标注者的独立标注。
输出：
  1. IAA 报告（逐 case 维度并集 Jaccard、记忆条数一致率、13 维 Cohen kappa）
  2. 合议集 YAML（只保留「两名标注者记忆条数一致 + 维度并集 Jaccard ≥ 阈值」的 case）

为什么这么做：单标注者的 GT 只是一个标注者的意见。合成集真正的隐患不是「写得好不好」，
而是「换个人标会不会不一样」。IAA 就是把这个隐患变成数字；合议集则是把不可靠的 case
剔除，而不是靠某个人拍板。

用法：
  python scripts/eval_annotation_consensus.py \
      --conversations eval/cases/synthetic_v004/conversations_blind.yaml \
      --a eval/cases/synthetic_v004/annotation_b.yaml \
      --b eval/cases/synthetic_v004/annotation_c.yaml \
      --out-yaml eval/cases/synthetic_v004/consensus.yaml \
      --out-json tmp/iaa_v004.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from sgme import config as sgme_config  # noqa: E402

# 合成集合议集的 case_id 映射到 eval-1NN 段（loader 要求 eval-{NNN}）
EVAL_ID_BASE = 100


def dim_union(memories) -> set:
    out: set = set()
    for mem in memories or []:
        out |= set(mem.get("dimensions") or [])
    return out


def jaccard(a: set, b: set) -> float:
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def cohen_kappa(rows_a: list[list[int]], rows_b: list[list[int]]) -> float:
    """rows_*: 每 case 一个 13 维 0/1 向量。"""
    n = 0
    agree = 0
    ones_a = ones_b = both_one = 0
    for va, vb in zip(rows_a, rows_b):
        for xa, xb in zip(va, vb):
            n += 1
            ones_a += xa
            ones_b += xb
            if xa == xb:
                agree += 1
                if xa == 1:
                    both_one += 1
    if n == 0:
        return 0.0
    p_observed = agree / n
    p_a1 = ones_a / n
    p_b1 = ones_b / n
    p_expected = p_a1 * p_b1 + (1 - p_a1) * (1 - p_b1)
    if p_expected >= 1.0:
        return 1.0
    return (p_observed - p_expected) / (1 - p_expected)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="双标一致性与合议集")
    parser.add_argument("--conversations", required=True)
    parser.add_argument("--a", required=True)
    parser.add_argument("--b", required=True)
    parser.add_argument("--out-yaml", required=True)
    parser.add_argument("--out-json", required=True)
    parser.add_argument("--min-jaccard", type=float, default=0.8,
                        help="维度并集 Jaccard 下限，低于此值不进入合议集")
    args = parser.parse_args(argv)

    conv = {c["case_id"]: c for c in (yaml.safe_load(Path(args.conversations).read_text(encoding="utf-8")).get("cases") or [])}
    ann_a = {c["case_id"]: c for c in (yaml.safe_load(Path(args.a).read_text(encoding="utf-8")).get("cases") or [])}
    ann_b = {c["case_id"]: c for c in (yaml.safe_load(Path(args.b).read_text(encoding="utf-8")).get("cases") or [])}

    ids = [c for c in conv if c in ann_a and c in ann_b]
    missing = sorted(set(conv) - set(ids))
    dims = [d["id"] for d in sgme_config.load_dimensions()]
    dim_index = {d: i for i, d in enumerate(dims)}

    per_case = []
    rows_a, rows_b = [], []
    count_agree = both_empty = 0
    jaccards = []
    for cid in ids:
        ma = ((ann_a[cid].get("expected_l1") or {}).get("memories")) or []
        mb = ((ann_b[cid].get("expected_l1") or {}).get("memories")) or []
        ua, ub = dim_union(ma), dim_union(mb)
        j = jaccard(ua, ub)
        c_agree = len(ma) == len(mb)
        count_agree += c_agree
        both_empty += (not ma and not mb)
        jaccards.append(j)
        rows_a.append([1 if d in ua else 0 for d in dims])
        rows_b.append([1 if d in ub else 0 for d in dims])
        per_case.append({
            "case_id": cid, "n_a": len(ma), "n_b": len(mb),
            "count_agree": c_agree, "jaccard": round(j, 4),
            "only_a": sorted(ua - ub), "only_b": sorted(ub - ua),
        })

    n = len(ids)
    consensus = [p["case_id"] for p in per_case
                 if p["count_agree"] and p["jaccard"] >= args.min_jaccard]

    report = {
        "n_cases": n,
        "missing_in_annotations": missing,
        "count_agree_rate": round(count_agree / max(n, 1), 4),
        "mean_dim_jaccard": round(sum(jaccards) / max(n, 1), 4),
        "cohen_kappa_13dims": round(cohen_kappa(rows_a, rows_b), 4),
        "both_empty_cases": sum(1 for p in per_case if p["n_a"] == 0 and p["n_b"] == 0),
        "consensus_cases": len(consensus),
        "min_jaccard": args.min_jaccard,
        "worst_disagreements": sorted(per_case, key=lambda p: (p["jaccard"], -abs(p["n_a"] - p["n_b"])))[:8],
        "total_memories_a": sum(p["n_a"] for p in per_case),
        "total_memories_b": sum(p["n_b"] for p in per_case),
    }

    out = Path(args.out_json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": report, "per_case": per_case}, ensure_ascii=False, indent=1),
                   encoding="utf-8")

    # 合议集：保留双方一致的 case，GT 取 A（分歧已被一致性门槛排除）
    cases = []
    for cid in consensus:
        conv_case = conv[cid]
        memories = include_memories((ann_a[cid].get("expected_l1") or {}).get("memories") or [])
        # loader 要求 case_id 形如 eval-{NNN}；合成集映射到 eval-1NN 段避免与真实集撞号
        suffix = cid.split("-")[-1]
        eval_id = "eval-%03d" % (EVAL_ID_BASE + int(suffix)) if suffix.isdigit() else cid
        cases.append({
            "case_id": eval_id,
            "expect_no_memory": not memories,
            "source": "synthetic",
            "difficulty": conv_case.get("difficulty", "medium"),
            "conversation": conv_case["conversation"],
            "expected_l1": {"memories": memories},
            "expected_l2": {"scene_labels": [], "template_section": {}},
            "notes": "%s | 双标合议；A n=%d, B n=%d, 维度并集 Jaccard=%.2f"
                     % (cid, _n(ann_a[cid]), _n(ann_b[cid]),
                        per_case[[p["case_id"] for p in per_case].index(cid)]["jaccard"]),
        })

    doc = {
        "meta": {
            "version": "v004_synthetic_consensus",
            "total_cases": len(cases),
            "derived_from": [Path(args.a).name, Path(args.b).name],
            "iaa": {k: report[k] for k in ("count_agree_rate", "mean_dim_jaccard",
                                           "cohen_kappa_13dims", "consensus_cases")},
            "rule": "保留「记忆条数一致 且 维度并集 Jaccard >= %.2f」的 case；GT 取标注者 A" % args.min_jaccard,
        },
        "cases": cases,
    }
    Path(args.out_yaml).write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=200),
                                   encoding="utf-8")

    print("用例 %d | 条数一致率 %.2f | 维度并集 Jaccard %.3f | kappa %.3f"
          % (n, report["count_agree_rate"], report["mean_dim_jaccard"], report["cohen_kappa_13dims"]))
    print("合议保留 %d/%d -> %s" % (len(cases), n, args.out_yaml))
    print("分歧最大的 3 条:")
    for p in report["worst_disagreements"][:3]:
        print("  %s  A=%d 条 B=%d 条  J=%.2f  仅A有=%s 仅B有=%s"
              % (p["case_id"], p["n_a"], p["n_b"], p["jaccard"], p["only_a"], p["only_b"]))
    return 0


def _n(ann_case) -> int:
    return len(((ann_case.get("expected_l1") or {}).get("memories")) or [])


def include_memories(memories):
    """只保留评测需要的字段，并补默认值。"""
    keep = []
    for mem in memories:
        keep.append({
            "content": mem.get("content", ""),
            "dimensions": list(mem.get("dimensions") or []),
            "memory_type": mem.get("memory_type", "persona"),
            "priority": int(mem.get("priority", 70)),
            "time_velocity": mem.get("time_velocity", "static"),
            "source_message_ids": list(mem.get("source_message_ids") or []),
        })
    return keep


if __name__ == "__main__":
    raise SystemExit(main())
