# -*- coding: utf-8 -*-
"""T-463④：500 全局异常处理器不向客户端回传异常细节。

历史实现 500 响应含 `f"内部错误: {exc}"`——数据库路径、SQL 片段、第三方
返回体等内部信息随异常字符串泄漏给调用方。本测试锁定：通用文案 + request_id，
异常细节只进日志。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sgme.data import db as db_mod
from sgme.server.app import create_app


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.delenv("SGME_BEARER_TOKEN", raising=False)
    mem = db_mod.connect_memory(tmp_path / "data")
    session = db_mod.connect_session(tmp_path / "data")
    wiki = db_mod.connect_wiki(tmp_path / "data")
    cfg = {"paths": {"data_dir": str(tmp_path / "data")}, "dimensions": {}, "aliases": {}}
    application = create_app(
        cfg=cfg, mem_conn=mem, session_conn=session, wiki_conn=wiki,
        admin_key="test-admin", agent_key="test-agent",
        bearer_token="", agent_store_path=tmp_path / "agent_keys.json",
    )
    yield application
    db_mod.close(mem)
    db_mod.close(session)
    db_mod.close(wiki)


def test_unhandled_exception_hides_detail_and_returns_request_id(app):
    secret = "db_password=s3cr3t /v1/secret/path"

    @app.post("/__t463_boom")
    def _boom():
        raise RuntimeError(secret)

    client = TestClient(app, raise_server_exceptions=False)
    r = client.post("/__t463_boom")

    assert r.status_code == 500
    body = r.json()
    assert body["error"]["code"] == "ERR_INTERNAL"
    # 异常字符串（含内部细节）绝不回传
    assert secret not in r.text
    assert "内部错误" in body["error"]["message"]
    # 给用户一个可报障的关联 id
    request_id = body["error"].get("details", {}).get("request_id")
    assert request_id, body
    assert len(request_id) >= 8
