# -*- coding: utf-8 -*-
"""engine/route_rules.py：零 LLM 六值路由判定（SGME 2.1 WP3，方案 §2.1 / §2.4 / §3.4 / §10.2）。

定位（B-1「唯一判定流程」）
--------------------------
``decide_route(item)`` 是 SGME 2.1 对「候选信息该去哪」的**唯一**规则判定入口：

- 零 LLM：全部判据都是字符级/正则级可执行规则（S-1 修复——第四类 discard 必须规则可判，
  不许模型「感觉没价值」）；
- 六值 route 枚举：``memory / wiki / skill / project / discard / constraint``（附录 E-2）；
  **2.1 目标收缩后新产出只用 ``memory`` / ``discard`` / ``project`` / ``PENDING_ROUTE``**，
  其余三值保留枚举只为历史数据可读；
  外加哨兵 ``PENDING_ROUTE``——判不了的一律进人工分类队列（routing_inbox，
  pending_kind='route'），**绝不静默丢，也绝不猜**（G-B3：ideas 创意类已定案「不猜交人工」）；
- 判定顺序：S0 遗忘 → 非法输入 → state → raw 产物 → 项目 → 绑情境（Q1）→ 不绑情境（Q2）→ 兜底。

2.1 目标收缩（2026-12-09 用户定稿）
-----------------------------------
判定只回答一个问题：**这段内容里有没有「关于这个人」的事实**。有 → ``memory``；没有 → 空
（``discard`` / ``no_person_subject``）。判据是「主体是不是人」，不是「内容是不是技术」——
技术语境里的价值观 / 经历 / 对 agent 的要求（convention）照样提炼，纯技术事实与方法一律判空。

``wiki`` / ``skill`` / ``constraint`` 三个去向**新产出不再产生**（枚举保留，仅为历史数据可读）；
技术沉淀改由用户在该会话显式触发（agent 调 ``wiki_page_add`` / ``skill_put``），
不再由提炼模型分流与提名（D-99）。

⚠️ 本层只拿得到 ``(type, scope)``，拿不到「主体是不是人」的信号——真正的拦截主力是提示词
（v032 / v033）；规则层是兜底，按「技术内容的典型 (type, scope) 组合」判空。

判定树（伪代码，2.1 目标收缩后）
-------------------------------
::

    decide_route(item):
        content 为空 / item 非法                → PENDING_ROUTE
        ① ideas 标签 或 type=想法/idea          → PENDING_ROUTE idea_requires_user   # 不许 discard
        ② type=state（一次性中间态）            → discard state_not_longterm
                                                   （T-488 卡模式开时改判 memory state_stream，TTL 7d）
        ③ Q3 raw 产物：命令行 / 报错栈 / 代码原文 → PENDING_ROUTE raw_artifact_pending_route
                                                  （D21-29：超出冻结四类，不得自造 discard）
        ④ 旧标签 projects/tasks / 项目类型      → project project_status（§10.2 矩阵）
        ⑤ Q1 绑情境（scope ∈ user/agent/project 或「我的…」self 归属）：
              type=convention / 约束·习惯       → memory（2.1 收缩：原 constraint，不写 agent 配置）
              type=procedural                   → PENDING_ROUTE illegal_combination（非法组合不猜）
              type=semantic                     → memory
              type=episodic                     → memory；**project 且正文无人标识
                                                  → discard no_person_subject（T-509 补丁）**
              type 缺失（2.0 存量）：约束措辞 → memory；时间锚 → memory；其余 → memory
          # 绑情境的事实/属性/要求一律 memory（10 格表：semantic/episodic/convention × 三 scope）
        ⑥ Q2 不绑情境 → 有 type_axis 时先按联合查表直判：
              semantic  + none                  → discard no_person_subject（2.1 收缩：原 wiki）
              episodic  + none                  → memory episodic（episodic_none，G-B1 例外）；
                                                  **无人物标识 → discard no_person_subject**
              procedural+ none                  → discard no_person_subject（2.1 收缩：原 skill）
              convention+ none                  → PENDING_ROUTE illegal_combination（10 格表无此格）
          # 类型轴缺失（2.0 存量）才走形态启发式（优先级：经历 > 方法/科普 > 事实）
              第一人称 + 时间锚                  → memory episodic（G-B1 无主经历例外）
              步骤连接词 / 可执行动作 / 可验证产出 → discard no_person_subject（2.1 收缩：原 skill）
              助手主动科普（未回答用户提问）      → discard no_person_subject（2.1 收缩：原 PENDING）
              事实句式（是/属于/指的是…）        → discard no_person_subject（2.1 收缩：原 wiki）
        ⑦ 第四类 discard（无信息量块，§3.4 用户裁定②）：
              四条判据【全不命中】才 discard：①第一人称代词 ②系动词（是/有/在/会/能）
              ③步骤连接词（先/再/然后/最后）④URL 或文件路径；
              任一命中 → PENDING_ROUTE（判不了不许 discard）

双轴兼容（2.0 → 2.1 过渡期）
----------------------------
类型输入同时接受 2.1 五值 ``type_axis``（semantic/episodic/procedural/convention/state）
与 2.0 七值 ``type``（约束/习惯/偏好/状态/事实/经验/想法），经 ``_TYPE_ALIASES`` 归一；
两轴并存期 ``type_axis`` 优先。scope 只认 2.1 四值（user/agent/project/none），
2.0 存量无 scope → 按「不绑情境」走 Q2 形态判定。

10 格联合查表示例（+ PENDING + 兜底；2.1 目标收缩后）
------------------------------------------------------
    >>> decide_route({"type": "semantic",   "scope": "user",    "content": "用户喜欢深色主题"})[0]
    'memory'
    >>> decide_route({"type": "semantic",   "scope": "agent",   "content": "我倾向用简洁的回复风格"})[0]
    'memory'
    >>> decide_route({"type": "semantic",   "scope": "project", "content": "SGME 的 /data 目录挂载在独立磁盘上"})[0]
    'memory'
    >>> decide_route({"type": "semantic",   "scope": "none",    "content": "SQLite 的 WAL 模式指的是一种日志机制"})[0]
    'discard'          # 2.1 收缩：原 wiki → 空（技术事实，无人主体）
    >>> decide_route({"type": "episodic",   "scope": "user",    "content": "用户上次因为空库踩过坑"})[0]
    'memory'
    >>> decide_route({"type": "episodic",   "scope": "agent",   "content": "我今天被骂了一次"})[0]
    'memory'
    >>> decide_route({"type": "episodic",   "scope": "project", "content": "上周三 SGME 曾因锁超时宕机"})[0]
    'memory'
    >>> decide_route({"type": "episodic",   "scope": "none",    "content": "那次事故当时我们只能整夜回滚"})[0]
    'memory'
    >>> decide_route({"type": "procedural", "scope": "none",    "content": "先备份再迁移，最后重启服务验证"})[0]
    'discard'          # 2.1 收缩：原 skill → 空（技术方法，无人主体）
    >>> decide_route({"type": "convention", "scope": "user",    "content": "所有回复必须用中文"})[0]
    'memory'           # 2.1 收缩：原 constraint → memory（不写 agent 配置）
    >>> decide_route({"type": "convention", "scope": "agent",   "content": "所有 agent 一律不得跳过测试提交"})[0]
    'memory'
    >>> decide_route({"tags": ["ideas"], "content": "做一个自动浇花的机器人"})[0]
    'PENDING_ROUTE'
    >>> decide_route({"type": "procedural", "scope": "user",    "content": "先备份再迁移"})[0]
    'PENDING_ROUTE'
"""
from __future__ import annotations

