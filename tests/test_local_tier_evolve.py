# -*- coding: utf-8 -*-
"""tests/test_local_tier_evolve.py：wiki 自进化本地档（2026-11-30，口径 P1「内容零出本机」）。

背景：提炼链路有三个 LLM 节点——L2 提炼（l1_extraction）、L3 裁决（l1_conflict）、
wiki 自进化（evolve_extraction）。前两个已有独立本地档开关，第三个恒走云端 →
「内容零出本机」在整条链路上不成立。本文件锁住第三个开关的同构语义：

1. 默认关：``evolve_status`` → (False, "")，evolve_trigger 收到的 llm_cfg 原样透传
   （**同一个对象**，链与提示词都不变 → 零行为变化）；
2. 开但配置不全（provider/model 空 / provider 不在 providers 表）→ reason 非空，
   调用方延后 + 告警：不调 LLM、不登记 wiki_evolve（保持待处理可重试）、不回退云端；
3. 开且配全 → (True, "")，refinement 链只剩本地单节点（无任何云端兜底）；
4. 开关独立性：L1/L3 关着也不影响 evolve（反之亦然）；
5. 配置合并：``refine.local_model.evolve.enabled`` 进合并白名单，且改合并结果
   不污染模块级默认（deepcopy 隔离）。
"""

from __future__ import annotations

import copy
import json

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import evolve_dao
from sgme.engine import local_tier
from sgme.operations import evolve as evolve_mod

LOCAL_PROVIDER = "local-extract"
LOCAL_MODEL = "sgme-q3s8"


@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def conn_wiki(tmp_path):
    c = db_mod.connect_wiki(tmp_path / "data")
    yield c
    db_mod.close(c)


@pytest.fixture
def conn_session(tmp_path):
    c = db_mod.connect_session(tmp_path / "data")
    yield c
    db_mod.close(c)


# ---------- 夹具 ----------

def _enable_evolve(cfg: dict, *, enabled: bool = True, provider: str = LOCAL_PROVIDER,
                   model: str = LOCAL_MODEL) -> dict:
    """打开 evolve 本地档（provider=local-extract 在 providers.yaml 已定义连接）。"""
    lm = cfg["refine"]["local_model"]
    lm["provider"] = provider
    lm["model"] = model
    lm["evolve"] = {"enabled": enabled}
    return cfg


def _write_session(tmp_path, session_key: str, blocks: int) -> str:
    """构造会话文件（frontmatter + blocks 个消息块），返回 path。"""
    lines = [
        "---",
        "format_version: 1",
        f"file_id: {session_key}-f1",
        f"session_key: {session_key}",
        "agent_id: default",
        "source_type: session",
        "started_at: '2026-11-30T00:00:00Z'",
        "---",
    ]
    for i in range(blocks):
        role = "user" if i % 2 == 0 else "assistant"
        lines.append(f"# 2026-11-30T00:00:0{i}Z {role}")
        lines.append(f"消息内容 {i}")
    p = tmp_path / "sessions" / f"{session_key}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines), encoding="utf-8")
    return str(p)


def _register_raw(conn_session, session_key: str, path: str):
    conn_session.execute(
        "INSERT INTO raw_files (file_id, path, session_key, started_at, status) VALUES (?,?,?,?,?)",
        (f"{session_key}-f1", path, session_key, "2026-11-30T00:00:00Z", "new"),
    )
    conn_session.commit()


def _mock_llm(monkeypatch, calls: list[dict]) -> None:
    """替换 _llm_call：记录每次收到的 llm_cfg，返回一条合法 create 条目。"""
    payload = json.dumps(
        [{"type": "create", "category": "部署", "title": "本地档坑", "entry": "示例经验"}],
        ensure_ascii=False,
    )

    def fake_call(llm_cfg, prompt):
        calls.append(llm_cfg)
        return payload

    monkeypatch.setattr(evolve_mod, "_llm_call", fake_call)
    monkeypatch.setattr(evolve_mod, "_load_prompt", lambda stage: "模板")


def _run_one(conn_wiki, conn_session, llm_cfg, tmp_path, *, session_key="sess-evolve",
             cfg=None):
    path = _write_session(tmp_path, session_key, blocks=6)
    _register_raw(conn_session, session_key, path)
    return evolve_mod.evolve_trigger(
        conn_wiki, conn_session, llm_cfg,
        session_key=session_key, min_rounds=5, data_dir=str(tmp_path), cfg=cfg,
    )


# ---------- evolve_status：三态语义与 l1_status/l3_status 同构 ----------

