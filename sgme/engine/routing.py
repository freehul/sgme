"""engine/routing.py：三平面分流分发（v0.3 S2，2026-11-14）。

定位
----
L1.5 落库之后、下游消费之前的**旁路分发**：把已经落了 memories 的记忆按 route
送去各自该去的地方，而不是让它们停在记忆池里等人工捞。

为什么是「落库后」而不是「落库前」
----------------------------------
v0.2 §11.2 定下的顺序是「先分流落库 → 成功 → 才允许 memory 不写」。落地时发现
这个顺序在实现上必须倒过来走一步：

- `skill_candidates.memory_id` 是**指向 memories 表的外键式幂等锚**（UNIQUE）——
  记忆不先落库就没有 memory_id 可挂；
- 分发失败时要有退路：记忆还在 memories 里，随时可以重试；先拦截再分发则一旦
  分发失败就两头空。

所以真实顺序是：**先落 memories（带 route 标记）→ 旁路分发 → 分发成功才允许归档**。
本模块只做中间那一步；归档（`lifecycle='archived'`）留给存量治理批次（S7），
且必须 dry-run 先行——分发通道和生产可见性是两件事，不能一步到位。

当前范围（灰度）
----------------
- `route=skill_candidate` → `skill_candidates` 候选池（复用 operations 层已验证的
  幂等/去重/置信度逻辑）。**不写 `memory_pages` 互链**（T6，2026-11-15）：候选名
  是 `exp-` 占位名，技能没落成时互链就是悬空引用——互链改由
  ``review_skill_candidate`` promote 成功后补写（ref_id=最终技能名）；
- `route=wiki_candidate` → **wiki_pages 草稿**（T2，2026-11-14：status='draft'、
  检索天然排除、人工 promote 转正）+ `memory_pages` 互链；
- 总开关 `refine.routing_enabled` **默认关**。

失败语义
--------
整条链路是旁路：任何异常只记日志 + 返回统计，**绝不回滚已落库的记忆**，
也绝不抛出打断提炼主流程（记忆已经安全落库，分发是「让它更好找」，不是「让它存在」）。
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Any

from sgme.data.enum_alias import route_effective

logger = logging.getLogger("sgme.engine.routing")

#: 本轮处理的路由（T2 接通 wiki_candidate：落 wiki_pages 草稿 + memory_pages 互链）
#: ⚠️ 2.1（D-36，WP3）：``skill_candidate`` 分支只为**存量 7,220 条排空**保留——
#: 2.1 起 L2 不再产 skill_candidate（整改 §七-A1），存量排空完成后删除此分支。
_HANDLED_ROUTES = ("skill_candidate", "wiki_candidate")

#: 2.1 新 route 值：``skill`` = 方法归属 → **提名指针**（D-36：不建候选、不落记忆池、
#: 不改记忆 route）；指针落在 memory.db ``skill_nominations``（WP1 建表）。
SKILL_NOMINATION_ROUTE = "skill"

#: 分流置信度阈值（v0.3 §4）：低于此值不进候选池，改进 inbox 等人工裁决
LOW_CONFIDENCE = 0.6


def is_enabled(cfg: dict) -> bool:
    """refine.routing_enabled（灰度开关，默认关）。"""
    section = (cfg or {}).get("refine")
    if not isinstance(section, dict):
        return False
    return bool(section.get("routing_enabled", False))


def _open_skills_conn(mem_conn: sqlite3.Connection) -> sqlite3.Connection | None:
    """按 memory.db 推导 data_dir 后自建 skills.db 连接（失败返回 None）。

    不自建会污染调用方连接：persist_memories 的五个调用方（同步/异步/补跑）
    都只持有 mem_conn，为分流改签名会波及全部落库路径。连接隔离照
    batch_scan / dream 的既有先例：用 resolve_data_dir 推导 + 用完即关。
    """
    try:
        from sgme.data import db as db_mod

        data_dir = db_mod.resolve_data_dir(mem_conn)
        return db_mod.connect_skills(data_dir)
    except Exception as e:  # noqa: BLE001——技能库不可用不该影响记忆落库
        logger.warning("分流跳过：skills.db 连接失败（%s）", e)
        return None


def _open_wiki_conn(mem_conn: sqlite3.Connection) -> sqlite3.Connection | None:
    """T2：按 memory.db 推导 data_dir 后自建 wiki.db 连接（失败返回 None）。

    照 _open_skills_conn 同款（resolve_data_dir 推导 + 用完即关），原因相同：
    persist_memories 的调用方只持有 mem_conn，为分流改签名会波及全部落库路径。
    """
    try:
        from sgme.data import db as db_mod

        data_dir = db_mod.resolve_data_dir(mem_conn)
        return db_mod.connect_wiki(data_dir)
    except Exception as e:  # noqa: BLE001——wiki 库不可用不该影响记忆落库
        logger.warning("分流跳过：wiki.db 连接失败（%s）", e)
        return None


# ---------- decide_route 影子接线（2.1，方案 §12.4-1 过渡阶段） ----------


def _shadow_item(memory: dict[str, Any]) -> dict[str, Any]:
    """把一条记忆行归一成 ``route_rules.decide_route`` 期望的 item 字典。

    键口径与 route_rules 模块 docstring 对齐（全部可选，缺失按兜底判据走）：
    ``content`` 正文；``type_axis``/``type`` 双轴类型（记忆行存的是 memory_type，
    归一交给 decide_route 内部的 _TYPE_ALIASES）；``scope`` 绑情境；
    ``tags``/``dimensions`` 标签（记忆行的维度 id 列表即 tags 口径）；
    ``speaker`` 说话方（Q3 助手科普判定，记忆行一般没有，缺省不影响）。
    """
    return {
        "content": memory.get("content"),
        "type_axis": memory.get("type_axis"),
        "type": memory.get("type") or memory.get("memory_type"),
        "memory_type": memory.get("memory_type"),
        "scope": memory.get("scope"),
        "tags": memory.get("dimension_ids") or memory.get("tags") or [],
        "speaker": memory.get("speaker"),
        # T-472：软遗忘信号要在 shadow 对比里同样生效（否则规则层判 discard、
        # 实际 route=memory 的差异会被误记成规则误判）。forget 字典不在库里，
        # 落库行靠 forget_topic/forget_kind 两列回溯。
        "forget_topic": memory.get("forget_topic"),
        "forget_kind": memory.get("forget_kind"),
    }


def _shadow_compare(
    memories: list[dict[str, Any]],
    stats: dict[str, Any],
    file_id: str | None,
) -> None:
    """decide_route 影子对比（方案 §12.4-1「规则先行 + LLM 兜底」过渡阶段）。

    对每条待派发记忆跑零 LLM 规则判定 ``decide_route(item)``，与实际 route
    （经 ``route_effective`` 归一到 2.1 六值）对比，**只记日志与计数**：

    - 绝不改写路由、不入队 PENDING_ROUTE（shadow 语义：观察期积累不一致率，
      v027 激活后再切强制——届时把对比分支移除即可，判定入口不变）；
    - **v027 激活前置条件 = shadow 不一致率 <10% 连续 3 天**（方案 §12.4-1
      观察期口径）；未达标前规则判定只做旁路观察；
    - 统计落点：stats 加 ``shadow_total / shadow_agree / shadow_mismatch``；
      mismatch 明细 logger.debug 一条（含 memory_id / llm_route / rule_route /
      rule_reason），观察期不打 INFO 防日志洪泛；
    - **绝不抛错**：导入失败、单条判定异常一律吞掉并 debug 日志——影子计算
      是旁路中的旁路，任何异常都不许影响分发主流程。
    """
    try:
        from sgme.engine.route_rules import decide_route
    except Exception as e:  # noqa: BLE001——影子模块不可用只降级为不观察
        logger.debug("shadow 跳过：route_rules 导入失败 file=%s: %s", file_id, e)
        return
    for memory in memories:
        if not isinstance(memory, dict):
            continue
        memory_id = memory.get("memory_id")
        try:
            rule_route, rule_reason, _conf = decide_route(_shadow_item(memory))
            llm_route = route_effective(memory.get("route"))
            stats["shadow_total"] += 1
            if rule_route == llm_route:
                stats["shadow_agree"] += 1
            else:
                stats["shadow_mismatch"] += 1
                logger.debug(
                    "shadow 不一致 file=%s memory_id=%s llm_route=%s "
                    "rule_route=%s rule_reason=%s",
                    file_id, memory_id, llm_route, rule_route, rule_reason,
                )
        except Exception as e:  # noqa: BLE001——单条异常吞掉，其余继续观察
            logger.debug("shadow 计算失败（跳过该条）memory_id=%s: %s", memory_id, e)


def dispatch_after_persist(
    memories: list[dict[str, Any]],
    mem_conn: sqlite3.Connection,
    cfg: dict,
    *,
    file_id: str | None = None,
) -> dict[str, Any]:
    """落库后按 route 分发（旁路，绝不抛出）。

    Args:
        memories: 已落库、**带 memory_id** 的记忆列表（persist_memories 的
            refine_result.memories）。
        mem_conn: memory.db 连接。
        cfg: 运行时配置（读 refine.routing_enabled）。
        file_id: 来源文件（仅日志/统计用）。

    Returns:
        `{enabled, candidates, adopted, duplicates, linked, skipped, errors,
        inbox, wiki_written, nominations, nomination_duplicates,
        shadow_total, shadow_agree, shadow_mismatch}`

    2.1 影子接线（方案 §12.4-1）：``_shadow_compare`` 在开关判定**之前**跑——
    观察期不依赖 ``refine.routing_enabled``（规则判定要积累不一致率样本，
    分发灰度关着也得观察）。v027 激活前置条件 = shadow 不一致率 <10% 连续
    3 天；届时移除对比分支即切强制，路由行为契约不变。
    """
    stats: dict[str, Any] = {
        "enabled": False,
        "candidates": 0,
        "adopted": 0,
        "duplicates": 0,
        "linked": 0,
        "skipped": 0,
        "errors": 0,
        "inbox": 0,
        # T2（三缺口补齐 2026-11-14）：wiki 草稿写入数（含幂等更新）
        "wiki_written": 0,
        # 2.1 D-36（WP3）：route=skill 的提名指针写入数 / 幂等命中数
        "nominations": 0,
        "nomination_duplicates": 0,
        # 2.1（方案 §12.4-1）：decide_route 影子观察计数（只统计，不改路由）
        "shadow_total": 0,
        "shadow_agree": 0,
        "shadow_mismatch": 0,
    }
    # 影子对比先于灰度开关：观察期采样与 routing_enabled 无关（见 docstring）
    if memories:
        _shadow_compare(memories, stats, file_id)
    if not memories or not is_enabled(cfg):
        return stats
    stats["enabled"] = True

    # targets 保持 2.0 口径（skill_candidate / wiki_candidate）——``candidates``
    # 统计含义不变（存量排空后随 _HANDLED_ROUTES 一并删除）；
    # 2.1 D-36：route=skill 的提名指针单独收集（见 nomination_targets）。
    # 2.1 目标收缩（D-98，2026-12-09）：convention 已改落 memory、procedural 改判空，
    # route=constraint / route=skill 新产出不会再有——此处对它们不做特殊派发，
    # 仅为存量行兼容（存量排空后随 _HANDLED_ROUTES 一并删）。
    targets = [
        m for m in memories
        if isinstance(m, dict) and m.get("route") in _HANDLED_ROUTES and m.get("memory_id")
    ]
    nomination_pool = [
        m for m in memories
        if isinstance(m, dict)
        and m.get("route") == SKILL_NOMINATION_ROUTE and m.get("memory_id")
    ]
    stats["candidates"] = len(targets)
    if not targets and not nomination_pool:
        return stats

    # v0.3 §4 兜底矩阵：置信度不足 → 进 inbox 等人工裁决，绝不静默丢。
    # 缺 route_confidence（v023 及更早）按高置信处理——见 LOW_CONFIDENCE 注释。
    # 公共前置：对 skills / wiki / 提名指针三条分支同样生效（T2：低置信不进 wiki 草稿）。
    pending: list[dict[str, Any]] = []
    for memory in [*targets, *nomination_pool]:
        memory_id = memory["memory_id"]
        conf = memory.get("route_confidence")
        if conf is not None:
            try:
                low = float(conf) < LOW_CONFIDENCE
            except (TypeError, ValueError):
                low = False
            if low:
                try:
                    from sgme.data import routing_inbox_dao

                    routing_inbox_dao.create(
                        mem_conn,
                        source_ref=memory_id,
                        source_type="memory",
                        content=str(memory.get("content") or ""),
                        route_guess=memory.get("route"),
                        confidence=float(conf),
                        reason=memory.get("route_reason"),
                    )
                    stats["inbox"] += 1
                except Exception as e:  # noqa: BLE001
                    stats["errors"] += 1
                    logger.warning("低置信入 inbox 失败 memory=%s: %s", memory_id, e)
                continue
        pending.append(memory)

    # 按 route 分组，各分支独立（连接失败只 skip 本组，互不拖累）
    # ⚠️ skill_candidate 分支为存量排空保留（整改 §七-A 注），排空后删除。
    skill_targets = [m for m in pending if m.get("route") == "skill_candidate"]
    wiki_targets = [m for m in pending if m.get("route") == "wiki_candidate"]
    # 2.1 D-36（WP3）：route=skill → 提名指针（不建候选、不落记忆池）
    nomination_targets = [m for m in pending if m.get("route") == SKILL_NOMINATION_ROUTE]
    if skill_targets:
        _dispatch_skill_targets(skill_targets, mem_conn, stats, file_id)
    if wiki_targets:
        _dispatch_wiki_targets(wiki_targets, mem_conn, stats, file_id)
    if nomination_targets:
        _dispatch_skill_nominations(nomination_targets, mem_conn, stats, file_id)
    return stats


def _dispatch_skill_nominations(
    targets: list[dict[str, Any]],
    mem_conn: sqlite3.Connection,
    stats: dict[str, Any],
    file_id: str | None,
) -> None:
    """2.1 D-36（WP3）：route=skill → 提名指针（skill_nominations），**不建候选**。

    指针字段：source_ref=记忆 source_ref（缺省回退 memory_id）、chunk_id、
    content_hash=正文 sha256、content_excerpt=正文前 400 字符（adopt 句子重合
    校验的比对基准）。**不写 skill_candidates、不改记忆 route**——记忆行保持
    route=skill 原样（指针不占记忆池、不进 person_ratio、不参与注入）。

    技能正文由调用端凭 nomination_id adopt（整改 §七-A5），30 天未采纳由
    ``skill_nomination_dao.expire_older_than`` 清理。旁路语义与 skills/wiki 分支
    一致：单条失败计 errors，绝不影响已落库记忆。
    """
    try:
        from sgme.data import skill_nomination_dao

        for memory in targets:
            memory_id = memory["memory_id"]
            try:
                content = str(memory.get("content") or "")
                if not content.strip():
                    # 无正文就没有可比对/可采纳的依据——指针毫无意义，按异常计
                    raise ValueError("记忆正文为空，无法写提名指针")
                source_ref = str(memory.get("source_ref") or memory_id)
                content_hash = skill_nomination_dao.normalize_content_hash(content)
                if skill_nomination_dao.find_pending_by_source(
                    mem_conn, source_ref, content_hash
                ) is not None:
                    stats["nomination_duplicates"] += 1
                    continue
                skill_nomination_dao.create(
                    mem_conn,
                    source_ref=source_ref,
                    chunk_id=str(memory.get("chunk_id") or "") or None,
                    content_hash=content_hash,
                    content_excerpt=content[: skill_nomination_dao.EXCERPT_CHARS],
                )
                stats["nominations"] += 1
            except Exception as e:  # noqa: BLE001——单条失败不影响其余
                stats["errors"] += 1
                logger.warning(
                    "提名指针写入失败 file=%s memory=%s: %s", file_id, memory_id, e,
                )
        if stats["nominations"] or stats["errors"]:
            logger.info(
                "三平面分流（提名指针）file=%s：指针 %d / 幂等跳过 %d / 失败 %d",
                file_id, stats["nominations"], stats["nomination_duplicates"],
                stats["errors"],
            )
    except Exception as e:  # noqa: BLE001——分流整体是旁路
        logger.warning("提名指针分派整体失败（不影响已落库记忆）file=%s: %s", file_id, e)
        stats["errors"] += 1


def _dispatch_skill_targets(
    targets: list[dict[str, Any]],
    mem_conn: sqlite3.Connection,
    stats: dict[str, Any],
    file_id: str | None,
) -> None:
    """skill_candidate → skill_candidates 候选池（原 S2 逻辑，拆出与 wiki 分支并列）。

    ⚠️ 2.1（整改 §七-A）：本分支只为**存量 route=skill_candidate 排空**保留；
    2.1 新数据的 skill 归属走 `_dispatch_skill_nominations`（D-36 提名指针）。
    存量排空后删除本分支及 `_HANDLED_ROUTES` 中的 skill_candidate。
    """
    skills_conn = _open_skills_conn(mem_conn)
    if skills_conn is None:
        stats["skipped"] += len(targets)
        return
    try:
        from sgme.operations import skill_candidates as sc_ops

        for memory in targets:
            memory_id = memory["memory_id"]
            try:
                # 复用运维侧已验证的口径：幂等（memory_id UNIQUE）+ 正文指纹去重 +
                # 高置信直接 accepted、其余 pending。commit=False 由本函数按批提交。
                res = sc_ops.adopt_skill_candidate(
                    mem_conn, skills_conn, memory_id, dedupe=True, commit=False,
                )
                if not res.ok:
                    stats["errors"] += 1
                    logger.warning(
                        "分流失败（转候选池）file=%s memory=%s: %s",
                        file_id, memory_id, res.message,
                    )
                    continue
                data = res.data or {}
                if data.get("created"):
                    stats["adopted"] += 1
                else:
                    stats["duplicates"] += 1
                # T6（2026-11-15）：不再写 skill 类目互链——此时 name 还是 exp- 占位名，
                # 技能没落成时互链就是悬空引用；互链改由 promote 成功后补写。
            except Exception as e:  # noqa: BLE001——单条失败不影响其余
                stats["errors"] += 1
                logger.warning(
                    "分流异常 file=%s memory=%s: %s", file_id, memory_id, e,
                )
        try:
            skills_conn.commit()
        except Exception:  # noqa: BLE001
            pass
        if stats["adopted"] or stats["errors"]:
            logger.info(
                "三平面分流 file=%s：候选 %d / 新入池 %d / 重复 %d / 失败 %d",
                file_id, stats["candidates"], stats["adopted"],
                stats["duplicates"], stats["errors"],
            )
    except Exception as e:  # noqa: BLE001——分流整体是旁路
        logger.warning("三平面分流整体失败（不影响已落库记忆）file=%s: %s", file_id, e)
        stats["errors"] += 1
    finally:
        try:
            from sgme.data import db as db_mod

            db_mod.close(skills_conn)
        except Exception:  # noqa: BLE001
            pass


def _dispatch_wiki_targets(
    targets: list[dict[str, Any]],
    mem_conn: sqlite3.Connection,
    stats: dict[str, Any],
    file_id: str | None,
) -> None:
    """T2（三缺口补齐 2026-11-14）：wiki_candidate → wiki_pages 草稿 + memory_pages 互链。

    接收端前提（v0.3 S4 已就绪）：wiki_pages.status='draft'、检索侧 search_wiki_fts
    的 FTS/LIKE 两条路都只认 active（草稿天然不进检索）、promote_page 人工转正。
    page_id 确定性生成（``refine-{memory_id}``）：insert_page 按 page_id 幂等更新，
    同一条记忆重跑命中同一页，不产生第二页。

    旁路语义与 skills 分支一致：单条失败计 errors、连接失败整组计 skipped，
    绝不影响已落库记忆。
    """
    wiki_conn = _open_wiki_conn(mem_conn)
    if wiki_conn is None:
        stats["skipped"] += len(targets)
        return
    try:
        from sgme import wiki_classify
        from sgme.data import memory_dao, wiki_dao
        from sgme.wiki import fts as wiki_fts

        try:
            # 照 operations.wiki 先例：FTS 虚拟表/触发器先幂等就位，插入即索引
            # （草稿行也会进 FTS 表，但查询侧写死 status='active'，不影响检索口径）。
            wiki_fts.init_wiki_fts(wiki_conn)
        except Exception as e:  # noqa: BLE001——索引就位失败不拦写入
            logger.warning("分流 wiki：init_wiki_fts 失败（写入继续）file=%s: %s", file_id, e)

        for memory in targets:
            memory_id = memory["memory_id"]
            try:
                content = str(memory.get("content") or "")
                page_id = f"refine-{memory_id}"
                # 标题：正文首行 ≤30 字（headline 同口径），空回退 page_id；
                # 草稿不进检索，转正评审时人工可改，此处只求可辨认。
                title = wiki_classify.headline(content, page_id) or page_id
                wiki_dao.insert_page(
                    wiki_conn, page_id,
                    title=title,
                    content=content,
                    source_type="refine",
                    status="draft",
                    page_type="topic",
                    description=content[:60],
                    updated_by=f"agent_{memory.get('agent_tag') or 'unknown'}",
                )
                stats["wiki_written"] += 1
                # 互链：这条记忆的详情在该 wiki 页（与 skills 分支同款）
                stats["linked"] += memory_dao.link_memory_pages(
                    mem_conn, memory_id,
                    [{"kind": "wiki", "ref_id": page_id}],
                    relation="derived_from",
                )
            except Exception as e:  # noqa: BLE001——单条失败不影响其余
                stats["errors"] += 1
                logger.warning(
                    "分流异常（wiki 草稿）file=%s memory=%s: %s", file_id, memory_id, e,
                )
        try:
            wiki_conn.commit()
        except Exception:  # noqa: BLE001
            pass
        if stats["wiki_written"] or stats["errors"]:
            logger.info(
                "三平面分流 wiki file=%s：候选 %d / 草稿写入 %d / 互链 %d / 失败 %d",
                file_id, len(targets), stats["wiki_written"], stats["linked"], stats["errors"],
            )
    except Exception as e:  # noqa: BLE001——分流整体是旁路
        logger.warning("三平面分流 wiki 整体失败（不影响已落库记忆）file=%s: %s", file_id, e)
        stats["errors"] += 1
    finally:
        try:
            from sgme.data import db as db_mod

            db_mod.close(wiki_conn)
        except Exception:  # noqa: BLE001
            pass
