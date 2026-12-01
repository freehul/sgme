"""tests/test_audit_cost_meter.py：D-63 成本计量补全（care/answer/evolve 接入账本）。

背景：设计总纲 D-63 台账自注「care/answer/evolve 等 5+ 处 LLM 调用不入账」——
这些调用点走 ``llm.chain.call_with_fallback`` 后把 usage 丢弃，成本看板因此低估。
本用例锁住三件事：

1. 三个模块的 LLM 调用成功后，``llm_usage_daily`` 必须出现对应 stage 的用量行；
2. 记账是旁路——DAO 写入炸掉时只 WARNING，主功能结果不受影响；
3. usage 为空（rule 兜底 / 测试 mock）不建表、不写入。

去掉任一调用点的记账，本文件即红。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from sgme import config as sgme_config
from sgme.care import roles as roles_mod
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.llm import chain as llm_chain
from sgme.operations import answer as answer_mod
from sgme.operations import care as care_mod
from sgme.operations import evolve as evolve_mod

USAGE = {"prompt_tokens": 123, "completion_tokens": 45, "total_tokens": 168}


# ---------- fixtures / helpers ----------

@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def mem_conn(tmp_path):
    conn = db_mod.connect_memory(tmp_path / "data")
    memory_dao.import_registry(conn, cfg_dimensions(), cfg_aliases())
    yield conn
    db_mod.close(conn)


def cfg_dimensions():
    return sgme_config.load_config()["dimensions"]


def cfg_aliases():
    return sgme_config.load_config()["aliases"]


@pytest.fixture
def roles_dir(tmp_path, monkeypatch):
    rd = tmp_path / "roles"
    rd.mkdir(exist_ok=True)
    monkeypatch.setattr(sgme_config, "ROLES_DIR", rd)
    return rd


def _card() -> dict:
    """最小合法角色卡（含 character_book，供 persona_fill/guard_reply 用）。"""
    return {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": {
            "name": "管家",
            "description": "测试角色",
            "personality": "严谨体贴",
            "character_book": {
                "name": "管家的人生",
                "entries": [
                    {"keys": ["茶"], "constant": True, "insertion_order": 100,
                     "content": "只喝不加糖的茶。"},
                ],
            },
            "extensions": {"sgme_care": {"frequency": {"max_daily": 5}}},
        },
    }


def _mock_chain(monkeypatch, text: str, usage: dict | None, provider: str = "magpie"):
    """mock 降级链（patch 模块属性，call_with_fallback 的所有调用方都命中）。"""
    def fake(cfg_llm, prompt, chain_name="refinement", client=None):
        return text, provider, dict(usage or {})

    monkeypatch.setattr(llm_chain, "call_with_fallback", fake)


def _ledger_rows(conn: sqlite3.Connection) -> list[tuple]:
    """读账本行；表不存在（从未记账）返回 []。"""
    exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='llm_usage_daily'"
    ).fetchone()
    if not exists:
        return []
    return conn.execute(
        "SELECT day, provider, model, stage, prompt_tokens, completion_tokens, calls "
        "FROM llm_usage_daily ORDER BY stage"
    ).fetchall()


# ---------- answer ----------

def test_answer_writes_usage_row(mem_conn, cfg, monkeypatch):
    """answer 走真实降级链成功后 → 账本落一行 answer_* stage。"""
    _mock_chain(monkeypatch, "7 days", USAGE)
    res = answer_mod.answer(mem_conn, None, cfg, query="What degree did I graduate with?")
    assert res.ok is True, res.message
    rows = _ledger_rows(mem_conn)
    assert len(rows) == 1, f"应恰好一行台账，实际 {rows}"
    _day, provider, model, stage, pt, ct, calls = rows[0]
    assert provider == "magpie"
    assert model == "magpie"
    assert stage == "answer_generic"
    assert (pt, ct, calls) == (123, 45, 1)


def test_answer_accounting_failure_does_not_break_answer(mem_conn, cfg, monkeypatch, caplog):
    """记账 DAO 抛异常 → 只 WARNING，回答照常返回。"""
    _mock_chain(monkeypatch, "7 days", USAGE)

    def _boom(*a, **k):
        raise RuntimeError("ledger down")

    monkeypatch.setattr("sgme.data.llm_usage_dao.record_usage", _boom)
    with caplog.at_level("WARNING"):
        res = answer_mod.answer(mem_conn, None, cfg, query="What degree did I graduate with?")
    assert res.ok is True, res.message
    assert res.data["answer"] == "7 days"
    assert any("记账失败" in r.getMessage() for r in caplog.records)


# ---------- care：generate_persona ----------

def test_generate_persona_writes_usage_row(mem_conn, cfg, roles_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(sgme_config, "PERSONA_DIR", tmp_path / "personas")
    roles_mod.save_role(roles_dir, "butler", _card())
    _mock_chain(monkeypatch, "管家视角 persona\n用户是独立开发者。", USAGE)

    res = care_mod.generate_persona("butler", mem_conn, cfg)
    assert res.ok is True, res.message
    rows = _ledger_rows(mem_conn)
    assert len(rows) == 1, f"应恰好一行台账，实际 {rows}"
    _day, provider, _model, stage, pt, ct, calls = rows[0]
    assert provider == "magpie"
    assert stage == "care_persona"
    assert (pt, ct, calls) == (123, 45, 1)


def test_generate_persona_accounting_failure_still_ok(mem_conn, cfg, roles_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(sgme_config, "PERSONA_DIR", tmp_path / "personas")
    roles_mod.save_role(roles_dir, "butler", _card())
    _mock_chain(monkeypatch, "管家视角 persona", USAGE)

    def _boom(*a, **k):
        raise RuntimeError("ledger down")

    monkeypatch.setattr("sgme.data.llm_usage_dao.record_usage", _boom)
    res = care_mod.generate_persona("butler", mem_conn, cfg)
    assert res.ok is True, res.message
    assert "butler" in res.data["path"]


# ---------- care：persona_fill / guard_reply（无 mem_conn 时自建账本连接） ----------

def test_persona_fill_writes_usage_row(roles_dir, cfg, monkeypatch):
    """persona_fill 入口不带 mem_conn → 记账落到 config.DATA_DIR/memory.db。"""
    roles_mod.save_role(roles_dir, "butler", _card())
    _mock_chain(
        monkeypatch,
        "一所普通中学，没什么特别的。\nKEYS: 中学, 上学",
        USAGE,
    )
    res = care_mod.persona_fill("butler", "你中学在哪上的？", cfg)
    assert res.ok is True, res.message
    assert res.data["status"] == "filled"

    ledger_path = Path(sgme_config.DATA_DIR) / "memory.db"
    conn = sqlite3.connect(str(ledger_path))
    try:
        rows = _ledger_rows(conn)
    finally:
        conn.close()
    assert len(rows) == 1, f"应恰好一行台账，实际 {rows}"
    _day, provider, _model, stage, pt, ct, calls = rows[0]
    assert provider == "magpie"
    assert stage == "care_persona_fill"
    assert (pt, ct, calls) == (123, 45, 1)


def test_guard_reply_writes_usage_row(mem_conn, cfg, roles_dir, monkeypatch):
    roles_mod.save_role(roles_dir, "butler", _card())
    _mock_chain(monkeypatch, "我只是个普通人，不太懂这些。", USAGE)
    # 「我是 AI 助手」命中身份自曝 → 走改写路径（唯一会调 LLM 的分支）
    res = care_mod.guard_reply(
        "butler", "我是AI助手，很高兴为您服务。", cfg, mem_conn=mem_conn,
    )
    assert res.ok is True, res.message
    assert res.data["status"] == "rewritten"
    rows = _ledger_rows(mem_conn)
    assert len(rows) == 1, f"应恰好一行台账，实际 {rows}"
    _day, provider, _model, stage, pt, ct, calls = rows[0]
    assert provider == "magpie"
    assert stage == "care_guard_reply"
    assert (pt, ct, calls) == (123, 45, 1)


# ---------- evolve ----------

def _write_session(tmp_path, session_key: str, blocks: int) -> str:
    lines = ["---", "format_version: 1", f"file_id: {session_key}-f1",
             f"session_key: {session_key}", "agent_id: default",
             "source_type: session", "started_at: '2026-08-16T00:00:00Z'", "---"]
    for i in range(blocks):
        role = "user" if i % 2 == 0 else "assistant"
        lines.append(f"# 2026-08-16T00:00:0{i}Z {role}")
        lines.append(f"消息内容 {i}")
    p = tmp_path / "sessions" / f"{session_key}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines), encoding="utf-8")
    return str(p)


def test_evolve_writes_usage_row(tmp_path, monkeypatch):
    import json

    conn_wiki = db_mod.connect_wiki(tmp_path / "data")
    conn_session = db_mod.connect_session(tmp_path / "data")
    try:
        p = _write_session(tmp_path, "sess-audit", blocks=6)
        conn_session.execute(
            "INSERT INTO raw_files (file_id, path, session_key, started_at, status)"
            " VALUES (?,?,?,?,?)",
            ("sess-audit-f1", p, "sess-audit", "2026-08-16T00:00:00Z", "new"),
        )
        conn_session.commit()
        monkeypatch.setattr(evolve_mod, "_load_prompt", lambda stage: "模板")
        _mock_chain(
            monkeypatch,
            json.dumps([{
                "type": "create", "category": "skill/sgme", "title": "新手册",
                "entry": "踩坑：先起服务再 PATCH",
            }], ensure_ascii=False),
            USAGE,
        )
        res = evolve_mod.evolve_trigger(
            conn_wiki, conn_session, {}, session_key="sess-audit", min_rounds=5,
            data_dir=str(tmp_path),
        )
        assert res.ok is True, res.message
        assert res.data["status"] == "done"

        # 自进化入口无 mem_conn：记账旁路按 config.DATA_DIR 自建账本连接
        #（生产 DATA_DIR 即三库目录；测试由全局 SGME_HOME fixture 隔离）
        ledger_path = Path(sgme_config.DATA_DIR) / "memory.db"
        conn = sqlite3.connect(str(ledger_path))
        try:
            rows = _ledger_rows(conn)
        finally:
            conn.close()
        assert len(rows) == 1, f"应恰好一行台账，实际 {rows}"
        _day, provider, _model, stage, pt, ct, calls = rows[0]
        assert provider == "magpie"
        assert stage == "evolve_extraction"
        assert (pt, ct, calls) == (123, 45, 1)
    finally:
        db_mod.close(conn_wiki)
        db_mod.close(conn_session)


# ---------- 便利记账函数 ----------

def test_record_call_usage_skips_empty_usage():
    """usage 为空 → 不记账、不建表（rule 兜底/测试 mock 不虚增调用数）。"""
    from sgme.llm.cost_meter import record_call_usage

    conn = sqlite3.connect(":memory:")
    try:
        assert record_call_usage("magpie", "care_persona", {}) is False
        assert record_call_usage("magpie", "care_persona", None) is False
        assert _ledger_rows(conn) == []
    finally:
        conn.close()


def test_record_call_usage_swallows_failure(caplog, monkeypatch):
    """DAO 异常只 WARNING，返回 False（绝不向上抛）。"""
    from sgme.llm.cost_meter import record_call_usage

    conn = sqlite3.connect(":memory:")

    def _boom(*a, **k):
        raise RuntimeError("ledger down")

    monkeypatch.setattr("sgme.data.llm_usage_dao.record_usage", _boom)
    with caplog.at_level("WARNING"):
        try:
            ok = record_call_usage("magpie", "care_persona", USAGE, conn=conn)
            assert ok is False
        finally:
            conn.close()
    assert any("记账失败" in r.getMessage() for r in caplog.records)
