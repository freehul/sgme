# -*- coding: utf-8 -*-
"""由 v002 生成 v003 合规基线集（T-445）。

只做一件确定性的事：把 GT 维度全部归一到当前注册表，修掉 v002 残留的 style。
依据：aliases.yaml 里 T-203 G2 已声明「style 已停用，维度并入 preferences，
别名一并迁移」——但英文 token style 本身没进别名表，导致 12 条用例的维度
永远无法被预测命中（必然 FN）。

改动全部可审计：写出 tmp/relabel_v003_log.json（逐条 before/after）。
不改 content、不改 memory_type、不改 priority、不改 expected_l2。

用法：
  python scripts/eval_case_build_v003.py [--check]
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

SRC = ROOT / "eval" / "cases" / "v002_baseline.yaml"
DST = ROOT / "eval" / "cases" / "v003_baseline.yaml"
LOG = ROOT / "tmp" / "relabel_v003_log.json"

# 确定性映射：仅收录「别名表已声明但缺少英文 token」的情况。
EXTRA_ALIASES = {
    "style": "preferences",   # T-203 G2：style 维度并入 preferences
}


def build_maps():
    by_id = {d["id"] for d in sgme_config.load_dimensions()}
    aliases_by_dim = sgme_config.load_aliases()
    alias_map = {a: dim_id for dim_id, names in aliases_by_dim.items() for a in names}
    alias_map.update(EXTRA_ALIASES)
    return by_id, alias_map


def normalize_dim(dim: str, by_id: set, alias_map: dict):
    """返回 (新维度, 处理方式)。处理方式 ∈ keep / alias / unmapped。"""
    if dim in by_id:
        return dim, "keep"
    if dim in alias_map and alias_map[dim] in by_id:
        return alias_map[dim], "alias"
    return dim, "unmapped"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成 v003 合规基线集")
    parser.add_argument("--check", action="store_true", help="只报告差异，不写文件")
    args = parser.parse_args(argv)

    raw = yaml.safe_load(SRC.read_text(encoding="utf-8")) or {}
    cases = raw.get("cases") or []
    by_id, alias_map = build_maps()

    log: list[dict] = []
    stats = {"cases": len(cases), "dim_changed": 0, "dim_unchanged": 0, "unmapped": 0}
    for case in cases:
        for mi, mem in enumerate((case.get("expected_l1") or {}).get("memories") or []):
            dims = mem.get("dimensions") or []
            new_dims = []
            for dim in dims:
                new_dim, how = normalize_dim(dim, by_id, alias_map)
                if how == "unmapped":
                    stats["unmapped"] += 1
                    log.append({"case_id": case["case_id"], "memory_index": mi,
                                "before": dim, "after": None, "how": "unmapped"})
                    new_dims.append(dim)          # 保留原值，交由审计器报硬性问题
                    continue
                if how == "alias":
                    stats["dim_changed"] += 1
                    log.append({"case_id": case["case_id"], "memory_index": mi,
                                "before": dim, "after": new_dim, "how": "alias"})
                else:
                    stats["dim_unchanged"] += 1
                if new_dim not in new_dims:
                    new_dims.append(new_dim)
            mem["dimensions"] = new_dims

    print("用例 %d | 维度归一 %d | 保持不变 %d | 无法归一 %d"
          % (stats["cases"], stats["dim_changed"], stats["dim_unchanged"], stats["unmapped"]))
    if args.check:
        print("--check 模式，不写文件")
        return 1 if stats["unmapped"] else 0

    raw["meta"] = {
        "version": "v003",
        "created_at": "2026-11-23T23:30:00Z",
        "total_cases": len(cases),
        "description": (
            "SGME L1 评测基线 v003：在 v002 基础上把 GT 维度补全归一到当前 13 维注册表。"
            "唯一改动是 v002 残留的英文 token style → preferences（T-203 G2 声明 style 已并入 "
            "preferences，但别名表缺英文 token）。content / memory_type / priority / "
            "expected_l2 一律未改，可与 v002 对比。"
        ),
        "derived_from": "v002",
        "relabel_method": "规则化（零 LLM），明细见 tmp/relabel_v003_log.json",
        "relabel_stats": {
            "dimension_changed": stats["dim_changed"],
            "dimension_unchanged": stats["dim_unchanged"],
            "dimension_unmapped": stats["unmapped"],
        },
        "extra_alias_table": EXTRA_ALIASES,
    }
    DST.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, width=200),
                   encoding="utf-8")
    LOG.parent.mkdir(parents=True, exist_ok=True)
    LOG.write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")
    print("写入 " + str(DST))
    print("日志 " + str(LOG))
    return 1 if stats["unmapped"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
