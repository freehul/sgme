# -*- coding: utf-8 -*-
"""server/routes_governance.py：四模块统一管理面（T-476，设计总纲 §10.13）。

本文件只补**统一形状的只读面**，不改既有写端点：

- ``GET /v1/admin/memories/{id}`` / ``/history``
- ``GET /v1/admin/wiki-pages`` / ``{page_id}`` / ``{page_id}/history``
- ``GET /v1/admin/skills/{name}/history``（详情沿用既有 /v1/admin/skills/{name}）
- ``GET /v1/admin/rules`` / ``{rule_id}`` / ``{rule_id}/history``
- ``GET /v1/admin/governance/health`` 六项体检（只读）

``history`` 合并 ``audit_log``（变更前后快照）与 ``migration_log``（batch_id），
供管理面按资产追溯；写动作（PATCH / <act>）仍在各资产既有端点，未在本文件重复造。
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, Request

from sgme.data import governance_dao, memory_dao, wiki_dao
from sgme.engine import rules_sync
from sgme.operations import governance as governance_ops
from sgme.server.app import api_error, require_admin_key, require_agent_key

logger = logging.getLogger("sgme.server.governance")

router = APIRouter()

#: 路径资产名 → 台账 asset_type（单数口径，§10.13）
_ASSET_TYPES = {
    "memories": "memory",
    "wiki-pages": "wiki",
    "skills": "skill",
    "rules": "rule",
}


def _history(request: Request, asset_path: str, asset_id: str) -> dict:
    mem_conn: sqlite3.Connection | None = getattr(request.app.state, "mem_conn", None)
    asset_type = _ASSET_TYPES[asset_path]
    return {
        "asset_type": asset_type,
        "asset_id": asset_id,
        "audit": governance_dao.list_audit(
            mem_conn, asset_type=asset_type, asset_id=asset_id
        ),
        "migrations": governance_dao.list_migrations(
            mem_conn, asset_type=asset_type, asset_id=asset_id
        ),
    }


# ---------- memories ----------

@router.get("/v1/admin/memories/{memory_id}")
def admin_memory_detail(
    memory_id: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """单条记忆详情（统一管理面）。"""
    mem_conn: sqlite3.Connection = request.app.state.mem_conn
    memory = memory_dao.get_memory(mem_conn, memory_id)
    if memory is None:
        raise api_error("ERR_NOT_FOUND", f"记忆不存在: {memory_id}")
    return {"memory": memory}


@router.get("/v1/admin/memories/{memory_id}/history")
def admin_memory_history(
    memory_id: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """记忆变更历史（audit_log + migration_log）。"""
    return _history(request, "memories", memory_id)


# ---------- wiki-pages ----------

@router.get("/v1/admin/wiki-pages")
def admin_wiki_pages(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status: str = Query(default="active"),
    category: str | None = Query(default=None),
    _: str = Depends(require_admin_key),
):
    """wiki 页面分页列表（统一管理面；默认 active）。"""
    wiki_conn: sqlite3.Connection = request.app.state.wiki_conn
    pages = wiki_dao.list_pages(
        wiki_conn, category=category, limit=limit, offset=offset, status=status
    )
    return {
        "pages": pages,
        "total": wiki_dao.count_pages(wiki_conn, status=status),
        "limit": limit,
        "offset": offset,
    }


@router.get("/v1/admin/wiki-pages/{page_id}")
def admin_wiki_page_detail(
    page_id: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """wiki 页面详情（统一管理面）。"""
    wiki_conn: sqlite3.Connection = request.app.state.wiki_conn
    page = wiki_dao.get_page(wiki_conn, page_id)
    if page is None:
        raise api_error("ERR_NOT_FOUND", f"页面不存在: {page_id}")
    return {"page": page}


@router.get("/v1/admin/wiki-pages/{page_id}/history")
def admin_wiki_page_history(
    page_id: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """wiki 页面变更历史。"""
    return _history(request, "wiki-pages", page_id)


# ---------- skills ----------

@router.get("/v1/admin/skills/{name}/history")
def admin_skill_history(
    name: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """技能变更历史（详情沿用既有 GET /v1/admin/skills/{name}）。"""
    return _history(request, "skills", name)


# ---------- rules ----------

def _load_rules_or_error() -> tuple[dict | None, str | None]:
    try:
        return rules_sync.load_rules(), None
    except Exception as e:  # noqa: BLE001——管理面返回可读错误，不抛 500
        return None, str(e)


@router.get("/v1/admin/rules")
def admin_rules(
    request: Request,
    _: str = Depends(require_admin_key),
):
    """规则列表（rules.yaml 单一真源；附结构校验错误）。"""
    doc, error = _load_rules_or_error()
    if doc is None:
        return {"version": None, "total": 0, "rules": [], "error": error}
    rules = doc.get("rules") or []
    return {
        "version": doc.get("version"),
        "updated_at": doc.get("updated_at"),
        "total": len(rules),
        "rules": rules,
        "validation_errors": rules_sync.validate_rules(doc),
    }


@router.get("/v1/admin/rules/{rule_id}")
def admin_rule_detail(
    rule_id: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """单条规则详情（rules.yaml 静态键）。"""
    doc, error = _load_rules_or_error()
    if doc is None:
        raise api_error("ERR_INTERNAL", f"rules.yaml 加载失败: {error}")
    for rule in doc.get("rules") or []:
        if str(rule.get("id") or "") == rule_id:
            return {"rule": rule}
    raise api_error("ERR_NOT_FOUND", f"规则不存在: {rule_id}")


@router.get("/v1/admin/rules/{rule_id}/history")
def admin_rule_history(
    rule_id: str,
    request: Request,
    _: str = Depends(require_admin_key),
):
    """规则变更历史（rules 发布若写审计，可在此追溯）。"""
    return _history(request, "rules", rule_id)


# ---------- agent 面：规则拉取 + 版本上报（D21-26 / T-521） ----------
#
# 受管区块里只放「版本号 + 一行摘要 + 拉全文入口」，所以这两个端点是区块文案
# 能点开的前提——在此之前 `rules_sync.render_managed_block` 渲染的 `?since=` URL
# 是 404。契约见设计总纲 §10.10.1（字段级，实现须逐字段一致）。


def _version_tuple(raw: object) -> tuple[int, ...]:
    """把版本串解析成可比较的整数元组（`1` / `1.1` / `1.1.0` 都吃）。"""
    parts: list[int] = []
    for seg in str(raw or "").strip().lstrip("vV").split("."):
        try:
            parts.append(int(seg))
        except ValueError:
            parts.append(0)
    return tuple(parts) if parts else (0,)


def _version_gt(left: object, right: object) -> bool:
    """点分数字段逐段比较：left 是否严格晚于 right（缺失段补 0）。"""
    a, b = _version_tuple(left), _version_tuple(right)
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


@router.get("/v1/rules")
def agent_rules(
    request: Request,
    since: str | None = Query(
        default=None,
        description="上次同步的规则版本（点分数字串，如 1 / 1.1.0；缺省=全量）",
    ),
    _: str = Depends(require_agent_key),
):
    """规则全文拉取（Agent 面；受管区块里那个 `?since=` URL 就是它）。"""
    doc, error = _load_rules_or_error()
    if doc is None:
        raise api_error("ERR_INTERNAL", f"rules.yaml 加载失败: {error}")
    rules = doc.get("rules") or []
    active = [r for r in rules if str(r.get("status") or "") == "active"]
    revoked = [r for r in rules if r.get("revoked")]
    if since is None:
        picked = active
    else:
        # 条目级 since 是语义版本（如 1.1.0）；缺省视为 1.0.0。不建变更日志表。
        picked = [r for r in active if _version_gt(r.get("since") or "1.0.0", since)]
    return {
        "version": doc.get("version"),
        "updated_at": doc.get("updated_at"),
        "total": len(rules),
        "active": len(active),
        "since": since,
        "changed": len(picked),
        "rules": picked,
        "revoked": revoked,
        "validation_errors": rules_sync.validate_rules(doc),
    }


@router.post("/v1/admin/agents/{agent_id}/rules-report")
def report_rules_version(
    agent_id: str,
    request: Request,
    body: dict | None = None,
    key: str = Depends(require_agent_key),
):
    """agent 上报自己配置里的受管区块版本（声明型事件，不改线上状态）。

    鉴权（总纲 §10.10 `rules_report` 行）：**只允许写自己的版本**——Agent Key 只能
    上报反查到的自身 id；Admin Key 视为用户本人，可代为上报任意 id。
    """
    store = request.app.state.key_store
    caller = store.resolve_agent_id(key) or "default"
    if not store.is_admin(key) and caller != agent_id:
        raise api_error(
            "ERR_FORBIDDEN", f"只能上报自己的版本（caller={caller}，path={agent_id}）"
        )
    b = body or {}
    raw_version = b.get("version")
    if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
        raise api_error("ERR_INVALID_ARGS", "version 必须为正整数")
    config_path = str(b.get("config_path") or "").strip() or None
    note = str(b.get("note") or "").strip()[:200] or None
    reported_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    mem_conn = getattr(request.app.state, "mem_conn", None)
    # asset_type 用独立值 rule_report 与「变更类」审计分开记：本事件是声明，
    # 不改变任何线上状态（总纲 §10.10.1）。
    recorded = governance_dao.record_audit(
        mem_conn,
        asset_type="rule_report",
        asset_id=agent_id,
        action="report",
        actor=caller,
        after={"version": raw_version, "config_path": config_path, "note": note},
        ts=reported_at,
    )
    return {
        "agent_id": agent_id,
        "version": raw_version,
        "reported_at": reported_at,
        "recorded": bool(recorded),
    }


# ---------- 治理体检 ----------

@router.get("/v1/admin/governance/health")
def admin_governance_health(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    _: str = Depends(require_admin_key),
):
    """六项治理体检（只读；结果进治理待办，不直接改数据）。"""
    return governance_ops.run_checks(
        mem_conn=getattr(request.app.state, "mem_conn", None),
        wiki_conn=getattr(request.app.state, "wiki_conn", None),
        skills_conn=getattr(request.app.state, "skills_conn", None),
        sample_limit=limit,
    )
