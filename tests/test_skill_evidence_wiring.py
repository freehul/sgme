# -*- coding: utf-8 -*-
"""tests/test_skill_evidence_wiring.py：D21-39 技能证据链接线（T-521 批 2）。

背景：五态框架与 ``raw_sha256`` 证据闸早就在（`data/skill_status.py`、
`operations/skills.advance_skill_status`），但 ``record_skill_outcome`` 全仓零
调用者、``advance_skill_status`` 无入口 → 证据台账恒空、候选永远升不到 verified。

本批：
1. 取用入口（`skill_get` / `materialize` / `package_skill`）经 `_record_skill_use`
   记账——`evidence_ref` 用**任务标识**、`raw_sha256` 从 skills.db 取（两个参数
   不同源；填成 sha 会让去重恒 ≤1，审查 R1）；
2. 梦境每日步骤只走 `candidate → verified` 一个方向（设计 §10.7「由 L4 自动统计」），
   出厂默认关 = 观察态。
"""

from __future__ import annotations

from sgme.data import db, skill_usage_dao
from sgme.engine import dream
from sgme.operations import skills as skills_ops


def _conns(tmp_path):
    mem = db.connect_memory(tmp_path / "data")
    sk = db.connect_skills(tmp_path / "data")
    return mem, sk


def _insert_skill(conn, name: str, *, status: str = "candidate", raw_sha: str = "sha-a") -> None:
    conn.execute(
        "INSERT INTO skills(name, sha256, content, status, raw_sha256)"
        " VALUES (?,?,?,?,?)",
        (name, raw_sha, "# demo\n", status, raw_sha),
    )
    conn.commit()


def _usage_rows(mem):
    return [
        dict(r) for r in mem.execute(
            "SELECT skill, outcome, evidence_ref, raw_sha256 FROM skill_usage"
            " ORDER BY rowid"
        ).fetchall()
    ]


# ---------- 记账口径（R1） ----------

def test_record_skill_use_writes_task_ref_not_sha(tmp_path):
    """evidence_ref = 任务标识；raw_sha256 由 helper 从 skills.db 取。"""
    mem, sk = _conns(tmp_path)
    _insert_skill(sk, "demo", raw_sha="sha-a")

    skills_ops._record_skill_use(mem, sk, "demo", task_ref="task-1", caller="hermes")

    rows = _usage_rows(mem)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "success"
    assert rows[0]["evidence_ref"] == "task-1", "必须用任务标识，不能填 sha"
    assert rows[0]["raw_sha256"] == "sha-a", "锚点取自 skills.raw_sha256"


def test_record_skill_use_noop_without_mem_conn(tmp_path):
    """统计是旁路：没有 memory.db 连接时静默跳过，不抛错。"""
    _mem, sk = _conns(tmp_path)
    _insert_skill(sk, "demo")
    skills_ops._record_skill_use(None, sk, "demo", task_ref="t")  # 不抛


def test_distinct_evidence_counts_tasks_and_resets_on_sha_change(tmp_path):
    """同任务重复取用只算一次；换正文版本后计数清零重计（设计 §10.7）。"""
    mem, sk = _conns(tmp_path)
    _insert_skill(sk, "demo", raw_sha="sha-a")

    for t in ("t1", "t1", "t2"):
        skills_ops._record_skill_use(mem, sk, "demo", task_ref=t)

    ev = skill_usage_dao.verified_evidence(mem, "demo", raw_sha256="sha-a")
    assert ev["distinct_evidence"] == 2, "同任务多次成功只算一次"
    assert ev["eligible"] is False

    # 再来第三个任务 → 达标
    skills_ops._record_skill_use(mem, sk, "demo", task_ref="t3")
    ev = skill_usage_dao.verified_evidence(mem, "demo", raw_sha256="sha-a")
    assert ev["distinct_evidence"] == 3 and ev["eligible"] is True

    # 正文版本换了（sha 变）→ 新版本从 0 计
    sk.execute("UPDATE skills SET raw_sha256='sha-b', sha256='sha-b' WHERE name='demo'")
    sk.commit()
    ev_b = skill_usage_dao.verified_evidence(mem, "demo", raw_sha256="sha-b")
    assert ev_b["distinct_evidence"] == 0 and ev_b["eligible"] is False


# ---------- 梦境自动晋升（只走 candidate→verified） ----------

def test_step_disabled_is_observe_only(tmp_path):
    mem, sk = _conns(tmp_path)
    _insert_skill(sk, "demo")
    skills_ops._record_skill_use(mem, sk, "demo", task_ref="t1")

    stats = dream._step_skill_verified(mem, sk, {"dream": {}})

    assert stats["enabled"] is False
    assert stats["checked"] == 1
    assert stats["promoted"] == 0
    row = sk.execute("SELECT status FROM skills WHERE name='demo'").fetchone()
    assert row["status"] == "candidate", "观察态不得改状态"


def test_step_enabled_promotes_when_evidence_eligible(tmp_path):
    mem, sk = _conns(tmp_path)
    _insert_skill(sk, "demo")
    for t in ("t1", "t2", "t3"):
        skills_ops._record_skill_use(mem, sk, "demo", task_ref=t)

    stats = dream._step_skill_verified(
        mem, sk, {"dream": {"skill_verified": {"enabled": True}}}
    )

    assert stats["enabled"] is True and stats["promoted"] == 1
    row = sk.execute("SELECT status FROM skills WHERE name='demo'").fetchone()
    assert row["status"] == "verified"


def test_step_enabled_skips_insufficient_evidence(tmp_path):
    mem, sk = _conns(tmp_path)
    _insert_skill(sk, "demo")
    skills_ops._record_skill_use(mem, sk, "demo", task_ref="only-one")

    stats = dream._step_skill_verified(
        mem, sk, {"dream": {"skill_verified": {"enabled": True}}}
    )

    assert stats["promoted"] == 0
    row = sk.execute("SELECT status FROM skills WHERE name='demo'").fetchone()
    assert row["status"] == "candidate", "证据不足不得晋升"


def test_step_never_touches_approved_or_other_states(tmp_path):
    """只扫 candidate：approved / rejected / active 一行不碰（人审点不在此处）。"""
    mem, sk = _conns(tmp_path)
    _insert_skill(sk, "appr", status="approved")
    _insert_skill(sk, "rej", status="rejected")
    _insert_skill(sk, "act", status="active")

    stats = dream._step_skill_verified(
        mem, sk, {"dream": {"skill_verified": {"enabled": True}}}
    )

    assert stats["checked"] == 0, "candidate 只有 0 条"
    rows = {r["name"]: r["status"] for r in sk.execute("SELECT name, status FROM skills")}
    assert rows == {"appr": "approved", "rej": "rejected", "act": "active"}
