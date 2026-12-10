"""tests/test_project_patches_pipeline.py：v034 `project_patches` 落库（D-100 / T-516 C2）。

覆盖送审稿 §五 管线层 8 例 + 审查 A3/A4b/B1：
开关关零变化 / 写 stage / 单值槽覆盖 / 多值溢出淘汰 / 未知项目拒收但其余照写 /
已登记无卡自愈（不算异常）/ 截断计数 / 聚合告警一条 / 三数组空但有项目 patch 不早退。

数据卫生：项目名、路径、文案全为假值。
"""

from __future__ import annotations

import json

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.data import project_card_dao as card_dao
from sgme.data import project_dao
from sgme.engine import card_contract as cc
from sgme.engine import pipeline
from sgme.engine import refine as refine_mod

CHUNK_TIME = "2026-12-10T12:00:00Z"


@pytest.fixture
def mem_conn(tmp_path):
    conn = db_mod.connect_memory(tmp_path)
    cfg = config.load_config()
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    project_dao.upsert_project(conn, project_id="DEMO", path="/srv/demo", name="示例项目")
    yield conn
    db_mod.close(conn)


def _cfg(*, card_contract: bool = True, project_card: bool = True,
         max_patches: int | None = None) -> dict:
    cfg = config.load_config()
    refine = dict(cfg.get("refine") or {})
    refine["card_contract"] = {"enabled": card_contract}
    pc: dict = {"enabled": project_card}
    if max_patches is not None:
        pc["max_patches_per_file"] = max_patches
    refine["project_card"] = pc
    cfg["refine"] = refine
    return cfg


def _contract(project_patches, *, card_patches=None, stream=None) -> cc.CardContract:
    return cc.validate_card_contract({
        "card_patches": card_patches or [],
        "stream": stream or [],
        "nominations": [],
        "project_patches": project_patches,
    })


def _pp(project_id="DEMO", slot_key="stage", value="C1 已落", reason=None) -> dict:
    return {"project_id": project_id, "slot_key": slot_key, "value": value, "reason": reason}


def _result(contract: cc.CardContract, file_id: str = "file-pp-1"):
    result = refine_mod.RefineResult(file_id=file_id)
    result.card_contract = contract
    result.card_contract_chunk_time = CHUNK_TIME
    result.prompt_versions = {
        "l1_extraction": {"stage": "l1_extraction", "version": "v034", "variant": None},
    }
    return result


def _run(mem_conn, contract, cfg) -> dict:
    return pipeline.persist_memories(_result(contract), mem_conn, cfg)


def _slots(mem_conn, project_id="DEMO") -> dict:
    card = card_dao.get_card(mem_conn, project_id)
    assert card is not None
    return card["slots"]


# ---------- 1 开关关：零变化 ----------

def test_switch_off_writes_nothing_and_keeps_stats_shape(mem_conn):
    stats = _run(mem_conn, _contract([_pp()]), _cfg(project_card=False))

    assert card_dao.get_card(mem_conn, "DEMO") is None   # 连卡都不建
    assert "project_patches" not in stats
    assert not any(k.startswith("blocked_") and "project" in k for k in stats)


def test_card_contract_off_skips_all(mem_conn):
    """内层开关是第二道闸：card_contract 关时整条契约通道都不进。"""
    stats = _run(mem_conn, _contract([_pp()]), _cfg(card_contract=False))
    assert card_dao.get_card(mem_conn, "DEMO") is None
    assert "project_patches" not in stats


# ---------- 2 正常写入 ----------

def test_writes_stage_with_agent_attribution(mem_conn):
    stats = _run(mem_conn, _contract([_pp(value="项目卡 C1 已落")]), _cfg())

    assert stats["project_patches"] == 1
    assert _slots(mem_conn)["stage"] == ["项目卡 C1 已落"]

    hist = card_dao.list_history(mem_conn, "DEMO", limit=10)
    assert hist[0]["slot_key"] == "stage"
    assert hist[0]["changed_by"] == "agent"
    assert hist[0]["reason"].startswith("refine:file-pp-1")


def test_single_slot_goal_overwrites(mem_conn):
    card_dao.set_slot(mem_conn, "DEMO", "goal", "旧目标", changed_by="user")
    _run(mem_conn, _contract([_pp(slot_key="goal", value="新目标")]), _cfg())

    assert _slots(mem_conn)["goal"] == "新目标"   # 单值槽 = 覆盖，不是追加


