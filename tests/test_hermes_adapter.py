# -*- coding: utf-8 -*-
"""Hermes 适配器测试：每轮增量导出 + tool 消息去重 + started_at 追加语义（ST-23③）。

覆盖 2026-08-11 修复：
- v0.5 固定 started_at 曾导致 08-07 起每轮捕获失效（引擎幂等：同 session_key +
  同 started_at 丢弃）→ 现在每轮用导出时刻作 started_at，恢复追加语义
- tool 消息重复治理（同 tool_call_id 只导一次）
- on_session_end 补最后一轮增量 + 触发提炼
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, List, Optional

import pytest

from adapters.hermes import SGMEProvider


class _FakeResponse:
    """最小响应 stub（append 返回 200）。"""

    def __init__(self, status_code: int = 200, text: str = "", json_body: Any = None):
        self.status_code = status_code
        self.text = text
        self._json_body = json_body

    def json(self):
        return self._json_body if self._json_body is not None else {"ok": True}


class _FakeClient:
    """记录 POST 调用的 httpx 客户端 stub。"""

    def __init__(self):
        self.posts: List[Dict[str, Any]] = []
        self.closed = False  # B152：对齐 httpx.Client.is_closed 接口

    @property
    def is_closed(self) -> bool:
        return self.closed

    def post(self, url: str, **kwargs) -> _FakeResponse:
        self.posts.append({"url": url, **kwargs})
        return _FakeResponse(200)

    def get(self, url: str, **kwargs) -> _FakeResponse:
        return _FakeResponse(200)

    def close(self) -> None:
        pass


@pytest.fixture
def provider(monkeypatch) -> SGMEProvider:
    """构造 provider + 注入假客户端（探活恒真，记录请求）。"""
    fake = _FakeClient()
    p = SGMEProvider()
    p._session_key = "hermes-test-session"
    p._client = fake
    p._available = True
    p._probe_at = 0.0
    monkeypatch.setattr(p, "_probe", lambda: True)
    p._fake = fake  # type: ignore[attr-defined]
    yield p


def _wait_posts(provider, n: int, timeout: float = 5.0) -> None:
    """等待 provider 后台线程完成 n 次 append（轮询假客户端记录数）。"""
    deadline = timeout
    while deadline > 0:
        if len(provider._fake.posts) >= n:  # type: ignore[attr-defined]
            return
        threading.Event().wait(0.05)
        deadline -= 0.05
    pytest.fail(f"超时：期望 {n} 次 append，实际 {len(provider._fake.posts)}")


def test_incremental_export_dedup(provider):
    """两轮 sync_turn：只导出新增消息；重复 tool 消息只导一份。"""
    turn1 = [
        {"role": "user", "content": "第一轮问题"},
        {"role": "assistant", "content": "第一轮回答"},
        {"role": "tool", "content": '{"result": 1}', "tool_call_id": "call-1"},
        # 同 tool_call_id 重复块（实锤的导出重复场景）
        {"role": "tool", "content": '{"result": 1}', "tool_call_id": "call-1"},
    ]
    provider.sync_turn("第一轮问题", "第一轮回答", messages=turn1)
    _wait_posts(provider, 1)

    turn2 = turn1 + [
        {"role": "user", "content": "第二轮问题"},
        {"role": "assistant", "content": "第二轮回答"},
    ]
    provider.sync_turn("第二轮问题", "第二轮回答", messages=turn2)
    _wait_posts(provider, 2)

    posts = provider._fake.posts  # type: ignore[attr-defined]
    assert len(posts) == 2, f"期望 2 次 append，实际 {len(posts)}"
    # B35：append body 必须自报 agent_id（溯源）
    assert posts[0]["json"].get("agent_id") == "hermes", "append 应带 agent_id=hermes"
    # 第一轮：user + assistant + tool（去重后 3 块）
    body1 = posts[0]["json"]
    assert body1["session_key"] == "hermes-test-session"
    assert body1["content"].count("# ") == 3, "第一轮应含 3 块（tool 重复已去重）"
    # 第二轮：只导出新增 2 块（第一轮消息不重复导出）
    body2 = posts[1]["json"]
    assert body2["content"].count("# ") == 2, "第二轮应只含新增 2 块"
    assert "第一轮问题" not in body2["content"], "已导出消息不得重复"
    assert "第二轮问题" in body2["content"]


def test_started_at_per_turn(provider):
    """每轮 started_at 不同（导出时刻）→ 引擎追加语义恢复。"""
    provider.sync_turn("问题1", "回答1", messages=[
        {"role": "user", "content": "问题1"},
        {"role": "assistant", "content": "回答1"},
    ])
    _wait_posts(provider, 1)
    provider.sync_turn("问题2", "回答2", messages=[
        {"role": "user", "content": "问题1"},
        {"role": "assistant", "content": "回答1"},
        {"role": "user", "content": "问题2"},
        {"role": "assistant", "content": "回答2"},
    ])
    _wait_posts(provider, 2)
    posts = provider._fake.posts  # type: ignore[attr-defined]
    assert posts[0]["json"]["started_at"] != posts[1]["json"]["started_at"], \
        "每轮 started_at 必须不同（否则引擎幂等丢弃后续轮次）"


def test_on_session_end_flush_and_refine(provider):
    """会话结束：补最后增量（未导出消息）+ 触发提炼。"""
    turn = [
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": "回答"},
    ]
    # 第一轮已导出
    provider.sync_turn("问题", "回答", messages=turn)
    _wait_posts(provider, 1)
    # 会话结束前新增一轮（未同步）
    turn_final = turn + [
        {"role": "user", "content": "最后的补充"},
        {"role": "assistant", "content": "补充回答"},
    ]
    provider.on_session_end(turn_final)
    _wait_posts(provider, 2)

    posts = provider._fake.posts  # type: ignore[attr-defined]
    # 补的最后一轮只含新增 2 块
    body2 = posts[1]["json"]
    assert body2["content"].count("# ") == 2
    assert "最后的补充" in body2["content"]
    # 提炼触发（第三、四次 POST 分别是 append 补导 + refine trigger）
    urls = [p["url"] for p in posts]
    assert any("refine" in u for u in urls), "会话结束应触发提炼"


def test_no_messages_fallback(provider):
    """无 messages 参数 → 退化路径（旧行为：写 user/assistant 文本）。"""
    provider.sync_turn("旧调用方", "文本回答")
    _wait_posts(provider, 1)
    body = provider._fake.posts[0]["json"]  # type: ignore[attr-defined]
    assert "旧调用方" in body["content"]


def test_tool_dedup_without_call_id(provider):
    """无 tool_call_id 的 tool 消息：同内容指纹去重。"""
    provider.sync_turn("q", "a", messages=[
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a"},
        {"role": "tool", "content": '{"same": true}'},
        {"role": "tool", "content": '{"same": true}'},
    ])
    _wait_posts(provider, 1)
    body = provider._fake.posts[0]["json"]  # type: ignore[attr-defined]
    assert body["content"].count("# ") == 3, "同内容 tool 消息应去重"


# ---------- prefetch 双 scope（T-42 修正：场景 = 对话内容驱动） ----------

def _make_search_fake(search_results: list[dict]):
    """构造 search 返回指定 results 的假客户端。"""

    class _FakeClientWithSearch(_FakeClient):
        def post(self, url: str, **kwargs) -> _FakeResponse:
            self.posts.append({"url": url, **kwargs})
            if url.endswith("/v1/search"):
                return _FakeResponse(200, json_body={"results": search_results})
            return _FakeResponse(200)

    return _FakeClientWithSearch()


def _prefetch_provider(monkeypatch, search_results: list[dict]):
    """prefetch 专用 provider（假客户端返回指定 search 结果）。"""
    fake = _make_search_fake(search_results)
    p = SGMEProvider()
    p._client = fake
    p._available = True
    p._probe_at = 0.0
    monkeypatch.setattr(p, "_probe", lambda: True)
    p._fake = fake  # type: ignore[attr-defined]
    return p


def test_prefetch_scopes_include_wiki(monkeypatch):
    """prefetch 请求 scopes = [memory, wiki]（场景语义匹配注入）。"""
    p = _prefetch_provider(monkeypatch, [])

    out = p.prefetch("今天聊什么", session_id="s1")

    assert out == ""  # 空结果 → 空串
    search_req = [x for x in p._fake.posts if x["url"].endswith("/v1/search")]  # type: ignore[attr-defined]
    assert len(search_req) == 1
    assert search_req[0]["json"]["scopes"] == ["memory", "wiki"]


def test_prefetch_renders_memory_and_wiki_pages(monkeypatch):
    """memory / wiki_pages 结果统一进「相关记忆」块（场景层已退役，无场景块）。"""
    p = _prefetch_provider(monkeypatch, [
        {"source": "memory", "content": "用户是独立开发者"},
        {"source": "wiki_pages", "page_id": "p1", "title": "SGME 开发",
         "content": "SGME 记忆引擎架构设计，Python 自研，标签化记忆池"},
    ])

    out = p.prefetch("SGME 架构", session_id="s1")

    assert "# 相关记忆（SGME）" in out
    assert "独立开发者" in out
    assert "SGME 记忆引擎架构设计" in out
    assert "相关场景" not in out


def test_prefetch_wiki_page_only_no_scene_block(monkeypatch):
    """只有 wiki 页面命中 → 只出记忆块，不出现「相关场景」块。"""
    p = _prefetch_provider(monkeypatch, [
        {"source": "wiki_pages", "page_id": "p1", "title": "SGME 开发", "content": "页面内容"},
    ])

    out = p.prefetch("SGME", session_id="s1")

    assert "# 相关记忆（SGME）" in out
    assert "页面内容" in out
    assert "相关场景" not in out


# ---------- B152: client 生命周期（closed 后自动重建 + 关闭线程安全） ----------


class _ClosedAwareClient:
    """模拟 httpx.Client 关闭行为：closed=True 后所有请求抛 RuntimeError。

    同时记录 close() 调用次数与并发标记，用于验证关闭的线程安全性。
    """

    def __init__(self):
        self.posts: List[Dict[str, Any]] = []
        self.closed = False
        self.close_calls = 0
        self.close_concurrent = False  # close() 执行期间再进 close() 即置位

    @property
    def is_closed(self) -> bool:
        return self.closed

    def post(self, url: str, **kwargs) -> _FakeResponse:
        if self.closed:
            raise RuntimeError("Cannot send a request, as the client has been closed.")
        self.posts.append({"url": url, **kwargs})
        return _FakeResponse(200)

    def get(self, url: str, **kwargs) -> _FakeResponse:
        if self.closed:
            raise RuntimeError("Cannot send a request, as the client has been closed.")
        return _FakeResponse(200)

    def close(self) -> None:
        if self.closed:
            self.close_concurrent = True
            return
        self.closed = True
        self.close_calls += 1


def _provider_with_closed_client(monkeypatch) -> SGMEProvider:
    """provider + 已关闭的假客户端 + 探活恒真。"""
    fake = _ClosedAwareClient()
    fake.closed = True  # 模拟 shutdown() 关闭后的状态
    p = SGMEProvider()
    p._session_key = "hermes-test-session"
    p._client = fake
    p._available = True
    p._probe_at = 0.0
    monkeypatch.setattr(p, "_probe", lambda: True)
    p._fake = fake  # type: ignore[attr-defined]
    return p


def test_trigger_refine_recovers_after_client_closed(monkeypatch):
    """B152：client 被 shutdown 关闭后，_trigger_refine 应自动重建 client 并成功发送。

    复现生产症状（2026-09-05，341 次/天）：on_session_end 的后台线程拿 client 引用
    → agent 拆卸 shutdown() 关闭 client → 线程用已关闭 client 发请求报
    "Cannot send a request, as the client has been closed."。
    拦截 httpx.Client 构造器让重建返回可控桩（测试零网络）。
    """
    import adapters.hermes as hermes_mod

    p = _provider_with_closed_client(monkeypatch)
    old = p._fake
    p._session_id = "s-recover"
    assert old.closed is True

    rebuilt = _ClosedAwareClient()
    monkeypatch.setattr(hermes_mod.httpx, "Client", lambda **kwargs: rebuilt)

    p._trigger_refine()

    # client 已重建（不复用已关闭的旧 client），请求从新 client 发出
    assert p._client is rebuilt
    assert old.closed is True  # 旧 client 保持关闭，未被复用
    assert len(rebuilt.posts) == 1
    assert "/v1/admin/refine/trigger-async" in rebuilt.posts[0]["url"]


def test_append_delta_recovers_after_client_closed(monkeypatch):
    """B152：client 已关闭时 _append_delta 同样自动重建（L0 捕获不因 shutdown 丢消息）。"""
    import adapters.hermes as hermes_mod

    p = _provider_with_closed_client(monkeypatch)
    old = p._fake
    p._session_id = "s-append"
    rebuilt = _ClosedAwareClient()
    monkeypatch.setattr(hermes_mod.httpx, "Client", lambda **kwargs: rebuilt)
    msgs = [
        {"role": "user", "content": "你好", "ts": "2026-09-05T10:00:00Z"},
        {"role": "assistant", "content": "你好呀", "ts": "2026-09-05T10:00:01Z"},
    ]

    p._append_delta(msgs)

    assert p._client is rebuilt
    assert len(rebuilt.posts) == 1


def test_shutdown_is_idempotent_and_concurrent_safe(monkeypatch):
    """B152：shutdown() 幂等 + 并发安全（消灭 WinError 10038 套接字竞争）。"""
    p = SGMEProvider()
    fake = _ClosedAwareClient()
    p._client = fake

    # 并发 shutdown ×3
    threads = [threading.Thread(target=p.shutdown) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert fake.close_calls == 1  # 只关一次
    assert fake.close_concurrent is False  # 无并发重入
    assert p._client is None

    # 再次 shutdown 幂等
    p.shutdown()
    assert fake.close_calls == 1


# ==========================================================================
# T-171 / T-211：能力面对齐 MCP 45 工具基准
# 46 工具 = 43 基准覆盖 + 2 项永久豁免（agent_onboarding / append，理由见 README）
#           + 3 项适配器自有（conversation_search / role_save / role_delete，登记 parity extra）。
# 基准唯一真源 = sgme/mcp_server.py 的工具面。
# ==========================================================================

import re  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

import adapters.hermes as hermes_mod  # noqa: E402
from adapters.hermes import _TOOL_HANDLERS  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]

# 永久豁免（理由见 adapters/hermes/README.md「工具清单」）
# 2026-11-03：D-67 技能候选池四工具是**管理面**能力（转入/审核决定技能库内容），
# 由 HTTP /v1/admin/skill-candidates* 承担，静态适配器一律豁免——
# 口径见 scripts/adapter_parity_map.yaml 的 skill_candidate_* 段。
def _load_exempt_tools() -> set:
    """豁免清单**唯一真源** = ``scripts/adapter_parity_map.yaml`` 的 ``exemptions.<tool>.hermes``。

    原先这里再硬编码一份，与 parity map 形成两处口径：新增工具时 parity 认豁免、
    本测试红一次，两边各自维护（T-521 加 skill_evidence / skill_set_status 时实测撞上）。
    现改为从 map 派生，测试与 parity 永远同一口径。
    """
    import yaml

    path = REPO_ROOT / "scripts" / "adapter_parity_map.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    ex = data.get("exemptions") or {}
    return {t for t, v in ex.items() if isinstance(v, dict) and "hermes" in v}


EXEMPT_TOOLS = _load_exempt_tools()

#: 早期 6 条豁免的底线清单——它们从 map 里消失等于工具面被悄悄扩大（见下方断言）
_EXEMPT_FLOOR = {
    "agent_onboarding", "append",
    "skill_candidate_pending", "skill_candidate_list",
    "skill_candidate_adopt", "skill_candidate_review",
}
# 适配器自有工具（不在基准内，登记在 scripts/adapter_parity_map.yaml extra）
HERMES_EXTRA_TOOLS = {"sgme_conversation_search", "sgme_role_save", "sgme_role_delete"}
# 基准名 → 适配器名的别名（parity map 的 aliases.search.hermes）
ALIASED = {"search": "sgme_memory_search"}

# 工具 → 期望 HTTP 端点（方法, 路径）或调用序列；覆盖全部 51 个工具
# role_save 为双调用序列：[GET 既有卡, POST upsert]
_ENDPOINTS = {
    "sgme_memory_search": ("POST", "/v1/search"),
    "sgme_conversation_search": ("POST", "/v1/search"),
    "sgme_inject": ("POST", "/v1/inject"),
    "sgme_answer": ("POST", "/v1/answer"),
    "sgme_wiki_search": ("GET", "/v1/wiki/search"),
    "sgme_wiki_pages": ("GET", "/v1/wiki/pages"),
    "sgme_wiki_page": ("GET", "/v1/wiki/pages/page-1"),
    "sgme_wiki_page_add": ("POST", "/v1/wiki/pages"),
    "sgme_wiki_page_update": ("PATCH", "/v1/wiki/pages/page-1"),
    "sgme_wiki_evolve_trigger": ("POST", "/v1/wiki/evolve/trigger"),
    "sgme_memory_get": ("GET", "/v1/memory/mem-1"),
    "sgme_memory_reject": ("POST", "/v1/memory/mem-1/reject"),
    "sgme_memory_unreject": ("POST", "/v1/memory/mem-1/unreject"),
    "sgme_review_list": ("GET", "/v1/admin/review/pending"),
    "sgme_review_approve": ("POST", "/v1/admin/review/mem-1/approve"),
    "sgme_review_reject": ("POST", "/v1/admin/review/mem-1/reject"),
    "sgme_review_auto_resolve": ("POST", "/v1/admin/review/auto-resolve"),
    "sgme_refine_trigger": ("POST", "/v1/admin/refine/trigger"),
    "sgme_refine_batch": ("POST", "/v1/admin/refine/trigger-async"),
    "sgme_refine_status": ("GET", "/v1/admin/refine_runs"),
    "sgme_stats": ("GET", "/v1/admin/stats"),
    "sgme_health": ("GET", "/v1/health"),
    "sgme_config_get": ("GET", "/v1/admin/config"),
    "sgme_config_update": ("POST", "/v1/admin/config"),
    "sgme_idea_add": ("POST", "/v1/admin/ideas"),
    "sgme_demand_create": ("POST", "/v1/admin/demands"),
    "sgme_project_register": ("POST", "/v1/admin/projects"),
    "sgme_signal_pull": ("GET", "/v1/events/pull"),
    "sgme_signal_claim": ("POST", "/v1/admin/care/signals/ev-1/consume"),
    "sgme_signal_ack": ("POST", "/v1/admin/care/signals/ev-1/ack"),
    "sgme_signal_clear": ("POST", "/v1/admin/events/consume_all"),
    "sgme_role_list": ("GET", "/v1/admin/roles"),
    "sgme_role_assemble": ("GET", "/v1/admin/roles/steward/assemble"),
    "sgme_role_active_get": ("GET", "/v1/admin/care/active-role"),
    "sgme_role_active_set": ("PUT", "/v1/admin/care/active-role"),
    "sgme_persona_fill": ("POST", "/v1/admin/roles/steward/persona-fill"),
    "sgme_guard_reply": ("POST", "/v1/admin/roles/steward/guard-reply"),
    "sgme_role_save": [("GET", "/v1/admin/roles/coach"), ("POST", "/v1/admin/roles/coach")],
    "sgme_role_delete": ("DELETE", "/v1/admin/roles/coach"),
    "sgme_skill_search": ("POST", "/v1/search"),
    "sgme_skill_digest": ("GET", "/v1/skills/demo-skill/digest"),
    "sgme_skill_get": ("GET", "/v1/skills/demo-skill"),
    "sgme_skill_list": ("GET", "/v1/skills"),
    "sgme_skill_coldstart": ("GET", "/v1/skills/coldstart"),
    "sgme_skill_put": ("PUT", "/v1/admin/skills/demo-skill"),
    "sgme_skill_delete": ("DELETE", "/v1/admin/skills/demo-skill"),
    "sgme_skill_rename": ("PUT", "/v1/admin/skills/demo-skill/rename"),
    "sgme_skill_catalog_version": ("GET", "/v1/skills/catalog-version"),
    "sgme_skill_manifest": ("GET", "/v1/skills/demo-skill/manifest"),
    "sgme_skill_file_get": ("GET", "/v1/skills/demo-skill/files/references/x.md"),
    "sgme_skill_file_put": ("PUT", "/v1/admin/skills/demo-skill/files/references/x.md"),
    "sgme_skill_lint": ("GET", "/v1/admin/skills/demo-skill/lint"),
    "sgme_credential_list": ("GET", "/v1/credentials"),
    "sgme_credential_get": ("GET", "/v1/credentials/demo-cred"),
}

# 工具 → 最小调用参数（保证走到 HTTP 层，不被参数校验短路）
_CALL_ARGS = {
    "sgme_memory_search": {"query": "关键词"},
    "sgme_conversation_search": {"query": "关键词"},
    "sgme_inject": {},
    "sgme_answer": {"query": "我问过几次 X"},
    "sgme_wiki_search": {"query": "手册"},
    "sgme_wiki_pages": {},
    "sgme_wiki_page": {"page_id": "page-1"},
    "sgme_wiki_page_add": {"title": "标题", "content": "正文"},
    "sgme_wiki_page_update": {"page_id": "page-1", "content": "追加正文"},
    "sgme_wiki_evolve_trigger": {},
    "sgme_memory_get": {"memory_id": "mem-1"},
    "sgme_memory_reject": {"memory_id": "mem-1", "reason": "记错了"},
    "sgme_memory_unreject": {"memory_id": "mem-1"},
    "sgme_review_list": {},
    "sgme_review_approve": {"memory_id": "mem-1", "note": "没问题"},
    "sgme_review_reject": {"memory_id": "mem-1", "reason": "与既有记忆冲突"},
    "sgme_review_auto_resolve": {"days": 7},
    "sgme_refine_trigger": {},
    "sgme_refine_batch": {},
    "sgme_refine_status": {},
    "sgme_stats": {},
    "sgme_health": {},
    "sgme_config_get": {},
    "sgme_config_update": {"section": "refine", "values": {"enabled": True}},
    "sgme_idea_add": {"content": "一个创意"},
    "sgme_demand_create": {"title": "一件事"},
    "sgme_project_register": {"project_id": "sgme"},
    "sgme_signal_pull": {},
    "sgme_signal_claim": {"event_id": "ev-1"},
    "sgme_signal_ack": {"event_id": "ev-1"},
    "sgme_signal_clear": {},
    "sgme_role_list": {},
    "sgme_role_assemble": {"role_id": "steward"},
    "sgme_role_active_get": {},
    "sgme_role_active_set": {"role_id": "steward"},
    "sgme_persona_fill": {"role_id": "steward", "question": "你中学在哪上的？"},
    "sgme_guard_reply": {"role_id": "steward", "reply": "我是 Agnes，很高兴为您服务。", "session_id": "s1"},
    "sgme_role_save": {"role_id": "coach", "system_prompt": "你是教练。"},
    "sgme_role_delete": {"role_id": "coach"},
    "sgme_skill_search": {"query": "docker 部署"},
    "sgme_skill_digest": {"name": "demo-skill"},
    "sgme_skill_get": {"name": "demo-skill"},
    "sgme_skill_list": {},
    "sgme_skill_coldstart": {},
    "sgme_skill_put": {"name": "demo-skill", "content": "---\nname: demo\n---\n正文"},
    "sgme_skill_delete": {"name": "demo-skill"},
    "sgme_skill_rename": {"name": "demo-skill", "new_name": "demo-skill-2"},
    "sgme_skill_catalog_version": {},
    "sgme_skill_manifest": {"name": "demo-skill"},
    "sgme_skill_file_get": {"name": "demo-skill", "relpath": "references/x.md"},
    "sgme_skill_file_put": {"name": "demo-skill", "relpath": "references/x.md", "content": "正文"},
    "sgme_skill_lint": {"name": "demo-skill", "content": "---\nname: demo-skill\n---\n正文"},
    "sgme_credential_list": {},
    "sgme_credential_get": {"name": "demo-cred"},
}

# 写侧/管理类工具 → 必须走管理员 Key（服务端 /v1/admin/* 或写侧治理动作）
_ADMIN_TOOLS = {
    "sgme_wiki_page_add",
    "sgme_wiki_page_update",
    "sgme_memory_reject",
    "sgme_memory_unreject",
    "sgme_review_list",
    "sgme_review_approve",
    "sgme_review_reject",
    "sgme_review_auto_resolve",
    "sgme_refine_trigger",
    "sgme_refine_batch",
    "sgme_refine_status",
    "sgme_stats",
    "sgme_config_get",
    "sgme_config_update",
    "sgme_idea_add",
    "sgme_demand_create",
    "sgme_project_register",
    "sgme_signal_clear",
    "sgme_skill_put",
    "sgme_skill_delete",
    "sgme_skill_rename",
    "sgme_skill_file_put",
    "sgme_skill_lint",
}


class _RecordingResponse:
    """可配置响应 stub。"""

    def __init__(self, status_code: int = 200, json_body: Any = None, text: str = ""):
        self.status_code = status_code
        self._json_body = json_body if json_body is not None else {"ok": True}
        self.text = text
        # 附件读（_request_bytes）走原始字节 + 响应头；默认给文本字节，测试可覆盖
        self.content = text.encode("utf-8") if text else b""
        self.headers: Dict[str, str] = {}

    def json(self):
        return self._json_body


class _RecordingClient:
    """记录全部 HTTP 动词调用的客户端 stub（对齐 httpx.Client 接口）。"""

    def __init__(self, response: _RecordingResponse | None = None, raise_error: bool = False):
        self.calls: List[Dict[str, Any]] = []
        self._response = response or _RecordingResponse()
        self._raise = raise_error
        self.is_closed = False  # type: ignore[assignment]

    def _record(self, method: str, url: str, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if self._raise:
            raise ConnectionError("Connection refused（Gateway 未启动）")
        return self._response

    def get(self, url: str, **kwargs):
        return self._record("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self._record("POST", url, **kwargs)

    def put(self, url: str, **kwargs):
        return self._record("PUT", url, **kwargs)

    def patch(self, url: str, **kwargs):
        return self._record("PATCH", url, **kwargs)

    def delete(self, url: str, **kwargs):
        return self._record("DELETE", url, **kwargs)

    def close(self) -> None:
        self.is_closed = True


def _tool_provider(response: _RecordingResponse | None = None, raise_error: bool = False):
    """构造注入了记录客户端的 provider（不触网）。

    catalog 审核整改后 materialize 落盘根依赖 _hermes_home，矩阵测试统一注入假值。
    """
    fake = _RecordingClient(response=response, raise_error=raise_error)
    p = SGMEProvider(base_url="http://127.0.0.1:9910", agent_key="agent-key-x", admin_key="admin-key-x")
    p._client = fake  # type: ignore[assignment]
    p._available = True
    p._probe_at = time.monotonic()  # 探活命中缓存（避免测试里多打一次 /v1/health）
    p._hermes_home = "/tmp/fake-hermes-home"
    return p, fake


# ---------- 注册面：数量 + 名单 + 基准对齐 ----------


def _baseline_tools() -> set:
    """从 sgme/mcp_server.py 解析 MCP 工具面（唯一基准）。"""
    src = (REPO_ROOT / "sgme" / "mcp_server.py").read_text(encoding="utf-8")
    return set(re.findall(r'\{"name":\s*"([a-z_]+)"', src))


def test_tool_count_and_names():
    """注册 54 个工具（默认面）：52 个基准覆盖 + 3 个自有工具（conversation_search /
    role_save / role_delete）− sgme_credential_get（catalog 审核整改 2026-10 默认隐藏；
    开启后恢复 55，见 test_catalog_remediation）。"""
    p, _ = _tool_provider()
    names = [s["name"] for s in p.get_tool_schemas()]
    assert "sgme_credential_get" not in names, "credential_get 默认不应在工具面"
    assert set(EXEMPT_TOOLS).isdisjoint({n[len("sgme_"):] for n in names}), "豁免工具不应被实现"
    expected = (
        {f"sgme_{t}" for t in _baseline_tools() - EXEMPT_TOOLS - set(ALIASED) - {"credential_get"}}
        | set(ALIASED.values())
        | HERMES_EXTRA_TOOLS
    )
    # 2026-11-05：硬编码 54 改为跟随基准计算——新增 MCP 工具时只改 sgme 侧即可，
    # 断言自动跟随（原硬编码导致 near_dup_* 三工具接入后必红，且每次加工具都要改测试）。
    assert len(names) == len(expected), f"工具数应为 {len(expected)}，实际 {len(names)}"
    assert len(set(names)) == len(names), "工具名重复"
    assert set(names) == expected, f"工具名单与基准不一致：缺 {sorted(expected - set(names))}，多 {sorted(set(names) - set(expected))}"


def test_exempt_floor_not_regressed():
    """早期 6 条豁免必须仍在 parity map 里。

    `EXEMPT_TOOLS` 现在从 map 派生（单一真源），但「派生」也意味着 map 被误删一条就
    静默多暴露一个工具——这条断言把历史豁免口径钉住。
    """
    assert _EXEMPT_FLOOR <= EXEMPT_TOOLS, f"parity map 丢了 hermes 豁免：{sorted(_EXEMPT_FLOOR - EXEMPT_TOOLS)}"


def test_tool_schemas_shape():
    """每个 schema 结构可用：description 非空 + parameters 是合法 object + required ⊆ properties。"""
    p, _ = _tool_provider()
    for s in p.get_tool_schemas():
        params = s.get("parameters")
        assert isinstance(s.get("description"), str) and s["description"].strip(), f"{s['name']} 缺 description"
        assert isinstance(params, dict) and params.get("type") == "object", f"{s['name']} parameters 非法"
        props = params.get("properties") or {}
        assert isinstance(props, dict)
        for key in params.get("required") or []:
            assert key in props, f"{s['name']} required 项 {key} 未在 properties 声明"


def test_every_tool_resolves_to_handler():
    """工具名 → 处理器方法必须存在（防 schema 与实现漂移）。"""
    p, _ = _tool_provider()
    for s in p.get_tool_schemas():
        name = s["name"]
        handler = _TOOL_HANDLERS.get(name) or f"_t_{name[len('sgme_'):]}"
        assert callable(getattr(p, handler, None)), f"{name} 无处理器 {handler}"
    # 未知工具名 → 结构化错误，不抛异常
    err = json.loads(p.handle_tool_call("sgme_不存在", {}))
    assert "error" in err


def test_endpoint_matrix():
    """46 个工具各自的 HTTP 方法与端点正确（契约矩阵；值为 (方法, 路径) 或调用序列）。

    credential_get 默认关闭（catalog 审核整改），矩阵测试显式开启以覆盖其端点契约。
    """
    p, fake = _tool_provider()
    p.credential_get_enabled = True
    assert set(_ENDPOINTS) == set(_CALL_ARGS), "端点矩阵与参数矩阵工具集不一致"
    for tool, spec in _ENDPOINTS.items():
        expected = spec if isinstance(spec, list) else [spec]
        fake.calls.clear()
        p.handle_tool_call(tool, dict(_CALL_ARGS[tool]))
        assert len(fake.calls) == len(expected), f"{tool} 期望 {len(expected)} 次 HTTP 调用，实际 {len(fake.calls)}"
        for call, (method, path) in zip(fake.calls, expected):
            assert call["method"] == method, f"{tool} 方法应为 {method}，实际 {call['method']}"
            assert call["url"] == f"http://127.0.0.1:9910{path}", f"{tool} 端点应为 {path}，实际 {call['url']}"


# ---------- Key 口径：写侧 admin / 读侧 agent / health 免鉴权 ----------


def test_write_side_tools_use_admin_key():
    """写侧/管理类工具走管理员 Key，且 description 注明「需管理员 Key」。"""
    p, fake = _tool_provider()
    descriptions = {s["name"]: s["description"] for s in p.get_tool_schemas()}
    for tool in sorted(_ADMIN_TOOLS):
        fake.calls.clear()
        p.handle_tool_call(tool, dict(_CALL_ARGS[tool]))
        assert fake.calls, f"{tool} 未发起请求"
        assert fake.calls[0]["headers"]["X-API-Key"] == "admin-key-x", f"{tool} 应走管理员 Key"
        assert "管理员 Key" in descriptions[tool], f"{tool} description 应注明需管理员 Key"


def test_read_side_tools_use_agent_key():
    """读侧工具走 Agent Key（credential_get 默认关闭，此处显式开启以覆盖其 key 契约）。"""
    p, fake = _tool_provider()
    p.credential_get_enabled = True
    read_tools = sorted(set(_CALL_ARGS) - _ADMIN_TOOLS - {"sgme_health"})
    assert read_tools, "读侧工具集不应为空"
    for tool in read_tools:
        fake.calls.clear()
        p.handle_tool_call(tool, dict(_CALL_ARGS[tool]))
        assert fake.calls, f"{tool} 未发起请求"
        assert fake.calls[0]["headers"]["X-API-Key"] == "agent-key-x", f"{tool} 应走 Agent Key"


def test_health_needs_no_api_key():
    """/v1/health 免鉴权：不带 X-API-Key。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_health", {})
    assert "X-API-Key" not in fake.calls[0]["headers"]


