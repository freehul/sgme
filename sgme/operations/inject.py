"""operations/inject.py：记忆注入操作（v0.7 §7 operations 层样板模块之一）。

承接入口：
- HTTP ``POST /v1/inject``（routes_memory.inject_memories，Agent Key）
- MCP ``inject`` 工具（mcp_server.inject）

2.1 注入分层（方案 V2.2 §7.0-7.3，WP5a；D21-31 收口）
--------------------------------------------------
``inject()`` 只收 ``profile``（**不再有 mode**）：值域是 I1/I2/I3 的层组合，
缺省 ``"i1i2i3"``（三层全开）。单层 ``"i1"`` / ``"i2"`` / ``"i3"`` 与任意
非空组合（如 ``"i1i2"``）均受支持，输出恒按 I1→I2→I3 规范序。

- **I1 常驻**（``engine/i1_gen.generate_i1``，零 LLM + LRU 缓存）：**先扣预算、
  不可截尾**（G-P4——按需检索永远不能把 I1 挤出预算）；
- **I2 信号**：focus 维度取 ``updated_at ≥ now - memory.inject.i2_focus_days``、
  status 维度取 ``i2_status_days`` 内（窗口基准 COALESCE(ttl_renewed_at,
  updated_at)，与 TTL 起算列对齐，G-S2）；候选先过 **4 模板维度白名单并集**
  （D21-31：模板只做白名单，不再决定注入内容）；
- **I3 按需**：``custom_filter``（调用方显式传）结果，剩余预算 RRF/优先级序截尾。
- 预算：总预算沿用既有 ``max_tokens`` 机制；I1 软上限
  ``memory.inject.i1_budget_tokens``（缺省 300，超出如实记
  ``stats.i1_over_budget``，不硬裁）。
- **route 过滤（§7.3 C-4）**：I2/I3 查询同样只取
  ``route_effective(route)=='memory'``（含 2.0 别名 skill_candidate/
  wiki_candidate 排除）。
- role 缺失（无 active 角色）：I1 不含角色基线行，``stats["role_missing"]=true``
  （N-7）；``role_id`` 形参显式传入优先，否则回落 active_role 运行数据。
- stats 输出 ``profile`` / ``layers`` / ``i1_tokens`` /
  ``budget_left_after_i1`` / ``i2_count`` / ``i3_count`` / ``i3_deduped`` /
  ``i1_cache_key`` / ``role_missing``。**不再输出 ``mode``**（D21-31）。
- **跨段去重（QA 建议：I3 让位 I2）**：I2/I3 装填后按 ``memory_id``（无则
  归一化正文首句/前 40 字）跨段去重，I2 先扣预算故优先级高，撞键的 I3 条目
  剔除并记 ``stats.i3_deduped``；I1 短句摘要不参与。

D-79 接线（2026-11-05，审计 P1）：
- **core 记忆卡每次必注、排最前**（复用 ``profile.core_cards.build_core_block``，
  与旧路径同一构建/记账口径；空卡不渲染）；core 永不裁，预算上先于 I1 扣除；
- **D-70 记忆回指**（``_attach_last_mentions``）与 **D-48 性格参考**
  （``_attach_persona_block``）附加块；D-52 锚点块按 read_mode 服务；
  D-72 冷场修复块（history 传入时）；
- **D-49 预算收口**（``_finalize_layered_budget``）：persona 超限先整块丢弃，
  core/I1 永不裁，``budget_*`` 字段同名同义。**不直接复用**
  ``profile.inject.apply_inject_budget``——它会把带 kind 的 i1/i2/i3 块当
  section 裁（I1 被裁即违反 G-P4），差异见该 helper docstring。

异常翻译：
- 未知/被移除的 profile（含旧模板名 daily/coding/work/full）→
  ``fail(ERR_INVALID_ARGS, "未知的注入 profile: ...")``
- custom_filter 缺 dimensions / 含未注册维度 id → ``ERR_INVALID_ARGS``
- 其余意外异常（DAO/拼装层）→ ``fail(ERR_INTERNAL, ...)``

依赖：只调 profile.template / profile.core_cards / data.memory_dao（全部只读；
engine 中仅纯函数 i1_gen / conversation_state）。副作用：不调 LLM、不发信号；
唯一写操作是统计类（均 best-effort 全静默，失败不影响注入）——既有
``memory_stats.record_inject`` + T-252 记忆调用统计 ``memory_usage_daily``
（source='inject'，A2 政策放宽仅限本表，2026-10-10 用户批）。
"""
from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from sgme.data import memory_dao
from sgme.data import search as search_data
from sgme.data.enum_alias import route_effective
from sgme.engine import conversation_state, i1_gen
from sgme.operations.errors import ERR_INTERNAL, ERR_INVALID_ARGS, OperationResult
from sgme.operations.memory_usage import record_memory_usage
from sgme.profile import core_cards as core_cards_mod
from sgme.profile import template as template_mod

# 2.1 注入 profile：I1/I2/I3 层组合（D21-31：mode 已从契约移除）
LAYER_ORDER: tuple[str, ...] = ("i1", "i2", "i3")
DEFAULT_INJECT_PROFILE = "".join(LAYER_ORDER)

# 兼容既有导入名（默认三层组合）；新代码一律用 DEFAULT_INJECT_PROFILE。
I1I2I3_PROFILE = DEFAULT_INJECT_PROFILE

# I2 单维度候选上限（无预算时也封顶，防 focus/status 洪泛占满注入）
I2_SEGMENT_LIMIT = 10

# I2/I3 块标题（调用方/测试据此识别三段块）
I2_BLOCK_TITLE = "近期信号（I2）"
I3_BLOCK_TITLE = "按需检索（I3）"

logger = logging.getLogger("sgme.operations.inject")


