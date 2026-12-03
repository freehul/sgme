"""tests/test_card_contract_pipeline.py：§30 第 2 步 v030 写入契约接线（2026-12-03）。

覆盖（TDD 顺序）：
1. 开关关 → 现 v029 解析链字节不变（meta 无 card_contract 键、不走 v030 提示词）
2. 开关开 + v030 对象 → 三数组解析进 meta，不产 memories
3. 空契约（三空数组）→ 合法产出，不触发「长块静默空产出」重试/计失败
4. 开关开但模型吐旧 v029 数组 → 整块拒绝并重试，耗尽后记 failed_details（前缀 card_contract）
5. 非法卡名 → 整块拒绝（CardContractError → RefineError）
6. 多块契约合并去重（card_patches/stream/nominations 三数组）
7. pipeline 落库：stream 进 memories、card_patches 进 memory_cards、空契约直返、
   scope=agent 无 active-role 丢弃计数（L3 不介入）；stream.type 透传为
   type_axis 并按 ttl_policy 分层表取 TTL（本波用桩验证传参）
8. 调用方传入的 BucketCtx.overrides 不被就地修改（v030 只在副本上叠加）
"""

from __future__ import annotations

import json

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.engine import card_contract as cc_mod
from sgme.engine import l2_extraction
from sgme.engine import pipeline
from sgme.engine import refine as refine_mod
from sgme.prompts import BucketCtx

#: 契约模式固定块时间锚（v030 模板含 {{chunk_time}}，缺锚整块 RefineError）
CHUNK_TIME = "2026-12-02T09:00:00Z"
CHUNK_TIME_2 = "2026-12-02T10:00:00Z"

#: 开关开的 refine 段（与 config 默认结构一致，仅 enabled 翻真）
CC_REFINE_CFG = {"card_contract": {"enabled": True}}

#: 单测用最小 LLM 链（call_with_fallback 被整体 monkeypatch，节点值只作占位）
LLM_CFG = {"chains": {"refinement": [{"provider": "fake", "model": "fake"}]}}


def _dims() -> list[dict]:
    return config.load_config()["dimensions"]


def _contract_data(**overrides) -> dict:
    data = {
        "card_patches": [
            {"card": "health", "slot": "用药", "value": "每天早晨服优甲乐 50µg", "confidence": 0.95},
        ],
        "stream": [
            {"scope": "user", "owner": None, "content": "用户患有甲减，每天早晨服药", "tags": ["health"]},
        ],
        "nominations": [
            {"kind": "wiki", "title": "甲减用药记录", "gist": "优甲乐 50µg 每日早晨", "source_ref": "<chunk>"},
        ],
    }
    data.update(overrides)
    return data


def _contract(**overrides) -> str:
    return json.dumps(_contract_data(**overrides), ensure_ascii=False)


def _legacy_v029() -> str:
    """旧 v029 单元数组输出（顶层数组，契约层必须整块拒绝）。"""
    return json.dumps([{
        "main_event": {"content": "用户喜欢在上午处理复杂任务", "occurred_at": None},
        "facts": [],
        "causes": [],
        "dimensions": {"primary": "status"},
        "route": "memory",
    }], ensure_ascii=False)


def _patch_llm(monkeypatch, outputs: list, captured: list[str] | None = None) -> None:
    """把 LLM 调用替换成按序返回 outputs 的桩（异常对象按抛出处理）。"""
    seq = list(outputs)

    def fake(llm_cfg, prompt, chain_name="refinement", client=None):
        if captured is not None:
            captured.append(prompt)
        assert seq, "LLM 调用次数超出预期"
        item = seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item, "fake-provider", {}

    monkeypatch.setattr(l2_extraction.llm_chain, "call_with_fallback", fake)


# ---------- 1. 开关关：现链路字节不变 ----------


def test_switch_off_uses_v029_chain_and_no_contract_meta(monkeypatch):
    captured: list[str] = []
    _patch_llm(monkeypatch, [_legacy_v029()], captured)

    memories, provider, meta = l2_extraction.extract_memories(
        ["用户描述了自己的工作习惯"], _dims(), LLM_CFG,
        chunk_retry_times=0, chunk_ts=[CHUNK_TIME],
    )

    assert memories and memories[0]["content"]
    assert provider == "fake-provider"
    assert "card_contract" not in meta
    assert meta["version"] == "v029"
    # 提示词仍是 active v029（不含 v030 的三数组契约词）
    assert "card_patches" not in captured[0]


