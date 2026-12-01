"""tests/test_search_three_source_budget.py：2.1 三源并检 + 预算 + route 过滤（WP5a）。

覆盖（方案 V2.2 §7.0 / §7.3 C-4）：
1. 默认三源并检：scopes 不传 → cfg["search"]["default_sources"]
   （["memory","wiki","skills"]）驱动，memory/wiki_pages/skills 三层结果并存
2. wiki 层只取页面摘要 ≤5（三源并检模式封顶）
3. skills 层只取元信息 ≤8（name/description/category，不带 content）
4. route 过滤（C-4）：route='skill'（2.1 新值）与 route='skill_candidate'
   （2.0 旧别名）的记忆都不出现在 memory 结果里（锁别名归一）；
   route=NULL 照常返回；显式 scopes 同样过滤
5. 空列表 / 缺键 default_sources → 保持既有行为（memory+skills，零回归）
6. budget 形参：三源合计条数截到预算（按 memory → wiki → skills 顺序）
"""
from __future__ import annotations

from pathlib import Path

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.data import wiki_dao
from sgme.data.search import init_fts
from sgme.data.search import vector as vector_mod
from sgme.operations.search import search
from sgme.wiki.fts import init_wiki_fts


# ---------- fixtures（照抄 test_operations_search.py 隔离口径） ----------


@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def mock_vector(monkeypatch):
    """向量 embed 打桩为不可用（离线确定性；skills 向量路同样降级 BM25）。"""
    monkeypatch.setattr(vector_mod, "embed", lambda query, cfg, client=None: None)
    import sgme.skills.vectors as sv

    def _boom(texts, cfg, timeout=None):
        raise RuntimeError("mock_vector: skills vector unavailable")

    monkeypatch.setattr(sv, "embed_texts", _boom)


@pytest.fixture
def conns(tmp_path, cfg):
    """三库连接 + FTS 虚拟表初始化（memory/wiki BM25 主路必需）。"""
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    init_fts(mem_conn)
    init_wiki_fts(wiki_conn)
    yield mem_conn, session_conn, wiki_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


# ---------- 工具 ----------


def _insert_memory(mem_conn, content: str, dims: list[str], route: str | None = None) -> str:
    """插入一条测试记忆；route 非 None 时补 route 值（insert_memory 无该形参）。"""
    mid = memory_dao.insert_memory(
        mem_conn, content=content, memory_type="fact",
        priority=90, time_velocity="static", ttl_days=None,
        dimension_ids=dims,
    )
    if route is not None:
        mem_conn.execute(
            "UPDATE memories SET route=? WHERE memory_id=?", (route, mid),
        )
        mem_conn.commit()
    return mid


def _insert_skill_tree(tmp_path: Path, names: list[str], keyword: str) -> str:
    """造 git 源技能目录（<dir>/<name>/SKILL.md，全部含 keyword），返回目录路径。"""
    root = tmp_path / "skills_tree"
    for name in names:
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {keyword} 部署工具 {name}\n"
            f"version: 1.0.0\n---\n# {keyword}\n{keyword} 用法说明",
            encoding="utf-8",
        )
    return str(root)


def _by_source(res, source: str) -> list[dict]:
    return [r for r in res.data["results"] if r["source"] == source]


# ---------- 1. 默认三源并检 ----------


def test_default_three_sources_merged(conns, cfg, mock_vector, tmp_path):
    """scopes 不传 → cfg default_sources 驱动三源并检，三层结果并存。"""
    mem_conn, session_conn, wiki_conn = conns
    _insert_memory(mem_conn, "NAS 部署配置记录", ["preferences"])
    wiki_dao.insert_page(
        wiki_conn, "page-nas", "NAS 部署指南", "NAS 部署的完整流程说明",
    )
    cfg["skills"] = {
        "enabled": True,
        "source_dirs": [_insert_skill_tree(tmp_path, ["nas-deploy"], "NAS")],
        "budget": 40,
    }

    res = search(mem_conn, session_conn, cfg, query="NAS 部署", wiki_conn=wiki_conn)

    assert res.ok is True
    sources = {r["source"] for r in res.data["results"]}
    assert {"memory", "wiki_pages", "skills"} <= sources


# ---------- 2. wiki 摘要 ≤5 ----------


def test_wiki_summary_capped_at_five(conns, cfg, mock_vector):
    """三源并检模式：7 个命中页面 → wiki 层只返回 ≤5 条（封顶）。"""
    mem_conn, session_conn, wiki_conn = conns
    for i in range(7):
        wiki_dao.insert_page(
            wiki_conn, f"page-nas-{i}", f"NAS 部署指南 {i}",
            f"NAS 部署流程第 {i} 篇完整说明",
        )

    res = search(mem_conn, session_conn, cfg, query="NAS 部署", wiki_conn=wiki_conn)

    assert res.ok is True
    wiki_hits = _by_source(res, "wiki_pages")
    assert 0 < len(wiki_hits) <= 5