import re

#: PENDING_ROUTE 哨兵：判不了该去哪 → 落 routing_inbox（pending_kind='route'）等人工分类。
#: 不是六值之一，调用方必须把它与六值显式区分（F-4：两个 PENDING 分开）。
PENDING_ROUTE: str = "PENDING_ROUTE"

#: 2.1 六值 route（附录 E-2；顺序仅作文档用途）
ROUTE_VALUES: tuple[str, ...] = (
    "memory", "wiki", "skill", "project", "discard", "constraint",
)

#: D21-29：discard 的四个冻结来源（V2.2 §3.4）——机器锁，超出即 PENDING_ROUTE。
#: 值 = `decide_route` 返回的 route_reason；`forget_request` 已由 T-472 在 S0 接线，
#: `near_duplicate` 由近重复拦截接线；此处登记来源，禁止在别处新造 discard 原因。
DISCARD_REASONS: frozenset[str] = frozenset({
    "state_not_longterm",   # 来源 1：type=state（一次性中间态；T-488 卡模式开时放行入流水）
    "forget_request",       # 来源 2：用户明确要求忘记（S0，T-472 已接线）
    "near_duplicate",       # 来源 3：近重复且被隔离（相似度 ≥0.92 且主条存在）
    "no_information",       # 来源 4：无信息量块（四条字符级判据全不命中）
    # 来源 5（2.1 目标收缩，2026-12-09 / D-98）：没有「关于这个人」的主体——
    # 技术事实与方法一律判空。主力拦截在提示词（v032/v033），本层按 (type, scope)
    # 典型组合兜底：semantic+none / procedural+none，以及形态启发式的事实/方法/科普形态。
    "no_person_subject",
})