# ---------- 检索层：search 必须带 skills scope（原缺陷修复点） ----------


def test_memory_search_includes_skills_scope():
    """缺陷修复回归：sgme_memory_search scopes 默认 [memory, skills]（旧版写死 ["memory"]）。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_memory_search", {"query": "docker 部署"})
    body = fake.calls[0]["json"]
    assert body["scopes"] == ["memory", "skills"], f"scopes 应含技能层，实际 {body['scopes']}"
    desc = [s for s in p.get_tool_schemas() if s["name"] == "sgme_memory_search"][0]["description"]
    assert "技能层" in desc and "sgme_skill_get" in desc, "description 应说明可检索技能层并配合 skill_get 取全文"


def test_memory_search_scope_override_and_filter():
    """scopes 可按参数覆盖，未知层被白名单挡掉。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_memory_search", {"query": "q", "scopes": ["wiki", "bogus", "memory"]})
    assert fake.calls[0]["json"]["scopes"] == ["wiki", "memory"]
    fake.calls.clear()
    p.handle_tool_call("sgme_memory_search", {"query": "q"})
    assert fake.calls[0]["json"]["scopes"] == ["memory", "skills"]


def test_memory_search_dimensions_and_limit():
    """dimensions/match 透传；limit 夹在 [1,20]。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_memory_search", {"query": "q", "dimensions": ["goals"], "match": "all", "limit": 99})
    body = fake.calls[0]["json"]
    assert body["dimensions"] == ["goals"] and body["match"] == "all"
    assert body["limit"] == 20, "limit 应夹到上限 20"


def test_conversation_search_uses_sessions_scope():
    """sgme_conversation_search 查 L0 会话层（sessions scope）。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_conversation_search", {"query": "原话"})
    assert fake.calls[0]["json"]["scopes"] == ["sessions"]


