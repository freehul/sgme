"""tests/test_role_metrics_storage.py：D-74 测量快照的存储边界（T-494）。

背景：`save_metrics` 原本把指标写进 `roles/<id>.json` 的 `extensions.sgme_metrics`，
而 `roles/` 是**入库文件** → 每跑一次基线就产生一次 git 改动，还会把 provider /
模型名写进公开仓；连带 `save_role` 会刷新 `data.updated_at`。

用户 2026-12-07 定（候选 2）：指标改落 `data/role_metrics/<role_id>.json`
——`/data/` 已在 `.gitignore:28` 整体忽略，天然不入库。

本文件锁住四条：
① 存指标**不污染角色卡**（角色卡文件字节不变）
② 从独立文件读回（跨实例、重新读盘）
③ 文件损坏 → 返回空对象且不抛（只读路径不炸）
④ 目录不存在时自动创建（首次写入即用）
"""

from __future__ import annotations

import json

import pytest

from sgme.care import roles as roles_mod


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离的 roles 目录 + metrics 目录。"""
    rd = tmp_path / "roles"
    rd.mkdir(exist_ok=True)
    md = tmp_path / "data" / "role_metrics"
    roles_mod.save_role(rd, "probe", {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": {"name": "存储探针", "description": "测试卡", "extensions": {}},
    })
    return rd, md


def test_save_does_not_touch_role_card(env):
    """① 存指标后角色卡字节不变（不再把运行时数据写进入库文件）。"""
    rd, md = env
    fp = rd / "probe.json"
    before = fp.read_bytes()

    ok = roles_mod.save_metrics(md, "probe", {"runs": [], "latest": {"n": 1}})
    assert ok is True
    assert fp.read_bytes() == before, "角色卡被测量写入改动了"

    # 指标确实落在独立文件
    assert (md / "probe.json").exists()


def test_load_roundtrip_from_file(env):
    """② 写进去能从独立文件读回（不是内存态）。"""
    rd, md = env
    box = {"baseline": {"label": "b", "meta": {"system_prompt_sha": "abc"}},
           "runs": [{"label": "r1"}], "latest": {"label": "r1"}}
    roles_mod.save_metrics(md, "probe", box)

    got = roles_mod.load_metrics(md, "probe")
    assert got == box


def test_corrupt_file_returns_empty_without_raise(env):
    """③ 文件损坏 → 空对象 + 不抛（只读路径不能因坏文件炸掉装配）。"""
    rd, md = env
    md.mkdir(parents=True, exist_ok=True)
    (md / "probe.json").write_text("{ not json", encoding="utf-8")

    assert roles_mod.load_metrics(md, "probe") == {}


def test_save_creates_missing_dir(env):
    """④ 目录不存在时 save 自动创建（首次跑基线即用）。"""
    rd, md = env
    assert not md.exists()

    assert roles_mod.save_metrics(md, "probe", {"runs": []}) is True
    assert (md / "probe.json").exists()
    # atomic 写入不应留下 .tmp
    assert not list(md.glob("*.tmp"))
