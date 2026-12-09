#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/tech_memory_purge.py：技术记忆清理（2026-12-09 用户拍板「A′」）。

判据（严格并集，不得扩大范围）：
  A = memories.route ∈ {'skill', 'skill_candidate', 'wiki_candidate'}
  B = memory_tags.dimension_id ∈ {'tech_stack', 'environment'}
  目标集 = A ∪ B（去重；生产口径 764 + 1332 − 177 = 1893 条）

安全设计：
- 默认 dry-run：只输出清单与统计，不写库
- --apply 才写：UPDATE memories SET status='rejected',
  reject_reason='tech_content_not_person'（对齐 memory_dao.reject_memory 口径：
  status='rejected' + rejected_at + reject_reason；不物理删除，
  可经 memory_unreject 恢复）；已是 rejected 的行跳过（不覆写他人拒绝原因）
- --apply 前必须 --backup 导出基线 JSON（memory_id/content/route/tags/created_at），
  文件已存在则拒绝覆盖
- 旁表对账：skill_candidates（skills.db）/ skill_nominations / memory_pages /
  wiki 间接——这些表不随 memories.status 变化，dry-run 必报孤儿行数；
  默认只报告，--purge-orphans（仅 --apply）才删指针行
  （wiki 页正文是知识内容、不是派生指针，--purge-orphans 也不删，遵「原件永不删」）
- --limit N：小批量试跑（目标集截断并明示）
- --db：显式库路径；缺省读环境变量 SGME_TECH_PURGE_DB；两者皆无 → 报错退出
  （禁止硬编码数据库路径；生产调用由主控显式传参）

schema 依据（sgme/data/db.py 核实）：
- memories：status TEXT DEFAULT 'active'（无 CHECK）、rejected_at、reject_reason、
  route（2.0 元数据列；NULL/''/memory 均按「人相关记忆」）
- memory_tags：(memory_id, dimension_id) 复合主键，idx_tags_dim(dimension_id, memory_id)
- skill_candidates：**skills.db（独立库文件）**，memory_id UNIQUE
- skill_nominations：memory.db，无 memory_id 列——source_ref 取记忆 source_ref、
  缺省回退 memory_id（engine/routing.py:319），故按 source_ref 双向匹配
- wiki_pages：wiki.db，derived_from 是 **page_id** 数组（无 memory_id 列），
  记忆↔页关联走 memory_pages（memory_id, kind, ref_id）
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

#: 判据 A：route 取值（三平面分流的技能/知识候选面）
ROUTE_CRITERIA: tuple[str, ...] = ("skill", "skill_candidate", "wiki_candidate")
#: 判据 B：维度 id（2026-12-02 D21-20 已从注册表停用，存量 tags 行仍在）
DIM_CRITERIA: tuple[str, ...] = ("tech_stack", "environment")
#: 拒绝原因（与 memory_dao.reject_memory 同一 status='rejected' 通道）
REJECT_REASON: str = "tech_content_not_person"
#: IN 子句分块（SQLite 变量数上限防御）
CHUNK: int = 500
#: --db 缺省时的环境变量名
DB_ENV_VAR: str = "SGME_TECH_PURGE_DB"


