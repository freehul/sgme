"""MCP Server 测试：工具集完整性 + 核心工具调用（server 侧直调，不起 HTTP）。

注意：config_update 会落盘 sgme.yaml——测试用 SGME_CONFIG_PATH 环境变量隔离。
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sqlite3

import pytest

from sgme import config as sgme_config
from sgme.mcp_server import bind_app_state, build_mcp_server, mount_mcp
from sgme.raw import store as raw_store
from sgme.data import db as db_mod
from sgme.data import memory_dao


def _call(mcp, name: str, args: dict):
    """同步包装 async call_tool → 返回 (results: list[TextContent], meta)。

    统一解包为 (text, meta)。
    """
    raw = asyncio.run(mcp.call_tool(name, args))
    results, meta = raw if isinstance(raw, tuple) else (raw, None)
    text = "\n".join(c.text for c in results if getattr(c, "text", None))
    return text, meta


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    rd = tmp_path / "raw"
    rd.mkdir()
    monkeypatch.setattr(sgme_config, "RAW_DIR", rd)
    monkeypatch.setattr(raw_store, "config", sgme_config)
    return rd


@pytest.fixture
def mcp(tmp_path, monkeypatch, raw_dir):
    """构建绑定隔离 app_state 的 MCP server。"""
    # 配置落盘隔离
    monkeypatch.setenv("SGME_CONFIG_PATH", str(tmp_path / "sgme_test.yaml"))
    cfg = sgme_config.load_config()
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])
    from sgme.server.app import AgentKeyStore

    _key_store = AgentKeyStore(admin_key="test-admin-key", agent_key="test-agent-key",
                               store_path=tmp_path / "agent_keys.json")
    bind_app_state({
        "cfg": cfg, "mem_conn": mem_conn,
        "session_conn": session_conn, "wiki_conn": wiki_conn,
        "key_store": _key_store,
    })
    server = build_mcp_server()
    yield server
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


def test_mcp_tools_available(mcp):
    """工具集完整性（2026-08-14：+signal 三工具 + role 四工具；ST-36 M2：+skills 四工具）。"""
    tools = asyncio.run(mcp.list_tools())
    names = [t.name for t in tools]
    expected = {"append", "inject", "search", "memory_get", "memory_reject",
                "memory_unreject",
                "refine_trigger", "refine_batch", "refine_status",
                "stats", "health", "config_get", "config_update", "agent_onboarding",
                "idea_add", "demand_create", "project_register",
                "signal_pull", "signal_claim", "signal_ack", "signal_clear",
                "role_list", "role_assemble", "role_active_get", "role_active_set",
                "skill_search", "skill_digest", "skill_get", "skill_materialize",
                "credential_get", "credential_list"}
    assert expected <= set(names), f"缺工具: {expected - set(names)}"
    # D-37 v1.2：文件 / 二进制凭据不进 MCP 文本面 → 不得新增 credential_file_*
    # （工具集只加不减；这里断言的是「二进制没有文本工具」这条口径）
    assert not {n for n in names if n.startswith("credential_file")}, (
        f"MCP 不应新增文件类凭据工具: {sorted(n for n in names if n.startswith('credential_file'))}"
    )


# ---------- ST-36 M2：技能四级披露四工具 ----------

ALPHA_MCP_MD = (
    "---\n"
    "name: alpha\n"
    "description: 技能A简介——NAS 部署流水线\n"
    "version: 1.2.0\n"
    "category: deploy\n"
    "uses:\n"
    "  - beta\n"
    "---\n"
    "# Alpha 总纲\n"
    "docker compose up -d\n"
    "\n"
    "## 踩坑\n"
    "端口冲突先查 netstat\n"
)


@pytest.fixture
def mcp_skills_env(mcp, tmp_path, monkeypatch):
    """给已绑定的 _app_state.cfg 注入 skills 段 + 造 tmp 技能树。"""
    from sgme.mcp_server import _app_state

    d = tmp_path / "skills_tree_mcp"
    (d / "alpha").mkdir(parents=True)
    (d / "alpha" / "SKILL.md").write_text(ALPHA_MCP_MD, encoding="utf-8")
    cfg = _app_state["cfg"]
    monkeypatch.setitem(cfg, "skills", {
        "enabled": True, "source_dirs": [str(d)], "budget": 40,
        # T-462：服务端强制物化白名单（缺省 deny）
        "materialize_roots": [str(tmp_path)],
    })
    return tmp_path


def test_mcp_skill_search(mcp, mcp_skills_env):
    """skill_search：BM25 命中 → [{name,score,source}]。"""
    text, _ = _call(mcp, "skill_search", {"query": "NAS 部署"})
    data = json.loads(text)
    assert isinstance(data, list) and data
    top = data[0]
    assert top["name"] == "alpha"
    assert "score" in top and top["source"] == "git"


def test_mcp_skill_digest_and_get_section(mcp, mcp_skills_env):
    """skill_digest（L1 frontmatter+骨架+uses）→ skill_get（L2 全文/节选）闭环。"""
    text, _ = _call(mcp, "skill_digest", {"name": "alpha"})
    d = json.loads(text)
    assert "error" not in d, d
    assert d["version"] == "1.2.0" and d["uses"] == ["beta"]
    assert any("踩坑" in s for s in d["sections"])

    text2, _ = _call(mcp, "skill_get", {"name": "alpha"})
    d2 = json.loads(text2)
    assert "netstat" in d2["content"]

    # section 截取（纯标题名 + digest 骨架形态均应命中）
    text3, _ = _call(mcp, "skill_get", {"name": "alpha", "section": "踩坑"})
    d3 = json.loads(text3)
    assert "netstat" in d3["content"]
    assert "docker compose" not in d3["content"]

    text3b, _ = _call(mcp, "skill_get", {"name": "alpha", "section": "## 踩坑"})
    d3b = json.loads(text3b)
    assert "error" not in d3b, d3b
    assert "netstat" in d3b["content"]

    # 不存在 → error（MCP 扁平错误约定）
    text4, _ = _call(mcp, "skill_get", {"name": "ghost"})
    assert "error" in json.loads(text4)


def test_mcp_skill_materialize_roundtrip(mcp, mcp_skills_env, tmp_path):
    """skill_materialize：字节保真落盘 + sha 返回；再 skill_get 校验一致。"""
    dest = tmp_path / "mcp_ws"
    text, _ = _call(mcp, "skill_materialize", {
        "name": "alpha", "dest_dir": str(dest),
    })
    d = json.loads(text)
    assert "error" not in d, d
    out = pathlib.Path(d["path"])
    src = None
    from sgme.mcp_server import _app_state

    tree = _app_state["cfg"]["skills"]["source_dirs"][0]
    src = (pathlib.Path(tree) / "alpha" / "SKILL.md").read_bytes()
    assert out.read_bytes() == src  # 字节保真
    import hashlib

    assert d["sha256"] == hashlib.sha256(src).hexdigest()
    # T-232：成功响应标注落盘侧（产物在服务端文件系统）
    assert d["landing_side"] == "server"


def test_mcp_skill_materialize_crossmachine_errors(mcp, mcp_skills_env, monkeypatch):
    """T-232：非 Windows 服务端收到盘符 dest → error JSON（不再假成功）；工具描述标注落盘侧。"""
    monkeypatch.setattr("sgme.operations.skills._server_os", lambda: "posix")
    text, _ = _call(mcp, "skill_materialize", {
        "name": "alpha", "dest_dir": "C:/t232-probe",
    })
    d = json.loads(text)
    assert "error" in d and "服务端" in d["error"], d
    # 描述防漂移：必须写明落盘在服务端、跨机改用 skill_get
    tools = asyncio.run(mcp.list_tools())
    desc = next((t.description or "") for t in tools if t.name == "skill_materialize")
    assert "服务端" in desc and "skill_get" in desc


def test_mcp_skill_materialize_cannot_bypass_server_roots(mcp, mcp_skills_env, monkeypatch):
    """T-462：MCP 调用方 allowed_roots 不能绕过服务端 materialize_roots。"""
    from sgme.mcp_server import _app_state

    cfg = _app_state["cfg"]
    monkeypatch.setitem(cfg, "skills", {
        "enabled": True, "source_dirs": cfg["skills"]["source_dirs"], "budget": 40,
        "materialize_roots": [str(mcp_skills_env / "server_root")],
    })
    outside = mcp_skills_env / "outside"
    text, _ = _call(mcp, "skill_materialize", {
        "name": "alpha", "dest_dir": str(outside), "allowed_roots": ["/"],
    })
    d = json.loads(text)
    assert "error" in d and "materialize_roots" in d["error"], d
    assert not outside.exists()


def test_mcp_skill_materialize_denied_when_server_roots_unset(mcp, mcp_skills_env, monkeypatch):
    """T-462：服务端未配置 materialize_roots → 缺省 deny。"""
    from sgme.mcp_server import _app_state

    cfg = _app_state["cfg"]
    monkeypatch.setitem(cfg, "skills", {
        "enabled": True, "source_dirs": cfg["skills"]["source_dirs"], "budget": 40,
    })
    dest = mcp_skills_env / "denied"
    text, _ = _call(mcp, "skill_materialize", {"name": "alpha", "dest_dir": str(dest)})
    d = json.loads(text)
    assert "error" in d and "materialize_roots" in d["error"], d
    assert not dest.exists()


def test_mcp_skill_disabled_module_errors(mcp, monkeypatch):
    """skills.enabled=false → skill 工具回 error JSON（模块禁用不崩）。"""
    from sgme.mcp_server import _app_state

    cfg = _app_state["cfg"]
    monkeypatch.setitem(cfg, "skills", {"enabled": False})
    text, _ = _call(mcp, "skill_search", {"query": "NAS"})
    assert "error" in json.loads(text)


def test_mcp_stats(mcp):
    """stats 返回记忆统计结构。"""
    result = _call(mcp, "stats", {})
    data = json.loads(result[0])
    assert "memories" in data
    assert "raw_files" in data
    assert data["memories"]["total"] >= 0


def test_mcp_idea_add(mcp):
    """idea_add：人工添加创意 → ideas 独立表（T-56）。

    T-204 D0：MCP 回执已精简（status + idea_id，不再回显 content/priority，
    防回执进上下文被 L1 误提炼）；落库正确性直查 DB 断言。
    """
    text, _ = _call(mcp, "idea_add", {"content": "MCP 测试创意：做待办看板", "priority": 85})
    data = json.loads(text)
    assert "error" not in data, data
    assert data["status"] == "ok"
    assert data["idea_id"]
    assert set(data.keys()) == {"status", "idea_id"}, f"回执应精简，实际 {data.keys()}"

    from sgme.mcp_server import _app_state
    row = _app_state["mem_conn"].execute(
        "SELECT content, priority, status FROM ideas WHERE idea_id=?", (data["idea_id"],)
    ).fetchone()
    assert row[0] == "MCP 测试创意：做待办看板"
    assert row[1] == 85
    assert row[2] == "active"

    # 缺失 content → FastMCP 参数校验层拒绝（必填参数由框架把关）
    import pytest
    from mcp.server.fastmcp.exceptions import ToolError

    with pytest.raises(ToolError):
        _call(mcp, "idea_add", {})


def test_mcp_demand_create(mcp):
    """demand_create：新建待办（可带 project_id 标记）→ 状态 pending + 时间戳。

    project_id 走 operations 层归一：小写入参落库为大写（2026-09-20 全系统约定）。
    T-204 D0：回执精简（status + demand_id），落库正确性直查 DB 断言。
    """
    text, _ = _call(mcp, "demand_create", {"title": "MCP 待办：接通项目过滤", "project_id": "sgme"})
    data = json.loads(text)
    assert "error" not in data, data
    assert data["status"] == "ok"
    assert data["demand_id"]
    # project_id 是调用方传入的登记值，回显无害且便于串联
    assert set(data.keys()) == {"status", "demand_id", "project_id"}, f"回执应精简，实际 {data.keys()}"

    from sgme.mcp_server import _app_state
    row = _app_state["mem_conn"].execute(
        "SELECT title, project_id, status, created_at, resolved_at "
        "FROM demands WHERE demand_id=?", (data["demand_id"],)
    ).fetchone()
    assert row[0] == "MCP 待办：接通项目过滤"
    assert row[1] == "SGME"  # 小写入参落库为大写
    assert row[2] == "pending"
    assert row[3] and row[4] is None


def test_mcp_project_register(mcp):
    """project_register：登记项目 → project_meta 落库；二次登记=更新。

    T-204 D0：回执精简（status + project_id），created/详情改直查 DB 断言。
    """
    text, _ = _call(mcp, "project_register", {
        "project_id": "testproj", "path": "<projects-root>/testproj", "name": "测试项目",
    })
    data = json.loads(text)
    assert "error" not in data, data
    # project_id 归一大写（operations 层 2026-09-20 约定）
    assert data == {"status": "ok", "project_id": "TESTPROJ"}

    from sgme.mcp_server import _app_state
    conn = _app_state["mem_conn"]
    row = conn.execute(
        "SELECT name FROM project_meta WHERE project_id=?", ("TESTPROJ",)
    ).fetchone()
    assert row and row[0] == "测试项目"

    text2, _ = _call(mcp, "project_register", {
        "project_id": "testproj", "path": "<projects-root>/testproj", "milestone": "v1.0",
    })
    data2 = json.loads(text2)
    assert "error" not in data2, data2
    assert data2 == {"status": "ok", "project_id": "TESTPROJ"}
    row2 = conn.execute(
        "SELECT milestone FROM project_meta WHERE project_id=?", ("TESTPROJ",)
    ).fetchone()
    assert row2 and row2[0] == "v1.0"


def test_mcp_append_and_inject(mcp):
    """append 写入 → inject 能查到（Tier0 已砍，无 core 卡片时也不能崩）。"""
    r = _call(mcp, "append", {
        "session_key": "mcp-test", "started_at": "2026-08-04T10:00:00Z",
        "content": "# 2026-08-04T10:00:00Z user\nMCP 测试写入\n",
    })
    data = json.loads(r[0])
    assert "file_id" in data
    assert data["status"] == "new"

    r2 = _call(mcp, "inject", {"mode": "daily"})
    data2 = json.loads(r2[0])
    assert "blocks" in data2
    assert "stats" in data2


def test_mcp_append_agent_id_passthrough(mcp):
    """B35：MCP append 支持可选 agent_id 参数（溯源自报），落库可查。"""
    import sqlite3

    from sgme.mcp_server import _app_state

    r = _call(mcp, "append", {
        "session_key": "mcp-test-agent", "started_at": "2026-08-04T11:00:00Z",
        "content": "# 2026-08-04T11:00:00Z user\nMCP 带 agent_id 写入\n",
        "agent_id": "mcp-agent-x",
    })
    data = json.loads(r[0])
    assert "file_id" in data, data

    conn: sqlite3.Connection = _app_state["session_conn"]
    row = conn.execute("SELECT agent_id FROM raw_files WHERE file_id=?", (data["file_id"],)).fetchone()
    assert row is not None and row[0] == "mcp-agent-x"


def test_mcp_append_without_agent_id_stays_null(mcp):
    """B35：MCP append 不传 agent_id → 落 NULL（与历史行为一致，客户端可自报）。"""
    import sqlite3

    from sgme.mcp_server import _app_state

    r = _call(mcp, "append", {
        "session_key": "mcp-test-null", "started_at": "2026-08-04T12:00:00Z",
        "content": "# 2026-08-04T12:00:00Z user\nMCP 不带 agent_id 写入\n",
    })
    data = json.loads(r[0])
    conn: sqlite3.Connection = _app_state["session_conn"]
    row = conn.execute("SELECT agent_id FROM raw_files WHERE file_id=?", (data["file_id"],)).fetchone()
    assert row is not None and row[0] is None


def test_mcp_search(mcp):
    """search 返回结果结构。"""
    r = _call(mcp, "search", {"query": "测试", "limit": 5})
    data = json.loads(r[0])
    assert "results" in data


def test_mcp_search_default_scopes_memory_only(mcp):
    """MCP search 不传 scopes → 只查 memory 层（历史契约，T-220 锁定）。

    sgme-development 三.31：MCP search 工具历史上 memory-only，技能不靠
    scopes 带出（技能走 skill_search 专用工具）。回归背景：mcp_server 曾把
    scopes=None 直接透传 operations 层，落到 HTTP 缺省 ["memory","skills"]，
    与模块文档「None → ["memory"]」背离。显式传 scopes 仍允许 wiki/skills。
    （T-220 锁定）
    """
    mem_conn = _app_state_mem_conn()
    memory_dao.insert_memory(
        mem_conn, "Gateway 升级完成 重启服务", "fact", 50, "static", None, ["goals"],
        agent_tag="mcp-default-scope-test",
    )

    # ① 不传 scopes：只回 memory 层
    r = _call(mcp, "search", {"query": "升级", "limit": 5})
    data = json.loads(r[0])
    assert data["results"], "memory 层应有命中"
    assert all(res.get("source") == "memory" for res in data["results"]), data["results"]

    # ② 显式 scopes=["skills"]：允许技能层（隔离确认 skills 不混入默认）
    r2 = _call(mcp, "search", {"query": "升级", "limit": 5, "scopes": ["skills"]})
    data2 = json.loads(r2[0])
    assert all(res.get("source") == "skills" for res in data2["results"])


def test_mcp_search_wiki_pages_scope_uses_injected_wiki_conn(mcp):
    """T4：MCP search 显式 scopes=["wiki_pages"] 经注入的 wiki_conn 命中页面。

    回归背景：mcp_server 的 search 调用此前只传 mem/session/cfg，wiki_conn 恒
    None → scopes=["wiki_pages"]（及 T4 起 wiki 展开的页面层）永远空结果。
    """
    from sgme.data import wiki_dao
    from sgme.mcp_server import _app_state
    from sgme.wiki.fts import init_wiki_fts

    wiki_conn = _app_state["wiki_conn"]
    init_wiki_fts(wiki_conn)  # fixtures 未建 wiki FTS；LIKE 兜底会被别名扩展后的整串挡住
    wiki_dao.insert_page(wiki_conn, page_id="mcp-page-1",
                         title="时间线设计", content="时间线 页面知识")

    text, _ = _call(mcp, "search", {"query": "时间线", "limit": 5, "scopes": ["wiki_pages"]})
    data = json.loads(text)
    assert any(res["source"] == "wiki_pages" and res["page_id"] == "mcp-page-1"
               for res in data["results"]), data


def _app_state_mem_conn():
    """取绑定态 mem_conn（MCP 测试直查插桩用）。"""
    from sgme.mcp_server import _app_state
    return _app_state["mem_conn"]


def test_mcp_config_get_update(tmp_path, monkeypatch, raw_dir):
    """config_get / config_update（隔离落盘）。

    T-224：config_update 已加 admin 门禁（无 HTTP 上下文的直调不再放行）——
    本用例改经 HTTP 管理员 Key 调，保留原「热生效 + 落盘」断言全量。
    """
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        data = json.loads(_mcp_tool_text(_mcp_call_tool(
            client, None, "config_get", {"section": "refine"}, api_key="test-admin-key")))
        assert data["section"] == "refine"
        assert "refine_on_append" in data["config"]

        data2 = json.loads(_mcp_tool_text(_mcp_call_tool(
            client, None, "config_update",
            {"section": "refine", "values": {"refine_on_append": True}},
            api_key="test-admin-key")))
        assert data2["status"] == "ok"
        assert data2["config"]["refine_on_append"] is True
        # 落盘隔离文件
        import yaml

        persisted = yaml.safe_load((tmp_path / "sgme_test.yaml").read_text(encoding="utf-8"))
        assert persisted["refine"]["refine_on_append"] is True
        # 还原
        _mcp_call_tool(client, None, "config_update",
                       {"section": "refine", "values": {"refine_on_append": False}},
                       api_key="test-admin-key")
    finally:
        gen.close()


def test_mcp_health(mcp):
    """health 返回状态。"""
    r = _call(mcp, "health", {})
    data = json.loads(r[0])
    assert data["status"] == "ok"
    assert "version" in data


def test_mcp_memory_reject(mcp):
    """memory_reject：接线 operations.reject_memory——成功标记 + 记忆不存在报错。"""
    from sgme.data import memory_dao

    # 注：projects/tasks 维度已于 2026-08-18 移除（项目池 project_meta / 待办池 demands
    # 为专用落地点）——本测试改用仍注册的 goals 维度，否则 memory_tags FK 失败（预存在欠账）
    mid = memory_dao.insert_memory(
        mcp_test_conn(), "测试记忆内容", "fact", 50, "static", None, ["goals"],
        agent_tag="mcp-test",
    )
    r = _call(mcp, "memory_reject", {"memory_id": mid, "reason": "测试纠错"})
    data = json.loads(r[0])
    assert data["memory_id"] == mid
    assert data["status"] == "rejected"
    assert data["reject_reason"] == "测试纠错"

    # 幂等：重复 reject 更新 reason
    r2 = _call(mcp, "memory_reject", {"memory_id": mid, "reason": "再次纠错"})
    data2 = json.loads(r2[0])
    assert data2["reject_reason"] == "再次纠错"

    # 不存在
    r3 = _call(mcp, "memory_reject", {"memory_id": "no-such-id"})
    data3 = json.loads(r3[0])
    assert "error" in data3


def test_mcp_memory_unreject(mcp):
    """memory_unreject（T-163 对齐补齐）：接线 operations.unreject_memory——
    reject 后恢复 active；不存在 → 扁平 error（与 memory_reject 对称）。"""
    from sgme.data import memory_dao

    mid = memory_dao.insert_memory(
        mcp_test_conn(), "待恢复记忆内容", "fact", 50, "static", None, ["goals"],
        agent_tag="mcp-test",
    )
    # 先 reject 再 unreject → 恢复 active
    _call(mcp, "memory_reject", {"memory_id": mid, "reason": "误操作"})
    r = _call(mcp, "memory_unreject", {"memory_id": mid})
    data = json.loads(r[0])
    assert data["memory_id"] == mid
    assert data["status"] == "active"

    # 不存在（unreject 逐行保留「不预查、按 rowcount 判」语义 → error）
    r2 = _call(mcp, "memory_unreject", {"memory_id": "no-such-id"})
    data2 = json.loads(r2[0])
    assert "error" in data2


def test_mcp_refine_batch_and_status(mcp):
    """refine_batch 校验分支 + async 排队返回；refine_status 进度结构。"""
    # 空列表 → InvalidArgs
    r = _call(mcp, "refine_batch", {"file_ids": [], "async_mode": True})
    data = json.loads(r[0])
    assert "error" in data

    # 不存在的文件 → 存在性预检报错（异步也先预检）
    r1 = _call(mcp, "refine_batch", {"file_ids": ["no-such-file"], "async_mode": True})
    data1 = json.loads(r1[0])
    assert "raw_files 表无记录" in data1.get("error", "")

    # async 模式：真实文件 → 排队返回（不实际触发提炼，避免真实 LLM 调用）
    r2 = _call(mcp, "append", {
        "session_key": "mcp-batch-test", "started_at": "2026-08-04T10:00:00Z",
        "content": "# 2026-08-04T10:00:00Z user\n批量提炼测试\n",
    })
    file_id = json.loads(r2[0])["file_id"]
    r3 = _call(mcp, "refine_batch", {"file_ids": [file_id], "async_mode": True})
    data3 = json.loads(r3[0])
    assert data3.get("status") == "queued"
    assert data3.get("triggered") == "async"
    assert file_id in data3.get("file_ids", [])

    # refine_status：进度结构
    r4 = _call(mcp, "refine_status", {})
    data4 = json.loads(r4[0])
    assert "pending" in data4
    assert "completed" in data4
    assert "total" in data4


def test_mcp_signal_clear_admin_key(tmp_path, monkeypatch, raw_dir):
    """signal_clear：批量清空未消费信号（幂等 + type 过滤，T-87）。

    T-224 后为管理操作（需管理员 Key，见文件尾部门禁用例）——原直调形态
    已不再放行，本用例改经 HTTP 管理员 Key 调，覆盖同批语义。
    """
    from sgme.signal import engine as signal_engine

    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        mem_conn = app.state.mem_conn
        signal_engine.publish("care_daily", "care", {"date": "2026-08-21"}, mem_conn)
        signal_engine.publish("anomaly_warn", "health", {"m": "x"}, mem_conn)

        # 全部清空
        data = json.loads(_mcp_tool_text(_mcp_call_tool(
            client, None, "signal_clear", {}, api_key="test-admin-key")))
        assert "error" not in data, data
        assert data["consumed"] == 2
        assert data["type"] is None

        # 幂等：二次调用 consumed=0
        data2 = json.loads(_mcp_tool_text(_mcp_call_tool(
            client, None, "signal_clear", {}, api_key="test-admin-key")))
        assert data2["consumed"] == 0

        # type 过滤：只清空 care_daily，anomaly_warn 保留
        signal_engine.publish("care_daily", "care", {"date": "2026-08-22"}, mem_conn)
        signal_engine.publish("anomaly_warn", "health", {"m": "y"}, mem_conn)
        data3 = json.loads(_mcp_tool_text(_mcp_call_tool(
            client, None, "signal_clear", {"signal_type": "care_daily"},
            api_key="test-admin-key")))
        assert data3["consumed"] == 1
        assert data3["type"] == "care_daily"
        n = mem_conn.execute(
            "SELECT COUNT(*) FROM signal_events WHERE type='anomaly_warn' AND consumed_at IS NULL"
        ).fetchone()[0]
        assert n == 1
    finally:
        gen.close()


def test_mcp_agent_onboarding(mcp):
    """agent_onboarding：版本 + 能力清单与 @mcp.tool 工具列表一一对应（防漂移）。"""
    r = _call(mcp, "agent_onboarding", {})
    data = json.loads(r[0])
    assert data["server"] == "SGME 拾光记忆引擎"
    assert "version" in data
    tools = asyncio.run(mcp.list_tools())
    declared = {t["name"] for t in data["tools"]}
    actual = {t.name for t in tools}
    assert declared == actual, f"能力清单与工具列表漂移: {declared ^ actual}"
    assert "quickstart" in data
    assert "register" in data["quickstart"]
    assert "adapters" in data["quickstart"]
    assert "skill_search" in data["quickstart"]["adapters"]


def test_mcp_agent_onboarding_self_config(mcp):
    """agent_onboarding 自助配置段（2026-08-13）：版本标记 + 自查步骤 + 模板 + 失败路径。

    「只要求结果、不限制过程」：agent 按自己工具机制把模板写入自己的身份文件；
    幂等（版本 >= v1 跳过）；写入失败必须如实报告（禁止谎称已完成）。
    """
    r = _call(mcp, "agent_onboarding", {})
    data = json.loads(r[0])
    sc = data.get("self_config")
    assert sc, "agent_onboarding 必须包含 self_config 段"
    assert sc["version"] == "SGME-ONBOARDING-v4"
    # A2/C（2026-09-28）：完成标准含适配器 + 八项对齐
    assert "适配器" in sc["requirement"]
    assert "skill_search" in sc["requirement"] or "skill_materialize" in sc["requirement"]
    assert "memory / skills / wiki" in sc["requirement"]
    assert "只需安装宿主适配器" in sc["requirement"]
    assert "memory" in sc["template"]
    assert "skills" in sc["template"]
    assert "wiki" in sc["template"]
    assert "八项" in sc["requirement"] or "selfcheck" in sc["requirement"]
    # 步骤含幂等自查 / 读回验证 / 失败路径
    steps = "\n".join(sc["steps"])
    for keyword in ("自查", "跳过", "读回验证", "报告主人", ">= v4"):
        assert keyword in steps, f"steps 缺关键动作: {keyword}"
    # 模板含版本标记与核心纪律（含事件对接双模式，ST-30）
    tmpl = sc["template"]
    assert "credentials" in data["quickstart"], "quickstart 缺凭据库指引"
    for keyword in (
        "SGME-ONBOARDING-v4",
        "重要信息存放处",
        "credential_list",
        "sgme-cred run",
        "服务发现",
        "每轮对话结束 append",
        "refine_trigger",
        "inject 按场景取画像",
        "强制查询",
        "汇报规范",
        "结论先行",
        "dsh-ui",
        "纯文本",
        "422",
        "X-API-Key",
        # ST-30 事件对接：SSE 长连 + 游标拉取 + MCP pull 三接法 + 事件三类
        "/v1/events/stream",
        "/v1/events/pull",
        "subscriber_id",
        "Last-Event-ID",
        "care_*",
        "memory_updated",
        "anomaly_warn",
        "谁消费谁标记",
        "role_list",
        # ST-31 通信渠道兜底铁律
        "兜底通信渠道",
        "微信",
        "飞书",
        "Telegram",
        # 向量引擎接入（本地优先、云端降级）
        "向量引擎接入",
        "vector.available",
        "vector.connectivity",
        "11434",
        "1234",
        "ollama pull bge-m3",
        "sgme.yaml",
        "search.vector",
        "fallbacks",
        "不推荐 llama.cpp",
        "本地向量引擎已就绪",
    ):
        assert keyword in tmpl, f"template 缺关键内容: {keyword}"


def test_mcp_role_tools(mcp, tmp_path, monkeypatch):
    """ST-29：role_list/role_assemble/role_active_get/role_active_set 四工具闭环。

    换皮不换芯：角色只是沟通外皮，记忆池不动。隔离 roles/ 目录避免碰真实角色卡。
    """
    from sgme.care import roles as roles_mod

    rd = tmp_path / "roles"
    rd.mkdir(exist_ok=True)
    monkeypatch.setattr(sgme_config, "ROLES_DIR", rd)
    monkeypatch.setattr(sgme_config, "PERSONA_DIR", tmp_path / "personas")
    monkeypatch.setattr(sgme_config, "DATA_DIR", tmp_path / "data")

    # 造一张角色卡（butler）
    roles_mod.save_role(rd, "butler", {
        "data": {
            "name": "管家",
            "description": "专业可靠的个人管家",
            "system_prompt": "你是{{char}}，{{user}}的个人管家。{{original}}",
            "extensions": {"sgme_care": {"greeting_templates": ["早上好"]}},
        },
    })

    # role_list 列出角色 + 当前角色（未设置 → None）
    text, _ = _call(mcp, "role_list", {})
    data = json.loads(text)
    assert "error" not in data, data
    assert data["active_role"] is None
    assert any(r["role_id"] == "butler" for r in data["roles"])

    # role_assemble 装配：system_prompt + care_policy
    text, _ = _call(mcp, "role_assemble", {"role_id": "butler"})
    data = json.loads(text)
    assert "error" not in data, data
    assert "管家" in data["system_prompt"]
    assert data["care_policy"]["greeting_templates"] == ["早上好"]

    # role_assemble 角色不存在 → error
    text, _ = _call(mcp, "role_assemble", {"role_id": "nobody"})
    data = json.loads(text)
    assert "error" in data

    # role_active_set → role_active_get 闭环
    text, _ = _call(mcp, "role_active_set", {"role_id": "butler"})
    data = json.loads(text)
    assert "error" not in data, data
    assert data["role_id"] == "butler"

    text, _ = _call(mcp, "role_active_get", {})
    data = json.loads(text)
    assert data["role_id"] == "butler"

    # role_list 现在反映当前角色
    text, _ = _call(mcp, "role_list", {})
    data = json.loads(text)
    assert data["active_role"] == "butler"


def test_trae_notification_patch():
    """Trae 通知宽容补丁：幂等 + 未知通知类型可校验通过（ST-23⑤）。

    补丁把 mcp.types.ClientNotification 替换为宽松 RootModel（root= 构造），
    未知 method 字符串落入兜底成员，不再被严格枚举拒绝。
    """
    from sgme.mcp_server import _NOTIFICATION_PATCHED, _patch_lenient_notifications

    # 幂等：重复调用只打一次
    _patch_lenient_notifications()
    flag_after_first = _NOTIFICATION_PATCHED
    _patch_lenient_notifications()
    assert _NOTIFICATION_PATCHED is flag_after_first

    # 未知通知（Trae session_stop 风格）可构造且校验通过（运行时补丁，model_validate 走 pydantic 解析）
    from mcp import types as mcp_types

    try:
        n = mcp_types.ClientNotification.model_validate(
            {"method": "notifications/trae/session_stop", "params": None}
        )
        assert n is not None
    except Exception as exc:  # pragma: no cover
        pytest.fail(f"未知通知类型被拒绝: {exc}")


def mcp_test_conn():
    """取当前 fixture 绑定的 mem_conn（供插入测试记忆用）。"""
    from sgme.mcp_server import _app_state
    return _app_state["mem_conn"]


# ---------- PR#1：HTTP 层鉴权（ApiKeyMiddleware） ----------

def _mcp_http_app(tmp_path, monkeypatch, raw_dir, *, with_middleware=True):
    """构建带鉴权中间件的 MCP streamable-http app（Starlette，TestClient 直打）。"""
    from sgme.server.app import AgentKeyStore, create_app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SGME_CONFIG_PATH", str(tmp_path / "sgme_test.yaml"))
    cfg = sgme_config.load_config()
    mem_conn, session_conn, wiki_conn = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem_conn, cfg["dimensions"], cfg["aliases"])

    # 复用 create_app 的 key_store（与 HTTP 通道同一鉴权设施）
    app = create_app(
        cfg=cfg, mem_conn=mem_conn, session_conn=session_conn, wiki_conn=wiki_conn,
        admin_key="test-admin-key", agent_key="test-agent-key",
        agent_store_path=tmp_path / "agent_keys.json",
    )
    mcp = mount_mcp(app, start_server=False)  # 只构建不启动线程
    starlette_app = mcp.streamable_http_app()
    if with_middleware:
        from sgme.mcp_server import ApiKeyMiddleware
        starlette_app.add_middleware(ApiKeyMiddleware, key_store=app.state.key_store)
    # 必须用 with 进入 lifespan（FastMCP 的 task group 在 lifespan 初始化）
    with TestClient(starlette_app) as client:
        yield client, app
    db_mod.close(mem_conn)
    db_mod.close(session_conn)
    db_mod.close(wiki_conn)


def _mcp_initialize(client, api_key=None):
    """发 JSON-RPC initialize（MCP 协议握手），返回 (status, body)。

    - Host 头必须给 127.0.0.1（FastMCP transport_security 校验 Host，
      TestClient 默认 testserver 会触发 421 Misdirected Request）
    - Accept 必须含 text/event-stream（MCP 协议要求，否则 406）
    - 响应可能是 SSE 流（text/event-stream）——body 提取 JSON-RPC 结果，
      失败则返回原文（供断言诊断）
    """
    headers = {"X-API-Key": api_key} if api_key else {}
    headers["Host"] = "127.0.0.1:9913"
    headers["Accept"] = "application/json, text/event-stream"
    headers["Content-Type"] = "application/json"
    r = client.post("/mcp", json={
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1.0"},
        },
    }, headers=headers)
    # SSE 响应：data: {...} 行；纯 JSON 响应：直接对象
    text = r.text
    body = None
    if "data:" in text:
        for line in text.splitlines():
            if line.startswith("data:"):
                try:
                    body = json.loads(line[5:].strip())
                    break
                except Exception:
                    continue
    else:
        try:
            body = json.loads(text)
        except Exception:
            body = None
    return r.status_code, body or {"raw": text[:300]}


def test_mcp_http_no_key_rejected(tmp_path, monkeypatch, raw_dir):
    """PR#1：MCP HTTP 无 X-API-Key → 403（此前无鉴权直通）。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        status, body = _mcp_initialize(client)
        assert status == 403, f"预期 403，实际 {status}: {body}"
    finally:
        gen.close()


