"""L1.5 决策级 A/B 对照器（ST-58/T-296，G3-c 门禁）。

解决什么问题：
既有评测框架只度量**检索层** recall@k，而 L1.5 的作用是**裁决**
（store / skip / update / merge）——裁决错误（该 update 却 store、重复残留）
不会显著改变 recall（DS 审查 K7 + 实测 N6）。本脚本提供**决策级**对照能力，
作为批次 2（B2 候选数收紧）/ 批次 3（B1' 元数据裁剪）/ 批次 4（B3 装箱校准）
的放行门禁。

实验设计（方案 §4.2/§4.3 的落地）：
1. **输入完全确定性**：池与新记忆来自 `eval/l15_decision_corpus.py` 的手写 fixture，
   不经 LLM 抽取。理由：L1 抽取本身有随机性，若两臂各自重跑 L1，差异会被 L1 噪声
   淹没，测不出 L1.5 的差异（这是方法论要点）。
2. **每臂独立库、同一初始池**：逐臂建全新 data 目录并灌入**完全相同**的池
   （固定 memory_id + 固定 updated_at），保证候选池起点一致。
3. **单变量**：每臂只改目标配置（如 prescreen 阈值），其余保持基线。
4. **两个观测量**：
   - **决策一致率**（相对）：逐条比对与基线臂的 `action` 是否相同 → G3-c
   - **决策准确率**（绝对）：对 fixture 人工标注 `expect` 的命中率
5. **自诊断**：报告每批 `candidate_count`，用于判断 prescreen 上限在本语料上
   **是否真的卡住**——池太小时 50/50 与 30/30 无差异，门禁会给出「零 delta」
   的假绿灯，必须能看出来。

用法（需本地 LM Studio 在线，零云依赖、不碰生产库）：

    .venv\\Scripts\\python.exe eval/l15_ab_decisions.py \\
        --fillers 60 \\
        --out eval/results/l15_ab_p1

退出码：0 = 跑完并出报告；1 = 环境/输入不满足。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval import l3_adjudicate_decision_corpus as corpus  # noqa: E402
from sgme import config as sgme_config  # noqa: E402
from sgme.data import db as db_mod  # noqa: E402
from sgme.data import memory_dao  # noqa: E402
from sgme.engine import l3_adjudicate as l15_mod  # noqa: E402
from sgme.prompts import BucketCtx  # noqa: E402

#: 臂定义：名字 → 覆盖项（只写与基线不同的部分，保证「单变量」可读）
ARMS: dict[str, dict] = {
    "baseline": {
        "note": "基线：prescreen 50/50（生产现值）；提示词**跟随 manifest active**"
                "（2026-10-17 起为 v004 钉版，要测 v005 请用 baseline_v005）",
        "prescreen": {"vector_top_k": 50, "dimension_top_n": 50},
    },
    "b1_minimal": {
        # B1'（ST-58/T-300）：**候选集不变**（仍 50/50），只裁候选元数据呈现行。
        # 与 b2 的区别是根本性的：b2 让相关候选**掉出输入**（有漏判风险），
        # b1 只让输入**变短**（模型仍能看到全部候选的正文与 id）。
        "note": "批次 3（B1'）：候选元数据行裁剪 = minimal（不动候选集）",
        "prescreen": {"vector_top_k": 50, "dimension_top_n": 50},
        "l15_extra": {"candidate_fields": {"preset": "minimal"}},
    },
    "b1_no_type_priority": {
        # B1' 变体：**保留 dimensions**（实测发现它才是主体判定的关键线索），
        # 只裁 memory_type + priority（方案估 −11.5%）。
        # 依据：`b1_minimal` 的 9 条新增误判**全部是 merge↔store 混淆**，
        # 说明「共享了哪些维度」被模型用于判「同一主体」——方案原论证
        # 「dimensions 冗余（预过滤已保证共享维度）」**不成立**。
        "note": "B1' 变体：只裁 memory_type+priority，保留 dimensions",
        "prescreen": {"vector_top_k": 50, "dimension_top_n": 50},
        "l15_extra": {"candidate_fields": {
            "preset": "full", "show_memory_type": False, "show_priority": False,
        }},
    },
    "b1_short_date_only": {
        "note": "B1' 变体：只把 updated_at 缩为日期（方案估 −3.7%，最保守）",
        "prescreen": {"vector_top_k": 50, "dimension_top_n": 50},
        "l15_extra": {"candidate_fields": {"preset": "full", "updated_at_format": "date"}},
    },
    "baseline_v005": {
        # 与 baseline 唯一的区别：把 l1_conflict 钉到 v005（反斜杠转义约束版）。
        # 为什么需要它：`baseline` 跟随 manifest 的 active——2026-10-17 部署前已把
        # l1_conflict 回退钉版到 v004，故现在 `baseline` = v004。要复现「v005 版本」的
        # 历史结论，必须显式钉 v005，不能指望 @working。
        "note": "对照：l1_conflict 钉版 v005（含反斜杠转义约束）",
        "prescreen": {"vector_top_k": 50, "dimension_top_n": 50},
        "prompt_pin": {"l1_conflict": "v005"},
    },
    "baseline_v006": {
        # T-482（2026-12-02）：v004 切 v006 的对照臂。v006 新增 confirm /
        # pending_evidence 六动作与「CONFIRM 先于近重复」判定；按 B257 需
        # ≥3 次重复对照（固定 greedy）后才能切 active。
        "note": "对照：l1_conflict 钉版 v006（六动作：confirm / pending_evidence）",
        "prescreen": {"vector_top_k": 50, "dimension_top_n": 50},
        "prompt_pin": {"l1_conflict": "v006"},
    },
    "baseline_v004": {
        # 提示词改版的**对照臂**：把 l1_conflict 钉回改动前快照 v004，
        # 其余与 baseline 完全相同。用途：量化「v005 加了一行转义约束」对裁决的影响
        # ——这是唯一会在部署后**自动生效**的行为变更（manifest active=@working）。
        "note": "对照：l1_conflict 钉版 v004（改前），用于 v004→v005 决策一致率",
        "prescreen": {"vector_top_k": 50, "dimension_top_n": 50},
        "prompt_pin": {"l1_conflict": "v004"},
    },
    "b2_30_30": {
        "note": "批次 2：候选数收紧 30/30（门禁已判定不通过，保留作对照）",
        "prescreen": {"vector_top_k": 30, "dimension_top_n": 30},
    },
    "b1_minimal_b2_30_30": {
        "note": "组合对照：B1' + B2（用于观察两因子叠加效果，不作为放行依据）",
        "prescreen": {"vector_top_k": 30, "dimension_top_n": 30},
        "l15_extra": {"candidate_fields": {"preset": "minimal"}},
    },
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_refine_node(base_url: str, model: str) -> dict:
    """本地 LM Studio 提炼节点（零云依赖；照 eval/longmemeval_eval._inject_local_refine）。"""
    return {
        "provider": "lmstudio_local",
        "model": model,
        "provider_type": "openai_compat",
        "base_url": base_url,
        "context_window": int(os.environ.get("SGME_REFINE_CTX", "32768")),
        "api_key_env": None,
        "max_tokens": 16384,
    }


#: 评测固定采样：默认模板是 temperature=0.6/top_p=0.95（**非确定**）——实测同一配置、
#: 同一语料三次跑出的 baseline 准确率是 28/41、30/41、24/41（±6 条 ≈ ±15pp），
#: **噪声与要测的效应同量级**，据此做的 A/B 结论不可靠（B256）。故评测时固定 greedy，
#: 这本身也更符合实验目的：要测「输入格式的影响」，不是「采样运气」。
#: 需要「忠实生产采样」的对照时用 `--sampling-temperature 0.6` 显式恢复。
_EVAL_SAMPLING_DEFAULT = {"temperature": 0.0, "top_p": 1.0}


def build_cfg(arm: dict, *, embed_base_url: str, embed_model: str,
              refine_base_url: str, refine_model: str, use_vector: bool,
              refine_backend: str = "local",
              sampling: dict | None = None) -> dict:
    """基线 cfg + 臂覆盖（单变量：只有臂声明的字段被改）。

    ``refine_backend``：
    - ``local``（默认）：把提炼链换成本地 LM Studio 节点 + rule 兜底，零云依赖。
    - ``cloud``：**保留基线链不动**（生产链 agnes→siliconflow→rule）——用于回答
      「本地 9B 的结论能否代表生产模型」。此时 embed 仍走本地（嵌入与提炼模型无关，
      且零成本、确定性好）。
    """
    cfg = sgme_config.load_config()
    if refine_backend == "cloud":
        # 保留生产链（含其 throttle/timeout 规则），只确保链存在
        if not (cfg.get("llm", {}).get("chains", {}) or {}).get("refinement"):
            raise RuntimeError("基线 cfg 缺少 refinement 链，无法用 cloud 后端")
        # 评测快速降级（T-482）：agnes 免费账户 429 后单节点重试 2 次≈白等 10s/批，
        # 一次 41 批就跑成小时级。评测要测提示词差异而非重试策略，故每节点只
        # 尝试 1 次（max_retries=1）即按生产链序降级；**实际 provider 逐批记录**，
        # 混染仍可诊断。
        cfg.setdefault("llm", {}).setdefault("rules", {})["max_retries"] = 1
        # T-482（2026-12-02 用户指示）：并行泳道也在打 agnes，免费档持续 429；
        # 三次对照改用 zhipu 主位（llm.yaml 第二级 glm-4-flash-250414），
        # 其余节点顺序不变、仍保留全链自动回落。仅评测期生效（环境变量控制）。
        primary = os.environ.get("SGME_EVAL_REFINE_PRIMARY", "").strip().lower()
        if primary:
            chain = cfg["llm"]["chains"]["refinement"]
            chain.sort(key=lambda n: 0 if str(n.get("provider", "")).lower() == primary else 1)
    else:
        cfg.setdefault("llm", {})["chains"] = {
            "refinement": [_local_refine_node(refine_base_url, refine_model),
                           {"provider": "rule", "rule": "drop_batch"}],
        }
        cfg["llm"]["rules"] = {"timeout_s": 1800, "max_retries": 2,
                               "throttle": {"enabled": False}}
    # 评测固定采样（两个后端都注入，保证评测内一致）
    smp = dict(sampling if sampling is not None else _EVAL_SAMPLING_DEFAULT)
    for node in cfg.get("llm", {}).get("chains", {}).get("refinement", []) or []:
        node["sampling"] = dict(smp)

    cfg.setdefault("search", {})["vector"] = {
        "enabled": bool(use_vector),
        "provider": "local",
        "model": embed_model,
        "base_url": embed_base_url,
        "fallbacks": [],
    }
    cfg.setdefault("l3_adjudicate", {}).setdefault("prescreen", {}).update(arm.get("prescreen", {}))
    # --no-vector 必须真的关掉向量预筛：此前只关 search.vector.enabled，
    # 而 `_build_prescreened_candidates` 仍会调 embed → 端点不可达时按
    # fallback=skip_conflict 清空候选、整批短路 store，一次 LLM 都不调
    # （T-482 三次对照首跑踩到，51 批全成 store）。
    if not use_vector:
        cfg["l3_adjudicate"]["prescreen"]["enabled"] = False
    # 关闭与本次对照无关的旁路（减少噪声：查重隔离、语义边写库）
    for k, v in (arm.get("l15_extra") or {}).items():
        cfg["l3_adjudicate"][k] = v
    return cfg


def seed_pool(conn, pool: list[dict]) -> None:
    """把池灌入全新库（固定 memory_id / updated_at → 跨臂完全一致）。"""
    for m in pool:
        memory_dao.insert_memory(
            conn,
            content=m["content"],
            memory_type=m.get("memory_type", "fact"),
            priority=m.get("priority", 50),
            time_velocity=m.get("time_velocity", "static"),
            ttl_days=m.get("ttl_days"),
            dimension_ids=m["dimension_ids"],
            memory_id=m["memory_id"],
            created_at=corpus._ts(m.get("updated_day", 1)),
            updated_at=corpus._ts(m.get("updated_day", 1)),
        )


def run_arm(name: str, arm: dict, *, work_dir: Path, pool: list[dict],
            batches: list[dict], embed_base_url: str, embed_model: str,
            refine_base_url: str, refine_model: str, use_vector: bool,
            refine_backend: str = "local", sampling: dict | None = None,
            prompt_pin: dict | None = None) -> dict:
    """跑一个臂：独立库 + 固定池 + 逐批 L1.5 裁决。"""
    arm_dir = work_dir / f"arm_{name}"
    if arm_dir.exists():
        shutil.rmtree(arm_dir)
    data_dir = arm_dir / "data"
    data_dir.mkdir(parents=True)

    cfg = build_cfg(arm, embed_base_url=embed_base_url, embed_model=embed_model,
                    refine_base_url=refine_base_url, refine_model=refine_model,
                    use_vector=use_vector, refine_backend=refine_backend,
                    sampling=sampling)
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(data_dir)
    try:
        # 全新库的 dimensions 表是空的 → 必须先灌注册表（YAML 为种子，DB 为运行时真相），
        # 否则 memory_tags 的 dimension_id 外键约束直接失败（首次跑实测踩到）。
        # 与 app.py 启动同款调用（幂等）。
        memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
        seed_pool(mem_conn, pool)

        results: list[dict] = []
        for b in batches:
            new_mems = [dict(x) for x in b["new_memories"]]
            res = l15_mod.resolve_conflicts(
                new_mems, mem_conn, cfg, top_k=50,
                source_ref=f"fixture:{b['id']}",
                # prompt_pin：钉版到指定版本（A/B 对照用；bucket_key 仍为批 id 以保留分桶语义）
                bucket_ctx=BucketCtx(bucket_key=b["id"], overrides=dict(prompt_pin or {})),
            )
            results.append({
                "batch_id": b["id"],
                "expect": b["expect"],
                "note": b["note"],
                "error": res.error,
                "fallback": bool(res.error),
                "decisions": res.decisions,
                "counts": {
                    "stored": len(res.stored), "skipped": len(res.skipped),
                    "updated": len(res.updated), "merged": len(res.merged),
                    "archived": len(res.archived),
                },
            })

        # 每批实际 provider（诚实性 + **混杂诊断**）：两臂若由不同模型服务，
        # 准确率差就不可归因给配置变更。按 file_id（= 批 id）取。
        prov = {
            r["file_id"]: r["provider"]
            for r in mem_conn.execute(
                "SELECT file_id, provider FROM refine_runs WHERE stage='l1_conflict'"
            ).fetchall()
        }
        for b in results:
            b["provider"] = prov.get(b["batch_id"])

        # 每批实际 provider（诚实性 + **混杂诊断**）：两臂若由不同模型服务，
        # 准确率差就不可归因给配置变更。按 file_id（= 批 id）取。
        prov = {
            r["file_id"]: r["provider"]
            for r in mem_conn.execute(
                "SELECT file_id, provider FROM refine_runs WHERE stage='l1_conflict'"
            ).fetchall()
        }
        for b in results:
            b["provider"] = prov.get(b["batch_id"])

        # 成本/候选规模（自诊断：判断 prescreen 上限是否真的卡住）
        runs = mem_conn.execute(
            "SELECT stage, provider, candidate_count, prompt_tokens, elapsed_ms, status "
            "FROM refine_runs WHERE stage='l1_conflict' ORDER BY started_at"
        ).fetchall()
        return {
            "arm": name,
            "note": arm.get("note", ""),
            "prescreen": arm.get("prescreen", {}),
            "batches": results,
            "runs": [dict(r) for r in runs],
        }
    finally:
        for c in (mem_conn, session_conn, wiki_conn):
            try:
                c.close()
            except Exception:
                pass


def probe_ranks(*, work_dir: Path, pool: list[dict], batches: list[dict],
                base_cfg: dict, caps: tuple[int, ...] = (30, 50)) -> dict:
    """**排名探针**（不调 LLM）：报告每批「目标池条目」在候选池里的排名与入选情况。

    为什么需要它（T-298）：
    - 候选池 = 向量 Top-K ∪ 维度 Top-N，两路并集后**排名无法凭手写推演**；
    - 于是无法判断 (a) 某批的 `expect` 在物理上可否达成（目标候选是否真进了池），
      (b) B2 真正的风险面「相关候选恰好落在 30 与 50 之间」是否被覆盖。
    → 先探针实测排名，再据此标定语料（而不是盲配 `updated_at`）。

    Returns:
        ``{"caps": [...], "batches": [{batch_id, target, per_cap: {cap: {rank, included,
        candidates_total, pool_entries_in}}}], "boundary_candidates": [...]}``
    """
    probe_dir = work_dir / "_rank_probe"
    if probe_dir.exists():
        shutil.rmtree(probe_dir)
    data_dir = probe_dir / "data"
    data_dir.mkdir(parents=True)

    mem_conn, session_conn, wiki_conn = db_mod.init_databases(data_dir)
    rows: list[dict] = []
    try:
        memory_dao.import_registry(mem_conn, base_cfg["dimensions"], base_cfg["aliases"])
        seed_pool(mem_conn, pool)

        for b in batches:
            per_cap: dict[str, dict] = {}
            for cap in caps:
                cfg = json.loads(json.dumps(base_cfg))
                cfg.setdefault("l3_adjudicate", {})["prescreen"] = {
                    "enabled": True, "vector_top_k": cap, "dimension_top_n": cap,
                    "fallback": "skip_conflict",
                }
                groups, _warn = l15_mod.build_candidate_groups(
                    mem_conn, [dict(x) for x in b["new_memories"]],
                    top_k=cap, cfg=cfg,
                    prescreen=cfg["l3_adjudicate"]["prescreen"], stats={},
                )
                cands = groups[0].candidates if groups else []
                ids = [c["memory_id"] for c in cands]
                tgt = b.get("target")
                rank = (ids.index(tgt) + 1) if (tgt and tgt in ids) else None
                per_cap[str(cap)] = {
                    "candidates_total": len(ids),
                    "rank": rank,
                    "included": rank is not None if tgt else None,
                    "pool_entries_in": [i for i in ids if i.startswith("pool-")],
                }
            rows.append({"batch_id": b["id"], "expect": b["expect"],
                         "target": b.get("target"), "per_cap": per_cap})

        # 边界扫描：哪些目标条目「在大 cap 里、在小 cap 外」——B2 的真正风险面
        small, large = str(min(caps)), str(max(caps))
        boundary = [
            r for r in rows
            if r["per_cap"][large]["included"] and not r["per_cap"][small]["included"]
        ]
    finally:
        for c in (mem_conn, session_conn, wiki_conn):
            try:
                c.close()
            except Exception:
                pass

    return {"caps": list(caps), "batches": rows, "boundary_candidates": boundary}


def _decision_map(arm_result: dict) -> dict[tuple[str, int], str]:
    out: dict[tuple[str, int], str] = {}
    for b in arm_result["batches"]:
        for d in b["decisions"]:
            out[(b["batch_id"], d["new_memory_index"])] = d["action"]
    return out


def _accuracy(arm_result: dict) -> dict:
    """绝对质量：逐条决策与人工标注 expect 的命中率。"""
    hit = total = 0
    detail = []
    for b in arm_result["batches"]:
        for d in b["decisions"]:
            total += 1
            ok = d["action"] == b["expect"]
            hit += int(ok)
            if not ok:
                detail.append({"batch_id": b["batch_id"], "expect": b["expect"],
                               "got": d["action"], "reason": d.get("reason", "")[:80]})
    return {"hit": hit, "total": total,
            "rate": round(hit / total, 4) if total else None, "mismatches": detail}


def compare(base: dict, arm: dict) -> dict:
    """逐条决策一致率（G3-c）——只比 action；候选集差异单独报（收紧阈值本就该改变候选）。"""
    mb, ma = _decision_map(base), _decision_map(arm)
    keys = sorted(set(mb) | set(ma))
    same = diff = 0
    diffs = []
    for k in keys:
        if mb.get(k) == ma.get(k):
            same += 1
        else:
            diff += 1
            diffs.append({"batch_id": k[0], "index": k[1],
                          "baseline": mb.get(k), "arm": ma.get(k)})
    total = same + diff
    return {
        "baseline_arm": base["arm"], "arm": arm["arm"],
        "total": total, "same": same, "diff": diff,
        "consistency": round(same / total, 4) if total else None,
        "diffs": diffs,
    }


def summarize_costs(arm: dict) -> dict:
    """成本/规模聚合 + **实际 provider 分布**。

    provider 分布是**诚实性断言**：链可能是 agnes → siliconflow → rule 逐级降级，
    若「生产模型对照」实际由 rule 兜底（零 LLM）产出，结论毫无意义。故必须显式记录
    每个 run 实际由谁服务（`refine_runs.provider`）。
    """
    runs = arm["runs"]
    cands = [r["candidate_count"] for r in runs if r.get("candidate_count") is not None]
    prompts = [r["prompt_tokens"] for r in runs if r.get("prompt_tokens") is not None]
    return {
        "l1_conflict_runs": len(runs),
        "candidate_count_avg": round(sum(cands) / len(cands), 1) if cands else None,
        "candidate_count_max": max(cands) if cands else None,
        "prompt_tokens_sum": sum(prompts) if prompts else 0,
        "errors": sum(1 for r in runs if r.get("status") == "error"),
        "providers": dict(Counter(r.get("provider") for r in runs if r.get("provider"))),
    }


def render_markdown(report: dict) -> str:
    L: list[str] = []
    L.append("# L1.5 决策级 A/B 对照报告")
    L.append("")
    L.append(f"> 生成：{report['generated_at']} ｜ 语料：`eval/l15_decision_corpus.py`"
             f"（池 {report['pool_size']} 条 = 手写 {report['pool_base']} + 填充 "
             f"{report['fillers']}）｜ 向量：{'开' if report['use_vector'] else '关'}"
             f"｜ 提炼后端：{(report.get('refine') or {}).get('backend', 'local')}")
    L.append("")
    L.append("## 一、决策准确率（对人工标注 expect 的绝对命中率）")
    L.append("")
    L.append("| 臂 | 命中/总数 | 准确率 | 成本候选均值 | prompt 合计 | L1.5 error | 实际 provider |")
    L.append("|---|---|---|---|---|---|---|")
    for a in report["arms"]:
        acc = a["accuracy"]
        c = a["cost"]
        L.append(f"| {a['arm']} | {acc['hit']}/{acc['total']} | "
                 f"{(acc['rate']*100 if acc['rate'] is not None else 0):.1f}% | "
                 f"{c['candidate_count_avg']} | {c['prompt_tokens_sum']} | {c['errors']} | "
                 f"`{c.get('providers') or {}}` |")
    L.append("")
    L.append("> **provider 是诚实性断言**：链 agnes→siliconflow→rule 会逐级降级，"
             "若结果实际由 `rule`（零 LLM）产出，本轮结论无意义。核对上表 provider 列。")
    L.append("")
    L.append("## 二、决策一致率（vs 基线臂，G3-c 门禁量）")
    L.append("")
    L.append("| 臂 | 一致/总数 | 一致率 | 达标线 0.90 |")
    L.append("|---|---|---|---|")
    for a in report["arms"]:
        cmp_ = a["vs_baseline"]
        if cmp_ is None:
            L.append(f"| {a['arm']}（基线） | — | — | — |")
            continue
        rate = cmp_["consistency"]
        verdict = "✅" if (rate is not None and rate >= 0.90) else "❌"
        L.append(f"| {a['arm']} | {cmp_['same']}/{cmp_['total']} | "
                 f"{(rate*100 if rate is not None else 0):.1f}% | {verdict} |")
    L.append("")
    L.append("## 三、逐条差异（谁被改判了）")
    L.append("")
    for a in report["arms"]:
        cmp_ = a["vs_baseline"]
        if not cmp_ or not cmp_["diffs"]:
            continue
        L.append(f"### {a['arm']} vs 基线")
        L.append("")
        L.append("| 批 | idx | 基线 | 该臂 |")
        L.append("|---|---|---|---|")
        for d in cmp_["diffs"]:
            L.append(f"| {d['batch_id']} | {d['index']} | {d['baseline']} | {d['arm']} |")
        L.append("")
    L.append("## 四、逐条裁决明细（含 expect 对照）")
    L.append("")
    L.append("| 臂 | 批 | idx | expect | 得到 | 一致? | 理由 |")
    L.append("|---|---|---|---|---|---|---|")
    for a in report["arms"]:
        for b in a["batches"]:
            for d in b["decisions"]:
                ok = "✅" if d["action"] == b["expect"] else "❌"
                L.append(f"| {a['arm']} | {b['batch_id']} | {d['new_memory_index']} | "
                         f"{b['expect']} | {d['action']} | {ok} | "
                         f"{(d.get('reason') or '')[:60]} |")
    L.append("")
    L.append("## 五、自诊断：prescreen 上限是否真的卡住")
    L.append("")
    L.append("> 池太小时 50/50 与 30/30 无差异 → 「零 delta」是**假绿灯**。"
             "若各臂 `candidate_count_avg` 明显低于阈值上限，说明本轮语料未让上限生效，"
             "结论不可用作 B2 放行依据（需加大 `--fillers`）。")
    L.append("")
    L.append("| 臂 | 阈值 | 候选均值 | 候选最大 | L1.5 批数 |")
    L.append("|---|---|---|---|---|")
    for a in report["arms"]:
        c = a["cost"]
        ps = a["prescreen"]
        thr = f"{ps.get('vector_top_k', '-')}/{ps.get('dimension_top_n', '-')}"
        L.append(f"| {a['arm']} | {thr} | {c['candidate_count_avg']} | "
                 f"{c['candidate_count_max']} | {c['l1_conflict_runs']} |")
    L.append("")
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="L1.5 决策级 A/B 对照（G3-c 门禁）")
    ap.add_argument("--fillers", type=int, default=60,
                    help="同维度填充记忆条数（使 prescreen 上限真的卡住；默认 60）")
    ap.add_argument("--boundary-fillers", type=int, default=45,
                    help="边界填充条数（把边界目标挤到 31..50 之间；默认 45 → 排名 ≈46）")
    ap.add_argument("--out", default="eval/results/l15_ab",
                    help="输出目录（报告 JSON + Markdown + 各臂独立库）")
    ap.add_argument("--arms", default="baseline,b1_minimal",
                    help="要跑的臂（逗号分隔，键见 ARMS）。默认比较 B1'（候选元数据裁剪）："
                         "候选集不变、只压缩呈现体积")
    ap.add_argument("--no-vector", action="store_true",
                    help="关闭向量预筛（只看维度 Top-N，调试用）")
    ap.add_argument("--sampling-temperature", type=float, default=0.0,
                    help="评测固定采样温度（默认 0.0=greedy，消除采样噪声；"
                         "填 0.6 可恢复生产采样做忠实对照）")
    ap.add_argument("--probe-ranks", action="store_true",
                    help="只跑排名探针（不调 LLM）：报告目标池条目在候选池里的排名，"
                         "用于标定「相关候选落在 30/50 之间」的边界场景")
    ap.add_argument("--refine-backend", choices=("local", "cloud"), default="local",
                    help="提炼后端：local=本地 LM Studio（默认，零云依赖）；"
                         "cloud=基线生产链 agnes→siliconflow→rule（答案能否外推生产）")
    # ⚠️ 端点默认**固定回环**，不读 SGME_EMBED_*/SGME_REFINE_* 环境变量——
    # 首次实跑踩到：宿主环境里残留的跨机端点（另一台机器:8123）把请求指到了不可达地址，
    # 「零云依赖的本机对照」变成了静默走网络。要换机请显式传参（可审计）。
    ap.add_argument("--embed-base-url", default="http://127.0.0.1:8123/v1")
    ap.add_argument("--embed-model", default="text-embedding-bge-m3-legal-euro-r7")
    ap.add_argument("--refine-base-url", default="http://127.0.0.1:8123/v1")
    ap.add_argument("--refine-model", default="qwen3.8-9b-distill-uncensored-heretic")
    args = ap.parse_args(argv)

    names = [n.strip() for n in args.arms.split(",") if n.strip()]
    unknown = [n for n in names if n not in ARMS]
    if unknown:
        print(f"[FAIL] 未知臂: {unknown}（可选: {list(ARMS)}）", file=sys.stderr)
        return 1

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    pool = corpus.build_pool(args.fillers, args.boundary_fillers)

    if args.probe_ranks:
        base = build_cfg({"prescreen": {}}, embed_base_url=args.embed_base_url,
                         embed_model=args.embed_model,
                         refine_base_url=args.refine_base_url,
                         refine_model=args.refine_model, use_vector=not args.no_vector)
        probe = probe_ranks(work_dir=out_dir, pool=pool, batches=corpus.BATCHES,
                            base_cfg=base)
        (out_dir / "rank_probe.json").write_text(
            json.dumps(probe, ensure_ascii=False, indent=2), encoding="utf-8")
        caps = probe["caps"]
        print(f"排名探针（caps={caps}）——目标池条目的排名：")
        for r in probe["batches"]:
            if not r["target"]:
                continue
            cells = " ".join(
                f"cap{c}:{'#' + str(r['per_cap'][str(c)]['rank']) if r['per_cap'][str(c)]['rank'] else '剔除'}"
                for c in caps
            )
            print(f"  {r['batch_id']:<24} target={r['target']:<26} {cells}")
        b = probe["boundary_candidates"]
        print("")
        print(f"边界场景（大 cap 在内 / 小 cap 在外）命中 {len(b)} 条:")
        for r in b:
            print(f"  {r['batch_id']} target={r['target']}")
        print("")
        print(f"报告：{out_dir / 'rank_probe.json'}")
        return 0

    print(f"语料：池 {len(pool)} 条（手写 {len(corpus.POOL)} + 环境填充 {args.fillers}"
          f" + 边界填充 {args.boundary_fillers}）／新记忆批 {len(corpus.BATCHES)}")
    print(f"臂：{names}｜向量预筛：{'关' if args.no_vector else '开'}"
          f"（{args.embed_base_url} / {args.embed_model}）")
    if args.refine_backend == "cloud":
        print("提炼：**云端生产链**（agnes → siliconflow → rule；实际 provider 见报告）")
    else:
        print(f"提炼：本地 {args.refine_base_url} / {args.refine_model}")

    arms_raw = []
    for n in names:
        print(f"\n--- 跑臂 {n}（{ARMS[n].get('note','')}）---")
        r = run_arm(n, ARMS[n], work_dir=out_dir, pool=pool, batches=corpus.BATCHES,
                    embed_base_url=args.embed_base_url, embed_model=args.embed_model,
                    refine_base_url=args.refine_base_url, refine_model=args.refine_model,
                    use_vector=not args.no_vector, refine_backend=args.refine_backend,
                    sampling=({"temperature": args.sampling_temperature, "top_p": 1.0}
                              if args.sampling_temperature else None),
                    prompt_pin=ARMS[n].get("prompt_pin"))
        arms_raw.append(r)
        for b in r["batches"]:
            print(f"  [{b['batch_id']}] expect={b['expect']} "
                  f"got={[d['action'] for d in b['decisions']]} "
                  f"err={b['error']}")

    base = arms_raw[0]
    arms_out = []
    for r in arms_raw:
        arms_out.append({
            "arm": r["arm"], "note": r["note"], "prescreen": r["prescreen"],
            "batches": r["batches"], "cost": summarize_costs(r),
            "accuracy": _accuracy(r),
            "vs_baseline": None if r is base else compare(base, r),
        })

    report = {
        "generated_at": _now(),
        "corpus": "eval/l15_decision_corpus.py",
        "pool_base": len(corpus.POOL), "fillers": args.fillers,
        "boundary_fillers": args.boundary_fillers, "pool_size": len(pool),
        "batches": len(corpus.BATCHES), "use_vector": not args.no_vector,
        # ⚠️ 必须取 arms_out（已算好 cost 的产物），不能用 base（原始 run_arm 结果，无 cost 键）
        "provider_confound": {
            "note": "两臂若由不同 provider 服务，准确率差**不可归因**给配置变更；"
                    "逐批 provider 见 arms[].batches[].provider",
            "baseline": arms_out[0]["cost"]["providers"],
            "arms": {a["arm"]: a["cost"]["providers"] for a in arms_out[1:]},
        },
        "embed": {"base_url": args.embed_base_url, "model": args.embed_model},
        "refine": {"backend": args.refine_backend,
                   "base_url": args.refine_base_url, "model": args.refine_model,
                   "sampling_temperature": args.sampling_temperature},
        "arms": arms_out,
    }
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = render_markdown(report)
    (out_dir / "report.md").write_text(md, encoding="utf-8")

    print("\n" + "=" * 60)
    for a in arms_out:
        acc = a["accuracy"]
        line = (f"{a['arm']:<12} 准确率 {acc['hit']}/{acc['total']}"
                f" ({(acc['rate'] or 0)*100:.1f}%)"
                f" 候选均值 {a['cost']['candidate_count_avg']}")
        cmp_ = a["vs_baseline"]
        if cmp_:
            line += f" 一致率 {(cmp_['consistency'] or 0)*100:.1f}%"
        print(line)
    print(f"报告：{out_dir / 'report.json'} / {out_dir / 'report.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