# ---------- 2. 开关开：三数组进 meta，不产 memories ----------


def test_switch_on_parses_contract_into_meta(monkeypatch):
    captured: list[str] = []
    _patch_llm(monkeypatch, [_contract()], captured)

    memories, _provider, meta = l2_extraction.extract_memories(
        ["用户描述了自己的用药习惯"], _dims(), LLM_CFG,
        chunk_retry_times=0, chunk_ts=[CHUNK_TIME],
        card_contract_enabled=True, refine_cfg=CC_REFINE_CFG,
    )

    assert memories == []  # 契约通道不产旧结构记忆
    assert meta["version"] == "v030"
    payload = meta["card_contract"]
    assert set(payload) == {"card_patches", "stream", "nominations"}
    assert payload["card_patches"][0]["card"] == "health"
    assert payload["stream"][0]["content"] == "用户患有甲减，每天早晨服药"
    assert payload["stream"][0]["type"] == "episodic"  # 缺省归一，进 meta 供落库层分档
    assert payload["nominations"][0]["kind"] == "wiki"
    # 渲染用的是 v030（含三数组契约说明）
    assert "card_patches" in captured[0]
    assert meta.get("card_contract_chunk_time") == CHUNK_TIME


def test_switch_on_does_not_mutate_caller_overrides(monkeypatch):
    _patch_llm(monkeypatch, [_contract()])
    bucket_ctx = BucketCtx(bucket_key="file-1", overrides={})

    l2_extraction.extract_memories(
        ["用户描述了自己的用药习惯"], _dims(), LLM_CFG,
        bucket_ctx=bucket_ctx, chunk_retry_times=0, chunk_ts=[CHUNK_TIME],
        card_contract_enabled=True, refine_cfg=CC_REFINE_CFG,
    )

    assert bucket_ctx.overrides == {}


# ---------- 3. 空契约：合法产出，不按本地档空块计失败 ----------


def test_empty_contract_is_legal_and_not_empty_failure(monkeypatch):
    captured: list[str] = []
    empty = json.dumps({"card_patches": [], "stream": [], "nominations": []}, ensure_ascii=False)
    _patch_llm(monkeypatch, [empty], captured)
    long_chunk = "这是一段很长的会话正文。" * 40  # > EMPTY_RETRY_MIN_CONV_CHARS

    memories, _provider, meta = l2_extraction.extract_memories(
        [long_chunk], _dims(), LLM_CFG,
        chunk_retry_times=0, chunk_ts=[CHUNK_TIME],
        empty_retry_max_attempts=1,  # 本地档口径：旧链路长块空产出会计失败
        card_contract_enabled=True, refine_cfg=CC_REFINE_CFG,
    )

    assert memories == []
    assert meta["card_contract"] == {"card_patches": [], "stream": [], "nominations": []}
    assert int(meta.get("chunk_failures") or 0) == 0
    assert len(captured) == 1  # 空契约不触发空结果重问


# ---------- 4. 旧 v029 数组（开关开）→ 整块拒绝重试 → failed_details ----------


def test_legacy_array_output_retries_and_records_card_contract_failure(monkeypatch):
    # 块 1 内层解析预算 = max_attempts(3) + 语言重试(1) = 4 次，全是旧数组；
    # 块 2 一次成功。
    _patch_llm(monkeypatch, [_legacy_v029()] * 4 + [_contract()])

    memories, _provider, meta = l2_extraction.extract_memories(
        ["块一：用户说了一件值得记的事", "块二：用户说了另一件事"], _dims(), LLM_CFG,
        chunk_retry_times=0, chunk_ts=[CHUNK_TIME, CHUNK_TIME_2],
        card_contract_enabled=True, refine_cfg=CC_REFINE_CFG,
    )

    assert memories == []
    assert int(meta["chunk_failures"]) == 1
    assert len(meta["chunk_failure_details"]) == 1
    assert meta["chunk_failure_details"][0]["error"].startswith("card_contract")
    # 成功块仍保留契约
    assert meta["card_contract"]["stream"][0]["content"] == "用户患有甲减，每天早晨服药"


