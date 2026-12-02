#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""sgme-rules sync：把 rules.yaml 的受管区块同步进 agent 配置文件（D21-26）。

背景
----
铁律只以 ``sgme/resources/rules/rules.yaml`` 为真源（V2.2 §2.5）。各 agent 的
配置文件（AGENTS.md / CLAUDE.md / .cursorrules …）里手抄的规则会随真源演进静默
过期——本脚本把「配置文件里的受管区块」变成可重复生成的派生物：

    <!-- SGME:RULES v1 BEGIN -->
    [SGME 铁律 v1 · 28 条生效 / 36 条] …完整清单：GET /v1/rules?since=1
    <!-- SGME:RULES END -->

只重写区块内，区块外正文不动；区块缺失则追加到文末；标记残缺显式报错。

用法::

    python scripts/sgme_rules_sync.py --print-block            # 只打印区块
    python scripts/sgme_rules_sync.py AGENTS.md CLAUDE.md      # 同步（幂等）
    python scripts/sgme_rules_sync.py --check AGENTS.md        # 只校验，不落盘

退出码：0 = 同步成功/已是最新；1 = --check 下有文件需要同步；2 = 规则集或标记错误。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sgme.engine import rules_sync as rs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sgme-rules",
        description="把 rules.yaml 的受管区块同步进 agent 配置文件（只重写区块内）。",
    )
    parser.add_argument("targets", nargs="*", help="要同步的配置文件路径")
    parser.add_argument("--rules", default=None, help="rules.yaml 路径（默认随包真源）")
    parser.add_argument("--check", action="store_true", help="只校验，不写盘；有过期区块退出 1")
    parser.add_argument("--print-block", action="store_true", help="打印渲染后的受管区块")
    args = parser.parse_args(argv)

    try:
        doc = rs.load_rules(args.rules)
    except rs.RulesError as e:
        print(f"[rules] 加载失败: {e}", file=sys.stderr)
        return 2

    errors = rs.validate_rules(doc)
    if errors:
        print("[rules] 规则集校验失败：", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 2

    block = rs.render_managed_block(doc)
    if args.print_block:
        print(block)

    if not args.targets:
        if args.print_block:
            return 0
        parser.print_help(sys.stderr)
        return 2

    stale = False
    for target in args.targets:
        try:
            action, _text = rs.sync_file(Path(target), block=block, check=args.check)
        except (OSError, rs.RulesError) as e:
            print(f"[rules] {target}: {e}", file=sys.stderr)
            return 2
        print(f"{action}: {target}")
        if action != "unchanged":
            stale = True

    if args.check and stale:
        print("[rules] --check：存在需要同步的受管区块", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
