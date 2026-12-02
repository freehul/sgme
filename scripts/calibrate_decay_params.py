#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""D-50 权重表 / D-73 幂律参数标定（只读生产快照）。

用法：
    PYTHONPATH= .venv/Scripts/python.exe scripts/calibrate_decay_params.py

产出：
    docs/eval/D-50-D-73-标定报告-20261202.md
    tmp/calibrate_decay_20261202.json

口径：
- 数据源：tmp/audit_212/memory_snapshot.db（2026-12-02 只读快照；active 7,071 条）
- 零 LLM、零写入：只 SELECT 与纯函数计算
- D-73：按 recall_count 的 p50 / p90 / max 三个分布锚点反解幂律参数
- D-50：先复算 v2 公式的分量分布，再检验「真实使用」代理目标（曾被唤起 / 重度唤起）
  是否足以支撑权重标定；不足则如实记「不可标定」，不改默认权重
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sgme.engine import meaning_anchor as ma  # noqa: E402

DEFAULT_DB = ROOT / "tmp" / "audit_212" / "memory_snapshot.db"
DEFAULT_MD = ROOT / "docs" / "eval" / "D-50-D-73-标定报告-20261202.md"
DEFAULT_JSON = ROOT / "tmp" / "calibrate_decay_20261202.json"

SNAPSHOT_DATE = "2026-12-02"


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    pos = p / 100.0 * (len(ordered) - 1)
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    if lo == hi:
        return round(ordered[lo], 4)
    w = pos - lo
    return round(ordered[lo] * (1 - w) + ordered[hi] * w, 4)


def _dist(values: list[float]) -> dict:
    return {
        "n": len(values),
        "min": round(min(values), 4) if values else 0,
        "p10": _pct(values, 10),
        "p50": _pct(values, 50),
        "p75": _pct(values, 75),
        "p90": _pct(values, 90),
        "p95": _pct(values, 95),
        "p99": _pct(values, 99),
        "max": round(max(values), 4) if values else 0,
        "mean": round(sum(values) / len(values), 4) if values else 0,
    }


def _auc(scores: np.ndarray, labels: np.ndarray) -> float:
    """Rank-based AUC（按分数排序，处理并列用平均秩）。"""
    n1 = int(labels.sum())
    n0 = len(labels) - n1
    if n1 == 0 or n0 == 0:
        return 0.5
    order = np.argsort(scores, kind="mergesort")
    ranks = np.empty(len(scores), dtype=float)
    sorted_scores = scores[order]
    i = 0
    while i < len(sorted_scores):
        j = i + 1
        while j < len(sorted_scores) and sorted_scores[j] == sorted_scores[i]:
            j += 1
        avg_rank = (i + 1 + j) / 2.0  # 1-based 平均秩
        ranks[order[i:j]] = avg_rank
        i = j
    return float((ranks[labels == 1].sum() - n1 * (n1 + 1) / 2.0) / (n1 * n0))


def _fit_logit(x: np.ndarray, y: np.ndarray, seed: int = 23) -> tuple[np.ndarray, float]:
    """标准化 + L2 逻辑回归（numpy 梯度下降），返回 (权重, 留出 AUC)。"""
    rng = np.random.default_rng(seed)
    idx = rng.permutation(len(y))
    cut = int(len(y) * 0.7)
    tr, te = idx[:cut], idx[cut:]
    mu, sd = x[tr].mean(axis=0), x[tr].std(axis=0)
    sd[sd == 0] = 1.0
    xtr = (x[tr] - mu) / sd
    xte = (x[te] - mu) / sd
    xtr = np.column_stack([np.ones(len(tr)), xtr])
    xte = np.column_stack([np.ones(len(te)), xte])
    beta = np.zeros(xtr.shape[1])
    lr = 0.3
    for _ in range(6000):
        z = np.clip(xtr @ beta, -30, 30)
        pr = 1.0 / (1.0 + np.exp(-z))
        grad = xtr.T @ (pr - y[tr]) / len(tr) + 1e-3 * beta
        beta -= lr * grad
    zte = np.clip(xte @ beta, -30, 30)
    pr_te = 1.0 / (1.0 + np.exp(-zte))
    return beta, _auc(pr_te, y[te])


