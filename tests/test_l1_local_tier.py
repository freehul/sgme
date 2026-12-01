"""tests/test_l1_local_tier.py：L1 抽提本地档（2026-11-29，口径 P1「内容零出本机」）。

验收：
1. 配置关（默认）→ 行为与改造前一致：override 生效、云端 chunk_size、不钉版；
2. 本地档开 + 生产 override=agnes + 文件带 agent_model → LLM 链只剩本地单节点，
   override/agent_model 都不劫持；chunk_size / 钉版提示词取 local_model 配置；
3. 本地档开但 model 为空 → deferred（local_tier_misconfigured），不解析、不调 LLM；
4. 本地档开但 provider 不在 providers 表 → 同样 deferred，异常不穿透；
5. 块缓存指纹：同一份 llm 配置下，云端档与本地档指纹不同（本地模型 tag 变化
   也换指纹），避免块缓存掩盖换模型。

全部零真实 LLM：extract_memories 被桩替换（样例同 tests/test_llm_override_chain.py）。
"""

from __future__ import annotations

import copy

import pytest

from sgme import config
from sgme.data import db as db_mod, memory_dao, session_dao
from sgme.engine import l2_extraction, local_tier
from sgme.engine import refine as refine_mod
from sgme.raw import store

LOCAL_PROVIDER = "local-extract"
LOCAL_MODEL = "sgme-q3s8"
PROMPT_VERSION = "v029"
LOCAL_CHUNK_SIZE = 3000
LOCAL_MAX_TOKENS = 3400


@pytest.fixture
def cfg():
    return config.load_config()


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    rd = tmp_path / "raw"
    rd.mkdir()
    monkeypatch.setattr(config, "RAW_DIR", rd)
    return rd


@pytest.fixture
def mem_conn(tmp_path, cfg):
    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


@pytest.fixture
def session_conn(tmp_path):
    conn = db_mod.connect_session(tmp_path)
    yield conn
    conn.close()