def test_mcp_http_wrong_key_rejected(tmp_path, monkeypatch, raw_dir):
    """PR#1：错误 X-API-Key → 403。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        status, _ = _mcp_initialize(client, api_key="wrong-key-123")
        assert status == 403
    finally:
        gen.close()


def test_mcp_http_agent_key_allowed(tmp_path, monkeypatch, raw_dir):
    """PR#1：env agent key → 放行（initialize 握手 200）。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        status, body = _mcp_initialize(client, api_key="test-agent-key")
        assert status == 200, f"预期 200，实际 {status}: {body}"
        assert body["result"]["serverInfo"]["name"] == "SGME"
    finally:
        gen.close()


def test_mcp_http_registered_key_allowed(tmp_path, monkeypatch, raw_dir):
    """PR#1：注册 agt_* key → 放行（与 HTTP 通道同规则）。"""
    from sgme.server.app import AgentKeyStore

    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        # 直接经 key_store 注册（避开 admin HTTP 端点，聚焦 MCP 中间件）
        key = app.state.key_store.register_agent("planner", ["projects"])
        status, body = _mcp_initialize(client, api_key=key)
        assert status == 200, f"预期 200，实际 {status}: {body}"
    finally:
        gen.close()


def test_mcp_http_admin_key_allowed(tmp_path, monkeypatch, raw_dir):
    """PR#1：admin key → 放行（is_agent 语义：admin 可调全部）。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        status, body = _mcp_initialize(client, api_key="test-admin-key")
        assert status == 200, f"预期 200，实际 {status}: {body}"
    finally:
        gen.close()


# ---------- PR#2：MCP append 鉴权 key → agent_id 反查兜底 ----------

def _mcp_call_tool(client, session_id, name, arguments, api_key):
    """完整 MCP 会话流：initialize → initialized → tools/call。

    返回 tools/call 的 JSON-RPC 响应体（SSE data 行解析）。
    """
    # initialize（建会话）
    headers = {"X-API-Key": api_key, "Host": "127.0.0.1:9913",
               "Accept": "application/json, text/event-stream",
               "Content-Type": "application/json"}
    r = client.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "pytest", "version": "1.0"}},
    }, headers=headers)
    sid = r.headers.get("mcp-session-id")
    assert sid, f"无 session id: {r.status_code} {r.text[:200]}"

    # initialized 通知（会话就绪）
    h2 = {**headers, "Mcp-Session-Id": sid}
    r = client.post("/mcp", json={
        "jsonrpc": "2.0", "method": "notifications/initialized", "params": {},
    }, headers=h2)

    # tools/call
    r = client.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }, headers=h2)
    assert r.status_code == 200, f"tools/call 失败: {r.status_code} {r.text[:300]}"
    for line in r.text.splitlines():
        if line.startswith("data:"):
            try:
                return json.loads(line[5:].strip())
            except Exception:
                continue
    return None


def test_mcp_append_agent_id_resolves_from_registered_key(tmp_path, monkeypatch, raw_dir):
    """PR#2：注册 agt_* key 调 append（不带 agent_id）→ 落绑定 agent_id。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        key = app.state.key_store.register_agent("planner", ["projects"])
        body = _mcp_call_tool(client, None, "append", {
            "session_key": "pr2-reg", "started_at": "2026-08-11T10:00:00Z",
            "content": "# 2026-08-11T10:00:00Z user\nPR2 注册 key 反查\n",
        }, api_key=key)
        assert body is not None and "result" in body, body

        conn: sqlite3.Connection = app.state.session_conn
        row = conn.execute("SELECT agent_id FROM raw_files WHERE session_key='pr2-reg'").fetchone()
        assert row is not None and row[0] == "planner", f"预期 planner，实际 {row}"
    finally:
        gen.close()


