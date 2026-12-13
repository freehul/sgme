"""engine/pipeline.py：提炼管线编排——L1 提取 → L1.5 落库 → L2 聚合的串联器。

背景（2026-08-07 模块化重构 B30）：L1.5 落库编排（原 routes_admin._persist_memories）
与 trigger 双链路（同步/异步）曾住在 server 路由层，mcp_server 反向 import 复用——
业务逻辑归属错位、入口互相依赖（server ↔ mcp_server 环）。
本模块收编全部管线编排；HTTP/MCP 入口只做鉴权、参数解析与响应组装。

职责边界（单一职责）：
- refine.py：单文件提炼（L0→L1）+ finalize_refinement（L2 聚合 + embedding + 信号）
- l3_adjudicate.py：冲突裁决（候选池 + LLM，含降级直存）
- pipeline.py：串联 refine_file → L1.5 落库 → finalize，含批量逐文件容错

conn 参数模式与 refine.refine_file 一致（不持有连接生命周期）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from sgme.engine import cost_alert
from sgme.migration import dual_write_enabled
from sgme.engine import card_contract as card_contract_mod
from sgme.engine import l3_adjudicate as l15_mod
from sgme.engine import refine as refine_mod
from sgme.prompts import BucketCtx
from sgme.data import memory_card_dao
from sgme.data import memory_dao
from sgme.data import session_dao

logger = logging.getLogger("sgme.engine.pipeline")

# F-4（2026-09-24 深度审查）：append_l0「查-写-插」临界区串行化锁（进程内）。
# 部署形态是单进程（uvicorn 主循环 + MCP 独立线程 + FastAPI 线程池），
# 进程内锁即覆盖全部入口；跨进程场景由 raw_files (session_key, started_at)
# 唯一索引兜底（见 data/db.py::_migrate_raw_files_session_uniq）。
_APPEND_L0_LOCK = threading.Lock()

#: D-80（2026-11-06）：append 联动提炼去抖登记表 {file_id: 上次触发 monotonic 时刻}。
#: 生产实测：同一文件 14.4 小时内被触发 23 轮，每轮都把整份未提交增量重提——
#: 「每次追加提一次」在高频写入场景是纯浪费，改为「窗口内只触发一次 + 阈值以下交给
#: batch_scan」。进程内登记即可：容器单进程，重启后置空最多多触发一次。
_APPEND_REFINE_LAST: dict[str, float] = {}

# 零值统计（无记忆可落库时返回，与 L1.5 正常路径同构）
_ZERO_STATS = {
    "stored": 0, "skipped": 0, "updated": 0, "merged": 0, "archived": 0,
    "l15_error": None, "fallback": False, "supersession_rejected": 0,
    # T-474：scope=agent 写侧拒绝数（批处理丢弃 + 计数，不静默）
    "scope_rejected": 0,
}


def _evaluate_cost_alert(mem_conn: sqlite3.Connection, cfg: dict) -> None:
    """P1-9：记账后评估成本告警（只告警不停服；失败不阻塞提炼）。"""
    try:
        cost_alert.evaluate_and_alert(mem_conn, cfg)
    except Exception as e:  # noqa: BLE001 - 旁路职能，绝不改变主流程结果
        logger.warning("成本告警评估失败（不影响提炼）: %s", e)


def _apply_supersession_linkage_safe(
    mem_conn: sqlite3.Connection,
    memories: list[dict],
) -> list[str]:
    """替代联动（ST-18）安全包装：失败只记日志，不影响主落库路径。

    联动是落库后的增强步骤（标记旧主体记忆），任何异常都不应回滚/阻断已完成的落库。
    """
    try:
        return l15_mod.apply_supersession_linkage(mem_conn, memories)
    except Exception as e:
        logger.warning("替代联动失败（不影响落库）: %s", e)
        return []


def _resolve_file_agent(session_conn: sqlite3.Connection | None, file_id: str) -> str | None:
    """T-140：raw_files.agent_id → 提炼产物 agent_tag（多 Agent 隔离写侧）。

    失败/未知 → None（记忆保持无主=全通语义，不阻断提炼）。
    """
    if not session_conn or not file_id:
        return None
    try:
        rf = session_dao.get_raw_file(session_conn, file_id)
        return (rf or {}).get("agent_id") or None
    except Exception:
        return None


def _has_persistable(result) -> bool:
    """结果是否值得进落库：旧结构记忆非空，或带卡片契约（§30 第 2 步通道）。

    契约通道的 ``memories`` 恒为 ``[]``（三数组在 ``card_contract``），若沿用
    ``if result.memories`` 判定会把契约整份跳过——这是本接线最易静默失效的点。
    """
    return bool(
        getattr(result, "memories", None)
        or getattr(result, "card_contract", None) is not None
    )


def persist_memories(
    refine_result: refine_mod.RefineResult,
    mem_conn: sqlite3.Connection,
    cfg: dict,
    agent_tag: str | None = None,
) -> dict:
    """把 refine_file 产出的 L1 记忆经 L1.5 落库。

    L1.5 LLM 不可用时降级直存（store 全部新记忆，不丢数据）。
    落库后调用 finalize_refinement（L2 聚合 + embedding + 信号）。
    #33：L1 版本经 prompt_version 透传写入 memories；L1.5/L2 版本元信息回填 RefineResult。
    返回 L1.5 统计 dict。

    v0.7 三库拆分：L1.5 与 L2 全部落在 memory.db，本函数不再需要第二个连接，
    原 conn 形参（wiki_conn）随之移除——纯连接来源调整，业务逻辑一行未改。
    """
    # §30 第 2 步（2026-12-03）：v030 卡片契约通道（并存期，双保险判开关——
    # 既要求开关为真，也要求 result 真带了契约；关 = 现路径零变化）。
    if (getattr(refine_result, "card_contract", None) is not None
            and card_contract_mod.is_enabled((cfg or {}).get("refine") or {})):
        return _persist_card_contract(refine_result, mem_conn, cfg, agent_tag)

    if not refine_result.memories:
        return dict(_ZERO_STATS)

    # ST-39 T-140 写侧打标：来源 agent_id → 记忆 agent_tag（记忆已带则保留；未带且已知 → 填充）
    if agent_tag:
        for m in refine_result.memories:
            if not m.get("agent_tag"):
                m["agent_tag"] = agent_tag

    # T-474（§10.10 写侧对称）：scope=agent 必须带 owner_role_id 且与当前
    # active-role 一致。批处理路径的处置 = **丢弃 + 计数**（不猜归属、不炸整块，
    # 也不静默——scope_rejected 进 stats）；API 写端点仍按 422 拒绝。
    scope_rejected = 0
    if refine_result.memories:
        from sgme.data import scope_guard as scope_guard_mod

        kept_scope, dropped_scope = scope_guard_mod.filter_agent_scope_units(
            refine_result.memories,
            active_role=scope_guard_mod.resolve_active_role_id(),
        )
        if dropped_scope:
            scope_rejected = len(dropped_scope)
            logger.warning(
                "scope=agent 写侧拒绝 %d 条（无 active-role 或 owner 不一致；不落库）",
                scope_rejected,
            )
            refine_result.memories = kept_scope
            if not refine_result.memories:
                stats = dict(_ZERO_STATS)
                stats["scope_rejected"] = scope_rejected
                return stats

    # ST-39 T-139 Guardrail 写前：敏感记忆 block=丢弃 / mask=脱敏改写（默认关=灰度）
    grd = (cfg.get("guardrail") or {})
    if grd.get("enabled", False) and refine_result.memories:
        from sgme.operations import guardrail
        kept: list[dict] = []
        for m in refine_result.memories:
            action, masked, matched = guardrail.decision(grd, m.get("content", ""))
            if action == guardrail.ACTION_BLOCK:
                logger.warning("Guardrail 写前拦截记忆: %s (matched=%s)", m.get("content", "")[:40], matched)
                continue
            if action == guardrail.ACTION_MASK and masked != m.get("content", ""):
                m["content"] = masked
                m["_guardrail_masked"] = matched
            kept.append(m)
        if len(kept) != len(refine_result.memories):
            logger.info("Guardrail 写前: %d 条拦截 / %d 条保留",
                        len(refine_result.memories) - len(kept), len(kept))
        refine_result.memories = kept
        if not refine_result.memories:
            return dict(_ZERO_STATS)

    file_id = refine_result.file_id
    # source_ref: {file_id}:{首个 msg seq}（溯源用）
    src_refs: list[str] = []
    for m in refine_result.memories:
        msg_ids = m.get("source_message_ids") or []
        seq = msg_ids[0] if msg_ids else 0
        src_refs.append(f"{file_id}:{seq}")

    # #33：L1 版本 → memories.prompt_version（分块混合版本用 "chunked"，精确信息在 refine_runs）
    prompt_version: str | None = None
    pm = refine_result.prompt_versions.get("l1_extraction") or {}
    if pm.get("version") and pm.get("version") != "chunked":
        prompt_version = f"{pm.get('stage', 'l1_extraction')}:{pm['version']}"

    # 尝试 L1.5 冲突提炼（带候选池 + LLM 裁决）
    try:
        l15_res = l15_mod.resolve_conflicts(
            refine_result.memories, mem_conn, cfg, source_ref=src_refs[0] if src_refs else None,
            bucket_ctx=BucketCtx(bucket_key=file_id), prompt_version=prompt_version,
        )
        if l15_res.error:
            # LLM 失败 → 降级直存
            logger.warning("L1.5 失败降级直存: %s", l15_res.error)
            stats = _fallback_direct_store(refine_result, mem_conn, cfg, src_refs,
                                           prompt_version=prompt_version)
            stats["scope_rejected"] = scope_rejected
            # ST-58/T-291：降级直存 = L1.5 冲突检测被跳过，此前 62 天 937 次全静默，
            # 事后无补检入口。补发 anomaly_warn（与 refine.py 的 deepseek 告警同型，
            # 失败不阻塞主流程）。
            _publish_fallback_warn(
                mem_conn, file_id, reason=f"l15_error: {l15_res.error}",
                memories_count=len(refine_result.memories),
            )
        else:
            refine_result.prompt_versions["l1_conflict"] = l15_res.prompt_meta
            stats = {
                "stored": len(l15_res.stored),
                "confirmed": len(l15_res.confirmed),
                "pending_evidence": len(l15_res.pending_evidence),
                "skipped": len(l15_res.skipped),
                "updated": len(l15_res.updated),
                "merged": len(l15_res.merged),
                "archived": len(l15_res.archived),
                "l15_error": None,
                "fallback": False,
                "supersession_rejected": 0,
                # T-474：写侧 scope 拒绝数（无主 agent 单元丢弃计数）
                "scope_rejected": scope_rejected,
                # 本地档护栏观测（2026-11-29，口径 P1）：只在进程内透传，不落库；
                # 云端档下恒为 0（resolve_conflicts 不进入这几条分支）。
                "local_decisions": getattr(l15_res, "local_decisions", 0),
                "precondition_downgraded": getattr(l15_res, "precondition_downgraded", 0),
                "soft_skipped": getattr(l15_res, "soft_skipped", 0),
            }
        # ST-18 替代联动：L1 supersedes 声明（「X 已被 Y 替代」）→ 旧主体 X 记忆标记
        # L1.5 成功与降级直存两条路径都会写回 memory_id，联动统一在落库后执行
        superseded = _apply_supersession_linkage_safe(mem_conn, refine_result.memories)
        stats["supersession_rejected"] = len(superseded)
        if superseded:
            logger.info(
                "替代联动: %d 条旧主体记忆转 archived: %s",
                len(superseded), superseded,
            )
        # L1.5 落库完成后：L2 场景聚合 + embedding + 信号（记忆已带 memory_id）
        refine_mod.finalize_refinement(refine_result, mem_conn, cfg)
        _evaluate_cost_alert(mem_conn, cfg)
        _dispatch_after_persist_safe(refine_result, mem_conn, cfg)
        # T-491：提炼晋升后的手动档案对账（旁路，开关默认关）
        _reconcile_after_persist_safe(refine_result, mem_conn, cfg)
        return stats
    except Exception as e:
        # L1.5 异常 → 降级直存
        logger.warning("L1.5 异常降级直存: %s", e)
        stats = _fallback_direct_store(refine_result, mem_conn, cfg, src_refs,
                                       prompt_version=prompt_version)
        stats["scope_rejected"] = scope_rejected
        # ST-58/T-291：同上下，异常路径的降级直存也要留痕（此前全静默）
        _publish_fallback_warn(
            mem_conn, file_id, reason=f"l15_exception: {e}",
            memories_count=len(refine_result.memories),
        )
        # 降级路径同样执行替代联动（新记忆已直存带 memory_id）
        superseded = _apply_supersession_linkage_safe(mem_conn, refine_result.memories)
        stats["supersession_rejected"] = len(superseded)
        refine_mod.finalize_refinement(refine_result, mem_conn, cfg)
        _evaluate_cost_alert(mem_conn, cfg)
        _dispatch_after_persist_safe(refine_result, mem_conn, cfg)
        # T-491：降级直存路径同样对账（新流水已带 memory_id）
        _reconcile_after_persist_safe(refine_result, mem_conn, cfg)
        return stats


def _dispatch_after_persist_safe(
    refine_result,
    mem_conn: sqlite3.Connection,
    cfg: dict,
) -> None:
    """三平面分流分发的安全包装（v0.3 S2，2026-11-14）。

    位置：L1.5 落库完成之后、返回调用方之前。此时记忆已带 memory_id，
    具备分发前提（skill_candidates 的幂等锚就是 memory_id）。

    旁路铁律：分流是「让记忆更好找」，不是「让记忆存在」——任何异常只记日志，
    绝不回滚已落库的记忆、绝不打断提炼主流程。
    """
    try:
        from sgme.engine import routing as routing_mod

        stats = routing_mod.dispatch_after_persist(
            getattr(refine_result, "memories", None) or [],
            mem_conn,
            cfg,
            file_id=getattr(refine_result, "file_id", None),
        )
        # T-511🔴-2（审查 2026-12-09）：影子计数必须落盘。
        # 此前这里丢弃了返回值，全仓无任何落点 → 设计文档写死的前置门槛
        # 「shadow 不一致率 <10% 连续 3 天」（routing.py:141-142）无法计算。
        # 只写有样本的批次（total>0）；落盘失败只 WARNING，不影响提炼主链。
        try:
            from sgme.data import route_shadow_dao

            if isinstance(stats, dict) and int(stats.get("shadow_total") or 0) > 0:
                route_shadow_dao.bump(
                    mem_conn,
                    total=int(stats.get("shadow_total") or 0),
                    agree=int(stats.get("shadow_agree") or 0),
                    mismatch=int(stats.get("shadow_mismatch") or 0),
                )
        except Exception as e2:  # noqa: BLE001——审计落盘失败不阻断
            logger.warning("影子计数落盘失败（不影响提炼）: %s", e2)
    except Exception as e:  # noqa: BLE001
        logger.warning("三平面分流调用失败（不影响已落库记忆）: %s", e)


def _reconcile_after_persist_safe(
    refine_result,
    mem_conn: sqlite3.Connection,
    cfg: dict,
    *,
    memory_ids: list[str] | None = None,
) -> None:
    """T-491（D-31 手动档案对账）：提炼晋升后的旁路对账（开关默认关）。

    位置：与 ``_dispatch_after_persist_safe`` 同级、落库完成之后——此时流水已带
    memory_id。只做「新流水与卡槽明确冲突 → needs_review=1 + 审计」，**不改卡**。

    旁路铁律：对账失败绝不影响已落库记忆；开关关 = 零调用（不 import、
    不扫表），保证默认部署行为字节不变。
    """
    try:
        from sgme.engine import card_reconcile

        if not card_reconcile.is_enabled(cfg):
            return
        if memory_ids is None:
            memory_ids = [
                str(m.get("memory_id"))
                for m in (getattr(refine_result, "memories", None) or [])
                if m.get("memory_id")
            ]
        if not memory_ids:
            return
        card_reconcile.reconcile_after_persist(memory_ids, mem_conn, cfg)
    except Exception as e:  # noqa: BLE001——对账失败不影响已落库记忆
        logger.warning("卡片对账（提炼晋升）调用失败（旁路）: %s", e)


def _write_unit_edges_safe(
    mem_conn: sqlite3.Connection,
    memories: list[dict],
) -> dict:
    """按 L2 单元建归属/因果边（W05）安全包装：失败只记日志，不影响落库。

    与 L1.5 四动作路径共用同一实现（l3_adjudicate._write_unit_edges_safe →
    l2_edges.write_unit_edges），避免「主路径建边、降级路径不建」的口径分叉。
    """
    try:
        return l15_mod._write_unit_edges_safe(mem_conn, memories)
    except Exception as e:  # noqa: BLE001 —— 边是增强项，绝不阻塞落库
        logger.warning("L2 单元边写入异常（不影响落库）: %s", e)
        return {"errors": 1}


def _publish_fallback_warn(
    mem_conn: sqlite3.Connection,
    file_id: str,
    reason: str,
    memories_count: int,
) -> None:
    """降级直存发 `anomaly_warn`（ST-58/T-291，失败不阻塞）。

    降级直存意味着 **L1.5 冲突检测被整体跳过**——重复/冲突记忆会直落入池，
    且事后没有补检入口。生产 62 天内发生 937 次且全部静默，故在此补信号。

    与 `refine.py` 的 deepseek 告警同型：任何异常只记日志，绝不改变主流程结果。
    """
    try:
        from sgme.signal import engine as signal_engine

        signal_engine.publish(
            "anomaly_warn", "l15_fallback",
            {
                "file_id": file_id,
                "reason": reason,
                "memories_count": memories_count,
            },
            mem_conn,
        )
    except Exception as e:  # noqa: BLE001——告警是旁路，失败不影响降级直存结果
        logger.warning("L1.5 降级直存告警发布失败（不影响主流程）: %s", e)


def _fallback_direct_store(
    refine_result: refine_mod.RefineResult,
    mem_conn: sqlite3.Connection,
    cfg: dict,
    src_refs: list[str],
    prompt_version: str | None = None,
) -> dict:
    """L1.5 不可用时直接 store 每条记忆。

    2026-08-22 幂等修复：同源同内容已存在 → 跳过（复用既有记忆），
    防限流降级直存路径在重试时造出重复记忆。
    """
    dimensions = cfg["dimensions"]
    stored = 0
    skipped = 0
    for m, src_ref in zip(refine_result.memories, src_refs):
        # 幂等：同源同内容 active 记忆已存在 → 跳过，不新增重复
        existing = memory_dao.find_active_by_source_ref_content(
            mem_conn, src_ref, m.get("content", "")
        )
        if existing:
            logger.info("L1.5 降级直存幂等跳过: content 已存在 %s（source_ref=%s）", existing, src_ref)
            skipped += 1
            continue
        ttl = l15_mod._backfill_ttl(
            m.get("ttl_days"),
            m.get("dimension_ids", m.get("dimensions", [])),
            dimensions,
            memory_type=m.get("memory_type"),
            # T-475：降级直存同样按 type_axis 分层（与 _store_memory 同口径）
            type_axis=m.get("type_axis"),
            type_axis_days=(cfg.get("ttl") or {}).get("type_axis_days"),
        )
        mid = memory_dao.insert_memory(
            mem_conn,
            content=m["content"],
            memory_type=m.get("memory_type", "persona"),
            priority=m.get("priority", 50),
            time_velocity=m.get("time_velocity", "static"),
            ttl_days=ttl,
            dimension_ids=m.get("dimension_ids", m.get("dimensions", [])),
            sources=[(src_ref, "session")],
            prompt_version=prompt_version,
            # 2.1（2026-12-01）：降级直存同样要落 occurred_at——此前缺失，库里留下
            # 「extracted 来源 + NULL 时间」的矛盾行（test_time_fields_ingest 锁）。
            occurred_at=m.get("occurred_at"),
            # D-43 闸门 A：planned/wished 的断言有效期（此前全仓无写入点）
            valid_to=m.get("valid_to"),
            extra={k: m[k] for k in ("type", "subject", "certainty", "derivation",
                                    "modality", "route", "feeling", "trait", "scene_key",
                                    "needs_review", "l2_facts_json",
                                    "forget_topic", "forget_kind",
                                    # ---- 2.1 追加（2026-11-25）：白名单四连锁之三
                                    # （L1.5 降级直存）——最易漏的一处，手写清单
                                    "type_axis", "scope", "owner_role_id",
                                    "evidence_count", "stated_at",
                                    "occurred_at_source", "occurred_precision",
                                    "occurred_range", "seq") if m.get(k) is not None},
            # 记忆 → 知识页/技能 关联（降级直存路径同样要挂，否则 L1.5 失败时索引全丢）
            sunk_refs=m.get("_sunk_refs"),
            # D-55 阶段 2：双写灰度（关闭时 2.0 新字段不落库）
            write_2_0=dual_write_enabled(cfg, m.get("agent_tag")),
        )
        m["memory_id"] = mid  # 写回，供 L2 场景关联
        # E1（2026-11-05，B314 待办 1 补漏）：降级直存同样即时回填向量——否则 L1.5
        # 不可用期间落库的新记忆在向量索引里不可见（near_dup/检索漏检）。复用 L3 的
        # fail-open 实现（embed 不可达只 WARNING，不阻塞直存）。
        l15_mod._backfill_memory_vector(mem_conn, mid, m.get("content"), cfg)
        stored += 1
    # W05（W01 §4，2026-11-08）：降级直存同样要在 memory_id 确定后按 L2 单元建
    # belongs_to / causes 边——否则 L1.5 不可用期间落库的记忆全是裸事实（正是
    # 本次修复要消灭的形态）。边写入 fail-open，异常只 WARNING 不阻塞落库。
    unit_edges = _write_unit_edges_safe(mem_conn, refine_result.memories)
    # T-321 收尾（2026-12-02）：降级直存必须留 l1_conflict 记账——否则「记忆已
    # 落库但零裁决记录」在本路径仍可复现（3 文件诊断跑后两个文件的形态）。
    # fail-open 在 helper 内部兜住（本函数就在 persist_memories 的 except 里被调），
    # 记账失败绝不影响已落库结果。
    l15_mod._record_fallback_store_run(
        mem_conn, refine_result.file_id or "unknown", stored, skipped,
        bucket_ctx=BucketCtx(bucket_key=refine_result.file_id or "unknown"),
    )
    return {"stored": stored, "skipped": skipped, "updated": 0, "merged": 0, "archived": 0,
            "l15_error": "fallback_direct_store", "fallback": True,
            "unit_edges": unit_edges}


def _persist_project_patches(
    project_items: list[dict],
    mem_conn: sqlite3.Connection,
    file_id: str,
    stats: dict,
    project_cfg: dict,
) -> None:
    """v034 ``project_patches`` → ``project_cards``（D-100 / T-516 C2）。

    语义（C0/C1 已裁定，别在这里改）：
    - 每条走 ``project_card_dao.append_item``：单值槽（goal/next）由 DAO 退化为覆盖；
      多值槽滚动追加、溢出淘汰最旧（数组序=写入序）。
    - **未登记项目 → 拒收**（``ProjectNotFoundError``）：不猜、不自动建 ``project_meta``
      （项目注册是用户主动动作），计 ``blocked_project_unknown``。
    - **「项目已登记但无卡」不是异常**：DAO 内部自愈建空卡后正常追加，不计数、不告警。
      两者别混：前者是「项目不存在」，后者是「卡还没建」。
    - 单条失败不阻塞主流程（与 card_patches 段同款）；一个文件**至多一条**
      ``anomaly_warn``（聚合计数 + 前 3 条被拒摘要），零拒绝不发事件。

    截断：``refine.project_card.max_patches_per_file``（默认 10）——护栏，不是判定阈值。
    超出按输出顺序保留前 N 条，被截条数进 ``truncated_project_patches``。
    """
    from sgme.data import project_card_dao

    limit = 10
    raw_limit = project_cfg.get("max_patches_per_file", 10)
    try:
        limit = max(1, int(raw_limit))
    except (TypeError, ValueError):
        limit = 10

    if len(project_items) > limit:
        dropped = len(project_items) - limit
        stats["truncated_project_patches"] = dropped
        project_items = project_items[:limit]
        logger.warning(
            "项目卡 patch 超单文件上限（%d > %d），保留前 %d 条、截掉 %d 条（file=%s）",
            len(project_items) + dropped, limit, limit, dropped, file_id,
        )

    samples: list[dict] = []
    for item in project_items:
        project_id = str(item.get("project_id") or "")
        slot_key = str(item.get("slot_key") or "")
        value = item.get("value")
        reason = item.get("reason")
        reason_text = f"refine:{file_id}" + (f" {reason}" if reason else "")
        try:
            project_card_dao.append_item(
                mem_conn,
                project_id,
                slot_key,
                value,
                changed_by="agent",
                reason=reason_text,
            )
            stats["project_patches"] += 1
        except project_card_dao.ProjectNotFoundError:
            stats["blocked_project_unknown"] += 1
            samples.append({
                "project_id": project_id, "slot_key": slot_key,
                "value": str(value)[:80], "error": "project_not_found",
            })
            logger.warning(
                "项目卡 patch 拒收（项目未登记，不自动建项目）: %s.%s（file=%s）",
                project_id, slot_key, file_id,
            )
        except project_card_dao.ProjectCardLimitError as e:
            stats["blocked_card_limit"] += 1
            samples.append({
                "project_id": project_id, "slot_key": slot_key,
                "value": str(value)[:80], "error": "card_limit",
            })
            logger.warning("项目卡 patch 超上限（跳过该条）: %s.%s: %s", project_id, slot_key, e)
        except ValueError as e:
            stats["blocked_card_invalid"] += 1
            samples.append({
                "project_id": project_id, "slot_key": slot_key,
                "value": str(value)[:80], "error": "invalid",
            })
            logger.warning("项目卡 patch 非法（跳过该条）: %s.%s: %s", project_id, slot_key, e)

    blocked = (
        stats["blocked_project_unknown"]
        + stats["blocked_card_limit"]
        + stats["blocked_card_invalid"]
    )
    if blocked:
        # 走 signal.engine.publish（带 30 分钟同源同类型 suppress_hint），不裸插 DAO：
        # 消费端（SCSM 抑制窗口）依赖该提示。
        from sgme.signal import engine as signal_engine

        signal_engine.publish(
            event_type="anomaly_warn",
            source="project_card",
            payload={
                "file_id": file_id,
                "written": stats["project_patches"],
                "blocked_project_unknown": stats["blocked_project_unknown"],
                "blocked_card_limit": stats["blocked_card_limit"],
                "blocked_card_invalid": stats["blocked_card_invalid"],
                "truncated": stats["truncated_project_patches"],
                "samples": samples[:3],
            },
            mem_conn=mem_conn,
        )
    logger.info(
        "项目卡 patch file=%s：写入 %d / 项目未登记 %d / 超限 %d / 非法 %d / 截断 %d",
        file_id, stats["project_patches"], stats["blocked_project_unknown"],
        stats["blocked_card_limit"], stats["blocked_card_invalid"],
        stats["truncated_project_patches"],
    )


def _persist_nominations(
    nomination_items: list[dict],
    mem_conn: sqlite3.Connection,
    file_id: str,
    agent_tag: str | None,
    stats: dict,
) -> None:
    """T-489 波次 3：v030 提名接线（只记线索，不写正文）。

    ⚠️ **T-509⑤（2.1 收缩定案，2026-12）：本函数默认停用**——技术内容不自动流入
    wiki/skill。调用方 ``_persist_card_contract`` 由开关
    ``refine.card_contract.persist_nominations``（默认 False）控制是否调用；
    解析/校验（engine/card_contract.py）与多块合并（l2_extraction._merge_card_contracts）
    **兼容保留**，``RefineResult.card_contract.nominations`` 照常可读；显式提名通道
    （routing._dispatch_skill_nominations / MCP skill_nomination_* 工具）不受本开关影响。

    - ``kind=skill`` → ``skill_nominations`` 提名指针（D-36：不建候选、不落记忆池）；
      幂等键 ``(source_ref, content_hash)``，写前预检 pending 指针，命中计 skipped；
      ``content_hash`` = 归一后的 ``title + gist``（重试提炼同一条目不重复提名）。
    - ``kind=wiki`` → ``wiki_pages`` 草稿（A-5 转 wiki 既有口径：``status='draft'``、
      tag ``wiki-candidate``；category 取缺省交给 wiki_classify 自动分类——A-5 的
      category 来自 domain，提名无 domain 不凭空造）。page_id 由
      ``(source_ref, content_hash)`` 确定性生成；建页前做 A-5 R5 同题预查
      （active + draft 两层精确 title），撞题只跳过登记、绝不覆盖既有页。

    失败语义：单条失败只 WARNING 并计 skipped，不阻塞主流程（与 card_patches 段同款）。
    """
    if not nomination_items:
        return
    from sgme.data import skill_nomination_dao

    wiki_conn: sqlite3.Connection | None = None
    wiki_unavailable = False
    for item in nomination_items:
        kind = str(item.get("kind") or "")
        title = str(item.get("title") or "").strip()
        gist = str(item.get("gist") or "").strip()
        source_ref = str(item.get("source_ref") or "").strip()
        if not (title and gist and source_ref):
            stats["nominations_skipped"] += 1
            logger.warning("卡片契约提名字段不完整（跳过该条）: kind=%s", kind)
            continue
        content_hash = skill_nomination_dao.normalize_content_hash(f"{title}\n{gist}")
        try:
            if kind == "skill":
                if skill_nomination_dao.find_pending_by_source(
                    mem_conn, source_ref, content_hash
                ) is not None:
                    stats["nominations_skipped"] += 1
                    continue
                skill_nomination_dao.create(
                    mem_conn,
                    source_ref=source_ref,
                    content_hash=content_hash,
                    content_excerpt=gist,
                )
                stats["skill_nominated"] += 1
            elif kind == "wiki":
                if wiki_conn is None and not wiki_unavailable:
                    wiki_conn = _open_wiki_conn_for_nominations(mem_conn)
                    wiki_unavailable = wiki_conn is None
                if wiki_conn is None:
                    stats["nominations_skipped"] += 1
                    continue
                page_id = "nom-" + hashlib.sha256(
                    f"{source_ref}\n{content_hash}".encode()
                ).hexdigest()[:16]
                same = wiki_conn.execute(
                    "SELECT page_id FROM wiki_pages "
                    "WHERE page_id=? OR (title=? AND status IN ('active','draft')) LIMIT 1",
                    (page_id, title),
                ).fetchone()
                if same is not None:
                    stats["nominations_skipped"] += 1
                    logger.info(
                        "wiki 提名撞题/已存在，跳过登记（不覆盖）: title=%s existing=%s",
                        title, same["page_id"],
                    )
                    continue
                actor = f"agent_{agent_tag or 'unknown'}"
                from sgme.data import wiki_dao

                wiki_dao.insert_page(
                    wiki_conn, page_id,
                    title=title,
                    content=gist,
                    tags=["wiki-candidate"],
                    source_type="card_nomination",
                    source_file=file_id,
                    description=gist,
                    status="draft",
                    page_type="topic",
                    author=actor,
                    updated_by=actor,
                    revision_summary="T-489 v030 提名落 wiki 草稿",
                    origin={
                        "session_ids": [file_id],
                        "source_ref": source_ref,
                        "references": [{"type": "file", "value": file_id}],
                    },
                    references=[{"type": "file", "value": file_id}],
                    time_kind="ingested",
                )
                stats["wiki_nominated"] += 1
            else:  # 契约校验层已限定 kind，防御手工构造对象
                stats["nominations_skipped"] += 1
        except Exception as e:  # noqa: BLE001——单条提名失败不拖垮其余落库
            stats["nominations_skipped"] += 1
            logger.warning(
                "卡片契约提名失败（跳过该条，不阻塞落库）kind=%s title=%s: %s",
                kind, title, e,
            )
    if wiki_conn is not None:
        try:
            from sgme.data import db as db_mod

            db_mod.close(wiki_conn)
        except Exception:  # noqa: BLE001
            pass


def _open_wiki_conn_for_nominations(
    mem_conn: sqlite3.Connection,
) -> sqlite3.Connection | None:
    """按 memory.db 推导 data_dir 自建 wiki.db 连接（失败返回 None）。

    照 ``routing._open_wiki_conn`` 先例：调用方只持有 mem_conn，为提名接线改
    persist_memories 签名会波及全部落库路径；连接用完即关。
    """
    try:
        from sgme.data import db as db_mod

        data_dir = db_mod.resolve_data_dir(mem_conn)
        if data_dir is None:
            return None
        return db_mod.connect_wiki(data_dir)
    except Exception as e:  # noqa: BLE001——wiki 库不可用不该影响记忆落库
        logger.warning("提名落 wiki 草稿跳过：wiki.db 连接失败（%s）", e)
        return None


def _persist_card_contract(
    refine_result: refine_mod.RefineResult,
    mem_conn: sqlite3.Connection,
    cfg: dict,
    agent_tag: str | None = None,
) -> dict:
    """§30 第 2 步：v030 卡片契约落库通道（并存期，开关默认关）。

    与常规路径的分工（波次 1 刻意收窄）：
    - ``stream`` 条目 → 逐条直接 store（**不经 L3 裁决**）：这是「事实流水」，
      本波只验证写入契约连通性；冲突/合并留给后续波次。条目 ``type``（§30.12
      五值，缺省 episodic）透传为 ``memories.type_axis``，TTL 交 ``ttl_policy``
      按类型分层表分档（波次 2）。规则闸（decide_route 同源判据）拦 ``discard``
      不落库；``PENDING_ROUTE`` 入 ``routing_inbox``（source_type=card_contract）
      不落库——「判不了不许猜」（Q1-A，灰度 W1）。
    - ``card_patches`` → ``memory_card_dao.upsert_slot``（一槽一值覆盖 + 历史留痕）；
      ``confidence`` 暂存进历史 ``reason``（字段形状未定，不新增列）。
    - ``nominations`` → 波次 3（T-489）提名接线：``kind=skill`` 落
      ``skill_nominations`` 指针、``kind=wiki`` 落 ``wiki_pages`` 草稿；
      两类均幂等（重试提炼不重复提名）、单条失败不阻塞主流程。
    - 空契约（三数组全空）是合法产出：直接返回 ``contract_empty=True``，不报错。

    scope/guardrail 与常规路径同口径：``scope=agent`` 必须带 owner 且与当前
    active-role 一致，否则丢弃 + 计数（不猜归属、不炸整块）；guardrail 开关开时
    对 stream 正文做 block/mask（默认关 = 零成本）。
    """
    contract = refine_result.card_contract
    file_id = refine_result.file_id or "unknown"
    cfg = cfg or {}
    dimensions = cfg.get("dimensions") or []
    stream_items = list(getattr(contract, "stream", None) or [])
    patch_items = list(getattr(contract, "card_patches", None) or [])
    nomination_items = list(getattr(contract, "nominations", None) or [])
    # v034（D-100 / T-516 C2）：项目卡补丁 + 内层第二道闸（开卡片契约之后才可能开它）
    project_items = list(getattr(contract, "project_patches", None) or [])
    project_cfg = (cfg.get("refine") or {}).get("project_card") or {}
    project_enabled = isinstance(project_cfg, dict) and project_cfg.get("enabled") is True
    # T-509⑤（2.1 收缩定案）：nominations 落库开关（默认 False = 不落库）。
    # 解析兼容保留——本开关只门控「落库」这一路，card_contract.py 的解析与
    # _merge_card_contracts 的合并均不受影响；显式 True 恢复 T-489 波次 3 行为。
    cc_persist_cfg = (cfg.get("refine") or {}).get("card_contract") or {}
    nomination_persist_on = cc_persist_cfg.get("persist_nominations") is True

    stats = {
        "stored": 0,
        "card_patches": 0,
        # 兼容字段：提名总数（解析层口径，旧调用方读它；T-509⑤ 起随解析照常增长）
        "nominations": len(nomination_items),
        # ⚠️ T-509⑤ 起 deprecated：以下三键只在 persist_nominations=True 时增长，
        # 默认关时恒 0——读它们前先确认开关，别把 0 误判成「没解析出提名」。
        "skill_nominated": 0,
        "wiki_nominated": 0,
        "nominations_skipped": 0,
        # ⚠️ 早退判定必须把 project_items 算进来（**但不能改变开关关时的行为**）：
        #   只改 CardContract.is_empty() 不够——这里用的是局部变量。三数组全空 +
        #   project_patches 非空时若早退，项目卡 patch 会静默丢失（C2 审查 A3）。
        "contract_empty": not (
            stream_items
            or patch_items
            or nomination_items
            or (project_enabled and project_items)
        ),
        "fallback": False,
        "l15_error": None,
        "scope_rejected": 0,
        # 2.1 目标收缩规则闸（T-513 第 0 步）：被拦条数必须计量，不静默丢弃
        "blocked_no_person": 0,
        # Q1-A（灰度 W1，2026-12-12）：卡片通道 PENDING_ROUTE → 入队不落库。
        # pending_route=入队成功数；pending_route_failed=入队失败数（fail-open 放行落库）。
        "pending_route": 0,
        "pending_route_failed": 0,
    }
    # A5（C2 审查）：project 相关 stats 键只在开关开启时引入——
    # 开关关时 stats 的键集合与今天完全一致，避免改动既有消费方。
    if project_enabled:
        stats.update({
            "project_patches": 0,
            "blocked_project_unknown": 0,
            "blocked_card_limit": 0,
            "blocked_card_invalid": 0,
            "truncated_project_patches": 0,
        })
    # T-491：本批 stream 新落库的 memory_id（提炼晋升对账的输入）
    new_memory_ids: list[str] = []
    if stats["contract_empty"]:
        logger.info("卡片契约空输出（file=%s）：三数组全空，按合法空产出返回", file_id)
        return stats

    # #33 同款：L1 版本 → memories.prompt_version（契约通道固定 v030）
    prompt_version: str | None = None
    pm = (refine_result.prompt_versions or {}).get("l1_extraction") or {}
    if pm.get("version") and pm.get("version") != "chunked":
        prompt_version = f"{pm.get('stage', 'l1_extraction')}:{pm['version']}"

    # ---- scope_guard（与 persist_memories :118-139 同款语义：丢弃 + 计数）----
    from sgme.data import scope_guard as scope_guard_mod

    active_role = scope_guard_mod.resolve_active_role_id()
    kept_stream: list[dict] = []
    for item in stream_items:
        if str(item.get("scope") or "") == "agent":
            ok, _reason = scope_guard_mod.agent_scope_allowed(
                {"scope": "agent", "owner_role_id": item.get("owner")},
                active_role=active_role,
            )
            if not ok:
                stats["scope_rejected"] += 1
                continue
        kept_stream.append(item)
    if stats["scope_rejected"]:
        logger.warning(
            "卡片契约 stream 中 scope=agent 写侧拒绝 %d 条（无 active-role 或 owner 不一致；不落库）",
            stats["scope_rejected"],
        )

    # ---- guardrail 写前（默认关；与常规路径同口径，只作用于 stream 正文）----
    grd = (cfg.get("guardrail") or {})
    if grd.get("enabled", False) and kept_stream:
        from sgme.operations import guardrail

        guarded: list[dict] = []
        for item in kept_stream:
            action, masked, matched = guardrail.decision(grd, item.get("content", ""))
            if action == guardrail.ACTION_BLOCK:
                logger.warning(
                    "Guardrail 写前拦截契约流水: %s (matched=%s)",
                    str(item.get("content"))[:40], matched,
                )
                continue
            if action == guardrail.ACTION_MASK and masked != item.get("content", ""):
                item = dict(item)
                item["content"] = masked
            guarded.append(item)
        kept_stream = guarded

    # ---- 2.1 目标收缩规则闸（T-513 第 0 步，2026-12-09；随 card_contract 开关一起生效）----
    # 设计要求（用户 2026-12-09 拍板，六条）：**复用 decide_route 同一判据，禁止另写技术关键词
    # 拦截**——两条通道判据不同源，将来必然漂移。只取 discard 结果拦截：不分流、不写 route 列。
    # 拦什么：procedural+none（技术方法）、semantic+none（技术事实）、state 等；
    #         user/agent/project 三 scope 照常落库（procedural+user 这类非法组合 decide_route
    #         给的是 PENDING_ROUTE 而非 discard，故不拦）。
    # Q1-A（灰度 W1，2026-12-12 用户拍板「入队不落库」，送审稿 v2/v3 已审）：卡片通道对
    #     PENDING_ROUTE **入 routing_inbox 不落库**——「判不了不许猜」，放行落库等于把
    #     不确定性写进记忆池。常规通道 enforce 时同样入队（refine.normalize_memories），
    #     两通道判据同源（都走 decide_route），不另写一套拦截。
    #     入队失败 fail-open：该条照常落库 + pending_route_failed 计数，不阻断主链。
    # 被拦条数进 stats["blocked_no_person"]（→ action_counts），不静默丢弃。
    blocked_no_person = 0
    # 入队计数适配：_enqueue_pending_route 按属性读写计数（refine 侧 stats 为
    # NormalizeStats），本函数 stats 是 dict——复用同一 dataclass 形状承接，回写 stats。
    pending_stats = refine_mod.normalize.NormalizeStats()
    gate_run_id: str | None = None  # A8：闸 run 延后到 patch 循环收尾再 finish
    if kept_stream:
        from sgme.engine.route_rules import PENDING_ROUTE, decide_route

        gated: list[dict] = []
        for item in kept_stream:
            try:
                route, reason, conf = decide_route({
                    "type": item.get("type"),
                    "scope": item.get("scope"),
                    "content": item.get("content"),
                    "tags": item.get("tags"),
                })
            except Exception as e:  # noqa: BLE001——闸是旁路，异常一律放行
                logger.debug("卡片契约规则闸判定失败（放行该条）: %s", e)
                gated.append(item)
                continue
            if route == "discard":
                blocked_no_person += 1
                logger.debug(
                    "卡片契约规则闸拦截（%s）: %s",
                    reason, str(item.get("content"))[:40],
                )
                continue
            if route == PENDING_ROUTE:
                # 卡片流条目没有 route_reason/_pending_confidence（常规通道由
                # _apply_route_derive 写入），用闸里已有的 reason/conf 构造适配 dict，
                # 复用常规通道的入队函数（判据同源，不另写一套）。
                before = (pending_stats.pending_route, pending_stats.pending_route_failed)
                refine_mod._enqueue_pending_route(
                    mem_conn, file_id,
                    {
                        "content": item.get("content"),
                        "route_reason": reason,
                        "_pending_confidence": conf,
                    },
                    pending_stats,
                    source_type="card_contract",
                )
                if pending_stats.pending_route > before[0]:
                    continue  # 入队成功 → 不落库
                # fail-open：入队失败（异常 / 无库 / 内容为空）→ 放行落库，不阻断主链
                gated.append(item)
                continue
            gated.append(item)
        kept_stream = gated
    stats["blocked_no_person"] = blocked_no_person
    stats["pending_route"] = pending_stats.pending_route
    stats["pending_route_failed"] = pending_stats.pending_route_failed
    if blocked_no_person:
        logger.info(
            "卡片契约规则闸拦截 %d 条（无「关于这个人」的主体；file=%s）",
            blocked_no_person, file_id,
        )
    # A8（灰度 W1，主控补）：触发条件从「仅 blocked>0」扩为「有卡片活动」——
    # 无拦截但有 patch / 入队的文件原先不产 run，P-2「落库正确率」在这些文件上无数据，
    # 等于 A8 想修的洞还在。只写观测面 run，不改落库行为。
    if blocked_no_person or pending_stats.pending_route or patch_items:
        # 审查🟡-A（2026-12-09，采纳 A1）：被拦条数必须**可查**，不能只进日志。
        # 这里原注释写「→ action_counts」是错的——action_counts 属于上游 l1_extraction
        # 的 refine_runs，卡片闸在其下游、run 早已收尾，所以该数从未落过库。
        # 照 `l3_adjudicate._record_l3_rules_run` 先例独立记账：不做 LLM 调用，
        # 故 provider='card_gate'、version 记卡片契约版本；blocked=0 不写（无信号不产噪音）。
        # A8（灰度 W1）：run 的 start 在此、finish 延后到 patch 循环之后——
        # action_counts 要带 patches_parsed/stored/failed，须等写槽结果齐了再收尾。
        # 记账失败只 WARNING——审计面不阻塞落库。
        try:
            from sgme.data.refine_dao import RefineRunRecorder
            from sgme.engine.l2_extraction import card_contract_prompt_version

            gate_run_id = RefineRunRecorder.start(
                mem_conn, file_id=file_id, stage="card_contract_gate",
                version=card_contract_prompt_version(cfg.get("refine")), variant=None,
                provider="card_gate", bucket_key=file_id,
            )
        except Exception as e:  # noqa: BLE001——记账是观测面，失败不阻断落库
            logger.warning("卡片闸记账失败（不阻断落库）: %s", e)

    # ---- stream → memories 直接 store（复用降级直存同款 memory_dao.insert_memory）----
    # 波次 2（§30.12）：type 由契约条目给出（semantic/episodic/procedural/state/
    # convention，校验层已归一、缺省 episodic）；TTL 不再写死 90d——ttl_days 初值
    # 传 None，由 ttl_policy 按 type_axis 分层表取档。
    occurred_at = getattr(refine_result, "card_contract_chunk_time", None)
    type_axis_days = (cfg.get("ttl") or {}).get("type_axis_days")
    src_ref = f"{file_id}:0"
    default_type = card_contract_mod.DEFAULT_STREAM_TYPE
    for item in kept_stream:
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        # 契约条目类型（防御：手工构造的 CardContract 可能没有 type）
        stream_type = str(item.get("type") or default_type).strip().lower() or default_type
        # 幂等：同源同内容已存在 → 跳过（重试提炼不造重复记忆，同降级直存口径）
        existing = memory_dao.find_active_by_source_ref_content(mem_conn, src_ref, content)
        if existing:
            logger.info(
                "卡片契约 stream 幂等跳过: content 已存在 %s（source_ref=%s）",
                existing, src_ref,
            )
            continue
        tags = [str(t) for t in (item.get("tags") or []) if str(t).strip()]
        ttl = l15_mod._backfill_ttl(
            None,
            tags,
            dimensions,
            memory_type=stream_type,
            type_axis=stream_type,
            type_axis_days=type_axis_days,
        )
        extra: dict = {
            "type_axis": stream_type,
            "derivation": "inferred",
            "modality": "done",
            "needs_review": 0,
            "scope": item.get("scope") or "none",
        }
        if extra["scope"] == "agent":
            extra["owner_role_id"] = item.get("owner")
        mid = memory_dao.insert_memory(
            mem_conn,
            content=content,
            # memory_type 列保持旧五值口径（persona/episodic/instruction/fact 有
            # 20+ 读者）；2.1 的类型轴以 extra.type_axis 为准。
            memory_type="episodic",
            priority=50,
            time_velocity="dynamic",
            ttl_days=ttl,
            dimension_ids=tags,
            sources=[(src_ref, "session")],
            agent_tag=agent_tag,
            prompt_version=prompt_version,
            occurred_at=occurred_at,
            extra=extra,
            write_2_0=dual_write_enabled(cfg, agent_tag),
        )
        # 与降级直存同款：即时回填向量（fail-open，embed 不可达只 WARNING）
        l15_mod._backfill_memory_vector(mem_conn, mid, content, cfg)
        stats["stored"] += 1
        new_memory_ids.append(mid)

    # ---- card_patches → memory_cards（一槽一值 + 历史留痕）----
    # A8（灰度 W1）：写成功/失败各计数，进闸 run 的 action_counts——P-2「落库正确率」
    # 的分子（patches_stored）分母（stored+failed）从这里取，不再只进 logger.warning。
    patches_stored = 0
    patches_failed = 0
    for patch in patch_items:
        try:
            confidence = patch.get("confidence")
            reason = (
                "card_contract" if confidence is None
                else f"card_contract confidence={confidence}"
            )
            memory_card_dao.upsert_slot(
                mem_conn,
                str(patch.get("card") or ""),
                str(patch.get("slot") or ""),
                patch.get("value"),
                changed_by="agent",
                reason=reason,
            )
            stats["card_patches"] += 1
            patches_stored += 1
        except Exception as e:  # noqa: BLE001——单条卡 patch 失败不拖垮其余落库
            patches_failed += 1
            logger.warning(
                "卡片契约写槽失败（跳过该条）: %s.%s: %s",
                patch.get("card"), patch.get("slot"), e,
            )
    # A8：闸 run 收尾（start 在规则闸后）——action_counts 带全六键：
    # blocked_no_person / patches_parsed（合并去重后待写数）/ patches_stored /
    # patches_failed / pending_route / pending_route_failed。
    if gate_run_id is not None:
        try:
            from sgme.data.refine_dao import RefineRunRecorder

            RefineRunRecorder.finish(
                mem_conn, gate_run_id,
                memories_count=blocked_no_person,
                action_counts={
                    "blocked_no_person": blocked_no_person,
                    "patches_parsed": len(patch_items),
                    "patches_stored": patches_stored,
                    "patches_failed": patches_failed,
                    "pending_route": stats["pending_route"],
                    "pending_route_failed": stats["pending_route_failed"],
                },
                status="ok", error=None,
            )
        except Exception as e:  # noqa: BLE001——记账是观测面，失败不阻断落库
            logger.warning("卡片闸记账收尾失败（不阻断落库）: %s", e)

    # ---- project_patches → project_cards（v034，D-100 / T-516 C2；开关默认关）----
    if project_enabled and project_items:
        _persist_project_patches(project_items, mem_conn, file_id, stats, project_cfg)

    # ---- nominations → T-489：skill 指针 / wiki 草稿（幂等，失败不阻塞）----
    # T-509⑤（2.1 收缩定案）：落库默认关——解析兼容保留（见 _persist_nominations
    # docstring）；开关 refine.card_contract.persist_nominations=True 才落库。
    if nomination_items and nomination_persist_on:
        _persist_nominations(nomination_items, mem_conn, file_id, agent_tag, stats)
        logger.info(
            "卡片契约提名 file=%s：总数 %d / skill %d / wiki %d / 跳过 %d",
            file_id, len(nomination_items), stats["skill_nominated"],
            stats["wiki_nominated"], stats["nominations_skipped"],
        )
    elif nomination_items:
        logger.info(
            "卡片契约提名解析 %d 条但落库停用（refine.card_contract."
            "persist_nominations=False，T-509⑤/2.1 收缩）：file=%s",
            len(nomination_items), file_id,
        )

    # 与常规路径同序收尾：finalize 对空 memories 直接返回（占位保持调用顺序），
    # 成本告警/三平面分发为安全包装，失败不影响已落库结果。
    refine_mod.finalize_refinement(refine_result, mem_conn, cfg)
    _evaluate_cost_alert(mem_conn, cfg)
    _dispatch_after_persist_safe(refine_result, mem_conn, cfg)
    # T-491：提炼晋升对账（本通道的 stream 记忆未挂回 refine_result.memories，
    # 显式传 memory_ids；卡补丁不走改卡触发——只有用户 upsert_slot 才触发）
    _reconcile_after_persist_safe(refine_result, mem_conn, cfg, memory_ids=new_memory_ids)
    return stats


def should_commit(result, max_ratio: float = 0.0) -> bool:
    """块级失败的文件不得推进游标（2026-11-03）。

    ``l2_extraction.extract_memories`` 单块失败只记 warning 后 continue；若不拦，整份文件照常
    commit 并标 ``refined``，失败块的内容**永久静默丢失**（2026-11-02 实测
    ed7c89fd 35% 块失败仍标 refined）。

    - ``max_ratio=0.0``（默认）：任何失败块都拦住 → 文件保持 status=new 待重跑
    - ``max_ratio>0``：允许该比例的缺口，仍打 anomaly_warn + 告警日志（显式接受）

    老结果对象没有该字段时按干净处理（向后兼容）。
    """
    failed = int(getattr(result, "failed_chunks", 0) or 0)
    if failed <= 0:
        return True
    total = int(getattr(result, "chunk_total", 0) or 0)
    if total <= 0:
        return False
    return (failed / total) <= max_ratio


def _chunk_failure_ratio(cfg: dict) -> float:
    """读 refine.max_chunk_failure_ratio（缺省 0.0 = 零容忍）。"""
    try:
        return float(((cfg or {}).get("refine") or {}).get("max_chunk_failure_ratio", 0.0))
    except (TypeError, ValueError):
        return 0.0


def _chunk_replay_enabled(cfg: dict) -> bool:
    """D-80（2026-11-06）：块级失败补跑开关（缺省开）。"""
    return bool(((cfg or {}).get("refine") or {}).get("chunk_replay_enabled", True))


def _chunk_replay_max_failures(cfg: dict) -> int:
    """D-80：单次最多入队多少失败块；超过则回退到「整份阻断」保守路径。

    上限存在的意义：一次坏 20 块以上通常说明该文件系统性失败（体积/格式/提示词），
    此时让文件保持 status=new 重跑比把几十块塞进补跑队列更可诊断。
    """
    try:
        value = int(((cfg or {}).get("refine") or {}).get("chunk_replay_max_failures", 20))
    except (TypeError, ValueError):
        return 20
    return value if value >= 1 else 20


def _enqueue_failed_chunks(
    result,
    mem_conn: sqlite3.Connection | None,
    session_conn: sqlite3.Connection | None,
    cfg: dict,
) -> bool:
    """把失败块写进补跑队列；没有可入队明细 / 写库失败 → False（回退整份阻断）。"""
    details = list(getattr(result, "failed_chunk_details", None) or [])
    if mem_conn is None or not details:
        return False
    from sgme.data import chunk_failure_dao

    chunk_failure_dao.ensure_table(mem_conn)
    prompt_version = (((getattr(result, "prompt_versions", None) or {}).get("l1_extraction") or {}).get("version"))
    ok = True
    for d in details:
        ok = chunk_failure_dao.enqueue(
            mem_conn,
            file_id=getattr(result, "file_id", "") or "",
            chunk_index=int(d.get("index") or 0),
            chunk_sha=d.get("chunk_sha") or "",
            prompt_version=prompt_version,
            chunk_text=d.get("text") or "",
            sunk_refs_text=(getattr(result, "sunk_refs_text", "") or None),
            error=d.get("error"),
        ) and ok
    return ok


def commit_with_chunk_queue(
    result,
    mem_conn: sqlite3.Connection | None,
    session_conn: sqlite3.Connection | None,
    cfg: dict,
) -> str:
    """D-80 提交闸：有失败块时先入补跑队列，成功块照常提交并推进游标。

    语义演进（2026-11-06）：2026-11-03 的「块失败不静默丢内容」修复用「整份不提交」
    实现，代价是**同一批块每轮追加都重发一遍**（实测平均 3.7 次、最坏 23 轮）。
    现改为：成功块落库 + 游标推进 + 失败块入队补跑——内容缺口仍然对用户可见
    （队列 + anomaly_warn），但不再用「全量重跑」当兜底。

    Returns:
        "committed"（干净提交）/ "replay_committed"（带缺口提交 + 已入队）/ "blocked"。
    """
    failed = int(getattr(result, "failed_chunks", 0) or 0)
    if failed <= 0:
        if should_commit(result, _chunk_failure_ratio(cfg)):
            refine_mod.commit_refine(result, session_conn)
            return "committed"
        result.status = "partial"
        return "blocked"

    # T-448①：块级失败必发 anomaly_warn——昨晚（2026-11-25）chunk_time 接线缺失
    # 导致全部块失败数小时零告警（只有 WARNING 进日志文件），靠人工巡检才发现。
    # signal 引擎自带 30min suppress_hint（同源同类型），连续重提不会刷屏。
    _publish_refine_anomaly(
        "refine_block_failures",
        {
            "file_id": getattr(result, "file_id", "?"),
            "failed_chunks": failed,
            "chunk_total": int(getattr(result, "chunk_total", 0) or 0),
            "action": "replay_or_blocked",
        },
        mem_conn,
    )

    if (
        _chunk_replay_enabled(cfg)
        and failed <= _chunk_replay_max_failures(cfg)
        and _enqueue_failed_chunks(result, mem_conn, session_conn, cfg)
    ):
        result.status = "refined"
        result.anomaly_warn = True
        refine_mod.commit_refine(result, session_conn)
        logger.warning(
            "文件 %s 有 %d/%d 块失败（已入补跑队列，游标照常推进 / D-80）",
            getattr(result, "file_id", "?"), failed,
            int(getattr(result, "chunk_total", 0) or 0),
        )
        return "replay_committed"

    if should_commit(result, _chunk_failure_ratio(cfg)):
        refine_mod.commit_refine(result, session_conn)
        return "committed"
    result.status = "partial"
    logger.warning(
        "文件 %s 有 %d/%d 块失败，保持 status=new 待重跑（补跑队列不可用或超上限）",
        getattr(result, "file_id", "?"), failed, int(getattr(result, "chunk_total", 0) or 0),
    )
    return "blocked"


def _publish_refine_anomaly(
    source: str,
    payload: dict,
    mem_conn: sqlite3.Connection | None,
) -> None:
    """提炼侧 anomaly_warn 发布助手（T-448）：失败不阻塞主链，连接缺失直接跳过。

    与 refine_dao 收敛告警同款延迟导入（data → 上层不静态依赖）；发布失败仅日志。
    """
    if mem_conn is None:
        return
    try:
        from sgme.signal import engine as signal_engine

        signal_engine.publish("anomaly_warn", source, payload, mem_conn)
    except Exception as exc:  # noqa: BLE001——告警是旁路，绝不影响提炼主链
        logger.warning("提炼告警发布失败（忽略）: source=%s err=%s", source, exc)


def refine_one(
    file_id: str,
    mem_conn: sqlite3.Connection,
    session_conn: sqlite3.Connection,
    cfg: dict,
) -> tuple[refine_mod.RefineResult, dict]:
    """单文件提炼：refine_file → L1.5 落库 → 游标推进（commit_refine）。

    T-223（2026-09-30 深度审查 P0-2）：游标/内容哈希推进从 refine_file 拆出为
    **落库成功后**的显式 ``commit_refine``。原实现先推游标后落库，落库崩溃
    （并发错误/磁盘满）后文件已 refined、批扫不再拾起 → 记忆永久丢失。
    现 persist 抛异常时本函数不达 commit 行，文件保持 status=new 可重扫重试。
    """
    # llm_override（2026-11-06）：入口层统一应用，保证 L1 与 L3 用同一条动态链。
    cfg = refine_mod.apply_llm_override(cfg)
    result = refine_mod.refine_file(file_id, mem_conn, session_conn, cfg)
    # 首链熔断（2026-11-05）：主动延后——不落库、不推游标、不计失败，文件保持 new。
    if getattr(result, "deferred", False):
        logger.warning("refine_one file=%s 首链熔断中，本次延后（保持 status=new）", file_id)
        return result, dict(_ZERO_STATS)
    l3_stats = (
        persist_memories(result, mem_conn, cfg,
                         agent_tag=_resolve_file_agent(session_conn, file_id))
        if _has_persistable(result) else dict(_ZERO_STATS)
    )
    # 落库成功（persist_memories 正常返回）之后才推进游标 + 内容哈希；
    # 无增量结果（memories 空）同样走这里收敛为 refined（T-223 设计选择）。
    # 块级失败（D-80，2026-11-06）：成功块照常提交 + 失败块入补跑队列；
    # 入队不可用 / 超上限时才回退到 2026-11-03 的「整份不提交」保守路径。
    commit_with_chunk_queue(result, mem_conn, session_conn, cfg)
    return result, l3_stats


def refine_many(
    limit: int,
    mem_conn: sqlite3.Connection,
    session_conn: sqlite3.Connection,
    cfg: dict,
) -> list[tuple[refine_mod.RefineResult, dict]]:
    """批量提炼（同步）：逐文件「提炼 → 立即落库 → 推游标」（F-2/T-223）。

    原实现「refine_batch 集齐全部 L1 → 统一落库」：中途异常时前序文件已被标记
    refined 但记忆未落库（永久丢失）——异步路径 2026-08-06 已修，同步路径残留
    同款缺陷（深度审查 F-2 实测复现）。现逐文件立即落库，单文件失败只影响该文件
    （refine_batch 收成 status=error 项，批次继续），与 async_refine_worker /
    显式列表同步路径三者行为对齐。

    T-223：每个文件落库成功后单独 commit_refine（游标推进不再隐含在 refine_file
    内）；某文件落库抛异常时该文件游标不推进（保持 new，下批重扫不丢）。
    """
    pairs: list[tuple[refine_mod.RefineResult, dict]] = []
    for r in refine_mod.refine_batch(mem_conn, session_conn, cfg, limit=limit):
        l3_stats = (
            persist_memories(r, mem_conn, cfg,
                             agent_tag=_resolve_file_agent(session_conn, r.file_id))
            if _has_persistable(r) else dict(_ZERO_STATS)
        )
        # 块级失败（D-80）：成功块照常提交 + 失败块入补跑队列
        commit_with_chunk_queue(r, mem_conn, session_conn, cfg)
        pairs.append((r, l3_stats))
    return pairs


def async_refine_worker(
    file_id: str | None,
    limit: int,
    data_dir: str | Path | None,
    cfg: dict,
) -> None:
    """异步提炼后台执行体（线程内运行：自建独立连接，异常不抛出——由批扫兜底）。

    连接隔离（T-222，2026-09-30 深度审查 P0-1）：线程内 ``init_databases(data_dir)``
    自建独立连接，**不再复用宿主 app.state / _app_state 连接**——跨线程共享
    sqlite 连接在 insert_memory/archive_memory 的显式事务下互踩（BEGIN 冲突 +
    rollback 连带回滚，记忆静默丢失，探针实测复现）。与 batch_scan._scheduler_loop、
    dream.run_dream_safe 同款；线程退出时关闭自建连接。
    data_dir=None → config.DATA_DIR（内存库场景兜底）。

    逐文件 L1→L1.5→L2 立即落库（2026-08-06 修复）：
    原实现先 refine_batch 收集全部 L1 结果再统一落库，中途异常
    （如 Model is unloaded）导致已处理文件的记忆全部丢失。
    现在每个文件独立 try/except + 立即落库，崩溃只丢当前文件。
    T-223：落库成功后逐文件 commit_refine（游标推进显式后置）。
    """
    from sgme.data import db as db_mod

    # 提炼总闸（2026-11-14）：暂停期直接返回，不建连接、不扫队列。
    if refine_mod.is_paused(cfg):
        logger.info("提炼已暂停（refine.paused=true），本次触发直接忽略")
        return

    # 成本停摆开关（D-63 · T-421，2026-11-18）：拉闸期直接返回（不建连接）。
    from sgme.engine.cost_alert import is_refine_blocked

    if is_refine_blocked(cfg):
        logger.info("成本停摆开关开启（cost.circuit_breaker.enabled=true），本次触发直接忽略")
        return

    # llm_override（2026-11-06）：L1 与 L3 统一用动态链。
    cfg = refine_mod.apply_llm_override(cfg)
    mem_conn: sqlite3.Connection | None = None
    session_conn: sqlite3.Connection | None = None
    try:
        mem_conn, session_conn, _ = db_mod.init_databases(data_dir)
        if file_id:
            result = refine_mod.refine_file(file_id, mem_conn, session_conn, cfg)
            if getattr(result, "deferred", False):
                logger.warning(
                    "async refine file=%s 首链熔断中，本次延后（保持 status=new）", file_id)
                return
            if _has_persistable(result):
                persist_memories(result, mem_conn, cfg,
                                 agent_tag=_resolve_file_agent(session_conn, file_id))
            commit_with_chunk_queue(result, mem_conn, session_conn, cfg)  # T-223 + D-80
            logger.info("async refine file=%s status=%s", file_id, result.status)
        else:
            new_files = session_dao.list_by_status(session_conn, "new", limit=limit)
            processed = 0
            for rf in new_files:
                # 提炼总闸（2026-11-14）：每文件前复查——paused 是**执行层**开关，
                # 运行中的批次也要能当轮停下（不是只在入口拦新触发）。
                if refine_mod.is_paused(cfg):
                    logger.warning(
                        "提炼已暂停（refine.paused），本批中止（已处理 %d 个，剩余保持 new）",
                        processed)
                    break
                try:
                    r = refine_mod.refine_file(rf["file_id"], mem_conn, session_conn, cfg)
                    if getattr(r, "deferred", False):
                        logger.warning(
                            "async refine 延后（首链熔断或已暂停），本批中止（已处理 %d 个，剩余保持 new）",
                            processed)
                        break
                    if _has_persistable(r):
                        # F-5（2026-09-24 深度审查）：批量分支补 agent_tag——
                        # 此前漏传，T-140 多 Agent 隔离打标在异步默认路径静默缺失。
                        persist_memories(r, mem_conn, cfg,
                                         agent_tag=_resolve_file_agent(session_conn, rf["file_id"]))
                    commit_with_chunk_queue(r, mem_conn, session_conn, cfg)  # T-223 + D-80
                    processed += 1
                except Exception as e:
                    logger.warning("async refine 文件 %s 失败（继续下一文件）: %s", rf.get("file_id"), e)
            logger.info("async refine batch processed=%d", processed)
    except Exception as e:
        logger.warning("async refine 异常（后台）: %s", e)
    finally:
        for conn in (mem_conn, session_conn):
            if conn is not None:
                try:
                    db_mod.close(conn)
                except Exception:
                    pass


def _is_duplicate_segment(existing: dict, started_at: str) -> bool:
    """T-459：本次 append 是否命中已落盘段（首段或任一追加段）。

    幂等锚点 = (session_key, started_at)：
    - 首段起时刻存在 ``raw_files.started_at``（历史语义，保留）
    - 追加段起时刻逐个记在 ``raw_files.segment_starts``（JSON 字符串数组）

    列值缺失/坏 JSON → 按「没有已登记追加段」处理（不阻塞主流程；
    session_dao.append_segment_start 会在下次追加时重建）。
    """
    if existing.get("started_at") == started_at:
        return True
    raw = existing.get("segment_starts")
    if not raw:
        return False
    try:
        starts = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning(
            "raw_files.segment_starts 非法 JSON（file_id=%s），按空列表处理",
            existing.get("file_id"),
        )
        return False
    return isinstance(starts, list) and started_at in starts


def append_l0(
    session_key: str,
    started_at: str,
    content: str,
    source_type: str,
    ended_at: str | None,
    agent_id: str | None,
    metadata: dict | None,
    cfg: dict,
    mem_conn: sqlite3.Connection,
    session_conn: sqlite3.Connection,
    agent_model: str | None = None,
) -> dict:
    """L0 捕获：写 raw 文件 + raw_files 索引（HTTP append 与 MCP append 共用）。

    模块化重构 B30：原实现住在 routes_memory.append_session，MCP 侧另写一套
    简化版——重复实现、行为漂移（缺 hash/ended_at/联动提炼）。现收编为本函数。

    幂等：同 session_key + 同 started_at → 不重复写，返回既有 file_id。
    T-459：追加段起时刻逐个记入 raw_files.segment_starts，重试同一追加段
    （同 started_at）整段跳过——不写盘、不重置 status、不重跑 FTS。
    同 session_key + 不同 started_at → 追加到既有文件（status 重置为 new）。
    refine_on_append 开启时后台触发该文件提炼（不阻塞 append）。

    D-19 捕获过滤：落盘前按纯规则剥离 think 块 / 心跳 / 空消息 / 重复运行报错回灌
    （``raw.keep_think=true`` 时保留 think）。全部消息被过滤时不建空文件，返回
    ``{"status": "filtered", "filtered": True, ...}``（既有文件则原样返回其 file_id）。

    异常语义：解析失败抛 ValueError；raw 文件丢失抛 FileNotFoundError；
    其余写盘异常由调用方兜底（HTTP 转 api_error，MCP 转 error JSON）。
    """
    from sgme.raw import capture_filter
    from sgme.raw import store as raw_store
    from sgme.data import session_dao

    # 写 L0 前擦除明文密钥（防工具输出带 key 进原始层，2026-08-17 安全加固）
    content = raw_store.redact_secrets(content)
    messages = raw_store.parse_body_messages(content)
    if not messages:
        raise ValueError("content 解析出 0 条消息（需 # {ISO} {role} 格式）")
    msg_dicts = [
        {"timestamp": m.timestamp, "role": m.role, "content": m.content, "tool_name": m.tool_name}
        for m in messages
    ]
    keep_think = capture_filter.keep_think_enabled(cfg)

    # 查既有文件（按 session_key）→ F-4（2026-09-24 深度审查）：整个「查-写-插」
    # 临界区串行化——并发同参请求各自查空、各自新建会产出重复 L0 文件
    #（20 线程实测：11~13 份重复 + 共享连接 InterfaceError）。
    # 跨进程兜底另见 db.py 的 (session_key, started_at) 唯一索引 + IntegrityError 回读。
    with _APPEND_L0_LOCK:
        existing = session_dao.get_raw_file_by_session(session_conn, session_key)

        if existing and _is_duplicate_segment(existing, started_at):
            # 幂等：同 session_key + 同 started_at → 不重复写。
            # T-459：追加段同样适用——segment_starts 逐个记录已落盘追加段的起时刻，
            # 重试同一段（同 t2）不再重复追加消息块，也不重置 status / 不重跑 FTS。
            if existing.get("started_at") != started_at:
                logger.info(
                    "append_l0 分段幂等命中：session=%s started_at=%s file=%s 已落盘，跳过追加",
                    session_key, started_at, existing["file_id"],
                )
            return {
                "file_id": existing["file_id"],
                "path": existing["path"],
                "status": existing["status"],
                "idempotent": True,
            }

        # D-19 捕获过滤（纯规则零 LLM）：think 块 / 心跳 / 空消息 / 报错回灌。
        # 跨 append 的报错去重要先读既有 L0 拿已出现签名；只在本次含报错 tool
        # 回执时才读盘，普通追加零额外 I/O。
        prior_sigs: set[str] = set()
        if existing and capture_filter.has_error_tool_message(msg_dicts):
            st_prior = existing.get("source_type") or source_type
            try:
                prev = raw_store.parse_file(existing["file_id"], source_type=st_prior)
                prior_sigs = capture_filter.collect_error_signatures(prev.messages)
            except Exception as e:  # noqa: BLE001 —— 历史文件坏不阻塞本次捕获
                logger.debug("捕获过滤：读既有 L0 失败，跳过跨段报错去重: %s", e)
        msg_dicts, fstats = capture_filter.filter_capture_messages(
            msg_dicts, keep_think=keep_think, prior_error_signatures=prior_sigs,
        )
        if fstats["dropped"]:
            logger.info(
                "捕获过滤(D-19): think 剥离 %d / 心跳 %d / 空消息 %d / 报错回灌 %d，保留 %d 条",
                fstats["think_stripped"], fstats["heartbeat_dropped"],
                fstats["empty_dropped"], fstats["error_echo_dropped"], fstats["kept"],
            )
        if not msg_dicts:
            # 全部被过滤：不建空 L0 文件（空块会让 L2 白跑/报错）；已有文件则原样返回。
            if existing:
                return {
                    "file_id": existing["file_id"],
                    "path": existing["path"],
                    "status": existing["status"],
                    "filtered": True,
                    "dropped": fstats["dropped"],
                }
            return {
                "file_id": None,
                "path": None,
                "status": "filtered",
                "filtered": True,
                "dropped": fstats["dropped"],
            }

        if existing:
            # 同 session_key 不同 started_at → 追加
            file_id = existing["file_id"]
            st = existing.get("source_type") or source_type
            try:
                raw_store.append_messages(file_id, msg_dicts, source_type=st)
            except FileNotFoundError as e:
                raise FileNotFoundError(f"raw 文件丢失: {e}") from e
            # 重置 status=new 触发重新提炼增量段；更新文件哈希（内容已变）
            size = raw_store.file_size(file_id, source_type=st)
            new_hash = _file_content_hash(file_id, st)
            session_dao.mark_status(
                session_conn, file_id, status="new",
                ended_at=ended_at, size=size,
            )
            session_dao.update_content_hash(session_conn, file_id, new_hash)
            _index_raw_fts_best_effort(session_conn, file_id, st)
            # T-459：本段全部副作用（写盘/status/哈希/FTS）完成后才登记段起时刻——
            # 「已登记」= 本段确已完整处理；崩溃窗口内重试最多重复一次追加（可见、
            # 可清理），不会出现「已登记但 status 未刷新」的静默漏提炼。
            session_dao.append_segment_start(session_conn, file_id, started_at)
            _maybe_refine_on_append(cfg, mem_conn, session_conn, file_id,
                                    new_messages=len(msg_dicts))
            return {
                "file_id": file_id,
                "path": existing["path"],
                "status": "new",
                "appended": True,
            }

        # 新文件
        file_id = str(uuid.uuid4())
        raw_store.write_new_file(
            file_id=file_id,
            session_key=session_key,
            started_at=started_at,
            agent_id=agent_id,
            source_type=source_type,
            first_messages=msg_dicts,
            metadata=metadata,
        )
        rel_path = raw_store.relative_path(file_id, source_type=source_type)
        size = raw_store.file_size(file_id, source_type=source_type)
        try:
            session_dao.insert_raw_file(
                session_conn,
                file_id=file_id,
                path=rel_path,
                session_key=session_key,
                started_at=started_at,
                agent_id=agent_id,
                agent_model=agent_model,
                ended_at=ended_at,
                status="new",
                size=size,
                content_hash=_file_content_hash(file_id, source_type),
            )
        except sqlite3.IntegrityError:
            # F-4 跨进程兜底：唯一索引冲突 → 回读既有行返回幂等结果。
            # （本次已写入的 raw 文件成为孤儿副本——不删，仅告警，保留排查线索。）
            row = session_dao.get_raw_file_by_session_started(session_conn, session_key, started_at)
            if row is not None:
                logger.warning(
                    "append_l0 唯一约束冲突（跨进程并发）→ 回读既有文件: session=%s started_at=%s file=%s",
                    session_key, started_at, row["file_id"],
                )
                return {
                    "file_id": row["file_id"],
                    "path": row["path"],
                    "status": row["status"],
                    "idempotent": True,
                }
            raise
        _index_raw_fts_best_effort(session_conn, file_id, source_type)
        _maybe_refine_on_append(cfg, mem_conn, session_conn, file_id,
                                new_messages=len(msg_dicts))
        return {
            "file_id": file_id,
            "path": rel_path,
            "status": "new",
        }


def _index_raw_fts_best_effort(
    session_conn: sqlite3.Connection, file_id: str, source_type: str
) -> None:
    """raw 正文 FTS 单文件增量索引（T-207 ①，best-effort 不炸 append 主流程）。"""
    try:
        from sgme.data.search import raw_fts as raw_fts_mod
        from sgme.raw import store as raw_store

        raw_fts_mod.index_raw_file(
            session_conn, raw_store.file_path(file_id, source_type=source_type)
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("raw_fts 增量索引跳过 file=%s: %s", file_id, e)


def _file_content_hash(file_id: str, source_type: str = "session") -> str:
    """计算 raw 文件内容 SHA-256（§9.1 Dedup：内容哈希对比识别未变）。"""
    import hashlib

    from sgme.raw import store as raw_store

    path = raw_store.file_path(file_id, source_type=source_type)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _maybe_refine_on_append(
    cfg: dict,
    mem_conn: sqlite3.Connection,
    session_conn: sqlite3.Connection,
    file_id: str,
    new_messages: int = 0,
) -> None:
    """文件到达联动：配置 refine_on_append 开启时，append 后后台触发该文件提炼。

    默认关闭（高频写入场景每轮提炼浪费）；低频场景（如会话级写入）可开启。
    提炼走后台线程（async_refine_worker 语义），立即返回不阻塞 append。

    连接隔离（T-222，2026-09-30 深度审查 P0-1）：此前线程内 refine_one 直接用
    宿主连接（与 append 请求线程、其他提炼线程同连接交错显式事务 → 丢记忆）。
    现改为——本函数（append 调用线程内）先从宿主连接推导 data_dir，后台线程内
    ``init_databases(data_dir)`` 自建独立连接，退出关闭。
    """
    import threading

    refine_cfg = cfg.get("refine", {}) or {}
    # 提炼总闸（2026-11-14）：暂停期连线程都不起。
    if refine_cfg.get("paused", False):
        logger.info("append 联动跳过：提炼已暂停（refine.paused=true，file=%s）", file_id)
        return
    if not refine_cfg.get("refine_on_append", False):
        return

    # D-80（2026-11-06）去抖：窗口内同文件只触发一次；增量不足阈值交给 batch_scan。
    # 实测代价：ratio=0 时每次触发都要把整份未提交增量重提（36 块 × 23 轮 = 835 次调用）。
    try:
        debounce_s = float(refine_cfg.get("append_debounce_s", 300) or 0)
    except (TypeError, ValueError):
        debounce_s = 300.0
    try:
        min_messages = int(refine_cfg.get("append_min_new_messages", 20) or 0)
    except (TypeError, ValueError):
        min_messages = 20
    if min_messages > 0 and 0 < int(new_messages or 0) < min_messages:
        logger.info(
            "append 联动跳过：file=%s 本次 %d 条消息 < 阈值 %d，留给 batch_scan",
            file_id, int(new_messages or 0), min_messages,
        )
        return
    now = time.monotonic()
    last_at = _APPEND_REFINE_LAST.get(file_id)
    if debounce_s > 0 and last_at is not None and (now - last_at) < debounce_s:
        logger.info(
            "append 联动去抖：file=%s 距上次 %.0fs（窗口 %.0fs），跳过（交给 batch_scan）",
            file_id, now - last_at, debounce_s,
        )
        return
    _APPEND_REFINE_LAST[file_id] = now

    from sgme.data import db as db_mod

    # 宿主连接推导 data_dir（内存库 → None，线程内回落 config.DATA_DIR）
    data_dir = db_mod.resolve_data_dir(session_conn) or db_mod.resolve_data_dir(mem_conn)

    def _run() -> None:
        # T-458（2026-12-02）：append 联动与 batch_scan / dream 共用同一把提炼锁。
        # L3 store 是「全池 SELECT 查重 → INSERT」两步，不持锁与批扫并发时，两边
        # 都查不到对方即将写入的行、各插一条同内容 → 并发查重失效。锁被占用即
        # 跳过本轮（文件保持 status='new'，batch_scan 兜底重扫，不丢数据）；非阻塞
        # 取锁，绝不排队拖住 append 调用线程。
        from sgme.engine import dream as dream_mod

        if not dream_mod.RUN_LOCK.acquire(blocking=False):
            logger.info(
                "append 联动提炼跳过：提炼锁被占用（batch_scan/dream 执行中，file=%s）",
                file_id,
            )
            return
        t_mem: sqlite3.Connection | None = None
        t_session: sqlite3.Connection | None = None
        try:
            t_mem, t_session, _ = db_mod.init_databases(data_dir)
            # 提炼总闸（2026-11-14）：线程已起但配置在期间被暂停 → 直接退出
            # （cfg 是共享字典，热生效；这里复查一次防竞态）。
            if refine_mod.is_paused(cfg):
                logger.info("append 联动提炼退出：提炼已暂停（file=%s）", file_id)
                return
            # 首链熔断（2026-11-05）：熔断期内跳过联动提炼，避免降级烧付费模型。
            from sgme.llm import chain as llm_chain
            if llm_chain.is_primary_open("refinement"):
                logger.warning("append 联动提炼跳过：首链熔断中（file=%s）", file_id)
                return
            result, _ = refine_one(file_id, t_mem, t_session, cfg)
            logger.info("append 联动提炼 file=%s status=%s", file_id, result.status)
        except Exception as e:
            logger.warning("append 联动提炼异常: %s", e)
        finally:
            # T-458：先放提炼锁，再关线程内自建连接
            dream_mod.RUN_LOCK.release()
            for conn in (t_mem, t_session):
                if conn is not None:
                    try:
                        db_mod.close(conn)
                    except Exception:
                        pass

    threading.Thread(target=_run, daemon=True).start()
