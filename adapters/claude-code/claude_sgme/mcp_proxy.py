"""MCP stdio 代理：把 Claude Code 的 stdio MCP 流量动态转发到远端 SGME MCP。

不维护静态工具清单——SGME 新增工具无需改适配器。stdio 固定 UTF-8，
避免 Windows 默认 GBK 编码工具描述时崩溃。
"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from . import __version__, skill_cache
from .config import Settings
from .http_client import HttpClient, SgmeHttpError
from .mcp_client import McpClient

#: skill_materialize 本地化后的工具描述后缀（tools/list 动态追加，不改静态清单）
_LOCAL_MATERIALIZE_NOTE = (
    "本适配器代理先走本地两级缓存（目录版本短路 + package_sha256 比对），"
    "命中零下载；落盘在调用方本机 dest_dir/<name>/，旧服务端回退远端物化。"
)


class _SkillCacheTransport:
    """把适配器 HTTP 客户端适配成 ``skill_cache.SkillCache`` 的 transport。"""

    def __init__(self, http: Any) -> None:
        self.http = http

    def get_json(self, path: str) -> Any:
        try:
            return self.http.get(path)
        except SgmeHttpError as exc:
            raise skill_cache.HTTPStatusError(exc.status_code, str(exc)) from exc
        except Exception as exc:  # 网络/解析异常统一按缓存不可用处理
            raise skill_cache.SkillCacheError(str(exc)) from exc

    def get_bytes(self, path: str) -> tuple[bytes, dict[str, str]]:
        try:
            return self.http.get_bytes(path)
        except SgmeHttpError as exc:
            raise skill_cache.HTTPStatusError(exc.status_code, str(exc)) from exc
        except Exception as exc:
            raise skill_cache.SkillCacheError(str(exc)) from exc


class LocalSkillMaterializer:
    """claude-code 代理进程内的技能落盘（D-60 / T-406b）。

    ``materialize`` 返回 MCP CallToolResult 形状的字典；缓存层不可用或旧服务端
    （404/405）返回 ``None``，由代理回退远端 ``tools/call`` 的原语义。
    """

    def __init__(self, transport: Any) -> None:
        self.transport = transport
        # 同一进程同一 dest_dir 复用一个 SkillCache：目录版本只在会话内拉一次
        self._caches: dict[str, Any] = {}

    def _cache(self, dest_dir: str) -> Any:
        cache = self._caches.get(dest_dir)
        if cache is None:
            cache = skill_cache.SkillCache(self.transport, state_dir=dest_dir)
            self._caches[dest_dir] = cache
        return cache

    def materialize(self, name: str, dest_dir: str) -> dict[str, Any] | None:
        cache = self._cache(dest_dir)
        try:
            path = cache.ensure_skill(name, dest_dir)
        except skill_cache.HTTPStatusError as exc:
            if exc.status in (404, 405):  # 旧服务端未部署包/清单端点 → 回退透传
                return None
            raise
        except skill_cache.SkillCacheError:
            # 缓存是优化不是正确性依赖（D-59 降级纪律）：网络/校验失败回退透传
            return None
        manifest = cache.last_manifest or {}
        digest = str(manifest.get("content_hash") or "")
        suffix = "（缓存命中，零下载）" if cache.last_hit else ""
        text = f"[skill_materialize 已落盘（本地）：{path}\nsha256={digest}{suffix}]"
        return {"content": [{"type": "text", "text": text}], "isError": False}


def _annotate_tools(result: Any) -> Any:
    """tools/list 结果里给 skill_materialize 追加本地缓存说明（不改远端返回对象）。"""
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        return result
    tools: list[Any] = []
    for tool in result["tools"]:
        if isinstance(tool, dict) and tool.get("name") == "skill_materialize":
            tool = dict(tool)
            desc = str(tool.get("description") or "").strip()
            tool["description"] = f"{desc}（{_LOCAL_MATERIALIZE_NOTE}）" if desc else _LOCAL_MATERIALIZE_NOTE
        tools.append(tool)
    out = dict(result)
    out["tools"] = tools
    return out


def _try_local_materialize(materializer: LocalSkillMaterializer, arguments: Any) -> dict[str, Any] | None:
    if not isinstance(arguments, dict):
        return None
    name = arguments.get("name")
    dest_dir = arguments.get("dest_dir")
    if not isinstance(name, str) or not name.strip():
        return None
    if not isinstance(dest_dir, str) or not dest_dir.strip():
        return None
    return materializer.materialize(name, dest_dir)


def _configure_utf8(stream: TextIO) -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8")


def _response(request_id: Any, *, result: Any = None, error: dict[str, Any] | None = None) -> str:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _handle(
    request: dict[str, Any],
    remote: Any,
    materializer: LocalSkillMaterializer | None = None,
) -> str | None:
    method = request.get("method")
    request_id = request.get("id")
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        remote.initialize()
        return _response(
            request_id,
            result={
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "claude-sgme", "version": __version__},
                "instructions": (
                    "SGME tools are forwarded through the Claude Code SGME adapter "
                    "(agent_id=claude-code)."
                ),
            },
        )
    if method == "notifications/cancelled":
        return None
    if method == "ping":
        return _response(request_id, result={})
    if method == "tools/list":
        result = remote.list_tools()
        if materializer is not None:
            result = _annotate_tools(result)
        return _response(request_id, result=result)
    if method == "tools/call":
        params = request.get("params") or {}
        tool_name = params["name"]
        arguments = params.get("arguments") or {}
        if tool_name == "skill_materialize" and materializer is not None:
            local = _try_local_materialize(materializer, arguments)
            if local is not None:
                return _response(request_id, result=local)
        return _response(request_id, result=remote.call_tool(tool_name, arguments))
    return _response(request_id, error={"code": -32601, "message": f"method not found: {method}"})


def serve(
    stdin: TextIO = sys.stdin,
    stdout: TextIO = sys.stdout,
    remote: Any | None = None,
    materializer: LocalSkillMaterializer | None = None,
) -> None:
    _configure_utf8(stdin)
    _configure_utf8(stdout)
    settings = Settings.from_env()
    # 缺 key 时也先启动，让具体工具调用返回清晰错误（而不是服务器直接死掉）
    client = remote or McpClient(settings.mcp_url, settings.api_key)
    http_client: HttpClient | None = None
    local_materializer = materializer
    if local_materializer is None and remote is None and settings.api_key:
        http_client = HttpClient(settings.base_url, settings.api_key)
        local_materializer = LocalSkillMaterializer(_SkillCacheTransport(http_client))
    try:
        for line in stdin:
            if not line.strip():
                continue
            request = json.loads(line)
            try:
                rendered = _handle(request, client, local_materializer)
            # MCP 边界必须把任意后端异常转成 JSON-RPC error
            except Exception as exc:  # noqa: BLE001
                rendered = _response(
                    request.get("id"),
                    error={"code": -32000, "message": str(exc)[:500]},
                )
            if rendered is not None:
                stdout.write(rendered + "\n")
                stdout.flush()
    finally:
        if remote is None:
            client.close()
        if http_client is not None:
            http_client.close()


def main() -> int:
    serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
