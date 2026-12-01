"""tests/test_ingest_boundary.py：T-461 wiki ingest 出站与本地文件边界。

覆盖两条攻击面：
1. URL 出站（SSRF）：私网 / 回环 / link-local / 云元数据地址拒绝；DNS 解析后逐 IP 校验；
   重定向逐跳校验（含协议白名单与跳数上限）。
2. 本地文件导入：wiki.ingest_roots 根目录白名单 + resolve 前缀校验 + 拒符号链接。

约定：
- URL 用例全部 mock DNS 解析与 httpx.get，不实际联网。
- 路由用例复用 wiki 测试的 app 夹具形态，refinery.refine 用假实现。
"""

from __future__ import annotations

import importlib
import ipaddress
import os
import socket
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sgme.config import _merge_wiki_config
from sgme.data import db as db_mod
from sgme.refinery.ingest import (
    IngestError,
    ingest,
    ingest_file,
    validate_file_path,
    validate_url_target,
)
from sgme.server.app import create_app

# 包 __init__ 导出的同名 refine/ingest 函数会遮蔽子模块属性，必须经 sys.modules 取模块
ingest_mod = importlib.import_module("sgme.refinery.ingest")


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


class FakeResp:
    """最小 httpx.Response 替身（只含 ingest 用到的字段）。"""

    def __init__(self, status_code: int = 200, text: str = "<title>页</title><p>正文够长</p>", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


def _public_resolver(host, port):
    """字面量 IP 原样返回、域名固定解析到公网地址（测试不依赖真实 DNS）。"""
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        return [ipaddress.ip_address("93.184.216.34")]


# ---------------------------------------------------------------------------
# URL 出站：字面量地址拦截（无需 DNS）
# ---------------------------------------------------------------------------


class TestUrlLiteralBlocking:
    """URL 主机为字面量 IP 时直接拒绝，不发起任何请求。"""

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:9910/v1/health",       # 回环
            "http://127.1.2.3/",                      # 127/8 其他地址
            "http://10.0.0.5/page",                   # 私网 A
            "http://172.16.3.4/page",                 # 私网 B
            "http://10.1.1.10/page",                   # 私网 C
            "http://169.254.169.254/latest/meta-data/",  # 云元数据（link-local）
            "http://100.100.100.200/latest/meta-data/",  # 阿里云元数据（shared 段）
            "http://0.0.0.0/",                        # unspecified
            "http://[::1]/",                          # IPv6 回环
            "http://[fd00::1]/",                      # IPv6 ULA
            "http://[fe80::1]/",                      # IPv6 link-local
        ],
    )
    def test_reject_non_global_literal(self, url, monkeypatch):
        def boom(*a, **kw):  # 若真的发请求，测试应立刻失败
            raise AssertionError(f"不应发起请求: {url}")

        monkeypatch.setattr(ingest_mod.httpx, "get", boom)
        with pytest.raises(IngestError):
            ingest(url)
        with pytest.raises(IngestError):
            validate_url_target(url)

    def test_allow_public_literal(self, monkeypatch):
        """公网字面量地址放行（请求仍 mock）。"""
        monkeypatch.setattr(ingest_mod.httpx, "get", lambda url, **kw: FakeResp())
        text, meta = ingest("http://93.184.216.34/page")
        assert meta["source_type"] == "url"
        assert "正文够长" in text


# ---------------------------------------------------------------------------
# URL 出站：DNS 解析后校验 / 重定向逐跳校验
# ---------------------------------------------------------------------------


