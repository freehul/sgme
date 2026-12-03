"""T-483 下一步：L3 confirm/update 归一化兑底（确定性后处理）。

回归锚点 = 2026-12-03 凌晨 v006 复测（NAS q3s8，三轮零方差）的三个目标错误样本：
- update_notes：新正文相对候选有明确增量（3000 条 + 索引页），却被判 confirm（3/3）；
- t483_c2_confirm_comfy_param：同一技术事实换语序复述（零增量），却被判 update（3/3）；
- t483_c3_confirm_clone_dir：仅路径写法（反斜杠/正斜杠）与措辞差异，却被判 update（3/3）。

本文件锁两件事：
1. `_norm_conflict_content` / `_reconcile_confirm_update` 的纯函数行为（不调 LLM）；
2. `resolve_conflicts` 的接线：LLM 动作解析后、落库前改判生效，且动作账与实际落库一致。
"""

from __future__ import annotations

import json

import httpx
import pytest

from sgme import config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.engine import l3_adjudicate

# ---------- fixtures（与 tests/test_l3_adjudicate.py 同口径） ----------

@pytest.fixture
def cfg():
    return config.load_config()


@pytest.fixture(autouse=True)
def _vector_enabled(monkeypatch):
    """出厂基线 prescreen.fallback=skip_conflict：embed 不可达会短路直接 store。
    这里 mock 掉 embed，让候选池走维度 OR 召回（本文件测的是裁决后处理，不是预筛）。"""
    from sgme.data.search import vector as vector_mod

    monkeypatch.setattr(
        vector_mod, "embed", lambda text, cfg, client=None: [1.0, 0.0, 0.0, 0.0]
    )


@pytest.fixture
def mem_conn(tmp_path, cfg):
    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


def _mock_llm_client(response_body: str) -> httpx.Client:
    def handler(req):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": response_body}}]
        })
    return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)


def _insert_existing(mem_conn, content, dim_ids):
    return memory_dao.insert_memory(
        mem_conn, content=content, memory_type="fact",
        priority=60, time_velocity="static", ttl_days=None,
        dimension_ids=dim_ids,
        created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
    )


# ---------- 上轮真实样本（v006 三轮锚点） ----------

#: update_notes：候选 + 明确增量（3000 条 + 主题索引页）→ 应为 update
UPDATE_NOTES_CAND = "用户用双链笔记软件记笔记"
UPDATE_NOTES_NEW = "用户用双链笔记软件记笔记，已积累 3000 条并建了主题索引页"

#: C2：同一技术事实换语序复述，零增量 → 应为 confirm
C2_CAND = "动态组合在 ComfyUI 的 API 中通过扁平键 sign_mode.fill 传参，修正转换逻辑后重跑测试"
C2_NEW = "ComfyUI 的动态组合通过扁平键 sign_mode.fill 传参，修正转换逻辑后重跑测试"

#: C3：同一目录约定，反斜杠/正斜杠两种写法 + 「时」的措辞差异 → 应为 confirm
C3_CAND = r"用户的 GitHub 源码本地克隆目录约定为 D:\work\repo-cache，clone 时用浅克隆"
C3_NEW = "用户的 GitHub 源码本地克隆目录约定为 /d/work/repo-cache，clone 用浅克隆"


# ---------- _norm_conflict_content ----------

def test_norm_conflict_content_folds_fullwidth_and_punct():
    """全角→半角、空白/标点去除、英文小写。"""
    assert l3_adjudicate._norm_conflict_content("ＡＢＣ　１２３，。！") == "abc123"


def test_norm_conflict_content_unifies_backslash_and_msys_drive_path():
    """Windows 盘符路径两种写法归一为同一串（C3 样本的关键归一化）。"""
    assert (
        l3_adjudicate._norm_conflict_content(r"目录 D:\work\repo-cache")
        == l3_adjudicate._norm_conflict_content("目录 /d/work/repo-cache")
    )
    assert "d:/work/repo-cache" in l3_adjudicate._norm_conflict_content(C3_CAND)


# ---------- _reconcile_confirm_update：三个真实锚点 ----------

