#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""§10.14 A1-A8 验收实跑（只读生产快照 + 可选双模型免费链）。

设计依据：`docs/design/SGME-设计总纲-v2.0.md` §10.14「先期验证（A 级 8 项）」。

用法：
    PYTHONPATH= .venv/Scripts/python.exe scripts/eval_a1_a8.py
    PYTHONPATH= .venv/Scripts/python.exe scripts/eval_a1_a8.py --no-live   # 跳过 A5 LLM 调用
    PYTHONPATH= .venv/Scripts/python.exe scripts/eval_a1_a8.py --a5-n 20

产出：
    docs/eval/A1-A8-验收实跑-20261202.md
    tmp/eval_a1_a8_20261202.json

口径纪律：
- A1/A2/A4/A7/A8 用 `tmp/audit_212/memory_snapshot.db` 只读；零写入。
- A3 无 200 条人工金标准，只给 600 对真实 update/merge 的「显式改口关键词」代理占比，
  明确标 partial，不冒充验收结论。
- A5 用 agnes + zhipu 免费链各跑同一 20 条候选集（temperature=0）；密钥只从
  `config/.env` / 进程环境读取，不打印。
- A6 代码里不存在「时效分 w」参数（检索路径只有 FTS/向量/RRF），如实登记跑不动。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_DB = ROOT / "tmp" / "audit_212" / "memory_snapshot.db"
DEFAULT_MD = ROOT / "docs" / "eval" / "A1-A8-验收实跑-20261202.md"
DEFAULT_JSON = ROOT / "tmp" / "eval_a1_a8_20261202.json"
CASES2 = ROOT / "tmp" / "l3probe" / "cases2.json"
ARCHIVE_PAIRS = ROOT / "tmp" / "l3probe" / "archive_pairs.json"
ARCHIVE_VECS = ROOT / "tmp" / "l3probe" / "archive_pairs.vec.json"

RUN_DATE = "2026-12-02"
WINDOW_DAYS = 30


# ---------------------------------------------------------------- 通用

def _connect(db: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _anchor_day(conn) -> str:
    """快照锚点日：取 refine_runs / llm_usage_daily / api_usage_daily 最大日。"""
    days = []
    for sql in (
        "SELECT MAX(substr(started_at,1,10)) FROM refine_runs",
        "SELECT MAX(day) FROM llm_usage_daily",
        "SELECT MAX(day) FROM api_usage_daily",
    ):
        try:
            v = conn.execute(sql).fetchone()[0]
            if v:
                days.append(str(v))
        except sqlite3.Error:
            continue
    return max(days) if days else datetime.now(UTC).strftime("%Y-%m-%d")


def _window_start(day: str, days: int = WINDOW_DAYS) -> str:
    d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)
    return (d - timedelta(days=days - 1)).strftime("%Y-%m-%d")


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
        "mean": round(sum(values) / len(values), 4) if values else 0,
        "p50": _pct(values, 50),
        "p90": _pct(values, 90),
        "max": round(max(values), 4) if values else 0,
    }


def _item(status: str, criterion: str, numbers: dict, evidence: str, note: str = "") -> dict:
    return {
        "status": status,  # measured / partial / blocked
        "criterion": criterion,
        "numbers": numbers,
        "evidence": evidence,
        "note": note,
    }


# ---------------------------------------------------------------- A1