def test_mcp_append_agent_id_default_from_env_key(tmp_path, monkeypatch, raw_dir):
    """PR#2：env agent key 调 append（不带 agent_id）→ 落 default。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        body = _mcp_call_tool(client, None, "append", {
            "session_key": "pr2-env", "started_at": "2026-08-11T10:00:00Z",
            "content": "# 2026-08-11T10:00:00Z user\nPR2 env key 反查\n",
        }, api_key="test-agent-key")
        assert body is not None and "result" in body, body

        conn: sqlite3.Connection = app.state.session_conn
        row = conn.execute("SELECT agent_id FROM raw_files WHERE session_key='pr2-env'").fetchone()
        assert row is not None and row[0] == "default", f"预期 default，实际 {row}"
    finally:
        gen.close()


def test_mcp_append_explicit_agent_id_wins(tmp_path, monkeypatch, raw_dir):
    """PR#2：显式 agent_id 参数优先于 key 反查。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        key = app.state.key_store.register_agent("planner", [])
        body = _mcp_call_tool(client, None, "append", {
            "session_key": "pr2-explicit", "started_at": "2026-08-11T10:00:00Z",
            "agent_id": "explicit-x",
            "content": "# 2026-08-11T10:00:00Z user\nPR2 显式优先\n",
        }, api_key=key)
        assert body is not None and "result" in body, body

        conn: sqlite3.Connection = app.state.session_conn
        row = conn.execute("SELECT agent_id FROM raw_files WHERE session_key='pr2-explicit'").fetchone()
        assert row is not None and row[0] == "explicit-x", f"预期 explicit-x，实际 {row}"
    finally:
        gen.close()


