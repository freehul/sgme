"""engine/l2_extraction.py：L1 提取（prompt 渲染 + LLM 调用 + 输出校验）。
2.0 口径：本模块 = L2 提取（prompt 渲染 + LLM 调用 + 校验）；DB stage 键沿用历史契约名 l1_extraction（展示层见 stage_map）。

- render_extraction: 经 PromptStore 读 prompts/l1_extraction.txt（支持 A/B 与钉版），替换 {{conversation}} 与 {{dimensions}}
- parse_extraction_output: 严格 JSON 数组解析 + 字段校验（失败重试 1 次 → RefineError）
- extract_memories: 完整 L1 提取（render → call_with_fallback → parse），返回版本元信息 + 逐块记录 refine_run
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from sgme import config
from sgme.engine import card_contract as card_contract_mod
from sgme.engine import local_tier
from sgme.llm import chain as llm_chain
from sgme.llm import provider as llm_provider
from sgme.prompts import BucketCtx, PromptStore

logger = logging.getLogger("sgme.engine.l2_extraction")

# 记忆类型白名单
# forget_request：D-68 软遗忘请求的专用类型（原设计文档写 instruction，代码消费侧
# —— dream / recall_aging 的「遗忘豁免」——一律判 forget_request，以代码为准统一）。
VALID_MEMORY_TYPES = {"persona", "episodic", "instruction", "fact", "forget_request"}

# forget.topic 超长告警线（D-68 八轮拍板：**不设字数上限**，保留原长入库，超长只告警）
FORGET_TOPIC_WARN_CHARS = 40
VALID_TIME_VELOCITY = {"static", "dynamic"}

# ---------- 2.0 schema 护栏（D-66/67/68 落地前置，2026-10-29 实测驱动） ----------
# 实测依据：v009/v010 提示词输出 `dimensions: {primary, secondary}`（2.0 schema），
# 而 1.x 校验只认 list → 拿 v009 真实产物实测 0/20 通过，直接启用会让提炼静默归零。

# facts.type 七值白名单（D-66）
DOMAIN_TYPES = ("约束", "习惯", "偏好", "状态", "事实", "经验", "想法")
# 英文/近义别名 → 七值（英文会话里模型可能直接输出英文 type）
DOMAIN_TYPE_ALIASES = {
    "constraint": "约束", "rule": "约束", "requirement": "约束",
    "habit": "习惯", "routine": "习惯",
    "preference": "偏好", "liking": "偏好", "interest": "偏好",
    "status": "状态", "state": "状态", "mood": "状态", "emotion": "状态",
    "fact": "事实", "identity": "事实", "info": "事实",
    "experience": "经验", "event": "经验", "episodic": "经验",
    "idea": "想法", "thought": "想法", "plan": "想法", "consideration": "想法",
}
#: 2.1 写侧 certainty 三值（附录 E-2，有序 inferred < reported < confirmed）。
#: v029 起提示词输出 ``stated|inferred``：stated=用户明确说出 → reported；
#: inferred=推断 → 保留。启动模型若仍吐 2.0 旧值（tentative/discussing），
#: 按「未印证」归一到 inferred（T-471，2026-12-02——此前 VALID_CERTAINTY 仍是
#: 2.0 三值，v029 的 stated/inferred 被整批回落 confirmed，生产 346/346 全错）。
VALID_CERTAINTY = {"confirmed", "reported", "inferred"}

#: certainty 输入别名 → 2.1 三值（写侧归一用，不是读侧枚举表）
CERTAINTY_INPUT_ALIASES = {
    "stated": "reported",
    "tentative": "inferred",
    "discussing": "inferred",
    "probable": "inferred",
}

# ---- 2.1 白名单九字段（2026-11-25，WP7 QA 缺陷 D1）----
# 白名单四连锁的**第一环**：L1 输出解析必须把这些字段带进 item，否则下游
# （refine 归一化 / L3 _extra_of / pipeline 降级直存）全链拿不到——历史上
# 「白名单重建 dict 吃掉字段」已复发两次。四连锁机器锁：tests/test_2_1_whitelist_four_chain.py
FIELDS_2_1: tuple[str, ...] = (
    "type_axis", "scope", "owner_role_id", "evidence_count", "stated_at",
    "occurred_at_source", "occurred_precision", "occurred_range", "seq",
    # D-68 软遗忘（2026-11-29 补）：正文不复述被忘主题，只靠这两列回溯
    # 「忘了什么」。此前 2.0 解析链在解析/归一化/落库三处静默丢弃，
    # 结果只存下「用户要求忘记某主题」却不知道忘什么，遗忘机制空转。
    "forget_topic", "forget_kind",
)
VALID_DERIVATION = {"fact", "reconstructed", "inferred"}
VALID_MODALITY = {"done", "planned", "wished", "quoted", "unknown"}
# 2.1（附录 E-2）：route 写侧六值冻结；2.0 存量别名经 enum_alias.route_effective
# 归一（skill_candidate→skill / wiki_candidate→wiki），模型吐旧值不再落旧值
VALID_ROUTES = {"memory", "wiki", "skill", "project", "discard", "constraint"}

# 敏感标识符正则（D-65 数据卫生：正文不写原值；样例实测 v009 曾存原始邮箱）
_SENSITIVE_PATTERNS = (
    ("email", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("doc", re.compile(r"\b(?:DL|SSN|ID|PASSPORT|PASSEPORT)[-:\s]?[A-Z0-9-]{4,}\b", re.IGNORECASE)),
    ("card", re.compile(r"\b(?:\d{4}[ -]){3}\d{4}\b")),
)
_PHONE_RE = re.compile(r"\+?\d[\d\s().\-]{7,}\d")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


# ---------- T-201：类型 ↔ 维度映射硬约束（l1_extraction v007 提示词的校验兜底） ----------

# 单条记忆维度标签上限（提示词要求 1-3 个；实测出现过 4 个，属免费模型执行不稳）
MAX_DIMENSIONS_PER_MEMORY = 3

# episodic 事件类记忆**仅限动态维度**（v007 映射规则）。
# 治理依据：静态维度 ttl_days=null → dream 的 _mark_expired_ttl 天然跳过 →
# 事件流水一旦打静态标签即永久滞留（生产实测 tech_stack 72% 为 episodic/fact）。
EPISODIC_ALLOWED_DYNAMIC_DIMS = {"focus", "goals", "status"}

# 违规降级时的兜底维度（episodic 标签全被剔除后落此）
EPISODIC_FALLBACK_DIM = "status"

# T-201：空结果重试的会话长度门槛（字符）。
# B164 引入「空结果加提示重试 1 次」防本地模型静默漏抽（实测 12.6% 块静默空产出），
# 但 v007 允许输出空数组（A3）后，寒暄/纯执行类短会话也会触发重试 → 每次多花一次调用。
# 故加门槛：会话正文短于此值 → 视为「有意空」，不再重试；长会话仍重试以保住防漏抽收益。
EMPTY_RETRY_MIN_CONV_CHARS = 200

# 违规计数（进程内累计，供测试与运维观测；不写库、不影响落库字段结构，
# 避免重演 B147——新增字段若未同步 refine.py 归一化白名单会被静默丢弃）
_VIOLATION_COUNTER: dict[str, int] = {
    "dim_overflow": 0,       # 维度数超上限被截断
    "episodic_degraded": 0,  # episodic 打静态维度被降级
    # ---- 2.0 护栏（2026-10-29）----
    "dim_unknown": 0,        # 维度 id 不在注册表被剔除
    "invalid_type": 0,       # type 不在七值白名单 → 归一兜底
    "lang_drift_dropped": 0,  # 逐条判语言漂移被丢弃
    "sensitive_redacted": 0,  # 敏感标识符被脱敏
    "subject_missing": 0,    # subject 缺失归 unknown
}


# route 派生计数（T-511③，审查 2026-12-09）——与 _VIOLATION_COUNTER 的区别：
# 那套是**进程内累计**（趋势观测），这套是**每次调用的快照**（per-chunk），
# 因为下游 refine_zero_alert 要做守恒式对账：extracted_raw == discarded + pending + 落库数。
# 一个 chunk 一次 _apply_route_derive → 一次 _finish_run，覆盖式写入正好对齐。
_LAST_ROUTE_DERIVE: dict[str, int] = {"total": 0, "discarded": 0, "pending": 0, "changed": 0}


def route_derive_counts() -> dict[str, int]:
    """返回**最近一次** route 派生的计数快照（per-chunk，不是累计）。"""
    return dict(_LAST_ROUTE_DERIVE)


def violation_counts() -> dict[str, int]:
    """返回类型↔维度违规累计计数（只读副本）。"""
    return dict(_VIOLATION_COUNTER)


def reset_violation_counts() -> None:
    """重置违规计数（测试用）。"""
    for k in _VIOLATION_COUNTER:
        _VIOLATION_COUNTER[k] = 0


def _enforce_type_dimension_rule(
    dims: list[str],
    memory_type: str,
    dimensions: list[dict],
) -> tuple[list[str], bool]:
    """执行类型↔维度映射规则，返回 (修正后的维度列表, 是否发生过降级)。

    v007 提示词规定了映射规则，但免费链模型执行不稳（T-136 教训：纯规则 80%，
    加示例才 100%），故在校验层再兜一次底——提示词管引导、代码管兜底，缺一不可。

    规则：
    - persona / instruction / fact → 不限制维度
    - episodic → 仅保留动态维度（registry 的 time_velocity='dynamic'）；
      被剔除后若为空 → 兜底为 status（事件流水归"当前状态"，带 TTL 7d 自动过期）
    - 降级即返回 True，供调用方记 anomaly_warn 计数（可观测）

    维度类别取自注册表（time_velocity 字段），不在此硬编码维度清单。
    """
    if memory_type != "episodic":
        return dims, False

    # 动态维度集合 = id + display_name 双形态：
    # LLM 输出既可能是英文 id（status），也可能是中文展示名（"目标"）——
    # 归一化到 id 发生在 refine.py 之后，此处必须双形态都认，否则会误降级合法标签。
    dynamic_ids: set[str] = set()
    for d in dimensions:
        if d.get("time_velocity") != "dynamic" or d.get("active", 1) != 1:
            continue
        dynamic_ids.add(d["id"])
        display = d.get("display_name")
        if display:
            dynamic_ids.add(str(display).strip())
    allowed = dynamic_ids or set(EPISODIC_ALLOWED_DYNAMIC_DIMS)
    kept = [d for d in dims if d in allowed]
    if kept == dims:
        return dims, False
    if not kept:
        # 全部静态标签被剔除 → 兜底动态维度（仍有 TTL，不会永久滞留）
        return [EPISODIC_FALLBACK_DIM], True
    return kept, True


class RefineError(Exception):
    """L1 提炼失败（JSON 解析/校验失败）。"""


# ---------- prompt 渲染 ----------

def render_extraction(conversation: str, dimensions: list[dict], ctx: BucketCtx | None = None,
                     chunk_time: str | None = None) -> str:
    """渲染 L1 提取 prompt（模板经 PromptStore 读取，支持 A/B 与钉版）。

    - {{dimensions}} = 注册表 active 维度的 "id：display_name" 列表（动态生成）
    - {{conversation}} = 会话文本
    - {{chunk_time}} = 块级时间锚（2.1 §7.4 / 附录 E-1，UTC ISO8601）；
      模板含该占位而 chunk_time 缺失时**直接报错**（不许静默空替换——
      空锚会让模型用训练数据里的"现在"猜时间，比失败更危险）
    """
    template = PromptStore().get("l1_extraction", ctx).text
    return _render_extraction_text(template, conversation, dimensions, chunk_time=chunk_time)


def _to_utc_z(ts: str | None) -> str | None:
    """块时间归一为 UTC ISO8601（...Z）。

    - 已带偏移（+08:00 / -05:00 / Z）→ 转 UTC 后输出 ``...Z``；
    - 无偏移（naive）→ 视作已是 UTC（**不猜本地时区**——猜错比不归一更糟）；
    - 解析失败 → 原样返回（strip 后非空才用），归一层不做数据守门。
    """
    s = str(ts or "").strip()
    if not s:
        return None
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return s
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_route(route) -> str | None:
    """route 写侧归一（2.1 六值）：2.0 别名 → 新值；未知值 → None（进记忆池）。

    A2 口径（技能整改 §七-A2）：LLM 仍吐 ``skill_candidate`` 时不静默丢语义，
    归一为 ``skill``；真正非法的值归 None（= memory 池），计数由上层 refine 统计。
    """
    v = str(route or "").strip()
    if not v:
        return None
    from sgme.data.enum_alias import route_effective

    eff = route_effective(v)
    return eff if eff in VALID_ROUTES else None


def _render_extraction_text(
    template: str,
    conversation: str,
    dimensions: list[dict],
    sunk_refs_text: str = "",
    chunk_time: str | None = None,
) -> str:
    """渲染已读出的模板文本（{{dimensions}} + {{conversation}}）。

    T-11：维度行附 boundaries（vs 对照消歧说明）——此前 import 静默丢弃、
    提示词只拿到 id：display_name，维度混淆风险缓解手段未生效（审计 D8）。
    """
    dim_lines = []
    for d in dimensions:
        if d.get("active", 1) == 1:
            line = f"- {d['id']}：{d['display_name']}"
            b = d.get("boundaries")
            if b:
                line += f"（边界：{b}）"
            dim_lines.append(line)
    dim_text = "\n".join(dim_lines) if dim_lines else "- (无可用维度)"
    out = template.replace("{{dimensions}}", dim_text).replace("{{conversation}}", conversation)
    # 块级时间锚（2.1 §7.4 / 附录 E-1）：模板含 {{chunk_time}}（v027+）时必填，
    # 缺失即 RefineError——空替换 = 模型拿训练数据猜时间（规格 §四「系统侧配套」）
    if "{{chunk_time}}" in out:
        ct = _to_utc_z(chunk_time)
        if not ct:
            raise RefineError(
                "chunk_time 缺失：当前提示词模板含 {{chunk_time}} 占位（v027+），"
                "但不允许空替换（缺锚会让模型用训练数据里的『现在』猜事件时间，"
                "比整块失败更危险）。请检查该块是否有可用消息时间戳。"
            )
        out = out.replace("{{chunk_time}}", ct)
    # 沉淀清单（2026-10-31）：模型据此知道「这些主题已有详情页」，对它们只写摘要不写细节
    if "{{sunk_refs}}" in out:
        out = out.replace(
            "{{sunk_refs}}",
            sunk_refs_text or "（本会话未发现已沉淀到知识库/技能库的条目）",
        )
    return out


# ---------- JSON 解析与校验 ----------

def _extract_json_array(text: str) -> list[dict]:
    """从 LLM 输出中提取 JSON 数组（强鲁棒：容忍思考块/代码块/前后废话/截断）。

    本地 Qwen 思考模型可能：① 在 JSON 前后吐 <think:6124c78e>...</think:6124c78e> 推理块；
    ② 用 ```json 包裹；③ 数组后附废话；④ 偶发截断/尾逗号。逐层兜底解析。
    """
    if not text or not text.strip():
        raise ValueError("空输出，无法解析 JSON 数组")
    # 1. 去除 <think:6124c78e>...</think:6124c78e> 思考块（Qwen 思考模型可能泄漏）
    cleaned = re.sub(r"<\s*think\s*>.*?<\s*/\s*think\s*>", "", text,
                     flags=re.DOTALL | re.IGNORECASE)
    # 2. 剥离 markdown 代码块（含 ```json 或纯 ```）
    fm = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.DOTALL)
    candidate = (fm.group(1) if fm else cleaned).strip()

    attempts = [candidate]
    # 3. 退路 A：去除尾逗号（{,} / [,]）
    attempts.append(re.sub(r",(\s*[}\]])", r"\1", candidate))
    # 4. 退路 B：首个 [ 到最后一个 ]（容忍前后废话）
    s, e = candidate.find("["), candidate.rfind("]")
    if s != -1 and e > s:
        attempts.append(candidate[s:e + 1])

    for cand in attempts:
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, list):
            return data
    # 5. 最后手段：逐对象 regex 提取（容错，最坏丢少量条目）
    objs = re.findall(r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", candidate, re.DOTALL)
    items = []
    for o in objs:
        try:
            items.append(json.loads(o))
        except json.JSONDecodeError:
            continue
    if not items:
        raise ValueError("无法从输出中提取 JSON 数组")
    return items


def _redact_sensitive(text: str) -> tuple[str, bool]:
    """把邮箱/电话/证件号/银行卡替换为 `<REDACTED>`，返回 (新文本, 是否命中)。"""
    if not text:
        return text, False
    out, hit = text, False
    for _label, pat in _SENSITIVE_PATTERNS:
        new = pat.sub("<REDACTED>", out)
        if new != out:
            out, hit = new, True

    def _phone_sub(m: re.Match) -> str:
        raw = m.group(0)
        if _ISO_DATE_RE.match(raw):  # 2026-10-29 这类日期不是电话号码
            return raw
        return "<REDACTED>" if len(re.sub(r"\D", "", raw)) >= 9 else raw

    new = _PHONE_RE.sub(_phone_sub, out)
    if new != out:
        out, hit = new, True
    return out, hit


def _is_only_placeholder(text: str) -> bool:
    """脱敏后只剩占位符（如 `ssn: <REDACTED>`）→ 整条没有记忆价值。"""
    stripped = text.replace("<REDACTED>", " ")
    return len([ch for ch in stripped if ch.isalpha()]) < 4


def _normalize_dimensions(raw: Any, dimensions: list[dict]) -> tuple[list[str], int]:
    """维度双形态归一：list / `{primary, secondary}` / str → 合法 id 列表。

    P0 修复（2026-10-29）：2.0 提示词输出 dict 形态，1.x 原先只认 list，
    实测 v009 产物 0/20 通过 → 启用即静默归零。返回 (合法维度, 剔除的未知 id 数)。
    """
    if isinstance(raw, dict):
        candidates: list[Any] = []
        primary = raw.get("primary")
        if isinstance(primary, str) and primary.strip():
            candidates.append(primary)
        secondary = raw.get("secondary")
        if isinstance(secondary, list):
            candidates.extend(secondary)
        elif isinstance(secondary, str):
            candidates.append(secondary)
    elif isinstance(raw, list):
        candidates = list(raw)
    elif isinstance(raw, str):
        candidates = [raw]
    else:
        candidates = []

    known = {d["id"] for d in dimensions if isinstance(d, dict) and "id" in d}
    # 模型有时输出中文展示名（"- identity：身份" 里的「身份」）→ 认可但**原样保留**
    # （归一化仍由 refine 侧别名表做，解析层只负责别把垃圾放进来）
    display_names = {
        str(d.get("display_name")).strip()
        for d in dimensions
        if isinstance(d, dict) and d.get("display_name")
    }
    out: list[str] = []
    dropped = 0
    for c in candidates:
        cid = str(c).strip()
        if not cid:
            continue
        # 未知维度**不在这里剔除**（归一化与丢弃由 refine 侧别名表负责，那里有完整注册表
        # 与别名；解析层剔除会让整条记忆因为一个错标签被丢掉）——只计数供观测
        if known and cid not in known and cid not in display_names:
            dropped += 1
        if cid not in out:
            out.append(cid)
    return out, dropped


def _normalize_fact_type(raw: Any, memory_type: str, modality: Any) -> str:
    """七值 type 归一（D-66）：非法值按 memory_type/modality 兜底，不留原值。"""
    t = str(raw or "").strip()
    if t in DOMAIN_TYPES:
        return t
    alias = DOMAIN_TYPE_ALIASES.get(t.lower())
    if alias:
        return alias
    _VIOLATION_COUNTER["invalid_type"] += 1
    if str(modality or "").lower() == "planned":
        return "想法"
    if memory_type == "episodic":
        return "经验"
    if memory_type in ("instruction", "forget_request"):
        # 遗忘请求是用户下的**约束**（D-68）：七值里落「约束」，不落「事实」
        return "约束"
    return "事实"


def _normalize_subject(raw: Any) -> str:
    """subject 归一（D-66）：缺失归 unknown 并计数，不丢弃整条。"""
    s = str(raw or "").strip()
    if not s:
        _VIOLATION_COUNTER["subject_missing"] += 1
        return "unknown"
    low = s.lower()
    if low in {"self", "unknown"}:
        return low
    if low.startswith("others"):
        return s if ":" in s else "others:unknown"
    return "unknown"


def _normalize_enum(raw: Any, valid: set[str], default: str) -> str:
    v = str(raw or "").strip().lower()
    return v if v in valid else default


def _normalize_certainty(raw: Any) -> str:
    """certainty 输入归一（T-471）：先做别名映射，再校验 2.1 三值。

    别名表覆盖 v029 的 ``stated``（→ reported）与 2.0 存量的
    ``tentative`` / ``discussing`` / ``probable``（→ inferred）；``confirmed`` /
    ``inferred`` 原样通过。缺失/未知仍按既有口径回落 ``confirmed``。

    为什么单一入口：2.0 单元级（本模块 ``_validate_item``）与 2.1 事实级
    （``l2_extract`` 拆条）各有一处 certainty 归一，两处都调本函数，
    杜绝「一处修了、另一处仍塌缩」。
    """
    v = str(raw or "").strip().lower()
    return _normalize_enum(
        CERTAINTY_INPUT_ALIASES.get(v, v), VALID_CERTAINTY, "confirmed"
    )


def _enforce_forget_content(
    content: str, memory_type: str, forget_raw: Any
) -> tuple[str, dict | None]:
    """软遗忘正文强制重写（D-68）：正文只留固定句式 + topic，原文只存 sha256。

    实测依据：A/B 实测模型把被忘内容原样写进正文 22/22 违反，提示词治不住。

    判据演进（两次都是实测驱动）：
    - 2026-10-30：模型习惯给 forget 填 `{"topic": null, "kind": null}` 占位，旧判据
      `isinstance(dict)` 把空占位当遗忘请求 → **每条**正文都被改写（NuExtract3 实测 10/10）。
      改为空占位不算遗忘请求。
    - 2026-10-31：旧代码在「无 forget 字段」时只放过非 instruction 类型，于是**用户指令类
      记忆的正文被整体替换**——模型把普通指令（「删除操作走回收站」）判成 instruction 是
      正常行为，与遗忘无关。实据：v007/v008/v012 三代提示词产出里分别 32/20/19 条
      instruction 条目不带 forget 字段被改写（占 19%–27%）；生产库 35,810 条里 47 条正文
      已是该固定句式，**全部 instruction 类型**，原文只剩哈希不可恢复。

    现行判据：**只有 forget.topic / forget.kind 非空才算遗忘请求**，类型不再是信号。
    `memory_type` 参数保留仅为兼容既有调用点，不再参与判定。
    """
    if not isinstance(forget_raw, dict):
        return content, None  # 无结构化遗忘信号：不是遗忘请求（instruction 类型同理）
    topic_raw = str(forget_raw.get("topic") or "").strip()
    kind_raw = str(forget_raw.get("kind") or "").strip()
    if not topic_raw and not kind_raw:
        return content, None  # 空占位（模型习惯性填写）不是遗忘请求
    import hashlib

    topic = topic_raw
    if len(topic) > FORGET_TOPIC_WARN_CHARS:
        # D-68 八轮拍板：不设字数上限——**不截断**，只告警（截断会让「忘了什么」失真，
        # 事后无从回溯）。topic 不进正文（见下），只落 forget_topic 列。
        logger.warning(
            "forget.topic 超长（%d 字 > %d），保留原长入库（D-68 不设上限）: %s",
            len(topic), FORGET_TOPIC_WARN_CHARS, topic[:60],
        )
    kind = kind_raw if kind_raw in {"preference", "event", "detail"} else "detail"
    cjk = sum(1 for ch in content if "\u4e00" <= ch <= "\u9fff")
    zh = cjk * 2 >= max(1, sum(1 for ch in content if ch.isalnum()))
    # 正文只留固定句式，**不带 topic**——topic 若写进正文，检索/注入时会重新浮现被忘的内容
    if zh:
        new_content = "用户要求不再主动提及某主题（内容已按遗忘请求处理）"
    else:
        new_content = (
            "User asked that a certain preference/topic no longer be actively mentioned "
            "(content redacted)."
        )
    return new_content, {
        "topic": topic,
        "kind": kind,
        "redacted_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
    }


def _item_lang_drift(item: dict, english_session: bool) -> bool:
    """逐条语言漂移：块级守门会放过混合块里的个别中文条目。

    判据修正（2026-10-29 实测）：不能用「中文字符数 vs 拉丁字母数」直接比——中文一字
    约等于英文一个词，一句中文里嵌个邮箱/人名，拉丁字母数会超过汉字数，导致漏判
    （真实样本：中文句子 + 1 个邮箱 → 拉丁 49 > 汉字 30 → 旧判据放行）。改按**词数**比。
    """
    if not english_session:
        return False
    text = str((item or {}).get("content") or "")
    if not text.strip():
        return False
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    latin_words = len(re.findall(r"[A-Za-z]+", text))
    # 阈值 4 → 8：英文会话里夹一个中文专名（"微信"）不该被当漂移丢掉
    return cjk >= 8 and cjk > latin_words * 2 + 3


def _validate_item(item: Any, dimensions: list[dict]) -> dict | None:
    """校验单条记忆，返回规整后的 dict 或 None（无效则跳过）。

    校验规则（spec.md T4）：
    - dimensions 非空
    - priority 0-100 钳制
    - time_velocity ∈ {static, dynamic}（否则按维度默认回填）
    - memory_type ∈ {persona, episodic, instruction, fact}
    - content 非空
    """
    if not isinstance(item, dict):
        return None
    content = item.get("content")
    if not content or not isinstance(content, str):
        return None
    # 敏感标识符脱敏（D-65 数据卫生）：正文不写原值
    content, _redacted = _redact_sensitive(content)
    if _redacted:
        _VIOLATION_COUNTER["sensitive_redacted"] += 1
        # 只在「确实脱敏过」时判空壳：整条只剩 ssn: <REDACTED> 这种就没记忆价值
        if _is_only_placeholder(content):
            return None
    # 维度双形态归一（2.0 dict / 1.x list）
    dims, _dropped_dims = _normalize_dimensions(item.get("dimensions"), dimensions)
    if _dropped_dims:
        _VIOLATION_COUNTER["dim_unknown"] += 1
        logger.warning("L1 维度 id 不在注册表，已剔除 %d 个: %r", _dropped_dims, item.get("dimensions"))
    if not dims:
        return None
    memory_type = item.get("memory_type")
    if memory_type not in VALID_MEMORY_TYPES:
        # 不合法类型 → 默认 persona
        memory_type = "persona"

    # T-201：维度数量上限（提示词要求 1-3 个；实测免费模型偶发 4 个）
    if len(dims) > MAX_DIMENSIONS_PER_MEMORY:
        logger.warning(
            "L1 维度标签超上限：%d 个 > %d，截断保留前 %d 个: %r",
            len(dims), MAX_DIMENSIONS_PER_MEMORY, MAX_DIMENSIONS_PER_MEMORY, dims,
        )
        dims = dims[:MAX_DIMENSIONS_PER_MEMORY]
        _VIOLATION_COUNTER["dim_overflow"] += 1

    # T-201：类型 ↔ 维度映射硬约束（v007 提示词规则的代码兜底）
    dims, degraded = _enforce_type_dimension_rule(dims, memory_type, dimensions)
    if degraded:
        logger.warning(
            "L1 类型↔维度违规已降级：memory_type=%s → 维度修正为 %r（episodic 仅限动态维度）",
            memory_type, dims,
        )
        _VIOLATION_COUNTER["episodic_degraded"] += 1
    priority = item.get("priority", 50)
    try:
        priority = int(priority)
    except (TypeError, ValueError):
        priority = 50
    # 钳制 0-100
    priority = max(0, min(100, priority))
    time_velocity = item.get("time_velocity")
    if time_velocity not in VALID_TIME_VELOCITY:
        # 按维度默认回填：任一维度 dynamic → dynamic，否则 static
        dim_ids = {d["id"] for d in dimensions}
        dyn = any(d.get("time_velocity") == "dynamic" for d in dimensions
                  if d["id"] in dims)
        time_velocity = "dynamic" if dyn else "static"
    source_ids = item.get("source_message_ids", [])
    if not isinstance(source_ids, list):
        source_ids = []
    # ST-18 替代联动：透传 supersedes（str → [str]；list → 过滤非法项；缺省 → []）
    supersedes = item.get("supersedes")
    if isinstance(supersedes, str):
        supersedes = [supersedes] if supersedes.strip() else []
    elif isinstance(supersedes, list):
        supersedes = [s for s in supersedes if isinstance(s, str) and s.strip()]
    else:
        supersedes = []
    # T-136 原子事实三元组：容错校验（缺键/非字符串/空 → 丢弃该项；非 list → []）
    facts: list[dict] = []
    raw_facts = item.get("facts")
    if isinstance(raw_facts, list):
        for f in raw_facts:
            if not isinstance(f, dict):
                continue
            s = str(f.get("subject") or "").strip()
            p = str(f.get("predicate") or "").strip()
            o = str(f.get("object") or "").strip()
            if s and p and o:
                facts.append({"subject": s, "predicate": p, "object": o})
    content, forget = _enforce_forget_content(
        content=content,
        memory_type=memory_type,
        forget_raw=item.get("forget"),
    )
    if forget:
        # D-68：遗忘请求必须落专用类型，否则 dream / recall_aging 的「遗忘豁免」
        # （判 memory_type == "forget_request"）永远不会命中——豁免曾是死代码。
        memory_type = "forget_request"
    return {
        "content": content,
        "dimensions": [str(x) for x in dims],  # 归一化前的原始标签
        "memory_type": memory_type,
        "priority": priority,
        "time_velocity": time_velocity,
        "source_message_ids": source_ids,
        "supersedes": supersedes,
        "facts": facts,
        # ---- 2.0 schema（D-66）：缺省一律归一，不因字段缺失丢整条 ----
        "type": _normalize_fact_type(item.get("type"), memory_type, item.get("modality")),
        "subject": _normalize_subject(item.get("subject")),
        "certainty": _normalize_certainty(item.get("certainty")),
        "derivation": _normalize_enum(item.get("derivation"), VALID_DERIVATION, "fact"),
        "modality": _normalize_enum(item.get("modality"), VALID_MODALITY, "unknown"),
        # 2.1：先别名归一（skill_candidate→skill 等），不在六值内 → None（落 memory 池）
        "route": _norm_route(item.get("route")),
        "occurred_at": item.get("occurred_at") if isinstance(item.get("occurred_at"), str) else None,
        # D-68：遗忘请求的「忘了什么」必须可回溯——正文刻意不带 topic（写进正文会在
        # 检索/注入时重新浮现被忘内容），故 topic/kind 单独落列，别再丢在内存里。
        "forget": forget,
        "forget_topic": (forget or {}).get("topic"),
        "forget_kind": (forget or {}).get("kind"),
        # ---- 2.1 白名单九字段透传（D1：缺省键不产，None 语义字段保持 None）----
        **{k: item.get(k) for k in FIELDS_2_1 if item.get(k) is not None},
    }


# 对外统一名（2.0 护栏流水线；_validate_item 保留给旧调用点）
_parse_item = _validate_item


# ---------- T-485 解析层确定性兜底（v031 冒烟实证，2026-12-02） ----------
# 背景（tmp/eval_v031/smoke_v031.json）：q3s8 两个词法先验提示词治不了——
# ① 裸任务标题被写成已完成；② 单句多事实被强行合并成一个单元。
# 提示词管引导、代码管兜底：这里加两道**确定性**后处理，不引入任何 LLM 调用。

#: 任务标题动词（content 必须以这些词开头才可能是「裸任务标题」）
_TASK_TITLE_VERBS = ("完成", "实现", "修复", "解决", "对账", "收口")
#: 工单号（T-482 / B-257 / D-30；全角/半角括号不影响正文匹配）
_TICKET_NO_RE = re.compile(r"[TBD]-\d+")
#: 结果词白名单：出现任一即视为「已有结果/结论」，不再强制 planned。
#: 这是**词法**白名单，不做语义判断——「未通过」同样命中「通过」，
#: 故「完成 T-482：三次对照未通过，不切」保持原样（T-485 明确要求）。
_RESULT_WORD_RE = re.compile(
    # 结果词白名单。负向环视排除条件从句：「通过后/通过就/通过前」是条件不是结果；
    # 「不通过」仅当后接「就」时是条件，否则（如「三次对照不通过」）是结果。
    # 注意 (?![后就前]) 是字符类负向环视，不是字面序列——写 (?!后就前) 会形同虚设。
    r"已完成|已通过|未通过|实测|通过(?![后就前])|不通过(?!就)|passed|✅|已落地|已提交"
)

_TASK_PLANNED_NOTE = "task_planned_postprocess"
_MULTI_FACT_UNRESOLVED_NOTE = "multi_fact_unresolved"

#: 多事实连接词：出现任一才尝试拆分（避免把普通逗号句整片切开）
_MULTI_FACT_CONNECTOR_RE = re.compile(r"另外|还有|同时|也|以及|并修复|＋|\+")
#: 分句边界字符（中英文逗号/分号/句号/加号；括号内的不算，见 `_split_clauses`）
_CLAUSE_SEPS = "，,；;。＋+"
#: 拆出的子句去掉承接连词前缀（「另外还有4.9万条…」→「4.9万条…」）
_CLAUSE_LEAD_RE = re.compile(r"^(?:另外|还有|同时|此外|以及|并且|而且)\s*")
#: 独立谓词的词法信号（只求确定性，不求语言学完备；子句还须 ≥8 字）
_PREDICATE_RE = re.compile(
    r"完成|实现|修复|解决|对账|收口|构建|回填|通过|失败|落地|提交|核对|记账|部署|"
    r"更新|新增|删除|添加|移除|启动|停止|运行|测试|验证|检查|处理|支持|使用|"
    r"改成|改为|切换|切\s*active|有了|好了|计划|准备|需要|打算|未|待"
)

#: 拆句最短子句长度（T-485：<8 字视为信息不足，整条不拆转待审）
_MIN_CLAUSE_CHARS = 8


def _item_content(item: dict) -> str:
    """取待判定正文：校验后的 item 用 ``content``，原始 2.0 单元用 ``main_event.content``。"""
    raw = item.get("content")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    main = item.get("main_event")
    if isinstance(main, dict) and isinstance(main.get("content"), str):
        return str(main.get("content")).strip()
    return ""


def _append_note(item: dict, note: str) -> None:
    """追加 notes 标记（已有内容保留，不覆盖；重复标记幂等）。"""
    prev = str(item.get("notes") or "").strip()
    if note in prev:
        return
    item["notes"] = f"{prev} | {note}" if prev else note


def _enforce_task_planned(item: dict) -> dict:
    """裸任务标题强制 ``modality=planned``（T-485 实现一）。

    判据（纯词法、确定性）：
    1. content 以任务动词开头（完成/实现/修复/解决/对账/收口）；
    2. 含工单号 ``T-\\d+`` / ``B-\\d+`` / ``D-\\d+``（全角半角括号均适用）；
    3. 整句不含结果词（含「未通过」——它包含「通过」，词法白名单一律放过）。

    只强制 modality，不动 derivation：``VALID_DERIVATION`` 只有
    fact/reconstructed/inferred，没有 planned 合法值；硬塞非法值会被
    ``_normalize_enum`` 回落 fact，反而抹掉模型原值。

    防误伤（两条硬边界）：
    - 无工单号的一般陈述句（「我完成了晨跑五公里」）不动；
    - 已含结果词的标题（「完成 T-482：三次对照未通过」）不动。

    幂等：已是 planned 直接返回，拆句后再次经过本函数不会重复打标。
    """
    content = _item_content(item)
    if not content:
        return item
    if str(item.get("modality") or "").strip().lower() == "planned":
        return item
    if not content.startswith(_TASK_TITLE_VERBS):
        return item
    if not _TICKET_NO_RE.search(content):
        return item
    if _RESULT_WORD_RE.search(content):
        return item
    item["modality"] = "planned"
    # 标记（route_reason 是 2.0 既有字段；不新建落库列，避免白名单四连锁）
    item["route_reason"] = item.get("route_reason") or _TASK_PLANNED_NOTE
    logger.info("T-485 裸任务标题强制 planned: %s", content[:60])
    return item


def _split_unit(item: dict, content: str) -> dict:
    """按子句复制出一个独立单元（T-485 实现二）。

    - 除 content 外字段照复制（route/dimensions 不在本层动，分流派生交给
      route_derive 层）；
    - occurred_at 保持原值（同一句里的事实共享时间锚）；
    - facts 不复制（原三元组属于合并句，拆开后无法确定归属；保留会重复计入）；
    - ``l2_facts_json`` 是 facts 的序列化镜像，同步清空；
    - ``_l2_unit`` 是原单元建边用的 ephemeral 元数据，拆分后不再对应原单元，
      保留会在 L3 建出错误 belongs_to/causes 边，故丢弃。
    """
    new = copy.deepcopy(item)
    if isinstance(new.get("content"), str) or "main_event" not in new:
        new["content"] = content
    main = new.get("main_event")
    if isinstance(main, dict):
        main["content"] = content
    new["facts"] = []
    new.pop("l2_facts_json", None)
    # W01 单元上下文键在 l2_edges.UNIT_META_KEY（ephemeral，仅进程内传递）：
    # 拆分后一条原单元对应多条记忆，保留会让 L3 按原 main_content 建错边，故丢弃。
    from sgme.engine.l2_edges import UNIT_META_KEY

    new.pop(UNIT_META_KEY, None)
    # 拆出的单条事实默认不进待审队列（needs_review 字段在 1.x item 里可能缺席，
    # 这里补齐 0 使拆分结果与 2.0 路径同形）
    new.setdefault("needs_review", int(item.get("needs_review") or 0))
    return new


def _split_clauses(content: str) -> list[str]:
    """按**顶层**分句边界切分（括号内的逗号不是边界，避免误拆补充说明）。

    实测（v031 冒烟 ERR-MERGE-4IN1 第二单元）：
    「还有4.9万条向量待回填（计划，尚未执行）」按裸正则切会把括号里的逗号
    当成边界，切出 5 字的残句 → 误判 needs_review。括号内的逗号属于同一事实
    的补充说明，必须在深度 0 才切。
    """
    out: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in content:
        if ch in "（(【[":
            depth += 1
        elif ch in "）)】]":
            depth = max(0, depth - 1)
        if ch in _CLAUSE_SEPS and depth == 0:
            out.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    out.append("".join(buf))
    return [p for p in (part.strip() for part in out) if p]


def _split_multi_fact(item: dict) -> list[dict]:
    """单句多事实按分句拆分；拆不干净则打 ``needs_review=1``（T-485 实现二）。

    规则：
    - content 含连接词（另外/还有/同时/也/以及/并修复/＋/+）才尝试；
    - 按标点/加号切分句，每个子句须 ≥8 字且含独立谓词词法信号；
    - 全部合格 → 拆成多个单元，origin 丢弃（所有子句都被新单元覆盖）；
    - 任一子句不合格 → 不拆，原 item 标 needs_review=1 + notes 记
      ``multi_fact_unresolved``，进 D-30 待审队列（不丢、不进主注入）。

    边界：连接词只出现在**单子句内部**（如「L3记账修复也好了」的「也」、
    「完成文档核对并修复12处」的「并修复」）时，没有可确定的分句边界，
    不视为合并多事实——除非存在强分隔符「＋/+」，那本身就是显式分隔。

    幂等：拆出的子句已去掉承接连词前缀；单子句再进本函数不会重复拆。
    """
    content = _item_content(item)
    if not content or not _MULTI_FACT_CONNECTOR_RE.search(content):
        return [item]
    clauses = [
        _CLAUSE_LEAD_RE.sub("", part.strip()).strip(" ：:、")
        for part in _split_clauses(content)
    ]
    clauses = [c for c in clauses if c]
    if len(clauses) < 2:
        # 没有分句边界：强分隔符（＋/+）出现却切不出两段 → 拆不了，转待审；
        # 否则只是单句里带了「也/并修复」，不是合并多事实，不动。
        if not re.search(r"[＋+]", content):
            return [item]
        item["needs_review"] = 1
        _append_note(item, _MULTI_FACT_UNRESOLVED_NOTE)
        logger.info("T-485 单句多事实无法拆分，转待审: %s", content[:60])
        return [item]
    bad = [c for c in clauses if len(c) < _MIN_CLAUSE_CHARS or not _PREDICATE_RE.search(c)]
    if bad:
        item["needs_review"] = 1
        _append_note(item, _MULTI_FACT_UNRESOLVED_NOTE)
        logger.info(
            "T-485 单句多事实无法拆分（子句过短/无谓词 %d/%d），转待审: %s",
            len(bad), len(clauses), content[:60],
        )
        return [item]
    units = [_split_unit(item, clause) for clause in clauses]
    logger.info("T-485 单句多事实拆分 %d → %d 条: %s", len(clauses), len(units), content[:60])
    return units


def _postprocess_items(items: list[dict]) -> list[dict]:
    """对解析结果跑 T-485 两道确定性后处理（先强制 planned，再拆多事实）。

    顺序有意：先定任务标题的 modality，拆分出的单元复制该值——避免拆完再判
    时子句前缀（「另外还有…」）破坏任务句式匹配。
    """
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        _enforce_task_planned(item)
        out.extend(_split_multi_fact(item))
    return out


def parse_extraction_output(text: str, dimensions: list[dict]) -> list[dict]:
    """解析 L1 输出为记忆列表。

    严格 JSON 数组 + 字段校验。失败抛 RefineError。
    语言判定不在这里做：块级守门（`_lang_mismatch`）与逐条剔除
    （`_drop_lang_drift_items`）都在提取链里、按「重试优先」的顺序执行。

    T-485：校验通过后跑 `_postprocess_items`（裸任务标题强制 planned +
    单句多事实拆分/待审），两道都是纯规则、零 LLM。
    """
    try:
        data = _extract_json_array(text)
    except (json.JSONDecodeError, ValueError) as e:
        raise RefineError(f"JSON 解析失败: {e}") from e
    result = []
    for item in data:
        v = _parse_item(item, dimensions)
        if v is not None:
            result.append(v)
    return _postprocess_items(result)


#: L0 会话文本里的工具段（`# <ts> tool` 起，到下一个 `# <ts> <role>` 之前）
#: 会话文本里的段头两种形态都要认：
#:   ① L0 原件 `# <ts> <role>`
#:   ② 提炼侧 `_format_conversation` 生成的 `[msg#N] <ts> <role>:`
_TOOL_HEAD_RE = re.compile(r"^(?:# \S+ (?P<r1>user|assistant|tool)\s*$|\[msg#\d+\] \S+ (?P<r2>user|assistant|tool):)")


