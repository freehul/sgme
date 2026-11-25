# -*- coding: utf-8 -*-
"""scripts/wiki_backfill_2_1.py：wiki_pages 2.1 出处与时间列回填（纯逻辑模块，无 CLI）。

背景（方案 V2.2 §5.3 / 主理人拍板口径）
----------------------------------------
2.1 给 ``wiki_pages`` 加了出处与元数据六列（origin_json / derived_from /
page_version / conflict_json / occurred_at / time_kind），存量 1,203 页缺列值。
本模块负责**规划**（dry-run 读侧）与**应用**（--apply 写侧）这次回填：

============  ==================================================  ======================
判据          回填动作
============  ==================================================  ======================
有来源        合成 references 型 origin_json（格式与                time_kind='ingested'
（source_url  ``sgme/operations/wiki.py::_synth_refs`` **逐字段     occurred_at=ingested_at
/source_file  对齐**：{"type": "url"|"file", "value", "ts"}）      （ingested_at 缺失走回退）
============  ==================================================  ======================
无来源        origin_json 保持 NULL（标 legacy，**不编造出处**）    time_kind='ingested'
============  ==================================================  ======================

时间回退口径（主理人拍板）：``ingested_at`` 为 NULL 的页，``occurred_at``
逐级回退到 ``updated_at``（wiki_pages 无 created_at 列——schema 口径以
``sgme/data/db.py::WIKI_DDL`` 为准），并把这类页打进 warning 清单；
两者都缺失则 occurred_at 保持 NULL 并告警，绝不编造时间。

幂等：UPDATE 一律带 ``WHERE time_kind IS NULL AND origin_json IS NULL``
护栏谓词，重跑零变更；事务原子（--apply 失败整体 ROLLBACK）。

⚠️ memory 硬排除：memory 库 2.1 无需回填，本模块永不连接 memory.db，
全程不 import memory 写路径（sgme.data.memory_dao 等）——只吃调用方传入的
wiki.db 连接。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

#: 幂等护栏谓词：只动「两列都还空着」的存量行（重跑零变更的根基）
_BACKFILL_PREDICATE = "time_kind IS NULL AND origin_json IS NULL"

#: 2.1 六列存在性自检清单（目标库缺列 = schema 不是 2.1.0，直接报错不给半回填）
_REQUIRED_COLUMNS: tuple[str, ...] = (
    "origin_json", "occurred_at", "time_kind",
    "source_url", "source_file", "ingested_at", "updated_at",
)

#: dry-run / 报告打印的样例条数上限（全量计数始终打印）
MAX_SAMPLES = 5


def synth_reference(source_url: str | None, source_file: str | None, ts: str) -> dict:
    """按 operations/wiki._synth_refs 同款格式合成一条引用。

    逐字段对齐：``{"type": "url"|"file", "value": ..., "ts": ...}``——
    url 优先于 file（与 _synth_refs 的追加顺序一致）；ts 用页自身的
    ingested_at（回退时间），保证回填产物确定性、可重放。
    """
    if source_url:
        return {"type": "url", "value": source_url, "ts": ts}
    return {"type": "file", "value": source_file or "", "ts": ts}


def synth_origin_json(source_url: str | None, source_file: str | None, ts: str) -> str:
    """合成 references 型 origin_json（结构对齐 ``wiki_dao._build_origin_record``）。

    骨架 ``{"session_ids": [], "references": [...]}``：存量页无会话出处，
    session_ids 恒为空数组（不编造）；references 放合成引用一条。
    """
    rec = {
        "session_ids": [],
        "references": [synth_reference(source_url, source_file, ts)],
    }
    return json.dumps(rec, ensure_ascii=False)


def _assert_schema(conn: sqlite3.Connection) -> None:
    """目标库必须是 2.1.0 schema（六列齐备），否则拒绝半回填。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(wiki_pages)").fetchall()}
    missing = set(_REQUIRED_COLUMNS) - cols
    if missing:
        raise RuntimeError(
            f"wiki_pages 缺 2.1 列 {sorted(missing)}——目标库不是 2.1.0 schema，"
            "请先由服务自身完成 2.1 迁移再跑回填"
        )


def _resolve_occurred_at(row: sqlite3.Row) -> tuple[str | None, bool]:
    """occurred_at 取值与回退判定。

    返回 ``(occurred_at, fell_back)``：ingested_at 优先；NULL 时回退
    updated_at（wiki_pages 无 created_at 列，schema 口径见 WIKI_DDL）并置
    fell_back=True（调用方进 warning 清单）；两者都缺 → (None, True)，
    occurred_at 保持 NULL，绝不编造时间。
    """
    ingested = row["ingested_at"]
    if ingested:
        return ingested, False
    updated = row["updated_at"]
    if updated:
        return updated, True
    return None, True