# ---------- B116：MCP 写侧 admin 门禁（请求级 key 校验） ----------

_B116_SKILL_MD = """---
name: demo
description: B116 写侧门禁集成测试用技能
tags: [skill]
category: test
---

# Demo

测试正文。
"""


def _b116_git_init(d: pathlib.Path) -> None:
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=str(d), check=True)
    subprocess.run(["git", "config", "user.email", "test@sgme.local"], cwd=str(d), check=True)
    subprocess.run(["git", "config", "user.name", "SGME Test"], cwd=str(d), check=True)


def test_mcp_skill_put_agent_key_forbidden(tmp_path, monkeypatch, raw_dir):
    """B116：非管理员 Key（agent key）调 skill_put → ERR_FORBIDDEN（请求级门禁生效）。

    注：MCP 工具以 JSON 字符串返回错误（FastMCP 不标 isError），故断言返回
    文本含 ERR_FORBIDDEN 且不含 ok=True，而非依赖 isError 标志。
    """
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        body = _mcp_call_tool(client, None, "skill_put", {
            "name": "demo", "content": _B116_SKILL_MD,
        }, api_key="test-agent-key")
        assert body is not None and "result" in body, body
        res = body["result"]
        text = "".join(c.get("text", "") for c in res.get("content", []))
        assert "ERR_FORBIDDEN" in text, text
        assert "ok" not in text or '"ok": true' not in text.lower(), text
    finally:
        gen.close()


