"""sgme/sanitize.py：敏感值落盘脱敏统一出口（T-464，2026-12-02）。

三条落盘路径共用同一套口径，模式表唯一真源在本模块：

1. **L0 metadata**：``raw/store.py::_format_frontmatter`` 写 frontmatter 前调
   :func:`redact_metadata` 递归脱敏（敏感键名 + 值模式两层）；
2. **wiki ingest 来源标识**：``wiki/routes.py`` 落 ``ingest_tasks.source_ref`` 与
   ``wiki_pages.source_url/source_file`` 前调 :func:`sanitize_source_ref` /
   :func:`sanitize_source_url` / :func:`sanitize_source_path`；
3. **技能检索统计 note**：``operations/skill_usage.py::search_note`` 调
   :func:`redact_query`（折叠空白 + 密钥擦除 + 邮箱打码）。

历史沿革：前缀式 / 通用 keyword[:=]value / 关键字+空白 / 裸高熵 hex 四条密钥正则
原先住在 ``raw/store.py``；为避免 L0 层反向依赖 wiki/operations，T-464 起抽出到本
模块。``raw/store.py`` 仍再导出 ``redact_secrets``，既有调用方（``engine/pipeline.py``
等）零改动。

口径原则：**宁少勿滥**——只擦值不擦变量名，阈值从严，避免把正常正文/说明文字误抹。
``<REDACTED>`` 是幂等占位符：重复脱敏结果不变。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import urlsplit

# ---------- 文本密钥模式（T-464：原 raw/store.py 迁入） ----------

# 明文密钥值模式：常见 API key 前缀 + 12+ 位字母数字/连字符/下划线
# B196/F-6（2026-09-24）：补 agt_（register_agent 签发的注册 key）与 sgme_ 通用前缀——
# 原白名单漏 agt_* 形态，注册 Agent Key 可原样写进原始层（已实测复现）。
# T-275（EP-11 §八，2026-10-15）：与常见凭据前缀对齐——GitHub（ghp_/gho_/ghs_/ghu_/
# github_pat_）、GitLab（glpat-）、Slack（xoxb-/xoxp-/xoxa-/xoxr-/xoxs-）、
# AWS（AKIA/ASIA）、Google（AIza）、PyPI（pypi-）——此前实测这些形态不进擦除表。
_SECRET_PATTERN = re.compile(
    r"(?:sk-|ark-|agt_|sgme_admin_|sgme_agent_|sgme_"
    r"|ghp_|gho_|ghs_|ghu_|github_pat_|glpat-|xoxb-|xoxp-|xoxa-|xoxr-|xoxs-"
    r"|AKIA|ASIA|AIza|pypi-)[A-Za-z0-9_-]{12,}"
)

# 通用兜底（B196/F-6，2026-09-24 用户拍板带上）：keyword[:=]value 形态的密钥。
# 阈值从严（值 ≥16 位、仅字母数字与 _-、两侧引号可选）——只擦值不擦变量名/正文描述，
# 覆盖未来新增格式（新前缀 key、自定义 token 变量名等）。
_GENERIC_SECRET_PATTERN = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|secret[_-]?key|password)\b\s*[:=]\s*[\"']?)"
    r"([A-Za-z0-9_\-]{16,})"
    r"([\"']?)"
)

# R3（2026-11-13）：裸 token 形态补漏——
# ①「关键字 + 空白 + 高熵值」：原通用兜底只认 [:＝] 分隔，"token XXX" 空格形态漏擦。
#    值阈值 20 位（高于通用兜底的 16，降低把「token 说明文字」误擦的概率）。
_KEYWORD_SPACE_SECRET_PATTERN = re.compile(
    r"(?i)(\b(?:access[_-]?token|refresh[_-]?token|auth[_-]?token|bearer|token|secret)\b[ \t]+)"
    r"([A-Za-z0-9_\-.]{20,})"
)

# ② 裸高熵十六进制串（≥48 位，且数字与 a-f 字母同时出现）——64/128 位十六进制
#    key 的常见形态；阈值取 48 避开 git 40 位 commit hash 与 32 位 md5，
#    降低误擦正常正文（提交号/摘要值）的风险。
_HEX_SECRET_PATTERN = re.compile(r"(?<![0-9A-Za-z_])[0-9a-fA-F]{48,}(?![0-9A-Za-z_])")

#: 邮箱（检索统计 note 只做统计，不需要保留原值）
_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _redact_generic(m: re.Match[str]) -> str:
    """通用兜底替换：保留 keyword/分隔符与收尾引号，只擦值。"""
    return f"{m.group(1)}<REDACTED>{m.group(3)}"


def _redact_keyword_space(m: re.Match[str]) -> str:
    """关键字 + 空白形态替换：保留关键字与空白，只擦值。"""
    return f"{m.group(1)}<REDACTED>"


def _redact_hex(m: re.Match[str]) -> str:
    """裸十六进制替换：仅当同时含数字与 a-f 字母（真高熵）才擦。

    纯数字长串（时间戳/ID）与纯字母串（全 a-f 的说明词）不处理，避免误伤。
    """
    value = m.group(0)
    if re.search(r"\d", value) and re.search(r"[a-fA-F]", value):
        return "<REDACTED>"
    return value


def redact_secrets(text: str) -> str:
    """擦除文本中的明文密钥值，防工具输出/元数据带 key 进持久层。

    覆盖四类形态：
    - 前缀式 key（sk-/ark-/agt_/ghp_ 等，见 ``_SECRET_PATTERN``）；
    - ``keyword[:=]value`` 通用兜底（B196/F-6）；
    - ``关键字 + 空白 + 高熵值``（R3：``token XXX`` 空格形态）；
    - 裸高熵十六进制串（R3：≥48 位且数字/字母混合）。
    只擦值本身，不误伤变量名（DEEPSEEK_API_KEY / VOLC_API_KEY 等）与占位符说明。
    """
    text = _SECRET_PATTERN.sub("<REDACTED>", text)
    text = _GENERIC_SECRET_PATTERN.sub(_redact_generic, text)
    text = _KEYWORD_SPACE_SECRET_PATTERN.sub(_redact_keyword_space, text)
    return _HEX_SECRET_PATTERN.sub(_redact_hex, text)


# ---------- 结构化脱敏（L0 frontmatter.metadata） ----------

#: 敏感键名（归一化后精确匹配：小写 + 去掉所有非字母数字，防 apiKey/api-key 绕过）
_SENSITIVE_KEYS = frozenset({
    "apikey", "accesskey", "accesskeyid", "secretkey", "secretaccesskey",
    "privatekey", "accesstoken", "refreshtoken", "authtoken", "idtoken",
    "bearertoken", "token", "secret", "clientsecret", "password", "passwd",
    "pwd", "authorization", "auth", "cookie", "setcookie",
    "credential", "credentials",
})

#: 递归深度上限（异常深层结构整体替换，防病态输入）
_MAX_METADATA_DEPTH = 12


def _key_is_sensitive(key: Any) -> bool:
    """键名是否敏感（``apiKey`` / ``api-key`` / ``API_KEY`` 同口径）。"""
    norm = re.sub(r"[^a-z0-9]", "", str(key).lower())
    return norm in _SENSITIVE_KEYS


def _is_empty_value(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def redact_metadata(obj: Any, _depth: int = 0) -> Any:
    """递归脱敏 metadata（dict/list/标量），返回**新结构**、不改入参。

    - 键名命中 ``_SENSITIVE_KEYS`` → 值整体替换为 ``<REDACTED>``（含嵌套 dict/list，
      避免用结构本身泄露信息）；空值保持原样；
    - 字符串值 → 走 :func:`redact_secrets`（前缀 key / keyword[:=]value / 空格形态 / 裸 hex）；
    - 其余类型原样返回；超过 ``_MAX_METADATA_DEPTH`` 的异常深层结构整体替换。
    """
    if _depth > _MAX_METADATA_DEPTH:
        return "<REDACTED>"
    if isinstance(obj, str):
        return redact_secrets(obj)
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for key, value in obj.items():
            if _key_is_sensitive(key) and not _is_empty_value(value):
                out[key] = "<REDACTED>"
            else:
                out[key] = redact_metadata(value, _depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        seq = [redact_metadata(item, _depth + 1) for item in obj]
        return seq if isinstance(obj, list) else tuple(seq)
    return obj


# ---------- wiki ingest 来源标识 ----------

def sanitize_source_url(url: str) -> str:
    """URL 入库口径：去 userinfo（user:pass@）、query、fragment，保留 scheme://host[:port]/path。

    URL 的 query 常带 token/signature/邮箱等敏感参数，userinfo 本身就是凭据；
    路径保留用于溯源（页面级标识）。无法解析 → ``<invalid-url>``。
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "<invalid-url>"
    if not parts.scheme or not host:
        return "<invalid-url>"
    if ":" in host:  # IPv6 字面量要加回方括号
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    return redact_secrets(f"{parts.scheme.lower()}://{netloc}{parts.path or '/'}")


