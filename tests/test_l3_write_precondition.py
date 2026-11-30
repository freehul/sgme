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
                  soft_skip: bool = True, preconditions: bool = True,
                  local_threshold: float | None = None,
                  dimension_escape: float | None = None,
                  merge_per_candidate: bool | None = None) -> dict:
    lm = cfg["refine"]["local_model"]
    lm["enabled"] = True
    lm["provider"] = "local-extract"
    lm["model"] = "sgme-q3s8"
    wp = {"enabled": preconditions, "threshold": threshold}
    if local_threshold is not None:
        wp["local_threshold"] = local_threshold
    if dimension_escape is not None:
        wp["dimension_escape_similarity"] = dimension_escape
    if merge_per_candidate is not None:
        wp["merge_per_candidate"] = merge_per_candidate
    lm["l3"] = {
        "enabled": True,
        "max_write_per_batch": max_writes,
        "soft_skip": soft_skip,
        "write_preconditions": wp,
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


# ---------- 7. local_threshold：未配回落 threshold（2026-11-30，D-95 补丁） ----------

def test_local_threshold_unset_falls_back_to_threshold(mem_conn, cfg, monkeypatch):
    """未配 local_threshold → 沿用 threshold=0.70（现行为，零回归）。

    0.69 的相似度在 0.70 下必须被拒；若误把 0.69 当成生效阈值就会放行归档。
    """
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70)
    old_content = "旧偏好：周报周五交"
    new_content = "新偏好：周报周四交"
    old = _seed(mem_conn, old_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[old_content] = _like(0.69)  # 余弦 0.69 < 0.70

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    settings = l3_adjudicate._local_l3_settings(cfg)
    assert settings["local_threshold"] is None, "未配必须是 None（回落信号）"
    assert settings["threshold"] == 0.70
    assert result.updated == [] and len(result.stored) == 1
    assert result.precondition_denials == {"similarity": 1}
    assert _archive_count(mem_conn) == 0

    # 判定依据落 detail_json：真实余弦可按线上分布回算
    row = mem_conn.execute(
        "SELECT detail_json FROM local_tier_events WHERE kind='precondition_downgraded'"
    ).fetchone()
    assert row is not None
    detail = json.loads(row[0])
    wp = detail["write_precondition"]
    assert wp["threshold"] == 0.7
    assert wp["candidate_id"] == old
    assert abs(wp["similarity"] - 0.69) < 0.002


# ---------- 8. local_threshold：配置生效（低于 threshold 也放行） ----------

def test_local_threshold_config_enables_merge_below_default(mem_conn, cfg, monkeypatch):
    """threshold=0.70 + local_threshold=0.60：0.655 的配对必须放行 update 并归档。

    证明调用处真的用了 local_threshold，而不是继续用 0.70。
    """
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70, local_threshold=0.60)
    old_content = "发布窗口：周五下午"
    new_content = "发布窗口：周五下午四点，需提前一天冻结"
    old = _seed(mem_conn, old_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[old_content] = _like(0.655)  # 0.60 ≤ 0.655 < 0.70

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    settings = l3_adjudicate._local_l3_settings(cfg)
    assert settings["local_threshold"] == 0.60
    assert settings["threshold"] == 0.70
    assert len(result.updated) == 1, "local_threshold=0.60 下 0.655 必须放行"
    assert result.precondition_downgraded == 0
    assert result.archived == [old]
    arch = _archived(mem_conn)
    assert len(arch) == 1 and arch[0]["superseded_by"] == result.updated[0]


def test_local_threshold_config_still_denies_below_it(mem_conn, cfg, monkeypatch):
    """local_threshold=0.60 下 0.55 仍必须拒绝——不能把闸门降成「全放行」。"""
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70, local_threshold=0.60)
    old_content = "旧部署方式：手动脚本"
    new_content = "新部署方式：docker compose"
    old = _seed(mem_conn, old_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[old_content] = _like(0.55)  # < 0.60

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert result.updated == [] and len(result.stored) == 1
    assert result.precondition_denials == {"similarity": 1}
    assert _archive_count(mem_conn) == 0


# ---------- 9. local_threshold：非法值回落 threshold ----------

@pytest.mark.parametrize("bad", [0.20, 0.29, 0.96, 1.5, True, "0.6", [0.6]])
def test_invalid_local_threshold_falls_back_to_threshold(mem_conn, cfg, monkeypatch, caplog, bad):
    """非法 local_threshold 一律回落 threshold=0.70（0.69 仍被拒），且告警可查。"""
    caplog.set_level(logging.WARNING, logger="sgme.engine.l3_adjudicate")
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70, local_threshold=bad)
    old_content = "旧口径：每人 29.9 元"
    new_content = "新口径：每人 19.9 元"
    old = _seed(mem_conn, old_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[old_content] = _like(0.69)

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert l3_adjudicate._local_l3_settings(cfg)["local_threshold"] is None
    assert result.updated == [], f"非法值 {bad!r} 不能生效"
    assert result.precondition_denials == {"similarity": 1}
    assert _archive_count(mem_conn) == 0
    assert "local_threshold" in caplog.text


# ---------- 10. config 合并层：区间校验与默认值 ----------

def test_default_config_declares_local_threshold_none():
    """出厂默认必须是 None（未配语义），否则一升级就改变现网行为。"""
    assert sgme_config.DEFAULT_REFINE_CONFIG["local_model"]["l3"][
        "write_preconditions"
    ]["local_threshold"] is None


@pytest.mark.parametrize("raw,expected", [
    (0.30, 0.30),
    (0.62, 0.62),
    (0.95, 0.95),
    (0.29, None),
    (0.96, None),
    (0.0, None),
    (True, None),
    ("0.62", None),
])
def test_config_merge_validates_local_threshold(raw, expected):
    """0.30–0.95 数值生效；越界/布尔/字符串回落 None（= 未配）。"""
    merged = sgme_config._merge_refine_config({
        "local_model": {"l3": {"write_preconditions": {"local_threshold": raw}}},
    })
    assert merged["local_model"]["l3"]["write_preconditions"]["local_threshold"] == expected


def test_config_merge_absent_local_threshold_stays_none():
    merged = sgme_config._merge_refine_config({"local_model": {}})
    assert merged["local_model"]["l3"]["write_preconditions"]["local_threshold"] is None


# ---------- 11. 候选召回补强与 D-95 维度硬前置是两道独立闸 ----------

def test_vector_neighbor_in_pool_still_denied_by_dimension_gate(mem_conn, cfg, monkeypatch):
    """召回开关只解决「旧值看不到」；跨维度 update 仍须过 D-95 同维度硬前置。

    场景复刻 ab3：旧商业模式条只有 focus 维，新调整条是 goals/status 维，余弦 0.8777。
    开候选召回补强后，旧条必须出现在送给 LLM 的 prompt 里（本测试核心断言）；
    但本地档写前置仍按 D-95 判 dimension 不满足 → 降级 store（不隐式放宽安全闸）。
    """
    _base_cfg(cfg)
    cfg["l3_adjudicate"]["candidate_recall"] = {
        "vector_neighbors": {"enabled": True, "top_n": 5, "min_similarity": 0.70},
    }
    _enable_local(cfg, threshold=0.70)
    old_content = "三方共赢商业模式基线：患者端会员费29.9元/月"
    new_content = "三方共赢分成方案调整：患者每月会员费19.9元"
    old = _seed(mem_conn, old_content, dims=["focus"])
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[old_content] = [1.0, 0.0]  # 余弦 1.0，仅维度不同

    captured: dict = {}

    def fake_call(llm_cfg, prompt, chain_name="refinement", client=None):
        captured["prompt"] = prompt
        return json.dumps([
            {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
             "reason": "模型判更新"},
        ]), "fake-provider", {"prompt_tokens": 10}

    monkeypatch.setattr(l3_adjudicate.llm_chain, "call_with_fallback", fake_call)

    def fake_search(conn, vec, limit=10, **kwargs):
        if limit == 1:  # near_dup 落库守卫 → 无命中
            return []
        return [{"memory_id": old, "content": old_content, "priority": 60,
                 "updated_at": "2026-01-01T00:00:00Z", "score": 0.8777}]

    monkeypatch.setattr(vector_mod, "vector_search", fake_search)

    result = l3_adjudicate.resolve_conflicts(
        [_new(new_content, dims=["goals", "status"])], mem_conn, cfg,
    )

    # ① 召回已生效：旧值进池并真实出现在 LLM prompt 里
    assert "candidate" in captured["prompt"]
    assert old in captured["prompt"] and old_content in captured["prompt"]
    # ② D-95 同维度硬前置仍拒绝跨维度 update → 降级 store（安全闸未被隐式放宽）
    assert result.updated == [] and result.archived == []
    assert len(result.stored) == 1
    assert result.precondition_denials == {"dimension": 1}
    assert "local_precondition:dimension" in result.decisions[0]["reason"]
    assert _archive_count(mem_conn) == 0
    assert memory_dao.get_memory(mem_conn, old) is not None


# ---------- 12. local_threshold 只在本地档生效：云端档零影响 ----------

def test_local_threshold_ignored_when_local_tier_disabled(mem_conn, cfg, monkeypatch):
    """配了 local_threshold=0.30 但本地档未启用 → 云端路径不受任何前置约束。"""
    _base_cfg(cfg)
    lm = cfg["refine"]["local_model"]
    lm["enabled"] = True
    lm["provider"] = "local-extract"
    lm["model"] = "sgme-q3s8"
    lm["l3"] = {
        "enabled": False,  # 本地档 L3 未启用 → 走云端链
        "write_preconditions": {
            "enabled": True, "threshold": 0.70, "local_threshold": 0.30,
        },
    }
    old_content = "旧目标：每周跑步三次"
    new_content = "新目标：每周跑步五次"
    old = _seed(mem_conn, old_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[old_content] = [0.0, 1.0]  # 余弦 0.0，本地档下必拒

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.updated) == 1, "云端档不进写前置分支（D-95 硬口径）"
    assert result.precondition_downgraded == 0
    assert result.archived == [old]
    assert _archive_count(mem_conn) == 1


# ---------- 12. dimension_escape：未配 → 维度不交集仍拒绝（现行为，零回归） ----------

def _dim_mismatch_inputs(mem_conn, new_content: str, cand_content: str, *, new_dims, cand_dims,
                         sim: float):
    """维度不交集配对：向量预筛把候选召回，embedding 精确控制余弦。"""
    old = _seed(mem_conn, cand_content, dims=cand_dims)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[cand_content] = _like(sim)
    return old


def _prescreen_dim_mismatch(monkeypatch, cand_id: str, cand_content: str):
    """候选池只给一条维度不交集的候选（维度 OR 召回不可能命中，必须走向量预筛）。"""
    def fake_search(conn, vec, limit=10, **kwargs):
        if limit == 1:  # near_dup 查询（落库守卫）→ 无命中
            return []
        return [{"memory_id": cand_id, "content": cand_content, "score": 0.99}]

    monkeypatch.setattr(vector_mod, "vector_search", fake_search)


def test_dimension_escape_unset_still_denies_dimension_mismatch(mem_conn, cfg, monkeypatch):
    """未配逃生门 → 维度不交集一律降级 store（相似度再高也不放行）。"""
    _base_cfg(cfg, prescreen={"enabled": True, "vector_top_k": 5, "dimension_top_n": 5,
                              "fallback": "full_recall"})
    _enable_local(cfg, threshold=0.70)  # 不配 dimension_escape_similarity
    cand_content = "家属协同需升级"
    new_content = "家属端升级"
    old = _dim_mismatch_inputs(
        mem_conn, new_content, cand_content,
        new_dims=["goals"], cand_dims=["preferences"], sim=0.99,
    )
    _prescreen_dim_mismatch(monkeypatch, old, cand_content)

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert result.updated == [] and result.archived == []
    assert len(result.stored) == 1
    assert result.precondition_denials == {"dimension": 1}
    assert "local_precondition:dimension" in result.decisions[0]["reason"]
    assert _archive_count(mem_conn) == 0
    assert sorted(_contents(mem_conn)) == sorted([cand_content, new_content])


# ---------- 13. dimension_escape：相似度 ≥ 逃生门 → 维度不交集也放行 update ----------

def test_dimension_escape_allows_update_above_gate(mem_conn, cfg, monkeypatch):
    """逃生门 0.75 + 余弦 0.78 + 维度不交集 → 放行 update 并真实归档。"""
    _base_cfg(cfg, prescreen={"enabled": True, "vector_top_k": 5, "dimension_top_n": 5,
                              "fallback": "full_recall"})
    _enable_local(cfg, threshold=0.70, dimension_escape=0.75)
    cand_content = "家属协同需升级"
    new_content = "家属端升级"
    old = _dim_mismatch_inputs(
        mem_conn, new_content, cand_content,
        new_dims=["goals"], cand_dims=["preferences"], sim=0.78,
    )
    _prescreen_dim_mismatch(monkeypatch, old, cand_content)

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.updated) == 1, "相似度 ≥ 逃生门必须放行维度不交集的 update"
    new_id = result.updated[0]
    assert result.precondition_downgraded == 0
    assert result.archived == [old]
    assert "local_precondition:dimension_escape" in result.decisions[0]["reason"]

    # ---- 判定依据落库（审计面可按线上分布回算） ----
    row = mem_conn.execute(
        "SELECT detail_json FROM local_tier_events WHERE kind='local_decision'"
    ).fetchone()
    assert row is not None, "逃生门放行必须落 local_decision 事件"
    ev = json.loads(row[0])["dimension_escape"]
    assert ev["threshold"] == 0.75
    assert ev["candidates"][0]["candidate_id"] == old
    assert abs(ev["candidates"][0]["similarity"] - 0.78) < 0.002

    # ---- 数据库真实落库结果 ----
    assert _contents(mem_conn) == [new_content]
    arch = _archived(mem_conn)
    assert len(arch) == 1
    assert arch[0]["memory_id"] == old
    assert arch[0]["superseded_by"] == new_id


