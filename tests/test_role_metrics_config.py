"""tests/test_role_metrics_config.py：D-74 测量模型默认值（T-496）。

背景（2026-12-08 横评实测）：原默认 `local-extract/sgme-card-q8b` 在角色扮演场景
10 题 × 4 卡均出现崩坏样本（自我复述、「Assistant:」「AI:」续写、把 system prompt
指令念进回复），未通过可用性门槛；且 `max_tokens=512` 下思考型模型（如 q6 第 6 题）
返回空串，导致 `metrics_record` 直接拒绝落卡。

测量口径变更属**数据契约变更**：默认值被改回 q8b，整套真实感基线会再次失真，
且新旧数据混比会误导后续维护者。本文件锁住：

① 默认测量模型是 q6、预算 1024（回归闸门，防无意识改回崩坏档）
② 深合并语义：用户只写 model 时不丢 provider / max_tokens
③ 非法值（空串 / 0 / 负数）不落运行期，保持默认
④ 完全不传时返回默认值
"""

from __future__ import annotations

import pytest

from sgme import config as config_mod


def test_default_measure_model_is_q6_at_1024():
    """① 默认值：q6 + 1024（改回 q8b 或 512 都必须让这条测试红）。"""
    d = config_mod.DEFAULT_ROLE_METRICS_CONFIG["measure_model"]
    assert d["provider"] == "local-extract"
    assert d["model"] == "sgme-card-q6", (
        "默认测量模型被改回 q8b：该档在 2026-12-08 横评中四卡均崩坏，不能作参照模型"
    )
    assert d["max_tokens"] == 1024, (
        "预算 512 时思考型模型会返回空内容导致落卡失败（实测 q6 第 6 题）"
    )


def test_merge_user_only_sets_model_keeps_other_keys():
    """② 深合并：只覆盖 model，provider 与 max_tokens 保持默认（不会丢预算）。"""
    got = config_mod._merge_role_metrics_config({"measure_model": {"model": "custom-model"}})
    assert got["measure_model"] == {
        "provider": "local-extract",
        "model": "custom-model",
        "max_tokens": 1024,
    }


def test_merge_user_only_sets_max_tokens_keeps_model():
    """② 反向：只覆盖预算时模型仍是默认 q6。"""
    got = config_mod._merge_role_metrics_config({"measure_model": {"max_tokens": 2048}})
    assert got["measure_model"]["model"] == "sgme-card-q6"
    assert got["measure_model"]["max_tokens"] == 2048


@pytest.mark.parametrize("bad", [{"model": ""}, {"model": "   "}, {"max_tokens": 0},
                                 {"max_tokens": -1}, {"max_tokens": True},
                                 {"provider": ""}])
def test_merge_rejects_invalid_values(bad):
    """③ 非法值不落运行期：空串 / 0 / 负数 / 布尔 一律保持默认。"""
    got = config_mod._merge_role_metrics_config({"measure_model": bad})["measure_model"]
    assert got["provider"] == "local-extract"
    assert got["model"] == "sgme-card-q6"
    assert got["max_tokens"] == 1024


def test_merge_none_returns_defaults():
    """④ 不传配置 → 默认值（且不共享可变对象）。"""
    got = config_mod._merge_role_metrics_config(None)
    assert got == config_mod.DEFAULT_ROLE_METRICS_CONFIG
    got["measure_model"]["model"] = "mutated"
    assert config_mod.DEFAULT_ROLE_METRICS_CONFIG["measure_model"]["model"] == "sgme-card-q6", (
        "返回的默认值必须与模块常量隔离，避免调用方改坏全局"
    )