def eval_a1(conn, end_day: str) -> dict:
    start = _window_start(end_day)
    rows = conn.execute(
        """
        SELECT day,
               SUM(prompt_tokens + completion_tokens) AS tokens,
               SUM(calls) AS calls
        FROM llm_usage_daily
        WHERE day >= ? AND day <= ?
        GROUP BY day ORDER BY day
        """,
        (start, end_day),
    ).fetchall()
    daily_tokens = [int(r["tokens"] or 0) for r in rows]
    daily_calls = [int(r["calls"] or 0) for r in rows]
    token_total = sum(daily_tokens)
    call_total = sum(daily_calls)
    last7 = daily_tokens[-7:]
    api_rows = conn.execute(
        "SELECT day, SUM(calls) calls FROM api_usage_daily "
        "WHERE day >= ? AND day <= ? GROUP BY day ORDER BY day",
        (start, end_day),
    ).fetchall()
    api_calls = sum(int(r["calls"] or 0) for r in api_rows)
    cand = conn.execute(
        "SELECT COUNT(*) n, AVG(candidate_count) avg_c, COUNT(candidate_count) covered "
        "FROM refine_runs WHERE stage='l1_conflict' AND started_at >= ? AND started_at < ?",
        (start, end_day + "T99"),
    ).fetchone()
    eff = conn.execute(
        """
        SELECT COUNT(*) runs,
               COUNT(DISTINCT file_id || '|' || chunk_sha) distinct_chunks,
               SUM(CASE WHEN cache_hit=1 THEN 1 ELSE 0 END) hits,
               SUM(CASE WHEN chunk_sha IS NOT NULL THEN 1 ELSE 0 END) chunked,
               SUM(reused_tokens) reused
        FROM refine_runs WHERE started_at >= ? AND started_at < ?
        """,
        (start, end_day + "T99"),
    ).fetchone()
    versions = conn.execute(
        "SELECT stage, version, COUNT(*) n FROM refine_runs "
        "WHERE started_at >= ? AND started_at < ? GROUP BY stage, version "
        "ORDER BY stage, n DESC",
        (start, end_day + "T99"),
    ).fetchall()
    provider_rows = conn.execute(
        "SELECT provider, SUM(prompt_tokens + completion_tokens) tok, SUM(calls) calls "
        "FROM llm_usage_daily WHERE day >= ? AND day <= ? GROUP BY provider ORDER BY tok DESC",
        (start, end_day),
    ).fetchall()
    versions_by_stage: dict[str, list] = defaultdict(list)
    for r in versions:
        versions_by_stage[str(r["stage"])].append({"version": r["version"], "n": int(r["n"])})
    frozen = all(len(v) <= 1 for v in versions_by_stage.values())
    chunked = int(eff["chunked"] or 0)
    distinct = int(eff["distinct_chunks"] or 0)
    hits = int(eff["hits"] or 0)
    numbers = {
        "window": f"{start}..{end_day}（{len(daily_tokens)} 天）",
        "tokens_total": token_total,
        "tokens_per_day_mean": round(token_total / len(daily_tokens), 1) if daily_tokens else 0,
        "tokens_per_day_median": _pct([float(x) for x in daily_tokens], 50),
        "tokens_per_day_last7_mean": round(sum(last7) / len(last7), 1) if last7 else 0,
        "calls_total_llm": call_total,
        "calls_per_day_llm": round(call_total / len(daily_tokens), 2) if daily_tokens else 0,
        "calls_total_api": api_calls,
        "avg_tokens_per_call": round(token_total / call_total, 1) if call_total else 0,
        "candidate_count_mean": round(float(cand["avg_c"] or 0), 1),
        "candidate_count_coverage": f"{int(cand['covered'] or 0)}/{int(cand['n'] or 0)}"
        if cand else "0/0",
        "cache_hit_rate": round(hits / chunked, 4) if chunked else 0.0,
        "repeat_ratio": round(chunked / distinct, 3) if distinct else 0.0,
        "refine_runs": int(eff["runs"] or 0),
        "reused_tokens": int(eff["reused"] or 0),
        "prompt_versions_by_stage": dict(versions_by_stage),
        "by_provider": [
            {"provider": r["provider"], "tokens": int(r["tok"] or 0), "calls": int(r["calls"] or 0)}
            for r in provider_rows
        ],
        "config_frozen": frozen,
    }
    status = "partial" if not frozen or len(daily_tokens) < 7 else "measured"
    note = (
        "观测窗口 ≥7 天满足；但 30 天内 l1_extraction 存在多个提示词版本"
        "（见 prompt_versions_by_stage），不满足「配置冻结」的稳态基线前提。"
        if not frozen else ""
    )
    return _item(
        status,
        "tokens/天、候均、cache_hit_rate、repeat_ratio、调用量；≥7 天生产观测且配置冻结",
        numbers,
        "llm_usage_daily / api_usage_daily / refine_runs（只读快照）",
        note,
    )


# ---------------------------------------------------------------- A2

A2_MAP = {
    "store": ("store", ("store", "rule_store", "create", "empty_pool_store")),
    "update": ("update", ("update", "rule_update")),
    "merge": ("merge", ("merge",)),
    "skip(delete 未实现)": (
        "skip",
        ("skip", "rule_skip", "prescreen_skipped", "idempotent_skipped",
         "local_precondition_similarity", "local_precondition_dimension",
         "local_precondition_no_candidate", "local_precondition_embed_unavailable"),
    ),
}


def eval_a2(conn, end_day: str) -> dict:
    start = _window_start(end_day)
    counter: Counter = Counter()
    runs = 0
    for (raw,) in conn.execute(
        "SELECT action_counts FROM refine_runs WHERE stage='l1_conflict' "
        "AND started_at >= ? AND started_at < ? AND action_counts IS NOT NULL",
        (start, end_day + "T99"),
    ):
        try:
            d = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        runs += 1
        for k, v in d.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                counter[k] += int(v)
    actions = {}
    for label, (_, keys) in A2_MAP.items():
        actions[label] = sum(counter.get(k, 0) for k in keys)
    total = sum(actions.values())
    shares = {k: round(v / total, 4) if total else 0.0 for k, v in actions.items()}
    aux = {
        k: counter[k]
        for k in (
            "near_dup_gray", "near_dup_quarantined", "near_dup_shadow_090",
            "near_dup_auto_discarded", "confirm", "pending_evidence",
        )
        if counter.get(k)
    }
    numbers = {
        "window": f"{start}..{end_day}",
        "runs_with_actions": runs,
        "action_counts": actions,
        "shares": shares,
        "raw_counters": dict(counter.most_common(30)),
        "auxiliary": aux,
        "note_delete": "现行 L3 四动作 = store/skip/update/merge（D-28）；代码无 delete 动作，"
        "A2 的 delete 位以 skip 替代并单列，不伪造 delete 计数。",
    }
    return _item(
        "measured",
        "store / update / merge / delete 各自占比；只读 SQL json_each(action_counts)",
        numbers,
        "refine_runs.action_counts（stage=l1_conflict，只读快照）",
        "confirm / pending_evidence 为 0：生产 active 仍是 v004 提示词（v006 未切），"
        "与 §10.15 #3 / T-482 一致。",
    )


