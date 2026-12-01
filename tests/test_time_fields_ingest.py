# -*- coding: utf-8 -*-
"""时间字段入库规范回归锁（设计总纲 v2.0 §10.5，2026-12-01）。

缺陷 2：规则 V3 / V4 只写在文档里，入库前没有执行。
- V3（§10.5 六条规范 #1）：occurred_at 入库前统一为 UTC ``...Z``。带偏移先换算；naive 视作 UTC；
  归一后仍不是 ``Z`` 形态的脏串按时间不明处理（None），不带脏格式入库。
- V4（§10.5 三条硬规则 #2、六条规范 #2/#3）：occurred_at 为空 = 时间不明，occurred_at_source=fallback，
  occurred_precision 只能是 approx（模型给了则保留）或 unknown；绝不把 created_at / 块时间写进 occurred_at。

覆盖四道闸门：refine 归一化、L3 落库（含合并并集）、L1.5 降级直存、refine_file 端到端（真实 L0 消息）。
除 LLM 提取边界外不做 mock。
"""

from __future__ import annotations

import types

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_dao, session_dao
from sgme.engine import l2_extraction as l2_mod
from sgme.engine import l3_adjudicate, pipeline
from sgme.engine import refine as refine_mod
from sgme.raw import store


@pytest.fixture
def cfg():
    return config.load_config()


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


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    rd = tmp_path / "raw"
    rd.mkdir()
    monkeypatch.setattr(config, "RAW_DIR", rd)
    return rd