def parse_inject_profile(profile: str | None) -> tuple[str, ...]:
    """解析 profile 为规范序层元组（i1→i2→i3）。

    - ``None`` → 默认三层（``i1i2i3``）；
    - 合法值 = 任意非空层组合（``i1`` / ``i2`` / ``i3`` / ``i1i2`` / ...）；
    - 旧模板名（daily/coding/work/full）、未知段、重复段一律 ValueError，
      由 ``inject()`` 翻译成 ERR_INVALID_ARGS（报错自解释）。
    """
    if profile is None:
        return LAYER_ORDER
    raw = str(profile).strip().lower()
    if not raw:
        raise ValueError("未知的注入 profile: （空值；可用: i1 / i2 / i3 及组合 i1i2i3）")
    seen: set[str] = set()
    idx = 0
    while idx < len(raw):
        token = raw[idx: idx + 2]
        if token not in LAYER_ORDER:
            raise ValueError(
                f"未知的注入 profile: {profile}（可用: i1 / i2 / i3 及组合 i1i2i3）"
            )
        if token in seen:
            raise ValueError(
                f"未知的注入 profile: {profile}（层不可重复）"
            )
        seen.add(token)
        idx += 2
    return tuple(layer for layer in LAYER_ORDER if layer in seen)


def _i2_dimension_whitelist(dimensions: list[dict[str, Any]]) -> set[str]:
    """D21-31：I2 可取的维度 = 4 个 mode 模板 ``memory_types`` 并集。

    模板已是纯白名单资产（不再决定注入内容）；读取失败按注册表全维度降级，
    注入主路径不因模板文件损坏而不可用（白名单是收窄，不是必需前置）。
    """
    try:
        whitelist = template_mod.load_dimension_whitelist(dimensions)
    except Exception as e:  # noqa: BLE001——白名单读取失败降级为注册表全集
        logger.warning("模板维度白名单读取失败（按注册表全集降级）: %s", e)
        return {d["id"] for d in dimensions}
    if not whitelist:
        return {d["id"] for d in dimensions}
    return whitelist


def _scope_agent_id(cfg: dict[str, Any], agent_id: str | None,
                    caller: str | None) -> str | None:
    """T-460：解析 agent scope 过滤主体（scope 关闭返回 None=不过滤）。

    operations 层统一把入口层反查的 ``caller``（HTTP/MCP 鉴权 key → agent_id）
    或显式 ``agent_id`` 转为过滤主体；两者皆空且 scope 开启时按 ``'default'``
    对待（只可见无主/共享记忆，与 T-140 ``_filter_agent_scope`` 的 None 语义一致）。
    """
    return search_data.agent_scope_filter_agent_id(cfg, agent_id or caller)


def _resolve_active_role_id() -> str | None:
    """解析当前 active 角色 id（N-7）：读运行数据 active_role.json，失败按无角色。"""
    try:
        from sgme import config as sgme_config
        from sgme.care.roles import get_active_role

        return get_active_role(sgme_config.DATA_DIR) or None
    except Exception as e:  # noqa: BLE001——角色缺失按 None 降级，不拖垮注入
        logger.warning("active role 解析失败（按无角色处理）: %s", e)
        return None


def _query_i2_dimension(
    mem_conn: sqlite3.Connection,
    dimension_id: str,
    days: int,
    limit: int,
    agent_id: str | None = None,
    owner_role_id: str | None = None,
) -> list[dict[str, Any]]:
    """I2 单维度窗口查询（纯 SQL 零 LLM）：updated_at（TTL 起算列对齐）≥ now-days。

    - 窗口基准 ``COALESCE(ttl_renewed_at, updated_at)``——与 D-52 TTL 到期判定
      同一基准列（G-S2：status 窗口与 TTL 对齐，续期不缩窗口）
    - 可见性谓词与画像注入同口径：active / 生命周期未归档 / 非待审 / 非锚点
    - **route 过滤（§7.3 C-4）在 Python 侧走 route_effective**——归一语义
      （含 2.0 别名排除）由 enum_alias 单点维护，不复制进 SQL
    - **agent scope（T-460）下推 SQL（LIMIT 前）**——复用 data/search 的单点
      谓词；默认 None 不过滤（scope 关闭时行为不变）
    - **owner_role_id（T-474）下推 SQL**——``scope='agent'`` 只留该角色条目；
      None（未设角色）→ 排除全部 agent 条目（§10.10：无角色不注入角色地盘）
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    scope_sql = ""
    params: list[Any] = [cutoff, dimension_id]
    if agent_id is not None:
        scope_sql = " AND " + search_data.agent_scope_sql("m.agent_tag")
        params.append(agent_id)
    # T-474：角色归属过滤（LIMIT 前）——有角色只留本人，无角色排除全部 agent 条目
    cols = {r[1] for r in mem_conn.execute("PRAGMA table_info(memories)")}
    if {"scope", "owner_role_id"} <= cols:
        if owner_role_id is not None:
            scope_sql += " AND (COALESCE(m.scope,'') != 'agent' OR m.owner_role_id = ?)"
            params.append(owner_role_id)
        else:
            scope_sql += " AND COALESCE(m.scope,'') != 'agent'"
    params.append(limit)
    try:
        rows = mem_conn.execute(
            f"""
            SELECT m.* FROM memories m
            WHERE m.status = 'active'
              AND (m.lifecycle IS NULL OR m.lifecycle = 'active')
              AND COALESCE(m.needs_review, 0) = 0
              AND COALESCE(m.inject_tier, 'full') != 'anchor'
              AND COALESCE(COALESCE(m.ttl_renewed_at, m.updated_at), '') >= ?
              AND m.memory_id IN (
                  SELECT memory_id FROM memory_tags WHERE dimension_id = ?
              ){scope_sql}
            ORDER BY m.updated_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    except sqlite3.Error as e:
        logger.warning("I2 维度查询失败（dimension=%s，该段空）: %s", dimension_id, e)
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        if route_effective(d.get("route")) != "memory":
            continue
        out.append(d)
    return out


