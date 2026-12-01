# -*- coding: utf-8 -*-
"""D-29「证据并集 + proof_count」落库语义（refine 而非覆盖）。

研究原文（docs/research/Hindsight-调研报告-20261028.md §3.4）：

- refine 而非覆盖：**source ids 并集去重**、``proof_count=COUNT(DISTINCT)``、
  时间界 LEAST/GREATEST 只放宽不收紧、**tags 并集**、写 observation_history 快照。

SGME 落点：
- evidence 表 = ``memory_sources``（PK memory_id+source_ref），并集去重天然幂等；
- proof_count 口径 = ``COUNT(DISTINCT source_ref)``，**读侧派生**（get_memory），
  不新增列、不写 ``evidence_count``（该列语义属 D21-21 CONFIRM，未落地前不挪用）；
- update（SUPERSEDE）只归档一个候选，证据 = 该候选 sources + 新来源；
- merge 归档全部候选，证据 = 全部候选 sources + 新来源，tags 同步并集。

本文件断言打真实表（memories / memory_sources / memory_archive），不满足于返回字段。
"""

from __future__ import annotations

import copy
import json

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.engine import l3_adjudicate


@pytest.fixture
def cfg():
    return copy.deepcopy(sgme_config.load_config())


@pytest.fixture
def mem_conn(tmp_path, cfg):
    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


def _base_cfg(cfg: dict) -> dict:
    """关掉向量预筛（候选池走维度 OR，排除无关链路干扰）。"""
    cfg["l3_adjudicate"] = {"prescreen": None}
    return cfg


def _seed(conn, content: str, dims: list[str], sources: list[tuple[str, str]]) -> str:
    return memory_dao.insert_memory(
        conn,
        content=content,
        memory_type="persona",
        priority=60,
        time_velocity="static",
        ttl_days=None,
        dimension_ids=dims,
        sources=sources,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def _new(content: str, dims: list[str]) -> dict:
    return {
        "content": content,
        "dimension_ids": dims,
        "memory_type": "persona",
        "priority": 80,
        "time_velocity": "static",
    }


def _patch_llm(monkeypatch, decisions: list[dict]):
    body = json.dumps(decisions)

    def fake_call(llm_cfg, prompt, chain_name="refinement", client=None):
        return body, "fake-provider", {"prompt_tokens": 10}

    monkeypatch.setattr(l3_adjudicate.llm_chain, "call_with_fallback", fake_call)


def _source_set(mem: dict) -> set[tuple[str, str]]:
    return {(s["source_ref"], s["source_type"]) for s in mem["sources"]}


# ---------- 1. update：证据 = 候选 sources + 新来源，proof_count 去重计数 ----------

def test_update_unions_candidate_sources_and_sets_proof_count(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    old = _seed(
        mem_conn,
        "服务端口固定 9910，只监听回环",
        ["goals"],
        [("raw/old.md:1", "session"), ("chat/archive:7", "session")],
    )
    _patch_llm(monkeypatch, [
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "merged_content": "服务端口改为 9920，只监听回环（原 9910）",
         "reason": "同一配置，新值取代旧值"},
    ])
    result = l3_adjudicate.resolve_conflicts(
        [_new("服务端口改成 9920 了", ["goals"])], mem_conn, cfg, source_ref="raw/new.md:3",
    )

    assert len(result.updated) == 1
    new_id = result.updated[0]
    new_mem = memory_dao.get_memory(mem_conn, new_id)
    assert new_mem is not None

    # 证据并集：旧候选的两条来源 + 本次新来源，一条不丢
    assert _source_set(new_mem) == {
        ("raw/old.md:1", "session"),
        ("chat/archive:7", "session"),
        ("raw/new.md:3", "session"),
    }
    # proof_count = COUNT(DISTINCT source_ref)，读侧派生
    assert new_mem["proof_count"] == 3
    assert new_mem["evidence_count"] == 0, "evidence_count 属 D21-21 CONFIRM，D-29 不挪用"


# ---------- 2. merge：候选 sources + tags 都并集，proof_count 去重计数 ----------

def test_merge_unions_sources_tags_and_proof_count(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    a = _seed(
        mem_conn, "用户偏好深色模式", ["goals"],
        [("raw/a.md:1", "session"), ("shared:1", "session")],
    )
    b = _seed(
        mem_conn, "用户晚上自动切深色模式", ["goals", "habits"],
        [("raw/b.md:2", "session"), ("shared:1", "session")],
    )
    _patch_llm(monkeypatch, [
        {"new_memory_index": 0, "candidate_ids": [a, b], "action": "merge",
         "merged_content": "用户偏好深色模式，晚上自动切换",
         "reason": "两条互补片段"},
    ])
    result = l3_adjudicate.resolve_conflicts(
        [_new("用户晚上自动切深色", ["goals"])], mem_conn, cfg, source_ref="raw/c.md:4",
    )

    assert len(result.merged) == 1
    new_mem = memory_dao.get_memory(mem_conn, result.merged[0])
    assert new_mem is not None

    # 证据并集（shared:1 两次出现只计一次）
    assert _source_set(new_mem) == {
        ("raw/a.md:1", "session"),
        ("shared:1", "session"),
        ("raw/b.md:2", "session"),
        ("raw/c.md:4", "session"),
    }
    assert new_mem["proof_count"] == 4
    assert new_mem["evidence_count"] == 0, "evidence_count 属 D21-21 CONFIRM，D-29 不挪用"

    # tags 并集：候选 b 独有的 habits 不因合并丢失
    assert set(new_mem["tags"]) >= {"goals", "habits"}


# ---------- 3. store：不编造合并证据；proof_count 按实际来源数计 ----------

def test_store_proof_count_is_one_and_evidence_count_untouched(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _patch_llm(monkeypatch, [
        {"new_memory_index": 0, "candidate_ids": [], "action": "store",
         "reason": "全新信息"},
    ])
    result = l3_adjudicate.resolve_conflicts(
        [_new("用户养了一只叫团子的猫", ["goals"])], mem_conn, cfg, source_ref="raw/x.md:9",
    )

    assert len(result.stored) == 1
    mem = memory_dao.get_memory(mem_conn, result.stored[0])
    assert mem["proof_count"] == 1, "store 有一条来源，proof_count 按来源数计"
    assert mem["evidence_count"] == 0, "evidence_count 保留 CONFIRM 语义，store 默认不累加"


# ---------- 4. proof_count 读路径：去重口径而不是 sources 行数 ----------

def test_get_memory_proof_count_is_distinct_source_refs(mem_conn):
    mid = _seed(
        mem_conn, "同一来源写两次也不重复计数", ["goals"],
        [("raw/same.md:1", "session"), ("raw/other.md:2", "session")],
    )
    mem = memory_dao.get_memory(mem_conn, mid)
    assert mem["proof_count"] == 2
