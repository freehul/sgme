# -*- coding: utf-8 -*-
"""tests/test_routing_dispatch_pointer.py：route=skill → 提名指针（2.1 D-36，WP3）。

验收：
1. route='skill' 的记忆落库后 → skill_nominations +1，且 skill_candidates +0
   （D-36：只记指针，不建候选、不改记忆 route）
2. 指针幂等：重复分派不重复提名（nomination_duplicates 计数）
3. 低置信 route='skill' → 进 inbox 等人工裁决（不静默丢、不写指针）
4. 存量 route='skill_candidate' 仍进候选池（排空不减速，整改 §七-A）
5. route='constraint' 不做特殊派发（铁律由调用端写入自己配置）
"""

from __future__ import annotations

import copy

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import skill_nomination_dao as nom
from sgme.engine import routing as routing_mod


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


def _enabled(cfg):
    c = copy.deepcopy(cfg)
    c.setdefault("refine", {})["routing_enabled"] = True
    return c


def _add_memory(mem, memory_id, *, route="skill", content=None, source_ref=None):
    now = "2026-11-25T00:00:00Z"
    mem.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity,"
        " created_at, updated_at, status, agent_tag, route)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (memory_id, content or "先备份再迁移，最后重启服务验证", "fact", 50, "slow",
         now, now, "active", "test", route),
    )
    mem.commit()


def _payload(memory_id, *, route="skill", content=None, **extra):
    item = {
        "memory_id": memory_id,
        "route": route,
        "source_ref": f"raw:seg-{memory_id}",
    }
    # 注意：content="" 是合法入参（空正文用例），不能用 or 兜底
    if content is not None:
        item["content"] = content
    else:
        item["content"] = "先备份再迁移，最后重启服务验证"
    item.update(extra)
    return [item]


def _nom_count(mem):
    return mem.execute("SELECT COUNT(*) FROM skill_nominations").fetchone()[0]


def _cand_count(skills):
    return skills.execute("SELECT COUNT(*) FROM skill_candidates").fetchone()[0]


# ---------- route=skill → 提名指针 ----------


def test_skill_route_writes_nomination_not_candidate(conns, cfg):
    mem, skills = conns
    _add_memory(mem, "m-nom")
    out = routing_mod.dispatch_after_persist(
        _payload("m-nom"), mem, _enabled(cfg), file_id="f-1",
    )
    assert out["enabled"] is True
    assert out["nominations"] == 1
    assert out["candidates"] == 0  # skill 不进 _HANDLED_ROUTES 的候选口径
    assert _nom_count(mem) == 1
    assert _cand_count(skills) == 0  # 不写 skill_candidates
    # 不改记忆 route
    row = mem.execute(
        "SELECT route FROM memories WHERE memory_id='m-nom'"
    ).fetchone()
    assert row["route"] == "skill"
    # 指针字段：source_ref / content_hash / content_excerpt（前 400 字符）
    pointer = mem.execute("SELECT * FROM skill_nominations").fetchone()
    assert pointer["source_ref"] == "raw:seg-m-nom"
    expected_hash = nom.normalize_content_hash("先备份再迁移，最后重启服务验证")
    assert pointer["content_hash"] == expected_hash
    assert pointer["content_excerpt"] == "先备份再迁移，最后重启服务验证"
    assert pointer["status"] == "pending"


def test_skill_nomination_idempotent(conns, cfg):
    mem, skills = conns
    payload = _payload("m-dup")
    _add_memory(mem, "m-dup")
    first = routing_mod.dispatch_after_persist(payload, mem, _enabled(cfg))
    second = routing_mod.dispatch_after_persist(payload, mem, _enabled(cfg))
    assert first["nominations"] == 1
    assert second["nominations"] == 0
    assert second["nomination_duplicates"] == 1
    assert _nom_count(mem) == 1


