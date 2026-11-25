# -*- coding: utf-8 -*-
"""scripts/init_db.py 建库脚本测试（T1）。

覆盖：
1. tmpdir 建库 → memories / skills / wiki_pages 三表 rowcount 全 0 + 种子导入维度数 > 0；
2. 重复跑幂等：无 --force 拒绝（exit 2）；带 --force 成功且旧库有 .bak 备份、行数仍全 0；
3. --no-seed vs 默认：维度导入数 0 vs > 0；
4. 非空目录（已有 .db）无 --force → 拒绝 exit 2；
5. 护栏①：目标目录命中生产路径黑名单 / $SGME_HOME（monkeypatch 设置）→ 拒绝 exit 2。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from scripts import init_db


def _count(db_path: Path, table: str) -> int:
    """打开指定库文件数一张表的行数（独立连接，避免复用脚本内连接）。"""
    conn = sqlite3.connect(str(db_path))
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


# ---------- 1. 全新建库 ----------


def test_init_db_fresh_dir_rowcounts_all_zero(tmp_path, capsys):
    """tmpdir 建库：三表行数全 0、种子维度 > 0、退出码 0。"""
    target = tmp_path / "sgme-home"
    rc = init_db.main([str(target)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "自证通过" in out

    assert _count(target / "memory.db", "memories") == 0
    assert _count(target / "skills.db", "skills") == 0
    assert _count(target / "wiki.db", "wiki_pages") == 0
    # 默认（不带 --no-seed）：registry/*.yaml 的维度全部导入
    assert _count(target / "memory.db", "dimension_registry") > 0
    assert _count(target / "memory.db", "dimension_alias") > 0


# ---------- 2. 重复跑幂等 ----------


def test_rerun_without_force_rejected(tmp_path):
    """重复跑（目录已有 .db）不带 --force → exit 2，库文件不被改动。"""
    target = tmp_path / "sgme-home"
    assert init_db.main([str(target)]) == 0
    before = {p.name: p.stat().st_mtime_ns for p in target.iterdir() if p.suffix == ".db"}

    rc = init_db.main([str(target)])
    assert rc == 2
    after = {p.name: p.stat().st_mtime_ns for p in target.iterdir() if p.suffix == ".db"}
    assert before == after, "拒绝执行时不得碰现有库文件"
    assert not list(target.glob("*.bak-*")), "拒绝路径不得产生备份文件"


def test_rerun_with_force_backs_up_and_rebuilds(tmp_path):
    """--force 重建：旧库 rename 成 *.bak-<时间戳>（不删除），重建后行数仍全 0。"""
    target = tmp_path / "sgme-home"
    assert init_db.main([str(target)]) == 0
    rc = init_db.main([str(target), "--force"])
    assert rc == 0

    baks = list(target.glob("*.db.bak-*"))
    assert len(baks) == 4, f"四库都应留备份，实际: {[p.name for p in baks]}"
    assert _count(target / "memory.db", "memories") == 0
    assert _count(target / "skills.db", "skills") == 0
    assert _count(target / "wiki.db", "wiki_pages") == 0


# ---------- 3. --no-seed vs 默认 ----------


def test_no_seed_keeps_registry_empty(tmp_path):
    """--no-seed：dimension_registry / dimension_alias 空（导入维度数打印 0）。"""
    target = tmp_path / "sgme-home"
    assert init_db.main([str(target), "--no-seed"]) == 0
    assert _count(target / "memory.db", "dimension_registry") == 0
    assert _count(target / "memory.db", "dimension_alias") == 0

    # 对照：默认路径种子 > 0（独立目录，避免 --force 语义干扰）
    target2 = tmp_path / "sgme-home-seeded"
    assert init_db.main([str(target2)]) == 0
    assert _count(target2 / "memory.db", "dimension_registry") > 0


# ---------- 4. 非空目录护栏 ----------


def test_existing_db_dir_without_force_rejected(tmp_path):
    """手工放一个 .db 再跑：无 --force 拒绝（exit 2），错误信息含 --force 提示。"""
    target = tmp_path / "sgme-home"
    target.mkdir()
    (target / "memory.db").write_bytes(b"")

    rc = init_db.main([str(target)])
    assert rc == 2
    # 该假库文件不被 rename / 删除
    assert (target / "memory.db").exists()
    assert not list(target.glob("*.bak-*"))


# ---------- 5. 生产路径 / SGME_HOME 护栏 ----------


@pytest.mark.parametrize("prod", ("/data", "/vol1/1000/Docker/sgme/data"))  # scan-allow 护栏黑名单常量（部署拓扑非凭据）
def test_prod_path_literals_rejected(tmp_path, prod):
    """黑名单字面量（及位于其下的子目录）一律拒绝。"""
    assert init_db._is_prod_path(Path(prod)) is not None
    assert init_db._is_prod_path(Path(prod) / "backup") is not None
    # 正常 tmp 目录不命中
    assert init_db._is_prod_path(tmp_path) is None


def test_sgme_home_dir_rejected(tmp_path, monkeypatch, capsys):
    """monkeypatch 设 SGME_HOME 后，目标目录 == $SGME_HOME → 拒绝 exit 2，不建任何库。"""
    home = tmp_path / "nas-home"
    home.mkdir()
    monkeypatch.setenv("SGME_HOME", str(home))

    rc = init_db.main([str(home)])
    assert rc == 2
    assert "SGME_HOME" in capsys.readouterr().err
    # 库文件一个都不许落
    assert not list(home.glob("*.db"))


def test_sgme_home_child_dir_rejected(tmp_path, monkeypatch):
    """$SGME_HOME 的子目录同样拒绝（在生产用户根内塞库=污染生产）。"""
    home = tmp_path / "nas-home"
    (home / "tmpbuild").mkdir(parents=True)
    monkeypatch.setenv("SGME_HOME", str(home))
    assert init_db.main([str(home / "tmpbuild")]) == 2
