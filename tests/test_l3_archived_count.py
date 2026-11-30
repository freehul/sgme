"""L3 归档记账必须与实际归档行数一致（可观测性回归）。

背景（2026-11-30 真链路实测）：一次 ``action=update`` 的裁决带了 5 个
``candidate_ids``，但 ``_update_memory`` 只归档 ``candidate_ids[0]``；落库分支却
``result.archived.extend(decision.candidate_ids)`` 把 5 个全记了 → API/日志报
``archived: 5``，``memory_archive`` 实际只新增 1 行。运维按 ``archived`` 判断
「归档了几条旧记忆」会被误导。

本文件断言一律打 ``memory_archive`` 表 + ``result.archived``：
1. update 带 3 个 candidate_ids → ``result.archived`` 长度 1 且等于
   ``candidate_ids[0]``，``memory_archive`` 实际只增 1 行（其余候选保持 active）；
2. merge 带 2 个候选 → ``result.archived`` 长度 2，``memory_archive`` 增 2 行
   （``_merge_memory`` 归档全部候选，记账理应全记，锁住现有正确行为）。
"""

from __future__ import annotations

import copy
import json

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.engine import l3_adjudicate


@pytest.fixture
def cfg():
    """deepcopy：本文件会改 l3 段开关，不能污染进程内默认配置对象。"""
    return copy.deepcopy(sgme_config.load_config())


@pytest.fixture
def mem_conn(tmp_path, cfg):
    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


# ---------- 夹具 ----------

def _base_cfg(cfg: dict) -> dict:
    """关掉向量预筛（候选池走维度 OR，排除无关链路干扰）。"""
    cfg["l3_adjudicate"] = {"prescreen": None}
    return cfg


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


def _patch_llm(monkeypatch, decisions: list[dict]):
    body = json.dumps(decisions)

    def fake_call(llm_cfg, prompt, chain_name="refinement", client=None):
        return body, "fake-provider", {"prompt_tokens": 10}

    monkeypatch.setattr(l3_adjudicate.llm_chain, "call_with_fallback", fake_call)


def _archive_rows(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT memory_id, superseded_by FROM memory_archive ORDER BY memory_id"
    ).fetchall()
    return [dict(r) for r in rows if "memory_id" in r.keys()]


def _active_ids(conn) -> set[str]:
    # lifecycle 未判定时为 NULL（注入谓词按 active 兜底），排除 archived 即可
    rows = conn.execute(
        "SELECT memory_id FROM memories "
        "WHERE lifecycle IS NULL OR lifecycle = 'active'"
    ).fetchall()
    return {r[0] for r in rows}


# ---------- 1. update：只归档第一个候选，记账也必须只有 1 条 ----------

def test_update_archived_accounting_matches_actual_archive_rows(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    c1 = _seed(mem_conn, "旧记忆一：服务端口固定 9910")
    c2 = _seed(mem_conn, "旧记忆二：服务端口曾临时改为 9915")
    c3 = _seed(mem_conn, "旧记忆三：服务端口文档里写过 9910")
    new_content = "服务端口改为 9920"
    union = "服务端口改为 9920（旧记录里曾出现 9910 / 9915）"
    _patch_llm(monkeypatch, [
        {"new_memory_index": 0, "candidate_ids": [c1, c2, c3], "action": "update",
         "merged_content": union, "reason": "模型判更新（列出多个相关候选）"},
    ])
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.updated) == 1, "update 必须放行"
    new_id = result.updated[0]

    # ---- 记账：只记实际被归档的那一个候选 ----
    assert result.archived == [c1], (
        "result.archived 必须等于实际归档的 candidate_ids[0]，"
        f"实际={result.archived!r}"
    )

    # ---- 数据库事实：memory_archive 只增 1 行，且指向 candidate_ids[0] ----
    arch = _archive_rows(mem_conn)
    assert len(arch) == 1, f"memory_archive 实际只应新增 1 行，实际 {len(arch)} 行"
    assert arch[0]["memory_id"] == c1
    assert arch[0]["superseded_by"] == new_id

    # ---- 其余候选不被归档（仍 active，可被后续召回）----
    active = _active_ids(mem_conn)
    assert c2 in active and c3 in active, "update 只替换首个候选，其余候选不应被归档"


# ---------- 2. merge：归档全部候选，记账也必须全记（锁住现有正确行为）----------

def test_merge_archived_accounting_counts_all_candidates(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    c1 = _seed(mem_conn, "旧记忆一：邮件每周一提醒")
    c2 = _seed(mem_conn, "旧记忆二：邮件提醒时间改到早八点")
    merged = "邮件提醒：每周一早八点"
    _patch_llm(monkeypatch, [
        {"new_memory_index": 0, "candidate_ids": [c1, c2], "action": "merge",
         "merged_content": merged, "reason": "模型判合并两条"},
    ])
    result = l3_adjudicate.resolve_conflicts([_new("邮件提醒统一到周一早八点")], mem_conn, cfg)

    assert len(result.merged) == 1, "merge 必须放行"
    new_id = result.merged[0]

    # ---- 记账：merge 归档全部候选，应记 2 条 ----
    assert sorted(result.archived) == sorted([c1, c2])

    # ---- 数据库事实：memory_archive 增 2 行，均指向新合并行 ----
    arch = _archive_rows(mem_conn)
    assert len(arch) == 2, f"merge 应归档 2 条候选，memory_archive 实际 {len(arch)} 行"
    assert {r["memory_id"] for r in arch} == {c1, c2}
    assert {r["superseded_by"] for r in arch} == {new_id}

    # 合并行落库（正文 = merged_content）
    row = mem_conn.execute(
        "SELECT content FROM memories WHERE memory_id = ?", (new_id,)
    ).fetchone()
    assert row is not None and row[0] == merged