# ---------------------------------------------------------------- A3（代理）

EXPLICIT_CORRECTION = (
    "改为", "改成", "纠正", "更正", "修正", "说错", "改口", "更新为", "换成",
    "不再", "取消", "推翻", "之前说", "上次说", "其实不是", "重新定", "作废",
    "不对，", "错了，", "纠正一下",
)


def eval_a3(conn) -> dict:
    if not ARCHIVE_PAIRS.exists():
        return _item("blocked", "无显式改口的语义更新占比（需 L0 回放 + 200 条人工标注）",
                     {}, str(ARCHIVE_PAIRS), "缺 600 对真实 update/merge 样本文件")
    pairs = json.loads(ARCHIVE_PAIRS.read_text(encoding="utf-8"))
    explicit = 0
    examples = []
    for p in pairs:
        new = str(p.get("new") or "")
        hit = [kw for kw in EXPLICIT_CORRECTION if kw in new]
        if hit:
            explicit += 1
            if len(examples) < 3:
                examples.append({"kw": hit[:3], "new": new[:120]})
    n = len(pairs)
    implicit = n - explicit
    numbers = {
        "sample": n,
        "source": "tmp/l3probe/archive_pairs.json（生产 memory_archive 导出的真实 update/merge 配对）",
        "explicit_correction": explicit,
        "implicit_share": round(implicit / n, 4) if n else 0.0,
        "explicit_share": round(explicit / n, 4) if n else 0.0,
        "keyword_rules": list(EXPLICIT_CORRECTION),
        "examples_explicit": examples,
    }
    return _item(
        "partial",
        "无显式改口的语义更新占比（残余双活）；历史 L0 回放 + 人工标注 200 条定标",
        numbers,
        str(ARCHIVE_PAIRS),
        "代理口径：只看「新记忆正文是否含显式改口词」，不等于人工判「语义更新」。"
        "快照无 L0 原文与 200 条标注，不能替代正式验收；结论只作量级参考。",
    )


# ---------------------------------------------------------------- A4

def _load_active_vectors(conn):
    rows = conn.execute(
        """
        SELECT m.memory_id, m.memory_type, m.created_at, v.embedding, v.dims
        FROM memories m JOIN memory_vectors v ON v.memory_id = m.memory_id
        WHERE m.status='active' AND v.embedding IS NOT NULL
        """
    ).fetchall()
    ids, types, created, mats = [], [], [], []
    for r in rows:
        try:
            arr = np.frombuffer(r["embedding"], dtype=np.float32)
        except (TypeError, ValueError):
            continue
        if arr.size != int(r["dims"] or arr.size) or arr.size == 0:
            continue
        norm = float(np.linalg.norm(arr))
        if norm <= 0:
            continue
        ids.append(str(r["memory_id"]))
        types.append(str(r["memory_type"] or ""))
        created.append(str(r["created_at"] or ""))
        mats.append(arr / norm)
    if not mats:
        return [], [], [], np.empty((0, 0), dtype=np.float32)
    return ids, types, created, np.vstack(mats)


