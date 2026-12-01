"""tests/test_audit_cost_meter.py：D-63 成本计量补全（care/answer/evolve/refinery 接入账本）。

背景：设计总纲 D-63 台账自注「care/answer/evolve 等 5+ 处 LLM 调用不入账」——
这些调用点走 ``llm.chain.call_with_fallback`` 后把 usage 丢弃，成本看板因此低估。
本用例锁住三件事：

1. 各模块的 LLM 调用成功后，``llm_usage_daily`` 必须出现对应 stage 的用量行
   （T-457 ① 补 refinery/extract.py，persona_monthly 经它的间接调用同覆盖）；
2. 记账是旁路——DAO 写入炸掉时只 WARNING，主功能结果不受影响；
3. usage 为空（rule 兜底 / 测试 mock）不建表、不写入。

去掉任一调用点的记账，本文件即红。
"""

from __future__ import annotations

import json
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

# refinery.extract 只把 model_cfg 透传给降级链；测试里链已 mock，占位即可
FAKE_LLM_CFG = {"chains": {"refinement": []}, "rules": {}}

REFINERY_SCHEMA = {"title": str, "content": str, "tags": list, "category": str}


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


def _ledger_rows_at_data_dir() -> list[tuple]:
    """读 ``config.DATA_DIR/memory.db`` 账本（无 mem_conn 的调用点自建短连接落这里）。"""
    path = Path(sgme_config.DATA_DIR) / "memory.db"
    if not path.exists():
        return []  # 从未记账 → 无账本文件
    conn = sqlite3.connect(str(path))
    try:
        return _ledger_rows(conn)
    finally:
        conn.close()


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


# ---------- refinery：extract（persona_monthly 经它间接调用） ----------

def _valid_refinery_json() -> str:
    """最小合法 refinery 输出（title/content/tags/category 齐备）。"""
    return json.dumps(
        {
            "title": "提炼标题",
            "content": "提炼正文内容，" * 20,
            "tags": ["测试"],
            "category": "知识",
        },
        ensure_ascii=False,
    )


def test_refinery_extract_writes_usage_row(monkeypatch):
    """refinery.extract 走降级链成功后 → 账本落一行 refinery_extract stage。"""
    from sgme.refinery.extract import extract

    _mock_chain(monkeypatch, _valid_refinery_json(), USAGE)
    data = extract("材料文本", REFINERY_SCHEMA, FAKE_LLM_CFG)
    assert data["title"] == "提炼标题"

    # extract 无 mem_conn → 记账按 config.DATA_DIR/memory.db 自建短连接
    rows = _ledger_rows_at_data_dir()
    assert len(rows) == 1, f"应恰好一行台账，实际 {rows}"
    _day, provider, model, stage, pt, ct, calls = rows[0]
    assert provider == "magpie"
    assert model == "magpie"
    assert stage == "refinery_extract"
    assert (pt, ct, calls) == (123, 45, 1)


def test_refinery_extract_retry_records_each_call(monkeypatch):
    """每次真实 LLM 调用都入账：首次坏 JSON 重试 → 同桶 calls=2（防漏计重试成本）。"""
    from sgme.refinery.extract import extract

    seen = {"n": 0}

    def fake(cfg_llm, prompt, chain_name="refinement", client=None):
        seen["n"] += 1
        text = "不是JSON" if seen["n"] == 1 else _valid_refinery_json()
        return text, "magpie", dict(USAGE)

    monkeypatch.setattr(llm_chain, "call_with_fallback", fake)
    data = extract("材料文本", REFINERY_SCHEMA, FAKE_LLM_CFG)
    assert data["title"] == "提炼标题"
    assert seen["n"] == 2

    rows = _ledger_rows_at_data_dir()
    assert len(rows) == 1, f"两次调用应聚合同一桶，实际 {rows}"
    _day, _provider, _model, stage, pt, ct, calls = rows[0]
    assert stage == "refinery_extract"
    assert (pt, ct, calls) == (246, 90, 2)


def test_refinery_extract_accounting_failure_still_ok(monkeypatch, caplog):
    """记账 DAO 抛异常 → 只 WARNING，提炼结果照常返回。"""
    from sgme.refinery.extract import extract

    _mock_chain(monkeypatch, _valid_refinery_json(), USAGE)

    def _boom(*a, **k):
        raise RuntimeError("ledger down")

    monkeypatch.setattr("sgme.data.llm_usage_dao.record_usage", _boom)
    with caplog.at_level("WARNING"):
        data = extract("材料文本", REFINERY_SCHEMA, FAKE_LLM_CFG)
    assert data["title"] == "提炼标题"
    assert any("记账失败" in r.getMessage() for r in caplog.records)


def test_persona_monthly_indirect_call_writes_usage_row(tmp_path, monkeypatch):
    """persona_monthly.run_calibration 经 refinery.extract 的间接调用同样入账。"""
    from sgme.data import db as db_mod
    from sgme.data import persona_dao
    from sgme.engine import persona_monthly

    conn = db_mod.connect_memory(tmp_path)
    try:
        # persona_monthly 内部 from sgme.config import load_llm_config
        monkeypatch.setattr("sgme.config.load_llm_config", lambda: dict(FAKE_LLM_CFG))
        _mock_chain(
            monkeypatch,
            json.dumps(
                {"mbti": "INFJ", "traits": [], "report": "本月画像稳定。"},
                ensure_ascii=False,
            ),
            USAGE,
        )
        result = persona_monthly.run_calibration(conn, {})
        assert result["status"] == "done", result
        assert persona_dao.get_mbti_history(conn)[-1]["source"] == "llm_monthly"

        rows = _ledger_rows_at_data_dir()
        assert len(rows) == 1, f"应恰好一行台账，实际 {rows}"
        _day, provider, _model, stage, pt, ct, calls = rows[0]
        assert provider == "magpie"
        assert stage == "refinery_extract"
        assert (pt, ct, calls) == (123, 45, 1)
    finally:
        db_mod.close(conn)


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