def _now_iso() -> str:
    """UTC ISO8601（与 data 层 DAO 同格式）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_db_path(args: argparse.Namespace) -> Path:
    """解析库路径：--db → 环境变量 → 报错退出（fail-closed，禁止硬编码）。"""
    if args.db:
        return Path(args.db).expanduser().resolve()
    env = os.environ.get(DB_ENV_VAR, "").strip()
    if env:
        return Path(env).expanduser().resolve()
    raise SystemExit(
        f"[tech-purge] 未指定库路径：请用 --db <memory.db 路径> 或设置环境变量 "
        f"{DB_ENV_VAR}（禁止硬编码默认路径）"
    )


def _open_ro(path: Path) -> sqlite3.Connection:
    """只读连接（dry-run 与对账一律走这里，写尝试天然失败）。"""
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _open_rw(path: Path) -> sqlite3.Connection:
    """读写连接（仅 --apply）。"""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    """表存在性（对账容错：老库/精简库缺表时跳过该路，不崩）。"""
    try:
        conn.execute(f"SELECT 1 FROM {table} LIMIT 1")
        return True
    except sqlite3.OperationalError:
        return False


def _chunks(ids: list[str], size: int = CHUNK) -> Iterable[list[str]]:
    for i in range(0, len(ids), size):
        yield ids[i : i + size]


def _in_placeholders(n: int) -> str:
    return ",".join("?" * n)


def compute_targets(
    conn: sqlite3.Connection, *, limit: int | None = None
) -> dict[str, Any]:
    """计算判据 A / B / 交集 / 并集目标集与分组统计（只读）。

    Args:
        conn: memory.db 只读连接。
        limit: 截断目标集（小批量试跑）；None = 全量。

    Returns:
        dict：ids（并集，截断后）、set_a、set_b、intersection、by_route、by_dim、
        already_rejected、total_full（未截断的并集总数）。
    """
    route_placeholders = _in_placeholders(len(ROUTE_CRITERIA))
    dim_placeholders = _in_placeholders(len(DIM_CRITERIA))

    set_a = {
        r["memory_id"]
        for r in conn.execute(
            f"SELECT memory_id FROM memories WHERE route IN ({route_placeholders})",
            ROUTE_CRITERIA,
        )
    }
    set_b = {
        r["memory_id"]
        for r in conn.execute(
            f"SELECT DISTINCT memory_id FROM memory_tags "
            f"WHERE dimension_id IN ({dim_placeholders})",
            DIM_CRITERIA,
        )
    }
    intersection = set_a & set_b
    target_ids = set_a | set_b

    # 分组统计（在截断前按全量目标集计）
    by_route: dict[str, int] = {}
    by_dim: dict[str, int] = {}
    if target_ids:
        for mid in target_ids:
            row = conn.execute(
                "SELECT route FROM memories WHERE memory_id=?", (mid,)
            ).fetchone()
            key = (row["route"] if row is not None and row["route"] else "NULL/''")
            by_route[key] = by_route.get(key, 0) + 1
        for mid in target_ids:
            dims = [
                r["dimension_id"]
                for r in conn.execute(
                    "SELECT dimension_id FROM memory_tags WHERE memory_id=?",
                    (mid,),
                )
            ]
            for d in dims:
                if d in DIM_CRITERIA:
                    by_dim[d] = by_dim.get(d, 0) + 1

    already_rejected = 0
    if target_ids:
        already_rejected = conn.execute(
            f"SELECT COUNT(*) FROM memories WHERE memory_id IN "
            f"({_in_placeholders(len(target_ids))}) AND status='rejected'",
            list(target_ids),
        ).fetchone()[0]

    ordered = sorted(target_ids)  # 确定性顺序（试跑可复现）
    if limit is not None and limit >= 0:
        ordered = ordered[:limit]

    return {
        "ids": ordered,
        "set_a": sorted(set_a),
        "set_b": sorted(set_b),
        "intersection": sorted(intersection),
        "by_route": by_route,
        "by_dim": by_dim,
        "already_rejected": already_rejected,
        "total_full": len(target_ids),
    }


def backup_memories(
    conn: sqlite3.Connection,
    memory_ids: list[str],
    backup_path: Path,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """导出基线备份 JSON（memory_id/content/route/tags/created_at）。

    文件已存在 → 拒绝覆盖（SystemExit）。extra（如 --purge-orphans 的孤儿行
    快照）并入同一份 JSON，保证回退锚点完整。
    """
    if backup_path.exists():
        raise SystemExit(f"[tech-purge] 备份文件已存在，拒绝覆盖：{backup_path}")

    rows = []
    for mid in memory_ids:
        row = conn.execute(
            "SELECT memory_id, content, route, created_at FROM memories WHERE memory_id=?",
            (mid,),
        ).fetchone()
        if row is None:
            continue
        tags = [
            r["dimension_id"]
            for r in conn.execute(
                "SELECT dimension_id FROM memory_tags WHERE memory_id=? ORDER BY dimension_id",
                (mid,),
            )
        ]
        rows.append(
            {
                "memory_id": row["memory_id"],
                "content": row["content"],
                "route": row["route"],
                "tags": tags,
                "created_at": row["created_at"],
            }
        )

    payload: dict[str, Any] = {
        "generated_at": _now_iso(),
        "reason": REJECT_REASON,
        "criteria": {
            "routes": list(ROUTE_CRITERIA),
            "dimensions": list(DIM_CRITERIA),
        },
        "memories": rows,
    }
    if extra:
        payload.update(extra)
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = backup_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(backup_path)  # 原子写：半成品不会留下
    return payload


def orphan_report(
    mem_conn: sqlite3.Connection,
    skills_path: Path | None,
    wiki_path: Path | None,
    target_ids: list[str],
) -> dict[str, Any]:
    """旁表对账：报出各旁表指向目标记忆的孤儿行数（只读，默认处置=不删）。

    - skill_candidates（skills.db）：memory_id 直配
    - skill_nominations（memory.db）：source_ref 直配 memory_id（routing.py 回退口径）
      或经 memory_sources 取目标记忆的 source_ref
    - memory_pages（memory.db）：memory_id 直配，按 kind 分组
    - wiki_pages（wiki.db）：schema 无 memory_id 列（derived_from 指向 page_id），
      无法直配——改为报「经 memory_pages 被目标记忆引用的 wiki 页数」（间接孤儿）
    """
    report: dict[str, Any] = {}
    if not target_ids:
        return report

    # 1) skill_candidates（独立库 skills.db）
    sc: dict[str, Any] = {"available": False, "orphan_rows": 0}
    if skills_path is not None and skills_path.exists():
        skills_conn = _open_ro(skills_path)
        try:
            if _has_table(skills_conn, "skill_candidates"):
                sc["available"] = True
                total = 0
                for part in _chunks(target_ids):
                    total += skills_conn.execute(
                        f"SELECT COUNT(*) FROM skill_candidates WHERE memory_id IN "
                        f"({_in_placeholders(len(part))})",
                        part,
                    ).fetchone()[0]
                sc["orphan_rows"] = total
        finally:
            skills_conn.close()
    report["skill_candidates"] = sc

    # 2) skill_nominations（source_ref 双向匹配）
    source_refs: set[str] = set()
    if _has_table(mem_conn, "memory_sources"):
        source_refs = {
            r["source_ref"]
            for r in mem_conn.execute(
                "SELECT DISTINCT source_ref FROM memory_sources WHERE memory_id IN "
                f"({_in_placeholders(len(target_ids))})",
                target_ids,
            )
        }
    match_values = list(set(target_ids) | source_refs)
    nom = {"match_via_memory_id": 0, "match_via_source_ref": 0, "total": 0}
    if _has_table(mem_conn, "skill_nominations"):
        for part in _chunks(match_values):
            rows = mem_conn.execute(
                f"SELECT source_ref FROM skill_nominations WHERE source_ref IN "
                f"({_in_placeholders(len(part))})",
                part,
            ).fetchall()
            for r in rows:
                ref = r["source_ref"]
                if ref in set(target_ids):
                    nom["match_via_memory_id"] += 1
                else:
                    nom["match_via_source_ref"] += 1
                nom["total"] += 1
    report["skill_nominations"] = nom

    # 3) memory_pages（按 kind 分组）
    mp: dict[str, Any] = {"total": 0, "by_kind": {}}
    if _has_table(mem_conn, "memory_pages"):
        for part in _chunks(target_ids):
            rows = mem_conn.execute(
                f"SELECT kind, COUNT(*) c FROM memory_pages WHERE memory_id IN "
                f"({_in_placeholders(len(part))}) GROUP BY kind",
                part,
            ).fetchall()
            for r in rows:
                mp["by_kind"][r["kind"]] = mp["by_kind"].get(r["kind"], 0) + r["c"]
                mp["total"] += r["c"]
    report["memory_pages"] = mp

    # 4) wiki 间接：被目标记忆经 memory_pages 引用的 wiki 页
    wiki: dict[str, Any] = {"available": False, "referenced_pages": 0}
    if wiki_path is not None and wiki_path.exists() and _has_table(mem_conn, "memory_pages"):
        wiki["available"] = True
        wiki_conn = _open_ro(wiki_path)
        try:
            ref_ids = [
                r["ref_id"]
                for r in mem_conn.execute(
                    f"SELECT DISTINCT ref_id FROM memory_pages "
                    f"WHERE memory_id IN ({_in_placeholders(len(target_ids))}) "
                    "AND kind='wiki'",
                    target_ids,
                )
            ]
            wiki["referenced_pages"] = 0
            if _has_table(wiki_conn, "wiki_pages"):
                for part in _chunks(ref_ids):
                    wiki["referenced_pages"] += wiki_conn.execute(
                        f"SELECT COUNT(*) FROM wiki_pages WHERE page_id IN "
                        f"({_in_placeholders(len(part))})",
                        part,
                    ).fetchone()[0]
        finally:
            wiki_conn.close()
    report["wiki_pages"] = wiki
    report["wiki_pages"]["note"] = (
        "schema 无 memory_id 列（derived_from 指向 page_id），无法直配；"
        "间接影响 = 经 memory_pages 被目标记忆引用的 wiki 页数"
    )
    return report


def apply_purge(
    mem_conn: sqlite3.Connection,
    memory_ids: list[str],
    *,
    now: str | None = None,
) -> int:
    """标记目标记忆 rejected（跳过已是 rejected 的行），返回本次新标记条数。"""
    now = now or _now_iso()
    marked = 0
    for part in _chunks(memory_ids):
        cur = mem_conn.execute(
            f"UPDATE memories SET status='rejected', rejected_at=?, reject_reason=? "
            f"WHERE memory_id IN ({_in_placeholders(len(part))}) AND status!='rejected'",
            [now, REJECT_REASON, *part],
        )
        marked += cur.rowcount
    mem_conn.commit()
    return marked


def purge_orphans(
    mem_conn: sqlite3.Connection,
    skills_path: Path | None,
    target_ids: list[str],
) -> dict[str, int]:
    """删除指向目标记忆的旁表指针行（仅 --purge-orphans；wiki 页正文不删）。

    删除对象：skill_candidates 行（skills.db）、skill_nominations 行、
    memory_pages 行——均为派生指针。wiki 页正文是知识内容（原件），
    遵「原件永不删」不在本脚本删除。
    """
    deleted: dict[str, int] = {}
    for part in _chunks(target_ids):
        if _has_table(mem_conn, "memory_pages"):
            cur = mem_conn.execute(
                f"DELETE FROM memory_pages WHERE memory_id IN "
                f"({_in_placeholders(len(part))})",
                part,
            )
            deleted["memory_pages"] = deleted.get("memory_pages", 0) + cur.rowcount
        source_refs: list[str] = []
        if _has_table(mem_conn, "memory_sources"):
            source_refs = [
                r["source_ref"]
                for r in mem_conn.execute(
                    "SELECT DISTINCT source_ref FROM memory_sources WHERE memory_id IN "
                    f"({_in_placeholders(len(part))})",
                    part,
                )
            ]
        match_values = list(set(part) | set(source_refs))
        if _has_table(mem_conn, "skill_nominations"):
            for mpart in _chunks(match_values):
                cur = mem_conn.execute(
                    f"DELETE FROM skill_nominations WHERE source_ref IN "
                    f"({_in_placeholders(len(mpart))})",
                    mpart,
                )
                deleted["skill_nominations"] = (
                    deleted.get("skill_nominations", 0) + cur.rowcount
                )
    mem_conn.commit()

    if skills_path is not None and skills_path.exists():
        skills_conn = _open_rw(skills_path)
        try:
            if _has_table(skills_conn, "skill_candidates"):
                for part in _chunks(target_ids):
                    cur = skills_conn.execute(
                        f"DELETE FROM skill_candidates WHERE memory_id IN "
                        f"({_in_placeholders(len(part))})",
                        part,
                    )
                    deleted["skill_candidates"] = (
                        deleted.get("skill_candidates", 0) + cur.rowcount
                    )
                skills_conn.commit()
        finally:
            skills_conn.close()
    return deleted


def _print_report(t: dict[str, Any], orphans: dict[str, Any], *, limited: bool) -> None:
    print(f"[tech-purge] 判据 A（route∈{list(ROUTE_CRITERIA)}）: {len(t['set_a'])} 条")
    print(f"[tech-purge] 判据 B（维度∈{list(DIM_CRITERIA)}）: {len(t['set_b'])} 条")
    print(f"[tech-purge] 交集（A∩B）: {len(t['intersection'])} 条")
    print(f"[tech-purge] 目标集（A∪B 去重）: {t['total_full']} 条")
    if limited:
        print(f"[tech-purge] --limit 生效：本次处理 {len(t['ids'])} 条")
    print(f"[tech-purge] 按 route 分组: {t['by_route']}")
    print(f"[tech-purge] 按维度分组: {t['by_dim']}")
    print(f"[tech-purge] 目标集中已是 rejected（apply 时跳过）: {t['already_rejected']} 条")
    print("[tech-purge] 旁表对账（默认只报告，不删）:")
    sc = orphans.get("skill_candidates", {})
    print(
        f"  - skill_candidates（skills.db"
        f"{'，可用' if sc.get('available') else '，未找到跳过'}）: "
        f"{sc.get('orphan_rows', 0)} 行指向目标记忆"
    )
    nom = orphans.get("skill_nominations", {})
    print(
        f"  - skill_nominations: {nom.get('total', 0)} 行"
        f"（直配 memory_id {nom.get('match_via_memory_id', 0)} / "
        f"经 memory_sources {nom.get('match_via_source_ref', 0)}）"
    )
    mp = orphans.get("memory_pages", {})
    print(f"  - memory_pages: {mp.get('total', 0)} 行（按 kind: {mp.get('by_kind', {})}）")
    wp = orphans.get("wiki_pages", {})
    print(
        f"  - wiki_pages: 无 memory_id 列不可直配；经 memory_pages 间接受影响页 "
        f"{wp.get('referenced_pages', 0)} 个"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="技术记忆清理（判据 A∪B，默认 dry-run，可恢复）"
    )
    parser.add_argument(
        "--db",
        default=None,
        help=f"memory.db 路径（缺省读环境变量 {DB_ENV_VAR}；两者皆无则报错退出）",
    )
    parser.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    parser.add_argument(
        "--backup",
        default=None,
        help="--apply 必填：基线备份 JSON 路径（已存在拒绝覆盖）",
    )
    parser.add_argument(
        "--purge-orphans",
        action="store_true",
        help="--apply 时一并删除旁表指针行（skill_candidates/skill_nominations/"
        "memory_pages；不删 wiki 页正文）",
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="小批量试跑：只处理前 N 条目标记忆"
    )
    args = parser.parse_args(argv)

    db_path = _resolve_db_path(args)
    print(f"[tech-purge] 库: {db_path}")

    mem_conn = _open_ro(db_path)
    try:
        targets = compute_targets(mem_conn, limit=args.limit)
    finally:
        mem_conn.close()

    skills_path = db_path.parent / "skills.db"
    wiki_path = db_path.parent / "wiki.db"

    mem_conn = _open_ro(db_path)
    try:
        orphans = orphan_report(mem_conn, skills_path, wiki_path, targets["ids"])
    finally:
        mem_conn.close()

    _print_report(targets, orphans, limited=args.limit is not None)

    if not args.apply:
        print("[tech-purge] DRY-RUN：未写库。确认无误后 --apply（须先 --backup）")
        return 0

    if not args.backup:
        print("[tech-purge] --apply 必须带 --backup <路径>（基线备份先行）")
        return 2
    if not targets["ids"]:
        print("[tech-purge] 目标集为空，无事可做")
        return 0

    backup_path = Path(args.backup).expanduser()
    # 写库前先备份（原件永不删的前提是可回退）
    rw = _open_rw(db_path)
    try:
        payload = backup_memories(
            rw,
            targets["ids"],
            backup_path,
            extra={"orphan_rows": orphans} if args.purge_orphans else None,
        )
        marked = apply_purge(rw, targets["ids"])
        deleted = {}
        if args.purge_orphans:
            deleted = purge_orphans(rw, skills_path, targets["ids"])
    finally:
        rw.close()

    print(f"[tech-purge] 备份: {backup_path}（{len(payload['memories'])} 条记忆）")
    print(
        f"[tech-purge] 标记 rejected: {marked} 条"
        f"（判据命中 {targets['total_full']} 条，"
        f"已 rejected 跳过 {targets['already_rejected']} 条）"
    )
    if args.purge_orphans:
        print(f"[tech-purge] 删除旁表指针行: {deleted}")
        print("[tech-purge] wiki 页正文未删（知识内容是原件，遵「原件永不删」）")
    print("[tech-purge] 完成。误清可经 memory_unreject 恢复（status='active'）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
