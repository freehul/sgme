"""tests/test_audit_wiki_raw.py：D21-38 / wiki raw 端点 文档↔代码一致性审计。

审计对象（2026-12-02 定案路径：**保留端点，调用方迁移后移除**）：

1. 设计总纲 L497「出处 ≠ 原件留存」不得再宣称 `wiki/raw/` 已实现/端点可用；
   必须写明「遗留端点，按 D21-38 废弃计划，调用方迁移后移除」。
2. 台账 D21-38 的口径保持「按废弃端点处理」。
3. 端点保留的**理由**必须仍成立：四个适配器仍发布 `wiki-raw` CLI 并直连
   `/v1/wiki/raw/{hash}`；前端 ui/ 无调用方。调用方任一变化 → 本审计红，
   提醒按 D21-38 推进迁移/摘除，而不是让「遗留」变成永久。
4. 端点仍挂载（废弃窗口内不得提前删除）。

docs/design、docs/plans 为私有忽略目录；在无这两份文档的检出中跳过文档断言。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sgme.data import db as db_mod
from sgme.server.app import create_app

ROOT = Path(__file__).resolve().parents[1]
DESIGN_DOC = ROOT / "docs" / "design" / "SGME-设计总纲-v2.0.md"
DECISION_LEDGER = ROOT / "docs" / "plans" / "D-决策施工台账.md"

ADAPTERS = ("doubao", "mimo", "workbuddy", "zcode")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _require(path: Path) -> None:
    if not path.exists():
        pytest.skip(f"{path} 不在本检出（私有忽略目录）")


@pytest.fixture
def client(tmp_path):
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
    yield TestClient(application)
    db_mod.close(mem)
    db_mod.close(session)
    db_mod.close(wiki)


# ---------- 1. 设计总纲口径 ----------


def test_design_doc_marks_legacy_endpoint():
    """L497 必须与 D21-38 一致：不实现 wiki_raw/，端点为遗留、迁移后移除。"""
    _require(DESIGN_DOC)
    lines = _read(DESIGN_DOC).splitlines()
    bullets = [ln for ln in lines if "出处 ≠ 原件留存" in ln]
    assert len(bullets) == 1, "设计总纲应恰有一条「出处 ≠ 原件留存」口径"
    bullet = bullets[0]
    assert "遗留端点" in bullet
    assert "D21-38" in bullet
    assert "调用方迁移后移除" in bullet
    assert "已实现" not in bullet, "L497 不得再宣称 wiki/raw/ 已实现"


# ---------- 2. 台账口径 ----------


def test_decision_ledger_keeps_deprecated_wording():
    """D21-38 仍是「按废弃端点处理」；不得被本次处置改写成「保留可用」。"""
    _require(DECISION_LEDGER)
    rows = [
        ln for ln in _read(DECISION_LEDGER).splitlines() if ln.startswith("| D21-38 ")
    ]
    assert len(rows) == 1
    assert "按废弃端点处理" in rows[0]


# ---------- 3. 调用方清单（端点保留的理由） ----------


def test_no_frontend_caller():
    """前端 ui/src 不调用该端点；有调用方则必须先迁移再收口。"""
    ui_src = ROOT / "ui" / "src"
    if not ui_src.is_dir():
        pytest.skip("ui/src 不在本检出")
    needles = ("/v1/wiki/raw", "wiki_raw", "wiki-raw")
    hits = []
    for path in ui_src.rglob("*"):
        if path.is_file() and path.suffix in {".ts", ".tsx", ".js", ".vue"}:
            text = _read(path)
            if any(n in text for n in needles):
                hits.append(str(path.relative_to(ROOT)))
    assert hits == [], f"前端新增 wiki raw 调用方：{hits}"


def test_adapter_wiki_raw_callers_present():
    """四个适配器仍在发布 wiki-raw → 端点保留迁移清单必须覆盖它们。"""
    missing = []
    for name in ADAPTERS:
        client_py = ROOT / "adapters" / name / "scripts" / "sgme_client.py"
        assert client_py.exists(), f"适配器客户端缺失: {client_py}"
        text = _read(client_py)
        if "/v1/wiki/raw/" not in text:
            missing.append(f"{name}: 方法未直连 /v1/wiki/raw")
        if '"cli": "wiki-raw"' not in text:
            missing.append(f"{name}: CLI 未注册 wiki-raw")
    assert missing == [], f"调用方变化，需按 D21-38 更新迁移清单: {missing}"


# ---------- 4. 端点仍在（废弃窗口） ----------


def test_endpoint_mounted_during_deprecation(client):
    assert "/v1/wiki/raw/{file_hash}" in client.app.openapi()["paths"]
