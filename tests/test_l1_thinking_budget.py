"""T-447②：思考预算按块长动态给。

背景（2026-11-24 实测）：固定 thinking-budget 512 / 2048 / 6144 三档在真实会话块上
全部被吃满（输出 token 分别 516 / 2052 / 6148），随后正文近乎为空。修法：预算
按块字符数比例给，短块少给、长块多给；同时预留 ``max_tokens_reserve`` 给正文，
避免思考把输出预算吃光。
"""

from __future__ import annotations

import json

import httpx
import pytest

from sgme import config
from sgme.engine import l2_extraction as l2
from sgme.engine import local_tier


@pytest.fixture
def cfg():
    return config.load_config()


# ---------------- 纯函数：预算曲线 ----------------

def test_budget_scales_with_chunk_length():
    p = local_tier.DEFAULT_THINKING_BUDGET
    # 短块：按比例算出来低于下限 → 取下限
    assert local_tier.thinking_budget_for_chars(300, p) == p["min"]
    # 3K 字符 ≈ 2K token（chars_per_token=1.5）
    assert local_tier.thinking_budget_for_chars(3000, p) == 2000
    # 8K 字符 → 5334
    assert local_tier.thinking_budget_for_chars(8000, p) == 5334
    # 超长块撞上限
    assert local_tier.thinking_budget_for_chars(10**6, p) == p["max"]


def test_budget_reserves_output_room():
    """预算不得 ≥ max_tokens，否则正文没有 token 可用（实测吃满根因）。"""
    p = local_tier.DEFAULT_THINKING_BUDGET
    budget = local_tier.thinking_budget_for_chars(8000, p, max_tokens=3400)
    assert budget == 3400 - p["max_tokens_reserve"]
    assert budget < 3400


def test_budget_disabled_returns_none():
    p = {**local_tier.DEFAULT_THINKING_BUDGET, "enabled": False}
    assert local_tier.thinking_budget_for_chars(3000, p) is None


def test_budget_invalid_policy_is_safe():
    """缺字段/非法值 → 用默认策略，不抛异常、不返回 0。"""
    assert local_tier.thinking_budget_for_chars(3000, {}) == 2000
    assert local_tier.thinking_budget_for_chars(3000, {"enabled": "yes"}) == 2000
    assert local_tier.thinking_budget_for_chars(0, {}) == 512


# ---------------- 配置合并 ----------------

def test_thinking_budget_config_defaults_and_merge():
    default = config.DEFAULT_REFINE_CONFIG["local_model"]["thinking_budget"]
    assert default == local_tier.DEFAULT_THINKING_BUDGET
    merged = config._merge_refine_config({
        "local_model": {
            "enabled": True,
            "thinking_budget": {
                "enabled": False,
                "min": 256,
                "max": 4096,
                "chars_per_token": 2.0,
                "max_tokens_reserve": 768,
                "bogus": 1,
            },
        },
    })
    tb = merged["local_model"]["thinking_budget"]
    assert tb["enabled"] is False
    assert tb["min"] == 256
    assert tb["max"] == 4096
    assert tb["chars_per_token"] == 2.0
    assert tb["max_tokens_reserve"] == 768
    assert "bogus" not in tb
    # 非法值回落默认
    merged2 = config._merge_refine_config({
        "local_model": {
            "enabled": True,
            "thinking_budget": {"min": -1, "max": "big", "chars_per_token": 0,
                                "max_tokens_reserve": -5},
        },
    })
    tb2 = merged2["local_model"]["thinking_budget"]
    assert tb2["min"] == default["min"]
    assert tb2["max"] == default["max"]
    assert tb2["chars_per_token"] == default["chars_per_token"]
    assert tb2["max_tokens_reserve"] == default["max_tokens_reserve"]


def test_build_local_llm_cfg_attaches_budget_policy(cfg):
    lm = {
        "provider": "local-extract",
        "model": "sgme-q3s8",
        "max_tokens": 3400,
        "thinking_budget": dict(local_tier.DEFAULT_THINKING_BUDGET),
    }
    built = local_tier.build_local_llm_cfg(cfg["llm"], lm)
    head = built["chains"]["refinement"][0]
    assert head["thinking_budget"] == local_tier.DEFAULT_THINKING_BUDGET
    # 原配置不被污染
    assert "thinking_budget" not in cfg["llm"]["chains"]["refinement"][0]


# ---------------- 请求侧真实注入 ----------------

def _chat_response(content="[]"):
    return httpx.Response(200, json={
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    })


def _capture_client(captured: list[dict]):
    def handler(req: httpx.Request):
        captured.append(json.loads(req.content.decode("utf-8")))
        return _chat_response()

    return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)


def _local_llm(cfg, policy=None) -> dict:
    lm = {
        "provider": "local-extract",
        "model": "sgme-q3s8",
        "max_tokens": 3400,
        "thinking_budget": dict(policy or local_tier.DEFAULT_THINKING_BUDGET),
    }
    return local_tier.build_local_llm_cfg(cfg["llm"], lm)


def _conv(n_chars: int) -> str:
    return "# 2026-11-29T00:00:00Z user\n" + ("测" * n_chars)


def test_extract_injects_dynamic_budget_into_request(cfg):
    """3K 字符块 → 请求体带按块长算出的预算（不是固定 512）。"""
    captured: list[dict] = []
    cli = _capture_client(captured)
    conv = _conv(3000)
    l2.extract_memories(
        conv, cfg["dimensions"], _local_llm(cfg), client=cli,
        chunk_ts=["2026-11-29T00:00:00Z"],
        empty_retry_max_attempts=1,
    )
    assert len(captured) == 1
    expected = local_tier.thinking_budget_for_chars(
        len(conv), local_tier.DEFAULT_THINKING_BUDGET, 3400,
    )
    assert captured[0]["thinking_budget"] == expected
    assert captured[0]["thinking_budget"] > 512


def test_extract_budget_varies_by_chunk_length(cfg):
    """同一配置下，块越短预算越小（不是固定档位）。"""
    short: list[dict] = []
    long: list[dict] = []
    l2.extract_memories(
        _conv(900), cfg["dimensions"], _local_llm(cfg),
        client=_capture_client(short), chunk_ts=["2026-11-29T00:00:00Z"],
        empty_retry_max_attempts=1,
    )
    l2.extract_memories(
        _conv(2100), cfg["dimensions"], _local_llm(cfg),
        client=_capture_client(long), chunk_ts=["2026-11-29T00:00:00Z"],
        empty_retry_max_attempts=1,
    )
    assert short[0]["thinking_budget"] < long[0]["thinking_budget"]


def test_extract_cloud_tier_does_not_send_thinking_budget(cfg):
    """云端链没有思考预算策略 → 请求体不得多出 thinking_budget（零行为变化）。"""
    captured: list[dict] = []
    l2.extract_memories(
        _conv(3000), cfg["dimensions"], cfg["llm"],
        client=_capture_client(captured), chunk_ts=["2026-11-29T00:00:00Z"],
        empty_retry_max_attempts=1,
    )
    assert captured and "thinking_budget" not in captured[0]


def test_fingerprint_binds_thinking_budget_policy(cfg):
    """块级缓存指纹必须绑定预算策略，否则换策略会复用旧预算下的结果。"""
    base = _local_llm(cfg)
    other = _local_llm(cfg, {**local_tier.DEFAULT_THINKING_BUDGET, "max": 4096})
    assert l2.llm_fingerprint(base) != l2.llm_fingerprint(other)
