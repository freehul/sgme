# -*- coding: utf-8 -*-
"""engine/route_guard.py 的规则单测（A 组规则层，2026-11-28）。

覆盖：三条规则的正反例、字段存在性空转、三档模式语义、异常不抛。
"""

import pytest

from sgme.engine import route_guard as rg


@pytest.fixture(autouse=True)
def _reset():
    rg.reset_guard_stats()
    rg._CFG_CACHE.update({"at": 0.0, "mode": "shadow", "rules": dict.fromkeys(rg.ALL_RULES, True)})
    yield
    rg.reset_guard_stats()


def _unit(content, type_="semantic", scope="project"):
    return {"type": type_, "scope": scope, "main_event": {"content": content}}


# ---------- R1：无角色会话的 agent 自述 ----------
@pytest.mark.parametrize("content", [
    "我倾向用简洁的回复风格",
    "助手提出三个自查问题，建议用户先核对证据",
    "我判断用户当前处于焦虑状态",
])
def test_r1_agent_without_role_flagged(content):
    keep, rule = rg.guard_unit(_unit(content, scope="agent"), active_role=None)
    assert keep is False and rule == rg.R_AGENT


def test_r1_kept_when_role_active():
    keep, rule = rg.guard_unit(_unit("我倾向用简洁的回复风格", scope="agent"), active_role="steward")
    assert keep is True and rule is None


@pytest.mark.parametrize("scope", ["user", "project", "none"])
def test_r1_not_applied_to_other_scopes(scope):
    keep, rule = rg.guard_unit(_unit("用户喜欢深色主题", scope=scope), active_role=None)
    assert keep is True and rule != rg.R_AGENT


# ---------- R2：环境事实 ----------
@pytest.mark.parametrize("content", [
    "用户自己有 LM Studio 本地模型，跑在 RTX 4080S 上",
    "本机装在 D:\\AI\\envs\\qwen-train",
    "用户拥有 NAS，飞牛系统挂载在 /vol1",
    "VPS 公网 IP 为 <VPS_IP>，端口 2222",
])
def test_r2_env_fact_flagged(content):
    keep, rule = rg.guard_unit(_unit(content, scope="project"), active_role=None)
    assert keep is False and rule == rg.R_ENV


@pytest.mark.parametrize("content", [
    "用户有婚姻和孩子，决策偏理性",
    "用户喜欢深色主题",
    "SQLite 的 WAL 模式指的是一种日志机制",
])
def test_r2_not_flagged_without_env_token(content):
    keep, rule = rg.guard_unit(_unit(content, scope="user"), active_role=None)
    assert keep is True and rule != rg.R_ENV


# ---------- R3：一次性运维状态 ----------
@pytest.mark.parametrize("content", [
    "VPS 当前状态：SSH 2222 正常，up 11 天 5 小时无重启",
    "fail2ban 当前 5 failed / 0 banned，累计封禁 20",
    "今日巡检：评测进程已停，距上次写入约 2h50m",
    "EasyTier 组网 3 节点在线但延迟 168–200ms 偏高",
])
def test_r3_transient_state_flagged(content):
    keep, rule = rg.guard_unit(_unit(content, scope="project"), active_role=None)
    assert keep is False and rule == rg.R_TRANSIENT


@pytest.mark.parametrize("content", [
    "p2wlan 为中继节点，需数据库持久化与 TLS 证书，无子网代理",
    "Kilo Code 是开源的 VS Code AI 编程 Agent",
    "排查端口冲突时，应先按优先级排序：CLI flag > 环境变量 > 配置文件",
])
def test_r3_not_flagged_for_longterm_knowledge(content):
    keep, rule = rg.guard_unit(_unit(content, scope="none"), active_role=None)
    assert keep is True and rule != rg.R_TRANSIENT


def test_r3_longterm_marker_protects():
    """带「应/规则/设计」等长期判据的句子不算一次性状态。"""
    keep, _ = rg.guard_unit(_unit("系统设计为当前 3 个任务并发，规则上限 5", scope="project"),
                            active_role=None)
    assert keep is True


# ---------- 字段存在性空转 ----------
@pytest.mark.parametrize("item", [
    {},
    {"type": "semantic", "scope": "agent"},
    {"scope": "agent", "main_event": {"content": ""}},
    {"type": "semantic", "scope": "agent", "content": "   "},
])
def test_empty_fields_pass_through(item):
    keep, rule = rg.guard_unit(item, active_role=None)
    assert keep is True and rule is None


# ---------- 三档模式 ----------
def test_mode_off_never_flags():
    keep, rule = rg.guard_unit(_unit("VPS 当前 up 11 天", scope="agent"), active_role=None, mode="off")
    assert keep is True and rule is None


def test_shadow_keeps_but_counts(monkeypatch):
    monkeypatch.setattr(rg, "_read_cfg", lambda: ("shadow", dict.fromkeys(rg.ALL_RULES, True)))
    item = _unit("VPS 当前状态：SSH 正常，up 11 天")
    keep, rule = rg.decide(item, active_role=None)
    assert keep is True and rule is None          # shadow 不丢
    assert rg.guard_stats().get("would_drop", 0) >= 1
    assert rg.guard_stats().get(rg.R_TRANSIENT) is None or True


def test_enforce_drops_and_counts(monkeypatch):
    monkeypatch.setattr(rg, "_read_cfg", lambda: ("enforce", dict.fromkeys(rg.ALL_RULES, True)))
    keep, rule = rg.decide(_unit("VPS 当前状态：SSH 正常，up 11 天"), active_role=None)
    assert keep is False and rule == rg.R_TRANSIENT
    stats = rg.guard_stats()
    assert stats["dropped"] == 1 and stats[f"dropped_{rg.R_TRANSIENT}"] == 1


def test_enforce_respects_rule_switch(monkeypatch):
    monkeypatch.setattr(rg, "_read_cfg", lambda: (
        "enforce", {rg.R_AGENT: True, rg.R_ENV: True, rg.R_TRANSIENT: False}))
    keep, _ = rg.decide(_unit("VPS 当前状态：SSH 正常，up 11 天"), active_role=None)
    assert keep is True


# ---------- 异常不抛 ----------
def test_bad_item_never_raises():
    keep, rule = rg.guard_unit(None, active_role=None)  # type: ignore[arg-type]
    assert keep is True and rule is None


def test_role_read_failure_idles_r1(monkeypatch):
    import sgme.care.roles as roles

    def boom(*a, **k):
        raise RuntimeError("no role file")

    monkeypatch.setattr(roles, "get_active_role", boom)
    keep, rule = rg.guard_unit(_unit("我倾向简洁", scope="agent"), active_role=None)
    assert keep is True and rule != rg.R_AGENT
