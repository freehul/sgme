# -*- coding: utf-8 -*-
"""本地提炼档：空结果 / 解析失败块「回退云端一次」开关（2026-11-30）。

背景（A/B 实测 tmp/ab2-report.md）：4B 本地档对 S1 单块连续 3 次返回空数组，
最终落库 **0 条**；同一块云端档捞出 **5 条**（含关键个人事实）。现行设计
「本地链尾部不追加云端兜底」，数据直接消失。

本开关是**可选**的隐私取舍：
- ``refine.local_model.fallback_on_empty`` 默认 **false** = 完全保持现行行为
  （零回归：本地结果为空就空，绝不产生任何云端调用）；
- true 时：某块本地重试耗尽仍为空 / 解析失败 → **仅该块**用云端 refinement
  链重跑一次；其它块仍走本地，不把整文件改成云端；
- 回退在 ``local_tier_events`` 留一行 ``stage=l1 / kind=local_decision /
  reason=cloud_fallback``，detail_json 带
  ``{file_id, chunk_index, attempts, provider, model}``；
- 回退本身只重跑一次，仍受 ``l1_max_retries`` 约束，不无限重试。

用例分层：
1. 配置层：默认 false / 合并白名单接收 true / 非布尔回退默认；
2. 默认关：块空 → 只走本地（断言零云端调用），不产生回退事件；
3. 打开：空块回退云端，非空块不回退，且只回退该块；
4. 回退事件落库字段；
5. 解析失败同样回退；回退次数有界（l1_max_retries=1 → 本地 1 次 + 云端 1 次）。
"""

from __future__ import annotations

import copy
import json

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod, memory_dao, session_dao
from sgme.engine import l2_extraction
from sgme.engine import refine as refine_mod
from sgme.raw import store

LOCAL_PROVIDER = "local-extract"
LOCAL_MODEL = "sgme-q3s8"
CLOUD_PROVIDER = "agnes"

#: 两块各超 chunk_size(3000)：单回合超上界独立成块 → 稳定 2 块。
_BLOCK_A = "BLOCK-ALPHA " + ("甲" * 3200)
_BLOCK_B = "BLOCK-BETA " + ("乙" * 3200)


@pytest.fixture
def cfg():
    return copy.deepcopy(sgme_config.load_config())


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    rd = tmp_path / "raw"
    rd.mkdir()
    monkeypatch.setattr(sgme_config, "RAW_DIR", rd)
    return rd


@pytest.fixture
def mem_conn(tmp_path, cfg):
    conn = db_mod.connect_memory(tmp_path)
    memory_dao.import_registry(conn, cfg["dimensions"], cfg["aliases"])
    yield conn
    conn.close()


@pytest.fixture
def session_conn(tmp_path):
    conn = db_mod.connect_session(tmp_path)
    yield conn
    conn.close()


def _set_local(
    cfg: dict,
    *,
    enabled: bool = True,
    fallback: bool | None = None,
    max_retries: int | None = None,
    fallback_max_attempts: int | None = None,
) -> dict:
    """显式给全本地档字段；fallback=None → 不写该键（走默认 false）。"""
    lm = {
        "enabled": enabled,
        "provider": LOCAL_PROVIDER,
        "model": LOCAL_MODEL,
        "prompt_version": "",
        "chunk_size": 3000,
        "max_tokens": 3400,
        "l3": {"enabled": False},
    }
    if fallback is not None:
        lm["fallback_on_empty"] = fallback
    if max_retries is not None:
        lm["l1_max_retries"] = max_retries
    if fallback_max_attempts is not None:
        lm["fallback_max_attempts"] = fallback_max_attempts
    cfg["refine"]["local_model"] = lm
    # 测试内不等待块级退避
    cfg["refine"]["chunk_retry_times"] = 0
    cfg["refine"]["chunk_retry_backoff_s"] = 0.0
    return cfg


def _setup_file(
    raw_dir, session_conn, file_id: str, contents: list[str] | None = None,
) -> str:
    """建最小会话文件 + raw_files 行；contents 默认单条长中文消息。"""
    texts = contents or ["用户说：我每天通勤单程 45 分钟，最近在考虑搬家到公司附近。" * 12]
    msgs = []
    for i, text in enumerate(texts):
        msgs.append({
            "timestamp": f"2026-11-30T10:0{i}:00Z",
            "role": "user",
            "content": text,
        })
        msgs.append({
            "timestamp": f"2026-11-30T10:0{i}:30Z",
            "role": "assistant",
            "content": "了解。",
        })
    store.write_new_file(
        file_id=file_id, session_key=f"sess_{file_id}",
        started_at="2026-11-30T10:00:00Z", agent_id="test",
        first_messages=msgs,
    )
    session_dao.insert_raw_file(
        session_conn, file_id=file_id, path=store.relative_path(file_id),
        session_key=f"sess_{file_id}", started_at="2026-11-30T10:00:00Z",
        agent_id="test", status="new", size=store.file_size(file_id),
    )
    return file_id


