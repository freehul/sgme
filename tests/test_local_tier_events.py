# -*- coding: utf-8 -*-
"""本地档护栏事件落库 + ``memories.notes`` 追加写入通道（2026-11-30）。

背景（验收文档 §七 已知缺口）：本地提炼档的三类护栏计数
``local_decisions`` / ``precondition_downgraded`` / ``soft_skipped`` 此前只在
进程内变量与日志里——重构/重启即归零，也无法事后按文件/原因统计。软跳过理由
同样只进 ``decisions.reason``，没有落到 ``memories.notes``。

本文件覆盖（TDD 先行）：
1. 幂等迁移：同一目录连开两次连接不报错，表与索引存在；
2. 三类事件各自落库，九个字段可反查（含 detail_json 反序列化）；
3. 按 stage/kind 聚合计数正确（含 stage / kind / since 过滤）；
4. ``stats_dao.local_tier_event_counts`` 看板计数形态；
5. ``notes`` 追加不覆盖已有内容（空值 / 旧值两种起点）；
6. L3 真实写路径：一次裁决内三类事件各落库 + 软跳过理由写进 notes。
"""

from __future__ import annotations

import copy
import json

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import local_tier_event_dao as lte_dao
from sgme.data import memory_dao, session_dao, stats_dao
from sgme.data.search import vector as vector_mod
from sgme.engine import l3_adjudicate
from sgme.engine import refine as refine_mod
from sgme.raw import store

#: 测试内可改的 embedding 表（未登记 content 返回 [1,0]，同向量余弦=1.0）。
_EMBED_MAP: dict[str, list[float]] = {}


@pytest.fixture(autouse=True)
def _mock_embed(monkeypatch):
    """替换 embed：零网络；相似度由 _EMBED_MAP 精确控制。"""
    _EMBED_MAP.clear()

    def fake_embed(text, cfg, client=None):
        return list(_EMBED_MAP.get(text, [1.0, 0.0]))

    monkeypatch.setattr(vector_mod, "embed", fake_embed)


@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def mem_conn(tmp_path, cfg):
    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


# ---------- 1. 幂等迁移 ----------

def test_migration_idempotent_two_connects(tmp_path):
    """连跑两次 connect_memory：不报错，表结构完整（老库/新库同一条迁移路径）。"""
    first = db_mod.connect_memory(tmp_path)
    first.close()
    second = db_mod.connect_memory(tmp_path)

    cols = {r[1] for r in second.execute("PRAGMA table_info(local_tier_events)")}
    assert cols == {
        "event_id", "run_id", "file_id", "stage", "kind",
        "reason", "memory_id", "detail_json", "created_at",
    }
    idx = {r[1] for r in second.execute("PRAGMA index_list(local_tier_events)")}
    assert "idx_lte_stage_kind" in idx
    assert "idx_lte_file" in idx
    second.close()


# ---------- 2. 三类事件字段可反查 ----------

def test_record_three_kinds_roundtrip(mem_conn):
    ids = [
        lte_dao.record(
            mem_conn, stage="l1", kind="local_decision", file_id="file-a",
            run_id="run-1", reason="local_l1_extraction",
            detail={"memories_count": 2, "model": "m"},
        ),
        lte_dao.record(
            mem_conn, stage="l3", kind="precondition_downgraded", file_id="file-a",
            reason="similarity", detail={"action": "update"},
        ),
        lte_dao.record(
            mem_conn, stage="l3", kind="soft_skipped", file_id="file-a",
            memory_id="mem-1", reason="模型判无变化",
            detail={"action": "skip→store", "needs_review": 1},
        ),
    ]
    assert all(isinstance(i, int) and i > 0 for i in ids), "record 应返回 event_id"
    numeric_ids = [i for i in ids if isinstance(i, int)]
    assert numeric_ids == sorted(numeric_ids), "event_id 应单调递增（自增主键）"

    rows = mem_conn.execute(
        "SELECT * FROM local_tier_events ORDER BY event_id"
    ).fetchall()
    assert len(rows) == 3

    first = dict(rows[0])
    assert first["stage"] == "l1"
    assert first["kind"] == "local_decision"
    assert first["file_id"] == "file-a"
    assert first["run_id"] == "run-1"
    assert first["reason"] == "local_l1_extraction"
    assert first["memory_id"] is None
    assert json.loads(first["detail_json"])["memories_count"] == 2
    assert first["created_at"], "created_at 必须落非空 ISO 时间"

    soft = dict(rows[2])
    assert soft["memory_id"] == "mem-1"
    assert soft["reason"] == "模型判无变化"
    assert json.loads(soft["detail_json"])["needs_review"] == 1


