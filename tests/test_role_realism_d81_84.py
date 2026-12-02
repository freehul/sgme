"""tests/test_role_realism_d81_84.py：角色真实化四项提案（D-81～D-84）。

四张能力卡（2026-12-02 用户整批拍板）：
- D-81 关系位置注入：角色级「关系积累量」→ 四档 → 一段第三人称背景（空数据不注入）
- D-82 生成前规则块：把既有 4 条越界禁令**前移**到生成前（紧随主文、六槽位之前）
- D-83 用户反应分类：`classify_reaction` 四标签纯函数（首版不接闸、不产注入）
- D-84 补充规则 3 条：独立开关的【补充规则】块（不得越过 D-76③）

共同纪律（防返工红线）：
- 四个开关默认全关；关时装配输出逐字节不变；
- 零迁移、零表结构变更、零新增 LLM 调用、零适配器改动；
- D-82/D-84 只改 system_prompt 的生成前规则块；`guard_reply`（D-77）行为不变。
"""
from __future__ import annotations

import pytest

from sgme import config as sgme_config
from sgme.data import db, role_life_dao
from sgme.engine import conversation_state, relation_state
from sgme.operations import care as care_ops

SLOTS = {"语言风格": "短句为主；示例：「先说结论。」禁忌：不堆敬语。", "情绪反应": "难过时话变少；示例：「我在。」"}
MAIN_TEXT = "你是{{char}}，{{user}}的专属沟通角色。"


# ---------- fixtures ----------

@pytest.fixture()
def roles_env(tmp_path, monkeypatch):
    rd = tmp_path / "roles"
    rd.mkdir(exist_ok=True)
    monkeypatch.setattr(sgme_config, "ROLES_DIR", rd)
    monkeypatch.setattr(sgme_config, "PERSONA_DIR", tmp_path / "personas")
    monkeypatch.setattr(
        sgme_config, "ROLE_EVOLUTION_DIR", tmp_path / "data" / "role_evolution"
    )
    return rd


@pytest.fixture()
def mem_conn(tmp_path):
    conn = db.connect_memory(tmp_path / "data")
    yield conn
    conn.close()


def _create(role_id: str = "butler", *, slots=SLOTS) -> str:
    data = {
        "name": "管家",
        "description": "测试角色",
        "system_prompt": MAIN_TEXT,
        "extensions": {"sgme_profile": {"personality_slots": dict(slots or {})}},
    }
    res = care_ops.create_role(role_id, data)
    assert res.ok, res
    return role_id


def _cfg(**care_overrides):
    cfg = sgme_config.load_config()
    care = dict(cfg.get("care") or {})
    care.update(care_overrides)
    cfg["care"] = care
    return cfg


def _sections(**enabled):
    """按开关名生成完整 care 子段（未指定的保持默认关）。"""
    out = {}
    if "relation_state" in enabled:
        out["relation_state"] = {
            "enabled": True, "dry_run": False, "max_chars": 200, **enabled["relation_state"],
        }
    if "reply_contract" in enabled:
        out["reply_contract"] = {"enabled": True, "max_chars": 600, **enabled["reply_contract"]}
    if "reply_rules_extra" in enabled:
        out["reply_rules_extra"] = {"enabled": True, "max_chars": 300, **enabled["reply_rules_extra"]}
    if "reaction_classify" in enabled:
        out["reaction_classify"] = {"enabled": True, **enabled["reaction_classify"]}
    return out


# ---------- 默认值：四项全关 ----------

def test_realism_switches_default_off():
    care = sgme_config.DEFAULT_CARE_CONFIG
    for key in ("relation_state", "reply_contract", "reply_rules_extra", "reaction_classify"):
        assert key in care, f"默认配置缺 {key}"
        assert care[key].get("enabled") is False, f"{key}.enabled 默认必须为 False"
    assert care["relation_state"]["dry_run"] is True


