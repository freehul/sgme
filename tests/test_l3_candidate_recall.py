"""L3 候选召回补强（candidate_recall.vector_neighbors）测试。

背景（ab3 实测，2026-11-30）：
- 旧记忆 ``a2fc9aca`` 只打 ``focus`` 维（「三方共赢商业模式基线：29.9 元/月…」）；
- 新记忆 ``cc8b9f57`` 打 ``goals``/``status`` 维（「分成方案调整：19.9 元/月…」）；
- 两者余弦 **0.8777**（全池 24 条中排名第 2），但维度 OR 召回无交集 → 旧值
  从未进候选池，模型连「可以 update 它」都看不到。

本文件锁定新通道的行为边界：
1. 默认关 = 零回归（不调 embed、候选集与改造前逐条一致）；
2. 开启后只做**加法**：无维度交集但余弦 ≥ min_similarity 的旧记忆补入候选池；
3. TTL 过期 / rejected / 自身 / 低相似度一律不进池；
4. embed 或 vector_search 异常 → fail-open，原维度候选原样保留；
5. 超预算 top-k 截断时向量近邻优先保留；
6. prescreen 已启用时不重复编码（prescreen 自带向量通道）。
"""

from __future__ import annotations

import copy

import pytest

from sgme import config
from sgme.data import db as db_mod, memory_dao
from sgme.data.search import vector as vector_mod
from sgme.engine import l3_adjudicate


@pytest.fixture
def cfg():
    """包内默认配置 + 关掉 prescreen（本文件只测补强通道）。"""
    c = copy.deepcopy(config.load_config())
    c["l3_adjudicate"] = {
        "prescreen": None,
        "candidate_recall": {"vector_neighbors": _vn_cfg(enabled=False)},
    }
    return c


@pytest.fixture
def mem_conn(tmp_path, cfg):
    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


def _vn_cfg(enabled=True, top_n=5, min_similarity=0.70):
    return {"enabled": enabled, "top_n": top_n, "min_similarity": min_similarity}


def _enable(cfg: dict, **kwargs) -> dict:
    cfg["l3_adjudicate"]["candidate_recall"] = {"vector_neighbors": _vn_cfg(**kwargs)}
    return cfg


def _insert_existing(mem_conn, content, dim_ids, priority=60, ttl_days=None,
                     updated_at="2026-01-01T00:00:00Z"):
    return memory_dao.insert_memory(
        mem_conn, content=content,
        memory_type="persona", priority=priority,
        time_velocity="static", ttl_days=ttl_days,
        dimension_ids=dim_ids,
        created_at="2026-01-01T00:00:00Z",
        updated_at=updated_at,
    )


def _new_mem(content="新记忆内容", dims=("goals",), memory_id=None):
    m = {"content": content, "dimension_ids": list(dims),
         "memory_type": "persona", "priority": 80, "time_velocity": "static"}
    if memory_id:
        m["memory_id"] = memory_id
    return m


def _patch_vector(monkeypatch, rows, *, embed_calls=None):
    def fake_embed(text, cfg, client=None):
        if embed_calls is not None:
            embed_calls.append(text)
        return [0.1, 0.2, 0.3]

    monkeypatch.setattr(vector_mod, "embed", fake_embed)
    monkeypatch.setattr(vector_mod, "vector_search", lambda *a, **kw: list(rows))


def _ids(group):
    return [c["memory_id"] for c in group.candidates]


# ---------- 1. 默认关：零回归 ----------

def test_default_config_disables_vector_neighbor_channel():
    vn = config.DEFAULT_L3_ADJUDICATE_CONFIG["candidate_recall"]["vector_neighbors"]
    assert vn["enabled"] is False
    assert vn["top_n"] == 5
    assert vn["min_similarity"] == 0.70
    # 未配置时合并层也必须是关（升级不改变现网行为）
    merged = config._merge_l3_adjudicate_config({})
    assert merged["candidate_recall"]["vector_neighbors"]["enabled"] is False


