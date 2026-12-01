"""T1（三缺口补齐 2026-11-14）：L1.5 批路径 refine_runs.action_counts 记账。

依据 docs/plans/任务清单-三缺口补齐-20261114.md T1：
- 批路径 ``_finish_run`` 按裁决决策统计各 action 计数（仓库 c6a8c7c 已引入，
  此处回归锁定——生产全 ``{}`` 是 docker cp 快照落后所致，部署由 lead 统一处理）；
- 统计是旁路：异常只记日志，绝不打断裁决主流程；
- 幂等跳过（同 source_ref 同内容已存在）不进批、批路径数不到，单独计
  ``idempotent_skipped``（同 prescreen/empty_pool 的独立 run 范式）。
"""

from __future__ import annotations

import json

import httpx
import pytest

from sgme import config
from sgme.engine import l3_adjudicate
from sgme.data import db as db_mod, memory_dao


@pytest.fixture
def cfg():
    return config.load_config()


@pytest.fixture(autouse=True)
def _vector_enabled(monkeypatch):
    """与 test_l3_adjudicate.py 同款：mock embed，消除隐性网络依赖。"""
    from sgme.data.search import vector as vector_mod

    monkeypatch.setattr(
        vector_mod, "embed", lambda text, cfg, client=None: [1.0, 0.0, 0.0, 0.0]
    )


@pytest.fixture
def mem_conn(tmp_path, cfg):
    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


def _mock_llm_client(decision_body: str) -> httpx.Client:
    def handler(req):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": decision_body}}]
        })
    return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)


def _insert_existing(mem_conn, content, dim_ids):
    return memory_dao.insert_memory(
        mem_conn, content=content,
        memory_type="persona", priority=60, time_velocity="static",
        ttl_days=None, dimension_ids=dim_ids,
        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
    )


def _batch_runs(mem_conn):
    """批路径 run（排除同型独立记录：prescreen_skip / near_dup / empty_pool / idempotent_skip）。"""
    return mem_conn.execute(
        "SELECT run_id, provider, action_counts, status, error FROM refine_runs "
        "WHERE stage='l1_conflict' AND provider NOT IN "
        "('prescreen_skip', 'near_dup', 'empty_pool', 'idempotent_skip', 'no_candidate', "
        "'l3_rules', 'fallback_direct_store')",
    ).fetchall()


# ---------- 批路径 action_counts ----------

def test_batch_action_counts_recorded(mem_conn, cfg):
    """一批两条决策（update + skip）→ 批 run 的 action_counts 含各 action 计数。"""
    cfg["l3_adjudicate"] = {"prescreen": None}
    old_id = _insert_existing(mem_conn, "旧技术栈：Python 3.10", ["skills"])
    new_memories = [
        {"content": "新技术栈：Python 3.11", "dimension_ids": ["skills"],
         "memory_type": "persona", "priority": 80, "time_velocity": "static"},
        {"content": "重复信息：Python 3.10 相关", "dimension_ids": ["skills"],
         "memory_type": "persona", "priority": 80, "time_velocity": "static"},
    ]
    body = json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old_id], "action": "update", "reason": "版本更新"},
        {"new_memory_index": 1, "candidate_ids": [old_id], "action": "skip"},
    ])
    result = l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client(body),
    )
    runs = _batch_runs(mem_conn)
    assert len(runs) == 1, f"应恰好一条批 run，实际 {[dict(r) for r in runs]}"
    assert json.loads(runs[0]["action_counts"]) == {"update": 1, "skip": 1}
    assert runs[0]["status"] == "ok"
    assert len(result.updated) == 1


def test_empty_decisions_records_empty_counts_no_error(mem_conn, cfg):
    """空 decisions（LLM 返回 []）→ 不报错，批 run 记 action_counts={}（落库段默认 store）。"""
    cfg["l3_adjudicate"] = {"prescreen": None}
    _insert_existing(mem_conn, "旧事实甲", ["goals"])
    new_memories = [{"content": "新事实甲", "dimension_ids": ["goals"],
                     "memory_type": "persona", "priority": 50, "time_velocity": "static"}]
    result = l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client("[]"),
    )
    runs = _batch_runs(mem_conn)
    assert len(runs) == 1
    assert json.loads(runs[0]["action_counts"]) == {}
    assert runs[0]["status"] == "ok"
    # 空裁决 → 落库段默认 store（既有行为，回归确认）
    assert len(result.stored) == 1


# ---------- 幂等跳过独立记账 ----------

