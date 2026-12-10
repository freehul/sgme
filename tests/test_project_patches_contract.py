"""tests/test_project_patches_contract.py：v034 `project_patches` 解析校验（D-100 / T-516 C2）。

覆盖送审稿 §五 解析层 6 例 + 审查 A8（value 只收字符串）与「同项目同槽一条」：
旧三数组兼容 / 四数组解析归一 / 未知槽 / 非法 project_id / value 类型 / 超长 /
同槽重复 / reason 上限 / is_empty 计入第四数组。

数据卫生：项目名与文案全为假值（DEMO / DEMOB）。
"""

from __future__ import annotations

import pytest

from sgme.engine import card_contract as cc


def _data(**overrides) -> dict:
    data = {"card_patches": [], "stream": [], "nominations": []}
    data.update(overrides)
    return data


def _parse(**overrides) -> cc.CardContract:
    return cc.validate_card_contract(_data(**overrides))


def _pp(**kw) -> dict:
    item = {"project_id": "DEMO", "slot_key": "stage", "value": "C1 已落"}
    item.update(kw)
    return item


# ---------- 1 兼容：旧三数组无该字段 ----------

def test_legacy_three_arrays_without_project_patches():
    contract = _parse()
    assert contract.project_patches == []
    assert contract.is_empty() is True


def test_project_patches_null_treated_as_absent():
    """显式 null 也按缺字段处理（模型偶尔输出 null 而不是 []）。"""
    contract = _parse(project_patches=None)
    assert contract.project_patches == []


# ---------- 2 正常解析 + 归一 ----------

def test_four_arrays_parse_and_normalize():
    contract = _parse(project_patches=[
        _pp(project_id=" demo ", value="  项目卡 C1 已落  ", reason=" 用户汇报 "),
        _pp(project_id="DEMOB", slot_key="stack", value="SQLite FTS5"),
    ])

    assert len(contract.project_patches) == 2
    first = contract.project_patches[0]
    assert first["project_id"] == "DEMO"      # 去空白 + 大写
    assert first["slot_key"] == "stage"
    assert first["value"] == "项目卡 C1 已落"  # 去空白
    assert first["reason"] == "用户汇报"
    assert contract.project_patches[1]["reason"] is None
    assert contract.is_empty() is False


# ---------- 3 未知槽位 ----------

def test_unknown_slot_key_rejected():
    with pytest.raises(cc.CardContractError) as exc_info:
        _parse(project_patches=[_pp(slot_key="goalx")])
    message = str(exc_info.value)
    assert "slot_key 未注册" in message
    assert "goal" in message and "stage" in message  # 文案列出允许值


# ---------- 4 非法 project_id ----------

@pytest.mark.parametrize("bad", ["", "   ", "项目甲", "a b", "x" * 65, None, 123])
def test_invalid_project_id_rejected(bad):
    with pytest.raises(cc.CardContractError):
        _parse(project_patches=[_pp(project_id=bad)])


# ---------- 5 value 只收字符串（A8） ----------

@pytest.mark.parametrize("bad", [["a", "b"], 5, {"v": "x"}, None, True])
def test_value_must_be_string(bad):
    with pytest.raises(cc.CardContractError) as exc_info:
        _parse(project_patches=[_pp(value=bad)])
    assert "value 必须是字符串" in str(exc_info.value)


def test_blank_value_rejected():
    with pytest.raises(cc.CardContractError):
        _parse(project_patches=[_pp(value="   ")])


# ---------- 6 长度上限（stack 60 / 其余 120） ----------

def test_value_length_limits():
    with pytest.raises(cc.CardContractError) as exc_info:
        _parse(project_patches=[_pp(slot_key="stack", value="长" * 61)])
    assert "超槽位上限" in str(exc_info.value)

    with pytest.raises(cc.CardContractError) as exc_info:
        _parse(project_patches=[_pp(slot_key="goal", value="长" * 121)])
    assert "超槽位上限" in str(exc_info.value)

    # 边界值放行
    ok = _parse(project_patches=[_pp(slot_key="stack", value="长" * 60)])
    assert len(ok.project_patches[0]["value"]) == 60


# ---------- 7 同项目同槽重复 ----------

def test_duplicate_project_slot_rejected():
    with pytest.raises(cc.CardContractError) as exc_info:
        _parse(project_patches=[
            _pp(value="已完成"),
            _pp(value="进行中"),
        ])
    assert "同项目同槽重复" in str(exc_info.value)


def test_same_slot_different_project_is_fine():
    contract = _parse(project_patches=[_pp(project_id="DEMO"), _pp(project_id="DEMOB")])
    assert len(contract.project_patches) == 2


# ---------- 8 reason ----------

def test_reason_limits():
    with pytest.raises(cc.CardContractError):
        _parse(project_patches=[_pp(reason=123)])
    with pytest.raises(cc.CardContractError) as exc_info:
        _parse(project_patches=[_pp(reason="长" * 121)])
    assert "reason 超上限" in str(exc_info.value)
