# -*- coding: utf-8 -*-
"""sgme/data/l1_truncated_dao.py：L1 截断逐条台账（2.1 §6.0-2 / 附录 E-1）。

背景（为什么要逐条，而不是像 2.0 那样只记计数）：

- 2.0 的 ``refine_runs.action_counts['l1_truncated_chunks']`` 只是一个整数，
  「哪条消息被剪、为什么剪、剪掉了多少」全部不可回溯——排障与验收
  （B15 格式合规率 / P2 统一统计 L1 侧异常率）都要逐条账。
- 附录 E-1（DS-S-5 合并口径）：``chunk_time`` 缺失的整块失败**同表记账**
  （``reason='chunk_time_missing'``），与截断账统一，便于 P2 一次统计。

纪律：

- **被动记录，不阻塞主链**：写台账失败只 log warning，绝不让提炼/剪枝失败
  （台账是审计面，不是数据面）。
- 台账只增不改不删（append-only）；清理策略随 raw 冷归档走（G-S1），
  本模块不负责删除。
"""
from __future__ import annotations

import logging
import sqlite3

logger = logging.getLogger("sgme.data.l1_truncated_dao")

# reason 合法取值（与 db.py 表注释保持一致；新增取值要同步表注释）
REASON_MAX_MSG_CHARS = "max_msg_chars"        # 单条超长截断
REASON_TOOL_OUTPUT = "tool_output"            # 工具输出剪枝（drop/截头保留）
REASON_CHUNK_TIME_MISSING = "chunk_time_missing"  # 缺时间锚整块失败（E-1 S-5）

_REASONS = frozenset({
    REASON_MAX_MSG_CHARS,
    REASON_TOOL_OUTPUT,
    REASON_CHUNK_TIME_MISSING,
})


def _now_iso() -> str:
    from sgme.data.memory_dao import _now_iso

    return _now_iso()


def record(
    conn: sqlite3.Connection,
    *,
    reason: str,
    session_key: str | None = None,
    source_ref: str | None = None,
    msg_seq: int | None = None,
    role: str | None = None,
    original_chars: int | None = None,
    kept_chars: int | None = None,
) -> bool:
    """记一条截断/异常账。失败不抛（审计面不阻塞主链），返回是否落库成功。

    Args:
        reason: ``max_msg_chars`` / ``tool_output`` / ``chunk_time_missing``。
        session_key: 会话键（raw_files.session_key），整块失败时也可为空。
        source_ref: 原始捕获引用（file_id / raw 段标识）。
        msg_seq: 块内消息序（对齐 ``[msg#N]`` 头）。
        role: user / assistant / tool / system。
        original_chars / kept_chars: 剪前/剪后字符数（整块失败时可只给 original）。
    """
    if reason not in _REASONS:
        logger.warning("l1_truncated: 未知 reason=%s（原样记账，不拦截）", reason)
    try:
        conn.execute(
            "INSERT INTO l1_truncated"
            " (session_key, source_ref, msg_seq, role, reason, original_chars,"
            "  kept_chars, ts) VALUES (?,?,?,?,?,?,?,?)",
            (session_key, source_ref, msg_seq, role, reason,
             original_chars, kept_chars, _now_iso()),
        )
        conn.commit()
        return True
    except sqlite3.Error:
        logger.warning("l1_truncated: 台账写入失败（不阻塞主链）", exc_info=True)
        return False


def count_by_reason(conn: sqlite3.Connection, session_key: str) -> dict[str, int]:
    """按 reason 分桶计数（体检 / P2 报表用）。"""
    rows = conn.execute(
        "SELECT reason, COUNT(*) AS n FROM l1_truncated"
        " WHERE session_key=? GROUP BY reason",
        (session_key,),
    ).fetchall()
    return {r["reason"]: int(r["n"]) for r in rows}


def count_total(conn: sqlite3.Connection, session_key: str | None = None) -> int:
    """台账总行数（session_key 缺省 = 全库，供管理面/体检）。"""
    if session_key is None:
        return int(conn.execute("SELECT COUNT(*) AS n FROM l1_truncated").fetchone()["n"])
    return int(conn.execute(
        "SELECT COUNT(*) AS n FROM l1_truncated WHERE session_key=?",
        (session_key,),
    ).fetchone()["n"])
