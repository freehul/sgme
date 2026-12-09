"""tests/test_memory_composition.py：记忆组成指标（v0.3 S5，2026-11-14）。

验收：
1. 口径：person 覆盖去重计数 / total，ratio 不因多维度超 1
2. route_dist 按 memories.route 分组，NULL 归 "(null)"
3. 空库不炸
4. health 里带 memory_composition 且带告警阈值判定（D2：只告警不阻断）
"""

from __future__ import annotations

import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_dao, stats_dao
from sgme.operations import health as health_ops


@pytest.fixture
def mem_conn(tmp_path):
    conn = db_mod.connect_memory(tmp_path)
    cfg = config.load_config()
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    # D21-20：tech_stack/environment 已从注册表删除，但存量 memory_tags 仍可能带这两个
    # 历史标签；本文件的 tech_ratio 口径测试必须能写入历史标签 → 在测试库补齐两行
    # （生产库由启动同步保留行并置 active=0，历史 tags 不动）。
    for dim_id, name in (
        ("tech_stack", "技术栈"), ("environment", "环境"), ("ideas", "创意"),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO dimension_registry "
            "(id, display_name, category, time_velocity, active, created_at) "
            "VALUES (?,?,?,?,0,?)",
            (dim_id, name, "静态", "static", "2026-12-02T00:00:00Z"),
        )
    conn.commit()
    yield conn
    conn.close()


def _add(conn, mid, dims=(), route=None, content="内容", status="active"):
    now = "2026-11-14T00:00:00Z"
    conn.execute(
        "INSERT INTO memories (memory_id, content, memory_type, priority, time_velocity,"
        " created_at, updated_at, status, route)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (mid, content, "fact", 50, "slow", now, now, status, route),
    )
    for d in dims:
        conn.execute(
            "INSERT OR IGNORE INTO memory_tags (memory_id, dimension_id) VALUES (?,?)",
            (mid, d),
        )
    conn.commit()


def test_empty_db(mem_conn):
    comp = stats_dao.memory_composition(mem_conn)
    assert comp["total"] == 0
    assert comp["person_ratio"] == 0.0
    assert comp["route_dist"] == {}


def test_person_and_tech_ratio(mem_conn):
    _add(mem_conn, "m1", ["preferences"])          # person
    _add(mem_conn, "m2", ["habits", "goals"])      # person（多维度只算一次）
    _add(mem_conn, "m3", ["tech_stack"])           # tech（D21-20：维度已删，历史标签仍计入）
    _add(mem_conn, "m4", ["tech_stack", "preferences"])  # 两边都算（口径不互斥）
    comp = stats_dao.memory_composition(mem_conn)
    assert comp["total"] == 4
    assert comp["person_covered"] == 3
    assert comp["person_ratio"] == 0.75
    assert comp["tech_covered"] == 2
    assert comp["tech_ratio"] == 0.5
    # 多维度不重复计数：person 覆盖数不得超过 total
    assert comp["person_covered"] <= comp["total"]


def test_route_dist_and_len(mem_conn):
    _add(mem_conn, "a", route="memory", content="x" * 10)
    _add(mem_conn, "b", route="skill_candidate", content="y" * 20)
    _add(mem_conn, "c", route=None, content="z" * 30)
    comp = stats_dao.memory_composition(mem_conn)
    assert comp["route_dist"] == {"memory": 1, "skill_candidate": 1, "(null)": 1}
    assert comp["avg_len"] == 20.0
    assert comp["max_len"] == 30


def test_extended_ratio_covers_focus_skills(mem_conn):
    _add(mem_conn, "m1", ["focus"])
    comp = stats_dao.memory_composition(mem_conn)
    assert comp["person_covered"] == 0            # 严格口径不含 focus
    assert comp["person_covered_extended"] == 1   # 扩展口径含


def test_extended_ratio_excludes_ideas(mem_conn):
    """D21-33：ideas 退出维度轴后不再计入 person_ratio 扩展口径。"""
    _add(mem_conn, "m1", ["ideas"])
    _add(mem_conn, "m2", ["skills"])
    comp = stats_dao.memory_composition(mem_conn)
    assert comp["person_covered"] == 0
    assert comp["person_covered_extended"] == 1   # 只算 skills，ideas 不算


def test_health_dimension_counts_as_person(mem_conn):
    """§30.3：health 计入「关于人」严格口径（第七卡的健康事实）。"""
    _add(mem_conn, "h1", ["health"])
    comp = stats_dao.memory_composition(mem_conn)
    assert comp["person_covered"] == 1
    assert comp["person_ratio"] == 1.0


def test_health_block_reports_and_warns(mem_conn):
    # 全是技术 → person_ratio=0 < 0.5 → 告警
    _add(mem_conn, "t1", ["tech_stack"])
    _add(mem_conn, "t2", ["environment"])
    block = health_ops._composition_block(mem_conn)
    assert block["available"] is True
    assert block["person_ratio"] == 0.0
    assert block["person_ratio_low"] is True
    assert block["person_ratio_warn_threshold"] == 0.5


def test_active_fields_exclude_rejected(mem_conn):
    """T-515：`active_*` 只算 active；旧字段保持含 rejected 的历史口径。

    背景（2026-12-09 实测）：技术记忆清理 1,893 条后 active 池 tech 覆盖已为 0，
    但旧字段 `tech_ratio` 仍报 14.33%（rejected 照样计入）——清理效果在旧口径下不可见。
    """
    _add(mem_conn, "a1", ["preferences"], status="active")
    _add(mem_conn, "a2", ["tech_stack"], status="active")
    _add(mem_conn, "r1", ["tech_stack"], status="rejected")
    _add(mem_conn, "r2", ["tech_stack"], status="rejected")
    comp = stats_dao.memory_composition(mem_conn)

    # 旧口径：全量（含 rejected），数值与历史可比
    assert comp["total"] == 4
    assert comp["tech_covered"] == 3
    assert comp["tech_ratio"] == 0.75
    # 新口径：池内（只 active）
    assert comp["active_total"] == 2
    assert comp["active_tech_covered"] == 1
    assert comp["active_tech_ratio"] == 0.5
    assert comp["active_person_covered"] == 1
    assert comp["active_person_ratio"] == 0.5
    assert set(comp["active_route_dist"]) <= {"memory", "(null)"}


def test_health_block_never_raises(mem_conn, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("统计炸了")

    monkeypatch.setattr(stats_dao, "memory_composition", boom)
    block = health_ops._composition_block(mem_conn)
    assert block["available"] is False and "统计炸了" in block["error"]
