"""tests/test_chunk_replay.py：失败块补跑队列 + 提交闸（D-80，2026-11-06）。

背景：2026-11-03 的「块失败不静默丢内容」用「整份不提交」实现，代价是同一批块
每轮追加都重发（实测最坏 23 轮 / 835 次调用）。D-80 改成：

- 成功块照常落库、游标照常推进；
- 失败块入 refine_chunk_failures，由 chunk_replay 逐块补跑；
- 入队失败 / 超过上限 / 开关关闭时，回退到旧的「整份阻断」保守路径。
"""
from __future__ import annotations

import json

import pytest

from sgme import config
from sgme.data import chunk_failure_dao, db as db_mod, memory_dao
from sgme.engine import card_contract as cc_mod
from sgme.engine import chunk_replay, pipeline, refine as refine_mod
from sgme.engine.refine import RefineResult


@pytest.fixture()
def mem_conn(tmp_path):
    conn = db_mod.connect_memory(tmp_path)
    yield conn
    conn.close()


def test_enqueue_is_idempotent_and_counts_attempts(mem_conn):
    chunk_failure_dao.ensure_table(mem_conn)
    for i in range(2):
        assert chunk_failure_dao.enqueue(
            mem_conn, file_id="f1", chunk_index=3, chunk_sha="sha3",
            prompt_version="v019", chunk_text="块文本", sunk_refs_text="",
            error=f"err{i}",
        )
    assert chunk_failure_dao.count(mem_conn) == 1
    rows = chunk_failure_dao.list_pending(mem_conn, limit=10)
    assert rows[0]["attempts"] == 2
    assert rows[0]["error"] == "err1"


def test_list_pending_skips_exhausted(mem_conn):
    chunk_failure_dao.ensure_table(mem_conn)
    chunk_failure_dao.enqueue(
        mem_conn, file_id="f1", chunk_index=0, chunk_sha="s", prompt_version="v019",
        chunk_text="t", sunk_refs_text="", error="e",
    )
    row = chunk_failure_dao.list_pending(mem_conn, limit=10)[0]
    for _ in range(3):
        chunk_failure_dao.bump(mem_conn, row["failure_id"], "still failing")
    assert chunk_failure_dao.list_pending(mem_conn, limit=10, max_attempts=3) == []
    assert chunk_failure_dao.count(mem_conn) == 1  # 记录保留，运维可见缺口


def test_resolve_removes_row(mem_conn):
    chunk_failure_dao.ensure_table(mem_conn)
    chunk_failure_dao.enqueue(
        mem_conn, file_id="f1", chunk_index=0, chunk_sha="s", prompt_version="v019",
        chunk_text="t", sunk_refs_text="", error="e",
    )
    row = chunk_failure_dao.list_pending(mem_conn, limit=10)[0]
    assert chunk_failure_dao.resolve(mem_conn, row["failure_id"]) is True
    assert chunk_failure_dao.count(mem_conn) == 0


# ---------- 提交闸 ----------

def _result_with_failures(file_id="f1", failed=2, total=10):
    r = RefineResult(file_id=file_id)
    r.failed_chunks, r.chunk_total = failed, total
    r.failed_chunk_details = [
        {"index": 1, "chunk_sha": "sha1", "text": "块一", "error": "限流"},
        {"index": 4, "chunk_sha": "sha4", "text": "块四", "error": "限流"},
    ]
    return r


def test_commit_with_queue_enqueues_and_commits(mem_conn, monkeypatch):
    """有失败块时：入队 + 照常提交（游标推进），不再是整份阻断。"""
    commits = {"n": 0}
    monkeypatch.setattr(refine_mod, "commit_refine",
                        lambda *a, **k: commits.__setitem__("n", commits["n"] + 1))
    r = _result_with_failures()
    mode = pipeline.commit_with_chunk_queue(r, mem_conn, None, {})

    assert mode == "replay_committed"
    assert commits["n"] == 1, "缺口已入队，文件必须提交（否则下一轮整份重发）"
    assert r.status == "refined"
    assert chunk_failure_dao.count(mem_conn) == 2
    assert r.anomaly_warn is True