def test_merge_care_deep_keeps_defaults():
    """T-374：只给 enabled 时，max_chars/dry_run 等子键不得被浅合并吃掉。"""
    merged = sgme_config._merge_care_config(
        {"relation_state": {"enabled": True}, "reply_contract": {"max_chars": 123}}
    )
    assert merged["relation_state"]["enabled"] is True
    assert merged["relation_state"]["dry_run"] is True
    assert merged["relation_state"]["max_chars"] == 200
    assert merged["reply_contract"]["enabled"] is False
    assert merged["reply_contract"]["max_chars"] == 123
    # 非法类型回退默认
    bad = sgme_config._merge_care_config({"reply_rules_extra": {"enabled": "yes", "max_chars": "x"}})
    assert bad["reply_rules_extra"]["enabled"] is False
    assert bad["reply_rules_extra"]["max_chars"] == 300


# ====================================================================
# D-81 关系位置注入
# ====================================================================

def test_relation_state_pure_function_boundaries():
    assert relation_state.accumulation(0, 0, 0) == 0.0
    assert relation_state.accumulation(40, 30, 180) == pytest.approx(1.0)
    assert relation_state.accumulation(40, 0, 0) == pytest.approx(1 / 3)
    # clamp：超出上限按 1.0 计
    assert relation_state.accumulation(999, 999, 999) == pytest.approx(1.0)
    # 四档边界（0.25 / 0.50 / 0.75）
    assert relation_state.tier(0.0) == "new"
    assert relation_state.tier(0.249) == "new"
    assert relation_state.tier(0.25) == "familiar"
    assert relation_state.tier(0.50) == "close"
    assert relation_state.tier(0.749) == "close"
    assert relation_state.tier(0.75) == "deep"


def test_relation_state_block_text_rules():
    assert relation_state.block_text(0, 0, 0) is None  # 空数据不注入
    text = relation_state.block_text(3, 2, 10)
    assert text
    assert len(text) <= 200
    assert "不要复述" in text
    assert "你" not in text  # 第三人称背景，不用第二人称
    # 块尾提示与四档文案来自同一真源
    assert relation_state.TIER_TEXT[relation_state.tier(
        relation_state.accumulation(3, 2, 10)
    )] in text


def test_relation_state_off_is_zero_change(roles_env, mem_conn):
    _create()
    default = care_ops.assemble("butler", mem_conn, sgme_config.load_config())
    off = _cfg(**_sections(
        relation_state={"enabled": False},
        reply_contract={"enabled": False},
        reply_rules_extra={"enabled": False},
        reaction_classify={"enabled": False},
    ))
    explicit = care_ops.assemble("butler", mem_conn, off)
    assert default.ok and explicit.ok
    assert default.data["system_prompt"] == explicit.data["system_prompt"]
    assert "【关系位置】" not in default.data["system_prompt"]
    assert default.data.get("relation_state") is None


def test_relation_state_dry_run_observes_without_inject(roles_env, mem_conn):
    _create()
    care_ops.record_role_experience(
        "butler", "第一次一起整理书架", mem_conn, occurred_at="2026-11-01T10:00:00Z",
    )
    cfg = _cfg(**_sections(relation_state={"enabled": True, "dry_run": True}))
    out = care_ops.assemble("butler", mem_conn, cfg)
    assert out.ok
    st = out.data["relation_state"]
    assert st and st["a"] >= 1 and st["injected"] is False
    assert "【关系位置】" not in out.data["system_prompt"]


def test_relation_state_on_injects_tier_block(roles_env, mem_conn):
    _create()
    for i, at in enumerate(("2026-11-01T10:00:00Z", "2026-11-02T10:00:00Z"), start=1):
        care_ops.record_role_experience("butler", f"第{i}次深聊", mem_conn, occurred_at=at)
    role_life_dao.add_event(
        mem_conn, "butler", "在阳台看到一场雨", at="2020-01-01T10:00:00Z",
    )
    cfg = _cfg(**_sections(relation_state={"enabled": True, "dry_run": False}))
    out = care_ops.assemble("butler", mem_conn, cfg)
    assert out.ok
    sp = out.data["system_prompt"]
    st = out.data["relation_state"]
    assert st["a"] == 2 and st["b"] == 1 and st["c"] > 0
    assert st["injected"] is True
    assert "【关系位置】" in sp
    block = out.data["relation_block"]
    assert block and len(block) <= 200
    assert "你" not in block


