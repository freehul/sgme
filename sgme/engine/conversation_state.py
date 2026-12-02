"""engine/conversation_state.py：角色冷场会话状态判断与修补闸（D-72）。

纯函数模块（无 IO / 无 LLM），供注入层在角色连续收到短回复时决定是否
触发一次「修补」（换话题 / 主动抛料）。

冷场判据（满足任一即 is_cold=True，按优先级给出唯一 reason）：
1. short_replies：最近 2 条用户消息都 <=6 字符且不含问号
2. assistant_monologue：最近 4 条里用户消息平均长度 <=8 且 assistant
   消息平均长度 >=100（答得多问得少）
3. greeting_filler：最近用户消息命中寒暄词表（完全匹配或只差标点）

修补闸：同一冷场信号最多修补 1 次——should_repair(state, already_repaired)
仅当 is_cold 且未修补过才放行。repair_hint 按 reason 给确定性中文提示
（同一 reason 恒返回同一字符串，便于测试与上层缓存）。
"""
from __future__ import annotations

import re
import string

# 判据 1：最近 N 条用户消息长度阈值（字符数，<=）
SHORT_USER_LEN = 6
# 判据 2：窗口大小（最近 4 条消息）
RECENT_WINDOW = 4
# 判据 2：窗口内用户消息平均长度上限（<=）
USER_AVG_LEN_MAX = 8
# 判据 2：窗口内 assistant 消息平均长度下限（>=）
ASSISTANT_AVG_LEN_MIN = 100

# 寒暄词表（完全匹配或只差标点命中）
GREETING_FILLERS = frozenset({
    "嗯", "哦", "好的", "好", "随便", "都行", "是吗", "哈哈", "在吗",
})

# 去除后参与词表比对的标点（中英文常用标点 + 空白）
_PUNCT = set(string.punctuation) | set("，。！？；：、""''（）《》…—·～ \t\r\n")


def _strip_punct(text: str) -> str:
    """去掉首尾标点与空白（只差标点即视为同一词）。"""
    return text.strip("".join(_PUNCT))


def _msg_len(content: str) -> int:
    """消息长度（按字符数，不做去空格等归一）。"""
    return len(content)


def _avg_len(messages: list[dict]) -> float:
    """消息列表的平均 content 长度；空列表返回 0.0。"""
    if not messages:
        return 0.0
    return sum(_msg_len(m.get("content") or "") for m in messages) / len(messages)


def assess(history: list[dict]) -> dict:
    """判断会话是否冷场。

    - history：会话消息列表，每条 {"role": "user"|"assistant", "content": str}，
      按时间正序
    - 返回 {"is_cold": bool, "reason": str, "signals": dict}
      reason ∈ {""|short_replies|assistant_monologue|greeting_filler}
      signals = {"user_avg_len": float, "assistant_avg_len": float,
                 "last_user_len": int}（按最近 RECENT_WINDOW 条窗口计算；
      无用户消息时 user_avg_len 为 0.0，last_user_len 为 0）
    """
    user_msgs = [m for m in history if m.get("role") == "user"]
    assistant_msgs = [m for m in history if m.get("role") == "assistant"]
    recent = history[-RECENT_WINDOW:]
    recent_users = [m for m in recent if m.get("role") == "user"]
    recent_assistants = [m for m in recent if m.get("role") == "assistant"]

    signals = {
        "user_avg_len": _avg_len(recent_users),
        "assistant_avg_len": _avg_len(recent_assistants),
        "last_user_len": _msg_len(user_msgs[-1]["content"]) if user_msgs else 0,
    }

    # 判据 1：最近 2 条用户消息都短且不含问号
    last_two_users = [m.get("content") or "" for m in user_msgs[-2:]]
    if (len(last_two_users) == 2
            and all(_msg_len(c) <= SHORT_USER_LEN and "?" not in c and "？" not in c
                    for c in last_two_users)):
        return {"is_cold": True, "reason": "short_replies", "signals": signals}

    # 判据 2：答得多问得少（窗口内用户均短、assistant 均长）
    if (recent_users and recent_assistants
            and signals["user_avg_len"] <= USER_AVG_LEN_MAX
            and signals["assistant_avg_len"] >= ASSISTANT_AVG_LEN_MIN):
        return {"is_cold": True, "reason": "assistant_monologue", "signals": signals}

    # 判据 3：最近用户消息命中寒暄词表（完全匹配或只差标点）
    if user_msgs:
        last_user = user_msgs[-1]["content"] or ""
        stripped = _strip_punct(last_user)
        if last_user in GREETING_FILLERS or stripped in GREETING_FILLERS:
            return {"is_cold": True, "reason": "greeting_filler", "signals": signals}

    return {"is_cold": False, "reason": "", "signals": signals}


