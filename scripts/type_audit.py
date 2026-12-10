# -*- coding: utf-8 -*-
"""临时审计：persona 类型（不在 _TYPE_ALIASES 里）在全库的判定分布。

只读。输出 JSON 到 stdout，供落盘取证。
"""
import collections
import json
import os
import sqlite3
import sys

# 容器内跑时包在 /app（`docker exec -e PYTHONPATH=/app` 亦可）；本机跑无需额外路径
if "/app" not in sys.path and os.path.isdir("/app"):
    sys.path.insert(0, "/app")

from sgme.engine.route_rules import decide_route
from sgme.engine.routing import _shadow_item


def main(db_path: str) -> int:
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row

    # 1) 全库 type_axis/memory_type × scope 交叉（active）
    cross = c.execute(
        """
        SELECT COALESCE(type_axis, memory_type, 'NULL') AS t,
               CASE WHEN scope IS NULL OR scope = '' THEN 'MISSING' ELSE scope END AS s,
               COUNT(*) AS n
          FROM memories WHERE status = 'active'
         GROUP BY t, s ORDER BY n DESC
        """
    ).fetchall()

    # 2) 逐类型抽样重放（每类型最多 400 条，persona 全量）
    types = [r["t"] for r in cross]
    by_type: dict[str, dict] = {}
    for t in types:
        rows = c.execute(
            """
            SELECT memory_id, content, memory_type, type_axis, scope,
                   forget_topic, forget_kind
              FROM memories
             WHERE status = 'active' AND COALESCE(type_axis, memory_type) = ?
             LIMIT 400
            """,
            (t,),
        ).fetchall()
        cnt: collections.Counter = collections.Counter()
        samples: dict[str, str] = {}
        for r in rows:
            d = dict(r)
            d["dimension_ids"] = []
            try:
                route, reason, _ = decide_route(_shadow_item(d))
            except Exception as e:  # noqa: BLE001
                route, reason = "ERROR", str(e)[:40]
            key = f"{route}|{reason}"
            cnt[key] += 1
            samples.setdefault(key, (d.get("content") or "")[:70])
        total = len(rows)
        discard_n = sum(v for k, v in cnt.items() if k.startswith("discard|"))
        by_type[t] = {
            "sampled": total,
            "distribution": dict(cnt.most_common()),
            "discard_ratio": round(discard_n / total, 4) if total else None,
            "samples": samples,
        }

    print(json.dumps({
        "cross": [dict(r) for r in cross],
        "by_type": by_type,
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "/data/data/memory.db"))