class TestUrlDnsAndRedirect:
    """域名解析结果与重定向目标都必须通过同一套私网拦截。"""

    def test_reject_hostname_resolving_private(self, monkeypatch):
        monkeypatch.setattr(
            ingest_mod, "_resolve_host_ips",
            lambda host, port: [ipaddress.ip_address("10.1.1.10")],
        )
        with pytest.raises(IngestError, match="禁止"):
            ingest("https://evil.example.com/page")

    def test_reject_when_any_resolved_ip_is_private(self, monkeypatch):
        """多 A 记录中任一为私网即拒绝（防轮询绕过）。"""
        monkeypatch.setattr(
            ingest_mod, "_resolve_host_ips",
            lambda host, port: [
                ipaddress.ip_address("93.184.216.34"),
                ipaddress.ip_address("10.0.0.9"),
            ],
        )
        with pytest.raises(IngestError, match="禁止"):
            ingest("https://mixed.example.com/page")

    def test_reject_unresolvable_host(self, monkeypatch):
        def fail(*a, **kw):
            raise socket.gaierror("name or service not known")

        monkeypatch.setattr(ingest_mod.socket, "getaddrinfo", fail)
        with pytest.raises(IngestError, match="解析"):
            ingest("https://nonexistent.example.com/page")

    def test_public_hostname_ok(self, monkeypatch):
        monkeypatch.setattr(ingest_mod, "_resolve_host_ips", _public_resolver)
        monkeypatch.setattr(ingest_mod.httpx, "get", lambda url, **kw: FakeResp())
        text, meta = ingest("https://example.com/page")
        assert meta["source_url"] == "https://example.com/page"
        assert "正文够长" in text

    def test_redirect_to_private_rejected_before_follow(self, monkeypatch):
        """302 → 私网：必须在发起第二跳前拦截（calls 恒为 1）。"""
        monkeypatch.setattr(ingest_mod, "_resolve_host_ips", _public_resolver)
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return FakeResp(status_code=302, headers={"location": "http://127.0.0.1:9910/v1/health"})

        monkeypatch.setattr(ingest_mod.httpx, "get", fake_get)
        with pytest.raises(IngestError, match="禁止"):
            ingest("https://example.com/redirect")
        assert calls == ["https://example.com/redirect"]

    def test_redirect_to_file_scheme_rejected(self, monkeypatch):
        monkeypatch.setattr(ingest_mod, "_resolve_host_ips", _public_resolver)
        monkeypatch.setattr(
            ingest_mod.httpx, "get",
            lambda url, **kw: FakeResp(status_code=302, headers={"location": "file:///etc/passwd"}),
        )
        with pytest.raises(IngestError, match="协议"):
            ingest("https://example.com/redirect")

    def test_redirect_without_location_rejected(self, monkeypatch):
        monkeypatch.setattr(ingest_mod, "_resolve_host_ips", _public_resolver)
        monkeypatch.setattr(ingest_mod.httpx, "get", lambda url, **kw: FakeResp(status_code=301))
        with pytest.raises(IngestError, match="Location"):
            ingest("https://example.com/redirect")

    def test_redirect_hop_limit(self, monkeypatch):
        """无限重定向到公网地址 → 跳数上限拦截，不发无限请求。"""
        monkeypatch.setattr(ingest_mod, "_resolve_host_ips", _public_resolver)
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return FakeResp(status_code=302, headers={"location": "https://example.com/next"})

        monkeypatch.setattr(ingest_mod.httpx, "get", fake_get)
        with pytest.raises(IngestError, match="重定向"):
            ingest("https://example.com/loop")
        assert len(calls) <= 6  # 初始请求 + 最多 5 跳

    def test_redirect_public_followed_and_final_used(self, monkeypatch):
        """公网 → 公网重定向正常跟随，metadata.source_url 保持用户原始 URL。"""
        monkeypatch.setattr(ingest_mod, "_resolve_host_ips", _public_resolver)
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            assert kwargs.get("follow_redirects") is False  # 逐跳手动跟随
            assert kwargs.get("trust_env") is False
            if url == "https://example.com/start":
                return FakeResp(status_code=302, headers={"location": "/final"})
            return FakeResp(status_code=200, text="<title>终页</title><p>最终正文内容</p>")

        monkeypatch.setattr(ingest_mod.httpx, "get", fake_get)
        text, meta = ingest("https://example.com/start")
        assert calls == ["https://example.com/start", "https://example.com/final"]
        assert meta["source_url"] == "https://example.com/start"
        assert "最终正文内容" in text


# ---------------------------------------------------------------------------
# 本地文件：ingest_roots 白名单 / 前缀校验 / 符号链接
# ---------------------------------------------------------------------------