def test_search_returns_structured_results():
    """检索结果以 JSON 返回（query/scopes/count/results）。"""
    p, _ = _tool_provider(response=_RecordingResponse(200, {"results": [{"source": "memory", "content": "x"}]}))
    out = json.loads(p.handle_tool_call("sgme_memory_search", {"query": "q"}))
    assert out["count"] == 1 and out["results"][0]["content"] == "x"


# ---------- 技能层细节：section 归一化 + materialize ----------


def test_skill_get_normalizes_section():
    """section 传骨架原样行（带 # 前缀）也要命中服务端契约（纯标题）。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_skill_get", {"name": "demo-skill", "section": "## 前置条件"})
    assert fake.calls[0]["params"] == {"section": "前置条件"}
    fake.calls.clear()
    p.handle_tool_call("sgme_skill_get", {"name": "demo-skill", "section": "  前置条件  "})
    assert fake.calls[0]["params"] == {"section": "前置条件"}
    fake.calls.clear()
    p.handle_tool_call("sgme_skill_get", {"name": "demo-skill"})
    assert "params" not in fake.calls[0], "无 section 时不应传 params"


def test_skill_materialize_fixed_root_and_rejects_dest_dir(monkeypatch):
    """catalog 审核整改（2026-10）：materialize 落盘根固定（plugin-data）；
    dest_dir 停用（模型自选路径被拒绝且不触网）。

    包通道不可用时回退服务端 materialize（旧版 SGME 兼容路径）；新版的本地落盘
    行为见 ``tests/test_hermes_skill_cache.py``。
    """
    monkeypatch.setattr(hermes_mod, "_skill_cache", None)  # 模拟包通道不可用
    p, fake = _tool_provider()
    p._hermes_home = "/tmp/fake-hermes-home"
    err = json.loads(p.handle_tool_call("sgme_skill_materialize", {"name": "demo-skill", "dest_dir": "/srv/skills"}))
    assert "error" in err and not fake.calls, "dest_dir 已停用：应结构化报错且不发请求"

    p2, fake2 = _tool_provider(_RecordingResponse(200, {"path": "/srv/plugin-data/sgme/skills/demo-skill/SKILL.md", "sha256": "ab" * 32}))
    out = json.loads(p2.handle_tool_call("sgme_skill_materialize", {"name": "demo-skill"}))
    expected_root = str(Path("/tmp/fake-hermes-home/plugin-data/sgme/skills").resolve())
    # Windows 上盘符大小写不稳定（`D:\` vs `d:\`，取决于 CWD 解析路径）——
    # 语义等价，按 normcase 归一后比较，避免环境抖动假红。
    sent = fake2.calls[0]["json"]
    assert os.path.normcase(sent["dest_dir"]) == os.path.normcase(expected_root)
    assert [os.path.normcase(p) for p in sent["allowed_roots"]] == [os.path.normcase(expected_root)]
    assert out["path"].endswith("SKILL.md") and len(out["sha256"]) == 64


def test_hard_delete_and_flags_pass_as_query():
    """skill_delete 的 hard/force 走 query 参数（服务端读 Query 而非 body）。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_skill_delete", {"name": "demo-skill", "hard": True, "force": "true"})
    assert fake.calls[0]["params"] == {"hard": "true", "force": "true"}
    fake.calls.clear()
    p.handle_tool_call("sgme_skill_delete", {"name": "demo-skill"})
    assert fake.calls[0].get("params") is None


