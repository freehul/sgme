#!/usr/bin/env python3
"""scripts/execute_candidates_migration.py：skill_candidates 三分类执行通道（T-486）。

背景
----
T-480（2026-12-03 生产 apply）已用 ``plan_skill_candidates_cleanup.py`` 对生产
3,721 条候选出三分类方案（pending 1,285 = 转 wiki 620 / 合并 665 / 丢弃 0 /
留察 0），但该脚本只有 ``--export-plan``（出计划）与 ``--apply``（只把丢弃类
软置 ignored）——**转 wiki 与合并两个动作没有执行通道**。本脚本补这两个动作，
默认 dry-run、幂等、逐条写 ``audit_log`` / ``migration_log``。

语义取证（不是猜的）
--------------------
- 整改稿 P2-3（``SGME2.1-技能管理整改意见-v0.1.md:84``）只定义三分类总则
  「转 wiki / 合并 / 丢弃」；**转 wiki 的可执行语义见 T-392 的
  ``docs/plans/A-5-wiki方向候选改写规则草案-20261116.md``**：
  R1 去 YAML frontmatter；R2 去「候选草稿（未审核…）」警示句；R3 溯源改写为
  正文末尾引用块（``memory_id`` 不丢）；R4 ``status=draft`` 入库、人审 promote
  才 active（D5 拍板）；R6 正文不带 H1 复述。
- **合并**语义推导自 ``plan_skill_candidates_cleanup.py`` 的判定注释
  （``suggested_kind=skill：去重合并进技能库``）与整改稿 P2-1/P2-4 的重复簇
  口径：同正文（``content_sha256``）收敛到一个目标，或 ``suggested_name`` 已在
  ``skills`` 主表的直接指向该技能。**推导自脚本注释，非整改稿原文**——整改稿
  没写候选表内的 merge 落库形状。

动作与落库
----------
转 wiki（``disposition=to_wiki``）：
  - 生成 ``wiki_pages`` **草稿**（``status='draft'``）：
    title 取正文首行（确定性截 60 字，扩写留人工评审期，A-5 P4）；
    category 优先 ``suggested_domain``（A-5 P2 方案 a：domain 裸值）；
    tags = ``[domain, wiki-candidate]``（剔除 ``skill-candidate``）；
    content = 一句话结论 + 正文末尾 ``> 溯源：memory_id=…``（A-5 R3 方案 A）；
    origin = ``{source_ref: skill_candidate:<memory_id>, references: [memory]}``；
  - 同正文候选复用同一 ``page_id``（``_gen_page_id``）→ 追加 references（R3
    溯源不丢），**同源候选已生成页则跳过**（幂等）；
  - 同题预查按 A-5 R5：建页前查 active + draft 两层的**精确 title**，撞题只
    跳过并登记（近似判定留人工）；description 用完整单行正文（R6 不留半句）；
  - 建页走 ``wiki_dao.insert_page``（数据层唯一写入口），不绕 supersession
    （A-5 F2 的误伤只发生在 operations.create_page 的非 W4 路径）。

合并（``disposition=to_merge``）：
  - 目标解析顺序：① ``suggested_name`` 已在 ``skills`` 主表 → ``skill:<name>``；
    ② 同 ``content_sha256`` 簇代表（promoted > accepted > pending，再按置信度
    降序、candidate_id 升序）→ 该候选 ``memory_id``；③ 无目标 → 跳过；
  - 落库：``status='ignored'`` + ``merged_into=<目标>``（**零物理删除**）。

⚠️ 为什么不是字面 ``status='merged'``
------------------------------------
``skill_candidates.status`` 的 CHECK 只有 pending/accepted/ignored/promoted
（``sgme/data/db.py``），``promoted`` 是「accepted→promoted 两阶段真落技能」的
状态（T3/T11），不能借用。故合并成员落 ``ignored``（软处置、可恢复）+
``merged_into`` 指针，真实动作由 ``audit_log.action='merge'`` /
``migration_log`` 承载。要新增 ``merged`` 枚举须改主表 CHECK（表重建），不在本
工单范围。

安全与幂等
----------
- 默认 dry-run，用 URI ``mode=ro`` 打开三个库，出「计划 / 执行 / 跳过」对账；
  跑完校验三库 sha256 与 mtime 未变。
- ``--apply`` 过四道闸（复用 ``skills_backfill_raw_md.apply_guards``，对
  skills.db / wiki.db / memory.db 逐个校验）：显式 ``--db`` / 非生产路径
  （含 ``data/data``）/ 非 NAS 挂载点 / ``--yes``；写前整文件备份（``--no-backup``
  可跳过）。
- 复跑幂等：候选已非 pending、页面已存在且出处已含该 memory_id、候选已
  ``merged_into`` 均只计跳过，不重复写。

用法
----
    # 1) 先出计划（T-480）
    python scripts/plan_skill_candidates_cleanup.py --db data/skills.db \
        --export-plan tmp/candidates_plan.json
    # 2) dry-run 对账（默认）
    python scripts/execute_candidates_migration.py --db data/skills.db \
        --wiki-db data/wiki.db --memory-db data/memory.db \
        --plan tmp/candidates_plan.json
    # 3) 真写（副本库上执行；生产库由人工维护窗口搬运）
    python scripts/execute_candidates_migration.py --db data/skills.db \
        --wiki-db data/wiki.db --memory-db data/memory.db \
        --plan tmp/candidates_plan.json --apply --yes

退出码：0 = 完成；1 = dry-run 期间库被其它进程改动；2 = 用法/护栏/前置校验拒绝。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sgme.data import governance_dao, skill_candidates_dao, wiki_dao  # noqa: E402
from sgme.refinery.output import _gen_page_id  # noqa: E402
from scripts import plan_skill_candidates_cleanup as cleanup  # noqa: E402
from scripts.skills_backfill_raw_md import (
    apply_guards as _single_db_guards,
)  # noqa: E402

#: 去向常量沿用 T-480 计划脚本（单一口径）
TO_WIKI = cleanup.TO_WIKI
TO_MERGE = cleanup.TO_MERGE

REVIEWER = "system:t486"
WIKI_CANDIDATE_TAG = "wiki-candidate"
MERGED_COLUMN = "merged_into"
DEFAULT_SAMPLE = 30
_TARGET_STATUS_RANK = {"promoted": 0, "accepted": 1, "pending": 2}


class GuardRefused(RuntimeError):
    """``--apply`` 未过四道闸（生产路径 / 缺 --yes / NAS / 非显式库）。"""


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _mtime_ns(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _open_rw(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection | None, name: str) -> bool:
    if conn is None:
        return False
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (name,)
    ).fetchone()
    return row is not None


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return column in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def apply_guards(
    *,
    db_path: Path,
    wiki_db_path: Path,
    memory_db_path: Path,
    explicit_db: bool,
    assume_yes: bool,
) -> list[str]:
    """四道闸对三个库逐个校验（语义同 ``skills_backfill_raw_md.apply_guards``）。"""
    problems: list[str] = []
    for label, path in (
        ("skills.db", db_path),
        ("wiki.db", wiki_db_path),
        ("memory.db", memory_db_path),
    ):
        for problem in _single_db_guards(
            path, explicit_db=explicit_db, assume_yes=assume_yes
        ):
            problems.append(f"[{label}] {problem}")
    # 三个库共用 --yes 闸，去重防同一句重复三次
    return list(dict.fromkeys(problems))


def load_plan(plan_path: str | Path) -> list[dict[str, Any]]:
    """读 T-480 ``--export-plan`` JSON，返回 items（校验顶层结构）。"""
    data = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    items = data.get("items")
    if not isinstance(items, list):
        raise ValueError(f"计划文件缺少 items 数组：{plan_path}")
    return [item for item in items if isinstance(item, dict)]


def _plan_from_conn(conn: sqlite3.Connection, stale_days: int) -> list[dict[str, Any]]:
    plan = cleanup.build_plan(conn, stale_days=stale_days)
    return list(plan.get("_all_items") or [])


def _rows_by_memory_id(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {
        str(r["memory_id"]): dict(r)
        for r in conn.execute("SELECT * FROM skill_candidates").fetchall()
    }


def _skill_names(conn: sqlite3.Connection) -> set[str]:
    if not _has_table(conn, "skills"):
        return set()
    return {str(r[0]) for r in conn.execute("SELECT name FROM skills").fetchall()}


def _one_line(text: str | None) -> str:
    return " ".join(str(text or "").split())


def _wiki_payload(row: dict[str, Any]) -> dict[str, Any]:
    """候选行 → wiki 页面字段（确定性，零 LLM；规则出处见模块 docstring）。"""
    memory_id = str(row["memory_id"])
    content = _one_line(row.get("content"))
    title = content[:60] or str(row.get("suggested_name") or row.get("name") or "")
    title = title or f"候选 {memory_id[:8]}"
    domain = str(row.get("suggested_domain") or "").strip()
    category = domain or (str(row.get("category") or "").strip() or None)
    tags = [t for t in (domain, WIKI_CANDIDATE_TAG) if t]
    description = content
    created_at = str(row.get("created_at") or "")
    body = (
        f"**一句话结论**：{content}\n\n"
        f"> 溯源：memory_id={memory_id} ｜ route=skill_candidate ｜ "
        f"candidate_id={row.get('candidate_id')} ｜ occurred_at={created_at}"
    )
    reference = {"type": "memory", "value": memory_id, "ts": created_at}
    origin = {
        "source_ref": f"skill_candidate:{memory_id}",
        "references": [reference],
    }
    return {
        # page_id 按「标题 + 候选原正文」生成（不含溯源行）——同正文候选复用
        # 同一页，溯源差异走 references 追加（A-5 R3 / F1）
        "page_id": _gen_page_id(title, content),
        "title": title,
        "content": body,
        "description": description,
        "category": category,
        "tags": tags,
        "origin": origin,
        "reference": reference,
        "occurred_at": created_at,
    }


def _page_has_reference(
    conn: sqlite3.Connection | None, page_id: str, memory_id: str
) -> bool:
    """页面出处是否已含该 memory_id（幂等判断；坏 JSON 按未含处理）。"""
    if conn is None:
        return False
    row = conn.execute(
        "SELECT origin_json FROM wiki_pages WHERE page_id=?", (page_id,)
    ).fetchone()
    if row is None:
        return False
    try:
        rec = json.loads(row[0] or "{}")
    except (TypeError, ValueError):
        return False
    refs = rec.get("references") if isinstance(rec, dict) else None
    return any(
        isinstance(r, dict) and str(r.get("value") or "") == memory_id
        for r in (refs or [])
    )


def _page_exists(conn: sqlite3.Connection | None, page_id: str) -> bool:
    if conn is None:
        return False
    return (
        conn.execute("SELECT 1 FROM wiki_pages WHERE page_id=?", (page_id,)).fetchone()
        is not None
    )


def _find_same_title(conn: sqlite3.Connection | None, title: str) -> str | None:
    """同题预查（A-5 R5）：active + draft 两层，命中返回已有 page_id。"""
    if conn is None:
        return None
    row = conn.execute(
        "SELECT page_id FROM wiki_pages WHERE title=? "
        "AND status IN ('active', 'draft') ORDER BY page_id LIMIT 1",
        (title,),
    ).fetchone()
    return str(row[0]) if row else None


def _cluster_reps(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """同 content_sha256 簇代表（promoted > accepted > pending，置信度降序）。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        sha = str(row.get("content_sha256") or "").strip()
        if sha:
            groups.setdefault(sha, []).append(row)
    reps: dict[str, dict[str, Any]] = {}
    for sha, members in groups.items():
        eligible = [
            m for m in members if str(m.get("status") or "") in _TARGET_STATUS_RANK
        ]
        if len(eligible) < 2:  # 单条不构成重复簇，不产生「代表」
            continue
        eligible.sort(
            key=lambda m: (
                _TARGET_STATUS_RANK[str(m.get("status"))],
                -float(m.get("confidence") or 0.0),
                int(m.get("candidate_id") or 0),
            )
        )
        reps[sha] = eligible[0]
    return reps


