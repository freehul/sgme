# -*- coding: utf-8 -*-
"""T-474：``scope=agent`` 写侧鉴权 + 读侧注入/检索按 ``owner_role_id`` 硬过滤。

设计总纲 §10.10 权限模型：
- 写：``scope=agent`` 的 ``owner_role_id`` 必填；必须等于调用方 active-role；
  不一致 → 422（``ERR_ROLE_SCOPE``）。批量 / 外部工具须 admin key + 显式 owner。
- 写：非 agent scope 携带 ``owner_role_id`` 属「猜测性归属」→ 拒绝。
- 读：注入与检索在 SQL 层按 ``owner_role_id = 当前角色`` 过滤；无角色时
  不返回任何 scope=agent 记忆（不裸传别人角色的基线与流水）。

覆盖：
1. ``scope_guard.validate_agent_scope_write`` 六种判定；
2. ``memory_dao.insert_memory(enforce_scope=True)`` 落库前拦截；
3. L2 管线 ``persist_memories`` 写前丢弃无主 agent 单元并计数（不炸整块）；
4. inject（I2/I3）按角色隔离；无角色不注入；
5. search（memory 层）按角色隔离；无角色不返回 agent 条目；
6. care 角色流水写入（admin 显式 owner）不受 active-role 不一致影响。
"""
from __future__ import annotations

import sqlite3
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from sgme import config as sgme_config
from sgme.care import roles as roles_mod
from sgme.data import db as db_mod
from sgme.data import memory_dao, scope_guard
from sgme.engine import i1_gen, pipeline, refine as refine_mod
from sgme.operations import care as care_ops
from sgme.operations.inject import inject as inject_operation
from sgme.operations.search import search as search_operation


# ---------- fixtures ----------


@pytest.fixture
def cfg():
    c = sgme_config.load_config()
    c["paths"]["raw_dir"] = None
    c["inject"]["last_mentions"]["enabled"] = False
    # 向量关：本组只验 SQL 过滤，不出网
    c.setdefault("search", {}).setdefault("vector", {})["enabled"] = False
    return c


@pytest.fixture
def env(tmp_path, cfg, monkeypatch):
    """隔离 DATA_DIR / ROLES_DIR，建三库；返回 (cfg, mem, sess)。"""
    data_dir = tmp_path / "data"
    monkeypatch.setattr(sgme_config, "DATA_DIR", data_dir)
    monkeypatch.setattr(sgme_config, "ROLES_DIR", tmp_path / "roles")
    monkeypatch.setattr(sgme_config, "RAW_DIR", tmp_path / "raw")
    mem, sess, wiki = db_mod.init_databases(data_dir)
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    yield cfg, mem, sess
    for c in (mem, sess, wiki):
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture(autouse=True)
def _reset_i1_cache(monkeypatch):
    monkeypatch.setattr(i1_gen, "_I1_CACHE", OrderedDict())


def _set_role(role_id: str | None) -> None:
    """写/清 active_role 运行数据（同 HTTP 端点的落盘位置）。"""
    if role_id is None:
        roles_mod.clear_active_role(sgme_config.DATA_DIR)
    else:
        roles_mod.set_active_role(role_id, sgme_config.DATA_DIR)


def _mem(
    mem_conn: sqlite3.Connection,
    content: str,
    *,
    scope: str | None = None,
    owner: str | None = None,
    dims: list[str] | None = None,
    memory_type: str = "persona",
) -> str:
    extra = {}
    if scope is not None:
        extra["scope"] = scope
    if owner is not None:
        extra["owner_role_id"] = owner
    return memory_dao.insert_memory(
        mem_conn,
        content=content,
        memory_type=memory_type,
        priority=90,
        time_velocity="static",
        ttl_days=None,
        dimension_ids=dims or ["identity"],
        extra=extra or None,
    )


def _items(data: dict) -> list[str]:
    return [it.get("content", "") for b in data.get("blocks") or [] for it in b.get("items") or []]


# ---------- 1. 写侧判定 ----------


