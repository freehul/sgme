"""L3 本地档写动作硬前置——数据库落库级行为边界（缺口一 / 缺口二）。

背景（验收记录 2026-11-29）：
- `tests/test_l3_local_tier.py` 已覆盖相似度不足 / 维度无交集 / 超单批上限三例，
  但断言偏函数返回值；缺「0.70 全部候选达标 → 真的放行 update/merge 并落库归档」
  的数据库级证据，也从未在真链路触发过 update/merge。
- 真链路暴露：模型给 `action=update` 但 `candidate_ids` 为空 → 前置判 no_candidate
  后降级 store，没有任何按原因的计数与日志（缺口二）。

本文件断言一律打 memories / memory_archive 表，不满足于 result 字段：
1. 全部候选 ≥ 0.70 → 放行 update / merge，旧行真的进 memory_archive 且 superseded_by 指向新行；
2. 任一候选 < 0.70 → 降级 store，memory_archive 零行、旧行原样保留；
3. 维度无交集 → 降级 store（同为落库级断言）；
4. 单批写上限超出 → 超出部分降级 store，归档行与 merged 行一一对应；
5. 空 candidate_ids / 不存在的 candidate_id → 明确降级 store 且计入 no_candidate。
"""

from __future__ import annotations

import copy
import json
import logging
import math

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.data.search import vector as vector_mod
from sgme.engine import l3_adjudicate

#: 测试内可改的 embedding 表（未登记的 content 返回 [1,0] → 与默认向量余弦=1.0）。
_EMBED_MAP: dict[str, list[float]] = {}


@pytest.fixture(autouse=True)
def _mock_embed(monkeypatch):
    """全文件替换 embed：零网络；相似度由 _EMBED_MAP 精确控制。"""
    _EMBED_MAP.clear()

    def fake_embed(text, cfg, client=None):
        return list(_EMBED_MAP.get(text, [1.0, 0.0]))

    monkeypatch.setattr(vector_mod, "embed", fake_embed)


@pytest.fixture
def cfg():
    # deepcopy：避免本文件改 local_model 时污染进程内默认配置对象
    return copy.deepcopy(sgme_config.load_config())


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


def _enable_local(cfg: dict, *, max_writes: int = 3, threshold: float = 0.70,
                  soft_skip: bool = True, preconditions: bool = True) -> dict:
    lm = cfg["refine"]["local_model"]
    lm["enabled"] = True
    lm["provider"] = "local-extract"
    lm["model"] = "sgme-q3s8"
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


def _patch_llm(monkeypatch, body: str):
    calls: list[dict] = []

    def fake_call(llm_cfg, prompt, chain_name="refinement", client=None):
        calls.append(llm_cfg)
        return body, "fake-provider", {"prompt_tokens": 10}

    monkeypatch.setattr(l3_adjudicate.llm_chain, "call_with_fallback", fake_call)
    return calls


