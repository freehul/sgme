"""L3 update 动作必须保留模型给出的并集正文（merged_content）——数据完整性回归。

背景（探针报告 tmp/merge-probe-report.md，2026-11-30）：
直接打 LM Studio 的 8 次直测里，模型 8/8 输出 ``action=update`` 且 **8/8 都填了
``merged_content``（内容确为旧记忆 + 新记忆的并集）**，但落库代码把并集丢了：
``_update_memory`` 只 ``_store_memory(new_mem)``，新行只有「新记忆自己的正文」，
旧行随即归档 → 旧记忆里的独有细节（端口 / 班级 / 时间 / 条件）永久丢失。
云端档走同一段代码，同样在丢数据。

本文件断言一律打 memories / memory_archive 表（不满足于 result 字段）：
1. update + merged_content → 新行 content == 并集、旧行进 memory_archive 且
   superseded_by 指向新行；
2. update 无 merged_content → 行为不变（新行 = 新记忆正文）；
3. ``l3.update_use_merged_content=false`` → 完全回到旧行为（丢并集）；
4. 空白 merged_content → 视为未给出（不落空正文）；
5. 不原地改共享的 new_mem 字典（下游 unit_edges / 场景关联还要用它）。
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


def _contents(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT content FROM memories ORDER BY content")]


def _archived(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT memory_id, content, superseded_by FROM memory_archive ORDER BY content"
    ).fetchall()
    return [dict(r) for r in rows if "content" in r.keys()]


# ---------- 1. update + merged_content → 并集落库，旧行归档并指向新行 ----------

def test_update_with_merged_content_stores_union_and_archives_old(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    old_content = "服务端口固定 9910，只监听回环"
    new_content = "端口改成 9920 了"
    union = "服务端口改为 9920，只监听回环（原 9910）"
    old = _seed(mem_conn, old_content)
    _patch_llm(monkeypatch, [
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "merged_content": union, "reason": "模型判更新（并集）"},
    ])
    new_mem = _new(new_content)
    result = l3_adjudicate.resolve_conflicts([new_mem], mem_conn, cfg)

    assert len(result.updated) == 1, "update 必须放行"
    new_id = result.updated[0]
    assert result.stored == [] and result.archived == [old]

    # ---- 数据库真实落库结果：新行正文必须是并集，不是新记忆自己的正文 ----
    assert _contents(mem_conn) == [union]
    assert new_content not in _contents(mem_conn)
    arch = _archived(mem_conn)
    assert len(arch) == 1
    assert arch[0]["memory_id"] == old
    assert arch[0]["content"] == old_content
    assert arch[0]["superseded_by"] == new_id, "归档行 superseded_by 必须指向新记忆"
    # 共享字典不被原地改（下游 unit_edges / 场景关联还要用它）
    assert new_mem["content"] == new_content


# ---------- 2. update 无 merged_content → 行为不变 ----------

def test_update_without_merged_content_keeps_old_behavior(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    old_content = "服务端口固定 9910"
    new_content = "服务端口改为 9920"
    old = _seed(mem_conn, old_content)
    _patch_llm(monkeypatch, [
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "reason": "模型判更新"},
    ])
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.updated) == 1
    assert _contents(mem_conn) == [new_content]
    assert _archived(mem_conn)[0]["memory_id"] == old


# ---------- 3. 开关关闭 → 完全回到旧行为（丢并集） ----------

def test_update_use_merged_content_false_restores_old_behavior(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    cfg["l3"] = {**(cfg.get("l3") or {}), "update_use_merged_content": False}
    old_content = "服务端口固定 9910"
    new_content = "端口改成 9920 了"
    union = "服务端口改为 9920（原 9910）"
    old = _seed(mem_conn, old_content)
    _patch_llm(monkeypatch, [
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "merged_content": union, "reason": "模型判更新（并集）"},
    ])
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.updated) == 1
    assert _contents(mem_conn) == [new_content], "开关关闭必须回到旧行为（不写并集）"
    assert union not in _contents(mem_conn)


# ---------- 4. 空白 merged_content → 视为未给出 ----------

def test_update_with_blank_merged_content_falls_back_to_new_content(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    old_content = "服务端口固定 9910"
    new_content = "服务端口改为 9920"
    old = _seed(mem_conn, old_content)
    _patch_llm(monkeypatch, [
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "merged_content": "   \n  ", "reason": "模型判更新"},
    ])
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.updated) == 1
    assert _contents(mem_conn) == [new_content], "空白并集不能落成空正文"


# ---------- 5. 非法类型 merged_content（JSON 里可能是 list / 数字）→ 不炸、回落 ----------

def test_update_with_non_string_merged_content_does_not_crash(mem_conn, cfg, monkeypatch):
    _base_cfg(cfg)
    old_content = "服务端口固定 9910"
    new_content = "服务端口改为 9920"
    old = _seed(mem_conn, old_content)
    _patch_llm(monkeypatch, [
        {"new_memory_index": 0, "candidate_ids": [old], "action": "update",
         "merged_content": ["端口", 9920], "reason": "模型判更新"},
    ])
    result = l3_adjudicate.resolve_conflicts([_new(new_content)], mem_conn, cfg)

    assert len(result.updated) == 1, "非法 merged_content 不能把裁决主流程炸掉"
    assert _contents(mem_conn) == [new_content]


# ---------- 6. config 合并层：默认值与类型校验 ----------

def test_default_config_declares_update_use_merged_content_true():
    """出厂默认 true：不写并集就会丢旧记忆的独有细节，默认必须保留。"""
    assert sgme_config.DEFAULT_L3_CONFIG["update_use_merged_content"] is True
    merged = sgme_config._merge_l3_config(None)
    assert merged["update_use_merged_content"] is True


@pytest.mark.parametrize("raw,expected", [
    (True, True),
    (False, False),
    ("false", True),   # 字符串不猜
    (0, True),         # 数字/布尔子类不猜
    (None, True),      # 显式 null → 回落默认
])
def test_config_merge_validates_update_use_merged_content(raw, expected):
    merged = sgme_config._merge_l3_config({"update_use_merged_content": raw})
    assert merged["update_use_merged_content"] is expected


def test_config_section_whitelist_allows_update_use_merged_content():
    """写接口白名单必须放行该键（B121 系列：不在白名单 → 接口写被静默丢弃）。"""
    assert sgme_config.filter_keys(
        "l3", {"update_use_merged_content": False, "bogus": 1},
    ) == {"update_use_merged_content": False}
