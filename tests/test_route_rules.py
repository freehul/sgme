# -*- coding: utf-8 -*-
"""tests/test_route_rules.py：零 LLM 六值路由判定（2.1 WP3，方案 §2.1/§2.4/§3.4）。

验收：
1. §2.4 联合查表 9 种合法组合逐条断言（semantic/episodic × 4 scope + procedural+none）
   + convention×user/agent → constraint
2. ideas 标签 / 想法类型 → PENDING_ROUTE（G-B3：不许 discard）
3. 非法组合（procedural+user）→ PENDING_ROUTE（不猜）
4. Q2 形态判据：方法=步骤连接词/可执行动作；经历=第一人称+时间锚；事实=事实句式 → wiki
5. D21-29：discard 只认冻结四类；助手科普 / raw 产物超出四类 → PENDING_ROUTE
6. 第四类 discard：四条判据全不命中才 discard；任一命中（URL/路径）→ PENDING_ROUTE
7. D21-28 联合查表：convention 只允许 user/agent/project；convention/procedural+none 不落 Skill
8. 非法输入不抛（None / 非字典 / 空正文 → PENDING_ROUTE）
"""

from __future__ import annotations

import pytest

from sgme.engine.route_rules import PENDING_ROUTE, decide_route


# ---------- §2.4 联合查表：9 种合法组合 + convention ----------

def test_semantic_user_agent_project_all_memory():
    """semantic 绑情境（user/agent/project）→ memory（§2.4 查表前三行）。"""
    for scope in ("user", "agent", "project"):
        route, reason, conf = decide_route({
            "type": "semantic", "scope": scope,
            "content": "SGME 的 /data 目录挂载在独立磁盘上",
        })
        assert route == "memory", (scope, reason)
        assert reason == "semantic_bound" and 0.0 < conf <= 1.0


def test_semantic_none_wiki():
    """semantic 不绑情境 → wiki（脱离情境的事实归知识库）。"""
    route, reason, _ = decide_route({
        "type": "semantic", "scope": "none",
        "content": "SQLite 的 WAL 模式指的是一种并发日志机制",
    })
    assert route == "wiki" and reason == "semantic_none"


def test_episodic_all_scopes_memory():
    """episodic 全 scope → memory，含 none（G-B1 无主经历例外）。"""
    for scope in ("user", "agent", "project", "none"):
        route, reason, _ = decide_route({
            "type": "episodic", "scope": scope,
            "content": "那次事故当时我们只能整夜回滚，结果服务停了两小时",
        })
        assert route == "memory", (scope, reason)


def test_procedural_none_skill():
    """procedural+none → skill（D-36：方法归属 → 提名指针的判定入口）。"""
    route, reason, _ = decide_route({
        "type": "procedural", "scope": "none",
        "content": "先备份再迁移，最后重启服务并确认状态正常",
    })
    assert route == "skill" and reason == "procedural_none"


def test_convention_user_agent_constraint():
    """convention 绑情境 → constraint（Q1a：铁律独立层，§2.5）。"""
    for scope in ("user", "agent"):
        route, reason, _ = decide_route({
            "type": "convention", "scope": scope,
            "content": "所有回复必须用中文",
        })
        assert route == "constraint" and reason == "convention_bound"


def test_procedural_bound_is_illegal_combo_pending():
    """非法组合（procedural+user）直接拒绝不猜（§2.4）。"""
    route, reason, _ = decide_route({
        "type": "procedural", "scope": "user",
        "content": "先备份再迁移",
    })
    assert route == PENDING_ROUTE and reason == "illegal_combination"


# ---------- D21-28：类型轴 + scope 联合查表（有 type 时以表为准，不被启发式插队） ----------

def test_convention_bound_never_skill():
    """约束层独立：convention 绑情境时即便带步骤词也只进 Constraint，不进 Skill。"""
    route, reason, _ = decide_route({
        "type": "convention", "scope": "user",
        "content": "改代码前先给我列文件清单，然后再动手",
    })
    assert route == "constraint" and reason == "convention_bound"


def test_convention_none_is_illegal_combination():
    """convention 只允许 user/agent/project；scope=none → 非法组合，不猜（§2.4 12 格表）。"""
    for content in ("所有回复必须用中文", "改代码前先给我列文件清单"):
        route, reason, _ = decide_route({"type": "convention", "content": content})
        assert route == PENDING_ROUTE and reason == "illegal_combination", content


def test_procedural_none_skill_by_table():
    """procedural+none → Skill（查表直判，不依赖步骤词命中）。"""
    route, reason, _ = decide_route({
        "type": "procedural", "scope": "none", "content": "git rebase 冲突处理",
    })
    assert route == "skill" and reason == "procedural_none"


def test_semantic_none_wiki_by_table():
    """semantic+none → wiki（查表直判，不依赖事实句式命中）。"""
    route, reason, _ = decide_route({
        "type": "semantic", "scope": "none", "content": "深色模式对眼睛更友好",
    })
    assert route == "wiki" and reason == "semantic_none"


