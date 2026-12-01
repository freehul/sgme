"""sgme/engine/i1_gen.py：I1 常驻摘要生成（2.1 注入分层 I1/I2/I3，方案 V2.2 §7.1-7.2）。

职责边界（G-P2 / WP5a）：

- **零 LLM**：本模块不 import 任何 llm 模块、不创建 client、不发网络请求——
  I1 是「每轮都在」的常驻段，必须零成本、零延迟、可缓存（D-21-24）。
- **零配置依赖**：engine 层不读 cfg——行截断上限（``max_chars_per_line``）与
  角色目录（``roles_dir``）全部由调用方（operations/inject.py）参数化传入。
- **内容口径**（§7.1）：``scope='user'``（存量 NULL 按 user 对待，同 route/
  subject 的存量兼容口径）的核心身份块——identity / values / goals 三类维度
  各取 top-1 短句，外加角色基线一句（role_id 非空且角色卡可读时；取不到省略
  该行，N-7）。
- **缓存**（G-P2）：模块级 LRU dict，键 ``(role_id, max(updated_at of used rows))``——
  换 role_id 必失效、任一身份行更新（updated_at 变）必失效；上限 32 项，
  LRU 淘汰。命中时只跑一次轻量 ``MAX(updated_at)`` 聚合查询拿键，
  不重查/不重拼内容。
- **route 过滤**（§7.3 C-4）：只取「用户自己的记忆」——
  ``route_effective(route) == 'memory'``（SQL 侧等价谓词
  ``route IS NULL OR route IN ('memory', '')``；未知值两侧都按排除处理，
  2.0 别名 skill_candidate / wiki_candidate 一并排除）。

缓存键刻意**不含**角色卡内容本身（方案冻结的键形状）；角色卡编辑后 I1 基线行
在下一次任一身份行 updated_at 变化前不会刷新——已知限制，汇报在案。
"""

from __future__ import annotations

import logging
import sqlite3
from collections import OrderedDict
from pathlib import Path
from typing import Any

logger = logging.getLogger("sgme.engine.i1_gen")

# 每行默认截断上限（§7.1：规则化截断，零 LLM；调用方可经 cfg
# memory.inject.i1_max_chars_per_line 覆盖，缺省 40 字符）
DEFAULT_MAX_CHARS_PER_LINE: int = 40

# LRU 缓存上限（G-P2：32 项防无限膨胀）
CACHE_MAX_ITEMS: int = 32

# I1 身份三维度（§7.1：identity/values/goals 各取 top-1）
I1_DIMENSIONS: tuple[str, ...] = ("identity", "values", "goals")

# 维度 → 中文标签（展示用常量，非配置）
I1_DIMENSION_LABELS: dict[str, str] = {
    "identity": "身份",
    "values": "价值观",
    "goals": "目标",
}

# 基线行前缀（调用方/测试据此识别角色基线行）
ROLE_LINE_PREFIX = "角色基线："

# 模块级 LRU 缓存（测试经 monkeypatch 本属性实现隔离）
_I1_CACHE: "OrderedDict[tuple[Any, ...], dict[str, Any]]" = OrderedDict()


def _truncate(text: str, max_chars: int) -> str:
    """规则化截断：超长截到 max_chars（零 LLM，不造句）。"""
    if max_chars <= 0:
        return ""
    return text if len(text) <= max_chars else text[:max_chars]


def _route_sql_predicate() -> str:
    """route 过滤的 SQL 谓词（与 route_effective == 'memory' 等价，见模块 docstring）。"""
    return "(route IS NULL OR route IN ('memory', ''))"


