"""server/routes_skills_admin.py：技能写侧管理端点（ST-36 M3，设计 §四 写侧治理）。

业务实现全部在 ``sgme.skills.store``（写侧编排层），本文件只做协议翻译：
- 业务拒绝（store 返回 ok=False + code）→ 按 code 映射 HTTP 状态码，
  lint_failed/duplicate/referenced/conflict → 400/409，violations/referenced_by
  清单进 ``error.details``
- 环境故障（StoreError：git 不可用/超时）→ 500 ERR_INTERNAL

端点（读侧 GET 归 routes_skills.py，另一代理并行开发；本路由在 app.py 中
先于 routes_admin 注册——同路径写端点由治理版优先接管）：
    PUT    /v1/admin/skills/{name}               写入（{meta,body} 或 {content} 自动解析）
    GET    /v1/admin/skills/{name}/lint          格式预检（只校验不入库，T-403；主方法 GET）
    POST   /v1/admin/skills/{name}/lint          同上（兼容别名，deprecated）
    PUT    /v1/admin/skills/{name}/files/{path}  资产写入（ST-45；references/scripts/assets 白名单目录）
    DELETE /v1/admin/skills/{name}?hard=&force=  删除（默认软删；入向引用未 force → 409）
    PUT    /v1/admin/skills/{name}/rename        {new_name} 改名（墓碑制，永不原地改名；主方法 PUT）
    POST   /v1/admin/skills/{name}/rename        同上（兼容别名，deprecated）

兼容策略（迁移期，T-467）：``skills.source_dirs`` 未配置时仍回退旧 skills_hub
直写路径（无门禁覆盖写/物理删），但每次命中记 WARNING + 进程内计数；
D-97 已冻结 skills-hub，该分支计划在迁移收口（source_dirs 配置到位）后删除。

鉴权：全部 Depends(require_admin_key)（403 缺失/非管理员）。
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, Request, Response

from sgme.server.app import api_error, mark_deprecated, require_admin_key, run_operation

router = APIRouter()

# 资产配额默认值（可由 cfg.skills.asset_quota.* 覆盖，见 config/sgme.yaml）
DEFAULT_ASSET_MAX_BYTES = 256 * 1024            # 单文件 256 KiB
DEFAULT_ASSET_TOTAL_BYTES = 2 * 1024 * 1024     # 单技能资产合计 2 MiB
DEFAULT_ASSET_MAX_FILES = 100                   # 单技能资产文件数


def _source_dirs(request: Request) -> list[str]:
    """取配置的技能源目录列表（cfg.skills.source_dirs）；未配置返回空列表。"""
    cfg = request.app.state.cfg or {}
    sec = cfg.get("skills") or {}
    return list(sec.get("source_dirs") or [])


def _record_skill_audit(
    request: Request,
    name: str,
    action: str,
    *,
    before: dict | None = None,
    after: dict | None = None,
) -> None:
    """T-476：技能资产动作统一审计（before/after 快照）。失败不阻塞主写。"""
    try:
        from sgme.data import governance_dao

        governance_dao.record_audit(
            getattr(request.app.state, "mem_conn", None),
            asset_type="skill", asset_id=str(name), action=action,
            actor="admin", before=before, after=after,
        )
    except Exception:  # noqa: BLE001——审计面不阻塞技能写端点
        logging.warning("技能审计写入失败（忽略）: %s %s", action, name, exc_info=True)


def _raise_if_frozen(request: Request) -> None:
    """T-478 写侧冻结闸（入口层）：``skills.write_enabled=false`` → 409 ERR_SKILL_FROZEN。

    放在端点最前（含旧 hub 回退分支），保证冻结期任何写路径（含无 source_dirs
    的兼容通道）都先被挡下；store 层同口径再兜一层（MCP 等直调路径）。
    """
    from sgme.skills import store as skills_store

    if skills_store.write_frozen(request.app.state.cfg or {}):
        raise api_error("ERR_SKILL_FROZEN", skills_store.FROZEN_MESSAGE)


def _registry_path(request: Request) -> str | None:
    """墓碑登记文件路径（cfg.skills.tombstone_registry 可覆盖默认）。"""
    cfg = request.app.state.cfg or {}
    return ((cfg.get("skills") or {}).get("tombstone_registry")) or None


def _reindex_skills_db(request: Request) -> None:
    """写后同步 skills.db（T-215）：否则 list/search 走库时看不见新写入的技能。"""
    try:
        from sgme.operations.skills import reindex_after_write

        reindex_after_write(
            request.app.state.cfg or {},
            getattr(request.app.state, "skills_conn", None),
            getattr(request.app.state, "wiki_conn", None),
        )
    except Exception as e:  # 写侧成功不应因索引同步失败而回滚
        import logging

        logging.getLogger("sgme.server.skills").warning("skills.db 写后同步失败: %s", e)


def _purge_deleted_skill(request: Request, name: str, hard: bool) -> dict:
    """删除动作立即贯通到 skills.db（2026-11-06）。

    - hard：直接清 skills / skill_vectors / skill_uses（FTS 由触发器同步）
    - soft：把 status 置 deprecated —— 检索与列表立刻不再召回，skill_get 仍可读
    库写失败只告警（盘上 git commit 才是真相源，下一轮 sync_index 能自愈）。
    """
    conn = getattr(request.app.state, "skills_conn", None)
    if conn is None:
        return {}
    try:
        from sgme.data import skills_dao

        if hard:
            skills_dao.delete_skill(conn, name)
        else:
            skills_dao.set_status(conn, name, "deprecated")
        conn.commit()
        return {"db_purged": True} if hard else {"status": "deprecated"}
    except Exception as e:
        import logging

        logging.getLogger("sgme.server.skills").warning("删除后库侧清理失败: %s", e)
        return {"db_error": str(e)}


def _asset_quota(request: Request) -> dict:
    """资产配额（cfg.skills.asset_quota）：单文件 / 单技能合计 / 文件数；非法取默认。"""
    cfg = request.app.state.cfg or {}
    quota = ((cfg.get("skills") or {}).get("asset_quota")) or {}

    def _int(key: str, default: int) -> int:
        try:
            return int(quota.get(key) or default)
        except (TypeError, ValueError):
            return default

    return {
        "max_file_bytes": _int("max_file_bytes", DEFAULT_ASSET_MAX_BYTES),
        "max_total_bytes": _int("max_total_bytes", DEFAULT_ASSET_TOTAL_BYTES),
        "max_files": _int("max_files", DEFAULT_ASSET_MAX_FILES),
    }


def _parse_body(body: dict | None) -> tuple[dict, str]:
    """请求体归一：``{meta, body}`` 直用；``{content}`` 自动解析 frontmatter。

    Returns:
        (meta, body)；两种形态都不满足或正文为空 → 400。
    """
    from sgme.skills.indexer import parse_skill_md

    b = body or {}
    if isinstance(b.get("content"), str) and b["content"].strip():
        parsed = parse_skill_md(b["content"])
        meta = dict(parsed["meta"])
        # 显式传 meta 时与 content frontmatter 合并（显式字段优先）
        for k, v in (b.get("meta") or {}).items():
            meta[k] = v
        return meta, parsed["body"]
    if "meta" in b and "body" in b and str(b.get("body") or "").strip():
        return dict(b.get("meta") or {}), str(b.get("body") or "")
    raise api_error(
        "ERR_INVALID_ARGS",
        "请求体需要 {meta, body} 或 {content}（SKILL.md 全文，自动解析 frontmatter）",
    )


# ---------- 格式预检（T-403，设计 §5.2 Anthropic 基准） ----------


@router.get("/v1/admin/skills/{name}/lint", operation_id="lint_skill")
@router.post("/v1/admin/skills/{name}/lint", operation_id="lint_skill_legacy", deprecated=True)
def lint_skill_endpoint(
    name: str,
    request: Request,
    response: Response,
    body: dict | None = None,
    content: str | None = None,
    _: str = Depends(require_admin_key),
):
    """只校验不入库：按 Anthropic 基准返回技能格式违规清单（**只读预检**）。

    入参三选一（等价）：
      - GET + body ``{"content": "<SKILL.md 全文>"}``（推荐：读语义 + 大正文不进 URL）
      - GET + ``?content=<urlencoded 全文>``（不便发 GET body 的客户端）
      - GET/POST + ``{"meta": {...}, "body": "..."}``

    - 合法 → 200 ``{"ok": true, "errors": [], "warnings": [...]}``
    - 违规 → 200 ``{"ok": false, "errors": [...], "warnings": [...], "violations": [...]}``
      （预检端点不写库、不返回 400；调用方按 ok 判定）

    语义修正（接口对齐批次）：本端点只读，主方法由 POST 改为 **GET**；旧 POST 保留为
    兼容别名（响应带 Deprecation 头），迁移完成后再评估下线。
    """
    from sgme.operations.skill_lint import lint_skill
    from sgme.skills.indexer import parse_skill_md
    from sgme.skills.store import render_skill_md

    if request.method != "GET":
        mark_deprecated(response, "POST is deprecated; use GET /v1/admin/skills/{name}/lint")

    b = body or {}
    content_md = ""
    description = ""
    if isinstance(b.get("content"), str) and b["content"].strip():
        content_md = b["content"]
        description = str(parse_skill_md(content_md)["meta"].get("description") or "")
    elif "meta" in b and "body" in b:
        meta = dict(b.get("meta") or {})
        content_md = render_skill_md(meta, str(b.get("body") or ""))
        description = str(meta.get("description") or "")
    elif isinstance(content, str) and content.strip():
        content_md = content
        description = str(parse_skill_md(content_md)["meta"].get("description") or "")
    else:
        raise api_error(
            "ERR_INVALID_ARGS",
            "请求体需要 {content}（SKILL.md 全文）或 {meta, body}；GET 也可用 ?content= 传全文",
        )

    results = lint_skill(name, description, content_md)
    errors = [r for r in results if r["level"] == "error"]
    warnings = [r for r in results if r["level"] == "warn"]
    return {
        "ok": not errors,
        "name": name,
        "errors": errors,
        "warnings": warnings,
        "violations": [e["message"] for e in errors],
    }


# ---------- 兼容回退：skills_hub 直写路径（source_dirs 未配置时，T-467 起带告警/计数） ----------

# 迁移期告警计数（进程内）：每次命中旧 hub 回退 +1，日志里可看出实例是否仍在依赖它。
# D-97 冻结 skills-hub 后该分支只作老部署兼容，迁移收口后连同 _legacy_hub 一并删除。
_LEGACY_HUB_FALLBACK_COUNT = 0


def _legacy_hub(request: Request):
    """按配置初始化 skills_hub；未启用或配置非法 → 400（对齐 routes_admin 旧语义）。"""
    from sgme.skills_hub import init as init_skills_hub

    try:
        hub = init_skills_hub(request.app.state.cfg)
    except ValueError as e:
        raise api_error("ERR_INVALID_ARGS", f"skills_hub 配置非法: {e}") from e
    if hub is None:
        raise api_error("ERR_INVALID_ARGS", "skills_hub 未启用（enabled=false）")
    return hub


def _legacy_hub_fallback(request: Request, action: str):
    """命中旧 hub 回退：记 WARNING + 计数（T-467），再返回 hub 实例。

    覆盖写/删（routes_skills_admin）与 admin GET 单技能（routes_admin，
    T-468：skills_conn=None 的老部署）三类入口，共用同一计数与告警口径。
    迁移截止：``skills.source_dirs`` 配置到位后本分支删除（D-97 已冻结 skills-hub）。
    """
    global _LEGACY_HUB_FALLBACK_COUNT
    _LEGACY_HUB_FALLBACK_COUNT += 1
    logging.getLogger("sgme.server.skills").warning(
        "旧 hub 回退路径命中（%s，第 %d 次）：skills.source_dirs 未配置，"
        "写/删仍走已冻结的 skills-hub；请配置 source_dirs 迁移到治理版写侧，"
        "该分支将在迁移收口后删除",
        action,
        _LEGACY_HUB_FALLBACK_COUNT,
    )
    return _legacy_hub(request)


@router.put("/v1/admin/skills/{name}")
def put_skill(
    name: str,
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """写入技能：lint 门禁 → 三层查重 → 落盘 <source_dir>/<name>/SKILL.md → git commit。

    lint 违规 → 400 且 ``error.details.violations`` 带完整清单；
    同名同内容重复提交 / 同内容异名 → 409。
    """
    from sgme.skills.indexer import validate_name
    from sgme.skills import store as skills_store

    _raise_if_frozen(request)
    dirs = _source_dirs(request)

    # 兼容回退：未配置 skills.source_dirs → 旧 hub 直写（无门禁，行为同 routes_admin
    # 旧端点）；T-467 起每次命中都记 WARNING + 进程内计数，便于发现仍依赖的部署。
    if not dirs:
        content = (body or {}).get("content")
        if not isinstance(content, str) or not content.strip():
            raise api_error("ERR_INVALID_ARGS", "技能内容不能为空")
        hub = _legacy_hub_fallback(request, f"PUT {name}")
        try:
            path = hub.put_skill(name, content)
        except ValueError as e:
            raise api_error("ERR_INVALID_ARGS", str(e)) from e
        _record_skill_audit(request, name, "put",
                           before={"exists": hub.get_skill(name) is not None},
                           after={"name": name, "path": str(path)})
        return {"name": name, "path": str(path)}

    meta, body_text = _parse_body(body)
    # skip_limits（PR-7）：历史存量整体入库——超 8K 从拒绝降为警告；语义违规仍拒
    skip_limits = bool((body or {}).get("skip_limits"))

    # 名称白名单前置校验（路径穿越等直接 400，不进编排层）
    try:
        validate_name(name)
    except ValueError as e:
        raise api_error("ERR_INVALID_ARGS", f"非法技能名: {e}") from e

    # T-476：写入前取旧内容快照（审计 before）
    existed = (Path(dirs[0]) / name / "SKILL.md").is_file()

    try:
        result = skills_store.write_skill(name, meta, body_text, dirs,
                                          skip_limits=skip_limits,
                                          cfg=request.app.state.cfg or {})
    except skills_store.StoreError as e:
        raise api_error("ERR_INTERNAL", f"技能写入失败: {e.message}") from e
    if not result.get("ok"):
        if result.get("code") == "skill_frozen":
            raise api_error("ERR_SKILL_FROZEN", skills_store.FROZEN_MESSAGE)
        if result.get("code") == "lint_failed":
            raise api_error("ERR_LINT_FAILED", "准入门禁拦截，请修正后重试",
                            {"violations": result.get("violations", [])})
        raise api_error("ERR_DUPLICATE_SKILL", "查重拒绝（同名冲突或同内容异名）",
                        {"violations": result.get("violations", [])})
    _reindex_skills_db(request)
    _record_skill_audit(
        request, name, "put",
        before={"exists": existed},
        after={"ok": True, "name": name, **{
            k: v for k, v in result.items() if k not in ("ok", "violations")}},
    )
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


@router.put("/v1/admin/skills/{name}/files/{relpath:path}")
def put_skill_file(
    name: str,
    relpath: str,
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """写入技能**资产文件**（ST-45）：``references/`` ``scripts/`` ``assets/`` 白名单目录。

    为什么需要：工作区 .gitignore 曾收窄为「仅 SKILL.md 单文件」，会**冻结新增资产**
    （存量 references/ 因 git 已跟踪故不受影响），而 PUT SKILL.md 只带正文、
    没有任何通道能把附件送进工作区——于是新技能一引用 references/ 就是断链（B195）。

    Body：``{"content": "<文件全文>"}``。技能必须**已存在**（先 PUT SKILL.md）。
    落盘后随 ``git add -A`` 进版本控制（工作区 .gitignore 已放开资产白名单）。

    错误：路径非法（白名单外目录 / ``..`` / 绝对路径）/ 超配额 → 400 带
    ``error.details.violations``；技能不存在 → 404。
    """
    from sgme.skills import store as skills_store

    _raise_if_frozen(request)
    dirs = _source_dirs(request)
    if not dirs:
        raise api_error("ERR_INVALID_ARGS",
                        "资产写入需要 skills.source_dirs 指向 git 技能仓")

    content = (body or {}).get("content")
    if not isinstance(content, str):
        raise api_error("ERR_INVALID_ARGS", '请求体需要 {"content": "<文件全文>"}')

    try:
        result = skills_store.write_skill_file(name, relpath, content, dirs,
                                               cfg=request.app.state.cfg or {},
                                               **_asset_quota(request))
    except skills_store.StoreError as e:
        raise api_error("ERR_INTERNAL", f"资产写入失败: {e.message}") from e
    if not result.get("ok"):
        details = {"violations": result.get("violations", [])}
        if result.get("code") == "skill_frozen":
            raise api_error("ERR_SKILL_FROZEN", skills_store.FROZEN_MESSAGE)
        if result.get("code") == "not_found":
            raise api_error("ERR_NOT_FOUND", f"技能不存在: {name}", details)
        raise api_error("ERR_INVALID_ARGS", "资产写入被拒", details)
    _reindex_skills_db(request)
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


@router.delete("/v1/admin/skills/{name}")
def delete_skill(
    name: str,
    request: Request,
    hard: bool = False,
    force: bool = False,
    _: str = Depends(require_admin_key),
):
    """删除技能：默认软删（deprecated 标记+commit）；hard=true 物理删目录。

    入向引用一级信号（frontmatter uses）：有引用且未 force → 409 +
    ``error.details.referenced_by`` 清单；force=true 强制清理后删。
    二级信号（正文提及）只进 warnings 不拦。
    """
    from sgme.skills import store as skills_store

    _raise_if_frozen(request)
    dirs = _source_dirs(request)

    # 兼容回退：旧 hub 物理删除（幂等，返回 {"deleted": bool}，同 routes_admin 旧端点）；
    # T-467 起每次命中都记 WARNING + 进程内计数。
    if not dirs:
        hub = _legacy_hub_fallback(request, f"DELETE {name}")
        try:
            deleted = hub.remove_skill(name)
        except ValueError as e:
            raise api_error("ERR_INVALID_ARGS", str(e)) from e
        _record_skill_audit(
            request, name, "remove",
            before={"exists": hub.get_skill(name) is not None},
            after={"deleted": bool(deleted)},
        )
        return {"deleted": deleted}

    try:
        # T-476：删除前取旧内容快照（审计 before）
        existed = (Path(dirs[0]) / name / "SKILL.md").is_file()
        result = skills_store.remove_skill(name, hard=hard, force=force, source_dirs=dirs,
                                           cfg=request.app.state.cfg or {})
    except skills_store.StoreError as e:
        raise api_error("ERR_INTERNAL", f"技能删除失败: {e.message}") from e
    if not result.get("ok"):
        if result.get("code") == "skill_frozen":
            raise api_error("ERR_SKILL_FROZEN", skills_store.FROZEN_MESSAGE)
        if result.get("code") == "referenced":
            raise api_error("ERR_REFERENCED_BY_USES",
                            "删除被拒：存在入向 uses 引用（可加 force=true 强制删除）",
                            {"referenced_by": result.get("referenced_by", [])})
        if result.get("code") == "not_found":
            raise api_error("ERR_NOT_FOUND", f"技能不存在: {name}")
        raise api_error("ERR_INVALID_ARGS", "删除被拒",
                        {"violations": result.get("violations", [])})
    # 删库：硬删立刻清行、软删立刻置 deprecated（不等下一轮 sync_index）
    purged = _purge_deleted_skill(request, name, hard=hard)
    _reindex_skills_db(request)
    _record_skill_audit(
        request, name, "remove",
        before={"exists": existed},
        after={"ok": True, "hard": bool(hard), **purged,
               **{k: v for k, v in result.items() if k != "ok"}},
    )
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}, **purged}


@router.put("/v1/admin/skills/{name}/rename", operation_id="rename_skill")
@router.post("/v1/admin/skills/{name}/rename", operation_id="rename_skill_legacy", deprecated=True)
def rename_skill(
    name: str,
    request: Request,
    response: Response,
    body: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """改名（墓碑制）：写新名副本 + 旧位置 superseded_by 墓碑 + tombstones.json 登记。

    语义修正（接口对齐批次）：改名是**修改资源**，主方法由 POST 改为 **PUT**；
    旧 POST 保留为兼容别名（响应带 Deprecation 头）——存量客户端数量超过 3 处
    （dsh 客户端 + 构建产物 + UI + 适配器测试），按纪律不摔碎。

    Body：``new_name``（必填）。旧名不存在 → 404；新名已占用 → 409；
    新名过不了门禁 → 400 带违规清单。需 skills.source_dirs 指向 git 技能仓。
    """
    from sgme.skills import store as skills_store

    if request.method != "PUT":
        mark_deprecated(response, "POST is deprecated; use PUT /v1/admin/skills/{name}/rename")

    _raise_if_frozen(request)
    dirs = _source_dirs(request)
    if not dirs:
        raise api_error("ERR_INVALID_ARGS",
                        "改名需要 skills.source_dirs 指向 git 技能仓（墓碑制依赖 git 历史）")
    new_name = str((body or {}).get("new_name") or "").strip()
    if not new_name:
        raise api_error("ERR_INVALID_ARGS", "缺少 new_name")
    try:
        result = skills_store.rename_skill(name, new_name, dirs,
                                           registry_path=_registry_path(request),
                                           cfg=request.app.state.cfg or {})
    except skills_store.StoreError as e:
        raise api_error("ERR_INTERNAL", f"技能改名失败: {e.message}") from e
    if not result.get("ok"):
        details = {"violations": result.get("violations", [])}
        if result.get("code") == "skill_frozen":
            raise api_error("ERR_SKILL_FROZEN", skills_store.FROZEN_MESSAGE)
        if result.get("code") == "not_found":
            raise api_error("ERR_NOT_FOUND", f"旧名不存在: {name}", details)
        if result.get("code") == "conflict":
            raise api_error("ERR_NAME_CONFLICT", f"新名已被占用或非法: {new_name}", details)
        raise api_error("ERR_LINT_FAILED", "新名未通过准入门禁",
                        {"violations": result.get("violations", [])})
    _reindex_skills_db(request)
    _record_skill_audit(
        request, name, "rename",
        before={"name": name},
        after={"name": name, "new_name": new_name,
               **{k: v for k, v in result.items() if k != "ok"}},
    )
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


# ---------- D21-39 / T-521：五态推进 + 证据查询（管理面） ----------
#
# 五态状态机与判据早就在（data/skill_status.py + operations/skills.advance_skill_status），
# 但一直没有入口：record_skill_outcome 零调用者、advance 无 HTTP/MCP 调用方。T-521 补齐。


@router.get("/v1/admin/skills/{name}/evidence", operation_id="skill_evidence")
def skill_evidence(name: str, request: Request, _: str = Depends(require_admin_key)):
    """当前正文版本的 verified 证据（只读）。

    判据：同一 ``raw_sha256`` 正文版本下 ≥3 个**不同任务**成功（``evidence_ref``
    去重）且无失败反例。正文覆盖后 sha 变 → 计数清零重计。
    """
    from sgme.operations.skills import evaluate_verified

    skills_conn = getattr(request.app.state, "skills_conn", None)
    usage_conn = getattr(request.app.state, "mem_conn", None)
    if skills_conn is None or usage_conn is None:
        raise api_error("ERR_INTERNAL", "skills.db / memory.db 未就绪")
    return run_operation(evaluate_verified, skills_conn, usage_conn, name)


@router.post("/v1/admin/skills/{name}/status", operation_id="skill_set_status")
def skill_set_status(
    name: str,
    request: Request,
    body: dict | None = None,
    _: str = Depends(require_admin_key),
):
    """推进技能五态（唯一状态写入口）。

    body：``{"target": "candidate|verified|approved|rejected|deprecated|active|tombstone",
    "reviewer": "?"}``。

    - ``candidate → verified`` 必须过证据判据（≥3 个不同任务成功、无失败反例）——
      verified 不是口头授予的；
    - ``verified → approved`` 是人审动作，``reviewer`` 只留痕；
    - 回执带 ``evidence_after``（推进后的证据快照，人审看「凭什么」）。
    """
    from sgme.operations.skills import advance_skill_status, evaluate_verified

    b = body or {}
    target = str(b.get("target") or "").strip().lower()
    if not target:
        raise api_error("ERR_INVALID_ARGS", "target 必填（目标状态）")
    reviewer = str(b.get("reviewer") or "").strip()[:80] or None
    skills_conn = getattr(request.app.state, "skills_conn", None)
    usage_conn = getattr(request.app.state, "mem_conn", None)
    if skills_conn is None:
        raise api_error("ERR_INTERNAL", "skills.db 未就绪")
    data = run_operation(
        advance_skill_status, skills_conn, usage_conn, name, target,
        reviewer=reviewer,
    )
    if usage_conn is not None:
        ev = evaluate_verified(skills_conn, usage_conn, name)
        if ev.ok and ev.data:
            data["evidence_after"] = ev.data
    _record_skill_audit(request, name, "status", before=None, after=data)
    return data
