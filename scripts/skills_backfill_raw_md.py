# -*- coding: utf-8 -*-
"""scripts/skills_backfill_raw_md.py：skills.raw_md 回填（**默认 dry-run，绝不默认写库**）。

背景（方案 V2.2 D-35 / 技能整改 §七-B0）
----------------------------------------
2.1 起 ``skills.raw_md``（SKILL.md 完整字节）是**单一真相**，``content`` 降级为
「由 raw_md 解析 frontmatter 后可重建的缓存」。库里存量行（2.0 时代写入）只有
``content``，没有 raw_md —— 本脚本负责把它们分三清单并（可选）回填：

============  ==================================================  ===================
清单           判据                                                 回填动作
============  ==================================================  ===================
``complete``   ``origin_path`` 可读，且文件正文投影 == 库内 content    写 raw_md=文件字节，raw_source='file'
``mismatch``   ``origin_path`` 可读，但文件与库内 content 不一致       **不写 raw_md**，只标 raw_source='drift'
``missing``    ``origin_path`` 缺失/不可读（技能只在库里）             由列重建 raw_md，raw_source='reconstructed'
============  ==================================================  ===================

为什么 mismatch 不写 raw_md
---------------------------
mismatch 意味着「文件被改过」或「库内正文被改过」，此刻**没有一个可信的真相**：
写入任一侧都会把另一侧静默作废。按「留痕不猜测」原则只标 ``drift``（raw_md 保持
NULL → 运行时视为迁移期老行、不触发拒绝服务），由人跑 dry-run 报告后裁决。

用法
----
    python scripts/skills_backfill_raw_md.py                          # dry-run（默认库）
    python scripts/skills_backfill_raw_md.py --db tmp/skills.db       # dry-run（指定库）
    python scripts/skills_backfill_raw_md.py --db tmp/skills.db --apply --yes   # 真写

安全（``--apply`` 的四道闸）
---------------------------
1. 必须显式 ``--db <path>``（不允许回落到默认库路径）；
2. 路径不得含 ``data/data``（容器内生产库的目录特征）；
3. 路径不得位于 NAS 挂载点（``/proc/mounts`` 的 nfs/nfs4/cifs/smbfs/sshfs，或 UNC 路径）；
4. 必须再给 ``--yes``，且 apply 前打印**将影响的行数**。

报告：``tmp/skills_backfill_report.json``（三清单计数 + 明细 + 逐条原因），
dry-run 期间目标库 ``mtime`` 与 ``sha256`` 必须**完全不变**（只读连接，URI mode=ro）。

退出码：0 = 正常；1 = 数据异常（明细里出现无法分类的行）；2 = 用法/路径/闸门拒绝。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

# 允许直接 `python scripts/xxx.py` 时从仓库根导入 sgme
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sgme.data import skills_dao  # noqa: E402

#: 报告默认落点（仓库根 tmp/，与其余运维脚本一致）
DEFAULT_REPORT = Path("tmp") / "skills_backfill_report.json"

#: 三清单键名（报告与统计口径钉死，测试与运维脚本按名取）
BUCKET_COMPLETE = "complete"
BUCKET_MISMATCH = "mismatch"
BUCKET_MISSING = "missing_source"
BUCKETS: tuple[str, ...] = (BUCKET_COMPLETE, BUCKET_MISMATCH, BUCKET_MISSING)

#: 生产库目录特征（容器内数据盘挂载点）
_PROD_PATH_MARK = "data/data"
#: NAS 文件系统类型（命中即拒绝 --apply）
_NAS_FSTYPES = frozenset({"nfs", "nfs4", "cifs", "smbfs", "smb3", "fuse.sshfs", "afpfs"})
#: 报告明细上限（防超大库把 JSON 撑爆；计数始终是全量真值）
MAX_ITEMS_PER_BUCKET = 5000


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    """整文件 sha256（库文件指纹；不可读返回 None）。"""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _default_db_path() -> Path:
    """默认库路径 = ``$SGME_HOME/data/skills.db``（与 connect_skills 同源）。"""
    from sgme import config

    return Path(config.DATA_DIR) / "skills.db"


def _open_ro(db_path: Path) -> sqlite3.Connection:
    """只读连接（URI ``mode=ro``）：dry-run 下绝不改动目标库（mtime/sha 不变）。"""
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _splitmatter(raw: bytes) -> tuple[dict, str]:
    """复用 DAO 的解析内核（同一口径，不重复实现 frontmatter 规则）。"""
    return skills_dao.split_raw_md(raw)


def classify_row(row: dict) -> dict:
    """单行分类：返回 ``{bucket, reason, raw_sha256, raw_mode, reconstructed}``。

    判据（顺序固定，互斥）：
    1. ``origin_path`` 可读 → 文件正文投影 vs 库内 ``content``：
       相等 = ``complete``（文件即真相）；不等 = ``mismatch``（drift，留痕不猜）；
    2. ``origin_path`` 空 / 不存在 / 不可读 → ``missing_source``（由列重建）。
    """
    name = str(row.get("name") or "")
    origin = str(row.get("origin_path") or "")
    content = row.get("content")
    content_text = content if isinstance(content, str) else ""
    item: dict = {"name": name, "origin_path": origin or None}

    origin_path = Path(origin) if origin else None
    raw: bytes | None = None
    if origin_path is not None:
        try:
            if origin_path.is_file():
                raw = origin_path.read_bytes()
        except OSError:
            raw = None

    if raw is None:
        item["bucket"] = BUCKET_MISSING
        item["reason"] = (
            "origin_path 为空（技能只在库里）" if not origin
            else "origin_path 指向的文件不存在或不可读"
        )
        rebuilt = skills_dao.render_raw_md(
            {
                "name": name,
                "description": str(row.get("description") or ""),
                "version": row.get("version") or "",
                "pattern": row.get("pattern") or "",
                "category": row.get("category") or "",
                "tags": skills_dao._as_tags(row.get("tags")),
            },
            content_text,
        )
        item["raw_sha256"] = _sha256_bytes(rebuilt)
        item["raw_mode"] = skills_dao.DEFAULT_RAW_MODE
        item["raw_source"] = skills_dao.RAW_SOURCE_RECONSTRUCTED
        item["raw_bytes"] = rebuilt
        return item

    _, body = _splitmatter(raw)
    if body.strip() == content_text.strip():
        item["bucket"] = BUCKET_COMPLETE
        item["reason"] = "文件可读且正文投影与库内 content 一致"
        item["raw_sha256"] = _sha256_bytes(raw)
        try:
            item["raw_mode"] = int(origin_path.stat().st_mode) & 0o777 or (
                skills_dao.DEFAULT_RAW_MODE
            )
        except OSError:
            item["raw_mode"] = skills_dao.DEFAULT_RAW_MODE
        item["raw_source"] = skills_dao.RAW_SOURCE_FILE
        item["raw_bytes"] = raw
        return item

    stored_sha = _sha256_bytes(content_text.encode("utf-8"))
    file_sha = _sha256_bytes(body.strip().encode("utf-8"))
    item["bucket"] = BUCKET_MISMATCH
    item["reason"] = (
        "文件正文投影与库内 content 不一致"
        f"（文件正文 sha={file_sha[:12]}… / 库内 content sha={stored_sha[:12]}…）"
    )
    item["raw_sha256"] = None
    item["raw_mode"] = skills_dao.DEFAULT_RAW_MODE
    item["raw_source"] = skills_dao.RAW_SOURCE_DRIFT
    item["raw_bytes"] = None
    return item


def build_report(db_path: Path, *, apply: bool = False) -> dict:
    """扫全表 → 三清单（含计数与明细）。**只读**：不写库、不改文件。"""
    if not db_path.is_file():
        raise FileNotFoundError(f"skills.db 不存在: {db_path}")
    conn = _open_ro(db_path)
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM skills ORDER BY name").fetchall()]
    finally:
        conn.close()

    items: dict[str, list[dict]] = {b: [] for b in BUCKETS}
    for row in rows:
        item = classify_row(row)
        bucket = item.pop("bucket")
        # 原始字节不进报告（体积），只留指纹与判据
        item.pop("raw_bytes", None)
        items[bucket].append(item)

    counts = {b: len(items[b]) for b in BUCKETS}
    truncated = {b: len(v) > MAX_ITEMS_PER_BUCKET for b, v in items.items()}
    return {
        "generated_at": _now_iso(),
        "db_path": str(db_path),
        "apply": bool(apply),
        "total": len(rows),
        "counts": counts,
        "counts_sum_matches_total": sum(counts.values()) == len(rows),
        "truncated": truncated,
        "items": {b: v[:MAX_ITEMS_PER_BUCKET] for b, v in items.items()},
    }


def _nas_mount_reason(path: Path) -> str | None:
    """路径是否落在 NAS 挂载点（Linux 读 /proc/mounts；Windows 判 UNC）。"""
    raw = str(path)
    if raw.startswith("//") or raw.startswith("\\\\"):
        return "路径是 UNC 网络路径（疑似 NAS 共享）"
    mounts = Path("/proc/mounts")
    try:
        lines = mounts.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    resolved = str(path.resolve())
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        point, fstype = parts[1], parts[2]
        if fstype in _NAS_FSTYPES and (resolved == point or resolved.startswith(point + os.sep)):
            return f"路径位于 NAS 挂载点 {point}（fstype={fstype}）"
    return None


def apply_guards(db_path: Path, *, explicit_db: bool, assume_yes: bool) -> list[str]:
    """``--apply`` 的四道闸；返回拒绝原因清单（空 = 放行）。"""
    problems: list[str] = []
    if not explicit_db:
        problems.append("--apply 必须显式给 --db <path>（不允许回落到默认库）")
    normalized = str(db_path.resolve()).replace("\\", "/")
    if _PROD_PATH_MARK in normalized:
        problems.append(
            f"拒绝写生产库路径（含 {_PROD_PATH_MARK}）: {normalized}"
            "——请对副本库执行，并由人工在维护窗口搬到目标位置"
        )
    nas = _nas_mount_reason(db_path)
    if nas:
        problems.append(f"拒绝写 NAS 挂载点: {nas}")
    if not assume_yes:
        problems.append("--apply 需要同时给 --yes（确知影响行数后才执行）")
    return problems


def apply_backfill(db_path: Path, report: dict) -> dict:
    """按报告真写（读写连接）；只动 raw_md/raw_sha256/raw_mode/raw_source 四列。

    ``raw_source`` 的三种取值与 classify_row 一致；``mismatch`` 行**只标 drift**、
    不写 raw_md（见模块 docstring 的理由）。
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    written = 0
    marked_drift = 0
    try:
        by_name = {r["name"]: dict(r) for r in
                   conn.execute("SELECT * FROM skills").fetchall()}
        for bucket in BUCKETS:
            for item in report["items"].get(bucket, []):
                row = by_name.get(item["name"])
                if row is None:
                    continue
                decision = classify_row(row)
                if decision["bucket"] == BUCKET_MISMATCH:
                    conn.execute(
                        "UPDATE skills SET raw_source=? WHERE name=?",
                        (skills_dao.RAW_SOURCE_DRIFT, item["name"]),
                    )
                    marked_drift += 1
                    continue
                raw = decision.get("raw_bytes") or b""
                conn.execute(
                    """
                    UPDATE skills
                       SET raw_md=?, raw_sha256=?, raw_mode=?, raw_source=?
                     WHERE name=?
                    """,
                    (
                        sqlite3.Binary(raw),
                        decision["raw_sha256"],
                        int(decision["raw_mode"]),
                        decision["raw_source"],
                        item["name"],
                    ),
                )
                written += 1
        conn.commit()
    finally:
        conn.close()
    return {"written": written, "marked_drift": marked_drift}


