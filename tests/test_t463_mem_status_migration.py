# -*- coding: utf-8 -*-
"""T-463②：_migrate_mem_status 逐列自愈。

历史实现只在 `"status" not in cols` 时一次性补 status/rejected_at/reject_reason。
半迁移（status 已补、后两列未补）时因 status 已存在而永久跳过，rejected_at /
reject_reason 永远缺失。本测试锁定逐列 PRAGMA 检查、逐列补。
"""
from __future__ import annotations

import sqlite3

from sgme.data import db


def _cols(conn, table="memories"):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def test_partial_migration_fills_rejected_columns():
    """模拟半迁移：status 已有、rejected_at/reject_reason 缺失 → 两列必须补上。"""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE memories ("
        "memory_id TEXT PRIMARY KEY, content TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'active')"
    )
    conn.execute("INSERT INTO memories (memory_id, content) VALUES ('m1', 'x')")
    conn.commit()

    db._migrate_mem_status(conn)

    cols = set(_cols(conn))
    assert {"status", "rejected_at", "reject_reason"} <= cols, cols
    # 存量行默认 active（NOT NULL DEFAULT 生效）
    assert conn.execute("SELECT status FROM memories WHERE memory_id='m1'").fetchone()[0] == "active"


def test_partial_migration_idempotent_and_no_data_loss():
    """全部列已存在 → 无操作；重复执行安全且不动既有值。"""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE memories ("
        "memory_id TEXT PRIMARY KEY, content TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'active', rejected_at TEXT, reject_reason TEXT)"
    )
    conn.execute(
        "INSERT INTO memories (memory_id, content, status, rejected_at, reject_reason) "
        "VALUES ('m1', 'x', 'rejected', '2026-12-02T00:00:00Z', '用户纠错')"
    )
    conn.commit()

    db._migrate_mem_status(conn)
    db._migrate_mem_status(conn)

    row = conn.execute(
        "SELECT status, rejected_at, reject_reason FROM memories WHERE memory_id='m1'"
    ).fetchone()
    assert row == ("rejected", "2026-12-02T00:00:00Z", "用户纠错")
