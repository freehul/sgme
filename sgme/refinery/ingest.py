"""refinery/ingest.py：输入处理。

- ingest(source) → (text, metadata)：统一入口，自动识别输入类型
  - 纯文本 → 直接透传
  - 本地文件（md/txt）→ 读取为纯文本
  - URL（http/https）→ httpx GET 拉取 HTML 转 markdown
- pdf/docx/图片/视频：预留接口，后续版本实现（raise NotImplementedError 标注）
- 失败统一抛 IngestError

安全边界（T-461）：
- URL 出站只允许公网目标：DNS 解析后逐个 IP 拒绝私网/回环/link-local/云元数据等
  非公网地址；重定向不交给 httpx 自动跟随，逐跳复用同一套校验。
- 本地文件导入由调用方注入 ``allowed_roots``（wiki.ingest_roots）：空列表 = 拒绝，
  非空时 resolve 后做目录前缀校验，并拒绝路径中的符号链接。
"""

from __future__ import annotations

import html
import re
import socket
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

# 支持的本地文本文件扩展名（pdf/docx 后续版本支持）
_TEXT_EXTS = {".md", ".markdown", ".txt"}
# 已知但暂不支持的输入类型（预留接口，标注后续）
_UNSUPPORTED_EXTS = {
    ".pdf": "PDF 解析后续版本支持",
    ".docx": "DOCX 解析后续版本支持",
    ".doc": "DOC 解析后续版本支持",
    ".png": "图片理解后续版本支持（视觉模型描述）",
    ".jpg": "图片理解后续版本支持（视觉模型描述）",
    ".jpeg": "图片理解后续版本支持（视觉模型描述）",
    ".webp": "图片理解后续版本支持（视觉模型描述）",
    ".gif": "图片理解后续版本支持（视觉模型描述）",
    ".mp4": "视频转写后续版本支持",
    ".mkv": "视频转写后续版本支持",
    ".mp3": "音频转写后续版本支持",
    ".wav": "音频转写后续版本支持",
}


class IngestError(Exception):
    """输入处理失败（文件不存在 / 网络错误 / HTTP 非 2xx / 安全边界拒绝等）。"""


# 重定向处理（T-461）：不交给 httpx 自动跟随——每一跳都先过同一套公网校验。
_REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5
_UA = {"User-Agent": "SGME-Refinery/0.7"}


def _normalize_ip(ip: IPv4Address | IPv6Address) -> IPv4Address | IPv6Address:
    """IPv4-mapped IPv6（::ffff:127.0.0.1）归一化为纯 IPv4，避免绕过私网判定。"""
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_blocked_ip(ip: IPv4Address | IPv6Address) -> bool:
    """非公网地址一律拒绝（私网 / 回环 / link-local / 云元数据 / 保留 / 组播 / 未指定）。

    100.64.0.0/10（含阿里云元数据 100.100.100.200）在 Python 中 ``is_private`` 为
    False，但 ``is_global`` 为 False——因此以 ``is_global`` 为主判据，再显式补
    组播 / 保留 / 未指定。
    """
    ip = _normalize_ip(ip)
    return not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified


def _resolve_host_ips(host: str, port: int) -> list[IPv4Address | IPv6Address]:
    """解析主机名为 IP 列表（字面量 IP 直接返回，不走 DNS）。

    Raises:
        IngestError: 域名解析失败或无可用地址（安全侧失败：宁可误拒不可漏放）。
    """
    try:
        return [ip_address(host)]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:  # gaierror 是 OSError 子类
        raise IngestError(f"域名解析失败: {host} ({e})") from e
    ips: list[IPv4Address | IPv6Address] = []
    seen: set[str] = set()
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]  # 去 IPv6 scope id
        try:
            ip = ip_address(addr)
        except ValueError:
            continue
        key = str(_normalize_ip(ip))
        if key not in seen:
            seen.add(key)
            ips.append(ip)
    if not ips:
        raise IngestError(f"域名解析无可用地址: {host}")
    return ips


def validate_url_target(url: str) -> None:
    """校验 URL 出站目标：仅 http/https，且解析出的所有 IP 必须是公网地址。

    Raises:
        IngestError: 协议非法 / 缺主机名 / 解析失败 / 命中非公网地址。
    """
    try:
        parts = urlsplit(url)
        scheme = (parts.scheme or "").lower()
        host = parts.hostname
        port = parts.port
    except ValueError as e:
        raise IngestError(f"URL 格式非法: {url} ({e})") from e
    if scheme not in ("http", "https"):
        raise IngestError(f"仅允许 http/https 协议: {url}")
    if not host:
        raise IngestError(f"URL 缺少主机名: {url}")
    if port is None:
        port = 443 if scheme == "https" else 80
    ips = _resolve_host_ips(host, port)
    blocked = [str(_normalize_ip(ip)) for ip in ips if _is_blocked_ip(ip)]
    if blocked:
        raise IngestError(f"禁止访问非公网地址: {host} → {', '.join(blocked)}")


