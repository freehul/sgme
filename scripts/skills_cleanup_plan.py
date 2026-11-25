# -*- coding: utf-8 -*-
"""scripts/skills_cleanup_plan.py：技能库清洁计划（**只读**，产物是三份清单）。

目的
----
2.1 技能全量入库后要先回答「哪些该留、哪些该并、哪些该删」，再动手。
本脚本只**读**数据、出计划，一行都不改（不看直觉、不看名字好不好听）：

========  =====================================================================
清单       判据
========  =====================================================================
``keep``   ① 近 30 天有消费（``skill_usage_daily`` 有行）
           ② 有入向依赖（``skill_uses.dst``，别的技能用它）
           ③ 被 wiki 引用（``wiki_pages`` 的标题/正文/标签提到技能名）
``merge``  同前缀簇里的近重复：``hermes-*`` / ``sgme-*`` / ``douyin-*`` / 名字含 ``video``
           （簇内 ≥2 个才成组；组内成员必须都不满足 ``keep`` 判据才进 merge）
``delete`` 零调用、零入向引用、零 wiki 引用，且不在任何 merge 簇里
========  =====================================================================

用法
----
    python scripts/skills_cleanup_plan.py
    python scripts/skills_cleanup_plan.py --db tmp/skills.db --usage-db tmp/memory.db
    python scripts/skills_cleanup_plan.py --days 30 --out tmp/skills_cleanup_plan.json

数据源与降级
------------
- 技能主表：``--db``（缺省 ``$SGME_HOME/data/skills.db``）；
- 消费统计：``skill_usage_daily`` 在**记忆库**里（``db.py::SKILL_USAGE_DDL``）。
  ``--usage-db`` 缺省取与技能库同目录的 ``memory.db``；库文件或表不存在 →
  **跳过并在报告里注明**（不猜、不报错）；
- wiki 引用：同 ``--usage-db`` 库的 ``wiki_pages``；无表则跳过并注明。

只读保证：全部连接用 URI ``mode=ro``；跑完目标库 ``mtime`` 与 ``sha256`` 不变。
退出码：0 = 正常；2 = 用法/路径错误。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 允许直接 `python scripts/xxx.py` 时从仓库根导入 sgme
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

#: 计划默认落点（仓库根 tmp/）
DEFAULT_OUT = Path("tmp") / "skills_cleanup_plan.json"
#: 热集回溯天数（近 N 天有消费即 keep）
DEFAULT_DAYS = 30

#: 近重复前缀簇（整改意见 §七 给的四个观察簇）
MERGE_PREFIXES: tuple[str, ...] = ("hermes-", "sgme-", "douyin-")
#: 名字含该子串即视为同簇（视频生产流水线）
MERGE_CONTAINS = "video"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str | None:
    """整文件 sha256（只读指纹，用于「跑完库没变」自证）。"""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _default_db_path() -> Path:
    from sgme import config

    return Path(config.DATA_DIR) / "skills.db"


def _open_ro(db_path: Path) -> sqlite3.Connection:
    """只读连接（URI mode=ro）：本脚本绝不写任何库。"""
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _load_skills(conn: sqlite3.Connection) -> list[dict]:
    """主表技能清单（含 tags 原文，供分簇判据使用）。"""
    return [dict(r) for r in conn.execute(
        """
        SELECT name, description, category, tags, version, pattern, source,
               COALESCE(status,'active') AS status, updated_at
        FROM skills ORDER BY name
        """
    ).fetchall()]


def _load_usage(usage_db: Path, days: int) -> tuple[dict[str, int], str]:
    """近 N 天消费次数 ``{name: calls}``；返回 ``(数据, 说明)``。

    库/表不存在时不报错，说明里写清跳过原因（计划里要能看出来「为什么全是 0 调用」）。
    """
    if not usage_db.is_file():
        return {}, f"跳过：消费统计库不存在（{usage_db}）"
    conn = _open_ro(usage_db)
    try:
        if not _table_exists(conn, "skill_usage_daily"):
            return {}, "跳过：skill_usage_daily 表不存在（该库未启用技能消费埋点）"
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, days))).strftime("%Y-%m-%d")
        rows = conn.execute(
            """
            SELECT skill, SUM(calls) AS calls
            FROM skill_usage_daily
            WHERE day >= ? AND skill != '-'
            GROUP BY skill
            """,
            (cutoff,),
        ).fetchall()
        return {str(r["skill"]): int(r["calls"] or 0) for r in rows}, f"近 {days} 天消费统计已加载"
    finally:
        conn.close()


def _load_incoming(conn: sqlite3.Connection) -> dict[str, int]:
    """入向依赖计数 ``{dst: n}``（别的技能 uses 了它 → 删不得）。"""
    if not _table_exists(conn, "skill_uses"):
        return {}
    rows = conn.execute(
        "SELECT dst, COUNT(*) AS n FROM skill_uses GROUP BY dst"
    ).fetchall()
    return {str(r["dst"]): int(r["n"] or 0) for r in rows}


def _load_wiki_refs(usage_db: Path, names: list[str]) -> tuple[dict[str, int], str]:
    """wiki 引用计数 ``{name: n}``（标题/分类/标签/正文提到技能名）。

    无库/无表 → 返回 ``({}, 说明)``；逐名 LIKE 匹配（百级技能 × 千级页面，亚秒级）。
    """
    if not usage_db.is_file():
        return {}, f"跳过：知识库不存在（{usage_db}）"
    conn = _open_ro(usage_db)
    try:
        if not _table_exists(conn, "wiki_pages"):
            return {}, "跳过：wiki_pages 表不存在"
        refs: dict[str, int] = {}
        for name in names:
            if not name:
                continue
            pat = f"%{name}%"
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM wiki_pages
                WHERE COALESCE(title,'') LIKE ? OR COALESCE(category,'') LIKE ?
                   OR COALESCE(tags,'') LIKE ? OR COALESCE(content,'') LIKE ?
                """,
                (pat, pat, pat, pat),
            ).fetchone()
            n = int(row["n"] or 0) if row is not None else 0
            if n:
                refs[name] = n
        return refs, "wiki 引用已扫描"
    finally:
        conn.close()


