"""operations/slot_value.py：多值槽字符串入参的规整（项目卡与用户卡共用）。

背景（2026-12-12，T-517）：MCP 工具的 value 形参只能是 str，宿主按文档传
``["a","b"]`` 字面量或换行串时，若 operations 层不解析，整串会被当**单个元素**
写进多值槽（卡片里出现 ``"[\\"a\\",\\"b\\"]"`` 这坨）。HTTP 可直传数组，
MCP 不能——故在协议无关的 operations 层统一规整，八适配器一次覆盖。

判定顺序（与 D-100 C4 项目卡补丁同口径，两处共用本模块防漂移）：
1. 非字符串或非多值槽 → 原样（list 透传；单值槽不拆，保持调用方本意）；
2. 字符串 strip 后为空 → 原样（清空语义交给 DAO，``[]``/``null``/空串同效）；
3. 以 ``[`` 开头 → 尝试 JSON 解析：合法且元素全为字符串 → 列表
   （``"[]"`` 解析成空列表 = 清空该槽）；非法 JSON 或混非字符串 → 落回原样；
4. 含换行 → 按行拆（strip + 去空行缩进）；
5. 其余 → 原样（DAO 按单元素落）。

数据层口径不动：``memory_card_dao`` / ``project_card_dao`` 的「str=单元素」
是 DAO 语义，本模块只在 operations 层做入参归一，不下沉到 DAO。
"""

from __future__ import annotations

import json
from typing import Any


def coerce_multi_value(value: Any, *, multi: bool) -> Any:
    """多值槽的字符串值 → 列表（JSON 数组 / 换行分隔）；其它情况原样返回。

    Args:
        value: 原始入参（str / list / None / 其它）。
        multi: 该槽位是否为多值槽（由调用方按各自 schema 判定）。

    Returns:
        规整后的值；``multi=False`` 或非字符串时**原样返回**（不克隆、不改形）。
    """
    if not isinstance(value, str) or not multi:
        return value
    text = value.strip()
    if not text:
        return value
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
            return [x for x in parsed]
    if "\n" in text:
        items = [line.strip() for line in text.splitlines() if line.strip()]
        if items:
            return items
    return value
