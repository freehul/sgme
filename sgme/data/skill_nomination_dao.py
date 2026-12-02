# -*- coding: utf-8 -*-
"""sgme/data/skill_nomination_dao.py：技能提名指针 DAO（2.1 D-36 / 整改意见 §七-A5）。

定位
----
``route=skill`` 的记忆**不落记忆池、不建候选**（不进 person_ratio、不参与注入），
只在本表记一条「提名指针」：调用端决定沉淀时凭 ``nomination_id`` 提交正文
（``POST /v1/admin/skill-candidates/adopt``），指针通过门禁后置为 ``adopted``；
30 天未采纳由 ``expire_older_than`` 自动清理（留统计，超期趋势进体检告警）。

指针状态机：``pending → adopted``（采纳）或 ``pending → expired``（超期清理）。

adopt 契约（整改 §七-A5 + DS-B-3，优先级从高到低）
--------------------------------------------------
1. 指针不存在 → ``ERR_NOT_FOUND``；status 不是 pending →
   ``ERR_SKILL_NOMINATION_NOT_PENDING``（已 adopted 是幂等成功，见第 6 条）；
2. ``content`` 必填且 ≤8K 字符（``ERR_INVALID_ARGS`` / ``ERR_TOO_LARGE``）；
3. frontmatter **禁止声明 ``scripts``**（防任意代码注入——DS-B-3，本层最高优先级，
   先于门禁校验）→ ``ERR_SKILL_SCRIPTS_FORBIDDEN``；
4. 必须过 ``gates.py`` 校验（frontmatter / 大小 / kebab-case）→ 违规
   ``ERR_INVALID_ARGS``（details.violations 带违规清单）；
5. 结构约束：``content`` 与指针 ``content_excerpt`` 有**至少一个完整句子重合
   （≥10 字）**（按中文句号/问号/叹号与英文句号切句）→ 否则
   ``ERR_SKILL_NOMINATION_MISMATCH``（提示凭指针取 raw 原文或走新建通道）；
6. 幂等键 = ``nomination_id``：已 adopted 再次 adopt 返回既有结果（含 skill_name）。

skill_name 的持久化说明
-----------------------
指针表**不存 skill_name**（WP1 的表结构只有指针字段）：skill_name 从采纳正文的
frontmatter 解析后**返回**，其持久化由既有 store/gates 流程写入 skills 主表承担
（本 DAO 只管指针状态，不重复存第二份真相源）。

分层：本模块只管 SQL + 指针状态机；提名分派在 ``sgme/engine/routing.py``。
D21-39「候选唯一来源 = adopt」的候选落库在 ``operations/skill_nominations.py``：
DAO 提供 ``before_adopt`` 回调口，operations 层在回调里写 ``skill_candidates``
（pending），入口层（HTTP agent/admin 双通道 + MCP）共用同一条流水线。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

# operations.errors 是叶子模块（零内部依赖），data 层可安全 import 其错误码常量
from sgme.operations.errors import (
    ERR_INTERNAL,
    ERR_INVALID_ARGS,
    ERR_NOT_FOUND,
    ERR_TOO_LARGE,
)

#: 指针状态机（与 db.py DDL 的 CHECK 一致）
VALID_STATUSES: tuple[str, ...] = ("pending", "adopted", "expired")

# ---------- WP3 新增错误码（server/app.py::ERROR_CODES 的映射由 WP6 接入） ----------
ERR_SKILL_NOMINATION_NOT_PENDING = "ERR_SKILL_NOMINATION_NOT_PENDING"
ERR_SKILL_SCRIPTS_FORBIDDEN = "ERR_SKILL_SCRIPTS_FORBIDDEN"
ERR_SKILL_NOMINATION_MISMATCH = "ERR_SKILL_NOMINATION_MISMATCH"

#: 采纳正文上限（字符，整改 §七-A5：≤8K 字符）
MAX_CONTENT_CHARS: int = 8192

#: 句子重合最小长度（整改 §七-A5：≥10 字）
MIN_SENTENCE_OVERLAP: int = 10

#: 指针正文摘录长度（engine/routing.py 写指针时截取正文前 N 字符）
EXCERPT_CHARS: int = 400

#: 切句正则：中文句号/问号/叹号 + 英文句号/问号/叹号 + 换行（§七-A5 结构约束）
_SENT_SPLIT_RE = re.compile(r"[。？！?!.\n\r]+")


def _now() -> str:
    """UTC ISO 8601 时间戳（与仓库其余 DAO 同格式；定宽字典序 == 时间序）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fail(error_code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    """adopt 失败返回体（不抛异常——采纳是管理面动作，逐条回执更友好）。"""
    out: dict[str, Any] = {"ok": False, "error_code": error_code, "message": message}
    if details:
        out["details"] = details
    return out


def normalize_content_hash(content: str) -> str:
    """正文指纹：压空白后取 sha256（指针幂等/去重锚点，与候选池口径一致）。"""
    normalized = re.sub(r"\s+", " ", content or "").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def create(
    conn: sqlite3.Connection,
    *,
    source_ref: str,
    chunk_id: str | None = None,
    content_hash: str,
    content_excerpt: str | None = None,
    now: str | None = None,
    commit: bool = True,
) -> str:
    """写入一条提名指针（幂等：同 (source_ref, content_hash) 已存在 pending 指针则跳过）。

    Args:
        conn: memory.db 连接（skill_nominations 与 memories 同库）。
        source_ref: 提名来源引用（记忆的 source_ref；缺省由调用方回退 memory_id）。必填。
        chunk_id: 块 id（可选）。
        content_hash: 正文 sha256 指针（幂等/去重锚点）。必填。
        content_excerpt: 正文摘录（前 400 字符，adopt 句子重合校验的比对基准）。
        now: 覆盖 created_at（测试用）；缺省取当前 UTC。
        commit: 批量分派可传 False 由调用方按批提交（默认立即提交）。

    Returns:
        nomination_id（新建或命中的既有 pending 指针 id）。

    Raises:
        ValueError: source_ref / content_hash 为空（必填字段缺失是编程错误，明确抛出）。
    """
    source_ref = str(source_ref or "").strip()
    content_hash = str(content_hash or "").strip()
    if not source_ref:
        raise ValueError("source_ref 不能为空")
    if not content_hash:
        raise ValueError("content_hash 不能为空")

    # 幂等：同 (source_ref, content_hash) 的 pending 指针只留一条（同记忆重跑不重复提名）
    row = conn.execute(
        "SELECT nomination_id FROM skill_nominations "
        "WHERE status='pending' AND source_ref=? AND content_hash=? LIMIT 1",
        (source_ref, content_hash),
    ).fetchone()
    if row is not None:
        return str(row["nomination_id"])

    nomination_id = f"nom-{uuid.uuid4().hex[:12]}"
    conn.execute(
        "INSERT INTO skill_nominations "
        "(nomination_id, source_ref, chunk_id, content_hash, content_excerpt, status, created_at) "
        "VALUES (?,?,?,?,?,'pending',?)",
        (
            nomination_id,
            source_ref,
            chunk_id,
            content_hash,
            (content_excerpt or "")[:EXCERPT_CHARS] or None,
            now or _now(),
        ),
    )
    if commit:
        conn.commit()
    return nomination_id


def find_pending_by_source(
    conn: sqlite3.Connection, source_ref: str, content_hash: str
) -> dict[str, Any] | None:
    """按 (source_ref, content_hash) 找既有 pending 指针（分派侧幂等预检用）。"""
    row = conn.execute(
        "SELECT * FROM skill_nominations "
        "WHERE status='pending' AND source_ref=? AND content_hash=? LIMIT 1",
        (str(source_ref or "").strip(), str(content_hash or "").strip()),
    ).fetchone()
    return dict(row) if row is not None else None


def get(conn: sqlite3.Connection, nomination_id: str) -> dict[str, Any] | None:
    """按 id 取指针；不存在返回 None。"""
    row = conn.execute(
        "SELECT * FROM skill_nominations WHERE nomination_id=?",
        (str(nomination_id or "").strip(),),
    ).fetchone()
    return dict(row) if row is not None else None


def _split_sentences(text: str) -> list[str]:
    """按中文句号/问号/叹号 + 英文句号/问号/叹号 + 换行切句，压缩空白后去空。"""
    parts: list[str] = []
    for raw in _SENT_SPLIT_RE.split(text or ""):
        s = re.sub(r"\s+", "", raw)
        if s:
            parts.append(s)
    return parts


def _sentences_overlap(content: str, excerpt: str) -> bool:
    """结构约束（§七-A5 / DS-Q5）：content 与摘录至少一个完整句子重合（≥10 字）。

    双向判定：摘录的任一 ≥10 字句子出现在 content 中，或 content 的任一
    ≥10 字句子出现在摘录中（人工 adopt 时可能补写措辞，只要句子重合即认同一来源）。
    """
    excerpt_norm = re.sub(r"\s+", "", excerpt or "")
    content_norm = re.sub(r"\s+", "", content or "")
    if not excerpt_norm:
        return False  # 指针无摘录 → 无法验证来源一致性 → 拒绝（防挂羊头）
    for s in _split_sentences(excerpt):
        if len(s) >= MIN_SENTENCE_OVERLAP and s in content_norm:
            return True
    for s in _split_sentences(content):
        if len(s) >= MIN_SENTENCE_OVERLAP and s in excerpt_norm:
            return True
    return False


def _frontmatter_name(content: str) -> str | None:
    """解析采纳正文的 frontmatter name（skill_name 返回值用；解析失败返回 None）。"""
    try:
        from sgme.skills.indexer import parse_skill_md

        meta = (parse_skill_md(content) or {}).get("meta") or {}
        name = str(meta.get("name") or "").strip()
        return name or None
    except Exception:  # noqa: BLE001——解析失败不挡状态落库（门禁会另行拦截非法名）
        return None


def adopt(
    conn: sqlite3.Connection,
    nomination_id: str,
    content: str,
    *,
    gates_check: Callable[[str], list[str]],
    before_adopt: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """采纳一条提名指针（幂等键 = nomination_id；契约见模块 docstring，优先级从高到低）。

    Args:
        conn: memory.db 连接。
        nomination_id: 指针 id。
        content: 调用端提交的 SKILL.md 全文（必填，≤8K 字符）。
        gates_check: 技能门禁校验回调，签名 ``content -> list[str]``（违规清单，
            空列表 = 通过）。由调用方注入（通常包 ``sgme.skills.gates.lint_skill``），
            DAO 层不直接依赖具体门禁实现。
        before_adopt: 指针落 adopted 前的**落库回调**（可选），签名
            ``(content, pointer) -> dict``；返回值并入成功回执（如 candidate_id）。
            异常 → 采纳失败、指针保持 pending。D21-39「候选唯一来源 = adopt」的
            候选落库由 operations 层通过本回调实现，DAO 仍只管指针状态。

    Returns:
        成功：``{"ok": True, "nomination_id", "skill_name", "adopted_at",
        "already_adopted"}``（另并入 ``before_adopt`` 返回的候选字段）；
        失败：``{"ok": False, "error_code", "message", "details"?}``。
        本函数不直接落技能库——候选落库由 ``before_adopt`` 回调承担；正式技能
        落成（promote）仍由既有 store/gates 流程完成。
    """
    pointer = get(conn, nomination_id)
    if pointer is None:
        # ① 指针不存在
        return _fail(ERR_NOT_FOUND, f"提名指针不存在: {nomination_id}")
    status = str(pointer.get("status") or "")

    # ⑥ 幂等：已 adopted 再次 adopt 返回既有结果（含 skill_name）——不视为错误
    if status == "adopted":
        return {
            "ok": True,
            "nomination_id": str(nomination_id),
            "skill_name": _frontmatter_name(content) if content else None,
            "adopted_at": pointer.get("adopted_at"),
            "already_adopted": True,
        }
    if status != "pending":
        # ① 指针不是 pending（expired 已被清理语义覆盖，不可再采纳）
        return _fail(
            ERR_SKILL_NOMINATION_NOT_PENDING,
            f"提名指针当前 status={status}（仅 pending 可采纳；expired 请等下一次提名）",
        )

    # ② content 必填且 ≤8K 字符
    content = str(content or "")
    if not content.strip():
        return _fail(ERR_INVALID_ARGS, "content 必填（凭指针定位 raw 片段后提交正文）")
    if len(content) > MAX_CONTENT_CHARS:
        return _fail(
            ERR_TOO_LARGE,
            f"content 超限：{len(content)} 字符 > {MAX_CONTENT_CHARS}（8K）",
        )

    # ③ frontmatter 禁止声明 scripts（DS-B-3：防任意代码注入，本层最高优先级，
    #    先于门禁校验——门禁放行也不能救回已注入的执行面）
    from sgme.skills.gates import reject_scripts_declaration
    from sgme.skills.indexer import parse_skill_md

    meta = (parse_skill_md(content) or {}).get("meta") or {}
    scripts_err = reject_scripts_declaration(meta if isinstance(meta, dict) else {})
    if scripts_err:
        return _fail(ERR_SKILL_SCRIPTS_FORBIDDEN, scripts_err)

    # ④ 必须过 gates 校验（frontmatter/大小/kebab-case），违规清单随失败回执带回
    violations = list(gates_check(content) or [])
    if violations:
        return _fail(
            ERR_INVALID_ARGS,
            "技能门禁未通过：" + "；".join(violations),
            details={"violations": violations},
        )

    # ⑤ 结构约束：content 与指针摘录至少一个完整句子重合（≥10 字），防挂羊头
    excerpt = str(pointer.get("content_excerpt") or "")
    if not _sentences_overlap(content, excerpt):
        return _fail(
            ERR_SKILL_NOMINATION_MISMATCH,
            "content 与提名摘录无完整句子重合（≥10 字）：请凭指针定位 raw 片段取原文，"
            "或改走新建技能通道（POST /v1/skills）",
        )

    # 采纳成功：只落指针状态；技能落库由既有 store/gates 流程完成（本 DAO 不碰 skills.db）。
    # before_adopt：D21-39「候选唯一来源 = adopt」的候选落库钩子（operations 层注入）；
    # 先落候选、后置指针——候选失败则指针保持 pending（可重试，候选按幂等键去重）。
    extra: dict[str, Any] = {}
    if before_adopt is not None:
        try:
            extra = dict(before_adopt(content, dict(pointer)) or {})
        except ValueError as e:
            return _fail(ERR_INVALID_ARGS, f"采纳落库失败：{e}")
        except Exception as e:  # noqa: BLE001——落库失败不吞成 ok
            return _fail(ERR_INTERNAL, f"采纳落库失败：{e}")

    adopted_at = _now()
    conn.execute(
        "UPDATE skill_nominations SET status='adopted', adopted_at=? WHERE nomination_id=?",
        (adopted_at, str(nomination_id)),
    )
    conn.commit()
    return {
        "ok": True,
        "nomination_id": str(nomination_id),
        "skill_name": _frontmatter_name(content),
        "adopted_at": adopted_at,
        "already_adopted": False,
        **extra,
    }


def expire_older_than(conn: sqlite3.Connection, days: int) -> int:
    """把滞留超过 ``days`` 天的 pending 指针置为 expired（§七-A5：30 天未采纳自动清理）。

    只动 pending；adopted/expired 不回头。返回本次过期条数（体检统计用）。

    Raises:
        ValueError: days 非正整数。
    """
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise ValueError(f"days 必须 ≥ 1: {days!r}")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    cur = conn.execute(
        "UPDATE skill_nominations SET status='expired' "
        "WHERE status='pending' AND created_at < ?",
        (cutoff,),
    )
    conn.commit()
    return int(cur.rowcount)


def count_by_status(conn: sqlite3.Connection) -> dict[str, int]:
    """{status: count} 全量分组（体检告警 / 管理面看板用）。"""
    rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM skill_nominations GROUP BY status"
    ).fetchall()
    return {str(r["status"]): int(r["n"]) for r in rows}


def list_pending(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    """pending 指针列表（管理面用，created_at 升序先来先处理），每条带 age_days。"""
    limit = max(1, min(int(limit), 500))
    rows = conn.execute(
        "SELECT * FROM skill_nominations WHERE status='pending' "
        "ORDER BY created_at ASC, nomination_id ASC LIMIT ?",
        (limit,),
    ).fetchall()
    now = datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        try:
            created = datetime.strptime(
                str(item.get("created_at") or ""), "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=timezone.utc)
            item["age_days"] = max(0, (now - created).days)
        except ValueError:
            item["age_days"] = None  # 历史脏时间戳不编造天数
        items.append(item)
    return items


__all__ = [
    "ERR_SKILL_NOMINATION_MISMATCH",
    "ERR_SKILL_NOMINATION_NOT_PENDING",
    "ERR_SKILL_SCRIPTS_FORBIDDEN",
    "EXCERPT_CHARS",
    "MAX_CONTENT_CHARS",
    "MIN_SENTENCE_OVERLAP",
    "VALID_STATUSES",
    "adopt",
    "count_by_status",
    "create",
    "expire_older_than",
    "find_pending_by_source",
    "get",
    "list_pending",
    "normalize_content_hash",
]
