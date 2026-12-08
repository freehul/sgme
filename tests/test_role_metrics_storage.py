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


# ---------- T-496：旧基线归档（D-74「旧快照可追溯」） ----------

def test_archive_baseline_moves_old_baseline_into_runs(env):
    """旧 baseline 归档进 runs（label 带 archived-baseline 前缀），原 runs 顺序不动。"""
    rd, md = env
    box = {"baseline": {"label": "q8b-distorted", "avg_chars": 802.0},
           "runs": [{"label": "r1"}, {"label": "r2"}], "latest": {}}

    got = roles_mod.archive_baseline(box, "20261208T120000Z")

    assert "baseline" not in got, "旧 baseline 键应被清掉（随后写新基线）"
    labels = [r.get("label") for r in got["runs"]]
    assert labels[:2] == ["r1", "r2"], "既有 run 顺序不应被打乱"
    assert labels[-1] == "archived-baseline-20261208T120000Z"
    assert got["runs"][-1]["avg_chars"] == 802.0, "归档条目要保留原基线数值"
    assert got["runs"][-1].get("archived_reason")


def test_archive_baseline_noop_without_baseline(env):
    """没有 baseline 时归档是空操作（不造假条目）。"""
    rd, md = env
    got = roles_mod.archive_baseline({"runs": [{"label": "r1"}]}, "ts")
    assert got.get("baseline") is None
    assert [r.get("label") for r in got["runs"]] == ["r1"]


def test_archive_baseline_survives_runs_cap(env, monkeypatch):
    """runs 已到上限时归档仍不被挤掉（archived 追加在末尾，截尾保留最新）。"""
    rd, md = env
    monkeypatch.setattr(roles_mod, "METRICS_RUNS_KEEP", 3)
    box = {"baseline": {"label": "old", "avg_chars": 1.0},
           "runs": [{"label": f"r{i}"} for i in range(3)]}

    got = roles_mod.archive_baseline(box, "ts")

    labels = [r.get("label") for r in got["runs"]]
    assert len(labels) == 3
    assert labels[-1] == "archived-baseline-ts", "归档条目必须活过截断"
    assert "r0" not in labels, "最旧的普通 run 应被截掉"


def test_append_baseline_history_is_append_only(env):
    """jsonl 追加式历史：多次归档逐行累积，永不覆盖、永不截断。"""
    rd, md = env
    n1 = roles_mod.append_baseline_history(md, "probe", {"label": "first", "avg_chars": 802.0})
    n2 = roles_mod.append_baseline_history(md, "probe", {"label": "second", "avg_chars": 1599.8})

    assert (n1, n2) == (1, 2), "返回值应是写入后的累计行数"
    lines = (md / "probe.baselines.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert [json.loads(x)["label"] for x in lines] == ["first", "second"]


def test_append_baseline_history_creates_dir(env):
    """目录不存在时自动创建（首次归档即用）。"""
    rd, md = env
    md2 = md.parent / "fresh_metrics"
    assert not md2.exists()
    assert roles_mod.append_baseline_history(md2, "probe", {"label": "x"}) == 1
    assert (md2 / "probe.baselines.jsonl").exists()