def test_episodic_none_memory_by_table():
    """episodic+none → memory（G-B1 无主经历例外，查表直判）。"""
    route, reason, _ = decide_route({
        "type": "episodic", "scope": "none", "content": "那次事故只能整夜回滚",
    })
    assert route == "memory" and reason == "episodic_none"


# ---------- ideas → PENDING_ROUTE（不许 discard） ----------

def test_ideas_tag_goes_pending_not_discard():
    """ideas 标签 → PENDING_ROUTE + idea_requires_user（G-B3 定案）。"""
    route, reason, _ = decide_route({
        "tags": ["ideas"], "content": "做一个自动浇花的机器人",
    })
    assert route == PENDING_ROUTE and reason == "idea_requires_user"


def test_idea_type_2_0_alias_goes_pending():
    """2.0 类型「想法」→ 同样 PENDING_ROUTE（双轴兼容）。"""
    route, reason, _ = decide_route({"type": "想法", "content": "也许可以把入口做成语音的"})
    assert route == PENDING_ROUTE and reason == "idea_requires_user"


# ---------- 2.0 七值兼容 / state / 旧标签 ----------

def test_2_0_types_compat():
    """2.0 七值别名归一：约束→constraint（绑情境）、事实→wiki（不绑情境）。"""
    route, _, _ = decide_route({"type": "约束", "scope": "user", "content": "提交前必须跑测试"})
    assert route == "constraint"
    route, _, _ = decide_route({"type": "事实", "content": "Redis 属于内存数据库"})
    assert route == "wiki"


def test_state_discard():
    """type=state → discard（§3.4 第一类：一次性中间态不落长期）。"""
    route, reason, _ = decide_route({"type": "state", "content": "这次临时用了 curl 而不是 python"})
    assert route == "discard" and reason == "state_not_longterm"


def test_legacy_project_tags_route_project():
    """旧标签 projects/tasks → project（§10.2 迁移矩阵）。"""
    route, reason, _ = decide_route({"tags": ["projects"], "content": "SGME 的 WP3 还没合入"})
    assert route == "project" and reason == "project_status"


# ---------- Q2 形态判据（类型轴缺失的兜底） ----------

def test_method_form_by_step_words():
    """方法判据=步骤连接词（无类型轴 → skill）。"""
    route, reason, _ = decide_route({"content": "先停服务，然后改配置，再启动，最后验证日志"})
    assert route == "skill" and reason == "procedural_form"


def test_episodic_form_first_person_plus_time_anchor():
    """经历判据=第一人称+时间锚（无类型轴 → memory）。"""
    route, reason, _ = decide_route({"content": "我今天把数据库搞挂了"})
    assert route == "memory" and reason == "episodic_form"


def test_fact_form_wiki():
    """事实句式（表示/是/属于）→ wiki。"""
    route, reason, _ = decide_route({"content": "HTTP 404 表示资源不存在"})
    assert route == "wiki" and reason == "fact_form"


# ---------- D21-29：discard 只认冻结四类，超出一律 PENDING_ROUTE ----------

def test_assistant_lecture_goes_pending_not_discard():
    """助手主动科普超出冻结四类 → PENDING_ROUTE（D21-29，不许自造 discard 来源）。"""
    route, reason, _ = decide_route({
        "speaker": "assistant",
        "content": "Redis 是一种内存键值数据库，通常用作缓存层",
    })
    assert route == PENDING_ROUTE and reason == "assistant_lecture_pending_route"


def test_assistant_first_person_not_lecture():
    """助手第一人称经历不算科普（不 discard）。"""
    route, _, _ = decide_route({
        "speaker": "assistant", "content": "我今天重构了路由模块",
    })
    assert route == "memory"  # 第一人称+时间锚 → episodic


def test_raw_artifact_goes_pending_not_discard():
    """报错栈 / 命令原文 / 代码原文超出冻结四类 → PENDING_ROUTE（D21-29）。"""
    for content in (
        "Traceback (most recent call last):\n  File \"main.py\", line 1",
        "npm install -g pnpm",
        "```python\nprint('hello')\n```",
    ):
        route, reason, _ = decide_route({"content": content})
        assert route == PENDING_ROUTE and reason == "raw_artifact_pending_route", content


def test_discard_reasons_are_within_frozen_four():
    """机器锁：任何 discard 的 route_reason 必须落在冻结四类内（D21-29）。"""
    from sgme.engine.route_rules import DISCARD_REASONS

    assert DISCARD_REASONS == frozenset({
        "state_not_longterm", "forget_request", "near_duplicate", "no_information",
    })
    samples = [
        {"type": "state", "content": "这次临时用了 curl 而不是 python"},
        {"content": "完成"},
        {"content": "　　"},  # 全角空白
        {"content": "npm install -g pnpm"},
        {"speaker": "assistant", "content": "Redis 是一种内存键值数据库"},
        {"content": "Traceback (most recent call last):\n  File \"main.py\", line 1"},
        {"tags": ["ideas"], "content": "做个机器人"},
        {"type": "convention", "content": "所有回复必须用中文"},
    ]
    for item in samples:
        route, reason, _ = decide_route(item)
        if route == "discard":
            assert reason in DISCARD_REASONS, (item, reason)