def _contents(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT content FROM memories ORDER BY content")]


def _archived(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT memory_id, content, superseded_by FROM memory_archive ORDER BY content"
    ).fetchall()
    return [dict(r) for r in rows if "content" in r.keys()]


def _archive_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM memory_archive").fetchone()[0]


def _like(sim: float) -> list[float]:
    """构造与 [1,0] 余弦为 sim 的二维单位向量（float 精度内）。"""
    return [sim, math.sqrt(max(0.0, 1.0 - sim * sim))]


# ---------- 1. 全部候选 ≥ 0.70 → 放行 update（落库级） ----------

def test_update_all_candidates_pass_precondition_archives_candidate(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70)
    old_content = "部署方式用 docker compose"
    new_content = "部署方式用 docker compose，加 healthcheck"
    old = _seed(mem_conn, old_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[old_content] = [1.0, 0.0]  # 余弦 1.0 ≥ 0.70

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.updated) == 1, "全部候选达标必须放行 update"
    new_id = result.updated[0]
    assert result.stored == [] and result.archived == [old]
    assert result.precondition_downgraded == 0

    # ---- 数据库真实落库结果 ----
    assert _contents(mem_conn) == [new_content], "旧行必须离开 memories，新行必须落库"
    arch = _archived(mem_conn)
    assert len(arch) == 1
    assert arch[0]["memory_id"] == old
    assert arch[0]["content"] == old_content
    assert arch[0]["superseded_by"] == new_id, "归档行 superseded_by 必须指向新记忆"


# ---------- 2. merge：全部候选 ≥ 0.70 → 放行且全部归档 ----------

def test_merge_all_candidates_pass_precondition_archives_every_candidate(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70)
    c1_content = "发布窗口：周五下午"
    c2_content = "发布窗口：周五下午四点"
    new_content = "发布窗口：周五下午四点，需提前一天冻结"
    c1 = _seed(mem_conn, c1_content)
    c2 = _seed(mem_conn, c2_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[c1_content] = [1.0, 0.0]          # 余弦 1.0
    _EMBED_MAP[c2_content] = _like(0.75)          # 余弦 0.75 ≥ 0.70

    merged_content = "发布窗口：周五下午四点，需提前一天冻结（合并）"
    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [c1, c2], "action": "merge",
         "merged_content": merged_content, "reason": "模型判合并"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.merged) == 1, "全部候选达标必须放行 merge"
    merged_id = result.merged[0]
    assert result.stored == [] and sorted(result.archived) == sorted([c1, c2])
    assert result.precondition_downgraded == 0

    # ---- 数据库真实落库结果 ----
    assert _contents(mem_conn) == [merged_content]
    arch = _archived(mem_conn)
    assert {a["memory_id"] for a in arch} == {c1, c2}
    assert all(a["superseded_by"] == merged_id for a in arch)


# ---------- 3. 任一候选 < 0.70 → 整体降级 store（落库级） ----------

def test_any_candidate_below_threshold_downgrades_whole_merge(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70)
    good_content = "部署方式用 docker compose"
    bad_content = "会议室预订改到三楼"
    new_content = "部署方式用 docker compose，加 healthcheck"
    good = _seed(mem_conn, good_content)
    bad = _seed(mem_conn, bad_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[good_content] = [1.0, 0.0]   # 余弦 1.0
    _EMBED_MAP[bad_content] = _like(0.69)   # 余弦 0.69 < 0.70（未达门槛）

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [good, bad], "action": "merge",
         "merged_content": "不该落库的合并行", "reason": "模型判合并"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert result.merged == [] and result.updated == []
    assert len(result.stored) == 1, "任一候选不达标 → 整体降级 store"
    assert result.precondition_downgraded == 1
    rec = result.decisions[0]
    assert rec["action"] == "store"
    assert "local_precondition:similarity" in rec["reason"]

    # ---- 数据库真实落库结果：零归档、两条旧行原样保留 ----
    assert _archive_count(mem_conn) == 0
    assert sorted(_contents(mem_conn)) == sorted([good_content, bad_content, new_content])
    assert "不该落库的合并行" not in _contents(mem_conn)


# ---------- 4. 维度无交集 → 降级 store（落库级） ----------

def test_dimension_mismatch_downgrades_store_without_archive(mem_conn, cfg, monkeypatch):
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
    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert result.updated == [] and result.archived == []
    assert len(result.stored) == 1
    assert result.precondition_downgraded == 1
    assert "local_precondition:dimension" in result.decisions[0]["reason"]

    # ---- 数据库真实落库结果 ----
    assert _archive_count(mem_conn) == 0
    assert sorted(_contents(mem_conn)) == sorted([cand_content, new_content])


# ---------- 5. 单批写上限：放行的才归档，溢出的落 store（落库级） ----------

def test_batch_cap_allows_three_archives_and_stores_overflow(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    _enable_local(cfg, max_writes=3)
    cands = [_seed(mem_conn, f"旧偏好条目 {i}") for i in range(5)]
    news = [_new(f"新偏好条目 {i}") for i in range(5)]
    for i in range(5):
        _EMBED_MAP[f"新偏好条目 {i}"] = [1.0, 0.0]  # 与所有候选余弦 1.0

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": i, "candidate_ids": [cands[i]], "action": "merge",
         "merged_content": f"合并后条目 {i}", "reason": "模型判合并"}
        for i in range(5)
    ]))
    result = l3_adjudicate.resolve_conflicts(news, mem_conn, cfg)

    assert len(result.merged) == 3 and len(result.stored) == 2
    assert len(result.archived) == 3
    assert result.precondition_downgraded == 2

    # ---- 数据库真实落库结果：3 条归档 + 3 条合并行 + 2 条降级 store 行 = 5 行 ----
    assert _archive_count(mem_conn) == 3
    arch = _archived(mem_conn)
    assert {a["memory_id"] for a in arch} == {cands[0], cands[1], cands[2]}
    assert {a["superseded_by"] for a in arch} == set(result.merged)
    # 降级 store 的 2 条不归档候选 → 候选 3/4 仍 active（宁可留重复，不误合）
    assert sorted(_contents(mem_conn)) == sorted(
        [f"合并后条目 {i}" for i in range(3)]
        + [f"旧偏好条目 {i}" for i in (3, 4)]
        + [f"新偏好条目 {i}" for i in (3, 4)]
    )