def test_idempotent_skip_recorded_as_separate_run(mem_conn, cfg):
    """幂等跳过不进批 → 单独一条 provider='idempotent_skip' run，action_counts={'idempotent_skipped': n}。"""
    cfg["l3_adjudicate"] = {"prescreen": None}
    memory_dao.insert_memory(
        mem_conn, content="X 已被 Y 替代",
        memory_type="persona", priority=60, time_velocity="static",
        ttl_days=None, dimension_ids=["goals"],
        sources=[("F:1", "session")],
    )
    new_memories = [{"content": "X 已被 Y 替代", "dimension_ids": ["goals"],
                     "memory_type": "persona", "priority": 50, "time_velocity": "static"}]
    res = l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client("[]"),
        source_ref="F:1",
    )
    assert res.stored == [] and 0 in res.skipped  # 幂等跳过照旧生效
    rows = mem_conn.execute(
        "SELECT provider, memories_count, action_counts, status FROM refine_runs "
        "WHERE stage='l1_conflict' AND provider='idempotent_skip'",
    ).fetchall()
    assert len(rows) == 1, f"应恰好一条幂等跳过 run，实际 {len(rows)}"
    assert rows[0]["memories_count"] == 1
    assert json.loads(rows[0]["action_counts"]) == {"idempotent_skipped": 1}
    assert rows[0]["status"] == "ok"


def test_no_idempotent_run_without_skip(mem_conn, cfg):
    """无幂等跳过 → 不产生 idempotent_skip run（无信号不产噪音，与同型范式一致）。"""
    cfg["l3_adjudicate"] = {"prescreen": None}
    new_memories = [{"content": "全新事实乙", "dimension_ids": ["goals"],
                     "memory_type": "persona", "priority": 50, "time_velocity": "static"}]
    l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client("[]"), source_ref=None,
    )
    rows = mem_conn.execute(
        "SELECT COUNT(*) AS c FROM refine_runs WHERE provider='idempotent_skip'",
    ).fetchone()
    assert rows["c"] == 0


# ---------- 旁路防护 ----------

def test_counts_error_does_not_break_adjudication(mem_conn, cfg, monkeypatch):
    """统计异常（决策项 action 属性炸）只记日志回退空计数，裁决主流程照常完成。"""
    cfg["l3_adjudicate"] = {"prescreen": None}

    class _EvilDecision:
        """首次访问 action（统计时）即炸，之后恢复正常——模拟统计路径被污染，
        同时不污染落库路径（落库读 action 是主流程职责，不属旁路）。"""

        def __init__(self, candidate_ids):
            self.new_memory_index = 0
            self.candidate_ids = candidate_ids
            self.reason = "evil"
            self.relations: list = []
            self._calls = 0

        @property
        def action(self):
            self._calls += 1
            if self._calls == 1:
                raise RuntimeError("evil action")
            return "update"

    old_id = _insert_existing(mem_conn, "旧事实丙", ["goals"])
    evil = _EvilDecision([old_id])
    monkeypatch.setattr(
        l3_adjudicate, "_parse_adjudication_with_repair",
        lambda *a, **kw: [evil],
    )
    new_memories = [{"content": "新事实丙", "dimension_ids": ["goals"],
                     "memory_type": "persona", "priority": 50, "time_velocity": "static"}]
    body = json.dumps([
        {"new_memory_index": 0, "candidate_ids": [old_id], "action": "update", "reason": "更新"},
    ])
    result = l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client(body),
    )
    assert len(result.updated) == 1, f"统计炸了主流程也不能断，实际 result={result}"
    runs = _batch_runs(mem_conn)
    assert len(runs) == 1 and runs[0]["status"] == "ok"
    assert json.loads(runs[0]["action_counts"]) == {}  # 回退空计数，不带毒


# ---------- T-321：无候选默认 store 独立留痕 ----------

def test_no_candidate_store_recorded_as_separate_run(mem_conn, cfg):
    """T-321：混合路径（部分记忆无候选）的无候选 store 必须独立留痕。

    此前该路径 store 在 refine_runs 完全不可见：批 run 的 memories_count 数不到
    （不进批）、``_record_empty_pool_run`` 只覆盖 1.6 全空短路分支——3 文件诊断跑
    「记忆已落库但零裁决记录」的根因（分支未记账，非写入失败）。
    """
    cfg["l3_adjudicate"] = {"prescreen": None}
    _insert_existing(mem_conn, "旧技术栈：Python 3.10", ["skills"])
    new_memories = [
        {   # 有候选：同维度 + 关键词重叠 → 进批送 LLM
            "content": "新技术栈：Python 3.11", "dimension_ids": ["skills"],
            "memory_type": "persona", "priority": 80, "time_velocity": "static",
        },
        {   # 无候选：goals 池为空 → 组级候选为空，不进批，走「无裁决默认 store」
            "content": "今天午餐吃了红烧肉配米饭", "dimension_ids": ["goals"],
            "memory_type": "persona", "priority": 50, "time_velocity": "static",
        },
    ]
    result = l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client("[]"),
    )
    assert len(result.stored) == 2, f"两条都应落库，实际 stored={result.stored}"
    rows = mem_conn.execute(
        "SELECT provider, memories_count, action_counts, status FROM refine_runs "
        "WHERE stage='l1_conflict' AND provider='no_candidate'",
    ).fetchall()
    assert len(rows) == 1, f"应恰好一条 no_candidate run，实际 {[dict(r) for r in rows]}"
    assert rows[0]["memories_count"] == 1
    assert json.loads(rows[0]["action_counts"]) == {"no_candidate_store": 1}
    assert rows[0]["status"] == "ok"


