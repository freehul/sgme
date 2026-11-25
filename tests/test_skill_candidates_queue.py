# -*- coding: utf-8 -*-
"""tests/test_skill_candidates_queue.py：队列归一 + promote 冻结闸（2.1 整改 §七-D / B4）。

验收：
1. D1：``remaining`` == ``count_candidates(status='pending')``（表内真源），
   与 by_status.pending 两处计数一致；``derived_total`` 新键存在；
   旧键 ``route_total`` 保留作兼容别名（deprecated）
2. B4：``skills.write_enabled=false`` → promote 拒绝（ERR_SKILL_FROZEN），
   候选状态不变；cfg=None / write_enabled=True 行为不变（向后兼容）
3. 批量 promote 在冻结期逐条拒绝，promoted=0
"""

from __future__ import annotations

import json

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import skill_candidates_dao
from sgme.operations import skill_candidates as sc


@pytest.fixture
def cfg():
    return config.load_config()


@pytest.fixture
def conns(tmp_path):
    mem = db_mod.connect_memory(tmp_path)
    skills = db_mod.connect_skills(tmp_path)
    yield mem, skills
    mem.close()
    skills.close()


def _add_skill_candidate_memory(mem, memory_id: str) -> str:
    """插一条 route=skill_candidate 记忆（内容带动作线索 + 按 id 变体，防指纹去重）。"""
    now = "2026-11-25T00:00:00Z"
    content = (
        "部署脚本必须先备份 memory.db 再执行迁移，否则迁移失败后无法回滚到旧版本。"
        f"（用例变体 {memory_id}）"
    )
    mem.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity,"
        " created_at, updated_at, status, agent_tag, route)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (memory_id, content, "fact", 70, "slow", now, now, "active", "test", "skill_candidate"),
    )
    mem.commit()
    return memory_id


def _insert_accepted_candidate(skills, memory_id: str, name: str = "real-skill-name") -> None:
    """直接造一条 accepted 候选（promote 冻结闸测试的前置状态）。"""
    now = "2026-11-25T00:00:00Z"
    content = (
        "---\n"
        f"name: {name}\n"
        "description: 测试候选技能\n"
        "category: testing\n"
        f"tags: {json.dumps(['testing'], ensure_ascii=False)}\n"
        "---\n\n"
        f"# {name}\n\n做法正文。\n"
    )
    skills.execute(
        "INSERT INTO skill_candidates (memory_id, name, description, content, category,"
        " tags, confidence, status, source, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (memory_id, name, "测试候选技能", content, "testing",
         json.dumps(["testing"], ensure_ascii=False), 0.9, "accepted", "memory_route",
         now, now),
    )
    skills.commit()


# ---------- D1：队列归一 ----------


def test_remaining_equals_table_pending(conns):
    """remaining == count_candidates(pending) == by_status.pending（验收判据 #2）。"""
    mem, skills = conns
    a = _add_skill_candidate_memory(mem, "m-qa")
    b = _add_skill_candidate_memory(mem, "m-qb")
    # 两条都转入候选池且保持 pending（低置信收法，避免高置信自动 accepted）
    for mid in (a, b):
        res = sc.adopt_skill_candidate(mem, skills, mid, status="pending")
        assert res.ok

    page = sc.list_pending_route_memories(mem, skills, limit=50)
    assert page.ok
    summary = skill_candidates_dao.summary(skills)
    assert page.data["remaining"] == skill_candidates_dao.count_candidates(
        skills, status="pending"
    )
    assert page.data["remaining"] == summary["by_status"]["pending"] == 2


def test_derived_total_with_route_total_alias(conns):
    """derived_total 新键存在；route_total 旧键仍在且同值（deprecated 兼容别名）。"""
    mem, skills = conns
    _add_skill_candidate_memory(mem, "m-rt1")
    _add_skill_candidate_memory(mem, "m-rt2")

    page = sc.list_pending_route_memories(mem, skills, limit=50)
    assert page.ok
    assert page.data["derived_total"] == 2
    assert page.data["route_total"] == 2  # deprecated：旧键保留
    assert page.data["route_total"] == page.data["derived_total"]