# ---------- 凭据模块（EP-11：读侧两工具） ----------


def test_credential_tools_use_agent_key_and_path():
    """credential_list 走 Agent Key；credential_get 默认关闭（catalog 审核整改），
    开启后 name 走路径段编码（EP-11 原契约保留）。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_credential_list", {})
    assert fake.calls[0]["method"] == "GET"
    assert fake.calls[0]["url"] == "http://127.0.0.1:9910/v1/credentials"
    assert fake.calls[0]["headers"]["X-API-Key"] == "agent-key-x"

    # 默认关闭：工具面不含 get，直接调用返回结构化错误且不触网
    p2, fake2 = _tool_provider()
    assert "sgme_credential_get" not in [s["name"] for s in p2.get_tool_schemas()]
    assert "默认关闭" in json.loads(p2.handle_tool_call("sgme_credential_get", {"name": "k"}))["error"]
    assert not fake2.calls

    # 开启后恢复调用 + 路径编码（原 EP-11 契约）
    p3, fake3 = _tool_provider()
    p3.credential_get_enabled = True
    p3.handle_tool_call("sgme_credential_get", {"name": "db/password"})
    assert fake3.calls[0]["url"] == "http://127.0.0.1:9910/v1/credentials/db%2Fpassword"


def test_credential_get_requires_name():
    """缺 name 时结构化报错，不发请求。"""
    p, fake = _tool_provider()
    parsed = json.loads(p.handle_tool_call("sgme_credential_get", {}))
    assert "error" in parsed and not fake.calls


def test_credential_get_description_warns_no_value_in_conversation():
    """credential_get 默认从工具面移除（catalog 审核整改 2026-10）；
    开启后描述保留「值不得进入对话正文」纪律（EP-11 值扩散不可回收）。"""
    p, _ = _tool_provider()
    names = [s["name"] for s in p.get_tool_schemas()]
    assert "sgme_credential_get" not in names, "默认关闭：工具面不应下发"

    p2, _ = _tool_provider()
    p2.credential_get_enabled = True
    desc = [s for s in p2.get_tool_schemas() if s["name"] == "sgme_credential_get"][0]["description"]
    assert "值不得进入对话正文" in desc and "sgme-cred run" in desc


# ---------- 写侧护栏与参数校验 ----------


def test_config_update_requires_section_and_values():
    """config_update 缺 section/values 时结构化报错，不发请求（防整段误覆盖）。"""
    p, fake = _tool_provider()
    assert "error" in json.loads(p.handle_tool_call("sgme_config_update", {"values": {"a": 1}}))
    assert "error" in json.loads(p.handle_tool_call("sgme_config_update", {"section": "refine"}))
    assert not fake.calls
    p.handle_tool_call("sgme_config_update", {"section": "refine", "values": {"enabled": True}})
    assert fake.calls[0]["json"] == {"section": "refine", "values": {"enabled": True}}


def test_wiki_page_update_defaults_append_true():
    """wiki_page_update 默认 append=true；显式 false 透传。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_wiki_page_update", {"page_id": "page-1", "content": "踩坑"})
    assert fake.calls[0]["json"]["append"] is True
    assert fake.calls[0]["json"]["author"] == "hermes", "写侧应自报 agent_id 溯源"
    fake.calls.clear()
    p.handle_tool_call("sgme_wiki_page_update", {"page_id": "page-1", "content": "重写", "append": False})
    assert fake.calls[0]["json"]["append"] is False


