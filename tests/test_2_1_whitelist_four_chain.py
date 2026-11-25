"""2.1 白名单四连锁回归（WP7 验收判据 2，2026-11-25）。

历史事故形态：白名单重建 dict 时吃掉字段（已复发两次，2.0 字段由
tests/test_l2_field_passthrough.py 锁，2.1 字段此前无锁）。

四条落库路径：
  ① L2 解析（parse_scene_output → records_to_items）
  ② L3 落库（_extra_of → insert_memory extra=）
  ③ L1.5 降级直存（pipeline._fallback_direct_store 手写 extra tuple）
  ④ refine 归一化（refine_file 透传白名单）

同一批 2.1 字段（type_axis / scope / owner_role_id / evidence_count /
stated_at / occurred_at_source / occurred_precision / occurred_range / seq）
任一路径丢字段即红。另含端到端：②真实 insert_memory 落库后读回全部非空
（`_extra_of` 只取非 None，字段名拼错会静默丢——所以必须落到 DB 行上验）。
"""

from __future__ import annotations

import json
import sqlite3
import types

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.raw import store as raw_store
from sgme.engine import l2_extract, l2_extraction, l3_adjudicate, pipeline, refine

# ---- 2.1 白名单九字段（含合法 None 语义除外，这里全部给非空值） ----
F21 = {
    "type_axis": "semantic",
    "scope": "agent",
    "owner_role_id": "role-qa",
    "evidence_count": 3,
    "stated_at": "2026-11-20T10:00:00Z",
    "occurred_at_source": "extracted",
    "occurred_precision": "day",
    "occurred_range": "2026-11-18/2026-11-20",
    "seq": 7,
}


@pytest.fixture
def conns(tmp_path, monkeypatch):
    cfg = sgme_config.load_config()
    monkeypatch.setattr(sgme_config, "RAW_DIR", tmp_path / "raw")
    mem, sess, wiki = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    yield cfg, mem, sess
    for c in (mem, sess, wiki):
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


def _seed(sess: sqlite3.Connection, file_id: str = "f-21chain") -> None:
    msgs = [
        {"timestamp": "2026-11-20T10:00:01Z", "role": "user",
         "content": "部署脚本要用蓝绿发布"},
        {"timestamp": "2026-11-20T10:00:02Z", "role": "assistant", "content": "好"},
    ]
    raw_store.write_new_file(
        file_id=file_id, session_key="21chain", started_at="2026-11-20T10:00:00Z",
        agent_id=None, source_type="session", first_messages=msgs,
    )
    from sgme.data import session_dao

    session_dao.insert_raw_file(
        sess, file_id=file_id, path=raw_store.relative_path(file_id),
        session_key="21chain", started_at="2026-11-20T10:00:00Z",
        status="new", last_refined_seq=0, size=0, content_hash=None,
    )


# ---------- ① L2 解析（parse_scene_output extra） ----------

def test_path1_parse_scene_output_carries_2_1_fields(conns):
    """2.0 单元输出里带 2.1 字段时，parse → records_to_items 不得吃掉。"""
    cfg, mem, sess = conns
    unit = {
        "route": "memory",
        "main_event": {
            "content": "部署脚本用蓝绿发布",
            "occurred_at": "2026-11-20",
            # 2.1 字段挂在主干上
            **F21,
        },
        "facts": [
            {"content": "回滚按钮要保留", "type": "constraint", "split": False,
             **F21},
        ],
        "dimensions": [{"id": "preferences"}],
    }
    records = l2_extract.parse_scene_output(
        json.dumps([unit], ensure_ascii=False), cfg["dimensions"])
    assert records, "解析应产出记录"
    items = l2_extract.records_to_items(records, cfg["dimensions"])
    assert items, "records_to_items 应产出 item"
    it = items[0]
    lost = [k for k, v in F21.items() if it.get(k) != v]
    assert not lost, f"L2 解析路径丢 2.1 字段: {lost}"


# ---------- ② L3 落库（_extra_of → insert_memory extra=） ----------

