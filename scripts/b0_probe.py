# -*- coding: utf-8 -*-
"""B0 零成本抽检（审查 2026-12-10 建议）。

只读生产库，回答两个决策问题：
1. `user` scope 进池的条目，有多少真「关于这个人」（决定 scope 收窄的必要性）
2. `project` 长期进池条目里，如果加「无人标识 → discard」窄补丁，会拦掉多少、
   其中混有多少真「人对项目」的内容（误杀率估算）

口径注意：本脚本只输出样本与计数，不做任何写入。
"""
import sys
sys.path.insert(0, "/app")

import collections
import json
import sqlite3

from sgme.engine.route_rules import _has_person_subject, decide_route
from sgme.engine.routing import _shadow_item

db = sys.argv[1] if len(sys.argv) > 1 else "/data/data/memory.db"
DAY_FROM = "2026-11-30"

c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
c.row_factory = sqlite3.Row
rows = c.execute(
    """SELECT memory_id, content, memory_type, type_axis, scope, forget_topic, forget_kind
         FROM memories
        WHERE status='active' AND substr(created_at,1,10) >= ?
        ORDER BY created_at DESC""",
    (DAY_FROM,),
).fetchall()

kept_user, kept_project, stream_state = [], [], []
for r in rows:
    d = dict(r)
    d["dimension_ids"] = []
    route, reason, _ = decide_route(_shadow_item(d))
    if route != "memory":
        continue
    t = str(d.get("type_axis") or d.get("memory_type") or "")
    s = str(d.get("scope") or "")
    rec = {"type": t, "scope": s, "reason": reason,
           "has_person": bool(_has_person_subject(d.get("content") or "")),
           "content": (d.get("content") or "").replace("\n", " ")[:110]}
    if reason == "state_stream":
        stream_state.append(rec)
    elif s == "user":
        kept_user.append(rec)
    elif s == "project":
        kept_project.append(rec)

print(f"窗口 {DAY_FROM} 起，规则判 memory 的条目分类：")
print(f"  state 流水（TTL 7d，非长期）: {len(stream_state)}")
print(f"  user scope 进池: {len(kept_user)}")
print(f"  project scope 长期进池: {len(kept_project)}")

print("\n=== 1) user scope 前 20 条（看是否真关于人）===")
for i, r in enumerate(kept_user[:20], 1):
    flag = "有标识" if r["has_person"] else "无标识"
    print(f"{i:2}. [{r['type']}/{flag}] {r['content']}")

# project 长期进池里，模拟「无人物标识 → discard」窄补丁
no_person = [r for r in kept_project if not r["has_person"]]
with_person = [r for r in kept_project if r["has_person"]]
print(f"\n=== 2) project 长期进池 {len(kept_project)} 条，模拟窄补丁 ===")
print(f"  会被拦（无人标识）: {len(no_person)}")
print(f"  会被留（有人标识）: {len(with_person)}")
print("\n--- 被拦样本前 12（需人工判是否误杀）---")
for i, r in enumerate(no_person[:12], 1):
    print(f"{i:2}. [{r['type']}] {r['content']}")
print("\n--- 会被留的样本前 12（这些含人物标识）---")
for i, r in enumerate(with_person[:12], 1):
    print(f"{i:2}. [{r['type']}] {r['content']}")

print("\n=== 汇总 JSON ===")
print(json.dumps({
    "window_from": DAY_FROM,
    "state_stream": len(stream_state),
    "user_total": len(kept_user),
    "user_with_person": sum(1 for r in kept_user if r["has_person"]),
    "project_total": len(kept_project),
    "project_no_person": len(no_person),
    "project_with_person": len(with_person),
}, ensure_ascii=False))