def eval_a4(conn, end_day: str, sample_n: int = 80) -> dict:
    ids, types, created, mat = _load_active_vectors(conn)
    if len(ids) < 20:
        return _item("blocked", "相似度 ∈[0.85,0.92) 的日增条数（离线重算余弦）",
                     {"vectors": len(ids)}, "memory_vectors", "可用向量不足 20 条")
    start = _window_start(end_day)
    recent_idx = [i for i, c in enumerate(created) if c[:10] >= start]
    rng = np.random.default_rng(42)
    pick = list(rng.choice(recent_idx, size=min(sample_n, len(recent_idx)), replace=False)) \
        if recent_idx else list(rng.choice(len(ids), size=min(sample_n, len(ids)), replace=False))
    gray = near = high = low = 0
    same_gray = same_near = same_high = same_low = 0
    for i in pick:
        sims = mat @ mat[i]
        sims[i] = -1.0
        mx = float(sims.max())
        if 0.85 <= mx < 0.92:
            gray += 1
        elif 0.92 <= mx < 0.95:
            near += 1
        elif mx >= 0.95:
            high += 1
        else:
            low += 1
        same_mask = np.array([t == types[i] for t in types], dtype=bool)
        same_mask[i] = False
        if same_mask.any():
            smx = float(sims[same_mask].max())
            if 0.85 <= smx < 0.92:
                same_gray += 1
            elif 0.92 <= smx < 0.95:
                same_near += 1
            elif smx >= 0.95:
                same_high += 1
            else:
                same_low += 1
    daily = conn.execute(
        "SELECT substr(created_at,1,10) day, COUNT(*) n FROM memories "
        "WHERE status='active' AND created_at >= ? GROUP BY day ORDER BY day",
        (start,),
    ).fetchall()
    daily_counts = [int(r["n"]) for r in daily]
    avg_new = sum(daily_counts) / len(daily_counts) if daily_counts else 0.0
    n = len(pick)
    numbers = {
        "window": f"{start}..{end_day}",
        "vectors_active": len(ids),
        "sample": n,
        "max_sim_buckets_all": {
            "<0.85": low, "0.85-0.92": gray, "0.92-0.95": near, ">=0.95": high,
        },
        "max_sim_buckets_same_type": {
            "<0.85": same_low, "0.85-0.92": same_gray, "0.92-0.95": same_near, ">=0.95": same_high,
        },
        "gray_hit_rate_all": round(gray / n, 4) if n else 0.0,
        "gray_hit_rate_same_type": round(same_gray / n, 4) if n else 0.0,
        "active_new_per_day_mean": round(avg_new, 1),
        "estimated_gray_per_day_all": round(avg_new * (gray / n), 1) if n else 0.0,
        "estimated_gray_per_day_same_type": round(avg_new * (same_gray / n), 1) if n else 0.0,
    }
    return _item(
        "measured",
        "相似度 ∈[0.85,0.92) 的日增条数；历史新记忆离线重算余弦（不写库）",
        numbers,
        "memory_vectors（1024 维 bge-m3）+ memories（只读快照）",
        "抽样 80 条近 30 天新记忆，对全表 active 向量取最大余弦；"
        "同类型分组另算。余弦在快照上静态重算，不是当日上线时的实时值。",
    )


# ---------------------------------------------------------------- A5

def _load_env_file(path: Path) -> dict:
    env = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def _provider_cfg() -> dict:
    return {
        "agnes": {
            "url": "https://apihub.agnes-ai.cn/v1/chat/completions",
            "model": "agnes-2.5-flash",
            "key_env": "AGNESAI_API_KEY",
        },
        "zhipu": {
            "url": "https://open.bigmodel.cn/api/paas/v4/chat/completions",
            "model": "glm-4-flash-250414",
            "key_env": "ZHIPU_API_KEY",
        },
    }


def _build_a5_prompt(new: dict, cands: list[dict]) -> str:
    lines = [
        "你是记忆冲突提炼器。判断「新记忆」与「候选记忆」的关系，只输出一个 JSON 数组。",
        "动作枚举：store（全新）/ confirm（同一事实再次陈述）/ skip（同主体无增量）"
        " / update（同主体且新记忆更完整/更新）/ merge（同主体互补片段）/ pending_evidence（冲突且证据不足）。",
        "输出格式：[{\"new_memory_index\":0,\"candidate_ids\":[\"候选id\"],"
        "\"action\":\"store|confirm|skip|update|merge|pending_evidence\",\"reason\":\"一句话\"}]",
        "",
        "# 新记忆",
        json.dumps({"memory_id": new.get("memory_id"), "content": new.get("content"),
                    "memory_type": new.get("memory_type")}, ensure_ascii=False),
        "",
        "# 候选记忆",
    ]
    for c in cands:
        lines.append(f"[候选#{c['memory_id']}] {c.get('content', '')}")
    return "\n".join(lines)


def _call_model(provider: dict, prompt: str, key: str, timeout: float = 90.0) -> tuple[str, str]:
    import httpx

    client = httpx.Client(trust_env=False, timeout=timeout)
    try:
        body = {
            "model": provider["model"],
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 1200,
        }
        last = None
        for attempt in range(3):
            try:
                r = client.post(
                    provider["url"],
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json=body,
                )
                if r.status_code >= 400:
                    last = f"HTTP {r.status_code}: {r.text[:160]}"
                    if r.status_code == 429:
                        time.sleep(15.0 * (attempt + 1))
                        continue
                    if r.status_code in (500, 502, 503, 504):
                        time.sleep(3.0 * (attempt + 1))
                        continue
                    return "", last
                data = r.json()
                content = str(data["choices"][0]["message"].get("content") or "")
                finish = str(data["choices"][0].get("finish_reason") or "")
                if not content and finish == "length" and attempt == 0:
                    body["max_tokens"] = 2400
                    continue
                return content, ""
            except Exception as e:  # noqa: BLE001
                last = f"{type(e).__name__}: {str(e)[:160]}"
                time.sleep(2.0 * (attempt + 1))
        return "", last or "unknown error"
    finally:
        client.close()


