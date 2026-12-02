# -*- coding: utf-8 -*-
"""operations/skill_nominations.py：调用端显式提名通道（D21-34 / D21-39）。

定位
----
``route=skill`` 的记忆只落提名指针（``skill_nominations``），**候选唯一来源 =
adopt**（D21-39 / 整改 §七-A5 / Q7：route=skill 只出提名建议，调用端 adopt 才建
候选）。本模块把「指针 + 门禁 + 候选落库」编排成一条 operations 流水线，供：

- ``POST /v1/skills/nominations/adopt``（agent key，调用端通道）
- ``POST /v1/admin/skill-candidates/adopt``（admin key，既有管理通道，同机制）
- MCP ``skill_nomination_adopt`` / ``skill_nomination_list``

三层分工
--------
- 指针状态机 + adopt 六契约：``sgme/data/skill_nomination_dao.py``（data 层）；
- 候选池写入：``sgme/data/skill_candidates_dao.py``（data 层）；
- 本模块：门禁回调构造、候选落库、列表/惰性过期的编排（operations 层）。
入口层（HTTP/MCP）只做协议翻译，不重复业务。

候选口径
--------
- ``memory_id`` 用合成幂等键 ``nom:<nomination_id>``——候选表以 memory_id 唯一，
  提名没有记忆行，合成键让重复 adopt 幂等命中同一候选；
- 同正文（``content_sha256`` 全等）已存在候选时复用，不重复建行；
- 状态固定 ``pending``（规则校验 → candidate，人审晋升 approved 不在本批）；
- ``source='nomination'``、``reason`` 记录 nomination_id + source_ref，保溯源。
"""
from __future__ import annotations

import hashlib
import logging
import sqlite3
from typing import Any

from sgme.data import skill_candidates_dao, skill_nomination_dao
from sgme.operations.errors import ERR_INVALID_ARGS

logger = logging.getLogger(__name__)

#: 提名指针默认保留期（天，D21-39：30 天未 adopt 自动清理）
DEFAULT_RETENTION_DAYS: int = 30

#: 候选行的提名来源标记
CANDIDATE_SOURCE: str = "nomination"

#: 合成 memory_id 前缀（候选表 memory_id UNIQUE；提名无记忆行）
CANDIDATE_MEMORY_PREFIX: str = "nom:"


def candidate_memory_id(nomination_id: str) -> str:
    """提名 → 候选池幂等键（``nom:<nomination_id>``）。"""
    return f"{CANDIDATE_MEMORY_PREFIX}{str(nomination_id or '').strip()}"


