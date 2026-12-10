"""data/project_card_dao.py：项目卡 DAO（D-100 / T-516 C0，2026-12-10）。

2.1 收缩后 `project` scope 的内容**不再进记忆池**，改由「一项目一卡」收束。
与 `memory_cards`（用户卡，固定 7 张枚举）**刻意不同表**：项目数量动态，混用会
污染「用户卡」语义与注入；一项目一卡（`project_id` 主键），卡数 = 项目数。

口径（2026-12-10 审查 C1–C4 定稿，施工时不得改）
--------------------------------------------------
1. **覆盖与追加是两个函数**：`set_slot`（整槽覆盖）／`append_item`（追加一条）。
   **不按入参类型猜调用方意图**——想追加却传列表会静默变成整表覆盖，人工数据最易踩。
   C2 提炼 patch（`{project_id, slot_key, value, reason}`）的 value 恒为字符串，
   管线只走 `append_item`；C1 人工/WebUI 编辑只走 `set_slot`。
2. **淘汰口径**：多值槽追加路径的数组顺序 = 写入先后，溢出淘汰 `list[0]`；
   覆盖路径顺序以调用方给的为准，超条数保留末尾 N 条（被淘汰逐条记 `evicted`）；
   单值槽（goal / next）只有覆盖、无淘汰。若将来需要「按真实时间淘汰」，
   从 `project_card_history.changed_at` 重放即可，**无需改表结构**。
3. **project_id 归一**：写入口按 `operations/project.py::_normalize_project_id`
   同口径处理（去空白 + 转大写 + 非法字符拒绝）。本模块**不 import operations**
   （依赖方向 `operations → data`），故规则在此处保留一份私有副本；口径变更必须
   两处同改（本函数 docstring 与 operations 侧都写了这条约定）。
4. **未知 project_id → `ProjectNotFoundError`**（不自动建 `project_meta` 行：
   项目注册是用户主动动作）。`anomaly_warn` 记账**不在本层**——C2 接线批由
   operations / pipeline 捕获该异常后记 `anomaly_warn` + 计入 `action_counts`，
   **不得静默丢弃**；DAO 只保证异常类型与 `project_id` 字段齐备。
5. **幂等**：归一化后值完全相同（单值相等 / 多值数组相等 / 追加项已在数组中）
   → 不写库、不 bump `version`、不记 history，返回 `changed=False`。

分层（同项目约定）：data 是唯一数据库操作层，operations / server 只调本模块，
**不拼 SQL**。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

from sgme.data.db import (
    PROJECT_CARD_MAX_CHARS,
    PROJECT_CARD_SCHEMA,
    PROJECT_SLOT_MAX_CHARS,
)

logger = logging.getLogger("sgme.data.project_card")

# 与 operations/project.py 的 PROJECT_ID_RE / PROJECT_ID_MAX_LEN 同口径（不 import 上层）。
PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
PROJECT_ID_MAX_LEN = 64

# slot 集合（从唯一真源取，杜绝两处漂移）
SLOT_KEYS: tuple[str, ...] = tuple(PROJECT_CARD_SCHEMA["slots"])


class ProjectCardLimitError(ValueError):
    """超出硬上限（单条 / 单槽 / 单卡字数）——调用方转 ERR_INVALID_ARGS 并记告警。"""


class ProjectNotFoundError(LookupError):
    """`project_meta` 中不存在该 project_id。

    C2 接线批必须捕获本异常并记 `anomaly_warn` + 计数（不得静默丢弃 patch）。
    """

    def __init__(self, project_id: str) -> None:
        self.project_id = project_id
        super().__init__(f"项目不存在: {project_id}（先在 project_meta 登记再写项目卡）")


def _now_iso() -> str:
    """UTC ISO 8601 时间戳（与 db.py / 其余 DAO 同格式）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_project_id(raw: Any) -> str:
    """校验并归一化 project_id（**去空白 + 转大写**）。

    与 `operations/project.py::_normalize_project_id` 同口径——全系统约定
    （2026-09-20 用户定）：project_id 是项目池主键，大小写不同会造成同一项目
    两条登记与过滤漏召；`project_cards.project_id` 是大小写敏感的 PRIMARY KEY，
    写入口不归一会写出两张卡（静默数据分裂）。

    Raises:
        ValueError: 缺失 / 非字符串 / 超长 / 含非法字符。
    """
    if raw is None or not isinstance(raw, str) or not raw.strip():
        raise ValueError("project_id 必填（项目名，纯英文）")
    value = raw.strip().upper()
    if len(value) > PROJECT_ID_MAX_LEN:
        raise ValueError(f"project_id 过长（最长 {PROJECT_ID_MAX_LEN} 字符）: {len(value)}")
    if not PROJECT_ID_RE.match(value):
        raise ValueError(
            f"project_id 非法: {value}（仅允许英文字母 / 数字 / 下划线 / 连字符）"
        )
    return value