class TestFileRoots:
    """本地文件导入必须落在配置的根目录内；空根目录 = 拒绝。"""

    def _md(self, p: Path, content: str = "正文内容") -> Path:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def test_no_roots_denies_file_import(self, tmp_path):
        p = self._md(tmp_path / "note.md")
        with pytest.raises(IngestError, match="ingest_roots"):
            ingest_file(str(p), allowed_roots=[])
        with pytest.raises(IngestError, match="ingest_roots"):
            ingest(str(p), ingest_roots=[])

    def test_outside_root_denied(self, tmp_path):
        root = tmp_path / "allowed"
        root.mkdir()
        p = self._md(tmp_path / "outside" / "note.md")
        with pytest.raises(IngestError, match="根目录"):
            ingest_file(str(p), allowed_roots=[str(root)])

    def test_inside_root_ok(self, tmp_path):
        root = tmp_path / "allowed"
        p = self._md(root / "sub" / "note.md")
        text, meta = ingest_file(str(p), allowed_roots=[str(root)])
        assert text == "正文内容"
        assert meta["source_type"] == "file"

    def test_prefix_confusion_denied(self, tmp_path):
        """allowed_evil 不能被 allowed 的字符串前缀放行。"""
        root = tmp_path / "allowed"
        root.mkdir()
        p = self._md(tmp_path / "allowed_evil" / "note.md")
        with pytest.raises(IngestError, match="根目录"):
            ingest_file(str(p), allowed_roots=[str(root)])

    def test_parent_traversal_denied(self, tmp_path):
        """root/../outside.md 经 resolve 后落在根目录外 → 拒绝。"""
        root = tmp_path / "allowed"
        root.mkdir()
        p = self._md(tmp_path / "outside.md")
        sneaky = root / ".." / p.name
        with pytest.raises(IngestError, match="根目录"):
            ingest_file(str(sneaky), allowed_roots=[str(root)])

    def test_symlink_denied(self, tmp_path):
        root = tmp_path / "allowed"
        root.mkdir()
        outside = self._md(tmp_path / "secret.md", "机密")
        link = root / "link.md"
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            pytest.skip("当前环境不允许创建符号链接")
        with pytest.raises(IngestError, match="符号链接"):
            ingest_file(str(link), allowed_roots=[str(root)])

    def test_no_roots_argument_keeps_legacy_behavior(self, tmp_path):
        """库内部调用（allowed_roots=None）保持旧行为；安全边界只加在配置入口。"""
        p = self._md(tmp_path / "note.md")
        text, meta = ingest_file(str(p))
        assert text == "正文内容"
        assert meta["source_type"] == "file"

    def test_validate_file_path_returns_resolved_path(self, tmp_path):
        root = tmp_path / "allowed"
        p = self._md(root / "note.md")
        resolved = validate_file_path(str(p), [str(root)])
        assert resolved == p.resolve()


# ---------------------------------------------------------------------------
# 配置合并：wiki.ingest_roots 默认空（= 拒任意路径）
# ---------------------------------------------------------------------------


class TestWikiConfig:
    def test_default_is_empty_list(self):
        cfg = _merge_wiki_config(None)
        assert cfg["enabled"] is True
        assert cfg["ingest_roots"] == []

    def test_merge_roots_filters_blank(self, tmp_path):
        cfg = _merge_wiki_config({"enabled": False, "ingest_roots": [str(tmp_path), "  ", 123, None]})
        assert cfg["enabled"] is False
        assert cfg["ingest_roots"] == [str(tmp_path)]

    def test_invalid_roots_type_falls_back_empty(self):
        cfg = _merge_wiki_config({"ingest_roots": "not-a-list"})
        assert cfg["ingest_roots"] == []

    def test_load_sgme_config_reads_ingest_roots(self, tmp_path):
        """真实配置加载链路：sgme.yaml 的 wiki.ingest_roots 能到达 cfg。"""
        from sgme.config import load_sgme_config

        cfg_path = tmp_path / "sgme.yaml"
        cfg_path.write_text(
            "wiki:\n  enabled: true\n  ingest_roots:\n    - /data/inbox\n",
            encoding="utf-8",
        )
        cfg = load_sgme_config(cfg_path)
        assert cfg["wiki"]["ingest_roots"] == ["/data/inbox"]