def _human_text(text: str) -> str:
    """去掉工具段的会话正文（判语言只看人和助手说了什么）。

    2026-10-31 实测教训：整段文本判语言时，工具回执里的英文 JSON/路径/命令占比极高，
    中文会话会被判成「英文会话」，随后逐条丢中文记忆（首轮全量 100 个文件丢了 86 条）。
    ⚠️ 段头格式**两种都要认**——只认 L0 的 `# <ts> tool` 不认提炼侧的 `[msg#N] … tool:`，
    结果就是剥不掉工具段、判据形同虚设（第一次修复就踩了这个）。
    """
    # 先剥代码块：assistant 消息里的 ``` 代码/JSON 同样是英文重灾区
    text = re.sub(r"```[\s\S]*?```", "", text or "")
    out: list[str] = []
    skipping = False
    for line in (text or "").splitlines():
        m = _TOOL_HEAD_RE.match(line.strip())
        if m:
            role = m.group("r1") or m.group("r2")
            skipping = role == "tool"
            if skipping:
                continue
        if skipping:
            continue
        out.append(line)
    return "\n".join(out)


#: 会话段头（三种形态都要认）：
#:   ① L0 原件 `# <ts> <role>`
#:   ② 提炼侧 `[msg#N] <ts> <role>:`
#:   ③ 纯文本 `user:` / `user：`（历史测试与手工副本）
_USER_HEAD_RE = re.compile(
    r"^(?:# \S+ (?P<r1>user|assistant|tool)\s*$"
    r"|\[msg#\d+\] \S+ (?P<r2>user|assistant|tool):"
    r"|(?P<r3>user|assistant|tool)\s*[:：])(?P<rest>.*)$"
)


