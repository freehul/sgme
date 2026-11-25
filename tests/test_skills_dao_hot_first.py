# -*- coding: utf-8 -*-
"""tests/test_skills_dao_hot_first.py：B0-E1/E2/E3 —— 常驻集按热度选择（hot_first）。

整改意见 §七-E 的验收口径：
- E1：``skills_dao.list_skills`` 支持 ``hot_first``——先按给定顺序输出热名单，
  再按 ``name ASC`` 补足到 ``limit``；
- E2：``operations.list_skills`` 读 ``cfg['skills']['hot_names']`` 传入，配置为空
  → 旧行为逐条一致（零回归）；
- E3：``hot_names`` 来自 config（WP1 已落 ``skills.hot_names: []`` 默认值）。

关键回归锁：
- ``hot_first=None`` / ``[]`` ⇒ 结果与旧实现**逐条相同**（纯字典序）；
- ``offset > 0`` ⇒ 忽略热名单，纯字典序分页（不重复不遗漏）；
- 热名单中不在库 / 墓碑 / 废弃的名字被跳过，不占 limit 名额。
"""
from __future__ import annotations

import hashlib

import pytest

from sgme.data import db as db_mod
from sgme.data import skills_dao
from sgme.operations import skills as ops_skills


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture()
def conn(tmp_path):
    c = db_mod.connect_skills(tmp_path)
    # a1..a5 五个普通技能（字典序）
    for i in range(1, 6):
        name = f"a{i}"
        skills_dao.upsert_skill(c, {
            "name": name,
            "sha256": _sha(f"body-{name}"),
            "content": f"# {name}\n正文",
        })
    # 一个热名单候选 + 一个墓碑（默认应被排除）
    skills_dao.upsert_skill(c, {
        "name": "z-hot",
        "sha256": _sha("body-z-hot"),
        "content": "# z-hot\n正文",
    })
    skills_dao.upsert_skill(c, {
        "name": "m-tomb",
        "sha256": _sha("body-m-tomb"),
        "content": "# m-tomb\n正文",
        "status": "tombstone",
    })
    c.commit()
    yield c
    c.close()


def _names(rows: list[dict]) -> list[str]:
    return [r["name"] for r in rows]


# ---------- 零回归：无热名单 = 旧字典序行为 ----------


class TestHotFirstZeroRegression:
    def test_no_hot_first_is_pure_lexicographic(self, conn):
        assert _names(skills_dao.list_skills(conn)) == [
            "a1", "a2", "a3", "a4", "a5", "z-hot",
        ]

    def test_empty_hot_list_identical_to_legacy(self, conn):
        assert _names(skills_dao.list_skills(conn, hot_first=[])) == \
            _names(skills_dao.list_skills(conn))
        assert _names(skills_dao.list_skills(conn, limit=3, hot_first=[])) == \
            _names(skills_dao.list_skills(conn, limit=3))

    def test_offset_ignores_hot_first(self, conn):
        """offset > 0 → 纯字典序分页（热名单不参与，防重复/遗漏）。"""
        rows = skills_dao.list_skills(conn, offset=1, limit=2, hot_first=["z-hot", "a4"])
        assert _names(rows) == ["a2", "a3"]

    def test_tombstone_excluded_from_hot_fill(self, conn):
        """墓碑不在默认列表里（含热段与补足段）。"""
        names = _names(skills_dao.list_skills(conn, hot_first=["m-tomb"]))
        assert "m-tomb" not in names

    def test_hot_name_deduplicated(self, conn):
        rows = skills_dao.list_skills(conn, hot_first=["a2", "a2", "a1"], limit=3)
        assert _names(rows) == ["a2", "a1", "a3"]


# ---------- 热名单优先语义 ----------


class TestHotFirstOrdering:
    def test_hot_first_precedes_lexicographic(self, conn):
        rows = skills_dao.list_skills(conn, hot_first=["z-hot", "a4", "a2"], limit=5)
        assert _names(rows) == ["z-hot", "a4", "a2", "a1", "a3"]

    def test_hot_fill_up_to_limit(self, conn):
        """热名单不足 limit 时按名补足；超出 limit 时截断在热名单内。"""
        rows = skills_dao.list_skills(conn, hot_first=["a5"], limit=2)
        assert _names(rows) == ["a5", "a1"]
        rows = skills_dao.list_skills(conn, hot_first=["z-hot", "a4"], limit=1)
        assert _names(rows) == ["z-hot"]

    def test_missing_hot_name_skipped_not_counted(self, conn):
        """不在库的热名跳过，不占 limit 名额。"""
        rows = skills_dao.list_skills(conn, hot_first=["ghost", "a3"], limit=2)
        assert _names(rows) == ["a3", "a1"]

    def test_operations_layer_reads_config_hot_names(self, conn, tmp_path):
        """E2：operations 层从 cfg['skills']['hot_names'] 取名单传给 DAO。"""
        cfg = {"skills": {"enabled": True, "source_dirs": [], "budget": 40,
                          "hot_names": ["z-hot", "a4"]}}
        res = ops_skills.list_skills(cfg, None, skills_conn=conn)
        assert res.ok, res.message
        names = _names(res.data["skills"] if "skills" in res.data else res.data["items"])
        assert names[:2] == ["z-hot", "a4"]

    def test_operations_layer_empty_config_is_legacy(self, conn, tmp_path):
        cfg = {"skills": {"enabled": True, "source_dirs": [], "budget": 40}}
        res_with = ops_skills.list_skills(
            {**cfg, "skills": {**cfg["skills"], "hot_names": []}}, None, skills_conn=conn)
        res_without = ops_skills.list_skills(cfg, None, skills_conn=conn)
        key = "skills" if "skills" in res_with.data else "items"
        assert _names(res_with.data[key]) == _names(res_without.data[key])
