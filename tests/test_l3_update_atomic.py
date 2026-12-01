"""T-458：L3 update/merge 原子化（store + archive 同事务）回归。

背景（0930 审查 P1-2，2026-12-02 对账登记 T-458）：
``_update_memory`` / ``_merge_memory`` 此前先 ``_store_memory``（自带
BEGIN…COMMIT）再 ``memory_dao.archive_memory``（另一个独立事务）。两步之间没有
外层事务也没有补偿：archive 失败时新行已提交、旧行仍在 → 新旧并存；重试提炼
再插一条新行，重复只会越滚越多。

修复口径：data 层新增 ``memory_dao.transaction`` 跨 DAO 事务；``insert_memory``
/ ``archive_memory`` 支持 ``commit=False``（不再各自 BEGIN/COMMIT）。update /
merge 把 store + archive 包进同一事务，archive 抛异常 → 新行一并回滚。

本文件断言一律打 memories / memory_archive 表：
1. update 归档失败 → 新行不残留、旧行保持 active；
2. merge 归档失败 → 合并行不残留、全部候选保持 active；
3. 事务助手：commit=False 组合写入可整体回滚 / 成功后一并可见；
4. 成功路径的向量回填发生在**事务提交之后**（embed 内部会 commit，不能进事务）。
"""

from __future__ import annotations

import copy

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.engine import l3_adjudicate


@pytest.fixture
def cfg():
    """deepcopy：避免改动进程内默认配置对象。"""
    return copy.deepcopy(sgme_config.load_config())


@pytest.fixture
def mem_conn(tmp_path, cfg):
    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


# ---------- 夹具 ----------

def _seed(conn, content: str, dims: list[str] | None = None) -> str:
    return memory_dao.insert_memory(
        conn,
        content=content,
        memory_type="persona",
        priority=60,
        time_velocity="static",
        ttl_days=None,
        dimension_ids=dims or ["goals"],
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def _new(content: str, dims: list[str] | None = None) -> dict:
    return {
        "content": content,
        "dimension_ids": dims or ["goals"],
        "memory_type": "persona",
        "priority": 80,
        "time_velocity": "static",
    }


def _contents(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT content FROM memories ORDER BY content")]


def _active_ids(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT memory_id FROM memories")}


def _archive_ids(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT memory_id FROM memory_archive")]


def _boom(*args, **kwargs):
    raise RuntimeError("archive 模拟失败（磁盘/触发器异常）")


# ---------- 1. update：归档失败 → 新行不残留 ----------

def test_update_archive_failure_rolls_back_new_row(mem_conn, cfg, monkeypatch):
    old = _seed(mem_conn, "服务端口固定 9910")
    monkeypatch.setattr(memory_dao, "archive_memory", _boom)

    with pytest.raises(RuntimeError, match="archive 模拟失败"):
        l3_adjudicate._update_memory(
            mem_conn, _new("端口改成 9920"), old,
            cfg["dimensions"], source_ref="session:1", cfg=cfg,
        )

    # 关键不变式：store 与 archive 要么都成功、要么都不发生
    assert _contents(mem_conn) == ["服务端口固定 9910"]
    assert _active_ids(mem_conn) == {old}
    assert _archive_ids(mem_conn) == []


# ---------- 2. merge：归档失败 → 合并行不残留、候选全部保持 active ----------

def test_merge_archive_failure_rolls_back_merged_row(mem_conn, cfg, monkeypatch):
    c1 = _seed(mem_conn, "候选一：端口 9910")
    c2 = _seed(mem_conn, "候选二：只监听回环")
    monkeypatch.setattr(memory_dao, "archive_memory", _boom)

    with pytest.raises(RuntimeError, match="archive 模拟失败"):
        l3_adjudicate._merge_memory(
            mem_conn, _new("新记忆"), [c1, c2], "合并后的并集正文",
            cfg["dimensions"], source_ref="session:2", cfg=cfg,
        )

    assert _contents(mem_conn) == ["候选一：端口 9910", "候选二：只监听回环"]
    assert _active_ids(mem_conn) == {c1, c2}
    assert _archive_ids(mem_conn) == []


# ---------- 3. memory_dao.transaction：跨 DAO 组合写入的事务边界 ----------

def test_transaction_rolls_back_composite_writes(mem_conn):
    old = _seed(mem_conn, "旧行")

    with pytest.raises(RuntimeError, match="组合动作失败"), memory_dao.transaction(mem_conn):
        mid = memory_dao.insert_memory(
            mem_conn, content="新行", memory_type="persona", priority=50,
            time_velocity="static", ttl_days=None, dimension_ids=["goals"],
            commit=False,
        )
        memory_dao.archive_memory(mem_conn, old, superseded_by=mid, commit=False)
        raise RuntimeError("组合动作失败")

    assert _contents(mem_conn) == ["旧行"]
    assert _active_ids(mem_conn) == {old}
    assert _archive_ids(mem_conn) == []
    assert mem_conn.in_transaction is False  # 事务已收尾，连接可继续使用


def test_transaction_commit_makes_both_writes_visible(mem_conn):
    old = _seed(mem_conn, "旧行")

    with memory_dao.transaction(mem_conn):
        mid = memory_dao.insert_memory(
            mem_conn, content="新行", memory_type="persona", priority=50,
            time_velocity="static", ttl_days=None, dimension_ids=["goals"],
            commit=False,
        )
        assert memory_dao.archive_memory(
            mem_conn, old, superseded_by=mid, commit=False,
        ) is True

    assert _contents(mem_conn) == ["新行"]
    assert _active_ids(mem_conn) == {mid}
    assert _archive_ids(mem_conn) == [old]
    row = mem_conn.execute(
        "SELECT superseded_by FROM memory_archive WHERE memory_id=?", (old,)
    ).fetchone()
    assert row["superseded_by"] == mid
    assert mem_conn.in_transaction is False


# ---------- 4. 成功路径：向量回填在事务提交之后 ----------

def test_update_backfills_vector_after_commit(mem_conn, cfg, monkeypatch):
    old = _seed(mem_conn, "旧内容")
    calls: list[tuple] = []

    def fake_backfill(conn, memory_id, content, cfg_arg):
        calls.append((memory_id, content, conn.in_transaction))
        return True

    monkeypatch.setattr(l3_adjudicate, "_backfill_memory_vector", fake_backfill)

    new_id = l3_adjudicate._update_memory(
        mem_conn, _new("新内容"), old,
        cfg["dimensions"], source_ref="session:3", cfg=cfg,
    )

    assert calls == [(new_id, "新内容", False)], (
        "向量回填必须在事务提交后执行（embed→upsert_vector 内部会 commit）"
    )
    assert _active_ids(mem_conn) == {new_id}
