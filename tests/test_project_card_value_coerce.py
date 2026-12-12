"""tests/test_project_card_value_coerce.py：多值槽的字符串输入规整（D-100 C4 补丁）。

实测 bug（2026-12-11，生产）：MCP `project_card_update` 的 `value` 形参是 str，
调用方按文档传 `["a","b"]` 字面量 → `set_slot` 把整串当**单个元素**写进多值槽，
卡片里出现 `"[\\"a\\",\\"b\\"]"` 这坨。本测试锁 `_coerce_slot_value` 的三条口径：
JSON 数组解析 / 换行拆分 / 其它原样。
"""

from __future__ import annotations

import pytest

from sgme.operations.project import _coerce_slot_value


@pytest.mark.parametrize(
    "slot,value,expected",
    [
        # JSON 数组字符串 → 列表
        ("stage", '["C3 已发版", "C4 审查中"]', ["C3 已发版", "C4 审查中"]),
        # 换行分隔 → 列表（去掉空行与首尾空白）
        ("decisions", " 一项目一卡 \n\n 不默认注入 \n", ["一项目一卡", "不默认注入"]),
        # 单条普通字符串 → 原样（DAO 自己包成单元素）
        ("stage", "C0–C4 全落地", "C0–C4 全落地"),
        # 非法 JSON → 不当数组，原样交给 DAO 报错/包单元素
        ("stage", "[不是数组", "[不是数组"),
        # 非字符串（HTTP 直传数组）→ 原样透传
        ("stage", ["a", "b"], ["a", "b"]),
        # 单值槽不做拆分（goal 里可以有换行也无所谓，保持调用方本意）
        ("goal", "第一行\n第二行", "第一行\n第二行"),
        # 空串 → 原样（清空语义由 DAO 处理）
        ("stage", "   ", "   "),
        # JSON 数组里混非字符串 → 不按数组处理
        ("stage", '["a", 1]', '["a", 1]'),
        # A4①：空数组字面量 → 空列表（DAO 走「清空槽」分支，与 null 同效）
        ("stage", "[]", []),
        ("decisions", '["只有一条"]', ["只有一条"]),
    ],
)
def test_coerce_slot_value(slot, value, expected):
    assert _coerce_slot_value(slot, value) == expected
