"""certainty 读侧归一审计（2.1 设计总纲：读侧统一走 certainty_effective）。

背景
----
``sgme/data/enum_alias.py::certainty_effective`` 定义后长期只有测试引用，生产
读路径仍在比较 raw 值——``skill_candidates.py`` 的 ``== "confirmed"`` /
``== "probable"``。2.0 存量 ``tentative`` / ``discussing`` 因此在候选裁决里
拿不到任何确定度分，``probable`` 的理由文案也停留在旧枚举名。

本文件先红后绿钉死读侧口径：

1. **候选裁决（本次接入）**：所有 certainty 比较先经
   ``certainty_effective`` 归一——2.0 存量 ``tentative`` / ``discussing`` /
   ``probable`` → ``inferred``；2.1 ``confirmed`` / ``reported`` 原样；
   未知值原样返回、不抛错（归一层的既有契约）。
2. **写侧与展示不变**：候选行、待消费列表投影仍返回 raw certainty，供 UI
   按既有 2.0 映射展示——投影是「透传」不是「比较」，故意保留 raw。

读侧盘点（grep 全仓 ``certainty``，生产包 ``sgme/`` 内唯一比较点即本模块）：
- ``sgme/operations/skill_candidates.py``：候选裁决（本次接线）；
- ``sgme/operations/skill_candidates.py::_memory_item``：列表透传展示，
  非比较点（保留 raw，见 ``test_list_pending_projection_keeps_raw_certainty``）；
- ``eval/persona/metrics.py``：评测统计（另一任务范围，不在本文件改）；
- ``eval/persona/loader.py`` / ``scripts/p0_prelabel.py``：数据集/标注校验，
  **必须用 raw**——归一会把非法值洗白，校验失效；
- ``ui/src/views/**``：前端展示映射（TS 无法调用 Python 归一函数）。
"""
from __future__ import annotations

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_dao, skill_candidates_dao
from sgme.operations import skill_candidates as sc

HIGH_CONTENT = "部署脚本必须先备份 memory.db 再执行迁移，否则迁移失败后无法回滚到旧版本。"


# ---------- 夹具 ----------


@pytest.fixture
def conns(tmp_path):
    """隔离的 memory.db + skills.db（含维度注册表，供 memory_tags 外键）。"""
    mem = db_mod.connect_memory(tmp_path)
    cfg = config.load_config()
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    skills = db_mod.connect_skills(tmp_path)
    yield mem, skills
    mem.close()
    skills.close()


def _add_route_memory(mem, memory_id: str, certainty: str | None) -> str:
    """插一条 route=skill_candidate 的「高像」记忆（内容带动作线索 + 具体对象）。"""
    return memory_dao.insert_memory(
        mem,
        content=HIGH_CONTENT,
        memory_type="fact",
        priority=70,
        time_velocity="static",
        ttl_days=None,
        dimension_ids=["preferences"],
        prompt_version="test",
        memory_id=memory_id,
        extra={
            "route": "skill_candidate",
            "type": "经验",
            "certainty": certainty,
        },
    )


def _score(certainty: str | None) -> dict:
    return sc.score_candidate(
        {
            "content": HIGH_CONTENT,
            "type": "经验",
            "certainty": certainty,
            "priority": 70,
            "dimensions": ["preferences"],
        }
    )


# ---------- 红：2.0 存量别名必须经归一后命中 inferred 档 ----------


@pytest.mark.parametrize(
    "raw",
    [
        "tentative",          # 2.0 存量：含糊/未确认
        "discussing",         # 2.0 存量：讨论中
        "probable",           # 2.0 文档里出现过的第四种写法
        "  Tentative  ",      # 大小写/空白由 _now_memory 先规整，再归一
    ],
)
def test_score_normalizes_legacy_aliases_to_inferred(raw):
    """2.0 别名归一为 inferred 后命中 +0.10 档（旧代码按 raw 比较，一律 0.70）。"""
    result = _score(raw)

    assert result["confidence"] == 0.80
    assert "certainty=inferred" in result["reasons"]
    assert not any("tentative" in r or "discussing" in r or "probable" in r
                   for r in result["reasons"])


