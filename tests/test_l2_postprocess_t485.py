# -*- coding: utf-8 -*-
"""T-485 解析层兜底两道（2026-12-02，v031 冒烟实证）。

背景（tmp/eval_v031/smoke_v031.json，模型 q3s8，生产同款权重）：
- 错例 a：裸任务标题「完成 T-482（v006 切 active）」被模型写成 modality=done；
- 错例 c：单句多事实「今天完成文档核对并修复12处，L3记账修复也好了，2.5.2镜像构建完成」
  被强行合并成一个单元。

提示词（v031）治不了这两类词法先验，故在解析层加**确定性后处理**：
1. `_enforce_task_planned`：含工单号（T-/B-/D-）且无结果词的任务句式 → modality=planned；
2. `_split_multi_fact`：按分句边界拆多事实；拆不干净 → needs_review=1 进 D-30 待审队列。

本文件先写（红）后实现（绿）。防误伤是本任务的一半：无工单号的一般陈述句、
已含结果词的标题都不得改动。
"""

from __future__ import annotations

import json

import pytest

from sgme.engine import l2_extraction

DIMS = [
    {"id": "status", "display_name": "状态", "active": 1, "time_velocity": "dynamic"},
    {"id": "focus", "display_name": "聚焦", "active": 1, "time_velocity": "dynamic"},
    {"id": "preferences", "display_name": "偏好", "active": 1, "time_velocity": "static"},
]

#: 冒烟实证的真实模型输出（ERR-MERGE-4IN1 的主干 content）
MERGE_CONTENT = "今天完成文档核对并修复12处，L3记账修复也好了，2.5.2镜像构建完成"


def _item(content: str, **kw) -> dict:
    """1.x 平铺 item（模拟 parse_extraction_output 的输入）。"""
    base = {
        "content": content,
        "dimensions": ["status"],
        "memory_type": "fact",
        "priority": 70,
        "time_velocity": "dynamic",
        "modality": "done",
        "derivation": "fact",
        "certainty": "confirmed",
        "type": "状态",
        "subject": "self",
        "occurred_at": "2026-12-02",
        "route": "memory",
    }
    base.update(kw)
    return base


def _parse(items: list[dict]) -> list[dict]:
    return l2_extraction.parse_extraction_output(json.dumps(items, ensure_ascii=False), DIMS)


def _markers(item: dict) -> str:
    return " ".join(str(item.get(k) or "") for k in ("route_reason", "notes"))


# ---------- 实现一：裸任务标题强制 planned ----------


@pytest.mark.parametrize("ticket", ["T-482", "B-257", "D-30"])
def test_bare_task_title_forced_planned(ticket):
    """工单号 + 任务动词 + 无结果词 → done 改 planned（三种工单号都认）。"""
    out = _parse([_item(f"完成 {ticket} 的对照与收口")])
    assert len(out) == 1
    assert out[0]["modality"] == "planned"
    # VALID_DERIVATION 无 planned 合法值 → 保持原有归一，不硬塞非法值
    assert out[0]["derivation"] == "fact"
    assert "task_planned_postprocess" in _markers(out[0])


def test_full_width_bracket_ticket_forced_planned():
    """全角括号里的工单号同样识别。"""
    out = _parse([_item("完成（T-482）切 active")])
    assert len(out) == 1
    assert out[0]["modality"] == "planned"


def test_explicit_task_request_keeps_planned():
    """v031 已对的样本（请完成 T-482）不得被后处理改坏。"""
    out = _parse([_item("请完成 T-482（v006 切 active）", modality="planned")])
    assert len(out) == 1
    assert out[0]["modality"] == "planned"
    assert "task_planned_postprocess" not in _markers(out[0])


def test_no_ticket_general_sentence_untouched():
    """防误伤：不带工单号的一般陈述句不动。"""
    out = _parse([_item("我完成了晨跑五公里")])
    assert len(out) == 1
    assert out[0]["modality"] == "done"
    assert out[0]["content"] == "我完成了晨跑五公里"


def test_result_word_title_untouched():
    """防误伤：含结果词（结论否定也算）的标题不动——只做词法白名单，不做语义判断。"""
    content = "完成 T-482：三次对照未通过，不切"
    out = _parse([_item(content)])
    assert len(out) == 1
    assert out[0]["modality"] == "done"
    assert out[0]["content"] == content


def test_conditional_clause_is_not_result_word():
    """条件从句「通过后…不通过就…」不是结果陈述 → 应强制 planned。"""
    content = "完成 T-482（v006 切 active）：通过后切 active，不通过就保持 candidate"
    out = _parse([_item(content)])
    assert len(out) == 1
    assert out[0]["modality"] == "planned"


