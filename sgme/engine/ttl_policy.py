"""TTL 回填策略（T-205 C2 / v0.4 案 A 变体）—— 全项目单一实现。

历史包袱：此前 l3_adjudicate.py 与已退役的 scene_aggregate.py 各有一份
``_backfill_ttl``（同签名同语义），改一处漏一处即口径漂移（T-203 F1 同款教训）。
现收敛为本模块，由 l3_adjudicate 委托。

C2 规则（2026-09-25 用户批，v0.4 决策①）：
- **episodic = min(维度默认 TTL, 30d)**——不可一律 30d（会覆盖 status 7d
  反而延长事件流水污染）；打在无 TTL 静态维度时取 30d；
- **fact 取案 A 变体**：动态维度随维度默认 TTL（fact 不享受特权，TTL 由
  所属维度语义决定）；静态维度 90d（知识资产保留一个季度，防被 TTL 清掉）；
- **persona / instruction 不设**（维持旧行为：仅随动态维度默认，静态=NULL
  永不过期）——人格画像与技术偏好是长期资产；
- 记忆级显式 ttl_days 永远优先（调用方覆盖语义不变）；
- D21-33：ideas 退出维度轴后，原 ideas 强制 TTL=None 特判已删除；
- 一条记忆命中多个维度时取**最小** TTL（最严约束优先）；
- **T-475（2026-12-02）按 type_axis 分层**（设计总纲 §10.11）：semantic /
  procedural / convention 不按时间淘汰（分别由 SUPERSEDE / 证据门控 / 版本替换
  治理），episodic 仍按维度 TTL；
- **T-488（2026-12-03）卡模式灰度**（设计总纲 §30.12）：``ttl.card_mode.enabled``
  开启后整表切 ``CARD_MODE_TYPE_AXIS_DAYS``（semantic 永久 / episodic 90 /
  procedural 30 / convention 7 / state 7），state 由 route 放行入流水；
  开关关时 state 仍由 route S0 判 discard，TTL 层不另造规则。type_axis
  缺失/未知/2.0 中文七值始终回落上述旧规则。

expired 后仍可被 /v1/search 召回（检索只排除 rejected + valid_to 过滤），
退出注入即可满足「注入清爽」，知识不丢（v0.3 主线：TTL 降权不删）。
"""
from __future__ import annotations

from typing import Any

EPISODIC_MAX_TTL_DAYS = 30   # episodic 事件流水上限（天）
FACT_STATIC_TTL_DAYS = 90    # fact 打静态维度的保底 TTL（天）
_DYNAMIC_TYPES = ("persona", "instruction")

#: T-475 / 设计 §10.11：TTL 按 type_axis 分层。
#: 值语义：``inherit`` = 继续走 memory_type + 维度规则；``None`` = 不按时间淘汰；
#: 正整数 = 固定天数。未登记的类型（含 state / 2.0 中文七值）回落旧行为。
TYPE_AXIS_INHERIT = "inherit"
DEFAULT_TYPE_AXIS_DAYS: dict[str, int | str | None] = {
    "semantic": None,             # 不衰减，只被 SUPERSEDE
    "episodic": TYPE_AXIS_INHERIT,  # 按维度 TTL（status 7 / focus 30 / goals 90）
    "procedural": None,           # 证据门控（skill 状态机），不按时间淘汰
    "convention": None,           # 版本替换（supersede），不按时间淘汰
}

#: T-488 / 设计 §30.12（2026-12-03 拍板）：卡模式灰度开关开启后的分档表。
#: semantic 永久（identity 锚定）/ episodic 90d / procedural 30d /
#: convention 7d / state 7d（state 由 route 放行入流水，不再 discard）。
#: 开关关 = 走 ``DEFAULT_TYPE_AXIS_DAYS``（现行行为字节不变）。
CARD_MODE_TYPE_AXIS_DAYS: dict[str, int | str | None] = {
    "semantic": None,
    "episodic": 90,
    "procedural": 30,
    "convention": 7,
    "state": 7,
}


def _card_mode_enabled() -> bool:
    """读取卡模式灰度总开关（``ttl.card_mode.enabled``）。

    配置层已按开关整表替换 ``type_axis_days``（config._merge_ttl_config）；
    本函数只服务未显式传表的直接调用（如回溯补录），读取失败一律按关处理。
    """
    try:
        from sgme import config as cfg_mod

        return bool(cfg_mod.card_mode_enabled())
    except Exception:  # noqa: BLE001——开关读取失败绝不影响 TTL 推导
        return False