def test_normalized_alias_still_cannot_pass_high_confidence_gate():
    """归一只统一读口径，不放宽硬门槛：inferred 永远不是高置信。"""
    result = _score("tentative")

    assert result["confidence"] == 0.80
    assert result["high_confidence"] is False


def test_confirmed_unchanged_and_can_pass_high_confidence_gate():
    """2.1/2.0 同名 confirmed 原样保留：+0.25，且可过 0.8 硬门槛。"""
    result = _score("confirmed")

    assert result["confidence"] == 0.95
    assert result["high_confidence"] is True
    assert "certainty=confirmed" in result["reasons"]


def test_reported_is_not_treated_as_confirmed():
    """2.1 中间值 reported 不冒充 confirmed（高置信仍只认 confirmed）。"""
    result = _score("reported")

    assert result["high_confidence"] is False
    assert "certainty=confirmed" not in result["reasons"]


@pytest.mark.parametrize("raw", [None, "", "   ", "uncertain", "brand_new_value"])
def test_unknown_and_missing_certainty_pass_through_safely(raw):
    """归一层「未知值原样返回、绝不抛错」：不命中任何档，也不崩。"""
    result = _score(raw)

    assert result["high_confidence"] is False
    assert not any(r.startswith("certainty=") for r in result["reasons"])


# ---------- 红：候选裁决端到端（adopt / 待消费过滤） ----------


def test_adopt_legacy_alias_writes_effective_reason_and_score(conns):
    """2.0 tentative 记忆转入候选池：分数/理由都按 inferred 落账。"""
    mem, skills = conns
    _add_route_memory(mem, "m-legacy-tentative", "tentative")

    res = sc.adopt_skill_candidate(mem, skills, "m-legacy-tentative")

    assert res.ok
    data = res.data or {}
    assert data["confidence"] == 0.80
    assert data["high_confidence"] is False
    assert data["status"] == "pending"  # 归一不放宽高置信门槛
    assert "certainty=inferred" in data["reasons"]

    row = skill_candidates_dao.get_candidate(skills, "m-legacy-tentative")
    assert row is not None
    assert row["confidence"] == 0.80
    assert "certainty=inferred" in (row["reason"] or "")


def test_list_pending_min_confidence_uses_normalized_score(conns):
    """待消费列表的置信过滤吃归一后的分：tentative 别名可达 0.8 线。"""
    mem, skills = conns
    _add_route_memory(mem, "m-alias-filter", "tentative")

    page = sc.list_pending_route_memories(mem, skills, limit=50, min_confidence=0.8)

    assert page.ok
    data = page.data or {}
    assert {item["memory_id"] for item in data["items"]} == {"m-alias-filter"}


def test_adopt_confirmed_still_accepted(conns):
    """confirmed 记忆行为不变：高置信自动 accepted。"""
    mem, skills = conns
    _add_route_memory(mem, "m-confirmed", "confirmed")

    res = sc.adopt_skill_candidate(mem, skills, "m-confirmed")

    assert res.ok
    data = res.data or {}
    assert data["high_confidence"] is True
    assert data["status"] == "accepted"


# ---------- 保留 raw 的读点（非比较，防误归一） ----------


def test_list_pending_projection_keeps_raw_certainty(conns):
    """待消费列表的 certainty 字段是展示透传，必须保留库里原值。

    理由：UI（``reviewMeta.ts`` / ``MemoryDetail.vue``）按 2.0 三值做徽标映射；
    在这里改写成 inferred 会让存量展示全变「—」。比较点在 score_candidate，
    投影只是把列带回给审核人。
    """
    mem, skills = conns
    _add_route_memory(mem, "m-raw-view", "tentative")

    page = sc.list_pending_route_memories(mem, skills, limit=50)

    assert page.ok
    data = page.data or {}
    item = next(i for i in data["items"] if i["memory_id"] == "m-raw-view")
    assert item["certainty"] == "tentative"  # raw，不是归一后的 inferred