def test_skill_low_confidence_goes_inbox_not_pointer(conns, cfg):
    """低置信 → inbox 等人工裁决（v0.3 §4 兜底矩阵对指针分支同样生效）。"""
    mem, skills = conns
    _add_memory(mem, "m-low")
    out = routing_mod.dispatch_after_persist(
        _payload("m-low", route_confidence=0.3, route_reason="分类不确定"),
        mem, _enabled(cfg),
    )
    assert out["inbox"] == 1
    assert out["nominations"] == 0
    assert _nom_count(mem) == 0
    inbox = mem.execute(
        "SELECT route_guess FROM routing_inbox WHERE source_ref='m-low'"
    ).fetchone()
    assert inbox is not None and inbox["route_guess"] == "skill"


def test_skill_pointer_missing_content_counts_error(conns, cfg):
    """无正文的 skill 记忆 → errors 计数，不写指针，绝不抛出。"""
    mem, skills = conns
    _add_memory(mem, "m-empty")
    out = routing_mod.dispatch_after_persist(
        _payload("m-empty", content=""), mem, _enabled(cfg),
    )
    assert out["errors"] == 1 and out["nominations"] == 0
    assert _nom_count(mem) == 0


# ---------- 存量排空：skill_candidate 照旧进候选池 ----------


def test_legacy_skill_candidate_still_drains(conns, cfg):
    """存量 route=skill_candidate 仍进 skill_candidates（排空不减速，§七-A）。"""
    mem, skills = conns
    now = "2026-11-25T00:00:00Z"
    content = "调 LM Studio 时必须补 /v1 前缀，否则返回 404"
    mem.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity,"
        " created_at, updated_at, status, agent_tag, route)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("m-legacy", content, "fact", 70, "slow", now, now, "active", "test",
         "skill_candidate"),
    )
    mem.commit()
    out = routing_mod.dispatch_after_persist(
        [{"memory_id": "m-legacy", "route": "skill_candidate"}], mem, _enabled(cfg),
    )
    assert out["adopted"] == 1
    assert out["nominations"] == 0
    assert _cand_count(skills) == 1
    assert _nom_count(mem) == 0


# ---------- constraint：不做特殊派发 ----------


def test_constraint_route_untouched(conns, cfg):
    """route=constraint 不派发任何东西（铁律由调用端写入自己配置，SGME 只存记忆）。"""
    mem, skills = conns
    _add_memory(mem, "m-rule", route="constraint", content="所有回复必须用中文")
    out = routing_mod.dispatch_after_persist(
        _payload("m-rule", route="constraint", content="所有回复必须用中文"),
        mem, _enabled(cfg),
    )
    assert out["candidates"] == 0
    assert out["nominations"] == 0
    assert _nom_count(mem) == 0
    assert _cand_count(skills) == 0


# ---------- 双轨并存：一条 skill + 一条 skill_candidate 同批分派 ----------


def test_pointer_and_legacy_coexist(conns, cfg):
    """同一批次里：新 route=skill 写指针，存量 skill_candidate 进候选池，互不拖累。"""
    mem, skills = conns
    _add_memory(mem, "m-new", route="skill")
    now = "2026-11-25T00:00:00Z"
    mem.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity,"
        " created_at, updated_at, status, agent_tag, route)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("m-old", "部署时必须先备份，否则无法回滚", "fact", 70, "slow", now, now,
         "active", "test", "skill_candidate"),
    )
    mem.commit()
    out = routing_mod.dispatch_after_persist(
        [
            {"memory_id": "m-new", "route": "skill",
             "content": "先备份再迁移，最后重启服务验证", "source_ref": "raw:seg-m-new"},
            {"memory_id": "m-old", "route": "skill_candidate"},
        ],
        mem, _enabled(cfg),
    )
    assert out["nominations"] == 1
    assert out["adopted"] == 1
    assert _nom_count(mem) == 1
    assert _cand_count(skills) == 1
