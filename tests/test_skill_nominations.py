# -*- coding: utf-8 -*-
"""tests/test_skill_nominations.py：技能提名指针 DAO（2.1 D-36 / 整改 §七-A5）。

验收：
1. create 幂等：同 (source_ref, content_hash) 的 pending 指针只留一条
2. adopt 六条契约逐条断言：
   ① 指针不存在 → ERR_NOT_FOUND；非 pending → ERR_SKILL_NOMINATION_NOT_PENDING
   ② content 必填 / ≤8K 字符 → ERR_INVALID_ARGS / ERR_TOO_LARGE
   ③ frontmatter 禁止声明 scripts → ERR_SKILL_SCRIPTS_FORBIDDEN（最高优先级）
   ④ gates 校验违规 → ERR_INVALID_ARGS（details.violations）
   ⑤ 句子重合约束：无完整句子重合（≥10 字）→ ERR_SKILL_NOMINATION_MISMATCH
   ⑥ 幂等：已 adopted 再次 adopt → 既有结果（含 skill_name）
3. expire_older_than：30 天清理后 status='expired' 且计数正确
4. list_pending / count_by_status / get
"""

from __future__ import annotations

import sqlite3

import pytest

from sgme.data import db as db_mod
from sgme.data import skill_nomination_dao as nom


# ---------------- 夹具 ----------------


@pytest.fixture
def mem_conn(tmp_path):
    conn = db_mod.connect_memory(tmp_path)
    yield conn
    conn.close()


def _mk(conn, source_ref="raw:seg-1", excerpt=None):
    """造一条 pending 指针（摘录默认给一句可重合的句子）。"""
    return nom.create(
        conn,
        source_ref=source_ref,
        chunk_id="chunk-1",
        content_hash=nom.normalize_content_hash(excerpt or "部署 SGME 前必须先检查磁盘余量。"),
        content_excerpt=excerpt or "部署 SGME 前必须先检查磁盘余量。确认无残留进程。",
    )


def _skill_md(body: str, name: str = "deploy-check") -> str:
    """最小合法 SKILL.md（frontmatter name/description/category 齐全，无 scripts）。"""
    return (
        "---\n"
        f"name: {name}\n"
        "description: 部署前检查磁盘余量\n"
        "category: ops\n"
        "---\n\n"
        f"# 部署前检查\n\n{body}\n"
    )


def _real_gates(content: str) -> list[str]:
    """真实门禁回调：parse_skill_md → lint_skill（frontmatter/大小/kebab-case）。"""
    from sgme.skills.gates import lint_skill
    from sgme.skills.indexer import parse_skill_md

    parsed = parse_skill_md(content)
    meta = parsed.get("meta") or {}
    return lint_skill(
        meta, parsed.get("body") or content, str(meta.get("name") or ""), existing_names=()
    )


# ---------------- create / 幂等 ----------------


def test_create_and_idempotent(mem_conn):
    a = _mk(mem_conn)
    assert a.startswith("nom-")
    b = _mk(mem_conn)  # 同 (source_ref, content_hash) → 既有 pending 指针
    assert a == b
    assert nom.count_by_status(mem_conn) == {"pending": 1}
    # 不同 source_ref / 不同内容指纹 → 新指针
    c = _mk(mem_conn, source_ref="raw:seg-2")
    assert c != a
    d = nom.create(
        mem_conn,
        source_ref="raw:seg-1",
        content_hash=nom.normalize_content_hash("完全不同的另一段内容"),
    )
    assert d not in (a, c)
    assert nom.count_by_status(mem_conn) == {"pending": 3}


def test_create_requires_source_ref_and_hash(mem_conn):
    with pytest.raises(ValueError):
        nom.create(mem_conn, source_ref="  ", content_hash="h")
    with pytest.raises(ValueError):
        nom.create(mem_conn, source_ref="raw:1", content_hash="")