# ---------- 14. dimension_escape：相似度未达逃生门 → 仍拒绝 ----------

def test_dimension_escape_below_gate_still_denies(mem_conn, cfg, monkeypatch):
    """逃生门 0.75 + 余弦 0.70（≥ 阈值但 < 逃生门）→ 两个门槛未同时满足，仍拒绝。"""
    _base_cfg(cfg, prescreen={"enabled": True, "vector_top_k": 5, "dimension_top_n": 5,
                              "fallback": "full_recall"})
    _enable_local(cfg, threshold=0.70, dimension_escape=0.75)
    cand_content = "家属协同需升级"
    new_content = "家属端升级"
    old = _dim_mismatch_inputs(
        mem_conn, new_content, cand_content,
        new_dims=["goals"], cand_dims=["preferences"], sim=0.70,
    )
    _prescreen_dim_mismatch(monkeypatch, old, cand_content)

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert result.updated == [] and result.archived == []
    assert len(result.stored) == 1
    assert result.precondition_denials == {"dimension": 1}
    assert "local_precondition:dimension" in result.decisions[0]["reason"]
    assert _archive_count(mem_conn) == 0
    assert sorted(_contents(mem_conn)) == sorted([cand_content, new_content])

    # ---- 拒绝依据落 detail_json：真实余弦 0.70 与逃生门 0.75 都可回算 ----
    row = mem_conn.execute(
        "SELECT detail_json FROM local_tier_events WHERE kind='precondition_downgraded'"
    ).fetchone()
    assert row is not None
    wp = json.loads(row[0])["write_precondition"]
    assert wp["dimension_escape_threshold"] == 0.75
    assert abs(wp["similarity"] - 0.70) < 0.002


