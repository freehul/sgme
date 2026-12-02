import hashlib
import io
import json

from codex_sgme import skill_cache
from codex_sgme.mcp_proxy import (
    LocalSkillMaterializer,
    _handle,
    serve,
)


class FakeRemote:
    def __init__(self):
        self.calls = []

    def initialize(self):
        self.calls.append(("initialize", {}))
        return {"serverInfo": {"name": "SGME", "version": "1.4.3"}}

    def list_tools(self):
        self.calls.append(("tools/list", {}))
        return {"tools": [{"name": "health", "inputSchema": {"type": "object"}}]}

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return {"content": [{"type": "text", "text": "ok"}]}


class WarningRemote(FakeRemote):
    def list_tools(self):
        self.calls.append(("tools/list", {}))
        return {
            "tools": [
                {
                    "name": "skill_materialize",
                    "description": "\u26a0 server-side filesystem warning",
                    "inputSchema": {"type": "object"},
                }
            ]
        }


def test_stdio_proxy_forwards_mcp_initialize_list_and_call():
    incoming = io.StringIO(
        "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05"},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "health", "arguments": {}},
                    }
                ),
            ]
        )
        + "\n"
    )
    outgoing = io.StringIO()
    remote = FakeRemote()

    serve(incoming, outgoing, remote)

    responses = [json.loads(line) for line in outgoing.getvalue().splitlines()]
    assert [response["id"] for response in responses] == [1, 2, 3]
    assert responses[1]["result"]["tools"][0]["name"] == "health"
    assert responses[2]["result"]["content"][0]["text"] == "ok"
    assert remote.calls == [
        ("initialize", {}),
        ("tools/list", {}),
        ("health", {}),
    ]


def test_stdio_proxy_reconfigures_gbk_streams_to_utf8():
    incoming = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
    )
    raw = io.BytesIO()
    outgoing = io.TextIOWrapper(raw, encoding="gbk")

    serve(incoming, outgoing, WarningRemote())
    outgoing.flush()

    assert "\u26a0".encode("utf-8") in raw.getvalue()


def test_stdio_proxy_returns_method_not_found_error():
    incoming = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 7, "method": "unknown"}) + "\n"
    )
    outgoing = io.StringIO()

    serve(incoming, outgoing, FakeRemote())

    response = json.loads(outgoing.getvalue())
    assert response["id"] == 7
    assert response["error"]["code"] == -32601


class _HitTransport:
    """目录版本相同 + 本地文件完好：应零包传输。"""

    def get_json(self, path):
        assert path == "/v1/skills/catalog-version", path
        return {"catalog_version": "c1"}

    def get_bytes(self, path):
        raise AssertionError(f"缓存命中时不应下载包：{path}")


class _OldServerTransport:
    """旧服务端（包/清单端点 404）：应回退远端 tools/call。"""

    def get_json(self, path):
        raise skill_cache.HTTPStatusError(404, f"missing {path}")

    def get_bytes(self, path):
        raise skill_cache.HTTPStatusError(404, f"missing {path}")


class _MaterializeRemote(FakeRemote):
    def list_tools(self):
        self.calls.append(("tools/list", {}))
        return {
            "tools": [
                {
                    "name": "skill_materialize",
                    "description": "服务端物化原描述",
                    "inputSchema": {"type": "object"},
                }
            ]
        }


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
    (skill_dir / skill_cache.MANIFEST_FILE).write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    (dest / skill_cache.CATALOG_FILE).write_text(
        json.dumps({"catalog_version": "c1"}), encoding="utf-8"
    )


def test_skill_materialize_uses_local_cache_and_zero_download(tmp_path):
    _prepare_local_skill(tmp_path)
    remote = FakeRemote()
    materializer = LocalSkillMaterializer(_HitTransport())

    rendered = _handle(
        {
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "skill_materialize",
                "arguments": {"name": "demo", "dest_dir": str(tmp_path)},
            },
        },
        remote,
        materializer,
    )

    assert rendered is not None
    result = json.loads(rendered)["result"]
    text = result["content"][0]["text"]
    assert "缓存命中，零下载" in text
    assert str(tmp_path / "demo") in text
    assert remote.calls == [], "命中时不应透传远端"


def test_skill_materialize_falls_back_to_remote_on_old_server(tmp_path):
    remote = FakeRemote()
    materializer = LocalSkillMaterializer(_OldServerTransport())

    rendered = _handle(
        {
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "skill_materialize",
                "arguments": {"name": "demo", "dest_dir": str(tmp_path)},
            },
        },
        remote,
        materializer,
    )

    assert json.loads(rendered)["result"]["content"][0]["text"] == "ok"
    assert remote.calls == [
        ("skill_materialize", {"name": "demo", "dest_dir": str(tmp_path)})
    ]


def test_tools_list_annotates_local_skill_materialize(tmp_path):
    rendered = _handle(
        {"id": 11, "method": "tools/list"},
        _MaterializeRemote(),
        LocalSkillMaterializer(_HitTransport()),
    )
    tool = json.loads(rendered)["result"]["tools"][0]
    assert "本地两级缓存" in tool["description"]
    assert "服务端物化原描述" in tool["description"]


def test_review_auto_resolve_action_forwarded_verbatim():
    """D21-22：动态代理不解析参数，action 原样透传到远端 MCP。"""
    remote = FakeRemote()
    rendered = _handle(
        {
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "review_auto_resolve",
                "arguments": {"days": 3, "action": "discard"},
            },
        },
        remote,
    )
    assert rendered is not None
    assert json.loads(rendered)["result"]["content"][0]["text"] == "ok"
    assert remote.calls == [
        ("review_auto_resolve", {"days": 3, "action": "discard"})
    ]


class _CountingHitTransport(_HitTransport):
    def __init__(self):
        self.json_calls = 0

    def get_json(self, path):
        self.json_calls += 1
        return super().get_json(path)


def test_skill_materialize_reuses_catalog_within_process(tmp_path):
    """目录版本在同一代理进程内只拉一次（会话级短路）。"""
    _prepare_local_skill(tmp_path)
    transport = _CountingHitTransport()
    materializer = LocalSkillMaterializer(transport)
    for request_id in (13, 14):
        rendered = _handle(
            {
                "id": request_id,
                "method": "tools/call",
                "params": {
                    "name": "skill_materialize",
                    "arguments": {"name": "demo", "dest_dir": str(tmp_path)},
                },
            },
            FakeRemote(),
            materializer,
        )
        assert rendered is not None
        assert "缓存命中，零下载" in json.loads(rendered)["result"]["content"][0]["text"]
    assert transport.json_calls == 1