class TestWriteGuard:
    def test_agent_scope_without_owner_rejected(self):
        with pytest.raises(scope_guard.ScopeViolation) as ei:
            scope_guard.validate_agent_scope_write(
                {"scope": "agent"}, active_role="role-a", is_admin=False
            )
        assert ei.value.reason == "role_required"
        assert ei.value.error_code == scope_guard.ERR_ROLE_SCOPE

    def test_agent_scope_without_active_role_rejected(self):
        with pytest.raises(scope_guard.ScopeViolation) as ei:
            scope_guard.validate_agent_scope_write(
                {"scope": "agent", "owner_role_id": "role-a"},
                active_role=None,
                is_admin=False,
            )
        assert ei.value.reason == "role_missing"

    def test_agent_scope_owner_mismatch_rejected(self):
        with pytest.raises(scope_guard.ScopeViolation) as ei:
            scope_guard.validate_agent_scope_write(
                {"scope": "agent", "owner_role_id": "role-b"},
                active_role="role-a",
                is_admin=False,
            )
        assert ei.value.reason == "role_mismatch"

    def test_agent_scope_owner_matches_active_ok(self):
        scope_guard.validate_agent_scope_write(
            {"scope": "agent", "owner_role_id": "role-a"},
            active_role="role-a",
            is_admin=False,
        )

    def test_agent_scope_admin_may_write_any_owner(self):
        # 批量 / 外部工具：admin key + 显式 owner，不要求等于当前 active-role
        scope_guard.validate_agent_scope_write(
            {"scope": "agent", "owner_role_id": "role-z"},
            active_role="role-a",
            is_admin=True,
        )
        scope_guard.validate_agent_scope_write(
            {"scope": "agent", "owner_role_id": "role-z"},
            active_role=None,
            is_admin=True,
        )

    def test_non_agent_scope_with_owner_rejected(self):
        with pytest.raises(scope_guard.ScopeViolation) as ei:
            scope_guard.validate_agent_scope_write(
                {"scope": "user", "owner_role_id": "role-a"},
                active_role="role-a",
                is_admin=False,
            )
        assert ei.value.reason == "owner_not_allowed"
        # scope 缺失 / 非 agent 且无 owner → 放行（存量与普通写入零影响）
        scope_guard.validate_agent_scope_write({}, active_role=None)
        scope_guard.validate_agent_scope_write({"scope": "project"}, active_role=None)


class TestInsertGuard:
    def test_insert_rejects_agent_scope_without_owner(self, env):
        _, mem, _ = env
        with pytest.raises(scope_guard.ScopeViolation):
            memory_dao.insert_memory(
                mem,
                content="我（助手）今天有点难过",
                memory_type="episodic",
                priority=50,
                time_velocity="dynamic",
                ttl_days=None,
                dimension_ids=[],
                extra={"scope": "agent"},
                enforce_scope=True,
                active_role="role-a",
            )

    def test_insert_accepts_matching_owner(self, env):
        _, mem, _ = env
        mid = memory_dao.insert_memory(
            mem,
            content="角色 a 的流水",
            memory_type="episodic",
            priority=50,
            time_velocity="dynamic",
            ttl_days=None,
            dimension_ids=[],
            extra={"scope": "agent", "owner_role_id": "role-a"},
            enforce_scope=True,
            active_role="role-a",
        )
        row = mem.execute(
            "select scope, owner_role_id from memories where memory_id=?", (mid,)
        ).fetchone()
        assert (row["scope"], row["owner_role_id"]) == ("agent", "role-a")

    def test_insert_default_is_backward_compatible(self, env):
        """不传 enforce_scope（旧调用方/夹具）行为不变——校验只在写链路显式启用。"""
        _, mem, _ = env
        mid = memory_dao.insert_memory(
            mem,
            content="夹具写入",
            memory_type="episodic",
            priority=50,
            time_velocity="dynamic",
            ttl_days=None,
            dimension_ids=[],
            extra={"scope": "agent", "owner_role_id": "role-x"},
        )
        assert mid


# ---------- 2. 写链路（L2 管线）---------


class TestPipelineWriteChain:
    def _result(self, memories: list[dict]) -> refine_mod.RefineResult:
        return refine_mod.RefineResult(file_id="f-scope", memories=memories)

    def test_persist_drops_agent_unit_without_active_role(self, env, monkeypatch):
        cfg, mem, _ = env
        _set_role(None)
        captured: dict = {}

        def fake_resolve(memories, *a, **k):
            captured["memories"] = list(memories)
            return SimpleNamespace(
                error=None, stored=[], confirmed=[], pending_evidence=[],
                skipped=[], updated=[], merged=[], archived=[],
                prompt_meta={}, local_decisions=0, precondition_downgraded=0,
                soft_skipped=0,
            )

        monkeypatch.setattr(pipeline.l15_mod, "resolve_conflicts", fake_resolve)
        rr = self._result([
            {"content": "普通用户事实", "dimension_ids": ["identity"]},
            {"content": "助手无角色时自述", "dimension_ids": ["identity"],
             "scope": "agent", "owner_role_id": "role-a"},
        ])
        stats = pipeline.persist_memories(rr, mem, cfg)
        assert [m["content"] for m in captured["memories"]] == ["普通用户事实"]
        assert stats.get("scope_rejected") == 1
        assert rr.memories and len(rr.memories) == 1

    def test_persist_keeps_agent_unit_matching_active_role(self, env, monkeypatch):
        cfg, mem, _ = env
        _set_role("role-a")
        captured: dict = {}

        def fake_resolve(memories, *a, **k):
            captured["memories"] = list(memories)
            return SimpleNamespace(
                error=None, stored=[], confirmed=[], pending_evidence=[],
                skipped=[], updated=[], merged=[], archived=[],
                prompt_meta={}, local_decisions=0, precondition_downgraded=0,
                soft_skipped=0,
            )

        monkeypatch.setattr(pipeline.l15_mod, "resolve_conflicts", fake_resolve)
        rr = self._result([
            {"content": "角色 a 的自述", "dimension_ids": ["identity"],
             "scope": "agent", "owner_role_id": "role-a"},
        ])
        stats = pipeline.persist_memories(rr, mem, cfg)
        assert [m["content"] for m in captured["memories"]] == ["角色 a 的自述"]
        assert stats.get("scope_rejected") == 0


