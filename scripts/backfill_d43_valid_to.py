# -*- coding: utf-8 -*-
"""scripts/backfill_d43_valid_to.py：D-43 存量补齐（**默认 dry-run，零写入**）。

背景
----
``valid_to`` 列 1.x 就有，但**直到 2026-12-13 的 T-518 才真正有写入点**。所以在此之前
落库的记忆一律 ``valid_to IS NULL``——D-43 的两条规则对存量从未生效：

- ``planned`` 必带 ``valid_to``（给不出 → 降级 ``inferred``）；
- ``wished`` 默认 90 天窗口。

新写入已由 ``l2_extract._valid_to_for`` / ``_certainty_for`` 保证（T-520，v2.5.22）。本脚本
只处理**存量**，规则是确定性的、不做判断：

============================  ==================================================
输入                          输出
============================  ==================================================
``wished``                    ``valid_to = created_at + 90 天``（当时应有的窗口）
``planned`` + 未来 occurred_at  ``valid_to = occurred_at``
``planned`` 其余              ``certainty = 'inferred'``（notes 记原值，可还原）
============================  ==================================================

为什么用 ``created_at + 90`` 而不是「现在 + 90」：愿望的 90 天窗从**写下那一刻**起算，
按现在起算会让十个月前的愿望重新活 90 天，比不补还错。

安全边界
--------
- 只碰 ``status='active'`` 且 ``valid_to IS NULL`` 的 ``planned`` / ``wished`` 行；
- 默认 dry-run（只读连接，mtime/sha 不变）；``--apply`` 先整库备份
  ``memory.db.bak-<ts>`` 再写，单事务，失败整体 ROLLBACK；
- **本脚本不允许指向生产数据目录**（``/data`` 等），与 ``backfill_2_1.py`` 同一护栏口径：
  生产库只由服务自身维护，运维脚本对副本操作、人工搬回；
- 降级行把原 ``certainty`` / ``valid_to`` 追加进 ``notes``，可逐行还原。

退出码：0 正常；2 用法/护栏拒绝。
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.init_db import _is_prod_path  # noqa: E402  护栏单一真相

MEMORY_DB_NAME = "memory.db"
WISHED_WINDOW_DAYS = 90


def _parse_iso(raw: object) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def plan_row(row: dict, *, now: datetime | None = None) -> dict | None:
    """单行规划：返回 ``{"memory_id", "valid_to", "certainty", "note"}`` 或 None（不动）。"""
    now = now or datetime.now(timezone.utc)
    modality = str(row.get("modality") or "").strip().lower()
    if modality not in ("planned", "wished"):
        return None
    if str(row.get("valid_to") or "").strip():
        return None  # 已有有效期，不覆盖
    mid = row.get("memory_id")
    created = _parse_iso(row.get("created_at"))

    if modality == "wished":
        if created is None:
            return None
        vt = _fmt(created + timedelta(days=WISHED_WINDOW_DAYS))
        return {
            "memory_id": mid, "valid_to": vt, "certainty": None,
            "note": f"[backfill-d43] wished 补 90 天窗口：valid_to={vt}（created_at 起算）",
        }

    occurred = _parse_iso(row.get("occurred_at"))
    if occurred is not None and occurred > now:
        vt = _fmt(occurred)
        return {
            "memory_id": mid, "valid_to": vt, "certainty": None,
            "note": f"[backfill-d43] planned 补计划日：valid_to={vt}（occurred_at 在未来）",
        }
    old = str(row.get("certainty") or "").strip() or "(空)"
    if old == "inferred":
        return None  # 已是低权，无需再动
    return {
        "memory_id": mid, "valid_to": None, "certainty": "inferred",
        "note": (
            f"[backfill-d43] planned 给不出有效期 → 降级 inferred（原 certainty={old} "
            f"valid_to=(空) occurred_at={row.get('occurred_at') or '(空)'}）"
        ),
    }


def _append_note(notes: object, line: str) -> str:
    base = str(notes or "").strip()
    return f"{base}\n{line}" if base else line


def collect(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT memory_id, modality, occurred_at, valid_to, certainty, notes, created_at"
        " FROM memories WHERE status = 'active' AND (valid_to IS NULL OR valid_to = '')"
        " AND modality IN ('planned','wished')"
    ).fetchall()
    plans = [p for p in (plan_row(dict(r)) for r in rows) if p]
    return plans


def summarize(plans: list[dict]) -> dict:
    expiring = sum(1 for p in plans if p["valid_to"])
    downgrade = sum(1 for p in plans if p["certainty"])
    return {"total": len(plans), "set_valid_to": expiring, "downgrade_inferred": downgrade}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="D-43 存量补齐（默认 dry-run）")
    ap.add_argument("target_dir", help="数据目录（含 memory.db；生产路径会被拒绝）")
    ap.add_argument("--apply", action="store_true", help="真写库（先备份整库）")
    args = ap.parse_args(argv)

    target = Path(args.target_dir).expanduser()
    reason = _is_prod_path(target)
    if reason:
        print(f"[backfill-d43] 拒绝执行：{reason}", file=sys.stderr)
        return 2
    db_path = target / MEMORY_DB_NAME
    if not db_path.exists():
        print(f"[backfill-d43] 拒绝执行：{db_path} 不存在", file=sys.stderr)
        return 2

    if not args.apply:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            plans = collect(conn)
        finally:
            conn.close()
        s = summarize(plans)
        print(f"[backfill-d43] dry-run（库: {db_path}）")
        print(f"[backfill-d43] 待补 {s['total']} 条：补有效期 {s['set_valid_to']} / 降级 inferred {s['downgrade_inferred']}")
        for p in plans[:5]:
            print(f"    - {p['memory_id']}: {p['note']}")
        return 0

    backup = db_path.with_suffix(f".db.bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(db_path, backup)
    print(f"[backfill-d43] 已备份 → {backup}")

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        plans = collect(conn)
        done = 0
        with conn:  # 单事务：任一条失败整体回滚
            for p in plans:
                cur = conn.execute(
                    "UPDATE memories SET valid_to = COALESCE(?, valid_to),"
                    " certainty = COALESCE(?, certainty), notes = ?"
                    " WHERE memory_id = ? AND status = 'active'"
                    " AND (valid_to IS NULL OR valid_to = '')",
                    (
                        p["valid_to"], p["certainty"],
                        _append_note(
                            conn.execute(
                                "SELECT notes FROM memories WHERE memory_id = ?",
                                (p["memory_id"],),
                            ).fetchone()["notes"],
                            p["note"],
                        ),
                        p["memory_id"],
                    ),
                )
                done += cur.rowcount
        print(f"[backfill-d43] 完成：更新 {done} 行 / 计划 {len(plans)} 条")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
