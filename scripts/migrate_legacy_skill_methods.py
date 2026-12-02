# -*- coding: utf-8 -*-
"""scripts/migrate_legacy_skill_methods.py：存量「判为方法」→ ``route=skill`` + 归档 + 提名指针。

背景（方案 V2.2 §10.1 / §10.2 / §10.5；D21-25 / D21-39）
--------------------------------------------------------
2.1 起 ``route=skill`` 的落点是 **提名指针** ``skill_nominations``（只记指针，不建候选、
不落记忆池、不进 ``person_ratio``）。存量里的方法类记忆仍停在 2.0 的
``route=skill_candidate``（旧「技能候选」池）——本脚本把它们按 2.1 唯一判定入口
``route_rules.decide_route`` 重判一遍：

- 判为 ``skill`` 的行：``route=skill`` + ``lifecycle='archived'`` + ``inject_tier='none'``
  （出池、退出注入）+ 写一条 pending 提名指针；
- 判为其它 route 的行：**本脚本不动**，只进报告（由 P3 全量重分类另批处理）；
- 每一行迁移写 ``route_migration_log``（old_route / old_dims / batch_id），可按批回退。

为什么默认只扫 ``skill_candidate``
---------------------------------
旧 ``skill_candidate`` 池 = 2.0 管道已经做过的「方法」提名，是 D21-25 的直接对象。
``--include-memory`` 可把 ``route=memory`` 一并纳入重判（P2 全量报告的预演），默认关闭，
避免把大量普通记忆一次性归档。
``--trust-legacy-route`` 可跳过 ``decide_route``、把选中的存量行直接视为方法（仅在
确认旧 route 值可信时使用；默认关闭，防止把 raw 产物/事实行误迁成技能）。

默认 dry-run
------------
不带 ``--apply`` 时用只读连接（URI ``mode=ro``）出报告，目标库 sha256 / mtime 必须不变；
``--apply`` 需同时给 ``--yes``，且过 ``skills_backfill_raw_md.apply_guards`` 四道闸
（显式 ``--db`` / 非生产路径 / 非 NAS 挂载点 / ``--yes``）。apply 前自动整文件备份。

用法
----
    python scripts/migrate_legacy_skill_methods.py --db tmp/memory_snapshot.db
    python scripts/migrate_legacy_skill_methods.py --db tmp/memory_snapshot.db --include-memory
    python scripts/migrate_legacy_skill_methods.py --db tmp/memory_snapshot.db --apply --yes

报告：``tmp/method_route_migration_report.json``（判定分布 + 逐条明细 + 计划/实跑计数）。

退出码：0 = 正常；1 = 数据异常（分类计数对不上）；2 = 用法/护栏拒绝。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

# 允许直接 `python scripts/xxx.py` 时从仓库根导入 sgme / scripts
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sgme.data import skill_nomination_dao  # noqa: E402
from sgme.engine.route_rules import decide_route  # noqa: E402
# 护栏单一真相：--apply 的四道闸复用技能回填脚本（显式 --db / 生产路径 / NAS / --yes）
from scripts.skills_backfill_raw_md import apply_guards  # noqa: E402

#: 2.1 方法归属 route 值
MIGRATE_ROUTE = "skill"
#: 默认扫描的旧 route（2.0 技能候选池）
DEFAULT_ROUTES: tuple[str, ...] = ("skill_candidate",)
#: 默认只迁移质量轴为 active 的行（rejected 行不参与，避免把人工否决项翻出来）
DEFAULT_STATUSES: tuple[str, ...] = ("active",)
#: 归档三件套：lifecycle 出池 + 注入层 none（V2.2 §10.1「只改 route + archive，不物理删」；
#: status 是质量轴，不写 archived——D-56 起归档走 lifecycle 轴，口径同 mark_superseded）
ARCHIVE_LIFECYCLE = "archived"
ARCHIVE_INJECT_TIER = "none"
#: 报告默认落点（仓库根 tmp/，gitignore）
DEFAULT_REPORT = Path("tmp") / "method_route_migration_report.json"
#: 报告明细上限（计数始终全量真值）
MAX_ITEMS = 200


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str | None:
    """整文件 sha256（dry-run 零写入的证据；不可读返回 None）。"""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _open_ro(db_path: Path) -> sqlite3.Connection:
    """只读连接（URI mode=ro）：dry-run 绝不改动目标库。"""
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _open_rw(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _dimension_ids(conn: sqlite3.Connection, memory_id: str) -> list[str]:
    """记忆的维度标签（迁移日志 old_dims 快照 / decide_route 输入）。"""
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT dimension_id FROM memory_tags WHERE memory_id=? ORDER BY dimension_id",
            (memory_id,),
        ).fetchall()
    ]


def _col(row: sqlite3.Row, name: str):
    """安全取列：老库缺 2.1 列（type_axis/scope/lifecycle/...）时返回 None。"""
    try:
        return row[name]
    except (IndexError, KeyError):
        return None


def _shadow_item(row: sqlite3.Row, dimension_ids: list[str]) -> dict:
    """把一条存量记忆归一成 ``decide_route`` 期望的 item（键口径同 routing._shadow_item）。"""
    return {
        "content": row["content"],
        "type_axis": _col(row, "type_axis"),
        "type": _col(row, "type") or row["memory_type"],
        "scope": _col(row, "scope"),
        "tags": dimension_ids,
    }


def _content_only_item(row: sqlite3.Row, dimension_ids: list[str]) -> dict:
    """存量重判口径：**丢掉旧 type/type_axis**，只按正文形态判（Q2 启发式）。

    旧 ``type``（经验/事实/偏好…）正是 2.1 要迁掉的 2.0 标签；拿它做谓词会把
    「步骤写得很清楚的经验」直接锁成 episodic，反而漏掉真正的方法。D21-25 的
    「判为方法」按 §5.4 的方法判据（步骤连接词 / 可执行动作 + 可验证产出）走，
    创意标签仍保留（命中 ideas → PENDING_ROUTE，不猜）。
    """
    return {
        "content": row["content"],
        "type_axis": None,
        "type": None,
        "scope": None,
        "tags": dimension_ids,
    }


def _find_any_pointer(
    conn: sqlite3.Connection, source_ref: str, content_hash: str
) -> str | None:
    """按 (source_ref, content_hash) 找**任意状态**的提名指针（含 adopted/expired）。

    迁移幂等必须看全状态：已被 adopt 的指针不能再提名一次（否则同一个方法会反复
    出现在候选池）；DAO 的 ``find_pending_by_source`` 只查 pending，不能直接复用。
    2.1 前的老库没有该表：dry-run 视为「无指针」，apply 由 main 事先拦截。
    """
    try:
        row = conn.execute(
            "SELECT nomination_id FROM skill_nominations "
            "WHERE source_ref=? AND content_hash=? LIMIT 1",
            (str(source_ref or "").strip(), str(content_hash or "").strip()),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return str(row[0]) if row is not None else None


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def build_plan(
    conn: sqlite3.Connection,
    *,
    routes: tuple[str, ...] = DEFAULT_ROUTES,
    statuses: tuple[str, ...] = DEFAULT_STATUSES,
    trust_legacy_route: bool = False,
    judge_mode: str = "content",
) -> dict:
    """扫存量 → 判定 → 迁移计划（**只读，不写库**）。

    Args:
        judge_mode: ``content``（默认，丢旧 type 只按正文形态判——存量重判口径）/
            ``rule``（带上库内 type/type_axis/scope 走完整 ``decide_route``）。

    Returns:
        dict：``total_scanned`` / ``eligible`` / ``skipped`` / ``decision_counts``
        （decide_route 六值+哨兵分布）/ ``reason_counts`` / ``planned`` / ``items``。
    """
    if judge_mode not in ("content", "rule"):
        raise ValueError(f"judge_mode 只支持 content/rule，收到 {judge_mode!r}")
    routes = tuple(routes) or DEFAULT_ROUTES
    statuses = tuple(statuses) or DEFAULT_STATUSES
    ph = ",".join("?" * len(routes))
    ph_s = ",".join("?" * len(statuses))
    rows = conn.execute(
        f"SELECT * FROM memories WHERE route IN ({ph}) AND status IN ({ph_s}) "
        "ORDER BY created_at, memory_id",
        (*routes, *statuses),
    ).fetchall()

    decision_counts: dict[str, int] = {}
    reason_counts: dict[str, int] = {}
    skipped = {
        "not_method": 0,
        "already_migrated": 0,
        "empty_content": 0,
    }
    items: list[dict] = []

    for row in rows:
        memory_id = str(row["memory_id"])
        content = str(row["content"] or "")
        dims = _dimension_ids(conn, memory_id)
        if trust_legacy_route:
            decision, reason, confidence = MIGRATE_ROUTE, "trust_legacy_route", 1.0
        else:
            item = (
                _content_only_item(row, dims)
                if judge_mode == "content"
                else _shadow_item(row, dims)
            )
            decision, reason, confidence = decide_route(item)
        decision_counts[decision] = decision_counts.get(decision, 0) + 1
        reason_counts[reason] = reason_counts.get(reason, 0) + 1

        if decision != MIGRATE_ROUTE:
            skipped["not_method"] += 1
            continue
        if not content.strip():
            skipped["empty_content"] += 1
            continue

        source_ref = memory_id  # 存量 memories 无 source_ref 列（2.1 前 schema）
        content_hash = skill_nomination_dao.normalize_content_hash(content)
        pointer_id = _find_any_pointer(conn, source_ref, content_hash)
        needs_route = str(_col(row, "route") or "") != MIGRATE_ROUTE
        needs_archive = str(_col(row, "lifecycle") or "") != ARCHIVE_LIFECYCLE
        needs_tier = str(_col(row, "inject_tier") or "") != ARCHIVE_INJECT_TIER
        needs_pointer = pointer_id is None
        if not (needs_route or needs_archive or needs_tier or needs_pointer):
            skipped["already_migrated"] += 1
            continue

        items.append(
            {
                "memory_id": memory_id,
                "old_route": row["route"],
                "content_hash": content_hash,
                "content_excerpt": content[: skill_nomination_dao.EXCERPT_CHARS],
                "old_dims": dims,
                "decision": decision,
                "reason": reason,
                "confidence": confidence,
                "needs_route_update": needs_route,
                "needs_archive": needs_archive,
                "needs_inject_tier_none": needs_tier,
                "needs_nomination": needs_pointer,
                "existing_nomination_id": pointer_id,
            }
        )

    planned = {
        "route_updates": sum(1 for i in items if i["needs_route_update"]),
        "archives": sum(1 for i in items if i["needs_archive"] or i["needs_inject_tier_none"]),
        "nominations": sum(1 for i in items if i["needs_nomination"]),
        "migration_log_rows": sum(
            1
            for i in items
            if i["needs_route_update"] or i["needs_archive"] or i["needs_inject_tier_none"]
        ),
    }
    already_skill = conn.execute(
        "SELECT COUNT(*) AS c FROM memories WHERE route=?", (MIGRATE_ROUTE,)
    ).fetchone()[0]
    return {
        "total_scanned": len(rows),
        "eligible": len(items),
        "skipped": skipped,
        "decision_counts": dict(sorted(decision_counts.items())),
        "reason_counts": dict(sorted(reason_counts.items())),
        "planned": planned,
        "already_skill_total": int(already_skill or 0),
        "items": items,
    }


def apply_plan(
    conn: sqlite3.Connection,
    plan: dict,
    *,
    batch_id: str,
    now: str | None = None,
) -> dict:
    """执行迁移计划（单事务；任何一步失败整体 ROLLBACK，不物理删任何行）。"""
    ts = now or _now_iso()
    applied = {
        "route_updates": 0,
        "archives": 0,
        "nominations": 0,
        "migration_log_rows": 0,
        "skipped_pointer_race": 0,
    }
    try:
        for item in plan["items"]:
            memory_id = item["memory_id"]
            changed = False
            if item["needs_route_update"]:
                conn.execute(
                    "UPDATE memories SET route=? WHERE memory_id=?",
                    (MIGRATE_ROUTE, memory_id),
                )
                applied["route_updates"] += 1
                changed = True
            if item["needs_archive"] or item["needs_inject_tier_none"]:
                conn.execute(
                    "UPDATE memories SET lifecycle=?, inject_tier=? WHERE memory_id=?",
                    (ARCHIVE_LIFECYCLE, ARCHIVE_INJECT_TIER, memory_id),
                )
                applied["archives"] += 1
                changed = True
            if item["needs_nomination"]:
                # 再查一次（同一事务内仍可能被并发写者抢先；幂等兜底）
                if _find_any_pointer(
                    conn, memory_id, item["content_hash"]
                ) is not None:
                    applied["skipped_pointer_race"] += 1
                else:
                    skill_nomination_dao.create(
                        conn,
                        source_ref=memory_id,
                        content_hash=item["content_hash"],
                        content_excerpt=item["content_excerpt"],
                        now=ts,
                        commit=False,
                    )
                    applied["nominations"] += 1
            if changed:
                conn.execute(
                    "INSERT INTO route_migration_log "
                    "(memory_id, old_route, new_route, old_dims, batch_id, reason, ts) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        memory_id,
                        item["old_route"],
                        MIGRATE_ROUTE,
                        json.dumps(item["old_dims"], ensure_ascii=False),
                        batch_id,
                        "legacy_method_to_skill",
                        ts,
                    ),
                )
                applied["migration_log_rows"] += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return applied


def _write_report(report: dict, report_path: Path) -> Path:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = report_path.with_name(report_path.name + ".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(report_path)
    return report_path


def _print_plan(report: dict, report_path: Path, *, limit: int = 10) -> None:
    plan = report["plan"]
    print(f"[migrate_legacy_skill_methods] 库: {report['db_path']}")
    print(
        f"[migrate_legacy_skill_methods] 扫描 {plan['total_scanned']} 行"
        f"（routes={','.join(report['routes'])}）→ 判为方法且待迁移 {plan['eligible']} 行"
        f"（库内 route=skill 合计 {plan['already_skill_total']}）"
    )
    print(f"  判定分布: {plan['decision_counts']}")
    print(f"  跳过: {plan['skipped']}")
    print(f"  计划: {plan['planned']}")
    for item in plan["items"][:limit]:
        print(
            f"    - {item['memory_id']} old_route={item['old_route']} "
            f"reason={item['reason']} 指针={'新' if item['needs_nomination'] else '已有'}"
        )
    if len(plan["items"]) > limit:
        print(f"    … 其余 {len(plan['items']) - limit} 条见报告")
    print(f"[migrate_legacy_skill_methods] 报告: {report_path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="存量「判为方法」→ route=skill + archive + 提名指针（默认 dry-run）",
    )
    parser.add_argument("--db", required=True, help="memory.db 路径（必填，防误连生产）")
    parser.add_argument(
        "--routes",
        default=",".join(DEFAULT_ROUTES),
        help=f"扫描的旧 route，逗号分隔（默认 {','.join(DEFAULT_ROUTES)}）",
    )
    parser.add_argument(
        "--include-memory",
        action="store_true",
        help="把 route=memory 也纳入重判（P2 全量预演；默认关闭）",
    )
    parser.add_argument(
        "--trust-legacy-route",
        action="store_true",
        help="跳过 decide_route，把选中行直接视为方法（仅确认旧 route 可信时用）",
    )
    parser.add_argument(
        "--judge-mode",
        choices=("content", "rule"),
        default="content",
        help="content=丢旧 type 只按正文形态判（默认，存量重判口径）；rule=带库内 type 走完整判定",
    )
    parser.add_argument("--apply", action="store_true", help="真写库（需 --yes + 过护栏）")
    parser.add_argument("--yes", action="store_true", help="确认执行 --apply")
    parser.add_argument("--no-backup", action="store_true", help="--apply 前不整文件备份")
    parser.add_argument("--batch-id", default=None, help="迁移批次 id（默认按 UTC 时间生成）")
    parser.add_argument("--report", default=str(DEFAULT_REPORT), help="报告输出路径")
    parser.add_argument(
        "--statuses",
        default=",".join(DEFAULT_STATUSES),
        help=f"扫描的质量轴状态，逗号分隔（默认 {','.join(DEFAULT_STATUSES)}）",
    )
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    report_path = Path(args.report)
    routes = tuple(x.strip() for x in str(args.routes).split(",") if x.strip())
    if args.include_memory and "memory" not in routes:
        routes = (*routes, "memory")
    statuses = tuple(x.strip() for x in str(args.statuses).split(",") if x.strip())
    if not db_path.is_file():
        print(f"[migrate_legacy_skill_methods] 库不存在: {db_path}", file=sys.stderr)
        return 2

    if args.apply:
        problems = apply_guards(db_path, explicit_db=True, assume_yes=args.yes)
        if problems:
            print("[migrate_legacy_skill_methods] 拒绝执行 --apply：", file=sys.stderr)
            for p in problems:
                print(f"  - {p}", file=sys.stderr)
            return 2

    batch_id = args.batch_id or f"skill-method-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    before_sha = _sha256_file(db_path)
    try:
        before_mtime = db_path.stat().st_mtime_ns
    except OSError:
        before_mtime = None

    if not args.apply:
        conn = _open_ro(db_path)
        try:
            tables_ready = all(
                _has_table(conn, t)
                for t in ("skill_nominations", "route_migration_log")
            )
            plan = build_plan(
                conn,
                routes=routes,
                statuses=statuses,
                trust_legacy_route=bool(args.trust_legacy_route),
                judge_mode=args.judge_mode,
            )
        finally:
            conn.close()
        report = {
            "generated_at": _now_iso(),
            "db_path": str(db_path),
            "apply": False,
            "batch_id": batch_id,
            "routes": list(routes),
            "statuses": list(statuses),
            "trust_legacy_route": bool(args.trust_legacy_route),
            "judge_mode": args.judge_mode,
            "tables_ready": tables_ready,
            "plan": plan,
            "items": plan["items"][:MAX_ITEMS],
        }
        if not tables_ready:
            print(
                "[migrate_legacy_skill_methods] ⚠️ 目标库缺 skill_nominations / "
                "route_migration_log（2.1 前 schema）；dry-run 可出报告，--apply 会被拒绝",
                file=sys.stderr,
            )
        _write_report(report, report_path)
        _print_plan(report, report_path)
        after_sha = _sha256_file(db_path)
        try:
            after_mtime = db_path.stat().st_mtime_ns
        except OSError:
            after_mtime = None
        if after_sha != before_sha or after_mtime != before_mtime:
            print(
                "[migrate_legacy_skill_methods] ⚠️ dry-run 期间目标库变化（疑似其它进程在写）",
                file=sys.stderr,
            )
            return 1
        print("[migrate_legacy_skill_methods] dry-run 完成：目标库 sha256 与 mtime 均未变化")
        return 0 if plan["total_scanned"] >= plan["eligible"] else 1

    # --apply：先整文件备份（不删原件），再单事务写入
    if not args.no_backup:
        bak = db_path.with_name(
            db_path.name + f".bak-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        )
        shutil.copy2(db_path, bak)
        print(f"[migrate_legacy_skill_methods] 已备份: {bak}")

    conn = _open_rw(db_path)
    try:
        missing = [
            t for t in ("skill_nominations", "route_migration_log")
            if not _has_table(conn, t)
        ]
        mem_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)")}
        missing_cols = [
            c for c in ("route", "lifecycle", "inject_tier") if c not in mem_cols
        ]
        if missing or missing_cols:
            print(
                "[migrate_legacy_skill_methods] 拒绝 --apply：目标库缺表/缺列 "
                f"tables={missing} cols={missing_cols}，请先跑 2.1 schema 升级"
                "（connect_memory / init_db）",
                file=sys.stderr,
            )
            return 2
        plan = build_plan(
            conn,
            routes=routes,
            statuses=statuses,
            trust_legacy_route=bool(args.trust_legacy_route),
            judge_mode=args.judge_mode,
        )
        print(f"[migrate_legacy_skill_methods] 将迁移 {plan['eligible']} 行（batch={batch_id}）")
        applied = apply_plan(conn, plan, batch_id=batch_id)
        after = build_plan(
            conn,
            routes=routes,
            statuses=statuses,
            trust_legacy_route=bool(args.trust_legacy_route),
            judge_mode=args.judge_mode,
        )
    finally:
        conn.close()

    report = {
        "generated_at": _now_iso(),
        "db_path": str(db_path),
        "apply": True,
        "batch_id": batch_id,
        "routes": list(routes),
        "statuses": list(statuses),
        "trust_legacy_route": bool(args.trust_legacy_route),
        "plan": plan,
        "applied": applied,
        "remaining_eligible_after_apply": after["eligible"],
        "items": plan["items"][:MAX_ITEMS],
    }
    _write_report(report, report_path)
    _print_plan(report, report_path)
    print(f"[migrate_legacy_skill_methods] 实跑: {applied}")
    print(
        f"[migrate_legacy_skill_methods] 复跑幂等检查：仍待迁移 {after['eligible']} 行"
        f"（应为 0；库内 route=skill 合计 {after['already_skill_total']}）"
    )
    return 0 if after["eligible"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