def plan_wiki_backfill(conn: sqlite3.Connection) -> dict:
    """扫 wiki_pages 待回填行 → 规划清单（**只读**，不写任何列）。

    返回结构::

        {
          "pages":   [{page_id, action, origin_json?, occurred_at, fell_back}, ...],
          "warnings": [{page_id, reason}, ...],
          "counts":  {total, with_source, legacy, time_fallback},
        }

    ``action``：``origin`` = 合成 references 型 origin_json；
    ``legacy`` = origin_json 保持 NULL（无来源，不编造）。
    """
    _assert_schema(conn)
    rows = conn.execute(
        f"""
        SELECT page_id, source_url, source_file, ingested_at, updated_at
          FROM wiki_pages
         WHERE {_BACKFILL_PREDICATE}
         ORDER BY page_id
        """
    ).fetchall()

    pages: list[dict] = []
    warnings: list[dict] = []
    counts = {"total": 0, "with_source": 0, "legacy": 0, "time_fallback": 0}
    for row in rows:
        counts["total"] += 1
        source_url = row["source_url"]
        source_file = row["source_file"]
        has_source = bool(source_url or source_file)
        occurred_at, fell_back = _resolve_occurred_at(row)
        page: dict = {
            "page_id": row["page_id"],
            "occurred_at": occurred_at,
            "fell_back": fell_back,
        }
        if has_source:
            counts["with_source"] += 1
            page["action"] = "origin"
            page["origin_json"] = synth_origin_json(
                source_url, source_file, occurred_at or ""
            )
        else:
            counts["legacy"] += 1
            page["action"] = "legacy"  # origin_json 留 NULL 标 legacy，不编造出处
        if fell_back:
            counts["time_fallback"] += 1
            reason = (
                "ingested_at 与 updated_at 均为 NULL，occurred_at 保持 NULL"
                if occurred_at is None
                else "ingested_at 为 NULL，occurred_at 回退 updated_at"
            )
            warnings.append({"page_id": row["page_id"], "reason": reason})
        pages.append(page)

    return {"pages": pages, "warnings": warnings, "counts": counts}


def apply_wiki_backfill(conn: sqlite3.Connection, plan: dict) -> dict:
    """按规划真写（**单事务**，失败整体 ROLLBACK）。

    每条 UPDATE 都带幂等护栏谓词（只动两列仍空的行），并发/重跑安全。
    返回 ``{"updated": n, "skipped": n}``：skipped = 规划后到写入前被
    其它进程抢先回填的行（谓词未命中），属正常幂等语义。
    """
    _assert_schema(conn)
    updated = 0
    skipped = 0
    try:
        conn.execute("BEGIN")
        for page in plan["pages"]:
            cur = conn.execute(
                f"""
                UPDATE wiki_pages
                   SET origin_json = ?,
                       occurred_at = ?,
                       time_kind   = 'ingested'
                 WHERE page_id = ?
                   AND {_BACKFILL_PREDICATE}
                """,
                (
                    page.get("origin_json"),  # legacy 行为 None → 保持 NULL
                    page["occurred_at"],
                    page["page_id"],
                ),
            )
            if cur.rowcount == 1:
                updated += 1
            else:
                skipped += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"updated": updated, "skipped": skipped}


def backup_wiki_db(wiki_path: Path) -> Path:
    """--apply 前把 wiki.db 整文件备份成 ``wiki.db.bak-<YYYYMMDD-HHMMSS>``。

    用文件拷贝（不 rename）：原库保持原位，服务/后续步骤无感；
    备份只增不删（与 init_db 的 --force 备份同口径）。
    """
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = wiki_path.with_name(wiki_path.name + f".bak-{ts}")
    shutil.copy2(wiki_path, bak)
    return bak


def print_plan(plan: dict) -> None:
    """dry-run / apply 前的规划摘要打印（计数 + 样例 + warning 清单）。"""
    counts = plan["counts"]
    print(f"[wiki_backfill] 待回填页: {counts['total']}"
          f"（有来源合成 origin: {counts['with_source']}"
          f" / 无来源标 legacy: {counts['legacy']}）")
    print(f"[wiki_backfill] 时间回退页（ingested_at 缺失 → updated_at）: "
          f"{counts['time_fallback']}")
    for page in plan["pages"][:MAX_SAMPLES]:
        origin_state = "合成 origin_json" if page["action"] == "origin" else "origin_json 留 NULL（legacy）"
        print(f"    - {page['page_id']}: {origin_state}"
              f" / occurred_at={page['occurred_at'] or 'NULL'}"
              f"{'（回退）' if page['fell_back'] else ''}")
    if plan["warnings"]:
        print(f"[wiki_backfill] ⚠️ warning 清单（{len(plan['warnings'])} 页，时间字段缺失走回退）:")
        for w in plan["warnings"][:MAX_SAMPLES]:
            print(f"    - {w['page_id']}: {w['reason']}")
