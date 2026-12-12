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
9. T-489 波次 3 提名接线（persist_nominations=True 显式开）：skill 指针 /
   wiki 草稿、幂等、撞题跳过、失败不阻塞流水
10. T-509⑤（2.1 收缩定案）：nominations 落库默认关——解析兼容保留，
    skill_nominations / wiki_pages 零新增；开关默认 False；开回时行为恢复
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


def _pipeline_cfg(enabled: bool = True, persist_nominations: bool | None = None) -> dict:
    """契约通道配置：enabled=通道开关；persist_nominations=None 时保持默认（False）。

    T-509⑤ 起 nominations 落库默认关——测落库行为的用例必须显式传
    persist_nominations=True，测「默认不落库」的用例不传（走默认 False）。
    """
    cfg = config.load_config()
    refine = dict(cfg.get("refine") or {})
    cc = dict(refine.get("card_contract") or {})
    cc["enabled"] = enabled
    if persist_nominations is not None:
        cc["persist_nominations"] = persist_nominations
    refine["card_contract"] = cc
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

    Q1-A（灰度 W1，2026-12-12）：procedural+user 是非法组合，decide_route 判
    PENDING_ROUTE——条目入 routing_inbox 不落库（「判不了不许猜」），不再照常
    入池；本用例随之改为断言入队分流（旧断言 stored==1 已随语义变更作废）。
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

    # Q1-A：procedural+user → PENDING_ROUTE 入队不落库
    assert stats["pending_route"] == 1
    assert stats["pending_route_failed"] == 0
    assert stats["stored"] == 0
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 0
    rows = mem_conn.execute(
        "SELECT source_type, route_reason FROM routing_inbox"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["source_type"] == "card_contract"
    assert rows[0]["route_reason"] == "illegal_combination"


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


# ---------- 9. T-489 波次 3：提名接线（skill 指针 / wiki 草稿） ----------


def _nom_contract(*nominations: dict) -> cc_mod.CardContract:
    """最小可落库契约：一条流水 + 指定提名（流水用于验证「提名失败不阻塞」）。"""
    return _parse_contract(
        card_patches=[],
        stream=[{"scope": "user", "owner": None, "content": "流水仍须落库", "tags": []}],
        nominations=list(nominations),
    )


def test_pipeline_skill_nomination_creates_pointer(mem_conn):
    """kind=skill → skill_nominations 指针（真实 DAO，不 mock）。"""
    from sgme.data import skill_nomination_dao as nomination_dao

    title = "部署前检查流程"
    gist = "部署 SGME 前必须先检查磁盘余量。"
    contract = _nom_contract(
        {"kind": "skill", "title": title, "gist": gist, "source_ref": "chunk-1"},
    )

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True, persist_nominations=True))

    assert stats["skill_nominated"] == 1
    assert stats["wiki_nominated"] == 0
    assert stats["nominations_skipped"] == 0
    assert stats["nominations"] == 1  # 兼容字段：提名总数
    row = mem_conn.execute("SELECT * FROM skill_nominations").fetchone()
    assert row is not None
    assert row["source_ref"] == "chunk-1"
    assert row["status"] == "pending"
    assert row["content_excerpt"] == gist
    # 幂等指纹 = 归一后的 (title + gist)（重试提炼同一条目不重复提名）
    assert row["content_hash"] == nomination_dao.normalize_content_hash(f"{title}\n{gist}")


