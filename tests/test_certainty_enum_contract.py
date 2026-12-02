# -*- coding: utf-8 -*-
"""T-471：certainty 2.1 枚举契约。

背景（Backlog 批次 32）：v029 提示词输出 ``certainty: stated|inferred``，但
``l2_extraction.VALID_CERTAINTY`` 仍是 2.0 三值 ``confirmed/tentative/discussing``，
``_normalize_enum`` 把 ``stated`` / ``inferred`` 全部回落成 ``confirmed``——生产
11-30 后 346/346 全 confirmed，reported/inferred 各 0。

契约（设计总纲附录 E-2，有序三值）：
- 写侧只产出 ``inferred < reported < confirmed``；
- 模型/历史输入的别名归一：``stated → reported``；``tentative`` / ``discussing`` /
  ``probable`` → ``inferred``（2.0 存量语义：未印证）；
- ``confirmed`` 同名保留；缺失/未知仍按旧口径兜底 ``confirmed``（本次不改默认值）。
"""

from __future__ import annotations

import json

import pytest

from sgme.data.enum_alias import CERTAINTY_VALUES, certainty_effective
from sgme.engine.l2_extraction import (
    VALID_CERTAINTY,
    _normalize_certainty,
    _validate_item,
    parse_extraction_output,
)

DIMS = [
    {"id": "identity", "display_name": "身份", "active": 1, "time_velocity": "static"},
    {"id": "habits", "display_name": "习惯", "active": 1, "time_velocity": "dynamic"},
]


def _item(**kw):
    base = {
        "content": "用户偏好全程中文沟通",
        "dimensions": ["identity"],
        "memory_type": "persona",
        "priority": 70,
    }
    base.update(kw)
    return base


def test_valid_certainty_is_the_2_1_ordered_triplet():
    assert VALID_CERTAINTY == set(CERTAINTY_VALUES)
    assert VALID_CERTAINTY == {"confirmed", "reported", "inferred"}


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("stated", "reported"),      # v029 模型输出：用户明确说出
        ("STATED", "reported"),      # 大小写不敏感
        ("inferred", "inferred"),    # v029 模型输出：推断，必须保留
        ("confirmed", "confirmed"),  # 2.1 同名同义
        ("tentative", "inferred"),   # 2.0 存量别名
        ("discussing", "inferred"),
        ("probable", "inferred"),
        (None, "confirmed"),         # 缺失兜底（既有口径，本次不动）
        ("bogus", "confirmed"),      # 未知值兜底
    ],
)
def test_normalize_certainty_maps_v029_and_legacy_values(raw, want):
    assert _normalize_certainty(raw) == want


def test_validate_item_keeps_v029_semantics():
    """L2 解析链：stated 必须落 reported，inferred 必须保留，不再全变 confirmed。"""
    stated = _validate_item(_item(certainty="stated"), DIMS)
    inferred = _validate_item(_item(certainty="inferred"), DIMS)
    assert stated is not None and stated["certainty"] == "reported"
    assert inferred is not None and inferred["certainty"] == "inferred"


def test_parse_extraction_output_flat_payload_keeps_two_values():
    """兜底解析路径（1.x 扁平项）：stated / inferred 不得塌缩成一值。"""
    text = (
        '[{"content":"用户叫张明","dimensions":["identity"],"certainty":"stated"},'
        '{"content":"上周把 NAS 升级到 2.1","dimensions":["habits"],"certainty":"inferred"}]'
    )
    out = parse_extraction_output(text, DIMS)
    assert [it["certainty"] for it in out] == ["reported", "inferred"]


def test_scene_unit_main_event_keeps_unit_certainty():
    """生产默认 2.0 路径：单元级 certainty 必须落到主干记忆，而不是硬编码 confirmed。"""
    from sgme.engine.l2_extract import parse_scene_output, records_to_items

    text = json.dumps([
        {
            "type": "semantic", "scope": "user", "certainty": "stated",
            "main_event": {"content": "用户叫张明", "modality": "done", "derivation": "fact"},
            "facts": [],
            "dimensions": {"primary": "identity", "secondary": []},
        },
        {
            "type": "episodic", "scope": "project", "certainty": "inferred",
            "main_event": {"content": "上周把 NAS 升级到 2.1", "modality": "done", "derivation": "fact"},
            "facts": [],
            "dimensions": {"primary": "habits", "secondary": []},
        },
    ], ensure_ascii=False)
    items = records_to_items(parse_scene_output(text, DIMS), DIMS)
    assert [it["certainty"] for it in items] == ["reported", "inferred"]


def test_read_side_enum_alias_also_understands_stated():
    """读侧归一同样认 stated（防历史/旁路写入值在比较时当成未知值）。"""
    assert certainty_effective("stated") == "reported"
    assert certainty_effective("inferred") == "inferred"
    assert certainty_effective(None) is None
