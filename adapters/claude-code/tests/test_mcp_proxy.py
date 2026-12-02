# -*- coding: utf-8 -*-
"""MCP stdio 代理：JSON-RPC 帧处理与动态透传语义。"""
import hashlib
import json

from claude_sgme import mcp_proxy, skill_cache
from claude_sgme.mcp_proxy import LocalSkillMaterializer


class FakeRemote:
    def initialize(self):
        return {"ok": True}

    def list_tools(self):
        return {"tools": [{"name": "health"}]}

    def call_tool(self, name, arguments):
        return {"content": [{"type": "text", "text": name}], "isError": False}


def test_initialize_advertises_claude_sgme():
    init = json.loads(
        mcp_proxy._handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, FakeRemote())
    )
    assert init["result"]["serverInfo"]["name"] == "claude-sgme"
    assert "claude-code" in init["result"]["instructions"]


def test_notifications_and_ping():
    assert mcp_proxy._handle({"method": "notifications/initialized"}, FakeRemote()) is None
    assert mcp_proxy._handle({"method": "notifications/cancelled"}, FakeRemote()) is None
    ping = json.loads(mcp_proxy._handle({"id": 2, "method": "ping"}, FakeRemote()))
    assert ping["result"] == {}


def test_tools_list_and_call_forward_verbatim():
    listed = json.loads(mcp_proxy._handle({"id": 3, "method": "tools/list"}, FakeRemote()))
    assert listed["result"]["tools"][0]["name"] == "health"
    called = json.loads(
        mcp_proxy._handle(
            {
                "id": 4,
                "method": "tools/call",
                "params": {"name": "agent_onboarding", "arguments": {}},
            },
            FakeRemote(),
        )
    )
    assert called["result"]["content"][0]["text"] == "agent_onboarding"


def test_unknown_method_returns_jsonrpc_error():
    missing = json.loads(mcp_proxy._handle({"id": 5, "method": "unknown/method"}, FakeRemote()))
    assert missing["error"]["code"] == -32601


class RecordingRemote(FakeRemote):
    def __init__(self):
        self.calls = []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return {"content": [{"type": "text", "text": "remote"}], "isError": False}

    def list_tools(self):
        return {
            "tools": [
                {
                    "name": "skill_materialize",
                    "description": "服务端物化原描述",
                }
            ]
        }


class HitTransport:
    """本地副本与目录版本都命中：应零包传输。"""

    def get_json(self, path):
        assert path == "/v1/skills/catalog-version", path
        return {"catalog_version": "c1"}

    def get_bytes(self, path):
        raise AssertionError(f"缓存命中时不应下载包：{path}")


class OldServerTransport:
    def get_json(self, path):
        raise skill_cache.HTTPStatusError(404, f"missing {path}")

    def get_bytes(self, path):
        raise skill_cache.HTTPStatusError(404, f"missing {path}")


def _prepare_local_skill(dest, name="demo"):
    skill_dir = dest / name
    skill_dir.mkdir(parents=True)
    body = b"# demo skill\n"
    (skill_dir / "SKILL.md").write_bytes(body)
    manifest = {
        "name": name,
        "version": "1.0.0",
        "content_hash": hashlib.sha256(b"manifest").hexdigest(),
        "remote_sha": "a" * 64,
        "files": [{"path": "SKILL.md", "sha256": hashlib.sha256(body).hexdigest()}],
        "fetched_at": "2026-12-02T00:00:00+00:00",
        "catalog_version": "c1",
    }
    (skill_dir / skill_cache.MANIFEST_FILE).write_text(json.dumps(manifest), encoding="utf-8")
    (dest / skill_cache.CATALOG_FILE).write_text(
        json.dumps({"catalog_version": "c1"}), encoding="utf-8"
    )


def test_skill_materialize_local_cache_hit(tmp_path):
    _prepare_local_skill(tmp_path)
    remote = RecordingRemote()
    rendered = mcp_proxy._handle(
        {
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "skill_materialize",
                "arguments": {"name": "demo", "dest_dir": str(tmp_path)},
            },
        },
        remote,
        LocalSkillMaterializer(HitTransport()),
    )
    text = json.loads(rendered)["result"]["content"][0]["text"]
    assert "缓存命中，零下载" in text
    assert remote.calls == []


def test_skill_materialize_old_server_falls_back_to_remote(tmp_path):
    remote = RecordingRemote()
    rendered = mcp_proxy._handle(
        {
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "skill_materialize",
                "arguments": {"name": "demo", "dest_dir": str(tmp_path)},
            },
        },
        remote,
        LocalSkillMaterializer(OldServerTransport()),
    )
    assert json.loads(rendered)["result"]["content"][0]["text"] == "remote"
    assert remote.calls == [
        ("skill_materialize", {"name": "demo", "dest_dir": str(tmp_path)})
    ]


def test_tools_list_annotates_skill_materialize_local_cache():
    rendered = mcp_proxy._handle(
        {"id": 8, "method": "tools/list"},
        RecordingRemote(),
        LocalSkillMaterializer(HitTransport()),
    )
    tool = json.loads(rendered)["result"]["tools"][0]
    assert "本地两级缓存" in tool["description"]
    assert "服务端物化原描述" in tool["description"]


def test_review_auto_resolve_action_forwarded_verbatim():
    """D21-22：动态代理不解析参数，action 原样透传到远端 MCP。"""
    remote = RecordingRemote()
    rendered = mcp_proxy._handle(
        {
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "review_auto_resolve",
                "arguments": {"days": 3, "action": "discard"},
            },
        },
        remote,
    )
    assert rendered is not None
    assert json.loads(rendered)["result"]["content"][0]["text"] == "remote"
    assert remote.calls == [
        ("review_auto_resolve", {"days": 3, "action": "discard"})
    ]


class CountingHitTransport(HitTransport):
    def __init__(self):
        self.json_calls = 0

    def get_json(self, path):
        self.json_calls += 1
        return super().get_json(path)


def test_skill_materialize_reuses_catalog_within_process(tmp_path):
    """目录版本在同一代理进程内只拉一次（会话级短路）。"""
    _prepare_local_skill(tmp_path)
    transport = CountingHitTransport()
    materializer = LocalSkillMaterializer(transport)
    for request_id in (10, 11):
        rendered = mcp_proxy._handle(
            {
                "id": request_id,
                "method": "tools/call",
                "params": {
                    "name": "skill_materialize",
                    "arguments": {"name": "demo", "dest_dir": str(tmp_path)},
                },
            },
            RecordingRemote(),
            materializer,
        )
        assert rendered is not None
        assert "缓存命中，零下载" in json.loads(rendered)["result"]["content"][0]["text"]
    assert transport.json_calls == 1
