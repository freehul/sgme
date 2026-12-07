# -*- coding: utf-8 -*-
"""scripts/migrate_role_metrics_out.py：D-74 测量快照迁出角色卡（T-494）。

背景：`save_metrics` 过去把 `extensions.sgme_metrics` 写进 `roles/<id>.json`，
而 `roles/` 是**入库文件** → 每跑一次基线就产生一次 git 改动，并把 provider /
模型名带进公开仓。T-494 起落点改为 `data/role_metrics/<id>.json`（`/data/` 已
整体 gitignore，不入库）。

本脚本做一次性搬迁，**无损顺序**：
    写入目标 → 读回与源盒子逐键比对 → 完全相等 → 才从角色卡删除

安全规则：
- 默认 **dry-run**，只打印清单；`--apply` 才写
- 目标文件已存在 → **一律不删源**，报「冲突」并计入汇总
- 盒子非 dict / 写入失败 / 读回不一致 → 中止该卡、保留原卡
- 半文件防护：先写 `<id>.json.tmp` 再 `os.replace` 原子替换
- 中断可重跑：目标已存在的卡会报冲突，不会丢数据

**副作用预告**：删除源键后调 `roles_mod.save_role`，它会刷新角色卡
`data.updated_at`（`care/roles.py:307`）。这是既有行为，迁移接受它——
dry-run 会在清单里标出「将刷新 updated_at」。

用法：
    python scripts/migrate_role_metrics_out.py            # dry-run
    python scripts/migrate_role_metrics_out.py --apply    # 真执行
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sgme import config as sgme_config          # noqa: E402
from sgme.care import roles as roles_mod        # noqa: E402

METRICS_KEY = roles_mod.METRICS_EXT_KEY


def _cards() -> list[Path]:
    rd = Path(sgme_config.ROLES_DIR)
    if not rd.exists():
        return []
    return sorted(p for p in rd.glob("*.json") if not p.name.endswith(".bak"))


def _box_of(card: dict) -> dict | None:
    ext = (card.get("data") or {}).get("extensions")
    if not isinstance(ext, dict):
        return None
    box = ext.get(METRICS_KEY)
    return box if isinstance(box, dict) else None


def main() -> int:
    ap = argparse.ArgumentParser(description="把角色卡内的 sgme_metrics 迁到 data/role_metrics/")
    ap.add_argument("--apply", action="store_true", help="真执行（默认 dry-run）")
    args = ap.parse_args()

    roles_dir = Path(sgme_config.ROLES_DIR)
    metrics_dir = Path(sgme_config.ROLE_METRICS_DIR)
    print(f"roles_dir  = {roles_dir}")
    print(f"metrics_dir= {metrics_dir}   （/data/ 已 gitignore，不入库）")
    print(f"模式       = {'APPLY' if args.apply else 'DRY-RUN'}\n")

    migrated = skipped = conflicts = failed = 0

    for fp in _cards():
        role_id = fp.stem
        card = roles_mod.get_role(roles_dir, role_id)
        if card is None:
            print(f"  [fail] {role_id}: 角色卡读取失败")
            failed += 1
            continue

        box = _box_of(card)
        if box is None:
            print(f"  [skip] {role_id}: 角色卡内无 {METRICS_KEY}")
            skipped += 1
            continue

        target = metrics_dir / f"{role_id}.json"
        size = len(json.dumps(box, ensure_ascii=False))
        if target.exists():
            print(f"  [conflict] {role_id}: 目标已存在 {target.name}（{size}B）→ 不删源，请人工核对")
            conflicts += 1
            continue

        print(f"  [plan] {role_id}: 盒子 {size}B → {target}（会刷新 data.updated_at）")
        if not args.apply:
            migrated += 1
            continue

        # 1) 原子写入目标
        tmp = metrics_dir / f"{role_id}.json.tmp"
        try:
            metrics_dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(box, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, target)
        except OSError as exc:
            print(f"  [fail] {role_id}: 写目标失败 {exc}（保留原卡）")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            failed += 1
            continue

        # 2) 读回逐键比对，相等才删源
        try:
            back = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"  [fail] {role_id}: 目标读回失败 {exc}（保留原卡，目标已写需人工核）")
            failed += 1
            continue
        if back != box:
            print(f"  [fail] {role_id}: 读回与源不一致（保留原卡，目标已写需人工核）")
            failed += 1
            continue

        # 3) 删源键并保存
        data = dict(card.get("data") or {})
        ext = dict(data.get("extensions") or {})
        ext.pop(METRICS_KEY, None)
        data["extensions"] = ext
        try:
            roles_mod.save_role(roles_dir, role_id, {
                "spec": card.get("spec", roles_mod.CC_SPEC),
                "spec_version": card.get("spec_version", roles_mod.CC_SPEC_VERSION),
                "data": data,
            })
        except (OSError, ValueError) as exc:
            print(f"  [fail] {role_id}: 删源写回失败 {exc}（目标已写、源仍在 → 重跑会报冲突）")
            failed += 1
            continue
        print(f"  [ok] {role_id}: 已迁移（目标已校验一致，源键已删除）")
        migrated += 1

    print(f"\n汇总：迁移/计划 {migrated} ｜ 无数据跳过 {skipped} ｜ 冲突 {conflicts} ｜ 失败 {failed}")
    if not args.apply and migrated:
        print("这是 dry-run，未写任何文件。确认后加 --apply。")
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
