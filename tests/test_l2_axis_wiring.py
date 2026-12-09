# -*- coding: utf-8 -*-
"""2.1 双轴接线回归（2026-11-29）。

背景：生产 memories 48,789 条里 type_axis / scope 非空 **0 条** —— 2.0 解析链
（默认路径）把单元级 type/type_axis/scope 整条丢弃，模型输出白费。
本测试锁住三点：
1. ``_flatten_unit`` 把单元级 type_axis/scope 收进 extra（主干 + 侧事实）；
2. ``records_to_items`` 透传到 item；
3. ``_apply_route_derive`` 按 (type_axis, scope) 派生 route，且 shadow 不改写。
"""

import json

import pytest

from sgme.engine import l2_extract
from sgme.engine import l2_extraction


def _unit(type_, scope, content="测试内容", facts=None):
    return {
        "type": type_, "type_axis": type_, "scope": scope, "certainty": "stated",
        "owner_role_id": None,
        "main_event": {"content": content, "occurred_at": None, "occurred_precision": "unknown",
                       "occurred_range": None, "modality": "done", "derivation": "fact"},
        "facts": facts or [],
        "dimensions": {"primary": "status", "secondary": []},
        "route_reason": "t",
    }


@pytest.fixture()
def dims():
    from sgme.config import load_config

    return load_config()["dimensions"]


def _parse(dims, units):
    return l2_extract.records_to_items(
        l2_extract.parse_scene_output(json.dumps(units, ensure_ascii=False), dims), dims
    )


@pytest.mark.parametrize("type_,scope", [
    ("state", "project"), ("semantic", "none"), ("procedural", "none"),
    ("convention", "project"), ("episodic", "user"),
])
def test_axis_survives_2_0_chain(dims, type_, scope):
    items = _parse(dims, [_unit(type_, scope)])
    assert items, "单元应能落库"
    assert items[0].get("type_axis") == type_
    assert items[0].get("scope") == scope


def test_legacy_chinese_type_accepted(dims):
    """v028 及更早提示词输出中文七值，同样要能落 type_axis。"""
    items = _parse(dims, [_unit("状态", "project")])
    assert items and items[0].get("type_axis") == "状态"


def test_illegal_scope_dropped(dims):
    items = _parse(dims, [_unit("semantic", "everyone")])
    assert items and items[0].get("scope") is None


def test_side_fact_inherits_scope(dims):
    """拆条后的侧事实应继承单元 scope（可被事实级覆盖）。"""
    unit = _unit("convention", "project", facts=[
        {"type": "约束", "content": "对外接口必须走 admin key", "subject": "self",
         "certainty": "stated", "derivation": "fact", "modality": "done"},
    ])
    items = _parse(dims, [unit])
    assert items
    assert all(i.get("scope") == "project" for i in items)


def test_route_derive_shadow_keeps_model_route(dims, monkeypatch):
    items = _parse(dims, [_unit("state", "project")])
    monkeypatch.setattr(l2_extraction, "_apply_route_derive", lambda its: its)
    out = l2_extraction._apply_route_guard([dict(i) for i in items])
    assert out[0].get("route") in (None, "memory")


@pytest.mark.parametrize("type_,scope,content,want", [
    ("state", "project", "今天巡检进程已停，PID 6432 退出", "discard"),
    # 2.1 目标收缩（D-98，2026-12-09）：三条旧去向改判——
    # semantic+none（原 wiki）与 procedural+none（原 skill）→ 空；convention（原 constraint）→ memory
    ("semantic", "none", "SQLite 的 WAL 模式指的是一种日志机制", "discard"),
    ("procedural", "none", "先备份数据库，再迁移配置，最后重启服务验证", "discard"),
    ("convention", "project", "对外接口必须走 admin key，禁止 agent key 写入", "memory"),
])
def test_route_derived_from_axis(monkeypatch, type_, scope, content, want, dims):
    import sgme.config as C

    monkeypatch.setattr(C, "load_config",
                        lambda *a, **k: {"refine": {"route_derive": {"mode": "enforce"}},
                                         "dimensions": dims})
    items = _parse(dims, [_unit(type_, scope, content=content)])
    out = l2_extraction._apply_route_derive([dict(i) for i in items])
    assert out[0].get("route") == want


def test_active_prompt_declares_convention_enum():
    """D21-28 契约：激活提示词与解析枚举同步包含五值（含 convention）。"""
    import yaml
    from pathlib import Path
    import sgme

    root = Path(sgme.__file__).resolve().parent / "resources" / "prompts"
    manifest = yaml.safe_load((root / "manifest.yaml").read_text(encoding="utf-8"))
    active = manifest["stages"]["l1_extraction"]["active"]
    assert active.startswith("v"), active
    prompt = (root / "versions" / "l1_extraction" / f"{active}.txt").read_text(encoding="utf-8")
    assert "semantic|episodic|procedural|convention|state" in prompt
    assert "convention=对 agent" in prompt
    assert l2_extract._AXIS_TYPES == {"semantic", "episodic", "procedural", "convention", "state"}
