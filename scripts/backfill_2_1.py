# -*- coding: utf-8 -*-
"""scripts/backfill_2_1.py：2.1 存量数据回填编排脚本（**默认 dry-run，零写入**）。

背景（2.1.0 基线 / AI-INSTALL O3 升级步骤）
----------------------------------------
2.1.0 schema 已就位（六列/四列均已 ALTER），但存量行缺新列**值**：
- ``wiki_pages``：出处与时间列缺值（存量 1,203 页）——由
  ``scripts/wiki_backfill_2_1.py``（本仓库同目录逻辑模块）规划并回填；
- ``skills``：raw_md 四列缺值——**委托复用** ``scripts/skills_backfill_raw_md.py``
  的核心函数（build_report / apply_backfill / apply_guards，只 import 不复制逻辑，
  该文件 CLI 行为零改动），避免两套实现漂移。

用法
----
    python scripts/backfill_2_1.py <target_dir>                 # dry-run（默认，零写入）
    python scripts/backfill_2_1.py <target_dir> --apply         # 真写（wiki 先自动备份）
    python scripts/backfill_2_1.py <target_dir> --wiki-only     # 只跑 wiki 回填
    python scripts/backfill_2_1.py <target_dir> --skills-only   # 只跑 skills 回填

两阶段纪律：先 dry-run 看将变更行数与样例，确认后再 ``--apply``。
--apply 前自动把 wiki.db 备份成 ``wiki.db.bak-<YYYYMMDD-HHMMSS>``（拷贝不删）。

⚠️ memory 硬排除：memory 库 2.1 无需回填，本脚本**永不连接 memory.db**，
全程不 import memory 写路径（sgme.data.memory_dao 等）——见常量
``MEMORY_DB_NAME`` 处注释与测试 tests/test_backfill_2_1.py 的连接监视断言。

护栏
----
- 目标目录必须显式传参（绝不默认指向生产路径）；生产路径黑名单 /
  SGME_HOME 拒绝复用 ``scripts/init_db.py`` 的同一实现（单一真相）；
- dry-run 用只读连接（URI mode=ro），目标库 mtime / sha 不变；
- wiki 单事务 + 幂等谓词（``WHERE time_kind IS NULL AND origin_json IS NULL``），
  --apply 失败整体 ROLLBACK。

退出码：0 = 正常；1 = 数据异常（skills 三清单计数对不上）；2 = 用法/护栏拒绝。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

# 允许直接 `python scripts/xxx.py` 时从仓库根导入 sgme
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import wiki_backfill_2_1 as wb  # noqa: E402
# 护栏单一真相：生产路径黑名单 / SGME_HOME 判定复用 init_db 的实现（不复制黑名单）
from scripts.init_db import _is_prod_path  # noqa: E402
# skills 回填委托复用（只 import，不复制逻辑；其 CLI 行为零改动）
from scripts.skills_backfill_raw_md import apply_backfill, apply_guards, build_report  # noqa: E402

#: 各库文件名（相对 target_dir）。
#: ⚠️ memory 库 2.1 无需回填，本脚本永不连接 memory.db——这里列出
#: memory.db 仅为文档对照，代码路径中不存在任何打开它的分支。
WIKI_DB_NAME = "wiki.db"
SKILLS_DB_NAME = "skills.db"
MEMORY_DB_NAME = "memory.db"  # 仅供文档对照；本脚本任何代码路径都不打开它

#: dry-run 样例打印上限（全量计数始终打印）
MAX_SAMPLES = 5


def _open_ro(db_path: Path) -> sqlite3.Connection:
    """只读连接（URI mode=ro）：dry-run 绝不改动目标库。"""
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _open_rw(db_path: Path) -> sqlite3.Connection:
    """读写连接（--apply 用；调用方负责先备份）。"""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def run_wiki(target: Path, *, apply: bool) -> int:
    """wiki_pages 回填：dry-run 规划打印 / --apply 备份+事务写入。返回退出码。"""
    wiki_path = target / WIKI_DB_NAME
    if not wiki_path.is_file():
        print(f"[backfill_2_1] 拒绝：{wiki_path} 不存在（目标目录不是 2.1.0 布局）",
              file=sys.stderr)
        return 2

    if not apply:
        # dry-run：只读连接规划，零写入
        conn = _open_ro(wiki_path)
        try:
            plan = wb.plan_wiki_backfill(conn)
        finally:
            conn.close()
        print(f"[backfill_2_1] wiki dry-run（库: {wiki_path}，零写入）")
        wb.print_plan(plan)
        return 0

    # --apply：先整文件备份（不删原库），再单事务写入
    bak = wb.backup_wiki_db(wiki_path)
    print(f"[backfill_2_1] wiki.db 已备份: {bak.name}")
    conn = _open_rw(wiki_path)
    try:
        plan = wb.plan_wiki_backfill(conn)
        wb.print_plan(plan)
        result = wb.apply_wiki_backfill(conn, plan)
    finally:
        conn.close()
    print(f"[backfill_2_1] wiki 回填完成: 更新 {result['updated']} 行，"
          f"跳过（已被抢先回填）{result['skipped']} 行")
    return 0


def run_skills(target: Path, *, apply: bool) -> int:
    """skills 回填：**委托复用** skills_backfill_raw_md 核心函数。返回退出码。"""
    skills_path = target / SKILLS_DB_NAME
    if not skills_path.is_file():
        print(f"[backfill_2_1] 拒绝：{skills_path} 不存在（目标目录不是 2.1.0 布局）",
              file=sys.stderr)
        return 2

    report = build_report(skills_path, apply=apply)
    counts = report["counts"]
    print(f"[backfill_2_1] skills {'--apply' if apply else 'dry-run'}"
          f"（库: {skills_path}，委托 skills_backfill_raw_md）")
    print(f"  总行数: {report['total']}  complete={counts['complete']}"
          f"  mismatch（仅标 drift）={counts['mismatch']}"
          f"  missing_source（由列重建）={counts['missing_source']}")
    for bucket in ("complete", "mismatch", "missing_source"):
        for item in report["items"][bucket][:MAX_SAMPLES]:
            print(f"    - [{bucket}] {item['name']}: {item['reason']}")

    if not apply:
        print("[backfill_2_1] skills dry-run 完成：目标库未写入")
        return 0 if report["counts_sum_matches_total"] else 1

    # --apply：沿用被委托实现的四道闸（--db 显式=True 已由本 CLI 保证；NAS/生产路径闸保留）
    problems = apply_guards(skills_path, explicit_db=True, assume_yes=True)
    if problems:
        print("[backfill_2_1] 拒绝执行 skills --apply：", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 2
    result = apply_backfill(skills_path, report)
    print(f"[backfill_2_1] skills 回填完成: 回填 {result['written']} 行，"
          f"标 drift {result['marked_drift']} 行")
    return 0 if report["counts_sum_matches_total"] else 1


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：dry-run 默认 / --apply 两阶段 / --wiki-only 与 --skills-only 互斥。"""
    parser = argparse.ArgumentParser(
        description="2.1 存量回填（wiki + skills；默认 dry-run 零写入；永不连接 memory.db）",
    )
    parser.add_argument("target_dir", help="目标目录（显式传参；绝不默认指向生产路径）")
    parser.add_argument(
        "--apply", action="store_true",
        help="真写库（默认 dry-run；wiki.db 先自动备份为 wiki.db.bak-<时间戳>）",
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--wiki-only", action="store_true", help="只跑 wiki_pages 回填")
    scope.add_argument("--skills-only", action="store_true", help="只跑 skills 回填")
    args = parser.parse_args(argv)

    target = Path(args.target_dir)

    # 护栏：生产路径 / SGME_HOME（与 init_db.py 同一实现，单一真相）
    prod_reason = _is_prod_path(target)
    if prod_reason:
        print(f"[backfill_2_1] 拒绝执行：{prod_reason}", file=sys.stderr)
        return 2

    run_wiki_scope = not args.skills_only
    run_skills_scope = not args.wiki_only

    if run_wiki_scope:
        rc = run_wiki(target, apply=args.apply)
        if rc != 0:
            return rc
    if run_skills_scope:
        rc = run_skills(target, apply=args.apply)
        if rc != 0:
            return rc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
