"""v021 提示词契约：一次性 UI/操作反馈的提炼口径（W09，2026-11-08）。

背景
----
生产 40,718 条 active 记忆里，按钮/黑白相关 93 条，抽样 20 条中 11 条是裸事实
（"用户反馈提交按钮黑字看不清，要求改成白色"），只有 9 条带 l2_facts_json、更少的
带 causes。v021 在「什么不是记忆」增加第 4 类：一次性 UI/操作反馈本身不记；形成
可复用规则/标准时只记规则并写清「原因 → 结论」；项目设计决策/长期偏好按决策记录；
用户明确要求记住的例外照记。

本测试只锁 v021 的行为契约（不复用其他文件的断言集，避免与既有 v020 契约测试耦合）：
1. manifest active 指向 v021，且 v021 已登记、sha256 与文件一致；
2. 工作副本与 v021 逐字一致（防 @working 回退）；
3. v021 含第 4 类判据与 2 组正反例（裸事实 vs 规则/决策）；
4. v021 不新增占位符——提示词改动不得引入新的渲染变量/新 LLM 调用；
5. v022 及以后默认继承该口径（防再次分叉丢失，与 v020 结构硬约束同一模式）。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
import yaml

PROMPTS_ROOT = Path(__file__).resolve().parents[1] / "sgme" / "resources" / "prompts"
MANIFEST = PROMPTS_ROOT / "manifest.yaml"
VERSIONS_DIR = PROMPTS_ROOT / "versions" / "l1_extraction"

# 2.1 世代起点（2026-11-29）：v029 起换 2.1 输出结构，2.0 专属字段锚点（facts type=约束 /
# causes from→to）不再适用；行为判据改由 v029 正文的行为条款守护。
V2_1_START = 29

# 第 4 类判据 + 2 组正反例的锚点（缺任一条视为口径丢失）
UI_FEEDBACK_ANCHORS = (
    "一次性 UI/操作反馈",
    "本身不产出记忆",
    "原因 → 结论",
    "`facts`（`type=约束`）",
    "`causes`（`from` = 原因，`to` = 结论）",
    "项目设计决策 / 长期偏好",
    "用户**明确要求记住**",
    "❌ 裸事实：「用户反馈提交按钮黑字看不清，要求改成白色。」",
    "✅ 规则：「深色底黑字对比度不足 → 界面按钮统一白字配实色底，禁用低对比方案。」",
    "❌ 裸事实：「用户让把左栏改成上下两栏。」",
    "✅ 决策：「AIRDT 左栏采用上下两栏：上部项目操作/列表，下部导航。」",
)


def _manifest() -> dict:
    return yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))


def _versions_at_least(minimum: int) -> list[dict]:
    out = []
    for item in _manifest()["versions"]["l1_extraction"]:
        tag = item["version"]
        assert tag.startswith("v") and tag[1:].isdigit(), f"非法版本号 {tag}"
        if int(tag[1:]) >= minimum:
            out.append(item)
    return out


def test_manifest_active_is_latest_approved():
    """active 指向最新**已批准**登记版本（T-411，2026-11-18 口径变更）。

    原口径「active == 最新登记版本」在「登记了新版本但用户决定暂不定稿」时会误红。
    现口径：登记但未批准的版本在 manifest 里标 `status: candidate`，不参与本条判定；
    发布决策仍由 manifest diff 体现（改 active 或去 candidate 都是显式改动）。
    强度不减：active 落后于最新已批准版本、或 active 自己被标成 candidate，都会红。
    """
    manifest = _manifest()
    active = manifest["stages"]["l1_extraction"]["active"]
    approved = [v for v in _versions_at_least(21) if v.get("status") != "candidate"]
    assert approved, "v021 起没有任何已批准版本"
    latest = max(approved, key=lambda v: int(v["version"][1:]))["version"]
    assert active == latest, f"active={active}，期望最新已批准版本 {latest}"
    by_version = {v["version"]: v for v in _versions_at_least(1)}
    assert by_version[active].get("status") != "candidate", (
        f"active={active} 被标为 candidate：未批准的版本不得服役"
    )


def test_v021_registered_and_sha_matches():
    """v021 已登记 manifest，且 sha256 与文件内容一致（防手改后忘记重登记）。"""
    entries = {v["version"]: v for v in _versions_at_least(21)}
    assert "v021" in entries, "manifest 未登记 v021"
    path = PROMPTS_ROOT / entries["v021"]["file"]
    assert path.exists(), f"v021 文件不存在: {path}"
    digest = hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    assert digest == entries["v021"]["sha256"], (
        f"v021 sha256 不一致：manifest={entries['v021']['sha256'][:12]} 实际={digest[:12]}"
    )


def test_working_copy_matches_active_version():
    """工作副本必须与 manifest active 指向的版本逐字一致（否则 @working 会回退成旧口径）。

    v021 交付时 active=v021；v022 起 active 前移，本断言跟随 manifest，
    避免每加一个版本就改坏旧交付测试（v021 文件本身的锚点由下方参数化用例锁定）。
    """
    active = _manifest()["stages"]["l1_extraction"]["active"]
    assert active.startswith("v"), f"active 不是钉版: {active}"
    active_text = (PROMPTS_ROOT / "versions" / "l1_extraction" / f"{active}.txt").read_text(encoding="utf-8")
    working = (PROMPTS_ROOT / "l1_extraction.txt").read_text(encoding="utf-8")
    assert working == active_text, f"工作副本与 active [{active}] 不一致"


@pytest.mark.parametrize("anchor", UI_FEEDBACK_ANCHORS)
def test_v021_contains_ui_feedback_rule(anchor):
    """v021 必须含第 4 类判据与正反例锚点（逐条断言，坏在哪条一眼可见）。"""
    text = (VERSIONS_DIR / "v021.txt").read_text(encoding="utf-8")
    assert anchor in text, f"v021 缺少 UI/操作反馈口径锚点：{anchor}"


def test_v021_keeps_v020_structural_contract():
    """v021 不得丢失 v020 的结构硬约束与输出要求第 8 条。"""
    text = (VERSIONS_DIR / "v021.txt").read_text(encoding="utf-8")
    for anchor in (
        "结构是硬性的，不是建议",
        "禁止**输出平铺数组",
        "自检：输出前逐个元素确认有 `main_event` / `dimensions` / `route` 三个键",
        "禁止平铺数组——结构错了，2.0 字段全部作废",
    ):
        assert anchor in text, f"v021 丢失 v020 结构约束：{anchor}"


def test_v021_no_new_placeholders():
    """v021 不得新增占位符：占位符集合须与 v020 完全相同（防新渲染变量/新 LLM 调用）。"""

    def placeholders(text: str) -> set[str]:
        return set(re.findall(r"\{\{[a-z_]+\}\}", text))

    v020 = (VERSIONS_DIR / "v020.txt").read_text(encoding="utf-8")
    v021 = (VERSIONS_DIR / "v021.txt").read_text(encoding="utf-8")
    assert placeholders(v021) == placeholders(v020), (
        f"v021 占位符集合变化：{sorted(placeholders(v021) ^ placeholders(v020))}"
    )


def test_later_versions_inherit_ui_feedback_rule():
    """v021 及以后的每个版本都必须保留 UI/操作反馈口径（防再次分叉丢失）。

    世代边界（2026-11-29 登记）：v029 起换 **SGME 2.1** 输出结构，锚点里的
    ``facts（type=约束）`` 与 ``causes（from/to）`` 两个字段已整体退场（因果由 L2 边表
    承载），故 2.0 专属措辞只对 v021～v028 适用；2.1 世代改由**行为条款**守护同一口径
    （见下方 test_v029_keeps_ui_feedback_behavior_2_1）——判据不变，只是结构变了。
    """
    versions = [v for v in _versions_at_least(21) if int(v["version"][1:]) < V2_1_START]
    assert versions, "未找到 v021 及以后的 2.0 世代 l1_extraction 版本"
    for item in versions:
        text = (PROMPTS_ROOT / item["file"]).read_text(encoding="utf-8")
        for anchor in UI_FEEDBACK_ANCHORS:
            assert anchor in text, f"{item['version']} 丢失 UI/操作反馈锚点：{anchor}"


def test_v029_keeps_ui_feedback_behavior_2_1():
    """2.1 世代（v029+）用行为条款守住「一次性 UI 反馈本身不记」这条判据。

    这条是行为口径，不随结构走：v029 若丢了它，本地小模型会把「按钮改成白色」
    这类单次操作记成记忆（v021 立此条时的原始动机）。
    """
    text = (VERSIONS_DIR / "v029.txt").read_text(encoding="utf-8")
    assert "一次性 UI/操作反馈" in text, "v029 丢失一次性 UI/操作反馈判据"
    assert "本身不记" in text, "v029 未写明一次性 UI 反馈本身不记"
    assert "原因 → 结论" in text, "v029 未要求沉淀时只记「原因 → 结论」"
