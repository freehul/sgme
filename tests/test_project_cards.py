"""tests/test_project_cards.py：项目卡（D-100 / T-516 C0，2026-12-10）。

覆盖 15 条契约（送审稿 §五 + 审查 C1/C3/C4 增补）：
建表 / 老库补齐 / 迁移幂等 / 建空卡 / 单值写 / 覆盖留痕 / 幂等（单值与多值整体）/
追加顺序 / 追加去重 / 追加溢出 / 覆盖溢出 / 单槽超长拒绝 / 卡总量拒绝（且 history 不增）/
未知项目与未知槽 / project_id 大小写归一。

数据卫生：项目名用 DEMOA / DEMOB 假值，路径用 pytest tmp_path——不写真实项目名与机器路径。
"""

from __future__ import annotations

import pytest

from sgme.data import db as db_mod
from sgme.data import project_card_dao as dao
from sgme.data import project_dao
from sgme.data.db import PROJECT_CARD_MAX_CHARS, PROJECT_CARD_SCHEMA


@pytest.fixture
def conn(tmp_path):
    """memory.db 连接 + 两个已登记项目（DEMOA / DEMOB）。"""
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    project_dao.upsert_project(mem_conn, "DEMOA", path=str(tmp_path / "a"))
    project_dao.upsert_project(mem_conn, "DEMOB", path=str(tmp_path / "b"))
    yield mem_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


def _history(conn, project_id="DEMOA"):
    return dao.list_history(conn, project_id, limit=200)


# ---------- 1~3 结构与迁移 ----------

def test_tables_and_index_exist(conn):
    names = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index')"
        )
    }
    assert {"project_cards", "project_card_history", "idx_pcard_hist"} <= names


def test_migration_adds_tables_to_old_db(tmp_path):
    """老库（已登记 memory_v4、无这两张表）重连后自动补齐。"""
    data_dir = tmp_path / "legacy"
    c = db_mod.connect_memory(data_dir)
    c.executescript(
        "DROP TABLE IF EXISTS project_card_history; DROP TABLE IF EXISTS project_cards;"
    )
    c.commit()
    c.close()

    c2 = db_mod.connect_memory(data_dir)
    try:
        names = {
            r[0]
            for r in c2.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','index')"
            )
        }
        assert {"project_cards", "project_card_history", "idx_pcard_hist"} <= names
        assert c2.execute("SELECT COUNT(*) FROM project_cards").fetchone()[0] == 0
    finally:
        c2.close()


def test_migration_is_idempotent(tmp_path):
    data_dir = tmp_path / "idem"
    c1 = db_mod.connect_memory(data_dir)
    c1.close()
    c2 = db_mod.connect_memory(data_dir)  # 二次连接不报错、表不重复
    try:
        rows = c2.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='project_cards'"
        ).fetchone()[0]
        assert rows == 1
    finally:
        c2.close()


# ---------- 4~7 建卡与覆盖 ----------

def test_ensure_card_is_idempotent(conn):
    card = dao.ensure_card(conn, "DEMOA")
    assert card["slots"] == {}
    assert card["version"] == 1
    assert card["created"] is True

    again = dao.ensure_card(conn, "DEMOA")
    assert again["created"] is False
    assert again["version"] == 1
    assert _history(conn) == []  # 建空卡不算「修改」，不记 history


def test_set_single_slot_writes_and_versions(conn):
    dao.ensure_card(conn, "DEMOA")
    res = dao.set_slot(conn, "DEMOA", "goal", "记忆池只装关于人的事实", changed_by="user")
    assert res["changed"] is True
    assert res["version"] == 2

    card = dao.get_card(conn, "DEMOA")
    assert card["slots"]["goal"] == "记忆池只装关于人的事实"
    assert card["updated_by"] == "user"
    assert card["version"] == 2


def test_set_slot_overwrite_keeps_history(conn):
    dao.set_slot(conn, "DEMOA", "goal", "旧目标", changed_by="user")
    dao.set_slot(conn, "DEMOA", "goal", "新目标", changed_by="user", reason="目标收敛")

    hist = _history(conn)
    assert len(hist) == 2
    assert hist[0]["old_value"] == "旧目标"
    assert hist[0]["new_value"] == "新目标"
    assert hist[0]["reason"] == "目标收敛"


def test_set_slot_idempotent_same_value_and_same_list(conn):
    dao.set_slot(conn, "DEMOA", "goal", "同一目标", changed_by="user")
    before = dao.get_card(conn, "DEMOA")
    hist_before = len(_history(conn))

    dup = dao.set_slot(conn, "DEMOA", "goal", "同一目标", changed_by="user")
    assert dup["changed"] is False
    assert dao.get_card(conn, "DEMOA")["version"] == before["version"]
    assert len(_history(conn)) == hist_before

    # 多值整表覆盖的幂等：同一列表再写一次不算变更
    dao.set_slot(conn, "DEMOA", "decisions", ["甲", "乙"], changed_by="user")
    v = dao.get_card(conn, "DEMOA")["version"]
    n = len(_history(conn))
    dup2 = dao.set_slot(conn, "DEMOA", "decisions", ["甲", "乙"], changed_by="user")
    assert dup2["changed"] is False
    assert dao.get_card(conn, "DEMOA")["version"] == v
    assert len(_history(conn)) == n


