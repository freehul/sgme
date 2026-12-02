# -*- coding: utf-8 -*-
"""tests/test_rules_sync.py：D21-26 铁律单一真源 + managed block 同步。

验收：
1. `sgme/resources/rules/rules.yaml` 可加载、可校验（H 级必须带 verify、id 唯一）；
2. managed block 只含版本号 + 一行摘要 + 拉全文入口（V2.2 §8.2）；
3. `sync_file` 只重写受管区块、可重复跑（幂等）、旧版本区块被替换；
4. `--check` 只报状态不落盘；损坏标记显式报错，不猜；
5. CLI `--print-block` / 同步 / `--check` 退出码符合门禁口径。
"""

from __future__ import annotations

import pytest

from sgme.engine import rules_sync as rs


def test_default_ruleset_loads_and_validates():
    """真实 rules.yaml：版本、数量、H 级 verify 全量自检通过。"""
    doc = rs.load_rules()
    assert doc["version"] == 1
    assert rs.validate_rules(doc) == []
    rules = doc["rules"]
    assert len(rules) == 36
    assert sum(1 for r in rules if r["level"] == "H") == 19
    assert sum(1 for r in rules if r["level"] == "C") == 17
    assert all(
        str(r.get("verify") or "").strip()
        for r in rules
        if r["level"] == "H" and r["status"] == "active"
    )


def test_managed_block_format():
    """区块格式：三行（BEGIN / 摘要 / END），摘要含条数与全文入口。"""
    block = rs.render_managed_block(rs.load_rules())
    lines = block.splitlines()
    assert lines[0] == "<!-- SGME:RULES v1 BEGIN -->"
    assert lines[-1] == "<!-- SGME:RULES END -->"
    assert len(lines) == 3
    assert "GET /v1/rules?since=1" in lines[1]
    assert "条生效" in lines[1]


def test_sync_creates_block_and_is_idempotent(tmp_path):
    """无区块 → 追加；再跑一次 → unchanged（不改动正文）。"""
    target = tmp_path / "AGENTS.md"
    target.write_text("# 项目规则\n\n正文保持不变。\n", encoding="utf-8")
    block = rs.render_managed_block(rs.load_rules())

    action, text = rs.sync_file(target, block=block)
    assert action == "created"
    assert text.startswith("# 项目规则\n\n正文保持不变。\n")
    assert "<!-- SGME:RULES v1 BEGIN -->" in text

    action2, text2 = rs.sync_file(target, block=block)
    assert action2 == "unchanged"
    assert text2 == text


def test_sync_replaces_only_block(tmp_path):
    """已有旧版本区块 → 只替换区块内内容，前后正文原样保留。"""
    target = tmp_path / "CLAUDE.md"
    target.write_text(
        "前文\n<!-- SGME:RULES v0 BEGIN -->\n旧版本内容\n<!-- SGME:RULES END -->\n后文\n",
        encoding="utf-8",
    )
    action, text = rs.sync_file(target, block=rs.render_managed_block(rs.load_rules()))
    assert action == "updated"
    assert "v0" not in text and "旧版本内容" not in text
    assert text.startswith("前文\n") and text.endswith("后文\n")
    assert text.count("<!-- SGME:RULES") == 2  # BEGIN + END 各一次，没有重复区块


def test_check_mode_reports_without_writing(tmp_path):
    """--check 口径：只返回动作，不落盘。"""
    target = tmp_path / "AGENTS.md"
    target.write_text("没有受管区块\n", encoding="utf-8")
    action, _text = rs.sync_file(
        target, block=rs.render_managed_block(rs.load_rules()), check=True
    )
    assert action == "created"
    assert target.read_text(encoding="utf-8") == "没有受管区块\n"


def test_corrupt_markers_rejected(tmp_path):
    """只有 BEGIN 没有 END → 显式报错，不猜覆盖范围。"""
    target = tmp_path / "AGENTS.md"
    target.write_text("<!-- SGME:RULES v1 BEGIN -->\n没有结束标记\n", encoding="utf-8")
    with pytest.raises(rs.RulesError):
        rs.sync_file(target, block=rs.render_managed_block(rs.load_rules()))


def test_validate_rejects_h_without_verify():
    doc = {"version": 1, "levels": {"H": "x", "C": "y"}, "rules": [
        {"id": "H-1", "level": "H", "statement": "x", "status": "active"},
    ]}
    errs = rs.validate_rules(doc)
    assert any("verify" in e for e in errs)


def test_validate_rejects_duplicate_ids_and_bad_level():
    doc = {"version": 1, "levels": {"H": "x", "C": "y"}, "rules": [
        {"id": "H-1", "level": "H", "statement": "x", "status": "active", "verify": "x"},
        {"id": "H-1", "level": "C", "statement": "y", "status": "active"},
        {"id": "X-1", "level": "X", "statement": "z", "status": "active"},
    ]}
    errs = rs.validate_rules(doc)
    assert any("重复" in e for e in errs)
    assert any("level" in e for e in errs)


def test_validate_rejects_revoked_without_reason():
    doc = {"version": 1, "levels": {"H": "x", "C": "y"}, "rules": [
        {"id": "C-1", "level": "C", "statement": "x", "status": "revoked"},
    ]}
    assert any("revoked" in e for e in rs.validate_rules(doc))


def test_cli_check_exit_codes(tmp_path, capsys):
    """CLI：--print-block 退出 0；同步后 --check 0；区块过期 --check 1。"""
    from scripts import sgme_rules_sync as cli

    assert cli.main(["--print-block"]) == 0
    assert "SGME:RULES v1 BEGIN" in capsys.readouterr().out

    target = tmp_path / "AGENTS.md"
    target.write_text("正文\n", encoding="utf-8")
    assert cli.main([str(target)]) == 0
    assert cli.main(["--check", str(target)]) == 0

    target.write_text("正文被改回旧状态\n", encoding="utf-8")
    assert cli.main(["--check", str(target)]) == 1