# ---------- 15. config 合并层：dimension_escape_similarity 默认值与区间校验 ----------

def test_default_config_declares_dimension_escape_none():
    """出厂默认必须是 None（不启用），否则一升级就改变现网行为。"""
    assert sgme_config.DEFAULT_REFINE_CONFIG["local_model"]["l3"][
        "write_preconditions"
    ]["dimension_escape_similarity"] is None


@pytest.mark.parametrize("raw,expected", [
    (0.50, 0.50),
    (0.75, 0.75),
    (0.99, 0.99),
    (0.49, None),
    (1.0, None),
    (0, None),
    (True, None),
    ("0.75", None),
])
def test_config_merge_validates_dimension_escape(raw, expected):
    """0.50–0.99 数值生效；越界/布尔/字符串回落 None（= 不启用逃生门）。"""
    merged = sgme_config._merge_refine_config({
        "local_model": {"l3": {"write_preconditions": {
            "dimension_escape_similarity": raw,
        }}},
    })
    assert merged["local_model"]["l3"]["write_preconditions"][
        "dimension_escape_similarity"
    ] == expected


def test_config_merge_absent_dimension_escape_stays_none():
    merged = sgme_config._merge_refine_config({"local_model": {}})
    assert merged["local_model"]["l3"]["write_preconditions"][
        "dimension_escape_similarity"
    ] is None