# ---------- 5. 非法卡名：整块拒绝（不部分接受） ----------


def test_unknown_card_rejects_whole_block(monkeypatch):
    bad = _contract(card_patches=[
        {"card": "health", "slot": "用药", "value": "优甲乐"},
        {"card": "unknown_card", "slot": "x", "value": "v"},
    ])
    _patch_llm(monkeypatch, [bad] * 4)

    with pytest.raises(l2_extraction.RefineError) as ei:
        l2_extraction.extract_memories(
            ["用户描述了自己的用药习惯"], _dims(), LLM_CFG,
            chunk_retry_times=0, chunk_ts=[CHUNK_TIME],
            card_contract_enabled=True, refine_cfg=CC_REFINE_CFG,
        )
    assert "card_contract" in str(ei.value)
    assert "unknown_card" in str(ei.value)


# ---------- 6. 多块合并去重 ----------


def test_multi_chunk_contract_merge_dedupes(monkeypatch):
    c1 = _contract()
    c2 = _contract(
        card_patches=[
            {"card": "health", "slot": "用药", "value": "每天早晨服优甲乐 50µg"},  # 与块 1 重复
            {"card": "health", "slot": "慢病", "value": "甲减"},
        ],
        stream=[
            {"scope": "user", "owner": None, "content": "用户患有甲减，每天早晨服药", "tags": ["health"]},  # 重复
            {"scope": "user", "owner": None, "content": "用户下周三复查甲状腺", "tags": ["health"]},
        ],
        nominations=[
            {"kind": "wiki", "title": "甲减用药记录", "gist": "优甲乐 50µg 每日早晨", "source_ref": "<chunk>"},  # 重复
            {"kind": "skill", "title": "用药提醒流程", "gist": "每日晨起提醒", "source_ref": "<chunk>"},
        ],
    )
    _patch_llm(monkeypatch, [c1, c2])

    memories, _provider, meta = l2_extraction.extract_memories(
        ["块一：用户描述了自己的用药习惯", "块二：用户补充了复查安排"], _dims(), LLM_CFG,
        chunk_retry_times=0, chunk_ts=[CHUNK_TIME, CHUNK_TIME_2],
        card_contract_enabled=True, refine_cfg=CC_REFINE_CFG,
    )

    assert memories == []
    payload = meta["card_contract"]
    assert len(payload["card_patches"]) == 2
    assert {(p["card"], p["slot"]) for p in payload["card_patches"]} == {("health", "用药"), ("health", "慢病")}
    assert len(payload["stream"]) == 2
    assert len(payload["nominations"]) == 2


# ---------- 7. pipeline 契约落库 ----------


@pytest.fixture
def mem_conn(tmp_path):
    conn = db_mod.connect_memory(tmp_path)
    cfg = config.load_config()
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    db_mod.close(conn)


def _pipeline_cfg(enabled: bool = True) -> dict:
    cfg = config.load_config()
    refine = dict(cfg.get("refine") or {})
    refine["card_contract"] = {"enabled": enabled}
    cfg["refine"] = refine
    return cfg


def _refine_result(contract: cc_mod.CardContract, chunk_time: str | None = CHUNK_TIME):
    result = refine_mod.RefineResult(file_id="file-card-1")
    result.card_contract = contract
    result.card_contract_chunk_time = chunk_time
    result.prompt_versions = {
        "l1_extraction": {"stage": "l1_extraction", "version": "v030", "variant": None},
    }
    return result


def _guard_l3_unused(monkeypatch):
    """契约通道不得进 L3 冲突裁决（一旦调用即失败）。"""

    def boom(*args, **kwargs):
        raise AssertionError("card_contract 通道不应调用 L3 resolve_conflicts")

    monkeypatch.setattr(pipeline.l15_mod, "resolve_conflicts", boom)


def _parse_contract(**overrides) -> cc_mod.CardContract:
    return cc_mod.parse_card_contract(_contract(**overrides), dimensions=_dims())