# ---------- 类型轴归一（双轴并存期：2.1 type_axis 优先，2.0 七值兼容） ----------
_TYPE_ALIASES: dict[str, str] = {
    # 2.1 五值（原样）
    "semantic": "semantic",
    "episodic": "episodic",
    "procedural": "procedural",
    "convention": "convention",
    "state": "state",
    # 2.0 七值（中文）→ 2.1 语义
    "约束": "convention",
    "习惯": "convention",
    "偏好": "semantic",
    "事实": "semantic",
    "经验": "episodic",
    "状态": "state",
    "想法": "idea",
    # 常见英文写法兜底
    "fact": "semantic",
    "preference": "semantic",
    "experience": "episodic",
    "habit": "convention",
    "method": "procedural",
    "idea": "idea",
    # ---- 2.0 存量类型（2026-12-10 审计补；**新链路不再产出**）----
    # 背景：全库 active 里 `persona` 4,655 条、`instruction` 98 条都不在本表，
    # 走「未知 type」的形态启发式 → persona 73.5% / instruction 66.3% 被判 discard。
    # 两者语义都是「对 agent 行为的要求/习惯」→ convention。
    # ⚠️ **禁止用本判据回扫重判存量**（见 docs/research/审计-2.1判据对存量影响面-20261210.md）：
    # 存量几乎全部缺 scope，重判会丢约七成或造成 inbox 洪泛。
    "persona": "convention",
    "instruction": "convention",
}

#: 绑情境的 scope 白名单（Q1 判据）；none / 缺失 / 未知 → 不绑情境
_BOUND_SCOPES: tuple[str, ...] = ("user", "agent", "project")

# ---------- §3.4 第四类 discard 的四条判据（任一命中 → PENDING_ROUTE） ----------

# ① 第一人称代词（中文按字匹配；英文按词边界，防 my/us 误中长单词）
_FIRST_PERSON_RE = re.compile(
    r"我|你|他|她|它|我们|你们|他们|她们|它们|\b(?:I|we|my|me|our|us)\b", re.IGNORECASE,
)
# ② 系动词（规范原文写死的五个字，子串匹配）
_COPULA_CHARS: tuple[str, ...] = ("是", "有", "在", "会", "能")
# ③ 步骤连接词（规范原文写死的四个词）
_FOURTH_CLASS_STEPS: tuple[str, ...] = ("先", "再", "然后", "最后")
# ④ URL 或文件路径（http/域名/盘符/常见 unix 目录/常见文件后缀）
_URL_PATH_RE = re.compile(
    r"https?://|www\.|[A-Za-z]:[\\/]"
    r"|/(?:usr|var|etc|home|opt|data|tmp|app|root|Users|api|v1)/"
    r"|[\w\-]+\.(?:py|js|ts|jsx|tsx|md|json|yaml|yml|txt|sh|bat|ps1|db|csv|log|html|css)\b",
)

# ---------- Q2 形态判据 ----------