def _plan_wiki(
    item: dict[str, Any],
    rows: dict[str, dict[str, Any]],
    wiki_conn: sqlite3.Connection | None,
    simulated_pages: set[str],
    simulated_titles: dict[str, str],
) -> dict[str, Any]:
    memory_id = str(item.get("memory_id") or "")
    row = rows.get(memory_id)
    if row is None:
        return _skip("计划条目在库中不存在（库可能已变更）")
    status = str(row.get("status") or "")
    if status != "pending":
        return _skip(f"候选状态已非 pending（{status}）")
    if not _one_line(row.get("content")):
        return _skip("正文为空，无法转 wiki")
    payload = _wiki_payload(row)
    page_id = payload["page_id"]
    title = payload["title"]
    if page_id in simulated_pages:
        return {
            "mode": "origin_append",
            "reason": "本批同正文候选已建页，追加出处",
            "page_id": page_id,
            "payload": payload,
        }
    if _page_exists(wiki_conn, page_id):
        if _page_has_reference(wiki_conn, page_id, memory_id):
            return _skip(f"同源候选已生成页（page_id={page_id}）")
        return {
            "mode": "origin_append",
            "reason": "页面已存在（同正文），追加出处",
            "page_id": page_id,
            "payload": payload,
        }
    # A-5 R5：同题预查（active + draft 两层）——撞题绝不自动建页，交人工裁决
    if title in simulated_titles:
        return _skip(
            f"同题候选已在本批建页（page_id={simulated_titles[title]}），交人工裁决"
        )
    same_title = _find_same_title(wiki_conn, title)
    if same_title is not None:
        return _skip(f"同题页已存在（page_id={same_title}，A-5 R5 交人工裁决）")
    simulated_pages.add(page_id)
    simulated_titles[title] = page_id
    return {
        "mode": "create",
        "reason": "新建 wiki 草稿",
        "page_id": page_id,
        "payload": payload,
    }