# ---------- 6. 缺口二：action=update 但 candidate_ids 为空 → 明确降 store + 计数 ----------

def test_update_with_empty_candidate_ids_downgrades_and_counts(mem_conn, cfg, monkeypatch, caplog):
    """真链路实测形态：模型给 update 但没给候选 → 必须明确降 store，且按原因计数 + 可查日志。"""
    caplog.set_level(logging.INFO, logger="sgme.engine.l3_adjudicate")
    _base_cfg(cfg)
    _enable_local(cfg)
    old_content = "旧目标：每周跑步三次"
    new_content = "新目标：每周跑步五次"
    old = _seed(mem_conn, old_content)

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [], "action": "update",
         "reason": "模型判更新但没给候选"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    # ① 明确降级为 store
    assert result.updated == [] and result.archived == []
    assert len(result.stored) == 1
    assert result.decisions[0]["action"] == "store"
    assert "local_precondition:no_candidate" in result.decisions[0]["reason"]
    # ② 决策计数按原因留痕（进程内 + 持久化 refine_run）
    assert result.precondition_downgraded == 1
    assert result.precondition_denials == {"no_candidate": 1}
    row = mem_conn.execute(
        "SELECT action_counts FROM refine_runs WHERE provider='local_precondition'"
    ).fetchone()
    assert row is not None, "no_candidate 降级必须写独立 refine_run（此后可按原因回算）"
    assert json.loads(row[0]).get("local_precondition_no_candidate") == 1
    # ③ 日志可定位（真链路排障不再「无声」）
    assert "no_candidate" in caplog.text

    # 数据库真实落库结果：旧行原样保留、零归档、新行落库
    assert _archive_count(mem_conn) == 0
    assert sorted(_contents(mem_conn)) == sorted([old_content, new_content])
    assert memory_dao.get_memory(mem_conn, old) is not None


def test_update_with_unknown_candidate_id_downgrades_and_counts(mem_conn, cfg, monkeypatch):
    """候选 id 不存在（解析残留 / 模型臆造）→ 同 no_candidate 处置，不得抛异常、不得误归档。"""
    _base_cfg(cfg)
    _enable_local(cfg)
    old_content = "旧目标：每周跑步三次"
    new_content = "新目标：每周跑步五次"
    _seed(mem_conn, old_content)
    ghost = "deadbeefdeadbeefdeadbeefdeadbeef"

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [ghost], "action": "update",
         "reason": "模型给了一个不存在的候选"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert result.updated == [] and result.archived == []
    assert len(result.stored) == 1
    assert result.precondition_downgraded == 1
    assert result.precondition_denials == {"no_candidate": 1}
    assert "local_precondition:no_candidate" in result.decisions[0]["reason"]
    assert _archive_count(mem_conn) == 0
    assert sorted(_contents(mem_conn)) == sorted([old_content, new_content])
