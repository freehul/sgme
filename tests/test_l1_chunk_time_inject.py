# -*- coding: utf-8 -*-
"""tests/test_l1_chunk_time_inject.py：2.1 §7.4 {{chunk_time}} 注入（C8 四路回归锁）。

验收口径（提炼提示词变更规格 §三/§四）：
1. 模板含 ``{{chunk_time}}``（v027+）且给了锚 → 渲染文本含 UTC ``...Z`` 时间；
2. 含占位而锚缺失 → ``RefineError``（**不许静默空替换**——空锚让模型拿
   训练数据猜时间，比整块失败更危险）；
3. +08:00 偏移归一为 UTC Z（81% 存量是 +08:00，字符串排序会错序）；
4. **C8 锁**：4 个渲染点（首渲染 + 解析失败重试 + 空结果重试 + 语言漂移重试）
   全部带 chunk_time——漏一处 = 重试路径静默退化成"没有锚"。
"""
from __future__ import annotations

import inspect
import re

import pytest

from sgme.engine import l2_extraction as l2
from sgme.engine.l2_extraction import RefineError, _render_extraction_text, _to_utc_z

TEMPLATE = (
    "当前会话时间：`{{chunk_time}}`（UTC ISO8601）。\n"
    "维度：{{dimensions}}\n会话：{{conversation}}\n沉淀：{{sunk_refs}}\n"
)
DIMS = [{"id": "preferences", "display_name": "偏好", "active": 1}]


class TestChunkTimeRender:
    def test_renders_utc_anchor(self):
        out = _render_extraction_text(TEMPLATE, "会话", DIMS, chunk_time="2026-11-25T11:48:00+08:00")
        assert "`2026-11-25T03:48:00Z`" in out, "+08:00 必须归一为 UTC Z"
        assert "{{chunk_time}}" not in out

    def test_missing_anchor_raises_not_empty_replace(self):
        with pytest.raises(RefineError, match="chunk_time"):
            _render_extraction_text(TEMPLATE, "会话", DIMS, chunk_time=None)
        with pytest.raises(RefineError, match="chunk_time"):
            _render_extraction_text(TEMPLATE, "会话", DIMS, chunk_time="  ")

    def test_no_placeholder_ignores_missing_anchor(self):
        """v026 模板无占位 → 不带锚也不报错（零回归，灰度安全）。"""
        legacy = TEMPLATE.replace("`{{chunk_time}}`（UTC ISO8601）。", "")
        out = _render_extraction_text(legacy, "会话", DIMS, chunk_time=None)
        assert "{{chunk_time}}" not in out

    def test_to_utc_z_matrix(self):
        assert _to_utc_z("2026-11-25T11:48:00+08:00") == "2026-11-25T03:48:00Z"
        assert _to_utc_z("2026-11-25T03:48:00Z") == "2026-11-25T03:48:00Z"
        assert _to_utc_z(None) is None
        assert _to_utc_z("") is None
        assert _to_utc_z("2026-11-25 03:48:00") == "2026-11-25T03:48:00Z"  # naive 视作 UTC


class TestC8AllFourRenderPaths:
    """C8 回归锁：所有渲染点都必须透传 chunk_time。

    源级锁（比 mock 4 次 LLM 更强）：``_render_extraction_text`` 共 5 处调用
    （公开 render_extraction + 块函数首渲染 + 3 个重试分支），除公开函数外
    其余全部必须带 ``chunk_time=``——漏一处即红。
    """

    def test_all_internal_render_sites_carry_chunk_time(self):
        src = inspect.getsource(l2)
        sites = [ln for ln in src.splitlines()
                 if "_render_extraction_text(" in ln and "def " not in ln]
        assert len(sites) >= 4, f"渲染调用点应 ≥4 处，实际 {len(sites)}（结构变了请同步本锁）"
        missing = [ln.strip() for ln in sites if "chunk_time" not in ln]
        assert not missing, f"以下渲染点漏带 chunk_time（C8：重试路径静默丢锚）:\n" + "\n".join(missing)

    def test_extract_memories_threads_chunk_times_per_chunk(self, monkeypatch):
        captured: list[str | None] = []

        def fake_chunk(conversation, dimensions, llm_cfg, **kwargs):
            captured.append(kwargs.get("chunk_time"))
            return ([], "agnes", {"stage": "l1_extraction", "version": "v026",
                                  "variant": None, "chunks": [],
                                  "chunk_failures": 0, "chunk_total": 1,
                                  "l1_truncated_chunks": 0})

        monkeypatch.setattr(l2, "_extract_chunk_with_retry", fake_chunk)
        l2.extract_memories(
            ["块A", "块B"], [], {}, chunk_ts=["2026-11-01T18:00:00+08:00", None],
        )
        assert captured == ["2026-11-01T10:00:00Z", None], \
            "extract_memories 必须把 chunk_ts 逐块归一 UTC 后透传"