def test_reconcile_confirm_to_update_for_update_notes_increment():
    """update_notes：模型判 confirm，但新正文是候选严格超集（有增量）→ update。"""
    action, candidate_ids, note = l3_adjudicate._reconcile_confirm_update(
        "confirm", UPDATE_NOTES_NEW,
        [{"memory_id": "pool-update_notes", "content": UPDATE_NOTES_CAND}],
    )
    assert action == "update"
    assert candidate_ids == ["pool-update_notes"]
    assert note  # 留痕：改判理由非空


def test_reconcile_update_to_confirm_for_c2_paraphrase():
    """C2：模型判 update，但归一化后与候选等价（仅语序/措辞）→ confirm 单候选。"""
    action, candidate_ids, note = l3_adjudicate._reconcile_confirm_update(
        "update", C2_NEW,
        [{"memory_id": "pool-t483-c2-comfy-param", "content": C2_CAND}],
    )
    assert action == "confirm"
    assert candidate_ids == ["pool-t483-c2-comfy-param"]
    assert note


def test_reconcile_update_to_confirm_for_c3_path_separator():
    """C3：模型判 update，但仅路径写法/措辞差异 → confirm 单候选。"""
    action, candidate_ids, note = l3_adjudicate._reconcile_confirm_update(
        "update", C3_NEW,
        [{"memory_id": "pool-t483-c3-clone-dir", "content": C3_CAND}],
    )
    assert action == "confirm"
    assert candidate_ids == ["pool-t483-c3-clone-dir"]
    assert note


# ---------- 自造边界 ----------

def test_reconcile_punct_only_difference_is_confirm():
    """纯标点/空白差异（归一化后完全相同）→ update 改判 confirm。"""
    action, candidate_ids, _ = l3_adjudicate._reconcile_confirm_update(
        "update", "用户偏好全程中文沟通 不喜欢中英夹杂",
        [{"memory_id": "m1", "content": "用户偏好全程中文沟通，不喜欢中英夹杂"}],
    )
    assert action == "confirm"
    assert candidate_ids == ["m1"]


def test_reconcile_keeps_update_when_numbers_differ():
    """数量变化是增量（16GB → 32GB），即使措辞高度相似也不得改判 confirm。"""
    action, _, note = l3_adjudicate._reconcile_confirm_update(
        "update", "用户的主力笔记本是 32GB 内存",
        [{"memory_id": "m1", "content": "用户的主力笔记本是 16GB 内存"}],
    )
    assert action == "update"
    assert note == ""


def test_reconcile_keeps_confirm_when_candidate_unrelated():
    """模型判 confirm 但候选与正文无关 → 不动（其他情况零改判）。"""
    action, _, note = l3_adjudicate._reconcile_confirm_update(
        "confirm", "用户的 GitHub 源码本地克隆目录约定为 /d/work/repo-cache",
        [{"memory_id": "m1", "content": "用户喜欢喝凤凰单丛，偏好蜜兰香"}],
    )
    assert action == "confirm"
    assert note == ""


def test_reconcile_keeps_update_when_new_is_partial_fragment():
    """新正文只是候选的截断片段（信息更少）→ 不是等价，保持 update。"""
    action, _, note = l3_adjudicate._reconcile_confirm_update(
        "update", "用户用双链笔记软件",
        [{"memory_id": "m1", "content": "用户用双链笔记软件记笔记，已积累 3000 条并建了主题索引页"}],
    )
    assert action == "update"
    assert note == ""


def test_reconcile_confirm_superset_keeps_only_matching_candidate():
    """confirm 多候选：只保留「新正文为其严格超集」的那一个。"""
    action, candidate_ids, _ = l3_adjudicate._reconcile_confirm_update(
        "confirm", UPDATE_NOTES_NEW,
        [
            {"memory_id": "m-unrelated", "content": "用户喜欢喝凤凰单丛，偏好蜜兰香"},
            {"memory_id": "m-superset", "content": UPDATE_NOTES_CAND},
        ],
    )
    assert action == "update"
    assert candidate_ids == ["m-superset"]