# ---------- 16. merge_per_candidate：逐候选裁决（2026-11-30） ----------
# 背景（探针报告，2026-11-30）：真链路 2 次 merge 被「任一候选不过就整条降级」
# 打掉（0.6101 / 0.6278，差 0.022–0.040）。改为逐候选后，只合并过闸候选，
# 未过的保持 active；无任何候选过闸 → 仍降级 store（与现行为一致）。

def test_merge_per_candidate_false_keeps_whole_downgrade(mem_conn, cfg, monkeypatch):
    """显式 false（= 默认口径）→ 任一候选不过仍整条降级，零行为变化。"""
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70, merge_per_candidate=False)
    good_content = "部署方式用 docker compose"
    bad_content = "会议室预订改到三楼"
    new_content = "部署方式用 docker compose，加 healthcheck"
    good = _seed(mem_conn, good_content)
    bad = _seed(mem_conn, bad_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[good_content] = [1.0, 0.0]   # 余弦 1.0
    _EMBED_MAP[bad_content] = _like(0.69)   # 余弦 0.69 < 0.70

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [good, bad], "action": "merge",
         "merged_content": "不该落库的合并行", "reason": "模型判合并"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert result.merged == [] and result.updated == []
    assert len(result.stored) == 1, "开关关闭时任一候选不达标 → 整条降级 store"
    assert result.precondition_downgraded == 1
    assert "local_precondition:similarity" in result.decisions[0]["reason"]
    assert _archive_count(mem_conn) == 0
    assert sorted(_contents(mem_conn)) == sorted([good_content, bad_content, new_content])


def test_merge_per_candidate_true_merges_only_passing_keeps_other_active(mem_conn, cfg, monkeypatch):
    """开关打开 + 两候选一个过闸 → 只合并过闸那个，未过的保持 active。"""
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70, merge_per_candidate=True)
    good_content = "发布窗口：周五下午"
    bad_content = "会议室预订改到三楼"
    new_content = "发布窗口：周五下午四点，需提前一天冻结"
    good = _seed(mem_conn, good_content)
    bad = _seed(mem_conn, bad_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[good_content] = [1.0, 0.0]   # 余弦 1.0 ≥ 0.70
    _EMBED_MAP[bad_content] = _like(0.61)   # 余弦 0.61 < 0.70（探针实测形态）

    merged_content = "发布窗口：周五下午四点，需提前一天冻结（合并）"
    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [good, bad], "action": "merge",
         "merged_content": merged_content, "reason": "模型判合并"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.merged) == 1, "至少一个候选过闸必须放行 merge（不再整条降级）"
    merged_id = result.merged[0]
    assert result.stored == []
    assert result.archived == [good], "只归档过闸候选"
    assert result.precondition_downgraded == 0
    rec = result.decisions[0]
    assert rec["action"] == "merge"
    assert rec["candidate_ids"] == [good], "裁决记录只保留实际合并的候选"
    assert "merge_partial" in rec["reason"]

    # ---- 数据库真实落库结果：merged 行 + 未过闸候选原样 active ----
    assert sorted(_contents(mem_conn)) == sorted([merged_content, bad_content])
    assert merged_content in _contents(mem_conn)
    arch = _archived(mem_conn)
    assert [a["memory_id"] for a in arch] == [good]
    assert arch[0]["superseded_by"] == merged_id
    bad_row = memory_dao.get_memory(mem_conn, bad)
    assert bad_row is not None and bad_row["status"] == "active", "未过闸候选必须保持 active"

    # ---- local_tier_events 留痕：reason 区分 merge_partial ----
    rows = mem_conn.execute(
        "SELECT reason, detail_json FROM local_tier_events WHERE kind='local_decision'"
    ).fetchall()
    partial = [json.loads(r[1]) for r in rows if "merge_partial" in (r[0] or "")]
    assert len(partial) == 1, "部分合并必须在 local_tier_events 留 merge_partial 痕迹"
    pm = partial[0]["partial_merge"]
    assert pm["merged_candidate_ids"] == [good]
    assert pm["skipped_candidate_ids"] == [bad]
    assert set(pm["original_candidate_ids"]) == {good, bad}