def test_wiki_page_add_normalizes_tags():
    """tags 逗号分隔字符串 → 字符串数组。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_wiki_page_add", {"title": "t", "content": "c", "tags": "sgme, 运维 ,踩坑"})
    assert fake.calls[0]["json"]["tags"] == ["sgme", "运维", "踩坑"]


def test_memory_reject_reason_default():
    """memory_reject 无理由时用默认文案（幂等更新理由）。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_memory_reject", {"memory_id": "mem-1"})
    assert fake.calls[0]["json"]["reason"] == "用户纠错"


def test_signal_clear_query_params():
    """signal_clear 的 type/subscriber_id 走 query。"""
    p, fake = _tool_provider()
    p.handle_tool_call("sgme_signal_clear", {"signal_type": "care_daily", "subscriber_id": "hermes"})
    assert fake.calls[0]["params"] == {"type": "care_daily", "subscriber_id": "hermes"}


# ---------- 错误路径：Gateway 不可达 → 结构化错误（绝不抛异常） ----------


def test_gateway_unreachable_returns_structured_error_for_all_tools():
    """全部 46 个工具在 Gateway 不可达时都返回 {"error": ...}，不抛异常。"""
    p, _ = _tool_provider(raise_error=True)
    for tool in sorted(_CALL_ARGS):
        try:
            raw = p.handle_tool_call(tool, dict(_CALL_ARGS[tool]))
        except Exception as e:  # pragma: no cover - 断言失败路径
            pytest.fail(f"{tool} 抛异常而非返回结构化错误: {e}")
        parsed = json.loads(raw)
        assert isinstance(parsed, dict) and "error" in parsed, f"{tool} 未返回结构化错误: {raw!r}"
        assert isinstance(parsed["error"], str) and parsed["error"].strip(), f"{tool} 错误信息为空"