def test_mcp_skill_put_admin_key_writes(tmp_path, monkeypatch, raw_dir):
    """B116：管理员 Key 调 skill_put → 落盘成功（门禁放行 + 写侧链路工作）。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        skills_dir = tmp_path / "skills_tree_b116"
        skills_dir.mkdir()
        _b116_git_init(skills_dir)
        # mount_mcp 绑定 app.state.cfg 到 _app_state，改此 dict 对工具可见
        app.state.cfg["skills"] = {
            "enabled": True, "source_dirs": [str(skills_dir)], "budget": 40,
        }
        body = _mcp_call_tool(client, None, "skill_put", {
            "name": "demo", "content": _B116_SKILL_MD,
        }, api_key="test-admin-key")
        assert body is not None and "result" in body, body
        res = body["result"]
        assert res.get("isError") is not True, res
        text = "".join(c.get("text", "") for c in res.get("content", []))
        data = json.loads(text)
        assert data.get("ok") is True, data
        assert (skills_dir / "demo" / "SKILL.md").exists()
    finally:
        gen.close()


# ---------- T-221：写侧环境失败的统一错误码（独立技能仓守卫） ----------

_T221_SKILL_MD = (
    "---\n"
    "name: t221-skill\n"
    "description: T-221 写侧守卫集成测试用技能\n"
    "category: test\n"
    "---\n"
    "\n"
    "# T221\n"
    "\n"
    "测试正文。\n"
)


@pytest.mark.parametrize("tool,args", [
    ("skill_put", {"name": "t221-new", "content": _T221_SKILL_MD}),
    ("skill_delete", {"name": "t221-skill"}),
    ("skill_rename", {"name": "t221-skill", "new_name": "t221-renamed"}),
])
def test_mcp_write_side_env_failure_has_code(tmp_path, monkeypatch, raw_dir, tool, args):
    """T-221：写侧环境失败（技能树非独立 git 仓）→ 错误体带 code=ERR_INTERNAL。

    修复前：StoreError 分支只回 error 文本（无 code，与相邻分支形态不一致）。
    同时锁「零落盘」：守卫在动盘前拦截，技能文件不被删改。
    """
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        skills_dir = tmp_path / "skills_tree_t221"
        (skills_dir / "t221-skill").mkdir(parents=True)
        (skills_dir / "t221-skill" / "SKILL.md").write_text(_T221_SKILL_MD, encoding="utf-8")
        app.state.cfg["skills"] = {
            "enabled": True, "source_dirs": [str(skills_dir)], "budget": 40,
            "tombstone_registry": str(tmp_path / "tombstones.json"),
        }
        body = _mcp_call_tool(client, None, tool, args, api_key="test-admin-key")
        assert body is not None and "result" in body, body
        res = body["result"]
        text = "".join(c.get("text", "") for c in res.get("content", []))
        data = json.loads(text)
        assert "error" in data, data
        assert data.get("code") == "ERR_INTERNAL", data
        assert (skills_dir / "t221-skill" / "SKILL.md").exists()
    finally:
        gen.close()


# ---------- T-155：MCP 同步工具移出事件循环（anyio.to_thread 包装） ----------

# 抽样工具：覆盖「无参同步」(health/stats)、「带 ctx 注入」(signal_claim/skill_put)、「重 I/O」(skill_search)
_T155_SAMPLE_TOOLS = ("health", "stats", "skill_search", "signal_claim")


def test_mcp_sync_tools_wrapped_off_event_loop(mcp):
    """同步工具注册后必须是 async 包装（事件循环不再被同步 I/O 阻塞），原件保留在 __wrapped__。"""
    import inspect

    tools = mcp._tool_manager._tools  # noqa: SLF001——FastMCP 内部注册表，协议层 Tool 不含 fn
    for name in _T155_SAMPLE_TOOLS:
        assert name in tools, f"抽样工具 {name} 不在工具集"
    # Tool.fn 是注册的最终可调用：包装后应为协程函数
    for name in _T155_SAMPLE_TOOLS:
        fn = tools[name].fn
        assert inspect.iscoroutinefunction(fn), f"{name} 未包装为 async（仍在事件循环上同步执行）"
        wrapped = getattr(fn, "__wrapped__", None)
        assert wrapped is not None, f"{name} 缺 __wrapped__（丢失原同步实现）"
        assert not inspect.iscoroutinefunction(wrapped), f"{name} 的 __wrapped__ 应为原同步函数"
        assert fn.__name__ == name, f"{name} 包装后 __name__ 漂移: {fn.__name__}"


def test_mcp_tool_call_still_works_after_wrap(mcp):
    """包装后 call_tool 直调层不回归：health/stats/refine_status 返回可解析 JSON。"""
    for name in ("health", "stats", "refine_status"):
        text, _ = _call(mcp, name, {})
        data = json.loads(text)
        assert isinstance(data, dict), f"{name} 返回异常: {text[:200]}"
        assert "error" not in data, f"{name} 返回错误: {data}"


def test_mcp_signal_claim_ctx_injection_survives_wrap(tmp_path, monkeypatch, raw_dir):
    """T-155 回归守卫：包装后 Context 注入不丢——signal_claim 经注册 key 反查 agent_id（PR#2 语义）。"""
    from sgme.signal import engine as signal_engine

    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        key = app.state.key_store.register_agent("ctxagent", [])
        event_id = signal_engine.publish(
            event_type="anomaly_warn", source="t155-test",
            payload={"component": "test"}, mem_conn=app.state.mem_conn,
        )
        body = _mcp_call_tool(client, None, "signal_claim", {"event_id": event_id}, api_key=key)
        assert body is not None and "result" in body, body
        res = body["result"]
        assert res.get("isError") is not True, res
        text = "".join(c.get("text", "") for c in res.get("content", []))
        data = json.loads(text)
        assert data.get("claimed") is True, data
        assert data.get("agent_id") == "ctxagent", f"ctx 注入丢失（key 反查失败）: {data}"
    finally:
        gen.close()