def test_merge_per_candidate_true_all_fail_still_downgrades_store(mem_conn, cfg, monkeypatch):
    """开关打开但无任何候选过闸 → 仍降级 store（与现行为一致），零归档。"""
    _base_cfg(cfg)
    _enable_local(cfg, threshold=0.70, merge_per_candidate=True)
    c1_content = "发布窗口：周五下午"
    c2_content = "会议室预订改到三楼"
    new_content = "发布窗口：周五下午四点，需提前一天冻结"
    c1 = _seed(mem_conn, c1_content)
    c2 = _seed(mem_conn, c2_content)
    _EMBED_MAP[new_content] = [1.0, 0.0]
    _EMBED_MAP[c1_content] = _like(0.60)
    _EMBED_MAP[c2_content] = _like(0.62)

    _patch_llm(monkeypatch, json.dumps([
        {"new_memory_index": 0, "candidate_ids": [c1, c2], "action": "merge",
         "merged_content": "不该落库的合并行", "reason": "模型判合并"},
    ]))
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert result.merged == []
    assert len(result.stored) == 1
    assert result.precondition_downgraded == 1
    assert "local_precondition:similarity" in result.decisions[0]["reason"]
    assert _archive_count(mem_conn) == 0
    assert sorted(_contents(mem_conn)) == sorted([c1_content, c2_content, new_content])

    # 降级事件里必须能看出「逐候选判过了、但一个都没过闸」
    row = mem_conn.execute(
        "SELECT detail_json FROM local_tier_events WHERE kind='precondition_downgraded'"
    ).fetchone()
    wp = json.loads(row[0])["write_precondition"]
    per_cand = wp["merge_per_candidate"]
    assert per_cand["passed"] == []
    assert {f["candidate_id"] for f in per_cand["failed"]} == {c1, c2}


def test_default_config_declares_merge_per_candidate_false():
    """出厂默认 false（零行为变化），否则一升级就改变现网合并判定。"""
    assert sgme_config.DEFAULT_REFINE_CONFIG["local_model"]["l3"][
        "write_preconditions"
    ]["merge_per_candidate"] is False


@pytest.mark.parametrize("raw,expected", [
    (True, True),
    (False, False),
    ("true", False),   # 字符串不猜（回 false = 零行为变化）
    (1, False),        # 数字不猜（bool 子类显式排除）
    (None, False),     # 显式 null → 回落默认 false
])
def test_config_merge_validates_merge_per_candidate(raw, expected):
    merged = sgme_config._merge_refine_config({
        "local_model": {"l3": {"write_preconditions": {"merge_per_candidate": raw}}},
    })
    assert merged["local_model"]["l3"]["write_preconditions"]["merge_per_candidate"] is expected


def test_config_merge_absent_merge_per_candidate_stays_false():
    merged = sgme_config._merge_refine_config({"local_model": {}})
    assert merged["local_model"]["l3"]["write_preconditions"]["merge_per_candidate"] is False