def test_pipeline_wiki_nomination_writes_draft(mem_conn, tmp_path):
    """kind=wiki → wiki_pages 草稿（A-5 转 wiki 口径：draft + wiki-candidate 标签）。"""
    gist = "优甲乐 50µg 每日早晨，医生诊断为甲减。"
    contract = _nom_contract(
        {"kind": "wiki", "title": "甲减用药记录", "gist": gist, "source_ref": "chunk-9"},
    )

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True, persist_nominations=True))

    assert stats["wiki_nominated"] == 1
    assert stats["skill_nominated"] == 0
    assert stats["nominations_skipped"] == 0
    wiki = db_mod.connect_wiki(tmp_path)
    try:
        row = wiki.execute(
            "SELECT * FROM wiki_pages WHERE title='甲减用药记录'"
        ).fetchone()
        assert row is not None
        assert row["status"] == "draft"  # 不越过人审直接 active
        assert gist in row["content"]
        assert "wiki-candidate" in json.loads(row["tags"] or "[]")
        origin = json.loads(row["origin_json"])
        assert origin["source_ref"] == "chunk-9"
        assert origin["session_ids"] == ["file-card-1"]
    finally:
        db_mod.close(wiki)


def test_pipeline_nominations_idempotent_on_rerun(mem_conn, tmp_path):
    """重试提炼：同契约重跑不重复提名 / 不重复建 wiki 页。"""
    contract = _nom_contract(
        {"kind": "skill", "title": "部署前检查流程", "gist": "部署前先查磁盘。", "source_ref": "chunk-1"},
        {"kind": "wiki", "title": "甲减用药记录", "gist": "优甲乐每日早晨。", "source_ref": "chunk-9"},
    )
    result = _refine_result(contract)

    first = pipeline.persist_memories(result, mem_conn, _pipeline_cfg(True, persist_nominations=True))
    second = pipeline.persist_memories(result, mem_conn, _pipeline_cfg(True, persist_nominations=True))

    assert first["skill_nominated"] == 1
    assert first["wiki_nominated"] == 1
    assert second["skill_nominated"] == 0
    assert second["wiki_nominated"] == 0
    assert second["nominations_skipped"] == 2
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM skill_nominations").fetchone()["n"] == 1
    wiki = db_mod.connect_wiki(tmp_path)
    try:
        n = wiki.execute(
            "SELECT COUNT(*) AS n FROM wiki_pages WHERE title='甲减用药记录'"
        ).fetchone()["n"]
        assert n == 1
    finally:
        db_mod.close(wiki)


def test_pipeline_wiki_nomination_same_title_skipped(mem_conn, tmp_path):
    """A-5 R5 同题预查：active/draft 撞题只跳过登记，不覆盖既有页。"""
    from sgme.data import wiki_dao

    wiki = db_mod.connect_wiki(tmp_path)
    try:
        wiki_dao.insert_page(
            wiki, "manual-page-1",
            title="甲减用药记录",
            content="人工已建的正式页正文",
            status="active",
            author="user",
        )
    finally:
        db_mod.close(wiki)

    contract = _nom_contract(
        {"kind": "wiki", "title": "甲减用药记录", "gist": "提炼又提了一次同名页。", "source_ref": "chunk-9"},
    )
    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True, persist_nominations=True))

    assert stats["wiki_nominated"] == 0
    assert stats["nominations_skipped"] == 1
    wiki = db_mod.connect_wiki(tmp_path)
    try:
        rows = wiki.execute(
            "SELECT page_id, content, status FROM wiki_pages WHERE title='甲减用药记录'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["page_id"] == "manual-page-1"
        assert rows[0]["content"] == "人工已建的正式页正文"
        assert rows[0]["status"] == "active"
    finally:
        db_mod.close(wiki)


def test_pipeline_nomination_failure_does_not_block_stream(mem_conn, monkeypatch):
    """提名落库抛异常：只 WARNING，流水仍落库（与 card_patches 段同款）。"""
    from sgme.data import skill_nomination_dao

    def boom(*args, **kwargs):
        raise RuntimeError("提名落库失败（模拟）")

    monkeypatch.setattr(skill_nomination_dao, "create", boom)
    contract = _nom_contract(
        {"kind": "skill", "title": "部署前检查流程", "gist": "部署前先查磁盘。", "source_ref": "chunk-1"},
    )

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True, persist_nominations=True))

    assert stats["stored"] == 1
    assert stats["skill_nominated"] == 0
    assert stats["nominations_skipped"] == 1
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 1
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM skill_nominations").fetchone()["n"] == 0


