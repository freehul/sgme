# -*- coding: utf-8 -*-
"""sgme/operations/governance.py：四模块治理体检（T-476，设计总纲 §10.13）。

六项只读体检（默认只出报告，不改数据）：

1. 孤儿页：wiki 页面无 link/backlink；
2. 缺类页：wiki 页面无 category；
3. 无主记忆：``scope=agent`` 但 ``owner_role_id`` 为空；
4. 僵尸候选：``skill_candidates`` pending 超 90 天未验证；
5. 过期规则：``rules.yaml`` 中 active 规则 verify 失效（结构校验；verify 是文案，
   本层不执行任意命令）；
6. 元数据缺口：wiki 缺 origin / memory 缺 certainty / skill 缺 version。

体检是 L4 的第四个消费者：结果只进「治理待办」，**不直接改数据**。
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from sgme.data import governance_dao, memory_dao
from sgme.engine import rules_sync

logger = logging.getLogger("sgme.operations.governance")

#: 僵尸候选阈值（§10.13：skill_candidate 超 90 天未验证）
ZOMBIE_CANDIDATE_DAYS = 90

#: 单检查明细样例上限（计数始终全量真值）
DEFAULT_SAMPLE_LIMIT = 20

CHECK_TITLES = {
    "wiki_orphan_pages": "孤儿页",
    "wiki_missing_category": "缺类页",
    "memory_ownerless": "无主记忆",
    "skill_zombie_candidates": "僵尸候选",
    "rules_stale": "过期规则",
    "metadata_gaps": "元数据缺口",
}


def _now_iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _table_exists(conn: sqlite3.Connection | None, name: str) -> bool:
    if conn is None:
        return False
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (name,)
    ).fetchone()
    return row is not None


def _columns(conn: sqlite3.Connection, name: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({name})").fetchall()}


def _check(
    key: str,
    *,
    asset_type: str,
    count: int,
    items: list[dict[str, Any]] | None = None,
    status: str | None = None,
    note: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resolved = status or ("issues" if count > 0 else "ok")
    out: dict[str, Any] = {
        "key": key,
        "title": CHECK_TITLES.get(key, key),
        "asset_type": asset_type,
        "status": resolved,
        "count": int(count),
        "items": items or [],
    }
    if note:
        out["note"] = note
    if detail:
        out["detail"] = detail
    return out


def _sample(
    conn: sqlite3.Connection,
    sql: str,
    params: tuple[Any, ...],
    limit: int,
) -> list[dict[str, Any]]:
    rows = conn.execute(sql + " LIMIT ?", (*params, max(1, int(limit)))).fetchall()
    return [dict(r) for r in rows]


def _count(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> int:
    row = conn.execute(sql, params).fetchone()
    return int(row[0] if row else 0)


# ---------- 1. 孤儿页 ----------

def _check_wiki_orphan_pages(
    wiki_conn: sqlite3.Connection | None, limit: int
) -> dict[str, Any]:
    if wiki_conn is None or not _table_exists(wiki_conn, "wiki_pages"):
        return _check(
            "wiki_orphan_pages", asset_type="wiki", count=0,
            status="unavailable", note="wiki.db 不可用或 wiki_pages 表缺失",
        )
    if not _table_exists(wiki_conn, "wiki_links"):
        return _check(
            "wiki_orphan_pages", asset_type="wiki", count=0,
            status="unavailable", note="wiki_links 表缺失，无法判定孤儿页",
        )
    where = (
        "COALESCE(p.status,'active')='active' AND NOT EXISTS ("
        " SELECT 1 FROM wiki_links l"
        " WHERE l.source_id=p.page_id OR l.target_id=p.page_id)"
    )
    cols = _columns(wiki_conn, "wiki_pages")
    if "status" not in cols:
        where = (
            "NOT EXISTS (SELECT 1 FROM wiki_links l"
            " WHERE l.source_id=p.page_id OR l.target_id=p.page_id)"
        )
    count = _count(wiki_conn, f"SELECT COUNT(*) FROM wiki_pages p WHERE {where}", ())
    items = _sample(
        wiki_conn,
        f"SELECT p.page_id, p.title, p.category, p.updated_at"
        f" FROM wiki_pages p WHERE {where} ORDER BY p.updated_at DESC",
        (),
        limit,
    )
    return _check("wiki_orphan_pages", asset_type="wiki", count=count, items=items)


# ---------- 2. 缺类页 ----------

def _check_wiki_missing_category(
    wiki_conn: sqlite3.Connection | None, limit: int
) -> dict[str, Any]:
    if wiki_conn is None or not _table_exists(wiki_conn, "wiki_pages"):
        return _check(
            "wiki_missing_category", asset_type="wiki", count=0,
            status="unavailable", note="wiki.db 不可用或 wiki_pages 表缺失",
        )
    cols = _columns(wiki_conn, "wiki_pages")
    where = "(category IS NULL OR TRIM(category)='')"
    if "status" in cols:
        where = "COALESCE(status,'active')='active' AND " + where
    count = _count(wiki_conn, f"SELECT COUNT(*) FROM wiki_pages WHERE {where}", ())
    items = _sample(
        wiki_conn,
        f"SELECT page_id, title, category, updated_at FROM wiki_pages"
        f" WHERE {where} ORDER BY updated_at DESC",
        (),
        limit,
    )
    return _check(
        "wiki_missing_category", asset_type="wiki", count=count, items=items
    )


# ---------- 3. 无主记忆 ----------

def _check_memory_ownerless(
    mem_conn: sqlite3.Connection | None, limit: int
) -> dict[str, Any]:
    if mem_conn is None or not _table_exists(mem_conn, "memories"):
        return _check(
            "memory_ownerless", asset_type="memory", count=0,
            status="unavailable", note="memory.db 不可用或 memories 表缺失",
        )
    cols = _columns(mem_conn, "memories")
    if not {"scope", "owner_role_id"} <= cols:
        return _check(
            "memory_ownerless", asset_type="memory", count=0,
            status="unavailable", note="memories 缺 scope/owner_role_id 列（2.1 迁移未跑）",
        )
    where = (
        "COALESCE(scope,'')='agent'"
        " AND (owner_role_id IS NULL OR TRIM(owner_role_id)='')"
    )
    if "status" in cols:
        where = "status='active' AND " + where
    count = _count(mem_conn, f"SELECT COUNT(*) FROM memories WHERE {where}", ())
    items = _sample(
        mem_conn,
        f"SELECT memory_id, substr(content,1,80) AS excerpt, scope, owner_role_id,"
        f" created_at FROM memories WHERE {where} ORDER BY created_at DESC",
        (),
        limit,
    )
    return _check("memory_ownerless", asset_type="memory", count=count, items=items)


# ---------- 4. 僵尸候选 ----------

def _check_skill_zombie_candidates(
    skills_conn: sqlite3.Connection | None,
    limit: int,
    now: datetime,
) -> dict[str, Any]:
    if skills_conn is None or not _table_exists(skills_conn, "skill_candidates"):
        return _check(
            "skill_zombie_candidates", asset_type="skill", count=0,
            status="unavailable", note="skills.db 不可用或 skill_candidates 表缺失",
        )
    cutoff = (now - timedelta(days=ZOMBIE_CANDIDATE_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    cols = _columns(skills_conn, "skill_candidates")
    if not {"status", "created_at"} <= cols:
        return _check(
            "skill_zombie_candidates", asset_type="skill", count=0,
            status="unavailable", note="skill_candidates 缺 status/created_at 列",
        )
    where = "status='pending' AND created_at IS NOT NULL AND created_at < ?"
    count = _count(
        skills_conn, f"SELECT COUNT(*) FROM skill_candidates WHERE {where}", (cutoff,)
    )
    items = _sample(
        skills_conn,
        f"SELECT memory_id, name, status, created_at, updated_at"
        f" FROM skill_candidates WHERE {where} ORDER BY created_at ASC",
        (cutoff,),
        limit,
    )
    return _check(
        "skill_zombie_candidates",
        asset_type="skill",
        count=count,
        items=items,
        note=f"pending 超过 {ZOMBIE_CANDIDATE_DAYS} 天未验证；截止 {cutoff}",
    )


# ---------- 5. 过期规则 ----------

def _check_rules_stale(
    rules_doc: dict[str, Any] | None,
    rules_error: str | None,
    limit: int,
) -> dict[str, Any]:
    if rules_error:
        return _check(
            "rules_stale", asset_type="rule", count=0,
            status="error", note=f"rules.yaml 加载失败：{rules_error}",
        )
    if not isinstance(rules_doc, dict):
        return _check(
            "rules_stale", asset_type="rule", count=0,
            status="unavailable", note="rules.yaml 不可用",
        )
    try:
        errors = rules_sync.validate_rules(rules_doc)
    except Exception as e:  # noqa: BLE001——规则文件结构怪异时体检也要出报告
        return _check(
            "rules_stale", asset_type="rule", count=0,
            status="error", note=f"rules.yaml 结构校验失败：{e}",
        )
    items = []
    for err in errors[: max(1, int(limit))]:
        token = str(err).split(" ", 1)[0]
        items.append({
            "rule_id": token if token.startswith(("H-", "C-")) else None,
            "reason": str(err),
        })
    return _check(
        "rules_stale",
        asset_type="rule",
        count=len(errors),
        items=items,
        note="verify 是文案，本体检做结构校验（H 级 active 必带 verify / id 唯一 / "
             "status 枚举 / revoked 三字段 / supersedes 指向）；不执行任意命令",
    )


# ---------- 6. 元数据缺口 ----------

def _check_metadata_gaps(
    mem_conn: sqlite3.Connection | None,
    wiki_conn: sqlite3.Connection | None,
    skills_conn: sqlite3.Connection | None,
    limit: int,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    detail: dict[str, int] = {"wiki": 0, "memory": 0, "skill": 0}
    notes: list[str] = []

    if wiki_conn is not None and _table_exists(wiki_conn, "wiki_pages"):
        wiki_cols = _columns(wiki_conn, "wiki_pages")
        if "origin_json" in wiki_cols:
            where = "(origin_json IS NULL OR TRIM(origin_json)='' OR TRIM(origin_json)='{}')"
            if "status" in wiki_cols:
                where = "COALESCE(status,'active')='active' AND " + where
            n = _count(wiki_conn, f"SELECT COUNT(*) FROM wiki_pages WHERE {where}", ())
            detail["wiki"] = n
            items.extend(
                {"module": "wiki", "id": r["page_id"], "field": "origin",
                 "title": r.get("title")}
                for r in _sample(
                    wiki_conn,
                    f"SELECT page_id, title FROM wiki_pages WHERE {where}"
                    f" ORDER BY updated_at DESC",
                    (), limit,
                )
            )
        else:
            notes.append("wiki_pages 缺 origin_json 列（2.1 迁移未跑）")
    else:
        notes.append("wiki.db 不可用")

    if mem_conn is not None and _table_exists(mem_conn, "memories"):
        cols = _columns(mem_conn, "memories")
        if "certainty" in cols:
            where = "(certainty IS NULL OR TRIM(certainty)='')"
            if "status" in cols:
                where = "status='active' AND " + where
            n = _count(mem_conn, f"SELECT COUNT(*) FROM memories WHERE {where}", ())
            detail["memory"] = n
            items.extend(
                {"module": "memory", "id": r["memory_id"], "field": "certainty",
                 "title": (r.get("excerpt") or "")[:60]}
                for r in _sample(
                    mem_conn,
                    f"SELECT memory_id, substr(content,1,80) AS excerpt FROM memories"
                    f" WHERE {where} ORDER BY created_at DESC",
                    (), limit,
                )
            )
        else:
            notes.append("memories 缺 certainty 列")
    else:
        notes.append("memory.db 不可用")

    if skills_conn is not None and _table_exists(skills_conn, "skills"):
        cols = _columns(skills_conn, "skills")
        if "version" in cols:
            where = "version IS NULL OR TRIM(version)=''"
            n = _count(skills_conn, f"SELECT COUNT(*) FROM skills WHERE {where}", ())
            detail["skill"] = n
            items.extend(
                {"module": "skill", "id": r["name"], "field": "version",
                 "title": r.get("description")}
                for r in _sample(
                    skills_conn,
                    f"SELECT name, description FROM skills WHERE {where} ORDER BY name",
                    (), limit,
                )
            )
        else:
            notes.append("skills 缺 version 列")
    else:
        notes.append("skills.db 不可用")

    total = sum(detail.values())
    return _check(
        "metadata_gaps",
        asset_type="mixed",
        count=total,
        items=items[: max(1, int(limit))],
        detail=detail,
        note="；".join(notes) if notes else None,
    )


def run_checks(
    *,
    mem_conn: sqlite3.Connection | None = None,
    wiki_conn: sqlite3.Connection | None = None,
    skills_conn: sqlite3.Connection | None = None,
    rules_doc: dict[str, Any] | None = None,
    rules_error: str | None = None,
    rules_path: str | None = None,
    now: datetime | None = None,
    sample_limit: int = DEFAULT_SAMPLE_LIMIT,
) -> dict[str, Any]:
    """跑六项治理体检（只读，不写任何表）。

    Args:
        rules_doc: 预加载的 rules 文档；缺省时按 ``rules_path`` / 随包真源加载。
        rules_error: 加载失败原因（显式传入时不再尝试加载）。
        now: 时间注入（测试用）；缺省 UTC now。
        sample_limit: 每项明细样例上限；计数不受影响。
    """
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if rules_doc is None and rules_error is None:
        try:
            rules_doc = rules_sync.load_rules(rules_path)
        except Exception as e:  # noqa: BLE001——体检必须产出报告，不能因规则文件崩掉
            rules_error = str(e)

    checks = [
        _check_wiki_orphan_pages(wiki_conn, sample_limit),
        _check_wiki_missing_category(wiki_conn, sample_limit),
        _check_memory_ownerless(mem_conn, sample_limit),
        _check_skill_zombie_candidates(skills_conn, sample_limit, now_dt),
        _check_rules_stale(rules_doc, rules_error, sample_limit),
        _check_metadata_gaps(mem_conn, wiki_conn, skills_conn, sample_limit),
    ]
    by_asset: dict[str, int] = {"wiki": 0, "memory": 0, "skill": 0, "rule": 0}
    for check in checks:
        if check["asset_type"] == "mixed":
            for asset, n in (check.get("detail") or {}).items():
                by_asset[asset] = by_asset.get(asset, 0) + int(n)
        else:
            by_asset[check["asset_type"]] = (
                by_asset.get(check["asset_type"], 0) + int(check["count"])
            )
    return {
        "generated_at": _now_iso(now_dt),
        "checks": checks,
        "total_issues": sum(int(c["count"]) for c in checks),
        "by_asset": by_asset,
    }


# ---------- migration_log 按 batch_id 整批回退（T-476 残留③） ----------

_ISO_Z_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _ts_sort_key(ts: str | None) -> tuple[int, Any]:
    """时间戳排序键：合规 ISO Z 串按 datetime 比；解析失败退化按原串比（不抛）。"""
    s = str(ts or "").strip()
    try:
        return (0, datetime.strptime(s, _ISO_Z_FMT))
    except ValueError:
        return (1, s)


def _rollback_already_done(mem_conn, batch_id: str) -> bool:
    """已回退过：该批次在 audit_log 留过 rollback 行（审计面即状态，防整批重放）。"""
    rows = governance_dao.list_audit(mem_conn, asset_id=batch_id, limit=1000)
    return any(r["action"] == "rollback" for r in rows)


def plan_batch_rollback(
    mem_conn: sqlite3.Connection | None,
    batch_id: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """按 batch_id 回退的**只读预演**（dry-run）：校验 + 出计划与 diff，不写任何数据。

    三类拒绝（§10.13「回退前校验目标在此期间未被新链路改写过」）：
    - ``batch_not_found``：migration_log 无该批次（批次级，整批拒绝）；
    - ``already_rolled_back``：该批次已有 rollback 审计（批次级，二次执行被拒）；
    - ``modified_since`` / ``memory_missing`` / ``unsupported_asset_type``：行级，
      该行跳过并计入 ``rejected``，其余行照常回退。

    计划项携带 ``old_state`` / ``new_state`` 快照，供 apply 复用（预演与执行同源）。
    """
    del now  # 预演不取当前时刻（纯只读；时间比较只用台账 ts 与目标 updated_at）
    rows = governance_dao.list_migrations(mem_conn, batch_id=batch_id, limit=100000)
    if not rows:
        return {
            "ok": False, "dry_run": True, "error": "batch_not_found",
            "batch_id": str(batch_id),
            "message": f"migration_log 无批次: {batch_id}",
        }
    if _rollback_already_done(mem_conn, str(batch_id)):
        return {
            "ok": False, "dry_run": True, "error": "already_rolled_back",
            "batch_id": str(batch_id),
            "message": f"批次 {batch_id} 已回退过（audit_log 有 rollback 行），拒绝重复执行",
        }

    rolled_back: list[dict[str, Any]] = []
    no_change: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for row in rows:
        asset_id = str(row["asset_id"])
        old_state = row["old_state"] if isinstance(row["old_state"], dict) else {}
        new_state = row["new_state"] if isinstance(row["new_state"], dict) else {}
        item: dict[str, Any] = {
            "asset_id": asset_id, "old_state": old_state, "new_state": new_state,
            "ts": row["ts"],
        }
        if row["asset_type"] != "memory":
            item["reason"] = "unsupported_asset_type"
            rejected.append(item)
            continue
        mem = memory_dao.get_memory(mem_conn, asset_id)
        if mem is None:
            item["reason"] = "memory_missing"
            rejected.append(item)
            continue
        # 回退前校验：目标行在迁移之后被新链路改写 → 拒该行（不许覆盖新值）
        if _ts_sort_key(mem["updated_at"]) > _ts_sort_key(row["ts"]):
            item["reason"] = "modified_since"
            item["updated_at"] = mem["updated_at"]
            rejected.append(item)
            continue
        old_route = old_state.get("route")
        old_dims = list(old_state.get("dimensions") or [])
        cur_dims = list(mem.get("tags") or [])
        if mem.get("route") == old_route and cur_dims == old_dims:
            item["action"] = "no_change"
            no_change.append(item)
            continue
        item["action"] = "will_rollback"
        item["diff"] = {
            "route": {"from": mem.get("route"), "to": old_route},
            "dimensions": {"from": cur_dims, "to": old_dims},
        }
        rolled_back.append(item)

    return {
        "ok": True, "dry_run": True, "batch_id": str(batch_id),
        "total": len(rows),
        "rolled_back": rolled_back,
        "no_change": no_change,
        "rejected": rejected,
    }


def apply_batch_rollback(
    mem_conn: sqlite3.Connection | None,
    batch_id: str,
    *,
    actor: str = "admin",
    now: datetime | None = None,
) -> dict[str, Any]:
    """按 batch_id **显式执行**整批回退（写还原值 + 审计；迁移台账与审计行一律不删）。

    流程：重跑只读校验（预演与执行同源，防预演后目标被改写）→ 逐行写回
    ``old_state``（route 列 UPDATE；dimensions 写回 memory_tags）→ 审计留痕。

    纪律：
    - 只允许软置/写还原值 + 审计；**不 DELETE 任何台账/审计行**；
    - memory_tags 的还原会移除「迁移引入、而旧快照里没有」的标签行——这是写回
      旧值的一部分（纯关联行，无业务载荷），台账行不受影响；
    - 行级拒绝（modified_since 等）跳过该行，其余照常回退；批次级拒绝直接返回。
    """
    plan = plan_batch_rollback(mem_conn, batch_id)
    if not plan.get("ok"):
        return plan
    ts = _now_iso(now)
    applied: list[str] = []
    for item in plan["rolled_back"]:
        asset_id = str(item["asset_id"])
        old_state = item["old_state"]
        old_route = old_state.get("route")
        old_dims = [str(d) for d in (old_state.get("dimensions") or [])]
        # 还原 route（软置：UPDATE 写回旧值，updated_at 前进留痕）
        mem_conn.execute(
            "UPDATE memories SET route=?, updated_at=? WHERE memory_id=?",
            (old_route, ts, asset_id),
        )
        # 还原 dimensions：移除迁移引入的标签行，补回旧快照缺失的行
        cur = {
            r[0] for r in mem_conn.execute(
                "SELECT dimension_id FROM memory_tags WHERE memory_id=?", (asset_id,)
            ).fetchall()
        }
        extra = sorted(cur - set(old_dims))
        if extra:
            placeholders = ",".join("?" for _ in extra)
            mem_conn.execute(
                f"DELETE FROM memory_tags WHERE memory_id=? AND dimension_id"
                f" IN ({placeholders})",
                (asset_id, *extra),
            )
        for dim in old_dims:
            mem_conn.execute(
                "INSERT OR IGNORE INTO memory_tags (memory_id, dimension_id)"
                " VALUES (?,?)",
                (asset_id, dim),
            )
        applied.append(asset_id)
    mem_conn.commit()

    before_snapshot = {"applied": 0, "rejected": len(plan["rejected"])}
    after_snapshot = {
        "applied": applied,
        "rejected": [
            {"asset_id": it["asset_id"], "reason": it["reason"]}
            for it in plan["rejected"]
        ],
        "no_change": [it["asset_id"] for it in plan["no_change"]],
    }
    governance_dao.record_audit(
        mem_conn,
        asset_type="migration", asset_id=str(batch_id), action="rollback",
        actor=actor, before=before_snapshot, after=after_snapshot,
    )
    return {
        "ok": True, "dry_run": False, "batch_id": str(batch_id),
        "total": plan["total"], "applied": applied,
        "no_change": [it["asset_id"] for it in plan["no_change"]],
        "rejected": after_snapshot["rejected"],
    }