def _path_has_symlink(path: Path) -> bool:
    """路径（含任一上级目录）是否为符号链接 / Windows junction。"""
    current = Path(path.anchor) if path.anchor else Path()
    parts = path.parts[1:] if path.anchor else path.parts
    for part in parts:
        current = current / part
        try:
            if current.is_symlink():
                return True
            if hasattr(current, "is_junction") and current.is_junction():
                return True
        except OSError:
            continue
    return False


def validate_file_path(path: str, allowed_roots: list[str] | None) -> Path:
    """校验本地文件是否落在 ``allowed_roots`` 白名单内，返回 resolve 后的路径。

    - ``allowed_roots`` 为空/None → 拒绝（配置入口的默认语义：不配置即不允许导入）。
    - 先拒符号链接（含上级目录的 symlink/junction），再 resolve 做目录前缀校验，
      防止 ``root/../../etc/passwd`` 与 ``allowed_evil`` 这类前缀/穿越绕过。

    Raises:
        IngestError: 白名单为空 / 命中符号链接 / 文件不在任何根目录内。
    """
    if not allowed_roots:
        raise IngestError("未配置 wiki.ingest_roots，禁止导入本地文件")
    raw = Path(path).expanduser()
    if _path_has_symlink(raw.absolute()):
        raise IngestError(f"拒绝符号链接路径: {raw}")
    resolved = raw.resolve()
    for root in allowed_roots:
        try:
            root_resolved = Path(root).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if resolved == root_resolved or root_resolved in resolved.parents:
            return resolved
    raise IngestError(f"文件不在允许的导入根目录内: {raw}")


def _is_url(source: str) -> bool:
    """粗略判断输入是否为 URL（http/https 前缀）。"""
    return source.startswith(("http://", "https://"))


def _is_file_path(source: str) -> bool:
    """判断输入是否像本地文件路径。

    存在即视为文件；不存在但带已知文本/预留扩展名（.md/.txt/.pdf/...）也视为
    文件意图 → 交由 ingest_file 抛 IngestError（文件不存在）。
    """
    if Path(source).is_file():
        return True
    ext = Path(source).suffix.lower()
    return ext in _TEXT_EXTS or ext in _UNSUPPORTED_EXTS


def ingest(source: str, ingest_roots: list[str] | None = None) -> tuple[str, dict]:
    """输入处理统一入口：文本透传 / 本地文件 / URL。

    Args:
        source: 纯文本、本地文件路径或 URL。
        ingest_roots: 本地文件导入根目录白名单（T-461）。None = 不限制（库内部
            调用保持旧行为）；列表（含空列表）= 按白名单校验，空列表拒绝导入。
            URL / 纯文本来源不受影响。

    Returns:
        (text, metadata)：text 为纯文本内容；metadata 含
        source_type（text/file/url）、title、source_file、source_url。

    Raises:
        IngestError: 文件不存在 / URL 拉取失败 / 安全边界拒绝。
        NotImplementedError: pdf/docx/图片/视频等暂不支持的输入。
    """
    if _is_url(source):
        return ingest_url(source)
    if _is_file_path(source):
        return ingest_file(source, allowed_roots=ingest_roots)
    # 其余一律按纯文本透传
    return source, {
        "source_type": "text",
        "title": None,
        "source_file": None,
        "source_url": None,
    }


def ingest_file(path: str, allowed_roots: list[str] | None = None) -> tuple[str, dict]:
    """读取本地文本文件（md/txt）。

    allowed_roots 非 None 时先过白名单/符号链接校验（T-461）；None 保持旧行为，
    仅供不受 HTTP 入口控制的内部调用。

    pdf/docx 及图片、视频扩展名 → NotImplementedError 标注后续支持。
    """
    p = Path(path)
    if allowed_roots is not None:
        p = validate_file_path(str(p), allowed_roots)
    ext = p.suffix.lower()
    if ext in _UNSUPPORTED_EXTS:
        raise NotImplementedError(_UNSUPPORTED_EXTS[ext])
    if ext not in _TEXT_EXTS:
        raise IngestError(f"不支持的文件类型: {ext or '(无扩展名)'}（仅支持 {'/'.join(sorted(_TEXT_EXTS))}）")
    if not p.is_file():
        raise IngestError(f"文件不存在: {p}")
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise IngestError(f"文件编码不是 UTF-8，无法读取: {p}") from e
    metadata = {
        "source_type": "file",
        "title": p.stem,
        "source_file": str(p),
        "source_url": None,
    }
    return text, metadata