def test_commit_with_queue_blocks_when_disabled(mem_conn, monkeypatch):
    commits = {"n": 0}
    monkeypatch.setattr(refine_mod, "commit_refine",
                        lambda *a, **k: commits.__setitem__("n", commits["n"] + 1))
    r = _result_with_failures()
    mode = pipeline.commit_with_chunk_queue(
        r, mem_conn, None, {"refine": {"chunk_replay_enabled": False}},
    )
    assert mode == "blocked"
    assert commits["n"] == 0
    assert r.status == "partial"
    assert chunk_failure_dao.count(mem_conn) == 0


def test_commit_with_queue_blocks_over_limit(mem_conn, monkeypatch):
    monkeypatch.setattr(refine_mod, "commit_refine", lambda *a, **k: None)
    r = _result_with_failures(failed=5, total=10)
    mode = pipeline.commit_with_chunk_queue(
        r, mem_conn, None, {"refine": {"chunk_replay_max_failures": 3}},
    )
    assert mode == "blocked", "超过单次入队上限 → 回退整份阻断（系统性失败更可诊断）"
    assert chunk_failure_dao.count(mem_conn) == 0


def test_commit_without_queue_conn_keeps_legacy(mem_conn, monkeypatch):
    """mem_conn 缺失（单测/离线路径）→ 不能入队 → 回退旧语义，不误提交。"""
    commits = {"n": 0}
    monkeypatch.setattr(refine_mod, "commit_refine",
                        lambda *a, **k: commits.__setitem__("n", commits["n"] + 1))
    r = _result_with_failures()
    mode = pipeline.commit_with_chunk_queue(r, None, None, {})
    assert mode == "blocked"
    assert commits["n"] == 0


def test_refine_one_enqueues_failed_chunks(mem_conn, monkeypatch):
    monkeypatch.setattr(refine_mod, "refine_file",
                        lambda file_id, *a, **k: _result_with_failures(file_id))
    monkeypatch.setattr(pipeline, "persist_memories",
                        lambda *a, **k: dict(pipeline._ZERO_STATS))
    monkeypatch.setattr(pipeline, "_resolve_file_agent", lambda *a, **k: None)
    monkeypatch.setattr(refine_mod, "commit_refine", lambda *a, **k: None)

    result, _stats = pipeline.refine_one("f1", mem_conn, None, {})
    assert result.status == "refined"
    assert chunk_failure_dao.count(mem_conn) == 2


# ---------- 补跑 ----------

def test_replay_pending_resolves_block(mem_conn, monkeypatch):
    from sgme.engine import l2_extraction

    chunk_failure_dao.ensure_table(mem_conn)
    chunk_failure_dao.enqueue(
        mem_conn, file_id="f1", chunk_index=0, chunk_sha="s1", prompt_version="v019",
        chunk_text="[msg#1] 2026-11-06T10:00:00Z user:\n我在调显存", sunk_refs_text="",
        error="限流",
    )
    seen = {}

    def fake_extract(chunks, dims, llm, **kwargs):
        seen["chunks"] = chunks
        seen["cache"] = kwargs.get("cache_enabled")
        return ([{"content": "用户在做显存调优", "memory_type": "fact", "priority": 50,
                  "time_velocity": "static", "dimensions": ["status"], "source_message_ids": [1]}],
                "agnes", {})

    monkeypatch.setattr(l2_extraction, "extract_memories", fake_extract)
    monkeypatch.setattr(pipeline, "persist_memories",
                        lambda *a, **k: dict(pipeline._ZERO_STATS))
    monkeypatch.setattr(pipeline, "_resolve_file_agent", lambda *a, **k: None)

    cfg = {"dimensions": [{"id": "status", "display_name": "状态", "type": "dynamic", "active": 1}], "llm": {}}
    stats = chunk_replay.replay_pending(mem_conn, None, cfg)

    assert stats["replayed"] == 1
    assert stats["resolved"] == 1
    assert stats["pending"] == 0
    assert seen["chunks"] == ["[msg#1] 2026-11-06T10:00:00Z user:\n我在调显存"]
    assert seen["cache"] is True