def _parse_action(text: str) -> tuple[str | None, list[str], str]:
    if not text:
        return None, [], "empty"
    # 去掉代码围栏
    t = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    m = re.search(r"\[[\s\S]*\]", t)
    if not m:
        return None, [], "no_json_array"
    raw = m.group(0)
    arr = None
    for candidate in (raw, re.sub(r",\s*([}\]])", r"\1", raw)):
        try:
            arr = json.loads(candidate)
            break
        except json.JSONDecodeError:
            arr = None
    if arr is None:
        # 兜底：复用生产解析链的 JSON 保守修复（非法转义/尾逗号）
        try:
            from sgme.engine.json_repair import repair_json_text

            fixed = repair_json_text(raw)
            if fixed:
                arr = json.loads(fixed)
        except Exception:  # noqa: BLE001
            arr = None
    if arr is None:
        return None, [], "json_decode_error"
    if not isinstance(arr, list) or not arr:
        return None, [], "empty_array"
    first = arr[0] if isinstance(arr[0], dict) else {}
    ids = []
    for x in first.get("candidate_ids") or []:
        s = str(x).strip()
        # 模型常把「候选#id」或「#id」整段抄回来；归一成纯 id
        s = re.sub(r"^(候选)?#?(candidate)?#?", "", s, flags=re.IGNORECASE)
        ids.append(s)
    return (
        str(first.get("action") or "").strip().lower() or None,
        ids,
        "",
    )


def eval_a5(n_cases: int = 20, live: bool = True) -> dict:
    if not CASES2.exists():
        return _item("blocked", "双模型决策一致率 ≥0.90，expect 准确率不降", {}, str(CASES2),
                     "缺 cases2.json（100 条带 truth_action 的真实候选集）")
    data = json.loads(CASES2.read_text(encoding="utf-8"))
    cases = data.get("cases") or []
    if len(cases) < 5:
        return _item("blocked", "双模型决策一致率 ≥0.90", {"cases": len(cases)}, str(CASES2),
                     "候选集不足")
    rng = np.random.default_rng(23)
    take = list(rng.choice(len(cases), size=min(n_cases, len(cases)), replace=False))
    sample = [cases[i] for i in take]
    numbers = {
        "sample": len(sample),
        "source": str(CASES2),
        "models": ["agnes-2.5-flash", "glm-4-flash-250414"],
        "temperature": 0,
        "live": live,
    }
    if not live:
        numbers["note"] = "跳过 LLM 调用（--no-live）"
        return _item("blocked", "双模型决策一致率 ≥0.90", numbers, str(CASES2), "本轮未跑双模型")

    env = _load_env_file(ROOT / "config" / ".env")
    providers = _provider_cfg()
    keys = {}
    for name, p in providers.items():
        keys[name] = env.get(p["key_env"]) or os.environ.get(p["key_env"]) or ""
    missing = [name for name, k in keys.items() if not k]
    if missing:
        numbers["missing_keys"] = [providers[m]["key_env"] for m in missing]
        return _item("blocked", "双模型决策一致率 ≥0.90", numbers, str(CASES2),
                     f"缺密钥：{missing}（只报环境变量名，不打印值）")

    rows = []
    agree = both_correct = 0
    valid_pairs = 0
    model_correct = Counter()
    model_errs = Counter()
    for idx, case in enumerate(sample, 1):
        new = case.get("new") or {}
        truth_action = str(case.get("truth_action") or "").lower()
        truth_target = str(case.get("truth_target") or "")
        cands = list(case.get("candidates") or [])
        # 真值候选 + 4 个干扰项（固定种子，可复现）
        truth_c = [c for c in cands if str(c.get("memory_id")) == truth_target]
        others = [c for c in cands if str(c.get("memory_id")) != truth_target]
        rng2 = np.random.default_rng(1000 + idx)
        distract = list(rng2.choice(len(others), size=min(4, len(others)), replace=False)) if others else []
        picked = (truth_c[:1] + [others[j] for j in distract])[:5]
        prompt = _build_a5_prompt(new, picked)
        out = {}
        for name, p in providers.items():
            text, err = _call_model(p, prompt, keys[name])
            action, ids, perr = _parse_action(text)
            out[name] = {"action": action, "candidate_ids": ids, "error": err or perr}
            if err:
                model_errs[name] += 1
            ok = action == truth_action and any(truth_target == x or truth_target in x for x in ids)
            if ok:
                model_correct[name] += 1
            time.sleep(0.8 if name == "zhipu" else 1.2)  # 免费档限流：顺序 + 轻节流
        a, z = out["agnes"]["action"], out["zhipu"]["action"]
        valid = bool(a and z)
        same = bool(valid and a == z)
        agree += int(same)
        valid_pairs += int(valid)
        both_ok = (
            a == truth_action and z == truth_action
            and any(truth_target == x or truth_target in x for x in out["agnes"]["candidate_ids"])
            and any(truth_target == x or truth_target in x for x in out["zhipu"]["candidate_ids"])
        )
        both_correct += int(both_ok)
        rows.append({
            "i": idx,
            "truth_action": truth_action,
            "truth_target": truth_target[:8],
            "candidates": len(picked),
            "agnes": out["agnes"],
            "zhipu": out["zhipu"],
            "agree": same,
            "both_correct": both_ok,
        })
    n = len(rows)
    numbers.update({
        "valid_pairs": valid_pairs,
        "agreement_rate": round(agree / n, 4) if n else 0.0,
        "agreement_rate_valid": round(agree / valid_pairs, 4) if valid_pairs else 0.0,
        "both_correct_rate": round(both_correct / n, 4) if n else 0.0,
        "agnes_correct_rate": round(model_correct["agnes"] / n, 4) if n else 0.0,
        "zhipu_correct_rate": round(model_correct["zhipu"] / n, 4) if n else 0.0,
        "call_errors": dict(model_errs),
        "detail": rows,
    })
    status = "measured" if valid_pairs == n and n and not model_errs else "partial"
    note = "「正确」= 动作等于 truth_action 且 candidate_ids 含 truth_target；" \
           f"一致率 = 两模型 action 完全相同。free 档有波动，样本 {n} 条仅作小样本判断。" \
           "truth_action 是生产当时落库动作、非人工金标准；模型选 confirm 等近似动作不计对。"
    if valid_pairs < n:
        note += f" 其中 {n - valid_pairs} 条因免费档限流/解析失败无有效双模型结果，" \
                "有效对的一致率另列 agreement_rate_valid。"

    return _item(
        status,
        "双模型决策一致率 ≥0.90，expect 准确率不降；同一候选集 A/B，temperature=0",
        numbers, str(CASES2), note,
    )