def test_pipeline_persists_stream_and_card_patch(mem_conn, monkeypatch):
    _guard_l3_unused(monkeypatch)
    # TTL 真值由 ttl_policy 分层表决定（另一泳道施工中）；本测试用桩验证
    # 「ttl_days 初值 None + 契约 type 透传 + 落库用返回值」三段，不锁死天数。
    ttl_calls: list[dict] = []

    def fake_ttl(ttl_days, dimension_ids, dimensions, memory_type=None,
                 type_axis=None, type_axis_days=None):
        ttl_calls.append({
            "ttl_days": ttl_days, "dimension_ids": list(dimension_ids),
            "memory_type": memory_type, "type_axis": type_axis,
            "type_axis_days": type_axis_days,
        })
        return 90

    monkeypatch.setattr(pipeline.l15_mod, "_backfill_ttl", fake_ttl)
    contract = _parse_contract()
    result = _refine_result(contract)

    stats = pipeline.persist_memories(result, mem_conn, _pipeline_cfg(True))

    assert stats["stored"] == 1
    assert stats["card_patches"] == 1
    assert stats["nominations"] == 1
    assert stats["contract_empty"] is False
    assert stats["fallback"] is False
    assert stats["l15_error"] is None
    # type 缺省 → episodic，ttl_days 初值 None（交给分层表分档）
    assert ttl_calls[0]["ttl_days"] is None
    assert ttl_calls[0]["type_axis"] == "episodic"
    assert ttl_calls[0]["memory_type"] == "episodic"

    row = mem_conn.execute(
        "SELECT memory_id, content, memory_type, type_axis, scope, owner_role_id,"
        " derivation, modality, needs_review, occurred_at, ttl_days"
        " FROM memories"
    ).fetchone()
    assert row["content"] == "用户患有甲减，每天早晨服药"
    assert row["memory_type"] == "episodic"
    assert row["type_axis"] == "episodic"
    assert row["ttl_days"] == 90  # 桩返回值原样落库（真值由 ttl_policy 决定）
    assert row["scope"] == "user"
    assert row["owner_role_id"] is None
    assert row["derivation"] == "inferred"
    assert row["modality"] == "done"
    assert row["needs_review"] == 0
    assert row["occurred_at"] == CHUNK_TIME
    tags = {r["dimension_id"] for r in mem_conn.execute(
        "SELECT dimension_id FROM memory_tags WHERE memory_id=?", (row["memory_id"],)
    ).fetchall()}
    assert tags == {"health"}

    card = mem_conn.execute(
        "SELECT slots FROM memory_cards WHERE card_id='health'"
    ).fetchone()
    assert card is not None
    assert json.loads(card["slots"])["用药"] == "每天早晨服优甲乐 50µg"


def test_pipeline_stream_type_procedural_passthrough(mem_conn, monkeypatch):
    """显式 type 透传：type_axis / extra.type_axis / _backfill_ttl 参数同源。

    TTL 值同样用桩（分层表真值属另一泳道），此处锁「契约 type 不被写死 episodic
    覆盖」——这是本波最容易静默失效的一环。
    """
    _guard_l3_unused(monkeypatch)
    ttl_calls: list[dict] = []

    def fake_ttl(ttl_days, dimension_ids, dimensions, memory_type=None,
                 type_axis=None, type_axis_days=None):
        ttl_calls.append({
            "ttl_days": ttl_days, "memory_type": memory_type,
            "type_axis": type_axis, "type_axis_days": type_axis_days,
        })
        return 30

    monkeypatch.setattr(pipeline.l15_mod, "_backfill_ttl", fake_ttl)
    contract = _parse_contract(
        card_patches=[],
        nominations=[],
        stream=[{
            "scope": "user", "owner": None,
            "content": "用户总结出 NAS 升级检查顺序：先备份、再 compose config、最后切版本",
            "tags": ["goals"], "type": "procedural",
        }],
    )

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    assert stats["stored"] == 1
    assert ttl_calls[0]["ttl_days"] is None
    assert ttl_calls[0]["type_axis"] == "procedural"
    assert ttl_calls[0]["memory_type"] == "procedural"
    row = mem_conn.execute(
        "SELECT memory_type, type_axis, ttl_days FROM memories"
    ).fetchone()
    # memory_type 列保持旧五值口径（20+ 读者依赖），新轴看 type_axis
    assert row["memory_type"] == "episodic"
    assert row["type_axis"] == "procedural"
    assert row["ttl_days"] == 30  # 桩返回值原样落库