def should_repair(state: dict, already_repaired: bool) -> bool:
    """修补闸：is_cold 且未修补过才放行（同一信号最多修补 1 次）。"""
    return bool(state.get("is_cold")) and not already_repaired


# 各 reason 对应的修补提示（确定性：同一 reason 恒返回同一字符串）
_REPAIR_HINTS = {
    "short_replies": "对方回得很短，换个具体话题，别追问",
    "assistant_monologue": "别一个人长篇输出，抛一个具体的小问题把对方拉回来",
    "greeting_filler": "对方只回了寒暄，主动抛出新话题或新消息，别停在原地",
}


def repair_hint(state: dict) -> str:
    """按 reason 返回给注入层的中文修补提示；不冷场返回空串。"""
    if not state.get("is_cold"):
        return ""
    return _REPAIR_HINTS.get(state.get("reason", ""), "")


# ---------------------------------------------------------------------------
# D-83 用户反应分类（纯函数；首版只分类，不接闸、不产注入）
# ---------------------------------------------------------------------------
# 范围边界（2026-12-02 拍板，条件 C）：
# - **不接 `should_repair`**：冷场修补的签名与语义保持原样；
# - **不产注入内容**：`boundary` 只记录标签，不生成任何文案（语义交 D-68 遗忘链路）；
# - **不做生产计数**：首版只交付纯函数 + 单测（生产 history 覆盖率不足）。
# 四个标签按优先级排序：边界 > 纠正 > 拒绝策略 > 接受。
REACTIONS: tuple[str, ...] = ("boundary", "rejected_strategy", "correction", "acceptance")
_REACTION_PRIORITY: tuple[str, ...] = ("boundary", "correction", "rejected_strategy", "acceptance")

# 否定语境前缀：`我不是说不要聊` 不是用户立边界
_NEG_PREFIXES = ("不是", "并非", "没有", "不是说", "并不是", "没说")
# D-68 遗忘请求词：同一句里的边界词交给遗忘链路，不重复记 boundary
_FORGET_RE = re.compile(r"忘掉|忘记|别记住|不要记|不用记|删掉|抹掉")
# 引用语境：引号内是转述，不是用户自己的表态
_QUOTED_RE = re.compile(r"""("[^"]*"|'[^']*'|「[^」]*」|『[^』]*』|“[^”]*”)""")