def _cache_stamp(mem_conn: sqlite3.Connection, agent_id: str | None = None) -> str | None:
    """缓存键的时间戳成分：used rows 的 max(updated_at)（轻量聚合查询）。

    T-460：``agent_id`` 提供时只统计该 agent 可见行（NULL 无主 / 'default'
    共享 / 同 agent），避免其他 agent 的行更新导致无谓失效。

    Returns:
        max(updated_at) 字符串（无行时空串）；查询失败（极老库缺列等）→
        None，本轮跳过缓存（不缓存也不命中，宁缺勿错）。
    """
    try:
        ph = ", ".join("?" * len(I1_DIMENSIONS))
        scope_sql = ""
        params: list[Any] = list(I1_DIMENSIONS)
        if agent_id is not None:
            from sgme.data.search import agent_scope_sql

            scope_sql = " AND " + agent_scope_sql("agent_tag")
            # SQL 里 scope 谓词在 IN 子查询之前 → agent_id 参数必须排最前
            params = [agent_id, *I1_DIMENSIONS]
        row = mem_conn.execute(
            f"""
            SELECT MAX(updated_at) AS stamp
            FROM memories
            WHERE status = 'active'
              AND (lifecycle IS NULL OR lifecycle = 'active')
              AND COALESCE(needs_review, 0) = 0
              AND COALESCE(scope, 'user') = 'user'
              AND {_route_sql_predicate()}{scope_sql}
              AND memory_id IN (
                  SELECT memory_id FROM memory_tags
                  WHERE dimension_id IN ({ph})
              )
            """,
            params,
        ).fetchone()
    except sqlite3.Error as e:
        logger.warning("I1 缓存时间戳查询失败（本轮跳过缓存）: %s", e)
        return None
    return (row["stamp"] if row else None) or ""


