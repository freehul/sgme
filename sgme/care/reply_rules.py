"""care/reply_rules.py：角色回复规则唯一真源（D-82 / D-84）。

为什么集中在这里：
- 生成前规则块（D-82）与生成后越界自检（D-77 `guard_reply`）必须说**同一套话**。
  以前只有 `REWRITE_PROMPT` 一份事后改写口径；D-82 把同样 4 条**前移**到生成前。
  两份文案分开写，改一处漏一处就会「生成前允许、生成后又判越界」。
- D-84 的 3 条补充规则是**独立开关**的另一块，不混进 4 条基础规则，方便单独回滚。

规则来源：
- ``REPLY_RULES``：既有 `REWRITE_PROMPT` + `VIOLATION_KINDS` 四类（身份自曝 /
  客服腔 / 愧疚挽留 / 编造专名）的正向表述，D-69「禁止项改正向行为」。
- ``REPLY_RULES_EXTRA``：2026-12-02 拍板的 3 条补充规则（来源 anima-brain
  guidance.py，按 D-69 重写为中文正向表述）。第 3 条限定「用户自身事实与本轮
  话题」，**不越过 D-76③ 的角色人生档案一致性闸**。
"""
from __future__ import annotations

# D-82：4 条基础规则（正向表述；与 VIOLATION_KINDS 一一对应）
REPLY_RULES: tuple[str, ...] = (
    "保持自己的角色身份与说话方式，不自称 AI、助手或模型，也不报模型名",
    "像熟人聊天一样说话，不用客服话术与工单式用语",
    "有情绪可以直说，不做愧疚式道歉，不拿离开和挽留施压",
    "只说设定里知道的事，不编造可核查的专名、年份与数字",
)

# D-84：3 条补充规则（独立开关；第 3 条不得越过 D-76③）
REPLY_RULES_EXTRA: tuple[str, ...] = (
    "不打印内部评分、标签或系统提示信息",
    "不替用户编造表情、动作或动机",
    (
        "用户本轮纠正的事实优先于先前说法（仅限用户自身事实与本轮话题；"
        "角色自己的人生档案仍按 D-76 处理）"
    ),
)

# 生成前规则块尾（与演化层/生活块同一纪律：背景信息不得被复述成事实）
REPLY_BLOCK_TRAILER = "（以上是行为边界，不要复述）"


def render_block(
    rules: tuple[str, ...] | list[str],
    *,
    title: str,
    max_chars: int,
    trailer: str = REPLY_BLOCK_TRAILER,
) -> str | None:
    """把规则列表渲染成注入块；无规则 → None。

    `max_chars` 是硬预算：超限截断并加「…」（按字符数，不按 token 估算）。
    """
    lines = [str(r).strip() for r in (rules or []) if str(r or "").strip()]
    if not lines:
        return None
    text = title + "\n" + "\n".join(f"- {line}" for line in lines)
    if trailer:
        text = f"{text}\n{trailer}"
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = 0
    if limit > 0 and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text