def test_negated_result_still_untouched():
    """「不通过」结尾是结果（否定结论）→ 不动。"""
    content = "完成 T-482：三次对照不通过，保持 candidate"
    out = _parse([_item(content)])
    assert len(out) == 1
    assert out[0]["modality"] == "done"


# ---------- 实现二：单句多事实拆分 / needs_review ----------


def test_multi_fact_sentence_split():
    """冒烟错例 c：单句三事实 → 拆成多条，原句不再出现。"""
    out = _parse([_item(MERGE_CONTENT)])
    assert len(out) >= 2
    contents = {c["content"] for c in out}
    assert MERGE_CONTENT not in contents
    assert "L3记账修复也好了" in contents
    assert "2.5.2镜像构建完成" in contents


def test_split_units_copy_fields_and_drop_facts():
    """拆出的单元：除 content 外字段照复制，occurred_at 保持，facts 不复制。"""
    item = _item(
        MERGE_CONTENT,
        facts=[{"subject": "self", "predicate": "完成", "object": "文档核对"}],
        needs_review=0,
    )
    out = _parse([item])
    assert len(out) >= 2
    for unit in out:
        assert unit["content"] != MERGE_CONTENT
        assert unit["dimensions"] == ["status"]
        assert unit["memory_type"] == "fact"
        assert unit["priority"] == 70
        assert unit["time_velocity"] == "dynamic"
        assert unit["occurred_at"] == "2026-12-02"
        assert unit["route"] == "memory"
        assert unit["certainty"] == "confirmed"
        assert unit["type"] == "状态"
        assert unit["facts"] == []
        assert unit.get("needs_review") == 0


def test_multi_fact_unresolved_marks_needs_review():
    """拆不干净（子句过短/无谓词）→ 不拆，打 needs_review=1 进待审队列。"""
    content = "完成文档核对并修复12处＋L3记账＋2.5.2镜像＋4.9万未回填"
    out = _parse([_item(content)])
    assert len(out) == 1
    assert out[0]["content"] == content
    assert out[0].get("needs_review") == 1
    assert "multi_fact_unresolved" in str(out[0].get("notes") or "")


def test_single_fact_sentence_untouched():
    """只有一条子句 / 无连接词 → 不拆、不打待审。"""
    content = "docker build 又失败了，日志还在刷，先别管"
    out = _parse([_item(content)])
    assert len(out) == 1
    assert out[0]["content"] == content
    assert out[0].get("needs_review") is None


def test_parenthetical_comma_not_treated_as_clause_boundary():
    """括号内的逗号不是分句边界——单条事实带补充说明时不得误拆/误打待审。"""
    content = "还有4.9万条向量待回填（计划，尚未执行）"
    out = _parse([_item(content, modality="planned")])
    assert len(out) == 1
    assert out[0]["content"] == content
    assert not out[0].get("needs_review")


# ---------- 生产默认路径（2.0 schema）同样生效 ----------


def _unit(content: str, *, unit_type: str = "episodic") -> dict:
    return {
        "type": unit_type,
        "scope": "project",
        "certainty": "stated",
        "main_event": {
            "content": content,
            "occurred_at": None,
            "occurred_precision": "unknown",
            "modality": "done",
            "derivation": "fact",
        },
        "facts": [],
        "dimensions": {"primary": "status", "secondary": []},
    }


def test_default_2_0_path_gets_task_postprocess(monkeypatch):
    """默认走 2.0 解析（records_to_items）时，后处理同样挂上——不能只是 1.x 死代码。"""
    monkeypatch.delenv("SGME_L2_SCHEMA", raising=False)
    monkeypatch.setattr(l2_extraction, "_apply_route_guard", lambda items: items)
    text = json.dumps([_unit("完成 T-482（v006 切 active）")], ensure_ascii=False)
    out = l2_extraction._parse_extraction_output(text, DIMS)
    assert len(out) == 1
    assert out[0]["modality"] == "planned"
    assert "task_planned_postprocess" in _markers(out[0])


def test_default_2_0_path_splits_multi_fact(monkeypatch):
    """默认 2.0 路径的单句多事实同样要拆。"""
    monkeypatch.delenv("SGME_L2_SCHEMA", raising=False)
    monkeypatch.setattr(l2_extraction, "_apply_route_guard", lambda items: items)
    text = json.dumps([_unit(MERGE_CONTENT)], ensure_ascii=False)
    out = l2_extraction._parse_extraction_output(text, DIMS)
    assert len(out) >= 2
    assert MERGE_CONTENT not in {o["content"] for o in out}