def _user_text(text: str) -> str:
    """只取 **user 消息**正文（判会话语言用）。

    2026-11-30 实测事故：S3 纯中文会话被 `_is_english_session` 判成英文，日志连报
    3 次「语言漂移」。根因是旧实现把 assistant 回复里的英文代码/路径/JSON 一起算
    占比——助手常用英文写工具说明，它不是「这场会话在用什么语言说话」的证据。
    用 user 消息主体语言判定：中文占比高即判中文。
    代码块先剥：用户粘贴的英文代码不能改判会话语言。
    """
    text = re.sub(r"```[\s\S]*?```", "", text or "")
    out: list[str] = []
    current: str | None = None
    for line in text.splitlines():
        m = _USER_HEAD_RE.match(line.strip())
        if m:
            current = m.group("r1") or m.group("r2") or m.group("r3")
            rest = (m.group("rest") or "").strip()
            if current == "user" and rest:
                out.append(rest)
            continue
        if current == "user":
            out.append(line)
    return "\n".join(out)


def _session_lang_text(text: str) -> str:
    """判语言用的正文：优先 user 消息；解析不到段头时退回人话全文（兼容旧调用）。"""
    user = _user_text(text)
    return user if user.strip() else _human_text(text)


def _is_english_session(text: str) -> bool:
    """会话是否「英文为主」——按 **user 消息主体语言** 判定（2026-11-30 修正）。

    判据：
    - 汉字数 ≥ 英文词数（且确有汉字）→ 中文主体，直接判 False——中文会话里夹
      FastAPI/SQLite 这类英文术语不等于英文会话；
    - 否则要求拉丁字母 ≥ 100 且 ≥ 汉字数×2 → 英文；短文本不下结论。
    """
    human = _session_lang_text(text)
    if not human.strip():
        return False
    cjk = sum(1 for ch in human if "\u4e00" <= ch <= "\u9fff")
    latin_words = len(re.findall(r"[A-Za-z]+", human))
    if cjk and cjk >= latin_words:
        return False
    latin = sum(1 for ch in human if ch.isascii() and ch.isalpha())
    return latin >= 100 and latin >= cjk * 2


