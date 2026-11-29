"""v022 提示词契约：causes 端点必须逐字复制 main/facts 原文（W09b，2026-11-08）。

背景
----
dry-run 实测存量 causes 的 from/to 是摘要句，与任何记忆原文精确匹配 0%；W04 映射器
只做确定性文本归一匹配（不新增 LLM 调用），端点对不上就一条 causes 边也建不出来。
v022 在 v021 基础上加硬约束：causes[].from/to 必须逐字复制同一单元 main_event.content
或某条 facts[].content 的完整原文（不摘要/不改写/不拼接/不补标点）；表达不了就不输出。

本测试锁：
1. manifest active 指向 v022（最新登记版本）、sha256 与文件一致、工作副本逐字一致；
2. v022 含硬约束正文、正反例、逐步自检、映射最稳写法与输出要求第 10 条；
3. v022 保留 v021 的 UI/操作反馈口径与 v020 结构硬约束（不因新增版本丢旧约束）；
4. v022 不新增占位符（提示词改动不引入新渲染变量/新 LLM 调用）；
5. v023 及以后默认继承 causes 硬约束（防再次分叉丢失）。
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

# 2.1 世代起点（2026-11-29）：v029 起 L1 输出换成 2.1 结构，2.0 专属锚点（如 causes
# 字段约束）不再适用——世代边界只此一处，版本号来自 manifest 而非硬编码列表。
V2_1_START = 29

# v022 causes 硬约束锚点（缺任一条视为约束丢失）
CAUSES_ANCHORS = (
    "causes 端点必须逐字引用原文",
    "逐字复制",
    "不改写、不摘要、不拼接、不补标点",
    "不输出这条 cause",
    "自检（逐条 cause）",
    "输出前逐条过三问",
    "端点组合只允许三种",
    "完整示例（照此形状输出",
    "推荐写法（映射最稳）",
    "10. causes 的 from/to 必须逐字复制 main_event.content 或某条 facts[].content",
)

# 后续版本（v023+）继承用的稳定锚点：不含 v022 专属措辞（如「三问」在 v023 演进为「五问」）
STABLE_CAUSES_ANCHORS = tuple(
    a for a in CAUSES_ANCHORS if a != "输出前逐条过三问"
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
    approved = [v for v in _versions_at_least(22) if v.get("status") != "candidate"]
    assert approved, "v022 起没有任何已批准版本"
    latest = max(approved, key=lambda v: int(v["version"][1:]))["version"]
    assert active == latest, f"active={active}，期望最新已批准版本 {latest}"
    by_version = {v["version"]: v for v in _versions_at_least(1)}
    assert by_version[active].get("status") != "candidate", (
        f"active={active} 被标为 candidate：未批准的版本不得服役"
    )


def test_v022_registered_and_sha_matches():
    """v022 已登记 manifest，且 sha256 与文件内容一致（防手改后忘记重登记）。"""
    entries = {v["version"]: v for v in _versions_at_least(22)}
    assert "v022" in entries, "manifest 未登记 v022"
    path = PROMPTS_ROOT / entries["v022"]["file"]
    assert path.exists(), f"v022 文件不存在: {path}"
    digest = hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    assert digest == entries["v022"]["sha256"], (
        f"v022 sha256 不一致：manifest={entries['v022']['sha256'][:12]} 实际={digest[:12]}"
    )


def test_working_copy_matches_active_version():
    """工作副本必须与 manifest active 指向的版本逐字一致（防 @working 回退旧口径）。"""
    active = _manifest()["stages"]["l1_extraction"]["active"]
    assert active.startswith("v"), f"active 不是钉版: {active}"
    active_text = (VERSIONS_DIR / f"{active}.txt").read_text(encoding="utf-8")
    working = (PROMPTS_ROOT / "l1_extraction.txt").read_text(encoding="utf-8")
    assert working == active_text, f"工作副本与 active [{active}] 不一致"


@pytest.mark.parametrize("anchor", CAUSES_ANCHORS)
def test_v022_contains_causes_hard_constraint(anchor):
    """v022 必须含 causes 硬约束与自检锚点（逐条断言，坏在哪条一眼可见）。"""
    text = (VERSIONS_DIR / "v022.txt").read_text(encoding="utf-8")
    assert anchor in text, f"v022 缺少 causes 硬约束锚点：{anchor}"


def test_v022_keeps_v021_ui_feedback_rule():
    """v022 不得丢失 v021 的 UI/操作反馈口径（正反例逐字保留）。"""
    text = (VERSIONS_DIR / "v022.txt").read_text(encoding="utf-8")
    for anchor in (
        "一次性 UI/操作反馈",
        "❌ 裸事实：「用户反馈提交按钮黑字看不清，要求改成白色。」",
        "✅ 规则：「深色底黑字对比度不足 → 界面按钮统一白字配实色底，禁用低对比方案。」",
    ):
        assert anchor in text, f"v022 丢失 v021 UI 反馈锚点：{anchor}"


def test_v022_keeps_v020_structural_contract():
    """v022 不得丢失 v020 的结构硬约束与输出要求第 8 条。"""
    text = (VERSIONS_DIR / "v022.txt").read_text(encoding="utf-8")
    for anchor in (
        "结构是硬性的，不是建议",
        "禁止**输出平铺数组",
        "自检：输出前逐个元素确认有 `main_event` / `dimensions` / `route` 三个键",
        "禁止平铺数组——结构错了，2.0 字段全部作废",
    ):
        assert anchor in text, f"v022 丢失 v020 结构约束：{anchor}"


def test_v022_no_new_placeholders():
    """v022 不得新增占位符：占位符集合须与 v021 完全相同（防新渲染变量/新 LLM 调用）。"""

    def placeholders(text: str) -> set[str]:
        return set(re.findall(r"\{\{[a-z_]+\}\}", text))

    v021 = (VERSIONS_DIR / "v021.txt").read_text(encoding="utf-8")
    v022 = (VERSIONS_DIR / "v022.txt").read_text(encoding="utf-8")
    assert placeholders(v022) == placeholders(v021), (
        f"v022 占位符集合变化：{sorted(placeholders(v022) ^ placeholders(v021))}"
    )


def test_later_versions_inherit_causes_hard_constraint():
    """v022 及以后的每个版本都必须保留 causes 硬约束（防再次分叉丢失）。

    例外（2026-11-29 登记）：v029 起口径换到 **SGME 2.1**——L1 输出结构里不再有
    ``causes`` 字段（因果由 L2 单元的 belongs_to/causes 边表承载，见 2.1 判据表与
    T-450 的 route/双轴改造）。锚点是「2.0 输出结构」专属，不是行为约束，故只对
    2.0 世代（v022～v028）适用；2.1 世代的行为约束由 v029 自身的 UI 反馈/去重/
    遗忘条款守护（见 tests/test_prompt_v021_ui_feedback.py 与 v029 正文）。
    """
    versions = [v for v in _versions_at_least(22) if int(v["version"][1:]) < V2_1_START]
    assert versions, "未找到 v022 及以后的 2.0 世代 l1_extraction 版本"
    for item in versions:
        text = (PROMPTS_ROOT / item["file"]).read_text(encoding="utf-8")
        for anchor in STABLE_CAUSES_ANCHORS:
            assert anchor in text, f"{item['version']} 丢失 causes 硬约束稳定锚点：{anchor}"