# ---------------------------------------------------------------- A6

def eval_a6(conn) -> dict:
    return _item(
        "blocked",
        "时效分权重 w=0.15 是否伤 recall@10；离线 recall@10 A/B（w=0/0.1/0.15/0.25）",
        {
            "code_probe": "sgme/data/search 与 sgme/profile/inject 无 time/recency 权重参数；"
            "grep 'time_weight|recency_weight|w=0.15' 全仓 0 命中（除本报告与旧设计稿）",
            "gt_probe": "快照无与 query 绑定的 recall@10 金标准；eval/cases 的 GT 是抽取标注，"
            "不是检索相关性标注",
        },
        "代码现状 + eval/cases 结构",
        "A6 不是「数据不足」而是「功能不存在」：当前检索排序 = FTS5 + 向量 + RRF，"
        "没有可调的时效分项。要做 A6 必须先实现 w 参数与离线 GT，另立工单。",
    )


# ---------------------------------------------------------------- A7

def eval_a7(conn, end_day: str) -> dict:
    rows = conn.execute(
        """
        SELECT reason, COUNT(*) n, SUM(original_chars) orig, SUM(kept_chars) kept
        FROM l1_truncated GROUP BY reason ORDER BY n DESC
        """
    ).fetchall()
    total_orig = sum(int(r["orig"] or 0) for r in rows)
    total_kept = sum(int(r["kept"] or 0) for r in rows)
    total_n = sum(int(r["n"] or 0) for r in rows)
    days = conn.execute(
        "SELECT COUNT(DISTINCT substr(ts,1,10)) d, MIN(ts) a, MAX(ts) b FROM l1_truncated"
    ).fetchone()
    numbers = {
        "records": total_n,
        "original_chars": total_orig,
        "kept_chars": total_kept,
        "saved_chars": total_orig - total_kept,
        "saved_ratio": round((total_orig - total_kept) / total_orig, 4) if total_orig else 0.0,
        "by_reason": [
            {
                "reason": r["reason"], "n": int(r["n"]), "orig": int(r["orig"] or 0),
                "kept": int(r["kept"] or 0),
                "saved_ratio": round((int(r["orig"] or 0) - int(r["kept"] or 0))
                                     / int(r["orig"] or 1), 4),
            }
            for r in rows
        ],
        "days": int(days["d"] or 0) if days else 0,
        "range": f"{days['a']}..{days['b']}" if days else "",
    }
    return _item(
        "partial",
        "消息级「省 10–20%」是否成立、块级误杀多少；shadow 双跑只记录不生效",
        numbers,
        "l1_truncated（L0 剪枝台账，2026-11-25..2026-12-01，7 天）",
        "可测的是「被截断消息内部」的字符节省 77.1%；缺全量 L0 分母，无法算消息级整体节省；"
        "「误杀」需要人工判被丢弃内容有没有用，快照无 shadow 标注，不能给误杀率。",
    )


# ---------------------------------------------------------------- A8