def test_excerpt_truncated_and_persisted(mem_conn):
    long_text = "这是一段很长的记忆正文。" * 100
    nid = nom.create(
        mem_conn,
        source_ref="raw:seg-9",
        content_hash=nom.normalize_content_hash(long_text),
        content_excerpt=long_text,
    )
    row = nom.get(mem_conn, nid)
    assert row is not None
    assert row["status"] == "pending"
    assert len(row["content_excerpt"]) == nom.EXCERPT_CHARS  # 400 字符截断


def test_get_missing_returns_none(mem_conn):
    assert nom.get(mem_conn, "nom-not-exist") is None


# ---------------- adopt 契约 ----------------


def test_adopt_not_found(mem_conn):
    res = nom.adopt(mem_conn, "nom-nope", _skill_md("正文"), gates_check=_real_gates)
    assert res["ok"] is False
    assert res["error_code"] == "ERR_NOT_FOUND"


def test_adopt_expired_not_pending(mem_conn):
    nid = _mk(mem_conn)
    # 把 created_at 回拨 31 天后触发 30 天清理 → expired 不可采纳
    mem_conn.execute(
        "UPDATE skill_nominations SET created_at=? WHERE nomination_id=?",
        ("2026-10-01T00:00:00Z", nid),
    )
    mem_conn.commit()
    assert nom.expire_older_than(mem_conn, 30) == 1
    res = nom.adopt(mem_conn, nid, _skill_md("正文"), gates_check=_real_gates)
    assert res["ok"] is False
    assert res["error_code"] == nom.ERR_SKILL_NOMINATION_NOT_PENDING


def test_adopt_content_required(mem_conn):
    nid = _mk(mem_conn)
    res = nom.adopt(mem_conn, nid, "   ", gates_check=_real_gates)
    assert res["ok"] is False and res["error_code"] == "ERR_INVALID_ARGS"


def test_adopt_content_too_large(mem_conn):
    nid = _mk(mem_conn)
    body = "部署 SGME 前必须先检查磁盘余量。" + "x" * (nom.MAX_CONTENT_CHARS + 10)
    res = nom.adopt(mem_conn, nid, body, gates_check=_real_gates)
    assert res["ok"] is False and res["error_code"] == "ERR_TOO_LARGE"


def test_adopt_rejects_scripts_declaration(mem_conn):
    """③ 禁 scripts（DS-B-3）：优先级高于门禁——即使门禁回调放行也拒绝。"""
    nid = _mk(mem_conn)
    content = (
        "---\n"
        "name: deploy-check\n"
        "description: 部署前检查磁盘余量\n"
        "category: ops\n"
        "scripts:\n"
        "  - run.py\n"
        "---\n\n"
        "部署 SGME 前必须先检查磁盘余量。确认无残留进程。\n"
    )
    res = nom.adopt(mem_conn, nid, content, gates_check=lambda c: [])  # 门禁故意放行
    assert res["ok"] is False
    assert res["error_code"] == nom.ERR_SKILL_SCRIPTS_FORBIDDEN
    assert nom.get(mem_conn, nid)["status"] == "pending"


def test_adopt_rejects_gate_violations(mem_conn):
    """④ gates 违规（kebab-case 非法名）→ ERR_INVALID_ARGS + violations 清单。"""
    nid = _mk(mem_conn)
    content = _skill_md("部署 SGME 前必须先检查磁盘余量。确认无残留进程。", name="Bad_Name")
    res = nom.adopt(mem_conn, nid, content, gates_check=_real_gates)
    assert res["ok"] is False and res["error_code"] == "ERR_INVALID_ARGS"
    assert res["details"]["violations"]


