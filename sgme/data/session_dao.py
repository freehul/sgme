"""storage/session_dao.py：session.db 的 DAO（raw_files 会话原文索引）。

v0.7 三库拆分：本模块的 8 个函数由 `storage/wiki_dao.py` 原样迁入，
**函数名、签名、函数体一行不改**，只改所在文件与传入连接（wiki_conn → session_conn）。

raw_files 是原始层索引：file_id → path/session/agent/时间/提炼游标。

⚠️ 命名陷阱（勿踩）：本模块的 `update_refine_cursor()` 操作的是
`raw_files.last_refined_seq` 字段（按文件记录已提炼到的消息序号），
与 v0.7 新增的 `refine_cursor(namespace, date_label)` 表**毫无关系**。
新表的 DAO 是阶段 3 P3-T5 才新建的 `storage/refine_cursor_dao.py`，二者并存互补（D6）。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def insert_raw_file(
    conn: sqlite3.Connection,
    file_id: str,
    path: str,
    session_key: str,
    started_at: str | None = None,
    agent_id: str | None = None,
    agent_model: str | None = None,
    ended_at: str | None = None,
    refined_at: str | None = None,
    last_refined_seq: int | None = None,
    status: str = "new",
    size: int | None = None,
    content_hash: str | None = None,
) -> str:
    """插入或更新 raw_files 行（按 file_id 幂等）。

    agent_model（T-43）：session 声明的提炼模型（provider/model），
    提炼动态链据此跟随 agent 当前 LLM。
    """
    conn.execute(
        """
        INSERT INTO raw_files
          (file_id, path, session_key, agent_id, agent_model, started_at, ended_at,
           refined_at, last_refined_seq, status, size, content_hash)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(file_id) DO UPDATE SET
          path=excluded.path,
          session_key=excluded.session_key,
          agent_id=excluded.agent_id,
          agent_model=excluded.agent_model,
          started_at=excluded.started_at,
          ended_at=excluded.ended_at,
          status=excluded.status,
          size=excluded.size,
          content_hash=excluded.content_hash
        """,
        (file_id, path, session_key, agent_id, agent_model, started_at, ended_at,
         refined_at, last_refined_seq, status, size, content_hash),
    )
    conn.commit()
    return file_id


def get_raw_file(conn: sqlite3.Connection, file_id: str) -> dict | None:
    cur = conn.execute("SELECT * FROM raw_files WHERE file_id=?", (file_id,))
    row = cur.fetchone()
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        return dict(row)
    # 普通 tuple：按列名映射（连接未开 row_factory 时兜底）
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row))


def get_raw_file_by_session(conn: sqlite3.Connection, session_key: str) -> dict | None:
    """按 session_key 查询（最小闭环：一会话一文件）。"""
    cur = conn.execute(
        "SELECT * FROM raw_files WHERE session_key=? ORDER BY started_at DESC LIMIT 1",
        (session_key,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        return dict(row)
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row))


def get_raw_file_by_session_started(
    conn: sqlite3.Connection, session_key: str, started_at: str
) -> dict | None:
    """按 (session_key, started_at) 精确查询（F-4，2026-09-24：并发幂等回读）。

    与 get_raw_file_by_session 的区别：后者按 session_key 取最新一条（供 append
    追加语义），本函数按「同会话 + 同起时刻」精确定位——唯一索引冲突回读用。
    """
    cur = conn.execute(
        "SELECT * FROM raw_files WHERE session_key=? AND started_at=? LIMIT 1",
        (session_key, started_at),
    )
    row = cur.fetchone()
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        return dict(row)
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row))


def update_refine_cursor(
    conn: sqlite3.Connection,
    file_id: str,
    last_refined_seq: int,
    refined_at: str | None = None,
    status: str = "refined",
) -> bool:
    """更新提炼游标：last_refined_seq + refined_at + status。

    ⚠️ 操作对象是 `raw_files` 表，**不是** v0.7 新增的 `refine_cursor` 表（见模块 docstring）。
    """
    r_at = refined_at or _now_iso()
    cur = conn.execute(
        """
        UPDATE raw_files
        SET last_refined_seq=?, refined_at=?, status=?
        WHERE file_id=?
        """,
        (last_refined_seq, r_at, status, file_id),
    )
    conn.commit()
    return cur.rowcount > 0


def mark_status(conn: sqlite3.Connection, file_id: str, status: str, ended_at: str | None = None, size: int | None = None) -> bool:
    """更新文件状态（追加新段时重置为 new，错误时设 error）。"""
    sets = ["status=?"]
    params: list = [status]
    if ended_at:
        sets.append("ended_at=?")
        params.append(ended_at)
    if size is not None:
        sets.append("size=?")
        params.append(size)
    params.append(file_id)
    cur = conn.execute(
        f"UPDATE raw_files SET {', '.join(sets)} WHERE file_id=?",
        params,
    )
    conn.commit()
    return cur.rowcount > 0


# ======================================================================
# E3/E4（2026-11-05）：失败熔断 + 体积闸的 raw_files 写入口
# ======================================================================

#: last_error 截断长度（防异常串无限增长；诊断够用）
_LAST_ERROR_MAX_LEN = 500


def record_refine_failure(
    conn: sqlite3.Connection,
    file_id: str,
    error: str | None,
    max_attempts: int = 5,
    terminal: bool = False,
) -> dict | None:
    """记录一次提炼失败（E3 失败熔断）：fail_count+1 + last_error。

    语义（对应 engine/refine.py 的两类失败路径）：
    - 可重试失败（terminal=False，如块级缺口 / persist 落库异常）：未达上限时
      status 显式置 'new'（保持可重扫；手工重试残留的 error 也一并拉回队列）；
      累计达到上限 → status='error'，终止 batch_scan 重扫（历史教训：无上限
      重试曾空转 5 天 / 4.9 万次提炼）。
    - 终态失败（terminal=True，如 L0 解析失败 / LLM 全链失败）：status 直接置
      'error'（与修复前 mark_status("error") 语义一致），fail_count 仅作可观测计数
      ——终态失败本就不重试，阈值对它无意义。

    Args:
        conn: session.db 连接。
        file_id: raw_files 主键。
        error: 失败原因（截断 _LAST_ERROR_MAX_LEN；None 表示无详情）。
        max_attempts: 熔断阈值（refine.max_file_attempts，调用方已做合法性回退）。
        terminal: True = 本次失败直接定终态（不参与「累计 N 次」判定）。

    Returns:
        {"fail_count": int, "status": str}；file_id 不存在返回 None。
        调用方只用于日志/断言，不依赖返回值做控制流。
    """
    msg = None if error is None else str(error)[:_LAST_ERROR_MAX_LEN]
    cur = conn.execute(
        """
        UPDATE raw_files
        SET fail_count = COALESCE(fail_count, 0) + 1,
            last_error = ?,
            status = CASE
              WHEN ? = 1 OR COALESCE(fail_count, 0) + 1 >= ?
              THEN 'error' ELSE 'new' END
        WHERE file_id = ?
        """,
        (msg, 1 if terminal else 0, max(1, int(max_attempts)), file_id),
    )
    conn.commit()
    if cur.rowcount <= 0:
        return None
    row = conn.execute(
        "SELECT fail_count, status FROM raw_files WHERE file_id=?", (file_id,)
    ).fetchone()
    if row is None:
        return None
    # index 访问：兼容 sqlite3.Row 与普通元组连接（本模块既有两路兜底惯例）
    return {"fail_count": int(row[0] or 0), "status": row[1]}


def clear_refine_failure(conn: sqlite3.Connection, file_id: str) -> bool:
    """清零失败计数（E3：提炼成功路径，commit_refine 落库后调用）。幂等。"""
    cur = conn.execute(
        "UPDATE raw_files SET fail_count=0, last_error=NULL WHERE file_id=?",
        (file_id,),
    )
    conn.commit()
    return cur.rowcount > 0


def mark_file_too_large(
    conn: sqlite3.Connection, file_id: str, size: int | None = None
) -> bool:
    """体积闸终态（E4）：超限文件直接标 error + last_error='file_too_large'。

    不递增 fail_count——体积是静态事实，重试无意义；refine 入口在解析 / LLM
    之前拦截（不消耗模型额度）。文件后续被 append 追加内容时 status 会回 new，
    再入队会重新过一次体积闸。
    """
    cur = conn.execute(
        """
        UPDATE raw_files
        SET status='error', last_error='file_too_large', size=COALESCE(?, size)
        WHERE file_id=?
        """,
        (size, file_id),
    )
    conn.commit()
    return cur.rowcount > 0


def update_content_hash(conn: sqlite3.Connection, file_id: str, content_hash: str) -> bool:
    """更新 raw 文件内容哈希（append 追加后内容变化时调用）。"""
    cur = conn.execute(
        "UPDATE raw_files SET content_hash=? WHERE file_id=?",
        (content_hash, file_id),
    )
    conn.commit()
    return cur.rowcount > 0


def _parse_segment_starts(raw: str | None, file_id: str) -> list[str]:
    """解析 segment_starts 列（JSON 字符串数组）；空值/坏值 → 空列表（不炸主流程）。"""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        logging.getLogger(__name__).warning(
            "raw_files.segment_starts 非法 JSON（file_id=%s），按空列表处理", file_id
        )
        return []
    if not isinstance(parsed, list):
        logging.getLogger(__name__).warning(
            "raw_files.segment_starts 非数组（file_id=%s），按空列表处理", file_id
        )
        return []
    return [s for s in parsed if isinstance(s, str)]


def append_segment_start(
    conn: sqlite3.Connection, file_id: str, started_at: str
) -> bool:
    """登记一个已落盘追加段的起时刻（T-459 append 分段幂等）。

    追加段不像首段那样新增 raw_files 行，起时刻只能落在 ``segment_starts``
    （JSON 字符串数组）：append_l0 写盘前查本列，同段重试即整段跳过。
    - 幂等：已登记则不改写（重复调用安全）。
    - 存量行（迁移值 '[]'）与坏 JSON → 以本次为起点重建，不阻塞落盘。
    - 返回 False 表示 file_id 行不存在（调用方 append 主流程已先确认，不应发生）。
    """
    cur = conn.execute(
        "SELECT segment_starts FROM raw_files WHERE file_id=?", (file_id,)
    )
    row = cur.fetchone()
    if row is None:
        return False
    starts = _parse_segment_starts(row[0], file_id)
    if started_at in starts:
        return True
    starts.append(started_at)
    conn.execute(
        "UPDATE raw_files SET segment_starts=? WHERE file_id=?",
        (json.dumps(starts, ensure_ascii=False), file_id),
    )
    conn.commit()
    return True


def list_by_status(conn: sqlite3.Connection, status: str = "new", limit: int = 100) -> list[dict]:
    """按状态列出文件（提炼 batch 扫描用）。"""
    cur = conn.execute(
        "SELECT * FROM raw_files WHERE status=? ORDER BY COALESCE(refined_at, started_at) ASC LIMIT ?",
        (status, limit),
    )
    return [dict(r) for r in cur.fetchall()]


def count_by_status(conn: sqlite3.Connection, status: str = "new") -> int:
    cur = conn.execute(
        "SELECT COUNT(*) AS c FROM raw_files WHERE status=?", (status,)
    )
    return cur.fetchone()["c"]

# ---------- 浏览分页（0.8 T-15 / 契约 §5.6.1） ----------

#: 契约 §5.6.1 的响应字段（顺序即响应键序）。``path`` / ``content_hash`` /
#: ``last_refined_seq`` 是内部实现细节，不外泄——尤其 path 会暴露服务端目录结构。
_BROWSE_RAW_COLUMNS: tuple[str, ...] = (
    "file_id", "session_key", "agent_id", "status", "size",
    "started_at", "ended_at", "refined_at",
)


def _like_contains(value: str) -> str:
    """把子串构造成 LIKE 模式，并转义 LIKE 元字符。

    不转义的话，用户传入的 ``%`` / ``_`` 会被当通配符，``hermes_1`` 会意外
    匹配 ``hermes-1``。配合 SQL 里的 ``ESCAPE '\\'`` 使用。
    """
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def list_raw_files_page(
    conn: sqlite3.Connection,
    *,
    page: int = 1,
    limit: int = 50,
    session_key: str | None = None,
    agent_id: str | None = None,
    status: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> tuple[list[dict], int]:
    """L0 会话（raw_files）分页查询（契约 §5.6.1）。

    与 ``list_by_status`` 的分工：那个是提炼 batch 扫描用（单状态、按提炼水位
    升序、无 total）；本函数面向 UI 浏览——多条件过滤、按 started_at 倒序、带总数。

    Args:
        conn: session.db 连接（v0.7 拆分后 raw_files 在 session.db，勿查 wiki.db）。
        page: 页码（≥ 1，调用方已校验）。
        limit: 页大小（1..200，调用方已校验）。
        session_key: **子串**匹配（契约 §5.6.1，如 ``hermes-`` 前缀过滤）。
        agent_id: 精确匹配。
        status: ``new`` / ``refined`` / ``archived``；None 不过滤。
        since / until: 作用于 ``started_at`` 的闭区间边界。

    Returns:
        ``(items, total)``。
    """
    where: list[str] = []
    params: list = []
    if session_key:
        where.append("session_key LIKE ? ESCAPE '\\'")
        params.append(_like_contains(session_key))
    if agent_id:
        where.append("agent_id = ?")
        params.append(agent_id)
    if status:
        where.append("status = ?")
        params.append(status)
    if since:
        where.append("started_at >= ?")
        params.append(since)
    if until:
        where.append("started_at <= ?")
        params.append(until)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    total = conn.execute(
        f"SELECT COUNT(*) AS c FROM raw_files{where_sql}", params
    ).fetchone()["c"]

    rows = conn.execute(
        f"""
        SELECT {', '.join(_BROWSE_RAW_COLUMNS)} FROM raw_files{where_sql}
        ORDER BY started_at DESC, file_id DESC
        LIMIT ? OFFSET ?
        """,
        params + [int(limit), max(0, (int(page) - 1) * int(limit))],
    ).fetchall()

    return [dict(r) for r in rows], int(total)


# ---------- L0 检索（ST-33：/v1/search 新增 sessions scope） ----------

def search_raw_files(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 10,
    agent_id: str | None = None,
) -> list[dict]:
    """L0 会话原文索引检索（ST-33 scope="sessions"；T-207 ① 扩展正文 FTS）。

    raw_files 是原始层**索引表**——正文在磁盘 ``raw/<subdir>/<file_id>.md``
    （表内无正文列）。检索两路：
    1. 元数据 LIKE：file_id / session_key / agent_id / path（任一命中即召回，OR）；
    2. **正文 FTS（T-207 ①）**：``raw_fts`` 虚表 MATCH（分词口径与 memories_fts
       同源），命中文件标 ``matched_in="body"`` 并优先返回——推翻 2026-08-11
       「正文不检索」裁定（v0.4：expired 出池减肥的前提 = L0 可回溯）。
    正文摘要与命中片段由 operations 层按需读盘（best-effort）。

    命中行按最近会话排序（``COALESCE(ended_at, started_at) DESC``），
    与 ``list_raw_files_page`` 浏览分页同口径；空 query → 空列表（v0.6
    空串检索返回空结果的统一语义）。

    Args:
        conn: session.db 连接（v0.7 拆分后 raw_files 在 session.db，勿查 wiki.db）。
        query: 检索词（子串匹配；``%`` / ``_`` 按字面处理，防通配符注入）。
        limit: 返回条数上限。
        agent_id: T-460 多 Agent scope 过滤主体（NULL 无主 / 'default' 共享 /
            同 agent）；None=不过滤（scope 关闭时行为不变）。元数据与正文
            两条路都在 SQL 内过滤，保证 LIMIT 前生效。

    Returns:
        list[dict]：file_id / session_key / agent_id / started_at / ended_at /
        status / path（+ matched_in: meta|body，按最近会话倒序）。
    """
    stripped = (query or "").strip()
    if not stripped:
        return []
    like = _like_contains(stripped)
    scope_sql = ""
    meta_params: list = [like, like, like, like]
    if agent_id is not None:
        from sgme.data.search import agent_scope_sql

        scope_sql = " AND " + agent_scope_sql("agent_id")
        meta_params.append(agent_id)
    meta_params.append(int(limit))
    rows = conn.execute(
        f"""
        SELECT file_id, session_key, agent_id, started_at, ended_at, status, path
        FROM raw_files
        WHERE (file_id LIKE ? ESCAPE '\\'
           OR session_key LIKE ? ESCAPE '\\'
           OR agent_id LIKE ? ESCAPE '\\'
           OR path LIKE ? ESCAPE '\\'){scope_sql}
        ORDER BY COALESCE(ended_at, started_at) DESC, file_id DESC
        LIMIT ?
        """,
        meta_params,
    ).fetchall()
    results = [dict(r) for r in rows]
    # T-207 ①：正文 FTS 命中并入（raw_fts 命中的文件优先级更高——正文才是
    # 「搜得到」的核心语义）。元数据命中标 matched_in=meta，正文命中标 body。
    # ⚠️ extra 必须带**完整 raw_files 元数据行**：调用方（operations 层装饰）
    # 直接取 session_key/agent_id/started_at/status 等键，缺键即 KeyError→500
    # （v1.4.0 生产实证，v1.4.1 修复）。
    try:
        from sgme.data.search import raw_fts as raw_fts_mod

        body_hits = raw_fts_mod.search_raw_body(
            conn, stripped, limit=limit, agent_id=agent_id,
        )
        if body_hits:
            meta_ids = {r["file_id"] for r in results}
            hit_ids = [h["file_id"] for h in body_hits]
            ph = ", ".join("?" * len(hit_ids))
            score_by_id = {h["file_id"]: h["score"] for h in body_hits}
            extra_params: list = list(hit_ids)
            extra_scope = ""
            if agent_id is not None:
                from sgme.data.search import agent_scope_sql

                extra_scope = " AND " + agent_scope_sql("agent_id")
                extra_params.append(agent_id)
            extra = [
                {**dict(r), "matched_in": "body", "score": score_by_id.get(r["file_id"])}
                for r in conn.execute(
                    f"SELECT file_id, session_key, agent_id, started_at, ended_at, "
                    f"status, path FROM raw_files WHERE file_id IN ({ph}){extra_scope}",
                    extra_params,
                ).fetchall()
                if r["file_id"] not in meta_ids
            ]
            for r in results:
                r["matched_in"] = "meta"
            # body 命中排前（相关度高），meta 命中殿后
            results = [*extra, *results][: int(limit)]
            if extra:
                results = _order_by_recency(conn, results)
    except Exception as e:  # raw_fts 未初始化/FTS5 缺失 → 纯 meta LIKE（原行为）
        logging.getLogger(__name__).debug("raw 正文检索不可用，退回元数据 LIKE: %s", e)
    return results


def _order_by_recency(conn: sqlite3.Connection, results: list[dict]) -> list[dict]:
    """按 COALESCE(ended_at, started_at) DESC 复排（body 命中插入后保持同口径）。"""
    ids = [r["file_id"] for r in results]
    ph = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT file_id, COALESCE(ended_at, started_at) AS ts FROM raw_files "
        f"WHERE file_id IN ({ph})",
        ids,
    ).fetchall()
    ts = {r["file_id"]: r["ts"] or "" for r in rows}
    return sorted(results, key=lambda r: ts.get(r["file_id"], ""), reverse=True)
