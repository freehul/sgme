#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/governance_check.py：四模块治理体检（T-476，设计总纲 §10.13）。

默认**只读报告**：六项体检结果打印到 stdout，不建表、不改库、不删数据。
体检结果进「治理待办」，由人工按报告处置。

用法:
    python scripts/governance_check.py
    python scripts/governance_check.py --data-dir data --json
    python scripts/governance_check.py --rules sgme/resources/rules/rules.yaml
    python scripts/governance_check.py --fail-on-issues   # CI：有问题 exit 1

退出码：0 = 报告产出（默认即使有问题也 0）；1 = --fail-on-issues 且有问题；
2 = 用法/数据目录不可读。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

# 允许直接 `python scripts/xxx.py` 时从仓库根导入 sgme
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sgme import config  # noqa: E402
from sgme.operations.governance import run_checks  # noqa: E402


def _open_ro(path: Path | None) -> sqlite3.Connection | None:
    """只读打开 SQLite；文件不存在/不可读 → None（体检报告标 unavailable）。"""
    if path is None:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _print_report(report: dict, limit: int) -> None:
    print(f"SGME 四模块治理体检 · {report['generated_at']}")
    for check in report["checks"]:
        status = check["status"]
        label = {
            "ok": "通过", "issues": "有问题", "unavailable": "未检查",
            "error": "错误",
        }.get(status, status)
        print(f"\n[{label}] {check['title']}（{check['count']} 项）")
        if check.get("note"):
            print(f"  说明：{check['note']}")
        for item in (check.get("items") or [])[:limit]:
            rid = item.get("id") or item.get("rule_id") or item.get("module") or "?"
            extra = item.get("field") or item.get("reason") or ""
            title = item.get("title") or item.get("excerpt") or ""
            print(f"  · {rid}" + (f" · {extra}" if extra else "")
                  + (f" · {title}" if title else ""))
        if check["count"] > len((check.get("items") or [])[:limit]):
            print(f"  … 其余 {check['count'] - len(check.get('items') or [])} 项见报告计数")
    print("\n按资产：" + " / ".join(
        f"{k} {v}" for k, v in report["by_asset"].items()
    ))
    print(f"合计：{report['total_issues']} 项待治理")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="四模块治理体检（默认只读报告，不改任何数据）"
    )
    parser.add_argument("--data-dir", default=None,
                        help="数据目录（默认 config.DATA_DIR）")
    parser.add_argument("--memory-db", default=None, help="memory.db 路径（缺省 data-dir）")
    parser.add_argument("--wiki-db", default=None, help="wiki.db 路径（缺省 data-dir）")
    parser.add_argument("--skills-db", default=None, help="skills.db 路径（缺省 data-dir）")
    parser.add_argument("--rules", default=None, help="rules.yaml 路径（默认随包真源）")
    parser.add_argument("--limit", type=int, default=20, help="每项明细样例上限（默认 20）")
    parser.add_argument("--json", action="store_true", help="输出 JSON（机器消费）")
    parser.add_argument("--fail-on-issues", action="store_true",
                        help="有任一问题 → exit 1（CI 用）")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir) if args.data_dir else Path(config.DATA_DIR)
    if not data_dir.is_dir():
        print(f"数据目录不可读: {data_dir}", file=sys.stderr)
        return 2
    mem_path = Path(args.memory_db) if args.memory_db else data_dir / "memory.db"
    wiki_path = Path(args.wiki_db) if args.wiki_db else data_dir / "wiki.db"
    skills_path = Path(args.skills_db) if args.skills_db else data_dir / "skills.db"

    conns = [_open_ro(mem_path), _open_ro(wiki_path), _open_ro(skills_path)]
    try:
        report = run_checks(
            mem_conn=conns[0], wiki_conn=conns[1], skills_conn=conns[2],
            rules_path=args.rules, sample_limit=max(1, args.limit),
        )
    finally:
        for c in conns:
            if c is not None:
                c.close()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_report(report, max(1, args.limit))
    if args.fail_on_issues and report["total_issues"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
