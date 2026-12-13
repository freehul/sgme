"""tests/test_card_contract.py：§30.5 卡片化写入契约解析/校验层（2026-12-02）。

覆盖：
1. v030 三数组输出的正例（card_patches / stream / nominations）
2. 高频空输出（三个空数组）
3. 逐项校验：卡存在 / 槽存在 / 单槽 120 / 整卡 400 / confidence / scope / tags / type（五值，缺省 episodic）/ 提名 kind
4. **整块拒绝**：任一条不合规即抛 CardContractError，不部分接受
5. 兼容口径：旧 schema 字段暂不被拒（仅新格式校验）；顶层旧数组不被当契约
6. 开关默认关（refine.card_contract.enabled=false），parse_if_enabled 返回 None
7. v030 只登记 candidate，active 仍为 v029
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from sgme import config
from sgme.data.db import CARD_MAX_CHARS, SLOT_MAX_CHARS
from sgme.engine.card_contract import (
    CardContractError,
    NOMINATION_GIST_MAX_CHARS,
    NOMINATION_TITLE_MAX_CHARS,
    STREAM_MAX_CHARS,
    is_enabled,
    parse_card_contract,
    parse_if_enabled,
)

DIMS = [
    {"id": "identity", "display_name": "身份"},
    {"id": "family", "display_name": "家庭"},
    {"id": "goals", "display_name": "目标"},
    {"id": "health", "display_name": "健康"},
]

PROMPTS_ROOT = Path(__file__).resolve().parents[1] / "sgme" / "resources" / "prompts"


def _payload(**overrides):
    data = {
        "card_patches": [
            {"card": "health", "slot": "用药", "value": "每天早晨服优甲乐 50µg", "confidence": 0.95},
        ],
        "stream": [
            {"scope": "user", "owner": None, "content": "用户患有甲减，每天早晨服药", "tags": ["health"]},
        ],
        "nominations": [
            {"kind": "wiki", "title": "甲减用药记录", "gist": "优甲乐 50µg 每日早晨", "source_ref": "<chunk>"},
        ],
    }
    data.update(overrides)
    return data


def _parse(data, **kwargs):
    return parse_card_contract(json.dumps(data, ensure_ascii=False), dimensions=DIMS, **kwargs)


# ---------- 正例 ----------

def test_parse_valid_contract():
    c = _parse(_payload())
    assert c.card_patches == [{
        "card": "health", "slot": "用药",
        "value": "每天早晨服优甲乐 50µg", "confidence": 0.95,
    }]
    assert c.stream == [{
        "scope": "user", "owner": None,
        "content": "用户患有甲减，每天早晨服药", "tags": ["health"],
        "type": "episodic",  # 可选字段缺省归一为 episodic
    }]
    assert c.nominations[0]["kind"] == "wiki"
    assert c.is_empty() is False


def test_empty_contract_is_valid_and_empty():
    c = _parse({"card_patches": [], "stream": [], "nominations": []})
    assert c.is_empty() is True
    assert c.card_patches == [] and c.stream == [] and c.nominations == []


def test_multi_slot_list_allowed():
    c = _parse(_payload(card_patches=[
        {"card": "family", "slot": "成员", "value": ["儿子 15 岁", "父亲 透析"]},
    ]))
    assert c.card_patches[0]["value"] == ["儿子 15 岁", "父亲 透析"]


def test_json_fence_and_think_block_tolerated():
    raw = "```json\n" + json.dumps(_payload(), ensure_ascii=False) + "\n```"
    assert parse_card_contract(raw, dimensions=DIMS).is_empty() is False
    raw2 = "<think>内部推理</think>\n" + json.dumps(_payload(), ensure_ascii=False)
    assert parse_card_contract(raw2, dimensions=DIMS).is_empty() is False


def test_missing_tags_defaults_to_empty_list():
    data = _payload(stream=[{"scope": "user", "owner": None, "content": "一条流水"}])
    assert _parse(data).stream[0]["tags"] == []


def test_stream_type_defaults_to_episodic():
    """type 可选：缺省/空串 → episodic（§30.12 五值枚举的默认档）。"""
    data = _payload(stream=[{"scope": "user", "owner": None, "content": "一条流水"}])
    assert _parse(data).stream[0]["type"] == "episodic"

    data = _payload(stream=[{"scope": "user", "owner": None, "content": "一条流水", "type": "  "}])
    assert _parse(data).stream[0]["type"] == "episodic"


def test_stream_type_five_values_passthrough():
    """显式 type 五值原样进入归一化 dict（供落库层按类型分档取 TTL）。"""
    for t in ("semantic", "episodic", "procedural", "convention", "state"):
        data = _payload(stream=[
            {"scope": "user", "owner": None, "content": "一条流水", "type": t},
        ])
        assert _parse(data).stream[0]["type"] == t


def test_bad_stream_type_rejected_whole_block():
    """非法 type → 整块拒绝（不静默回落 episodic，避免脏类型进 TTL 分层表）。"""
    data = _payload(stream=[
        {"scope": "user", "owner": None, "content": "一条流水", "type": "episode"},
    ])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("type" in e for e in ei.value.errors)

    # 非字符串同样非法（不能被 `or ""` 吞成缺省 episodic）
    data = _payload(stream=[
        {"scope": "user", "owner": None, "content": "一条流水", "type": []},
    ])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("type" in e for e in ei.value.errors)


# ---------- 整块拒绝：结构 / 卡 / 槽 / 字数 / 枚举 ----------

def test_missing_contract_key_rejected():
    with pytest.raises(CardContractError) as ei:
        _parse({"card_patches": [], "stream": []})
    assert any("nominations" in e for e in ei.value.errors)


def test_top_level_legacy_array_rejected():
    with pytest.raises(CardContractError) as ei:
        parse_card_contract(json.dumps([{"main_event": {"content": "旧格式"}}]), dimensions=DIMS)
    assert any("JSON 对象" in e for e in ei.value.errors)


def test_trailing_quote_after_valid_object_recovered():
    """模型输出「合法对象 + 尾随杂字符（引号）」不得误判为旧数组（2026-12-03 实测）。"""
    good = json.dumps(_payload(), ensure_ascii=False)
    c = parse_card_contract(good + '"', dimensions=DIMS)
    assert c.card_patches


def test_trailing_garbage_after_valid_object_recovered():
    """合法对象后跟一段废话同样可恢复（与尾逗号修复同款容错）。"""
    good = json.dumps(_payload(), ensure_ascii=False)
    c = parse_card_contract(good + "\n以上为输出。", dimensions=DIMS)
    assert c.card_patches


def test_unknown_card_rejected_whole_block():
    """一坏一好 → 整块拒绝（不返回好的一半）。"""
    data = _payload(card_patches=[
        {"card": "health", "slot": "用药", "value": "优甲乐"},
        {"card": "unknown_card", "slot": "x", "value": "v"},
    ])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("unknown_card" in e for e in ei.value.errors)


def test_unknown_slot_rejected():
    data = _payload(card_patches=[{"card": "health", "slot": "血压", "value": "120/80"}])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("health.血压" in e for e in ei.value.errors)


def test_slot_over_limit_rejected():
    data = _payload(card_patches=[
        {"card": "health", "slot": "用药", "value": "x" * (SLOT_MAX_CHARS + 1)},
    ])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("超槽位上限" in e for e in ei.value.errors)


def test_card_total_over_limit_rejected():
    """health 四槽各 110 字（均未超单槽）→ 合计 440 > 400，整块拒绝。"""
    data = _payload(card_patches=[
        {"card": "health", "slot": s, "value": "x" * 110}
        for s in ["慢病", "用药", "禁忌", "体检"]
    ])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any(f"{CARD_MAX_CHARS}" in e for e in ei.value.errors)


def test_single_slot_rejects_list():
    data = _payload(card_patches=[
        {"card": "health", "slot": "慢病", "value": ["甲减", "高血压"]},
    ])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("单值槽不接受数组" in e for e in ei.value.errors)


def test_empty_value_rejected():
    data = _payload(card_patches=[{"card": "health", "slot": "慢病", "value": "  "}])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("不能为空" in e for e in ei.value.errors)


def test_bad_confidence_rejected():
    data = _payload(card_patches=[
        {"card": "health", "slot": "用药", "value": "优甲乐", "confidence": 1.5},
    ])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("confidence" in e for e in ei.value.errors)


def test_bad_stream_scope_rejected():
    data = _payload(stream=[{"scope": "we", "owner": None, "content": "x", "tags": []}])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("scope" in e for e in ei.value.errors)


def test_stream_owner_rules():
    # 非 agent scope 带 owner → 拒
    data = _payload(stream=[{"scope": "user", "owner": "role-a", "content": "x", "tags": []}])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("owner" in e for e in ei.value.errors)

    # agent scope 缺 owner → 拒
    data = _payload(stream=[{"scope": "agent", "owner": None, "content": "x", "tags": []}])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("owner" in e for e in ei.value.errors)

    # agent scope 带 owner → 过
    c = _parse(_payload(stream=[
        {"scope": "agent", "owner": "role-a", "content": "角色今天很开心", "tags": []},
    ]))
    assert c.stream[0]["owner"] == "role-a"


def test_stream_content_over_limit_rejected():
    data = _payload(stream=[
        {"scope": "user", "owner": None, "content": "x" * (STREAM_MAX_CHARS + 1), "tags": []},
    ])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("content 超上限" in e for e in ei.value.errors)


def test_stream_tags_must_be_registered():
    data = _payload(stream=[
        {"scope": "user", "owner": None, "content": "x", "tags": ["not_a_dim"]},
    ])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("not_a_dim" in e for e in ei.value.errors)


def test_stream_health_tag_allowed():
    c = _parse(_payload(stream=[
        {"scope": "user", "owner": None, "content": "用户复查甲状腺", "tags": ["health"]},
    ]))
    assert c.stream[0]["tags"] == ["health"]


def test_bad_nomination_kind_rejected():
    data = _payload(nominations=[
        {"kind": "knowledge", "title": "标题", "gist": "摘要", "source_ref": "<chunk>"},
    ])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("kind" in e for e in ei.value.errors)


def test_nomination_length_limits():
    data = _payload(nominations=[{
        "kind": "skill", "title": "t" * (NOMINATION_TITLE_MAX_CHARS + 1),
        "gist": "g", "source_ref": "<chunk>",
    }])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("title" in e for e in ei.value.errors)

    data = _payload(nominations=[{
        "kind": "skill", "title": "t",
        "gist": "g" * (NOMINATION_GIST_MAX_CHARS + 1), "source_ref": "<chunk>",
    }])
    with pytest.raises(CardContractError) as ei:
        _parse(data)
    assert any("gist" in e for e in ei.value.errors)


def test_legacy_fields_not_rejected_yet():
    """任务口径：旧 schema 字段暂不被拒，只校验新格式三数组。"""
    data = _payload()
    data.update({
        "type": "semantic",
        "type_axis": "persona",
        "facts": [{"content": "旧字段"}],
        "certainty": "stated",
        "route_reason": "旧字段",
        "dimensions": {"primary": "identity"},
    })
    c = _parse(data)
    assert len(c.card_patches) == 1


# ---------- 开关 ----------

def test_switch_default_off():
    refine = config.load_config()["refine"]
    # T-509⑤：nominations 落库开关随默认段新增（默认关）
    # 2026-12-14：prompt_version 覆盖口随默认段新增（默认空串 = 用代码钉版）
    assert refine["card_contract"] == {
        "enabled": False, "persist_nominations": False, "prompt_version": "",
    }
    assert is_enabled(refine) is False
    assert parse_if_enabled(json.dumps(_payload()), refine_cfg=refine, dimensions=DIMS) is None


def test_switch_merge_enabled_true():
    merged = config._merge_refine_config({"card_contract": {"enabled": True}})
    assert merged["card_contract"]["enabled"] is True
    assert is_enabled(merged) is True
    c = parse_if_enabled(json.dumps(_payload()), refine_cfg=merged, dimensions=DIMS)
    assert c is not None and not c.is_empty()


def test_switch_ignores_non_bool_and_missing_section():
    assert is_enabled({}) is False
    assert is_enabled({"card_contract": {"enabled": "true"}}) is False
    assert is_enabled({"card_contract": None}) is False


def test_config_section_whitelist_allows_card_contract():
    """运行时配置更新可写 card_contract（不在白名单会被静默过滤）。"""
    values = config.filter_keys("refine", {"card_contract": {"enabled": True}})
    assert values == {"card_contract": {"enabled": True}}


# ---------- v030 登记口径 ----------

def test_v030_registered_as_candidate_active_stays_v029():
    manifest = yaml.safe_load((PROMPTS_ROOT / "manifest.yaml").read_text(encoding="utf-8"))
    assert manifest["stages"]["l1_extraction"]["active"] == "v029"
    entries = {v["version"]: v for v in manifest["versions"]["l1_extraction"]}
    assert entries["v030"]["status"] == "candidate"
    text = (PROMPTS_ROOT / entries["v030"]["file"]).read_text(encoding="utf-8")
    for key in ("card_patches", "stream", "nominations"):
        assert key in text
    assert "{{conversation}}" in text and "{{dimensions}}" in text
