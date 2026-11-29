"""L1 空结果重试：模型返回空数组时加提示重试一次（2026-09-11）。

背景：本地模型在 L1 提炼上存在「空结果」的静默丢失——输出 `[]`（completion_tokens≈2），
旧逻辑解析成功即 return 并记 status=ok，该块内容永久不入库。
实测（longmemeval q2 库）：l1_extraction 95 次中 12 次空结果（12.6%），
其中含答案所在块 → recall@8 归零。

修复口径：空数组视为可疑 → 加提示重试一次；仍空则正常返回（空块合法，不抛错）。
"""
from __future__ import annotations

import httpx
import pytest

from sgme import config as sgme_config
from sgme.engine import l2_extraction as l1_mod


@pytest.fixture
def cfg():
    """加载真实配置（含 llm 链与维度注册表）。"""
    return sgme_config.load_config()


_MEM = {
    "content": "用户每天通勤单程 45 分钟",
    "dimensions": ["技术栈"],
    "memory_type": "persona",
    "priority": 70,
    "time_velocity": "static",
}
_MEM_BODY = __import__("json").dumps([_MEM], ensure_ascii=False)

# B206（T-201）：新增 EMPTY_RETRY_MIN_CONV_CHARS=200 —— 短会话的空结果视为
# 「有意空」不重试（寒暄类会话不再多花一次调用）。本文件原用 12 字短文本，
# 现统一改用 ≥200 字长文本以命中「长会话仍重试」分支（短会话分支见末尾用例）。
# v027+ 提示词含 {{chunk_time}}，缺锚不允许空替换（会抛 RefineError）；
# 本文件用例只验「空结果/空 content 的重试语义」，时间锚给固定值即可。
_TS: list[str | None] = ["2026-11-29T00:00:00Z"]

_LONG_CONV = (
    "用户说：我每天通勤单程 45 分钟，早上七点半出门，先骑共享单车到地铁站，"
    "再坐四号线换乘二号线，到公司楼下的便利店买杯美式，九点前打卡。"
    "最近在考虑搬家到公司附近，通勤时间能压到十五分钟以内，"
    "但那边的房租比现在贵两千块左右，还在权衡要不要为了通勤方便多花这笔钱。"
    "助手回复：如果按每天来回一个半小时算，一个月就是三十多个小时，"
    "折算成时薪其实不低；不过搬家还有押金、中介费和通勤之外的生活半径变化，"
    "建议先列一下那边的菜市场、健身房和地铁末班车时间再决定。"
    "用户又说：也是，我主要还是想在路上听播客，坐地铁比骑车方便，"
    "先把现在的续租合同看到年底，到时候再看房价和通勤的取舍。"
)


def _client_seq(bodies: list[str]):
    """按顺序返回响应，并记录每次请求体（用于断言重试次数与提示词）。"""
    import json

    calls: list[str] = []
    state = {"i": 0}

    def handler(req):
        calls.append(req.content.decode("utf-8", "replace"))
        i = state["i"]
        state["i"] = i + 1
        body = bodies[min(i, len(bodies) - 1)]
        return httpx.Response(200, json={"choices": [{"message": {"content": body}}]})

    return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False), calls


def test_empty_then_memories_retries(cfg):
    """首次空数组 → 重试 → 第二次返回记忆：应拿到记忆，且确实调了 2 次。"""
    cli, calls = _client_seq(["[]", _MEM_BODY])
    memories, _, _ = l1_mod.extract_memories(_LONG_CONV, cfg["dimensions"], cfg["llm"], client=cli, chunk_ts=_TS)
    assert len(calls) == 2, f"空结果应重试一次，实际调用 {len(calls)} 次"
    assert len(memories) == 1, "重试后应拿到记忆"
    assert "45" in memories[0]["content"]


def test_empty_twice_returns_empty_without_raise(cfg):
    """空结果重试预算 3 次（T-440：由 2 提到 3）→ 三次都空则正常返回空列表，不抛异常。"""
    cli, calls = _client_seq(["[]", "[]"])
    memories, _, _ = l1_mod.extract_memories(_LONG_CONV, cfg["dimensions"], cfg["llm"], client=cli, chunk_ts=_TS)
    assert len(calls) == 3, f"空结果最多重试 2 次（共 3 次调用），实际调用 {len(calls)} 次"
    assert memories == []


def test_empty_content_is_retryable_not_parse_error(cfg):
    """T-442：提供商空 content → 立即按可重试错误处理，外层块级重试后成功。"""
    cli, calls = _client_seq(["", _MEM_BODY])
    memories, _, _ = l1_mod.extract_memories(
        _LONG_CONV, cfg["dimensions"], cfg["llm"], client=cli,
        chunk_retry_times=1, chunk_retry_backoff_s=0, chunk_ts=_TS,
    )
    assert len(calls) == 2, f"空 content 应触发一次块级重试，实际调用 {len(calls)} 次"
    assert len(memories) == 1


def test_empty_content_exhausts_chunk_retries(cfg):
    """T-442：持续空 content → 用尽块级重试后抛 RefineError（不吞成空块）。"""
    cli, calls = _client_seq(["", "", ""])
    with pytest.raises(l1_mod.RefineError):
        l1_mod.extract_memories(
            _LONG_CONV, cfg["dimensions"], cfg["llm"], client=cli,
            chunk_retry_times=1, chunk_retry_backoff_s=0, chunk_ts=_TS,
        )
    assert len(calls) == 2, f"空 content 不再叠加解析重试（1+1 次），实际 {len(calls)} 次"


def test_nonempty_no_extra_call(cfg):
    """首次就有记忆 → 不重试。"""
    cli, calls = _client_seq([_MEM_BODY])
    memories, _, _ = l1_mod.extract_memories("用户说每天通勤 45 分钟", cfg["dimensions"], cfg["llm"], client=cli, chunk_ts=_TS)
    assert len(calls) == 1, f"非空结果不应重试，实际调用 {len(calls)} 次"
    assert len(memories) == 1


def test_retry_prompt_adds_empty_hint(cfg):
    """重试时的提示词应带上「上次为空」的追加提示。"""
    cli, calls = _client_seq(["[]", _MEM_BODY])
    l1_mod.extract_memories(
        _LONG_CONV, cfg["dimensions"], cfg["llm"], client=cli,
        # v027+ 提示词含 {{chunk_time}}，缺锚会抛 RefineError（不允许空替换）——
        # 本用例只为验「空结果重试提示」，时间锚给一个固定值即可。
        chunk_ts=["2026-11-29T00:00:00Z"],
    )
    assert len(calls) == 2
    first, second = calls[0], calls[1]
    assert "上次" in second or "空" in second, "重试提示词应说明上次输出为空"
    assert second != first, "重试提示词必须与首次不同"


def test_short_conv_empty_no_retry(cfg):
    """B206：短会话（<200 字）的空结果视为「有意空」，不重试。

    v007 允许空数组后，寒暄类会话若仍走空重试会平白多花一次 LLM 调用。
    """
    cli, calls = _client_seq(["[]", _MEM_BODY])
    memories, _, _ = l1_mod.extract_memories("嗯嗯好的", cfg["dimensions"], cfg["llm"], client=cli, chunk_ts=_TS)
    assert len(calls) == 1, f"短会话空结果不应重试，实际调用 {len(calls)} 次"
    assert memories == []