# ---------------------------------------------------------------------------
# 路由入口：非法来源同步 400，不创建任务
# ---------------------------------------------------------------------------


@pytest.fixture
def boundary_app(tmp_path):
    root = tmp_path / "ingest_root"
    root.mkdir()
    mem = db_mod.connect_memory(tmp_path / "data")
    session = db_mod.connect_session(tmp_path / "data")
    wiki = db_mod.connect_wiki(tmp_path / "data")
    cfg = {
        "paths": {"data_dir": str(tmp_path / "data")},
        "dimensions": {},
        "aliases": {},
        "wiki": {"enabled": True, "ingest_roots": [str(root)]},
    }
    application = create_app(
        cfg=cfg, mem_conn=mem, session_conn=session, wiki_conn=wiki,
        admin_key="test-admin", agent_key="test-agent",
        bearer_token="", agent_store_path=tmp_path / "agent_keys.json",
    )
    application.state.t461_root = root
    yield application
    db_mod.close(mem)
    db_mod.close(session)
    db_mod.close(wiki)


@pytest.fixture
def boundary_client(boundary_app):
    return TestClient(boundary_app)


AGENT = {"X-API-Key": "test-agent"}


class TestWikiRouteBoundary:
    def test_route_rejects_file_outside_root(self, boundary_client, tmp_path):
        outside = tmp_path / "outside.md"
        outside.write_text("不该被读到", encoding="utf-8")
        r = boundary_client.post(
            "/v1/wiki/ingest",
            json={"source_type": "file", "path": str(outside)},
            headers=AGENT,
        )
        assert r.status_code == 400
        assert "根目录" in r.json()["error"]["message"] or "根目录" in str(r.json())

    def test_route_rejects_private_url(self, boundary_client):
        r = boundary_client.post(
            "/v1/wiki/ingest",
            json={"source_type": "url", "url": "http://127.0.0.1:9910/v1/health"},
            headers=AGENT,
        )
        assert r.status_code == 400

    def test_route_accepts_file_inside_root(self, boundary_client, monkeypatch):
        import importlib

        refinery_mod = importlib.import_module("sgme.refinery")
        root = boundary_client.app.state.t461_root
        inside = root / "note.md"
        inside.write_text("# 标题\n\n正文", encoding="utf-8")
        seen = {}

        class FakeResult:
            ok = True
            error = None
            source_type = "file"
            title = "边界页"
            content = "# 边界内容"
            category = "tech"
            tags = ["安全"]
            ingested_at = "2026-08-08T00:00:00Z"

        def fake_refine(source, *a, **kw):
            seen["source"] = source
            seen["roots"] = kw.get("ingest_roots")
            return FakeResult()

        monkeypatch.setattr(refinery_mod, "refine", fake_refine)
        r = boundary_client.post(
            "/v1/wiki/ingest",
            json={"source_type": "file", "path": str(inside)},
            headers=AGENT,
        )
        assert r.status_code == 200
        task_id = r.json()["task_id"]
        st = {}
        for _ in range(50):
            st = boundary_client.get(f"/v1/wiki/ingest/{task_id}", headers=AGENT).json()
            if st["status"] != "queued":
                break
            time.sleep(0.05)
        assert st["status"] == "done"
        assert seen["roots"] == [str(root)]


# ---------------------------------------------------------------------------
# T-464：ingest 来源标识落盘脱敏（URL 去 userinfo/query；本地路径只留 basename）
# ---------------------------------------------------------------------------


class _RedactFakeResult:
    """最小 refinery 结果替身（T-464 用例只关心来源字段）。"""

    ok = True
    error = None
    source_type = "url"
    title = "来源页"
    content = "# 来源内容"
    category = "tech"
    tags = ["来源"]
    ingested_at = "2026-12-02T00:00:00Z"


def _wait_done(client, task_id):
    st = {}
    for _ in range(50):
        st = client.get(f"/v1/wiki/ingest/{task_id}", headers=AGENT).json()
        if st["status"] != "queued":
            break
        time.sleep(0.05)
    return st