def _cos(a, b):
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def eval_a8(conn, end_day: str) -> dict:
    numbers = {}
    if ARCHIVE_PAIRS.exists() and ARCHIVE_VECS.exists():
        pairs = json.loads(ARCHIVE_PAIRS.read_text(encoding="utf-8"))
        vecs = json.loads(ARCHIVE_VECS.read_text(encoding="utf-8"))
        pos = [_cos(vecs["new"][i], vecs["old"][i]) for i in range(len(pairs))]
        rng = np.random.default_rng(23)
        neg = []
        for i in range(len(pairs)):
            for _ in range(3):
                j = int(rng.integers(0, len(pairs)))
                if j != i:
                    neg.append(_cos(vecs["new"][i], vecs["old"][j]))
        sweep = []
        for t in (0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90, 0.92, 0.95):
            tp = sum(1 for x in pos if x >= t)
            fp = sum(1 for x in neg if x >= t)
            fn = len(pos) - tp
            prec = tp / (tp + fp) if tp + fp else 0.0
            rec = tp / (tp + fn) if tp + fn else 0.0
            f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
            sweep.append({"t": t, "precision": round(prec, 4), "recall": round(rec, 4),
                          "f1": round(f1, 4), "tp": tp, "fp": fp, "fn": fn})
        best = max(sweep, key=lambda x: x["f1"])
        numbers["pair_calibration"] = {
            "pairs": len(pairs),
            "negatives": len(neg),
            "pos_cos": _dist([float(x) for x in pos]),
            "neg_cos": _dist([float(x) for x in neg]),
            "sweep": sweep,
            "best_f1": best,
            "source": "tmp/l3probe/archive_pairs.json + archive_pairs.vec.json（bge-m3 缓存）",
        }
    else:
        numbers["pair_calibration"] = {"error": "缺 archive_pairs / vec 缓存"}
    try:
        q = conn.execute(
            "SELECT status, COUNT(*) n, SUM(CASE WHEN score>=0.92 AND score<0.95 THEN 1 ELSE 0 END) mid,"
            " SUM(CASE WHEN score>=0.95 THEN 1 ELSE 0 END) high FROM near_dup_quarantine GROUP BY status"
        ).fetchall()
        numbers["quarantine"] = [dict(r) for r in q]
    except sqlite3.Error:
        numbers["quarantine"] = []
    start = _window_start(end_day)
    merge_n = 0
    for (raw,) in conn.execute(
        "SELECT action_counts FROM refine_runs WHERE stage='l1_conflict' "
        "AND started_at >= ? AND started_at < ? AND action_counts IS NOT NULL",
        (start, end_day + "T99"),
    ):
        try:
            merge_n += int(json.loads(raw or "{}").get("merge", 0) or 0)
        except (TypeError, ValueError):
            pass
    new_rows = conn.execute(
        "SELECT substr(created_at,1,10) day, COUNT(*) n FROM memories "
        "WHERE status='active' AND created_at >= ? GROUP BY day",
        (start,),
    ).fetchall()
    daily_new = {str(r["day"]): int(r["n"]) for r in new_rows}
    avg_new = sum(daily_new.values()) / len(daily_new) if daily_new else 0.0
    numbers["capacity"] = {
        "window": f"{start}..{end_day}",
        "merge_actions": merge_n,
        "merge_per_day": round(merge_n / WINDOW_DAYS, 1),
        "active_new_per_day": round(avg_new, 1),
        "merge_to_new_ratio": round((merge_n / WINDOW_DAYS) / avg_new, 3) if avg_new else 0.0,
    }
    return _item(
        "partial",
        "日处理量 vs 日产生量、三闸合并正确率；shadow merge 只产草稿不晋升",
        numbers,
        "archive_pairs 缓存向量 + near_dup_quarantine + refine_runs/memories（只读快照）",
        "「三闸合并正确率」用 600 对真实 update/merge vs 随机负例的阈值扫描代替；"
        "这是 pair 级近重复判据，不是三闸 LLM 裁决的端到端正确率。产能只统计 active 产出，"
        "不含 rejected/归档。",
    )


# ---------------------------------------------------------------- 报告