def test_replay_pending_bumps_on_failure(mem_conn, monkeypatch):
    from sgme.engine import l2_extraction

    chunk_failure_dao.ensure_table(mem_conn)
    chunk_failure_dao.enqueue(
        mem_conn, file_id="f1", chunk_index=0, chunk_sha="s1", prompt_version="v019",
        chunk_text="块", sunk_refs_text="", error="限流",
    )

    def boom(*a, **k):
        raise l2_extraction.RefineError("还是失败")

    monkeypatch.setattr(l2_extraction, "extract_memories", boom)
    stats = chunk_replay.replay_pending(mem_conn, None, {"dimensions": [], "llm": {}})
    assert stats["failed"] == 1
    assert stats["resolved"] == 0
    assert chunk_failure_dao.count(mem_conn) == 1


def test_seq_ts_parsed_from_chunk_text():
    text = "[msg#3] 2026-11-06T10:00:00Z user:\nhi\n[msg#9] 2026-11-06T11:30:00Z assistant:\nok"
    ts = chunk_replay._seq_ts_from_chunk(text)
    assert ts == {3: "2026-11-06T10:00:00Z", 9: "2026-11-06T11:30:00Z"}


# ---------- §30 波次 2：补跑通道接 v030 契约 ----------


def test_replay_switch_off_keeps_legacy_memories_path(mem_conn, monkeypatch):
    """开关关：补跑仍走旧 memories 路径，不传契约开关、不产生契约统计。"""
    from sgme.engine import l2_extraction

    chunk_failure_dao.ensure_table(mem_conn)
    chunk_failure_dao.enqueue(
        mem_conn, file_id="f1", chunk_index=0, chunk_sha="s1", prompt_version="v019",
        chunk_text="[msg#1] 2026-11-06T10:00:00Z user:\n我在调显存", sunk_refs_text="",
        error="限流",
    )
    seen: dict = {}
    persisted: dict = {}

    def fake_extract(chunks, dims, llm, **kwargs):
        seen.update(kwargs)
        return (
            [{"content": "用户在做显存调优", "memory_type": "fact", "priority": 50,
              "time_velocity": "static", "dimensions": ["status"], "source_message_ids": [1]}],
            "agnes", {"stage": "l1_extraction", "version": "v029", "variant": None},
        )

    monkeypatch.setattr(l2_extraction, "extract_memories", fake_extract)

    def fake_persist(result, conn, cfg, **kwargs):
        persisted["result"] = result
        return dict(pipeline._ZERO_STATS)

    monkeypatch.setattr(pipeline, "persist_memories", fake_persist)
    monkeypatch.setattr(pipeline, "_resolve_file_agent", lambda *a, **k: None)

    cfg = {
        "dimensions": [{"id": "status", "display_name": "状态", "type": "dynamic", "active": 1}],
        "llm": {},
        "refine": {"card_contract": {"enabled": False}},
    }
    stats = chunk_replay.replay_pending(mem_conn, None, cfg)

    assert seen["card_contract_enabled"] is False
    assert seen["refine_cfg"] == cfg["refine"]
    # 块级时间锚（与 refine_file 同口径：块内最大消息时间）——v027+ 模板含占位，
    # 缺锚会整块渲染失败（既有缺陷，本次一并接上）
    assert seen["chunk_ts"] == ["2026-11-06T10:00:00Z"]
    assert stats["resolved"] == 1 and stats["failed"] == 0
    assert stats["memories"] == 1
    assert stats["contract_stream"] == 0 and stats["card_patches"] == 0
    assert persisted["result"].card_contract is None