def test_reconcile_update_multi_candidate_keeps_only_equivalent():
    """update 多候选：只保留归一化等价的那一个候选。"""
    action, candidate_ids, _ = l3_adjudicate._reconcile_confirm_update(
        "update", C3_NEW,
        [
            {"memory_id": "m-unrelated", "content": "用户喜欢喝凤凰单丛，偏好蜜兰香"},
            {"memory_id": "m-equivalent", "content": C3_CAND},
        ],
    )
    assert action == "confirm"
    assert candidate_ids == ["m-equivalent"]


def test_reconcile_other_actions_untouched():
    """非 confirm/update 动作原样透传（store/skip/merge/pending 不在本兑底范围）。"""
    for act in ("store", "skip", "merge", "pending_evidence"):
        action, _, note = l3_adjudicate._reconcile_confirm_update(
            act, UPDATE_NOTES_NEW,
            [{"memory_id": "m1", "content": UPDATE_NOTES_CAND}],
        )
        assert action == act
        assert note == ""


# ---------- 接线（resolve_conflicts 端到端，mock LLM） ----------

def test_resolve_conflicts_confirm_increment_becomes_update(mem_conn, cfg):
    """update_notes 场景：模型判 confirm 但正文有增量 → 最终 update 并归档旧行。"""
    old_id = _insert_existing(mem_conn, UPDATE_NOTES_CAND, ["goals"])
    new_memories = [{
        "content": UPDATE_NOTES_NEW, "dimension_ids": ["goals"],
        "memory_type": "fact", "priority": 60, "time_velocity": "static",
    }]
    body = json.dumps([{
        "new_memory_index": 0, "candidate_ids": [old_id],
        "action": "confirm", "reason": "同一事实的独立来源重复陈述，无信息增量",
    }])
    result = l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client(body),
    )
    assert result.decisions[0]["action"] == "update"
    assert result.decisions[0]["candidate_ids"] == [old_id]
    assert len(result.updated) == 1
    assert result.archived == [old_id]
    assert result.confirmed == []
    assert memory_dao.get_memory(mem_conn, old_id) is None


def test_resolve_conflicts_update_paraphrase_becomes_confirm(mem_conn, cfg):
    """C2 场景：模型判 update 但正文与候选等价 → 最终 confirm，不新增/不归档。"""
    old_id = _insert_existing(mem_conn, C2_CAND, ["skills"])
    new_memories = [{
        "content": C2_NEW, "dimension_ids": ["skills"],
        "memory_type": "fact", "priority": 50, "time_velocity": "static",
    }]
    body = json.dumps([{
        "new_memory_index": 0, "candidate_ids": [old_id],
        "action": "update", "reason": "同一事实、同一主体，新记忆信息更完整",
    }])
    result = l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client(body),
    )
    assert result.decisions[0]["action"] == "confirm"
    assert result.decisions[0]["candidate_ids"] == [old_id]
    assert result.confirmed == [old_id]
    assert result.updated == []
    assert result.archived == []
    assert memory_dao.get_memory(mem_conn, old_id) is not None


def _reconcile_runs(mem_conn) -> list[dict]:
    """取本库所有 reconcile 独立留痕记录（T-483 残余验收入口）。"""
    rows = mem_conn.execute(
        "SELECT action_counts, memories_count FROM refine_runs "
        "WHERE provider='reconcile' ORDER BY started_at"
    ).fetchall()
    return [
        {"action_counts": json.loads(r[0] or "{}"), "memories_count": r[1]}
        for r in rows
    ]


def test_reconcile_confirm_to_update_marks_item_and_writes_run(mem_conn, cfg):
    """改判 confirm→update：逐条决策/item 带标记，refine_runs 独立键可回算。"""
    old_id = _insert_existing(mem_conn, UPDATE_NOTES_CAND, ["goals"])
    new_memories = [{
        "content": UPDATE_NOTES_NEW, "dimension_ids": ["goals"],
        "memory_type": "fact", "priority": 60, "time_velocity": "static",
    }]
    body = json.dumps([{
        "new_memory_index": 0, "candidate_ids": [old_id],
        "action": "confirm", "reason": "同一事实的独立来源重复陈述",
    }])
    before = l3_adjudicate.RECONCILE_STATS["confirm_to_update"]

    result = l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client(body),
    )

    # 逐条留痕：决策项与原始 item 都带改判标记
    assert result.decisions[0]["reconcile"] == "confirm_to_update"
    assert new_memories[0]["_reconcile"] == "confirm_to_update"
    # 模块计数与落库面都能回算（action_counts 独立键，不与模型原动作混淆）
    assert l3_adjudicate.RECONCILE_STATS["confirm_to_update"] == before + 1
    runs = _reconcile_runs(mem_conn)
    assert len(runs) == 1
    assert runs[0]["action_counts"] == {"reconcile_confirm_to_update": 1}
    assert runs[0]["memories_count"] == 1


