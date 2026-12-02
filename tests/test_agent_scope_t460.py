# -*- coding: utf-8 -*-
"""T-460：agent scope 注入/会话隔离贯通测试。

红测试（实现前应失败）：agent_scope.enabled=true 时，
- inject 旧模板 / custom_filter / I1 / I2 只注入请求方 agent（+ NULL 无主 + default 共享）的记忆；
- /v1/search sessions 层只检索请求方 agent 的 L0 文件；
- core 记忆卡是单用户全局画像（memory_cards 无 agent_tag），scope 开启时仍必注；
- 默认关（agent_scope.enabled=false）行为完全不变。
"""
from __future__ import annotations

import copy
import sqlite3
from collections import OrderedDict

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_card_dao, memory_dao, session_dao
from sgme.data import search as search_mod
from sgme.engine import i1_gen
from sgme.operations.inject import inject as inject_operation
from sgme.operations.search import search as search_operation


# ---------- fixtures ----------

@pytest.fixture
def cfg():
    """默认配置 + 开启 agent scope（隔离测试）；raw_dir 置空防读生产目录。"""
    c = copy.deepcopy(sgme_config.load_config())
    c["agent_scope"] = {"enabled": True}
    c["paths"]["raw_dir"] = None
    c["inject"]["last_mentions"]["enabled"] = False
    return c


@pytest.fixture
def conns(tmp_path, cfg):
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    yield mem_conn, session_conn, wiki_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


@pytest.fixture(autouse=True)
def _reset_i1_cache(monkeypatch):
    monkeypatch.setattr(i1_gen, "_I1_CACHE", OrderedDict())


# ---------- 工具 ----------

def _insert(
    mem_conn: sqlite3.Connection,
    content: str,
    dims: list[str],
    agent_tag: str | None = None,
    priority: int = 90,
) -> str:
    return memory_dao.insert_memory(
        mem_conn,
        content=content,
        memory_type="persona",
        priority=priority,
        time_velocity="static",
        ttl_days=None,
        dimension_ids=dims,
        agent_tag=agent_tag,
    )


def _items(blocks: list[dict]) -> list[str]:
    return [it.get("content", "") for b in blocks for it in b.get("items") or []]


def _block_by_kind(blocks: list[dict], kind: str) -> dict | None:
    return next((b for b in blocks if b.get("kind") == kind), None)


def _raw_file(session_conn: sqlite3.Connection, file_id: str, agent_id: str) -> None:
    session_dao.insert_raw_file(
        session_conn,
        file_id=file_id,
        path=f"raw/sessions/{file_id}.md",
        session_key=f"alpha-session-{file_id}",
        started_at="2026-12-01T00:00:00Z",
        agent_id=agent_id,
        status="new",
        size=10,
    )


# ---------- inject 旧模板 ----------

def test_inject_i3_custom_filter_isolates_other_agent(conns, cfg):
    mem_conn, _s, _w = conns
    _insert(mem_conn, "alpha 我的身份", ["identity"], agent_tag="agent-a")
    _insert(mem_conn, "alpha 你的身份", ["identity"], agent_tag="agent-b")
    _insert(mem_conn, "alpha 无主身份", ["identity"], agent_tag=None)
    _insert(mem_conn, "alpha 共享身份", ["identity"], agent_tag="default")

    res = inject_operation(
        mem_conn, cfg, profile="i3",
        custom_filter={"dimensions": ["identity"], "limit": 10},
        caller="agent-a",
    )

    assert res.ok is True
    contents = _items(res.data["blocks"])
    assert "alpha 我的身份" in contents
    assert "alpha 无主身份" in contents
    assert "alpha 共享身份" in contents
    assert "alpha 你的身份" not in contents


def test_inject_i3_scope_off_unchanged(conns, cfg):
    """默认关：跨 agent 全通，行为与接线前一致。"""
    cfg["agent_scope"] = {"enabled": False}
    mem_conn, _s, _w = conns
    _insert(mem_conn, "alpha 我的身份", ["identity"], agent_tag="agent-a")
    _insert(mem_conn, "alpha 你的身份", ["identity"], agent_tag="agent-b")

    res = inject_operation(
        mem_conn, cfg, profile="i3",
        custom_filter={"dimensions": ["identity"], "limit": 10},
        caller="agent-a",
    )

    contents = _items(res.data["blocks"])
    assert "alpha 我的身份" in contents
    assert "alpha 你的身份" in contents