def ingest_url(url: str, timeout_s: float = 20.0) -> tuple[str, dict]:
    """拉取 URL 内容并转为 markdown 文本。

    - trust_env=False：防 Clash 等系统代理劫持（项目铁律）
    - SSRF 边界（T-461）：每一跳（初始 + 重定向目标）先过 validate_url_target，
      命中私网/回环/link-local/云元数据等非公网地址即拒绝；重定向手动逐跳跟随，
      最多 5 跳。
    - HTTP 非 2xx 或网络异常 → IngestError
    """
    current = url
    resp: httpx.Response | None = None
    for _hop in range(_MAX_REDIRECTS + 1):
        validate_url_target(current)
        try:
            resp = httpx.get(
                current,
                timeout=timeout_s,
                follow_redirects=False,
                trust_env=False,
                headers=_UA,
            )
        except httpx.HTTPError as e:
            raise IngestError(f"URL 拉取失败: {current} ({e})") from e
        if resp.status_code not in _REDIRECT_STATUS:
            break
        location = (getattr(resp, "headers", None) or {}).get("location")
        if not location:
            raise IngestError(f"重定向缺少 Location 头: {current}")
        current = urljoin(current, location)
    else:
        raise IngestError(f"重定向次数超过上限 {_MAX_REDIRECTS}: {url}")

    if resp is None:  # pragma: no cover - 循环结构保证至少请求一次
        raise IngestError(f"URL 拉取失败: {url}")
    if resp.status_code != 200:
        raise IngestError(f"URL 返回 HTTP {resp.status_code}: {current}")

    markdown, title = _html_to_markdown(resp.text)
    if not markdown.strip():
        raise IngestError(f"URL 内容为空: {url}")
    metadata = {
        "source_type": "url",
        "title": title or _url_title(url),
        "source_file": None,
        "source_url": url,
    }
    return markdown, metadata


def _url_title(url: str) -> str:
    """URL 无 <title> 时，用域名兜底作为标题。"""
    m = re.match(r"https?://([^/]+)", url)
    return m.group(1) if m else url


# ---------- HTML → Markdown 轻量转换（正则实现，不引入额外依赖） ----------

def _clean(fragment: str) -> str:
    """去掉片段内残留标签并反转义实体。"""
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return html.unescape(fragment).strip()


def _html_to_markdown(raw_html: str) -> tuple[str, str | None]:
    """极简 HTML → Markdown 转换，返回 (markdown, title)。

    覆盖常见博客/文档页结构；复杂页面后续可换 Firecrawl/web_extract。
    """
    title: str | None = None
    m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, flags=re.S | re.I)
    if m:
        title = _clean(m.group(1))

    text = raw_html
    # 剔除 script/style 等非可见内容
    text = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", "", text, flags=re.S | re.I)
    # 标题 → # 前缀
    for level in range(6, 0, -1):
        text = re.sub(
            rf"<h{level}[^>]*>(.*?)</h{level}>",
            lambda m: f"\n{'#' * level} {_clean(m.group(1))}\n",
            text,
            flags=re.S | re.I,
        )
    # 链接 → [文本](href)
    text = re.sub(
        r"<a[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
        lambda m: f"[{_clean(m.group(2))}]({m.group(1)})",
        text,
        flags=re.S | re.I,
    )
    # 列表项 → "- "（须在块级标签替换之前处理，否则 <li> 已被吃掉）
    text = re.sub(r"<li[^>]*>", "\n- ", text, flags=re.I)
    # 块级标签 → 换行
    text = re.sub(r"<(p|div|br|tr|blockquote|pre)[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|li|tr|h[1-6]|blockquote|pre|table)>", "\n", text, flags=re.I)
    # 残留标签剥除 + 实体反转义
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    # 压缩连续空行
    lines = [ln.rstrip() for ln in text.splitlines()]
    out: list[str] = []
    blank = 0
    for ln in lines:
        if not ln.strip():
            blank += 1
            if blank > 1:
                continue
        else:
            blank = 0
        out.append(ln)
    return "\n".join(out).strip(), title
