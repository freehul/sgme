"""tests/test_wiki_raw_legacy.py：D21-38 遗留端点契约（GET /v1/wiki/raw/{hash}）。

背景（2026-12-02）：
- D21-38 已定案：wiki **不实现** `wiki_raw/`，该端点按**废弃端点**处理。
- 现状调用方未迁移：doubao / mimo / workbuddy / zcode 四个适配器仍发布
  `wiki-raw` CLI 并直连本端点（见 tests/test_audit_wiki_raw.py 的调用方清单）。
- 因此处置路径为「保留端点 + 标记废弃，调用方迁移后移除」；本文件锁定保留
  期间的兼容契约：
  1. 端点仍挂载、仍需 agent key（不因废弃而放开鉴权）；
  2. 无原件目录 → 404 ERR_NOT_FOUND；有归档文件 → 200 原样返回；
  3. 端点自身的 404 / 命中响应带 `Deprecation: true`（鉴权拒绝由中间件产生，
     不属于端点响应），让调用方/网关可观测废弃状态。

D21-38 全量落地（删除端点）时，本文件与路由一并移除。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sgme.data import db as db_mod
from sgme.server.app import create_app


@pytest.fixture
def app(tmp_path):
    mem = db_mod.connect_memory(tmp_path / "data")
    session = db_mod.connect_session(tmp_path / "data")
    wiki = db_mod.connect_wiki(tmp_path / "data")
    cfg = {
        "paths": {"data_dir": str(tmp_path / "data")},
        "dimensions": {},
        "aliases": {},
    }
    application = create_app(
        cfg=cfg,
        mem_conn=mem,
        session_conn=session,
        wiki_conn=wiki,
        admin_key="test-admin",
        agent_key="test-agent",
        bearer_token="",
        agent_store_path=tmp_path / "agent_keys.json",
    )
    yield application
    db_mod.close(mem)
    db_mod.close(session)
    db_mod.close(wiki)


@pytest.fixture
def client(app):
    return TestClient(app)


AGENT = {"X-API-Key": "test-agent"}


def test_endpoint_still_mounted(client):
    """废弃窗口内端点必须仍挂载（适配器迁移完成前不得摘除）。"""
    assert "/v1/wiki/raw/{file_hash}" in client.app.openapi()["paths"]


def test_raw_endpoint_requires_agent_key(client):
    """废弃不等于放开鉴权：无 key 仍拒绝。"""
    r = client.get("/v1/wiki/raw/abc123")
    assert r.status_code in (401, 403)


def test_raw_endpoint_404_when_archive_missing(client):
    """无 wiki_raw/ 归档目录 → 404 ERR_NOT_FOUND（兼容既有适配器错误处理）。"""
    r = client.get("/v1/wiki/raw/abc123", headers=AGENT)
    assert r.status_code == 404
    # 统一异常处理器把 detail.error 摊平到顶层（与全站错误契约一致）
    assert r.json()["error"]["code"] == "ERR_NOT_FOUND"


def test_raw_endpoint_serves_archived_file(client, tmp_path):
    """调用方迁移前，归档文件仍可按 hash 下载（原样返回字节）。"""
    raw_dir = tmp_path / "data" / "wiki_raw" / "sub"
    raw_dir.mkdir(parents=True)
    (raw_dir / "abc123.txt").write_bytes(b"legacy raw payload")

    r = client.get("/v1/wiki/raw/abc123", headers=AGENT)
    assert r.status_code == 200
    assert r.content == b"legacy raw payload"


def test_raw_endpoint_marks_deprecation_on_404(client):
    """D21-38 废弃状态必须可观测：404 响应带 Deprecation: true。"""
    r = client.get("/v1/wiki/raw/abc123", headers=AGENT)
    assert r.headers.get("deprecation") == "true"


def test_raw_endpoint_marks_deprecation_on_hit(client, tmp_path):
    """命中同样带废弃标记（FileResponse 分支不能漏）。"""
    raw_dir = tmp_path / "data" / "wiki_raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / "abc123.bin").write_bytes(b"x")

    r = client.get("/v1/wiki/raw/abc123", headers=AGENT)
    assert r.status_code == 200
    assert r.headers.get("deprecation") == "true"