def _skip(reason: str) -> dict[str, Any]:
    return {"mode": "skip", "reason": reason}


def _plan_merge(
    item: dict[str, Any],
    rows: dict[str, dict[str, Any]],
    reps: dict[str, dict[str, Any]],
    skill_names: set[str],
    *,
    name_groups: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    memory_id = str(item.get("memory_id") or "")
    row = rows.get(memory_id)
    if row is None:
        return _skip("计划条目在库中不存在（库可能已变更）")
    status = str(row.get("status") or "")
    if status != "pending":
        return _skip(f"候选状态已非 pending（{status}）")
    suggested_name = str(row.get("suggested_name") or "").strip()
    if suggested_name and suggested_name in skill_names:
        return {
            "mode": "merge",
            "target": f"skill:{suggested_name}",
            "target_kind": "skill",
            "reason": "同 suggested_name 已在技能库（合并进已落技能）",
        }
    sha = str(row.get("content_sha256") or "").strip()
    rep = reps.get(sha) if sha else None
    if rep is not None:
        if str(rep.get("memory_id")) == memory_id:
            return _skip("簇内代表，保留 pending 待 promote（本次只收敛重复成员）")
        return {
            "mode": "merge",
            "target": str(rep.get("memory_id")),
            "target_kind": f"candidate:{rep.get('status')}",
            "reason": f"同正文重复簇（sha={sha[:12]}…，代表 {rep.get('memory_id')}）",
        }
    if suggested_name and len(name_groups.get(suggested_name.lower(), [])) > 1:
        return _skip("同 suggested_name 但正文不同，需人工合并（不自动并正文）")
    return _skip("无重复目标（单条 pending，待 promote 通道）")


def _resolve_chains(targets: dict[str, str]) -> None:
    """目标若本身也被合并，链式解析到最终目标（防指向一条将被软置的行）。"""
    for mid in list(targets):
        seen: set[str] = set()
        target = targets[mid]
        while target in targets and target not in seen and len(seen) < 8:
            seen.add(target)
            target = targets[target]
        targets[mid] = target


def _ensure_merged_column(conn: sqlite3.Connection) -> bool:
    """apply 前补 ``merged_into`` 列（幂等 ALTER；T-486 迁移专属列）。"""
    if _has_column(conn, "skill_candidates", MERGED_COLUMN):
        return False
    conn.execute(f"ALTER TABLE skill_candidates ADD COLUMN {MERGED_COLUMN} TEXT")
    conn.commit()
    return True


def _write_wiki(wiki_conn: sqlite3.Connection, action: dict[str, Any]) -> None:
    payload = action["payload"]
    if action["mode"] == "create":
        wiki_dao.insert_page(
            wiki_conn,
            payload["page_id"],
            title=payload["title"],
            content=payload["content"],
            category=payload["category"],
            tags=payload["tags"],
            source_type="skill_candidate",
            description=payload["description"],
            author=REVIEWER,
            status="draft",
            updated_by=REVIEWER,
            revision_summary="T-486 候选转 wiki 草稿（T-392/A-5 规则）",
            origin=payload["origin"],
            references=[payload["reference"]],
            occurred_at=payload["occurred_at"],
            time_kind="ingested",
        )
    elif action["mode"] == "origin_append":
        wiki_dao.append_origin(wiki_conn, payload["page_id"], [payload["reference"]])
    else:  # pragma: no cover - 调用方只对 create/origin_append 调用
        raise ValueError(f"未知 wiki 动作: {action['mode']}")


def _record(
    memory_conn: sqlite3.Connection,
    *,
    memory_id: str,
    action_name: str,
    before: dict[str, Any],
    after: dict[str, Any],
    batch_id: str,
    reason: str,
) -> None:
    governance_dao.record_audit(
        memory_conn,
        asset_type="skill_candidate",
        asset_id=memory_id,
        action=action_name,
        actor=REVIEWER,
        before=before,
        after=after,
    )
    governance_dao.record_migration(
        memory_conn,
        asset_type="skill_candidate",
        asset_id=memory_id,
        old_state=before,
        new_state=after,
        batch_id=batch_id,
        reason=reason,
    )


def _apply_wiki(
    action: dict[str, Any],
    *,
    row: dict[str, Any],
    skills_conn: sqlite3.Connection,
    wiki_conn: sqlite3.Connection,
    memory_conn: sqlite3.Connection,
    batch_id: str,
) -> None:
    memory_id = str(row["memory_id"])
    _write_wiki(wiki_conn, action)
    page_id = action["page_id"]
    before = {
        "candidate_id": row.get("candidate_id"),
        "status": row.get("status"),
        "note": row.get("note"),
    }
    note = (
        f"T-486: 已转 wiki 草稿 page_id={page_id}"
        "（D5 草稿待审；知识库通道，非技能落成）"
    )
    skill_candidates_dao.update_status(
        skills_conn, memory_id, "ignored", note=note, reviewer=REVIEWER
    )
    skills_conn.commit()
    after = {
        "status": "ignored",
        "wiki_page_id": page_id,
        "wiki_page_status": "draft",
        "wiki_action": action["mode"],
    }
    _record(
        memory_conn,
        memory_id=memory_id,
        action_name="to_wiki",
        before=before,
        after=after,
        batch_id=batch_id,
        reason=f"P2-3 转 wiki（T-392/A-5 规则）：{action['reason']}",
    )


def _apply_merge(
    action: dict[str, Any],
    *,
    row: dict[str, Any],
    skills_conn: sqlite3.Connection,
    memory_conn: sqlite3.Connection,
    batch_id: str,
) -> None:
    memory_id = str(row["memory_id"])
    target = action["target"]
    before = {
        "candidate_id": row.get("candidate_id"),
        "status": row.get("status"),
        "note": row.get("note"),
        "merged_into": row.get("merged_into"),
    }
    note = (
        f"T-486: 已合并 merged_into={target}"
        "（重复簇收敛，内容由目标承载，零物理删除）"
    )
    skills_conn.execute(
        f"UPDATE skill_candidates SET {MERGED_COLUMN}=? WHERE memory_id=?",
        (target, memory_id),
    )
    skill_candidates_dao.update_status(
        skills_conn, memory_id, "ignored", note=note, reviewer=REVIEWER
    )
    skills_conn.commit()
    after = {"status": "ignored", "merged_into": target}
    _record(
        memory_conn,
        memory_id=memory_id,
        action_name="merge",
        before=before,
        after=after,
        batch_id=batch_id,
        reason=f"P2-3 合并（推导自 T-480 脚本注释）：{action['reason']}",
    )


def _summarize_skips(details: list[dict[str, Any]]) -> dict[str, int]:
    return dict(Counter(d["reason"] for d in details if d["mode"] == "skip"))


def run(
    *,
    db_path: str | Path,
    wiki_db_path: str | Path | None = None,
    memory_db_path: str | Path | None = None,
    plan_path: str | Path | None = None,
    apply: bool = False,
    yes: bool = False,
    stale_days: int = cleanup.DEFAULT_STALE_DAYS,
    batch_id: str | None = None,
    sample: int = DEFAULT_SAMPLE,
    no_backup: bool = False,
) -> dict[str, Any]:
    """执行/预演三分类方案的转 wiki 与合并动作。

    Args:
        db_path: skills.db（候选表 + skills 主表）。
        wiki_db_path: wiki.db（默认与 skills.db 同目录的 ``wiki.db``）。
        memory_db_path: memory.db（audit_log / migration_log；默认同目录）。
        plan_path: T-480 ``--export-plan`` JSON；None 时按库内候选重跑三分类。
        apply: False = dry-run（三库只读、零写入）。
        yes: apply 时必须为 True（四道闸之一）。
        no_backup: apply 前不整文件备份（默认备份）。
    """
    db_path = Path(db_path)
    wiki_db_path = Path(wiki_db_path) if wiki_db_path else db_path.with_name("wiki.db")
    memory_db_path = (
        Path(memory_db_path) if memory_db_path else db_path.with_name("memory.db")
    )
    batch_id = batch_id or f"t486-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"

    if apply:
        problems = apply_guards(
            db_path=db_path,
            wiki_db_path=wiki_db_path,
            memory_db_path=memory_db_path,
            explicit_db=True,
            assume_yes=yes,
        )
        if problems:
            raise GuardRefused("；".join(problems))
        for label, path in (
            ("skills.db", db_path),
            ("wiki.db", wiki_db_path),
            ("memory.db", memory_db_path),
        ):
            if not path.is_file():
                raise FileNotFoundError(f"{label} 不存在：{path}")

    if not db_path.is_file():
        raise FileNotFoundError(f"skills.db 不存在：{db_path}")

    paths = (db_path, wiki_db_path, memory_db_path)
    before_state = [(_sha256_file(p), _mtime_ns(p)) for p in paths]

    if apply and not no_backup:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        for path in paths:
            bak = path.with_name(f"{path.name}.bak-t486-{stamp}")
            shutil.copy2(path, bak)

    skills_conn = _open_rw(db_path) if apply else _open_ro(db_path)
    wiki_conn: sqlite3.Connection | None = None
    memory_conn: sqlite3.Connection | None = None
    try:
        if wiki_db_path.is_file():
            wiki_conn = _open_rw(wiki_db_path) if apply else _open_ro(wiki_db_path)
        if memory_db_path.is_file():
            memory_conn = (
                _open_rw(memory_db_path) if apply else _open_ro(memory_db_path)
            )

        if apply:
            if not _has_table(skills_conn, "skill_candidates"):
                raise RuntimeError("skills.db 缺 skill_candidates 表，--apply 拒绝")
            if not _has_table(wiki_conn, "wiki_pages"):
                raise RuntimeError("wiki.db 缺 wiki_pages 表，--apply 拒绝")
            if not (
                _has_table(memory_conn, "audit_log")
                and _has_table(memory_conn, "migration_log")
            ):
                raise RuntimeError(
                    "memory.db 缺治理表 audit_log / migration_log（T-476），--apply 拒绝"
                )
            _ensure_merged_column(skills_conn)

        rows = _rows_by_memory_id(skills_conn)
        items = (
            load_plan(plan_path)
            if plan_path
            else _plan_from_conn(skills_conn, stale_days)
        )
        wiki_items = [i for i in items if i.get("disposition") == TO_WIKI]
        merge_items = [i for i in items if i.get("disposition") == TO_MERGE]

        all_rows = list(rows.values())
        reps = _cluster_reps(all_rows)
        name_groups: dict[str, list[dict[str, Any]]] = {}
        for row in all_rows:
            sname = str(row.get("suggested_name") or "").strip().lower()
            if sname:
                name_groups.setdefault(sname, []).append(row)
        skill_names = _skill_names(skills_conn)

        simulated_pages: set[str] = set()
        simulated_titles: dict[str, str] = {}
        wiki_actions: list[dict[str, Any]] = []
        for item in wiki_items:
            action = _plan_wiki(
                item, rows, wiki_conn, simulated_pages, simulated_titles
            )
            action["memory_id"] = str(item.get("memory_id") or "")
            wiki_actions.append(action)

        merge_actions: list[dict[str, Any]] = []
        for item in merge_items:
            action = _plan_merge(item, rows, reps, skill_names, name_groups=name_groups)
            action["memory_id"] = str(item.get("memory_id") or "")
            merge_actions.append(action)
        targets = {
            a["memory_id"]: a["target"] for a in merge_actions if a["mode"] == "merge"
        }
        _resolve_chains(targets)
        for action in merge_actions:
            if action["mode"] == "merge":
                action["target"] = targets[action["memory_id"]]

        executed_wiki = executed_merge = 0
        if apply:
            assert wiki_conn is not None and memory_conn is not None
            for action in wiki_actions:
                if action["mode"] == "skip":
                    continue
                row = rows[action["memory_id"]]
                _apply_wiki(
                    action,
                    row=row,
                    skills_conn=skills_conn,
                    wiki_conn=wiki_conn,
                    memory_conn=memory_conn,
                    batch_id=batch_id,
                )
                executed_wiki += 1
            for action in merge_actions:
                if action["mode"] == "skip":
                    continue
                row = rows[action["memory_id"]]
                _apply_merge(
                    action,
                    row=row,
                    skills_conn=skills_conn,
                    memory_conn=memory_conn,
                    batch_id=batch_id,
                )
                executed_merge += 1

        wiki_create = sum(1 for a in wiki_actions if a["mode"] == "create")
        wiki_append = sum(1 for a in wiki_actions if a["mode"] == "origin_append")
        wiki_skip = sum(1 for a in wiki_actions if a["mode"] == "skip")
        merge_skip = sum(1 for a in merge_actions if a["mode"] == "skip")
        if apply:
            executed_total = executed_wiki + executed_merge
        else:
            # dry-run 的 executed_* 是「按当前库状态将执行」的预测值
            executed_total = (
                wiki_create
                + wiki_append
                + sum(1 for a in merge_actions if a["mode"] == "merge")
            )
        skipped_total = wiki_skip + merge_skip

        details = []
        for action in wiki_actions:
            details.append(
                {
                    "memory_id": action["memory_id"],
                    "disposition": TO_WIKI,
                    "mode": action["mode"],
                    "page_id": action.get("page_id"),
                    "reason": action["reason"],
                }
            )
        for action in merge_actions:
            details.append(
                {
                    "memory_id": action["memory_id"],
                    "disposition": TO_MERGE,
                    "mode": action["mode"],
                    "target": action.get("target"),
                    "reason": action["reason"],
                }
            )

        result: dict[str, Any] = {
            "generated_at": _now_iso(),
            "apply": bool(apply),
            "batch_id": batch_id,
            "db_path": str(db_path),
            "wiki_db_path": str(wiki_db_path),
            "memory_db_path": str(memory_db_path),
            "plan_path": str(plan_path) if plan_path else None,
            "planned_total": len(wiki_items) + len(merge_items),
            "executed_total": executed_total,
            "skipped_total": skipped_total,
            "candidates_touched": executed_total,
            "physical_deleted": 0,
            "to_wiki": {
                "planned": len(wiki_items),
                "create": wiki_create,
                "origin_append": wiki_append,
                "executed": executed_wiki if apply else wiki_create + wiki_append,
                "skipped": wiki_skip,
                "skip_reasons": _summarize_skips(wiki_actions),
            },
            "to_merge": {
                "planned": len(merge_items),
                "executed": (
                    executed_merge
                    if apply
                    else sum(1 for a in merge_actions if a["mode"] == "merge")
                ),
                "skipped": merge_skip,
                "skip_reasons": _summarize_skips(merge_actions),
                "target_kinds": dict(
                    Counter(
                        a.get("target_kind", "?")
                        for a in merge_actions
                        if a["mode"] == "merge"
                    )
                ),
            },
            "details": details[: max(1, int(sample))],
        }
    finally:
        skills_conn.close()
        if wiki_conn is not None:
            wiki_conn.close()
        if memory_conn is not None:
            memory_conn.close()

    if not apply:
        after_state = [(_sha256_file(p), _mtime_ns(p)) for p in paths]
        if after_state != before_state:
            result["db_changed_during_dry_run"] = True
            raise RuntimeError(
                "dry-run 期间目标库发生变化（疑似其它进程在写）："
                + ", ".join(str(p) for p in paths)
            )
    return result


def _print_human(result: dict[str, Any]) -> None:
    print("== skill_candidates 三分类执行通道（T-486）==")
    print(
        f"计划 {result['planned_total']} 条"
        f"（转 wiki {result['to_wiki']['planned']} / 合并 {result['to_merge']['planned']}）"
    )
    if result["apply"]:
        print(
            f"执行 {result['executed_total']} 条"
            f"（wiki {result['to_wiki']['executed']} / 合并 {result['to_merge']['executed']}）"
        )
    else:
        print(
            f"[dry-run] 将执行 {result['executed_total']} 条"
            f"（建页 {result['to_wiki']['create']} / 追出处 {result['to_wiki']['origin_append']}"
            f" / 合并 {result['to_merge']['executed']}）"
        )
    print(f"跳过 {result['skipped_total']} 条；物理删除 {result['physical_deleted']}")
    for section in ("to_wiki", "to_merge"):
        reasons = result[section]["skip_reasons"]
        if reasons:
            print(f"  {section} 跳过原因: " + json.dumps(reasons, ensure_ascii=False))
    print(f"batch_id: {result['batch_id']}")
    if not result["apply"]:
        print("[dry-run] 三库零写入；--apply --yes 才真写（先备份）")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="skill_candidates 转 wiki/合并执行通道（默认 dry-run，T-486）"
    )
    ap.add_argument("--db", required=True, help="skills.db 路径（必填，防误连默认库）")
    ap.add_argument(
        "--wiki-db", default=None, help="wiki.db（默认与 skills.db 同目录）"
    )
    ap.add_argument(
        "--memory-db", default=None, help="memory.db（默认与 skills.db 同目录）"
    )
    ap.add_argument(
        "--plan", default=None, help="T-480 --export-plan JSON；缺省则按库重跑三分类"
    )
    ap.add_argument(
        "--days",
        type=int,
        default=cleanup.DEFAULT_STALE_DAYS,
        help=f"重跑三分类时的保留期（天，默认 {cleanup.DEFAULT_STALE_DAYS}）",
    )
    ap.add_argument("--apply", action="store_true", help="真写（需 --yes + 过四道闸）")
    ap.add_argument("--yes", action="store_true", help="确认执行 --apply")
    ap.add_argument("--no-backup", action="store_true", help="--apply 前不整文件备份")
    ap.add_argument("--batch-id", default=None, help="迁移批次 id（默认按 UTC 生成）")
    ap.add_argument("--sample", type=int, default=DEFAULT_SAMPLE, help="明细条数上限")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    args = ap.parse_args(argv)

    try:
        result = run(
            db_path=args.db,
            wiki_db_path=args.wiki_db,
            memory_db_path=args.memory_db,
            plan_path=args.plan,
            apply=args.apply,
            yes=args.yes,
            stale_days=args.days,
            batch_id=args.batch_id,
            sample=args.sample,
            no_backup=args.no_backup,
        )
    except GuardRefused as exc:
        print(
            f"[execute_candidates_migration] 拒绝执行 --apply：{exc}", file=sys.stderr
        )
        return 2
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"[execute_candidates_migration] {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
