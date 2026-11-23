# -*- coding: utf-8 -*-
"""scripts/eval_baseline_f1.py 的不变量测试（T-444）。

锁死两条纪律：
  1. 辅助字段只来自模型输出，harness 绝不补常量（v026 不输出 memory_type / priority）
  2. 解析失败能分类（真空 / 截断靠 finish_reason 判 / 解析失败）
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import eval_baseline_f1 as baseline  # noqa: E402


class TestParseOutput:
    """模型输出 → JSON 数组。"""

    def test_bare_array(self):
        units, reason = baseline.parse_output('[{"main_event": {"content": "x"}}]')
        assert reason is None
        assert isinstance(units, list) and len(units) == 1

    def test_fenced_array(self):
        fence = chr(96) * 3          # 三反引号围栏，拼出来避免源码里出现围栏记号
        units, reason = baseline.parse_output(
            fence + 'json\n[{"main_event": {"content": "x"}}]\n' + fence
        )
        assert reason is None and len(units) == 1

    def test_empty_output(self):
        units, reason = baseline.parse_output("   ")
        assert units is None and reason == "empty"

    def test_garbage_output(self):
        units, reason = baseline.parse_output("抱歉，我无法完成这个任务")
        assert units is None and reason == "no_array"

    def test_non_array_json(self):
        units, reason = baseline.parse_output('{"main_event": {"content": "x"}}')
        assert units is None and reason == "not_array"


class TestToPredictions:
    """模型 JSON → 评测 predictions（禁止编造辅助字段，T-443）。"""

    def setup_method(self):
        self.dims, self.alias_map, self.names = baseline.build_registry("identity")

    def test_no_fabricated_subsidiary_fields(self):
        units = [{
            "main_event": {"content": "用户喜欢深色模式"},
            "dimensions": {"primary": self.dims[0], "secondary": []},
            "route": "memory",
        }]
        preds = baseline.to_predictions(units, self.alias_map, self.names)
        assert len(preds) == 1
        # v026 不输出这三个字段 → harness 绝不能补 persona / 85 / static
        assert "memory_type" not in preds[0]
        assert "priority" not in preds[0]
        assert "time_velocity" not in preds[0]

    def test_passthrough_when_model_provides_them(self):
        units = [{
            "main_event": {"content": "c"},
            "dimensions": {"primary": self.dims[0]},
            "route": "memory",
            "memory_type": "episodic",
            "priority": 70,
            "time_velocity": "dynamic",
        }]
        pred = baseline.to_predictions(units, self.alias_map, self.names)[0]
        assert pred["memory_type"] == "episodic"
        assert pred["priority"] == 70
        assert pred["time_velocity"] == "dynamic"

    def test_discard_route_filtered(self):
        units = [{
            "main_event": {"content": "c"},
            "dimensions": {"primary": self.dims[0]},
            "route": "discard",
        }]
        assert baseline.to_predictions(units, self.alias_map, self.names) == []

    def test_missing_main_event_skipped(self):
        units = [{"dimensions": {"primary": self.dims[0]}, "route": "memory"}]
        assert baseline.to_predictions(units, self.alias_map, self.names) == []