# ---------- 3. 读侧：注入 ----------


class TestInjectReadFilter:
    def _seed(self, mem):
        _mem(mem, "用户面事实", scope="user")
        _mem(mem, "角色 A 的流水", scope="agent", owner="role-a",
             memory_type="episodic")
        _mem(mem, "角色 B 的流水", scope="agent", owner="role-b",
             memory_type="episodic")

    def test_inject_only_own_role_agent_rows(self, env):
        cfg, mem, _ = env
        self._seed(mem)
        _set_role("role-a")
        res = inject_operation(mem, cfg, profile="i1i2i3",
                               custom_filter={"dimensions": ["identity"], "limit": 10})
        assert res.ok, res
        items = _items(res.data)
        assert any("用户面事实" in t for t in items)
        assert any("角色 A 的流水" in t for t in items)
        assert not any("角色 B 的流水" in t for t in items)

    def test_inject_no_role_drops_all_agent_rows(self, env):
        cfg, mem, _ = env
        self._seed(mem)
        _set_role(None)
        res = inject_operation(mem, cfg, profile="i1i2i3",
                               custom_filter={"dimensions": ["identity"], "limit": 10})
        assert res.ok, res
        items = _items(res.data)
        assert any("用户面事实" in t for t in items)
        assert not any("角色 A 的流水" in t for t in items)
        assert not any("角色 B 的流水" in t for t in items)

    def test_inject_explicit_role_id_overrides_active_role(self, env):
        cfg, mem, _ = env
        self._seed(mem)
        _set_role("role-a")
        res = inject_operation(mem, cfg, profile="i1i2i3", role_id="role-b",
                               custom_filter={"dimensions": ["identity"], "limit": 10})
        assert res.ok, res
        items = _items(res.data)
        assert any("角色 B 的流水" in t for t in items)
        assert not any("角色 A 的流水" in t for t in items)


# ---------- 4. 读侧：检索 ----------


class TestSearchReadFilter:
    def _seed(self, mem):
        _mem(mem, "蓝绿发布流程", scope="user")
        _mem(mem, "蓝绿发布助手自述 A", scope="agent", owner="role-a")
        _mem(mem, "蓝绿发布助手自述 B", scope="agent", owner="role-b")

    def _contents(self, res) -> list[str]:
        assert res.ok, res
        return [r.get("content", "") for r in (res.data or {}).get("results") or []]

    def test_search_only_own_role_agent_rows(self, env):
        cfg, mem, sess = env
        self._seed(mem)
        _set_role("role-a")
        res = search_operation(mem, sess, cfg, query="蓝绿发布", scopes=["memory"], limit=10)
        got = self._contents(res)
        assert any("蓝绿发布流程" in c for c in got)
        assert any("自述 A" in c for c in got)
        assert not any("自述 B" in c for c in got)

    def test_search_no_role_drops_agent_rows(self, env):
        cfg, mem, sess = env
        self._seed(mem)
        _set_role(None)
        res = search_operation(mem, sess, cfg, query="蓝绿发布", scopes=["memory"], limit=10)
        got = self._contents(res)
        assert any("蓝绿发布流程" in c for c in got)
        assert not any("自述 A" in c for c in got)
        assert not any("自述 B" in c for c in got)


# ---------- 5. 角色流水写入（admin 显式 owner）---------


class TestCareRoleStreamWrite:
    def test_care_write_allowed_even_if_active_role_differs(self, env, tmp_path, monkeypatch):
        """admin 端点显式传 role_id = 显式 owner，不要求等于 active-role。"""
        cfg, mem, _ = env
        # 建角色卡（care_ops.create_role 落 ROLES_DIR 下的角色 json）
        rd = tmp_path / "roles"
        rd.mkdir(parents=True, exist_ok=True)
        created = care_ops.create_role("role-a", {"name": "role-a", "description": "测试"})
        assert created.ok, created
        _set_role("role-b")  # active 是另一个角色
        res = care_ops.record_role_experience("role-a", "今天很高兴", mem)
        assert res.ok, res
        row = mem.execute(
            "select scope, owner_role_id from memories where memory_id=?",
            (res.data["memory_id"],),
        ).fetchone()
        assert (row["scope"], row["owner_role_id"]) == ("agent", "role-a")
