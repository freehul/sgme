#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/governance_migrate_rollback.py：migration_log 按 batch_id 整批回退（T-476 残留③）。

默认 **dry-run**：只读校验 + 打印将要回退的条目与 diff，不写任何数据；
显式 ``--apply`` 才执行回退（写还原值 + 审计，迁移台账与审计行一律不删）。

三类拒绝（§10.13「回退前校验目标在此期间未被新链路改写过」）：
- ``batch_not_found``：migration_log 无该批次（批次级，整批拒绝）；
- ``already_rolled_back``：该批次已有 rollback 审计（批次级，二次执行被拒）；
- ``modified_since`` / ``memory_missing`` / ``unsupported_asset_type``：行级，
  该行跳过并计入 rejected，其余行照常回退。

用法::
    python scripts/governance_migrate_rollback.py --batch-id b-20261203
    python scripts/governance_migrate_rollback.py --batch-id b-20261203 --apply
    python scripts/governance_migrate_rollback.py --batch-id b-20261203 --apply --json

退出码：0 = 预演/执行完成；1 = 批次级拒绝（未找到 / 已回退）；2 = 用法或数据不可读。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 允许直接 `python scripts/xxx.py` 时从仓库根导入 sgme
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sgme import config  # noqa: E402
from sgme.operations.governance import (  # noqa: E402
    apply_batch_rollback,
    plan_batch_rollback,
)


def _print_plan(plan: dict) -> None:
    if not plan.get("ok"):
        print(f"[rollback] 拒绝：{plan.get('error')} — {plan.get('message')}")
        return
    print(f"[rollback] 批次 {plan['batch_id']}（dry-run）：共 {plan['total']} 条台账")
    for item in plan["rolled_back"]:
        diff = item.get("diff") or {}
        print(
            f"  将回退 {item['asset_id']}"
            f"（route {diff.get('route', {}).get('from')} → {diff.get('route', {}).get('to')}；"
            f"dimensions {diff.get('dimensions', {}).get('from')} → "
            f"{diff.get('dimensions', {}).get('to')}）"
        )
    for item in plan["no_change"]:
        print(f"  无需回退（已是旧值）：{item['asset_id']}")
    for item in plan["rejected"]:
        print(f"  跳过（{item.get('reason')}）：{item.get('asset_id')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="migration_log 按 batch_id 整批回退（默认 dry-run，--apply 才写）"
    )
    parser.add_argument("--batch-id", required=True, help="要回退的批次号（migration_log.batch_id）")
    parser.add_argument("--data-dir", default=None, help="数据目录（默认 config.DATA_DIR）")
    parser.add_argument("--memory-db", default=None, help="memory.db 路径（缺省 data-dir）")
    parser.add_argument("--apply", action="store_true", help="显式执行回退（缺省只 dry-run）")
    parser.add_argument("--json", action="store_true", help="输出 JSON（机器消费）")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir) if args.data_dir else Path(config.DATA_DIR)
    mem_path = Path(args.memory_db) if args.memory_db else data_dir / "memory.db"
    if not mem_path.is_file():
        print(f"memory.db 不存在: {mem_path}", file=sys.stderr)
        return 2

    import sqlite3

    # dry-run 只读打开（apply 才拿读写句柄；预演路径物理上写不进去）
    uri_mode = "rw" if args.apply else "ro"
    conn = sqlite3.connect(f"file:{mem_path.as_posix()}?mode={uri_mode}", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if args.apply:
            result = apply_batch_rollback(conn, args.batch_id)
        else:
            result = plan_batch_rollback(conn, args.batch_id)
    finally:
        conn.close()

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if args.apply:
            print(f"[rollback] 批次 {args.batch_id} --apply 完成：")
            for asset_id in result.get("applied", []):
                print(f"  已回退 {asset_id}")
            for item in result.get("rejected", []):
                print(f"  跳过（{item.get('reason')}）：{item.get('asset_id')}")
        else:
            _print_plan(result)

    if not result.get("ok") and result.get("error") in (
        "batch_not_found", "already_rolled_back",
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
