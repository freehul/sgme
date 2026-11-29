"""L3 裁决本地档（口径 P1：内容零出本机）+ 三条护栏（2026-11-29）。

护栏设计动机（实测本地 4B 裁决）：merge 100% / update 80% / 过度合并 21%。
不可逆归档动作用三道硬前置压住，skip 改软跳过（needs_review=1 延迟入库）。

本文件覆盖：
1. 配置关 → 原路径（云端 configure 原样传给 call_with_fallback）
2. 本地档开 → refinement 链只有本地单节点（无任何云端节点），且不改 cfg 原对象
3. 本地判 update 但相似度 < 阈值 → 实落 store（decisions.reason 含 local_precondition）
4. 维度无交集 → 同样降级 store
5. 单批 merge 超上限 → 超出部分降级 store
6. 本地判 skip 且 soft_skip → 写 memories + needs_review=1；soft_skip=false → 不写库
7. 本地解析失败两次 → 全部保守 store，且只调本地链（不回落云端）
"""

from __future__ import annotations

import json

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.data.search import vector as vector_mod
from sgme.engine import l3_adjudicate

#: 测试内可改的 embedding 表（未登记的 content 返回 [1,0] → 与同样默认的向量余弦=1.0）。
#: 用例按 content 精确登记，避免「相似度」用例互相污染。
_EMBED_MAP: dict[str, list[float]] = {}


@pytest.fixture(autouse=True)
def _mock_embed(monkeypatch):
    """全文件替换 embed：零网络；默认向量 [1,0]（相似度由 _EMBED_MAP 精确控制）。"""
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


# ---------- 夹具 ----------

def _base_cfg(cfg: dict, *, prescreen: dict | None = None) -> dict:
    """关掉向量预筛（候选池走维度 OR，排除无关链路干扰）。"""
    cfg["l3_adjudicate"] = {"prescreen": prescreen}
    return cfg


def _enable_local(cfg: dict, *, model: str = "sgme-q3s8", max_writes: int = 3,
                  threshold: float = 0.70, soft_skip: bool = True,
                  preconditions: bool = True) -> dict:
    """打开本地 L3 档（provider=local-extract 在 providers.yaml 已定义连接）。"""
    lm = cfg["refine"]["local_model"]
    lm["enabled"] = True
    lm["provider"] = "local-extract"
    lm["model"] = model
    lm["l3"] = {
        "enabled": True,
        "max_write_per_batch": max_writes,
        "soft_skip": soft_skip,
        "write_preconditions": {"enabled": preconditions, "threshold": threshold},
    }
    return cfg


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


def _new(content: str, dims: list[str] | None = None) -> dict:
    return {
        "content": content,
        "dimension_ids": dims or ["goals"],
        "memory_type": "persona",
        "priority": 80,
        "time_velocity": "static",
    }


def _patch_llm(monkeypatch, body: str | None = None):
    """替换 llm_chain.call_with_fallback，记录每次收到的 llm_cfg。

    body=None → 按批内新记忆数生成全 store 裁决；否则返回固定 body。
    """
    calls: list[dict] = []

    def fake_call(llm_cfg, prompt, chain_name="refinement", client=None):
        calls.append(llm_cfg)
        if body is not None:
            text = body
        else:
            n = prompt.count("[新记忆#")
            text = json.dumps([
                {"new_memory_index": i, "candidate_ids": [], "action": "store"}
                for i in range(n)
            ])
        return text, "fake-provider", {"prompt_tokens": 10}

    monkeypatch.setattr(l3_adjudicate.llm_chain, "call_with_fallback", fake_call)
    return calls


def _mem_count(conn, content: str | None = None) -> int:
    if content is None:
        return conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    return conn.execute(
        "SELECT COUNT(*) FROM memories WHERE content=?", (content,)
    ).fetchone()[0]


def _archive_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM memory_archive").fetchone()[0]


def _needs_review(conn, content: str):
    return conn.execute(
        "SELECT needs_review FROM memories WHERE content=?", (content,)
    ).fetchone()


# ---------- 1. 配置关：原路径不变 ----------