# ---------- 8. 2.1 目标收缩规则闸（T-513 第 0 步，2026-12-09 用户拍板六条） ----------
#
# 设计要求：复用 decide_route 同一判据、只取 discard 结果拦截（不分流、不写 route 列），
# 禁止另写技术关键词拦截——两条通道判据必须同源，否则将来必然漂移。
# 三条验收：① 纯技术全拦 ② 人相关全落 ③ 混合只拦技术条。


def _stream_contract(*items: dict) -> cc_mod.CardContract:
    """只带 stream 的契约（直接构造归一后形状，绕过 parse 的字数/枚举校验）。"""
    stream = [
        {
            "scope": it["scope"],
            "owner": it.get("owner"),
            "content": it["content"],
            "tags": list(it.get("tags") or []),
            "type": it["type"],
        }
        for it in items
    ]
    return cc_mod.CardContract(stream=stream)


def test_pipeline_rule_gate_blocks_pure_tech_stream(mem_conn, monkeypatch):
    """① 纯技术 stream（方法 / 端口 / 技术事实）→ 全部被闸拦下，库里零新增。"""
    _guard_l3_unused(monkeypatch)
    contract = _stream_contract(
        {"scope": "none", "type": "procedural", "content": "先备份再迁移，最后重启服务验证"},
        {"scope": "none", "type": "semantic", "content": "uvicorn 默认监听 8000 端口"},
        {"scope": "none", "type": "semantic", "content": "sqlite-vec 是一种向量检索扩展"},
    )

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    assert stats["blocked_no_person"] == 3
    assert stats["stored"] == 0
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 0


def test_pipeline_rule_gate_keeps_person_stream(mem_conn, monkeypatch):
    """② 人相关 stream → 全部落库（user/project 照常；episodic+none 例外也放行）。"""
    _guard_l3_unused(monkeypatch)
    contract = _stream_contract(
        {"scope": "user", "type": "semantic", "content": "坚持原件不删", "tags": ["preferences"]},
        # episodic+project/none 必须提到人（T-509 补丁），否则会被误判成「无主技术事件」
        {"scope": "project", "type": "episodic", "content": "我们那次锁超时整夜回滚才救回服务"},
        {"scope": "user", "type": "convention", "content": "要求必须先报方案再动手"},
        {"scope": "none", "type": "episodic", "content": "那次事故我们只能整夜回滚"},
    )

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    assert stats["blocked_no_person"] == 0
    assert stats["stored"] == 4
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 4


def test_pipeline_rule_gate_blocks_mixed_only_tech(mem_conn, monkeypatch):
    """③ 混合 stream → 只拦技术条，人相关照常落库（覆盖数 ≤ 输入数）。"""
    _guard_l3_unused(monkeypatch)
    contract = _stream_contract(
        {"scope": "user", "type": "semantic", "content": "喜欢无卡模式下载", "tags": ["preferences"]},
        {"scope": "none", "type": "procedural", "content": "docker compose config 之后再切版本"},
        {"scope": "user", "type": "episodic", "content": "上次部署踩了缓存那个坑"},
    )

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    assert stats["blocked_no_person"] == 1
    assert stats["stored"] == 2
    contents = {
        r["content"] for r in mem_conn.execute("SELECT content FROM memories").fetchall()
    }
    assert "docker compose config 之后再切版本" not in contents
    assert "喜欢无卡模式下载" in contents
    assert "上次部署踩了缓存那个坑" in contents


