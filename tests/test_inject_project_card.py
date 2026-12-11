"""tests/test_inject_project_card.py：注入侧项目卡块（D-100 / T-516 C3）。

5 例（送审稿 §五）：零参数零变化 / 有卡出块 / 未知项目只提示 / 已登记无卡 /
token 记账进 tokens_est（审查 A7）——最后一条是「预算失真」的回归闸。

数据卫生：项目名/槽位值全为假值。
"""

from __future__ import annotations

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.data import project_card_dao as card_dao
from sgme.data import project_dao
from sgme.operations import inject as inject_ops


@pytest.fixture
def mem_conn(tmp_path):
    conn = db_mod.connect_memory(tmp_path)
    cfg = config.load_config()
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    db_mod.close(conn)


def _run(conn, **kwargs) -> dict:
    cfg = config.load_config()
    res = inject_ops.inject(conn, cfg, **kwargs)
    assert res.ok, res.message
    assert res.data is not None
    return res.data


def _project_blocks(data: dict) -> list[dict]:
    return [b for b in data.get("blocks") or [] if b.get("kind") == "project_card"]


def _seed_card(conn, project_id: str = "DEMO", slot: str = "goal", value: str = "只装项目状态") -> None:
    project_dao.upsert_project(conn, project_id=project_id, path="/srv/demo", name="示例项目")
    card_dao.set_slot(conn, project_id, slot, value, changed_by="user")


# ---------- 1 零参数：字节级零变化 ----------

def test_no_project_id_keeps_response_unchanged(mem_conn):
    data = _run(mem_conn)
    assert _project_blocks(data) == []
    # 键集合级断言：不传 project_id 时 stats 不得多出项目卡键（C2 A5 同口径）
    assert not any(k.startswith("project_card_") for k in data["stats"]), data["stats"].keys()


# ---------- 2 有卡：出块且内容一致 ----------

def test_inject_with_card_appends_block(mem_conn):
    _seed_card(mem_conn)
    data = _run(mem_conn, project_id="demo")  # 小写 → 归一

    blocks = _project_blocks(data)
    assert len(blocks) == 1
    block = blocks[0]
    assert block["title"] == "## 项目：示例项目"
    assert block["items"] == [
        {"slot": "goal", "label": "目标", "values": ["只装项目状态"]}
    ]
    assert data["stats"]["project_card_present"] is True
    assert data["stats"]["project_card_slots"] == 1
    assert data["stats"]["project_card_tokens"] > 0


# ---------- 3 未知项目：只提示，不报错 ----------

def test_inject_unknown_project_only_notes(mem_conn):
    data = _run(mem_conn, project_id="GHOST")
    assert _project_blocks(data) == []
    assert data["stats"]["project_card_present"] is False
    assert "尚未登记" in (data["stats"].get("note") or "")
    assert "GHOST" in (data["stats"].get("note") or "")


def test_inject_invalid_project_id_only_notes(mem_conn):
    data = _run(mem_conn, project_id="中文项目")
    assert _project_blocks(data) == []
    assert "project_id 非法" in (data["stats"].get("note") or "")


# ---------- 4 已登记但无卡 ----------

def test_inject_registered_without_card(mem_conn):
    project_dao.upsert_project(mem_conn, project_id="DEMO", path="/srv/demo", name="示例项目")
    data = _run(mem_conn, project_id="DEMO")

    blocks = _project_blocks(data)
    assert len(blocks) == 1          # 块仍然出（告诉调用方「还没卡」比沉默好）
    assert blocks[0]["items"] == []
    assert data["stats"]["project_card_slots"] == 0
    assert "尚未建卡" in (data["stats"].get("note") or "")


# ---------- 5 token 记账（审查 A7：不进 tokens_est 会让 budget_unmet 失真） ----------

def test_project_card_tokens_counted_in_tokens_est(mem_conn):
    _seed_card(mem_conn, value="项目卡内容" * 5)
    baseline = _run(mem_conn)
    with_card = _run(mem_conn, project_id="DEMO")

    delta = with_card["stats"]["tokens_est"] - baseline["stats"]["tokens_est"]
    assert delta == with_card["stats"]["project_card_tokens"]
    assert delta > 0
