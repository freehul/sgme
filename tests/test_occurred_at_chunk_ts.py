# -*- coding: utf-8 -*-
"""D-26 回归：occurred_at 必须来自「会话时间」而不是「提炼落库时间」（2026-11-13）。

背景：2.0 提示词（l1_extraction v013 起）不再产出 source_message_ids，归一化层
拿不到精确映射就退回 None，落库时兜底成 created_at → 时间轴实际按提炼时间排。
修复：提炼侧按块记录「该块最大消息时间」（extract_memories 的 chunk_ts），
归一化层在无 source_message_ids 时用它兜底。

本文件锁死三件事：
1. 无 source_message_ids 时 occurred_at = 块级会话时间；
2. 有 source_message_ids 时仍以精确消息时间为准（优先级不被兜底覆盖）；
3. 端到端 refine_file：L0 消息时间是 11-05，落库时间是「现在」→ 结果必须是 11-05。
"""

from __future__ import annotations

import pytest

from sgme import config
from sgme.data import db as db_mod, memory_dao, session_dao
from sgme.engine import l2_extraction as l2_mod
from sgme.engine import refine as refine_mod
from sgme.raw import store


@pytest.fixture
def cfg():
    return config.load_config()


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    rd = tmp_path / "raw"
    rd.mkdir()
    monkeypatch.setattr(config, "RAW_DIR", rd)
    return rd


@pytest.fixture
def mem_conn(tmp_path, cfg):
    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


@pytest.fixture
def session_conn(tmp_path):
    conn = db_mod.connect_session(tmp_path)
    yield conn
    conn.close()


def _mem(content="用户偏好深色主题", *, src_ids=None, chunk_ts=None):
    """构造 _validate_item 形状的记忆（2.0 字段齐全，避免下游白名单丢弃）。"""
    item = {
        "content": content,
        "dimensions": ["preferences"],
        "memory_type": "fact",
        "priority": 70,
        "time_velocity": "static",
        "source_message_ids": list(src_ids or []),
        "supersedes": [],
        "facts": [],
        "type": "偏好",
        "subject": "self",
        "certainty": "confirmed",
        "derivation": "fact",
        "modality": "done",
        "route": "memory",
        "occurred_at": None,
    }
    if chunk_ts:
        item["_chunk_ts"] = chunk_ts
    return item


def _setup_raw_file(raw_dir, session_conn, file_id="f-occ", messages=None):
    msgs = messages or [
        {"timestamp": "2026-11-05T10:00:00Z", "role": "user", "content": "我更喜欢深色主题"},
        {"timestamp": "2026-11-05T10:01:00Z", "role": "assistant", "content": "记下了"},
    ]
    store.write_new_file(
        file_id=file_id, session_key="sess_occ",
        started_at="2026-11-05T10:00:00Z", agent_id="test",
        first_messages=msgs,
    )
    session_dao.insert_raw_file(
        session_conn, file_id=file_id, path=store.relative_path(file_id),
        session_key="sess_occ", started_at="2026-11-05T10:00:00Z",
        agent_id="test", status="new", size=store.file_size(file_id),
    )
    return file_id


# ---------------------------------------------------------------- 归一化层

def test_normalize_falls_back_to_chunk_ts(cfg, mem_conn):
    raw = [_mem(chunk_ts="2026-10-01T10:00:00Z")]
    normalized, _ = refine_mod.normalize_memories(
        raw, cfg["dimensions"], mem_conn, file_id="f1", seq_ts={}, sunk_refs=[],
    )
    # ---- 2.1 §7.4 规范 2（2026-11-25）：块时间不再写回 occurred_at ----
    # 「时间不明」= occurred_at IS NULL + occurred_at_source='fallback'；
    # 块时间改由 stated_at 承载（消息级 → 块级），读时排序/展示兜底。
    assert normalized[0]["occurred_at"] is None
    assert normalized[0]["stated_at"] == "2026-10-01T10:00:00Z"
    assert normalized[0]["occurred_at_source"] == "fallback"
    assert normalized[0]["seq"] == 1, "seq 由 refine 生成（同会话单调）"


def test_source_message_ids_win_over_chunk_ts(cfg, mem_conn):
    raw = [_mem(src_ids=[5], chunk_ts="2026-10-01T10:00:00Z")]
    normalized, _ = refine_mod.normalize_memories(
        raw, cfg["dimensions"], mem_conn, file_id="f1",
        seq_ts={5: "2026-09-01T08:00:00Z"}, sunk_refs=[],
    )
    # 精确消息时间 = 事件时间（extracted），块时间退居 stated_at
    assert normalized[0]["occurred_at"] == "2026-09-01T08:00:00Z"
    assert normalized[0]["stated_at"] == "2026-09-01T08:00:00Z"
    assert normalized[0]["occurred_at_source"] == "extracted"


def test_no_chunk_ts_leaves_none(cfg, mem_conn):
    """两者都缺 → occurred_at/stated_at 全 None，source=fallback（2.1 口径）。"""
    raw = [_mem()]
    normalized, _ = refine_mod.normalize_memories(
        raw, cfg["dimensions"], mem_conn, file_id="f1", seq_ts={}, sunk_refs=[],
    )
    assert normalized[0]["occurred_at"] is None
    assert normalized[0]["stated_at"] is None
    assert normalized[0]["occurred_at_source"] == "fallback"


