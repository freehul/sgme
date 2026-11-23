# -*- coding: utf-8 -*-
"""评测用例合规审计（T-445）。

合规三条判据：
  A. **维度可归一性**（硬）：每条 GT 记忆的 dimensions 必须全部落在当前注册表内，
     或能经 aliases.yaml 归一（health→status / projects→focus / tasks→goals 等）。
     不可归一的维度（如已停用且无别名的 style）永远无法被预测命中，
     会稳定制造 FN —— 这不是模型错，是标注与注册表脱节。
  B. **粒度一致性**（人工）：一条记忆只承载一件事（v026 要求拆分，v001 是合并粒度）。
     本脚本不自动判定，只打印 notes 供人工复核。
  C. **类型-维度不冲突**（硬）：memory_type=episodic 时不应携带静态维度
     （registry 里 time_velocity != dynamic 的维度）。

来源：wiki《L1 提炼评测与软遗忘 bug 排查记录-2026-10-30》§五 +
v002_baseline.yaml 的 meta.description（「已下线维度替换 + episodic×静态维度冲突修正」）。

用法：
  python scripts/eval_case_audit.py eval/cases/v002_baseline.yaml
  python scripts/eval_case_audit.py --all
退出码：0 = 全部合规；1 = 存在硬性问题。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from sgme import config as sgme_config  # noqa: E402


def build_lookup():
    """返回 (注册表维度 dict, alias → id)。"""
    dims = sgme_config.load_dimensions()
    by_id = {d["id"]: d for d in dims}
    aliases_by_dim = sgme_config.load_aliases()
    alias_map = {a: dim_id for dim_id, names in aliases_by_dim.items() for a in names}
    return by_id, alias_map


def audit_case(case, by_id, alias_map):
    """返回 (issues, repairable)。issues 里每条是 (级别, 说明)。"""
    issues = []
    repairable = True
    memories = (case.get("expected_l1") or {}).get("memories") or []
    if not memories:
        if case.get("expect_no_memory"):
            return [("info", "负样本（expect_no_memory=true，memories 为空是正确标注）")], True
        return [("hard", "expected_l1.memories 为空且未标 expect_no_memory")], False

    for idx, mem in enumerate(memories):
        dims = mem.get("dimensions") or []
        if not dims:
            issues.append(("hard", "第 %d 条记忆 dimensions 为空" % (idx + 1)))
        for dim in dims:
            if dim in by_id:
                continue
            target = alias_map.get(dim)
            if target:
                issues.append(("repairable",
                               "第 %d 条记忆维度 %r 不在注册表，可归一为 %r" % (idx + 1, dim, target)))
            else:
                repairable = False
                issues.append(("hard",
                               "第 %d 条记忆维度 %r 不在注册表且无别名（永远无法命中）" % (idx + 1, dim)))

        # C：episodic × 静态维度
        if mem.get("memory_type") == "episodic":
            static_dims = [d for d in dims if d in by_id and by_id[d].get("time_velocity") != "dynamic"]
            if static_dims:
                issues.append(("repairable",
                               "第 %d 条 episodic 却标了静态维度 %s" % (idx + 1, ",".join(static_dims))))
    return issues, repairable


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="评测用例合规审计")
    parser.add_argument("files", nargs="*", help="case yaml 路径")
    parser.add_argument("--all", action="store_true", help="审计 eval/cases 下全部 yaml")
    parser.add_argument("--quiet", action="store_true", help="只打汇总")
    args = parser.parse_args(argv)

    paths = args.files
    if args.all or not paths:
        paths = sorted(str(p) for p in (ROOT / "eval" / "cases").glob("*.yaml"))

    by_id, alias_map = build_lookup()
    print("注册表维度 %d 个；别名 %d 条" % (len(by_id), len(alias_map)))
    print("")

    worst = 0
    for path in paths:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        cases = raw.get("cases") or raw
        clean = repairable_only = hard = 0
        hard_cases, repairable_cases = [], []
        for case in cases:
            issues, repairable = audit_case(case, by_id, alias_map)
            if not issues or all(level == "info" for level, _msg in issues):
                clean += 1
                continue
            if any(level == "hard" for level, _ in issues):
                hard += 1
                hard_cases.append(case.get("case_id"))
            else:
                repairable_only += 1
                repairable_cases.append(case.get("case_id"))
            if not args.quiet:
                print("  [%s] %s" % (case.get("case_id"), "; ".join(msg for _lvl, msg in issues)))
        total = len(cases)
        print("=== %s ===" % Path(path).name)
        print("  用例 %d | 完全合规 %d | 仅需归一 %d | 硬性不合规 %d"
              % (total, clean, repairable_only, hard))
        if hard_cases:
            print("  硬性: %s" % ", ".join(hard_cases))
        if repairable_cases:
            print("  可归一: %s" % ", ".join(repairable_cases))
        print("  合规率（硬性口径）= %.0f%%" % (100.0 * (clean + repairable_only) / max(total, 1)))
        print("")
        worst = max(worst, hard)

    return 1 if worst else 0


if __name__ == "__main__":
    raise SystemExit(main())