def test_unregistered_discard_reason_fails_closed():
    """未在 DISCARD_REASONS 登记的来源不得 discard，自动降 PENDING_ROUTE（D21-29 机器锁）。"""
    from sgme.engine.route_rules import _discard

    route, reason, _ = _discard("made_up_source", 0.9)
    assert route == PENDING_ROUTE and reason == "made_up_source"


# ---------- 第四类 discard（§3.4：四条全不命中才 discard） ----------

def test_information_free_discard():
    """四条判据全不命中（无第一人称/无系动词/无步骤词/无URL路径）→ discard。"""
    route, reason, _ = decide_route({"content": "完成"})
    assert route == "discard" and reason == "no_information"


def test_any_negation_hit_goes_pending():
    """任一判据命中（URL/路径）→ PENDING_ROUTE，不许 discard（§3.4 用户裁定②）。"""
    route, reason, _ = decide_route({"content": "GET /api/v1/users 200 12ms"})
    assert route == PENDING_ROUTE and reason == "unclassified"


# ---------- T-472：S0 软遗忘请求短路（来源 2）----------

def test_forget_request_memory_type_discards_at_s0():
    """memory_type=forget_request 在规则层直接 discard，不再依赖 L2/LLM 兜底。"""
    route, reason, conf = decide_route({
        "memory_type": "forget_request",
        "content": "用户要求不再主动提及某主题（内容已按遗忘请求处理）",
    })
    assert route == "discard" and reason == "forget_request"
    assert conf >= 0.9


def test_forget_payload_with_topic_discards_at_s0():
    """结构化 forget.topic / forget.kind 非空 → 遗忘请求（空占位不算）。"""
    route, reason, _ = decide_route({
        "content": "用户要求不再主动提及某主题",
        "forget": {"topic": "前公司名称", "kind": "detail"},
    })
    assert route == "discard" and reason == "forget_request"


def test_forget_topic_column_discards_at_s0():
    """落库行只有 forget_topic/forget_kind 两列时也要认（shadow 对比路径）。"""
    route, reason, _ = decide_route({
        "content": "用户要求不再主动提及某主题",
        "forget_topic": "某个话题",
    })
    assert route == "discard" and reason == "forget_request"


def test_empty_forget_placeholder_is_not_forget_request():
    """模型习惯性填 {'topic': None, 'kind': None} 的空占位不是遗忘请求。"""
    route, reason, _ = decide_route({
        "type": "semantic", "scope": "user",
        "content": "用户偏好全程中文沟通",
        "forget": {"topic": None, "kind": None},
    })
    assert route == "memory" and reason == "semantic_bound"


def test_forget_request_wins_over_ideas_and_state():
    """S0 先于 ① ideas / ② state：遗忘请求绝不能因标签或类型被放回长期池。"""
    for item in (
        {"memory_type": "forget_request", "tags": ["ideas"], "content": "用户不想再提这个想法"},
        {"memory_type": "forget_request", "type_axis": "state", "content": "用户要求忘记刚才的偏好"},
    ):
        route, reason, _ = decide_route(item)
        assert route == "discard" and reason == "forget_request", item


# ---------- 非法输入不抛 ----------

def test_invalid_inputs_return_pending_not_raise():
    """None / 非字典 / 空正文 → PENDING_ROUTE，绝不抛异常（旁路纪律）。"""
    assert decide_route(None) == (PENDING_ROUTE, "invalid_input", 0.5)
    assert decide_route({"content": "   "}) == (PENDING_ROUTE, "empty_content", 0.5)
    for bad in ([], "text", 42):
        route, _, _ = decide_route(bad)  # type: ignore[arg-type]
        assert route == PENDING_ROUTE


def test_route_values_are_within_frozen_six():
    """六值冻结断言：所有非 PENDING 落点都在附录 E-2 六值内。"""
    from sgme.engine.route_rules import ROUTE_VALUES

    samples = [
        {"type": "semantic", "scope": "user", "content": "用户喜欢中文"},
        {"type": "semantic", "scope": "none", "content": "WAL 模式指的是一种日志机制"},
        {"type": "procedural", "scope": "none", "content": "先备份再迁移"},
        {"type": "convention", "scope": "user", "content": "必须用中文"},
        {"type": "state", "content": "这次临时用了 curl"},
        {"tags": ["projects"], "content": "WP3 还没合入"},
        {"content": "完成"},
        {"tags": ["ideas"], "content": "做个机器人"},
    ]
    for item in samples:
        route, _, _ = decide_route(item)
        assert route in ROUTE_VALUES or route == PENDING_ROUTE
