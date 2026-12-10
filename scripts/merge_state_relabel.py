# -*- coding: utf-8 -*-
"""scripts/merge_state_relabel.py：state 重标结果的校验与合并（2026-12-10）。

流程位置
--------
`gen_annotation_page.py` 生成标注页 → 人工标 142 条 → **本脚本校验并合并**。

校验什么（口径可追溯是这次重标的核心）
--------------------------------------
1. **完整性**：142 条是否都标了（缺哪条要报出来）
2. **必填**：new_type / new_scope / new_note 三样都不能空——没有理由的标注不算数
3. **合法性**：type ∈ 五值、scope ∈ 四值
4. **组合合规**：按 §10.2 十格表，`semantic+none` / `convention+none` 是判空格；
   标了要显式写明理由（不是禁止，而是必须解释）
5. **变化统计**：旧 state → 新 type 的迁移分布，这是本次重标最想看的数

产物
----
- `docs/eval/state-relabel-report-<日期>.md`（人工可读）
- 合并后的金标准副本（**不覆盖原件**——`tmp/gold/gold_all.jsonl` 保持不动）

用法
----
    python scripts/merge_state_relabel.py --input ~/Downloads/state_relabel.json \
        --gold tmp/gold/gold_all.jsonl --out-dir docs/eval
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

TYPE5 = ("semantic", "episodic", "procedural", "convention", "state")
SCOPE4 = ("user", "agent", "project", "none")

#: §10.2 十格表里「判空」的组合（标它们不算错，但必须写理由）
EMPTY_CELLS = {("semantic", "none"), ("convention", "none")}
#: 非法组合（会走 PENDING_ROUTE，人工队列）
PENDING_CELLS = {
    ("procedural", "user"), ("procedural", "agent"), ("procedural", "project"),
}


def load_relabel(path: Path) -> dict[str, dict]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise SystemExit(f"格式不对（应为数组）：{path}")
    return {str(r.get("id")): r for r in rows}


def load_gold(path: Path) -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            out.append(json.loads(line))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="校验并合并 state 重标结果")
    ap.add_argument("--input", required=True, help="标注页导出的 state_relabel.json")
    ap.add_argument("--gold", default="tmp/gold/gold_all.jsonl")
    ap.add_argument("--out-dir", default="docs/eval")
    args = ap.parse_args(argv)

    gold = load_gold(Path(args.gold))
    state_rows = [
        r for r in gold
        if str((r.get("gold") or {}).get("type") or "").lower() == "state"
    ]
    # 与 gen_annotation_page 的 id 口径保持一致
    id_of = lambda r: f'{r.get("pool")}-{r.get("i")}-{r.get("chunk")}'
    expected = {id_of(r): r for r in state_rows}

    relabel = load_relabel(Path(args.input))

    errors: list[str] = []
    warnings: list[str] = []
    ok: dict[str, dict] = {}

    for rid, g in expected.items():
        r = relabel.get(rid)
        if r is None:
            errors.append(f"缺失：{rid} 未标注")
            continue
        t = str(r.get("new_type") or "").strip().lower()
        s = str(r.get("new_scope") or "").strip().lower()
        note = str(r.get("new_note") or "").strip()
        if not t or not s:
            errors.append(f"未选全：{rid} type={t or '空'} scope={s or '空'}")
            continue
        if not note:
            errors.append(f"无理由：{rid}（本次重标要求每条都写判定理由）")
            continue
        if t not in TYPE5:
            errors.append(f"非法 type：{rid} → {t}")
            continue
        if s not in SCOPE4:
            errors.append(f"非法 scope：{rid} → {s}")
            continue
        if (t, s) in EMPTY_CELLS and len(note) < 8:
            warnings.append(f"判空格但理由过短：{rid} ({t}+{s}) note='{note}'")
        if (t, s) in PENDING_CELLS:
            warnings.append(f"非法组合（会进人工队列）：{rid} ({t}+{s})")
        ok[rid] = {"type": t, "scope": s, "note": note,
                   "old_note": (g.get("note") or "")}

    # ---- 统计 ----
    trans = Counter((ok[k]["type"], ok[k]["scope"]) for k in ok)
    old_empty_note = sum(1 for g in state_rows if not (g.get("note") or "").strip())
    stayed = sum(1 for k, v in ok.items() if v["type"] == "state")

    lines = [
        "# state 金标准重标报告",
        "",
        f"- 输入：`{args.input}`",
        f"- 金标准：`{args.gold}`",
        f"- 待标：**{len(expected)}** 条｜已标合规：**{len(ok)}** 条",
        f"- 原标注无理由：**{old_empty_note}** 条（{old_empty_note/len(expected):.0%}）",
        "",
        "## 迁移分布（旧 state → 新 type/scope）",
        "",
        "| 新 type | 新 scope | 条数 |",
        "|---|---|---|",
    ]
    for (t, s), n in trans.most_common():
        lines.append(f"| {t} | {s} | {n} |")
    lines += [
        "",
        f"**仍保留为 state 的：{stayed} 条（{stayed/len(ok):.0%}）**"
        f"——原标注 142 条全部标 state，重标后若大幅下降，说明原口径按「发生过一次」标、"
        f"与 §10.2「只对本次有效」不一致（见 `docs/eval/type-scope判对率实测-20261210.md` §四）。",
        "",
    ]
    if errors:
        lines += [f"## 阻断（{len(errors)} 条，必须补标）", ""] + [f"- {e}" for e in errors] + [""]
    if warnings:
        lines += [f"## 提示（{len(warnings)} 条）", ""] + [f"- {w}" for w in warnings] + [""]
    if not errors:
        lines += ["## 结论", "", "✅ 全部合规，可合并生成新金标准副本。", ""]

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    report = out_dir / "state-relabel-report.md"
    report.write_text("\n".join(lines), encoding="utf-8")

    # ---- 合并副本（原件永不删：写新文件）----
    if not errors:
        merged = []
        for r in gold:
            m = ok.get(id_of(r))
            item = dict(r)
            if m:
                item["gold_prev"] = r.get("gold")
                item["gold"] = {"type": m["type"], "scope": m["scope"]}
                item["note"] = m["note"]
                item["relabeled_at"] = "2026-12-10"
            merged.append(item)
        out_gold = out_dir / "gold_all_relabeled.jsonl"
        with open(out_gold, "w", encoding="utf-8") as f:
            for item in merged:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        print(f"已合并副本 → {out_gold}（原件 {args.gold} 未改动）")

    print(f"报告 → {report}")
    print(f"合规 {len(ok)}/{len(expected)}｜阻断 {len(errors)}｜提示 {len(warnings)}")
    if trans:
        print("迁移 Top5:", trans.most_common(5))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
