#!/usr/bin/env python3
"""scripts/plan_skill_candidates_cleanup.py：skill_candidates P2-3 清理方案（T-480）。

背景（整改稿 P2-3 / 设计总纲 §10.15 #22）：
- 生产候选池 3,721（pending 1,285 / promoted 1,071 / ignored 1,018 / accepted 347，
  2026-12-02 只读快照）；
- **remaining 唯一真源 = 候选表 pending 数**；``derived_total``（memory.db 里
  route=skill_candidate 的记忆总量）只作对账，不参与「待处理」计数；
- P2-3 三分类去向：转 wiki / 合并 / 丢弃；批量执行前需用户确认。

本脚本只出**方案**，默认 dry-run 零写入：
- pending：按 ``suggested_kind`` 分到 to_wiki / to_merge / to_discard；
  超过保留期（默认 30 天）的 pending 一律进 to_discard（过期回收）；
  未分类且未过期的留 keep；
- ignored：留察（ignored_watch），不动；
- promoted / accepted：历史，不动（promoted 已落技能库，accepted 待人审晋级）；
- ``--apply`` 只把 pending 且判 to_discard 的行置 ``ignored``（软处置），
  **绝不物理删除任何行**；转 wiki / 合并仍需人工/批量确认，不由本脚本执行。

用法::

    python scripts/plan_skill_candidates_cleanup.py --db data/skills.db --json
    python scripts/plan_skill_candidates_cleanup.py --db data/skills.db --apply
    python scripts/plan_skill_candidates_cleanup.py --db data/skills.db \
        --memory-db data/memory.db --days 30

生产建议：先把 NAS 的 skills.db / memory.db 只读副本拉到本机，再跑本脚本出报告；
``--apply`` 要等用户确认后对副本或维护窗口内的生产库执行。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sgme.data import skill_candidates_dao

DEFAULT_STALE_DAYS = 30
DEFAULT_SAMPLE = 30
REVIEWER = "system:t480"

#: 去向（与整改稿 P2-3 对齐）
TO_WIKI = "to_wiki"
TO_MERGE = "to_merge"
TO_DISCARD = "to_discard"
KEEP = "keep"
IGNORED_WATCH = "ignored_watch"
ACCEPTED_WATCH = "accepted_watch"
HISTORY = "history"


def _now() -> datetime:
    return datetime.now(UTC)


def _parse_ts(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        return None


def _age_days(created_at: Any, now: datetime) -> int | None:
    ts = _parse_ts(created_at)
    if ts is None:
        return None
    return max(0, (now - ts).days)


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return column in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _derived_total(memory_db_path: str | Path | None) -> tuple[int | None, str]:
    """只读对账：memory.db 里 route=skill_candidate 的记忆总量。"""
    if not memory_db_path:
        return None, "未提供 --memory-db，derived_total 跳过（不参与 pending 计数）"
    path = Path(memory_db_path)
    if not path.is_file():
        return None, f"memory.db 不存在：{path}（derived_total 跳过）"
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        try:
            total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE route='skill_candidate'"
                ).fetchone()[0]
            )
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, f"derived_total 读取失败：{exc}（不参与 pending 计数）"
    return total, "derived_total 仅作对账；remaining 以 skill_candidates.pending 为准"


def _classify(row: dict[str, Any], *, now: datetime, stale_days: int) -> dict[str, Any]:
    """单行候选 → {disposition, reason, age_days}。"""
    status = str(row.get("status") or "pending")
    age = _age_days(row.get("created_at"), now)
    if status == "ignored":
        return {
            "disposition": IGNORED_WATCH,
            "reason": "人工已忽略，留察",
            "age_days": age,
            "expired": False,
        }
    if status == "accepted":
        return {
            "disposition": ACCEPTED_WATCH,
            "reason": "accepted 待人审晋级 promote，留察",
            "age_days": age,
            "expired": False,
        }
    if status == "promoted":
        return {
            "disposition": HISTORY,
            "reason": "promoted 已落技能库，历史行不动",
            "age_days": age,
            "expired": False,
        }
    if status != "pending":
        return {
            "disposition": KEEP,
            "reason": f"未知状态 {status}，留察",
            "age_days": age,
            "expired": False,
            "stale": False,
        }

    is_stale = age is not None and age > stale_days
    kind = str(row.get("suggested_kind") or "").strip().lower()
    if kind == "wiki":
        return {
            "disposition": TO_WIKI,
            "reason": "suggested_kind=wiki：转 wiki",
            "age_days": age,
            "expired": False,
            "stale": is_stale,
        }
    if kind == "skill":
        return {
            "disposition": TO_MERGE,
            "reason": "suggested_kind=skill：去重合并进技能库",
            "age_days": age,
            "expired": False,
            "stale": is_stale,
        }
    if kind == "discard":
        return {
            "disposition": TO_DISCARD,
            "reason": "suggested_kind=discard：丢弃",
            "age_days": age,
            "expired": False,
            "stale": is_stale,
        }
    if is_stale:
        return {
            "disposition": TO_DISCARD,
            "reason": f"未分类且 pending 超过保留期（{age}d > {stale_days}d），过期回收",
            "age_days": age,
            "expired": True,
            "stale": True,
        }
    return {
        "disposition": KEEP,
        "reason": "未分类且未过期：留待人工三分类",
        "age_days": age,
        "expired": False,
        "stale": False,
    }


def build_plan(
    conn: sqlite3.Connection,
    *,
    stale_days: int = DEFAULT_STALE_DAYS,
    now: datetime | None = None,
    sample: int = DEFAULT_SAMPLE,
) -> dict[str, Any]:
    """只读：生成清理方案（不写库）。"""
    now = now or _now()
    has_kind = _has_column(conn, "skill_candidates", "suggested_kind")
    rows = [
        dict(r)
        for r in conn.execute("SELECT * FROM skill_candidates ORDER BY candidate_id")
    ]
    if not has_kind:
        for r in rows:
            r["suggested_kind"] = None

    status_counter = Counter(str(r.get("status") or "pending") for r in rows)
    kind_counter = Counter(str(r.get("suggested_kind") or "unclassified") for r in rows)
    source_counter = Counter(str(r.get("source") or "unknown") for r in rows)

    plan_counter: Counter[str] = Counter()
    items: list[dict[str, Any]] = []
    pending_total = pending_stale = unknown_age = 0
    for r in rows:
        decision = _classify(r, now=now, stale_days=stale_days)
        plan_counter[decision["disposition"]] += 1
        if r.get("status") == "pending":
            pending_total += 1
            if decision.get("stale"):
                pending_stale += 1
            if decision["age_days"] is None:
                unknown_age += 1
        items.append(
            {
                "candidate_id": r.get("candidate_id"),
                "memory_id": str(r.get("memory_id") or ""),
                "name": str(r.get("name") or ""),
                "status": str(r.get("status") or "pending"),
                "suggested_kind": r.get("suggested_kind"),
                "suggested_name": r.get("suggested_name"),
                "confidence": float(r.get("confidence") or 0.0),
                "source": r.get("source"),
                "age_days": decision["age_days"],
                "disposition": decision["disposition"],
                "reason": decision["reason"],
            }
        )

    # 重复簇（合并去向的证据）：同 content_sha256 / 同 suggested_name
    sha_groups: dict[str, list[dict[str, Any]]] = {}
    name_groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        sha = str(r.get("content_sha256") or "").strip()
        if sha:
            sha_groups.setdefault(sha, []).append(r)
        sname = str(r.get("suggested_name") or "").strip().lower()
        if sname:
            name_groups.setdefault(sname, []).append(r)

    def _clusters(groups: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
        out = []
        for key, members in groups.items():
            if len(members) < 2:
                continue
            out.append(
                {
                    "key": key[:24],
                    "count": len(members),
                    "memory_ids": [str(m.get("memory_id") or "") for m in members][:20],
                    "statuses": dict(
                        Counter(str(m.get("status") or "pending") for m in members)
                    ),
                }
            )
        return sorted(out, key=lambda c: c["count"], reverse=True)

    return {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stale_days": stale_days,
        "totals": {
            "total": len(rows),
            "by_status": dict(status_counter),
            "by_kind": dict(kind_counter),
            "by_source": dict(source_counter),
        },
        "pending": {
            "total": pending_total,
            "stale": pending_stale,
            "unknown_age": unknown_age,
            "reconciliation_note": "remaining 唯一真源 = 候选表 pending 数；derived_total 只对账",
        },
        "plan": {
            TO_WIKI: plan_counter[TO_WIKI],
            TO_MERGE: plan_counter[TO_MERGE],
            TO_DISCARD: plan_counter[TO_DISCARD],
            KEEP: plan_counter[KEEP],
            IGNORED_WATCH: plan_counter[IGNORED_WATCH],
            ACCEPTED_WATCH: plan_counter[ACCEPTED_WATCH],
            HISTORY: plan_counter[HISTORY],
        },
        "duplicate_sha_clusters": _clusters(sha_groups),
        "duplicate_name_clusters": _clusters(name_groups),
        "physical_deleted": 0,
        "items": items[:sample],
        "_all_items": items,
    }


def apply_plan(
    conn: sqlite3.Connection,
    plan: dict[str, Any],
    *,
    note_prefix: str = "T-480 P2-3",
) -> int:
    """只把 pending 且 disposition=to_discard 的行软置 ignored；返回修改行数。"""
    changed = 0
    for item in plan.get("_all_items") or []:
        if item["status"] != "pending" or item["disposition"] != TO_DISCARD:
            continue
        note = f"{note_prefix}: {item['reason']}（不物理删，ignored 可留察/恢复）"
        ok = skill_candidates_dao.update_status(
            conn,
            item["memory_id"],
            "ignored",
            note=note,
            reviewer=REVIEWER,
        )
        if ok:
            changed += 1
    conn.commit()
    return changed


def _public(plan: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in plan.items() if not k.startswith("_")}


def run_path(
    conn: sqlite3.Connection,
    *,
    apply: bool = False,
    stale_days: int = DEFAULT_STALE_DAYS,
    sample: int = DEFAULT_SAMPLE,
    memory_db_path: str | Path | None = None,
    export_plan: str | Path | None = None,
) -> dict[str, Any]:
    """对已打开的 skills.db 连接跑一次方案；apply=True 才软置 ignored。"""
    plan = build_plan(conn, stale_days=stale_days, sample=sample)
    if export_plan:
        path = Path(export_plan)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "generated_at": plan["generated_at"],
            "stale_days": plan["stale_days"],
            "totals": plan["totals"],
            "plan": plan["plan"],
            "items": plan["_all_items"],
        }
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    applied = 0
    if apply:
        applied = apply_plan(conn, plan)
        plan = build_plan(conn, stale_days=stale_days, sample=sample)
    result = _public(plan)
    result["apply"] = bool(apply)
    result["applied"] = applied
    result["physical_deleted"] = 0
    result["export_plan"] = str(export_plan) if export_plan else None
    derived, note = _derived_total(memory_db_path)
    result["derived_total"] = derived
    result["reconciliation_note"] = note
    return result


def run(
    db_path: str | Path,
    *,
    apply: bool = False,
    stale_days: int = DEFAULT_STALE_DAYS,
    sample: int = DEFAULT_SAMPLE,
    memory_db_path: str | Path | None = None,
    export_plan: str | Path | None = None,
) -> dict[str, Any]:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"skills.db 不存在：{path}")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return run_path(
            conn,
            apply=apply,
            stale_days=stale_days,
            sample=sample,
            memory_db_path=memory_db_path,
            export_plan=export_plan,
        )
    finally:
        conn.close()


def _print_human(result: dict[str, Any]) -> None:
    totals = result["totals"]
    by_status = totals["by_status"]
    print("== skill_candidates 清理方案（T-480 / 整改稿 P2-3）==")
    status_text = (
        " / ".join(
            f"{k} {v}" for k, v in sorted(by_status.items(), key=lambda x: -x[1])
        )
        or "空"
    )
    print(f"总量 {totals['total']}（{status_text}）")
    print("三分类: " + json.dumps(totals["by_kind"], ensure_ascii=False))
    print("来源: " + json.dumps(totals["by_source"], ensure_ascii=False))
    p = result["plan"]
    print(
        f"pending 去向: 转 wiki {p['to_wiki']} / 合并 {p['to_merge']} / "
        f"丢弃 {p['to_discard']} / 留察 {p['keep']}"
    )
    if result["pending"]["stale"]:
        print(
            f"  另有 pending 超保留期 {result['pending']['stale']} 条"
            "（仍按三分类保留；仅未分类且过期才进丢弃）"
        )
    print(
        f"ignored 留察 {p['ignored_watch']}；accepted 待晋级 {p['accepted_watch']}；"
        f"promoted 历史 {p['history']}；物理删除 {result['physical_deleted']}"
    )
    if result["duplicate_sha_clusters"]:
        c = result["duplicate_sha_clusters"][0]
        print(
            f"重复簇: sha 最大簇 {c['count']} 条；共 {len(result['duplicate_sha_clusters'])} 簇"
        )
    if result["derived_total"] is not None:
        print(f"对账 derived_total={result['derived_total']}（仅对账，不并入 pending）")
    else:
        print("对账 derived_total=跳过（" + result["reconciliation_note"] + "）")
    if result["apply"]:
        print(f"[apply] 已置 ignored {result['applied']} 条（软处置，零物理删除）")
    else:
        print(
            f"[dry-run] 零写入；--apply 只会把 {p['to_discard']} 条 pending 置 ignored，"
            "转 wiki / 合并需人工确认"
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="skill_candidates P2-3 清理方案（默认 dry-run）"
    )
    ap.add_argument(
        "--db", default=str(Path("data") / "skills.db"), help="skills.db 路径"
    )
    ap.add_argument(
        "--memory-db", default=None, help="memory.db 只读副本（derived_total 对账）"
    )
    ap.add_argument(
        "--days",
        type=int,
        default=DEFAULT_STALE_DAYS,
        help=f"pending 保留期（天，默认 {DEFAULT_STALE_DAYS}）",
    )
    ap.add_argument("--sample", type=int, default=DEFAULT_SAMPLE, help="明细样例条数")
    ap.add_argument(
        "--apply", action="store_true", help="真正软置 ignored（仍不物理删）"
    )
    ap.add_argument(
        "--export-plan",
        default=None,
        help="把全量逐条处置计划导出为 JSON（供人工确认/批量执行）",
    )
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    args = ap.parse_args(argv)

    result = run(
        args.db,
        apply=args.apply,
        stale_days=args.days,
        sample=args.sample,
        memory_db_path=args.memory_db,
        export_plan=args.export_plan,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