def _budget_fill(
    rows: list[dict[str, Any]], token_left: int | None
) -> tuple[list[dict[str, Any]], int]:
    """预算内按候选序装填（I2/I3 侧）：装不下即截尾。

    候选序即优先级序（I2 = updated_at DESC；I3 = 调用方查询序 = RRF/优先级），
    从尾部丢弃——「剩余预算 RRF/优先级截尾」（§7.3）。被截条数由调用方以
    len(rows) - len(items) 记账（D-47：不许静默省略）。
    """
    per_item = template_mod.AVG_ITEM_TOKENS
    items: list[dict[str, Any]] = []
    tokens = 0
    for r in rows:
        if token_left is not None and tokens + per_item > token_left:
            break
        items.append({
            "content": str(r.get("content") or ""),
            "memory_id": r.get("memory_id"),
        })
        tokens += per_item
    return items, tokens


def _mk_block(title: str, kind: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    """构造三段注入块（带 kind 标记，调用方/预算记账据此识别段落）。"""
    return {"title": title, "items": items, "present": bool(items), "kind": kind}


def _segment_key(item: dict[str, Any]) -> str:
    """跨段去重键：有 memory_id 用 ``mid:{id}``，否则归一化正文首句（前 40 字）。

    I1 是短句摘要（无 memory_id），不参与 I2/I3 跨段去重，本函数只被 I2/I3
    条目调用。无正文且无 memory_id 的条目返回空串（去重层跳过空键）。
    """
    memory_id = item.get("memory_id")
    if memory_id:
        return f"mid:{memory_id}"
    text = str(item.get("content") or "")
    # 首句：按中英句读/换行切第一段，再截 40 字（去重键不需要完整语义）
    first_sentence = re.split(r"[。！？!?\n.；;，,]", text, maxsplit=1)[0]
    return _content_key(first_sentence[:40])


def _dedupe_i3_against_i2(
    i2_items: list[dict[str, Any]],
    i3_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """I2/I3 跨段去重（QA 建议：I3 让位 I2）。

    - 键 = ``_segment_key``（memory_id 优先，无则归一化正文首句/前 40 字）；
    - I2 先扣预算故优先级高：I2 命中的键直接注册，I3 撞键即剔除（**I3 优先
      让位**）；I3 段内同键同理（后出现让位，保序）；
    - 返回 (去重后的 I3 候选行, 被剔除数)。剔除发生在预算装填**之前**，
      i3_count / i3_tokens 天然与去重后口径一致，无需重算。
    """
    seen = {_segment_key(it) for it in i2_items if _segment_key(it)}
    pool: list[dict[str, Any]] = []
    deduped = 0
    for r in i3_rows:
        key = _segment_key(r)
        if key and key in seen:
            deduped += 1
            continue
        if key:
            seen.add(key)
        pool.append(r)
    return pool, deduped


def _finalize_layered_budget(
    response: dict[str, Any],
    max_tokens: int | None,
    *,
    dropped_items: int,
) -> dict[str, Any]:
    """i1i2i3 预算收口（D-49 同口径；core / I1 永不裁）。

    为什么**不直接调用** ``profile.inject.apply_inject_budget``：
    - 该函数把「不带 kind 的模板 section 块」视为可裁块，从最后一个块往前逐条
      丢 item；i1/i2/i3 虽带 kind，但不在其 ``NON_SECTION_KINDS`` 白名单
      （core_cards/persona/anchor/last_mentions/coldstart_repair），会被当成
      section 块——I1 一旦被裁即违反 G-P4「I1 先扣预算、不可截尾」；
    - i1i2i3 的 I2/I3 已在 ``_budget_fill`` 装填时按剩余预算截尾，此处无需
      再裁 section，只需处理 persona 追加造成的超限并补齐同名字段。

    收口规则与旧路径一致：persona 块超限先**整块丢弃**；core 与 I1 不裁；
    ``budget_max_tokens`` / ``budget_tokens_before`` / ``budget_trimmed`` /
    ``persona_dropped`` / ``dropped_items`` / ``budget_unmet`` 与旧路径同名同义。
    """
    if max_tokens is None:
        return response
    budget = max(0, int(max_tokens))
    stats = response.setdefault("stats", {})
    tokens_before = int(stats.get("tokens_est") or 0)
    stats["budget_max_tokens"] = budget
    stats["budget_tokens_before"] = tokens_before

    persona_dropped = False
    if tokens_before > budget and stats.get("persona_present"):
        blocks = response.setdefault("blocks", [])
        for idx, block in enumerate(blocks):
            if block.get("kind") == "persona":
                blocks.pop(idx)
                break
        stats["persona_present"] = False
        stats["tokens_est"] = max(
            0, tokens_before - int(stats.get("persona_tokens") or 0)
        )
        persona_dropped = True

    stats["budget_trimmed"] = bool(persona_dropped or dropped_items)
    stats["persona_dropped"] = persona_dropped
    stats["dropped_items"] = dropped_items
    stats["budget_unmet"] = int(stats.get("tokens_est") or 0) > budget
    # D-47 同款纪律：裁剪不许静默省略——note 写明裁了什么、去哪里取全文
    if stats["budget_trimmed"] or stats["budget_unmet"]:
        parts = [
            f"注入预算裁剪：max_tokens={budget}，",
            f"tokens {tokens_before}→{stats['tokens_est']}，",
            f"丢弃 I2/I3 候选 {dropped_items} 条",
        ]
        if persona_dropped:
            parts.append("，persona 块已整块丢弃")
        if stats["budget_unmet"]:
            parts.append("；core/I1 固定段超出预算未裁（budget_unmet）")
        parts.append("；被裁内容可按需经 /v1/search 检索全文")
        current = str(stats.get("note") or "").strip()
        stats["note"] = (current + "\n" + "".join(parts)).strip()
    return response


def _inject_layered(
    mem_conn: sqlite3.Connection,
    cfg: dict[str, Any],
    dimensions: list[dict[str, Any]],
    *,
    layers: tuple[str, ...],
    explicit_profile: bool = False,
    custom_filter: dict[str, Any] | None,
    caller: str | None,
    max_tokens: int | None,
    role_id: str | None,
    history: list[dict[str, Any]] | None = None,
    already_repaired: bool = False,
    agent_id: str | None = None,
    project_id: Any = None,
) -> OperationResult:
    """按 ``layers`` 拼装 I1/I2/I3（方案 V2.2 §7.0-7.3；D21-31）。

    - 单层 profile 只产出本层块（core 卡按 D-79 恒在，不属任一记忆层）；
    - 预算扣除顺序（G-P4）：core → I1（先扣、不可截尾）→ I2（剩余预算装）→
      I3（再剩余装）。I1 软上限 ``memory.inject.i1_budget_tokens`` 超出时
      如实记 ``stats.i1_over_budget`` 但不硬裁——按需检索永远不能把 I1 挤出预算。
    - I2 候选维度先过 4 模板白名单并集（D21-31），模板不再决定注入内容。

    T-460：``agent_id``/``caller`` 统一解析为 scope 主体，I1/I2/I3 查询全部
    按该主体过滤；core 记忆卡为单用户全局画像（无 agent_tag），保持必注。
    """
    try:
        scope_agent = _scope_agent_id(cfg, agent_id, caller)
        mi = ((cfg.get("memory") or {}).get("inject") or {})
        # T-488 卡模式：注入侧 TTL 降权 + 命中续期（同一开关，默认关=行为不变）
        from sgme.config import card_mode_enabled

        card_mode_on = card_mode_enabled(cfg)

        def _int_cfg(key: str, default: int) -> int:
            try:
                return int(mi.get(key, default))
            except (TypeError, ValueError):
                return default

        i1_budget = _int_cfg("i1_budget_tokens", 300)
        i2_focus_days = _int_cfg("i2_focus_days", 30)
        i2_status_days = _int_cfg("i2_status_days", 7)
        i1_max_chars = _int_cfg("i1_max_chars_per_line", 40)
        want_i1 = "i1" in layers
        want_i2 = "i2" in layers
        want_i3 = "i3" in layers

        # ---------- I3 入参校验（即便 profile 未含 i3 也先校验：显式错误不静默） ----------
        i3_requested = custom_filter is not None
        i3_rows: list[dict[str, Any]] = []
        if i3_requested:
            cf = custom_filter if isinstance(custom_filter, dict) else {}
            dims = cf.get("dimensions") or cf.get("memory_types") or []
            if not dims:
                return OperationResult.fail(
                    ERR_INVALID_ARGS, "custom_filter 需指定 dimensions",
                )
            registered = {d["id"] for d in dimensions}
            for d in dims:
                if d not in registered:
                    return OperationResult.fail(
                        ERR_INVALID_ARGS, f"未注册的维度 id: {d}",
                    )

        # N-7：role 缺失（无 active 角色）→ I1 不含角色基线行 + stats.role_missing
        # T-474：role_id 同时是读侧 scope=agent 的归属过滤主体（I2/I3 共用），
        # 故无论 profile 是否含 I1 都解析一次（读运行数据，零网络）。
        if role_id is None:
            role_id = _resolve_active_role_id()
        role_missing = role_id is None

        # ---------- I1 常驻（零 LLM + LRU 缓存；先扣预算、不可截尾） ----------
        i1: dict[str, Any] = {"blocks": [], "cache_key": None, "tokens_est": 0}
        if want_i1:
            try:
                from sgme import config as sgme_config

                roles_dir = getattr(sgme_config, "ROLES_DIR", None)
            except Exception:  # noqa: BLE001——配置不可读 → 不读角色基线（零配置降级）
                roles_dir = None
            try:
                i1 = i1_gen.generate_i1(
                    mem_conn,
                    role_id=role_id,
                    max_chars_per_line=i1_max_chars,
                    roles_dir=roles_dir,
                    # T-460：I1 身份行按请求方 agent 过滤（缓存键含 agent）
                    agent_id=scope_agent,
                )
            except Exception as e:  # noqa: BLE001——I1 失败降级为空段，不拖垮注入
                logger.warning("I1 生成失败（该段空）: %s", e)
                i1 = {"blocks": [], "cache_key": None, "tokens_est": 0}
        i1_tokens = int(i1.get("tokens_est") or 0)

        # D-79（2026-11-05）：core 记忆卡**每次必注、排最前**（稳定前缀利于缓存）。
        # core 永不裁，故预算上先于 I1 扣除（与旧路径 core > section 同优先级）。
        core_block = core_cards_mod.build_core_block(mem_conn)
        core_tokens = int(core_block["tokens"]) if core_block else 0
        blocks: list[dict[str, Any]] = []
        if core_block:
            blocks.append(core_block["block"])
        for b in i1.get("blocks") or []:
            blocks.append({
                "title": b.get("title") or "常驻身份（I1）",
                "items": [{"content": line} for line in b.get("lines") or []],
                "present": bool(b.get("lines")),
                "kind": "i1",
            })

        total_budget = None if max_tokens is None else max(0, int(max_tokens))
        # D-49 / D-79：core（永不裁）先扣，I1（G-P4 不可截尾）其次，I2/I3 用剩余
        budget_after_core = (
            None if total_budget is None else max(0, total_budget - core_tokens)
        )
        budget_left = (
            None if budget_after_core is None else max(0, budget_after_core - i1_tokens)
        )

        # ---------- I2 信号（focus/status 双窗口；白名单收窄 + 剩余预算装） ----------
        i2_candidates: list[dict[str, Any]] = []
        i2_items: list[dict[str, Any]] = []
        i2_tokens = 0
        if want_i2:
            whitelist = _i2_dimension_whitelist(dimensions)
            focus_rows = (
                _query_i2_dimension(
                    mem_conn, "focus", i2_focus_days, I2_SEGMENT_LIMIT,
                    agent_id=scope_agent, owner_role_id=role_id,
                )
                if "focus" in whitelist else []
            )
            status_rows = (
                _query_i2_dimension(
                    mem_conn, "status", i2_status_days, I2_SEGMENT_LIMIT,
                    agent_id=scope_agent, owner_role_id=role_id,
                )
                if "status" in whitelist else []
            )
            i2_candidates = focus_rows + status_rows
            i2_items, i2_tokens = _budget_fill(i2_candidates, budget_left)
            if i2_items:
                blocks.append(_mk_block(I2_BLOCK_TITLE, "i2", i2_items))

        # ---------- I3 按需（custom_filter 显式传入；剩余预算 RRF/优先级截尾） ----------
        if i3_requested and want_i3:
            cf = custom_filter if isinstance(custom_filter, dict) else {}
            dims = cf.get("dimensions") or cf.get("memory_types") or []
            match = cf.get("match", "any")
            limit = cf.get("limit", 10)
            rf = _read_filters(cfg)
            rows = memory_dao.list_memories_by_dimension(
                mem_conn, dims, match=match, limit=limit,
                include_expired=not rf["exclude_valid_expired"],
                # T-488 卡模式：到期不再硬排除（降权由 dream 置 lifecycle/inject_tier）
                skip_ttl_filter=card_mode_on,
                lifecycle_active=rf["lifecycle_active"],
                # T-460：I3 按需段同样按请求方 agent 过滤
                agent_id=scope_agent,
                # T-474：I3 按角色归属过滤（无角色 → 排除 scope=agent 条目）
                owner_role_id=role_id,
                role_scope=True,
            )
            # §7.3 C-4：I3 同样只取「用户自己的记忆」（route_effective 归一）
            i3_rows = [
                r for r in rows if route_effective(r.get("route")) == "memory"
            ]
        # 跨段去重（I3 让位 I2，见 _dedupe_i3_against_i2）：在预算装填前剔除，
        # i3_count / i3_tokens 自动取去重后口径；I1 短句摘要不参与。
        i3_pool, i3_deduped = _dedupe_i3_against_i2(i2_items, i3_rows)
        remaining = None if budget_left is None else max(0, budget_left - i2_tokens)
        i3_items, i3_tokens = _budget_fill(i3_pool, remaining)
        if i3_items:
            blocks.append(_mk_block(I3_BLOCK_TITLE, "i3", i3_items))

        # T-252 记忆调用统计 + 既有注入计数（均 best-effort，失败不影响注入）
        used_ids = [
            it["memory_id"] for it in i2_items + i3_items if it.get("memory_id")
        ]
        record_memory_usage(mem_conn, used_ids, "inject", caller)
        try:
            from sgme.data.memory_stats_dao import record_inject

            for it in i2_items + i3_items:
                if it.get("memory_id"):
                    record_inject(mem_conn, it["memory_id"], renew_ttl=card_mode_on)
        except Exception:  # noqa: BLE001——统计旁路失败静默（A2 政策口径）
            pass

        tokens_total = core_tokens + i1_tokens + i2_tokens + i3_tokens
        stats: dict[str, Any] = {
            "profile": "".join(layers),
            "layers": list(layers),
            "queries": (2 if want_i2 else 0) + (1 if i3_requested and want_i3 else 0),
            # D-79：core tokens 计入总估算（与旧路径同口径）
            "tokens_est": tokens_total,
            "i1_tokens": i1_tokens,
            "i1_budget_tokens": i1_budget,
            "i1_over_budget": bool(want_i1 and i1_budget and i1_tokens > i1_budget),
            # 扣除 core（若有）与 I1 后可供 I2/I3 使用的预算
            "budget_left_after_i1": budget_left,
            "i2_count": len(i2_items),
            "i3_count": len(i3_items),
            # 跨段去重（I3 让位 I2）：被剔除的 I3 条数（0 也记，口径恒定便于观察）
            "i3_deduped": i3_deduped,
            "role_missing": role_missing,
            "i1_cache_key": i1.get("cache_key"),
            "dedupe_dropped": 0,
        }
        if core_block:
            # 与旧路径同款记账：core_present/core_tokens 是预算重算与消费方判断口径
            stats["core_present"] = True
            stats["core_tokens"] = core_tokens
        dropped_total = 0
        if total_budget is not None:
            stats["budget_left_after_core"] = budget_after_core
            dropped_total = (len(i2_candidates) - len(i2_items)) + (
                len(i3_pool) - len(i3_items)
            )
        response: dict[str, Any] = {"blocks": blocks, "stats": stats}
        # D-100 / T-516 C3：显式传 project_id 才附加项目卡块（不默认注入）
        response = _attach_project_card(response, mem_conn, project_id)
        response = _attach_key_missing_note(_attach_empty_note(response), cfg)
        # D21-31：单层/缺省组合的可行动提示（不改变内容，只补 note）
        if explicit_profile and want_i3 and not i3_requested:
            _append_note(
                response,
                "profile 含 i3 但未提供 custom_filter，按需段为空；"
                "需要按需检索时传 custom_filter.dimensions",
            )
        if i3_requested and not want_i3:
            _append_note(
                response,
                "已提供 custom_filter 但 profile 不含 i3，按需段未启用",
            )
        # D-70 记忆回指块（与旧路径同款；开关 inject.last_mentions.enabled，默认 off）
        response = _attach_last_mentions(response, mem_conn, cfg, agent_id=scope_agent)
        # D-52 档 2/3 + D-55 阶段 4：锚点块按 read_mode 服务
        response = _attach_migration_blocks(response, mem_conn, cfg, agent_id=scope_agent)
        # D-48 性格参考块（四条件闸门；预算超限时最先整块丢弃）
        response = _attach_persona_block(response, mem_conn, cfg)
        # D-72 冷场修复块（history 显式传入才判；不参与预算口径）
        response = _attach_coldstart_repair(response, history, already_repaired)
        # D-49 预算收口：persona 先整块丢、core/I1 永不裁——不与 apply_inject_budget
        # 合用（后者会把 i1/i2/i3 当 section 块裁，见 _finalize_layered_budget）
        response = _finalize_layered_budget(
            response, total_budget, dropped_items=dropped_total,
        )
        return OperationResult.succeed(response)
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"注入失败: {e}")


def _content_key(text: str | None) -> str:
    """内容归一化键：去空白与标点，用于注入去重。

    与 search 侧 seen_content 去重同口径（精确比对归一化后的正文）。
    不做近重复判定——注入是 zero-LLM 路径，语义去重放不进来。
    """
    return re.sub(r"[\s\W_]+", "", str(text or ""))


def _read_filters(cfg: dict[str, Any]) -> dict[str, bool]:
    """D-55 阶段 4（2026-11-04）：按 migration.read_mode 决定读口径过滤器。

    - new：2.0 读口径（生命周期谓词 / 排除锚点 / 排除有效期内到期）；
    - legacy / shadow：1.x 读口径（三项全关，锚点块不挂）。
    """
    from sgme.migration import new_read_enabled

    new_read = new_read_enabled(cfg)
    return {
        "lifecycle_active": new_read,
        "exclude_anchor": new_read,
        "exclude_valid_expired": new_read,
    }


def _attach_migration_blocks(
    response: dict[str, Any], mem_conn: sqlite3.Connection, cfg: dict[str, Any],
    agent_id: str | None = None,
) -> dict[str, Any]:
    """D-55 阶段 4：锚点块按 read_mode 服务；shadow 只算差异不服务。

    T-460：``agent_id`` 透传给锚点块，scope 开启时按请求方 agent 过滤。
    """
    from sgme.migration import new_read_enabled, read_mode, shadow_enabled

    if new_read_enabled(cfg):
        response = _attach_anchor_block(response, mem_conn, cfg, agent_id=agent_id)
    elif shadow_enabled(cfg):
        try:
            shadow = _attach_anchor_block(
                {"blocks": [], "stats": {}}, mem_conn, cfg, agent_id=agent_id,
            )
            items = sum(len(b.get("items") or []) for b in shadow.get("blocks", []))
            logger.info("migration shadow：锚点块将新增 %d 项（未服务）", items)
        except Exception:  # noqa: BLE001 - shadow 只观察，绝不阻塞
            logger.warning("migration shadow 计算失败（忽略）", exc_info=True)
    response.setdefault("stats", {})["read_mode"] = read_mode(cfg)
    return response


def _attach_key_missing_note(response: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """模型 Key 缺失引导（T-53）：提炼/向量端点缺 Key 时在 stats.note 附申请提醒。

    只在缺失时附加（缺失=降级，提醒有行动价值）；Key 齐全零噪音。
    复用 llm.model_keys_notice（只读 os.environ，无副作用）。
    """
    from sgme.operations.llm import model_keys_notice

    notice = model_keys_notice(cfg)
    if notice:
        current = response.get("stats", {}).get("note", "")
        response["stats"]["note"] = (current + "\n" + notice).strip()
    return response



#: 项目卡注入块的 kind（D-100 C3）。与其它块不同，items 形状是 ``{slot,label,values}``
#: 而非 ``{content}``——消费侧按 kind 分派。
PROJECT_CARD_KIND = "project_card"


def _attach_project_card(
    response: dict[str, Any],
    mem_conn: sqlite3.Connection,
    project_id: Any,
) -> dict[str, Any]:
    """附加项目卡块（D-100 / T-516 C3）。

    口径（C3 审查 A7 定稿）：
    - **仅显式传 ``project_id`` 时附加**；None → 零变化（stats 键集合都不变）。
    - **不参与预算裁剪**：``_finalize_layered_budget`` 只裁 persona，本块与 core/I1 同级；
      但 token 必须手动计入 ``stats["tokens_est"]``（persona 先例），否则 ``budget_unmet`` 失真。
    - 项目未登记 / 读取失败 → 不报错，只追加 ``stats.note``（注入是给对话用的，
      DAO 异常拖垮整次注入的代价远大于少一个块）。
    - 项目已登记但无卡 → 仍出块，items 为空 + note「尚未建卡」。
    """
    if project_id is None:
        return response

    try:
        from sgme.data import project_card_dao, project_dao
        from sgme.operations.project import _normalize_project_id

        pid = _normalize_project_id(project_id)
    except Exception as e:  # noqa: BLE001——非法 project_id 只提示，不破注入
        return _append_note(response, f"project_id 非法，未附加项目卡（{e}）")

    try:
        project = project_dao.get_project(mem_conn, pid)
    except Exception as e:  # noqa: BLE001——附加块失败不拖垮注入
        return _append_note(response, f"项目卡读取失败，未附加（{e}）")
    if project is None:
        stats = response.setdefault("stats", {})
        stats["project_card_present"] = False
        stats["project_card_slots"] = 0
        stats["project_card_tokens"] = 0
        return _append_note(
            response, f"项目 {pid} 尚未登记（project_register 后再注入可带上项目卡）"
        )

    card = None
    try:
        card = project_card_dao.get_card(mem_conn, pid)
    except Exception as e:  # noqa: BLE001
        return _append_note(response, f"项目卡读取失败，未附加（{e}）")

    schema = project_card_dao.schema()
    labels = schema.get("labels") or {}
    slots = (card or {}).get("slots") or {}
    items: list[dict[str, Any]] = []
    for slot_key in schema.get("slots") or []:
        raw = slots.get(slot_key)
        values = raw if isinstance(raw, list) else ([raw] if raw else [])
        values = [str(v).strip() for v in values if str(v).strip()]
        if not values:
            continue
        items.append({"slot": slot_key, "label": labels.get(slot_key, slot_key), "values": values})

    title = f"## 项目：{project.get('name') or pid}"
    block = _mk_block(title, PROJECT_CARD_KIND, items)
    response.setdefault("blocks", []).append(block)

    # token 估算：与 core 卡同口径（中文 1.5 字/token + 8）
    text_chars = len(title) + sum(
        len(str(it.get("label") or "")) + sum(len(v) for v in it.get("values") or [])
        for it in items
    )
    tokens = int(text_chars / 1.5) + 8

    stats = response.setdefault("stats", {})
    stats["project_card_present"] = True
    stats["project_card_slots"] = len(items)
    stats["project_card_tokens"] = tokens
    stats["tokens_est"] = int(stats.get("tokens_est", 0)) + tokens

    if card is None:
        return _append_note(
            response,
            f"项目 {pid} 尚未建卡（卡随项目注册建立；发版后重跑 register_known_projects 可补建）",
        )
    if not items:
        return _append_note(response, f"项目 {pid} 的卡还没有内容，可用 project_card_update 填槽")
    return response


def _append_note(response: dict[str, Any], text: str) -> dict[str, Any]:
    """向 ``stats.note`` 追加一行（不覆盖既有 note；空文本忽略）。"""
    text = str(text or "").strip()
    if not text:
        return response
    stats = response.setdefault("stats", {})
    current = str(stats.get("note") or "").strip()
    stats["note"] = (current + "\n" + text).strip() if current else text
    return response


def _attach_empty_note(response: dict[str, Any]) -> dict[str, Any]:
    """空结果引导（ST-22④）：所有 block 均无 items 时在 ``stats.note`` 附加可行动提示。

    新手体验加固：注入返回全空 block 会让调用方误以为功能异常。
    附加中文引导（先 append 沉淀记忆 / 检查维度标签），不改变任何既有字段。
    """
    total = sum(len(b.get("items", [])) for b in response.get("blocks", []))
    if total == 0:
        # 2026-12-10 C3：**不覆盖**已有 note（项目卡的「尚未登记/尚未建卡」提示先于本函数写入），
        # 只在末尾追加空结果引导。
        current = str(response["stats"].get("note") or "").strip()
        empty_hint = (
            "暂无相关记忆，注入结果为空：请先通过 POST /v1/append 记录会话，"
            "或检查维度标签是否已注册；记忆沉淀后将自动出现在注入结果中"
        )
        response["stats"]["note"] = (current + "\n" + empty_hint).strip() if current else empty_hint
    return response


def _attach_coldstart_repair(
    response: dict[str, Any],
    history: list[dict[str, Any]] | None,
    already_repaired: bool,
) -> dict[str, Any]:
    """D-72：对话冷场修复提示——冷场且未修补过时在 ``blocks`` 末尾附加一条。

    - history：会话消息列表（时间正序，``{role, content}``）；None/空 → 原样返回
    - already_repaired：调用方声明「本次冷场信号已修补过」→ 由修补闸拦下，不重复提示
    - 命中时附加块 ``{"title", "items", "present", "kind": "coldstart_repair",
      "reason", "signals"}``，``kind`` 是调用方识别修复提示的标记；
      位置在末尾，既有 block 顺序与时序不变
    - 脏数据容错：非 dict 条目跳过、缺失 content 视作空串（判冷场不因此抛异常）

    调用时机：必须在 ``_attach_empty_note`` 之后（空注入提示按**记忆条数**判断，
    修复块不是记忆，不能把「暂无相关记忆」抵掉）。
    """
    if not history or not isinstance(history, list):
        return response
    messages = [
        {"role": str(m.get("role") or ""), "content": str(m.get("content") or "")}
        for m in history
        if isinstance(m, dict)
    ]
    state = conversation_state.assess(messages)
    if not conversation_state.should_repair(state, already_repaired):
        return response
    hint = conversation_state.repair_hint(state)
    if not hint:
        return response
    response.setdefault("blocks", []).append({
        "title": "对话冷场修复",
        "items": [{"content": hint}],
        "present": True,
        "kind": "coldstart_repair",
        "reason": state.get("reason", ""),
        "signals": state.get("signals", {}),
    })
    return response


def _attach_last_mentions(
    response: dict[str, Any],
    mem_conn: sqlite3.Connection,
    cfg: dict[str, Any],
    agent_id: str | None = None,
) -> dict[str, Any]:
    """D-70 记忆回指：在 blocks 末尾追加「上次提到的事」。

    - 开关 ``inject.last_mentions.enabled``（**默认 off**，用户 10-30 拍板首月关闭）
    - 取数规则见 ``profile/last_mentions.py``（focus/status、最近 7 天、
      排除遗忘请求与他人事实、预算截断）
    - T-460：``agent_id`` 传入时按多 Agent scope 过滤（None=不过滤）
    - 任何异常都跳过（回指是加分项，不能拖垮注入）
    """
    conf = ((cfg or {}).get("inject") or {}).get("last_mentions") or {}
    if not conf.get("enabled", False):
        return response
    try:
        from sgme.profile import last_mentions as lm_mod

        items = lm_mod.pick(
            mem_conn,
            limit=int(conf.get("limit", 2)),
            days=int(conf.get("days", 7)),
            char_budget=int(conf.get("char_budget", 70)),
            agent_id=agent_id,
        )
        if not items:
            return response
        response.setdefault("blocks", []).append({
            "title": "上次提到",
            "items": [
                {"content": f"{lm_mod._fmt_date(it.get('updated_at'))} {it['content']}"}
                for it in items
            ],
            "present": True,
            "kind": "last_mentions",
        })
    except Exception as e:  # noqa: BLE001——回指失败不影响注入
        logger.warning("last_mentions 附加失败（已忽略）: %s", e)
    return response


def _attach_anchor_block(
    response: dict[str, Any], mem_conn: sqlite3.Connection, cfg: dict[str, Any],
    agent_id: str | None = None,
) -> dict[str, Any]:
    """D-52 档 2/3：追加长期锚点块（inject_tier='anchor'，独立预算，失败不阻塞）。

    T-460：``agent_id`` 传入时按多 Agent scope 过滤（None=不过滤）。
    """
    anchor_cfg = (cfg.get("inject") or {}).get("anchor") or {}
    try:
        from sgme.profile.inject import build_anchor_block

        block = build_anchor_block(mem_conn, anchor_cfg, agent_id=agent_id)
    except Exception:  # noqa: BLE001 - 锚点块是兜底可见性，失败绝不能拖垮注入
        block = None
    if block is None:
        response.setdefault("stats", {})["anchor_present"] = False
        return response
    response.setdefault("blocks", []).append(block)
    stats = response.setdefault("stats", {})
    stats["anchor_present"] = True
    stats["anchor_items"] = len(block.get("items") or [])
    if block.get("note"):
        stats["anchor_note"] = block["note"]
    return response


def _attach_persona_block(
    response: dict[str, Any], mem_conn: sqlite3.Connection, cfg: dict[str, Any]
) -> dict[str, Any]:
    """D-48（2026-11-04）：追加「性格参考」块（四条件闸门，失败不阻塞注入）。

    此前该块只在 profile.inject.inject() 便捷函数里拼装，operations 主路径
    （HTTP/MCP 共用）从未调用——等于生产注入看不到性格参考。本函数补上接线，
    并强制走 persona_dao 的四条件闸门（多轮/跨天/多场景/来源可信）。
    """
    pcfg = cfg.get("persona") or {}
    if not (pcfg.get("inject_block") or {}).get("enabled", True):
        response.setdefault("stats", {})["persona_present"] = False
        return response
    try:
        from sgme.profile.persona_block import build_persona_block

        info = build_persona_block(mem_conn, gate=pcfg.get("gate"))
    except Exception:  # noqa: BLE001 - 性格参考是附加块，失败绝不能拖垮注入
        info = None
    if not info:
        response.setdefault("stats", {})["persona_present"] = False
        return response
    # D-49（2026-11-05）：块打 kind 标记 + 记 tokens——预算门控据此识别并整块丢弃
    # 本块；tokens 直接沿用 persona_block 的估算结果（每条 25），不在此另立公式。
    block = dict(info["block"])
    block["kind"] = "persona"
    response.setdefault("blocks", []).append(block)
    stats = response.setdefault("stats", {})
    stats["persona_present"] = True
    stats["persona_tokens"] = int(info.get("tokens", 0))
    stats["tokens_est"] = int(stats.get("tokens_est", 0)) + stats["persona_tokens"]
    return response


def inject(
    mem_conn: sqlite3.Connection,
    cfg: dict[str, Any],
    custom_filter: dict[str, Any] | None = None,
    caller: str | None = None,
    history: list[dict[str, Any]] | None = None,
    already_repaired: bool = False,
    max_tokens: int | None = None,
    profile: str | None = None,
    role_id: str | None = None,
    agent_id: str | None = None,
    project_id: Any = None,
) -> OperationResult:
    """记忆注入：按 ``profile`` 拼装 I1/I2/I3（D21-31，mode 已移除）。

    签名刻意**只收业务依赖**：operations 层不认识 ``request.app.state``
    或 mcp 的 ``_app_state``（那是入口层的协议细节），由入口层取出后显式传入。

    Args:
        mem_conn: memory.db 连接（只读查询）。
        cfg: 运行时配置（``dimensions`` 维度注册表；``memory.inject`` 分层预算段）。
        custom_filter: I3 按需段的数据源 dict，可含
            ``dimensions``/``memory_types``（二选一）、``match``（默认 any）、
            ``limit``（默认 10）。显式传入才启用 I3；profile 不含 i3 时忽略并记 note。
        caller: 调用方标识（T-252；入口层按鉴权 key 反查 agent_id），用于
            记忆调用统计（source='inject'）与 T-460 agent scope 过滤；None →
            统计落 ``unknown``、scope 开启时按 ``'default'`` 共享口径过滤。
        agent_id: （T-460）显式 agent scope 过滤主体，优先于 ``caller``；
            缺省 None → 回落 ``caller``；scope 关闭时两者均不生效。
        history: D-72 会话历史（时间正序 ``{role, content}``）。传入时判冷场，
            冷场且未修补过则额外附加一条 ``kind="coldstart_repair"`` 的修复提示块。
        already_repaired: D-72 修补闸入参——调用方已消费过本次冷场修复提示时传 True。
        max_tokens: 注入总预算（token 口径见 profile.inject.estimate_tokens）。
            总预算按 core → I1 → I2 → I3 顺序扣除，core 与 I1 不可截尾
            （D-79 / G-P4），persona 块超限先整块丢。None（缺省）→ 不限总预算。
        profile: I1/I2/I3 层组合（D21-31）。缺省 None → ``"i1i2i3"``（三层全开）；
            单层 ``"i1"``/``"i2"``/``"i3"`` 与任意非空组合均支持；旧模板名
            daily/coding/work/full 已移除 → ERR_INVALID_ARGS。
        role_id: 当前角色 id（N-7）。显式传入优先；None → 回落 active_role
            运行数据；仍无 → I1 不含角色基线行，``stats["role_missing"]=true``。

    Returns:
        OperationResult(ok=True)，``data`` 为注入响应（HTTP/MCP 共用形态）：
        - blocks: core 记忆卡（若有）→ 选中的 I1/I2/I3 层块（各带 ``kind`` 标记）
          → 可选 last_mentions / anchor / persona / coldstart_repair 附加块
        - stats: {profile, layers, queries, tokens_est, core_present, core_tokens,
          i1_tokens, i1_budget_tokens, i1_over_budget, budget_left_after_i1,
          i2_count, i3_count, i3_deduped, role_missing, i1_cache_key,
          dedupe_dropped, ...}（预算给定时另含 budget_* 字段）
        - （Tier0 摘要字段已于 D-79 砍除，2026-11-05；mode 字段已于 D21-31 移除）

        失败态：
        - 未知/已移除的 profile（含旧模板名）→ ERR_INVALID_ARGS
        - custom_filter 缺 dimensions / 含未注册维度 → ERR_INVALID_ARGS
        - 其余意外异常（DAO/拼装层）→ ERR_INTERNAL
    """
    dimensions: list[dict[str, Any]] = cfg["dimensions"]
    try:
        layers = parse_inject_profile(profile)
    except ValueError as e:
        return OperationResult.fail(ERR_INVALID_ARGS, str(e))
    return _inject_layered(
        mem_conn, cfg, dimensions,
        layers=layers,
        explicit_profile=profile is not None,
        custom_filter=custom_filter,
        caller=caller,
        max_tokens=max_tokens,
        role_id=role_id,
        history=history,
        already_repaired=already_repaired,
        agent_id=agent_id,
        project_id=project_id,
    )