def _head_provider(llm_cfg: dict) -> str | None:
    chain = ((llm_cfg or {}).get("chains") or {}).get("refinement") or [{}]
    return (chain[0] or {}).get("provider")


def _memory_body(content: str, dim_id: str) -> str:
    return json.dumps(
        [{
            "content": content,
            "dimensions": [dim_id],
            "memory_type": "persona",
            "priority": 70,
            "time_velocity": "static",
        }],
        ensure_ascii=False,
    )


def _patch_llm(monkeypatch, dim_id: str, *, local_empty_markers: set[str] | None = None,
               local_invalid: bool = False, cloud_responses: list[str] | None = None):
    """假 LLM：按链头 provider 区分本地/云端，记录每次调用。

    - 本地：prompt 命中 ``local_empty_markers`` → "[]"；``local_invalid`` → 非法 JSON；
      否则返回一条可落库记忆。
    - 云端：按 ``cloud_responses`` 顺序返回（"" = 空响应；"[]" = 空数组；
      其它字符串原样返回）；列表耗尽后一律返回一条「云端补回」记忆。
    """
    empty_markers = local_empty_markers or set()
    cloud_script = list(cloud_responses or [])
    calls: list[dict] = []

    def fake_call(llm_cfg, prompt, chain_name="refinement", client=None):
        provider = _head_provider(llm_cfg)
        calls.append({"provider": provider, "prompt": prompt})
        if provider == LOCAL_PROVIDER:
            if local_invalid:
                return "not a json array", LOCAL_PROVIDER, {"prompt_tokens": 1}
            if any(marker in prompt for marker in empty_markers):
                return "[]", LOCAL_PROVIDER, {"prompt_tokens": 1}
            return _memory_body("本地提取：块的偏好事实", dim_id), LOCAL_PROVIDER, {"prompt_tokens": 1}
        if cloud_script:
            return cloud_script.pop(0), CLOUD_PROVIDER, {"prompt_tokens": 1}
        return _memory_body("云端补回：关键个人事实", dim_id), CLOUD_PROVIDER, {"prompt_tokens": 1}

    monkeypatch.setattr(l2_extraction.llm_chain, "call_with_fallback", fake_call)
    return calls


def _fallback_events(mem_conn):
    rows = [
        dict(r) for r in mem_conn.execute(
            "SELECT * FROM local_tier_events WHERE reason='cloud_fallback' ORDER BY event_id"
        ).fetchall()
    ]
    return rows


# ---------- 1. 配置层 ----------

def test_default_fallback_on_empty_is_false():
    merged = sgme_config._merge_refine_config(None)
    assert merged["local_model"]["fallback_on_empty"] is False
    assert sgme_config.DEFAULT_REFINE_CONFIG["local_model"]["fallback_on_empty"] is False


def test_merge_accepts_fallback_on_empty_true():
    merged = sgme_config._merge_refine_config(
        {"local_model": {"fallback_on_empty": True}}
    )
    assert merged["local_model"]["fallback_on_empty"] is True


@pytest.mark.parametrize("bad", ["true", 1, 0, None, [], {}])
def test_merge_rejects_non_bool_fallback_on_empty(bad):
    merged = sgme_config._merge_refine_config(
        {"local_model": {"fallback_on_empty": bad}}
    )
    assert merged["local_model"]["fallback_on_empty"] is False


# ---------- 2. 默认关：零行为变化、零云端调用 ----------