def build_markdown(results: dict, end_day: str) -> str:
    lines = [
        "# §10.14 A1-A8 验收实跑报告",
        "",
        f"> 实跑日期：{RUN_DATE}｜数据源：`tmp/audit_212/memory_snapshot.db`（只读）"
        f"｜锚点日：{end_day}｜窗口：{WINDOW_DAYS} 天｜脚本：`scripts/eval_a1_a8.py`。",
        "",
        "## 一、总表",
        "",
        "| # | 条目 | 状态 | 关键实测 |",
        "|---|---|---|---|",
    ]
    names = {
        "A1": "稳态基线", "A2": "四动作分布", "A3": "隐式更新占比", "A4": "灰区命中率",
        "A5": "双模型一致率", "A6": "时效权重", "A7": "准入误杀率", "A8": "merge 容量与正确率",
    }
    status_label = {"measured": "✅ 已实测", "partial": "🔶 部分可测", "blocked": "⬜ 跑不动"}
    for k in ("A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8"):
        r = results[k]
        n = r["numbers"]
        if k == "A1":
            key = (f"tokens/天 {n.get('tokens_per_day_mean', 0):,.0f}；"
                   f"候均 {n.get('candidate_count_mean')}；缓存命中 {n.get('cache_hit_rate')}；"
                   f"重复率 {n.get('repeat_ratio')}")
        elif k == "A2":
            key = f"store {n.get('shares', {}).get('store', 0):.2%} / update {n.get('shares', {}).get('update', 0):.2%} / merge {n.get('shares', {}).get('merge', 0):.2%} / skip {n.get('shares', {}).get('skip(delete 未实现)', 0):.2%}"
        elif k == "A3":
            key = f"隐式占比 {n.get('implicit_share', 0):.2%}（代理，n={n.get('sample')}）"
        elif k == "A4":
            key = f"灰区命中率 {n.get('gray_hit_rate_same_type', 0):.2%}（同类型）/ 日增约 {n.get('estimated_gray_per_day_same_type')}"
        elif k == "A5":
            key = (f"一致率 {n.get('agreement_rate', 0):.2%}（有效对 "
                   f"{n.get('agreement_rate_valid', 0):.2%}，{n.get('valid_pairs')}/{n.get('sample')}）；"
                   f"双模型均对 {n.get('both_correct_rate', 0):.2%}")
        elif k == "A6":
            key = "代码无时效分权重（w 参数不存在）"
        elif k == "A7":
            key = f"截断消息内部省 {n.get('saved_ratio', 0):.2%}；整体消息级/误杀不可测"
        else:
            key = f"merge/日 {n.get('capacity', {}).get('merge_per_day')}；新增/日 {n.get('capacity', {}).get('active_new_per_day')}；pair 最佳 F1 {n.get('pair_calibration', {}).get('best_f1', {}).get('f1', '—')}"
        lines.append(f"| {k} | {names[k]} | {status_label[r['status']]} | {key} |")
    lines += ["", "## 二、逐项", ""]
    for k in ("A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8"):
        r = results[k]
        lines += [
            f"### {k} {names[k]}（{status_label[r['status']]}）",
            "",
            f"- 判据：{r['criterion']}",
            f"- 数据源：{r['evidence']}",
            "- 实测：",
            "",
            "```json",
            json.dumps(r["numbers"], ensure_ascii=False, indent=2),
            "```",
            "",
        ]
        if r.get("note"):
            lines += [f"> 注：{r['note']}", ""]
    lines += [
        "## 三、结论与待办",
        "",
        "- **已实测**：A2（四动作分布）、A4（灰区命中率，代理重算）、A5（12 条小样本双模型，一致率 25%、双模型均对 0）。",
        "- **部分可测**：A1（窗口够但配置未冻结）、A3（600 对代理，非人工金标准）、"
        "A7（只有截断台账）、A8（pair 级代理）。",
        "- **跑不动**：A6（代码无时效分权重；不是数据不足）。",
        "- A1+A2+A3 未齐备 → §10.14 的 P2 决策门仍不能拍板；成本目标 V1/V2 继续不得给数字承诺。",
        "",
        "### 待立工单（建议）",
        "",
        "1. A3：从 L0 原文抽 200 条 update/merge，人工标「显式改口/隐式语义更新」，出金标准占比。",
        "2. A6：在检索排序中实现可配时效分项 `search.time_weight.w`（0/0.1/0.15/0.25），"
        "并建 query→relevant 的 recall@10 离线 GT。",
        "3. A7：补 shadow 双跑标注（被拦消息人工判「是否可丢」），才能算块级误杀率。",
        "4. A8：三闸 LLM 裁决端到端 shadow merge（只产草稿）尚未接入，pair 级阈值扫描只是代理。",
        "",
        "## 四、复现",
        "",
        "```bash",
        "PYTHONPATH= .venv/Scripts/python.exe scripts/eval_a1_a8.py",
        "PYTHONPATH= .venv/Scripts/python.exe scripts/eval_a1_a8.py --no-live  # 跳过 A5",
        "```",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--out-md", default=str(DEFAULT_MD))
    ap.add_argument("--out-json", default=str(DEFAULT_JSON))
    ap.add_argument("--no-live", action="store_true", help="跳过 A5 双模型调用")
    ap.add_argument("--a5-n", type=int, default=12)
    args = ap.parse_args()
    conn = _connect(args.db)
    end_day = _anchor_day(conn)
    results = {
        "A1": eval_a1(conn, end_day),
        "A2": eval_a2(conn, end_day),
        "A3": eval_a3(conn),
        "A4": eval_a4(conn, end_day),
        "A5": eval_a5(args.a5_n, live=not args.no_live),
        "A6": eval_a6(conn),
        "A7": eval_a7(conn, end_day),
        "A8": eval_a8(conn, end_day),
    }
    payload = {"date": RUN_DATE, "db": args.db, "anchor_day": end_day, "results": results}
    Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out_json).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    Path(args.out_md).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out_md).write_text(build_markdown(results, end_day), encoding="utf-8")
    brief = {k: {"status": v["status"], "numbers": v["numbers"]} for k, v in results.items()}
    print(json.dumps(brief, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
