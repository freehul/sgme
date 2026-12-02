"""skill_usage_dao.py：技能消费统计 DAO（T-174，2026-09-19）。

数据流：入口层埋点 → ``record_skill_usage()``（按日聚合 upsert 累加）
→ ``GET /v1/admin/skills/usage`` 查询。

T-477 追加 **per-use 证据台账** ``skill_usage``（同库 memory.db，见
``db.py`` 的 ``SKILL_USAGE_EVENTS_DDL``）：``record_skill_outcome`` 逐次记录
``outcome``（success/failure/unknown）+ ``evidence_ref``（任务标识）+
``raw_sha256``（正文版本锚点）；``verified_evidence`` 按「≥3 个不同任务成功且
无失败反例」计算 verified 判据。与 ``skill_usage_daily`` 正交：日聚合回答
「用了多少次」，台账回答「这次用得对不对」。

与 ``api_usage_daily``（T-163，接口维度）**正交并存**，互不替代：
- api_usage_daily 回答「哪个端点 / MCP 工具被调用多少次」——name 是路由模板
  （``/v1/skills/{name}``），**具体技能名被归一化丢弃**；
- 本表回答「四级披露的哪一层被用、哪个技能被取用、谁在用」——skill 列保留技能名。

设计要点：
- 表 ``skill_usage_daily`` 见 ``db.py`` 的 ``SKILL_USAGE_DDL``；本模块是唯一读写方
- 写入方全静默（调用点 try/except）：统计是旁路，任何失败不得影响主链路
- 行粒度 = (day, layer, skill, caller)：一天一层一技能一调用方一行，upsert 累加；
  空间 O(天 × 层 × 技能 × 调用方)，保留 400 天由 ``prune_skill_usage`` 控制
- caller 取值同 api_usage_daily：agent_id / default / anonymous / unknown
- ``note`` 是「最近一次」诊断摘要（**非聚合**）：只允许四类——检索摘要
  （``q=…;hits=N;top=…``）、物化目标目录**类型**（windows/absolute/relative/…）、
  包下载摘要（``format=tar.gz;files=N``）、单文件读扩展名（``file;.py``）。
  数据卫生：**真实路径不入库**（本机盘符路径、NAS 卷路径均为敏感值）

分层：本模块只做 SQL，不做业务判断（层/技能名提取在 operations 层，
caller 解析在入口层——同 T-163 分工）。
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

#: 技能消费层枚举（真源）：四级披露 search/digest/get/materialize + 跨机包通道 package
#: （T-281：完整包下载与单文件读同层记——见 SGME-Skills管理模块设计 §四级披露）
LAYERS = ("search", "digest", "get", "materialize", "package")

#: note 长度上限（防不可控输入撑大聚合列；调用方已截断，此处再兜一层）
NOTE_MAX = 160


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def record_skill_usage(
    conn: sqlite3.Connection,
    layer: str,
    skill: str,
    caller: str,
    note: str | None = None,
    ip: str | None = None,
    *,
    ts: str | None = None,
) -> None:
    """记录一次技能消费（按 day+layer+skill+caller 聚合累加，幂等 upsert）。

    Args:
        conn: memory.db 连接（调用方持有；本函数自 commit）
        layer: ``search`` / ``digest`` / ``get`` / ``materialize`` / ``package``
        skill: 技能名；无单一技能名的调用（检索）用 ``-``
        caller: 调用方标识（agent_id / default / anonymous / unknown）
        note: 最近一次诊断摘要（可选；None 不覆盖已有值）
        ip: 来源 IP（可选，记录最近一次）
        ts: ISO UTC 时间戳（默认当前；测试可注入）
    """
    ts = ts or _now_iso()
    day = ts[:10]
    note_v = note[:NOTE_MAX] if isinstance(note, str) else None
    conn.execute(
        """
        INSERT INTO skill_usage_daily (day, layer, skill, caller, calls, last_ts, last_ip, note)
        VALUES (?, ?, ?, ?, 1, ?, ?, ?)
        ON CONFLICT(day, layer, skill, caller)
        DO UPDATE SET calls = calls + 1,
                      last_ts = excluded.last_ts,
                      last_ip = COALESCE(excluded.last_ip, skill_usage_daily.last_ip),
                      note = COALESCE(excluded.note, skill_usage_daily.note)
        """,
        (day, layer, skill, caller, ts, ip, note_v),
    )
    conn.commit()


def query_skill_usage(
    conn: sqlite3.Connection,
    days: int = 30,
    layer: str | None = None,
    skill: str | None = None,
    caller: str | None = None,
    limit: int = 200,
) -> list[dict]:
    """查询近 N 天技能消费统计：按 layer × skill × caller 聚合（次数降序）。

    ``note`` 取该组**最近一次**的值（相关子查询按 last_ts 取最新行）——
    它是诊断摘要而非聚合列。
    """
    since = (datetime.now(UTC) - timedelta(days=max(1, days))).date().isoformat()
    sql = """
        WITH agg AS (
            SELECT layer, skill, caller,
                   SUM(calls) AS calls,
                   MAX(last_ts) AS last_ts,
                   MAX(day) AS last_day
            FROM skill_usage_daily
            WHERE day >= ?
    """
    params: list = [since]
    if layer:
        sql += " AND layer = ?"
        params.append(layer)
    if skill:
        sql += " AND skill = ?"
        params.append(skill)
    if caller:
        sql += " AND caller = ?"
        params.append(caller)
    sql += """
            GROUP BY layer, skill, caller
        )
        SELECT agg.layer, agg.skill, agg.caller, agg.calls, agg.last_ts, agg.last_day,
               (SELECT s.note FROM skill_usage_daily s
                 WHERE s.layer = agg.layer AND s.skill = agg.skill AND s.caller = agg.caller
                 ORDER BY s.last_ts DESC LIMIT 1) AS note
        FROM agg
        ORDER BY agg.calls DESC, agg.layer, agg.skill, agg.caller
        LIMIT ?
    """
    params.append(max(1, int(limit)))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def prune_skill_usage(conn: sqlite3.Connection, keep_days: int = 400) -> int:
    """删除超过保留期（默认 400 天，对齐 api_usage_daily）的日行；返回删除行数。"""
    cutoff = (datetime.now(UTC) - timedelta(days=keep_days)).date().isoformat()
    cur = conn.execute("DELETE FROM skill_usage_daily WHERE day < ?", (cutoff,))
    conn.commit()
    return cur.rowcount or 0


# ---------- T-477：per-use 使用证据台账（skill_usage，verified 判据底座） ----------

#: 单次使用结果枚举（真源）：成功 / 失败反例 / 未知（仅留痕，不参与判据）
OUTCOMES: tuple[str, ...] = ("success", "failure", "unknown")

#: verified 判据：≥3 个不同任务（evidence_ref 全等去重）成功，期间无失败反例
VERIFIED_MIN_EVIDENCE = 3

#: note 长度上限（与 skill_usage_daily 同口径）
OUTCOME_NOTE_MAX = 160


def record_skill_outcome(
    conn: sqlite3.Connection,
    skill: str,
    outcome: str,
    evidence_ref: str | None = None,
    *,
    raw_sha256: str | None = None,
    caller: str | None = None,
    note: str | None = None,
    ts: str | None = None,
) -> int:
    """记录一次技能使用结果（per-use 行，append-only）；返回 ``usage_id``。

    Args:
        conn: memory.db 连接（本函数自 commit）。
        skill: 技能名（必填，strip 后非空）。
        outcome: ``success`` / ``failure`` / ``unknown``；非法 → ``ValueError``。
        evidence_ref: 任务/来源稳定标识——verified 判据按它全等去重；None 只留痕。
        raw_sha256: 使用时的正文版本锚点（设计总纲：verified 统计对象 = raw_sha256，
            正文覆盖后 sha 变 → 计数清零重计）。None = 未锚定，不参与判据。
        caller: 调用方标识（agent_id / default / ...）。
        note: 诊断摘要（截断 ``OUTCOME_NOTE_MAX``；**真实路径不入库**）。
        ts: ISO UTC 时间戳（默认当前；测试可注入）。
    """
    name = str(skill or "").strip()
    if not name:
        raise ValueError("skill 不能为空")
    oc = str(outcome or "").strip().lower()
    if oc not in OUTCOMES:
        raise ValueError(f"非法 outcome: {outcome!r}（合法值: {list(OUTCOMES)}）")
    ev = str(evidence_ref).strip() if evidence_ref is not None else None
    sha = str(raw_sha256).strip() if raw_sha256 is not None else None
    note_v = note[:OUTCOME_NOTE_MAX] if isinstance(note, str) else None
    cur = conn.execute(
        """
        INSERT INTO skill_usage
            (skill, raw_sha256, outcome, evidence_ref, caller, note, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (name, sha or None, oc, ev or None, caller, note_v, ts or _now_iso()),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def query_skill_outcomes(
    conn: sqlite3.Connection,
    skill: str | None = None,
    outcome: str | None = None,
    limit: int = 200,
) -> list[dict]:
    """按技能/结果查使用证据（新→旧）。"""
    sql = (
        "SELECT usage_id, skill, raw_sha256, outcome, evidence_ref, caller, note,"
        " created_at FROM skill_usage WHERE 1=1"
    )
    params: list = []
    if skill:
        sql += " AND skill = ?"
        params.append(str(skill).strip())
    if outcome:
        oc = str(outcome).strip().lower()
        if oc not in OUTCOMES:
            raise ValueError(f"非法 outcome: {outcome!r}（合法值: {list(OUTCOMES)}）")
        sql += " AND outcome = ?"
        params.append(oc)
    sql += " ORDER BY created_at DESC, usage_id DESC LIMIT ?"
    params.append(max(1, int(limit)))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def verified_evidence(
    conn: sqlite3.Connection,
    skill: str,
    raw_sha256: str | None = None,
) -> dict:
    """计算某技能（某正文版本）的 verified 证据状态。

    Args:
        conn: memory.db 连接。
        skill: 技能名。
        raw_sha256: 正文版本锚点；None → 统计该技能全部版本（跨版本合并，
            仅供概览；判据必须传当前 ``skills.raw_sha256``）。

    Returns:
        ``{skill, raw_sha256, distinct_evidence, success_count, failure_count,
        required, eligible}``：
        - ``distinct_evidence`` = outcome='success' 且 evidence_ref 非空的
          去重任务数（evidence_ref 全等去重；同任务多次成功只算一次）；
        - ``failure_count`` = outcome='failure' 的行数（任一失败反例即否决）；
        - ``eligible`` = distinct_evidence ≥ 3 且 failure_count == 0。
    """
    name = str(skill or "").strip()
    rows = None
    if raw_sha256 is None:
        rows = conn.execute(
            "SELECT outcome, evidence_ref, raw_sha256 FROM skill_usage WHERE skill = ?",
            (name,),
        ).fetchall()
    else:
        sha = str(raw_sha256).strip()
        rows = conn.execute(
            "SELECT outcome, evidence_ref, raw_sha256 FROM skill_usage"
            " WHERE skill = ? AND raw_sha256 = ?",
            (name, sha),
        ).fetchall()

    evidence: set[str] = set()
    success_count = 0
    failure_count = 0
    for r in rows:
        oc = str(r["outcome"] or "").strip().lower()
        if oc == "success":
            success_count += 1
            ev = str(r["evidence_ref"] or "").strip()
            if ev:
                evidence.add(ev)
        elif oc == "failure":
            failure_count += 1
    distinct = len(evidence)
    return {
        "skill": name,
        "raw_sha256": (str(raw_sha256).strip() if raw_sha256 is not None else None),
        "distinct_evidence": distinct,
        "success_count": success_count,
        "failure_count": failure_count,
        "required": VERIFIED_MIN_EVIDENCE,
        "eligible": distinct >= VERIFIED_MIN_EVIDENCE and failure_count == 0,
    }