def retention_days_from_cfg(cfg: dict[str, Any] | None) -> int:
    """读 ``cfg.skills.nominations_retention_days``（缺省/非法 → 30）。"""
    try:
        value = int(((cfg or {}).get("skills") or {}).get("nominations_retention_days") or 0)
    except (AttributeError, TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS
    return value if value > 0 else DEFAULT_RETENTION_DAYS


def build_gates_check(skills_conn: sqlite3.Connection | None):
    """构造提名采纳门禁回调（``content -> violations``，复用 skills 写侧同一套）。

    与 ``operations/skill_workspace._lint_violations`` 同源：``parse_skill_md`` 解析
    → ``sgme.skills.gates.lint_skill``（frontmatter 必填 / pattern 枚举 / 8K 上限 /
    kebab-case / uses 合法性）。``reject_scripts_declaration`` 已在
    ``skill_nomination_dao.adopt`` 内部强制（DS-B-3 最高优先级），此处不重复。
    existing_names 取 skills.db 全量技能名（全库唯一性判据；库不可用退空集，
    仅放弃重名检查，其余格式门禁照常生效）。
    """
    from sgme.skills.gates import lint_skill
    from sgme.skills.indexer import parse_skill_md

    existing: set[str] = set()
    if skills_conn is not None:
        try:
            from sgme.data import skills_dao

            existing = {str(r["name"]) for r in skills_dao.list_skills(skills_conn)}
        except Exception:  # noqa: BLE001——库读失败不阻断格式门禁
            existing = set()

    def _check(content: str) -> list[str]:
        parsed = parse_skill_md(content) or {}
        meta = parsed.get("meta") or {}
        name = str(meta.get("name") or "")
        return lint_skill(meta, parsed.get("body") or content, name, existing)

    return _check


def _land_candidate(
    skills_conn: sqlite3.Connection,
    nomination_id: str,
    content: str,
    pointer: dict[str, Any],
) -> dict[str, Any]:
    """把采纳正文落入技能候选池（pending，人审前不进检索主面）。

    Raises:
        ValueError: 正文缺 frontmatter name（门禁已挡，防御性兜底）。
    """
    from sgme.skills.indexer import parse_skill_md

    parsed = parse_skill_md(content) or {}
    meta = parsed.get("meta") or {}
    name = str(meta.get("name") or "").strip()
    if not name:
        raise ValueError("frontmatter 缺少 name，无法落候选")

    memory_id = candidate_memory_id(nomination_id)
    existing = skill_candidates_dao.get_candidate(skills_conn, memory_id)
    if existing is not None:
        return {
            "candidate_id": existing["candidate_id"],
            "candidate_created": False,
            "candidate_status": existing["status"],
        }

    content_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    same = skill_candidates_dao.find_by_content_sha(skills_conn, content_sha)
    if same is not None:
        # 同正文已由另一条提名（或 D-67 旧通道）入池 → 复用，避免候选池重复。
        return {
            "candidate_id": same["candidate_id"],
            "candidate_created": False,
            "candidate_status": same["status"],
            "candidate_duplicate_of": same["memory_id"],
        }

    source_ref = str(pointer.get("source_ref") or "")
    category = str(meta.get("category") or "").strip() or "other"
    tags = meta.get("tags")
    if not isinstance(tags, list):
        tags = [str(tags).strip()] if tags else []

    candidate_id, created = skill_candidates_dao.create_candidate(
        skills_conn,
        {
            "memory_id": memory_id,
            "name": name,
            "description": str(meta.get("description") or ""),
            "content": content,
            "category": category,
            "tags": tags,
            "confidence": 1.0,  # 调用端显式提名 = 确定性来源（不是自动打分）
            "status": "pending",
            "reason": (
                f"提名指针采纳：nomination_id={nomination_id}"
                + (f"；source_ref={source_ref}" if source_ref else "")
            ),
            "source": CANDIDATE_SOURCE,
            "content_sha256": content_sha,
            # T11 三分类/领域：提名正文已是 SKILL.md，直接判 skill；category 沿用
            # frontmatter，promote 时 T11 从 suggested_domain 取值，避免回落 other。
            "suggested_kind": "skill",
            "suggested_domain": category,
        },
    )
    skills_conn.commit()
    status = "pending"
    if not created:
        # 并发/重复插入的竞态兜底：读回真实状态，不把 ignored/promoted 谎报成 pending
        row = skill_candidates_dao.get_candidate(skills_conn, memory_id)
        if row is not None:
            status = str(row.get("status") or "pending")
    return {
        "candidate_id": candidate_id,
        "candidate_created": created,
        "candidate_status": status,
    }


def adopt_nomination(
    mem_conn: sqlite3.Connection,
    skills_conn: sqlite3.Connection | None,
    nomination_id: str,
    content: str,
) -> dict[str, Any]:
    """采纳一条提名指针并落技能候选（调用端显式提名通道的唯一业务入口）。

    Returns:
        成功：DAO 成功回执 + ``candidate_id`` / ``candidate_created`` /
        ``candidate_status``；失败：``{"ok": False, "error_code", "message", ...}``
        （错误码由入口层映射为 HTTP 状态 / MCP error）。
    """
    if skills_conn is None:
        return {
            "ok": False,
            "error_code": ERR_INVALID_ARGS,
            "message": "skills 模块未启用（skills.db 不可用），提名无法落候选",
        }

    def _before_adopt(text: str, pointer: dict[str, Any]) -> dict[str, Any]:
        return _land_candidate(skills_conn, nomination_id, text, pointer)

    res = skill_nomination_dao.adopt(
        mem_conn,
        nomination_id,
        content,
        gates_check=build_gates_check(skills_conn),
        before_adopt=_before_adopt,
    )
    # 幂等重放：DAO 的 already_adopted 分支不回调 before_adopt，这里补候选回执，
    # 让「重复 adopt」与首次成功的响应形状一致（调用方可拿 candidate_id 对账）。
    if res.get("ok") and res.get("already_adopted"):
        existing = skill_candidates_dao.get_candidate(
            skills_conn, candidate_memory_id(nomination_id)
        )
        if existing is not None:
            res.setdefault("candidate_id", existing["candidate_id"])
            res.setdefault("candidate_status", existing["status"])
            res.setdefault("candidate_created", False)
    # T-473（V2.2 §6.0.5）：调用端提交 skill 且指针带 source_ref → 顺手记沉淀指针。
    # 被动记录、非门禁；失败不阻塞采纳。
    if res.get("ok"):
        try:
            from sgme.data import l1_sediment_dao

            pointer = skill_nomination_dao.get(mem_conn, nomination_id)
            source_ref = str((pointer or {}).get("source_ref") or "").strip()
            asset_id = str(res.get("skill_name") or "").strip()
            if source_ref and asset_id:
                l1_sediment_dao.record(
                    mem_conn, source_ref=source_ref,
                    asset_type="skill", asset_id=asset_id,
                )
        except Exception:  # noqa: BLE001——指针是审计面，不阻塞采纳
            logger.warning("提名采纳沉淀指针写入失败（忽略）: %s", nomination_id)
    return res


def list_nominations(
    mem_conn: sqlite3.Connection,
    *,
    limit: int = 50,
    retention_days: int = DEFAULT_RETENTION_DAYS,
) -> dict[str, Any]:
    """提名队列（pending 列表 + 状态计数 + 查询时惰性过期）。"""
    expired = 0
    try:
        expired = skill_nomination_dao.expire_older_than(mem_conn, retention_days)
    except Exception:  # noqa: BLE001——清理是旁路，失败不阻塞列表
        logger.warning("提名指针惰性过期清理失败", exc_info=True)
    items = skill_nomination_dao.list_pending(mem_conn, limit=limit)
    return {
        "items": items,
        "count": len(items),
        "by_status": skill_nomination_dao.count_by_status(mem_conn),
        "expired_this_call": expired,
        "retention_days": retention_days,
    }


__all__ = [
    "CANDIDATE_SOURCE",
    "DEFAULT_RETENTION_DAYS",
    "adopt_nomination",
    "build_gates_check",
    "candidate_memory_id",
    "list_nominations",
    "retention_days_from_cfg",
]