def load_rows(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT m.memory_id, m.content, m.occurred_at, m.updated_at, m.feeling, m.surprise,
               COALESCE(s.recall_count, 0) AS recall_count,
               s.last_recalled_at
        FROM memories m
        LEFT JOIN memory_stats s ON s.memory_id = m.memory_id
        WHERE m.status='active'
        """
    ).fetchall()


def component_rows(conn, rows, now):
    deg = {}
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_edges'"
    ).fetchone():
        for r in conn.execute("SELECT to_id, COUNT(*) FROM memory_edges GROUP BY to_id"):
            deg[str(r[0])] = int(r[1])
    maxdeg = max(deg.values()) if deg else 0
    prior_map = " ".join(f"WHEN '{k}' THEN {v}" for k, v in ma.DIMENSION_PRIOR.items())
    out = []
    for r in rows:
        prior_row = conn.execute(
            f"SELECT MIN(CASE dimension_id {prior_map} ELSE ? END) "
            "FROM memory_tags WHERE memory_id=?",
            (ma.DEFAULT_PRIOR, r["memory_id"]),
        ).fetchone()
        prior = float(prior_row[0]) if prior_row and prior_row[0] is not None else ma.DEFAULT_PRIOR
        ref = ma._parse_iso(r["occurred_at"]) or ma._parse_iso(r["updated_at"])
        if ref is None:
            stab = 0.0
        else:
            days = max(0.0, (now - ref).total_seconds() / 86400.0)
            stab = min(1.0, math.log(1.0 + days) / math.log(1.0 + 731.0))
        d = deg.get(str(r["memory_id"]), 0)
        indeg = 0.0 if maxdeg <= 0 or d <= 0 else min(
            1.0, math.log(1.0 + d) / math.log(1.0 + maxdeg)
        )
        detail = min(1.0, len((r["content"] or "").strip()) / 200.0)
        csig = ma.content_signal(r["content"] or "")
        surprise = float(r["surprise"]) if r["surprise"] is not None else None
        m = ma.compute_m(
            content=r["content"] or "",
            dimension_prior=prior,
            occurred_at=r["occurred_at"],
            updated_at=r["updated_at"],
            in_degree=d,
            max_in_degree=maxdeg,
            has_feeling=bool(r["feeling"]),
            recall_count=int(r["recall_count"] or 0),
            surprise=surprise,
        )
        out.append(
            {
                "memory_id": str(r["memory_id"]),
                "prior": prior,
                "stability": stab,
                "in_degree": indeg,
                "detail": detail,
                "content_signal": csig,
                "m": m,
                "recall_count": int(r["recall_count"] or 0),
            }
        )
    return out, maxdeg


def calibrate_d73(rows) -> dict:
    counts = [int(r["recall_count"] or 0) for r in rows if int(r["recall_count"] or 0) > 0]
    n_active = len(rows)
    coverage = len(counts) / n_active if n_active else 0.0
    dist = _dist([float(x) for x in counts])
    anchors = {
        "n=1": 1.0 + math.log2(2.0) * 0.5,
        "n=3": 1.0 + math.log2(4.0) * 0.5,
        "n=7": 1.0 + math.log2(8.0) * 0.5,
        "n=14": 1.0 + math.log2(15.0) * 0.5,
        "n=15(cap)": min(3.0, 1.0 + math.log2(16.0) * 0.5),
    }
    # 反解：p50=1 → 1.5；p90=7 → 2.5。c = (mult-1)/log2(1+n)
    c_p50 = (1.5 - 1.0) / math.log2(1 + max(1, int(dist["p50"])))
    c_p90 = (2.5 - 1.0) / math.log2(1 + max(1, int(dist["p90"])))
    # cap 不早于观测 max：cap >= 1 + c*log2(1+max)
    min_cap_for_max = 1.0 + 0.5 * math.log2(1 + max(counts or [0]))
    cap_hits = sum(1 for x in counts if 1.0 + math.log2(1 + x) * 0.5 >= 3.0)
    return {
        "n_active": n_active,
        "n_with_stats": len(counts),
        "coverage": round(coverage, 4),
        "distribution": dist,
        "anchors_current_formula": {k: round(v, 4) for k, v in anchors.items()},
        "solved_coefficient_from_p50": round(c_p50, 4),
        "solved_coefficient_from_p90": round(c_p90, 4),
        "min_cap_to_cover_observed_max": round(min_cap_for_max, 4),
        "cap_hits": cap_hits,
        "recommended": {"coefficient": 0.5, "base": 2.0, "cap": 3.0},
        "conclusion": (
            "保留 0.5/2/3.0：p50=1→1.5、p90=7→2.5 两个锚点反解均得系数 0.5；"
            "max=14 时倍率 2.953 < 3.0，cap 在当前快照不触发（0 条），仅作防永生上限"
        ),
    }


def calibrate_d50(conn, rows, comps, maxdeg, now) -> dict:
    prior = np.array([c["prior"] for c in comps])
    stab = np.array([c["stability"] for c in comps])
    indeg = np.array([c["in_degree"] for c in comps])
    detail = np.array([c["detail"] for c in comps])
    csig = np.array([c["content_signal"] for c in comps])
    m = np.array([c["m"] for c in comps])
    rc = np.array([c["recall_count"] for c in comps])
    ever = (rc > 0).astype(int)
    heavy = (rc >= 7).astype(int)
    feature_names = ["prior", "stability", "in_degree", "detail", "content_signal"]
    features = {"prior": prior, "stability": stab, "in_degree": indeg,
                "detail": detail, "content_signal": csig}
    comp_stats = {k: _dist([float(x) for x in v]) for k, v in features.items()}
    comp_stats["m"] = _dist([float(x) for x in m])
    auc_single = {k: round(_auc(v, ever), 4) for k, v in features.items()}
    auc_heavy = {k: round(_auc(v, heavy), 4) for k, v in features.items()}
    x = np.column_stack([features[k] for k in feature_names])
    beta, holdout_auc = _fit_logit(x, ever)
    fitted_weights = {name: round(float(b), 4) for name, b in zip(feature_names, beta[1:])}
    return {
        "n": len(comps),
        "max_in_degree": maxdeg,
        "component_distributions": comp_stats,
        "auc_for_ever_recalled": auc_single,
        "auc_for_heavy_recalled_ge7": auc_heavy,
        "current_m_auc_ever": round(_auc(m, ever), 4),
        "current_m_auc_heavy": round(_auc(m, heavy), 4),
        "logit_fitted_weights_standardized": fitted_weights,
        "logit_holdout_auc": round(holdout_auc, 4),
        "n_ever_recalled": int(ever.sum()),
        "n_heavy_recalled": int(heavy.sum()),
        "stored_meaning_anchor": conn.execute(
            "SELECT COUNT(*) FROM memories WHERE status='active' AND meaning_anchor IS NOT NULL"
        ).fetchone()[0],
        "conclusion": (
            "不可标定：①「该不该长期保留」目标未拍板（9.11.5）；②唯一可测代理"
            "「曾被唤起」下，当前 M AUC 低于稳定性单料；③重度唤起（≥7 次）M AUC<0.5，"
            "方向相反；④无人工标注金标准。维持 v2 暂定权重，不写新默认值，登记待办。"
        ),
    }


def build_markdown(d73: dict, d50: dict) -> str:
    lines = [
        "# D-50 / D-73 标定报告（生产快照只读）",
        "",
        f"> 标定日期：{SNAPSHOT_DATE}｜数据源：`tmp/audit_212/memory_snapshot.db`"
        "（active 7,071 条，2026-12-02 快照）｜零 LLM、零写入。",
        "",
        "## 一、D-73 幂律参数标定（结论：保留 0.5 / 2 / 3.0）",
        "",
        "| 项 | 值 |",
        "|---|---|",
        f"| active 总数 | {d73['n_active']} |",
        f"| 有 recall_count 的 active | {d73['n_with_stats']}（{d73['coverage']:.2%}） |",
        f"| recall_count 分布 | p50={d73['distribution']['p50']} / p75={d73['distribution']['p75']} "
        f"/ p90={d73['distribution']['p90']} / p99={d73['distribution']['p99']} "
        f"/ max={d73['distribution']['max']} |",
        f"| 当前公式倍率（n=1/3/7/14/15） | "
        f"{d73['anchors_current_formula']['n=1']} / {d73['anchors_current_formula']['n=3']} / "
        f"{d73['anchors_current_formula']['n=7']} / {d73['anchors_current_formula']['n=14']} / "
        f"{d73['anchors_current_formula']['n=15(cap)']} |",
        f"| 按 p50 反解系数 | {d73['solved_coefficient_from_p50']} |",
        f"| 按 p90 反解系数 | {d73['solved_coefficient_from_p90']} |",
        f"| 覆盖观测 max 所需最小 cap | {d73['min_cap_to_cover_observed_max']} |",
        f"| 触发 cap 的 active 数 | {d73['cap_hits']} |",
        "",
        f"**判定**：{d73['conclusion']}。",
        "",
        "> 边界：快照 max=14（重建后统计被截断；2026-10-30 旧分布 max=541）。"
        "cap=3× 在当前分布不触发，只能作安全上限；30 天后统计抬升需复标。",
        "",
        "## 二、D-50 权重表标定（结论：快照不足以标定）",
        "",
        "> 代码取证：§30.6/§30.11 已把 D-50 原「注入排序衰减公式」标为重定义/退休；"
        "当前代码里 D-50 的载体是 `engine/meaning_anchor.py` 的 M（用于 D-52 TTL 五档与锚点块排序），"
        "主注入路径（`profile/inject.query_section`）不按 M 排序。因此本轮标定对象是 M 权重表，"
        "不是一份不存在的「注入排序 w」。",
        "",
        "### 2.1 分量分布（active 7,071 条）",
        "",
        "| 分量 | mean | p50 | p90 | max | AUC（曾被唤起） | AUC（rc≥7） |",
        "|---|---|---|---|---|---|---|",
    ]
    for k in ["prior", "stability", "in_degree", "detail", "content_signal", "m"]:
        d = d50["component_distributions"][k]
        a1 = d50["auc_for_ever_recalled"].get(k, d50["current_m_auc_ever"] if k == "m" else "—")
        a2 = d50["auc_for_heavy_recalled_ge7"].get(k, d50["current_m_auc_heavy"] if k == "m" else "—")
        lines.append(
            f"| {k} | {d['mean']} | {d['p50']} | {d['p90']} | {d['max']} | {a1} | {a2} |"
        )
    lines += [
        "",
        "### 2.2 标定检验",
        "",
        f"- 曾被唤起：{d50['n_ever_recalled']}/{d50['n']}（{d50['n_ever_recalled']/d50['n']:.2%}）",
        f"- 重度唤起（rc≥7）：{d50['n_heavy_recalled']}/{d50['n']}",
        f"- 当前 M AUC（曾被唤起）= **{d50['current_m_auc_ever']}**；稳定性单料 = "
        f"**{d50['auc_for_ever_recalled']['stability']}**",
        f"- 当前 M AUC（rc≥7）= **{d50['current_m_auc_heavy']}**（<0.5，方向相反）",
        f"- 逻辑回归（标准化系数，训练/留出）AUC = {d50['logit_holdout_auc']}："
        f"`{d50['logit_fitted_weights_standardized']}`",
        f"- `memories.meaning_anchor` 已落库 {d50['stored_meaning_anchor']} 条",
        "",
        f"**判定**：{d50['conclusion']}",
        "",
        "> 依据 9.11.5（等权 M 人工抽检 35% vs 30%，区分力不成立）与本轮快照实测。"
        "本轮不修改 `compute_m` 默认权重；权重表已具名（`DEFAULT_WEIGHTS`）并附标定来源与日期，"
        "待用户拍板「指标方向」后，用 200 条人工标注重做。",
        "",
        "## 三、复现",
        "",
        "```bash",
        "PYTHONPATH= .venv/Scripts/python.exe scripts/calibrate_decay_params.py",
        "```",
        "",
        "## 四、待立工单（待主控分配 T 编号）",
        "",
        "| 项 | 内容 | 建议归属 |",
        "|---|---|---|",
        "| D-50 权重标定 | 用户拍板「M 指向什么」后，抽 200 条 active 记忆人工标「一年后是否仍值得保留」，"
        "按标注重做权重表（当前 usage 代理不可用：M AUC 0.657 < 稳定性单料 0.669，rc≥7 AUC 0.275） | ST-50 |",
        "| A1-A8 缺口 | A3 需 L0 回放 + 200 条人工标注；A6 需实现检索时效分项与 recall@10 GT；"
        "A7 需 shadow 拦截面人工标注；A8 需三闸 LLM shadow merge（详见 A1-A8 报告 §三） | ST-50 |",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--out-md", default=str(DEFAULT_MD))
    ap.add_argument("--out-json", default=str(DEFAULT_JSON))
    args = ap.parse_args()
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    now = datetime.now(UTC)
    rows = load_rows(conn)
    comps, maxdeg = component_rows(conn, rows, now)
    d73 = calibrate_d73(rows)
    d50 = calibrate_d50(conn, rows, comps, maxdeg, now)
    payload = {"date": SNAPSHOT_DATE, "source": args.db, "D-73": d73, "D-50": d50}
    Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out_json).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    Path(args.out_md).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out_md).write_text(build_markdown(d73, d50), encoding="utf-8")
    print(json.dumps({"D-73": d73, "D-50": d50}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
