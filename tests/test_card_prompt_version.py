# -*- coding: utf-8 -*-
"""卡片通道提示词版本覆盖（2026-12-14，G2 冒烟发现）。

背景：`refine.card_contract.prompt_version` 此前不存在，卡片通道**只能**用代码常量
`CARD_CONTRACT_PROMPT_VERSION`（v030）——配置里的 `local_model.prompt_version` 对它零作用，
于是 v033/v035/v036 这批候选在任何环境都换不上去（G2 冒烟实测：日志里恒为 version=v030）。
"""

from __future__ import annotations

from sgme.config import DEFAULT_REFINE_CONFIG, _merge_refine_config
from sgme.engine.l2_extraction import (
    CARD_CONTRACT_PROMPT_VERSION,
    _card_contract_bucket_ctx,
    card_contract_prompt_version,
)
from sgme.prompts.manager import BucketCtx


def test_default_follows_code_constant():
    """缺段 / None / 非 dict → 回落代码钉版（旧行为零变化）。"""
    assert card_contract_prompt_version(None) == CARD_CONTRACT_PROMPT_VERSION
    assert card_contract_prompt_version({}) == CARD_CONTRACT_PROMPT_VERSION
    assert card_contract_prompt_version({"card_contract": None}) == CARD_CONTRACT_PROMPT_VERSION
    assert card_contract_prompt_version({"card_contract": {"prompt_version": ""}}) == CARD_CONTRACT_PROMPT_VERSION
    assert card_contract_prompt_version({"card_contract": {"prompt_version": "   "}}) == CARD_CONTRACT_PROMPT_VERSION
    assert card_contract_prompt_version({"card_contract": {"prompt_version": 5}}) == CARD_CONTRACT_PROMPT_VERSION


def test_override_wins_and_is_trimmed():
    """显式写版本 → 生效（灰度换版的唯一口子）。"""
    assert card_contract_prompt_version({"card_contract": {"prompt_version": "v036"}}) == "v036"
    assert card_contract_prompt_version({"card_contract": {"prompt_version": " v035 "}}) == "v035"


def test_config_merge_keeps_prompt_version():
    """refine 段合并是显式白名单——不加透传就会被静默丢弃（同 B121 教训）。"""
    assert DEFAULT_REFINE_CONFIG["card_contract"]["prompt_version"] == ""
    merged = _merge_refine_config({"card_contract": {"prompt_version": "v036"}})
    assert merged["card_contract"]["prompt_version"] == "v036"
    # 未写该键 → 保持空串（= 用代码钉版），不得因合并被塞进默认版本
    merged2 = _merge_refine_config({"card_contract": {"enabled": True}})
    assert merged2["card_contract"]["prompt_version"] == ""


def test_bucket_ctx_overlays_version():
    """ctx 副本覆盖 l1_extraction，且不就地改传入对象。"""
    base = BucketCtx(bucket_key="b", overrides={"l1_extraction": "v029", "l1_research": "v001"})
    ctx = _card_contract_bucket_ctx(base, "v036")
    assert ctx.overrides["l1_extraction"] == "v036"
    assert ctx.overrides["l1_research"] == "v001"
    assert ctx.bucket_key == "b"
    # 原对象未被改
    assert base.overrides["l1_extraction"] == "v029"
    # 不传版本 → 用代码钉版
    assert _card_contract_bucket_ctx(None).overrides["l1_extraction"] == CARD_CONTRACT_PROMPT_VERSION