# 经历：第一人称 + 时间锚（两者同时命中才判 episodic）
_TIME_ANCHOR_RE = re.compile(
    r"今天|昨天|前天|刚才|当时|上次|上个月|上周|去年|今年|早上|上午|中午|下午|傍晚|晚上|凌晨"
    r"|周[一二三四五六日天]|\d{4}-\d{2}-\d{2}|\d+月\d+[日号]|半小时前|几分钟前|小时前",
)
# 方法：步骤连接词（判据=能照着做）
_STEP_CONNECTORS: tuple[str, ...] = (
    "先", "再", "然后", "最后", "首先", "接着", "第一步", "第二步", "第三步", "步骤",
)
# 方法：可执行动作（祈使动词；英文带尾随空格防误中子串）
_ACTION_VERBS: tuple[str, ...] = (
    "打开", "运行", "执行", "安装", "卸载", "配置", "设置", "添加", "删除", "重启",
    "切换", "点击", "输入", "调用", "启动", "停止", "编译", "部署",
    "run ", "install ", "execute", "restart ", "deploy ", "click ", "config ",
)
# 方法：可验证产出（做完怎么算成功）
_OUTPUT_MARKS: tuple[str, ...] = (
    "验证", "确认", "成功标志", "即表示", "应输出", "应返回", "返回值", "预期结果", "退出码",
)
# 事实：事实句式（X 是/属于/指的是 Y）
_FACT_MARKS: tuple[str, ...] = (
    "指的是", "是指", "属于", "称为", "叫做", "意味着", "包括", "定义为", "表示", "是",
)
# Q3 助手主动科普的句式（配合 speaker=assistant 判定）
_LECTURE_MARKS: tuple[str, ...] = (
    "是指", "指的是", "是一种", "叫做", "被称为", "通常", "一般而言", "定义为", "属于",
)

# ---------- Q1a 约束措辞（type 缺失的 2.0 存量兜底） ----------
_CONSTRAINT_MARKS: tuple[str, ...] = (
    "必须", "务必", "禁止", "不要", "不能", "不得", "一定要", "一律", "只能",
)

# ---------- Q1 self 归属（显式 scope 缺失时的绑情境补充判据） ----------
_SELF_ATTRIBUTION_RE = re.compile(r"我的|我们的")

# ---------- Q3 raw 产物判据（命令 / 报错栈 / 代码原文） ----------
_HAS_CHINESE_RE = re.compile(r"[\u4e00-\u9fff]")
_STACK_MARKS: tuple[str, ...] = (
    "Traceback (most recent call last)",
    "Exception in thread",
    "NullPointerException",
    "Segmentation fault",
    "SyntaxError",
    "Stack trace",
)
_CMD_START_RE = re.compile(
    r"^(?:sudo\s+)?(?:npm|npx|pnpm|yarn|pip3?|python3?|node|git|curl|wget|docker|kubectl"
    r"|make|cmake|cargo|go|mvn|gradle|bash|sh|ls|cd|mkdir|rm|cp|mv|cat|echo)\b",
)


def _normalize_type(raw: object) -> str:
    """类型轴归一：2.1 五值 / 2.0 七值 / 英文别名 → 内部语义值；未知值原样返回。"""
    if raw is None:
        return ""
    value = str(raw).strip().lower()
    return _TYPE_ALIASES.get(value, value)


def _normalize_scope(raw: object) -> str:
    """scope 归一：只认 2.1 四值；None/缺失/未知 → 空串（按不绑情境走 Q2）。"""
    if raw is None:
        return ""
    value = str(raw).strip().lower()
    return value if value in (*_BOUND_SCOPES, "none") else ""


def _collect_tags(item: dict) -> set[str]:
    """tags/dimensions 归一为小写字符串集合（ideas 标签与旧标签 projects/tasks 检测用）。"""
    raw = item.get("tags") or item.get("dimensions") or []
    if isinstance(raw, str):
        raw = [p for p in raw.split(",") if p.strip()]
    return {str(t).strip().lower() for t in raw if str(t).strip()}