def test_local_off_keeps_cloud_chain(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    old = _seed(mem_conn, "旧部署方式：docker compose")
    calls = _patch_llm(monkeypatch)

    result = l3_adjudicate.resolve_conflicts(
        [_new("新部署方式：systemd")], mem_conn, cfg,
    )

    assert len(calls) == 1, "无本地档时应走原路径调一次 LLM"
    assert calls[0] is cfg["llm"], "关闭本地档时必须原样传 cfg['llm']（对象都不换）"
    assert calls[0]["chains"]["refinement"][0]["provider"] == \
        cfg["llm"]["chains"]["refinement"][0]["provider"]
    assert result.error is None
    assert len(result.stored) == 1
    assert result.local_decisions == 0
    # 候选未被动过
    assert memory_dao.get_memory(mem_conn, old) is not None


# ---------- 2. 本地档开：只换 refinement 链为本地单节点 ----------

def test_local_on_uses_single_local_node(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _enable_local(cfg)
    _seed(mem_conn, "旧部署方式：docker compose")
    cloud_head_before = cfg["llm"]["chains"]["refinement"][0]["provider"]
    cloud_chain_len_before = len(cfg["llm"]["chains"]["refinement"])
    calls = _patch_llm(monkeypatch)

    result = l3_adjudicate.resolve_conflicts(
        [_new("新部署方式：systemd")], mem_conn, cfg,
    )

    assert len(calls) == 1
    chain = calls[0]["chains"]["refinement"]
    assert len(chain) == 1, "本地档 refinement 链必须只有一个节点（不追加云端兜底）"
    assert chain[0]["provider"] == "local-extract"
    assert chain[0]["model"] == "sgme-q3s8"
    cloud_names = {"agnes", "zhipu", "siliconflow", "rule"}
    assert cloud_names.isdisjoint({n.get("provider") for n in chain}), \
        f"本地链出现云端节点: {chain}"
    # cfg 原对象不被改（answer/care 等其余链路仍走原云端链）
    assert cfg["llm"]["chains"]["refinement"][0]["provider"] == cloud_head_before
    assert len(cfg["llm"]["chains"]["refinement"]) == cloud_chain_len_before
    assert result.error is None
    assert result.local_decisions == 1
    assert len(result.stored) == 1


# ---------- 3. update 但相似度 < 阈值 → 降级 store ----------

def test_update_low_similarity_downgraded_to_store(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70)
    old_content = "发布窗口固定在周五下午"
    new_content = "会议室预订改到三楼"
    old = _seed(mem_conn, old_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[old_content] = [0.0, 1.0]  # 余弦 0 << 0.70

    body = json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ])
    _patch_llm(monkeypatch, body)

    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.stored) == 1, "相似度不足必须降级 store"
    assert result.updated == []
    assert result.archived == []
    assert _mem_count(mem_conn) == 2
    assert _archive_count(mem_conn) == 0
    assert result.precondition_downgraded == 1
    rec = result.decisions[0]
    assert rec["action"] == "store"
    assert "local_precondition" in rec["reason"]
    assert "similarity" in rec["reason"]


# ---------- 4. 维度无交集 → 降级 store ----------

def test_dimension_mismatch_downgraded_to_store(mem_conn, cfg, monkeypatch):
    # 用向量预筛把「不同维度」的候选送进候选池（维度 OR 天然召回不到它）
    prescreen = {"enabled": True, "vector_top_k": 5, "dimension_top_n": 5,
                 "fallback": "full_recall"}
    _base_cfg(cfg, prescreen=prescreen)
    _enable_local(cfg)
    cand_content = "另一件事：喜欢深色主题"
    new_content = "目标：今年读 30 本书"
    old = _seed(mem_conn, cand_content, dims=["preferences"])

    def fake_search(conn, vec, limit=10, **kwargs):
        if limit == 1:  # near_dup 查询（落库守卫）→ 无命中
            return []
        return [{"memory_id": old, "content": cand_content, "score": 0.99}]

    monkeypatch.setattr(vector_mod, "vector_search", fake_search)
    body = json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ])
    _patch_llm(monkeypatch, body)

    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert result.updated == []
    assert result.archived == []
    assert len(result.stored) == 1
    assert _mem_count(mem_conn) == 2
    assert _archive_count(mem_conn) == 0
    assert result.precondition_downgraded == 1
    assert "local_precondition:dimension" in result.decisions[0]["reason"]


# ---------- 5. 单批写动作超上限 → 超出部分降级 store ----------

def test_batch_write_cap_downgrades_overflow(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _enable_local(cfg, max_writes=3)
    cands = [_seed(mem_conn, f"旧偏好条目 {i}") for i in range(5)]
    news = [_new(f"新偏好条目 {i}") for i in range(5)]
    body = json.dumps([
        {"new_memory_index": i, "candidate_ids": [cands[i]], "action": "merge",
         "merged_content": f"合并后条目 {i}", "reason": "模型判合并"}
        for i in range(5)
    ])
    _patch_llm(monkeypatch, body)

    result = l3_adjudicate.resolve_conflicts(news, mem_conn, cfg)

    assert len(result.merged) == 3, f"单批最多放行 3 条写动作，实际 {len(result.merged)}"
    assert len(result.stored) == 2, "超出上限的 2 条应降级 store"
    assert len(result.archived) == 3
    assert _archive_count(mem_conn) == 3
    assert result.precondition_downgraded == 2
    actions = [d["action"] for d in result.decisions]
    assert actions == ["merge", "merge", "merge", "store", "store"]
    assert all("local_precondition:batch_cap" in d["reason"]
               for d in result.decisions if d["action"] == "store")


# ---------- 6. skip 软跳过 ----------

@pytest.mark.parametrize("soft_skip,expect_stored", [(True, 1), (False, 0)])
def test_soft_skip_writes_needs_review(mem_conn, cfg, monkeypatch, soft_skip, expect_stored):
    _base_cfg(cfg)
    _enable_local(cfg, soft_skip=soft_skip)
    new_content = "用户说他明天可能想去看电影"
    old = _seed(mem_conn, "用户喜欢科幻电影")
    body = json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "skip",
         "reason": "模型判无变化"},
    ])
    _patch_llm(monkeypatch, body)

    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    row = _needs_review(mem_conn, new_content)
    if soft_skip:
        assert row is not None, "soft_skip=true 时 skip 不得丢弃"
        assert row["needs_review"] == 1
        assert result.soft_skipped == 1
        assert result.skipped == []
        assert result.stored == []
        assert result.decisions[0]["action"] == "store"
        assert "local_soft_skip" in result.decisions[0]["reason"]
    else:
        assert row is None, "soft_skip=false 时维持现状：skip 不落库"
        assert result.soft_skipped == 0
        assert result.skipped == [0]
    assert _mem_count(mem_conn) == 1 + expect_stored