def _fetch_one(conn: sqlite3.Connection, sql: str, params: tuple) -> dict | None:
    cur = conn.execute(sql, params)
    row = cur.fetchone()
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        return dict(row)
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row))


def _fetch_all(conn: sqlite3.Connection, sql: str, params: tuple) -> list[dict]:
    cur = conn.execute(sql, params)
    rows = cur.fetchall()
    if not rows:
        return []
    if isinstance(rows[0], sqlite3.Row):
        return [dict(r) for r in rows]
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in rows]


def _decode(row: dict | None) -> dict | None:
    """`slots` JSON 容错解析（坏值按空卡处理，不炸读路径）。"""
    if row is None:
        return None
    try:
        row["slots"] = json.loads(row.get("slots") or "{}")
    except (json.JSONDecodeError, TypeError):
        logger.warning("project_cards.slots 解析失败（project=%s），按空卡处理", row.get("project_id"))
        row["slots"] = {}
    return row


def _card_chars(slots: dict) -> int:
    """卡总字数（与用户卡同口径：只计值，不计槽名与 JSON 开销）。"""
    total = 0
    for v in slots.values():
        if isinstance(v, list):
            total += sum(len(str(x)) for x in v)
        else:
            total += len(str(v))
    return total


def _project_exists(conn: sqlite3.Connection, project_id: str) -> bool:
    """`project_meta` 是否存在该行（表缺失时保守判不存在）。"""
    try:
        cur = conn.execute(
            "SELECT 1 FROM project_meta WHERE project_id=? LIMIT 1", (project_id,)
        )
    except sqlite3.OperationalError:  # pragma: no cover - 表必建，防御性兜底
        return False
    return cur.fetchone() is not None


def _require_project(conn: sqlite3.Connection, project_id: str) -> str:
    """归一化 + 存在性校验，返回归一后的 project_id。"""
    pid = _normalize_project_id(project_id)
    if not _project_exists(conn, pid):
        raise ProjectNotFoundError(pid)
    return pid


def _slot_spec(slot_key: str) -> tuple[bool, int, int]:
    """返回 `(multi, max_items, slot_max)`；未知槽位抛 ValueError。"""
    if slot_key not in SLOT_KEYS:
        raise ValueError(f"未知槽位: {slot_key}（允许: {' / '.join(SLOT_KEYS)}）")
    multi = slot_key in PROJECT_CARD_SCHEMA["multi"]
    max_items = int(PROJECT_CARD_SCHEMA["max_items"].get(slot_key, 1))
    slot_max = int(
        PROJECT_CARD_SCHEMA["slot_max"].get(slot_key) or PROJECT_SLOT_MAX_CHARS
    )
    return multi, max_items, slot_max


# ---------- 读 ----------

def get_card(conn: sqlite3.Connection, project_id: Any) -> dict | None:
    """单卡；未建卡返回 None（**不是**空卡——空卡由 `ensure_card` 显式建）。

    `project_id` 会归一化（小写 `demo` 与 `DEMO` 视为同一项目）。
    """
    pid = _normalize_project_id(project_id)
    return _decode(_fetch_one(conn, "SELECT * FROM project_cards WHERE project_id=?", (pid,)))