# ---------- 3. 聚合计数 ----------

def test_counts_by_stage_kind(mem_conn):
    for _ in range(3):
        lte_dao.record(mem_conn, stage="l3", kind="local_decision", file_id="f1")
    for _ in range(2):
        lte_dao.record(mem_conn, stage="l3", kind="precondition_downgraded",
                       file_id="f1", reason="similarity")
    lte_dao.record(mem_conn, stage="l1", kind="local_decision", file_id="f2")

    rows = lte_dao.counts_by_stage_kind(mem_conn)
    got = {(r["stage"], r["kind"]): r["count"] for r in rows}
    assert got == {
        ("l1", "local_decision"): 1,
        ("l3", "local_decision"): 3,
        ("l3", "precondition_downgraded"): 2,
    }
    assert all(r["last_at"] for r in rows), "聚合行应带最后一次事件时间"

    only_l3 = lte_dao.counts_by_stage_kind(mem_conn, stage="l3")
    assert {r["stage"] for r in only_l3} == {"l3"}
    assert sum(r["count"] for r in only_l3) == 5

    only_soft = lte_dao.counts_by_stage_kind(mem_conn, kind="soft_skipped")
    assert only_soft == []

    future = "2999-01-01T00:00:00Z"
    assert lte_dao.counts_by_stage_kind(mem_conn, since=future) == []


# ---------- 4. stats_dao 看板计数 ----------

def test_stats_counts_query(mem_conn):
    lte_dao.record(mem_conn, stage="l3", kind="local_decision", file_id="f")
    lte_dao.record(mem_conn, stage="l3", kind="local_decision", file_id="f")
    lte_dao.record(mem_conn, stage="l3", kind="soft_skipped", file_id="f", memory_id="m")

    out = stats_dao.local_tier_event_counts(mem_conn)
    assert out["total"] == 3
    assert out["by_stage"] == {"l3": 3}
    assert out["by_kind"] == {"local_decision": 2, "soft_skipped": 1}
    assert len(out["items"]) == 2

    only_soft = stats_dao.local_tier_event_counts(mem_conn, kind="soft_skipped")
    assert only_soft["total"] == 1
    assert only_soft["by_kind"] == {"soft_skipped": 1}


# ---------- 5. notes 追加不覆盖 ----------