def test_default_off_keeps_local_only_and_never_calls_cloud(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _set_local(cfg)  # 不写 fallback_on_empty → 默认 false
    fid = _setup_file(raw_dir, session_conn, "f-fb-default-off")
    calls = _patch_llm(
        monkeypatch, cfg["dimensions"][0]["id"],
        local_empty_markers={"用户说"},
    )

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined"
    assert res.memories == []
    # 2026-12-01：本地长块空产出不再静默成功——计块级失败（上游闸门据此入
    # 补跑队列/保持待重跑），这正是「关闭云端回退」的前置条件。
    assert res.failed_chunks == 1
    # 现行空结果重试 3 次，全部本地；没有任何云端调用
    local_calls = [c for c in calls if c["provider"] == LOCAL_PROVIDER]
    assert len(local_calls) == 3
    assert [c for c in calls if c["provider"] != LOCAL_PROVIDER] == []
    assert _fallback_events(mem_conn) == []


def test_default_off_non_empty_block_stays_local(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _set_local(cfg)
    fid = _setup_file(raw_dir, session_conn, "f-fb-default-on-content")
    calls = _patch_llm(monkeypatch, cfg["dimensions"][0]["id"])

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined"
    assert len(res.memories) == 1
    assert all(c["provider"] == LOCAL_PROVIDER for c in calls)
    assert _fallback_events(mem_conn) == []


# ---------- 3. 打开：空块回退，且只回退该块 ----------

def test_fallback_on_empty_retries_only_the_empty_chunk(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _set_local(cfg, fallback=True)
    fid = _setup_file(
        raw_dir, session_conn, "f-fb-two-chunks", contents=[_BLOCK_A, _BLOCK_B],
    )
    calls = _patch_llm(
        monkeypatch, cfg["dimensions"][0]["id"],
        local_empty_markers={"BLOCK-ALPHA"},
    )

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined"
    assert res.failed_chunks == 0
    assert res.chunk_total == 2
    # 本地：ALPHA 空 3 次 + BETA 1 次；云端只补 ALPHA 1 次
    local_calls = [c for c in calls if c["provider"] == LOCAL_PROVIDER]
    cloud_calls = [c for c in calls if c["provider"] != LOCAL_PROVIDER]
    assert len(local_calls) == 4
    assert len(cloud_calls) == 1, "只允许回退空块一次"
    assert "BLOCK-ALPHA" in cloud_calls[0]["prompt"]
    assert "BLOCK-BETA" not in cloud_calls[0]["prompt"], "非空块不得改走云端"
    # 结果 = 本地 BETA + 云端补回的 ALPHA；整文件未被改成云端
    contents = " ".join(m["content"] for m in res.memories)
    assert "本地提取" in contents and "云端补回" in contents


def test_non_empty_chunk_never_falls_back(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _set_local(cfg, fallback=True)
    fid = _setup_file(raw_dir, session_conn, "f-fb-nonempty")
    calls = _patch_llm(monkeypatch, cfg["dimensions"][0]["id"])

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined" and len(res.memories) == 1
    assert all(c["provider"] == LOCAL_PROVIDER for c in calls)
    assert _fallback_events(mem_conn) == []


# ---------- 4. 回退事件落库字段 ----------

def test_cloud_fallback_writes_local_tier_event(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _set_local(cfg, fallback=True, max_retries=2)
    fid = _setup_file(raw_dir, session_conn, "f-fb-event")
    _patch_llm(
        monkeypatch, cfg["dimensions"][0]["id"],
        local_empty_markers={"用户说"},
    )

    refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    events = _fallback_events(mem_conn)
    assert len(events) == 1
    row = events[0]
    assert row["stage"] == "l1"
    assert row["kind"] == "local_decision"
    assert row["file_id"] == fid
    detail = json.loads(row["detail_json"])
    assert detail["file_id"] == fid
    assert detail["chunk_index"] == 0
    assert detail["attempts"] == 2, "l1_max_retries=2 → 本地空结果 2 次后回退"
    assert detail["provider"] == LOCAL_PROVIDER
    assert detail["model"] == LOCAL_MODEL


# ---------- 5. 解析失败回退 + 次数有界 ----------

def test_parse_failure_falls_back_to_cloud(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _set_local(cfg, fallback=True)
    fid = _setup_file(raw_dir, session_conn, "f-fb-parse")
    calls = _patch_llm(monkeypatch, cfg["dimensions"][0]["id"], local_invalid=True)

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined"
    assert res.failed_chunks == 0, "云端补回后该块不再算失败"
    contents = " ".join(m["content"] for m in res.memories)
    assert "云端补回" in contents
    local_calls = [c for c in calls if c["provider"] == LOCAL_PROVIDER]
    cloud_calls = [c for c in calls if c["provider"] != LOCAL_PROVIDER]
    assert len(local_calls) == 4, "现行解析失败预算：3 次解析重试 + 1 次语言重试预算"
    assert len(cloud_calls) == 1, "回退只重跑一次"
    events = _fallback_events(mem_conn)
    assert len(events) == 1
    assert json.loads(events[0]["detail_json"])["attempts"] == 4


def test_fallback_respects_l1_max_retries_budget(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _set_local(cfg, fallback=True, max_retries=1)
    fid = _setup_file(raw_dir, session_conn, "f-fb-budget")
    calls = _patch_llm(
        monkeypatch, cfg["dimensions"][0]["id"],
        local_empty_markers={"用户说"},
    )

    refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    local_calls = [c for c in calls if c["provider"] == LOCAL_PROVIDER]
    cloud_calls = [c for c in calls if c["provider"] != LOCAL_PROVIDER]
    assert len(local_calls) == 1, "l1_max_retries=1 → 本地只问一次"
    assert len(cloud_calls) == 1, "回退一次，不得无限重试"
    detail = json.loads(_fallback_events(mem_conn)[0]["detail_json"])
    assert detail["attempts"] == 1


# ---------- 6. 回退有界重试：refine.local_model.fallback_max_attempts ----------

def test_default_fallback_max_attempts_is_three():
    merged = sgme_config._merge_refine_config(None)
    assert merged["local_model"]["fallback_max_attempts"] == 3
    assert sgme_config.DEFAULT_REFINE_CONFIG["local_model"]["fallback_max_attempts"] == 3


@pytest.mark.parametrize("val", [1, 2, 3])
def test_merge_accepts_fallback_max_attempts_in_range(val):
    merged = sgme_config._merge_refine_config(
        {"local_model": {"fallback_max_attempts": val}}
    )
    assert merged["local_model"]["fallback_max_attempts"] == val


@pytest.mark.parametrize("bad", [0, 4, -1, "3", 2.5, True, None, [], {}])
def test_merge_rejects_invalid_fallback_max_attempts(bad):
    merged = sgme_config._merge_refine_config(
        {"local_model": {"fallback_max_attempts": bad}}
    )
    assert merged["local_model"]["fallback_max_attempts"] == 3


def test_fallback_default_retries_cloud_until_success(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    """默认 3：云端首次空响应（content 为空）、第二次成功 → 取第二次，事不丢。"""
    cfg = _set_local(cfg, fallback=True)
    fid = _setup_file(raw_dir, session_conn, "f-fb-retry-success")
    dim_id = cfg["dimensions"][0]["id"]
    calls = _patch_llm(
        monkeypatch, dim_id,
        local_empty_markers={"用户说"},
        # 第 1 次云端空响应（实测故障形态：agnes content 为空），第 2 次成功
        cloud_responses=["", _memory_body("云端第二次补回：关键个人事实", dim_id)],
    )

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined"
    assert res.failed_chunks == 0
    assert len(res.memories) == 1, "第二次云端尝试成功 → 记忆不得丢"
    assert "云端第二次补回" in res.memories[0]["content"]
    cloud_calls = [c for c in calls if c["provider"] != LOCAL_PROVIDER]
    assert len(cloud_calls) == 1 + 1, "默认 3 次预算：首次空响应后重试一次即成功"
    assert len(_fallback_events(mem_conn)) == 1, "回退事件一次调用只记 1 条"


def test_fallback_max_attempts_one_calls_cloud_exactly_once(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    """配 1 → 云端只调 1 次；空响应直接放弃，保持本地空结果。"""
    cfg = _set_local(cfg, fallback=True, fallback_max_attempts=1)
    fid = _setup_file(raw_dir, session_conn, "f-fb-retry-one")
    dim_id = cfg["dimensions"][0]["id"]
    calls = _patch_llm(
        monkeypatch, dim_id,
        local_empty_markers={"用户说"},
        # 第二次本可成功，但预算 1 → 不允许再调
        cloud_responses=["", _memory_body("云端第二次补回", dim_id)],
    )

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined"
    assert res.failed_chunks == 1, "本地长块空 + 云端预算耗尽 → 计块级失败（进补跑队列）"
    assert res.memories == []
    cloud_calls = [c for c in calls if c["provider"] != LOCAL_PROVIDER]
    assert len(cloud_calls) == 1, "fallback_max_attempts=1 → 只调一次云端"
    assert len(_fallback_events(mem_conn)) == 1


def test_fallback_all_cloud_attempts_empty_keeps_local_result(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    """云端连续空 → 试满 3 次后保持本地空结果、不抛错、事件仍只 1 条。"""
    cfg = _set_local(cfg, fallback=True)  # 默认 3
    fid = _setup_file(raw_dir, session_conn, "f-fb-retry-exhausted")
    calls = _patch_llm(
        monkeypatch, cfg["dimensions"][0]["id"],
        local_empty_markers={"用户说"},
        cloud_responses=["", "", ""],
    )

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined", "云端耗尽不得把文件判错"
    assert res.failed_chunks == 1, "本地长块空 + 云端全空 → 计块级失败（进补跑队列）"
    assert res.memories == [], "保持本地空结果（与开关关闭同口径）"
    cloud_calls = [c for c in calls if c["provider"] != LOCAL_PROVIDER]
    assert len(cloud_calls) == 3, "默认预算 3 次，试满即止"
    assert len(_fallback_events(mem_conn)) == 1, "重试不重复记事件"