def list_history(
    conn: sqlite3.Connection,
    project_id: Any = None,
    limit: int = 50,
) -> list[dict]:
    """修改历史（最新在前）；`project_id` 省略 = 全部项目。"""
    if project_id is not None:
        pid = _normalize_project_id(project_id)
        return _fetch_all(
            conn,
            "SELECT * FROM project_card_history WHERE project_id=? ORDER BY id DESC LIMIT ?",
            (pid, int(limit)),
        )
    return _fetch_all(
        conn,
        "SELECT * FROM project_card_history ORDER BY id DESC LIMIT ?",
        (int(limit),),
    )


# ---------- 写 ----------

def ensure_card(
    conn: sqlite3.Connection,
    project_id: Any,
    *,
    changed_by: str = "agent",
    now: str | None = None,
) -> dict:
    """建空卡（幂等）：已存在则原样返回，不 bump version、不记 history。

    设计稿 §三：立项时在 `project_meta` 建行、同时建空卡（C1 的 `project_register`
    同批调用本函数）。卡可缺——缺就是不填，不猜不补。

    Raises:
        ProjectNotFoundError: project_meta 未登记该项目。
        ValueError: project_id 非法。
    """
    pid = _require_project(conn, project_id)
    row = get_card(conn, pid)
    if row is not None:
        return {**row, "created": False}

    ts = now or _now_iso()
    conn.execute(
        """
        INSERT INTO project_cards (project_id, slots, updated_at, updated_by, version)
        VALUES (?,?,?,?,?)
        """,
        (pid, "{}", ts, changed_by, 1),
    )
    conn.commit()
    created = get_card(conn, pid) or {}
    return {**created, "created": True}


def _render(value: Any) -> str | None:
    """history 落库文本：多值渲染 JSON，单值原样。"""
    if value is None:
        return None
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _write(  # noqa: PLR0913 - 内部函数，参数即写入契约
    conn: sqlite3.Connection,
    *,
    pid: str,
    slot_key: str,
    slots: dict,
    version: int,
    old_text: str | None,
    new_text: str | None,
    evicted: list[str],
    evicted_new_text: str | None,
    changed_by: str,
    reason: str | None,
    now: str,
) -> None:
    """单事务落库：卡行 upsert + 主 history + 逐条 evicted history。"""
    conn.execute(
        """
        INSERT INTO project_cards (project_id, slots, updated_at, updated_by, version)
        VALUES (?,?,?,?,?)
        ON CONFLICT(project_id) DO UPDATE SET
          slots=excluded.slots, updated_at=excluded.updated_at,
          updated_by=excluded.updated_by, version=excluded.version
        """,
        (pid, json.dumps(slots, ensure_ascii=False), now, changed_by, version),
    )
    conn.execute(
        """
        INSERT INTO project_card_history
          (project_id, slot_key, old_value, new_value, changed_at, changed_by, reason)
        VALUES (?,?,?,?,?,?,?)
        """,
        (pid, slot_key, old_text, new_text, now, changed_by, reason),
    )
    for item in evicted:
        conn.execute(
            """
            INSERT INTO project_card_history
              (project_id, slot_key, old_value, new_value, changed_at, changed_by, reason)
            VALUES (?,?,?,?,?,?,?)
            """,
            (pid, slot_key, item, evicted_new_text, now, changed_by, "evicted"),
        )
    conn.commit()


def _check_total(project_id: str, slots: dict) -> None:
    total = _card_chars(slots)
    if total > PROJECT_CARD_MAX_CHARS:
        raise ProjectCardLimitError(
            f"项目卡 {project_id} 超上限（{total}/{PROJECT_CARD_MAX_CHARS} 字），请精简其他槽位"
        )