def _is_raw_artifact(content: str) -> bool:
    """Q3：命令原文 / 报错栈 / 代码原文 → raw_artifact（§3.4 第二类 discard 判据）。

    - 正文含代码围栏（```）或典型报错栈标记 → 直接判；
    - 纯 ASCII 内容（无任何中文字符）且首行是常见命令开头 → 工具调用原文，判。
      有中文叙述的内容不套命令前缀判据（「git rebase 要小心」是经验不是原文）。
    """
    if "```" in content:
        return True
    if any(mark in content for mark in _STACK_MARKS):
        return True
    if not _HAS_CHINESE_RE.search(content):
        for line in content.splitlines():
            line = line.strip()
            if line:
                return bool(_CMD_START_RE.match(line))
    return False


def _is_episodic_form(content: str) -> bool:
    """Q2 经历判据：第一人称代词 + 时间锚同时命中。"""
    return bool(_FIRST_PERSON_RE.search(content) and _TIME_ANCHOR_RE.search(content))


def _is_procedural_form(content: str) -> bool:
    """Q2 方法判据（§5.4）：步骤连接词，或「可执行动作 + 可验证产出」组合。

    单个动作动词不足以判方法（叙述里带一个动词太常见）；要求步骤词直接命中，
    或动作动词 ≥2 个 / 动作动词与产出标记同时出现。
    """
    if any(w in content for w in _STEP_CONNECTORS):
        return True
    verbs = sum(1 for v in _ACTION_VERBS if v in content)
    marks = sum(1 for m in _OUTPUT_MARKS if m in content)
    return verbs >= 2 or (verbs >= 1 and marks >= 1)


def _is_fact_form(content: str) -> bool:
    """Q2 事实判据：事实句式（X 是/属于/指的是 Y）。「是什么」→ wiki。"""
    return any(mark in content for mark in _FACT_MARKS)


def _is_assistant_lecture(item: dict, content: str) -> bool:
    """Q3：助手主动科普（用户没问）→ discard。

    只有当条目明确标记说话方为 assistant/agent（speaker/source_role/role）时才启用：
    无说话方信息时不猜（宁进 PENDING_ROUTE）。助手复述用户的话（含第一人称）不算科普。
    """
    speaker = str(
        item.get("speaker") or item.get("source_role") or item.get("role") or ""
    ).strip().lower()
    if speaker not in ("assistant", "agent", "ai"):
        return False
    if _FIRST_PERSON_RE.search(content):
        return False  # 第一人称 = 助手自己的经历/态度，不是科普
    return any(mark in content for mark in _LECTURE_MARKS)


def _is_information_free(content: str) -> bool:
    """§3.4 第四类 discard 判据（可执行版）：**四条全不命中**才是无信息量块。

    ① 第一人称代词 ② 系动词（是/有/在/会/能）③ 步骤连接词（先/再/然后/最后）
    ④ URL 或文件路径。任一命中 → 有信息量（返回 False，调用方落 PENDING_ROUTE）。
    """
    if _FIRST_PERSON_RE.search(content):
        return False
    if any(c in content for c in _COPULA_CHARS):
        return False
    if any(w in content for w in _FOURTH_CLASS_STEPS):
        return False
    if _URL_PATH_RE.search(content):
        return False
    return True


#: 人物标识（**T-509 补丁，2026-12-09 用户拍板**）：`episodic + project/none` 只有在
#: 正文提到人时才放行。理由（实测）：模型把「今天把 pg 到 16」判成 `episodic/project`，
#: 而 10 格表对该格**放行 memory** → 技术内容只要包装成「经历」就能绕过收缩，这是
#: 交接文件标明、本轮探针实测确认的唯一后门。人称代词之外还要认亲属/身边人称谓，
#: 否则「父亲下周三要去医院复查」会被误判成无人（它没有「他/她」）。
_PERSON_MARKERS: tuple[str, ...] = (
    "父亲", "母亲", "爸爸", "妈妈", "爸", "妈", "媳妇", "老婆", "丈夫", "老公",
    "儿子", "女儿", "孩子", "家人", "家里", "爷爷", "奶奶", "姥爷", "姥姥",
    "哥哥", "姐姐", "弟弟", "妹妹", "叔叔", "阿姨", "舅舅", "姑姑", "岳父", "岳母",
    "同事", "老板", "领导", "朋友", "医生", "护士", "老师", "客户", "室友",
)


