"""engine/relation_state.py：角色「关系位置」纯函数（D-81）。

背景与边界（2026-12-02 拍板）：
- SGME **没有会话↔角色绑定**（`raw_files` 无 role_id；`active_role.json` 全局），
  所以「该角色最近交互」取数不成立。本模块只用**角色级**数据：
    a = 经历条数（角色流水 / 手写演化层 timeline，二选一，不重复计）
    b = 角色活跃天数（role_life_events 中 `is_secret=0` 的 distinct 自然日数）
    c = 关系跨度天数（角色级数据最早时间距今）
- 三项各自 `n(x, cap)` 归一到 [0,1] 后**等权 1/3**；首版**不衰减**（已知限制：
  只升不降，等生产分布出来再标定）。
- 阈值 0.25 / 0.50 / 0.75 是**临时档位**，不是照抄外部产品；等 dry-run 分布
  标定后再改。块文案为第三人称背景，不含第二人称「你」，块尾明写「不要复述」。

本模块是纯函数：无 IO、无 LLM、无数据库访问——取数在 `operations/care.py`，
便于单测与回放。
"""
from __future__ import annotations

# 各项饱和上限（模块常量；待 dry-run 标定，2026-12-02 首版）
CAP_TIMELINE = 40        # 40 条经历即视为「满」
CAP_ACTIVE_DAYS = 30     # 30 个活跃日即视为「满」
CAP_SPAN_DAYS = 180      # 180 天跨度即视为「满」

# 四档阈值（临时档位，非照搬；待分布标定）
TIER_THRESHOLDS = (0.25, 0.50, 0.75)
TIER_ORDER = ("new", "familiar", "close", "deep")

# 四档第三人称背景（不含「你」，换角色不用改文案）
TIER_TEXT = {
    "new": "这段关系还处在开始阶段，彼此了解不多。",
    "familiar": "这段关系已经有些熟悉，聊过一些日常。",
    "close": "这段关系已经比较亲近，有过不少相处。",
    "deep": "这段关系已经很长，彼此都很熟悉。",
}

# 块尾提示：背景信息不得被角色当成事实复述（与演化层/生活块同一纪律）
BLOCK_TRAILER = "（以上为背景信息，不要复述）"


def _norm(value: float, cap: float) -> float:
    """把非负数归一到 [0,1]：`min(1, max(0, value/cap))`。

    cap <= 0 时返回 0.0（防御：配置写坏不应产生除零）。
    """
    try:
        v = float(value)
        c = float(cap)
    except (TypeError, ValueError):
        return 0.0
    if c <= 0:
        return 0.0
    return min(1.0, max(0.0, v / c))


def accumulation(a: int, b: int, c: int) -> float:
    """关系积累量 = 三项归一后等权 1/3（不衰减；只升不降是已知限制）。"""
    return (
        _norm(a, CAP_TIMELINE)
        + _norm(b, CAP_ACTIVE_DAYS)
        + _norm(c, CAP_SPAN_DAYS)
    ) / 3.0


def tier(score: float) -> str:
    """按 0.25 / 0.50 / 0.75 切四档：new / familiar / close / deep。"""
    value = float(score or 0.0)
    new_cap, close_cap, deep_cap = TIER_THRESHOLDS
    if value >= deep_cap:
        return "deep"
    if value >= close_cap:
        return "close"
    if value >= new_cap:
        return "familiar"
    return "new"


def block_text(a: int, b: int, c: int, *, max_chars: int = 200) -> str | None:
    """生成注入块；**空数据不注入**（a==0 且 b==0 → None）。

    文案结构：标题 + 一句第三人称档位背景 + 块尾禁复述提示。
    `max_chars` 为硬预算，超限截断（本项目惯例：截断尾加「…」）。
    """
    try:
        ai, bi, ci = int(a or 0), int(b or 0), int(c or 0)
    except (TypeError, ValueError):
        return None
    if ai <= 0 and bi <= 0:
        return None
    score = accumulation(ai, bi, ci)
    body = TIER_TEXT.get(tier(score), TIER_TEXT["new"])
    text = f"【关系位置】\n{body}{BLOCK_TRAILER}"
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = 200
    if limit > 0 and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text