def test_replay_contract_merges_into_persisted_contract(tmp_path, monkeypatch):
    """开关开：补跑契约挂到 RefineResult，经 pipeline 落库与主契约按值合并。

    「与主结果合并」发生在落库层：stream 按 (source_ref, content) 幂等去重、
    card_patches 按槽 upsert——与 _merge_card_contracts 的值去重口径一致，
    补跑重试不会造重复流水。
    """
    from sgme.engine import l2_extraction

    cfg = config.load_config()
    refine_cfg = dict(cfg.get("refine") or {})
    refine_cfg["card_contract"] = {"enabled": True}
    cfg["refine"] = refine_cfg

    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    monkeypatch.setattr(pipeline.l15_mod, "_backfill_memory_vector", lambda *a, **k: True)
    monkeypatch.setattr(pipeline, "_resolve_file_agent", lambda *a, **k: None)
    chunk_time = "2026-12-02T10:00:00Z"
    try:
        file_id = "f-cc-replay"
        # 主提炼已落库的契约：用药 50µg + 一条流水（补跑会碰到同一条流水）
        main_data = {
            "card_patches": [
                {"card": "health", "slot": "用药", "value": "每天早晨服优甲乐 50µg", "confidence": 0.95},
            ],
            "stream": [
                {"scope": "user", "owner": None, "content": "用户患有甲减，每天早晨服药", "tags": ["health"]},
            ],
            "nominations": [],
        }
        main = refine_mod.RefineResult(file_id=file_id)
        main.card_contract = cc_mod.parse_card_contract(
            json.dumps(main_data, ensure_ascii=False), dimensions=cfg["dimensions"],
        )
        main.card_contract_chunk_time = "2026-12-02T09:00:00Z"
        main.prompt_versions["l1_extraction"] = {
            "stage": "l1_extraction", "version": "v030", "variant": None,
        }
        pipeline.persist_memories(main, conn, cfg)

        chunk_text = f"[msg#7] {chunk_time} user:\n我下周三去复查甲状腺，药量加到 75µg"
        chunk_failure_dao.ensure_table(conn)
        chunk_failure_dao.enqueue(
            conn, file_id=file_id, chunk_index=3, chunk_sha="cc-s1", prompt_version="v030",
            chunk_text=chunk_text, sunk_refs_text="", error="限流",
        )

        replay_data = {
            "card_patches": [
                {"card": "health", "slot": "用药", "value": "每天早晨服优甲乐 75µg"},
            ],
            "stream": [
                # 与主契约重复（值去重口径：同内容只保留一条）
                {"scope": "user", "owner": None, "content": "用户患有甲减，每天早晨服药", "tags": ["health"]},
                {"scope": "user", "owner": None, "content": "用户下周三去复查甲状腺", "tags": ["health"]},
            ],
            "nominations": [{"kind": "wiki", "title": "甲减复查记录", "gist": "下周三复查"}],
        }
        seen: dict = {}

        def fake_extract(chunks, dims, llm, **kwargs):
            seen["chunks"] = chunks
            seen["card_contract_enabled"] = kwargs.get("card_contract_enabled")
            seen["refine_cfg"] = kwargs.get("refine_cfg")
            return ([], "fake", {
                "stage": "l1_extraction", "version": "v030", "variant": None,
                "card_contract": replay_data,
                "card_contract_chunk_time": chunk_time,
            })

        monkeypatch.setattr(l2_extraction, "extract_memories", fake_extract)

        stats = chunk_replay.replay_pending(conn, None, cfg)

        assert seen["card_contract_enabled"] is True
        assert seen["refine_cfg"] is cfg["refine"]
        assert seen["chunks"] == [chunk_text]
        assert stats["resolved"] == 1 and stats["failed"] == 0 and stats["pending"] == 0
        assert stats["contract_stream"] == 1  # 重复流水幂等跳过，只新增一条
        assert stats["card_patches"] == 1
        assert stats["memories"] == 1

        rows = conn.execute(
            "SELECT content, occurred_at, prompt_version FROM memories ORDER BY memory_id"
        ).fetchall()
        contents = [r["content"] for r in rows]
        assert contents.count("用户患有甲减，每天早晨服药") == 1  # 与主契约合并去重
        assert "用户下周三去复查甲状腺" in contents
        replay_row = next(r for r in rows if r["content"] == "用户下周三去复查甲状腺")
        assert replay_row["occurred_at"] == chunk_time  # 契约块级时间锚
        assert replay_row["prompt_version"] == "l1_extraction:v030"

        card = conn.execute("SELECT slots FROM memory_cards WHERE card_id='health'").fetchone()
        assert json.loads(card["slots"])["用药"] == "每天早晨服优甲乐 75µg"  # 槽位覆盖
    finally:
        db_mod.close(conn)


