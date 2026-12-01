"""T-447①：L1 分块与上下文窗口配平。

背景（2026-11-24 实测）：16K ctx + v026 提示词（空模板 ≈ 10.4k token）+ 8K 字符块
+ 输出预算会超过 16384，Strata 直接 panic。修法不是改提示词，而是在分块前读
provider 的 ``context_window``，把块长压到本轮真正放得下的尺寸；块长只降不升，
且不低于训练/评测口径的下限。
"""

from __future__ import annotations

import pytest

from sgme import config
from sgme.engine import l2_extraction as l2
from sgme.prompts import BucketCtx


@pytest.fixture
def cfg():
    return config.load_config()


# ---------------- 纯函数：token/字符预算 ----------------

def test_fit_16k_shrinks_v026_eight_k_chunk_to_about_four_k():
    """16K ctx + v026（≈10.4k token）+ 2.5K 输出 → 8K 块必须降到 4K 量级。"""
    fitted = l2.fit_chunk_size_for_context(
        8000,
        context_window=16384,
        output_tokens=2500,
        prompt_tokens=10400,
        safety_tokens=1024,
        chars_per_token=1.5,
        min_chunk_size=3000,
    )
    # (16384 - 2500 - 10400 - 1024) × 1.5 = 3690
    assert fitted == 3690
    assert 3000 <= fitted < 8000


def test_fit_large_ctx_keeps_base_chunk():
    """32K/200K ctx 不该把块长改大，也不该无谓改小。"""
    assert l2.fit_chunk_size_for_context(
        8000, context_window=32768, output_tokens=2500, prompt_tokens=10400,
        safety_tokens=1024, chars_per_token=1.5, min_chunk_size=3000,
    ) == 8000


def test_fit_tiny_ctx_clamps_to_min_chunk():
    """ctx 小到连提示词都放不下 → 退回下限，绝不给 0/负块长。"""
    assert l2.fit_chunk_size_for_context(
        8000, context_window=8192, output_tokens=3400, prompt_tokens=9000,
        safety_tokens=1024, chars_per_token=1.5, min_chunk_size=3000,
    ) == 3000


def test_fit_missing_context_window_keeps_base():
    """provider 没配 context_window → 保持现行块长（零行为变化）。"""
    assert l2.fit_chunk_size_for_context(
        8000, context_window=None, output_tokens=2500, prompt_tokens=10400,
    ) == 8000


def test_fit_uses_rendered_prompt_of_pinned_version(cfg):
    """块长估算必须按链首节点 ctx + 实际钉版提示词，而不是拍常量。"""
    llm_cfg = {
        "chains": {
            "refinement": [
                {"provider": "local-extract", "context_window": 16384, "max_tokens": 2500}
            ]
        }
    }
    ctx = BucketCtx(overrides={"l1_extraction": "v026"})
    fitted = l2.fit_chunk_size_to_context(
        8000, llm_cfg, cfg["dimensions"], ctx,
        {"enabled": True, "min_chunk_size": 3000, "safety_tokens": 1024,
         "chars_per_token": 1.5},
    )
    assert 3000 <= fitted <= 4500


def test_fit_v029_short_prompt_keeps_eight_k_at_16k(cfg):
    """v029 模板比 v026 短得多（≈5K 字符）→ 同样 16K ctx 不必降块。"""
    llm_cfg = {
        "chains": {
            "refinement": [
                {"provider": "local-extract", "context_window": 16384, "max_tokens": 2500}
            ]
        }
    }
    ctx = BucketCtx(overrides={"l1_extraction": "v029"})
    fitted = l2.fit_chunk_size_to_context(
        8000, llm_cfg, cfg["dimensions"], ctx,
        {"enabled": True, "min_chunk_size": 3000, "safety_tokens": 1024,
         "chars_per_token": 1.5},
    )
    assert fitted == 8000


def test_fit_disabled_keeps_base(cfg):
    llm_cfg = {
        "chains": {"refinement": [{"context_window": 16384, "max_tokens": 2500}]}
    }
    assert l2.fit_chunk_size_to_context(
        8000, llm_cfg, cfg["dimensions"], None, {"enabled": False},
    ) == 8000


# ---------------- 配置合并 ----------------

def test_context_fit_config_defaults_and_merge():
    default = config.DEFAULT_L2_EXTRACTION_CONFIG["context_fit"]
    assert default["enabled"] is True
    assert default["min_chunk_size"] >= 2000
    assert default["safety_tokens"] > 0
    assert default["chars_per_token"] > 0

    merged = config._merge_l2_extraction_config({
        "chunk_size": 5000,
        "context_fit": {
            "enabled": False,
            "min_chunk_size": 2500,
            "safety_tokens": 2048,
            "chars_per_token": 2.0,
            "bogus": 1,
        },
    })
    assert merged["chunk_size"] == 5000
    cf = merged["context_fit"]
    assert cf["enabled"] is False
    assert cf["min_chunk_size"] == 2500
    assert cf["safety_tokens"] == 2048
    assert cf["chars_per_token"] == 2.0
    assert "bogus" not in cf
    # 防可变默认共享：改合并结果不能污染模块级默认值
    cf["min_chunk_size"] = 999
    assert config.DEFAULT_L2_EXTRACTION_CONFIG["context_fit"]["min_chunk_size"] != 999


def test_context_fit_is_writable_through_config_api():
    """B121 系列教训：新键不进 SECTION_KEYS → 接口写入被静默丢弃。"""
    assert "context_fit" in config.SECTION_KEYS["l2_extraction"]