def test_inject_custom_filter_isolates_other_agent(conns, cfg):
    mem_conn, _s, _w = conns
    _insert(mem_conn, "alpha 我的目标", ["goals"], agent_tag="agent-a")
    _insert(mem_conn, "alpha 你的目标", ["goals"], agent_tag="agent-b")

    res = inject_operation(
        mem_conn, cfg, custom_filter={"dimensions": ["goals"]}, caller="agent-a",
    )

    contents = _items(res.data["blocks"])
    assert "alpha 我的目标" in contents
    assert "alpha 你的目标" not in contents


def test_inject_keeps_core_cards_under_scope(conns, cfg):
    """core 记忆卡无 agent_tag（单用户全局画像），scope 开启时仍必注。"""
    mem_conn, _s, _w = conns
    memory_card_dao.upsert_slot(
        mem_conn, "identity", "称呼", "测试用户", changed_by="user",
    )
    _insert(mem_conn, "alpha 你的身份", ["identity"], agent_tag="agent-b")

    res = inject_operation(
        mem_conn, cfg, profile="i3",
        custom_filter={"dimensions": ["identity"], "limit": 10},
        caller="agent-a",
    )
    core = _block_by_kind(res.data["blocks"], "core_cards")
    assert core is not None
    assert "测试用户" in _items([core])[0]
    assert "alpha 你的身份" not in _items(res.data["blocks"])


# ---------- I1 / I2 ----------

def test_i1_isolates_other_agent_and_cache_key(conns):
    """I1 top-1 必须按 agent 过滤（其他 agent 高优行不能挤掉本人行），缓存键含 agent。"""
    mem_conn, _s, _w = conns
    _insert(mem_conn, "I1 我的身份", ["identity"], agent_tag="agent-a", priority=90)
    _insert(mem_conn, "I1 你的身份", ["identity"], agent_tag="agent-b", priority=99)

    ra = i1_gen.generate_i1(mem_conn, role_id=None, agent_id="agent-a")
    rb = i1_gen.generate_i1(mem_conn, role_id=None, agent_id="agent-b")
    ra2 = i1_gen.generate_i1(mem_conn, role_id=None, agent_id="agent-a")

    text_a = "\n".join(b["lines"][0] for b in ra["blocks"] if b.get("lines"))
    text_b = "\n".join(b["lines"][0] for b in rb["blocks"] if b.get("lines"))
    assert "I1 我的身份" in text_a and "I1 你的身份" not in text_a
    assert "I1 你的身份" in text_b and "I1 我的身份" not in text_b
    assert ra["cache_key"] != rb["cache_key"]
    # 同 agent 再取 → 命中缓存且内容不串（缓存键含 agent + 时间戳）
    assert ra2["cache_key"] == ra["cache_key"]
    assert ra2["blocks"] == ra["blocks"]


def test_inject_i2_isolates_other_agent(conns, cfg):
    mem_conn, _s, _w = conns
    _insert(mem_conn, "I2 我的焦点", ["focus"], agent_tag="agent-a")
    _insert(mem_conn, "I2 你的焦点", ["focus"], agent_tag="agent-b")

    res = inject_operation(mem_conn, cfg, profile="i1i2i3", caller="agent-a")

    i2 = _block_by_kind(res.data["blocks"], "i2")
    assert i2 is not None
    contents = _items([i2])
    assert "I2 我的焦点" in contents
    assert "I2 你的焦点" not in contents


# ---------- sessions 检索 ----------

def test_search_sessions_isolates_other_agent_by_agent_id(conns, cfg):
    mem_conn, session_conn, _w = conns
    _raw_file(session_conn, "s-a", "agent-a")
    _raw_file(session_conn, "s-b", "agent-b")

    res = search_operation(
        mem_conn, session_conn, cfg,
        query="alpha-session", scopes=["sessions"], agent_id="agent-a",
    )

    assert res.ok is True
    files = {r["file_id"] for r in res.data["results"]}
    assert "s-a" in files
    assert "s-b" not in files


def test_search_sessions_isolates_by_caller_fallback(conns, cfg):
    """MCP 链路只传 caller（无 agent_id）时同样要隔离。"""
    mem_conn, session_conn, _w = conns
    _raw_file(session_conn, "s-a", "agent-a")
    _raw_file(session_conn, "s-b", "agent-b")

    res = search_operation(
        mem_conn, session_conn, cfg,
        query="alpha-session", scopes=["sessions"], caller="agent-a",
    )

    files = {r["file_id"] for r in res.data["results"]}
    assert files == {"s-a"}


