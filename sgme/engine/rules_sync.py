# -*- coding: utf-8 -*-
"""engine/rules_sync.py：D21-26 铁律单一真源 + managed block 同步。

定位
----
``sgme/resources/rules/rules.yaml`` 是铁律的**唯一真源**（V2.2 §2.5 / §8.2）。
agent 配置文件（AGENTS.md / CLAUDE.md / .cursorrules …）不手抄规则全文，只保留
一个由本模块生成/校验的受管区块：

    <!-- SGME:RULES v{N} BEGIN -->
    [SGME 铁律 v{N} · X 条生效 / Y 条] …完整清单：GET /v1/rules?since={N}
    <!-- SGME:RULES END -->

纪律
----
- 区块内只放**版本号 + 一行摘要 + 拉全文入口**——配置里出现规则全文即视为漂移；
- ``sync_file`` 只重写区块内，区块外正文一字不动，可重复跑（幂等）；
- 只有 BEGIN 或只有 END → 显式报错，不猜覆盖范围；
- H 级 active 规则必须带 ``verify``，填不出就降 C（``validate_rules`` 拦）；
- 删除不物理删：标 ``revoked: {at, by, reason}``（校验器强制三字段）。

CLI：``python scripts/sgme_rules_sync.py [--check] [--print-block] <配置文件...>``
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

#: 真源默认路径：``sgme/resources/rules/rules.yaml``（随包分发）
DEFAULT_RULES_PATH: Path = (
    Path(__file__).resolve().parent.parent / "resources" / "rules" / "rules.yaml"
)

#: 受管区块标记（V2.2 §8.2 原文格式）
_BEGIN_RE = re.compile(r"<!--\s*SGME:RULES v(\d+)\s+BEGIN\s*-->")
_END_MARK = "<!-- SGME:RULES END -->"

#: 规则状态三值（proposed 未生效、revoked 已撤销）
_STATUS_VALUES = ("active", "proposed", "revoked")
_LEVEL_VALUES = ("H", "C")


class RulesError(ValueError):
    """规则集/受管区块结构错误（不猜、不静默修复）。"""


def load_rules(path: str | Path | None = None) -> dict[str, Any]:
    """加载 rules.yaml（默认随包真源）；结构非法直接抛 ``RulesError``。"""
    rules_path = Path(path) if path is not None else DEFAULT_RULES_PATH
    if not rules_path.is_file():
        raise RulesError(f"规则真源不存在: {rules_path}")
    try:
        doc = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:  # 缩进/冒号错误不该被当成空规则集
        raise RulesError(f"规则真源 YAML 解析失败: {e}") from e
    if not isinstance(doc, dict):
        raise RulesError("规则真源根节点必须是映射")
    return doc


def validate_rules(doc: dict[str, Any]) -> list[str]:
    """校验规则集结构，返回错误文案列表（空列表 = 通过）。

    门禁口径（V2.2 §8.1 / §8.3）：H 级 active 必须带 verify；id 唯一；
    level/status 只认枚举值；revoked 必须带 at/by/reason；supersedes 指向必须存在。
    """
    if not isinstance(doc, dict):
        return ["规则真源根节点必须是映射"]

    errors: list[str] = []
    version = doc.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version <= 0:
        errors.append("version 必须是正整数")

    levels = doc.get("levels")
    for level in _LEVEL_VALUES:
        if not isinstance(levels, dict) or level not in levels:
            errors.append(f"levels 缺 {level} 级定义")

    rules = doc.get("rules")
    if not isinstance(rules, list) or not rules:
        errors.append("rules 必须是非空列表")
        return errors

    seen: set[str] = set()
    dup: set[str] = set()
    for i, rule in enumerate(rules):
        where = f"rules[{i}]"
        if not isinstance(rule, dict):
            errors.append(f"{where} 必须是映射")
            continue
        rid = str(rule.get("id") or "").strip()
        if not rid:
            errors.append(f"{where} 缺 id")
        elif rid in seen:
            dup.add(rid)
        else:
            seen.add(rid)

        level = str(rule.get("level") or "").strip()
        if level not in _LEVEL_VALUES:
            errors.append(f"{rid or where} level 非法: {level!r}（只认 H/C）")

        if not str(rule.get("statement") or "").strip():
            errors.append(f"{rid or where} statement 为空")

        status = str(rule.get("status") or "").strip()
        if status not in _STATUS_VALUES:
            errors.append(f"{rid or where} status 非法: {status!r}")

        if level == "H" and status == "active" and not str(rule.get("verify") or "").strip():
            errors.append(f"{rid or where} H 级 active 规则必须带 verify")

        if status == "revoked":
            revoked = rule.get("revoked")
            if not isinstance(revoked, dict) or not all(
                str(revoked.get(k) or "").strip() for k in ("at", "by", "reason")
            ):
                errors.append(f"{rid or where} revoked 必须含 at/by/reason")

    for rid in sorted(dup):
        errors.append(f"规则 id 重复: {rid}")

    for rule in rules:
        if not isinstance(rule, dict):
            continue
        rid = str(rule.get("id") or "").strip()
        sup = rule.get("supersedes")
        refs = [sup] if isinstance(sup, str) else list(sup or [])
        for ref in refs:
            ref = str(ref or "").strip()
            if ref and ref not in seen:
                errors.append(f"{rid or '?'} supersedes 指向不存在的规则: {ref}")

    return errors


def active_rules(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """取生效规则（status=active）。"""
    return [r for r in doc.get("rules") or [] if isinstance(r, dict) and r.get("status") == "active"]


def render_managed_block(doc: dict[str, Any]) -> str:
    """渲染受管区块：三行（BEGIN / 一行摘要 / END），不含规则全文。"""
    version = doc.get("version")
    rules = doc.get("rules") or []
    active = active_rules(doc)
    h_active = sum(1 for r in active if r.get("level") == "H")
    c_active = sum(1 for r in active if r.get("level") == "C")
    summary = (
        f"[SGME 铁律 v{version} · {len(active)} 条生效 / {len(rules)} 条] "
        f"H {h_active} 条硬约束 · C {c_active} 条行为约定；"
        f"完整清单：GET /v1/rules?since={version}"
    )
    return "\n".join([
        f"<!-- SGME:RULES v{version} BEGIN -->",
        summary,
        _END_MARK,
    ])


def apply_block(text: str, block: str) -> tuple[str, str]:
    """把受管区块写进文本，返回 ``(新文本, 动作)``；动作 ∈ created/updated/unchanged。

    只替换从 BEGIN 标记到 END 标记之间的内容；标记缺失 → 追加到文末；
    只有一半标记 → 抛 ``RulesError``（损坏的区块不猜覆盖范围）。
    """
    begin = _BEGIN_RE.search(text)
    end_pos = text.find(_END_MARK)

    if begin and end_pos != -1:
        if end_pos < begin.end():
            raise RulesError("受管区块 END 标记在 BEGIN 之前")
        new_text = text[: begin.start()] + block + text[end_pos + len(_END_MARK):]
        return new_text, ("unchanged" if new_text == text else "updated")

    if begin or end_pos != -1:
        raise RulesError("受管区块标记不完整（BEGIN/END 必须成对出现），拒绝猜测覆盖范围")

    base = text.rstrip("\n")
    new_text = (base + "\n\n" if base else "") + block + "\n"
    return new_text, "created"


def sync_file(
    path: str | Path,
    *,
    block: str | None = None,
    rules_path: str | Path | None = None,
    check: bool = False,
) -> tuple[str, str]:
    """同步一个配置文件的受管区块，返回 ``(动作, 结果文本)``。

    ``check=True`` 只计算动作、不写盘（供 CI / pre-push 门禁使用）。
    文件不存在时按空文本处理（创建区块，不创建整份配置）。
    """
    target = Path(path)
    if block is None:
        block = render_managed_block(load_rules(rules_path))
    text = target.read_text(encoding="utf-8") if target.is_file() else ""
    new_text, action = apply_block(text, block)
    if not check and action != "unchanged":
        target.write_text(new_text, encoding="utf-8")
    return action, new_text


__all__ = [
    "DEFAULT_RULES_PATH",
    "RulesError",
    "active_rules",
    "apply_block",
    "load_rules",
    "render_managed_block",
    "sync_file",
    "validate_rules",
]