def _seed(conn, content: str, dims: list[str] | None = None) -> str:
    return memory_dao.insert_memory(
        conn,
        content=content,
        memory_type="persona",
        priority=60,
        time_velocity="static",
        ttl_days=None,
        dimension_ids=dims or ["goals"],
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def test_append_note_from_empty_and_keep_old(mem_conn):
    mid = _seed(mem_conn, "用户偏好先看结论")

    assert lte_dao.append_memory_note(mem_conn, mid, "软跳过：模型判无变化") is True
    notes = mem_conn.execute(
        "SELECT notes FROM memories WHERE memory_id=?", (mid,)
    ).fetchone()["notes"]
    assert "软跳过：模型判无变化" in notes
    assert notes.startswith("["), "追加备注应带 [ISO] 时间戳前缀"

    # 模拟已有其它备注（人工放行流水）→ 再追一条，旧内容必须保留
    mem_conn.execute(
        "UPDATE memories SET notes=? WHERE memory_id=?", ("人工旧备注", mid)
    )
    mem_conn.commit()
    assert lte_dao.append_memory_note(mem_conn, mid, "第二条理由") is True
    notes2 = mem_conn.execute(
        "SELECT notes FROM memories WHERE memory_id=?", (mid,)
    ).fetchone()["notes"]
    assert notes2.startswith("人工旧备注\n"), "旧备注必须原样保留并换行衔接"
    assert "第二条理由" in notes2
    assert notes2.count("\n") == 1


def test_append_note_missing_memory_returns_false(mem_conn):
    assert lte_dao.append_memory_note(mem_conn, "no-such-id", "理由") is False
    assert lte_dao.append_memory_note(mem_conn, "", "理由") is False


# ---------- 6. L3 真实写路径：三类事件 + notes ----------

def _base_cfg(cfg: dict) -> dict:
    """关掉向量预筛（候选池走维度 OR），排除无关链路干扰。"""
    cfg["l3_adjudicate"] = {"prescreen": None}
    return cfg


def _enable_local(cfg: dict) -> dict:
    """打开本地 L3 档（provider=local-extract 在 providers.yaml 已定义连接）。"""
    lm = cfg["refine"]["local_model"]
    lm["enabled"] = True
    lm["provider"] = "local-extract"
    lm["model"] = "sgme-q3s8"
    lm["l3"] = {
        "enabled": True,
        "max_write_per_batch": 3,
        "soft_skip": True,
        "write_preconditions": {"enabled": True, "threshold": 0.70},
    }
    return cfg


def _new(content: str, dims: list[str] | None = None) -> dict:
    return {
        "content": content,
        "dimension_ids": dims or ["goals"],
        "memory_type": "persona",
        "priority": 80,
        "time_velocity": "static",
    }


def _patch_llm(monkeypatch, body: str):
    calls: list[dict] = []

    def fake_call(llm_cfg, prompt, chain_name="refinement", client=None):
        calls.append(llm_cfg)
        return body, "fake-provider", {"prompt_tokens": 10}

    monkeypatch.setattr(l3_adjudicate.llm_chain, "call_with_fallback", fake_call)
    return calls


def test_l3_guard_events_and_notes(mem_conn, cfg, monkeypatch):
    """一次本地档裁决：3 条 local_decision + 1 条前置降级 + 1 条软跳过。"""
    _base_cfg(cfg)
    _enable_local(cfg)

    old_store = _seed(mem_conn, "旧事实：部署方式 docker compose")
    upd_target = "旧事实：通勤时间 40 分钟"
    old_upd = _seed(mem_conn, upd_target)
    old_skip = _seed(mem_conn, "旧偏好：喜欢科幻电影")

    new_store = "新事实：部署方式改用 systemd"
    new_upd = "新事实：通勤时间 25 分钟"
    new_skip = "用户说他明天可能想去看电影"

    # update 的相似度必须低：新向量 [0,1] vs 候选 [1,0] → 余弦 0 < 0.70
    _EMBED_MAP[new_upd] = [0.0, 1.0]
    _EMBED_MAP[upd_target] = [1.0, 0.0]

    body = json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old_store],
         "action": "store", "reason": "新事实无冲突"},
        {"new_memory_index": 1, "candidate_ids": [old_upd],
         "action": "update", "reason": "模型判更新"},
        {"new_memory_index": 2, "candidate_ids": [old_skip],
         "action": "skip", "reason": "模型判无变化"},
    ])
    _patch_llm(monkeypatch, body)

    result = l3_adjudicate.resolve_conflicts(
        [_new(new_store), _new(new_upd), _new(new_skip)],
        mem_conn, cfg,
        bucket_ctx=l3_adjudicate.BucketCtx(bucket_key="file-guard"),
    )

    assert result.local_decisions == 3
    assert result.precondition_downgraded == 1
    assert result.soft_skipped == 1

    rows = [dict(r) for r in mem_conn.execute(
        "SELECT * FROM local_tier_events ORDER BY event_id"
    ).fetchall()]
    kinds = [r["kind"] for r in rows]
    assert kinds.count("local_decision") == 3
    assert kinds.count("precondition_downgraded") == 1
    assert kinds.count("soft_skipped") == 1
    assert all(r["stage"] == "l3" for r in rows)
    assert all(r["file_id"] == "file-guard" for r in rows), "事件必须能按文件反查"

    # 前置降级：原因 + 落库后的新记忆 id 可反查
    downgraded = next(r for r in rows if r["kind"] == "precondition_downgraded")
    downgraded_mem = mem_conn.execute(
        "SELECT memory_id FROM memories WHERE content=?", (new_upd,)
    ).fetchone()
    assert downgraded["reason"] == "similarity"
    assert downgraded["memory_id"] == downgraded_mem["memory_id"], \
        "降级事件应带上实际落库的 store 记忆 id"

    # 软跳过：事件 memory_id + notes 理由都要有
    soft = next(r for r in rows if r["kind"] == "soft_skipped")
    soft_row = mem_conn.execute(
        "SELECT memory_id, needs_review, notes FROM memories WHERE content=?",
        (new_skip,),
    ).fetchone()
    assert soft_row["needs_review"] == 1
    assert soft["memory_id"] == soft_row["memory_id"]
    assert soft["reason"] and "模型判无变化" in soft["reason"]
    assert "软跳过" in (soft_row["notes"] or ""), "软跳过理由必须持久化到 notes"
    assert "模型判无变化" in (soft_row["notes"] or "")

    # detail_json 带档位信息（provider/model），便于健康面区分是哪台本地模型
    detail = json.loads(next(r for r in rows if r["kind"] == "local_decision")["detail_json"])
    assert detail["provider"] == "local-extract"
    assert detail["model"] == "sgme-q3s8"

    # 云端档零影响：同一条路径关掉本地档后不产事件
    mem_conn.execute("DELETE FROM local_tier_events")
    mem_conn.commit()
    _base_cfg(cfg)
    cfg["refine"]["local_model"]["l3"]["enabled"] = False
    l3_adjudicate.resolve_conflicts([_new("云端档新增条目 xyz")], mem_conn, cfg)
    left = mem_conn.execute("SELECT COUNT(*) AS c FROM local_tier_events").fetchone()["c"]
    assert left == 0, "云端档不得写本地档事件（零回归）"


