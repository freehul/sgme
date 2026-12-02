"""D21-21 / D21-22：L3 六动作中的 CONFIRM 与 PENDING_EVIDENCE。

设计口径（总纲 §10.3 六动作 / §10.4）：
- `CONFIRM`：同一 scope 内同一事实再次出现 → 不新增；`certainty` 升级、
  `evidence_count+1`、`updated_at` 续期。且 **CONFIRM 必须先于近重复判定**
  （V2.2 §十一 删除清单 #5：`≥0.92` 先于 CONFIRM 的顺序改为先 CONFIRM 再近重复）。
- `PENDING_EVIDENCE`：证据不足或冲突无法消解 → 保留候选、不进注入、等证据；
  落在记忆侧候审队列（`needs_review=1`），不得自动升格为已确认。

测试策略：真实 memory.db schema + MockTransport 假 LLM；向量链路全部 monkeypatch，
零网络。
"""

from __future__ import annotations

import json

import httpx
import pytest

from sgme import config
from sgme.data import db as db_mod, memory_dao, near_dup_dao
from sgme.data.search import vector as vector_mod
from sgme.engine import l3_adjudicate


@pytest.fixture
def cfg():
    """隔离配置：关预筛（零 embed 依赖），显式打开 near_dup 便于验证顺序。"""
    c = config.load_config()
    c["l3_adjudicate"] = dict(c.get("l3_adjudicate") or {})
    c["l3_adjudicate"]["prescreen"] = None
    c["l3_adjudicate"]["near_dup"] = {
        "enabled": True, "threshold": 0.92, "gray_zone": 0.85, "auto_discard": True,
    }
    return c


@pytest.fixture
def mem_conn(tmp_path, cfg):
    conn = db_mod.connect_memory(tmp_path / "data")
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


def _new_mem(content: str, dims: tuple[str, ...] = ("goals",)) -> dict:
    return {
        "content": content,
        "dimension_ids": list(dims),
        "memory_type": "persona",
        "priority": 50,
        "time_velocity": "dynamic",
        "source_message_ids": [],
        "supersedes": [],
    }


def _seed(
    conn,
    content: str,
    *,
    dims: tuple[str, ...] = ("goals",),
    certainty: str = "tentative",
    evidence_count: int = 0,
    updated_at: str = "2026-01-01T00:00:00Z",
) -> str:
    """插入一条既有记忆（默认旧 certainty / 零证据 / 旧 updated_at）。"""
    return memory_dao.insert_memory(
        conn,
        content=content,
        memory_type="persona",
        priority=60,
        time_velocity="dynamic",
        ttl_days=None,
        dimension_ids=list(dims),
        updated_at=updated_at,
        extra={
            "certainty": certainty,
            "evidence_count": evidence_count,
            "type_axis": "semantic",
            "scope": "user",
        },
    )


def _client(decisions: list[dict]) -> httpx.Client:
    body = json.dumps(decisions)

    def handler(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": body}}]})

    return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)


def _count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]


# ---------- 解析层：六动作取值 ----------

def test_parse_accepts_confirm_and_pending_evidence():
    """动作枚举必须收 confirm / pending_evidence，不能静默降成 store。"""
    text = json.dumps([
        {"new_memory_index": 0, "candidate_ids": ["m1"], "action": "confirm",
         "reason": "同一事实再次出现"},
        {"new_memory_index": 1, "candidate_ids": ["m2"], "action": "pending_evidence",
         "reason": "证据冲突无法消解"},
    ])
    ds = l3_adjudicate.parse_adjudication_output(text)
    assert [d.action for d in ds] == ["confirm", "pending_evidence"]


# ---------- CONFIRM：不新增、升级、证据+1、续期 ----------

def test_confirm_upgrades_without_new_row(mem_conn, cfg):
    old = _seed(mem_conn, "用户的目标是年底完成 SGME 2.1")
    before = _count(mem_conn)
    client = _client([{
        "new_memory_index": 0, "candidate_ids": [old], "action": "confirm",
        "reason": "同一目标再次陈述",
    }])

    res = l3_adjudicate.resolve_conflicts(
        [_new_mem("用户的目标是年底完成 SGME 2.1")], mem_conn, cfg,
        client=client, source_ref="F:confirm:1",
    )

    assert res.confirmed == [old]
    assert res.stored == [] and res.updated == [] and res.merged == []
    assert res.skipped == [], "CONFIRM 不是丢弃"
    assert _count(mem_conn) == before, "CONFIRM 不得新增记忆行"

    row = memory_dao.get_memory(mem_conn, old)
    assert row is not None
    assert row["certainty"] == "confirmed", "CONFIRM 必须把 certainty 升级为 confirmed"
    assert row["evidence_count"] == 1, "CONFIRM 必须累加 evidence_count"
    assert row["updated_at"] > "2026-01-01T00:00:00Z", "CONFIRM 必须续期 updated_at"
    assert "F:confirm:1" in [s["source_ref"] for s in row["sources"]], (
        "再次陈述的来源应进入 memory_sources，proof_count 才有证据真源"
    )
    # 逐条决策留痕：动作必须是 confirm（不是被落库阶段改写的 store）
    assert res.decisions[0]["action"] == "confirm"
    assert res.decisions[0]["candidate_ids"] == [old]