def test_disabled_channel_does_not_embed_and_keeps_dimension_recall(mem_conn, cfg, monkeypatch):
    old_focus = _insert_existing(mem_conn, "旧商业模式基线（focus 维）", ["focus"])
    same_dim = _insert_existing(mem_conn, "同维度旧记忆", ["goals"])

    def boom(*a, **kw):
        pytest.fail("开关关闭时不得调用 embed")

    monkeypatch.setattr(vector_mod, "embed", boom)
    monkeypatch.setattr(vector_mod, "vector_search", boom)

    groups, _ = l3_adjudicate.build_candidate_groups(
        mem_conn, [_new_mem()], per_memory_budget_tokens=10**7,
        cfg=cfg, prescreen=None,
    )
    ids = _ids(groups[0])
    assert same_dim in ids
    assert old_focus not in ids  # 维度无交集 → 仍按现状不进池


# ---------- 2. 开启后召回「无维度交集但语义近」的旧值 ----------

def test_enabled_channel_recalls_cross_dimension_neighbor(mem_conn, cfg, monkeypatch):
    old_focus = _insert_existing(
        mem_conn, "三方共赢商业模式基线：患者端会员费29.9元/月", ["focus"],
    )
    same_dim = _insert_existing(mem_conn, "同维度旧记忆", ["goals"])
    _enable(cfg)
    _patch_vector(monkeypatch, [
        {"memory_id": old_focus, "content": "三方共赢商业模式基线：患者端会员费29.9元/月",
         "priority": 60, "updated_at": "2026-01-01T00:00:00Z", "score": 0.8777},
    ])
    stats: dict = {}
    groups, _ = l3_adjudicate.build_candidate_groups(
        mem_conn, [_new_mem("三方共赢分成方案调整：患者每月会员费19.9元")],
        per_memory_budget_tokens=10**7, cfg=cfg, prescreen=None, stats=stats,
    )
    ids = _ids(groups[0])
    assert ids[0] == old_focus, "向量近邻必须排在维度候选之前（截断保护）"
    assert same_dim in ids, "补强通道不得替换/丢掉原维度候选"
    assert len(ids) == 2
    vec_cand = groups[0].candidates[0]
    assert vec_cand["_recall_channel"] == l3_adjudicate.VECTOR_NEIGHBOR_CHANNEL
    assert vec_cand["score"] == pytest.approx(0.8777)
    assert vec_cand["tags"] == ["focus"]
    assert stats["vector_neighbor_added"] == 1


def test_min_similarity_filters_low_score(mem_conn, cfg, monkeypatch):
    below = _insert_existing(mem_conn, "相似度不足的旧记忆", ["focus"])
    above = _insert_existing(mem_conn, "相似度达标的旧记忆", ["focus"])
    _enable(cfg, min_similarity=0.70)
    _patch_vector(monkeypatch, [
        {"memory_id": below, "content": "相似度不足的旧记忆", "priority": 60,
         "updated_at": "2026-01-01T00:00:00Z", "score": 0.699},
        {"memory_id": above, "content": "相似度达标的旧记忆", "priority": 60,
         "updated_at": "2026-01-01T00:00:00Z", "score": 0.700},
    ])
    groups, _ = l3_adjudicate.build_candidate_groups(
        mem_conn, [_new_mem()], per_memory_budget_tokens=10**7,
        cfg=cfg, prescreen=None,
    )
    ids = _ids(groups[0])
    assert above in ids
    assert below not in ids