def _merge_cluster(name: str) -> str | None:
    """名字落在哪个近重复簇（``prefix:hermes`` / ``contains:video``）；否则 None。"""
    low = (name or "").lower()
    for prefix in MERGE_PREFIXES:
        if low.startswith(prefix):
            return f"prefix:{prefix.rstrip('-')}"
    if MERGE_CONTAINS in low:
        return f"contains:{MERGE_CONTAINS}"
    return None


def build_plan(db_path: Path, usage_db: Path, days: int = DEFAULT_DAYS) -> dict:
    """产出 keep / merge / delete 三清单（纯读，不改任何库）。"""
    if not db_path.is_file():
        raise FileNotFoundError(f"skills.db 不存在: {db_path}")
    conn = _open_ro(db_path)
    try:
        skills = _load_skills(conn)
        incoming = _load_incoming(conn)
    finally:
        conn.close()

    usage, usage_note = _load_usage(usage_db, days)
    names = [str(s["name"]) for s in skills]
    wiki_refs, wiki_note = _load_wiki_refs(usage_db, names)

    keep: list[dict] = []
    candidates: list[dict] = []
    for s in skills:
        name = str(s["name"])
        reason: list[str] = []
        if usage.get(name, 0) > 0:
            reason.append(f"近 {days} 天消费 {usage[name]} 次")
        if incoming.get(name, 0) > 0:
            reason.append(f"入向依赖 {incoming[name]} 条（skill_uses.dst）")
        if wiki_refs.get(name, 0) > 0:
            reason.append(f"wiki 引用 {wiki_refs[name]} 页")
        entry = {
            "name": name,
            "category": s.get("category"),
            "version": s.get("version"),
            "status": s.get("status"),
            "calls": int(usage.get(name, 0)),
            "incoming": int(incoming.get(name, 0)),
            "wiki_refs": int(wiki_refs.get(name, 0)),
            "cluster": _merge_cluster(name),
        }
        if reason:
            entry["reasons"] = reason
            keep.append(entry)
        else:
            candidates.append(entry)

    # 分簇：同簇 ≥2 个才成 merge 组（单个成簇名字没有「近重复」可言，走 delete 清单）
    by_cluster: dict[str, list[dict]] = {}
    for entry in candidates:
        cluster = entry.get("cluster")
        if cluster:
            by_cluster.setdefault(str(cluster), []).append(entry)
    merge: list[dict] = []
    merged_names: set[str] = set()
    for cluster in sorted(by_cluster):
        members = by_cluster[cluster]
        if len(members) < 2:
            continue
        merge.append({
            "cluster": cluster,
            "count": len(members),
            "members": [m["name"] for m in members],
        })
        merged_names.update(m["name"] for m in members)

    delete = [
        entry for entry in candidates
        if entry["name"] not in merged_names
    ]

    return {
        "generated_at": _now_iso(),
        "db_path": str(db_path),
        "usage_db": str(usage_db),
        "days": int(days),
        "readonly": True,
        "notes": {"usage": usage_note, "wiki": wiki_note},
        "counts": {
            "total": len(skills),
            "keep": len(keep),
            "merge": len(merge),
            "merge_members": len(merged_names),
            "delete": len(delete),
        },
        "keep": keep,
        "merge": merge,
        "delete": delete,
    }