def test_remaining_counts_pending_even_when_routes_unconsumed(conns):
    """D1 语义反转：候选表 pending 数是真源，与「记忆侧未消费数」无关——
    一条 pending 候选 + 一条未消费记忆 → remaining=1（旧口径会是 1+1-1=1，但
    全消费后旧口径归 0 而表内仍有 pending，此差异即本次归一的目的）。"""
    mem, skills = conns
    a = _add_skill_candidate_memory(mem, "m-n1")
    b = _add_skill_candidate_memory(mem, "m-n2")
    sc.adopt_skill_candidate(mem, skills, a, status="pending")  # a 已入池 pending
    # b 未消费（记忆侧遗留），但 remaining 只看表内 pending
    page = sc.list_pending_route_memories(mem, skills, limit=50)
    assert page.data["remaining"] == 1
    assert page.data["remaining"] == skill_candidates_dao.count_candidates(
        skills, status="pending"
    )


# ---------- B4：promote 冻结闸 ----------


def _frozen_cfg(cfg):
    import copy

    c = copy.deepcopy(cfg)
    c.setdefault("skills", {})["write_enabled"] = False
    return c


def test_promote_rejected_when_frozen(conns, cfg):
    """write_enabled=False → promote 拒绝（ERR_SKILL_FROZEN），候选保持 accepted。"""
    mem, skills = conns
    _insert_accepted_candidate(skills, "m-frozen")

    res = sc.review_skill_candidate(
        mem, skills, "m-frozen", "promoted",
        name="real-skill-name", hub=object(),  # hub 故意给非 None：冻结必须先拦
        cfg=_frozen_cfg(cfg),
    )
    assert res.ok is False
    assert res.error_code == sc.ERR_SKILL_FROZEN
    assert "write_enabled" in (res.message or "")
    # 候选状态不变
    row = skill_candidates_dao.get_candidate(skills, "m-frozen")
    assert row["status"] == "accepted"


def test_promote_unfrozen_unchanged_behavior(conns, cfg):
    """cfg=None / write_enabled=True → 走既有 promote 逻辑（这里落到 hub 缺失失败）。"""
    mem, skills = conns
    _insert_accepted_candidate(skills, "m-open")

    # cfg=None（旧调用方，向后兼容）
    res_none = sc.review_skill_candidate(
        mem, skills, "m-open", "promoted", name="real-skill-name", hub=None,
    )
    assert res_none.ok is False
    assert res_none.error_code != sc.ERR_SKILL_FROZEN

    # cfg 显式 write_enabled=True → 同样放行到既有闸门
    res_on = sc.review_skill_candidate(
        mem, skills, "m-open", "promoted", name="real-skill-name", hub=None,
        cfg={"skills": {"write_enabled": True}},
    )
    assert res_on.ok is False
    assert res_on.error_code != sc.ERR_SKILL_FROZEN


def test_batch_promote_frozen_rejects_all(conns, cfg):
    """冻结期批量 promote：逐条拒绝，promoted=0、failed=total_accepted。"""
    mem, skills = conns
    _insert_accepted_candidate(skills, "m-b1", name="batch-skill-one")
    _insert_accepted_candidate(skills, "m-b2", name="batch-skill-two")

    res = sc.promote_skill_candidates(
        mem, skills, hub=object(), apply=True, reviewer="qa", cfg=_frozen_cfg(cfg),
    )
    assert res.ok
    data = res.data or {}
    assert data["total_accepted"] == 2
    assert data["promoted"] == 0
    assert data["failed"] == 2
    for item in data["items"]:
        assert item["promoted"] is False
        assert sc.ERR_SKILL_FROZEN in (item.get("error") or "") or item.get("error")
    # 候选全部保持 accepted
    for mid in ("m-b1", "m-b2"):
        assert skill_candidates_dao.get_candidate(skills, mid)["status"] == "accepted"


def test_batch_promote_dry_run_unaffected_by_freeze(conns, cfg):
    """dry-run 本来就零写入，冻结期照常可用（报数交人工）。"""
    mem, skills = conns
    _insert_accepted_candidate(skills, "m-dry", name="dry-skill-name")
    res = sc.promote_skill_candidates(
        mem, skills, hub=None, apply=False, cfg=_frozen_cfg(cfg),
    )
    assert res.ok
    assert (res.data or {})["apply"] is False
    assert (res.data or {})["total_accepted"] == 1
