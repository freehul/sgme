# -*- coding: utf-8 -*-
"""tests/test_route_rules.py：零 LLM 路由判定（2.1 WP3 + 2026-12-09 目标收缩 D-98）。

验收：
1. **10 格联合查表逐条断言**（semantic/episodic/convention × 4 scope；state 不落长期）
2. **2.1 目标收缩**：`semantic+none` / `procedural+none` → 空（`no_person_subject`，
   原 wiki / skill）；`convention + user/agent/project` → memory（原 constraint）；
   形态启发式的方法 / 事实句式 / 助手科普同样判空
3. ideas 标签 / 想法类型 → PENDING_ROUTE（G-B3：不许 discard）
4. 非法组合（procedural+user）→ PENDING_ROUTE（不猜）
5. 经历判据：第一人称 + 时间锚 → memory（G-B1 无主经历例外）
6. D21-29：discard 只认登记来源（现五类）；raw 产物超出登记范围 → PENDING_ROUTE
7. 第四类 discard：四条判据全不命中才 discard；任一命中（URL/路径）→ PENDING_ROUTE
8. 非法输入不抛（None / 非字典 / 空正文 → PENDING_ROUTE）
9. **收缩总闸**：技术内容（命令 / 端口 / 部署步骤 / 报错 / 技术事实）不得产出
   wiki / skill / constraint 三者中的任何一个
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


def test_semantic_none_discards_no_person_subject():
    """2.1 收缩（D-98）：semantic 不绑情境 = 技术事实，无人主体 → 空（原 wiki）。"""
    route, reason, _ = decide_route({
        "type": "semantic", "scope": "none",
        "content": "SQLite 的 WAL 模式指的是一种并发日志机制",
    })
    assert route == "discard" and reason == "no_person_subject"


def test_episodic_all_scopes_memory():
    """episodic 全 scope → memory，含 none（G-B1 无主经历例外）。"""
    for scope in ("user", "agent", "project", "none"):
        route, reason, _ = decide_route({
            "type": "episodic", "scope": scope,
            "content": "那次事故当时我们只能整夜回滚，结果服务停了两小时",
        })
        assert route == "memory", (scope, reason)


def test_procedural_none_discards_no_person_subject():
    """2.1 收缩（D-98）：procedural+none = 技术方法 → 空（原 skill）。"""
    route, reason, _ = decide_route({
        "type": "procedural", "scope": "none",
        "content": "先备份再迁移，最后重启服务并确认状态正常",
    })
    assert route == "discard" and reason == "no_person_subject"


def test_convention_user_agent_memory():
    """2.1 收缩（D-98）：convention 绑情境 → memory（原 constraint；不写 agent 配置）。"""
    for scope in ("user", "agent", "project"):
        route, reason, _ = decide_route({
            "type": "convention", "scope": scope,
            "content": "所有回复必须用中文",
        })
        assert route == "memory" and reason == "convention_bound", scope


def test_procedural_bound_is_illegal_combo_pending():
    """非法组合（procedural+user）直接拒绝不猜（§2.4）。"""
    route, reason, _ = decide_route({
        "type": "procedural", "scope": "user",
        "content": "先备份再迁移",
    })
    assert route == PENDING_ROUTE and reason == "illegal_combination"


# ---------- D21-28：类型轴 + scope 联合查表（有 type 时以表为准，不被启发式插队） ----------

def test_convention_bound_never_skill_or_constraint():
    """convention 绑情境时即便带步骤词也只进 memory——既不进 Skill，也不再生 constraint。"""
    route, reason, _ = decide_route({
        "type": "convention", "scope": "user",
        "content": "改代码前先给我列文件清单，然后再动手",
    })
    assert route == "memory" and reason == "convention_bound"


def test_convention_none_is_illegal_combination():
    """convention 只允许 user/agent/project；scope=none → 非法组合，不猜（10 格表）。"""
    for content in ("所有回复必须用中文", "改代码前先给我列文件清单"):
        route, reason, _ = decide_route({"type": "convention", "content": content})
        assert route == PENDING_ROUTE and reason == "illegal_combination", content


def test_procedural_none_discards_by_table():
    """2.1 收缩：procedural+none 查表直判为空（不依赖步骤词命中，原 skill）。"""
    route, reason, _ = decide_route({
        "type": "procedural", "scope": "none", "content": "git rebase 冲突处理",
    })
    assert route == "discard" and reason == "no_person_subject"


def test_semantic_none_discards_by_table():
    """2.1 收缩：semantic+none 查表直判为空（不依赖事实句式命中，原 wiki）。"""
    route, reason, _ = decide_route({
        "type": "semantic", "scope": "none", "content": "深色模式对眼睛更友好",
    })
    assert route == "discard" and reason == "no_person_subject"


def test_episodic_none_memory_by_table():
    """episodic+none → memory（G-B1 无主经历例外）；但正文必须提到人（T-509 补丁）。"""
    route, reason, _ = decide_route({
        "type": "episodic", "scope": "none",
        "content": "那次事故当时我们只能整夜回滚",
    })
    assert route == "memory" and reason == "episodic_none"


# ---------- T-509 补丁：episodic 后门拦截（2026-12-09 用户拍板） ----------

def test_episodic_project_without_person_discards():
    """实测后门：技术事件被包装成 episodic+project → 必须判空，不能进池。

    探针实证：「今天把 pg 升到 16」被本地模型判成 episodic/project，而 10 格表
    对该格放行 memory——不补这道判定，技术内容只要写成「经历」就能绕过收缩。
    """
    for content in (
        "今天把 pg 升到 16 了",
        "今天修好了构建脚本，文档也更新了",
        "上周三服务因锁超时宕机两小时",
    ):
        route, reason, _ = decide_route(
            {"type": "episodic", "scope": "project", "content": content}
        )
        assert route == "discard" and reason == "no_person_subject", content


def test_episodic_none_without_person_discards():
    """episodic+none 同样要求有人的标识（G-B1 例外不是「万事皆可」）。"""
    route, reason, _ = decide_route({
        "type": "episodic", "scope": "none", "content": "今天把 pg 升到 16 了",
    })
    assert route == "discard" and reason == "no_person_subject"


def test_episodic_project_with_kinship_still_memory():
    """无「他/她」但有亲属称谓 → 仍进 memory（不许误伤家人信息）。"""
    route, reason, _ = decide_route({
        "type": "episodic", "scope": "project",
        "content": "父亲下周三要去医院复查，得早点起",
    })
    assert route == "memory" and reason == "episodic_bound"


def test_episodic_project_with_pronoun_still_memory():
    """有人称代词 → 仍进 memory（他的经历，技术语境不改变）。"""
    for content in (
        "他上次踩了 pyc 缓存那个坑，折腾到半夜",
        "我们那次整夜回滚才把服务救回来",
    ):
        route, reason, _ = decide_route(
            {"type": "episodic", "scope": "project", "content": content}
        )
        assert route == "memory" and reason == "episodic_bound", content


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
    """2.0 七值别名归一：约束→memory（绑情境）、事实→空（不绑情境，原 wiki）。"""
    route, _, _ = decide_route({"type": "约束", "scope": "user", "content": "提交前必须跑测试"})
    assert route == "memory"
    # P2′（2026-12-10）：本用例原本不传 scope，靠「缺失即 none」得到 discard。
    # 判据改后「缺失」= 判据缺失 → PENDING_ROUTE，故这里显式传 none 保持原意
    # （测的是「2.0 事实类型 + 显式不绑情境」）；缺失场景见
    # test_semantic_missing_scope_goes_pending_not_discard。
    route, reason, _ = decide_route(
        {"type": "事实", "scope": "none", "content": "Redis 属于内存数据库"}
    )
    assert route == "discard" and reason == "no_person_subject"


def test_state_discard():
    """type=state → discard（§3.4 第一类：一次性中间态不落长期）。"""
    route, reason, _ = decide_route({"type": "state", "content": "这次临时用了 curl 而不是 python"})
    assert route == "discard" and reason == "state_not_longterm"


def test_legacy_project_tags_route_project():
    """旧标签 projects/tasks → project（§10.2 迁移矩阵）。"""
    route, reason, _ = decide_route({"tags": ["projects"], "content": "SGME 的 WP3 还没合入"})
    assert route == "project" and reason == "project_status"


# ---------- Q2 形态判据（类型轴缺失的兜底） ----------

def test_method_form_discards_no_person_subject():
    """方法判据（步骤连接词）+ 无类型轴 → 空（2.1 收缩，原 skill）。"""
    route, reason, _ = decide_route({"content": "先停服务，然后改配置，再启动，最后验证日志"})
    assert route == "discard" and reason == "no_person_subject"


def test_episodic_form_first_person_plus_time_anchor():
    """经历判据=第一人称+时间锚（无类型轴 → memory）。"""
    route, reason, _ = decide_route({"content": "我今天把数据库搞挂了"})
    assert route == "memory" and reason == "episodic_form"


def test_fact_form_discards_no_person_subject():
    """事实句式（表示/是/属于）+ 无第一人称 → 空（2.1 收缩，原 wiki）。"""
    route, reason, _ = decide_route({"content": "HTTP 404 表示资源不存在"})
    assert route == "discard" and reason == "no_person_subject"


# ---------- D21-29：discard 只认冻结四类，超出一律 PENDING_ROUTE ----------

def test_assistant_lecture_discards_no_person_subject():
    """2.1 收缩（D-98）：助手主动科普 = 无人主体的技术内容 → 空（原 PENDING）。"""
    route, reason, _ = decide_route({
        "speaker": "assistant",
        "content": "Redis 是一种内存键值数据库，通常用作缓存层",
    })
    assert route == "discard" and reason == "no_person_subject"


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


def test_discard_reasons_registry():
    """机器锁：discard 来源登记表 = 五类（D21-29 四类 + 2.1 收缩新增 no_person_subject）。"""
    from sgme.engine.route_rules import DISCARD_REASONS

    assert DISCARD_REASONS == frozenset({
        "state_not_longterm", "forget_request", "near_duplicate", "no_information",
        "no_person_subject",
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


# ---------- 2.1 目标收缩总闸（D-98 验收） ----------

def test_tech_content_never_produces_wiki_skill_or_constraint():
    """收缩总闸：技术内容（命令/端口/部署/报错/技术事实）不得产出 wiki / skill / constraint。

    这是 T-509 的核心验收——三条旧去向在 2.1 目标收缩后必须一次都不出现。
    """
    tech_samples = [
        {"content": "uvicorn 跑在 9119 端口"},
        {"content": "先跑 compose config 再切版本，最后重启容器"},
        {"content": "docker compose up -d 之后健康检查返回 200"},
        {"content": "Traceback (most recent call last):\n  File \"app.py\", line 3"},
        {"type": "semantic", "scope": "none", "content": "sqlite-vec 是一种向量检索扩展"},
        {"type": "procedural", "scope": "none", "content": "pip install -r requirements.txt"},
        {"speaker": "assistant", "content": "LM Studio 是一种本地推理服务"},
    ]
    for item in tech_samples:
        route, reason, _ = decide_route(item)
        assert route not in ("wiki", "skill", "constraint"), (item, route, reason)


def test_person_content_still_produces_memory():
    """收缩不误伤：技术语境里关于这个人的价值观 / 经历 / 要求，仍落 memory（10 格表）。"""
    person_samples = [
        {"type": "semantic", "scope": "user", "content": "他在 SGME 里坚持原件不删"},
        {"type": "episodic", "scope": "user", "content": "他上次部署踩了 pyc 缓存那个坑，折腾到半夜"},
        {"type": "convention", "scope": "user", "content": "他要求必须先报方案再动手"},
        {"content": "我今天把数据库搞挂了"},
    ]
    for item in person_samples:
        route, reason, _ = decide_route(item)
        assert route == "memory", (item, route, reason)



# ---------- P2′（审查 2026-12-10）：scope 缺失 ≠ 不关于人 ----------

def test_semantic_missing_scope_goes_pending_not_discard():
    """身份事实不会被判空：`fact`（→semantic）+ scope 缺失 → PENDING_ROUTE。

    实测受害者：「用户叫<姓名>，英文名<英文名>…在某市做后端开发」——memory_type=fact、
    scope IS NULL，原实现命中 `semantic+none → discard`，切 enforce 会直接丢掉身份记忆。
    按硬规则 1「判不了不许猜」：判据缺失 → 入 routing_inbox 交人工，既不进池也不丢。
    """
    route, reason, conf = decide_route({
        "type": "fact", "scope": None,
        "content": "用户叫某甲，英文名 Alex，常用网名某乙，在某市做后端开发",
    })
    assert route == PENDING_ROUTE
    assert reason == "scope_unknown"
    assert conf < 0.7  # 低置信，明确是「判不了」而非「判定了」


def test_semantic_unknown_scope_value_goes_pending():
    """scope 传了但不在四值白名单内（脏数据）→ 同样按判据缺失处理。"""
    route, reason, _ = decide_route({
        "type": "semantic", "scope": "team",
        "content": "用户偏好先看结论再看细节",
    })
    assert route == PENDING_ROUTE and reason == "scope_unknown"


def test_semantic_explicit_none_still_discards():
    """D-98 原格不动：**显式** scope=none 的技术事实仍判空。"""
    route, reason, _ = decide_route({
        "type": "semantic", "scope": "none",
        "content": "SQLite 的 WAL 模式指的是一种并发日志机制",
    })
    assert route == "discard" and reason == "no_person_subject"


def test_semantic_bound_scope_still_memory():
    """绑情境的语义事实照常落 memory（未受 P2′ 影响）。"""
    for scope in ("user", "agent", "project"):
        route, _, _ = decide_route({
            "type": "semantic", "scope": scope, "content": "偏好先看结论",
        })
        assert route == "memory", scope


def test_legacy_persona_type_aliased_to_convention():
    """2.0 存量类型 persona → convention（审计：4,655 条不在别名表，走形态启发式误判 73.5%）。

    别名只解决「类型认不出」，存量重判仍禁止（`docs/research/审计-2.1判据对存量影响面-20261210.md`）。
    """
    route, reason, _ = decide_route({
        "type": "persona", "scope": None, "content": "全程中文交流，技术术语尽量中文",
    })
    # convention + 不绑情境 = 表外非法格 → 不猜，交人工（不是 discard）
    assert route == PENDING_ROUTE and reason == "illegal_combination"


def test_legacy_instruction_type_aliased_to_convention():
    route, reason, _ = decide_route({
        "type": "instruction", "scope": "agent", "content": "回复结论先行",
    })
    assert route == "memory" and reason == "convention_bound"
