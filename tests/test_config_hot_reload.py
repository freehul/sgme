"""D-8 配置热重载回归（2026-12-02）。

既有「部分段热生效」= ``PUT /v1/admin/config`` 就地改内存 + 落盘；本组用例锁
**磁盘 → 内存**方向：

1. ``reload_runtime_config`` 从磁盘重读并**就地替换**（cfg 对象引用不变——长驻
   进程里各模块/闭包持有的引用仍在）；
2. 重载失败保留旧配置（坏 yaml 不得把服务打挂）；
3. 定时检测（``config_watcher.check_once``）与手动端点
   （``POST /v1/admin/config/reload``）走同一条重载链。
"""
from __future__ import annotations

import os
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.engine import config_watcher

ADMIN_HEADERS = {"X-API-Key": "test-admin-key"}
AGENT_HEADERS = {"X-API-Key": "test-agent-key"}


def _write_sgme(path, max_merges: int = 7) -> None:
    """写一份最小 sgme.yaml（只含 scene_gc 段，其余走默认合并）。"""
    path.write_text(
        yaml.safe_dump({"scene_gc": {"max_merges": max_merges}}, allow_unicode=True),
        encoding="utf-8",
    )


def _bump_mtime(path) -> None:
    """把 mtime 推后 5 秒——保证指纹一定变化（秒级文件系统也不漏检）。"""
    future = time.time() + 5
    os.utime(path, (future, future))


@pytest.fixture
def cfg_path(tmp_path, monkeypatch):
    """SGME_CONFIG_PATH 指向 tmp 文件（读/写/热重载同一路径）。"""
    path = tmp_path / "sgme_hot.yaml"
    _write_sgme(path, 7)
    monkeypatch.setenv("SGME_CONFIG_PATH", str(path))
    return path


# ---------- 1. 就地重载 ----------


def test_reload_runtime_config_reads_disk_in_place(cfg_path):
    """改盘 → 重载 → 同一 cfg 对象看到新值（调用方引用不失效）。"""
    cfg = sgme_config.load_config()
    assert cfg["scene_gc"]["max_merges"] != 11

    _write_sgme(cfg_path, 11)
    same = sgme_config.reload_runtime_config(cfg)

    assert same is cfg
    assert cfg["scene_gc"]["max_merges"] == 11


def test_reload_preserves_runtime_dimensions(cfg_path):
    """注册表维度以 DB 回刷结果为运行时真相：热重载不得用 YAML 覆盖它。"""
    cfg = sgme_config.load_config()
    cfg["dimensions"] = [{"id": "runtime_only", "display_name": "运行时维度"}]
    cfg["_yaml_dimension_ids"] = {"runtime_only"}

    sgme_config.reload_runtime_config(cfg)

    assert cfg["dimensions"] == [{"id": "runtime_only", "display_name": "运行时维度"}]
    assert cfg["_yaml_dimension_ids"] == {"runtime_only"}


def test_reload_failure_keeps_old_config(cfg_path):
    """坏 yaml：抛异常但旧 cfg 原样保留（热重载不得半途清空配置）。"""
    cfg = sgme_config.load_config()
    before = cfg["scene_gc"]["max_merges"]

    cfg_path.write_text("scene_gc: [unclosed\n", encoding="utf-8")
    with pytest.raises(Exception):
        sgme_config.reload_runtime_config(cfg)

    assert cfg["scene_gc"]["max_merges"] == before


# ---------- 2. 定时检测 ----------


def test_check_once_detects_change(cfg_path):
    """首次调用只建基线；mtime 变化后重载一次；无变化不重复重载。"""
    cfg = sgme_config.load_config()
    state: dict = {}

    assert config_watcher.check_once(cfg, state=state) is False

    _write_sgme(cfg_path, 13)
    _bump_mtime(cfg_path)
    assert config_watcher.check_once(cfg, state=state) is True
    assert cfg["scene_gc"]["max_merges"] == 13

    assert config_watcher.check_once(cfg, state=state) is False


def test_scheduler_start_stop_idempotent(cfg_path):
    """定时器幂等启动 / 可停止（测试结束不留后台线程）。"""
    cfg = sgme_config.load_config()
    cfg["hot_reload"] = {"enabled": True, "interval_s": 0.05}

    assert config_watcher.ensure_scheduler(cfg, interval_s=0.05) is True
    assert config_watcher.ensure_scheduler(cfg) is False
    assert config_watcher.stop_scheduler(timeout=2.0) is True


# ---------- 3. 手动端点 ----------


@pytest.fixture
def app(tmp_path, cfg_path, monkeypatch):
    """隔离 FastAPI 应用（tmp data/ + SGME_CONFIG_PATH 配置）。"""
    monkeypatch.setenv("SGME_CONFIG_PATH", str(cfg_path))
    cfg = sgme_config.load_config()
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])

    from sgme.server.app import create_app

    application = create_app(
        cfg=cfg,
        mem_conn=mem_conn,
        session_conn=session_conn,
        wiki_conn=wiki_conn,
        admin_key="test-admin-key",
        agent_key="test-agent-key",
        agent_store_path=tmp_path / "agent_keys.json",
    )
    yield application
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


@pytest.fixture
def client(app):
    return TestClient(app)


def test_reload_endpoint_reads_external_write(app, client, cfg_path):
    """外部直接改盘（绕过接口）后，POST /v1/admin/config/reload 立即生效。"""
    _write_sgme(cfg_path, 15)
    _bump_mtime(cfg_path)

    resp = client.post("/v1/admin/config/reload", headers=ADMIN_HEADERS)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert app.state.cfg["scene_gc"]["max_merges"] == 15


def test_reload_endpoint_requires_admin(client):
    """Agent Key → 403。"""
    resp = client.post("/v1/admin/config/reload", headers=AGENT_HEADERS)
    assert resp.status_code == 403