def _has_person_subject(content: str) -> bool:
    """正文里有没有「人」的标识（人称代词 / 亲属·身边人称谓）。

    T-509 补丁：只用于 `episodic + project/none` 的后门拦截——这两格是「无主经历例外」
    和「项目经历」的落点，表本身放行 memory，必须由本函数补一道「到底有没有人」。
    """
    if _FIRST_PERSON_RE.search(content):
        return True
    return any(m in content for m in _PERSON_MARKERS)


def _discard(reason: str, confidence: float) -> tuple[str, str, float]:
    """唯一的 discard 出口（D21-29 机器锁）：来源不在冻结四类 → 自动降为 PENDING_ROUTE。

    新增 discard 来源必须先在 ``DISCARD_REASONS`` 登记并过设计审查；漏登记不会
    静默丢弃，而是 fail-closed 进人工分类队列（「超出即 PENDING_ROUTE」）。
    """
    if reason not in DISCARD_REASONS:
        return (PENDING_ROUTE, reason, 0.5)
    return ("discard", reason, confidence)


def _is_forget_request(item: dict) -> bool:
    """S0 软遗忘判据（D-68 / T-472）：任一显式信号成立即遗忘请求。

    覆盖三种来路，避免只认一种键造成「L2 已判、规则层不认」：

    1. ``memory_type == "forget_request"``：L2 解析后的主路径（``_validate_item``
       在 forget.topic/kind 非空时强制改类型）；
    2. ``forget`` 字典里 topic/kind 非空：模型原样输出、尚未归一化时；
    3. ``forget_topic`` / ``forget_kind`` 列：已落库行做 shadow 对比时。

    空占位 ``{"topic": None, "kind": None}`` 不算（模型习惯性填写，D-68 两次
    实测都踩过）；``type`` 也接受 ``forget_request``——``routing._shadow_item``
    会用 memory_type 兜底填充 type。
    """
    if str(item.get("memory_type") or "").strip().lower() == "forget_request":
        return True
    if str(item.get("type_axis") or item.get("type") or "").strip().lower() == "forget_request":
        return True
    forget = item.get("forget")
    if isinstance(forget, dict) and any(
        str(forget.get(k) or "").strip() for k in ("topic", "kind")
    ):
        return True
    return bool(
        str(item.get("forget_topic") or "").strip()
        or str(item.get("forget_kind") or "").strip()
    )


def _card_mode_enabled() -> bool:
    """读取卡模式灰度总开关（拿不到 item/cfg 的判定层用；失败按关）。"""
    try:
        from sgme.config import card_mode_enabled

        return bool(card_mode_enabled())
    except Exception:  # noqa: BLE001——开关读取失败绝不影响路由判定
        return False