def test_evolve_status_default_off(cfg):
    assert local_tier.evolve_status(cfg) == (False, "")
    # 默认配置里 evolve 段必须存在且默认关（新开关不得改变任何现有行为）
    assert cfg["refine"]["local_model"]["evolve"]["enabled"] is False
    assert sgme_config.DEFAULT_REFINE_CONFIG["local_model"]["evolve"]["enabled"] is False


def test_evolve_status_enabled_but_model_missing(cfg):
    _enable_evolve(cfg, model="")
    on, reason = local_tier.evolve_status(cfg)
    assert on is False
    assert reason and "evolve.enabled=true" in reason and "provider/model" in reason


def test_evolve_status_enabled_but_provider_missing(cfg):
    _enable_evolve(cfg, provider="")
    on, reason = local_tier.evolve_status(cfg)
    assert on is False
    assert reason and "refine.local_model.evolve.enabled=true" in reason


def test_evolve_status_enabled_and_ready(cfg):
    _enable_evolve(cfg)
    assert local_tier.evolve_status(cfg) == (True, "")


def test_evolve_status_ignores_non_dict_section(cfg):
    """evolve 写成非 dict（如 True）→ 按关处理，不抛。"""
    cfg["refine"]["local_model"]["evolve"] = True  # type: ignore[assignment]
    assert local_tier.evolve_status(cfg) == (False, "")


def test_evolve_switch_independent_of_l1_and_l3(cfg):
    """evolve 与 L1/L3 三个开关互相独立：任一组合都不串档。"""
    lm = cfg["refine"]["local_model"]
    lm["provider"] = LOCAL_PROVIDER
    lm["model"] = LOCAL_MODEL
    lm["enabled"] = False
    lm["l3"] = {"enabled": False}
    lm["evolve"] = {"enabled": True}
    assert local_tier.l1_status(cfg) == (False, "")
    assert local_tier.l3_status(cfg) == (False, "")
    assert local_tier.evolve_status(cfg) == (True, "")

    lm["enabled"] = True
    lm["l3"] = {"enabled": True}
    lm["evolve"] = {"enabled": False}
    assert local_tier.evolve_status(cfg) == (False, "")


# ---------- 配置合并：白名单 + deepcopy 隔离 ----------

def test_merge_refine_config_includes_evolve():
    merged = sgme_config._merge_refine_config(None)
    assert merged["local_model"]["evolve"]["enabled"] is False

    user = {
        "local_model": {
            "enabled": True,
            "provider": LOCAL_PROVIDER,
            "model": LOCAL_MODEL,
            "evolve": {"enabled": True},
        }
    }
    merged = sgme_config._merge_refine_config(user)
    assert merged["local_model"]["enabled"] is True
    assert merged["local_model"]["evolve"]["enabled"] is True

    # 非 bool 值忽略（保持默认关），不静默接受 "yes"/1
    merged = sgme_config._merge_refine_config({"local_model": {"evolve": {"enabled": "yes"}}})
    assert merged["local_model"]["evolve"]["enabled"] is False


def test_merge_refine_config_evolve_deepcopy_isolation():
    """改合并结果不得污染模块级默认（浅拷贝嵌套字典陷阱）。"""
    merged = sgme_config._merge_refine_config({"local_model": {"enabled": True}})
    merged["local_model"]["evolve"]["enabled"] = True
    assert sgme_config.DEFAULT_REFINE_CONFIG["local_model"]["evolve"]["enabled"] is False


def test_config_update_can_enable_evolve(cfg):
    """写接口路径（第三处同步）：config_update(section=refine) 能把 evolve.enabled 写进运行态。"""
    sgme_config.apply_section(
        cfg, "refine",
        {"local_model": {"provider": LOCAL_PROVIDER, "model": LOCAL_MODEL,
                         "evolve": {"enabled": True}}},
    )
    assert cfg["refine"]["local_model"]["evolve"]["enabled"] is True
    assert local_tier.evolve_status(cfg) == (True, "")


# ---------- evolve_trigger：关档零行为变化 / 开档真走本地链 / 配置不全延后 ----------

def test_evolve_trigger_default_off_passes_llm_cfg_verbatim(
    cfg, conn_wiki, conn_session, tmp_path, monkeypatch
):
    """默认关：_llm_call 收到的是**同一个** llm_cfg 对象（链、提示词零改动）。"""
    calls: list[dict] = []
    _mock_llm(monkeypatch, calls)

    res = _run_one(conn_wiki, conn_session, cfg["llm"], tmp_path, cfg=cfg)

    assert res.ok
    assert res.data["status"] == "done"
    assert len(calls) == 1
    assert calls[0] is cfg["llm"]
    # 原链（云端多节点）原样保留，没被换成单节点
    assert len(calls[0]["chains"]["refinement"]) > 1