# ---------- T-224：MCP 管理操作 admin 门禁（config_update / signal_clear） ----------
#
# 0930 深度审查 P0-3：config_update / signal_clear 两个管理操作缺 _require_admin，
# 普通 agent key 可持久改写 sgme.yaml、批量清空他人信号；而 HTTP 对端
# （PUT /v1/admin/config、POST /v1/admin/events/consume_all）均要求 admin key。
# 本组用例经 HTTP 真实鉴权链路（ApiKeyMiddleware + key_store）覆盖两侧行为。

def _mcp_tool_text(body) -> str:
    """从 tools/call 响应体提取文本内容（MCP 工具以 JSON 字符串返回）。"""
    assert body is not None and "result" in body, body
    res = body["result"]
    return "".join(c.get("text", "") for c in res.get("content", []))


def test_mcp_config_update_agent_key_forbidden(tmp_path, monkeypatch, raw_dir):
    """T-224：普通 agent key 调 config_update → ERR_FORBIDDEN，且配置零改写/零落盘。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        cfg_path = tmp_path / "sgme_test.yaml"
        before_cfg = json.dumps(app.state.cfg.get("l2_extraction"), ensure_ascii=False, sort_keys=True)
        before_disk = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else None

        text = _mcp_tool_text(_mcp_call_tool(client, None, "config_update", {
            "section": "l2_extraction", "values": {"chunk_size": 4321},
        }, api_key="test-agent-key"))

        assert "ERR_FORBIDDEN" in text, text
        assert '"ok": true' not in text.lower(), text
        # 零副作用：内存 cfg 未被改写、sgme.yaml 未被落盘
        assert json.dumps(app.state.cfg.get("l2_extraction"), ensure_ascii=False, sort_keys=True) == before_cfg
        after_disk = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else None
        assert after_disk == before_disk, "agent key 越权调用触发了配置落盘"
    finally:
        gen.close()


def test_mcp_config_update_admin_key_applies(tmp_path, monkeypatch, raw_dir):
    """T-224：管理员 Key 调 config_update → 门禁放行 + 更新热生效（不误伤既有链路）。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        text = _mcp_tool_text(_mcp_call_tool(client, None, "config_update", {
            "section": "l2_extraction", "values": {"chunk_size": 4321},
        }, api_key="test-admin-key"))

        data = json.loads(text)
        assert "error" not in data, data
        assert data["status"] == "ok"
        assert data["section"] == "l2_extraction"
        assert data["config"]["chunk_size"] == 4321
        assert app.state.cfg["l2_extraction"]["chunk_size"] == 4321  # 热生效（就地改同一 cfg 对象）
    finally:
        gen.close()