def test_expired_and_self_are_excluded(mem_conn, cfg, monkeypatch):
    expired = _insert_existing(
        mem_conn, "已过 TTL 的旧记忆", ["focus"], ttl_days=1,
        updated_at="2020-01-01T00:00:00Z",
    )
    self_id = _insert_existing(mem_conn, "自身（不应重复进池）", ["focus"])
    _enable(cfg)
    _patch_vector(monkeypatch, [
        {"memory_id": expired, "content": "已过 TTL 的旧记忆", "priority": 60,
         "updated_at": "2020-01-01T00:00:00Z", "score": 0.99},
        {"memory_id": self_id, "content": "自身（不应重复进池）", "priority": 60,
         "updated_at": "2026-01-01T00:00:00Z", "score": 0.99},
    ])
    groups, _ = l3_adjudicate.build_candidate_groups(
        mem_conn, [_new_mem(memory_id=self_id)], per_memory_budget_tokens=10**7,
        cfg=cfg, prescreen=None,
    )
    assert groups[0].candidates == []


# ---------- 3. 失败 fail-open：原候选集原样保留 ----------

def test_embed_unavailable_keeps_dimension_recall(mem_conn, cfg, monkeypatch):
    same_dim = _insert_existing(mem_conn, "同维度旧记忆", ["goals"])
    _enable(cfg)
    monkeypatch.setattr(vector_mod, "embed", lambda *a, **kw: None)
    monkeypatch.setattr(vector_mod, "vector_search", lambda *a, **kw: pytest.fail("不应调用"))

    groups, _ = l3_adjudicate.build_candidate_groups(
        mem_conn, [_new_mem()], per_memory_budget_tokens=10**7,
        cfg=cfg, prescreen=None,
    )
    assert _ids(groups[0]) == [same_dim], "补强失败不得清空维度候选（区别于 prescreen skip_conflict）"


def test_vector_search_exception_keeps_dimension_recall(mem_conn, cfg, monkeypatch):
    same_dim = _insert_existing(mem_conn, "同维度旧记忆", ["goals"])
    _enable(cfg)
    monkeypatch.setattr(vector_mod, "embed", lambda *a, **kw: [0.1, 0.2, 0.3])

    def boom(*a, **kw):
        raise RuntimeError("vector_search 挂了")

    monkeypatch.setattr(vector_mod, "vector_search", boom)
    groups, _ = l3_adjudicate.build_candidate_groups(
        mem_conn, [_new_mem()], per_memory_budget_tokens=10**7,
        cfg=cfg, prescreen=None,
    )
    assert _ids(groups[0]) == [same_dim]


# ---------- 4. 超预算截断：向量近邻优先保留 ----------

def test_truncation_keeps_vector_neighbor(mem_conn, cfg, monkeypatch):
    for i in range(10):
        _insert_existing(mem_conn, f"同维度旧记忆 {i}", ["goals"], priority=90 - i)
    old_focus = _insert_existing(mem_conn, "语义最近但维度不同的旧记忆", ["focus"])
    _enable(cfg)
    _patch_vector(monkeypatch, [
        {"memory_id": old_focus, "content": "语义最近但维度不同的旧记忆", "priority": 10,
         "updated_at": "2026-01-01T00:00:00Z", "score": 0.88},
    ])
    groups, warn = l3_adjudicate.build_candidate_groups(
        mem_conn, [_new_mem()], top_k=3,
        per_memory_budget_tokens=10, cfg=cfg, prescreen=None,
    )
    assert warn is True and groups[0].truncated is True
    assert len(groups[0].candidates) == 3
    assert groups[0].candidates[0]["memory_id"] == old_focus, "截断必须保留语义近邻"


# ---------- 5. prescreen 已开 → 不重复编码 ----------

def test_prescreen_skips_supplementary_vector_channel(mem_conn, cfg, monkeypatch):
    _insert_existing(mem_conn, "同维度旧记忆", ["goals"])
    _enable(cfg)
    embed_calls: list[str] = []
    _patch_vector(monkeypatch, [], embed_calls=embed_calls)
    prescreen = {"enabled": True, "vector_top_k": 5, "dimension_top_n": 5,
                 "fallback": "full_recall"}

    stats: dict = {}
    groups, _ = l3_adjudicate.build_candidate_groups(
        mem_conn, [_new_mem()], per_memory_budget_tokens=10**7,
        cfg=cfg, prescreen=prescreen, stats=stats,
    )
    assert len(embed_calls) == 1, "prescreen 已编码一次，补强通道不得再编码"
    assert stats["vector_neighbor_added"] == 0
    assert all("_recall_channel" not in c for c in groups[0].candidates)