def test_multi_slot_evicts_oldest(mem_conn):
    """blockers 上限 3：连写 4 条只留最后 3 条（C0 滚动语义）。"""
    for i in range(1, 5):
        _run(mem_conn, _contract([_pp(slot_key="blockers", value=f"B{i}")]), _cfg())

    assert _slots(mem_conn)["blockers"] == ["B2", "B3", "B4"]


# ---------- 3 两条失败路径 ----------

def test_unknown_project_rejected_but_others_written(mem_conn):
    contract = _contract([
        _pp(project_id="GHOST", value="不该写进去"),
        _pp(value="这条要写进去"),
    ])
    stats = _run(mem_conn, contract, _cfg())

    assert stats["blocked_project_unknown"] == 1
    assert stats["project_patches"] == 1
    assert _slots(mem_conn)["stage"] == ["这条要写进去"]
    assert card_dao.get_card(mem_conn, "GHOST") is None   # 不自动建项目/卡


def test_registered_without_card_self_heals(mem_conn):
    """项目已登记但还没卡：DAO 自愈建卡后正常追加，**不计数、不告警**。"""
    project_dao.upsert_project(mem_conn, project_id="DEMOB", path="/srv/demo-b")
    assert card_dao.get_card(mem_conn, "DEMOB") is None

    stats = _run(mem_conn, _contract([_pp(project_id="DEMOB", value="自愈建卡")]), _cfg())

    assert stats["project_patches"] == 1
    assert stats["blocked_project_unknown"] == 0
    assert _slots(mem_conn, "DEMOB")["stage"] == ["自愈建卡"]


# ---------- 4 截断与告警（直接调内部函数：解析层会先挡掉非法项）----------

def _direct(mem_conn, items, cfg, file_id="file-pp-2"):
    project_cfg = (cfg.get("refine") or {}).get("project_card") or {}
    stats = {
        "project_patches": 0,
        "blocked_project_unknown": 0,
        "blocked_card_limit": 0,
        "blocked_card_invalid": 0,
        "truncated_project_patches": 0,
    }
    pipeline._persist_project_patches(items, mem_conn, file_id, stats, project_cfg)
    return stats


def test_truncation_keeps_first_n(mem_conn):
    items = [_pp(value=f"阶段{i}") for i in range(12)]
    stats = _direct(mem_conn, items, _cfg(max_patches=10))

    assert stats["project_patches"] == 10
    assert stats["truncated_project_patches"] == 2
    # stage 上限 3 条滚动：前 10 条是 阶段0..阶段9，留最后 3 条
    assert _slots(mem_conn)["stage"] == ["阶段7", "阶段8", "阶段9"]


def test_one_aggregated_anomaly_per_file(mem_conn):
    items = [
        _pp(project_id="GHOST1", value="x"),
        _pp(project_id="GHOST2", value="y"),
        _pp(project_id="GHOST3", value="z"),
        _pp(project_id="GHOST4", value="w"),
    ]
    stats = _direct(mem_conn, items, _cfg())

    assert stats["blocked_project_unknown"] == 4
    rows = mem_conn.execute(
        "SELECT type, source, payload FROM signal_events WHERE type='anomaly_warn'"
    ).fetchall()
    assert len(rows) == 1                      # 聚合成一条
    assert rows[0]["source"] == "project_card"
    payload = json.loads(rows[0]["payload"])
    assert payload["file_id"] == "file-pp-2"
    assert payload["blocked_project_unknown"] == 4
    assert len(payload["samples"]) == 3        # 只带前 3 条摘要


def test_no_anomaly_when_nothing_rejected(mem_conn):
    _direct(mem_conn, [_pp()], _cfg())
    rows = mem_conn.execute(
        "SELECT COUNT(*) FROM signal_events WHERE type='anomaly_warn'"
    ).fetchone()[0]
    assert rows == 0


# ---------- 5 早退条件（A3）----------

def test_three_empty_arrays_with_project_patch_does_not_early_return(mem_conn):
    """三数组全空 + 只有 project_patches：不能走 contract_empty 早退。"""
    stats = _run(mem_conn, _contract([_pp(value="只靠项目卡")]), _cfg())

    assert stats["contract_empty"] is False
    assert stats["project_patches"] == 1
    assert _slots(mem_conn)["stage"] == ["只靠项目卡"]