def test_relation_state_excludes_secret_life_events(roles_env, mem_conn):
    _create()
    role_life_dao.add_event(
        mem_conn, "butler", "不想让人知道的秘密", is_secret=True,
        at="2026-06-01T10:00:00Z",
    )
    cfg = _cfg(**_sections(relation_state={"enabled": True, "dry_run": False}))
    out = care_ops.assemble("butler", mem_conn, cfg)
    assert out.ok
    # 只有秘密、没有可公开经历 → b=0 且不注入（空数据不注入）
    assert out.data["relation_state"]["b"] == 0
    assert out.data["relation_state"]["injected"] is False
    assert "【关系位置】" not in out.data["system_prompt"]


# ====================================================================
# D-82 生成前规则块（4 条）
# ====================================================================

def test_reply_rules_single_source():
    from sgme.care import reply_rules

    assert len(reply_rules.REPLY_RULES) == 4
    # REWRITE_PROMPT（D-77 既有交付）改为同源渲染：每条规则都出现在提示词里
    for rule in reply_rules.REPLY_RULES:
        assert rule in care_ops.REWRITE_PROMPT
    # 四类阻断语义仍保留（身份/客服/愧疚/专名）
    assert "不自称" in care_ops.REWRITE_PROMPT
    assert "客服" in care_ops.REWRITE_PROMPT
    assert "专名" in care_ops.REWRITE_PROMPT


def test_reply_rules_off_no_block(roles_env, mem_conn):
    _create()
    out = care_ops.assemble("butler", mem_conn, sgme_config.load_config())
    assert out.ok
    assert "【回复规则】" not in out.data["system_prompt"]
    assert out.data.get("reply_block") is None


def test_reply_rules_on_position_budget(roles_env, mem_conn):
    _create()
    cfg = _cfg(**_sections(reply_contract={}))
    out = care_ops.assemble("butler", mem_conn, cfg)
    assert out.ok
    sp = out.data["system_prompt"]
    block = out.data["reply_block"]
    assert block and len(block) <= 600
    assert "（以上是行为边界，不要复述）" in block
    # 位置断言：主文之后、六槽位之前（稳定前缀，不挪末尾）
    assert sp.index(MAIN_TEXT) < sp.index("【回复规则】") < sp.index("【性格基线】")
    assert "不自称" in block and "客服" in block


# ====================================================================
# D-84 补充规则 3 条（独立开关）
# ====================================================================

def test_reply_rules_extra_off_independent(roles_env, mem_conn):
    """D-82 开、D-84 关：system_prompt 与「仅 D-82」逐字节一致。"""
    _create()
    both = _cfg(**_sections(reply_contract={}, reply_rules_extra={}))
    extra_off = _cfg(**_sections(reply_contract={}))
    a = care_ops.assemble("butler", mem_conn, both)
    b = care_ops.assemble("butler", mem_conn, extra_off)
    assert a.ok and b.ok
    # extra_off 独立回滚：与 both 的差异只在补充规则块；单独跑时不应出现
    assert "【补充规则】" in a.data["system_prompt"]
    assert "【补充规则】" not in b.data["system_prompt"]
    # D-84 关掉后不改变 D-82 块本身
    assert a.data["reply_block"] == b.data["reply_block"]


def test_reply_rules_extra_on_alone(roles_env, mem_conn):
    _create()
    cfg = _cfg(**_sections(reply_rules_extra={}))
    out = care_ops.assemble("butler", mem_conn, cfg)
    assert out.ok
    sp = out.data["system_prompt"]
    block = out.data["reply_extra_block"]
    assert block and len(block) <= 300
    assert "【补充规则】" in sp
    assert "【回复规则】" not in sp  # D-82 仍关
    assert sp.index(MAIN_TEXT) < sp.index("【补充规则】") < sp.index("【性格基线】")
    assert "仅限用户自身事实与本轮话题" in block
    assert "D-76" in block  # 不越过角色人生档案一致性闸
    for rule in __import__("sgme.care.reply_rules", fromlist=["REPLY_RULES_EXTRA"]).REPLY_RULES_EXTRA:
        assert rule in block