def test_replay_contract_end_to_end_real_extraction(tmp_path, monkeypatch):
    """真实 extract_memories（仅 mock LLM）：补跑会钉 v030、带块时间锚、契约落库。

    这条用例锁住 mock 掩盖不到的两个静默失效点：
    1. 补跑缺 chunk_ts → v027+ 模板（含 {{chunk_time}}）整块渲染失败；
    2. 契约通道 memories 恒空 → 沿用 `if normalized` 会把契约静默丢弃。
    """
    from sgme.engine import l2_extraction

    cfg = config.load_config()
    refine_cfg = dict(cfg.get("refine") or {})
    refine_cfg["card_contract"] = {"enabled": True}
    refine_cfg["chunk_cache_enabled"] = False
    cfg["refine"] = refine_cfg

    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    monkeypatch.setattr(pipeline.l15_mod, "_backfill_memory_vector", lambda *a, **k: True)
    monkeypatch.setattr(pipeline, "_resolve_file_agent", lambda *a, **k: None)
    chunk_time = "2026-12-02T11:30:00Z"
    contract_json = json.dumps({
        "card_patches": [
            {"card": "health", "slot": "慢病", "value": "甲减"},
        ],
        "stream": [
            {"scope": "user", "owner": None, "content": "用户复查后甲减控制稳定", "tags": ["health"]},
        ],
        "nominations": [],
    }, ensure_ascii=False)
    prompts: list[str] = []

    def fake_llm(llm_cfg, prompt, chain_name="refinement", client=None):
        prompts.append(prompt)
        return contract_json, "fake-provider", {}

    monkeypatch.setattr(l2_extraction.llm_chain, "call_with_fallback", fake_llm)
    try:
        chunk_text = f"[msg#9] {chunk_time} user:\n复查结果不错，继续维持药量"
        chunk_failure_dao.ensure_table(conn)
        chunk_failure_dao.enqueue(
            conn, file_id="f-cc-e2e", chunk_index=0, chunk_sha="cc-e2e", prompt_version="v030",
            chunk_text=chunk_text, sunk_refs_text="", error="限流",
        )

        stats = chunk_replay.replay_pending(conn, None, cfg)

        assert stats["resolved"] == 1 and stats["failed"] == 0 and stats["pending"] == 0
        assert stats["contract_stream"] == 1 and stats["card_patches"] == 1
        # 真实提示词渲染：v030 契约模板 + 块级时间锚都到位
        assert prompts and "card_patches" in prompts[0] and chunk_time in prompts[0]
        row = conn.execute(
            "SELECT content, occurred_at, prompt_version FROM memories"
        ).fetchone()
        assert row["content"] == "用户复查后甲减控制稳定"
        assert row["occurred_at"] == chunk_time
        assert row["prompt_version"] == "l1_extraction:v030"
        card = conn.execute("SELECT slots FROM memory_cards WHERE card_id='health'").fetchone()
        assert json.loads(card["slots"])["慢病"] == "甲减"
    finally:
        db_mod.close(conn)
