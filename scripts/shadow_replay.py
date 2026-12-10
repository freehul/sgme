# -*- coding: utf-8 -*-
"""脚本：shadow 分歧只读重放与分桶对账（审查 2026-12-10 采纳方案）。

为什么是脚本而不是建表
----------------------
`routing._shadow_compare` 对比的是「**已落库**的 `memory["route"]`」与规则判定。
而生产提示词 v031 第 24 行明写「route 字段由系统按 type/scope 派生，**模型不填
route**」，shadow 模式又不改写——于是落库行的 route 恒为 `memory`，
**「不一致」的真实语义 = 「规则认为这条不该是 memory」**，不是「模型与规则分歧」。

由此两点推论（审查员判定，本文照此实现）：
1. 按「方向」分桶无信息量（`llm_route` 恒 `memory`），应按 `rule_reason` 分桶；
2. 明细不需要新建表——从 `memories` 表重放与实时采样**等价**，且能补历史缺口。

用法
----
    # 只读分桶对账（默认按 rule_reason 聚合）
    python scripts/shadow_replay.py --db <path>/memory.db --from 2026-12-09 --to 2026-12-10

    # 逐条导出（人工抽检用）
    python scripts/shadow_replay.py --db ... --from ... --to ... --detail --limit 50

只读保证
--------
连接以 ``mode=ro`` 打开；不 UPDATE / INSERT / DELETE；不写回 `route_shadow_daily`
（避免与实时计数双算）。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

#: 重放取的记忆列（与 `routing._shadow_item` 读取的口径对齐）
_COLS = (
    "memory_id", "content", "memory_type", "type_axis", "scope",
    "forget_topic", "forget_kind", "created_at",
)


def _connect_ro(db_path: str) -> sqlite3.Connection:
    p = Path(db_path)
    if not p.exists():
        sys.exit(f"库不存在: {db_path}")
    # 注意：Windows 上 sqlite URI 需正斜杠
    return sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)


def _load_rows(conn: sqlite3.Connection, day_from: str, day_to: str) -> list[dict]:
    """按 created_at 的日期窗口取 active 记忆（含维度标签）。"""
    rows = conn.execute(
        f"""
        SELECT m.{", m.".join(_COLS)}
          FROM memories m
         WHERE m.status = 'active'
           AND substr(m.created_at, 1, 10) BETWEEN ? AND ?
        """,
        (day_from, day_to),
    ).fetchall()
    cols = [d[0] for d in conn.execute(
        f"SELECT {', '.join(_COLS)} FROM memories LIMIT 0"
    ).description]
    out = [dict(zip(cols, r)) for r in rows]

    # 维度标签：memory_tags 的 dimension_id 集合（decide_route 当 tags 用）
    dims: dict[str, list[str]] = {}
    for mid, dim in conn.execute(
        """
        SELECT mt.memory_id, mt.dimension_id
          FROM memory_tags mt
          JOIN memories m ON m.memory_id = mt.memory_id
         WHERE m.status = 'active'
           AND substr(m.created_at, 1, 10) BETWEEN ? AND ?
        """,
        (day_from, day_to),
    ):
        dims.setdefault(mid, []).append(dim)
    for row in out:
        row["dimension_ids"] = dims.get(row["memory_id"], [])
    return out


def replay(rows: list[dict]) -> list[dict]:
    """逐条重跑 decide_route，返回带判定结果的记录。"""
    from sgme.engine.route_rules import decide_route
    from sgme.engine.routing import _shadow_item

    results: list[dict] = []
    for row in rows:
        try:
            route, reason, conf = decide_route(_shadow_item(row))
        except Exception as e:  # noqa: BLE001——单条异常不影响整体对账
            results.append({**row, "rule_route": "ERROR", "rule_reason": str(e)[:60],
                            "confidence": None})
            continue
        results.append({
            "memory_id": row["memory_id"],
            "created_at": row["created_at"],
            "type_axis": row.get("type_axis") or row.get("memory_type"),
            "scope": row.get("scope"),
            "rule_route": route,
            "rule_reason": reason,
            "confidence": conf,
            "content": row.get("content"),
        })
    return results


def summarize(results: list[dict]) -> dict:
    """按 (type_axis, scope, rule_route, rule_reason) 分桶。"""
    buckets = Counter(
        (r["type_axis"], r["scope"], r["rule_route"], r["rule_reason"]) for r in results
    )
    by_route = Counter(r["rule_route"] for r in results)
    by_reason = Counter(r["rule_reason"] for r in results)
    non_memory = sum(n for (_, _, route, _), n in buckets.items() if route != "memory")
    return {
        "total": len(results),
        "non_memory": non_memory,
        "non_memory_ratio": round(non_memory / len(results), 4) if results else None,
        "by_route": dict(by_route.most_common()),
        "by_reason": dict(by_reason.most_common()),
        "buckets": [
            {"type_axis": t, "scope": s, "rule_route": rt, "rule_reason": rs, "n": n}
            for (t, s, rt, rs), n in buckets.most_common()
        ],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="shadow 分歧只读重放与分桶对账")
    ap.add_argument("--db", required=True, help="memory.db 路径（只读打开）")
    ap.add_argument("--from", dest="day_from", required=True, help="起始日 YYYY-MM-DD")
    ap.add_argument("--to", dest="day_to", required=True, help="结束日 YYYY-MM-DD")
    ap.add_argument("--detail", action="store_true", help="逐条导出（默认只出分桶）")
    ap.add_argument("--limit", type=int, default=50, help="--detail 时最多导出条数")
    ap.add_argument("--out", help="结果写入 JSON 文件（缺省打印到 stdout）")
    args = ap.parse_args(argv)

    conn = _connect_ro(args.db)
    try:
        rows = _load_rows(conn, args.day_from, args.day_to)
    finally:
        conn.close()

    results = replay(rows)
    payload: dict = {
        "window": {"from": args.day_from, "to": args.day_to},
        "summary": summarize(results),
    }
    if args.detail:
        # 只导非 memory 的（这是「会被判空/分流」的候选，人工抽检对象）
        payload["detail"] = [
            r for r in results if r["rule_route"] != "memory"
        ][: args.limit]

    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"已写入 {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
