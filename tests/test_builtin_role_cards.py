"""内置角色卡的发布门禁（回归护栏）。

背景（2026-10-29 线上实测）：
- 问「你是谁」时四张卡全答「我是 Agnes，由 Sapiens AI 开发」——卡里没有「身份应答」，
  模型自我认同压过角色；
- 第一版补丁仍自称「我是你的专属管家 Agnes」，并编造「下午三点的数据复盘」。

本文件把这两条钉成机器门禁：内置卡必须①合法 ②带身份应答 ③不出现模型/厂商名。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from sgme.care.roles import validate_role_card

ROLES_DIR = Path(__file__).resolve().parent.parent / "roles"
BUILTIN = ["butler", "companion", "friend", "mentor"]

# 一旦出现在角色卡里，模型就会拿它当自己的名字或自称厂商
FORBIDDEN_NAMES = [
    "Agnes",
    "Sapiens",
    "OpenAI",
    "ChatGPT",
    "GPT-4",
    "GPT-5",
    "Anthropic",
    "Claude",
    "DeepSeek",
    "通义",
    "千问",
    "文心",
    "豆包",
    "Kimi",
    "Gemini",
    "Llama",
]


def _card(role_id: str) -> dict:
    return json.loads((ROLES_DIR / f"{role_id}.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("role_id", BUILTIN)
def test_builtin_card_is_valid(role_id: str) -> None:
    """四张内置卡必须过 CC V2 子集校验。"""
    assert validate_role_card(_card(role_id)) == []


@pytest.mark.parametrize("role_id", BUILTIN)
def test_builtin_card_has_identity_slot(role_id: str) -> None:
    """身份应答槽必填：没有它，模型被问「你是谁」就自报模型名。"""
    sp = _card(role_id)["data"].get("system_prompt") or ""
    assert "【身份应答】" in sp, f"{role_id} 缺身份应答槽"
    assert "不报模型名" in sp, f"{role_id} 身份应答未禁止自报模型名"


@pytest.mark.parametrize("role_id", BUILTIN)
def test_builtin_card_has_no_model_or_vendor_name(role_id: str) -> None:
    """卡内出现模型名/厂商名 → 模型会把它当成自己的名字（实测踩过）。

    扫描范围是**角色设定**（data 全子树），但排除 ``extensions.sgme_metrics``：
    那是 D-74 运行时指标（T-492 起记录 ``system_prompt_sha`` / ``provider_models``），
    只在 ``role_metrics`` 读写、Assembly 链不读它（``grep sgme_metrics operations/care.py``
    为空），因此不构成「模型把它当自己名字」的风险，也不该把测量事实从卡里抹掉。
    """
    data = copy.deepcopy(_card(role_id)["data"])
    ext = data.get("extensions")
    if isinstance(ext, dict):
        ext.pop("sgme_metrics", None)
    blob = json.dumps(data, ensure_ascii=False)
    hits = [n for n in FORBIDDEN_NAMES if n.lower() in blob.lower()]
    assert hits == [], f"{role_id} 出现模型/厂商名：{hits}"


@pytest.mark.parametrize("role_id", BUILTIN)
def test_builtin_card_slots_have_examples(role_id: str) -> None:
    """D-69：六槽位每槽都要有示例台词（后端 _validate_profile 同口径硬校验）。"""
    slots = _card(role_id)["data"]["extensions"]["sgme_profile"]["personality_slots"]
    missing = [k for k, v in slots.items() if "示例" not in v and "例：" not in v and "例:" not in v]
    assert missing == [], f"{role_id} 缺示例台词的槽位：{missing}"


@pytest.mark.parametrize("role_id", ["companion", "friend"])
def test_companion_friend_have_three_taboos(role_id: str) -> None:
    """D-69：companion/friend 原 0 条禁忌，2026-12-02 各补 3 条。"""
    slots = _card(role_id)["data"]["extensions"]["sgme_profile"]["personality_slots"]
    taboo_slots = [k for k, v in slots.items() if "禁忌" in v]
    assert len(taboo_slots) >= 3, f"{role_id} 禁忌不足 3 条：{taboo_slots}"


@pytest.mark.parametrize("role_id", BUILTIN)
def test_builtin_card_has_at_least_one_taboo(role_id: str) -> None:
    """D-69：四卡 sgme_profile 至少一条禁忌（butler/mentor 原只有 personality 段）。"""
    slots = _card(role_id)["data"]["extensions"]["sgme_profile"]["personality_slots"]
    assert any("禁忌" in v for v in slots.values()), f"{role_id} 六槽位无禁忌"
