"""tests/test_inject_no_mode.py：inject 签名兼容期行为锁定（WP5a / D-31）。

覆盖：
1. 不传 mode / custom_filter / profile → 旧行为不变：回落 DEFAULT_INJECT_MODE
   （daily），stats.note 注明回落与可用模板清单（T-120）
2. 传 profile="i1i2i3" 不需要 mode → 走三段新路径（stats.profile="i1i2i3"），
   不触发旧路径回落
"""
from __future__ import annotations

import sqlite3

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.operations.inject import inject as inject_operation


@pytest.fixture
def cfg():
    return sgme_config.load_config()


@pytest.fixture
def conns(tmp_path, cfg):
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    yield mem_conn
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


def test_no_mode_no_profile_falls_back_to_daily(conns, cfg):
    """不传 mode/custom_filter/profile → 回落 daily（旧行为完全不变，T-120）。"""
    res = inject_operation(conns, cfg)

    assert res.ok is True
    stats = res.data["stats"]
    assert stats["mode"] == "daily"
    note = str(stats.get("note") or "")
    assert "回落" in note
    assert "daily" in note


def test_profile_i1i2i3_without_mode_skips_fallback(conns, cfg):
    """传 profile="i1i2i3" 不需要 mode：走三段路径，不触发旧路径回落。"""
    res = inject_operation(conns, cfg, profile="i1i2i3")

    assert res.ok is True
    stats = res.data["stats"]
    assert stats["profile"] == "i1i2i3"
    assert stats["mode"] is None
    note = str(stats.get("note") or "")
    assert "回落" not in note