def _drop_lang_drift_items(
    memories: list[dict], session_text: str, *, drop: bool = False,
) -> list[dict]:
    """语言漂移处理：**默认只告警不丢**（2026-10-31 用户定：宁可留错，不要悄悄丢）。

    放在块级重试**之后**执行：先给整块一次「按原文语言重写」的机会。

    为什么默认不丢：判会话语言靠字符占比，中文技术会话里夹着大量英文代码/路径/JSON，
    极易被判成英文会话，随后把纯中文记忆逐条扔掉——实测两轮全量分别丢了 23 和 86 条，
    丢的全是踩坑与根因。检索侧是语言无关的，留一条中文记忆的代价远小于丢一条。
    """
    if not memories or not _is_english_session(session_text):
        return memories
    kept: list[dict] = []
    for m in memories:
        if _item_lang_drift(m, True):
            if drop:
                _VIOLATION_COUNTER["lang_drift_dropped"] += 1
                logger.warning(
                    "L1 语言漂移逐条丢弃（英文会话）：%r", str((m or {}).get("content"))[:60]
                )
                continue
            _VIOLATION_COUNTER["lang_drift_kept"] = _VIOLATION_COUNTER.get("lang_drift_kept", 0) + 1
            logger.info(
                "L1 语言漂移（英文会话里出现中文条目，已保留）：%r", str((m or {}).get("content"))[:60]
            )
        kept.append(m)
    return kept


# ---------- 完整 L1 提取 ----------

# 消息块正则：`# <ts> <role>` 行开头（L0 文件格式）
_MSG_RE = re.compile(r"^# \S+ (user|assistant|tool)\n", re.MULTILINE)


def chunk_messages_by_turn(
    messages: list,
    chunk_size: int = 6000,
    min_chunk: int | None = None,
    *,
    hard_split: bool = True,
    overhead: int = 200,
) -> list[list]:
    """按回合语义分块（2026-08-06 新增，替代纯长度切块）。

    问题：固定字符切块即使按消息边界切，也会把「user 问题 + assistant 回答」
    拆到不同块，模型看到半截上下文，提取的记忆无效。

    方案（区间自适应，甜点区精测 4500~5500 / 峰值 5000）：
    - 回合 = 一条 user 消息 + 其后所有 assistant/tool 消息（直到下一条 user）
    - 以回合为最小单元，**区间自适应填充**：累积到下界 min_chunk 后，
      若下一个回合放不下（会超上界 chunk_size）才落块
    - 效果：块大小落在 [min_chunk, chunk_size] 区间，既不过碎也不吞尾巴
    - 单回合超上界时独立成块（不截断，宁大勿碎）
    - 无 user 消息的会话（系统生成）按条数 20 条/块兜底
    - **计量口径 = 格式化后字符**（含 [msg#] 头/前缀/换行，与 refine._format_conversation
      及甜点区测试一致；纯 content 计量会低估 ~30-40 字符/条，导致实际块偏大）

    返回消息块列表（每块内部语义完整）。
    """
    if not messages:
        return []

    if min_chunk is None:
        min_chunk = max(1000, int(chunk_size * 0.9))  # 默认下界 = 上界 90%

    def _size(msgs: list) -> int:
        """格式化后字符数（与 _format_conversation 输出一致）。"""
        total = 0
        for m in msgs:
            header = f"[msg#{getattr(m, 'seq', '')}] {getattr(m, 'timestamp', '')} {getattr(m, 'role', '')}:"
            total += len(header) + 4 + len(getattr(m, "content", "") or "")  # 2空格前缀 + 2换行
        return total

    # 1. 组装回合
    turns: list[list] = []
    current: list = []
    for m in messages:
        role = getattr(m, "role", "")
        if role == "user" and current:
            turns.append(current)
            current = []
        current.append(m)
    if current:
        turns.append(current)

    # 纯 assistant/tool 会话（无 user 头）：按条数兜底
    has_user = any(getattr(m, "role", "") == "user" for m in messages)
    if not has_user:
        # T-503：兜底后**仍要过超限拆分**——旧实现这里直接 return，
        # 无 user 的长会话（工具流水 / 子代理回执）整块绕过硬切、照样撑爆窗口。
        chunks: list[list] = [messages[i:i + 20] for i in range(0, len(messages), 20)]
    else:
        # 2. 区间自适应填充（不拆回合）
        chunks = []
        cur_chunk: list = []
        cur_size = 0
        for turn in turns:
            turn_size = _size(turn)
            # 已到下界 且 当前块加不下这个回合（会超上界）→ 落块
            if cur_chunk and cur_size >= min_chunk and cur_size + turn_size > chunk_size:
                chunks.append(cur_chunk)
                cur_chunk = []
                cur_size = 0
            cur_chunk.extend(turn)
            cur_size += turn_size
        if cur_chunk:
            chunks.append(cur_chunk)

    # 3. 超限单块拆分（T-503：硬切 + 重叠修复；hard_split=False 逐字节回退旧实现）
    final: list[list] = []
    for c in chunks:
        size = _size(c)
        if size > chunk_size * 1.5:
            final.extend(
                _split_oversized(c, chunk_size, hard_split=hard_split, overhead=overhead)
            )
        else:
            final.append(c)
    return final


#: T-503：单条消息硬切的分段标记（落在消息边界，不进记忆正文）
_HARD_SPLIT_HEAD = "（接上块）…"
_HARD_SPLIT_TAIL = "…（续下块）"

#: 硬切时向前找标点的最大回溯窗口（字符）
_HARD_SPLIT_BACKTRACK = 200

#: 硬切段长下限（防病态 chunk_size 切成碎片）
_HARD_SPLIT_MIN_SEG = 200


def _fmt_size_one(m) -> int:
    """单条消息格式化后字符数（与 ``chunk_messages_by_turn._size`` 同口径）。"""
    header = (
        f"[msg#{getattr(m, 'seq', '')}] {getattr(m, 'timestamp', '')} "
        f"{getattr(m, 'role', '')}:"
    )
    return len(header) + 4 + len(getattr(m, "content", "") or "")


def _hard_split_text(text: str, limit: int) -> list[str]:
    """按字符切分单条超长消息（T-503 缺陷 A 的修法）。

    - 优先在换行/句末标点处切（最多回溯 ``_HARD_SPLIT_BACKTRACK`` 字符）
    - 首/末段各预留标记位，保证每段（含标记）≤ ``limit``
    - **不丢字符**：去掉标记后拼接与原文逐字相等
    """
    text = text or ""
    floor = _HARD_SPLIT_MIN_SEG * 2
    limit = max(floor, int(limit or 0))  # 病态配置兜底，避免切成碎片
    budget = max(_HARD_SPLIT_MIN_SEG, limit - len(_HARD_SPLIT_HEAD) - len(_HARD_SPLIT_TAIL))
    out: list[str] = []
    start, n = 0, len(text)
    while start < n:
        end = min(n, start + budget)
        if end < n:
            window_start = max(start, end - _HARD_SPLIT_BACKTRACK)
            window = text[window_start:end]
            cut = -1
            for token in ("\n", "。", "！", "？", "；", ". ", "; "):
                pos = window.rfind(token)
                if pos >= 0:
                    cut = max(cut, pos + len(token))
            if cut > 0:
                end = window_start + cut
        seg = text[start:end]
        if start > 0:
            seg = _HARD_SPLIT_HEAD + seg
        if end < n:
            seg = seg + _HARD_SPLIT_TAIL
        out.append(seg)
        start = end
    return out or [""]


def _split_oversized(
    messages: list,
    chunk_size: int,
    *,
    hard_split: bool = True,
    overhead: int = 200,
) -> list[list]:
    """超长块保底拆分（T-503 重写）。

    ``hard_split=False`` → **逐字节回退**到旧实现（事故应急闸）。

    开启时修两处：
      - **缺陷 A**：单条消息格式化后 > ``chunk_size - overhead`` → 按字符硬切成多段，
        每段独立成块（旧实现 ``cur`` 为空时判断短路，单条整条进块 → 撑爆窗口）
      - **缺陷 B**：重叠只在「上一条 + 本条仍放得下」时保留
        （旧实现无条件保留上一条，大条叠加使块体积再翻倍）

    计量口径统一为**格式化后字符**（与 ``chunk_messages_by_turn._size`` 一致），
    避免 raw/格式化两套口径差出来的「边界超限」。
    """
    if not hard_split:
        return _split_oversized_legacy(messages, chunk_size)

    overhead = max(0, int(overhead or 0))
    limit = max(_HARD_SPLIT_MIN_SEG, chunk_size - overhead)
    chunks: list[list] = []
    cur: list = []
    cur_size = 0
    for m in messages:
        text = getattr(m, "content", "") or ""
        if len(text) > limit:
            # 缺陷 A：单条超限 → 硬切。先落掉已累积的块（否则丢消息）
            if cur:
                chunks.append(cur)
                cur, cur_size = [], 0
            for seg in _hard_split_text(text, limit):
                clone = copy.copy(m)
                clone.content = seg
                chunks.append([clone])
            continue
        one = _fmt_size_one(m)
        if cur and cur_size + one > chunk_size:
            chunks.append(cur)
            last = cur[-1]
            last_one = _fmt_size_one(last)
            if last_one + one <= chunk_size:
                cur, cur_size = [last], last_one  # 放得下才重叠
            else:
                cur, cur_size = [], 0
        cur.append(m)
        cur_size += one
    if cur:
        chunks.append(cur)
    return chunks


def _split_oversized_legacy(messages: list, chunk_size: int) -> list[list]:
    """旧实现（2026-12-09 之前）：raw 计量 + 无条件重叠。

    仅作 ``hard_split=False`` 的逐字节回退闸保留（T-503 应急开关），**勿新增调用**。
    """
    chunks: list[list] = []
    cur: list = []
    cur_size = 0
    for m in messages:
        size = len(getattr(m, "content", "") or "")
        if cur and cur_size + size > chunk_size:
            chunks.append(cur)
            # 重叠：保留当前块最后 1 条消息
            cur = [cur[-1]] if cur else []
            cur_size = sum(len(getattr(x, "content", "") or "") for x in cur)
        cur.append(m)
        cur_size += size
    if cur:
        chunks.append(cur)
    return chunks


def chunk_conversation(
    conversation: str,
    chunk_size: int = 8000,
    overlap: int = 1500,
) -> list[str]:
    """按消息边界分块（L1 输入长度甜点区 6-8K 字符，2026-08-04 实测）。

    - 块间重叠 overlap 字符（防切碎话题）
    - 严格在消息边界切分（# ts role 行），不在消息中间断开
    - 单条消息超过 chunk_size 时单独成块（不截断）
    - 返回块列表（按顺序）
    """
    if len(conversation) <= chunk_size:
        return [conversation]

    # 切出消息起点（行号）
    starts = [m.start() for m in _MSG_RE.finditer(conversation)]
    if not starts:
        # 无标准消息结构 → 直接按字符硬切（兜底）
        return [
            conversation[i:i + chunk_size]
            for i in range(0, len(conversation), chunk_size)
        ]

    chunks: list[str] = []
    seg_start = 0
    while seg_start < len(conversation):
        limit = seg_start + chunk_size
        if limit >= len(conversation):
            chunks.append(conversation[seg_start:])
            break
        # 找 limit 前最后一个消息起点（tail）：用 bisect 思路线性扫
        tail = None
        for s in starts:
            if seg_start < s <= limit:
                tail = s
            elif s > limit:
                break
        if tail is None:
            # 段内无新消息起点 → 若 seg_start 本身是消息头（超长消息），完整保留到下一条消息
            if seg_start in starts:
                nxt = next((s for s in starts if s > seg_start), len(conversation))
                chunks.append(conversation[seg_start:nxt])
                seg_start = nxt
            else:
                # 非消息头起点（理论上不达）→ 硬切到 limit，保证前进
                chunks.append(conversation[seg_start:limit])
                seg_start = limit
            continue
        chunks.append(conversation[seg_start:tail])
        # 下一块起点：tail 回退 overlap（取 <= tail-overlap 的最近消息起点）
        overlap_target = tail - overlap
        next_start = tail
        for s in starts:
            if s < seg_start:
                continue
            if s <= overlap_target:
                next_start = s
            else:
                break
        seg_start = next_start
        # 防死循环：必须严格前进（next_start 至少 > seg_start 旧值）
        if seg_start >= tail:
            seg_start = tail
    return chunks


def chunk_sha(chunk: str) -> str:
    """块内容指纹（sha256[:16]）：同一块在重跑/跨文件复现时可辨识（D-80，2026-11-06）。"""
    return hashlib.sha256((chunk or "").encode("utf-8")).hexdigest()[:16]