def test_adopt_rejects_sentence_mismatch(mem_conn):
    """⑤ 结构约束：content 与摘录无完整句子重合（≥10 字）→ MISMATCH（提示走新建通道）。"""
    nid = _mk(mem_conn)
    unrelated = _skill_md("完全无关的正文，与磁盘检查毫无关系，纯属另起炉灶的新内容。")
    res = nom.adopt(mem_conn, nid, unrelated, gates_check=_real_gates)
    assert res["ok"] is False
    assert res["error_code"] == nom.ERR_SKILL_NOMINATION_MISMATCH
    assert nom.get(mem_conn, nid)["status"] == "pending"


def test_adopt_rejects_when_no_excerpt(mem_conn):
    """指针无摘录 → 无法验证来源一致性 → 同样拒绝（防挂羊头）。"""
    nid = nom.create(
        mem_conn,
        source_ref="raw:seg-nox",
        content_hash=nom.normalize_content_hash("某段没有摘录的正文"),
        content_excerpt=None,
    )
    res = nom.adopt(
        mem_conn, nid, _skill_md("随便一段够长的正文内容，用来通过句子以外的校验。"),
        gates_check=lambda c: [],
    )
    assert res["ok"] is False and res["error_code"] == nom.ERR_SKILL_NOMINATION_MISMATCH


def test_adopt_success_and_idempotent(mem_conn):
    """⑤ 句子重合通过 + ④ 真实门禁通过 → adopted；再次 adopt 幂等返回既有结果。"""
    nid = _mk(mem_conn)
    content = _skill_md("部署 SGME 前必须先检查磁盘余量。确认无残留进程后再继续迁移。")
    res = nom.adopt(mem_conn, nid, content, gates_check=_real_gates)
    assert res["ok"] is True
    assert res["skill_name"] == "deploy-check"
    assert res["already_adopted"] is False
    row = nom.get(mem_conn, nid)
    assert row["status"] == "adopted" and row["adopted_at"]
    # ⑥ 幂等：已 adopted 再次 adopt → ok + already_adopted + skill_name
    again = nom.adopt(mem_conn, nid, content, gates_check=_real_gates)
    assert again["ok"] is True
    assert again["already_adopted"] is True
    assert again["skill_name"] == "deploy-check"
    assert nom.count_by_status(mem_conn) == {"adopted": 1}


# ---------------- expire / 统计 / 列表 ----------------


def test_expire_older_than_30_days(mem_conn):
    keep = _mk(mem_conn, source_ref="raw:fresh")
    old = _mk(mem_conn, source_ref="raw:stale")
    mem_conn.execute(
        "UPDATE skill_nominations SET created_at=? WHERE nomination_id=?",
        ("2026-10-01T00:00:00Z", old),
    )
    mem_conn.commit()
    expired = nom.expire_older_than(mem_conn, 30)
    assert expired == 1
    assert nom.get(mem_conn, old)["status"] == "expired"
    assert nom.get(mem_conn, keep)["status"] == "pending"
    assert nom.count_by_status(mem_conn) == {"pending": 1, "expired": 1}
    # 幂等：再跑一次无新增过期
    assert nom.expire_older_than(mem_conn, 30) == 0


def test_expire_rejects_bad_days(mem_conn):
    for bad in (0, -1, "30", True):
        with pytest.raises(ValueError):
            nom.expire_older_than(mem_conn, bad)  # type: ignore[arg-type]


def test_list_pending_with_age(mem_conn):
    old = _mk(mem_conn, source_ref="raw:old")
    mem_conn.execute(
        "UPDATE skill_nominations SET created_at=? WHERE nomination_id=?",
        ("2026-10-01T00:00:00Z", old),
    )
    _mk(mem_conn, source_ref="raw:new")
    mem_conn.commit()
    items = nom.list_pending(mem_conn, limit=10)
    assert len(items) == 2
    ages = {it["source_ref"]: it["age_days"] for it in items}
    assert ages["raw:old"] >= 30
    assert ages["raw:new"] == 0
    # created_at 升序：旧指针排前
    assert items[0]["source_ref"] == "raw:old"
