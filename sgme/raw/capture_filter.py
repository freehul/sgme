"""D-19 捕获过滤：think 块 / 心跳 / 空消息 / 运行报错回灌（纯规则，零 LLM）。

设计口径（D-19 + D-16）：
- 只在 L0 落盘前动四类噪音，其余正文原样保留——"原件不剪枝" = 正式轮次完整保留；
- think 块默认丢弃（D-16），``raw.keep_think=true`` 时原样保留（自用调试）；
- 心跳 / 空消息按"整条精确匹配"判断，不做子串匹配（防误杀正常对话）；
- 运行报错回灌：同一 L0 会话内，同一归一化签名的 tool 报错只保留首次出现
  （首次 = 已确认的现场），后续重复回灌丢弃；只对 tool 消息生效——助手对
  报错的总结是结论，不按回灌丢弃。

本模块只做纯函数：不读配置、不碰数据库。配置解析归 ``sgme.config``，
落盘前的调用归 ``engine.pipeline.append_l0``。
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from typing import Any

# 成对 think 块：<think>...</think> / <thinking>...</thinking> / Qwen 的
# <think:6124c78e>...</think:6124c78e>（开闭标签都可能带后缀）。
_THINK_BLOCK_RE = re.compile(
    r"<\s*(?:think|thinking)\b[^>]*>.*?<\s*/\s*(?:think|thinking)\b[^>]*>",
    re.IGNORECASE | re.DOTALL,
)

# 未闭合的 think 块（模型输出被 max_tokens 截断）：只在整个正文以其开头时整段剥离，
# 避免误伤正常行文里出现的 <think 字样。
_THINK_UNCLOSED_LEADING_RE = re.compile(
    r"^\s*<\s*(?:think|thinking)\b[^>]*>.*\Z",
    re.IGNORECASE | re.DOTALL,
)

# 心跳消息：整条精确匹配（大小写不敏感），不做子串匹配。
_HEARTBEAT_MARKERS = frozenset({
    "heartbeat",
    "heartbeat ok",
    "heartbeat_ok",
    "heartbeat: ok",
    "[heartbeat]",
    "[heartbeat] ok",
    "<heartbeat>",
    "心跳",
    "心跳检查",
    "心跳检测",
    # 适配器 selfcheck 的固定心跳文本（仓库内可查）
    "接入自检心跳（selfcheck.py）",
})

# 运行报错识别：仅看消息开头（tool 回执常以错误类型/JSON 错误体起头）
_ERROR_HEAD_RE = re.compile(
    r"^\s*(?:Traceback \(most recent call last\)"
    r"|error\b|exception\b|panic:|fatal:"
    r"|报错[:：]|错误[:：]|失败[:：]"
    r"|\{\s*[\"']?(?:error|detail)[\"']?\s*:)",
    re.IGNORECASE,
)
_ERROR_TRACEBACK_HINT = "Traceback (most recent call last)"
# 签名只取前 8K 字符：报错回灌的重复判定看头部（错误类型/栈顶）已足够，
# 也防超长日志（MB 级）在 append 路径上做全量正则归一化。
_SIGNATURE_CHARS = 8000

# 归一化：抹掉每次运行都会变的地址 / 行号 / 时间戳 / UUID，保留错误语义。
_HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]+")
_LINE_NO_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)


def keep_think_enabled(cfg: dict | None) -> bool:
    """D-16 开关：``raw.keep_think=true`` 时保留 think 块。"""
    raw_cfg = (cfg or {}).get("raw")
    if not isinstance(raw_cfg, dict):
        return False
    return raw_cfg.get("keep_think") is True


def strip_think_blocks(text: str) -> str:
    """剥离 think 块，返回剩余正文（无标签时原样返回）。"""
    if not text or "<" not in text:
        return text
    cleaned = _THINK_BLOCK_RE.sub("", text)
    cleaned = _THINK_UNCLOSED_LEADING_RE.sub("", cleaned)
    if cleaned == text:
        return text
    return cleaned.strip()


def is_heartbeat(content: str) -> bool:
    """整条消息是否心跳标记（精确匹配，防误杀正文提及）。"""
    return (content or "").strip().lower() in _HEARTBEAT_MARKERS


def is_empty_message(role: str, content: str, tool_name: str | None) -> bool:
    """空消息判定：带工具名的空 tool 块仍保留（"调用过什么"是有效信息）。"""
    if role == "tool" and tool_name:
        return False
    return not (content or "").strip()


def error_signature(content: str) -> str | None:
    """运行报错归一化签名；非报错消息返回 None。"""
    text = (content or "").strip()
    if not text:
        return None
    head = text[:2000]
    if not _ERROR_HEAD_RE.match(head) and _ERROR_TRACEBACK_HINT not in head:
        return None
    body = text[:_SIGNATURE_CHARS]
    normalized = _HEX_ADDR_RE.sub("0xADDR", body)
    normalized = _LINE_NO_RE.sub("line N", normalized)
    normalized = _ISO_TS_RE.sub("<TIMESTAMP>", normalized)
    normalized = _UUID_RE.sub("<UUID>", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip().lower()
    if not normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def has_error_tool_message(messages: Iterable[dict]) -> bool:
    """批量消息里是否有报错 tool 回执（决定是否值得读既有 L0 做跨段去重）。"""
    for m in messages:
        if str(m.get("role") or "") != "tool":
            continue
        if error_signature(str(m.get("content") or "")):
            return True
    return False


def collect_error_signatures(messages: Iterable[Any]) -> set[str]:
    """从已落盘消息（Message 对象）收集报错签名，供跨 append 去重。"""
    sigs: set[str] = set()
    for m in messages:
        if getattr(m, "role", "") != "tool":
            continue
        sig = error_signature(getattr(m, "content", "") or "")
        if sig:
            sigs.add(sig)
    return sigs


def filter_capture_messages(
    messages: list[dict],
    *,
    keep_think: bool = False,
    prior_error_signatures: set[str] | None = None,
) -> tuple[list[dict], dict]:
    """L0 捕获过滤主入口。

    Args:
        messages: ``{timestamp, role, content, tool_name?}`` 消息字典列表。
        keep_think: D-16 开关；False（默认）剥离 assistant 的 think 块。
        prior_error_signatures: 既有 L0 文件里已出现的报错签名（跨 append 去重）。

    Returns:
        ``(kept, stats)``；stats 计数：think_stripped / heartbeat_dropped /
        empty_dropped / error_echo_dropped / kept / dropped。
    """
    stats = {
        "think_stripped": 0,
        "heartbeat_dropped": 0,
        "empty_dropped": 0,
        "error_echo_dropped": 0,
        "kept": 0,
        "dropped": 0,
    }
    seen_errors = set(prior_error_signatures or ())
    kept: list[dict] = []

    for m in messages:
        role = str(m.get("role") or "")
        content = str(m.get("content") or "")
        tool_name = m.get("tool_name")

        # 1. think 块剥离（D-16）：只动 assistant 输出；user 原文不动。
        if role == "assistant" and not keep_think:
            stripped = strip_think_blocks(content)
            if stripped != content:
                stats["think_stripped"] += 1
                content = stripped
                m = {**m, "content": content}

        # 2. 空消息（带工具名的空 tool 块保留：调用事实有效）
        if is_empty_message(role, content, tool_name):
            stats["empty_dropped"] += 1
            continue

        # 3. 心跳消息
        if is_heartbeat(content):
            stats["heartbeat_dropped"] += 1
            continue

        # 4. 运行报错回灌：同签名只留首次（tool 回执）
        if role == "tool":
            sig = error_signature(content)
            if sig:
                if sig in seen_errors:
                    stats["error_echo_dropped"] += 1
                    continue
                seen_errors.add(sig)

        kept.append(m)

    stats["kept"] = len(kept)
    stats["dropped"] = len(messages) - len(kept)
    return kept, stats