def test_mcp_signal_clear_agent_key_forbidden(tmp_path, monkeypatch, raw_dir):
    """T-224：普通 agent key 调 signal_clear → ERR_FORBIDDEN，未消费信号零清空。"""
    from sgme.signal import engine as signal_engine

    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        mem_conn = app.state.mem_conn
        signal_engine.publish("care_daily", "care", {"date": "t224"}, mem_conn)

        text = _mcp_tool_text(_mcp_call_tool(
            client, None, "signal_clear", {}, api_key="test-agent-key"))

        assert "ERR_FORBIDDEN" in text, text
        n = mem_conn.execute(
            "SELECT COUNT(*) FROM signal_events WHERE consumed_at IS NULL"
        ).fetchone()[0]
        assert n == 1, "agent key 越权调用消费了信号"
    finally:
        gen.close()


def test_mcp_signal_clear_admin_key_consumes(tmp_path, monkeypatch, raw_dir):
    """T-224：管理员 Key 调 signal_clear → 门禁放行 + 信号清零（consumed_by 反查保留）。"""
    from sgme.signal import engine as signal_engine

    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        mem_conn = app.state.mem_conn
        signal_engine.publish("care_daily", "care", {"date": "t224-a"}, mem_conn)
        signal_engine.publish("anomaly_warn", "health", {"m": "t224-b"}, mem_conn)

        data = json.loads(_mcp_tool_text(_mcp_call_tool(
            client, None, "signal_clear", {}, api_key="test-admin-key")))

        assert "error" not in data, data
        assert data["consumed"] == 2
        # consumed_by 反查逻辑不变：admin key → default（与 HTTP 端点同语义）
        rows = mem_conn.execute(
            "SELECT DISTINCT consumed_by FROM signal_events WHERE consumed_at IS NOT NULL"
        ).fetchall()
        assert [r[0] for r in rows] == ["default"]
    finally:
        gen.close()


def test_mcp_admin_tools_direct_call_rejected(mcp):
    """T-224：无 HTTP 上下文直调（无法反查 Key）→ 安全默认拒绝（与 skill_put 同规则）。"""
    for name, args in (("config_update", {"section": "l2_extraction", "values": {"chunk_size": 4096}}),
                       ("signal_clear", {})):
        text, _ = _call(mcp, name, args)
        assert "ERR_FORBIDDEN" in text, f"{name} 直调未被拒: {text}"


# ---------- 2.0 D-59 / T-404：技能缓存与附件（MCP 五工具） ----------
#
# 背景：读路径已切库优先（catalog_version / manifest / files 三个 HTTP 端点早已存在），
# 但 MCP 工具面缺对应入口——跨机 agent 只能走 HTTP。本组测试锁死五个工具的
# 语义、鉴权与错误路径（含 binary 附件不进上下文）。

ATT_SKILL_MD = (
    "---\n"
    "name: att-skill\n"
    "description: 附件技能——当需要核对附件清单时使用\n"
    "version: 2.1.0\n"
    "category: testing\n"
    "---\n"
    "# 附件技能\n"
    "正文。\n"
)


@pytest.fixture
def mcp_skills_db(mcp, tmp_path):
    """给 MCP 绑定一份已种技能 + 附件的 skills.db（D-59/T-404 五工具的读源）。"""
    from sgme.data import skill_package_dao, skills_dao
    from sgme.mcp_server import _app_state

    conn = db_mod.connect_skills(tmp_path / "skills_db")
    skills_dao.upsert_skill(conn, {
        "name": "att-skill",
        "sha256": "sha-att",
        "description": "附件技能——当需要核对附件清单时使用",
        "tags": ["skill"],
        "category": "testing",
        "version": "2.1.0",
        "pattern": "manual",
        "source": "git",
        "origin_path": "/tmp/att-skill/SKILL.md",
        # 库里 content 存的是已剥离 frontmatter 的正文（与索引路径一致）
        "content": "# 附件技能\n正文。\n",
        "uses": [],
    })
    conn.execute(
        "UPDATE skills SET updated_at = ? WHERE name = ?",
        ("2026-11-02T00:00:00Z", "att-skill"),
    )
    conn.commit()
    skill_package_dao.ensure_tables(conn)
    skill_package_dao.put_files(conn, "att-skill", [
        {"path": "references/guide.md", "content": "指南正文\n第二行\n".encode("utf-8")},
        {"path": "assets/logo.bin", "content": b"\x00\x01\x02\xff"},
    ])
    _app_state["skills_conn"] = conn
    yield conn
    conn.close()


def test_mcp_skill_catalog_version(mcp, mcp_skills_db):
    """skill_catalog_version：与 operations 同源，响应体 <100 字节（一级缓存短路）。"""
    from sgme.operations.skill_cache import catalog_version

    text, _ = _call(mcp, "skill_catalog_version", {})
    assert len(text.encode("utf-8")) < 100, text
    data = json.loads(text)
    assert data["catalog_version"] == catalog_version(mcp_skills_db)


def test_mcp_skill_catalog_version_disabled(mcp):
    """技能库不可用 → catalog_version=disabled（与 HTTP 端点同语义，不报错）。"""
    text, _ = _call(mcp, "skill_catalog_version", {})
    assert json.loads(text)["catalog_version"] == "disabled"


def test_mcp_skill_manifest_returns_attachment_files(mcp, mcp_skills_db):
    """skill_manifest：包指纹四字段 + files[] 附件清单（path/sha256/size）真实返回。"""
    import hashlib

    from sgme.operations.skill_cache import skill_manifest as manifest_op

    text, _ = _call(mcp, "skill_manifest", {"name": "att-skill"})
    data = json.loads(text)
    assert "error" not in data, data
    expected = manifest_op(mcp_skills_db, "att-skill")
    assert expected is not None
    assert data["package_sha256"] == expected["package_sha256"]
    assert data["version"] == "2.1.0"
    assert data["content_len"] > 0
    assert data["updated_at"] == "2026-11-02T00:00:00Z"
    files = {f["path"]: f for f in data["files"]}
    assert set(files) == {"references/guide.md", "assets/logo.bin"}
    assert files["references/guide.md"]["sha256"] == hashlib.sha256("指南正文\n第二行\n".encode()).hexdigest()
    assert files["assets/logo.bin"]["size"] == 4


def test_mcp_skill_manifest_missing_404_style(mcp, mcp_skills_db):
    """技能不存在 → 扁平 error + code=ERR_SKILL_NOT_FOUND（MCP 错误约定）。"""
    text, _ = _call(mcp, "skill_manifest", {"name": "ghost"})
    data = json.loads(text)
    assert "error" in data and data["code"] == "ERR_SKILL_NOT_FOUND"


def test_mcp_skill_file_get_text_and_binary(mcp, mcp_skills_db):
    """skill_file_get：文本回原文；二进制只回摘要（不把字节塞进文本协议）。"""
    text, _ = _call(mcp, "skill_file_get",
                    {"name": "att-skill", "relpath": "references/guide.md"})
    data = json.loads(text)
    assert data["content"] == "指南正文\n第二行\n"
    assert data["binary"] is False and data["size"] == len("指南正文\n第二行\n".encode())

    text2, _ = _call(mcp, "skill_file_get",
                     {"name": "att-skill", "relpath": "assets/logo.bin"})
    data2 = json.loads(text2)
    assert data2["binary"] is True
    assert data2["size"] == 4 and len(data2["sha256"]) == 64
    assert "content" not in data2
    assert "package" in data2["hint"]  # 指路 HTTP 包通道


def test_mcp_skill_file_get_missing_and_traversal(mcp, mcp_skills_db):
    """附件不存在 / 路径非法 → 扁平 error（不抛异常）。"""
    text, _ = _call(mcp, "skill_file_get", {"name": "att-skill", "relpath": "references/none.md"})
    assert "error" in json.loads(text)
    text2, _ = _call(mcp, "skill_file_get", {"name": "att-skill", "relpath": "../../etc/passwd"})
    assert "error" in json.loads(text2)