# ---------- 3. skills 元信息 ≤8 ----------


def test_skills_meta_capped_at_eight(conns, cfg, mock_vector, tmp_path):
    """三源并检模式：10 个命中技能 → skills 层只返回 ≤8 条，且不带 content。"""
    mem_conn, session_conn, wiki_conn = conns
    cfg["skills"] = {
        "enabled": True,
        "source_dirs": [_insert_skill_tree(tmp_path, [f"k8s-tool-{i}" for i in range(10)], "k8s")],
        "budget": 40,
    }

    res = search(mem_conn, session_conn, cfg, query="k8s 部署", wiki_conn=wiki_conn)

    assert res.ok is True
    skill_hits = _by_source(res, "skills")
    assert 0 < len(skill_hits) <= 8
    for s in skill_hits:
        assert "content" not in s  # 元信息 ≤8：name/description/category，无正文


# ---------- 4. route 过滤（§7.3 C-4，锁别名归一） ----------


def test_memory_route_filter_locks_alias_normalization(conns, cfg, mock_vector):
    """route='skill'（2.1 新值）与 route='skill_candidate'（2.0 旧别名）都不进
    memory 结果；route=NULL 照常返回；显式 scopes 同样过滤。"""
    mem_conn, session_conn, wiki_conn = conns
    mid_plain = _insert_memory(mem_conn, "NAS 部署配置记录", ["preferences"])
    mid_new = _insert_memory(mem_conn, "NAS 部署技能页", ["preferences"], route="skill")
    mid_old = _insert_memory(
        mem_conn, "NAS 部署候选条目", ["preferences"], route="skill_candidate",
    )

    # 三源并检（scopes 不传）
    res = search(mem_conn, session_conn, cfg, query="NAS 部署", wiki_conn=wiki_conn)
    assert res.ok is True
    mids = {r["memory_id"] for r in _by_source(res, "memory")}
    assert mid_plain in mids
    assert mid_new not in mids
    assert mid_old not in mids

    # 显式 scopes（MCP 形态 ["memory"]）——C-4 是检索契约，不随 scopes 走
    res2 = search(mem_conn, session_conn, cfg, query="NAS 部署", scopes=["memory"], wiki_conn=wiki_conn)
    mids2 = {r["memory_id"] for r in _by_source(res2, "memory")}
    assert mid_plain in mids2
    assert mid_new not in mids2
    assert mid_old not in mids2


# ---------- 5. 空 default_sources 零回归 ----------


def test_empty_default_sources_zero_regression(conns, cfg, mock_vector):
    """default_sources 空列表 / 缺键 → 保持既有行为（memory+skills，不查 wiki）。"""
    mem_conn, session_conn, wiki_conn = conns
    _insert_memory(mem_conn, "NAS 部署配置记录", ["preferences"])
    wiki_dao.insert_page(
        wiki_conn, "page-nas", "NAS 部署指南", "NAS 部署的完整流程说明",
    )

    # 空列表 → 回落 DEFAULT_SCOPES（["memory","skills"]）
    cfg["search"]["default_sources"] = []
    res = search(mem_conn, session_conn, cfg, query="NAS 部署", wiki_conn=wiki_conn)
    assert res.ok is True
    assert _by_source(res, "wiki_pages") == []
    assert _by_source(res, "memory")

    # 缺键 → 同款回落
    cfg["search"].pop("default_sources")
    res2 = search(mem_conn, session_conn, cfg, query="NAS 部署", wiki_conn=wiki_conn)
    assert res2.ok is True
    assert _by_source(res2, "wiki_pages") == []
    assert _by_source(res2, "memory")


# ---------- 6. budget 合计预算 ----------


def test_budget_trims_total(conns, cfg, mock_vector, tmp_path):
    """三源各命中若干条 → budget=2 时合计条数 ≤2（按源顺序截断）。"""
    mem_conn, session_conn, wiki_conn = conns
    for i in range(3):
        _insert_memory(mem_conn, f"NAS 部署配置记录第 {i} 条", ["preferences"])
    wiki_dao.insert_page(
        wiki_conn, "page-nas", "NAS 部署指南", "NAS 部署的完整流程说明",
    )
    cfg["skills"] = {
        "enabled": True,
        "source_dirs": [_insert_skill_tree(tmp_path, ["nas-deploy"], "NAS")],
        "budget": 40,
    }

    res = search(mem_conn, session_conn, cfg, query="NAS 部署", budget=2, wiki_conn=wiki_conn)

    assert res.ok is True
    assert len(res.data["results"]) <= 2
