# -*- coding: utf-8 -*-
"""T-477：Skill 五态状态机 + ``skill_usage`` 使用证据台账（verified 判据可计算）。

设计总纲 §「Skill 状态机」：

    candidate ──(≥3 次不同任务成功 + 无失败反例)──> verified ──(人审)──> approved
        └────────────────(出现失败反例)────────────────> rejected
                                                          approved ──(退役)──> deprecated

- ``verified`` 判据写死：同一 ``raw_sha256`` 正文版本在 ≥3 次不同任务（``evidence_ref``
  全等去重）中被使用且结果正确，期间无失败反例；
- 统计对象 = ``raw_sha256``：正文覆盖后 sha 变 → 计数清零重计；
- 检索默认不返回草稿（candidate）与 rejected（D-89 的 skills 侧收口）。

覆盖：
1. 状态白名单 / 迁移合法性（``skills_dao.set_status``）；
2. frontmatter → 状态解析（indexer）接受五态；
3. 检索/列表默认过滤草稿与 rejected，verified/approved 可见；
4. ``skill_usage`` 表（per-use 证据台账）+ ``record_skill_outcome``；
5. ``verified_evidence`` 判据计算（去重 evidence_ref / 失败反例 / sha 版本锚定）；
6. ``operations.skills.evaluate_verified`` 跨库取 raw_sha256 计算；
7. ``advance_skill_status``：candidate→verified 需证据，verified→approved 人审，approved→deprecated。
"""
from __future__ import annotations

import pytest

from sgme.data import db as db_mod
from sgme.data import skill_status, skill_usage_dao, skills_dao
from sgme.operations import skills as skills_ops
from sgme.skills import indexer


# ---------- fixtures ----------


@pytest.fixture()
def conns(tmp_path):
    """(memory.db, skills.db) 双连接：skill_usage 在 memory.db，skills 在 skills.db。"""
    mem = db_mod.connect_memory(tmp_path)
    sk = db_mod.connect_skills(tmp_path)
    yield mem, sk
    mem.close()
    sk.close()


def _rec(name: str, content: str = "正文", status: str | None = None) -> dict:
    rec = {
        "name": name,
        "sha256": "sha-" + name,
        "description": f"技能 {name}",
        "tags": ["skill"],
        "category": "test",
        "version": "1.0.0",
        "pattern": "manual",
        "source": "git",
        "origin_path": f"/tmp/{name}/SKILL.md",
        "content": content,
    }
    if status is not None:
        rec["status"] = status
    return rec


def _raw_sha(sk, name: str) -> str:
    return sk.execute("SELECT raw_sha256 FROM skills WHERE name=?", (name,)).fetchone()[0]


# ---------- 1. 状态白名单与迁移 ----------


class TestStatusMachine:
    def test_valid_statuses_cover_five_states_and_legacy(self):
        assert {
            "candidate", "verified", "approved", "rejected", "deprecated",
        } <= set(skill_status.VALID_STATUSES)
        # 2.0 存量两态继续合法（active 建表默认 / tombstone 墓碑）
        assert {"active", "tombstone"} <= set(skill_status.VALID_STATUSES)

    def test_retrievable_excludes_drafts_and_rejected(self):
        assert set(skill_status.RETRIEVABLE_STATUSES) == {"active", "verified", "approved"}
        assert "candidate" in skill_status.DRAFT_STATUSES
        assert "rejected" in skill_status.INACTIVE_STATUSES
        assert not skill_status.is_retrievable("candidate")
        assert not skill_status.is_retrievable("rejected")
        assert skill_status.is_retrievable("verified")

    def test_illegal_transition_rejected(self):
        # candidate 不能直接 approved（必须先 verified）
        with pytest.raises(ValueError):
            skill_status.validate_transition("candidate", "approved")
        # approved 不能回 candidate
        with pytest.raises(ValueError):
            skill_status.validate_transition("approved", "candidate")
        # 合法链
        assert skill_status.validate_transition("candidate", "verified") == "verified"
        assert skill_status.validate_transition("verified", "approved") == "approved"
        assert skill_status.validate_transition("candidate", "rejected") == "rejected"
        assert skill_status.validate_transition("approved", "deprecated") == "deprecated"

    def test_unknown_status_value_rejected(self):
        with pytest.raises(ValueError):
            skill_status.validate_status("galaxy")

    def test_set_status_enforces_transition(self, conns):
        _, sk = conns
        skills_dao.upsert_skill(sk, _rec("alpha", status="candidate"))
        # candidate → verified 合法
        assert skills_dao.set_status(sk, "alpha", "verified") is True
        # verified → candidate 非法
        with pytest.raises(ValueError):
            skills_dao.set_status(sk, "alpha", "candidate")
        # 同值幂等
        assert skills_dao.set_status(sk, "alpha", "verified") is True

    def test_set_status_legacy_active_can_enter_machine(self, conns):
        _, sk = conns
        skills_dao.upsert_skill(sk, _rec("beta"))  # 默认 active
        assert skills_dao.set_status(sk, "beta", "candidate") is True
        assert skills_dao.set_status(sk, "beta", "verified") is True


