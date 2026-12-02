"""data/scope_guard.py：``scope=agent`` 写侧鉴权（T-474）。

设计总纲 §10.10 权限模型 / §7.2「未设角色时不注入任何角色基线」的**写侧对称面**：

- ``scope=agent`` 的写入必须带 ``owner_role_id``（角色隐私地盘靠它物理隔离）；
- 该 owner 必须等于调用方当前 ``active-role``——**不做猜测性归属**；
  不一致 → 拒绝（HTTP 422 / ``ERR_ROLE_SCOPE``）；
- 批量 / 外部工具（MCP、脚本）走 admin 身份 + 显式 ``owner_role_id``：
  owner 仍必填，但允许与当前 active-role 不同（调用方已用 admin key 声明了归属）；
- 非 agent scope 携带 ``owner_role_id`` = 猜测性归属 → 拒绝（设计总纲 §10.7：
  ``owner_role_id`` 仅在 scope=agent 时非空，其他 scope 必须 null）。

职责边界
--------
本模块是**纯判定层**：不写库、不做协议翻译。落库侧由
``memory_dao.insert_memory(enforce_scope=True)`` 在 INSERT 前调用
``validate_agent_scope_write``；批处理侧（L2 管线）用
``filter_agent_scope_units`` 先筛掉无主单元（不炸整块，丢弃计数）。
``resolve_active_role_id`` 读运行数据 active_role.json（延迟导入，
与 ``engine/route_guard._active_role_or_none`` 同源语义）。
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

logger = logging.getLogger(__name__)

#: 错误码（入口层映射 HTTP 422；server/app.py::ERROR_CODES 注册）
ERR_ROLE_SCOPE = "ERR_ROLE_SCOPE"

#: 拒绝原因（稳定标识，供文案与测试断言——改名等于破坏历史可比性）
REASON_ROLE_REQUIRED = "role_required"  # scope=agent 缺 owner_role_id
REASON_ROLE_MISSING = "role_missing"  # 调用方无 active-role
REASON_ROLE_MISMATCH = "role_mismatch"  # owner != active-role（非 admin）
REASON_OWNER_NOT_ALLOWED = "owner_not_allowed"  # 非 agent scope 携带 owner


class ScopeViolation(ValueError):
    """``scope=agent`` 写侧鉴权失败（HTTP 422 语义）。

    Attributes:
        reason: 稳定原因码（REASON_*），供入口层/测试分流；
        error_code: ``ERR_ROLE_SCOPE``（入口层映射 422）；
        http_status: 固定 422（设计总纲 §10.10 写侧规则）。
    """

    error_code: str = ERR_ROLE_SCOPE
    http_status: int = 422

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason


def _norm(value: Any) -> str | None:
    """空串/空白/None 一律归 None（避免 ``"  "`` 被当成合法角色 id）。"""
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def resolve_active_role_id(data_dir: Any = None) -> str | None:
    """读当前 active_role 运行数据；读失败按「无角色」处理（不抛）。

    与 ``engine/route_guard._active_role_or_none`` 同源（``care.roles``），
    延迟导入避免 data → care 的加载期循环。
    """
    try:
        from sgme import config as sgme_config
        from sgme.care.roles import get_active_role

        return _norm(get_active_role(data_dir or sgme_config.DATA_DIR))
    except Exception as e:  # noqa: BLE001——角色读取失败按无角色，绝不拖垮写链路
        logger.warning("active_role 解析失败（按无角色处理）: %s", e)
        return None


def validate_agent_scope_write(
    extra: dict | None,
    *,
    active_role: str | None,
    is_admin: bool = False,
) -> None:
    """校验一条待写入记忆的作用域归属；违规抛 ``ScopeViolation``。

    Args:
        extra: 待落库的 2.0/2.1 元数据字典（读 ``scope`` / ``owner_role_id``）。
        active_role: 调用方当前角色 id；None = 无 active-role。
        is_admin: 调用方是否为 admin 身份（批量 / 外部工具）。admin 可写任意
            显式 owner（仍必填），非 admin 必须与 active-role 一致。

    Raises:
        ScopeViolation: 缺 owner / 无 active-role / owner 与 active-role 不一致 /
            非 agent scope 携带 owner。
    """
    data = extra or {}
    scope = _norm(data.get("scope"))
    owner = _norm(data.get("owner_role_id"))
    scope_l = (scope or "").lower()

    if scope_l != "agent":
        if owner is not None:
            raise ScopeViolation(
                f"owner_role_id 仅 scope=agent 允许（当前 scope={scope or 'none'}）；"
                "其他作用域必须为 null，写侧不做猜测性归属",
                reason=REASON_OWNER_NOT_ALLOWED,
            )
        return

    if owner is None:
        raise ScopeViolation(
            "scope=agent 时 owner_role_id 必填（角色作用域必须显式声明归属）",
            reason=REASON_ROLE_REQUIRED,
        )
    if is_admin:
        return  # admin + 显式 owner：批量/外部工具通道
    active = _norm(active_role)
    if active is None:
        raise ScopeViolation(
            "scope=agent 写入需要 active-role（当前未设角色，role_missing）；"
            "先 role_active_set 再写，批量写入请用 admin key + 显式 owner_role_id",
            reason=REASON_ROLE_MISSING,
        )
    if owner != active:
        raise ScopeViolation(
            f"scope=agent 的 owner_role_id（{owner}）与当前 active-role（{active}）不一致；"
            "不允许代其他角色写流水",
            reason=REASON_ROLE_MISMATCH,
        )


def agent_scope_allowed(
    extra: dict | None,
    *,
    active_role: str | None,
    is_admin: bool = False,
) -> tuple[bool, str | None]:
    """``validate_agent_scope_write`` 的非抛出版本：返回 ``(ok, reason)``。"""
    try:
        validate_agent_scope_write(extra, active_role=active_role, is_admin=is_admin)
        return True, None
    except ScopeViolation as e:
        return False, e.reason


def filter_agent_scope_units(
    units: Iterable[dict],
    *,
    active_role: str | None,
    is_admin: bool = False,
) -> tuple[list[dict], list[dict]]:
    """批处理写前筛：返回 ``(kept, dropped)``。

    与抛异常版本同口径；drop 的单元附 ``_scope_violation``（原因码）供调用方
    记账/日志。用于 L2 管线——一个无主 agent 单元不该让整块提炼失败
    （401 语义的 API 拒绝 ≠ 批处理作业的处置方式：批处理丢弃 + 计数，
    见设计总纲 §10.10「不许静默降级」→ 计数即不静默）。
    """
    kept: list[dict] = []
    dropped: list[dict] = []
    for unit in units or []:
        ok, reason = agent_scope_allowed(
            unit, active_role=active_role, is_admin=is_admin
        )
        if ok:
            kept.append(unit)
        else:
            if isinstance(unit, dict):
                unit["_scope_violation"] = reason
            dropped.append(unit)
    return kept, dropped