def test_pipeline_empty_contract_returns_contract_empty(mem_conn, monkeypatch):
    _guard_l3_unused(monkeypatch)
    empty = cc_mod.CardContract()
    result = _refine_result(empty, chunk_time=None)

    stats = pipeline.persist_memories(result, mem_conn, _pipeline_cfg(True))

    assert stats["stored"] == 0
    assert stats["contract_empty"] is True
    assert stats["fallback"] is False
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 0


def test_pipeline_agent_stream_without_active_role_is_dropped(mem_conn, monkeypatch):
    _guard_l3_unused(monkeypatch)
    monkeypatch.setattr(
        "sgme.data.scope_guard.resolve_active_role_id", lambda data_dir=None: None,
    )
    contract = _parse_contract(
        card_patches=[],
        nominations=[],
        stream=[{"scope": "agent", "owner": "role-x", "content": "角色今天心情很好", "tags": []}],
    )
    result = _refine_result(contract)

    stats = pipeline.persist_memories(result, mem_conn, _pipeline_cfg(True))

    assert stats["stored"] == 0
    assert stats["scope_rejected"] == 1
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 0


def test_pipeline_switch_off_ignores_contract(mem_conn, monkeypatch):
    """开关关：即便 result 带契约也不走契约通道（防御并存期误开）。"""
    contract = _parse_contract()
    result = _refine_result(contract)

    stats = pipeline.persist_memories(result, mem_conn, _pipeline_cfg(False))

    # 与现有语义一致：memories 空 → 零值统计，不落契约
    assert stats["stored"] == 0
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 0
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memory_cards").fetchone()["n"] == 0


# ---------- 8. refine_file → pipeline 全链路（开关开） ----------


def test_refine_file_wires_contract_end_to_end(tmp_path, monkeypatch):
    """refine_file 读开关 → 钉 v030 → 还原 CardContract → pipeline 落库。

    这条链路最易静默失效的点：pipeline 各调用点用 ``if result.memories``
    判定是否落库，而契约通道 memories 恒空——本用例锁住 ``_has_persistable``。
    """
    from sgme.data import session_dao
    from sgme.raw import store as raw_store

    cfg = _pipeline_cfg(True)
    mem_conn = db_mod.connect_memory(tmp_path)
    session_conn = db_mod.connect_session(tmp_path)
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    try:
        file_id = "file-card-e2e"
        raw_store.write_new_file(
            file_id=file_id, session_key="sess-card",
            started_at=CHUNK_TIME, agent_id="agent-x",
            first_messages=[
                {"timestamp": CHUNK_TIME, "role": "user",
                 "content": "我每天早上吃优甲乐，医生说是甲减"},
                {"timestamp": "2026-12-02T09:01:00Z", "role": "assistant",
                 "content": "记下了"},
            ],
        )
        session_dao.insert_raw_file(
            session_conn, file_id=file_id, path=raw_store.relative_path(file_id),
            session_key="sess-card", started_at=CHUNK_TIME,
            agent_id="agent-x", status="new", size=raw_store.file_size(file_id),
        )
        _patch_llm(monkeypatch, [_contract()])
        _guard_l3_unused(monkeypatch)
        monkeypatch.setattr(
            pipeline.l15_mod, "_backfill_memory_vector", lambda *a, **k: True,
        )

        result, stats = pipeline.refine_one(file_id, mem_conn, session_conn, cfg)

        assert result.card_contract is not None
        assert result.memories == []
        assert result.prompt_versions["l1_extraction"]["version"] == "v030"
        assert stats["stored"] == 1
        assert stats["card_patches"] == 1
        row = mem_conn.execute(
            "SELECT content, agent_tag FROM memories"
        ).fetchone()
        assert row["content"] == "用户患有甲减，每天早晨服药"
        assert row["agent_tag"] == "agent-x"
        card = mem_conn.execute(
            "SELECT slots FROM memory_cards WHERE card_id='health'"
        ).fetchone()
        assert json.loads(card["slots"])["用药"] == "每天早晨服优甲乐 50µg"
    finally:
        db_mod.close(mem_conn)
        db_mod.close(session_conn)