def test_rule_gate_blocked_count_is_recorded(mem_conn, monkeypatch):
    """审查🟡-A（采纳 A1）：被拦条数必须可查——独立 refine_runs 记录，不只进日志。

    背景：`stats["blocked_no_person"]` 原注释写「→ action_counts」，但 action_counts
    属于上游 l1_extraction 的 run，卡片闸在它下游、run 早已收尾，从未落库。
    """
    _guard_l3_unused(monkeypatch)
    contract = _stream_contract(
        {"scope": "none", "type": "procedural", "content": "先备份再迁移，最后重启服务验证"},
        {"scope": "none", "type": "semantic", "content": "uvicorn 默认监听 8000 端口"},
    )

    pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    row = mem_conn.execute(
        "SELECT stage, provider, memories_count, action_counts FROM refine_runs "
        "WHERE stage = 'card_contract_gate'"
    ).fetchone()
    assert row is not None, "被拦条数没有落库（仍是只进日志）"
    assert row["provider"] == "card_gate"
    assert row["memories_count"] == 2
    assert '"blocked_no_person": 2' in (row["action_counts"] or "")


def test_rule_gate_zero_blocked_writes_no_run(mem_conn, monkeypatch):
    """无拦截不写记录（无信号不产噪音，与 l3_rules 同口径）。"""
    _guard_l3_unused(monkeypatch)
    contract = _stream_contract(
        {"scope": "user", "type": "semantic", "content": "偏好先看结论再看细节"},
    )

    pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    n = mem_conn.execute(
        "SELECT COUNT(*) AS n FROM refine_runs WHERE stage = 'card_contract_gate'"
    ).fetchone()["n"]
    assert n == 0


# ---------- 10. T-509⑤：nominations 停用落库（解析兼容保留） ----------


def test_nominations_not_persisted_by_default(mem_conn, tmp_path):
    """契约通道开 + nominations 有值：skill 指针 / wiki 草稿均不新增行。

    T-509⑤（2.1 收缩定案）：技术内容不自动流入 wiki/skill——解析层照常产出
    （CardContract.nominations 可读、stats["nominations"] 仍计数），落库层
    默认停：skill_nominations 与 wiki_pages 零新增；流水照常落库（停的只是
    nominations 这一路）。
    """
    contract = _nom_contract(
        {"kind": "skill", "title": "部署前检查流程", "gist": "部署前先查磁盘。", "source_ref": "chunk-1"},
        {"kind": "wiki", "title": "甲减用药记录", "gist": "优甲乐每日早晨。", "source_ref": "chunk-9"},
    )
    # ② 解析兼容：CardContract.nominations 仍可读到
    assert len(contract.nominations) == 2
    assert {n["kind"] for n in contract.nominations} == {"skill", "wiki"}

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    # 解析统计仍在（兼容字段随解析增长）
    assert stats["nominations"] == 2
    # deprecated 三键：开关关时恒 0（读前先确认开关，别误判成「没解析出提名」）
    assert stats["skill_nominated"] == 0
    assert stats["wiki_nominated"] == 0
    assert stats["nominations_skipped"] == 0
    # ① 流水照常落库（停的只是 nominations 这一路）
    assert stats["stored"] == 1
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 1
    # skill_nominations / wiki_pages 均零新增
    assert mem_conn.execute(
        "SELECT COUNT(*) AS n FROM skill_nominations"
    ).fetchone()["n"] == 0
    wiki = db_mod.connect_wiki(tmp_path)
    try:
        assert wiki.execute("SELECT COUNT(*) AS n FROM wiki_pages").fetchone()["n"] == 0
    finally:
        db_mod.close(wiki)


def test_nominations_persistence_switch_defaults_off():
    """③ 开关默认 False：出厂默认与配置合并两处都显式 False（fail-closed）。"""
    assert config.DEFAULT_REFINE_CONFIG["card_contract"]["persist_nominations"] is False
    merged = config._merge_refine_config({"card_contract": {"enabled": True}})
    assert merged["card_contract"]["persist_nominations"] is False
    # 用户显式写 true 才开；非法值保持默认 False（不静默打开）
    assert config._merge_refine_config(
        {"card_contract": {"persist_nominations": True}}
    )["card_contract"]["persist_nominations"] is True
    assert config._merge_refine_config(
        {"card_contract": {"persist_nominations": "yes"}}
    )["card_contract"]["persist_nominations"] is False