def _noop(conn: sqlite3.Connection, pid: str, slot_key: str) -> dict:
    """幂等命中时的返回（读当前卡，changed=False）。"""
    row = get_card(conn, pid) or {}
    return {
        "project_id": pid,
        "slot_key": slot_key,
        "value": row.get("slots", {}).get(slot_key),
        "version": int(row.get("version") or 0),
        "updated_at": row.get("updated_at"),
        "changed": False,
        "evicted": [],
    }


def set_slot(  # noqa: PLR0913 - 写入契约需要 reason/changed_by/now
    conn: sqlite3.Connection,
    project_id: Any,
    slot_key: str,
    value: Any = None,
    *,
    changed_by: str = "user",
    reason: str | None = None,
    now: str | None = None,
) -> dict:
    """**整槽覆盖**：`value` 视为该槽的完整新值。

    - 单值槽（goal / next）：字符串；传列表 → ValueError。
    - 多值槽：字符串 = 单元素数组（**覆盖，不是追加**，与用户卡同语义）；
      列表 = 整表替换，超 `max_items` 保留末尾 N 条，被淘汰逐条记 `evicted`。
    - `None` / 空串 / 空列表 = 清空该槽（history 记旧值）。

    Raises:
        ValueError: project_id / slot_key 非法、值类型不符。
        ProjectNotFoundError: project_meta 未登记该项目。
        ProjectCardLimitError: 单条或单卡字数超限（**不落库、不记 history**）。
    """
    pid = _require_project(conn, project_id)
    multi, max_items, slot_max = _slot_spec(slot_key)

    if multi:
        if value is None:
            norm: list[str] = []
        elif isinstance(value, str):
            norm = [value.strip()] if value.strip() else []
        elif isinstance(value, (list, tuple)):
            norm = [str(x).strip() for x in value if str(x).strip()]
        else:
            raise ValueError(f"{pid}.{slot_key} 需要字符串或字符串数组")
        for item in norm:
            if len(item) > slot_max:
                raise ProjectCardLimitError(
                    f"{pid}.{slot_key} 单条超上限（{len(item)}/{slot_max} 字）: {item[:20]}…"
                )
        evicted: list[str] = []
        if len(norm) > max_items:
            evicted = norm[: len(norm) - max_items]
            norm = norm[len(norm) - max_items:]
        new_value: Any = norm
    else:
        if isinstance(value, (list, tuple)):
            raise ValueError(f"{pid}.{slot_key} 是单值槽，不接受数组")
        norm_s: str = "" if value is None else str(value).strip()
        if len(norm_s) > slot_max:
            raise ProjectCardLimitError(
                f"{pid}.{slot_key} 超上限（{len(norm_s)}/{slot_max} 字）"
            )
        evicted = []
        new_value = norm_s

    row = get_card(conn, pid)
    if row is None:
        # 未建卡时自愈建空卡（不写 history——建空卡本身不是「修改」）
        row = ensure_card(conn, pid, changed_by=changed_by, now=now)

    slots: dict = dict(row.get("slots") or {})
    old_value = slots.get(slot_key)
    if old_value == new_value or (old_value is None and new_value in ("", [])):
        return _noop(conn, pid, slot_key)

    if new_value in ("", []):
        slots.pop(slot_key, None)
        rendered: Any = new_value
    else:
        slots[slot_key] = new_value
        rendered = new_value

    _check_total(pid, slots)

    ts = now or _now_iso()
    version = int(row.get("version") or 0) + 1
    _write(
        conn,
        pid=pid,
        slot_key=slot_key,
        slots=slots,
        version=version,
        old_text=_render(old_value),
        new_text=_render(rendered),
        evicted=evicted,
        evicted_new_text=None,   # 覆盖路径：淘汰与被淘汰条无一一对应
        changed_by=changed_by,
        reason=reason,
        now=ts,
    )
    logger.info(
        "项目卡槽位覆盖: %s.%s（by=%s, version=%d, evicted=%d）",
        pid, slot_key, changed_by, version, len(evicted),
    )
    return {
        "project_id": pid,
        "slot_key": slot_key,
        "value": new_value,
        "version": version,
        "updated_at": ts,
        "changed": True,
        "evicted": evicted,
    }