def _fetch_core_rows(
    mem_conn: sqlite3.Connection, agent_id: str | None = None
) -> list[dict[str, Any]]:
    """identity/values/goals 各取 top-1（测试经 monkeypatch 本函数计数缓存命中）。

    top-1 口径：priority DESC, updated_at DESC（静态维度既有默认排序，
    与 profile.inject.query_section 一致）。三维度独立查询——各维度必有一个
    代表行，不被其他维度的高优先级行挤占。

    T-460：``agent_id`` 必须在 SQL 内过滤（而非取 top-1 后过滤）——否则其他
    agent 的高优行会挤掉本人行，导致该维度在 I1 中缺失。
    """
    rows: list[dict[str, Any]] = []
    for dim in I1_DIMENSIONS:
        try:
            params: list[Any] = []
            scope_sql = ""
            if agent_id is not None:
                from sgme.data.search import agent_scope_sql

                scope_sql = " AND " + agent_scope_sql("agent_tag")
                params.append(agent_id)
            params.append(dim)
            row = mem_conn.execute(
                f"""
                SELECT memory_id, content, priority, updated_at
                FROM memories
                WHERE status = 'active'
                  AND (lifecycle IS NULL OR lifecycle = 'active')
                  AND COALESCE(needs_review, 0) = 0
                  AND COALESCE(scope, 'user') = 'user'
                  AND {_route_sql_predicate()}{scope_sql}
                  AND memory_id IN (
                      SELECT memory_id FROM memory_tags WHERE dimension_id = ?
                  )
                ORDER BY priority DESC, updated_at DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
        except sqlite3.Error as e:
            logger.warning("I1 身份行查询失败（dimension=%s，该维度省略）: %s", dim, e)
            row = None
        if row is None:
            continue
        content = str(row["content"] or "").strip()
        if content:
            rows.append({
                "dimension": dim,
                "content": content,
                "updated_at": row["updated_at"],
            })
    return rows


def _role_baseline_line(
    role_id: str | None,
    roles_dir: str | Path | None,
    max_chars: int,
) -> str | None:
    """角色基线一句（N-7）：role_id 非空且角色卡可读时返回，否则 None（省略该行）。

    取角色卡 ``data.description`` 的**第一句**（。！？或换行切分）——基线只给
    一句定位，不搬运整份传记（与 care 呈现层「传记不进 prompt」纪律同向）。
    roles_dir 未传 / 卡片缺失 / 解析失败 → None（best-effort，绝不抛）。
    """
    if not role_id or roles_dir is None:
        return None
    try:
        from sgme.care.roles import get_role

        card = get_role(Path(roles_dir), role_id)
    except Exception as e:  # noqa: BLE001——基线行是加分项，失败省略不拖垮 I1
        logger.warning("角色卡读取失败（省略角色基线行）: %s", e)
        return None
    if not card:
        return None
    data = card.get("data") if isinstance(card, dict) else None
    desc = str((data or {}).get("description") or "").strip()
    if not desc:
        return None
    for sep in ("。", "！", "？", "\n"):
        idx = desc.find(sep)
        if idx != -1:
            desc = desc[:idx] if sep == "\n" else desc[: idx + 1]
            break
    desc = desc.strip()
    if not desc:
        return None
    return _truncate(f"{ROLE_LINE_PREFIX}{desc}", max_chars)


def _build_i1(
    mem_conn: sqlite3.Connection,
    *,
    role_id: str | None,
    max_chars: int,
    roles_dir: str | Path | None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """实际拼装 I1 块（只在缓存未命中时执行；此处是内容查询的主要成本）。"""
    lines: list[str] = []
    # 兼容既有测试对 _fetch_core_rows(conn) 的 monkeypatch：agent_id 为
    # None（scope 关）时保持单参调用；scope 开时才传过滤主体。
    rows = _fetch_core_rows(mem_conn) if agent_id is None else _fetch_core_rows(
        mem_conn, agent_id
    )
    for row in rows:
        label = I1_DIMENSION_LABELS.get(row["dimension"], row["dimension"])
        lines.append(_truncate(f"{label}：{row['content']}", max_chars))
    role_line = _role_baseline_line(role_id, roles_dir, max_chars)
    if role_line:
        lines.append(role_line)

    blocks: list[dict[str, Any]] = []
    if lines:  # 空身份不渲染空占位（与 core 记忆卡「空卡不渲染」同款纪律）
        blocks.append({"title": "常驻身份（I1）", "lines": lines})
    # token 估算与项目既有口径一致（中文 1.5 字/token + 每块 8，见 core_cards）
    total_chars = sum(len(line) for b in blocks for line in b["lines"])
    tokens_est = int(total_chars / 1.5) + 8 * len(blocks) if blocks else 0
    return {"blocks": blocks, "cache_key": None, "tokens_est": tokens_est}


def _clone(result: dict[str, Any]) -> dict[str, Any]:
    """返回缓存结果的独立副本（防调用方原地改写污染缓存）。"""
    return {
        "blocks": [
            {"title": b.get("title", ""), "lines": list(b.get("lines") or [])}
            for b in result.get("blocks") or []
        ],
        "cache_key": result.get("cache_key"),
        "tokens_est": int(result.get("tokens_est") or 0),
    }


def generate_i1(
    mem_conn: sqlite3.Connection,
    *,
    role_id: str | None = None,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
    roles_dir: str | Path | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """生成 I1 常驻摘要（零 LLM；带 LRU 缓存）。

    Args:
        mem_conn: memory.db 连接（只读）。
        role_id: 当前角色 id；None 或角色卡不可读 → 省略角色基线行（N-7）。
        max_chars_per_line: 每行截断上限（缺省 40；由调用方从 cfg 传入，
            本模块不读配置）。
        roles_dir: 角色卡目录；None → 不尝试读角色基线（零配置依赖）。
        agent_id: T-460 多 Agent scope 过滤主体（None=不过滤）。缓存键也
            包含该值，防止不同 agent 命中同一份 I1 缓存。

    Returns:
        ``{"blocks": [{"title": str, "lines": [str, ...]}],
        "cache_key": (role_id, agent_id, stamp) | None, "tokens_est": int}``。
        blocks 为空列表 = 无 scope='user' 身份行（空不占位）。

    缓存语义（G-P2）：键 ``(role_id, agent_id, max(updated_at of used rows))``——
    换 role_id / agent_id 必失效；任一身份行 updated_at 变必失效；LRU 上限 32 项。
    """
    stamp = _cache_stamp(mem_conn, agent_id)
    key: tuple[Any, ...] | None = None
    if stamp is not None:
        key = (role_id, agent_id, stamp)
        cached = _I1_CACHE.get(key)
        if cached is not None:
            _I1_CACHE.move_to_end(key)
            return _clone(cached)

    result = _build_i1(
        mem_conn, role_id=role_id, max_chars=max_chars_per_line,
        roles_dir=roles_dir, agent_id=agent_id,
    )
    result["cache_key"] = key
    if key is not None:
        _I1_CACHE[key] = result
        while len(_I1_CACHE) > CACHE_MAX_ITEMS:
            _I1_CACHE.popitem(last=False)
    return _clone(result)