def _axis_policy(
    type_axis: str | None, type_axis_days: dict | None
) -> tuple[bool, int | None]:
    """解析 type_axis 分层配置。

    Returns:
        ``(分层是否命中, 固定天数)``：命中且固定天数为 None = 永不过期；
        命中且为整数 = 固定 TTL；未命中（``inherit``/未知/非法）= 走旧规则。
    """
    axis = str(type_axis or "").strip().lower()
    table = type_axis_days if isinstance(type_axis_days, dict) else DEFAULT_TYPE_AXIS_DAYS
    if not axis or axis not in table:
        return False, None
    policy = table[axis]
    if policy is None:
        return True, None
    if isinstance(policy, bool):
        return False, None
    if isinstance(policy, int):
        return (True, policy) if policy > 0 else (False, None)
    # string: inherit/dimension（配置可能来自 YAML 的自定义写法）
    if isinstance(policy, str) and policy.strip().lower() in ("inherit", "dimension"):
        return False, None
    return False, None  # 非法值 → 回落旧行为（不当 0 天）


def _legacy_ttl(
    ttl_days: int | None,
    dimension_ids: list[str],
    dimensions: list[dict],
    memory_type: str | None,
) -> int | None:
    """原有「memory_type + 维度默认」推导（type_axis 未分层时使用）。"""
    if ttl_days is not None:
        return ttl_days

    dim_map: dict[str, dict[str, Any]] = {d["id"]: d for d in dimensions}
    dim_ttls = [
        int(dim_map[d]["ttl_days"])
        for d in dimension_ids
        if d in dim_map and dim_map[d].get("ttl_days")
    ]

    if memory_type == "episodic":
        # min(维度默认, 30)：status 7d 维持语义；纯静态维度给 30d 上限
        base = min(dim_ttls) if dim_ttls else None
        return min(base, EPISODIC_MAX_TTL_DAYS) if base else EPISODIC_MAX_TTL_DAYS

    if memory_type == "fact":
        # 案 A 变体：动态维随维度 TTL；静态维 90d
        return min(dim_ttls) if dim_ttls else FACT_STATIC_TTL_DAYS

    # persona / instruction / 未知类型：旧行为——取任一动态维度默认（首个命中）
    for dim_id in dimension_ids:
        d = dim_map.get(dim_id)
        if d and d.get("ttl_days"):
            return d["ttl_days"]
    return None


def backfill_ttl(
    ttl_days: int | None,
    dimension_ids: list[str],
    dimensions: list[dict],
    memory_type: str | None = None,
    type_axis: str | None = None,
    type_axis_days: dict | None = None,
    card_mode: bool | None = None,
) -> int | None:
    """TTL 回填（记忆级显式值优先 → 按 type_axis 分层 → 按 memory_type + 维度）。

    Args:
        ttl_days: L1 输出的记忆级 TTL（非 None 直接返回，语义不变）。
        dimension_ids: 该记忆的维度标签 id 列表。
        dimensions: 注册表维度列表（含 ttl_days 默认值）。
        memory_type: 记忆类型（episodic/fact/persona/instruction；None 按旧行为）。
        type_axis: 2.1 类型轴（semantic/episodic/procedural/convention/state）。None/未知
            时回落旧行为——这是「默认行为不破坏」的兼容口。
        type_axis_days: 分层配置表；None 时用 ``DEFAULT_TYPE_AXIS_DAYS``。
        card_mode: T-488 卡模式灰度开关。True → 强制 §30.12 分档表；
            False → 用 ``type_axis_days``（现行口径）；None → 读配置开关
            （关则用 ``type_axis_days``，开则切卡模式表）。签名向后兼容。
    """
    # D21-33（2026-12-02）：ideas 已退出画像维度轴，原「含 ideas 维度强制 TTL=None」
    # 特判随之删除——历史 ideas 标签行按其它维度/记忆类型正常推导 TTL（不再延长）。

    if ttl_days is not None:
        return ttl_days

    if card_mode is None:
        use_card_mode = _card_mode_enabled()
    else:
        use_card_mode = bool(card_mode)
    table = CARD_MODE_TYPE_AXIS_DAYS if use_card_mode else type_axis_days

    hit, fixed = _axis_policy(type_axis, table)
    if hit:
        return fixed

    # episodic 轴即使配置为 inherit，也按 episodic 语义走（min(维度, 30)），
    # 不被 memory_type=fact 的静态 90d 规则覆盖——类型轴优先于旧记忆类型。
    if str(type_axis or "").strip().lower() == "episodic":
        return _legacy_ttl(ttl_days, dimension_ids, dimensions, "episodic")

    return _legacy_ttl(ttl_days, dimension_ids, dimensions, memory_type)