# ---------- 6. 兼容入口 build_candidate_pool 透传 ----------

def test_build_candidate_pool_passes_through_vector_channel(mem_conn, cfg, monkeypatch):
    old_focus = _insert_existing(mem_conn, "旧商业模式基线", ["focus"])
    _enable(cfg)
    _patch_vector(monkeypatch, [
        {"memory_id": old_focus, "content": "旧商业模式基线", "priority": 60,
         "updated_at": "2026-01-01T00:00:00Z", "score": 0.88},
    ])
    pool, _ = l3_adjudicate.build_candidate_pool(
        mem_conn, [_new_mem()], cfg=cfg, prescreen=None,
    )
    assert [c["memory_id"] for c in pool] == [old_focus]


# ---------- 7. 配置合并层校验 ----------

@pytest.mark.parametrize("raw,expected", [
    (1, 1), (50, 50), (0, 5), (51, 5), (True, 5), ("5", 5), (None, 5),
])
def test_config_merge_validates_top_n(raw, expected):
    merged = config._merge_l3_adjudicate_config({
        "candidate_recall": {"vector_neighbors": {"enabled": True, "top_n": raw}},
    })
    assert merged["candidate_recall"]["vector_neighbors"]["top_n"] == expected


@pytest.mark.parametrize("raw,expected", [
    (0.0, 0.0), (0.7, 0.7), (1.0, 1.0), (-0.1, 0.70), (1.1, 0.70),
    (True, 0.70), ("0.8", 0.70), (None, 0.70),
])
def test_config_merge_validates_min_similarity(raw, expected):
    merged = config._merge_l3_adjudicate_config({
        "candidate_recall": {"vector_neighbors": {"enabled": True, "min_similarity": raw}},
    })
    assert merged["candidate_recall"]["vector_neighbors"]["min_similarity"] == expected


def test_config_merge_only_accepts_bool_enabled():
    merged = config._merge_l3_adjudicate_config({
        "candidate_recall": {"vector_neighbors": {"enabled": "true"}},
    })
    assert merged["candidate_recall"]["vector_neighbors"]["enabled"] is False
    merged = config._merge_l3_adjudicate_config({
        "candidate_recall": {"vector_neighbors": {"enabled": True}},
    })
    assert merged["candidate_recall"]["vector_neighbors"]["enabled"] is True


def test_config_update_whitelist_allows_candidate_recall():
    """config_update 写 l3_adjudicate 段时，candidate_recall 不得被白名单静默丢弃。"""
    from sgme import config as sgme_config

    assert "candidate_recall" in sgme_config.SECTION_KEYS["l3_adjudicate"]
    filtered = sgme_config.filter_keys(
        "l3_adjudicate", {"candidate_recall": {"vector_neighbors": {"enabled": True}}},
    )
    assert "candidate_recall" in filtered


def test_runtime_resolver_requires_literal_true():
    """绕过合并层直调时，enabled 只认字面 True；真值字符串不得打开通道。"""
    raw: dict = {"l3_adjudicate": {"candidate_recall": {"vector_neighbors": {"enabled": "true"}}}}
    assert l3_adjudicate._resolve_vector_neighbor_cfg(raw) is None
    raw["l3_adjudicate"]["candidate_recall"]["vector_neighbors"]["enabled"] = True
    assert l3_adjudicate._resolve_vector_neighbor_cfg(raw) == {
        "top_n": 5, "min_similarity": 0.70,
    }