def test_seq_monotonic_within_session(cfg, mem_conn):
    raw = [_mem("第一条"), _mem("第二条"), _mem("第三条")]
    normalized, _ = refine_mod.normalize_memories(
        raw, cfg["dimensions"], mem_conn, file_id="f1", seq_ts={}, sunk_refs=[],
    )
    seqs = [m["seq"] for m in normalized]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs), "seq 同会话内严格单调"


# ---------------------------------------------------------------- 提取层打标

def test_extract_memories_tags_each_chunk(monkeypatch, cfg):
    calls = {"n": 0}

    def fake_chunk(*args, **kwargs):
        calls["n"] += 1
        return ([_mem(f"块{calls['n']}的记忆")], "agnes",
                {"stage": "l1_extraction", "version": "v023", "variant": None})

    monkeypatch.setattr(l2_mod, "_extract_chunk_with_retry", fake_chunk)
    memories, _provider, _meta = l2_mod.extract_memories(
        ["chunk-A", "chunk-B"], cfg["dimensions"], {},
        chunk_ts=["2026-11-01T10:00:00Z", "2026-11-02T10:00:00Z"],
    )
    assert [m["_chunk_ts"] for m in memories] == [
        "2026-11-01T10:00:00Z", "2026-11-02T10:00:00Z",
    ]


# ---------------------------------------------------------------- 端到端

def test_refine_file_uses_message_time_not_wall_clock(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch
):
    """L0 消息时间 11-05，提炼发生在「现在」→ occurred_at 必须是 11-05。"""
    fid = _setup_raw_file(raw_dir, session_conn, file_id="f-occ-e2e")

    def fake_chunk(*args, **kwargs):
        return ([_mem("用户更喜欢深色主题")], "agnes",
                {"stage": "l1_extraction", "version": "v023", "variant": None,
                 "chunk_failures": 0, "chunk_total": 1, "l1_truncated_chunks": 0})

    monkeypatch.setattr(l2_mod, "_extract_chunk_with_retry", fake_chunk)
    result = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)
    assert result.status == "refined", result.error
    assert result.memories, "未产出记忆，测试前提不成立"
    # 2.1：无 source_message_ids → occurred_at 保持 None；消息时间进 stated_at
    assert result.memories[0]["occurred_at"] is None
    assert result.memories[0]["stated_at"] == "2026-11-05T10:01:00Z"


# ---------------------------------------------------------------- UTC 归一（§10.5 V3 硬规则）

def test_normalize_converts_offset_to_utc(cfg, mem_conn):
    """§10.5 V3：occurred_at 非空时不得含 +08:00 偏移，归一化层转 Z 尾。

    stated_at 与 occurred_at 同源（消息级时刻），一并归一。
    """
    raw = [_mem(src_ids=[5], chunk_ts="2026-10-01T10:00:00+08:00")]
    normalized, _ = refine_mod.normalize_memories(
        raw, cfg["dimensions"], mem_conn, file_id="f1",
        seq_ts={5: "2026-09-01T08:00:00+08:00"}, sunk_refs=[],
    )
    assert normalized[0]["occurred_at"] == "2026-09-01T00:00:00Z"
    assert normalized[0]["stated_at"] == "2026-09-01T00:00:00Z"
    assert "+08:00" not in normalized[0]["occurred_at"]


def test_store_memory_normalizes_offset_utc(mem_conn):
    """memory_dao 兜底（缺陷 2）：任何路径传带偏移时间落库，读回必须是 Z 尾。

    设计文档 §10.5「occurred_at 写入即归一 UTC」——落库出口唯一
    （insert_memory），兜底归一防非 refine 路径（补导入等）带偏移混写。
    """
    mid = memory_dao.insert_memory(
        mem_conn,
        content="时间归一兜底",
        memory_type="fact", priority=50, time_velocity="static", ttl_days=90,
        dimension_ids=[], sources=[("test", "session")],
        prompt_version="v-test",
        occurred_at="2026-09-01T08:00:00+08:00",
    )
    row = mem_conn.execute(
        "SELECT occurred_at FROM memories WHERE memory_id=?", (mid,),
    ).fetchone()
    assert row["occurred_at"] == "2026-09-01T00:00:00Z"


def test_store_memory_keeps_naive_as_utc(mem_conn):
    """naive 时间戳（无偏移）视作已是 UTC（不猜本地时区），补 Z 尾。"""
    mid = memory_dao.insert_memory(
        mem_conn,
        content="naive 时间视作 UTC",
        memory_type="fact", priority=50, time_velocity="static", ttl_days=90,
        dimension_ids=[], sources=[("test", "session")],
        prompt_version="v-test",
        occurred_at="2026-09-01T08:00:00",
    )
    row = mem_conn.execute(
        "SELECT occurred_at FROM memories WHERE memory_id=?", (mid,),
    ).fetchone()
    assert row["occurred_at"] == "2026-09-01T08:00:00Z"
