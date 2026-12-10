"""tests/test_project_card_ops.py：项目卡 operations 层（D-100 / T-516 C1，2026-12-10）。

覆盖 10 条契约（送审稿 §五 operations 层 + 审查 A1/A3/B4 增量）：
立项建卡 / 二次注册幂等 / milestone 播种 stage / 二次注册不覆盖 / null 不播种 /
读未建卡 exists=false / 读未知项目 404 / 人工写槽 / 同值幂等 / 三类错误翻译。

数据卫生：项目名与路径全用假值（DEMOA/DEMOB + pytest tmp_path）。
"""

from __future__ import annotations

import pytest

from sgme.data import db as db_mod
from sgme.data import project_card_dao as card_dao
from sgme.data import project_dao
from sgme.operations import project as project_ops
from sgme.operations.errors import ERR_INVALID_ARGS, ERR_NOT_FOUND


@pytest.fixture
def conn(tmp_path):
    """隔离 memory.db（init_databases 已含 project_cards 两表）。"""
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    yield mem_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


def _register(conn, project_id: str = "demoa", **extra):
    """经 operations 登记一个项目（默认小写，顺带覆盖归一）。"""
    body = {"project_id": project_id, "path": "/srv/demo-a", "name": "示例项目A"}
    body.update(extra)
    res = project_ops.register_project(conn, **body)
    assert res.ok, res.message
    assert res.data is not None
    return res.data


def _history(conn, project_id: str):
    return card_dao.list_history(conn, project_id, limit=200)


def _card(conn, project_id: str) -> dict:
    """读卡并断言存在（未建卡时测试应直接失败，而不是静默跳过断言）。"""
    card = card_dao.get_card(conn, project_id)
    assert card is not None
    return card


# ---------- 1~2 建卡时机 ----------

def test_register_creates_empty_card(conn):
    data = _register(conn)
    assert data["created"] is True

    card = _card(conn, "DEMOA")
    assert card is not None
    assert card["slots"] == {}
    assert card["version"] == 1


def test_register_twice_keeps_card(conn):
    _register(conn)
    data = _register(conn, name="示例项目A改名")
    assert data["created"] is False

    card = _card(conn, "DEMOA")
    assert card["version"] == 1          # 建卡幂等，不 bump
    assert _history(conn, "DEMOA") == []  # 建空卡不算修改


# ---------- 3~5 milestone 播种 ----------

def test_register_seeds_stage_from_milestone(conn):
    _register(conn, milestone="v0.1 设计定稿")

    card = _card(conn, "DEMOA")
    assert card["slots"]["stage"] == ["v0.1 设计定稿"]

    hist = _history(conn, "DEMOA")
    assert len(hist) == 1
    assert hist[0]["slot_key"] == "stage"
    assert hist[0]["reason"] == "from_milestone"
    assert hist[0]["changed_by"] == "agent"


def test_second_register_does_not_overwrite_stage(conn):
    _register(conn, milestone="v0.1 设计定稿")
    _register(conn, milestone="v0.2 已发版")   # 再登记带新里程碑

    card = _card(conn, "DEMOA")
    assert card["slots"]["stage"] == ["v0.1 设计定稿"]  # 不覆盖
    assert len(_history(conn, "DEMOA")) == 1            # 不新增 history


def test_register_null_milestone_does_not_seed(conn):
    _register(conn, milestone=None)

    card = _card(conn, "DEMOA")
    assert "stage" not in card["slots"]
    assert _history(conn, "DEMOA") == []


# ---------- 6~7 读卡 ----------

def test_get_card_without_card(conn):
    """项目已登记但未建卡（手工建 project_meta 行的老项目）→ exists=false，不是 404。"""
    project_dao.upsert_project(conn, project_id="DEMOB", path="/srv/demo-b", name="示例B")

    res = project_ops.get_project_card(conn, "demob")
    assert res.ok
    assert res.data is not None
    assert res.data["exists"] is False
    assert res.data["card"] is None
    assert res.data["project"]["project_id"] == "DEMOB"
    schema = res.data["schema"]
    assert schema["slots"] == ["goal", "stage", "decisions", "blockers", "stack", "next"]
    assert schema["limits"]["card_max_chars"] == 600


def test_get_card_unknown_project(conn):
    res = project_ops.get_project_card(conn, "no-such")
    assert res.ok is False
    assert res.error_code == ERR_NOT_FOUND


# ---------- 8~10 人工写槽 ----------

def test_update_card_writes_slot(conn):
    _register(conn)

    res = project_ops.update_project_card(
        conn, "demoa", "goal", "记忆池只装关于人的事实", reason="人工录入",
    )
    assert res.ok, res.message
    card = _card(conn, "DEMOA")
    assert card["slots"]["goal"] == "记忆池只装关于人的事实"
    assert card["version"] == 2
    assert card["updated_by"] == "user"

    hist = _history(conn, "DEMOA")
    assert hist[0]["changed_by"] == "user"
    assert hist[0]["reason"] == "人工录入"


def test_update_card_same_value_is_noop(conn):
    _register(conn)
    project_ops.update_project_card(conn, "DEMOA", "goal", "同一目标")

    card_before = _card(conn, "DEMOA")
    res = project_ops.update_project_card(conn, "DEMOA", "goal", "同一目标")
    assert res.ok
    assert res.data is not None
    assert res.data["result"]["changed"] is False

    card_after = _card(conn, "DEMOA")
    assert card_after["version"] == card_before["version"]
    assert len(_history(conn, "DEMOA")) == 1


def test_update_card_errors_are_translated(conn):
    """三类错误必须被翻译（审查 A1）：未知槽/超长 → InvalidArgs(400)；未知项目 → 404。"""
    _register(conn)

    with pytest.raises(Exception) as exc_info:
        project_ops.update_project_card(conn, "DEMOA", "goalx", "x")
    assert getattr(exc_info.value, "error_code", None) == ERR_INVALID_ARGS

    with pytest.raises(Exception) as exc_info:
        project_ops.update_project_card(conn, "DEMOA", "goal", "长" * 121)
    assert getattr(exc_info.value, "error_code", None) == ERR_INVALID_ARGS

    res = project_ops.update_project_card(conn, "DEMOB", "goal", "x")
    assert res.ok is False
    assert res.error_code == ERR_NOT_FOUND

    # slot_key 缺失也是 400 语义
    with pytest.raises(Exception) as exc_info:
        project_ops.update_project_card(conn, "DEMOA", None, "x")
    assert getattr(exc_info.value, "error_code", None) == ERR_INVALID_ARGS
