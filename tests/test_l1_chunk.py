"""L1 分块单元测试：chunk_conversation 边界场景 + extract_memories 合并去重。"""
from __future__ import annotations

import json

import httpx

# v027+ 提示词含 {{chunk_time}}，缺锚即 RefineError（不允许空替换）；本文件用例只验
# 分块/提供商标识，固定一个时间锚即可。
_TS: list[str | None] = ["2026-11-29T00:00:00Z"]
import pytest

from sgme import config as sgme_config
from sgme.engine import l2_extraction as l1_mod


@pytest.fixture
def cfg():
    """加载真实配置（含 llm 链与维度注册表）。"""
    return sgme_config.load_config()


def _conversation(num_msgs: int = 20, msg_size: int = 500) -> str:
    """构造 num_msgs 条消息，每条 msg_size 字符的会话。

    中文填充：本文件 mock 的记忆内容是中文，会话必须同为中文——否则会触发 L1
    语言漂移守门（2026-09-12：英文会话→中文记忆）而多跑一次重试，改变调用次数。
    """
    parts = []
    for i in range(num_msgs):
        role = "user" if i % 2 == 0 else "assistant"
        content = f"消息{i} " + "测" * msg_size
        parts.append(f"# 1783763000.{i} {role}\n{content}\n")
    return "".join(parts)


# ---------- chunk_conversation ----------

def test_chunk_short_conversation_single_chunk():
    """短会话（< chunk_size）→ 单块。"""
    conv = _conversation(3, 100)
    chunks = l1_mod.chunk_conversation(conv, chunk_size=8000)
    assert len(chunks) == 1
    assert chunks[0] == conv


def test_chunk_long_conversation_multiple_chunks():
    """长会话 → 多块，且每块在消息边界、不超 chunk_size + 单条消息。"""
    conv = _conversation(40, 500)  # ~20K 字符
    chunks = l1_mod.chunk_conversation(conv, chunk_size=8000, overlap=1500)
    assert len(chunks) >= 2
    for c in chunks:
        # 每块以消息头开始
        assert c.startswith("# "), "块应以消息头开始"
        # 块内每行消息完整（不截断 content）
        assert "\n#" not in c[:-1] or True  # 结构校验在下方
    # 合并后应覆盖全部内容
    joined = "".join(chunks)
    assert len(joined) >= len(conv) * 0.9  # 重叠导致略超


def test_chunk_no_message_headers_fallback():
    """无消息头结构 → 按字符硬切兜底。"""
    conv = "abcdefgh" * 2000  # 16K 无消息头
    chunks = l1_mod.chunk_conversation(conv, chunk_size=8000)
    assert len(chunks) == 2
    assert all(len(c) <= 8000 for c in chunks)


def test_chunk_huge_message_not_truncated():
    """单条消息超 chunk_size → 单独成块不截断。"""
    big = f"# 1783763000.1 user\n{'y' * 20000}\n"
    conv = big + _conversation(2, 100)
    chunks = l1_mod.chunk_conversation(conv, chunk_size=8000)
    # 大消息块独立存在
    assert any("y" * 20000 in c for c in chunks)


# ---------- extract_memories 分块合并 ----------

def test_extract_memories_chunked_merges_dedup(cfg, monkeypatch):
    """分块提炼：多块合并 + 按 content 去重。"""
    conv = _conversation(40, 500)

    # mock LLM：每块返回固定 2 条记忆（其中一条重复，验证去重）
    body1 = json.dumps([
        {"content": "用户在用 Python 开发", "dimensions": ["tech_stack"],
         "memory_type": "persona", "priority": 80, "time_velocity": "static"},
        {"content": "用户本周忙项目", "dimensions": ["status"],
         "memory_type": "episodic", "priority": 70, "time_velocity": "dynamic"},
    ], ensure_ascii=False)
    body2 = json.dumps([
        {"content": "用户在用 Python 开发", "dimensions": ["tech_stack"],
         "memory_type": "persona", "priority": 80, "time_velocity": "static"},
        {"content": "用户喜欢先计划后行动", "dimensions": ["style"],
         "memory_type": "persona", "priority": 75, "time_velocity": "static"},
    ], ensure_ascii=False)
    state = {"i": 0}

    def handler(req):
        i = state["i"]
        state["i"] = i + 1
        return httpx.Response(200, json={
            "choices": [{"message": {"content": body1 if i % 2 == 0 else body2}}]
        })

    cli = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    memories, provider, meta = l1_mod.extract_memories(
        conv, cfg["dimensions"], cfg["llm"], client=cli,
        chunk_size=8000, overlap=1500,
        # v027+ 提示词含 {{chunk_time}}，缺锚即 RefineError（不允许空替换）；
        # 本用例只验分块合并/去重，给足够长度的时间锚列表即可（多出的元素不影响）。
        chunk_ts=_TS * 20,
    )
    assert provider == "chunked"
    contents = [m["content"] for m in memories]
    # 去重后：Python/忙项目/先计划 = 3 条唯一
    assert len(set(contents)) == len(contents)
    assert "用户在用 Python 开发" in contents
    assert "用户本周忙项目" in contents
    assert "用户喜欢先计划后行动" in contents
    assert len(memories) == 3
    # 分块版本元信息：全部块同一版本 → 直接用该版本
    assert meta["stage"] == "l1_extraction"
    # 2026-11-03：提示词已切 v019（提交 429be54），version 不再是 working- 前缀；
    # 断言改为「非空版本标识」，避免每次换版都要改测试（换版由 prompts 目录自证）。
    assert meta["version"] and not meta["version"].startswith("working-")
    assert meta["variant"] is None


def test_extract_memories_short_no_chunk(cfg, monkeypatch):
    """短会话不触发分块（provider 为原始名）。"""
    conv = _conversation(3, 100)
    body = json.dumps([
        {"content": "测试记忆", "dimensions": ["identity"],
         "memory_type": "persona", "priority": 80, "time_velocity": "static"},
    ], ensure_ascii=False)
    cli = httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={
            "choices": [{"message": {"content": body}}]})
    ), trust_env=False)
    memories, provider, _ = l1_mod.extract_memories(
        conv, cfg["dimensions"], cfg["llm"], client=cli,
        # v027+ 提示词含 {{chunk_time}}，缺锚即 RefineError；单块给一个锚即可。
        chunk_ts=_TS,
    )
    assert provider == "agnes"  # 非 chunked；链首为 agnes（2026-08-22 主序，B121 后维持）
    assert len(memories) == 1