# 边界（别问了 / 不想聊 / 到此为止 / 别这样 / 越界 / 别管我）
_BOUNDARY_RE = re.compile(
    r"(?<![分特告识类级性])别(?:再)?(?:问|说|提|管|碰|叫)(?:了|我|这个|这件事)?"
    r"|不(?:想|要)(?:再)?(?:聊|说|谈|提|继续)"
    r"|到此为止|适可而止|够了|停下来"
    r"|(?:不要|别)(?:这样|这么)"
    r"|(?:有点|很|太)不舒服"
    r"|越界|侵犯(?:隐私|边界)|隐私"
    r"|别管我|不用你管"
)
# 拒绝策略（别讲道理 / 太官方 / 换个说法 / 没用）
_REJECTED_RE = re.compile(
    r"(?<![分特告识类级性])别(?:再)?(?:讲道理|说教|分析|评价|建议|用这种|这么)"
    r"|不要(?:再)?(?:讲道理|说教|分析|评价|建议)"
    r"|太(?:官方|假|机械|模板|敷衍)|像客服|模板化|敷衍"
    r"|换个(?:说法|方式|话题)"
    r"|(?:没用|不适用|不适合我|不合适)"
    r"|(?:这|那)(?:种|样)(?:说法|方式|语气)(?:太|很)?(?:官方|假|机械|模板|敷衍)"
)
# 纠正（你记错了 / 我说的是 / 其实是 / 更正）
_CORRECTION_RE = re.compile(
    r"(?:你|您)(?:记错|搞错|弄错|说错|理解错|听错|误会)了?"
    r"|不是(?:这个意思|那样|这么回事)"
    r"|我说的是|我的意思是|其实是|实际上是|更正|纠正|准确地说|应该是"
)
# 接受（谢谢 / 听你的 / 就按这个办 / 没问题；短语表见下）
_ACCEPT_RE = re.compile(r"谢谢|感谢|听你的|同意|就按(?:这个|这样)办|没问题")
_ACCEPT_PHRASES = frozenset({
    "好的", "好", "可以", "行", "嗯", "对", "是的", "没错", "没问题",
    "就这样", "明白了", "知道了", "收到", "好的就这样", "行吧", "可以吧",
})


def _compact(text: str) -> str:
    """去掉全部标点与空白，用于短语级接受判定。"""
    return "".join(ch for ch in (text or "") if ch not in _PUNCT)


def _negated(text: str, start: int) -> bool:
    """匹配点前 6 字内出现否定前缀 → 视为否定语境。"""
    window = text[max(0, start - 6):start]
    return any(neg in window for neg in _NEG_PREFIXES)


def _in_forget_sentence(text: str, pos: int) -> bool:
    """匹配点所在句（按句末标点/换行切）是否含 D-68 遗忘请求词。"""
    boundaries = "。！？!?；;\n"
    left = 0
    for i in range(pos - 1, -1, -1):
        if text[i] in boundaries:
            left = i + 1
            break
    right = len(text)
    for i in range(pos, len(text)):
        if text[i] in boundaries:
            right = i
            break
    return bool(_FORGET_RE.search(text[left:right]))


def classify_reaction(text: str) -> dict:
    """对用户消息做四标签纯正则分类（D-83）。

    返回 ``{"labels": [...], "primary": str|None}``：
    - labels 按优先级排序（boundary > correction > rejected_strategy > acceptance）；
    - 无命中 → labels=[]、primary=None；
    - 四条排除规则：否定语境 / 引用语境 / D-68 同句去重 / 长度闸（<2 或 >300 字）。

    **不产生任何文案**：调用方只能拿标签做观测或后续接线，不能直接注入。
    """
    empty = {"labels": [], "primary": None}
    raw = (text or "").strip()
    # ④ 长度闸：过短（单字寒暄）与过长（长文里正则不可靠）都不分类
    if len(raw) < 2 or len(raw) > 300:
        return empty
    # ② 引用语境：先剥掉引号内转述
    cleaned = _QUOTED_RE.sub("", raw)
    matched: set[str] = set()

    for label, pattern in (
        ("boundary", _BOUNDARY_RE),
        ("rejected_strategy", _REJECTED_RE),
        ("correction", _CORRECTION_RE),
    ):
        for m in pattern.finditer(cleaned):
            if label == "boundary" and (
                _negated(cleaned, m.start()) or _in_forget_sentence(cleaned, m.start())
            ):
                continue  # ① 否定语境 / ③ D-68 同句去重
            matched.add(label)
            break

    # 接受：短语表（去标点后全等）或显式致谢/同意
    if _compact(cleaned) in _ACCEPT_PHRASES or _ACCEPT_RE.search(cleaned):
        matched.add("acceptance")

    labels = [label for label in _REACTION_PRIORITY if label in matched]
    return {"labels": labels, "primary": labels[0] if labels else None}