# ---------- 7. L1 本地档：按文件留痕（refine.py 写路径） ----------

@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    rd = tmp_path / "raw"
    rd.mkdir()
    monkeypatch.setattr(sgme_config, "RAW_DIR", rd)
    return rd


@pytest.fixture
def session_conn(tmp_path):
    conn = db_mod.connect_session(tmp_path)
    yield conn
    conn.close()


def _l1_setup(session_conn, file_id: str = "f-local-events") -> str:
    """建最小会议文件 + raw_files 行（样板同 tests/test_l1_local_tier.py）。"""
    msgs = [
        {"timestamp": "2026-11-29T10:00:00Z", "role": "user", "content": "本地档落库测试"},
        {"timestamp": "2026-11-29T10:01:00Z", "role": "assistant", "content": "了解"},
    ]
    store.write_new_file(
        file_id=file_id, session_key=f"sess_{file_id}",
        started_at="2026-11-29T10:00:00Z", agent_id="test",
        first_messages=msgs,
    )
    session_dao.insert_raw_file(
        session_conn, file_id=file_id, path=store.relative_path(file_id),
        session_key=f"sess_{file_id}", started_at="2026-11-29T10:00:00Z",
        agent_id="test", status="new", size=store.file_size(file_id),
    )
    return file_id


def _l1_local_cfg(cfg: dict) -> dict:
    clone = copy.deepcopy(cfg)
    clone["refine"]["local_model"] = {
        "enabled": True,
        "provider": "local-extract",
        "model": "sgme-q3s8",
        "prompt_version": "v029",
        "chunk_size": 3000,
        "max_tokens": 3400,
        "l3": {"enabled": False},
    }
    return clone


def test_refine_l1_local_event_written(mem_conn, session_conn, raw_dir, cfg, monkeypatch):
    """本地档 L1 提炼成功后按文件记一行 stage=l1；空结果同样留痕。"""
    file_id = _l1_setup(session_conn, "f-local-events")
    local_cfg = _l1_local_cfg(cfg)

    def fake_extract(conversations, dimensions, llm_cfg, **kwargs):
        return [], "local-extract", {
            "stage": "l1_extraction", "version": "v029", "variant": None,
            "chunk_failures": 0, "chunk_total": 1, "l1_truncated_chunks": 0,
        }

    monkeypatch.setattr(refine_mod.l2_extraction, "extract_memories", fake_extract)

    res = refine_mod.refine_file(file_id, mem_conn, session_conn, local_cfg)
    assert res.status == "refined", f"本地档提炼应成功，实际 {res.status} / {res.error}"

    rows = [dict(r) for r in mem_conn.execute(
        "SELECT * FROM local_tier_events WHERE stage='l1'"
    ).fetchall()]
    assert len(rows) == 1, "本地档每个文件应留一行 L1 事件（空结果也记）"
    row = rows[0]
    assert row["kind"] == "local_decision"
    assert row["file_id"] == file_id
    detail = json.loads(row["detail_json"])
    assert detail["provider"] == "local-extract"
    assert detail["model"] == "sgme-q3s8"
    assert detail["memories_count"] == 0
    assert detail["chunk_total"] == 1

    # 云端档零写入（换回默认配置再提炼另一文件）
    cloud_file = _l1_setup(session_conn, "f-cloud-events")
    cloud_cfg = copy.deepcopy(cfg)
    cloud_cfg["refine"]["local_model"] = {"enabled": False}
    res2 = refine_mod.refine_file(cloud_file, mem_conn, session_conn, cloud_cfg)
    assert res2.status == "refined"
    l1_left = mem_conn.execute(
        "SELECT COUNT(*) AS c FROM local_tier_events WHERE stage='l1'"
    ).fetchone()["c"]
    assert l1_left == 1, "云端档不得写 L1 本地档事件"