def test_reconcile_update_to_confirm_writes_run(mem_conn, cfg):
    """改判 update→confirm：同样落独立 refine_run，且模型原动作仍留在批记录。"""
    old_id = _insert_existing(mem_conn, C2_CAND, ["skills"])
    new_memories = [{
        "content": C2_NEW, "dimension_ids": ["skills"],
        "memory_type": "fact", "priority": 50, "time_velocity": "static",
    }]
    body = json.dumps([{
        "new_memory_index": 0, "candidate_ids": [old_id],
        "action": "update", "reason": "同一事实、同一主体",
    }])
    before = l3_adjudicate.RECONCILE_STATS["update_to_confirm"]

    result = l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client(body),
    )

    assert result.decisions[0]["reconcile"] == "update_to_confirm"
    assert new_memories[0]["_reconcile"] == "update_to_confirm"
    assert l3_adjudicate.RECONCILE_STATS["update_to_confirm"] == before + 1
    runs = _reconcile_runs(mem_conn)
    assert len(runs) == 1
    assert runs[0]["action_counts"] == {"reconcile_update_to_confirm": 1}
    # 批记录的 action_counts 仍记模型原动作（本批 1 条 update），改判在独立键里
    batch = mem_conn.execute(
        "SELECT action_counts FROM refine_runs WHERE stage='l1_conflict' "
        "AND provider<>'reconcile' AND provider<>'near_dup' "
        "AND provider<>'idempotent_skip' ORDER BY started_at LIMIT 1"
    ).fetchone()
    assert json.loads(batch[0])["update"] == 1


def test_reconcile_no_change_writes_no_run(mem_conn, cfg):
    """零改判不产噪音：不改判就不写 reconcile 记录、决策项不带标记。"""
    old_id = _insert_existing(mem_conn, "用户的主力笔记本是 16GB 内存", ["status"])
    new_memories = [{
        "content": "用户的主力笔记本是 32GB 内存", "dimension_ids": ["status"],
        "memory_type": "fact", "priority": 50, "time_velocity": "static",
    }]
    body = json.dumps([{
        "new_memory_index": 0, "candidate_ids": [old_id],
        "action": "update", "reason": "内存容量变化，属信息增量",
    }])
    result = l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client(body),
    )
    assert result.decisions[0]["action"] == "update"
    assert "reconcile" not in result.decisions[0]
    assert "_reconcile" not in new_memories[0]
    assert _reconcile_runs(mem_conn) == []


def test_resolve_conflicts_update_path_variant_becomes_confirm(mem_conn, cfg):
    """C3 场景：仅路径写法差异 → 最终 confirm（单候选），候选保留且证据 +1。"""
    old_id = _insert_existing(mem_conn, C3_CAND, ["preferences"])
    new_memories = [{
        "content": C3_NEW, "dimension_ids": ["preferences"],
        "memory_type": "fact", "priority": 50, "time_velocity": "static",
    }]
    body = json.dumps([{
        "new_memory_index": 0, "candidate_ids": [old_id],
        "action": "update",
        "reason": "同一主体 + 信息增量（路径写法由反斜杠改为正斜杠，但本质相同，应认定为同一事实，需 update）",
    }])
    result = l3_adjudicate.resolve_conflicts(
        new_memories, mem_conn, cfg, client=_mock_llm_client(body),
    )
    assert result.decisions[0]["action"] == "confirm"
    assert result.decisions[0]["candidate_ids"] == [old_id]
    assert result.confirmed == [old_id]
    assert result.updated == []
    assert result.archived == []
    kept = memory_dao.get_memory(mem_conn, old_id)
    assert kept is not None
    assert kept["evidence_count"] == 1
