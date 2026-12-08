"""tests/test_role_metrics_model_guard.py：T-497 测量模型一致性校验。

背景（2026-12-08 实测）：LM Studio 对**未知短名**不报错，而是把请求静默路由到
「当前已加载的那个模型」——请求 `sgme-card-q6` / `sgme-card-q3`，响应体里的 `model`
全是 `sgme/sgme-card-q8b/...`。多模型对照若只看配置值，等于自证：采出来的基线可能
全部来自同一个模型，而整条链路没有任何错误提示。

防护两层：
① provider 层把响应回显的 `model` 塞进 `usage["response_model"]`；
② 测量脚本跑完校验，**fail-closed** 且早于任何写盘。

本文件锁住第 ② 层的判定语义（第 ① 层在 provider 里，见 test_llm_*）。
"""

from __future__ import annotations

import pytest

from sgme.operations import role_metrics as rm


# ---------- 单条比对 ----------

def test_short_config_name_matches_full_key():
    """配置写短名、回显是完整 key —— 应判为同一模型（最常见情形）。"""
    assert rm.model_matches("sgme-card-q6", "sgme/sgme-card-q6/sgme-card-q6-q4_k_m.gguf")


def test_full_key_config_matches_full_key():
    assert rm.model_matches("sgme/sgme-card-q6/sgme-card-q6-q4_k_m.gguf",
                            "sgme/sgme-card-q6/sgme-card-q6-q4_k_m.gguf")


def test_different_model_is_rejected():
    """核心用例：q6 被路由到 q8b（就是 2026-12-08 实测的坑）。"""
    assert not rm.model_matches("sgme-card-q6", "sgme/sgme-card-q8b/sgme-card-q8b-q4_k_m.gguf")


def test_case_insensitive():
    assert rm.model_matches("Qwen3.5-4B", "qwen3.5-4b")


def test_backslash_normalized():
    assert rm.model_matches("sgme\\card-q6", "sgme/card-q6")


@pytest.mark.parametrize("target,actual", [("", "x"), ("x", ""), ("", ""), ("   ", "x")])
def test_empty_never_matches(target, actual):
    """空值不算匹配——「没回显」不等于「对」。"""
    assert not rm.model_matches(target, actual)


# ---------- 整批校验 ----------

def test_all_responses_match_returns_none():
    assert rm.check_response_models(
        "sgme-card-q6", {"sgme/sgme-card-q6/sgme-card-q6-q4_k_m.gguf": 10}) is None


def test_routed_to_other_model_is_flagged():
    err = rm.check_response_models(
        "sgme-card-q6", {"sgme/sgme-card-q8b/sgme-card-q8b-q4_k_m.gguf": 10})
    assert err and "不一致" in err


def test_partial_mix_is_flagged():
    """10 条里哪怕只有 1 条来自别的模型也必须拦——基线不能掺假。"""
    err = rm.check_response_models("sgme-card-q6", {
        "sgme/sgme-card-q6/sgme-card-q6-q4_k_m.gguf": 9,
        "sgme-card-q8b": 1,
    })
    assert err and "不一致" in err


def test_missing_echo_is_flagged():
    """拿不到任何回显同样判失败（无法确认 ≠ 默认正确）。"""
    err = rm.check_response_models("sgme-card-q6", {})
    assert err and "没有拿到" in err