def test_no_candidate_run_absent_when_all_have_candidates(mem_conn, cfg):
    """全部记忆有候选 → 不产生 no_candidate run（无信号不产噪音，与同型范式一致）。"""
    cfg["l3_adjudicate"] = {"prescreen": None}
    _insert_existing(mem_conn, "旧事实丁", ["goals"])
    new_memories = [{"content": "新事实丁", "dimension_ids": ["goals"],
                     "memory_type": "persona", "priority": 50, "time_velocity": "static"}]
    l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client("[]"),
    )
    rows = mem_conn.execute(
        "SELECT run_id FROM refine_runs WHERE stage='l1_conflict' AND provider='no_candidate'",
    ).fetchall()
    assert rows == [], f"无信号不应写 no_candidate run，实际 {rows}"


# ---------- T-321 残余：L1.5 降级直存留痕 ----------

def test_fallback_direct_store_recorded_as_run(mem_conn, cfg):
    """T-321：L1.5 不可用 → 降级直存也必须写 l1_conflict 记账。

    与 3 文件诊断跑后两个文件的表观形态一致：记忆已落库、l1_conflict 零记录
    （有候选 → 需调 LLM；LLM 不可用/裁决异常 → 降级直存）。``_fallback_direct_store``
    此前完全不写 refine_runs，是该缺口唯一残余的零记录写入点。
    """
    from sgme.engine import pipeline
    from sgme.engine.refine import RefineResult

    fr = RefineResult(file_id="f-t321-fb", memories=[
        {"content": "降级直存记忆一", "dimension_ids": ["goals"],
         "memory_type": "persona", "priority": 50, "time_velocity": "static"},
        {"content": "降级直存记忆二", "dimension_ids": ["goals"],
         "memory_type": "persona", "priority": 50, "time_velocity": "static"},
    ])
    stats = pipeline._fallback_direct_store(
        fr, mem_conn, cfg, ["f-t321-fb:1", "f-t321-fb:2"],
    )
    assert stats["stored"] == 2
    rows = mem_conn.execute(
        "SELECT provider, memories_count, action_counts, status, short_circuit_reason "
        "FROM refine_runs WHERE stage='l1_conflict' AND file_id='f-t321-fb'",
    ).fetchall()
    assert len(rows) == 1, f"降级直存应恰好一条 l1_conflict run，实际 {[dict(r) for r in rows]}"
    assert rows[0]["provider"] == "fallback_direct_store"
    assert rows[0]["memories_count"] == 2
    assert json.loads(rows[0]["action_counts"]) == {"fallback_direct_store": 2}
    assert rows[0]["status"] == "ok"
    assert rows[0]["short_circuit_reason"] == "l15_fallback"


def test_fallback_direct_store_ledger_failure_nonblocking(mem_conn, cfg, monkeypatch):
    """记账是旁路：refine_runs 不可写时降级直存照常落库（本函数在 except 分支内被调）。"""
    from sgme.engine import pipeline
    from sgme.engine.refine import RefineResult
    from sgme.data.refine_dao import RefineRunRecorder

    def _boom(*args, **kwargs):
        raise RuntimeError("refine_runs 不可写（测试模拟）")

    monkeypatch.setattr(RefineRunRecorder, "start", staticmethod(_boom))
    fr = RefineResult(file_id="f-t321-fb2", memories=[
        {"content": "降级直存记忆三", "dimension_ids": ["goals"],
         "memory_type": "persona", "priority": 50, "time_velocity": "static"},
    ])
    stats = pipeline._fallback_direct_store(fr, mem_conn, cfg, ["f-t321-fb2:1"])
    assert stats["stored"] == 1, "记账失败不得影响直存结果"
    assert mem_conn.execute(
        "SELECT COUNT(*) FROM memories WHERE content='降级直存记忆三'"
    ).fetchone()[0] == 1