def sanitize_source_path(path: str) -> str:
    """本地文件来源口径：只留 basename（目录名常含用户名/项目代号/主机名）。

    Windows 反斜杠与 POSIX 斜杠同口径处理；空值 → 空串。
    """
    raw = str(path or "").strip()
    if not raw:
        return ""
    base = raw.replace("\\", "/").rstrip("/").split("/")[-1]
    return redact_secrets(base) or "<unknown>"


def sanitize_source_ref(source_type: str, source: str) -> str:
    """按来源类型分发落库口径（ingest_tasks.source_ref）：
    url → :func:`sanitize_source_url`；file → :func:`sanitize_source_path`；
    text → 内容指纹 ``text:<sha256 前 16 位>:<UTF-8 字节数>``（T-470：不再整段正文入库）。

    指纹按脱敏**前**原文计算——锚定原始内容，重放同文可对上；text 类型原文不落任何
    持久层（提炼产物在 wiki_pages），哈希 + 字节数是「能定位到原文」的最强回指。
    """
    kind = (source_type or "").strip().lower()
    if kind == "url":
        return sanitize_source_url(source)
    if kind == "file":
        return sanitize_source_path(source)
    raw = str(source or "")
    if not raw.strip():
        return ""
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"text:{digest}:{len(raw.encode('utf-8'))}"


# ---------- 技能检索统计 note ----------

def redact_query(query: str) -> str:
    """检索词入库口径：折叠空白 + 密钥擦除 + 邮箱打码（note 只做统计，不需要原值）。"""
    q = " ".join(str(query or "").split())
    return _EMAIL_PATTERN.sub("<REDACTED>", redact_secrets(q))