def _write_report(report: dict, report_path: Path) -> Path:
    """报告落盘（原子写：tmp + replace），父目录自动创建。"""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = report_path.with_name(report_path.name + ".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(report_path)
    return report_path


def _print_summary(report: dict, report_path: Path) -> None:
    counts = report["counts"]
    print(f"[skills_backfill_raw_md] 库: {report['db_path']}")
    print(f"[skills_backfill_raw_md] 总行数: {report['total']}  apply={report['apply']}")
    print(f"  complete      （文件=真相，可直接回填）      : {counts[BUCKET_COMPLETE]}")
    print(f"  mismatch      （文件与库不一致，仅标 drift） : {counts[BUCKET_MISMATCH]}")
    print(f"  missing_source（缺源，由列重建）             : {counts[BUCKET_MISSING]}")
    if not report["counts_sum_matches_total"]:
        print("  ⚠️ 三清单计数之和 != 总行数（分类有漏，请查报告）")
    for bucket in BUCKETS:
        for item in report["items"][bucket][:5]:
            print(f"    - [{bucket}] {item['name']}: {item['reason']}")
    print(f"[skills_backfill_raw_md] 报告: {report_path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="skills.raw_md 回填（默认 dry-run，不写库）",
    )
    parser.add_argument("--db", default=None, help="skills.db 路径（缺省=默认库，仅 dry-run 允许）")
    parser.add_argument("--report", default=str(DEFAULT_REPORT), help="报告输出路径")
    parser.add_argument("--apply", action="store_true", help="真写库（需 --db + --yes + 过四道闸）")
    parser.add_argument("--yes", action="store_true", help="确认执行 --apply")
    args = parser.parse_args(argv)

    explicit_db = bool(args.db)
    db_path = Path(args.db) if explicit_db else _default_db_path()
    report_path = Path(args.report)

    if args.apply:
        problems = apply_guards(db_path, explicit_db=explicit_db, assume_yes=args.yes)
        if problems:
            print("[skills_backfill_raw_md] 拒绝执行 --apply：", file=sys.stderr)
            for p in problems:
                print(f"  - {p}", file=sys.stderr)
            return 2

    before_sha = _sha256_file(db_path)
    try:
        before_mtime = db_path.stat().st_mtime_ns
    except OSError:
        before_mtime = None

    try:
        report = build_report(db_path, apply=bool(args.apply))
    except FileNotFoundError as e:
        print(f"[skills_backfill_raw_md] {e}", file=sys.stderr)
        return 2

    if args.apply:
        n = sum(report["counts"].values())
        print(f"[skills_backfill_raw_md] 将影响 {n} 行（库: {db_path}）")
        result = apply_backfill(db_path, report)
        report["applied"] = result
        print(
            f"[skills_backfill_raw_md] 写入完成: 回填 {result['written']} 行，"
            f"标 drift {result['marked_drift']} 行"
        )

    _write_report(report, report_path)
    _print_summary(report, report_path)

    if not args.apply:
        after_sha = _sha256_file(db_path)
        try:
            after_mtime = db_path.stat().st_mtime_ns
        except OSError:
            after_mtime = None
        if after_sha != before_sha or after_mtime != before_mtime:
            print(
                "[skills_backfill_raw_md] ⚠️ dry-run 期间目标库发生变化（疑似有其它进程在写）",
                file=sys.stderr,
            )
            return 1
        print("[skills_backfill_raw_md] dry-run 完成：目标库 sha256 与 mtime 均未变化")
    return 0 if report["counts_sum_matches_total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