def test_search_sessions_scope_off_unchanged(conns, cfg):
    cfg["agent_scope"] = {"enabled": False}
    mem_conn, session_conn, _w = conns
    _raw_file(session_conn, "s-a", "agent-a")
    _raw_file(session_conn, "s-b", "agent-b")

    res = search_operation(
        mem_conn, session_conn, cfg,
        query="alpha-session", scopes=["sessions"], agent_id="agent-a",
    )

    files = {r["file_id"] for r in res.data["results"]}
    assert files == {"s-a", "s-b"}


def test_search_sessions_body_fts_isolates_agent(conns, cfg, tmp_path):
    """正文 FTS 路也要过滤：查询词只在正文命中、不在 raw_files 元数据。"""
    from sgme.data.search import raw_fts

    mem_conn, session_conn, _w = conns
    raw_dir = tmp_path / "raw"
    (raw_dir / "sessions").mkdir(parents=True)
    raw_fts.init_raw_fts(session_conn)
    for fid, agent in [("body-a", "agent-a"), ("body-b", "agent-b")]:
        _raw_file(session_conn, fid, agent)
        p = raw_dir / "sessions" / f"{fid}.md"
        p.write_text(
            f"---\nfile_id: {fid}\n---\n\n共享正文词 alpha\n", encoding="utf-8",
        )
        assert raw_fts.index_raw_file(session_conn, p) is True
    cfg["paths"]["raw_dir"] = str(raw_dir)

    res = search_operation(
        mem_conn, session_conn, cfg,
        query="共享正文词", scopes=["sessions"], agent_id="agent-a",
    )

    files = {r["file_id"] for r in res.data["results"]}
    assert files == {"body-a"}


# ---------- 过滤函数对非记忆条目的容错（core_cards） ----------

def test_filter_agent_scope_passes_non_memory_items(conns):
    mem_conn, _s, _w = conns
    rows = [{"card_id": "identity", "content": "关于你", "title": "基本身份"}]
    assert search_mod._filter_agent_scope(mem_conn, rows, "agent-a") == rows


# ---------- I3 / 附加块（last_mentions / anchor） ----------

def test_inject_i3_isolates_other_agent(conns, cfg):
    mem_conn, _s, _w = conns
    _insert(mem_conn, "I3 我的目标", ["goals"], agent_tag="agent-a")
    _insert(mem_conn, "I3 你的目标", ["goals"], agent_tag="agent-b")

    res = inject_operation(
        mem_conn, cfg, profile="i1i2i3",
        custom_filter={"dimensions": ["goals"]}, caller="agent-a",
    )

    i3 = _block_by_kind(res.data["blocks"], "i3")
    assert i3 is not None
    contents = _items([i3])
    assert "I3 我的目标" in contents
    assert "I3 你的目标" not in contents


def test_last_mentions_isolates_other_agent(conns, cfg):
    cfg["inject"]["last_mentions"]["enabled"] = True
    mem_conn, _s, _w = conns
    _insert(mem_conn, "回指 我的焦点", ["focus"], agent_tag="agent-a")
    _insert(mem_conn, "回指 你的焦点", ["focus"], agent_tag="agent-b")

    res = inject_operation(mem_conn, cfg, profile="i1i2i3", caller="agent-a")

    block = _block_by_kind(res.data["blocks"], "last_mentions")
    assert block is not None
    contents = _items([block])
    assert any("回指 我的焦点" in c for c in contents)
    assert not any("回指 你的焦点" in c for c in contents)


def test_anchor_block_isolates_other_agent(conns):
    from sgme.profile.inject import build_anchor_block

    mem_conn, _s, _w = conns
    mine = _insert(mem_conn, "锚点 我的长期记忆", ["goals"], agent_tag="agent-a")
    theirs = _insert(mem_conn, "锚点 你的长期记忆", ["goals"], agent_tag="agent-b")
    for mid in (mine, theirs):
        mem_conn.execute(
            "UPDATE memories SET inject_tier='anchor' WHERE memory_id=?", (mid,),
        )
    mem_conn.commit()

    block = build_anchor_block(mem_conn, {"enabled": True}, agent_id="agent-a")

    assert block is not None
    contents = _items([block])
    assert "锚点 我的长期记忆" in contents
    assert "锚点 你的长期记忆" not in contents