def test_path2_store_memory_extra_carries_2_1_fields(conns, monkeypatch):
    cfg, mem, sess = conns
    captured: dict = {}

    def fake_insert(conn, **kwargs):
        captured.update(kwargs)
        return "mid-21"

    monkeypatch.setattr(memory_dao, "insert_memory", fake_insert)
    new_mem = {
        "content": "部署脚本用蓝绿发布",
        "memory_type": "fact",
        "priority": 80,
        "time_velocity": "static",
        "dimension_ids": ["preferences"],
        "occurred_at": None,
        **F21,
    }
    mid = l3_adjudicate._store_memory(
        mem, new_mem, cfg["dimensions"], source_ref=None, prompt_version="v013")
    assert mid == "mid-21"
    extra = captured.get("extra") or {}
    lost = [k for k, v in F21.items() if extra.get(k) != v]
    assert not lost, f"L3 落库 extra 丢 2.1 字段: {lost}"


def test_path2_store_memory_db_row_all_non_null(conns):
    """端到端：真实 insert_memory 落库后读回，九字段全部非空。

    `_extra_of` 只取非 None 值——字段名拼错会静默丢（不报错），
    所以必须验 DB 行，不能只验 extra dict。
    """
    cfg, mem, sess = conns
    new_mem = {
        "content": "部署脚本用蓝绿发布（落库读回）",
        "memory_type": "fact",
        "priority": 80,
        "time_velocity": "static",
        "dimension_ids": ["preferences"],
        "occurred_at": None,
        **F21,
    }
    mid = l3_adjudicate._store_memory(
        mem, new_mem, cfg["dimensions"], source_ref=None, prompt_version="v013")
    mem.commit()
    row = mem.execute(
        "SELECT type_axis, scope, owner_role_id, evidence_count, stated_at, "
        "occurred_at_source, occurred_precision, occurred_range, seq "
        "FROM memories WHERE memory_id=?", (mid,)).fetchone()
    assert row is not None
    got = dict(row)
    lost = [k for k, v in F21.items() if got.get(k) != v]
    assert not lost, f"落库读回丢 2.1 字段: {lost}（got={got}）"


# ---------- ③ L1.5 降级直存（pipeline._fallback_direct_store） ----------

def test_path3_fallback_direct_store_carries_2_1_fields(conns, monkeypatch):
    cfg, mem, sess = conns
    captured: list = []

    def fake_insert(conn, **kwargs):
        captured.append(kwargs)
        return f"mid-{len(captured)}"

    monkeypatch.setattr(memory_dao, "insert_memory", fake_insert)
    rec = {
        "content": "部署脚本用蓝绿发布（降级直存）",
        "memory_type": "fact",
        "priority": 80,
        "time_velocity": "static",
        "dimension_ids": ["preferences"],
        "occurred_at": None,
        **F21,
    }
    fr = types.SimpleNamespace(memories=[rec], file_id="f-21chain")
    stats = pipeline._fallback_direct_store(fr, mem, cfg, ["f-21chain:1"])
    assert stats["stored"] == 1
    assert captured, "insert_memory 未被调用"
    extra = captured[0].get("extra") or {}
    lost = [k for k, v in F21.items() if extra.get(k) != v]
    assert not lost, f"L1.5 降级直存丢 2.1 字段: {lost}"


def test_path3_fallback_direct_store_db_row_all_non_null(conns):
    """降级直存端到端：真库落库读回九字段全部非空。"""
    cfg, mem, sess = conns
    rec = {
        "content": "部署脚本用蓝绿发布（降级真库）",
        "memory_type": "fact",
        "priority": 80,
        "time_velocity": "static",
        "dimension_ids": ["preferences"],
        "occurred_at": None,
        **F21,
    }
    fr = types.SimpleNamespace(memories=[rec], file_id="f-21chain-b")
    stats = pipeline._fallback_direct_store(fr, mem, cfg, ["f-21chain-b:1"])
    assert stats["stored"] == 1
    mem.commit()
    rows = mem.execute(
        "SELECT memory_id, type_axis, scope, owner_role_id, evidence_count, "
        "stated_at, occurred_at_source, occurred_precision, occurred_range, seq "
        "FROM memories WHERE content LIKE '%降级真库%'").fetchall()
    assert len(rows) == 1
    got = dict(rows[0])
    lost = [k for k, v in F21.items() if got.get(k) != v]
    assert not lost, f"降级直存落库读回丢 2.1 字段: {lost}（got={got}）"


# ---------- ④ refine 归一化 ----------

