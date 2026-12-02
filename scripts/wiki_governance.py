#!/usr/bin/env python3
"""scripts/wiki_governance.py：wiki 分类治理 CLI（T-479 / D-62）。

三个子命令，**迁移与索引默认 dry-run**，加 ``--apply`` 才写库：

    python scripts/wiki_governance.py check              # 只读体检报告
    python scripts/wiki_governance.py migrate            # 分类归一计划（零写入）
    python scripts/wiki_governance.py migrate --apply    # 落库（原名存 origin_category tag）
    python scripts/wiki_governance.py index              # 索引页生成计划（零写入）
    python scripts/wiki_governance.py index --apply      # 落库

退出码：0 = 本次动作成功；1 = 体检命中缺陷且显式 ``--fail-on-defects`` /
``--strict-tags``（默认只报告，不拦人）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sgme import wiki_governance
from sgme.data import db


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _run_check(args) -> int:
    conn = db.connect_wiki(args.data_dir)
    try:
        report = wiki_governance.health_report(conn)
    finally:
        conn.close()
    if args.json:
        _print_json(report)
    else:
        print(f"pages={report['total_pages']} active={report['active_pages']}")
        print("分类: " + json.dumps(report["by_category"], ensure_ascii=False))
        print("页型: " + json.dumps(report["by_page_type"], ensure_ascii=False))
        print(
            f"孤立页: {report['orphan_count']}（wiki_links 共 {report['links_total']} 条边）"
        )
        print(
            f"缺类页: {report['missing_category_count']}；未分类: {report['unclassified_count']}"
        )
        print(
            f"tags 问题: {report['tag_issue_count']}；"
            f"受控词表外标签: {report['unknown_tag_count']}"
        )
        if report["unknown_tags"]:
            print(
                "  Top 未知标签: "
                + json.dumps(report["unknown_tags"], ensure_ascii=False)
            )
        cov = report["index_coverage"]
        print(
            f"索引覆盖: {len(cov['present'])}/{len(cov['categories'])}；缺失={cov['missing']}"
        )
        if report["orphan_page_ids"]:
            print("  孤立页样例: " + ", ".join(report["orphan_page_ids"][:10]))
        if report["warning"]:
            print("[WARN] " + report["warning"])
    defects = (
        report["orphan_count"]
        + report["missing_category_count"]
        + report["tag_issue_count"]
    )
    if args.strict_tags:
        defects += report["unknown_tag_count"]
    return 1 if (args.fail_on_defects and defects > 0) else 0


def _run_migrate(args) -> int:
    conn = db.connect_wiki(args.data_dir)
    try:
        report = (
            wiki_governance.apply_category_migration(conn)
            if args.apply
            else wiki_governance.plan_category_migration(conn)
        )
    finally:
        conn.close()
    if args.json:
        _print_json(report)
    else:
        print(
            f"pages={report['total_pages']} would_update={report['would_update']} "
            f"applied={report.get('applied', 0)} apply={report['apply']}"
        )
        print("归一映射:")
        for item in report["mapping"]:
            print(f"  {item['raw']!r} → {item['target']}  ({item['count']} 页)")
        if not report["mapping"]:
            print("  （无旧自由文本 category）")
        print(f"缺类页: {report['missing_category_pages']}（由 check 子命令出清单）")
        if not args.apply:
            print("提示：dry-run（零写入）；加 --apply 才改写 category。")
    return 0


def _run_index(args) -> int:
    conn = db.connect_wiki(args.data_dir)
    try:
        report = wiki_governance.generate_category_indexes(
            conn, apply=args.apply, limit=args.limit
        )
    finally:
        conn.close()
    if args.json:
        _print_json(report)
    else:
        print(
            f"categories={report['categories']} would_write={report['would_write']} "
            f"written={report['written']} skipped={report['skipped']} "
            f"conflicts={report['conflicts']} apply={report['apply']}"
        )
        for item in report["items"]:
            print(
                f"  [{item['action']}] {item['category']} → {item['page_id']}"
                + (
                    f"（列出 {item['listed']}/{item['total']} 页）"
                    if "listed" in item
                    else ""
                )
            )
        if not args.apply:
            print("提示：dry-run（零写入）；加 --apply 才生成索引页。")
        if report["pending_category_migration"]:
            print(
                f"⚠️ 仍有 {report['pending_category_migration']} 页 category 未归一，"
                "索引可能漏收——先跑 `migrate --apply` 再生成索引。"
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="wiki 分类治理（T-479；默认 dry-run）")
    ap.add_argument("--data-dir", default=None, help="数据目录（默认 config.DATA_DIR）")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    sub = ap.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="只读体检（孤立/缺类/tags/索引覆盖）")
    check.add_argument(
        "--fail-on-defects",
        action="store_true",
        help="存在孤立/缺类/tags 结构问题时退出码 1",
    )
    check.add_argument(
        "--strict-tags",
        action="store_true",
        help="词表外标签也计入缺陷（配合 --fail-on-defects）",
    )

    migrate = sub.add_parser(
        "migrate", help="旧自由文本 category → 7 类（默认 dry-run）"
    )
    migrate.add_argument("--apply", action="store_true", help="真正写库")

    index = sub.add_parser("index", help="生成/刷新分类索引页（默认 dry-run）")
    index.add_argument("--apply", action="store_true", help="真正写库")
    index.add_argument(
        "--limit",
        type=int,
        default=wiki_governance.INDEX_LIST_LIMIT,
        help=f"索引页最多列出的页面数（默认 {wiki_governance.INDEX_LIST_LIMIT}）",
    )

    args = ap.parse_args(argv)
    if args.command == "check":
        return _run_check(args)
    if args.command == "migrate":
        return _run_migrate(args)
    return _run_index(args)


if __name__ == "__main__":
    raise SystemExit(main())