# ---------- 7. 本地解析失败两次 → 全部保守 store（不回落云端） ----------

def test_local_parse_failure_twice_conservative_store(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _enable_local(cfg)
    _seed(mem_conn, "旧事实：通勤 40 分钟")
    calls = _patch_llm(monkeypatch, body="这不是 JSON 数组")

    result = l3_adjudicate.resolve_conflicts(
        [_new("新事实：通勤 25 分钟")], mem_conn, cfg,
    )

    assert len(calls) == 2, "解析失败应原地重试一次（共 2 次），且不额外调云端"
    assert all(
        [n.get("provider") for n in c["chains"]["refinement"]] == ["local-extract"]
        for c in calls
    ), "重试也必须走本地单节点链"
    assert result.stored and len(result.stored) == 1
    assert result.updated == [] and result.merged == []
    assert result.decisions[0]["action"] == "store"
    assert "解析失败默认 store" in result.decisions[0]["reason"]


# ---------- 补充：本地不可达 → result.error + 告警，绝不回落云端 ----------

def test_local_unavailable_no_cloud_fallback(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _enable_local(cfg)
    _seed(mem_conn, "旧事实：旧内容")
    calls: list[dict] = []

    def fake_call(llm_cfg, prompt, chain_name="refinement", client=None):
        calls.append(llm_cfg)
        raise l3_adjudicate.llm_provider.LLMUnavailable("ollama 不可达")

    monkeypatch.setattr(l3_adjudicate.llm_chain, "call_with_fallback", fake_call)

    result = l3_adjudicate.resolve_conflicts([_new("新事实：新内容")], mem_conn, cfg)

    assert len(calls) == 1, "本地失败不得再尝试第二个（云端）节点"
    assert [n.get("provider") for n in calls[0]["chains"]["refinement"]] == ["local-extract"]
    assert result.error
    assert result.anomaly_warn is True
    assert result.stored == []
    assert _mem_count(mem_conn) == 1, "本层不落库，交 pipeline 降级直存"


# ---------- 补充：配置不完整不静默（不调 LLM、不回云端） ----------

def test_local_incomplete_config_returns_error_without_llm(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _enable_local(cfg, model="")  # 点名本地档但 model 空
    calls = _patch_llm(monkeypatch)

    result = l3_adjudicate.resolve_conflicts(
        [_new("任意内容")], mem_conn, cfg,
    )

    assert calls == [], "配置不完整时不得调用任何 LLM（含云端）"
    assert result.error and "local_tier_unavailable" in result.error
    assert result.anomaly_warn is True
    assert _mem_count(mem_conn) == 0, "落库交 pipeline 的 _fallback_direct_store，本层不写"


# ---------- 补充：云端档不受写前置影响（一字不改） ----------

def test_cloud_update_unaffected_by_preconditions(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)  # 本地档保持默认关
    old_content = "发布窗口固定在周五下午"
    new_content = "会议室预订改到三楼"
    old = _seed(mem_conn, old_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[old_content] = [0.0, 1.0]  # 余弦 0，但云端档不该看这个
    body = json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "云端判更新"},
    ])
    _patch_llm(monkeypatch, body)

    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.updated) == 1, "云端档 update 必须保持原行为"
    assert result.archived == [old]
    assert result.precondition_downgraded == 0
    assert "local_precondition" not in result.decisions[0]["reason"]
    assert _archive_count(mem_conn) == 1


# ---------- 补充：本地档相似度达标 → update 正常放行 ----------

def test_local_update_allowed_when_similarity_high(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70)
    old_content = "部署方式用 docker compose"
    new_content = "部署方式用 docker compose，加 healthcheck"
    old = _seed(mem_conn, old_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[old_content] = [1.0, 0.0]  # 余弦 1.0 ≥ 0.70
    body = json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ])
    _patch_llm(monkeypatch, body)

    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.updated) == 1
    assert result.archived == [old]
    assert result.precondition_downgraded == 0
    assert _archive_count(mem_conn) == 1
