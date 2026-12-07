"""tests/test_care_role_gate.py：角色真实化四开关的 per-role 白名单（T-493）。

背景：用户 2026-12-07 定「只有伴侣（companion）需要真实化，其它三个角色不用，
但要有个开关控制」。现状四个开关（relation_state / reply_contract /
reply_rules_extra / reaction_classify）都是全局的，一开四卡全生效。

本文件锁住两件事：
A. 配置层（`config._merge_care_config`）——`roles` 白名单的合并与**fail-closed**：
   配置写错时该开关必须不生效，绝不能退化成「全部角色生效」。
B. 门控层（`care._care_enabled_for`）——按角色判定的唯一口径。

fail-closed 的原因：空列表在业务语义里等于「不限制」，所以「类型错 → 回退空列表」
会把「只想对伴侣开」静默放大成「对全部角色开」——安全边界反向放开。
"""

from __future__ import annotations

import pytest

from sgme import config as sgme_config
from sgme.operations import care as care_ops

SWITCHES = ["relation_state", "reply_contract", "reply_rules_extra", "reaction_classify"]


# ---------- A. 配置层 ----------

@pytest.mark.parametrize("key", SWITCHES)
def test_roles_list_merged(key):
    """合法列表：读得到，且归一化为小写去空白。"""
    merged = sgme_config._merge_care_config({key: {"roles": [" COMPANION ", "Friend"]}})
    assert merged[key]["roles"] == ["companion", "friend"]
    assert not merged[key].get("roles_invalid")


@pytest.mark.parametrize("key", SWITCHES)
def test_roles_string_is_fail_closed(key):
    """字符串（最常见的手滑）→ 该开关不生效，不是对全部角色生效。"""
    merged = sgme_config._merge_care_config(
        {key: {"enabled": True, "roles": "companion"}})
    assert merged[key].get("roles_invalid") is True
    assert merged[key]["enabled"] is False        # fail-closed
    assert merged[key]["roles"] == []             # 哨兵不外泄到运行期


@pytest.mark.parametrize("key", SWITCHES)
@pytest.mark.parametrize("bad", [["companion", ""], ["companion", 1], [None], [["x"]]])
def test_roles_invalid_elements_are_fail_closed(key, bad):
    """空元素 / 非字符串元素 → 同样 fail-closed。"""
    merged = sgme_config._merge_care_config({key: {"enabled": True, "roles": bad}})
    assert merged[key].get("roles_invalid") is True
    assert merged[key]["enabled"] is False


@pytest.mark.parametrize("key", SWITCHES)
def test_roles_sibling_defaults_survive(key):
    """只写 roles 时，同段的 enabled / max_chars 等兄弟默认值不能被吃掉（B121 老坑）。"""
    merged = sgme_config._merge_care_config({key: {"roles": ["companion"]}})
    base = sgme_config.DEFAULT_CARE_CONFIG[key]
    for k, v in base.items():
        if k == "roles":
            continue
        assert merged[key][k] == v, f"{key}.{k} 被 roles 深合并吃掉"
    assert merged[key]["roles"] == ["companion"]


@pytest.mark.parametrize("key", SWITCHES)
def test_roles_absent_keeps_backward_compat(key):
    """不写 roles → 空列表 = 全部角色（向后兼容）。"""
    merged = sgme_config._merge_care_config({key: {"enabled": True}})
    assert merged[key]["roles"] == []
    assert merged[key].get("roles_invalid") is not True


# ---------- B. 门控层 ----------

def test_gate_disabled_beats_roles():
    assert care_ops._care_enabled_for({"enabled": False, "roles": ["companion"]}, "companion") is False


def test_gate_empty_roles_means_all():
    assert care_ops._care_enabled_for({"enabled": True, "roles": []}, "butler") is True
    assert care_ops._care_enabled_for({"enabled": True, "roles": []}, "companion") is True


def test_gate_whitelist_only_companion():
    rcfg = {"enabled": True, "roles": ["companion"]}
    assert care_ops._care_enabled_for(rcfg, "companion") is True
    for other in ("butler", "friend", "mentor"):
        assert care_ops._care_enabled_for(rcfg, other) is False


def test_gate_invalid_is_fail_closed():
    """roles_invalid 上了 → 即使 enabled=True 也不生效。"""
    assert care_ops._care_enabled_for(
        {"enabled": True, "roles": [], "roles_invalid": True}, "companion") is False


def test_gate_normalizes_role_id():
    rcfg = {"enabled": True, "roles": ["companion"]}
    assert care_ops._care_enabled_for(rcfg, " COMPANION ") is True