def test_mcp_skill_file_get_filesystem_fallback(mcp, mcp_skills_env):
    """库内未命中时回退技能树读盘（与 HTTP 读路径同口径）。"""
    tree = pathlib.Path(_mcp_state_cfg()["skills"]["source_dirs"][0])
    (tree / "alpha" / "references").mkdir(parents=True, exist_ok=True)
    (tree / "alpha" / "references" / "坑.md").write_text("踩坑记录\n", encoding="utf-8", newline="\n")
    text, _ = _call(mcp, "skill_file_get", {"name": "alpha", "relpath": "references/坑.md"})
    data = json.loads(text)
    assert data.get("content") == "踩坑记录\n", data


def _mcp_state_cfg():
    from sgme.mcp_server import _app_state

    return _app_state["cfg"]


def test_mcp_skill_lint_ok_and_violations(mcp):
    """skill_lint：只校验不入库——合法 → ok=true；缺 frontmatter → ok=false + violations。"""
    text, _ = _call(mcp, "skill_lint", {"name": "lint-ok", "content": ATT_SKILL_MD.replace("att-skill", "lint-ok")})
    data = json.loads(text)
    assert data["ok"] is True and data["errors"] == [], data

    text2, _ = _call(mcp, "skill_lint", {"name": "lint-bad", "content": "# 没有 frontmatter\n"})
    data2 = json.loads(text2)
    assert data2["ok"] is False
    assert any("frontmatter" in v for v in data2["violations"])
    assert data2["errors"] and "warnings" in data2


def test_mcp_skill_lint_empty_content_error(mcp):
    """空 content → 参数错误（MCP 扁平 error），不进入 lint 逻辑。"""
    text, _ = _call(mcp, "skill_lint", {"name": "lint-empty", "content": "   "})
    assert "error" in json.loads(text)


def test_mcp_skill_file_put_direct_call_forbidden(mcp, mcp_skills_env):
    """skill_file_put 是写侧：无 HTTP 上下文直调 → ERR_FORBIDDEN（安全默认）。"""
    text, _ = _call(mcp, "skill_file_put", {
        "name": "alpha", "relpath": "references/x.md", "content": "x",
    })
    data = json.loads(text)
    assert data.get("code") == "ERR_FORBIDDEN", data


def test_mcp_skill_file_put_admin_writes(tmp_path, monkeypatch, raw_dir):
    """管理员 Key 调 skill_file_put → 落盘 + 回 bytes/path（与 HTTP PUT 同链路）。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        skills_dir = tmp_path / "skills_tree_put"
        skills_dir.mkdir()
        _b116_git_init(skills_dir)
        app.state.cfg["skills"] = {
            "enabled": True, "source_dirs": [str(skills_dir)], "budget": 40,
        }
        body = _mcp_call_tool(client, None, "skill_put", {
            "name": "put-att", "content": ATT_SKILL_MD.replace("att-skill", "put-att"),
        }, api_key="test-admin-key")
        assert '"ok": true' in _mcp_tool_text(body).lower(), body

        res = _mcp_call_tool(client, None, "skill_file_put", {
            "name": "put-att", "relpath": "references/x.md", "content": "附件内容\n",
        }, api_key="test-admin-key")
        data = json.loads(_mcp_tool_text(res))
        assert data.get("ok") is True, data
        assert (skills_dir / "put-att" / "references" / "x.md").read_text(encoding="utf-8") == "附件内容\n"
    finally:
        gen.close()


def test_mcp_skill_file_put_agent_key_forbidden(tmp_path, monkeypatch, raw_dir):
    """普通 agent key 调 skill_file_put → ERR_FORBIDDEN（写侧门禁不因新工具而降级）。"""
    gen = _mcp_http_app(tmp_path, monkeypatch, raw_dir)
    client, app = next(gen)
    try:
        skills_dir = tmp_path / "skills_tree_put_denied"
        skills_dir.mkdir()
        _b116_git_init(skills_dir)
        app.state.cfg["skills"] = {
            "enabled": True, "source_dirs": [str(skills_dir)], "budget": 40,
        }
        res = _mcp_call_tool(client, None, "skill_file_put", {
            "name": "x", "relpath": "references/x.md", "content": "x",
        }, api_key="test-agent-key")
        text = _mcp_tool_text(res)
        assert "ERR_FORBIDDEN" in text, text
        assert not (skills_dir / "x").exists()
    finally:
        gen.close()


def test_mcp_skill_file_put_path_outside_whitelist(mcp, mcp_skills_env, monkeypatch):
    """白名单外路径（非 references/scripts/assets）→ 拒绝并给出 violations。

    直调无 ctx 会被鉴权先拦，故这里用 monkeypatch 放开 admin 校验，专测路径门禁。
    """
    import sgme.mcp_server as mcp_mod

    monkeypatch.setattr(mcp_mod, "_require_admin", lambda ctx=None: (True, ""))
    text, _ = _call(mcp, "skill_file_put", {
        "name": "alpha", "relpath": "SKILL.md", "content": "越权覆盖正文",
    })
    data = json.loads(text)
    assert "error" in data, data
    assert data.get("violations"), data


# ---------- T-420：MCP memory_delete（D-44/D-54 两态收口，MCP 面仅 logical） ----------

def test_mcp_memory_delete_logical_and_reversible(mcp):
    """memory_delete（MCP 面仅 logical）：rejected + user_delete + deletion_audit
    审计；unreject 可恢复（D-44 逻辑删除可逆语义）。"""
    from sgme.data import memory_dao

    conn = mcp_test_conn()
    mid = memory_dao.insert_memory(
        conn, "待删除记忆内容", "fact", 50, "static", None, ["goals"],
        agent_tag="mcp-test",
    )
    # 不传 reason → 落默认 user_delete（D-44 逻辑删除语义；显式 reason 会覆盖为该值）
    r = _call(mcp, "memory_delete", {"memory_id": mid})
    data = json.loads(r[0])
    assert data.get("memory_id") == mid, data
    # 操作层响应语义：status="deleted"（DB 行为 rejected，见下行断言）
    assert data.get("status") == "deleted", data
    assert data.get("mode") == "logical", data
    assert data.get("recoverable") is True, data
    row = conn.execute(
        "SELECT status, reject_reason FROM memories WHERE memory_id=?", (mid,)
    ).fetchone()
    assert row[0] == "rejected" and row[1] == "user_delete"
    audit = conn.execute(
        "SELECT mode, triggered_by FROM deletion_audit WHERE memory_id=?", (mid,)
    ).fetchall()
    assert len(audit) == 1 and audit[0][0] == "logical"
    # 可逆：unreject 恢复 active
    r2 = _call(mcp, "memory_unreject", {"memory_id": mid})
    assert json.loads(r2[0])["status"] == "active"


def test_mcp_memory_delete_flat_error_missing(mcp):
    """记忆不存在 → {"error": ...}（MCP 扁平错误约定，与 memory_reject 对称）。"""
    r = _call(mcp, "memory_delete", {"memory_id": "no-such-id"})
    data = json.loads(r[0])
    assert "error" in data, data


def test_mcp_memory_delete_has_no_purge_surface(mcp):
    """MCP 面只开 logical（D-54：彻底删除仅管理员走 HTTP 现场确认）——
    memory_delete 工具签名不得出现 mode/confirm/admin 参数。"""
    import asyncio

    tools = asyncio.run(mcp.list_tools())
    tool = next(t for t in tools if t.name == "memory_delete")
    schema = tool.inputSchema
    props = schema.get("properties") if isinstance(schema, dict) else dict(schema.properties or {})
    assert "memory_id" in props, props
    assert not ({"mode", "confirm", "admin"} & set(props)), (
        f"MCP memory_delete 不得暴露 purge 通道参数: {sorted(props)}"
    )


def test_mcp_memory_delete_idempotent_no_duplicate_audit(mcp):
    """重复 logical 删除幂等：deletion_audit 不重复追加（与 operations 层语义一致）。"""
    from sgme.data import memory_dao

    conn = mcp_test_conn()
    mid = memory_dao.insert_memory(
        conn, "幂等删除记忆", "fact", 50, "static", None, ["goals"], agent_tag="mcp-test"
    )
    _call(mcp, "memory_delete", {"memory_id": mid})
    _call(mcp, "memory_delete", {"memory_id": mid})
    n = conn.execute(
        "SELECT COUNT(*) FROM deletion_audit WHERE memory_id=?", (mid,)
    ).fetchone()[0]
    assert n == 1