def test_evolve_trigger_default_off_when_cfg_not_passed(
    cfg, conn_wiki, conn_session, tmp_path, monkeypatch
):
    """入口只传 llm 段（现状）→ 读落盘配置，默认关 → 同样原样透传。"""
    calls: list[dict] = []
    _mock_llm(monkeypatch, calls)

    res = _run_one(conn_wiki, conn_session, cfg["llm"], tmp_path, cfg=None)

    assert res.ok and res.data["status"] == "done"
    assert calls[0] is cfg["llm"]


def test_evolve_trigger_reads_persisted_evolve_switch(
    cfg, conn_wiki, conn_session, tmp_path, monkeypatch
):
    """入口不传 cfg（现状）→ 读落盘的 evolve 开关；开启时同样只走本地单节点链。"""
    yaml_path = tmp_path / "sgme_home" / "config" / "sgme.yaml"
    yaml_path.parent.mkdir(parents=True)
    yaml_path.write_text(
        "refine:\n"
        "  local_model:\n"
        "    provider: local-extract\n"
        "    model: sgme-q3s8\n"
        "    evolve:\n"
        "      enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sgme_config, "DEFAULT_SGME_CONFIG", yaml_path)
    calls: list[dict] = []
    _mock_llm(monkeypatch, calls)

    res = _run_one(conn_wiki, conn_session, cfg["llm"], tmp_path, cfg=None)

    assert res.ok and res.data["status"] == "done"
    chain = calls[0]["chains"]["refinement"]
    assert len(chain) == 1
    assert chain[0]["provider"] == LOCAL_PROVIDER
    assert chain[0]["model"] == LOCAL_MODEL


def test_evolve_trigger_enabled_uses_local_only_chain(
    cfg, conn_wiki, conn_session, tmp_path, monkeypatch
):
    """开档：refinement 链只剩本地单节点；其余链与原 llm_cfg 不动（深拷贝）。"""
    _enable_evolve(cfg)
    before = copy.deepcopy(cfg["llm"])
    calls: list[dict] = []
    _mock_llm(monkeypatch, calls)

    res = _run_one(conn_wiki, conn_session, cfg["llm"], tmp_path, cfg=cfg)

    assert res.ok and res.data["status"] == "done"
    assert len(calls) == 1
    chain = calls[0]["chains"]["refinement"]
    assert len(chain) == 1, "本地档链里不得追加任何云端/规则兜底节点"
    node = chain[0]
    assert node["provider"] == LOCAL_PROVIDER
    assert node["model"] == LOCAL_MODEL
    assert node["base_url"], "provider 连接字段必须从 providers.yaml 注入"
    assert node["max_tokens"] == cfg["refine"]["local_model"]["max_tokens"]
    assert node["provider"] not in ("agnes", "zhipu", "siliconflow")
    # 其余链原样保留（本档只接管提炼链）
    for name, nodes in before["chains"].items():
        if name == "refinement":
            continue
        assert calls[0]["chains"][name] == nodes
    # 入参 llm_cfg 不被原地修改
    assert cfg["llm"] == before


def test_evolve_trigger_misconfigured_defers_without_llm(
    cfg, conn_wiki, conn_session, tmp_path, monkeypatch
):
    """点名本地档但 model 空 → deferred：不调 LLM、不登记 wiki_evolve、不回退云端。"""
    _enable_evolve(cfg, model="")
    calls: list[dict] = []
    _mock_llm(monkeypatch, calls)

    res = _run_one(conn_wiki, conn_session, cfg["llm"], tmp_path, cfg=cfg)

    assert res.ok
    assert res.data["status"] == "deferred"
    assert "local_tier_unavailable" in (res.data["detail"].get("error") or "")
    assert calls == [], "配置不完整时不得调用任何 LLM（含云端）"
    assert evolve_dao.has_run(conn_wiki, "sess-evolve") is False, "延后 = 不登记，后续触发可重试"


def test_evolve_trigger_unknown_provider_defers_without_llm(
    cfg, conn_wiki, conn_session, tmp_path, monkeypatch
):
    """provider 不在 providers 表 → 链构造失败 → 同样延后 + 告警，异常不穿透。"""
    _enable_evolve(cfg, provider="no-such-provider")
    calls: list[dict] = []
    _mock_llm(monkeypatch, calls)

    res = _run_one(conn_wiki, conn_session, cfg["llm"], tmp_path, cfg=cfg)

    assert res.ok and res.data["status"] == "deferred"
    assert calls == []
    assert evolve_dao.has_run(conn_wiki, "sess-evolve") is False