def llm_fingerprint(llm_cfg: dict) -> str:
    """模型链指纹：链头 provider/model + max_tokens 归一化哈希（D-80，2026-11-06）。

    D-80 决策：块级缓存必须绑定模型——换模型后若仍读旧结果，故障会被缓存掩盖。
    """
    chain = (((llm_cfg or {}).get("chains") or {}).get("refinement") or [])
    head = (chain[0] if chain else {}) or {}
    fp_fields = {
        "provider": head.get("provider"),
        "model": head.get("model"),
        "max_tokens": (llm_cfg or {}).get("max_tokens"),
    }
    # T-447②：思考预算策略属于模型行为，换策略必须换缓存指纹；云端节点没有
    # 该键时不写入，保持历史指纹稳定（不让已有块缓存整体失效）。
    if head.get("thinking_budget") is not None:
        fp_fields["thinking_budget"] = head.get("thinking_budget")
    raw = json.dumps(fp_fields, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


#: 提示词 token 估算口径（T-447①）：v026 空模板 15,587 字符 → 实测 prompt_tokens
#: ≈10,404（2026-11-24 探针 JSON），即 ≈1.5 字符/token。用固定 1.5 比按字符数/4
#: 保守，宁可多分几块也不让 16K ctx 再 panic。
DEFAULT_CHARS_PER_TOKEN = 1.5


def estimate_tokens(text: str, chars_per_token: float = DEFAULT_CHARS_PER_TOKEN) -> int:
    """按字符数保守估算 token（向上取整；1.5 字符/token 为 v026 实测口径）。"""
    ratio = float(chars_per_token) if chars_per_token else DEFAULT_CHARS_PER_TOKEN
    return max(1, math.ceil(len(text or "") / ratio))


def fit_chunk_size_for_context(
    chunk_size: int,
    context_window: int | None,
    output_tokens: int | None = None,
    prompt_tokens: int | None = None,
    *,
    safety_tokens: int = 1024,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
    min_chunk_size: int = 3000,
) -> int:
    """纯函数：按上下文窗口把块长压到放得下的尺寸（只降不升）。

    公式：``(ctx - prompt - output - safety) × chars_per_token``；结果钳到
    ``[min_chunk_size, chunk_size]``。ctx 缺失/非法 → 原样返回（零行为变化）。
    """
    base = int(chunk_size)
    if not isinstance(context_window, int) or isinstance(context_window, bool) or context_window <= 0:
        return base
    floor = max(1, min(int(min_chunk_size), base))
    available = (
        int(context_window)
        - int(output_tokens or 0)
        - int(prompt_tokens or 0)
        - int(safety_tokens or 0)
    )
    if available <= 0:
        return floor
    ratio = float(chars_per_token) if chars_per_token else DEFAULT_CHARS_PER_TOKEN
    max_chars = int(available * ratio)
    return max(floor, min(base, max_chars))


def _head_llm_node(llm_cfg: dict) -> dict:
    """取 refinement 链头节点（缺链/空链 → 空 dict）。"""
    chain = (((llm_cfg or {}).get("chains") or {}).get("refinement") or [])
    return (chain[0] if chain else {}) or {}


def fit_chunk_size_to_context(
    chunk_size: int,
    llm_cfg: dict,
    dimensions: list[dict] | None = None,
    bucket_ctx: BucketCtx | None = None,
    fit_cfg: dict | None = None,
) -> int:
    """按链首 provider 的 context_window + 实际提示词体积配平块长（T-447①）。

    - ``fit_cfg`` 来自 ``l2_extraction.context_fit``；enabled=false → 原样返回；
    - 提示词体积用**当前实际钉版模板**渲染空会话估算（不拍常量，换版自动跟）；
    - 渲染失败 → 退回原块长（宁可保持现状，也不用 0 估算放行超大块）。
    """
    base = int(chunk_size)
    cfg = fit_cfg if isinstance(fit_cfg, dict) else {}
    if cfg.get("enabled") is False:
        return base
    head = _head_llm_node(llm_cfg)
    ctx = head.get("context_window")
    if not isinstance(ctx, int) or isinstance(ctx, bool) or ctx <= 0:
        return base
    output_tokens = head.get("max_tokens")
    if not isinstance(output_tokens, int) or isinstance(output_tokens, bool):
        rules_ctx = ((llm_cfg or {}).get("rules") or {}).get("context") or {}
        output_tokens = int(rules_ctx.get("reserved_output") or 4096)
    prompt_tokens = 0
    if dimensions:
        try:
            pv = PromptStore().get("l1_extraction", bucket_ctx)
            probe = _render_extraction_text(pv.text, "", dimensions, "", chunk_time="2000-01-01T00:00:00Z")
            prompt_tokens = estimate_tokens(probe, cfg.get("chars_per_token") or DEFAULT_CHARS_PER_TOKEN)
        except Exception as e:  # noqa: BLE001 - 估算失败不应阻塞提炼
            logger.warning("L1 上下文配平估算失败（保持原块长）: %s", e)
            return base
    safety = cfg.get("safety_tokens")
    if not isinstance(safety, int) or isinstance(safety, bool) or safety < 0:
        safety = 1024
    floor = cfg.get("min_chunk_size")
    if not isinstance(floor, int) or isinstance(floor, bool) or floor < 1:
        floor = 3000
    fitted = fit_chunk_size_for_context(
        base,
        context_window=ctx,
        output_tokens=output_tokens,
        prompt_tokens=prompt_tokens,
        safety_tokens=safety,
        chars_per_token=cfg.get("chars_per_token") or DEFAULT_CHARS_PER_TOKEN,
        min_chunk_size=floor,
    )
    if fitted != base:
        logger.info(
            "L1 分块按上下文配平: %d → %d 字符（ctx=%d, prompt≈%d tok, output=%d tok）",
            base, fitted, ctx, prompt_tokens, output_tokens,
        )
    return fitted


def _llm_cfg_with_thinking_budget(llm_cfg: dict, chunk: str) -> tuple[dict, int | None]:
    """按块长算思考预算并写进链头节点的请求参数（T-447②）。

    只有链头带 ``thinking_budget`` 策略（本地档 build_local_llm_cfg 挂的）才注入；
    云端链没有该键 → 原样返回，请求体零变化。返回 (llm_cfg, budget)。
    """
    head = _head_llm_node(llm_cfg)
    policy = head.get("thinking_budget")
    if not isinstance(policy, dict):
        return llm_cfg, None
    budget = local_tier.thinking_budget_for_chars(
        len(chunk or ""), policy, head.get("max_tokens"),
    )
    if budget is None:
        return llm_cfg, None
    out = copy.deepcopy(llm_cfg)
    _head_llm_node(out)["thinking_budget"] = budget
    return out, budget


def _extract_chunk_with_retry(
    chunk: str,
    dimensions: list[dict],
    llm_cfg: dict,
    *,
    client=None,
    bucket_ctx: BucketCtx | None = None,
    mem_conn: sqlite3.Connection | None = None,
    sunk_refs_text: str = "",
    retry_times: int = 2,
    backoff_s: float = 5.0,
    label: str = "L1 块",
    cache_enabled: bool = False,
    cache_store_empty: bool = False,
    chunk_index: int = 0,
    chunk_time: str | None = None,
    empty_retry_max_attempts: int | None = None,
    fallback_llm_cfg: dict | None = None,
    fallback_max_attempts: int = 3,
    card_contract_enabled: bool = False,
    refine_cfg: dict | None = None,
):
    """单块提炼 + 退避重试（2026-11-03）。

    限流/网络抖动是**瞬时**的：同一轮内退避重试，比「跳过整块、等下一轮整份
    重跑」划算得多——实测 agnes 免费档限流时单块失败率 30%，重试 2 次能救回
    绝大多数。重试耗尽仍失败才抛 ``RefineError``，由调用方计入失败块。

    退避按 ``backoff_s × 第几次`` 线性递增（第 1 次 5s、第 2 次 10s）。

    ``empty_retry_max_attempts``：透传到单块循环的「空结果」重试上限（缺口三：
    本地档可配 1 只问一次；None = 现行 3 次）。

    ``fallback_llm_cfg``（2026-11-30 可选开关）：本地档某块重试耗尽仍为空 /
    解析失败时，用云端 refinement 链**仅重跑该块**。None（默认）= 现行
    「本地链尾部不追加云端兜底」行为，零行为变化、零云端调用。
    ``fallback_max_attempts``：回退的有界重试预算（默认 3，有效 1..3）。
    """
    times = max(0, int(retry_times))
    last_err: RefineError | None = None
    # 回退事件里的 attempts：本块本地实际 LLM 调用轮数（跨外层块级重试累计）
    attempt_log: list[int] = []
    for attempt in range(times + 1):
        try:
            result = _extract_memories_chunk(
                chunk, dimensions, llm_cfg, client=client,
                bucket_ctx=bucket_ctx, mem_conn=mem_conn,
                sunk_refs_text=sunk_refs_text,
                cache_enabled=cache_enabled,
                cache_store_empty=cache_store_empty,
                chunk_index=chunk_index,
                chunk_time=chunk_time,  # 2.1 §7.4 块级时间锚：v027+ 模板含 {{chunk_time}}，漏传即整块渲染失败（2026-11-25 生产实锤修复）
                empty_retry_max_attempts=empty_retry_max_attempts,
                attempt_log=attempt_log,
                card_contract_enabled=card_contract_enabled,
                refine_cfg=refine_cfg,
            )
        except RefineError as e:
            last_err = e
            if attempt < times:
                wait_s = backoff_s * (attempt + 1)
                logger.warning("%s 第 %d 次失败，%.1fs 后重试: %s",
                               label, attempt + 1, wait_s, e)
                time.sleep(wait_s)
            continue
        # 空结果：本地已按 empty_retry_max_attempts 重试耗尽 → 仅该块回退云端
        # 契约通道的空产出是**合法结果**（三空数组已解析成功），不回退云端。
        if not result[0] and fallback_llm_cfg is not None and not card_contract_enabled:
            fb = _try_cloud_fallback(
                chunk, dimensions, fallback_llm_cfg, local_llm_cfg=llm_cfg,
                client=client, bucket_ctx=bucket_ctx, mem_conn=mem_conn,
                sunk_refs_text=sunk_refs_text,
                cache_enabled=cache_enabled, cache_store_empty=cache_store_empty,
                chunk_index=chunk_index, chunk_time=chunk_time,
                attempts=len(attempt_log),
                max_attempts=fallback_max_attempts,
                card_contract_enabled=card_contract_enabled,
                refine_cfg=refine_cfg,
            )
            if fb is not None:
                return fb
            # 云端也空/失败：保持本地空结果（与开关关闭时同口径，不额外抛错）
        return result
    # 本地重试耗尽（解析失败 / 提供商空响应等）→ 回退云端（有界 max_attempts）；
    # 本地模型不可达（LLMUnavailable）不回退：静默出网违反隐私承诺，维持延后语义。
    if fallback_llm_cfg is not None and not _is_llm_unavailable(last_err):
        fb = _try_cloud_fallback(
            chunk, dimensions, fallback_llm_cfg, local_llm_cfg=llm_cfg,
            client=client, bucket_ctx=bucket_ctx, mem_conn=mem_conn,
            sunk_refs_text=sunk_refs_text,
            cache_enabled=cache_enabled, cache_store_empty=cache_store_empty,
            chunk_index=chunk_index, chunk_time=chunk_time,
            attempts=len(attempt_log),
            max_attempts=fallback_max_attempts,
            card_contract_enabled=card_contract_enabled,
            refine_cfg=refine_cfg,
        )
        if fb is not None:
            return fb
    raise last_err  # type: ignore[misc]


def _tag_chunk_ts(memories: list[dict], ts: str | None) -> None:
    """给块内记忆打上「所在块的最大消息时间」（D-26 兜底用，落库前会被剥掉）。

    2.0 提示词（v013 起）不再产出 source_message_ids，没有它就无法做精确的
    occurred_at 映射；本标记让归一化层退而用**块级会话时间**，而不是落库时刻。
    """
    if not ts:
        return
    for m in memories:
        m.setdefault("_chunk_ts", ts)


# ---------- §30 第 2 步：v030 卡片化写入契约（2026-12-03） ----------

#: 契约通道**缺省**钉用的提示词版本（v030 登记为 candidate，manifest active 仍 v029）。
#: 2026-12-14：允许 `refine.card_contract.prompt_version` 覆盖（见 card_contract_prompt_version），
#: 否则 v033/v035/v036 这批候选在任何环境下都换不上去。
CARD_CONTRACT_PROMPT_VERSION = "v030"


def card_contract_prompt_version(refine_cfg: dict | None = None) -> str:
    """卡片通道生效的提示词版本：配置覆盖优先，缺省回落到代码钉版。

    Args:
        refine_cfg: ``cfg["refine"]`` 段（不是整份 cfg）。

    Returns:
        版本号字符串（如 ``v030`` / ``v036``）。空串、非 str、缺段一律回落，
        保证旧配置行为字节不变。
    """
    cc = (refine_cfg or {}).get("card_contract") if isinstance(refine_cfg, dict) else None
    if isinstance(cc, dict):
        raw = cc.get("prompt_version")
        if isinstance(raw, str):
            v = raw.strip()
            if v:
                return v
    return CARD_CONTRACT_PROMPT_VERSION


def _card_contract_bucket_ctx(
    bucket_ctx: BucketCtx | None,
    version: str | None = None,
) -> BucketCtx:
    """复制调用方上下文并叠加卡片契约钉版（**绝不就地改**传入的 overrides 对象）。

    契约通道要求输出三数组结构，只能配契约模板；A/B / 本地档钉版等既有语义
    在副本上保留，仅覆盖 ``l1_extraction`` 一项。

    version: 生效版本（缺省 = ``CARD_CONTRACT_PROMPT_VERSION``）；由
    :func:`card_contract_prompt_version` 从 ``refine.card_contract.prompt_version``
    解析后传入，支持灰度换版。
    """
    base = bucket_ctx or BucketCtx()
    overrides = dict(base.overrides or {})
    overrides["l1_extraction"] = (version or CARD_CONTRACT_PROMPT_VERSION)
    return BucketCtx(bucket_key=base.bucket_key, overrides=overrides)


def _resolve_refine_cfg(
    llm_cfg: dict | None, refine_cfg: dict | None
) -> dict:
    """取 refine 段：显式参数 > ``llm_cfg["refine"]`` > 运行时配置（与 refine.py 同源）。

    绝大多数调用方（refine_file）直接把 cfg["refine"] 传进来；兜底只为
    直接调用 ``extract_memories`` 的脚本/测试，避免要求它们额外组装配置。
    """
    if isinstance(refine_cfg, dict):
        return refine_cfg
    if isinstance(llm_cfg, dict) and isinstance(llm_cfg.get("refine"), dict):
        return llm_cfg["refine"]
    try:
        from sgme.config import load_config

        return (load_config() or {}).get("refine") or {}
    except Exception:  # noqa: BLE001——配置读取失败按空段（开关即关），不阻塞提炼
        return {}


def _merge_card_contracts(parts: list[dict]) -> dict:
    """多块契约合并去重：patches 按 (card,slot,value)、stream 按 content、提名按 (kind,title)、
    项目卡补丁按 (project_id,slot_key,value)。

    为什么按值而非按块拼接：同一事实常被相邻块重复抽到（块重叠 1200 字）；
    不合并会让同一槽位/同一流水条在落库侧重复写一遍。值用 JSON 串归一
    （多值槽是列表，直接进 set 不可哈希）。保留**首次出现**的顺序。

    v034（D-100 / T-516 C2）：**project_patches 必须一起合并**——这里不认第四数组，
    多块文件在合并阶段就被丢干净，下游 `_persist_card_contract` 看不到任何项目卡 patch。
    """
    patches: list[dict] = []
    stream: list[dict] = []
    nominations: list[dict] = []
    project_patches: list[dict] = []
    seen_p: set[str] = set()
    seen_s: set[str] = set()
    seen_n: set[tuple[str, str]] = set()
    seen_proj: set[str] = set()
    for part in parts:
        if not isinstance(part, dict):
            continue
        for p in part.get("card_patches") or []:
            key = json.dumps(
                [p.get("card"), p.get("slot"), p.get("value")],
                ensure_ascii=False, sort_keys=True,
            )
            if key in seen_p:
                continue
            seen_p.add(key)
            patches.append(p)
        for s in part.get("stream") or []:
            key = str(s.get("content") or "")
            if key in seen_s:
                continue
            seen_s.add(key)
            stream.append(s)
        for n in part.get("nominations") or []:
            key = (str(n.get("kind") or ""), str(n.get("title") or ""))
            if key in seen_n:
                continue
            seen_n.add(key)
            nominations.append(n)
        for pp in part.get("project_patches") or []:
            key = json.dumps(
                [pp.get("project_id"), pp.get("slot_key"), pp.get("value")],
                ensure_ascii=False, sort_keys=True,
            )
            if key in seen_proj:
                continue
            seen_proj.add(key)
            project_patches.append(pp)
    return {
        "card_patches": patches,
        "stream": stream,
        "nominations": nominations,
        "project_patches": project_patches,
    }



def extract_memories(
    conversation: str | list[str],
    dimensions: list[dict],
    llm_cfg: dict,
    client=None,
    chunk_size: int | None = None,
    overlap: int | None = None,
    bucket_ctx: BucketCtx | None = None,
    mem_conn: sqlite3.Connection | None = None,
    sunk_refs_text: str = "",
    chunk_retry_times: int = 2,
    chunk_retry_backoff_s: float = 5.0,
    cache_enabled: bool = False,
    cache_store_empty: bool = False,
    chunk_ts: list[str | None] | None = None,
    empty_retry_max_attempts: int | None = None,
    fallback_llm_cfg: dict | None = None,
    fallback_max_attempts: int = 3,
    card_contract_enabled: bool = False,
    refine_cfg: dict | None = None,
) -> tuple[list[dict], str, dict]:
    """完整 L1 提取：render → call_with_fallback → parse。

    - conversation 可传字符串（内部按消息边界分块）或**预分块列表**
      （2026-08-06：refine.py 已按回合语义预分块，直接逐块提炼，不再二次切分）
    - 长会话按消息边界分块（甜点区 8K），每块独立提炼后合并去重
    - 单块 JSON 坏输出重试 1 次（重问 LLM）；**空结果（输出 `[]`）也加提示重试 1 次**，
      仍空则按空块正常返回（2026-09-11：本地模型 12.6% 的块静默空产出，曾致答案块丢失）
    - 再失败 → RefineError
    - bucket_ctx：A/B 分流上下文（提炼链路传 file_id）；mem_conn 提供时逐块记录 refine_run
    - fallback_llm_cfg：本地档可选开关（2026-11-30）——某块空/解析失败时仅该块
      回退云端 refinement 链；None = 现行行为（零云端调用）。
      ``fallback_max_attempts`` = 回退的有界重试预算（默认 3，有效 1..3）。
    - ``card_contract_enabled``（§30 第 2 步，2026-12-03）：True = 每块钉 v030 并把
      LLM 输出按卡片契约解析，``meta["card_contract"]`` 挂三数组（多块合并去重），
      本函数返回的 memories 恒为 ``[]``（契约通道不产旧结构记忆）；False（默认）
      = 现 v029 链路字节不变。``refine_cfg`` 为 refine 段（读 card_contract.enabled），
      None 时回退 ``llm_cfg["refine"]`` / 运行时配置。
    - 返回 (记忆列表, provider_name, prompt_meta)
      prompt_meta = {"stage": "l1_extraction", "version": ..., "variant": ...}；
      分块混合版本时 version="chunked" 并附 chunks 明细；
      E5（2026-11-05）起恒带 l1_truncated_chunks（输出被 max_tokens 截断的块数，
      仅计量；单块路径由 _extract_memories_chunk 提供，多块路径此处合计）
    """
    if chunk_size is None:
        chunk_size = 8000
    if overlap is None:
        overlap = 1500
    retry_times = max(0, int(chunk_retry_times))
    # 2.1 §7.4：块级时间锚（UTC 归一后逐块透传给提示词渲染；C8：重试路径同样带锚）
    chunk_times = [_to_utc_z(t) for t in (chunk_ts or [])]

    if isinstance(conversation, list):
        # 预分块模式：调用方已按语义回合分块，直接逐块提炼
        chunks = conversation
        total_chars = sum(len(c) for c in chunks)
    else:
        chunks = chunk_conversation(conversation, chunk_size, overlap)
        total_chars = len(conversation)
    if len(chunks) == 1:
        # 单块同样退避重试：小文件一次抖动就整份判死最不划算（2026-11-03）
        memories, provider, meta = _extract_chunk_with_retry(
            chunks[0], dimensions, llm_cfg, client=client,
            bucket_ctx=bucket_ctx, mem_conn=mem_conn,
            sunk_refs_text=sunk_refs_text,
            retry_times=retry_times, backoff_s=chunk_retry_backoff_s,
            label="L1 单块",
            cache_enabled=cache_enabled,
            cache_store_empty=cache_store_empty,
            chunk_index=0,
            chunk_time=chunk_times[0] if chunk_times else None,
            empty_retry_max_attempts=empty_retry_max_attempts,
            fallback_llm_cfg=fallback_llm_cfg,
            fallback_max_attempts=fallback_max_attempts,
            card_contract_enabled=card_contract_enabled,
            refine_cfg=refine_cfg,
        )
        # 本地档长块静默空产出（2026-12-01，关闭云端回退的前置条件）：重试耗尽
        # 仍空 + 块长超「有意空」门槛 → 计块级失败，交上层闸门/补跑队列，不再静默
        # refined（此前空结果当合法产出，该块内容永久丢失；实测 12.6% 块静默空）。
        # 契约通道的 [] 是**已解析成功的合法产出**（三数组全空的空契约），跳过此判定。
        if (not memories and empty_retry_max_attempts is not None
                and not card_contract_enabled
                and len(chunks[0]) >= EMPTY_RETRY_MIN_CONV_CHARS):
            meta = dict(meta)
            meta["chunk_failures"] = 1
            meta["chunk_total"] = 1
            meta["chunk_failure_details"] = [{
                "index": 0,
                "chunk_sha": chunk_sha(chunks[0]),
                "text": chunks[0],
                "error": "empty_output（本地档长块静默空产出，重试已耗尽）",
            }]
            logger.warning("L1 单块空产出（本地档，%d 字符）：计块级失败，交补跑队列",
                           len(chunks[0]))
        _tag_chunk_ts(memories, chunk_ts[0] if chunk_ts else None)
        return memories, provider, meta

    # 多块：逐块提炼 + 按 content 去重合并
    logger.info("L1 长会话分块提炼: %d 字符 → %d 块", total_chars, len(chunks))
    all_memories: list[dict] = []
    seen_contents: set[str] = set()
    chunk_metas: list[dict] = []
    failed_chunks = 0
    # D-80（2026-11-06）：失败块明细（块序 + 指纹 + 原文 + 错误）——供上层入补跑队列，
    # 不再靠「整份文件不提交、下轮全量重发」兜底。
    failed_details: list[dict] = []
    for idx, chunk in enumerate(chunks):
        try:
            memories, _, meta = _extract_chunk_with_retry(
                chunk, dimensions, llm_cfg, client=client,
                bucket_ctx=bucket_ctx, mem_conn=mem_conn,
                sunk_refs_text=sunk_refs_text,
                retry_times=retry_times, backoff_s=chunk_retry_backoff_s,
                label=f"L1 块 {idx + 1}/{len(chunks)}",
                cache_enabled=cache_enabled,
                cache_store_empty=cache_store_empty,
                chunk_index=idx,
                chunk_time=chunk_times[idx] if idx < len(chunk_times) else None,
                empty_retry_max_attempts=empty_retry_max_attempts,
                fallback_llm_cfg=fallback_llm_cfg,
                fallback_max_attempts=fallback_max_attempts,
                card_contract_enabled=card_contract_enabled,
                refine_cfg=refine_cfg,
            )
            chunk_metas.append(meta)
        except RefineError as e:
            failed_details.append({
                "index": idx,
                "chunk_sha": chunk_sha(chunk),
                "text": chunk,
                "error": str(e)[:500],
            })
            # 2026-11-03 修复（全量提炼实测）：失败块必须计数并上报，否则整份
            # 文件照常 commit 并标 refined → 静默缺内容（实测 35% 块丢失仍标 refined）
            failed_chunks += 1
            logger.warning("L1 块 %d/%d 最终失败（已重试 %d 次）: %s",
                           idx + 1, len(chunks), retry_times, e)
            continue
        for m in memories:
            key = m.get("content", "").strip()
            if key and key not in seen_contents:
                seen_contents.add(key)
                _tag_chunk_ts([m], chunk_ts[idx] if chunk_ts and idx < len(chunk_ts) else None)
                all_memories.append(m)
        # 本地档长块静默空产出（2026-12-01）：重试耗尽仍空 + 块长超「有意空」
        # 门槛 → 计失败块（error 前缀 empty_output），与解析失败同口径入补跑队列。
        # 云端档（empty_retry_max_attempts=None）保持 T-433 语义：空是合法产出。
        # 契约通道的 [] 是已解析成功的空契约，跳过此判定。
        if (not memories and empty_retry_max_attempts is not None
                and not card_contract_enabled
                and len(chunk) >= EMPTY_RETRY_MIN_CONV_CHARS):
            failed_details.append({
                "index": idx,
                "chunk_sha": chunk_sha(chunk),
                "text": chunk,
                "error": "empty_output（本地档长块静默空产出，重试已耗尽）",
            })
            failed_chunks += 1
            logger.warning("L1 块 %d/%d 空产出（本地档，%d 字符）：计失败块入补跑队列",
                           idx + 1, len(chunks), len(chunk))
    logger.info("L1 分块合并: 原始 %d 块 → 去重后 %d 条记忆（失败块 %d）",
                len(chunks), len(all_memories), failed_chunks)
    # T-435（2026-11-22）：只有「确有块失败」才允许判死。
    # 旧实现 `if not all_memories and chunks` 把「所有块都成功、只是模型没提取到记忆」
    # 也当成「全部分块失败」→ RefineError → record_refine_failure(terminal=True)
    # → 文件永久 status='error'，重跑命中同结果永远复现（生产实测 22 个真实会话卡死）。
    # 空结果本身是合法产出（单块路径一直如此），交给 commit_refine 收敛为 refined。
    # 2026-12-01 扩展：失败**全为**「本地长块静默空产出」时不判死——本地模型异常
    # 时每轮复现同样空结果，判死只会白耗 terminal 失败额度；改由闸门按
    # chunk_failures 拦截（不推进游标）+ 补跑队列接管。存在非空失败（解析/网络）
    # 且零记忆时仍判死（T-433 反向语义不变）。
    empty_failures = sum(
        1 for d in failed_details
        if str(d.get("error") or "").startswith("empty_output")
    )
    # 契约通道（§30 第 2 步）：成功块产出的契约本身就是有效结果——不能因为
    # memories 恒空就按「全部分块失败」判死、把已解析的契约整份丢掉；只有
    # **一个成功块都没有**时才沿用下面的判死逻辑。
    contract_parts = (
        [m["card_contract"] for m in chunk_metas if isinstance(m.get("card_contract"), dict)]
        if card_contract_enabled else []
    )
    if (not all_memories and failed_chunks > empty_failures
            and not (card_contract_enabled and contract_parts)):
        raise RefineError(
            f"L1 分块失败（{failed_chunks}/{len(chunks)} 块）且未提取到任何记忆"
        )
    # 合并版本元信息：全部块版本一致 → 用该版本；混合 → "chunked"（精确信息在 refine_runs）
    if chunk_metas:
        versions = {m["version"] for m in chunk_metas}
        if len(versions) == 1:
            meta = {"stage": "l1_extraction", "version": versions.pop(), "variant": chunk_metas[0]["variant"]}
        else:
            meta = {"stage": "l1_extraction", "version": "chunked", "variant": None, "chunks": chunk_metas}
    else:
        meta = {"stage": "l1_extraction", "version": "chunked", "variant": None, "chunks": []}
    # 块级失败计数（2026-11-03）：调用方据此决定是否推进游标——有失败块的文件
    # 内容不全，不允许标 refined（否则静默缺内容）。
    meta["chunk_failures"] = failed_chunks
    meta["chunk_total"] = len(chunks)
    meta["chunk_failure_details"] = failed_details
    # 契约通道（§30 第 2 步）：跨块合并三数组（按值去重，保留首现顺序）。
    # 块级时间锚：全部成功块锚一致才透出，混合锚（不同块不同时刻）落 None——
    # 不在契约形状里塞逐条时间（§30.5 三数组形状冻结）。
    if card_contract_enabled:
        merged_contract = _merge_card_contracts(contract_parts)
        meta["card_contract"] = merged_contract
        anchor_times = {
            str(m.get("card_contract_chunk_time"))
            for m in chunk_metas if m.get("card_contract_chunk_time")
        }
        if len(anchor_times) == 1:
            meta["card_contract_chunk_time"] = anchor_times.pop()
        logger.info(
            "卡片契约合并: 成功块 %d/%d → patches=%d stream=%d nominations=%d",
            len(contract_parts), len(chunks),
            len(merged_contract["card_patches"]), len(merged_contract["stream"]),
            len(merged_contract["nominations"]),
        )
    # E5 截断计量（2026-11-05）：逐块合计（单块路径由 _extract_memories_chunk 自带
    # 该键，此处只处理多块；仅计量，不影响提交/重试）。
    truncated_total = sum(int(m.get("l1_truncated_chunks") or 0) for m in chunk_metas)
    meta["l1_truncated_chunks"] = truncated_total
    if truncated_total:
        logger.warning("L1 输出截断 %d/%d 块（finish_reason=length，max_tokens 可能偏紧）",
                       truncated_total, len(chunks))
    return all_memories, "chunked", meta


def _lang_mismatch(conversation: str, memories: list[dict]) -> bool:
    """语言守门：**用户消息**以英文为主、而记忆以中文为主 → 判为「语言漂移」。

    2026-09-12 LongMemEval 诊断：本地 9B 会把英文会话译成中文记忆（实测约一半记忆
    如此），而英文语料的问题用英文提问 → BM25 完全失配、向量跨语言匹配更弱，检索
    命中率腰斩。检出后由调用方带「必须原文语言」提示重试一次。
    中文会话提炼出中文记忆属正常，不得误报；源会话太短时不下结论。

    2026-11-30 修正：会话语言改按 user 消息主体判定（`_is_english_session`），
    避免助手英文回复 / 工具输出把中文会话误判成英文；记忆侧仍要求「以中文为主」
    （逐条用 `_item_lang_drift` 的标定阈值），英文会话里的中文条目照常告警。
    """
    if not memories or not _is_english_session(conversation):
        return False
    zh_items = sum(
        1 for m in memories
        if isinstance(m, dict) and _item_lang_drift(m, True)
    )
    return zh_items * 2 > len(memories)


def _unit_key_prefix(bucket_ctx, chunk_index: int = 0) -> str | None:
    """L2 单元键前缀（W01 §2）：file_id（bucket_key）+ 块序兜底。

    设计契约写的是 source_ref + unit_index；解析层拿不到 source_ref（pipeline 才
    按 memory 拼 {file_id}:{seq}），能拿到的是提炼链的 bucket_key（= file_id）。
    块序必须带上：同一文件的多块各自独立解析，unit_index 都从 0 开始，不带块序
    会让不同块的同号单元在日志/统计里撞成同一个 unit_key（分组本身按批隔离，
    但可观测性会失真）。无 bucket_key（异常路径）→ None（解析层用 anon 兜底）。
    """
    key = getattr(bucket_ctx, "bucket_key", None)
    if not key:
        return None
    return f"{key}#c{int(chunk_index or 0)}"


def _parse_extraction_output(
    text: str,
    dimensions: list[dict],
    unit_key_prefix: str | None = None,
) -> list[dict]:
    """按 schema 开关选择解析器（2.0 结构开关，默认 1.x 行为不变）。

    开关：**默认走 2.0 解析**（`parse_scene_output` + `records_to_items`）。
    显式设 ``SGME_L2_SCHEMA=1`` / ``1.0`` 才回退 1.x 解析器。

    2026-11-02 变更（2.0 正式上线）：此前默认值是空串 → 生产从未启用 2.0 解析器，
    而 l1_extraction 提示词已是 v019（输出 2.0 结构：main_event + facts[] + route），
    1.x 解析器读不懂 → **静默返回 0 条**。实测同一条会话：默认路径 0 条，
    设 SGME_L2_SCHEMA=2.0 后 3 条。这与"提示词切了就算上线"是两个独立开关，
    两个都开才算真的 2.0 抽取链。

    为什么还用环境变量：`_extract_memories_chunk` 的调用链上没有 cfg（只有 llm_cfg），
    给整条链加参数会波及全部调用点；配置化（`scene_aggregate.schema`）留待后续批次。
    2.0 解析器自带向后兼容：输出里没有 `main_event` 时自动回退 1.x。
    """
    schema = os.environ.get("SGME_L2_SCHEMA", "2.0").strip()
    if schema not in ("1", "1.0"):
        from sgme.engine.l2_extract import parse_scene_output, records_to_items

        items = records_to_items(
            parse_scene_output(text, dimensions, unit_key_prefix=unit_key_prefix),
            dimensions,
        )
        # T-485：2.0 默认路径不过 parse_extraction_output，后处理必须在这里补挂，
        # 否则两道兜底只在 SGME_L2_SCHEMA=1 的 1.x 路径生效（生产默认路径死代码）。
        items = _postprocess_items(items)
    else:
        # 1.x 解析器内部已跑 _postprocess_items，此处不再重复（避免二次拆句）
        items = parse_extraction_output(text, dimensions)
    return _apply_route_guard(items)


def _apply_route_guard(items: list[dict]) -> list[dict]:
    """对解析后的单元跑零 LLM 后置守卫（A 组规则层，见 engine/route_guard.py）。

    两档行为由配置 ``refine.route_guard.mode`` 决定：``shadow`` 只计数不改写结果，
    ``enforce`` 命中即丢（丢弃数计入守卫统计）。守卫异常一律按「全放行」处理，
    绝不打断提炼主链。
    """
    if not items:
        return items
    try:
        from sgme.engine.route_guard import decide

        kept: list[dict] = []
        for item in items:
            keep, _reason = decide(item)
            if keep:
                kept.append(item)
        if len(kept) != len(items):
            logger.info("route_guard 丢弃 %d/%d 条（reason 见统计）", len(items) - len(kept), len(items))
        return _apply_route_derive(kept)
    except Exception as e:  # noqa: BLE001——守卫只是旁路
        logger.debug("route_guard 应用失败（全放行）: %s", e)
        return items


def _apply_route_derive(items: list[dict]) -> list[dict]:
    """按 2.1 定案（Q7）从 (type_axis, scope) 派生 route，替换模型给的 route。

    配置 ``refine.route_derive.mode``：
      - ``off``：不派生（保持现状）；
      - ``shadow``（默认）：算一遍只计数，不改写；
      - ``enforce``：把 item["route"] 改写为规则判定结果。

    背景（2026-11-29）：模型输出 route 与 2.1 判据表冲突（state 一律该 discard），
    而链路上 route 一直是模型值/默认 memory，从不按两轴派生。
    """
    # T-511③：每次调用重置快照（per-chunk 口径），异常路径也先重置——
    # 否则上一 chunk 的计数会被下一个 chunk 的 _finish_run 误读。
    _LAST_ROUTE_DERIVE.update({"total": len(items), "discarded": 0, "pending": 0, "changed": 0})
    try:
        from sgme.config import load_config
        from sgme.engine.route_rules import PENDING_ROUTE, decide_route

        cfg = (load_config() or {}).get("refine") or {}
        rd = cfg.get("route_derive") or {}
        mode = str(rd.get("mode") or "shadow").strip().lower()
        if mode == "off":
            return items
        changed = 0
        pending = 0
        discarded = 0
        for item in items:
            try:
                route, reason, conf = decide_route(item)
            except Exception as e:  # noqa: BLE001——单条异常不影响其余
                logger.debug("route 派生失败（跳过该条）: %s", e)
                continue
            # T-511②（2026-12-09）：判不了**不再默认当 memory 入池**——
            # 原实现 `want = "memory" if route == PENDING_ROUTE else route` 让
            # 硬规则 1「判不了不许猜」在生产上不成立。现改为写哨兵值，
            # 由 normalize_memories 落 routing_inbox 后跳过。
            cur = str(item.get("route") or "memory").strip().lower()
            want = PENDING_ROUTE if route == PENDING_ROUTE else route
            if route == PENDING_ROUTE:
                pending += 1
            if want == "discard":
                # enforce 下真实丢弃靠 normalize_memories 的 discard 分支
                # （审查 🔴-1）；这里只计数，供守恒式对账。
                discarded += 1
            if want == cur:
                continue
            changed += 1
            if mode == "enforce":
                item["route"] = want
                item["route_reason"] = item.get("route_reason") or reason
                if route == PENDING_ROUTE:
                    # 供下游入队时带判定置信度（不落 route 列，只作入队参数）
                    item["_pending_confidence"] = conf
        _LAST_ROUTE_DERIVE.update(
            {"total": len(items), "discarded": discarded, "pending": pending, "changed": changed}
        )
        if changed:
            logger.info("route_derive(%s) 与模型路线不同 %d/%d 条", mode, changed, len(items))
        if pending:
            logger.info(
                "route_derive(%s) 判不了 %d/%d 条（PENDING_ROUTE，enforce 下入 routing_inbox）",
                mode, pending, len(items),
            )
        return items
    except Exception as e:  # noqa: BLE001
        logger.debug("route_derive 应用失败（不派生）: %s", e)
        return items


def _truncated_counts(truncated: int) -> dict:
    """E5 截断计量（2026-11-05）：截断时的 action_counts 片段；未截断返回空 dict。

    单独抽函数：error 路径/finally 兜底共用，且不给「无截断信号」的 run 插入
    多余零值键（保持既有 refine_runs.action_counts 形态，老查询零影响）。
    """
    return {"l1_truncated_chunks": int(truncated)} if truncated else {}


def _record_cloud_fallback_event(
    mem_conn: sqlite3.Connection | None,
    llm_cfg: dict,
    bucket_ctx: BucketCtx | None,
    chunk_index: int,
    attempts: int,
) -> None:
    """回退云端时留一行 ``local_tier_events`` 审计（2026-11-30）。

    ``kind=local_decision`` / ``reason=cloud_fallback``：这是本地档做出的「本块
    放弃本地、改走云端」的显式决策，事后必须能按文件/块反查（隐私口径的关键
    证据——哪些块实际出网了）。

    detail_json = ``{file_id, chunk_index, attempts, provider, model}``；
    provider/model 取**本地档**链路头（与 L3 事件 ``detail.provider=lm.provider``
    的既有约定一致），attempts 为本块本地实际 LLM 调用轮数。

    审计面纪律：任何异常只 WARNING，绝不阻塞提炼主链（同 local_tier_event_dao）。
    """
    if mem_conn is None:
        return
    try:
        from sgme.data import local_tier_event_dao

        file_id = getattr(bucket_ctx, "bucket_key", None) or "unknown"
        chain = ((llm_cfg or {}).get("chains") or {}).get("refinement") or [{}]
        head = chain[0] if chain and isinstance(chain[0], dict) else {}
        local_tier_event_dao.record(
            mem_conn,
            stage="l1",
            kind="local_decision",
            file_id=file_id,
            reason="cloud_fallback",
            detail={
                "file_id": file_id,
                "chunk_index": int(chunk_index),
                "attempts": int(attempts),
                "provider": head.get("provider"),
                "model": head.get("model"),
            },
        )
    except Exception:  # noqa: BLE001 —— 审计面不阻塞主链
        logger.warning(
            "本地档云端回退事件落库异常（不阻塞）: chunk=%s", chunk_index, exc_info=True,
        )


def _is_llm_unavailable(err: BaseException | None) -> bool:
    """错误链里是否有 ``LLMUnavailable``（本地不可达/全链失败 → 不回退云端）。

    开关只覆盖「空结果 / 解析失败」；本地模型不可达时静默改走云端等于隐私承诺
    失效且无人察觉，必须维持既有延后/失败语义。
    """
    cur: BaseException | None = err
    for _ in range(5):  # 防御性上限：__cause__ 链条异常时不至于死循环
        if cur is None:
            return False
        if isinstance(cur, llm_provider.LLMUnavailable):
            return True
        cur = cur.__cause__
    return False


def _try_cloud_fallback(
    chunk: str,
    dimensions: list[dict],
    fallback_llm_cfg: dict,
    *,
    local_llm_cfg: dict,
    client=None,
    bucket_ctx: BucketCtx | None = None,
    mem_conn: sqlite3.Connection | None = None,
    sunk_refs_text: str = "",
    cache_enabled: bool = False,
    cache_store_empty: bool = False,
    chunk_index: int = 0,
    chunk_time: str | None = None,
    attempts: int = 0,
    max_attempts: int = 3,
    card_contract_enabled: bool = False,
    refine_cfg: dict | None = None,
) -> tuple[list[dict], str, dict] | None:
    """本地档某块空/解析失败 → **仅该块**用云端 refinement 链有界重跑。

    开关 ``refine.local_model.fallback_on_empty``（默认 false）为 true 时才有调用方；
    ``max_attempts`` = 回退预算（``refine.local_model.fallback_max_attempts``，
    有效 1..3，越界/非法 → 3）。返回 None 表示回退没有产出可用结果，调用方保持
    原有本地语义。

    2026-11-30 生产实锤：回退原先只给一次机会（``single_attempt=True``），agnes
    一次空响应（content 为空）就整块判死、该文件 0 条记忆；而云端链本身有 3 次
    重试预算。现改为**块级有界重试**：每次调用仍只跑一轮（``single_attempt=True``，
    不在 ``_extract_memories_chunk`` 内部叠加解析/空数组重试），由本函数控制总
    调用次数——空响应、解析失败、空数组都各消耗一次预算，总云端调用 ≤
    ``max_attempts``，绝不无限重试。之所以在块级循环而不是放大单次内部重试：
    ``_extract_memories_chunk`` 对 content 为空是**立即抛错**（T-442 交外层重试），
    内部尝试无法覆盖本次故障形态；且 1..3 的中间值（2）需要精确生效。

    ``PrimaryUnavailable``（云端首链熔断）原样上抛，交给 refine_file 的统一
    「延后」路径——不把熔断错误吞成块失败。
    """
    # 有效范围 1..3；bool/字符串/None/越界 → 默认 3（零行为变化）
    budget: int | None = None
    if not isinstance(max_attempts, bool):
        try:
            budget = int(max_attempts)
        except (TypeError, ValueError):
            budget = None
    if budget is None or not (1 <= budget <= 3):
        budget = 3
    # 事件记录本地档 provider/model（决策主体）；云端 provider 由 refine_runs 行留痕。
    # 重试不重复记事件：一次回退 = 一条事件（detail.attempts 是本地尝试轮数）。
    _record_cloud_fallback_event(mem_conn, local_llm_cfg, bucket_ctx, chunk_index, attempts)
    logger.warning(
        "L1 本地档块空/解析失败，回退云端 refinement 链（最多 %d 次）: file=%s chunk=%s attempts=%s",
        budget, getattr(bucket_ctx, "bucket_key", None), chunk_index, attempts,
    )
    for fb_attempt in range(1, budget + 1):
        try:
            result = _extract_memories_chunk(
                chunk, dimensions, fallback_llm_cfg, client=client,
                bucket_ctx=bucket_ctx, mem_conn=mem_conn,
                sunk_refs_text=sunk_refs_text,
                cache_enabled=cache_enabled,
                cache_store_empty=cache_store_empty,
                chunk_index=chunk_index,
                chunk_time=chunk_time,
                single_attempt=True,
                empty_retry_max_attempts=1,
                card_contract_enabled=card_contract_enabled,
                refine_cfg=refine_cfg,
            )
        except llm_provider.PrimaryUnavailable:
            raise
        except (RefineError, llm_provider.LLMUnavailable) as e:
            if fb_attempt < budget:
                logger.warning(
                    "L1 云端回退第 %d/%d 次失败，重试: %s", fb_attempt, budget, e,
                )
                continue
            logger.warning(
                "L1 云端回退失败（保持本地结果，已试 %d 次）: %s", budget, e,
            )
            return None
        if result[0]:
            return result
        # 空数组同样视为抖动：本地档空块本就要回退，还有预算就再试一次
        if fb_attempt < budget:
            logger.warning(
                "L1 云端回退返回空结果（%d/%d），重试", fb_attempt, budget,
            )
            continue
        return result
    return None


def _extract_memories_chunk(
    conversation: str,
    dimensions: list[dict],
    llm_cfg: dict,
    client=None,
    bucket_ctx: BucketCtx | None = None,
    mem_conn: sqlite3.Connection | None = None,
    sunk_refs_text: str = "",
    cache_enabled: bool = False,
    cache_store_empty: bool = False,
    chunk_index: int = 0,
    chunk_time: str | None = None,
    empty_retry_max_attempts: int | None = None,
    single_attempt: bool = False,
    attempt_log: list[int] | None = None,
    card_contract_enabled: bool = False,
    refine_cfg: dict | None = None,
) -> tuple[list[dict], str, dict]:
    """单块 L1 提取（PromptStore 版本 + refine_run 逐块记录）。

    ST-58/T-289：run 记账 `start()` 前移到 **LLM 调用之前**——原先在 LLM 返回后才
    start，全表 `started_at == finished_at`，耗时完全不可度量。现 start 承载批次
    真实开始时刻，`elapsed_ms` 由 `RefineRunRecorder.finish` 依 started_at 计算。
    `provider` 在 start 时尚未知（要走完降级链才知道命中哪家），故起手写
    `"pending"`，由 finish 的 provider 形参回填（COALESCE 语义，老调用点零影响）。
    异常路径由 try/finally 兜底，不留悬挂 running 行。

    ``chunk_time``（2.1 §7.4 / E-1）：块级 UTC 时间锚，透传给提示词渲染的
    ``{{chunk_time}}``；模板含占位而缺锚 → RefineError（不许静默空替换）。
    重试路径（解析失败/空结果/语言漂移）同样带锚——C8 回归锁的对应实现。
    """
    from sgme.data.refine_dao import RefineRunRecorder

    # §30 第 2 步（2026-12-03）：契约通道钉 v030（只改副本，不动调用方 overrides）；
    # 开关关 → 原 bucket_ctx 原样使用，现 v029 链路零变化。
    cc_enabled = bool(card_contract_enabled)
    cc_refine_cfg = _resolve_refine_cfg(llm_cfg, refine_cfg) if cc_enabled else None
    prompt_ctx = (
        _card_contract_bucket_ctx(
            bucket_ctx, card_contract_prompt_version(_resolve_refine_cfg(llm_cfg, refine_cfg)),
        )
        if cc_enabled
        else bucket_ctx
    )
    pv = PromptStore().get("l1_extraction", prompt_ctx)
    prompt = _render_extraction_text(pv.text, conversation, dimensions, sunk_refs_text, chunk_time=chunk_time)
    # D-80（2026-11-06）：块级缓存——同 (prompt 全文 + 模型链) 直接复用，零 LLM 调用。
    # 背景：失败重跑把同一批块反复重发（实测平均 3.7 次、最坏 23 轮），全是白付。
    # 契约通道不读写块缓存：缓存列存的是旧结构 memories 数组，没有契约形状的
    # 序列化位（波次 1 不做契约缓存，返回空数组是合法结果，重算成本可接受）。
    chunk_hash = chunk_sha(conversation)
    model_fp = llm_fingerprint(llm_cfg)
    ckey: str | None = None
    if cache_enabled and mem_conn is not None and not cc_enabled:
        from sgme.data import chunk_cache_dao

        ckey = chunk_cache_dao.cache_key(prompt, model_fp)
        hit = chunk_cache_dao.get(mem_conn, ckey)
        if hit is not None:
            hit_memories = hit.get("memories") or []
            reused = int(hit.get("total_tokens") or 0)
            # 命中也要留痕：refine_runs 一行（token=0 / cache_hit=1），否则「省了多少」不可回算。
            hit_run = RefineRunRecorder.start(
                mem_conn, file_id=(bucket_ctx.bucket_key if bucket_ctx and bucket_ctx.bucket_key else "unknown"),
                stage="l1_extraction", version=pv.version, variant=pv.variant,
                provider=(hit.get("provider") or "cache"),
                bucket_key=(bucket_ctx.bucket_key if bucket_ctx and bucket_ctx.bucket_key else "unknown"),
            )
            RefineRunRecorder.finish(
                mem_conn, hit_run, memories_count=len(hit_memories),
                action_counts={"cache_hit": 1, "reused_tokens": reused,
                                "extracted": len(hit_memories),
                                "empty": 1 if not hit_memories else 0},
                status="ok", provider=(hit.get("provider") or "cache"),
                chunk_sha=chunk_hash, cache_hit=1, reused_tokens=reused,
            )
            chunk_cache_dao.record_hit(mem_conn, ckey, reused)
            logger.info("L1 块命中缓存（%s 次复用，省 %d token）: memories=%d",
                        chunk_index, reused, len(hit_memories))
            meta = {"stage": "l1_extraction", "version": pv.version,
                    "variant": pv.variant, "cache_hit": True}
            return hit_memories, (hit.get("provider") or "cache"), meta
    bucket_key = bucket_ctx.bucket_key if (bucket_ctx and bucket_ctx.bucket_key) else "unknown"
    # T-440（2026-11-23）：解析/空结果重试 1 → 2 次（最多 3 次调用）。
    # 依据：空产出多为抖动（同内容 fresh 调用可产出记忆），多一次带提示的重试能捞回；
    # 空结果不再进缓存后，「只重试一次」的容错也相应放宽。
    # 2026-11-30：云端回退每次调用只跑一轮（single_attempt=True），总次数由
    # _try_cloud_fallback 的 max_attempts 预算控制（默认 3）；本地档正常路径
    # 仍是现行 3 次（默认值不变，零行为变化）。
    max_attempts = 1 if single_attempt else 3
    # 缺口三（2026-11-30）：**空结果**重试上限可单独收窄（本地档 l1_max_retries）：
    # 4B 对部分块连返 []，现行每轮都加提示重问、单块耗时 ×3。None = 与
    # max_attempts 同口径（云端档 / 未配置 = 完全零行为变化）；1 = 空数组直接返回。
    # 解析失败重试仍按 max_attempts，不受本上限影响。
    empty_attempts = max_attempts
    if empty_retry_max_attempts is not None:
        try:
            empty_attempts = min(max_attempts, max(1, int(empty_retry_max_attempts)))
        except (TypeError, ValueError):
            empty_attempts = max_attempts
    lang_retries = 0
    # 语言漂移：额外允许 1 次（2026-09-12）；回退单次调用不再叠加语言重试
    max_lang_retries = 0 if single_attempt else 1
    last_error: Exception | None = None
    provider_name: str | None = None
    usage: dict | None = None
    # E5 截断计量（2026-11-05）：本块是否有输出撞 max_tokens 被截断
    # （usage.finish_reason == "length"）。**只计量**：不改重试/判定行为——
    # 截断导致解析失败时照旧走既有重试；这里记「本块发生过截断」，供 max_tokens
    # 决策回算（历史 127 次输出被截断，无计量无法评估参数是否偏紧）。
    truncated = 0

    # T-289：批次开始（LLM 调用之前）
    run_id: str | None = None
    if mem_conn is not None:
        run_id = RefineRunRecorder.start(
            mem_conn, file_id=bucket_key, stage="l1_extraction",
            version=pv.version, variant=pv.variant,
            provider="pending", bucket_key=bucket_key,
        )
    _run_done = False

    # T-447②：思考预算按块长动态给（只对带 thinking_budget 策略的本地节点生效；
    # 云端节点无该键 → call_llm_cfg is llm_cfg，请求体零变化）。
    call_llm_cfg, thinking_budget = _llm_cfg_with_thinking_budget(llm_cfg, conversation)

    def _finish_run(
        status: str, memories: int, counts: dict, error: str | None = None
    ) -> None:
        """收尾记账（幂等：一批只写一次；finally 兜底路径不会重复写）。"""
        nonlocal _run_done
        if run_id is None or _run_done:
            return
        RefineRunRecorder.finish(
            mem_conn, run_id, memories_count=memories, action_counts=counts,
            status=status, error=error, usage=usage, provider=provider_name,
            chunk_sha=chunk_hash, cache_hit=0, reused_tokens=0,
        )
        _run_done = True

    try:
        for attempt in range(1, max_attempts + max_lang_retries + 1):
            if attempt_log is not None:
                attempt_log.append(attempt)  # 回退事件记账：本块本地实际调用轮数
            try:
                text, provider_name, usage = llm_chain.call_with_fallback(
                    call_llm_cfg, prompt, chain_name="refinement", client=client,
                )
                # E5：任一尝试的响应被截断即标记本块（重试后成功也算——
                # 衡量的是「输出被切过」的发生率，不是最终解析成败）。
                if (usage or {}).get("finish_reason") == "length":
                    truncated = 1
            except llm_provider.LLMUnavailable as e:
                last_error = e
                _finish_run("error", 0, _truncated_counts(truncated), str(e))
                raise RefineError(f"LLM 全链失败: {e}") from e

            # T-442（2026-11-23）：提供商空响应（content 为空串）不是 JSON 语法问题。
            # 旧路径把它当「解析失败」，与内层 max_attempts=3 叠加外层 chunk_retry_times=2
            # → 单块最多 9 次调用 + 5/10s 退避，文件数分钟卡在 new（实测 4e83ee2c 391s 后
            # error）。现立即抛可重试错误：内层不再消耗解析预算，交由外层块级退避重试
            # （默认共 3 次调用），仍失败则进 D-80 补跑队列、成功块照常提交。
            if not str(text or "").strip():
                last_error = RefineError("LLM 空响应（content 为空，按提供商抖动重试）")
                logger.warning("L1 提供商空响应（attempt=%s, provider=%s）", attempt, provider_name)
                raise last_error

            # §30.5（2026-12-03，第 2 步）：卡片契约通道在 parse 阶段分流。
            # 成功 → 不产旧结构 memories，三数组序列化进 meta["card_contract"]；
            # 不合规 → 整块拒绝（CardContractError），与解析失败同款加提示重试。
            # 开关关时 cc_enabled=False，本段整体跳过（现 v029 链路零变化）。
            if cc_enabled:
                try:
                    contract = card_contract_mod.parse_if_enabled(
                        text, refine_cfg=cc_refine_cfg, dimensions=dimensions,
                    )
                except card_contract_mod.CardContractError as e:
                    last_error = RefineError(f"card_contract 契约不合规: {e}")
                    logger.warning("L1 卡片契约解析失败 (attempt=%s): %s", attempt, e)
                    if attempt < max_attempts:
                        prompt = _render_extraction_text(pv.text, conversation, dimensions, sunk_refs_text, chunk_time=chunk_time) + \
                            "\n\n# 注意\n上次输出不符合卡片化写入契约：必须只输出一个 JSON 对象，" \
                            "且显式包含 card_patches / stream / nominations 三个数组" \
                            "（无内容也要输出三个空数组 []），不要输出旧单元数组或任何其他文字。"
                    continue
                # 开关为真时 parse_if_enabled 必返回契约；None 只可能来自
                # 「两处配置读取之间被热关」，按旧链继续（等价本次回退）。
                if contract is not None:
                    payload = {
                        "card_patches": list(contract.card_patches),
                        "stream": list(contract.stream),
                        "nominations": list(contract.nominations),
                    }
                    _finish_run("ok", 0, {
                        "extracted": 0,
                        "empty": 1 if contract.is_empty() else 0,
                        "card_patches": len(payload["card_patches"]),
                        "stream": len(payload["stream"]),
                        "nominations": len(payload["nominations"]),
                        "thinking_budget": thinking_budget or 0,
                        "l1_truncated_chunks": truncated,
                    })
                    if truncated:
                        logger.warning(
                            "L1 输出截断（finish_reason=length）: version=%s 卡片契约通道——"
                            "仅计量，不改重试/判定", pv.version,
                        )
                    meta = {"stage": "l1_extraction", "version": pv.version,
                            "variant": pv.variant, "l1_truncated_chunks": truncated,
                            "card_contract": payload}
                    if chunk_time:
                        # 块级时间锚以兄弟键透出，不塞进三数组契约形状（§30.5 形状冻结）
                        meta["card_contract_chunk_time"] = _to_utc_z(chunk_time)
                    logger.info(
                        "L1 块完成（卡片契约）: version=%s patches=%d stream=%d nominations=%d",
                        pv.version, len(payload["card_patches"]),
                        len(payload["stream"]), len(payload["nominations"]),
                    )
                    return [], provider_name, meta

            try:
                memories = _parse_extraction_output(
                    text, dimensions,
                    unit_key_prefix=_unit_key_prefix(bucket_ctx, chunk_index),
                )
            except RefineError as e:
                last_error = e
                logger.warning("L1 输出解析失败 (attempt=%s): %s", attempt, e)
                # 重试时 prompt 加提示
                if attempt < max_attempts:
                    prompt = _render_extraction_text(pv.text, conversation, dimensions, sunk_refs_text, chunk_time=chunk_time) + \
                        "\n\n# 注意\n上次输出无法解析为 JSON 数组，请只输出纯 JSON 数组，无其他文字。"
                continue

            # 空结果视为可疑：模型可能漏抽整块内容（2026-09-11 实测本地模型 12.6% 的块
            # 静默空产出，其中含答案所在块 → longmemeval recall@8 归零）。
            # 加提示重试一次；仍空则正常返回（空块合法，不抛错）。
            # T-201：短会话（寒暄/单轮播报）的空结果是「有意空」，不再重试（省一次调用）
            conv_chars = len(conversation) if isinstance(conversation, str) else sum(
                len(c) for c in conversation
            )
            if not memories and attempt < empty_attempts and conv_chars >= EMPTY_RETRY_MIN_CONV_CHARS:
                logger.warning("L1 空结果 (attempt=%s)，加提示重试", attempt)
                prompt = _render_extraction_text(pv.text, conversation, dimensions, sunk_refs_text, chunk_time=chunk_time) + \
                    "\n\n# 注意\n上次输出为空数组 []，但对话中可能仍有值得长期保存的记忆。" \
                    "请逐条复查对话内容，确保不遗漏任何用户事实（尤其数字、时长、地点、偏好等细节）。" \
                    "若确实没有可提炼的记忆，再输出 []。"
                continue

            if attempt > 1:
                logger.info("L1 重试 %s 次成功", attempt)

            # 语言漂移守门（2026-09-12）：英文会话被提炼成中文记忆 → 带语言提示重试（独立预算）
            if lang_retries < max_lang_retries and _lang_mismatch(conversation, memories):
                lang_retries += 1
                logger.warning("L1 语言漂移（英文会话→中文记忆，attempt=%s），加语言提示重试", attempt)
                prompt = _render_extraction_text(pv.text, conversation, dimensions, sunk_refs_text, chunk_time=chunk_time) + \
                    "\n\n# 注意\n上次输出把会话内容翻译成了中文，这会破坏检索。必须使用**与会话原文相同的语言**输出：" \
                    "英文会话 → 英文记忆（逐条改写为英文，专名/数字/术语保持原样，不要意译）；中文会话 → 中文记忆。"
                continue

            # 逐条语言兜底（2026-10-29）：块级守门只能整块重试，混合块里的个别中文条目
            # 会被放过（实测 A/B 曾出现英文块里 1 条中文）。整块重试机会用尽后再逐条剔除。
            memories = _drop_lang_drift_items(memories, conversation)

            # T-202 B3：L1 run 补 action 计数采样（衔接提示词分析 P2-2）——
            # extracted/empty 反映提取产出形态；violation_* 为进程内累计口径
            # （_VIOLATION_COUNTER 不写库的设计约束不变，这里只是计数快照），
            # 随时间增长的趋势即可定位 v007 规约的遵守情况。
            vc = violation_counts()
            rdc = route_derive_counts()  # T-511③：本 chunk 的 route 派生快照
            _finish_run("ok", len(memories), {
                "extracted": len(memories),
                # 2.1 目标收缩后 `extracted` 是 derive **之后**的口径（判空条目已剔除），
                # 单看它会以为「模型啥也没解析出来」。`extracted_raw` 保留 derive 前的
                # 条目数，与 route_discard / route_pending 一起构成守恒式：
                #   extracted_raw == route_discard + route_pending + extracted（落库数）
                # refine_zero_alert 靠这三键区分「有意判空」与「静默丢数据」。
                "extracted_raw": rdc.get("total", len(memories)),
                "route_discard": rdc.get("discarded", 0),
                "route_pending": rdc.get("pending", 0),
                "empty": 1 if not memories else 0,
                # T-447②：本块实际请求的思考预算（0 = 未注入/云端档），供回算
                "thinking_budget": thinking_budget or 0,
                "violation_dim_overflow_cum": vc.get("dim_overflow", 0),
                "violation_episodic_degraded_cum": vc.get("episodic_degraded", 0),
                # E5（2026-11-05）：本块输出被截断计数（0 也显式记录，便于按批回算比例）
                "l1_truncated_chunks": truncated,
            })
            if truncated:
                logger.warning(
                    "L1 输出截断（finish_reason=length）: version=%s memories=%d——"
                    "仅计量，不改重试/判定", pv.version, len(memories),
                )
            meta = {"stage": "l1_extraction", "version": pv.version,
                    "variant": pv.variant, "l1_truncated_chunks": truncated}
            # T-440（2026-11-23）：默认**不缓存空数组**。
            # 旧策略（D-80）把 [] 也写缓存 30 天，实测把模型的随机空产出钉成确定性零记忆：
            # 同一内容 fresh 调用 agnes 可产出 2~5 条，而缓存命中却永远返回 []（生产库
            # 2699 行中 1050 行为 []）。空结果既可能是「内容确实没料」，也可能是抖动，
            # 缓存无法区分，故默认不存；确需复用时置 refine.chunk_cache_store_empty=true。
            if ckey and (memories or cache_store_empty):
                from sgme.data import chunk_cache_dao

                chunk_cache_dao.put(
                    mem_conn, key=ckey, prompt_version=pv.version, model_fp=model_fp,
                    chunk_sha=chunk_hash, memories=memories, provider=provider_name,
                    total_tokens=int((usage or {}).get("total_tokens") or 0) or None,
                )
            logger.info("L1 块完成: version=%s variant=%s memories=%d",
                        pv.version, pv.variant, len(memories))
            return memories, provider_name, meta

        # 重试预算耗尽
        _finish_run("error", 0, _truncated_counts(truncated), str(last_error))
        # 契约通道的块级失败必须带 card_contract 前缀（D-80 failed_details 据此
        # 区分「输出格式不合契约」与解析/网络失败）；开关关保持原错误串。
        if cc_enabled:
            raise RefineError(
                f"card_contract 整块失败（重试 {max_attempts - 1} 次仍失败）: {last_error}"
            )
        raise RefineError(f"L1 提取失败（重试 {max_attempts - 1} 次仍失败）: {last_error}")
    finally:
        # 兜底：正常/已记账路径由 `_run_done` 短路；仅异常逃逸时补记 error，
        # 避免留下悬挂 running 行（T-289 把 start 前移后的主要风险面）。
        _finish_run("error", 0, _truncated_counts(truncated),
                    "批次未正常收尾（finally 兜底）")