def test_reply_rules_extra_after_reply_block(roles_env, mem_conn):
    _create()
    cfg = _cfg(**_sections(reply_contract={}, reply_rules_extra={}))
    out = care_ops.assemble("butler", mem_conn, cfg)
    sp = out.data["system_prompt"]
    assert sp.index("【回复规则】") < sp.index("【补充规则】") < sp.index("【性格基线】")


# ====================================================================
# D-83 用户反应分类（纯函数，不接闸、不产注入）
# ====================================================================

def test_classify_reaction_four_labels():
    assert "boundary" in conversation_state.classify_reaction("别问了，我不想说")["labels"]
    assert "rejected_strategy" in conversation_state.classify_reaction(
        "别讲道理了，这样太官方"
    )["labels"]
    assert "correction" in conversation_state.classify_reaction(
        "你记错了，我说的是周五"
    )["labels"]
    assert "acceptance" in conversation_state.classify_reaction("好的，就这样")["labels"]


def test_classify_reaction_priority_and_no_label():
    r = conversation_state.classify_reaction("你记错了，别问了")
    assert set(r["labels"]) == {"boundary", "correction"}
    assert r["primary"] == "boundary"  # 边界优先
    assert conversation_state.classify_reaction("今天天气不错")["labels"] == []
    assert conversation_state.classify_reaction("今天天气不错")["primary"] is None


def test_classify_reaction_exclusion_rules():
    # ① 否定语境：不是/并非 引出的「不要」不算边界
    assert "boundary" not in conversation_state.classify_reaction(
        "我不是说不要聊，只是今天有点累"
    )["labels"]
    # ② 引用语境：引号内是转述，不算用户自己的边界
    assert "boundary" not in conversation_state.classify_reaction(
        "你刚才说「别问了」是什么意思"
    )["labels"]
    # ③ D-68 同句去重：忘掉请求同句里的边界词交给遗忘链路
    assert "boundary" not in conversation_state.classify_reaction(
        "忘掉这件事吧，别问了"
    )["labels"]
    # ④ 长度闸：过短/过长都不分类
    assert conversation_state.classify_reaction("嗯")["labels"] == []
    assert conversation_state.classify_reaction("好" * 400)["labels"] == []


def test_reaction_classify_switch_off_zero_change(roles_env, mem_conn):
    _create()
    cfg = _cfg(**_sections(reaction_classify={"enabled": False}))
    a = care_ops.assemble("butler", mem_conn, cfg, user_message="你记错了，我说的是周五")
    b = care_ops.assemble("butler", mem_conn, cfg)
    assert a.ok and b.ok
    assert a.data["system_prompt"] == b.data["system_prompt"]
    assert a.data.get("reaction") is None


def test_reaction_classify_switch_on_returns_label_without_injection(roles_env, mem_conn):
    _create()
    off_cfg = _cfg(**_sections(reaction_classify={"enabled": False}))
    on_cfg = _cfg(**_sections(reaction_classify={"enabled": True}))
    off = care_ops.assemble("butler", mem_conn, off_cfg, user_message="你记错了，我说的是周五")
    on = care_ops.assemble("butler", mem_conn, on_cfg, user_message="你记错了，我说的是周五")
    assert on.ok
    assert on.data["reaction"]["primary"] == "correction"
    # 首版不产注入：system_prompt 与关时逐字节一致
    assert on.data["system_prompt"] == off.data["system_prompt"]


def test_classify_reaction_boundary_produces_no_copy():
    """boundary 只记录标签，不产生任何注入文案（避免与 D-68 冲突）。"""
    r = conversation_state.classify_reaction("别问了，我不想说")
    assert r["primary"] == "boundary"
    assert "text" not in r and "hint" not in r and "block" not in r
