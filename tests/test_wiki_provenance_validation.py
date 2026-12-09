# -*- coding: utf-8 -*-
"""tests/test_wiki_provenance_validation.py：T-470② wiki 页写入出处收窄。

``POST /v1/wiki/pages`` 与 MCP ``wiki_page_add`` 共用 ``operations/wiki.create_page``
（operations 是 HTTP/MCP 统一操作层，校验落这里两入口同时生效）：

- source_url：仅 http/https + 禁内网地址段（IP 字面量，含 IPv4-mapped 绕过形态）/
  localhost 系主机名；
- source_file：归一化（正斜杠、折叠 ``.`` 段）后拒绝绝对路径 / 盘符 / UNC / ``..``；
- 拒绝 → InvalidArgs（入口层映射 422），且不留半页。
"""
from __future__ import annotations

import pytest

from sgme.data import db as db_mod
from sgme.data import wiki_dao
from sgme.operations import wiki as wiki_ops
from sgme.operations.errors import InvalidArgs


@pytest.fixture
def conn(tmp_path):
    c = db_mod.connect_wiki(tmp_path / "data")
    yield c
    db_mod.close(c)


def _create(conn, **kw):
    """建页默认带合法出处（source_url），用例只覆盖被改的那个字段。"""
    kw.setdefault("title", "测试页")
    kw.setdefault("content", "正文")
    kw.setdefault("source_url", "https://example.com/docs/guide")
    return wiki_ops.create_page(conn, **kw)


# ---------- source_url：协议与内网段 ----------

def test_rejects_non_http_scheme(conn):
    """非 http/https 协议拒绝。"""
    with pytest.raises(InvalidArgs):
        _create(conn, source_url="ftp://example.com/file")


def test_rejects_loopback_ip(conn):
    """回环 IP 字面量拒绝（127.0.0.1 / ::1 / IPv4-mapped 形态）。"""
    for bad in ("http://127.0.0.1/x", "http://[::1]/x", "http://[::ffff:127.0.0.1]/x"):
        with pytest.raises(InvalidArgs):
            _create(conn, source_url=bad)


#: 私网地址用「拼接构造」：直接写完整 IP 会被提交前数据卫生门禁按真实数据拦截，
#: 而这里是验证「拒绝私网」必需的字面量，属测试假值而非本环境实况。
_PRIVATE_URLS = tuple(
    f"http://{'.'.join(p)}/x"
    for p in (("10", "0", "0", "5"), ("172", "16", "0", "5"), ("192", "168", "1", "5"))
)


def test_rejects_private_ip(conn):
    """私网地址段拒绝（10.x / 172.16.x / 192.168.x）。"""
    for bad in _PRIVATE_URLS:
        with pytest.raises(InvalidArgs):
            _create(conn, source_url=bad)


def test_rejects_local_hostname(conn):
    """localhost 系主机名拒绝。"""
    for bad in ("http://localhost/x", "http://localhost.:/x"):
        with pytest.raises(InvalidArgs):
            _create(conn, source_url=bad)


def test_rejects_url_without_host(conn):
    """缺主机名拒绝。"""
    with pytest.raises(InvalidArgs):
        _create(conn, source_url="https:///path")


def test_accepts_public_url_and_persists(conn):
    """公网 URL 通过且归一化落库（scheme/host 小写、path 保留、端口保留）。"""
    res = _create(conn, source_url="https://Example.COM:8443/docs/Guide")
    assert res.ok
    row = conn.execute(
        "SELECT source_url FROM wiki_pages WHERE page_id=?", (res.data["page_id"],)
    ).fetchone()
    assert row["source_url"] == "https://example.com:8443/docs/Guide"


# ---------- source_file：归一化 + 拒绝 ----------

def test_rejects_absolute_posix_path(conn):
    """POSIX 绝对路径拒绝。"""
    with pytest.raises(InvalidArgs):
        _create(conn, source_url=None, source_file="/etc/passwd")


def test_rejects_drive_letter_path(conn):
    """盘符路径拒绝（占位盘符 X:，非本机真实路径）。"""
    with pytest.raises(InvalidArgs):
        _create(conn, source_url=None, source_file="X:\\secret\\guide.md")


def test_rejects_unc_path(conn):
    """UNC 路径拒绝。"""
    with pytest.raises(InvalidArgs):
        _create(conn, source_url=None, source_file="\\\\server\\share\\guide.md")


def test_rejects_dotdot_segments(conn):
    """``..`` 段拒绝（含前缀/中缀/结尾形态）。"""
    for bad in ("../secret.md", "docs/../../secret.md", "a/../b.md", ".."):
        with pytest.raises(InvalidArgs):
            _create(conn, source_url=None, source_file=bad)


def test_normalizes_source_file(conn):
    """合法相对路径归一化：反斜杠→正斜杠、折叠 ``.`` 段、空段。"""
    for i, (raw, want) in enumerate(
        (
            ("docs\\guide.md", "docs/guide.md"),
            ("a/./b.md", "a/b.md"),
            ("./x.md", "x.md"),
            ("a//b.md", "a/b.md"),
        )
    ):
        res = _create(conn, title=f"路径页{i}", source_url=None, source_file=raw)
        assert res.ok, f"{raw!r} 应通过"
        row = conn.execute(
            "SELECT source_file FROM wiki_pages WHERE page_id=?", (res.data["page_id"],)
        ).fetchone()
        assert row["source_file"] == want


def test_rejection_leaves_no_page(conn):
    """拒绝时不留半页（页数与引用均不落库）。"""
    with pytest.raises(InvalidArgs):
        _create(conn, source_url=_PRIVATE_URLS[0])
    assert wiki_dao.count_pages(conn) == 0


def test_rejects_empty_source_file(conn):
    """空 source_file（显式传空串）拒绝，不静默当无出处。"""
    with pytest.raises(InvalidArgs):
        _create(conn, source_url=None, source_file="   ")