# ---------- 8. run_id 关联（refine_runs 预留列接线，2026-11-30 收尾） ----------

def test_l1_event_run_id_links_refine_run(mem_conn, session_conn, raw_dir, cfg, monkeypatch):
    """L1 事件行的 run_id 必须等于本文件本次提炼真实写入的 refine_runs.run_id。

    与前一条用例的区别：这里**不桩 extract_memories**（只桩最底层的 LLM 调用），
    让逐块记账真实跑一遍——否则 refine_runs 一行都不会有，「run_id 关联」等于
    在空气上断言（mock 全绿 ≠ 真实链路可用）。
    """
    file_id = _l1_setup(session_conn, "f-local-runid")
    local_cfg = _l1_local_cfg(cfg)

    def fake_call(llm_cfg, prompt, chain_name="refinement", client=None):
        # 空数组合法（空块）：事件照样落库，run 记账也照样有
        return "[]", "local-extract", {"prompt_tokens": 7, "completion_tokens": 0,
                                       "total_tokens": 7}

    monkeypatch.setattr(refine_mod.l2_extraction.llm_chain, "call_with_fallback", fake_call)

    res = refine_mod.refine_file(file_id, mem_conn, session_conn, local_cfg)
    assert res.status == "refined", f"本地档提炼应成功，实际 {res.status} / {res.error}"

    runs = [dict(r) for r in mem_conn.execute(
        "SELECT run_id FROM refine_runs WHERE stage='l1_extraction' AND file_id=?",
        (file_id,),
    ).fetchall()]
    assert len(runs) == 1, f"短会话单块 → 应只有 1 条 L1 run，实际 {len(runs)}"

    row = dict(mem_conn.execute(
        "SELECT * FROM local_tier_events WHERE stage='l1' AND file_id=?", (file_id,)
    ).fetchone())
    assert row["run_id"] == runs[0]["run_id"], \
        "L1 事件行的 run_id 必须指向本文件本次提炼的 refine_runs.run_id"


def test_l3_event_run_id_links_batch_run(mem_conn, cfg, monkeypatch):
    """L3 事件行的 run_id 等于该批 l1_conflict run；拿不到 run_id 时写 NULL 不报错。"""
    _base_cfg(cfg)
    _enable_local(cfg)

    old_store = _seed(mem_conn, "旧事实：部署方式 docker compose")
    old_skip = _seed(mem_conn, "旧偏好：喜欢科幻电影")
    new_store = "新事实：部署方式改用 systemd"
    new_skip = "用户说他明天可能想去看电影"

    body = json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old_store],
         "action": "store", "reason": "新事实无冲突"},
        {"new_memory_index": 1, "candidate_ids": [old_skip],
         "action": "skip", "reason": "模型判无变化"},
    ])
    _patch_llm(monkeypatch, body)

    l3_adjudicate.resolve_conflicts(
        [_new(new_store), _new(new_skip)],
        mem_conn, cfg,
        bucket_ctx=l3_adjudicate.BucketCtx(bucket_key="file-runid"),
    )

    runs = [dict(r) for r in mem_conn.execute(
        "SELECT run_id, provider FROM refine_runs"
        " WHERE stage='l1_conflict' AND bucket_key=?",
        ("file-runid",),
    ).fetchall()]
    assert len(runs) == 1, f"单批裁决应只有 1 条 run，实际 {len(runs)}"
    assert runs[0]["provider"] == "fake-provider", "该 run 必须是 LLM 批路径（provider 已回填）"

    rows = [dict(r) for r in mem_conn.execute(
        "SELECT * FROM local_tier_events WHERE stage='l3'"
    ).fetchall()]
    assert {r["kind"] for r in rows} == {"local_decision", "soft_skipped"}
    assert {r["run_id"] for r in rows} == {runs[0]["run_id"]}, \
        "L3 事件行的 run_id 必须指向本次裁决那一批的 refine_runs.run_id"

    # 拿不到 run_id（事件未带 / 批号缺失）→ 写 NULL，且绝不抛穿主链
    l3_adjudicate._flush_local_guard_events(
        mem_conn, "file-no-run",
        [{"kind": "local_decision", "index": 0, "reason": "无 run 上下文", "detail": {}}],
        [], {"provider": "local-extract", "model": "sgme-q3s8"},
    )
    orphan = dict(mem_conn.execute(
        "SELECT * FROM local_tier_events WHERE file_id='file-no-run'"
    ).fetchone())
    assert orphan["run_id"] is None, "拿不到 run_id 时必须写 NULL（不编造、不报错）"