def test_nominations_persistence_restored_when_switch_on(mem_conn):
    """③ 开关开回：T-489 波次 3 行为恢复（skill 指针落库，wiki 草稿不落）。"""
    contract = _nom_contract(
        {"kind": "skill", "title": "部署前检查流程", "gist": "部署前先查磁盘。", "source_ref": "chunk-1"},
    )
    stats = pipeline.persist_memories(
        _refine_result(contract), mem_conn, _pipeline_cfg(True, persist_nominations=True),
    )
    assert stats["skill_nominated"] == 1
    assert stats["wiki_nominated"] == 0
    row = mem_conn.execute("SELECT * FROM skill_nominations").fetchone()
    assert row is not None
    assert row["source_ref"] == "chunk-1"
    assert row["status"] == "pending"


# ---------- 11. Q1-A（灰度 W1）：卡片通道 PENDING_ROUTE → 入队不落库 ----------
#
# 语义（送审稿 v2/v3 已审，2026-12-12 用户拍板「入队不落库」）：判不了不许猜——
# PENDING_ROUTE 条目进 routing_inbox（source_type=card_contract）等人工分类，
# 不进记忆池；入队失败 fail-open（照常落库 + pending_route_failed 计数）。


def test_card_gate_pending_route_enqueued_not_stored(mem_conn, monkeypatch):
    """① PENDING_ROUTE → routing_inbox（source_type=card_contract），记忆池零新增。"""
    _guard_l3_unused(monkeypatch)
    # scope 缺失 + semantic → decide_route 判 scope_unknown → PENDING_ROUTE
    contract = _stream_contract(
        {"scope": None, "type": "semantic", "content": "用户提到一个没标归属的工具", "tags": []},
    )

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    assert stats["pending_route"] == 1
    assert stats["pending_route_failed"] == 0
    assert stats["stored"] == 0
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 0
    rows = mem_conn.execute(
        "SELECT source_type, source_ref, route_reason, pending_kind, status, confidence "
        "FROM routing_inbox"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["source_type"] == "card_contract"
    assert rows[0]["source_ref"] == "file-card-1:pending"
    assert rows[0]["pending_kind"] == "route"
    assert rows[0]["status"] == "pending"
    assert rows[0]["route_reason"] == "scope_unknown"


def test_card_gate_pending_route_fail_open_stores(mem_conn, monkeypatch):
    """② 入队抛异常 → fail-open：该条照常落库 + pending_route_failed=1，不阻断主链。"""
    _guard_l3_unused(monkeypatch)

    def boom(*args, **kwargs):
        raise RuntimeError("inbox 写失败（模拟）")

    monkeypatch.setattr("sgme.operations.routing_inbox.create_pending_route", boom)
    contract = _stream_contract(
        {"scope": None, "type": "semantic", "content": "用户提到一个没标归属的工具", "tags": []},
    )

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    assert stats["pending_route"] == 0
    assert stats["pending_route_failed"] == 1
    assert stats["stored"] == 1  # fail-open：放行落库
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"] == 1
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM routing_inbox").fetchone()["n"] == 0


def test_card_gate_discard_still_skipped_with_pending(mem_conn, monkeypatch):
    """③ 混合流回归：discard 仍拦下不落库、PENDING 入队不落库、memory 照常落库。"""
    _guard_l3_unused(monkeypatch)
    contract = _stream_contract(
        {"scope": "none", "type": "procedural", "content": "先备份再迁移，最后重启验证"},  # discard
        {"scope": None, "type": "semantic", "content": "用户提到一个没标归属的工具", "tags": []},  # PENDING
        {"scope": "user", "type": "semantic", "content": "坚持先报方案再动手", "tags": ["preferences"]},  # memory
    )

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    assert stats["blocked_no_person"] == 1
    assert stats["pending_route"] == 1
    assert stats["pending_route_failed"] == 0
    assert stats["stored"] == 1
    contents = {
        r["content"] for r in mem_conn.execute("SELECT content FROM memories").fetchall()
    }
    assert contents == {"坚持先报方案再动手"}
    assert mem_conn.execute("SELECT COUNT(*) AS n FROM routing_inbox").fetchone()["n"] == 1


# ---------- 12. A8（灰度 W1）：闸 run 的 action_counts 补 patches 计数 ----------


def _gate_run_action_counts(mem_conn) -> dict:
    row = mem_conn.execute(
        "SELECT action_counts FROM refine_runs WHERE stage = 'card_contract_gate'"
    ).fetchone()
    assert row is not None, "card_contract_gate run 未落库"
    return json.loads(row["action_counts"])


def test_gate_run_patch_write_success_counted(mem_conn, monkeypatch):
    """写成功：patches_parsed=1 / patches_stored=1 / patches_failed=0。"""
    _guard_l3_unused(monkeypatch)
    contract = _stream_contract(
        {"scope": "none", "type": "semantic", "content": "uvicorn 默认监听 8000 端口"},  # discard → run 必写
    )
    contract.card_patches = [{"card": "health", "slot": "用药", "value": "每天早晨服优甲乐 50µg"}]

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    assert stats["card_patches"] == 1
    counts = _gate_run_action_counts(mem_conn)
    assert counts["patches_parsed"] == 1
    assert counts["patches_stored"] == 1
    assert counts["patches_failed"] == 0
    assert counts["blocked_no_person"] == 1


def test_gate_run_patch_write_failure_counted(mem_conn, monkeypatch):
    """写失败（非法槽触发 ValueError）：patches_parsed=2 / stored=1 / failed=1。"""
    _guard_l3_unused(monkeypatch)
    contract = _stream_contract(
        {"scope": "none", "type": "procedural", "content": "先备份再迁移，最后重启验证"},  # discard → run 必写
    )
    contract.card_patches = [
        {"card": "health", "slot": "用药", "value": "每天早晨服优甲乐 50µg"},
        {"card": "health", "slot": "不存在的槽", "value": "x"},  # upsert_slot 抛 ValueError
    ]

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    assert stats["card_patches"] == 1  # 既有键语义不变（成功数）
    counts = _gate_run_action_counts(mem_conn)
    assert counts["patches_parsed"] == 2
    assert counts["patches_stored"] == 1
    assert counts["patches_failed"] == 1
    assert counts["pending_route"] == 0
    assert counts["pending_route_failed"] == 0


def test_switch_off_never_writes_gate_run(mem_conn, monkeypatch):
    """开关关：即便带契约也不写 card_contract_gate run（保持既有行为）。"""
    _guard_l3_unused(monkeypatch)
    contract = _stream_contract(
        {"scope": "none", "type": "procedural", "content": "先备份再迁移，最后重启验证"},
    )
    contract.card_patches = [{"card": "health", "slot": "用药", "value": "x"}]

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(False))

    assert stats["stored"] == 0
    n = mem_conn.execute(
        "SELECT COUNT(*) AS n FROM refine_runs WHERE stage = 'card_contract_gate'"
    ).fetchone()["n"]
    assert n == 0


def test_gate_run_written_when_only_patches_no_block(mem_conn, monkeypatch):
    """主控补（A8 本意）：无拦截、只有 patch 的文件也必须产 run，否则 P-2 无数据。

    旧行为只在 blocked_no_person>0 时写 run，导致「契约解析出 patch 且全部写成功」
    这类最正常的文件反而没有 patches_stored 可查。
    """
    _guard_l3_unused(monkeypatch)
    contract = _stream_contract(
        {"scope": "user", "type": "semantic", "content": "他每周一三五早上送父亲透析"},
    )
    contract.card_patches = [{"card": "health", "slot": "用药", "value": "每天早晨服优甲乐 50µg"}]

    stats = pipeline.persist_memories(_refine_result(contract), mem_conn, _pipeline_cfg(True))

    assert stats["blocked_no_person"] == 0
    counts = _gate_run_action_counts(mem_conn)
    assert counts["blocked_no_person"] == 0
    assert counts["patches_parsed"] == 1
    assert counts["patches_stored"] == 1
    assert counts["patches_failed"] == 0
