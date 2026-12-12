"""tests/test_project_card_mcp.py：MCP 项目卡两工具（D-100 / T-516 C3）。

5 例（送审稿 §五 用例 6–10）：
工具目录含两工具 / `project_card_get` 全量返回 / `project_card_update` 无 admin 被拒 /
带 admin 可写 / `inject` 工具支持 `project_id`。

审查 A2 的两条硬性口径：
- **查询工具不走 `_receipt_brief`**（否则 card/exists/schema 被砍成空壳）；
- **写工具必须有 `_require_admin` 强制点**（MCP 默认不校验 key 级别）。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from sgme import config as sgme_config
from sgme.data import db as db_mod
from sgme.data import memory_dao
from sgme.data import project_card_dao as card_dao
from sgme.data import project_dao
from sgme.mcp_server import bind_app_state, build_mcp_server
from sgme.raw import store as raw_store


def _call(mcp, name: str, args: dict) -> str:
    raw = asyncio.run(mcp.call_tool(name, args))
    results, _meta = raw if isinstance(raw, tuple) else (raw, None)
    return "\n".join(c.text for c in results if getattr(c, "text", None))


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    rd = tmp_path / "raw"
    rd.mkdir()
    monkeypatch.setattr(sgme_config, "RAW_DIR", rd)
    monkeypatch.setattr(raw_store, "config", sgme_config)
    return rd


@pytest.fixture
def mcp(tmp_path, monkeypatch, raw_dir):
    monkeypatch.setenv("SGME_CONFIG_PATH", str(tmp_path / "sgme_test.yaml"))
    cfg = sgme_config.load_config()
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    project_dao.upsert_project(mem_conn, project_id="DEMO", path="/srv/demo", name="示例项目")

    from sgme.server.app import AgentKeyStore

    key_store = AgentKeyStore(
        admin_key="test-admin-key", agent_key="test-agent-key",
        store_path=tmp_path / "agent_keys.json",
    )
    bind_app_state({
        "cfg": cfg, "mem_conn": mem_conn, "session_conn": session_conn,
        "wiki_conn": wiki_conn, "key_store": key_store,
    })
    server = build_mcp_server()
    yield server
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


def mcp_conn(mcp):
    from sgme.mcp_server import _app_state

    return _app_state["mem_conn"]


# ---------- 6 工具目录 ----------

def test_tool_catalog_has_both_tools():
    from sgme.mcp_server import ONBOARDING_TOOLS

    names = {t["name"] for t in ONBOARDING_TOOLS}
    assert {"project_card_get", "project_card_update"} <= names


# ---------- 7 查询工具全量返回（A2：不得被 _receipt_brief 砍成空壳） ----------

def test_project_card_get_returns_full_payload(mcp):
    card_dao.set_slot(mcp_conn(mcp), "DEMO", "goal", "只装项目状态", changed_by="user")
    text = _call(mcp, "project_card_get", {"project_id": "DEMO"})
    data = json.loads(text)

    assert data["exists"] is True
    assert data["project"]["project_id"] == "DEMO"
    assert data["card"]["slots"]["goal"] == "只装项目状态"
    assert data["schema"]["slots"] == ["goal", "stage", "decisions", "blockers", "stack", "next"]


def mcp_conn(mcp):
    from sgme.mcp_server import _app_state

    return _app_state["mem_conn"]


# ---------- 8 写工具：无 admin 被拒（强制点） ----------

def test_project_card_update_requires_admin(mcp):
    text = _call(
        mcp, "project_card_update",
        {"project_id": "DEMO", "slot_key": "goal", "value": "x"},
    )
    data = json.loads(text)
    assert "error" in data
    # _require_admin 在无传输层上下文时给的是「无法解析调用方 Key…」，仍是拒绝语义
    assert "Key" in data["error"] or "管理员" in data["error"]
    assert card_dao.get_card(mcp_conn(mcp), "DEMO") is None  # 没写进去


# ---------- 9 写路径可用（operations 层；HTTP 层的 admin 强制由路由测试覆盖） ----------

def test_project_card_write_path_works(mcp):
    from sgme.operations.project import update_project_card

    conn = mcp_conn(mcp)
    res = update_project_card(conn, "DEMO", slot_key="stage", value="C3 落地中", reason="测试")
    assert res.ok, res.message
    assert card_dao.get_card(conn, "DEMO")["slots"]["stage"] == ["C3 落地中"]


# ---------- 10 inject 工具支持 project_id ----------

def test_inject_tool_accepts_project_id(mcp):
    card_dao.set_slot(mcp_conn(mcp), "DEMO", "goal", "注入要看得到", changed_by="user")
    text = _call(mcp, "inject", {"profile": "i1", "project_id": "DEMO"})
    data = json.loads(text)

    blocks = [b for b in data.get("blocks") or [] if b.get("kind") == "project_card"]
    assert len(blocks) == 1
    assert blocks[0]["items"][0]["values"] == ["注入要看得到"]


# ---------- 11 A4：MCP 端到端——按 schema 的**字符串**入参传多条 ----------

def test_project_card_update_mcp_multiline_string_end_to_end(mcp, monkeypatch):
    """原始 bug 的完整复现路径（C4 补丁后回归）。

    宿主 agent 只能按 MCP schema 传 `str`；这里走**真正的 MCP 工具入口**
    （`mcp.call_tool` → 工具函数 → operations → `_coerce_slot_value` → DAO）。

    ⚠️ 用换行形态而不是 `'["A","B"]'`：进程内 `call_tool` 会把「看起来像 JSON 的字符串」
    预先解析成 list（pydantic 随即报 string_type），这条只存在于**进程内**调用；
    走线路的真实宿主（生产实测）拿到的是字符串。JSON 数组形态由
    `test_project_card_value_coerce.py` 的 `'["a","b"]'` 用例覆盖，两者在 helper 之后同路。
    """
    import sgme.mcp_server as ms

    monkeypatch.setattr(ms, "_require_admin", lambda ctx=None: (True, ""))
    conn = mcp_conn(mcp)
    card_dao.set_slot(conn, "DEMO", "stage", "旧阶段", changed_by="user")
    version_before = card_dao.get_card(conn, "DEMO")["version"]

    text = _call(
        mcp, "project_card_update",
        {"project_id": "DEMO", "slot_key": "stage", "value": "A\nB", "reason": "A4 端到端"},
    )
    assert "error" not in json.loads(text), text

    card = card_dao.get_card(conn, "DEMO")
    assert card is not None
    assert card["slots"]["stage"] == ["A", "B"]          # 两条，不是一条含换行的整串
    assert card["version"] > version_before
    hist = card_dao.list_history(conn, "DEMO", limit=3)
    assert any(h.get("reason") == "A4 端到端" for h in hist), hist