def _sha_snapshot(paths: list[Path]) -> dict[str, dict]:
    """目标库指纹快照（只读自证：跑前跑后必须一致）。"""
    out: dict[str, dict] = {}
    for p in paths:
        if not p.is_file():
            out[str(p)] = {"exists": False}
            continue
        try:
            mtime = p.stat().st_mtime_ns
        except OSError:
            mtime = None
        out[str(p)] = {"exists": True, "mtime_ns": mtime, "sha256": _sha256_file(p)}
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="技能库清洁计划（只读，产出 keep/merge/delete）")
    parser.add_argument("--db", default=None, help="skills.db 路径（缺省=默认库）")
    parser.add_argument("--usage-db", default=None,
                        help="消费统计/wiki 所在库（缺省=技能库同目录 memory.db）")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="热集回溯天数（默认 30）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="计划输出路径")
    args = parser.parse_args(argv)

    db_path = Path(args.db) if args.db else _default_db_path()
    usage_db = Path(args.usage_db) if args.usage_db else db_path.parent / "memory.db"
    out_path = Path(args.out)
    try:
        days = int(args.days)
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    if days <= 0:
        print("[skills_cleanup_plan] --days 必须为正整数", file=sys.stderr)
        return 2

    watched = [db_path, usage_db]
    before = _sha_snapshot(watched)
    try:
        plan = build_plan(db_path, usage_db, days)
    except FileNotFoundError as e:
        print(f"[skills_cleanup_plan] {e}", file=sys.stderr)
        return 2

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp")
    tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(out_path)

    after = _sha_snapshot(watched)
    plan["readonly_verified"] = before == after
    tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(out_path)

    counts = plan["counts"]
    print(f"[skills_cleanup_plan] 库: {db_path}（消费/wiki 源: {usage_db}）")
    print(f"[skills_cleanup_plan] 总技能 {counts['total']}："
          f"keep {counts['keep']} / merge {counts['merge']} 组({counts['merge_members']} 个)"
          f" / delete {counts['delete']}")
    print(f"[skills_cleanup_plan] 消费统计: {plan['notes']['usage']}")
    print(f"[skills_cleanup_plan] wiki 引用: {plan['notes']['wiki']}")
    print(f"[skills_cleanup_plan] 只读自证: {'库未变化 ✓' if plan['readonly_verified'] else '⚠️ 库发生变化'}")
    print(f"[skills_cleanup_plan] 计划: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
