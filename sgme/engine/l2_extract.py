"""L2 提取·2.0 输出解析（SGME 2.0 D-23 / D-66 / D-67 / D-68）。

2.0 的输出结构（一个 memories 单元）：

    {
      "main_event": {"content": "...", "occurred_at": "...", "feeling": "..."},
      "facts": [{"type": "偏好", "content": "...", "subject": "self", "certainty": "confirmed"}],
      "causes": [{"from": "...", "to": "..."}],
      "trait": "只给原文不给域",
      "dimensions": {"primary": "preferences", "secondary": ["habits"]},
      "route": "memory|wiki|skill|project|discard|constraint"（2.1 六值；模型吐 skill_candidate/wiki_candidate 会被归一为 skill/wiki）
    }

本模块负责：
1. **形状归一**：2.0 结构 → 内部记忆记录列表（每个拆出的侧面各一条）；
2. **拆条**：按 D-21/D-22 规则（`l2_split.decide_split`）决定侧面拆不拆——
   **不交给 LLM**；
3. **路由分流**：`discard` 整条丢弃；`wiki` / `skill` 保留但带
   路由标记，由落库侧决定去处（D-31：route 承担价值判断，不另设分数）；
4. **降级**：字段缺失/结构不明的单元不静默丢——主干仍入库并打 `needs_review=1`
   （D-23 二轮修订 P1-2：宁可漏注入不可错断言）。

向后兼容：输入若不是 2.0 结构（无 `main_event`），整段委托给 1.x 的
`sgme.engine.l2_extraction.parse_extraction_output`，行为不变。
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sgme.data.enum_alias import route_effective
from sgme.engine import l2_extraction
# W01 §2：单元内上下文元数据（ephemeral）的键名真源在 l2_edges.UNIT_META_KEY：
# {unit_key, role, main_content, causes}。只在 L2 解析 → L3 落库之间传递，**绝不落库**
# （l3_adjudicate._EXTRA_KEYS / pipeline._fallback_direct_store 的 extra 清单刻意都不含它）。
from sgme.engine.l2_edges import UNIT_META_KEY
from sgme.engine.l2_split import decide_split

# D-43：愿望类断言的有效窗口（天）
WISHED_WINDOW_DAYS = 90

logger = logging.getLogger(__name__)

# 2.1（附录 E-2）：route 六值；2.0 别名经 route_effective 归一（不落旧值）
VALID_ROUTES = {"memory", "wiki", "skill", "project", "discard", "constraint"}
# D-23 长度上限（提示词层声明，解析层兜底截断；超长只告警不丢条）
MAIN_MAX_CHARS = 200
FACT_MAX_CHARS = 100
TRAIT_MAX_CHARS = 50
# 2.0 不引入模型自评分数（D-31），priority 统一给中性值
DEFAULT_PRIORITY = 70

# 长期属性类事实拆出后按 persona 落库；其余按 fact
_PERSONA_TYPES = {"约束", "偏好", "习惯"}


def _clip(text: Any, limit: int, what: str) -> str:
    s = str(text or "").strip()
    if len(s) > limit:
        logger.warning("L2 %s 超长截断: %d → %d 字", what, len(s), limit)
        return s[:limit]
    return s


def _dimensions_of(unit: dict[str, Any], dimensions: list[dict]) -> list[str]:
    """归一维度：兼容 {primary, secondary} 与列表两种形态；只保留注册表内的 id。"""
    dims, _dropped = l2_extraction._normalize_dimensions(unit.get("dimensions"), dimensions)
    valid = {d["id"] for d in dimensions}
    return [d for d in dims if d in valid]


def _valid_to_for(
    modality: str | None, occurred_at: str | None
) -> str | None:
    """D-43 闸门 A 的输入：给 planned / wished 断言算有效期（``valid_to``）。

    - **planned**：取计划时间点。模型给的 ``occurred_at`` 解析为**未来**时刻才认，
      否则返回 None——不编造一个假的计划日期（宁可不设有效期，也不给错误断言）。
    - **wished**：一律 ``now + 90 天``（D-43 定义的可执行窗口）。
    - 其余 modality（done / quoted / unknown）→ None：已发生/引用类事实无断言有效期。

    此前 ``valid_to`` 全仓无写入点，导致闸门 A 永远无输入——「明年三月体检」这类
    计划记忆会像普通事实一样按维度 TTL 到期，而不是活到计划日。
    """
    m = str(modality or "").strip().lower()
    if m == "wished":
        return (_utcnow() + timedelta(days=WISHED_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if m != "planned":
        return None
    raw = str(occurred_at or "").strip()
    if not raw:
        return None
    try:
        # 兼容 'YYYY-MM-DD' 与完整 ISO（含 Z）
        ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    if ts <= _utcnow():
        return None  # 计划时间点已过 → 不是未来的断言
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def _certainty_for(
    modality: str | None, valid_to: str | None, certainty: Any
) -> str:
    """D-43：``planned`` 必带 ``valid_to``——**给不出就降级 ``inferred``**（T-520）。

    计划没有可信的有效期 = 断言站不住：既不能当已确认事实按维度 TTL 长期在役，
    也不该为了让字段成立编一个假日期（`_valid_to_for` 宁可返回 None）。降级后
    走低权注入，仍可溯源，只是不再冒充已确认。

    为什么放在这里而不是 ``_valid_to_for``：后者只回答「有效期是多少」，语义上
    不该顺手改 certainty；两条轴（时间轴 / 置信轴）在此显式联动，一眼能看出
    是 D-43 的哪一条。
    """
    c = l2_extraction._normalize_certainty(certainty)
    m = str(modality or "").strip().lower()
    if m == "planned" and not valid_to:
        return "inferred"
    return c


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _route_confidence(raw: Any) -> float:
    """route 置信度归一（v0.3 S6，2026-11-14）。

    ⚠️ **缺省 1.0 是有意的**：v023 及更早的提示词不输出该字段，缺字段若按 0 处理，
    存量提示词产出的记忆会整批被判低置信、灌进 inbox。缺省高置信 = 行为与改造前一致。
    """
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 1.0
    return max(0.0, min(1.0, value))


def _base_record(
    *,
    content: str,
    dims: list[str],
    memory_type: str,
    route: str | None,
    occurred_at: str | None,
    extra: dict[str, Any],
    valid_to: str | None = None,
    route_confidence: float | None = None,
) -> dict[str, Any]:
    return {
        "content": content,
        "dimensions": dims,
        "memory_type": memory_type,
        "priority": DEFAULT_PRIORITY,
        # 2.1：别名归一（skill_candidate→skill / wiki_candidate→wiki），非法 → None
        "route": (route_effective(route) if route_effective(route) in VALID_ROUTES else None),
        # v0.3 S6：分流置信度与依据（只给分流判定用，不落 memories 表）
        "route_confidence": route_confidence,
        "route_reason": (
            extra.pop("_route_reason", None) if isinstance(extra, dict) else None
        ),
        "occurred_at": occurred_at,
        # D-43：planned/wished 的断言有效期（闸门 A 载体）
        "valid_to": valid_to,
        "extra": extra,
    }


def _forget_raw(unit: dict) -> dict | None:
    """取单元级 forget 字典（D-68 软遗忘）。

    2.0 解析链此前整条丢弃该字段：模型明确输出 {"topic":"前任","kind":"preference"}，
    落库却是 NULL —— 只记得「要求忘记」却不知道忘什么，遗忘机制等于空转。
    这里原样交出 dict，交给 1.x 既有的 `_enforce_forget_content` 处理
    （正文改写 / memory_type=forget_request / topic·kind 落列）。
    """
    raw = (unit or {}).get("forget")
    if isinstance(raw, dict) and any(str(raw.get(k) or "").strip() for k in ("topic", "kind")):
        return raw
    return None


def _collect_21_fields(src: dict) -> dict:
    """从单元/事实 dict 收集 2.1 白名单九字段（WP7 QA 缺陷 D1 的解析侧收口）。

    白名单四连锁第一环的配套：模型（v027+）把 2.1 字段挂在 main_event / facts
    上，拆条重建 record 时**必须**收进 extra，否则 records_to_items 无从透传。
    evidence_count / seq 做 int 归一；None 字段不产键（None 语义由下游兜）。
    """
    out: dict = {}
    for k in l2_extraction.FIELDS_2_1:
        v = (src or {}).get(k)
        if v is None:
            continue
        if k in ("evidence_count", "seq"):
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
        out[k] = v
    return out


#: 2.1 五值 type_axis
_AXIS_TYPES = {"semantic", "episodic", "procedural", "convention", "state"}
#: 2.0 七值 type（存量与 v028 提示词仍在用）
_LEGACY_TYPES = {"事实", "经验", "约束", "偏好", "习惯", "状态", "想法"}
#: 2.1 四值 scope
_VALID_SCOPES = {"user", "agent", "project", "none"}


def _unit_axis_type(unit: dict) -> str | None:
    """取单元级类型轴：``type_axis`` 优先，``type`` 兜底；两代取值都认。

    2026-11-29 修复（生产实测 type_axis 非空 0 条）：此前 2.0 解析链把单元级
    type/type_axis **整条丢弃**（``extra.type`` 恒 None、memory_type 恒 fact），
    导致 2.1 的五值类型与 scope 从未落库，模型再怎么输出都不生效。
    """
    raw = str((unit or {}).get("type_axis") or (unit or {}).get("type") or "").strip()
    if not raw:
        return None
    low = raw.lower()
    if low in _AXIS_TYPES:
        return low
    if raw in _LEGACY_TYPES:
        return raw
    return None


def _unit_axis_fields(unit: dict) -> dict:
    """单元级 2.1 字段（type_axis / scope / owner_role_id 等）+ 归一后的 type。

    scope 只认四值，非法值丢弃（宁缺勿错，下游按「未判」处理）。
    """
    out = _collect_21_fields(unit)
    if "scope" in out and str(out["scope"]).strip().lower() not in _VALID_SCOPES:
        out.pop("scope", None)
    elif "scope" in out:
        out["scope"] = str(out["scope"]).strip().lower()
    axis = _unit_axis_type(unit)
    if axis:
        out.setdefault("type_axis", axis)
    return out


def _flatten_unit(
    unit: dict[str, Any],
    dimensions: list[dict],
    *,
    unit_key: str | None = None,
) -> list[dict[str, Any]]:
    """把一个 2.0 单元摊成若干条记忆记录（主干 + 需拆的侧面）。

    unit_key（W01 §2）：本单元的唯一键（source_ref:unit_index；无 source_ref 时
    用 file_id/块序兜底）。每条记录（主干与侧事实）都挂同一份 ephemeral
    _l2_unit，供 L3 落库后按单元建 belongs_to / causes 边——侧事实与主干靠
    共享同一个 unit_key 认亲，不需要新列，也不需要额外 LLM 调用。
    """
    route = str(unit.get("route") or "").strip()
    if route == "discard":
        return []  # D-67：按来源判定的降噪结果，直接分流
    # v0.3 S6：分流置信度与依据（v024 提示词输出；v023 及更早缺省 1.0/None）
    unit_confidence = _route_confidence(unit.get("route_confidence"))
    unit_reason = str(unit.get("route_reason") or "").strip() or None

    main = unit.get("main_event") or {}
    # 模型偶尔把 main_event 写成字符串（"main_event": "用户做了某事"）而不是对象，
    # 直接 .get 会 AttributeError 把整个文件判失败（2026-10-31 实测：320 个文件里 21 个因此丢）。
    if isinstance(main, str):
        main = {"content": main}
    if not isinstance(main, dict):
        main = {}
    facts = [f for f in (unit.get("facts") or []) if isinstance(f, dict)]
    causes = [c for c in (unit.get("causes") or []) if isinstance(c, dict)]
    dims = _dimensions_of(unit, dimensions)

    content = _clip(main.get("content"), MAIN_MAX_CHARS, "主事件")
    if not content and facts:
        # 主干缺失但侧面有内容 → 用第一条事实顶主干，并打待审标
        content = _clip(facts[0].get("content"), MAIN_MAX_CHARS, "主事件(回退)")
        need_review = 1
    else:
        need_review = 0
    if not content:
        logger.warning("L2 单元无任何可入库内容，跳过")
        return []
    if not dims:
        # 维度缺失 → 主干仍入库但进待审队列（D-23 降级路径）
        need_review = 1

    trait = _clip(unit.get("trait"), TRAIT_MAX_CHARS, "特质")
    kept_facts: list[dict[str, Any]] = []
    side_records: list[dict[str, Any]] = []
    # W05b（v022）：单元内所有事实的文本索引源——causes 端点逐字复制 facts 原文时，
    # 映射器要靠它把端点落到「主干（非 split fact）」或「侧事实自己的记忆（split）」上。
    # split=False → 该文本没有独立记忆，只能落到主干；split=True → 已有 side record 承载。
    fact_meta: list[dict[str, Any]] = []

    for fact in facts:
        decision = decide_split(fact, main)
        fcontent = _clip(fact.get("content"), FACT_MAX_CHARS, "事实")
        if not fcontent:
            continue
        ftype = str(fact.get("type") or "").strip()
        fact_meta.append({
            "content": fcontent,
            "type": ftype or None,
            "split": bool(decision.split),
        })
        if not decision.split:
            kept_facts.append({
                "type": ftype,
                "content": fcontent,
                "subject": str(fact.get("subject") or "").strip() or None,
                "reason": decision.reason,
            })
            continue
        # D-43（T-520）：planned 必带 valid_to；给不出就把 certainty 降为 inferred。
        # 先算出有效期再喂 certainty，两处同源，不会出现「有效期没给、置信还 confirmed」。
        f_occurred = fact.get("occurred_at") if decision.route is None else None
        f_valid_to = _valid_to_for(fact.get("modality"), f_occurred)
        side_records.append(_base_record(
            content=fcontent,
            dims=dims,
            memory_type="persona" if ftype in _PERSONA_TYPES else "fact",
            route=decision.route or route or None,
            occurred_at=f_occurred,
            valid_to=f_valid_to,
            extra={
                "type": ftype or None,
                "subject": l2_extraction._normalize_subject(fact.get("subject")),
                "certainty": _certainty_for(
                    fact.get("modality"), f_valid_to, fact.get("certainty")),
                # 2026-11-02 修复：原先写死 fact/done，从不读模型输出——导致
                # 「计划下周出差」被记成已发生（modality=done），闸门 A 永远无输入。
                # 现在逐 fact 取模型值，缺失/非法才回落 fact/unknown（D-43 双轴正交）。
                "derivation": l2_extraction._normalize_enum(
                    fact.get("derivation"), l2_extraction.VALID_DERIVATION, "fact"),
                "modality": l2_extraction._normalize_enum(
                    fact.get("modality"), l2_extraction.VALID_MODALITY, "unknown"),
                "needs_review": 0,
                "split_reason": decision.reason,
                # 2.1 白名单九字段（D1）：单元级先给底，事实级再覆盖（拆条后各归各）
                **_unit_axis_fields(unit),
                **_collect_21_fields(fact),
            },
            route_confidence=unit_confidence,
        ))

    # 主干类型：含长期属性类事实（约束/习惯/偏好）→ persona，否则 fact。
    # 不用 episodic：1.x 规则「episodic 仅限动态维度」会把主干的静态维度统统剥掉，
    # 而 2.0 的主干恰恰要带静态维度（架构约束、偏好都属主干）。
    _has_static = any(str(f.get("type") or "").strip() in _PERSONA_TYPES for f in facts)
    # T-485 残余（2026-12-03）：main 单元 modality 优先保留 main_event 原值。
    # 此前只取 facts 众数：facts 为空 → unknown，模型原始 done/planned 到不了
    # item（valid_to 同源失效）。缺失/非法才回落 facts 众数（仍是 fact/unknown
    # 口径）；derivation 与 type 归一链不动。
    main_modality = l2_extraction._normalize_enum(
        main.get("modality"), l2_extraction.VALID_MODALITY, ""
    ) or _majority(
        [f.get("modality") for f in facts], l2_extraction.VALID_MODALITY, "unknown"
    )
    # D-43（T-520）：主干同源——先定 occurred_at / valid_to，再据此定 certainty
    main_occurred = str(main.get("occurred_at") or "").strip() or None
    main_valid_to = _valid_to_for(main_modality, main_occurred)
    main_record = _base_record(
        content=content,
        dims=dims,
        memory_type="persona" if _has_static else "fact",
        route=route or None,
        occurred_at=main_occurred,
        # 主干按生效 modality（main_event 原值优先）判有效期（与下面 extra.modality 同源）
        valid_to=main_valid_to,
        extra={
            "type": _unit_axis_type(unit),
            "subject": "self",
            # T-471：单元级 certainty 是 v029 的 stated/inferred 入口。此前硬编码
            # confirmed，即使 VALID_CERTAINTY 修好也会被这里吞掉（主干是多数记忆的
            # 落点，生产 346/346 全 confirmed 的直接原因之一）。
            # T-520（D-43）：planned 给不出 valid_to → 由 _certainty_for 降级 inferred。
            "certainty": "inferred" if need_review else _certainty_for(
                main_modality, main_valid_to, unit.get("certainty")),
            # 主干两轴取 unit 内 facts 的众数（主干是整段会话的摘要，两轴应代表
            # 这批事实的整体性质）；无 facts 时回落 fact/unknown。
            # need_review=1（降级待审）一律标 inferred——宁可漏注入不可错断言；
            # 正常项才取 facts 众数。
            "derivation": "inferred" if need_review else _majority(
                [f.get("derivation") for f in facts], l2_extraction.VALID_DERIVATION, "fact"),
            "modality": main_modality,
            "feeling": str(main.get("feeling") or "").strip() or None,
            "trait": trait or None,
            # D-68 软遗忘：单元级 forget 字段（2026-11-29 补——2.0 解析链此前整条丢弃，
            # 模型明明输出 {"topic":"前任","kind":"preference"}，落库却是 NULL，
            # 结果只记得「要求忘记」却不知道忘什么，遗忘机制等于空转）
            "forget": _forget_raw(unit),
            "needs_review": need_review,
            "l2_facts_json": json.dumps(
                {"facts": kept_facts, "causes": causes}, ensure_ascii=False
            ) if (kept_facts or causes) else None,
            "_route_reason": unit_reason,
            # 2.1 白名单九字段（D1）：主干字段随主干走（v027 挂在 main_event 上）；
            # 单元级（type_axis/scope/owner_role_id）后置覆盖——模型按提示词输出在顶层，
            # 此前整条被丢弃（2026-11-29 修复：生产 type_axis 非空 0 条）。
            **_collect_21_fields(main),
            **_unit_axis_fields(unit),
        },
        route_confidence=unit_confidence,
    )
    # W01 §2：单元上下文（ephemeral，仅在进程内传递，绝不落库）。
    # main_content 用**主干记录的实际 content**（已按 MAIN_MAX_CHARS 截断）——它是
    # 「主干这条记忆的文本」，causes 的 from/to 只有落到它上面才算映射成功；不把
    # 未截断原句混进来，否则库里 content 与边端点文本会不一致。
    unit_meta = {
        "unit_key": str(unit_key or ""),
        "main_content": content,
        "causes": [dict(c) for c in causes],
        # W05b：单元内事实文本（split 标记决定它归主干还是归自己的 side record）
        "facts": [dict(f) for f in fact_meta],
    }
    main_record[UNIT_META_KEY] = {**unit_meta, "role": "main"}
    for rec in side_records:
        rec[UNIT_META_KEY] = {**unit_meta, "role": "side"}
    return [main_record, *side_records]


def _majority(values: list, valid: set[str], default: str) -> str:
    """取一组轴值的众数（非法值忽略）；全空/全非法时回落 default。

    主干记录没有自己的 derivation——它是对整个 unit 的概括，所以 derivation
    按该 unit 内 facts 的多数意见定，避免「一条计划事实把整段标成 done」。
    modality 仅作 main_event 缺失/非法时的**回落**（T-485 残余：原值优先）。
    """
    from collections import Counter

    norm = [v for v in (l2_extraction._normalize_enum(x, valid, "") if x else "" for x in values) if v]
    if not norm:
        return default
    return Counter(norm).most_common(1)[0][0]

def _anon_unit_prefix() -> str:
    """无 source_ref / file_id 时的单元键前缀（进程内唯一；只在日志里露脸）。"""
    return f"anon-{uuid.uuid4().hex[:8]}"


def parse_scene_output(
    text: str,
    dimensions: list[dict],
    *,
    unit_key_prefix: str | None = None,
) -> list[dict[str, Any]]:
    """解析 2.0 L2 输出为记忆记录列表。

    Args:
        text: 模型原始输出（JSON 数组）
        dimensions: 维度注册表（用于归一与合法性校验）
        unit_key_prefix: 单元键前缀（W01 §2）。生产由提炼链传 file_id/块序兜底
            （见 l2_extraction._unit_key_prefix）；缺省生成进程内唯一的 anon 前缀，
            保证同一批解析内「主干 + 侧事实」共享同一 unit_key。

    Returns:
        记录列表，每条形如
        ``{content, dimensions, memory_type, priority, route, occurred_at, extra}``，
        ``extra`` 内含 2.0 元数据（type/subject/certainty/derivation/modality/
        feeling/trait/needs_review/l2_facts_json 等）。

    Raises:
        RefineError: JSON 无法解析（与 1.x 一致，由调用方走重试/降级）。
    """
    try:
        data = l2_extraction._extract_json_array(text)
    except (json.JSONDecodeError, ValueError) as e:
        raise l2_extraction.RefineError(f"JSON 解析失败: {e}") from e
    if not data:
        return []
    if not (isinstance(data[0], dict) and "main_event" in data[0]):
        # 1.x 结构 → 走旧解析，行为完全不变（向后兼容）
        return l2_extraction.parse_extraction_output(text, dimensions)

    records: list[dict[str, Any]] = []
    prefix = str(unit_key_prefix).strip() if unit_key_prefix else _anon_unit_prefix()
    for index, unit in enumerate(data):
        if not isinstance(unit, dict):
            continue
        # unit_key = 前缀 + 模型输出里的单元序号（跨块唯一：前缀含块序）
        records.extend(_flatten_unit(unit, dimensions, unit_key=f"{prefix}:{index}"))
    return records

# ---------- 记录 → 1.x 校验项（供 pipeline 复用既有落库路径） ----------

def records_to_items(
    records: list[dict[str, Any]], dimensions: list[dict]
) -> list[dict[str, Any]]:
    """把 `parse_scene_output` 的记录转成 `l2_extraction._validate_item` 的输入项并校验。

    保留 2.0 元数据（type/subject/certainty/derivation/modality/route 直接进 item，
    feeling/trait/needs_review/l2_facts_json 在校验后回填），其余走既有校验逻辑，
    保证落库路径与 1.x 完全一致。

    Args:
        records: `parse_scene_output` 的产物
        dimensions: 维度注册表

    Returns:
        校验通过的 item 列表（不合法项按 1.x 语义丢弃）。

    维度缺失的处理：D-23 要求「主干仍入库 + needs_review=1」，而 `_validate_item`
    在无有效维度时返回 None。这里给待审项一个兜底维度（优先 `status`，否则第一个
    动态维度），使它能落库、能被待审候选页查到，同时**不会进主注入块**。
    """
    fallback_dim = next(
        (d["id"] for d in dimensions if d["id"] == "status"), None
    ) or next(
        (d["id"] for d in dimensions if d.get("time_velocity") == "dynamic"), None
    ) or (dimensions[0]["id"] if dimensions else None)

    out: list[dict[str, Any]] = []
    for rec in records:
        extra = dict(rec.get("extra") or {})
        dims = list(rec.get("dimensions") or [])
        if not dims and fallback_dim:
            dims = [fallback_dim]
            extra["needs_review"] = 1
        item: dict[str, Any] = {
            "content": rec.get("content"),
            "dimensions": dims,
            "memory_type": rec.get("memory_type"),
            "priority": rec.get("priority"),
            "occurred_at": rec.get("occurred_at"),
            # 2026-11-03 修复：原这里硬编码 ``facts: []`` 且不带 supersedes，
            # 导致 2.0 解析链（默认开启）把 L1 解析出的原子事实三元组与替代意图
            # **全部丢掉**——supersession 联动与 facts 落库在 2.0 路径上静默失效
            # （1.x 委托路径的记录本来就带这两个键，白白被这里清空）。
            "facts": rec.get("facts") or [],
            "supersedes": rec.get("supersedes") or [],
        }
        # 路由优先取记录级（parse 时已判来源），其次 extra 里的拆分路由
        route = rec.get("route") or extra.get("route")
        if route is not None:
            item["route"] = route
        for key in ("type", "subject", "certainty", "derivation", "modality", "forget"):
            if extra.get(key) is not None:
                item[key] = extra[key]
        # 2.1 白名单九字段（D1）：extra（拆条收集）或记录级 → item；
        # 必须在校验**前**入 item，_validate_item 才能透传到 validated
        for k in l2_extraction.FIELDS_2_1:
            v = extra.get(k) if extra.get(k) is not None else rec.get(k)
            if v is not None:
                item[k] = v
        validated = l2_extraction._validate_item(item, dimensions)
        if validated is None:
            continue
        validated["feeling"] = extra.get("feeling")
        validated["trait"] = extra.get("trait")
        validated["needs_review"] = int(extra.get("needs_review") or 0)
        validated["l2_facts_json"] = extra.get("l2_facts_json")
        # W01 §2：单元上下文必须活到 L3（建边用）——它是 ephemeral 键，
        # 不在落库白名单里，_validate_item 不认识它，故在此单独透传。
        meta = rec.get(UNIT_META_KEY)
        if isinstance(meta, dict) and meta:
            validated[UNIT_META_KEY] = meta
        out.append(validated)
    return out