def append_item(  # noqa: PLR0913 - 写入契约需要 reason/changed_by/now
    conn: sqlite3.Connection,
    project_id: Any,
    slot_key: str,
    value: Any,
    *,
    changed_by: str = "agent",
    reason: str | None = None,
    now: str | None = None,
) -> dict:
    """**追加一条**到多值槽（C2 提炼 patch 的唯一入口）。

    - 多值槽：追加到末尾；已存在则幂等跳过（`changed=False`）；超 `max_items`
      淘汰 `list[0]`（数组顺序 = 写入先后），淘汰条记 `reason='evicted'`，
      该行 `old_value` = 被淘汰条、`new_value` = 本次追加条。
    - 单值槽（goal / next）：退化为覆盖（没有「追加」语义）。
    - 空串 / None：幂等无变化。

    Raises:
        同上 `set_slot`。
    """
    pid = _require_project(conn, project_id)
    multi, max_items, slot_max = _slot_spec(slot_key)

    if not multi:
        return set_slot(
            conn, pid, slot_key, value, changed_by=changed_by, reason=reason, now=now
        )

    if value is None or not isinstance(value, str):
        raise ValueError(f"{pid}.{slot_key} 追加需要字符串: {type(value).__name__}")
    item = value.strip()
    if not item:
        return _noop(conn, pid, slot_key)
    if len(item) > slot_max:
        raise ProjectCardLimitError(
            f"{pid}.{slot_key} 单条超上限（{len(item)}/{slot_max} 字）: {item[:20]}…"
        )

    row = get_card(conn, pid)
    if row is None:
        row = ensure_card(conn, pid, changed_by=changed_by, now=now)

    slots: dict = dict(row.get("slots") or {})
    current = slots.get(slot_key)
    cur_list: list[str] = list(current) if isinstance(current, list) else ([] if not current else [str(current)])

    if item in cur_list:
        return _noop(conn, pid, slot_key)

    new_list = cur_list + [item]
    evicted: list[str] = []
    if len(new_list) > max_items:
        evicted = new_list[: len(new_list) - max_items]
        new_list = new_list[len(new_list) - max_items:]
    slots[slot_key] = new_list

    _check_total(pid, slots)

    ts = now or _now_iso()
    version = int(row.get("version") or 0) + 1
    _write(
        conn,
        pid=pid,
        slot_key=slot_key,
        slots=slots,
        version=version,
        old_text=_render(current),
        new_text=_render(new_list),
        evicted=evicted,
        evicted_new_text=item,   # 追加路径：淘汰条与新写入条一一对应
        changed_by=changed_by,
        reason=reason,
        now=ts,
    )
    logger.info(
        "项目卡槽位追加: %s.%s（by=%s, version=%d, evicted=%d）",
        pid, slot_key, changed_by, version, len(evicted),
    )
    return {
        "project_id": pid,
        "slot_key": slot_key,
        "value": new_list,
        "version": version,
        "updated_at": ts,
        "changed": True,
        "evicted": evicted,
    }


def schema() -> dict:
    """槽位定义（供 C1 的端点 / MCP 工具与 WebUI 知道能写什么、能写多长）。"""
    return {
        "slots": list(SLOT_KEYS),
        "labels": dict(PROJECT_CARD_SCHEMA["labels"]),
        "multi": list(PROJECT_CARD_SCHEMA["multi"]),
        "max_items": dict(PROJECT_CARD_SCHEMA["max_items"]),
        "limits": {
            "card_max_chars": PROJECT_CARD_MAX_CHARS,
            "slot_max_chars": PROJECT_SLOT_MAX_CHARS,
            "slot_max": dict(PROJECT_CARD_SCHEMA["slot_max"]),
        },
    }