def test_path4_refine_normalization_keeps_2_1_fields(conns, monkeypatch):
    """refine_file 归一化白名单不得吃掉 2.1 字段。"""
    cfg, mem, sess = conns
    _seed(sess)
    raw_memory = {
        "content": "部署脚本要用蓝绿发布",
        "dimensions": ["preferences"],
        "memory_type": "persona",
        "priority": 80,
        "time_velocity": "static",
        "source_message_ids": [1],
        "occurred_at": None,
        "supersedes": [],
        "facts": [],
        # passthrough 六字段（stated_at/seq 由 refine 计算，不注入）
        "type_axis": F21["type_axis"],
        "scope": F21["scope"],
        "owner_role_id": F21["owner_role_id"],
        "evidence_count": F21["evidence_count"],
        "occurred_at_source": "extracted",
        "occurred_precision": F21["occurred_precision"],
        "occurred_range": F21["occurred_range"],
    }
    monkeypatch.setattr(
        l2_extraction, "extract_memories",
        lambda *a, **kw: ([raw_memory], "fake-provider",
                          {"stage": "l1_extraction", "version": "v013",
                           "variant": None}),
    )
    result = refine.refine_file("f-21chain", mem, sess, cfg)
    assert result.status == "refined", result.error
    assert result.memories, "应当产出至少一条记忆"
    m = result.memories[0]
    expect = {
        "type_axis": F21["type_axis"],
        "scope": F21["scope"],
        "owner_role_id": F21["owner_role_id"],
        "evidence_count": F21["evidence_count"],
        "occurred_at_source": "extracted",
        "occurred_precision": F21["occurred_precision"],
        "occurred_range": F21["occurred_range"],
    }
    lost = [k for k, v in expect.items() if m.get(k) != v]
    assert not lost, f"refine 归一化丢 2.1 字段: {lost}"
    # refine 计算字段：stated_at 取消息级时间戳，seq 单调
    assert m.get("stated_at") == "2026-11-20T10:00:01Z"
    assert m.get("seq") == 1


def test_path4_refine_then_store_db_row_all_non_null(conns, monkeypatch):
    """④→② 连锁端到端：refine 归一化产物直接 _store_memory 真库读回。"""
    cfg, mem, sess = conns
    _seed(sess)
    raw_memory = {
        "content": "部署脚本要用蓝绿发布（连锁端到端）",
        "dimensions": ["preferences"],
        "memory_type": "persona",
        "priority": 80,
        "time_velocity": "static",
        "source_message_ids": [1],
        "occurred_at": None,
        "supersedes": [],
        "facts": [],
        "type_axis": F21["type_axis"],
        "scope": F21["scope"],
        "owner_role_id": F21["owner_role_id"],
        "evidence_count": F21["evidence_count"],
        "occurred_at_source": "extracted",
        "occurred_precision": F21["occurred_precision"],
        "occurred_range": F21["occurred_range"],
    }
    monkeypatch.setattr(
        l2_extraction, "extract_memories",
        lambda *a, **kw: ([raw_memory], "fake-provider",
                          {"stage": "l1_extraction", "version": "v013",
                           "variant": None}),
    )
    result = refine.refine_file("f-21chain", mem, sess, cfg)
    assert result.status == "refined", result.error
    assert result.memories
    mid = l3_adjudicate._store_memory(
        mem, result.memories[0], cfg["dimensions"],
        source_ref="f-21chain:1", prompt_version="v013")
    mem.commit()
    row = mem.execute(
        "SELECT type_axis, scope, owner_role_id, evidence_count, stated_at, "
        "occurred_at_source, occurred_precision, occurred_range, seq "
        "FROM memories WHERE memory_id=?", (mid,)).fetchone()
    assert row is not None
    got = dict(row)
    expect = {
        "type_axis": F21["type_axis"],
        "scope": F21["scope"],
        "owner_role_id": F21["owner_role_id"],
        "evidence_count": F21["evidence_count"],
        "occurred_precision": F21["occurred_precision"],
        "occurred_range": F21["occurred_range"],
    }
    lost = [k for k, v in expect.items() if got.get(k) != v]
    assert not lost, f"④→② 连锁落库丢 2.1 字段: {lost}（got={got}）"
    # 计算字段非空：stated_at=消息时间戳，occurred_at_source=extracted（模型未抽时
    # 本路径记 fallback，这里 source_message_ids 命中 → extracted）
    assert got.get("stated_at"), "stated_at 应为消息级时间戳"
    assert got.get("occurred_at_source") in ("extracted", "fallback")
    assert got.get("seq") == 1