def _setup(raw_dir, session_conn, file_id="f-local", agent_model=None):
    """建一个最小会议文件 + raw_files 行（样板同 tests/test_llm_override_chain.py）。"""
    msgs = [
        {"timestamp": "2026-11-29T10:00:00Z", "role": "user", "content": "我在给 SGME 做本地档"},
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
    if agent_model:
        session_conn.execute(
            "update raw_files set agent_model=? where file_id=?", (agent_model, file_id)
        )
        session_conn.commit()
    return file_id


def _with_override(cfg, provider, model, max_tokens):
    """返回带 refine.llm_override 的配置副本（不污染其他用例）。"""
    clone = copy.deepcopy(cfg)
    clone.setdefault("refine", {})["llm_override"] = {
        "provider": provider, "model": model, "max_tokens": max_tokens,
    }
    return clone


def _enable_local(cfg):
    """返回本地档全开的配置副本（字段显式给全，不依赖机器上的 sgme.yaml）。"""
    clone = copy.deepcopy(cfg)
    clone.setdefault("refine", {})["local_model"] = {
        "enabled": True,
        "provider": LOCAL_PROVIDER,
        "model": LOCAL_MODEL,
        "prompt_version": PROMPT_VERSION,
        "chunk_size": LOCAL_CHUNK_SIZE,
        "max_tokens": LOCAL_MAX_TOKENS,
        "l3": {"enabled": False},
    }
    return clone


def _meta():
    """extract_memories 返回的 prompt_meta 最小形态（调用方按 .get 取键）。"""
    return {
        "stage": "l1_extraction", "version": "v029", "variant": None,
        "chunk_failures": 0, "chunk_total": 1, "l1_truncated_chunks": 0,
    }


def _head(llm_cfg):
    return ((llm_cfg.get("chains", {}).get("refinement") or [{}])[0]).get("provider")


def _patch_extract(monkeypatch, captured, provider="local-extract"):
    def fake_extract(conversations, dimensions, llm_cfg, **kwargs):
        captured["llm_cfg"] = llm_cfg
        captured["kwargs"] = kwargs
        captured["calls"] = captured.get("calls", 0) + 1
        return [], provider, _meta()

    monkeypatch.setattr(refine_mod.l2_extraction, "extract_memories", fake_extract)


# ---------------- 1. 配置关：与改造前一致 ----------------

def test_cloud_tier_keeps_override_chunk_size_and_no_pin(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _with_override(cfg, "deepseek", "deepseek-v4-flash", 8192)
    # 显式关档：不依赖机器上 sgme.yaml 的当前值
    cfg.setdefault("refine", {}).setdefault("local_model", {})["enabled"] = False
    fid = _setup(raw_dir, session_conn, file_id="f-cloud")
    captured: dict = {}
    _patch_extract(monkeypatch, captured, provider="deepseek")

    expected_llm = refine_mod.apply_llm_override(cfg)["llm"]
    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined" and not res.deferred
    # override 生效：收到的 llm 配置就是落盘配置应用 override 后的结果
    assert captured["llm_cfg"] == expected_llm
    assert _head(captured["llm_cfg"]) == "deepseek"
    # 云端档：块长取 l2_extraction.chunk_size，不钉版
    assert captured["kwargs"]["chunk_size"] == cfg["l2_extraction"]["chunk_size"]
    assert captured["kwargs"]["bucket_ctx"].overrides == {}


# ---------------- 2. 本地档：单节点 + 跳过 override/agent_model ----------------

def test_local_tier_bypasses_override_and_agent_model(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    # 模拟生产：override 把主链钉在 agnes；文件还声明了 agent_model
    cfg = _with_override(cfg, "agnes", "agnes-2.5-flash", 8192)
    cfg = _enable_local(cfg)
    fid = _setup(
        raw_dir, session_conn, file_id="f-local",
        agent_model="deepseek/deepseek-v4-flash",
    )
    captured: dict = {}
    _patch_extract(monkeypatch, captured)

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined" and not res.deferred
    chain = captured["llm_cfg"]["chains"]["refinement"]
    # 只含本地单节点，无 agnes、无 agent 节点、无 rule/云端兜底
    assert len(chain) == 1
    assert chain[0]["provider"] == LOCAL_PROVIDER
    assert chain[0]["model"] == LOCAL_MODEL
    assert [n.get("provider") for n in chain] == [LOCAL_PROVIDER]
    # 节点带上 providers 表连接字段 + 本地 max_tokens
    assert chain[0]["base_url"] == "http://127.0.0.1:11434/v1"
    assert chain[0]["max_tokens"] == LOCAL_MAX_TOKENS
    # 块长与钉版提示词来自 local_model 段
    assert captured["kwargs"]["chunk_size"] == LOCAL_CHUNK_SIZE
    assert captured["kwargs"]["bucket_ctx"].overrides == {
        "l1_extraction": PROMPT_VERSION,
    }
    assert captured["kwargs"]["bucket_ctx"].bucket_key == fid


# ---------------- 3. 本地档配置不完整：deferred，不调 LLM ----------------

def test_local_tier_wins_when_cfg_pre_overridden(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    """生产入口（pipeline.refine_one / refine_batch）会先 apply_llm_override，
    refine_file 必须仍能把已钉上云端的链换成本地单节点（否则本地档静默失效）。"""
    cfg = _with_override(cfg, "deepseek", "deepseek-v4-flash", 8192)
    cfg = _enable_local(cfg)
    fid = _setup(raw_dir, session_conn, file_id="f-local-prealigned")
    captured: dict = {}
    _patch_extract(monkeypatch, captured)

    # 模拟 pipeline.refine_one 的入口行为：override 已应用后再进 refine_file
    pre = refine_mod.apply_llm_override(cfg)
    assert _head(pre["llm"]) == "deepseek"
    res = refine_mod.refine_file(fid, mem_conn, session_conn, pre)

    assert res.status == "refined" and not res.deferred
    chain = captured["llm_cfg"]["chains"]["refinement"]
    assert len(chain) == 1 and chain[0]["provider"] == LOCAL_PROVIDER


def test_local_tier_missing_model_defers_without_llm(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _enable_local(cfg)
    cfg["refine"]["local_model"]["model"] = ""
    fid = _setup(raw_dir, session_conn, file_id="f-local-nomodel")

    def must_not_parse(*a, **k):
        raise AssertionError("本地档配置不完整时不应解析 L0")

    monkeypatch.setattr(refine_mod.store, "parse_file", must_not_parse)
    monkeypatch.setattr(
        refine_mod.l2_extraction, "extract_memories",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不得调用 LLM")),
    )

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "deferred" and res.deferred is True
    assert res.error == "local_tier_misconfigured"
    row = session_dao.get_raw_file(session_conn, fid)
    assert row is not None
    assert row["status"] == "new"
    assert int(row.get("fail_count") or 0) == 0
    assert not row.get("last_error")


# ---------------- 4. provider 不在连接表：deferred，异常不穿透 ----------------

def test_local_tier_unknown_provider_defers_without_exception(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _enable_local(cfg)
    cfg["llm"]["providers"] = {}  # 连接表被删空 → build_local_llm_cfg 抛 LocalTierError
    fid = _setup(raw_dir, session_conn, file_id="f-local-noprov")

    called = {"extract": 0}

    def fake_extract(*a, **k):
        called["extract"] += 1
        return [], LOCAL_PROVIDER, _meta()

    monkeypatch.setattr(refine_mod.l2_extraction, "extract_memories", fake_extract)

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "deferred" and res.deferred is True
    assert res.error == "local_tier_misconfigured"
    assert called["extract"] == 0
    row = session_dao.get_raw_file(session_conn, fid)
    assert row is not None
    assert row["status"] == "new" and int(row.get("fail_count") or 0) == 0


# ---------------- 5. 块缓存指纹绑定本地模型 ----------------

def test_local_tier_fingerprint_differs_from_cloud(cfg):
    cfg = _enable_local(cfg)
    lm = cfg["refine"]["local_model"]
    cloud_llm = cfg["llm"]
    local_llm = local_tier.build_local_llm_cfg(cloud_llm, lm)

    cloud_fp = l2_extraction.llm_fingerprint(cloud_llm)
    local_fp = l2_extraction.llm_fingerprint(local_llm)
    assert local_fp != cloud_fp
    # 链头确实是本地档（指纹的 provider/model 分量来自链头）
    head = local_llm["chains"]["refinement"][0]
    assert (head["provider"], head["model"]) == (LOCAL_PROVIDER, LOCAL_MODEL)
    # 同配置指纹稳定；换本地模型 tag 必须换指纹（缓存不得掩盖换模型）
    assert l2_extraction.llm_fingerprint(
        local_tier.build_local_llm_cfg(cloud_llm, lm)
    ) == local_fp
    lm_other = {**lm, "model": "sgme-other"}
    assert l2_extraction.llm_fingerprint(
        local_tier.build_local_llm_cfg(cloud_llm, lm_other)
    ) != local_fp


# ---------------- 6. T-447①：16K ctx 自动压块（端到端接线） ----------------

def test_local_tier_16k_context_fits_chunk_before_extract(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    """provider ctx=16K + 长提示词（v026）+ 8K 块 → refine 必须降块后再调 LLM。"""
    cfg = _enable_local(cfg)
    cfg["llm"]["providers"]["local-extract"]["context_window"] = 16384
    cfg["refine"]["local_model"]["chunk_size"] = 8000
    cfg["refine"]["local_model"]["prompt_version"] = "v026"
    cfg["refine"]["local_model"]["max_tokens"] = 2500
    fid = _setup(raw_dir, session_conn, file_id="f-local-16k")
    captured: dict = {}
    _patch_extract(monkeypatch, captured)

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined" and not res.deferred
    fitted = captured["kwargs"]["chunk_size"]
    # v026 空模板 ≈10.4k token；16K ctx 下 8K 块必须压到 4K 量级（不低于下限）
    assert 3000 <= fitted < 8000
    assert fitted <= 4500