# ---------- 8~11 追加与溢出 ----------

def test_append_item_keeps_insert_order(conn):
    dao.append_item(conn, "DEMOA", "stage", "收缩判据施工中")
    dao.append_item(conn, "DEMOA", "stage", "项目卡设计 v0.1")

    assert dao.get_card(conn, "DEMOA")["slots"]["stage"] == [
        "收缩判据施工中",
        "项目卡设计 v0.1",
    ]


def test_append_item_dedupes(conn):
    dao.append_item(conn, "DEMOA", "stage", "同一阶段")
    version = dao.get_card(conn, "DEMOA")["version"]
    hist = len(_history(conn))

    dup = dao.append_item(conn, "DEMOA", "stage", "同一阶段")
    assert dup["changed"] is False
    assert dao.get_card(conn, "DEMOA")["version"] == version
    assert len(_history(conn)) == hist


def test_append_item_evicts_oldest(conn):
    """blockers 上限 3：追加第 4 条淘汰 list[0]，并记 reason='evicted'。"""
    for text in ("B1", "B2", "B3"):
        dao.append_item(conn, "DEMOA", "blockers", text)

    res = dao.append_item(conn, "DEMOA", "blockers", "B4")
    assert res["evicted"] == ["B1"]
    assert dao.get_card(conn, "DEMOA")["slots"]["blockers"] == ["B2", "B3", "B4"]

    evicted_rows = [h for h in _history(conn) if h["reason"] == "evicted"]
    assert len(evicted_rows) == 1
    assert evicted_rows[0]["old_value"] == "B1"     # 被淘汰条
    assert evicted_rows[0]["new_value"] == "B4"     # 本次追加条（一一对应）


def test_set_slot_list_overflow_keeps_tail(conn):
    """decisions 上限 5：传 6 条保留末尾 5 条，淘汰 1 条记 evicted。"""
    res = dao.set_slot(
        conn, "DEMOA", "decisions", [f"D{i}" for i in range(1, 7)], changed_by="user"
    )
    assert res["evicted"] == ["D1"]
    assert dao.get_card(conn, "DEMOA")["slots"]["decisions"] == ["D2", "D3", "D4", "D5", "D6"]

    evicted_rows = [h for h in _history(conn) if h["reason"] == "evicted"]
    assert len(evicted_rows) == 1
    assert evicted_rows[0]["old_value"] == "D1"
    assert evicted_rows[0]["new_value"] is None   # 覆盖路径无一一对应


# ---------- 12~13 硬上限 ----------

def test_slot_char_limit_rejected(conn):
    with pytest.raises(dao.ProjectCardLimitError):
        dao.set_slot(conn, "DEMOA", "goal", "长" * 121)

    # stack 单条上限 60（slot_max 覆盖默认 120）
    assert PROJECT_CARD_SCHEMA["slot_max"]["stack"] == 60
    with pytest.raises(dao.ProjectCardLimitError):
        dao.append_item(conn, "DEMOA", "stack", "长" * 61)


def test_card_char_limit_rejected_without_history(conn):
    """卡总量超 600 → 拒绝，且**不落库、不记 history**。"""
    dao.set_slot(conn, "DEMOA", "goal", "G" * 100, changed_by="user")
    dao.set_slot(conn, "DEMOA", "decisions", ["D" * 100 for _ in range(5)], changed_by="user")

    card = dao.get_card(conn, "DEMOA")
    total = len(card["slots"]["goal"]) + sum(len(x) for x in card["slots"]["decisions"])
    assert total == 600
    hist_before = len(_history(conn))
    version_before = card["version"]
    assert total <= PROJECT_CARD_MAX_CHARS

    with pytest.raises(dao.ProjectCardLimitError):
        dao.set_slot(conn, "DEMOA", "next", "N" * 20, changed_by="user")

    after = dao.get_card(conn, "DEMOA")
    assert after["version"] == version_before
    assert "next" not in after["slots"]
    assert len(_history(conn)) == hist_before


# ---------- 14~15 校验与归一 ----------

def test_unknown_project_and_unknown_slot(conn):
    with pytest.raises(dao.ProjectNotFoundError):
        dao.set_slot(conn, "DEMOZ", "goal", "x")
    with pytest.raises(dao.ProjectNotFoundError):
        dao.append_item(conn, "DEMOZ", "stage", "x")

    for fn in (dao.set_slot, dao.append_item):
        with pytest.raises(ValueError):
            fn(conn, "DEMOA", "goalx", "x")

    # 不受影响的项目照常可写
    assert dao.set_slot(conn, "DEMOB", "goal", "ok")["changed"] is True


def test_project_id_case_normalized(conn):
    """小写写入归一为 DEMOB 主键；大小写两种写法读同一张卡。"""
    dao.set_slot(conn, "demob", "goal", "小写写入应归一", changed_by="user")

    rows = [r[0] for r in conn.execute("SELECT project_id FROM project_cards")]
    assert rows == ["DEMOB"]

    assert dao.get_card(conn, "DEMOB")["slots"]["goal"] == "小写写入应归一"
    assert dao.get_card(conn, "demob")["slots"]["goal"] == "小写写入应归一"
