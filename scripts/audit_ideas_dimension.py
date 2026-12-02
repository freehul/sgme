# -*- coding: utf-8 -*-
"""scripts/audit_ideas_dimension.py：存量 ``ideas`` 维度行审计（只读，默认零写入）。

背景（方案 V2.2 §5.2；D21-33）
------------------------------
``ideas`` 已从「用户画像维度轴」退出（创意升为与 ``project_meta`` / ``demands`` 并列的
独立池；唯一写入口 = ``POST /v1/admin/ideas`` / MCP ``idea_add``）。注册表删除维度后，
**历史记忆行的 ``dimensions`` 一律不动**——本脚本只审计存量 ``memory_tags.dimension_id=
'ideas'`` 的行，回答三个问题：

1. 有多少条、都在什么时间产生（按 ``created_at`` 年/月分布）；
2. 哪些属于 **2026-08-13 前自动打标**（创意池独立日之前的 L2 自动标签）；
3. 这些行的质量轴 / 生命周期 / route / 共现维度分布，以及内容是否已在 ``ideas`` 独立池里
   （转池状态）。

输出两份清单（方案 §5.2 的「人工创建 / 自动生成」）：
- ``auto_generated``：``created_at < cutoff``（默认 2026-08-13），历史自动打标期；
- ``human_created``：``created_at >= cutoff``，创意池改人工指令后的行（也可能是旧提示词
  残留，需人工抽检）。

只读承诺
--------
全程 URI ``mode=ro``，报告写 ``tmp/``（gitignore）；dry-run 结束校验目标库 sha256 与
mtime 未变化。**不删任何行、不改任何标签**——「转池」是后续批量脚本，本脚本只出报告。

用法
----
    python scripts/audit_ideas_dimension.py --db tmp/memory_snapshot.db
    python scripts/audit_ideas_dimension.py --db tmp/memory_snapshot.db --out-dir tmp/audit_212

输出：``<out-dir>/ideas_dimension_audit.json`` + ``.md``。

退出码：0 = 正常；1 = 审计口径不自洽（计数对不上）；2 = 用法/库不存在。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

#: 创意池独立日：此前 L2 会自动给创意打 ideas 标签（V2.2 §5.2）
DEFAULT_CUTOFF = "2026-08-13"
#: 报告明细上限（计数始终全量真值）
MAX_ITEMS = 500


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _open_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _normalize_content(text: str | None) -> str:
    """内容指纹口径：压空白 + strip（与 ``skill_nomination_dao.normalize_content_hash`` 同源）。"""
    return " ".join(str(text or "").split())


def _month_key(created_at: str | None) -> str:
    value = str(created_at or "").strip()
    return value[:7] if len(value) >= 7 else "(unknown)"


def _bucket_for(created_at: str | None, cutoff: str) -> str:
    """时间分类：cutoff 之前 = 自动打标期，之后 = 人工/新链路期。"""
    value = str(created_at or "").strip()
    if not value:
        return "missing_created_at"
    return "auto_generated" if value[:10] < cutoff else "human_created"


_SESSION_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})_")


def _source_date(source_ref: str | None) -> str | None:
    """从 memory_sources.source_ref 提取原始会话日期（``YYYYMMDD_hash:seq`` 形态）。

    2026-10-31 全量重建把存量 memories.created_at 统一重置到重建日之后，
    ``created_at`` 已不能回答「这条创意是哪天产生的」；source_ref 的会话日期
    是仅存的可追溯时间锚（UUID 形态的导入来源没有日期 → None）。
    """
    m = _SESSION_DATE_RE.match(str(source_ref or "").strip())
    if not m:
        return None
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"


def build_report(db_path: Path, *, cutoff: str = DEFAULT_CUTOFF) -> dict:
    """只读扫描 ``memory_tags.dimension_id='ideas'`` → 审计报告 dict。"""
    conn = _open_ro(db_path)
    try:
        tag_rows = conn.execute(
            "SELECT memory_id FROM memory_tags WHERE dimension_id='ideas'"
        ).fetchall()
        tag_memory_ids = sorted({str(r[0]) for r in tag_rows})
        mem_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)")}
        # 2.1 前的老库缺 type_axis / lifecycle / inject_tier：缺列按 NULL 出报告
        type_axis_expr = "type_axis" if "type_axis" in mem_cols else "NULL AS type_axis"
        lifecycle_expr = "lifecycle" if "lifecycle" in mem_cols else "NULL AS lifecycle"
        inject_expr = "inject_tier" if "inject_tier" in mem_cols else "NULL AS inject_tier"
        rows = []
        for mid in tag_memory_ids:
            row = conn.execute(
                f"SELECT memory_id, content, memory_type, {type_axis_expr},"
                f" created_at, updated_at, status, {lifecycle_expr}, route, {inject_expr}"
                " FROM memories WHERE memory_id=?",
                (mid,),
            ).fetchone()
            if row is None:
                # 悬挂标签（memory 已不存在）单独计数，不混入清单
                rows.append({"memory_id": mid, "dangling": True})
                continue
            dims = [
                str(r[0])
                for r in conn.execute(
                    "SELECT dimension_id FROM memory_tags WHERE memory_id=?"
                    " ORDER BY dimension_id",
                    (mid,),
                ).fetchall()
            ]
            source_refs = [
                str(r[0])
                for r in conn.execute(
                    "SELECT source_ref FROM memory_sources WHERE memory_id=?",
                    (mid,),
                ).fetchall()
            ]
            source_dates = sorted(
                d for d in (_source_date(ref) for ref in source_refs) if d
            )
            rows.append(
                {
                    "memory_id": mid,
                    "content": str(row["content"] or ""),
                    "memory_type": row["memory_type"],
                    "type_axis": row["type_axis"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "status": row["status"],
                    "lifecycle": row["lifecycle"],
                    "route": row["route"],
                    "inject_tier": row["inject_tier"],
                    "dimensions": dims,
                    "source_refs": source_refs,
                    "source_date": source_dates[0] if source_dates else None,
                }
            )

        # ideas 独立池现状 + 内容匹配（转池状态）
        ideas_pool_total = 0
        ideas_pool_exists = _has_table(conn, "ideas")
        pool_hashes: set[str] = set()
        if ideas_pool_exists:
            ideas_pool_total = int(
                conn.execute("SELECT COUNT(*) AS c FROM ideas").fetchone()[0] or 0
            )
            pool_hashes = {
                _normalize_content(r[0])
                for r in conn.execute("SELECT content FROM ideas").fetchall()
            }

        buckets: dict[str, list[dict]] = {
            "auto_generated": [],
            "human_created": [],
            "unknown_time": [],
        }
        dangling = 0
        timestamp_conflicts = 0
        created_at_reset_suspected = False
        for row in rows:
            if row.get("dangling"):
                dangling += 1
                continue
            # 只用 source_ref 的会话日期做「自动/人工」判定：created_at 已被 2026-10-31
            # 全量重建重置，拿它判会把所有存量都误判成重建后的人工创建。
            if row["source_date"]:
                bucket = _bucket_for(row["source_date"], cutoff)
                row["date_basis"] = "source_ref_date"
            else:
                bucket = "unknown_time"
                row["date_basis"] = "no_reliable_date"
            if (
                row["source_date"]
                and row["created_at"]
                and _bucket_for(row["source_date"], cutoff)
                != _bucket_for(row["created_at"], cutoff)
            ):
                timestamp_conflicts += 1
                if row["source_date"][:10] < cutoff <= str(row["created_at"])[:10]:
                    created_at_reset_suspected = True
            row["bucket"] = bucket
            row["in_ideas_pool"] = _normalize_content(row["content"]) in pool_hashes
            buckets[bucket].append(row)
    finally:
        conn.close()

    counts = {k: len(v) for k, v in buckets.items()}
    valid_rows = [r for b in buckets.values() for r in b]
    by_status = Counter(str(r["status"]) for r in valid_rows)
    by_lifecycle = Counter(str(r["lifecycle"]) for r in valid_rows)
    by_route = Counter(str(r["route"]) for r in valid_rows)
    by_type = Counter(str(r["memory_type"]) for r in valid_rows)
    by_month = Counter(_month_key(r["created_at"]) for r in valid_rows)
    by_date_basis = Counter(r["date_basis"] for r in valid_rows)
    source_dated = [r["source_date"] for r in valid_rows if r["source_date"]]
    created_at_only = Counter(_bucket_for(r["created_at"], cutoff) for r in valid_rows)
    co_dims: Counter[str] = Counter()
    for r in valid_rows:
        for dim in r["dimensions"]:
            if dim != "ideas":
                co_dims[dim] += 1
    content_hashes = Counter(_normalize_content(r["content"]) for r in valid_rows)
    duplicate_groups = {h: n for h, n in content_hashes.items() if n > 1 and h}
    in_pool = sum(1 for r in valid_rows if r["in_ideas_pool"])

    def _samples(bucket: str) -> list[dict]:
        out = []
        for r in buckets[bucket][:MAX_ITEMS]:
            out.append(
                {
                    "memory_id": r["memory_id"],
                    "created_at": r["created_at"],
                    "source_date": r["source_date"],
                    "date_basis": r["date_basis"],
                    "status": r["status"],
                    "lifecycle": r["lifecycle"],
                    "route": r["route"],
                    "memory_type": r["memory_type"],
                    "dimensions": r["dimensions"],
                    "in_ideas_pool": r["in_ideas_pool"],
                    "content_excerpt": r["content"][:160].replace("\n", " "),
                }
            )
        return out

    return {
        "generated_at": _now_iso(),
        "db_path": str(db_path),
        "cutoff": cutoff,
        "total_tag_rows": len(tag_rows),
        "total_distinct_memories": len(tag_memory_ids),
        "dangling_tags": dangling,
        "counts": counts,
        "counts_sum_matches_total": (
            sum(counts.values()) + dangling == len(tag_memory_ids)
        ),
        "distribution": {
            "by_status": dict(sorted(by_status.items())),
            "by_lifecycle": dict(sorted(by_lifecycle.items())),
            "by_route": dict(sorted(by_route.items())),
            "by_type": dict(sorted(by_type.items())),
            "by_month": dict(sorted(by_month.items())),
            "by_date_basis": dict(sorted(by_date_basis.items())),
            "co_dimensions": dict(sorted(co_dims.items(), key=lambda kv: -kv[1])),
        },
        "created_at_only_distribution": dict(sorted(created_at_only.items())),
        "timestamp_evidence": {
            "source_ref_dated_rows": len(source_dated),
            "source_ref_before_cutoff": sum(1 for d in source_dated if d < cutoff),
            "source_ref_after_cutoff": sum(1 for d in source_dated if d >= cutoff),
            "timestamp_conflicts": timestamp_conflicts,
            "created_at_reset_suspected": created_at_reset_suspected,
            "note": (
                "2026-10-31 全量重建重置了存量 created_at；有 source_ref 会话日期的行"
                "以 source_ref 为准，缺失的行列入「时间不明」需人工判清单"
            ),
        },
        "content": {
            "duplicate_groups": len(duplicate_groups),
            "duplicate_rows": sum(duplicate_groups.values()),
            "empty_content": sum(1 for r in valid_rows if not r["content"].strip()),
        },
        "ideas_pool": {
            "table_exists": ideas_pool_exists,
            "total": ideas_pool_total,
            "legacy_rows_already_in_pool": in_pool,
        },
        "items": {bucket: _samples(bucket) for bucket in buckets},
    }


def _write_markdown(report: dict, path: Path) -> Path:
    lines = [
        "# 存量 ideas 维度行审计报告（D21-33）",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 数据源：`{report['db_path']}`（只读快照）",
        f"- 自动打标分界：`{report['cutoff']}`（按 source_ref 会话日期；缺失者列时间不明）",
        f"- 标签行：{report['total_tag_rows']}；去重记忆：{report['total_distinct_memories']}；"
        f"悬挂标签：{report['dangling_tags']}",
        "",
        "## 两份清单",
        "",
        "| 清单 | 条数 | 含义 |",
        "|---|---:|---|",
        f"| 自动生成 | {report['counts']['auto_generated']} | source_ref 会话日期 < 2026-08-13（自动打标期） |",
        f"| 人工创建 | {report['counts']['human_created']} | source_ref 会话日期 >= 2026-08-13（新链路/人工） |",
        f"| 时间不明 | {report['counts']['unknown_time']} | 无 source_ref 会话日期，需人工判 |",
        "",
        f"> 仅按 created_at 统计（2026-10-31 重建后已失真，仅作对照）："
        f"{report['created_at_only_distribution']}",
        "> 时间证据："
        f"source_ref 可解析日期 {report['timestamp_evidence']['source_ref_dated_rows']} 行"
        f"（其中分界前 {report['timestamp_evidence']['source_ref_before_cutoff']} 行）；"
        f"与 created_at 冲突 {report['timestamp_evidence']['timestamp_conflicts']} 行；"
        f"疑似 created_at 被重建重置 = {report['timestamp_evidence']['created_at_reset_suspected']}。",
        "",
        "## 分布",
        "",
    ]
    dist = report["distribution"]
    for key, title in (
        ("by_status", "质量轴 status"),
        ("by_lifecycle", "生命周期 lifecycle"),
        ("by_route", "route"),
        ("by_type", "memory_type"),
        ("by_month", "created_at 月份"),
        ("by_date_basis", "时间证据来源"),
        ("co_dimensions", "共现维度"),
    ):
        values = dist[key]
        lines.append(f"### {title}")
        lines.append("")
        lines.append("| 值 | 条数 |")
        lines.append("|---|---:|")
        for k, v in values.items():
            lines.append(f"| `{k}` | {v} |")
        lines.append("")
    content = report["content"]
    pool = report["ideas_pool"]
    lines.extend(
        [
            "## 其他",
            "",
            f"- 重复内容组：{content['duplicate_groups']}（涉及 {content['duplicate_rows']} 行）",
            f"- 空正文：{content['empty_content']}",
            f"- ideas 独立池总数：{pool['total']}；存量标签行已在池内："
            f"{pool['legacy_rows_already_in_pool']}",
            "",
            "> 结论口径：本报告只审计，不删行、不改标签；转池/软删需用户确认后另批执行。",
            "",
        ]
    )
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="存量 ideas 维度行审计（只读，不删不改）",
    )
    parser.add_argument("--db", required=True, help="memory.db 路径（必填）")
    parser.add_argument("--cutoff", default=DEFAULT_CUTOFF, help="自动打标分界日 YYYY-MM-DD")
    parser.add_argument(
        "--out-dir", default="tmp", help="报告输出目录（默认 tmp/）"
    )
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"[audit_ideas_dimension] 库不存在: {db_path}", file=sys.stderr)
        return 2

    before_sha = _sha256_file(db_path)
    try:
        before_mtime = db_path.stat().st_mtime_ns
    except OSError:
        before_mtime = None

    try:
        report = build_report(db_path, cutoff=args.cutoff)
    except sqlite3.Error as e:
        print(f"[audit_ideas_dimension] 审计失败: {e}", file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "ideas_dimension_audit.json"
    md_path = out_dir / "ideas_dimension_audit.md"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _write_markdown(report, md_path)

    print(f"[audit_ideas_dimension] 库: {report['db_path']}")
    print(
        f"[audit_ideas_dimension] 标签行 {report['total_tag_rows']} / 去重记忆 "
        f"{report['total_distinct_memories']} / 悬挂 {report['dangling_tags']}"
    )
    print(
        f"  自动生成 {report['counts']['auto_generated']} 条"
        f"（source_ref 会话日期 < {report['cutoff']}）"
    )
    print(f"  人工创建 {report['counts']['human_created']} 条")
    print(f"  时间不明 {report['counts']['unknown_time']} 条")
    print(f"  仅按 created_at 对照: {report['created_at_only_distribution']}")
    print(f"  分布: status={report['distribution']['by_status']}")
    print(f"        route={report['distribution']['by_route']}")
    print(f"        lifecycle={report['distribution']['by_lifecycle']}")
    print(f"[audit_ideas_dimension] 报告: {json_path} / {md_path}")

    after_sha = _sha256_file(db_path)
    try:
        after_mtime = db_path.stat().st_mtime_ns
    except OSError:
        after_mtime = None
    if after_sha != before_sha or after_mtime != before_mtime:
        print(
            "[audit_ideas_dimension] ⚠️ 审计期间目标库变化（疑似其它进程在写）",
            file=sys.stderr,
        )
        return 1
    print("[audit_ideas_dimension] 只读完成：目标库 sha256 与 mtime 均未变化")
    return 0 if report["counts_sum_matches_total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