def decide_route(item: dict, card_mode: bool | None = None) -> tuple[str, str, float]:
    """零 LLM 判定一条候选信息的六值路由（B-1 唯一判定流程，见模块 docstring）。

    Args:
        item: 候选信息字典。识别的键（全部可选，缺失按兜底判据走）：
            - ``content``（str）：正文，判定的主要输入；
            - ``type_axis`` / ``type``（str）：2.1 五值或 2.0 七值，type_axis 优先；
            - ``scope``（str）：user / agent / project / none；
            - ``tags`` / ``dimensions``（list[str] | str）：标签（ideas / projects / tasks）；
            - ``speaker`` / ``source_role`` / ``role``（str）：说话方（assistant 科普判定）；
            - ``memory_type`` / ``forget`` / ``forget_topic`` / ``forget_kind``：软遗忘
              信号（S0 短路，见 ``_is_forget_request``）。
        card_mode: T-488 卡模式灰度开关。None（缺省）= 读配置
            ``ttl.card_mode.enabled``；开 = state 放行入流水（route=memory，
            reason=state_stream），关 = 维持 state→discard。

    Returns:
        ``(route, reason, confidence)`` 三元组：

        - route：六值 ``memory/wiki/skill/project/discard/constraint`` 或哨兵
          ``PENDING_ROUTE``（落 routing_inbox pending_kind='route' 等人工分类）；
        - reason：机器可读英文短语（写入 routing_inbox.route_reason）；
        - confidence：0-1 判定置信度（PENDING_ROUTE 恒为低值或 1.0 的「确定要人工」）。

    不抛异常：非法输入（None / 非字典 / 空正文）一律返回 PENDING_ROUTE——
    路由判定是流水线旁路，绝不让脏数据打断提炼主流程。
    """
    # ⓪ 非法输入不抛：一律 PENDING_ROUTE 交人工（守门不是本层职责）
    if not isinstance(item, dict):
        return (PENDING_ROUTE, "invalid_input", 0.5)
    content = str(item.get("content") or "").strip()
    if not content:
        return (PENDING_ROUTE, "empty_content", 0.5)

    # Ⓢ S0 软遗忘短路（T-472）：用户明确要求忘记 → 直接 discard（来源 2）。
    # 必须排在 ideas / state / 全部形态判据之前——遗忘请求是用户指令，
    # 任何标签或类型都不能把它放回长期池；规则层直接判，不依赖 L2 兜底。
    if _is_forget_request(item):
        return _discard("forget_request", 0.95)

    tags = _collect_tags(item)
    type_axis = _normalize_type(item.get("type_axis") or item.get("type"))
    scope = _normalize_scope(item.get("scope"))

    # ① ideas 标签 / 创意类 → PENDING_ROUTE（G-B3 定案：不猜交人工，**不许 discard**）
    if "ideas" in tags or type_axis == "idea":
        return (PENDING_ROUTE, "idea_requires_user", 1.0)

    # ② type=state：一次性中间态默认 discard（§2.3；§3.4 冻结来源 1）。
    # T-488 卡模式：开关开时 state 入流水（route=memory，TTL 由 ttl_policy
    # 按 type_axis=state 分 7d），不再 discard；开关关仍走冻结来源 1。
    if type_axis == "state":
        enabled = _card_mode_enabled() if card_mode is None else bool(card_mode)
        if not enabled:
            return _discard("state_not_longterm", 0.9)
        return ("memory", "state_stream", 0.9)

    # ③ Q3：命令原文 / 报错栈 / 代码原文 —— D21-29 起不属于冻结四类，不许 discard，
    #    落 PENDING_ROUTE 交人工（route_reason 保留判据来源，供误判率统计）。
    if _is_raw_artifact(content):
        return (PENDING_ROUTE, "raw_artifact_pending_route", 0.6)

    # ④ 项目状态（§10.2 矩阵：旧标签 projects/tasks / 项目类型）→ project
    if type_axis == "project" or tags & {"projects", "tasks"}:
        return ("project", "project_status", 0.85)

    # ⑤ Q1：内容是否绑定情境（显式 scope，或明确的 self 归属「我的…」）
    bound_scope = scope if scope in _BOUND_SCOPES else (
        "user" if _SELF_ATTRIBUTION_RE.search(content) else None
    )
    if bound_scope is not None:
        # Q1a：约束 / 规则类 → constraint（§2.5：铁律独立层，不进记忆池不进技能库）
        if type_axis == "convention":
            # 2.1 收缩（D-98）：对 agent 的要求落 Memory，不写 agent 配置
            # （决策 4：由模型判定，不让用户手工配）
            return ("memory", "convention_bound", 0.95)
        if type_axis == "procedural":
            # §2.4：非法组合（procedural+user/agent/project）直接拒绝，不猜
            return (PENDING_ROUTE, "illegal_combination", 0.5)
        if type_axis == "semantic":
            return ("memory", "semantic_bound", 0.95)
        if type_axis == "episodic":
            # T-509 补丁：episodic + project 无人标识 → 空（技术事件包装成「项目经历」的后门）
            if bound_scope == "project" and not _has_person_subject(content):
                return _discard("no_person_subject", 0.8)
            return ("memory", "episodic_bound", 0.95)
        # 类型轴缺失（2.0 存量）：按内容判据兜底；绑情境的事实/属性一律 memory
        if any(m in content for m in _CONSTRAINT_MARKS):
            # 2.1 收缩（D-98）：约束措辞同样是「关于这个人」的要求 → memory
            return ("memory", "convention_markers_bound", 0.8)
        if _TIME_ANCHOR_RE.search(content):
            return ("memory", "episodic_bound_form", 0.8)
        return ("memory", "semantic_bound_form", 0.8)

    # ⑥ 不绑情境：有 2.1 type 时先按 §2.4 联合查表直判（类型轴优先于形态启发式）。
    #    D21-28：convention 只允许 user/agent/project，与 none 组合是非法格，不猜。
    if type_axis == "semantic":
        # 2.1 收缩（D-98）：**显式** scope=none 的事实 = 无人主体的技术内容 → 空（原 wiki）
        #
        # P2′（审查 2026-12-10）：`scope` 缺失/未知 ≠「不关于人」，只是**模型没标**。
        # 原实现在这里一律 discard，等于把「判据缺失」当成「无人主体」——实测受害者：
        # 「用户叫<姓名>，英文名<英文名>…在某市做后端开发」（memory_type=fact → semantic，
        # scope IS NULL）被判定 discard，切 enforce 时身份事实直接丢失。
        # 按硬规则 1「判不了不许猜」：缺失/未知 → PENDING_ROUTE 入 routing_inbox 交人工，
        # 不进记忆池也不丢（可经人工判回）。
        # 注意：D-98 的 10 格表以「模型已填 scope」为前提，本分支补的是前提缺失的兜底，
        # **不修改表里任何一格**（显式 none 仍按原格 discard）。
        raw_scope = str(item.get("scope") or "").strip().lower()
        if raw_scope != "none":
            return (PENDING_ROUTE, "scope_unknown", 0.5)
        return _discard("no_person_subject", 0.9)
    if type_axis == "episodic":
        # G-B1 例外保留：episodic+none 允许落 memory（记 source_ref）——
        # 但正文必须提到人（T-509 补丁）；否则「今天把 pg 升到 16」这类无主技术事件
        # 会被当成「经历」直接进池，10 格表拦不住。
        if not _has_person_subject(content):
            return _discard("no_person_subject", 0.85)
        return ("memory", "episodic_none", 0.9)
    if type_axis == "procedural":
        # 2.1 收缩（D-98）：可复用方法 = 技术方法，无人主体 → 空（原 skill；技能靠用户显式沉淀）
        return _discard("no_person_subject", 0.9)
    if type_axis == "convention":
        return (PENDING_ROUTE, "illegal_combination", 0.5)

    # ⑦ 类型轴缺失（2.0 存量）→ Q2 形态判定（N-4 优先级：经历 > 方法 > 事实）
    if _is_episodic_form(content):
        # G-B1：无主经历例外，episodic 允许 scope=none 落 memory（记 source_ref）
        return ("memory", "episodic_form", 0.8)
    if _is_procedural_form(content):
        # 2.1 收缩（D-98）：形态判据命中的方法同属技术内容 → 空（原 skill）
        return _discard("no_person_subject", 0.8)
    if _is_assistant_lecture(item, content):
        # 2.1 收缩（D-98）：助手主动科普 = 无人主体的技术内容 → 空（原 PENDING，不再灌 inbox）
        return _discard("no_person_subject", 0.8)
    if _is_fact_form(content):
        # 2.1 收缩（D-98）：事实句式且无第一人称主体 → 空（原 wiki）
        return _discard("no_person_subject", 0.8)

    # ⑧ 第四类 discard（无信息量块）：四条全不命中才 discard，任一命中 → PENDING_ROUTE
    #    （§3.4 用户裁定②：判不了的一律 PENDING_ROUTE，不许 discard）
    if _is_information_free(content):
        return _discard("no_information", 0.85)
    return (PENDING_ROUTE, "unclassified", 0.5)


__all__ = [
    "DISCARD_REASONS",
    "PENDING_ROUTE",
    "ROUTE_VALUES",
    "decide_route",
]