def _raw(src_ids=(), **extra) -> dict:
    """与 `_validate_item` 形状一致的原始记忆；默认不带任何 2.1 时间字段（模拟生产输入）。"""
    item = {
        "content": "用户偏好深色主题",
        "dimensions": ["preferences"],
        "memory_type": "fact",
        "priority": 70,
        "time_velocity": "static",
        "source_message_ids": list(src_ids),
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
    item.update(extra)
    return item


def _normalize(cfg, mem_conn, raw: list[dict], seq_ts: dict) -> dict:
    out, _ = refine_mod.normalize_memories(
        raw, cfg["dimensions"], mem_conn, file_id="f-ts", seq_ts=seq_ts, sunk_refs=[],
    )
    assert len(out) == 1, "测试前提：应产出一条归一化记忆"
    return out[0]


# ---------------------------------------------------------------- V3：UTC ...Z

@pytest.mark.parametrize(
    ("raw_ts", "expect"),
    [
        ("2026-09-01T16:00:00+08:00", "2026-09-01T08:00:00Z"),  # 东八区 → UTC
        ("2026-09-01T03:00:00-05:00", "2026-09-01T08:00:00Z"),  # 西五区 → UTC
        ("2026-09-01T08:00:00Z", "2026-09-01T08:00:00Z"),       # 已是 UTC，原样
        ("2026-09-01T08:00:00", "2026-09-01T08:00:00Z"),        # naive 视作 UTC（不猜本地时区）
    ],
)
def test_occurred_at_is_normalized_to_utc_z(cfg, mem_conn, raw_ts, expect):
    m = _normalize(cfg, mem_conn, [_raw(src_ids=[1])], {1: raw_ts})
    assert m["occurred_at"] == expect
    assert m["occurred_at"].endswith("Z") and "+" not in m["occurred_at"]
    assert m["occurred_at_source"] == "extracted"


def test_unparseable_occurred_at_is_treated_as_unknown(cfg, mem_conn):
    """V3 形态守门：归一后仍非 ...Z 的脏串不许入库 → 时间不明（None + fallback + unknown）。"""
    m = _normalize(cfg, mem_conn, [_raw(src_ids=[1])], {1: "昨天下午"})
    assert m["occurred_at"] is None
    assert m["occurred_at_source"] == "fallback"
    assert m["occurred_precision"] == "unknown"


def test_stored_occurred_at_reads_back_as_utc_z(cfg, mem_conn):
    """落库读回：带偏移的消息时间经归一化后，库里只能是 UTC ...Z。"""
    m = _normalize(cfg, mem_conn, [_raw(src_ids=[1])], {1: "2026-09-01T16:00:00+08:00"})
    mid = l3_adjudicate._store_memory(
        mem_conn, m, cfg["dimensions"], source_ref=None, prompt_version="v-test",
    )
    row = mem_conn.execute(
        "SELECT occurred_at, occurred_at_source FROM memories WHERE memory_id=?", (mid,),
    ).fetchone()
    assert row["occurred_at"] == "2026-09-01T08:00:00Z"
    assert row["occurred_at_source"] == "extracted"


# ---------------------------------------------------------------- V4：时间不明

def test_empty_occurred_at_forces_unknown_precision_and_fallback(cfg, mem_conn):
    """模型给了 day 但无有效时间 → 精度强制 unknown（day 不许留在空时间上）。"""
    m = _normalize(cfg, mem_conn, [_raw(occurred_precision="day")], {})
    assert m["occurred_at"] is None
    assert m["occurred_at_source"] == "fallback"
    assert m["occurred_precision"] == "unknown"


def test_model_approx_precision_is_kept_when_occurred_at_empty(cfg, mem_conn):
    """V4：模型给了 approx（约略年份）则保留 approx，区间原样带过。"""
    m = _normalize(
        cfg, mem_conn,
        [_raw(occurred_precision="approx", occurred_range="2025..2026")], {},
    )
    assert m["occurred_at"] is None
    assert m["occurred_at_source"] == "fallback"
    assert m["occurred_precision"] == "approx"
    assert m["occurred_range"] == "2025..2026"


def test_missing_precision_defaults_to_unknown_when_occurred_at_empty(cfg, mem_conn):
    m = _normalize(cfg, mem_conn, [_raw()], {})
    assert m["occurred_at"] is None
    assert m["occurred_precision"] == "unknown"


def test_chunk_time_never_backfills_occurred_at(cfg, mem_conn):
    """兜底禁令：无消息时间时，块时间只能进 stated_at，绝不进 occurred_at。"""
    m = _normalize(cfg, mem_conn, [_raw(_chunk_ts="2026-10-01T10:00:00Z")], {})
    assert m["occurred_at"] is None
    assert m["stated_at"] == "2026-10-01T10:00:00Z"
    assert m["occurred_at_source"] == "fallback"


def test_store_never_backfills_occurred_at_from_created_at(cfg, mem_conn):
    """落库闸门：occurred_at 为空时，即使带着 created_at 也必须落 NULL（不回填入库时刻）。"""
    m = _normalize(cfg, mem_conn, [_raw()], {})
    m["created_at"] = "2026-12-01T00:00:00Z"
    mid = l3_adjudicate._store_memory(
        mem_conn, m, cfg["dimensions"], source_ref=None, prompt_version="v-test",
    )
    row = mem_conn.execute(
        "SELECT occurred_at, occurred_at_source, occurred_precision, created_at "
        "FROM memories WHERE memory_id=?", (mid,),
    ).fetchone()
    assert row["created_at"] == "2026-12-01T00:00:00Z", "前提：created_at 已写入"
    assert row["occurred_at"] is None
    assert row["occurred_at_source"] == "fallback"
    assert row["occurred_precision"] == "unknown"


# ---------------------------------------------------------------- 其它入库路径

def test_merge_takes_occurred_at_and_its_source_from_the_same_row(cfg, mem_conn):
    """合并行：occurred_at 取自候选时，来源与精度必须跟着候选走（不许「有时间 + fallback」）。"""
    cand = _normalize(
        cfg, mem_conn,
        [_raw(src_ids=[1], content="旧记忆：格式检查用 Black", occurred_precision="day")],
        {1: "2026-08-01T00:00:00Z"},
    )
    cand_id = l3_adjudicate._store_memory(
        mem_conn, cand, cfg["dimensions"], source_ref=None, prompt_version="v-test",
    )
    new_mem = _normalize(cfg, mem_conn, [_raw(content="新记忆：格式检查改用 Ruff")], {})
    merged_id = l3_adjudicate._merge_memory(
        mem_conn, new_mem, [cand_id], "格式检查统一用 Ruff", cfg["dimensions"],
        source_ref=None, prompt_version="v-test",
    )
    row = mem_conn.execute(
        "SELECT occurred_at, occurred_at_source, occurred_precision FROM memories WHERE memory_id=?",
        (merged_id,),
    ).fetchone()
    assert row["occurred_at"] == "2026-08-01T00:00:00Z"
    assert row["occurred_at_source"] == "extracted", "时间取自候选，来源必须同行，不许留 fallback"
    assert row["occurred_precision"] == "day", "精度同样跟随时间所在的候选行"


def test_degraded_direct_store_persists_occurred_at_and_source(cfg, mem_conn):
    """L1.5 降级直存同样要落 occurred_at（否则库里是「extracted + NULL 时间」的矛盾行）。"""
    m = _normalize(
        cfg, mem_conn,
        [_raw(src_ids=[1], content="降级直存时间用例")],
        {1: "2026-09-01T16:00:00+08:00"},
    )
    fr = types.SimpleNamespace(memories=[m], file_id="f-ts")
    stats = pipeline._fallback_direct_store(fr, mem_conn, cfg, ["f-ts:1"])
    assert stats["stored"] == 1
    row = mem_conn.execute(
        "SELECT occurred_at, occurred_at_source FROM memories WHERE content=?",
        ("降级直存时间用例",),
    ).fetchone()
    assert row["occurred_at"] == "2026-09-01T08:00:00Z"
    assert row["occurred_at_source"] == "extracted"


def test_refine_file_e2e_offset_timestamp_is_stored_as_utc_z(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    """真实 L0 链路：消息时间带 +08:00 → 入库 occurred_at 为同一时刻的 UTC ...Z（非注入）。"""
    fid = "f-ts-e2e"
    msgs = [
        {"timestamp": "2026-09-01T16:00:00+08:00", "role": "user", "content": "我更喜欢深色主题"},
        {"timestamp": "2026-09-01T16:01:00+08:00", "role": "assistant", "content": "记下了"},
    ]
    store.write_new_file(
        file_id=fid, session_key="sess_ts", started_at="2026-09-01T16:00:00+08:00",
        agent_id="test", first_messages=msgs,
    )
    session_dao.insert_raw_file(
        session_conn, file_id=fid, path=store.relative_path(fid), session_key="sess_ts",
        started_at="2026-09-01T16:00:00+08:00", agent_id="test", status="new",
        size=store.file_size(fid),
    )

    def fake_chunk(*args, **kwargs):
        return ([_raw(src_ids=[1], content="用户更喜欢深色主题")], "agnes",
                {"stage": "l1_extraction", "version": "v023", "variant": None,
                 "chunk_failures": 0, "chunk_total": 1, "l1_truncated_chunks": 0})

    monkeypatch.setattr(l2_mod, "_extract_chunk_with_retry", fake_chunk)
    result = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)
    assert result.status == "refined", result.error
    assert result.memories, "测试前提：应产出记忆"
    m = result.memories[0]
    assert m["occurred_at"] == "2026-09-01T08:00:00Z"
    assert m["occurred_at_source"] == "extracted"