def test_sanitize_source_url_strips_userinfo_query_fragment():
    """T-464：URL 只留 scheme://host[:port]/path。"""
    from sgme.sanitize import sanitize_source_url

    assert sanitize_source_url(
        "https://user:pass@example.com:8443/a/b?token=abcdefghijklmnopqrstuvwx#frag"
    ) == "https://example.com:8443/a/b"
    assert sanitize_source_url("http://example.com") == "http://example.com/"
    assert sanitize_source_url("not a url") == "<invalid-url>"
    assert sanitize_source_url("") == ""


def test_sanitize_source_path_keeps_basename_only():
    """T-464：本地路径只留文件名（目录名常含用户名/项目代号）。"""
    from sgme.sanitize import sanitize_source_path

    assert sanitize_source_path("C:/Users/<用户名>/项目/报告.md") == "报告.md"
    assert sanitize_source_path("C:\\Users\\<用户名>\\报告.md") == "报告.md"
    assert sanitize_source_path("/data/inbox/sub/a.txt") == "a.txt"
    assert sanitize_source_path("") == ""


def test_route_stores_redacted_url(boundary_client, monkeypatch):
    """T-464：URL 入库前去 userinfo/query——任务 source_ref 与 wiki 页 source_url 同口径。"""
    import importlib

    refinery_mod = importlib.import_module("sgme.refinery")
    monkeypatch.setattr(ingest_mod, "validate_url_target", lambda url: None)
    monkeypatch.setattr(refinery_mod, "refine", lambda source, *a, **kw: _RedactFakeResult())

    url = (
        "https://user:pass@example.com:8443/report"
        "?token=abcdefghijklmnopqrstuvwx&email=user@example.com#frag"
    )
    r = boundary_client.post(
        "/v1/wiki/ingest", json={"source_type": "url", "url": url}, headers=AGENT
    )
    assert r.status_code == 200
    task_id = r.json()["task_id"]
    st = _wait_done(boundary_client, task_id)
    assert st["status"] == "done"

    wiki_conn = boundary_client.app.state.wiki_conn
    ref = wiki_conn.execute(
        "SELECT source_ref FROM ingest_tasks WHERE task_id=?", (task_id,)
    ).fetchone()[0]
    assert ref == "https://example.com:8443/report"
    src_url = wiki_conn.execute(
        "SELECT source_url FROM wiki_pages WHERE page_id=?", (st["page_id"],)
    ).fetchone()[0]
    assert src_url == "https://example.com:8443/report"
    assert "abcdefghijklmnopqrstuvwx" not in str(ref) + str(src_url)


def test_route_stores_basename_for_file_source(boundary_client, monkeypatch):
    """T-464：本地文件来源只存 basename，绝对路径不落 ingest_tasks / wiki_pages。"""
    import importlib

    refinery_mod = importlib.import_module("sgme.refinery")
    root = boundary_client.app.state.t461_root
    sub = root / "sub"
    sub.mkdir()
    inside = sub / "note.md"
    inside.write_text("# 标题\n\n正文", encoding="utf-8")
    monkeypatch.setattr(refinery_mod, "refine", lambda source, *a, **kw: _RedactFakeResult())

    r = boundary_client.post(
        "/v1/wiki/ingest",
        json={"source_type": "file", "path": str(inside)},
        headers=AGENT,
    )
    assert r.status_code == 200
    task_id = r.json()["task_id"]
    st = _wait_done(boundary_client, task_id)
    assert st["status"] == "done"

    wiki_conn = boundary_client.app.state.wiki_conn
    ref = wiki_conn.execute(
        "SELECT source_ref FROM ingest_tasks WHERE task_id=?", (task_id,)
    ).fetchone()[0]
    assert ref == "note.md"
    src_file = wiki_conn.execute(
        "SELECT source_file FROM wiki_pages WHERE page_id=?", (st["page_id"],)
    ).fetchone()[0]
    assert src_file == "note.md"
    assert str(root) not in str(ref) + str(src_file)
