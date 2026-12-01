# -*- coding: utf-8 -*-
"""T-466：图召回邻居按请求维度过滤（TDD 红→绿）。

背景：`_graph_candidates` 的 1-hop 邻居 SQL 没有 dimension 过滤——带
``dimensions=["goals"]`` 的检索会把 identity/work 等其它维度的邻居经
图路（RRF 融合）带回结果，违反「维度过滤」的请求语义。

设计口径（主设计文档 §12 只写「图召回 = 关系边 + 1-hop」，未定义跨维度
联想语义）→ 按最小过滤实现：邻居候选在 ``search.graph.top_n`` 截断**之前**
按请求 ``dimensions``/``match`` 过滤（match=any 至少一个；all 全部命中），
与 BM25/向量路的维度过滤语义一致。无 dimensions 时行为不变。
"""
from __future__ import annotations

import sqlite3

from sgme.data import db as db_mod
from sgme.data import edge_dao
from sgme.data import search as search_mod


# ---------- 测试库构造 ----------

_CONTENT = {
    "m1": "alpha", "m2": "beta", "m3": "gamma", "m4": "delta",
}


def _conn(tmp_path) -> sqlite3.Connection:
    return db_mod.connect_memory(tmp_path)


def _register_dim(conn: sqlite3.Connection, dim_id: str) -> None:
    """注册测试维度（memory_tags.dimension_id 有 FK，必须先建注册行）。"""
    conn.execute(
        "INSERT OR IGNORE INTO dimension_registry "
        "(id, display_name, category, time_velocity, ttl_days, description, active, created_at) "
        "VALUES (?,?,?,?,?,?,1,?)",
        (dim_id, dim_id, "test", "dynamic", 30, "", "2026-01-01T00:00:00Z"),
    )


def _mem(conn: sqlite3.Connection, mid: str) -> None:
    conn.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity, "
        "ttl_days, created_at, updated_at, status, occurred_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mid, _CONTENT[mid], "episodic", 50, "dynamic", None,
         "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "active", "2026-01-01T00:00:00Z"),
    )


def _tag(conn: sqlite3.Connection, mid: str, dim_id: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO memory_tags (memory_id, dimension_id) VALUES (?,?)",
        (mid, dim_id),
    )


def _cfg(**graph_extra) -> dict:
    graph = {"enabled": True}
    graph.update(graph_extra)
    return {"search": {"vector": {"enabled": False}, "graph": graph}}


def _build_db(tmp_path) -> sqlite3.Connection:
    """m1 种子；m2=goals、m3=identity、m4=work，均与 m1 有边。"""
    conn = _conn(tmp_path)
    for d in ("goals", "identity", "work", "status"):
        _register_dim(conn, d)
    for m in ("m1", "m2", "m3", "m4"):
        _mem(conn, m)
    _tag(conn, "m1", "goals")
    _tag(conn, "m2", "goals")
    _tag(conn, "m3", "identity")
    _tag(conn, "m4", "work")
    conn.commit()
    for mid in ("m2", "m3", "m4"):
        edge_dao.create_edge(conn, "m1", mid, "belongs_to", weight=1.0, source="system")
    conn.commit()
    return conn


# ---------- _graph_candidates 单测 ----------

def test_graph_candidates_filter_neighbors_by_dimensions_any(tmp_path):
    """match=any：只保留至少命中一个请求维度的邻居。"""
    conn = _build_db(tmp_path)
    cands = search_mod._graph_candidates(
        conn, [{"memory_id": "m1"}], [], _cfg(), dimensions=["goals"], match="any",
    )
    assert [c["memory_id"] for c in cands] == ["m2"]
    db_mod.close(conn)


def test_graph_candidates_without_dimensions_unchanged(tmp_path):
    """不传 dimensions（图召回独立调用）→ 旧行为不变。"""
    conn = _build_db(tmp_path)
    cands = search_mod._graph_candidates(
        conn, [{"memory_id": "m1"}], [], _cfg(),
    )
    assert {c["memory_id"] for c in cands} == {"m2", "m3", "m4"}
    db_mod.close(conn)


def test_graph_candidates_match_all_requires_every_dimension(tmp_path):
    """match=all：邻居必须命中全部请求维度。"""
    conn = _build_db(tmp_path)
    _tag(conn, "m2", "status")  # m2 = goals + status；m3 只有 identity
    conn.commit()
    any_c = search_mod._graph_candidates(
        conn, [{"memory_id": "m1"}], [], _cfg(),
        dimensions=["goals", "status"], match="any",
    )
    assert [c["memory_id"] for c in any_c] == ["m2"]
    all_c = search_mod._graph_candidates(
        conn, [{"memory_id": "m1"}], [], _cfg(),
        dimensions=["goals", "status"], match="all",
    )
    assert [c["memory_id"] for c in all_c] == ["m2"]
    # goals + work：m2 缺 work、m4 缺 goals → all 为空；any 命中 m2/m4
    assert search_mod._graph_candidates(
        conn, [{"memory_id": "m1"}], [], _cfg(),
        dimensions=["goals", "work"], match="all",
    ) == []
    db_mod.close(conn)


def test_graph_candidates_dimension_filter_before_top_n(tmp_path):
    """过滤必须在 top_n 截断前：高分配错维度邻居不得挤掉低分正确维度邻居。"""
    conn = _conn(tmp_path)
    for d in ("goals", "identity", "work"):
        _register_dim(conn, d)
    for m in ("m1", "m2", "m3", "m4"):
        _mem(conn, m)
    _tag(conn, "m2", "goals")
    _tag(conn, "m3", "identity")
    _tag(conn, "m4", "work")
    conn.commit()
    edge_dao.create_edge(conn, "m1", "m2", "belongs_to", weight=0.5, source="system")
    edge_dao.create_edge(conn, "m1", "m3", "belongs_to", weight=9.0, source="system")
    edge_dao.create_edge(conn, "m1", "m4", "belongs_to", weight=8.0, source="system")
    conn.commit()

    cands = search_mod._graph_candidates(
        conn, [{"memory_id": "m1"}], [], _cfg(top_n=1),
        dimensions=["goals"], match="any",
    )
    assert [c["memory_id"] for c in cands] == ["m2"]
    db_mod.close(conn)


# ---------- search_memories 集成 ----------

def _search(conn, query: str, **kwargs) -> list[dict]:
    return search_mod.search_memories(
        conn, None, query=query, limit=10, include_sources=False,
        cfg=_cfg(), **kwargs,
    )


def test_search_memories_dimensions_filters_graph_neighbors(tmp_path):
    """带 dimensions 的检索：图邻居同样受维度过滤（跨维度邻居不回流）。"""
    conn = _build_db(tmp_path)
    res = _search(conn, "alpha", dimensions=["goals"], match="any")
    ids = [r["memory_id"] for r in res]
    assert "m1" in ids and "m2" in ids
    assert "m3" not in ids and "m4" not in ids
    assert all("graph" in r["routes"] for r in res)
    db_mod.close(conn)


def test_search_memories_no_dimensions_keeps_all_neighbors(tmp_path):
    """不带 dimensions：图邻居全保留（旧行为，回归保护）。"""
    conn = _build_db(tmp_path)
    res = _search(conn, "alpha")
    ids = [r["memory_id"] for r in res]
    assert {"m1", "m2", "m3", "m4"} <= set(ids)
    db_mod.close(conn)