# ---------- 2. frontmatter 解析 ----------


class TestIndexerStatus:
    @pytest.mark.parametrize("status", ["candidate", "verified", "approved", "rejected"])
    def test_status_from_meta_accepts_five_states(self, status):
        assert indexer._status_from_meta({"status": status}) == status

    def test_invalid_status_falls_back_active(self):
        assert indexer._status_from_meta({"status": "galaxy"}) == "active"


# ---------- 3. 检索默认不返回草稿 ----------


class TestRetrievalFilter:
    def _seed(self, sk):
        skills_dao.upsert_skill(sk, _rec("s-active", "蓝绿发布 旧技能", status="active"))
        skills_dao.upsert_skill(sk, _rec("s-verified", "蓝绿发布 已验证技能", status="verified"))
        skills_dao.upsert_skill(sk, _rec("s-approved", "蓝绿发布 已批准技能", status="approved"))
        skills_dao.upsert_skill(sk, _rec("s-candidate", "蓝绿发布 草稿技能", status="candidate"))
        skills_dao.upsert_skill(sk, _rec("s-rejected", "蓝绿发布 被拒技能", status="rejected"))

    def test_fts_search_hides_drafts_and_rejected(self, conns):
        _, sk = conns
        self._seed(sk)
        names = {r["name"] for r in skills_dao.fts_search(sk, "蓝绿发布", limit=20)}
        assert {"s-active", "s-verified", "s-approved"} <= names
        assert "s-candidate" not in names
        assert "s-rejected" not in names

    def test_list_skills_hides_drafts_by_default(self, conns):
        _, sk = conns
        self._seed(sk)
        names = {r["name"] for r in skills_dao.list_skills(sk)}
        assert {"s-active", "s-verified", "s-approved"} <= names
        assert "s-candidate" not in names
        assert "s-rejected" not in names
        # 管理面可显式带上草稿
        with_drafts = {
            r["name"] for r in skills_dao.list_skills(sk, include_drafts=True)
        }
        assert "s-candidate" in with_drafts


# ---------- 4. skill_usage 证据台账 ----------


