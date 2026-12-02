"""v031 提示词契约：2.1 与人相关优先 + 三硬伤修正（2026-12-02）。

背景
----
生产抽检实证 v029 三类硬伤：①任务指令（「完成 T-482」）被写成已完成事实；
②配置描述（「语音只转文字、不朗读」）被幻觉成软遗忘请求；③多个不同主题/时间
的事实被强行合并进同一条记忆。本版在 v029 基座上补「优先提炼与人相关」约束、
收紧任务指令/遗忘触发、禁止跨事件合并，并写明 route 由系统派生。

本测试只锁 v031 的登记与行为锚点：
1. 文件存在、manifest 已登记、sha256 与文件一致（read_text 归一换行口径）；
2. 状态为 candidate，active 仍为 v029（未切版）；
3. 工作副本仍与 v029 逐字一致（v031 不污染现役）；
4. v031 含三硬伤修正与「与人相关优先」的关键约束词。
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml

PROMPTS_ROOT = Path(__file__).resolve().parents[1] / "sgme" / "resources" / "prompts"
MANIFEST = PROMPTS_ROOT / "manifest.yaml"
VERSIONS_DIR = PROMPTS_ROOT / "versions" / "l1_extraction"


def _manifest() -> dict:
    return yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))


def _entry(version: str) -> dict:
    for item in _manifest()["versions"]["l1_extraction"]:
        if item["version"] == version:
            return item
    raise AssertionError(f"manifest 未登记 {version}")


def _read(version: str) -> str:
    return (VERSIONS_DIR / f"{version}.txt").read_text(encoding="utf-8")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_v031_file_exists():
    assert (VERSIONS_DIR / "v031.txt").is_file(), "v031 文件不存在"


def test_v031_registered_with_matching_sha():
    """manifest 已登记 v031，且 sha256 与文件一致（与 PromptStore 同口径）。"""
    item = _entry("v031")
    path = PROMPTS_ROOT / item["file"]
    assert path.is_file(), f"v031 登记路径不存在: {path}"
    assert item["sha256"] == _sha(_read("v031")), "v031 sha256 与文件不一致"


def test_v031_is_candidate_and_active_remains_v029():
    """本批只登记候选：v031 标 candidate，active 仍钉 v029。"""
    stages = _manifest()["stages"]["l1_extraction"]
    assert stages["active"] == "v029", f"active 被改成 {stages['active']}，本批不应切版"
    assert _entry("v031").get("status") == "candidate"


def test_working_copy_still_matches_v029():
    """v031 不得污染工作副本：现役工作副本仍与 v029 逐字一致。"""
    working = (PROMPTS_ROOT / "l1_extraction.txt").read_text(encoding="utf-8")
    assert working == _read("v029"), "工作副本已偏离 v029"


def test_v029_sha_unchanged():
    """基座原件不动：v029 的 sha256 必须仍是 manifest 登记值。"""
    assert _entry("v029")["sha256"] == _sha(_read("v029"))


# 关键约束锚点（缺任一条视为对应修正丢失）
V031_ANCHORS = (
    # 与人相关优先
    "优先提炼关于用户本人",
    "分流到 wiki/skills",
    "不算记忆池主体",
    # 任务指令 ≠ 已完成
    "任务指令 ≠ 已完成事实",
    "modality 不得写 done",
    "modality 不是默认 done",
    "任务指令待执行 pending_task",
    "pending_task",
    # 遗忘触发收紧
    "软遗忘只在明确请求时触发",
    "出现 forget 字样但不指向遗忘请求",
    "是使用约束，不是遗忘请求",
    "不要输出 forget 字段",
    # 跨事件禁合并
    "同一单元不得把两个以上不同时间/不同主题的事实拼进",
    "多事实拆多单元",
    # route 派生说明
    "route 字段由系统按 type/scope 派生",
    "模型不填 route",
)


@pytest.mark.parametrize("anchor", V031_ANCHORS)
def test_v031_contains_required_anchor(anchor):
    assert anchor in _read("v031"), f"v031 缺少约束锚点：{anchor}"


def test_v031_has_no_route_output_field():
    """v029/v031 输出结构无 route 字段：route 由系统派生，模型只填 route_reason。"""
    text = _read("v031")
    assert '"route":' not in text, "v031 不得新增 route 输出字段"
    assert "route 字段由系统按 type/scope 派生" in text


def test_v031_keeps_v029_structural_anchors():
    """v031 必须保留 v029 的 2.1 结构硬约束与既有行为条款。"""
    text = _read("v031")
    for anchor in (
        "结构是硬性的，不是建议",
        "禁止**输出平铺数组",
        "main_event",
        "{{chunk_time}}",
        "{{dimensions}}",
        "{{sunk_refs}}",
        "一次性 UI/操作反馈",
    ):
        assert anchor in text, f"v031 丢失 v029 既有锚点：{anchor}"