def test_confirm_never_downgrades_already_confirmed(mem_conn, cfg):
    old = _seed(mem_conn, "用户偏好全程中文沟通", certainty="confirmed", evidence_count=3)
    client = _client([{
        "new_memory_index": 0, "candidate_ids": [old], "action": "confirm",
    }])

    res = l3_adjudicate.resolve_conflicts(
        [_new_mem("用户偏好全程中文沟通")], mem_conn, cfg, client=client,
    )

    row = memory_dao.get_memory(mem_conn, old)
    assert res.confirmed == [old]
    assert row["certainty"] == "confirmed", "CONFIRM 只升不降"
    assert row["evidence_count"] == 4, "已确认记忆再次被确认仍要累计证据"


# ---------- 顺序：CONFIRM 先于近重复判定 ----------

def test_exact_duplicate_confirms_before_near_dup(mem_conn, cfg, monkeypatch):
    """全池同内容 = 同一事实再次出现 → CONFIRM；不得再走 0.92 近重复隔离。"""
    content = "用户的 NAS 每天凌晨 3 点自动备份"
    old = _seed(mem_conn, content)
    before = _count(mem_conn)
    # 近重复链一旦被调用就判失败——证明 CONFIRM 在它之前短路
    monkeypatch.setattr(
        vector_mod, "vector_search",
        lambda *a, **kw: pytest.fail("CONFIRM 命中后不应再执行近重复向量检索"),
    )
    monkeypatch.setattr(
        vector_mod, "embed",
        lambda *a, **kw: pytest.fail("CONFIRM 命中后不应再 embed"),
    )

    res = l3_adjudicate.resolve_conflicts(
        [_new_mem(content)], mem_conn, cfg, client=_client([]),
        source_ref="F:confirm:2",
    )

    assert res.confirmed == [old]
    assert res.skipped == [] and res.stored == []
    assert res.near_dup_quarantined == 0
    assert near_dup_dao.list_items(mem_conn) == []
    assert _count(mem_conn) == before
    assert memory_dao.get_memory(mem_conn, old)["evidence_count"] == 1


def test_llm_confirm_bypasses_near_dup_hit(mem_conn, cfg, monkeypatch):
    """模型判 CONFIRM 时，即使向量相似度 ≥0.92 也不得进隔离表。"""
    old = _seed(mem_conn, "用户下周要去成都出差")
    monkeypatch.setattr(vector_mod, "embed", lambda *a, **kw: [0.1, 0.2, 0.3])
    monkeypatch.setattr(
        vector_mod, "vector_search",
        lambda *a, **kw: pytest.fail("CONFIRM 动作不应触发近重复判定"),
    )
    client = _client([{
        "new_memory_index": 0, "candidate_ids": [old], "action": "confirm",
        "reason": "同一行程再次确认",
    }])

    res = l3_adjudicate.resolve_conflicts(
        [_new_mem("用户下周要去成都出差")], mem_conn, cfg, client=client,
        source_ref="F:confirm:3",
    )

    assert res.confirmed == [old]
    assert res.near_dup_quarantined == 0
    assert near_dup_dao.list_items(mem_conn) == []


def test_confirm_with_missing_candidate_falls_back_to_store(mem_conn, cfg):
    """模型给了不存在的候选 id：不许丢数据，退化为正常 store。"""
    cfg["l3_adjudicate"]["near_dup"]["enabled"] = False
    client = _client([{
        "new_memory_index": 0, "candidate_ids": ["not-exist"], "action": "confirm",
    }])

    res = l3_adjudicate.resolve_conflicts(
        [_new_mem("用户喜欢喝不加糖的茶")], mem_conn, cfg, client=client,
    )

    assert res.confirmed == []
    assert len(res.stored) == 1
    assert _count(mem_conn) == 1


# ---------- PENDING_EVIDENCE：保留候选、不进注入 ----------

def test_pending_evidence_stores_in_review_queue(mem_conn, cfg):
    old = _seed(mem_conn, "用户说项目截止日期是 12 月 15 日")
    client = _client([{
        "new_memory_index": 0, "candidate_ids": [old], "action": "pending_evidence",
        "reason": "另一条消息说是 12 月 20 日，冲突未决",
    }])

    res = l3_adjudicate.resolve_conflicts(
        [_new_mem("用户说项目截止日期是 12 月 20 日")], mem_conn, cfg,
        client=client, source_ref="F:pending:1",
    )

    assert len(res.pending_evidence) == 1
    new_id = res.pending_evidence[0]
    assert res.stored == [], "PENDING_EVIDENCE 不进生效记忆池"
    row = memory_dao.get_memory(mem_conn, new_id)
    assert row is not None and row["needs_review"] == 1, "必须落记忆侧候审队列"
    assert "PENDING_EVIDENCE" in (row["notes"] or "")
    assert row["certainty"] != "confirmed", "待补证不得自动标为已确认"
    # 只有既有行 + 待审行，不产生第三条
    assert _count(mem_conn) == 2


def test_pending_evidence_exact_duplicate_confirms_first(mem_conn, cfg):
    """即使模型判 pending_evidence，全池同内容仍是确认而非重复落库。"""
    content = "用户每天通勤 45 分钟"
    old = _seed(mem_conn, content)
    before = _count(mem_conn)
    client = _client([{
        "new_memory_index": 0, "candidate_ids": [old], "action": "pending_evidence",
    }])

    res = l3_adjudicate.resolve_conflicts(
        [_new_mem(content)], mem_conn, cfg, client=client, source_ref="F:pending:2",
    )

    assert res.confirmed == [old]
    assert res.pending_evidence == []
    assert _count(mem_conn) == before
    assert memory_dao.get_memory(mem_conn, old)["evidence_count"] == 1