class TestSkillUsageLedger:
    def test_skill_usage_table_created(self, conns):
        mem, _ = conns
        cols = {r[1] for r in mem.execute("PRAGMA table_info(skill_usage)")}
        assert {"usage_id", "skill", "raw_sha256", "outcome", "evidence_ref",
                "created_at"} <= cols

    def test_record_outcome_and_query(self, conns):
        mem, _ = conns
        skill_usage_dao.record_skill_outcome(
            mem, "alpha", "success", evidence_ref="task-1", raw_sha256="sha1"
        )
        skill_usage_dao.record_skill_outcome(
            mem, "alpha", "failure", evidence_ref="task-2", raw_sha256="sha1"
        )
        rows = skill_usage_dao.query_skill_outcomes(mem, skill="alpha")
        assert [r["outcome"] for r in rows] == ["success", "failure"] or [
            r["outcome"] for r in rows
        ] == ["failure", "success"]
        assert {r["evidence_ref"] for r in rows} == {"task-1", "task-2"}

    def test_invalid_outcome_rejected(self, conns):
        mem, _ = conns
        with pytest.raises(ValueError):
            skill_usage_dao.record_skill_outcome(
                mem, "alpha", "maybe", evidence_ref="t", raw_sha256="sha1"
            )

    def test_verified_needs_three_distinct_evidence(self, conns):
        mem, _ = conns
        for i in range(2):
            skill_usage_dao.record_skill_outcome(
                mem, "alpha", "success", evidence_ref=f"task-{i}", raw_sha256="sha1"
            )
        st = skill_usage_dao.verified_evidence(mem, "alpha", raw_sha256="sha1")
        assert st["eligible"] is False
        assert st["distinct_evidence"] == 2
        skill_usage_dao.record_skill_outcome(
            mem, "alpha", "success", evidence_ref="task-2", raw_sha256="sha1"
        )
        st = skill_usage_dao.verified_evidence(mem, "alpha", raw_sha256="sha1")
        assert st["eligible"] is True
        assert st["distinct_evidence"] == 3

    def test_duplicate_evidence_ref_counts_once(self, conns):
        mem, _ = conns
        for _ in range(3):
            skill_usage_dao.record_skill_outcome(
                mem, "alpha", "success", evidence_ref="same-task", raw_sha256="sha1"
            )
        st = skill_usage_dao.verified_evidence(mem, "alpha", raw_sha256="sha1")
        assert st["distinct_evidence"] == 1
        assert st["eligible"] is False

    def test_failure_counterexample_blocks_verified(self, conns):
        mem, _ = conns
        for i in range(3):
            skill_usage_dao.record_skill_outcome(
                mem, "alpha", "success", evidence_ref=f"task-{i}", raw_sha256="sha1"
            )
        skill_usage_dao.record_skill_outcome(
            mem, "alpha", "failure", evidence_ref="task-bad", raw_sha256="sha1"
        )
        st = skill_usage_dao.verified_evidence(mem, "alpha", raw_sha256="sha1")
        assert st["eligible"] is False
        assert st["failure_count"] == 1

    def test_sha_version_anchor_resets_count(self, conns):
        mem, _ = conns
        for i in range(3):
            skill_usage_dao.record_skill_outcome(
                mem, "alpha", "success", evidence_ref=f"task-{i}", raw_sha256="sha-old"
            )
        st = skill_usage_dao.verified_evidence(mem, "alpha", raw_sha256="sha-new")
        assert st["distinct_evidence"] == 0
        assert st["eligible"] is False


# ---------- 5. 跨库 evaluate_verified / advance ----------


class TestEvaluateAndAdvance:
    def _seed_skill(self, sk, name="alpha", status="candidate"):
        skills_dao.upsert_skill(sk, _rec(name, content=f"{name} 正文", status=status))
        return _raw_sha(sk, name)

    def test_evaluate_verified_uses_current_raw_sha(self, conns):
        mem, sk = conns
        sha = self._seed_skill(sk)
        for i in range(3):
            skill_usage_dao.record_skill_outcome(
                mem, "alpha", "success", evidence_ref=f"task-{i}", raw_sha256=sha
            )
        res = skills_ops.evaluate_verified(sk, mem, "alpha")
        assert res.ok, res
        assert res.data["eligible"] is True
        assert res.data["raw_sha256"] == sha
        assert res.data["distinct_evidence"] == 3

    def test_evaluate_verified_unknown_skill(self, conns):
        mem, sk = conns
        res = skills_ops.evaluate_verified(sk, mem, "nope")
        assert res.ok is False
        assert res.error_code == "ERR_NOT_FOUND"

    def test_advance_candidate_to_verified_requires_evidence(self, conns):
        mem, sk = conns
        self._seed_skill(sk)
        res = skills_ops.advance_skill_status(sk, mem, "alpha", "verified")
        assert res.ok is False
        # 状态未动
        assert skills_dao.get_skill(sk, "alpha")["status"] == "candidate"

    def test_advance_full_chain(self, conns):
        mem, sk = conns
        sha = self._seed_skill(sk)
        for i in range(3):
            skill_usage_dao.record_skill_outcome(
                mem, "alpha", "success", evidence_ref=f"task-{i}", raw_sha256=sha
            )
        assert skills_ops.advance_skill_status(sk, mem, "alpha", "verified").ok
        assert skills_dao.get_skill(sk, "alpha")["status"] == "verified"
        assert skills_ops.advance_skill_status(sk, mem, "alpha", "approved").ok
        assert skills_dao.get_skill(sk, "alpha")["status"] == "approved"
        assert skills_ops.advance_skill_status(sk, mem, "alpha", "deprecated").ok
        assert skills_dao.get_skill(sk, "alpha")["status"] == "deprecated"

    def test_advance_illegal_transition(self, conns):
        mem, sk = conns
        self._seed_skill(sk, status="approved")
        res = skills_ops.advance_skill_status(sk, mem, "alpha", "candidate")
        assert res.ok is False
        assert skills_dao.get_skill(sk, "alpha")["status"] == "approved"
