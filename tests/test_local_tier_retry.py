"""本地提炼档：L1 空结果重试次数可配（缺口三，2026-11-30）。

真链路实测（验收 §四.2）：4B 模型对部分块连续返回 `[]`，现网逻辑会连问 3 次
（每次加提示），单块耗时翻三倍。本地档需要可配：
- `refine.local_model.l1_max_retries` 默认 3（= 现行 `max_attempts`，零行为变化）；
- 配 1 时空结果只问一次（不追加提示重试）；
- 只对本地档生效；云端档即使误配该键也保持 3 次。

用例分三层：
1. 配置层：默认值 / 合并白名单 / 非法值回退；
2. refine_file 集成：本地档默认 3 次调用、配 1 时 1 次调用；
3. 档位隔离：云端档忽略 `local_model.l1_max_retries`。
"""

from __future__ import annotations

import copy

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod, memory_dao, session_dao
from sgme.engine import l2_extraction
from sgme.engine import refine as refine_mod
from sgme.raw import store

DEFAULT_ATTEMPTS = 3
LOCAL_PROVIDER = "local-extract"
LOCAL_MODEL = "sgme-q3s8"

#: ≥200 字符（EMPTY_RETRY_MIN_CONV_CHARS）：确认走「长会话仍重试」分支。
_LONG_TEXT = (
    "用户说：我每天通勤单程 45 分钟，早上七点半出门，先骑共享单车到地铁站，"
    "再坐四号线换乘二号线，到公司楼下的便利店买杯美式，九点前打卡。"
    "最近在考虑搬家到公司附近，通勤时间能压到十五分钟以内，"
    "但那边的房租比现在贵两千块左右，还在权衡要不要为了通勤方便多花这笔钱。"
    "助手回复：如果按每天来回一个半小时算，一个月就是三十多个小时，"
    "折算成时薪其实不低；不过搬家还有押金、中介费和通勤之外的生活半径变化，"
    "建议先列一下那边的菜市场、健身房和地铁末班车时间再决定。"
    "用户又说：也是，我主要还是想在路上听播客，坐地铁比骑车方便，"
    "先把现在的续租合同看到年底，到时候再看房价和通勤的取舍。"
)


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


def _set_local(cfg: dict, *, enabled: bool = True, max_retries: int | None = None) -> dict:
    """显式给全本地档字段；max_retries=None → 不写该键（走默认）。"""
    lm = {
        "enabled": enabled,
        "provider": LOCAL_PROVIDER,
        "model": LOCAL_MODEL,
        "prompt_version": "",
        "chunk_size": 3000,
        "max_tokens": 3400,
        "l3": {"enabled": False},
    }
    if max_retries is not None:
        lm["l1_max_retries"] = max_retries
    cfg["refine"]["local_model"] = lm
    return cfg


def _setup_file(raw_dir, session_conn, file_id: str) -> str:
    """建一个最小会话文件 + raw_files 行（样板同 tests/test_l1_local_tier.py）。"""
    msgs = [
        {"timestamp": "2026-11-30T10:00:00Z", "role": "user", "content": _LONG_TEXT},
        {"timestamp": "2026-11-30T10:01:00Z", "role": "assistant", "content": "了解，先按这个权衡。"},
    ]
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


def _patch_empty_llm(monkeypatch) -> list[str]:
    """所有 LLM 调用都返回空数组，记录每轮 prompt（数调用次数 + 看是否加提示）。"""
    prompts: list[str] = []

    def fake_call(llm_cfg, prompt, chain_name="refinement", client=None):
        prompts.append(prompt)
        return "[]", LOCAL_PROVIDER, {"prompt_tokens": 10}

    monkeypatch.setattr(l2_extraction.llm_chain, "call_with_fallback", fake_call)
    return prompts


# ---------- 1. 配置层 ----------

def test_default_l1_max_retries_is_three():
    """默认 3 = 现行 max_attempts，未配置时行为零变化。"""
    merged = sgme_config._merge_refine_config(None)
    assert merged["local_model"]["l1_max_retries"] == DEFAULT_ATTEMPTS
    assert sgme_config.load_config()["refine"]["local_model"]["l1_max_retries"] == DEFAULT_ATTEMPTS


@pytest.mark.parametrize("value,expect", [(1, 1), (2, 2), (3, 3)])
def test_merge_accepts_valid_l1_max_retries(value, expect):
    merged = sgme_config._merge_refine_config(
        {"local_model": {"l1_max_retries": value}}
    )
    assert merged["local_model"]["l1_max_retries"] == expect


@pytest.mark.parametrize("bad", [0, -1, 99, True, "1", 1.5, None])
def test_merge_rejects_invalid_l1_max_retries(bad):
    """非法值回退默认 3（配置问题不静默改语义）。"""
    merged = sgme_config._merge_refine_config(
        {"local_model": {"l1_max_retries": bad}}
    )
    assert merged["local_model"]["l1_max_retries"] == DEFAULT_ATTEMPTS


# ---------- 2. 本地档：默认 3 次 / 配 1 次 ----------

def test_local_tier_empty_result_default_keeps_three_attempts(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _set_local(cfg)  # 不配 l1_max_retries
    fid = _setup_file(raw_dir, session_conn, "f-retry-default")
    prompts = _patch_empty_llm(monkeypatch)

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined" and res.memories == []
    assert len(prompts) == 3, f"默认行为必须与现在一致（3 次调用），实际 {len(prompts)}"
    # 第 2、3 次带「上次输出为空数组」提示（现行语义未变）
    assert "# 注意" in prompts[1] and "上次输出为空数组" in prompts[1]


def test_local_tier_empty_result_single_attempt_when_configured_one(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _set_local(cfg, max_retries=1)
    fid = _setup_file(raw_dir, session_conn, "f-retry-one")
    prompts = _patch_empty_llm(monkeypatch)

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined" and res.memories == []
    assert len(prompts) == 1, f"配 1 时空结果只问一次，实际 {len(prompts)} 次"


def test_local_tier_two_attempts_when_configured_two(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _set_local(cfg, max_retries=2)
    fid = _setup_file(raw_dir, session_conn, "f-retry-two")
    prompts = _patch_empty_llm(monkeypatch)

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined"
    assert len(prompts) == 2, f"配 2 时空结果最多问两次，实际 {len(prompts)} 次"


# ---------- 3. 档位隔离：云端档不读 local_model 的该键 ----------

def test_cloud_tier_ignores_local_retry_setting(
    raw_dir, mem_conn, session_conn, cfg, monkeypatch,
):
    cfg = _set_local(cfg, enabled=False, max_retries=1)
    fid = _setup_file(raw_dir, session_conn, "f-retry-cloud")
    prompts = _patch_empty_llm(monkeypatch)

    res = refine_mod.refine_file(fid, mem_conn, session_conn, cfg)

    assert res.status == "refined"
    assert len(prompts) == 3, f"云端档必须保持现行 3 次，实际 {len(prompts)} 次"
