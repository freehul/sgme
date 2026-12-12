"""tests/test_card_value_coerce.py：用户卡多值槽的字符串输入规整（T-517）。

实测 bug（2026-12-12）：MCP `card_update` 的 value 形参是 str，宿主按适配器描述
传 `'["a","b"]'` 或换行串时，operations 层从未解析——整串被当**单个元素**写进
family.成员（卡片里出现 `"[\\"a\\",\\"b\\"]"` 这坨）。项目卡侧已修（D-100 C4），
本项目把同一份规整逻辑提为 operations 层共用件（slot_value.coerce_multi_value），
并套到用户卡写路径。

数据卫生：用例值全部用 demo-* 假值，无真实 IP / 路径 / key。
"""

from __future__ import annotations

import pytest

from sgme.data import db as db_mod
from sgme.data import memory_card_dao as dao
from sgme.operations.cards import update_slot
from sgme.operations.slot_value import coerce_multi_value


@pytest.fixture
def conn(tmp_path):
    """隔离 memory.db（init_databases 建好 memory_cards 等表）。"""
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    yield mem_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


# ---------- helper 单测（6 例契约） ----------

@pytest.mark.parametrize(
    "value,multi,expected",
    [
        # JSON 数组字符串 → 列表
        ('["demo-a", "demo-b"]', True, ["demo-a", "demo-b"]),
        # 换行分隔 → 列表（strip + 去空行缩进）
        (" demo-甲 \n\n  demo-乙 \n", True, ["demo-甲", "demo-乙"]),
        # 单条普通字符串 → 原样（DAO 自己包成单元素）
        ("demo-单条", True, "demo-单条"),
        # 非法 JSON → 不当数组，原样
        ("[WIP] 联调中", True, "[WIP] 联调中"),
        ("[不是数组", True, "[不是数组"),
        # 非字符串（HTTP 直传数组）→ 原样透传
        (["demo-a", "demo-b"], True, ["demo-a", "demo-b"]),
        # 单值槽不拆（多=False 任何输入原样）
        ("demo-第一行\ndemo-第二行", False, "demo-第一行\ndemo-第二行"),
        # 空串 → 原样交给 DAO（清空语义）
        ("", True, ""),
    ],
)
def test_coerce_multi_value(value, multi, expected):
    assert coerce_multi_value(value, multi=multi) == expected


# ---------- operations 层端到端（用户卡写路径） ----------

def test_update_slot_parses_json_array_string_for_multi_slot(conn):
    """T-517 核心回归：走 operations.cards.update_slot 传 JSON 数组字符串，
    family.成员（唯一多值槽）落库为两元素，而不是整串单元素。"""
    res = update_slot(conn, "family", "成员", '["demo-甲", "demo-乙"]', changed_by="agent")
    assert res.ok, res.message
    assert res.data["value"] == ["demo-甲", "demo-乙"]

    card = dao.get_card(conn, "family")
    assert card["slots"]["成员"] == ["demo-甲", "demo-乙"]


def test_update_slot_parses_multiline_string_for_multi_slot(conn):
    """换行形态同样归一（宿主按「换行分隔」传多条时不再落单元素）。"""
    res = update_slot(
        conn, "family", "成员", " demo-甲 \n\n demo-乙 \n", changed_by="agent"
    )
    assert res.ok, res.message
    assert dao.get_card(conn, "family")["slots"]["成员"] == ["demo-甲", "demo-乙"]


def test_update_slot_single_value_slot_not_split(conn):
    """单值槽（identity.称呼）传含换行的字符串不拆——保持调用方本意。"""
    res = update_slot(conn, "identity", "称呼", "demo-第一行\ndemo-第二行")
    assert res.ok, res.message
    assert dao.get_card(conn, "identity")["slots"]["称呼"] == "demo-第一行\ndemo-第二行"


def test_update_slot_invalid_json_falls_back_to_single_element(conn):
    """非法 JSON 文本原样落单元素（不被吞成数组，也不报错）。"""
    res = update_slot(conn, "family", "成员", "[WIP] 联调中")
    assert res.ok, res.message
    assert dao.get_card(conn, "family")["slots"]["成员"] == ["[WIP] 联调中"]


def test_update_slot_list_passthrough_for_multi_slot(conn):
    """HTTP 直传数组仍按数组落（规整只对 str 生效）。"""
    res = update_slot(conn, "family", "成员", ["demo-a", "demo-b"], changed_by="webui")
    assert res.ok, res.message
    assert dao.get_card(conn, "family")["slots"]["成员"] == ["demo-a", "demo-b"]
