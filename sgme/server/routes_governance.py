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

from fastapi import APIRouter, Depends, Query, Request

from sgme.data import governance_dao, memory_dao, wiki_dao
from sgme.engine import rules_sync
from sgme.operations import governance as governance_ops
from sgme.server.app import api_error, require_admin_key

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