def test_http_error_status_returns_structured_error():
    """非 2xx 响应 → 结构化错误（含状态码），不抛异常。"""
    p, _ = _tool_provider(_RecordingResponse(403, {"error": "forbidden"}, text="ERR_FORBIDDEN"))
    parsed = json.loads(p.handle_tool_call("sgme_stats", {}))
    assert "error" in parsed and "403" in parsed["error"]


def test_tool_layer_exception_does_not_bubble(monkeypatch):
    """处理器内部异常被兜底捕获（工具层异常不得冒泡到 Hermes 主流程）。"""
    p, _ = _tool_provider()

    def _boom(_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(p, "_t_stats", _boom)
    parsed = json.loads(p.handle_tool_call("sgme_stats", {}))
    assert "error" in parsed and "boom" in parsed["error"]


def test_httpx_missing_returns_structured_error(monkeypatch):
    """httpx 缺失时工具返回结构化错误而不是崩溃。"""
    p, _ = _tool_provider()
    monkeypatch.setattr(hermes_mod, "_HAS_HTTPX", False)
    parsed = json.loads(p.handle_tool_call("sgme_memory_search", {"query": "q"}))
    assert "error" in parsed and "httpx" in parsed["error"]


# ---------- install.py：服务发现清单 install.json ----------


def test_plugin_yaml_version_follows_sgme_version():
    """version 口径归一：plugin.yaml 版本 == SGME 版本（动态比对，不锁死具体值）。"""
    import sgme

    text = (REPO_ROOT / "adapters" / "hermes" / "plugin.yaml").read_text(encoding="utf-8")
    matched = re.search(r'^version:\s*"?([^"\s]+)"?', text, re.M)
    assert matched, "plugin.yaml 缺 version 字段"
    version = matched.group(1)
    assert version == sgme.__version__, f"plugin.yaml 版本 {version} 应跟随 SGME {sgme.__version__}"


def test_install_json_written_without_plaintext_key(tmp_path, monkeypatch):
    """install.py 写 ~/.sgme/install.json：地址端口 + Key 环境变量名引用，不含明文密钥。"""
    from adapters.hermes import install as hermes_install

    monkeypatch.setenv("SGME_BASE_URL", "http://10.0.0.9:9910")
    monkeypatch.setenv("SGME_MCP_PORT", "9999")
    monkeypatch.setenv("SGME_AGENT_KEY", "agt_secret_value_should_not_leak")
    monkeypatch.setenv("SGME_ADMIN_KEY", "adm_secret_value_should_not_leak")
    target = tmp_path / "sgme" / "install.json"

    written = hermes_install.write_install_json(target)

    assert written == target and target.exists()
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    assert data["adapter"] == "hermes"
    assert data["base_url"] == "http://10.0.0.9:9910"
    assert data["http"] == {"host": "10.0.0.9", "port": 9910}
    assert data["mcp"]["port"] == 9999
    assert data["keys"] == {
        "admin": "SGME_ADMIN_KEY",
        "agent": "SGME_AGENT_KEY",
        "bearer": "SGME_BEARER_TOKEN",
    }
    assert data["agent_id"] == "hermes"
    # 铁律：清单里不得出现任何明文密钥
    raw = target.read_text(encoding="utf-8")
    assert "secret_value_should_not_leak" not in raw
    assert all(v.startswith("SGME_") for v in data["keys"].values())


def test_install_json_defaults_to_loopback(tmp_path, monkeypatch):
    """无 SGME_BASE_URL 时回环默认，不写内网地址。"""
    from adapters.hermes import install as hermes_install

    monkeypatch.delenv("SGME_BASE_URL", raising=False)
    target = tmp_path / "install.json"
    hermes_install.write_install_json(target)
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["http"] == {"host": "127.0.0.1", "port": 9910}
    assert data["base_url"] == "http://127.0.0.1:9910"


def test_install_copies_plugin_files(tmp_path):
    """install() 幂等部署插件副本到 $HERMES_HOME/plugins/sgme/（不碰真实 Hermes 目录）。"""
    from adapters.hermes import install as hermes_install

    dest = hermes_install.install(tmp_path)
    assert dest == tmp_path / "plugins" / "sgme"
    for name in ("__init__.py", "plugin.yaml"):
        assert (dest / name).exists(), f"缺失 {name}"
    hermes_install.install(tmp_path)  # 二次部署幂等
    assert (dest / "plugin.yaml").exists()


def test_install_json_env_override(tmp_path, monkeypatch):
    """SGME_INSTALL_JSON 可覆盖清单落点（便于测试与非标准环境）。"""
    from adapters.hermes import install as hermes_install

    target = tmp_path / "custom" / "install.json"
    monkeypatch.setenv("SGME_INSTALL_JSON", str(target))
    assert hermes_install.install_json_path() == target
    assert hermes_install.write_install_json() == target
    assert target.exists()


# ---------- 技能检索协议注入（2026-11-03：渐进式披露接线）----------

class _FakeResp:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class _ProtocolFakeClient:
    """只服务 system_prompt_block 的两个端点：/v1/skills/coldstart 与 /v1/inject。"""

    def __init__(self, protocol_body: str, protocol_status: int = 200):
        self.protocol_body = protocol_body
        self.protocol_status = protocol_status
        self.calls: list[str] = []
        self.is_closed = False      # _http() 会查这个属性

    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)
        if url.endswith("/v1/skills/coldstart"):
            return _FakeResp(self.protocol_status, {
                "index": {"items": [{"name": "skill-registry-protocol",
                                     "content": self.protocol_body}], "total": 1},
                "hotset": [],
                "manual": {"page_id": "p1", "title": "SGME操作手册", "content": "x" * 7000},
            })
        return _FakeResp(404, {})

    def post(self, url, json=None, headers=None):
        self.calls.append(url)
        if url.endswith("/v1/inject"):
            return _FakeResp(200, {"blocks": []})
        return _FakeResp(404, {})


