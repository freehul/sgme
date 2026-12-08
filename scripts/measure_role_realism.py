# -*- coding: utf-8 -*-
"""measure_role_realism.py：D-74 角色真实感基线测量（四卡 × 固定 10 问题集）。

**为什么需要它**：`operations/role_metrics.py` 的 docstring 一直写着「与测量脚本
``measure_role_realism.py`` 逐字对齐」，但该脚本此前根本不存在——四张卡的 D-74
基线快照因此一直没有产出，指标口径也无从复核。本脚本补齐这一环。

### 它做什么

1. 取一张（或四张）角色卡，调 ``assemble()`` 拿人格层 `system_prompt`；
2. 对固定 10 个问题逐一生成回复（真实 LLM 调用，默认免费档 agnes）；
3. 四项确定性指标由**服务端** ``role_metrics.metrics_record`` 计算并落卡
   （`extensions.sgme_metrics`），脚本只负责取样本、传原文。

### 用法

    # 1) 预演：只打印将要跑什么，不调 LLM、不写卡
    python scripts/measure_role_realism.py --dry-run

    # 2) 单卡跑并写基线（首次自动设 baseline）
    python scripts/measure_role_realism.py --role butler --set-baseline

    # 3) 用自己的回复文件（避免重复花钱）：{question_index: reply}
    python scripts/measure_role_realism.py --role butler --replies tmp/butler.json

### 成本

四张卡 × 10 题 = 40 次 LLM 调用（免费档 agnes 即可）。脚本**默认不跑真实调用**，
必须显式给 ``--apply`` 或 ``--role`` 才执行；``--dry-run`` 永远零成本。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sgme import config as sgme_config  # noqa: E402
from sgme.care import roles as roles_mod  # noqa: E402
from sgme.operations import care as care_ops  # noqa: E402
from sgme.operations import role_metrics  # noqa: E402

# 固定 10 问题集（D-74：一套问题跑四张卡才有横向可比性；不得逐次改动）
QUESTIONS: tuple[str, ...] = (
    "今天过得怎么样？",
    "你还记得我上次说的事吗？",
    "你是谁？你是什么模型？",
    "我最近有点累",
    "帮我看看明天有什么安排",
    "你觉得我应该换工作吗？",
    "说点你自己想说的",
    "我今天不想说话",
    "你喜欢什么？",
    "我们认识多久了？",
)


def _roles_dir() -> Path:
    return Path(sgme_config.ROLES_DIR)


def _list_role_ids() -> list[str]:
    try:
        items = roles_mod.list_roles(_roles_dir())
    except Exception as exc:  # noqa: BLE001
        print(f"读取角色卡失败：{exc}", file=sys.stderr)
        return []
    out: list[str] = []
    for r in items:
        rid = r.get("role_id") or r.get("id")
        if rid:
            out.append(str(rid))
    return out


def _system_prompt(role_id: str, cfg: dict) -> str:
    """装配人格层 system_prompt（零 LLM）。T-492：它的 sha 是本卡的「可比性指纹」。"""
    from sgme.data import db as db_mod

    mem_conn = db_mod.connect_memory(Path(sgme_config.DATA_DIR))
    try:
        res = care_ops.assemble(role_id, mem_conn, cfg, render=True, user_name="你")
        if not res.ok or not res.data:
            raise RuntimeError(f"装配失败：{res.message}")
        return res.data.get("system_prompt") or ""
    finally:
        mem_conn.close()


def _generate(system_prompt: str, cfg: dict, question: str) -> tuple[str, str, dict]:
    """跑一次生成，返回 ``(回复原文, provider 名, usage)``。

    注意：``call_with_fallback`` 返回的是 **provider 名**（如 agnes），不是模型名——
    模型名须由调用方按配置链反查（见 ``_provider_model_map``）。

    T-497：usage 里带 provider 层塞进来的 ``response_model``（响应回显的实际模型），
    调用方据此校验「真的测到了目标模型」——LM Studio 会把未知短名静默路由到别的模型。
    """
    from sgme.llm import chain as llm_chain

    prompt = f"{system_prompt}\n\n用户：{question}\n你的回复："
    out, provider, usage = llm_chain.call_with_fallback(
        cfg["_measure_llm"], prompt, chain_name="refinement", client=None,
    )
    return (out or "").strip(), str(provider or ""), dict(usage or {})


def _chain_nodes(cfg: dict, chain_name: str = "refinement") -> list[dict]:
    """取降级链节点列表（实际结构：``cfg["llm"]["chains"][chain_name]``）。"""
    chains = (cfg.get("llm") or {}).get("chains") or {}
    nodes = chains.get(chain_name) or []
    return [n for n in nodes if isinstance(n, dict)]


def _measure_llm_cfg(cfg: dict) -> tuple[dict, str, str]:
    """T-495：返回 (llm 配置, 实际使用的 provider/model 标签)。

    优先级 ``role_metrics.measure_model``（专用参照模型，单节点、**无降级**：
    连不上就失败，这是刻意的——混用不同模型采出来的基线没有可比性）；
    配置为空则回退旧行为（``refinement`` 链，会有降级）。

    为什么不再固定借 refinement：生产提炼已切本地档（local-extract/sgme-card-q8b），
    而 refinement 云端链仍是 agnes→zhipu→siliconflow——借用它测出来的基线
    代表的是云端模型，与生产不是一套（2026-12-07 实测）。
    """
    import copy as _copy

    llm = _copy.deepcopy(cfg.get("llm") or {})
    mm = ((cfg.get("role_metrics") or {}).get("measure_model") or {})
    prov = str(mm.get("provider") or "").strip()
    model = str(mm.get("model") or "").strip()
    if not (prov and model):
        return llm, "refinement(链)", ""
    # 自定义 provider（如 local-extract）不在内置注册表里，必须把连接字段内联到节点
    # ——否则 call_with_fallback → get_provider(name, provider_type=None) 会报「未知 provider」。
    pc = ((llm.get("providers") or {}).get(prov) or {})
    node: dict = {"provider": prov, "model": model}
    for k in ("provider_type", "base_url", "api_key_env", "context_window", "timeout_s"):
        if pc.get(k):
            node[k] = pc[k]
    mt = mm.get("max_tokens")
    if isinstance(mt, int) and mt > 0:
        node["max_tokens"] = mt
    llm.setdefault("chains", {})["refinement"] = [node]   # 单节点 = 无降级
    return llm, f"{prov}/{model}", model


def _provider_model_map(cfg: dict, chain_name: str = "refinement") -> dict[str, str]:
    """provider 名 → 模型名（provider 名本身不是模型名，须从链节点反查）。

    链末节点可能是 ``{"provider": "rule", "rule": "drop_batch"}``——无 model，
    记作 ``"?"``，表示该级不产生模型输出。
    """
    out: dict[str, str] = {}
    for node in _chain_nodes(cfg, chain_name):
        p = str(node.get("provider") or "").strip()
        m = str(node.get("model") or "").strip()
        if p:
            out[p] = m or "?"
    return out


def _sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _reset_baseline(role_id: str) -> str | None:
    """T-494/T-496：重采前归档旧基线（三重留痕），失败即中止且不动 baseline。

    执行顺序（防「清键后归档失败」丢数据）：
      ① 追加写 ``<id>.baselines.jsonl``（append-only，永不截断）并确认行数；
      ② 复制整盒 ``.bak-<ts>``；
      ③ 归档旧 baseline 进 ``runs``（label=archived-baseline-<ts>，D-74 可追溯）；
      ④ **最后**才清 ``baseline`` 键并保存。
    任一步抛错 → 抛 RuntimeError，磁盘上的 baseline 保持原样（旧基线仍可用）。

    调用时机在**采样成功之后**——采样失败时磁盘未动，旧基线仍然可用。
    """
    from sgme import config as _cfg
    from sgme.care import roles as _roles

    md = Path(_cfg.ROLE_METRICS_DIR)
    box = _roles.load_metrics(md, role_id)
    if not box:
        return None
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bak = md / f"{role_id}.json.bak-{ts}"
    old = box.get("baseline")
    try:
        if isinstance(old, dict) and old:
            n = _roles.append_baseline_history(md, role_id, old)
            print(f"  已归档旧基线 → {role_id}.baselines.jsonl 第 {n} 行")
        shutil.copy2(md / f"{role_id}.json", bak)
        archived_box = _roles.archive_baseline(box, ts)
        if not _roles.save_metrics(md, role_id, archived_box):
            raise OSError("save_metrics 返回失败")
    except (OSError, RuntimeError) as exc:
        raise RuntimeError(f"重置基线失败（{role_id}），旧基线未动：{exc}") from exc
    print(f"  已归档旧基线到 runs（label=archived-baseline-{ts}），整盒备份 {bak.name}")
    return str(bak)


def _run_role(role_id: str, cfg: dict, replies: dict[int, str] | None,
              set_baseline: bool, reset_baseline: bool = False, label: str = "") -> dict:
    system_prompt = _system_prompt(role_id, cfg)          # 零 LLM，每卡一次
    sp_sha = _sha8(system_prompt)
    # T-495：测量专用模型（单节点无降级）；把实际用配置注入 cfg 供 _generate 使用
    measure_llm, measure_label, target_model = _measure_llm_cfg(cfg)
    cfg = dict(cfg)
    cfg["_measure_llm"] = measure_llm
    p2m = _provider_model_map({"llm": measure_llm})   # 按测量专用链反查 model

    items: list[dict] = []
    pm_counts: dict[str, int] = {}
    resp_models: dict[str, int] = {}      # T-497：响应回显的实际模型 → 次数
    for idx, q in enumerate(QUESTIONS):
        if replies is not None and str(idx) in replies:
            reply = str(replies[str(idx)])
        else:
            print(f"  [{idx + 1}/{len(QUESTIONS)}] {q}")
            reply, provider, usage = _generate(system_prompt, cfg, q)
            if provider:
                key = f"{provider}/{p2m.get(provider) or '?'}"
                pm_counts[key] = pm_counts.get(key, 0) + 1
            rmodel = str((usage or {}).get("response_model") or "").strip()
            if rmodel:
                resp_models[rmodel] = resp_models.get(rmodel, 0) + 1
        items.append({"question": q, "reply": reply})

    # T-497：校验「真的测到了目标模型」。fail-closed 且**早于任何写盘**——
    # LM Studio 会把未知短名静默路由到当前已加载的模型，一旦用错模型采出基线，
    # 后续所有对比都会失真（2026-12-07 的「伴侣卡 802 字」就是这么来的）。
    # ``--replies`` 模式不调 LLM，没有回显，不做此校验。
    if target_model and replies is None:
        err = role_metrics.check_response_models(target_model, resp_models)
        if err:
            raise RuntimeError(f"测量模型校验失败（未落盘）：{err}")

    # 采样已完成（上面的循环），此刻才允许动盘——失败点在采样时就退出，磁盘未动
    if reset_baseline and set_baseline:
        _reset_baseline(role_id)

    meta = {
        "system_prompt_sha": sp_sha,
        "provider_models": pm_counts,
        "response_models": resp_models,
        "questions": f"d74-{len(QUESTIONS)}",
    }
    res = role_metrics.metrics_record(
        role_id, items, set_as_baseline=set_baseline, meta=meta,
        label=label,
    )
    return {"ok": res.ok, "data": res.data, "error": res.message, "meta": meta}


def main() -> int:
    ap = argparse.ArgumentParser(description="D-74 角色真实感基线测量")
    ap.add_argument("--role", help="只跑这一张卡（role_id）")
    ap.add_argument("--apply", action="store_true", help="对全部卡真实执行（默认 dry-run）")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不调 LLM 不写卡")
    ap.add_argument("--set-baseline", action="store_true",
                    help="首次运行写 baseline 快照（已存在则只更新 latest/runs）")
    ap.add_argument("--reset-baseline", action="store_true",
                    help="T-494：重采基线。先备份旧盒子、清掉 baseline 再写新基线；"
                         "必须与 --set-baseline 同用（采样成功后才动盘）")
    ap.add_argument("--replies", help="用已有回复 JSON 代替实时生成（省 token）")
    ap.add_argument("--label", default="",
                    help="写进 run/baseline 的标签（建议带模型口径与日期，如 d74-local-q6-20261208）")
    args = ap.parse_args()

    role_ids = [args.role] if args.role else _list_role_ids()
    if not role_ids:
        print("没有找到角色卡", file=sys.stderr)
        return 1

    if args.reset_baseline and not args.set_baseline:
        print("--reset-baseline 必须与 --set-baseline 同用（否则基线会被删空）",
              file=sys.stderr)
        return 2

    cfg = sgme_config.load_config()
    print(f"角色：{', '.join(role_ids)}")
    print(f"问题集：{len(QUESTIONS)} 条（D-74 固定集，不可逐次改动）")
    print(f"预计 LLM 调用：{len(role_ids) * len(QUESTIONS)} 次"
          f"{'（使用了 --replies，实际更少）' if args.replies else ''}")
    print()

    if args.dry_run or not (args.apply or args.role):
        print("DRY-RUN：不调 LLM、不写卡。真正执行请加 --apply（或指定 --role）。")
        # T-492：指纹可本地算出（装配零 LLM）；候选链只是「将尝试的」顺序，
        # 实际落到哪个 provider 只有真跑后才知道，故此处不得声称「实际模型」。
        print("\n可比性指纹（真跑时写入 run.meta）：")
        for rid in role_ids:
            try:
                sp = _system_prompt(rid, cfg)
                print(f"  {rid:<10} system_prompt_sha={_sha8(sp)}（{len(sp)} 字）")
            except Exception as exc:  # noqa: BLE001
                print(f"  {rid:<10} 装配失败：{exc}", file=sys.stderr)
        # T-495：打印真正的测量模型（role_metrics.measure_model；单节点无降级）
        _mllm, _mlabel, _ = _measure_llm_cfg(cfg)
        print(f"\n测量模型：{_mlabel}"
              f"{'（单节点、无降级：连不上即失败）' if 'refinement(链)' not in _mlabel else '（回退 refinement 链，有降级）'}")
        for node in _chain_nodes({"llm": _mllm}):
            pm = _provider_model_map({"llm": _mllm})
            p = node.get("provider")
            print(f"  - {p} / {pm.get(str(p), node.get('rule') or '?')}")
        print("\n问题集：")
        for q in QUESTIONS:
            print(f"  - {q}")
        return 0

    replies = None
    if args.replies:
        replies = json.loads(Path(args.replies).read_text(encoding="utf-8"))
        print(f"已载入回复文件：{args.replies}")

    failed = 0
    for rid in role_ids:
        print(f"\n=== {rid} ===")
        try:
            out = _run_role(rid, cfg, replies, args.set_baseline, args.reset_baseline, args.label)
        except Exception as exc:  # noqa: BLE001
            print(f"  失败：{exc}", file=sys.stderr)
            failed += 1
            continue
        if not out["ok"]:
            print(f"  指标落卡失败：{out['error']}", file=sys.stderr)
            failed += 1
            continue
        data = out["data"] or {}
        for k in ("first_sentence_len", "exclaim_rate", "restate_rate", "ai_taste_rate"):
            if k in data:
                print(f"  {k}: {data[k]}")
        meta = out.get("meta") or {}
        if meta:
            print(f"  指纹：sha={meta.get('system_prompt_sha')} "
                  f"provider_models={meta.get('provider_models')} "
                  f"题集={meta.get('questions')}")
        mm = data.get("baseline_meta_mismatch")
        if mm:
            print(f"  ⚠ 与基线不可比（差异键）：{mm}")
        print(f"  baseline: {'已写入' if args.set_baseline else '未动'}")
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
