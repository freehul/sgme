"""tests/test_role_metrics_meta.py：D-74 基线的「可比性指纹」（T-492）。

背景：2026-12-07 实测发现四卡 12-02 基线与 12-07 复跑同时漂移（companion 33.1→90.9、
butler 33.6→53.9、friend 67.7→97.0、mentor 64.7→57.9），但 baseline 里没有任何
模型/提示词指纹，无法判断漂移来自角色变化还是外部条件变化 → 基线不可比。

本文件锁住修复后的契约：
① meta 透传到 run
② baseline 落库时带 meta（用隔离角色验证，**不碰生产四卡**）
③ 同 meta 复跑 → 无 mismatch 标记
④ 不同 meta 复跑 → mismatch 标出差异键（两侧并集比较）
⑤ 旧基线（无 meta）→ 列出全部当前键（语义：旧基线不可比，属预期）
⑥ baseline 多次 run 后内容不变（「基线永不覆盖」不被破坏）
"""

from __future__ import annotations

import pytest

from sgme import config as sgme_config
from sgme.care import roles as roles_mod
from sgme.operations import role_metrics as metrics_op

NOW = "2026-12-07T02:00:00Z"
NOW2 = "2026-12-07T03:00:00Z"


@pytest.fixture
def roles_dir(tmp_path, monkeypatch):
    rd = tmp_path / "roles"
    rd.mkdir(exist_ok=True)
    monkeypatch.setattr(sgme_config, "ROLES_DIR", rd)
    monkeypatch.setattr(sgme_config, "ROLE_METRICS_DIR", tmp_path / "data" / "role_metrics")
    return rd


@pytest.fixture
def card(roles_dir):
    """隔离的测试角色（不是生产四卡之一）。"""
    roles_mod.save_role(roles_dir, "meta_probe", {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": {"name": "指纹探针", "description": "测试卡", "extensions": {}},
    })
    return "meta_probe"


def _items() -> list[dict]:
    return [
        {"q": "今天有点累", "reply": "今天有点累，什么都不想做。"},
        {"q": "嗯", "reply": "嗯，我在。"},
    ]


def _box(roles_dir, role_id):
    """读回测量快照（T-494：落 data/role_metrics，不再在角色卡里）。"""
    c = roles_mod.get_role(roles_dir, role_id)
    assert c is not None
    return roles_mod.load_metrics(sgme_config.ROLE_METRICS_DIR, role_id)


# ---------- ① meta 透传到 run ----------

def test_meta_passes_to_run(roles_dir, card):
    meta = {"system_prompt_sha": "abc12345", "provider_models": {"agnes/gpt-x": 2},
            "questions": "d74-10"}
    res = metrics_op.metrics_record(card, _items(), label="m1", meta=meta, now=NOW)
    assert res.ok is True

    box = _box(roles_dir, card)
    assert box["runs"][-1]["meta"] == meta


# ---------- ② baseline 落库时带 meta（隔离角色） ----------

def test_baseline_carries_meta(roles_dir, card):
    meta = {"system_prompt_sha": "abc12345", "provider_models": {"agnes/gpt-x": 2},
            "questions": "d74-10"}
    res = metrics_op.metrics_record(card, _items(), label="first",
                                   set_as_baseline=True, meta=meta, now=NOW)
    assert res.ok is True

    box = _box(roles_dir, card)
    assert isinstance(box.get("baseline"), dict)
    assert box["baseline"]["meta"] == meta


# ---------- ③ 同 meta 复跑 → 无 mismatch ----------

def test_same_meta_no_mismatch(roles_dir, card):
    meta = {"system_prompt_sha": "abc12345", "provider_models": {"agnes/gpt-x": 2},
            "questions": "d74-10"}
    metrics_op.metrics_record(card, _items(), label="first", set_as_baseline=True,
                              meta=meta, now=NOW)
    res = metrics_op.metrics_record(card, _items(), label="second", meta=meta, now=NOW2)

    assert res.ok is True
    assert res.data.get("baseline_meta_mismatch") is None


# ---------- ④ 不同 meta → mismatch 标出差异键 ----------

def test_diff_meta_reports_mismatch(roles_dir, card):
    base_meta = {"system_prompt_sha": "abc12345", "provider_models": {"agnes/gpt-x": 2},
                 "questions": "d74-10"}
    new_meta = {"system_prompt_sha": "def67890", "provider_models": {"agnes/gpt-x": 2},
                "questions": "d74-10"}

    metrics_op.metrics_record(card, _items(), label="first", set_as_baseline=True,
                              meta=base_meta, now=NOW)
    res = metrics_op.metrics_record(card, _items(), label="second", meta=new_meta, now=NOW2)

    assert res.ok is True
    diff = res.data.get("baseline_meta_mismatch")
    assert isinstance(diff, dict)
    assert set(diff) == {"system_prompt_sha"}
    assert diff["system_prompt_sha"] == ("abc12345", "def67890")


# ---------- ⑤ 旧基线无 meta → 列出全部当前键 ----------

def test_old_baseline_without_meta(roles_dir, card):
    # 先造一个「旧基线」：不带 meta
    metrics_op.metrics_record(card, _items(), label="old", set_as_baseline=True, now=NOW)

    new_meta = {"system_prompt_sha": "abc12345", "provider_models": {"agnes/gpt-x": 2},
                "questions": "d74-10"}
    res = metrics_op.metrics_record(card, _items(), label="new", meta=new_meta, now=NOW2)

    assert res.ok is True
    diff = res.data.get("baseline_meta_mismatch")
    assert isinstance(diff, dict)
    assert set(diff) == set(new_meta)          # 旧基线缺的键全部列出
    for k in new_meta:
        assert diff[k][0] is None              # 基线侧为 None


# ---------- ⑥ baseline 不被后续 run 覆盖 ----------

def test_baseline_unchanged_after_runs(roles_dir, card):
    meta = {"system_prompt_sha": "abc12345", "provider_models": {"agnes/gpt-x": 2},
            "questions": "d74-10"}
    metrics_op.metrics_record(card, _items(), label="first", set_as_baseline=True,
                              meta=meta, now=NOW)
    before = dict(_box(roles_dir, card)["baseline"])

    metrics_op.metrics_record(card, _items(), label="second", now=NOW2)
    metrics_op.metrics_record(card, _items(), label="third", now=NOW2)

    after = _box(roles_dir, card)["baseline"]
    assert after == before
    assert after["label"] == "first"