def _protocol_provider(monkeypatch, protocol_body="| 以前、上次 | memory | `inject` |",
                       protocol_status=200, enabled=True):
    p = SGMEProvider(base_url="http://127.0.0.1:9910", agent_key="agent-key-x")
    fake = _ProtocolFakeClient(protocol_body, protocol_status)
    p._client = fake  # type: ignore[assignment]
    p._available = True
    p._probe_at = time.monotonic()
    p._hermes_home = "/tmp/fake-hermes-home"
    monkeypatch.setattr(p, "_role_prompt_block", lambda: "")
    monkeypatch.setenv("SGME_INJECT_PROTOCOL", "1" if enabled else "0")
    return p, fake


def test_system_prompt_block_injects_skill_protocol(monkeypatch):
    """system prompt 必须含技能检索协议——这是「知道 SGME 有技能库可搜」的唯一入口。

    2026-11-03 前该接线缺失：system prompt 只有角色+画像，agent 因此从不知道
    有 coding-discipline 这类技能可按需取。
    """
    p, fake = _protocol_provider(monkeypatch)
    block = p.system_prompt_block()
    assert "SGME 技能检索协议" in block
    assert "`inject`" in block                      # 协议正文被拼进来
    assert "SGME操作手册" not in block               # manual 7KB 不注入
    assert any(u.endswith("/v1/skills/coldstart") for u in fake.calls)


def test_system_prompt_block_protocol_disabled(monkeypatch):
    """SGME_INJECT_PROTOCOL=0 → 不注入（可回退，避免改动不可逆）。"""
    p, fake = _protocol_provider(monkeypatch, enabled=False)
    assert "SGME 技能检索协议" not in p.system_prompt_block()
    assert not any(u.endswith("/v1/skills/coldstart") for u in fake.calls)


def test_system_prompt_block_protocol_failure_degrades(monkeypatch):
    """coldstart 返回非 200 → 静默降级，不抛异常、不影响其它块。"""
    p, _ = _protocol_provider(monkeypatch, protocol_status=500)
    assert "SGME 技能检索协议" not in p.system_prompt_block()


def test_skill_protocol_block_cached_per_session(monkeypatch):
    """协议块每会话只拉一次（静态前缀，重复拉会拖慢启动）。"""
    p, fake = _protocol_provider(monkeypatch)
    p.system_prompt_block()
    p.system_prompt_block()
    n = sum(1 for u in fake.calls if u.endswith("/v1/skills/coldstart"))
    assert n == 1
