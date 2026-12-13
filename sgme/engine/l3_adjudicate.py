"""engine/l3_adjudicate.py：L1.5 冲突提炼。
2.0 口径：本模块 = L3 裁决（候选池 + 语义闸 + 六动作落库）；DB stage 键沿用历史契约名 l1_conflict。向量预筛属本层。

流程（§架构约束 7）：
1. 候选池查询：按新记忆分组，标签 OR 预过滤（共享维度的旧记忆，不截断全量召回）
2. 分组分批：按上下文预算（batch_budget tokens）贪心装箱，同一新记忆只进一批；
   仅单记忆候选超上下文预算 → 按 priority 降序 top-k 截断 + anomaly_warn（唯一允许截断场景）
3. prompt 渲染（{{new_memories}} + {{candidates}}）→ LLM → 六动作裁决（批内索引重映射回全局）
4. 六动作落库（§10.3）：
   - store: INSERT 新记忆（= ADD）
   - confirm: 不新增；certainty 升 confirmed + evidence_count+1 + updated_at 续期（= CONFIRM，
     **先于近重复判定**：全池同内容/模型判 confirm 时不进隔离表）
   - pending_evidence: 落 needs_review=1 的记忆侧候审队列（不进注入，等补证）
   - skip: 不动（= REJECT）
   - update: 归档候选行（superseded_by=新id）+ INSERT 新记忆（= SUPERSEDE）
   - merge: INSERT 合并行（merged_content + 时间戳并集）+ 归档所有命中候选（= MERGE）

TTL 字段按维度默认回填（ttl_days=None 时取维度默认）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import random
import re
import sqlite3
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sgme import config
from sgme.engine import json_repair, local_tier, normalize
from sgme.migration import dual_write_enabled
from sgme.llm import chain as llm_chain
from sgme.llm import provider as llm_provider
from sgme.prompts import BucketCtx, PromptStore
from sgme.data import memory_dao
from sgme.data import near_dup_dao
from sgme.data.search import vector as vector_mod

logger = logging.getLogger("sgme.engine.l3_adjudicate")

# 候选池 top-k 截断阈值（单记忆候选超上下文预算 → 截断 + anomaly_warn，铁律 #7 唯一允许截断场景）
DEFAULT_TOP_K = 50
# build_candidate_pool 直调（无上下文预算）时的默认单记忆候选字符预算（兼容旧参数语义）
DEFAULT_CHAR_BUDGET = 24000
# 字符→token 估算比（T-295/B3a 实测标定：批级 prompt_tokens 与字符量隐含 1.86，
# 取 1.85 保守；原 2.0 系「CJK/英文折中」拍脑袋值，高估 ~8% 放大批数。样本 n=2000）
CHARS_PER_TOKEN = 1.85
# 每批 prompt 模板 + 指令固定开销（tokens；T-295/B3a 实测 799（n=2000），原 1500 高估近一倍）
TEMPLATE_OVERHEAD_TOKENS = 800
# 候选/新记忆格式化行开销（字符；T-295/B3a 实测候均 162.3（n=2000，框架部分），
# 原 120 低估 → 装箱塞太满触发超预算）
FORMAT_CHARS_PER_CANDIDATE = 162
FORMAT_CHARS_PER_NEW_MEMORY = 160
# batch_budget 计算失败时的兜底预算（tokens）
DEFAULT_BATCH_BUDGET = 24000
# 候选池全量召回上限（铁律 #7 不截断）：data 层 LIMIT 参数不接受 NULL，
# 用最大有符号整数等效「不限」；万级候选池远达不到该值
_UNLIMITED_RECALL_LIMIT = 2**31 - 1
#: 候选召回补强（2026-11-30）：向量近邻通道默认参数（配置键
#: ``l3_adjudicate.candidate_recall.vector_neighbors``，默认关闭 = 零回归）。
#: 背景（ab3 实测）：旧商业模式条 a2fc9aca 只打 focus 维，新条 cc8b9f57 打
#: goals/status；两者余弦 0.8777（全池排名第 2），但维度 OR 召回无交集 →
#: 旧值从未进候选池，模型连「可以 update 它」都看不到。
#: top_n=5 / min_similarity=0.70：600 条生产 archive 配对标定，0.70 处精确
#: 95.1% / 召回 84.5%；Top-5 是候选**补强**不是全量，控制 prompt 增量。
#: 默认值以 config 为唯一口径（engine → config 单向依赖，反向会循环）。
_VN_DEFAULTS = config.DEFAULT_L3_ADJUDICATE_CONFIG["candidate_recall"]["vector_neighbors"]
DEFAULT_VECTOR_NEIGHBOR_TOP_N = int(_VN_DEFAULTS["top_n"])
DEFAULT_VECTOR_NEIGHBOR_MIN_SIMILARITY = float(_VN_DEFAULTS["min_similarity"])
#: 候选 dict 上的来源标记（仅内存态，不参与 prompt 渲染）。
VECTOR_NEIGHBOR_CHANNEL = "vector_neighbor"


class AdjudicationError(Exception):
    """L1.5 冲突提炼失败。"""


@dataclass
class RelationEdge:
    """T-135 语义边：L1.5 裁决附带的新记忆 ↔ 候选关系判定（零新增调用）。"""
    candidate_id: str               # 候选 memory_id（旧记忆）
    relation: str                   # similar / causes / contradicts
    confidence: float               # LLM 置信（0.0-1.0），过滤阈值见 l3_adjudicate.semantic_edges.min_weight


@dataclass
class ConflictDecision:
    """单条新记忆的冲突裁决。"""
    new_memory_index: int           # 新记忆在输入列表中的序号（0-based）
    candidate_ids: list[str]        # 命中的候选 memory_id 列表
    action: str                     # store/confirm/skip/update/merge/pending_evidence
    merged_content: str | None = None
    reason: str = ""
    relations: list[RelationEdge] = field(default_factory=list)   # T-135：关系判定（可选）


@dataclass
class AdjudicationResult:
    """L1.5 提炼结果。"""
    stored: list[str] = field(default_factory=list)        # 新写入的 memory_id
    skipped: list[int] = field(default_factory=list)       # skip 的新记忆 index
    updated: list[str] = field(default_factory=list)       # update 产生的新 memory_id
    merged: list[str] = field(default_factory=list)        # merge 产生的新 memory_id
    archived: list[str] = field(default_factory=list)      # 被归档的旧 memory_id
    #: D21-21：CONFIRM 命中的既有 memory_id（不新增行；certainty 升级 + 证据 +1 + 续期）
    confirmed: list[str] = field(default_factory=list)
    #: D21-22：PENDING_EVIDENCE 落库的新 memory_id（needs_review=1，进记忆侧候审队列）
    pending_evidence: list[str] = field(default_factory=list)
    anomaly_warn: bool = False
    error: str | None = None
    prompt_meta: dict | None = None                         # #33：本次 L1.5 提示词版本元信息
    prescreen_skipped: int = 0                              # T-132：本批因 embed 不可达走 skip_conflict 降级的新记忆数（可观测标记）
    near_dup_quarantined: int = 0                           # L1.5 F1（T1.6）：本批因近似重复被拦截（写隔离表）的新记忆数
    near_dup_gray: int = 0                                  # L1.5 F1（T1.6）：本批灰区命中数（放行落库 + 聚合计数）
    near_dup_shadow: int = 0                                # E2（2026-11-05）：本批影子命中数——score ∈ [0.90, threshold)，即「若阈值=0.90 会被拦」；只计数不改判定
    near_dup_auto_discarded: int = 0                        # 2026-11-08：本批 ≥threshold 自动丢弃数（auto_discard=true 时）
    semantic_edges_written: int = 0                         # T-135：本次落库写入的语义边数（source='l1_conflict'）
    #: W05（W01 §4，2026-11-08）：本次落库按 L2 单元写入的归属/因果边统计
    #: （source='l2_extract'）。键见 l2_edges.write_unit_edges 的返回值。
    unit_edges: dict = field(default_factory=dict)
    #: ST-58/T-296（G3-c）：**逐条**裁决留痕，与 `new_memories` 下标对齐。
    #: 每项 ``{new_memory_index, action, candidate_ids, reason, idempotent_skip}``。
    #: 用途：A/B 两臂「L1.5 决策一致率」对照（批次 2/3 的放行门禁）——
    #: 此前只有批次级 action_counts 聚合，无法逐条定位是「哪条新记忆被判成了别的动作」。
    #: ⚠️ 仅进程内返回，**不落库**（无新表/新列，零迁移）。
    decisions: list[dict] = field(default_factory=list)
    #: 口径 P1（2026-11-29）L3 本地档观测计数（**不新增库表/列**，仅进程内 + 日志）：
    #: - local_decisions：本次由本地 LLM 档产出裁决的新记忆数（规则已决/无候选项不计）；
    #: - precondition_downgraded：update/merge 被写动作硬前置降级为 store 的条数；
    #: - precondition_denials：上述降级按**拒绝原因**分桶（缺口二，2026-11-30）——
    #:   ``{no_candidate|embed_unavailable|similarity|dimension|batch_cap: n}``。
    #:   no_candidate 是真链路实测形态（模型给 update 但 candidate_ids 空/不可解析），
    #:   此前只涨总数、不区分原因，事后无法回算「重复率被哪一类推高」；
    #: - soft_skipped：本地判 skip 但 soft_skip=true → 落 needs_review=1 的条数
    #:   （不计入 stored/skipped，独立口径供事后回算）。
    local_decisions: int = 0
    precondition_downgraded: int = 0
    precondition_denials: dict = field(default_factory=dict)
    soft_skipped: int = 0


@dataclass
class NearDupResult:
    """F1 近似查重判定结果（落库前全池向量检索 top-1，limit=1）。"""
    matched_id: str | None   # 命中的既有 memory_id（无命中/放行为 None）
    score: float             # 向量相似度（0-1，越高越相似）
    hit: bool                # True=score≥threshold：调用方写隔离表、不落 memories
    gray: bool = False       # True=灰区 [gray_zone, threshold)：放行落库 + 计数/抽样观测
    shadow: bool = False     # E2（2026-11-05）：score ∈ [0.90, threshold)，即「若阈值下调到 0.90 会被拦」的影子候选；只计数，不改判定行为


# ---------- prompt 渲染 ----------

def render_adjudication(new_memories: list[dict], candidates: list[dict], ctx: BucketCtx | None = None,
               candidate_fields: dict | None = None) -> str:
    """渲染 L1.5 冲突提炼 prompt（模板经 PromptStore 读取，支持 A/B 与钉版）。

    - {{new_memories}}: 新记忆列表（带 index）
    - {{candidates}}: 候选记忆列表（带 id）
    """
    template = PromptStore().get("l1_conflict", ctx).text
    return _render_adjudication_text(template, new_memories, candidates, candidate_fields)


def _render_adjudication_text(template: str, new_memories: list[dict], candidates: list[dict],
                     candidate_fields: dict | None = None) -> str:
    """渲染已读出的模板文本（{{new_memories}} + {{candidates}}）。"""
    nm_text = _format_new_memories(new_memories)
    cand_text = _format_candidates(candidates, candidate_fields)
    return template.replace("{{new_memories}}", nm_text).replace("{{candidates}}", cand_text)


def _format_new_memories(new_memories: list[dict]) -> str:
    lines = []
    for i, m in enumerate(new_memories):
        lines.append(f"[新记忆#{i}] content: {m['content']}")
        lines.append(f"  dimensions: {m.get('dimension_ids', m.get('dimensions', []))}")
        lines.append(f"  memory_type: {m.get('memory_type', 'persona')}")
        lines.append(f"  priority: {m.get('priority', 50)}")
        lines.append(f"  time_velocity: {m.get('time_velocity', 'static')}")
        lines.append("")
    return "\n".join(lines)


#: B1'（ST-58/T-300）：`l3_adjudicate.candidate_fields` 的预设 → 有效字段开关。
#: `full` = 现状（零回归默认）；`minimal` = 砍 dimensions + memory_type + priority，
#: `updated_at` 缩为 `YYYY-MM-DD`（保留短日期作模板第 6 条「更新」判定的平局线索）。
#: 实测（单批候均 434.6、prompt 58,502）：dimensions −14.0% / type+priority −11.5% /
#: 日期缩短 −3.7% → 组合约 **−31.4%**。**不动正文**，故不触发「长记忆尾部差异被截」风险。
_CANDIDATE_FIELDS_PRESETS: dict[str, dict] = {
    "full": {
        "show_dimensions": True,
        "show_memory_type": True,
        "show_priority": True,
        "updated_at_format": "iso",
    },
    "minimal": {
        "show_dimensions": False,
        "show_memory_type": False,
        "show_priority": False,
        "updated_at_format": "date",
    },
}


def resolve_candidate_fields(l15_cfg: dict | None) -> dict:
    """解析 `l3_adjudicate.candidate_fields` → 有效字段开关（preset 打底，显式项覆盖）。

    Args:
        l15_cfg: `cfg["l3_adjudicate"]` 段（**不是**全量 cfg）。None / 缺键 → 返回 `full` 预设。

    Returns:
        ``{show_dimensions, show_memory_type, show_priority, updated_at_format}``

    ⚠️ 非法值退回默认（与 `config._merge_l3_adjudicate_config` 同口径，双保险）——配置层已过滤，
    但本函数也允许被直接调用（评测/脚本），不能依赖调用方先做校验。
    """
    raw = (l15_cfg or {}).get("candidate_fields")
    if not isinstance(raw, dict):
        return dict(_CANDIDATE_FIELDS_PRESETS["full"])
    preset = raw.get("preset")
    out = dict(_CANDIDATE_FIELDS_PRESETS.get(preset) or _CANDIDATE_FIELDS_PRESETS["full"])
    for k in ("show_dimensions", "show_memory_type", "show_priority"):
        if isinstance(raw.get(k), bool):
            out[k] = raw[k]
    if raw.get("updated_at_format") in ("iso", "date"):
        out["updated_at_format"] = raw["updated_at_format"]
    return out


def _format_candidates(candidates: list[dict], fields: dict | None = None) -> str:
    """渲染候选块；``fields`` 为 None 时按 `full`（现状，零回归）。"""
    f = fields or _CANDIDATE_FIELDS_PRESETS["full"]
    lines = []
    for c in candidates:
        lines.append(f"[候选#{c['memory_id']}] content: {c['content']}")
        if f.get("show_dimensions"):
            lines.append(f"  dimensions: {c.get('tags', [])}")
        if f.get("show_memory_type"):
            lines.append(f"  memory_type: {c.get('memory_type', 'persona')}")
        if f.get("show_priority"):
            lines.append(f"  priority: {c.get('priority', 50)}")
        ts = c.get("updated_at", "") or ""
        if f.get("updated_at_format") == "date":
            ts = ts[:10]  # ISO 前 10 字符即 YYYY-MM-DD
        lines.append(f"  updated_at: {ts}")
        lines.append("")
    return "\n".join(lines)


# ---------- JSON 解析 ----------

#: T-135 语义边允许的关系类型 + source 标识（可溯源，delete_edges_by_source 一键关闭）
SEMANTIC_RELATIONS: tuple[str, ...] = ("similar", "causes", "contradicts")
SEMANTIC_EDGE_SOURCE = "l1_conflict"


def _parse_relations(raw: object) -> list[RelationEdge]:
    """容错解析 LLM 输出的 relations 数组（T-135）。

    - 非 list / 字段缺失 / 类型错误 → 跳过该项（不阻断裁决，宁缺毋滥）
    - relation 不在允许集合 → 丢弃
    """
    if not isinstance(raw, list):
        return []
    out: list[RelationEdge] = []
    for r in raw:
        if not isinstance(r, dict):
            continue
        cand = r.get("candidate_id")
        rel = r.get("relation")
        if not isinstance(cand, str) or not cand:
            continue
        if not isinstance(rel, str) or rel not in SEMANTIC_RELATIONS:
            continue
        conf = r.get("confidence")
        try:
            conf_f = float(conf) if conf is not None else 0.0
        except (TypeError, ValueError):
            continue  # 置信度无法解析 → 宁缺毋滥，丢弃该项
        conf_f = min(max(conf_f, 0.0), 1.0)
        out.append(RelationEdge(candidate_id=cand, relation=rel, confidence=conf_f))
    return out


def parse_adjudication_output(text: str) -> list[ConflictDecision]:
    """解析 L1.5 输出为裁决列表。"""
    import re
    text = text.strip()
    # 去除 ```json 包裹
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if m:
        text = m.group(1).strip()
    try:
        # 2026-09-11 B168：先用 raw_decode 取首个完整 JSON 值，容忍模型
        # 在数组后附加说明文字（实测「Extra data: line 2 column 1 (char 3)」）。
        # 说明文字含方括号时，下面「找首 [ 到末 ]」的切片会取错区间。
        data, _ = json.JSONDecoder().raw_decode(text)
    except json.JSONDecodeError:
        start = text.find("[")
        end = text.rfind("]")
        if start == -1 or end == -1:
            raise AdjudicationError(f"JSON 解析失败: {text[:200]}")
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError as e:
            # T1.10：兜底切片仍非法（如模型输出内含未转义引号——实测形态）→ 统一收敛为
            # AdjudicationError：否则原始 JSONDecodeError 会逃逸 resolve_conflicts 的 AdjudicationError
            # 重试链（T-53），直达 pipeline 降级直存（绕过重试与落库期 F1 守卫）。
            raise AdjudicationError(f"JSON 解析失败（兜底切片仍非法）: {e}: {text[:200]}") from e
    if not isinstance(data, list):
        raise AdjudicationError(f"期望 JSON 数组，得到 {type(data).__name__}")
    result = []
    for item in data:
        if not isinstance(item, dict):
            continue
        action = item.get("action", "store")
        if action not in (
            "store", "skip", "update", "merge", "confirm", "pending_evidence",
        ):
            action = "store"
        result.append(ConflictDecision(
            new_memory_index=int(item.get("new_memory_index", 0)),
            candidate_ids=[str(x) for x in item.get("candidate_ids", [])],
            action=action,
            merged_content=item.get("merged_content"),
            reason=item.get("reason", ""),
            relations=_parse_relations(item.get("relations")),
        ))
    return result


def _parse_adjudication_with_repair(text: str, expected: int) -> list:
    """解析 L1.5 输出；失败先**就地修复**再解，修复不成立才抛 AdjudicationError。

    ST-58/T-292（P8）：解析失败的原行为是**整批重发 LLM**（token 翻倍）。
    近 30 天的失败**全部**是 `Invalid \\escape`（模型输出 Windows 路径
    `D:\\work\\proj` 未转义），这类破损可就地修好，不必重发。

    安全约束（宁可放弃修复，不可猜错语义）：
    - 修复后必须能解析；
    - 且 `0 < len(decisions) <= expected`（与批内新记忆数相容），否则视为
      修复不可信，抛回原重试链路。
    """
    try:
        return parse_adjudication_output(text)
    except AdjudicationError:
        pass

    fixed = json_repair.repair_json_text(text)
    if fixed is None:
        raise AdjudicationError(f"JSON 解析失败且无法就地修复: {text[:200]}")
    try:
        decisions = parse_adjudication_output(fixed)
    except AdjudicationError as e:
        raise AdjudicationError(f"JSON 解析失败（就地修复后仍非法）: {e}") from e

    if not decisions or len(decisions) > expected:
        # 修复出空/超量裁决 = 语义不可信，交回重试链路
        raise AdjudicationError(
            f"就地修复后裁决数与批内新记忆数不相容（{len(decisions)} vs {expected}）"
        )
    logger.info("L1.5 输出就地修复成功（免重发）: %d 条裁决", len(decisions))
    return decisions


# ---------- 候选池查询（铁律 #7：不截断全量召回，按新记忆分组） ----------

@dataclass
class CandidateGroup:
    """单条新记忆的候选池分组（铁律 #7：同一新记忆只进一批的最小单元）。

    - candidates：与该新记忆共享任一维度（OR 预过滤）的旧记忆，全量召回，priority 降序
    - truncated：单组候选超上下文预算 → 已 top-k 截断（记 anomaly_warn）
    """
    new_memory_index: int
    new_memory: dict
    candidates: list[dict]
    truncated: bool = False


def estimate_group_tokens(
    group: CandidateGroup,
    chars_per_token: float = CHARS_PER_TOKEN,
    chars_per_candidate: int = FORMAT_CHARS_PER_CANDIDATE,
    chars_per_new_memory: int = FORMAT_CHARS_PER_NEW_MEMORY,
) -> int:
    """估算一个候选分组占用的上下文 tokens（内容 + prompt 格式化开销）。"""
    cand_chars = sum(len(c.get("content", "") or "") for c in group.candidates)
    cand_chars += chars_per_candidate * len(group.candidates)
    new_chars = len(group.new_memory.get("content", "") or "") + chars_per_new_memory
    return math.ceil((cand_chars + new_chars) / chars_per_token)


def _memory_tags(mem_conn: sqlite3.Connection, memory_id: str, cache: dict[str, list[str]]) -> list[str]:
    """取记忆 tags（批量查询缓存，避免 N+1）。"""
    if memory_id not in cache:
        mem = memory_dao.get_memory(mem_conn, memory_id)
        cache[memory_id] = mem.get("tags", []) if mem else []
    return cache[memory_id]


def _memory_ttl_expired(mem: dict) -> bool:
    """按 D-52 口径判断记忆是否已过 TTL（只用于候选池准入，不改任何存储状态）。

    与 ``memory_dao.list_memories_by_dimension(include_expired=False)`` 的 SQL 同义：
    ``COALESCE(ttl_renewed_at, updated_at) + ttl_days > now`` 才算未过期。
    时间戳解析失败按「未过期」处理（宁多召回一条，不因脏数据静默丢候选）。
    """
    ttl = mem.get("ttl_days")
    if ttl is None:
        return False
    try:
        days = float(ttl)
    except (TypeError, ValueError):
        return False
    if days < 0:
        return False
    base = mem.get("ttl_renewed_at") or mem.get("updated_at")
    if not isinstance(base, str) or not base:
        return False
    try:
        dt = datetime.fromisoformat(base.replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() > days * 86400


def _resolve_vector_neighbor_cfg(cfg: dict | None) -> dict | None:
    """解析 ``l3_adjudicate.candidate_recall.vector_neighbors``（未启用返回 None）。

    默认（缺配置 / enabled=false）→ None，候选池行为与改造前逐字节一致。
    非法 top_n / min_similarity 回落默认值，不静默关闭通道（显式开了就按安全默认跑）。
    """
    l3_cfg = (cfg or {}).get("l3_adjudicate") or {}
    if not isinstance(l3_cfg, dict):
        return None
    recall = l3_cfg.get("candidate_recall") or {}
    if not isinstance(recall, dict):
        return None
    vn = recall.get("vector_neighbors") or {}
    # 只认字面 True：直调方传 "false" 这类真值字符串时不能把通道打开
    if not isinstance(vn, dict) or vn.get("enabled") is not True:
        return None
    top_n = vn.get("top_n")
    if not isinstance(top_n, int) or isinstance(top_n, bool) or not 1 <= top_n <= 50:
        top_n = DEFAULT_VECTOR_NEIGHBOR_TOP_N
    min_sim = vn.get("min_similarity")
    if (not isinstance(min_sim, (int, float)) or isinstance(min_sim, bool)
            or not 0.0 <= float(min_sim) <= 1.0):
        min_sim = DEFAULT_VECTOR_NEIGHBOR_MIN_SIMILARITY
    return {"top_n": top_n, "min_similarity": float(min_sim)}


def _build_vector_neighbor_candidates(
    mem_conn: sqlite3.Connection,
    new_mem: dict,
    cfg: dict,
    vec_cfg: dict,
    tags_cache: dict[str, list[str]],
) -> list[dict]:
    """向量近邻补强候选：**不要求维度交集**，按余弦 Top-N 召回旧记忆。

    与 ``prescreen`` 的区别：
    - 本通道是**加法**——只在既有维度 OR 全量召回之上补人，永不替换/截断原候选集；
    - embed 不可达 / 向量检索异常 → 返回空列表，原候选集原样保留（绝不清空、
      也不触发 skip_conflict 短路）；
    - 带 ``_recall_channel=vector_neighbor`` 标记，便于排障与后续差异化策略。

    过滤与主候选池同一口径：status=rejected 排除；TTL 过期排除（D-52）；自身排除。
    """
    top_n = int(vec_cfg["top_n"])
    min_sim = float(vec_cfg["min_similarity"])
    try:
        vec = vector_mod.embed((new_mem.get("content", "") or ""), cfg)
    except Exception as e:  # noqa: BLE001 —— 补强通道 fail-open，不阻塞主链
        logger.warning("L3 向量近邻召回不可用（embed 异常）→ 保持原候选集: %s", e)
        return []
    if vec is None:
        logger.warning("L3 向量近邻召回不可用（embedding 端点不可达）→ 保持原候选集")
        return []
    try:
        # 多取几条，抵消自身 / 过期 / rejected 过滤造成的损耗
        rows = vector_mod.vector_search(mem_conn, vec, limit=top_n + 5)
    except Exception as e:  # noqa: BLE001
        logger.warning("L3 向量近邻召回不可用（vector_search 异常）→ 保持原候选集: %s", e)
        return []

    self_id = str(new_mem.get("memory_id") or "")
    out: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("memory_id") or "")
        if not mid or mid == self_id:
            continue
        score_val = row.get("score")
        if not isinstance(score_val, (int, float)) or isinstance(score_val, bool):
            continue
        score = float(score_val)
        if score < min_sim:
            continue
        mem = memory_dao.get_memory(mem_conn, mid)
        if not mem or mem.get("status") == "rejected":
            continue
        if _memory_ttl_expired(mem):
            continue
        tags = mem.get("tags") or []
        tags_cache[mid] = tags
        out.append({
            "memory_id": mid,
            "content": mem.get("content") or row.get("content") or "",
            "priority": mem.get("priority") if mem.get("priority") is not None else row.get("priority"),
            "updated_at": mem.get("updated_at") or row.get("updated_at"),
            "score": score,
            "tags": tags,
            "_recall_channel": VECTOR_NEIGHBOR_CHANNEL,
        })
        if len(out) >= top_n:
            break
    return out


def _merge_candidate_lists(primary: list[dict], secondary: list[dict]) -> list[dict]:
    """两路候选按 memory_id 去重合并（primary 在前，重复时保留 primary 的来源标记）。"""
    merged: list[dict] = []
    seen: set[str] = set()
    for c in list(primary) + list(secondary):
        mid = str((c or {}).get("memory_id") or "")
        if not mid or mid in seen:
            continue
        seen.add(mid)
        merged.append(c)
    return merged


#: 预筛降级哨兵：embed 不可达且 fallback=skip_conflict 时的返回标记。
#: 调用方（build_candidate_groups）识别后清空该新记忆候选 → resolve_conflicts
#: 短路直接 store（零 LLM 调用）。区别于 None（回退全量召回，宁贵勿漏）。
PRESCREEN_SKIP_CONFLICT = "__PRESCREEN_SKIP_CONFLICT__"


def _record_prescreen_skip_run(
    mem_conn: sqlite3.Connection,
    bucket_key: str,
    count: int,
    bucket_ctx,
) -> None:
    """T-132：预筛降级可观测标记。

    embed 不可达且 fallback=skip_conflict 时，候选被清空、短路直接 store，
    本就不调 LLM、不走正常裁决路径 → 原 action_counts["skip"]（LLM 判无变化）
    与之同名混淆、且降级完全不可见。此处独立记一条 refine_run，
    action_counts={"prescreen_skipped": count}，供 A/B 观测 / metrics 端点识别。
    """
    from sgme.data.refine_dao import RefineRunRecorder

    pv = PromptStore().get("l1_conflict", bucket_ctx)
    run_id = RefineRunRecorder.start(
        mem_conn, file_id=bucket_key, stage="l1_conflict",
        version=pv.version, variant=pv.variant,
        provider="prescreen_skip", bucket_key=bucket_key,
    )
    RefineRunRecorder.finish(
        mem_conn, run_id, memories_count=count,
        action_counts={"prescreen_skipped": count}, status="ok", error=None,
    )


def _build_prescreened_candidates(
    mem_conn: sqlite3.Connection,
    new_mem: dict,
    cfg: dict,
    prescreen: dict,
    tags_cache: dict[str, list[str]],
    dims: list[str],
) -> list[dict] | None | str:
    """向量预筛候选：向量 Top-K ∪ 维度 Top-N（priority 降序），按 memory_id 去重。

    2026-08-12 成本治理：记忆库 9k+ 时维度 OR 全量召回使单次 l1_conflict 消耗
    67-100 万 tokens。预筛把单记忆候选限制在 vector_top_k + dimension_top_n
    （默认 50+50），prompt 降到 ~2 万 tokens（降 98%）。

    返回语义（2026-08-16 T-4x 成本治理，embed 不可达时的策略分流）：
    - list[dict]：预筛成功，候选 = 向量 Top-K ∪ 维度 Top-N
    - None：embed 不可达，fallback=full_recall → 调用方回退维度 OR 全量召回
      （历史行为，宁贵勿漏；08-11/12 单日 9800 万 tokens 的元凶）
    - PRESCREEN_SKIP_CONFLICT：embed 不可达，fallback=skip_conflict → 调用方
      清空该新记忆候选，resolve_conflicts 短路直接 store（零 LLM 调用）。
      向量链路异常时召回质量不可信，先保数据落地，事后补检。
    """
    vector_top_k = int(prescreen.get("vector_top_k", DEFAULT_TOP_K))
    dimension_top_n = int(prescreen.get("dimension_top_n", DEFAULT_TOP_K))
    fallback = prescreen.get("fallback", "full_recall")

    # 1. 向量 Top-K（语义候选，可命中维度不重叠的记忆）
    try:
        vec = vector_mod.embed((new_mem.get("content", "") or ""), cfg)
        if vec is None:
            if fallback == "skip_conflict":
                logger.warning("L1.5 向量预筛降级：embedding 端点不可达，fallback=skip_conflict 跳过冲突检测")
                return PRESCREEN_SKIP_CONFLICT
            logger.warning("L1.5 向量预筛降级：embedding 端点不可达，回退全量召回（fallback=full_recall）")
            return None
        vec_cands = vector_mod.vector_search(mem_conn, vec, limit=vector_top_k)
    except Exception as e:
        if fallback == "skip_conflict":
            logger.warning("L1.5 向量预筛异常，fallback=skip_conflict 跳过冲突检测: %s", e)
            return PRESCREEN_SKIP_CONFLICT
        logger.warning("L1.5 向量预筛异常，回退全量召回: %s", e)
        return None

    # 2. 维度 OR 候选（现状召回语义），截断到 dimension_top_n
    # T-202 B2：排序由 priority DESC 改为 updated_at DESC——priority 排序让
    # 高优先级老记忆永久霸榜占满 top_n，「新替旧」在候选池侧被对冲（与
    # T-203 F1 注入侧排序修正同理）；新记忆 updated_at 更近，最可能与新记忆
    # 形成同主体关系，才是裁决需要的候选。
    dim_cands: list[dict] = []
    if dims:
        dim_cands = memory_dao.list_memories_by_dimension(
            mem_conn, list(dims), match="any",
            # T-205 v0.4②：expired 记忆退出候选池（减肥——过期记忆不再参与
            # 裁决对照；知识仍可经 /v1/search 与 L0 正文检索回溯）
            limit=_UNLIMITED_RECALL_LIMIT, include_expired=False,
        )
        dim_cands.sort(key=lambda c: (c.get("updated_at", "") or ""), reverse=True)
        dim_cands = dim_cands[:dimension_top_n]

    # 3. 并集去重（向量候选在前，维度候选补充）
    merged: list[dict] = []
    seen: set[str] = set()
    for c in vec_cands:
        if c["memory_id"] not in seen:
            seen.add(c["memory_id"])
            c["tags"] = _memory_tags(mem_conn, c["memory_id"], tags_cache)
            merged.append(c)
    for c in dim_cands:
        if c["memory_id"] not in seen:
            seen.add(c["memory_id"])
            c["tags"] = _memory_tags(mem_conn, c["memory_id"], tags_cache)
            merged.append(c)
    return merged


def build_candidate_groups(
    mem_conn: sqlite3.Connection,
    new_memories: list[dict],
    top_k: int = DEFAULT_TOP_K,
    per_memory_budget_tokens: int | None = None,
    cfg: dict | None = None,
    prescreen: dict | None = None,
    stats: dict | None = None,
) -> tuple[list[CandidateGroup], bool]:
    """按新记忆分组构建候选池：标签 OR 预过滤 + 全量召回 + 单记忆预算 top-k。

    铁律 #7 语义（2026-08-11 T-18 治理，替代 B2 遗留的整池 char_budget 截断）：
    - 不截断全量召回：每组候选 = 与该新记忆共享任一维度的全部旧记忆（等效 LIMIT 无限）
    - 仅单记忆候选超上下文预算 → 按 priority 降序 top-k 截断 + truncated（anomaly_warn）
    - 分组即批边界的最小单元：同一新记忆只进一批

    向量预筛（2026-08-12 成本治理，prescreen 配置）：
    - prescreen.enabled=true 且向量可用 → 候选 = 向量 Top-K ∪ 维度 Top-N（见
      _build_prescreened_candidates），单记忆候选 ≤ vector_top_k + dimension_top_n
    - embed 不可达 / 向量检索异常 → 自动回退全量召回（宁贵勿漏）
    - prescreen 未配置或 enabled=false → 完全现状（全量召回 + 预算 top-k）

    向量近邻补强（2026-11-30，``l3_adjudicate.candidate_recall.vector_neighbors``，
    默认关 = 零回归）：
    - 仅在 prescreen 未尝试时挂载（prescreen 自带向量通道，不重复编码）；
    - 在维度 OR 全量召回之外**追加**余弦 Top-N 候选（不要求维度交集）；
    - embed / 向量检索不可用 → 补强为空，原候选集原样保留（fail-open，绝不清空）。

    per_memory_budget_tokens=None → 用 DEFAULT_CHAR_BUDGET 字符预算折算（兼容直调入口）。
    返回 (groups, any_truncated)。

    stats（可选）：调用方传入的 dict，本函数填充 ``prescreen_skipped``（因 embed
    不可达走 skip_conflict 降级、清空候选的新记忆数）与 ``vector_neighbor_added``
    （向量近邻补强新增的候选条数）。
    """
    if per_memory_budget_tokens is None:
        per_memory_budget_tokens = int(DEFAULT_CHAR_BUDGET / CHARS_PER_TOKEN)
    tags_cache: dict[str, list[str]] = {}
    groups: list[CandidateGroup] = []
    any_truncated = False
    prescreen_skipped = 0
    vector_neighbor_added = 0
    for i, new_mem in enumerate(new_memories):
        dims = new_mem.get("dimension_ids", new_mem.get("dimensions", []))
        cands: list[dict] = []
        prescreen_used = False
        prescreen_attempted = False
        if prescreen and cfg and prescreen.get("enabled", False):
            prescreen_attempted = True
            pc = _build_prescreened_candidates(mem_conn, new_mem, cfg, prescreen, tags_cache, dims)
            if pc is PRESCREEN_SKIP_CONFLICT:
                # fallback=skip_conflict：向量链路异常 → 清空候选（无候选 = 短路直接 store，
                # resolve_conflicts 不调 LLM），保数据落地不烧全量召回的钱
                logger.warning(
                    "L1.5 预筛跳过冲突检测（fallback=skip_conflict）: 新记忆#%d 直接 store", i,
                )
                prescreen_used = True
                prescreen_skipped += 1
            elif pc is not None:
                cands = pc
                prescreen_used = True
        if not prescreen_used and dims:
            cands = memory_dao.list_memories_by_dimension(
                mem_conn, list(dims), match="any",
                # 全量召回不截断（铁律 #7）：等效 LIMIT 无限
                # T-205 v0.4②：expired 记忆退出候选池
                limit=_UNLIMITED_RECALL_LIMIT, include_expired=False,
            )
            # 候选按 priority 降序：超预算截断时优先保留高价值候选
            cands.sort(key=lambda c: (c.get("priority", 0) or 0), reverse=True)
            for c in cands:
                c["tags"] = _memory_tags(mem_conn, c["memory_id"], tags_cache)
        # 候选召回补强（默认关）：prescreen 未尝试时，追加「无维度交集但语义近」的
        # 向量 Top-N。放在维度候选之前——单组超预算 top-k 截断时先保语义近邻。
        if not prescreen_attempted and cfg:
            vn_cfg = _resolve_vector_neighbor_cfg(cfg)
            if vn_cfg:
                vec_extra = _build_vector_neighbor_candidates(
                    mem_conn, new_mem, cfg, vn_cfg, tags_cache,
                )
                if vec_extra:
                    vector_neighbor_added += len(vec_extra)
                    logger.info(
                        "L3 向量近邻召回补强: 新记忆#%d +%d 条（top_n=%d, min_similarity=%.2f）",
                        i, len(vec_extra), vn_cfg["top_n"], vn_cfg["min_similarity"],
                    )
                    cands = _merge_candidate_lists(vec_extra, cands)
        truncated = False
        group = CandidateGroup(i, new_mem, cands)
        if cands and estimate_group_tokens(group) > per_memory_budget_tokens:
            logger.warning(
                "L1.5 单记忆候选 %d 条超上下文预算（%d tokens）→ top-%d 截断 + anomaly_warn",
                len(cands), per_memory_budget_tokens, top_k,
            )
            group.candidates = cands[:top_k]
            group.truncated = True
            any_truncated = True
        groups.append(group)
    if stats is not None:
        stats["prescreen_skipped"] = prescreen_skipped
        stats["vector_neighbor_added"] = vector_neighbor_added
    return groups, any_truncated


def build_candidate_pool(
    mem_conn: sqlite3.Connection,
    new_memories: list[dict],
    top_k: int = DEFAULT_TOP_K,
    char_budget: int | None = None,
    cfg: dict | None = None,
    prescreen: dict | None = None,
) -> tuple[list[dict], bool]:
    """构建候选池（兼容入口）：按新记忆分组全量召回，合并去重返回。

    语义（铁律 #7，2026-08-11 T-18 治理）：
    - 不截断全量召回：不再对整池做 char_budget 截断（旧 B2 实现违背铁律，可能漏冲突）
    - char_budget 仅作用于单记忆候选：某条新记忆的候选超预算 → top-k 截断 + anomaly_warn
    - prescreen 配置（2026-08-12 成本治理）→ 透传 build_candidate_groups 向量预筛

    返回 (候选列表, anomaly_warn)。
    """
    per_memory_tokens = None
    if char_budget is not None:
        per_memory_tokens = int(char_budget / CHARS_PER_TOKEN)
    groups, warn = build_candidate_groups(
        mem_conn, new_memories, top_k=top_k, per_memory_budget_tokens=per_memory_tokens,
        cfg=cfg, prescreen=prescreen,
    )
    pool: list[dict] = []
    seen: set[str] = set()
    for g in groups:
        for c in g.candidates:
            if c["memory_id"] not in seen:
                seen.add(c["memory_id"])
                pool.append(c)
    return pool, warn


# ---------- 分批（铁律 #7：按上下文预算分批，同一新记忆只进一批） ----------

@dataclass
class Batch:
    """一批送检单元：若干新记忆（各带自己的候选）→ 一次 LLM 裁决。

    - start_index：本批第一条新记忆在全局 new_memories 中的下标（裁决索引重映射）
    - candidates：批内候选并集（按新记忆顺序去重，全部候选均参与比对）
    """
    new_memories: list[dict]
    start_index: int
    candidates: list[dict]


def _merge_group_candidates(groups: list[CandidateGroup]) -> list[dict]:
    """合并多个分组的候选（按组顺序去重，同一候选只出现一次）。"""
    merged: list[dict] = []
    seen: set[str] = set()
    for g in groups:
        for c in g.candidates:
            if c["memory_id"] not in seen:
                seen.add(c["memory_id"])
                merged.append(c)
    return merged


def build_batches(
    groups: list[CandidateGroup],
    batch_budget: int,
    chars_per_token: float = CHARS_PER_TOKEN,
    template_overhead_tokens: int = TEMPLATE_OVERHEAD_TOKENS,
    estimate_mode: str = "union",
) -> list[Batch]:
    """按上下文预算分批：同一新记忆只进一批，每批不超过预算。

    贪心装箱（保持新记忆顺序）：
    - 每组（新记忆 + 其全部候选）整体放入一批，不拆散 → 同一新记忆只进一批
    - 当前批累积（模板开销 + 各组估算）再加下组超预算 → 开新批
    - 单组自身超预算（新记忆内容极大）→ 单独成批不丢弃（宁超不丢，记日志）

    estimate_mode（ST-58/T-295，B3b）：
    - ``union``（默认）：估算按**批内候选并集**计费——与实际 prompt 构成一致
      （``_merge_group_candidates`` 去重后全部候选参与比对），共享候选只计一次；
    - ``sum``：旧口径回退开关，各组估算之和累加（共享候选重复计费，
      生产实测批级估算高估 1.3~1.8 倍）。⚠️ B3a 常量标定与 B3b 成对落地，
      禁止单落常量不落口径（单落会抬高单组估算 → 批数上升、成本反向增加）。
    """
    batches: list[Batch] = []
    if not groups:
        return batches
    cur_groups: list[CandidateGroup] = []
    cur_cost = 0
    cur_start = groups[0].new_memory_index
    # B3b 并集口径的批内累积状态（sum 模式不维护，零额外开销）
    union_ids: set[str] = set()
    union_cand_chars = 0     # 并集候选正文总字符（去重后）
    union_new_chars = 0      # 批内新记忆字符总量（各组新记忆天然不重复）

    def flush() -> None:
        nonlocal cur_groups, cur_cost
        if cur_groups:
            batches.append(Batch(
                new_memories=[g.new_memory for g in cur_groups],
                start_index=cur_start,
                candidates=_merge_group_candidates(cur_groups),
            ))
        cur_groups = []
        cur_cost = 0

    for g in groups:
        g_new = len(g.new_memory.get("content", "") or "") + FORMAT_CHARS_PER_NEW_MEMORY
        g_ids = {str(c.get("memory_id")) for c in g.candidates}
        g_cand_chars = sum(len(c.get("content", "") or "") for c in g.candidates)
        fresh: set[str] = set()
        fresh_chars = 0
        cost = 0
        alone = 0
        # flush 后需按清零后的批内状态重算（union 口径的 trial 随并集状态变化）
        for _attempt in range(2):
            if estimate_mode == "union":
                fresh = g_ids - union_ids
                fresh_chars = sum(
                    len(c.get("content", "") or "") for c in g.candidates
                    if str(c.get("memory_id")) in fresh
                )
                # trial cost = 加入本组后的批内并集估算（已含全批，不再叠加 cur_cost）
                cost = math.ceil((
                    union_cand_chars + fresh_chars
                    + FORMAT_CHARS_PER_CANDIDATE * (len(union_ids) + len(fresh))
                    + union_new_chars + g_new
                ) / chars_per_token)
                # 单组自身超预算检查用「该组独占并集」口径（与 sum 模式的组估算同义）
                alone = math.ceil((
                    g_cand_chars + FORMAT_CHARS_PER_CANDIDATE * len(g.candidates) + g_new
                ) / chars_per_token)
                trial_total = cost
            else:
                cost = estimate_group_tokens(g, chars_per_token)
                alone = cost
                trial_total = cur_cost + cost
            if cur_groups and template_overhead_tokens + trial_total > batch_budget:
                flush()
                cur_start = g.new_memory_index
                continue
            break
        if alone > batch_budget and not cur_groups:
            # 单组自身超预算：独立成批不丢弃（每批不超过预算的例外，宁超不丢）
            logger.warning(
                "L1.5 单组（新记忆#%d）估算 %d tokens 超批预算 %d → 独立成批不丢弃",
                g.new_memory_index, alone, batch_budget,
            )
        cur_groups.append(g)
        if estimate_mode == "union":
            union_ids |= g_ids
            union_cand_chars += fresh_chars
            union_new_chars += g_new
            cur_cost = cost  # cost 已是加入本组后的并集估算
        else:
            cur_cost += cost
    flush()
    return batches


# ---------- TTL 回填（T-205：收敛到 ttl_policy 单一实现，防两份漂移） ----------

def _backfill_ttl(ttl_days: int | None, dimension_ids: list[str], dimensions: list[dict],
                  memory_type: str | None = None, type_axis: str | None = None,
                  type_axis_days: dict | None = None) -> int | None:
    """委托 ``ttl_policy.backfill_ttl``（C2 语义 + T-475 type_axis 分层）。"""
    from sgme.engine.ttl_policy import backfill_ttl

    return backfill_ttl(
        ttl_days, dimension_ids, dimensions, memory_type=memory_type,
        type_axis=type_axis, type_axis_days=type_axis_days,
    )


# ---------- F1 近似查重：配置读取与校验（L1.5 P1，T-167 词法扩展） ----------

#: near_dup 出厂保守值（配置缺失/非法时回退此组；不静默降档）。
#: threshold=0.92 为首发保守示值——bigram 标定参照，向量口径首标定以 P1 观察期为准；
#: gray_zone=0.85 为灰区下界（灰区只聚合计数 + 明细抽样，供阈值校准回算）。
DEFAULT_NEAR_DUP: dict = {
    "enabled": True,
    "threshold": 0.92,
    "gray_zone": 0.85,
    # 2026-11-08 用户定：≥threshold 直接判 discarded（不人工复核）；行保留可审计/可翻案。
    "auto_discard": True,
}

#: E2 影子计数阈值（2026-11-05）：score ∈ [0.90, threshold) 记 shadow——
#: 回答「threshold 若下调到 0.90，会多拦多少」；**只计数不改判定**（真下调阈值
#: 需另一决策）。刻意硬编码而非配置键：这是为阈值决策积累数据的观察口径，
#: 不是可调产品参数（避免观察口径随部署漂移）。
NEAR_DUP_SHADOW_THRESHOLD: float = 0.90


def _near_dup_cfg(cfg: dict | None) -> dict:
    """读取并校验 l3_adjudicate.near_dup 配置，返回含 enabled/threshold/gray_zone 的字典。

    缺省键回退出厂保守值（配置丢失不静默降档）；单键类型非法（字符串/布尔等）
    回退该键出厂值；跨键校验 ``0 <= gray_zone < threshold <= 1``（近似命中阈值
    必须高于灰区下界，否则分层失效）——非法值 WARNING + 整组回退出厂值。
    任何读取异常同样回退出厂值（配置问题绝不放行非法值、不阻塞落库主链）。
    """
    base = dict(DEFAULT_NEAR_DUP)
    try:
        l15_cfg = cfg.get("l3_adjudicate") if isinstance(cfg, dict) else None
        nd = l15_cfg.get("near_dup") if isinstance(l15_cfg, dict) else None
        if isinstance(nd, dict):
            if isinstance(nd.get("enabled"), bool):
                base["enabled"] = nd["enabled"]
            if isinstance(nd.get("auto_discard"), bool):
                base["auto_discard"] = nd["auto_discard"]
            for k in ("threshold", "gray_zone"):
                v = nd.get(k)
                # bool 是 int 子类，显式排除；仅接受 int/float 数值
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    base[k] = float(v)
        gz, th = base["gray_zone"], base["threshold"]
        if not 0.0 <= gz < th <= 1.0:
            logger.warning(
                "near_dup 配置非法（gray_zone=%s, threshold=%s；需满足 "
                "0<=gray_zone<threshold<=1）→ 回退出厂保守值",
                gz, th,
            )
            return dict(DEFAULT_NEAR_DUP)
        return base
    except Exception as e:
        logger.warning("near_dup 配置读取异常 → 回退出厂保守值: %s", e)
        return dict(DEFAULT_NEAR_DUP)


# ---------- 四动作落库 ----------

def _exact_dup_check(mem_conn: sqlite3.Connection, content: str | None) -> str | None:
    """T-167：落库前 content **全池**精确查重（active），命中返回既有 memory_id。

    背景：候选池按上下文预算分批+截断（架构约束 7），早期记忆沉底后同事实
    反复 store（2026-09-14 清理 3,874 条后立此治本项，实测 TOP 重复组 68 条、
    月增约 1,200 条多余）。LLM 裁决只能看到候选池内的重复，全池短路补上
    「候选池外已存在同 content」的盲区。附带 benefit：省一次 INSERT + FTS 同步。

    D21-21（2026-12-02）：命中不再 skip 丢弃，改 **CONFIRM**——全池同内容
    = 同一事实再次出现（独立来源），证据要 +1，而不是把新证据扔掉。
    """
    if not content:
        return None
    row = mem_conn.execute(
        "SELECT memory_id FROM memories WHERE content=? AND status='active' LIMIT 1",
        (content,),
    ).fetchone()
    return row[0] if row else None


#: D21-22：PENDING_EVIDENCE 的 notes 标记（记忆侧候审队列的机器可读锚点）。
#: 与 operations/review.py 的 PENDING_EVIDENCE_MARK 同串——两层各留一份字符串，
#: 避免 engine（低层）反向 import operations（高层）。
PENDING_EVIDENCE_MARK: str = "PENDING_EVIDENCE"


def _confirm_exact_duplicate(
    mem_conn: sqlite3.Connection,
    new_mem: dict,
    source_ref: str | None,
) -> str | None:
    """D21-21 顺序守卫：先 CONFIRM（全池同内容），命中返回既有 memory_id。

    这是「CONFIRM 优先于近重复判定」的落地点：任何 store 退化路径在调用
    ``_quarantine_if_near_dup`` 之前先过本函数；同内容再次出现 → 证据 +1，
    不新增行、不进隔离表。返回 None = 无精确重复，调用方继续走近重复/落库。
    """
    existing = _exact_dup_check(mem_conn, new_mem.get("content"))
    if not existing:
        return None
    if memory_dao.confirm_memory(mem_conn, existing, source_ref=source_ref):
        logger.info(
            "L3 CONFIRM（全池同内容）: existing=%s evidence_count+1（不新增行）",
            existing,
        )
        return existing
    return None


# ---------- confirm/update 归一化兑底（T-483，2026-12-03） ----------

#: 冲突比对归一化：空白/中英标点一律去除（保留 ``/ _ :`` 等路径/时间/标识符字符）。
_CONFLICT_PUNCT_RE = re.compile(
    r"[\s，。！？、；\"'“”‘’（）()\[\]{}<>《》!?,.;·…—]+"
)
#: MSYS 风格盘符路径（/d/work）与 Windows 风格（D:\work）统一为 d:/work。
_MSYS_DRIVE_RE = re.compile(r"(?<![A-Za-z0-9])/([A-Za-z])/")

#: 严格超集判定：归一化后候选完整出现在新正文中，且多出的内容 ≥ 该字符数。
#: 4 是「无信息量差异（的/了/标点）」与「真实增量（数量/时间/范围/属性）」的经验分界；
#: 真实锚点 update_notes 多出 16 字符，远高于该线。
RECONCILE_SUPERSET_MIN_EXTRA = 4

#: 等价判定：新正文的字符二元组 ≥ 90% 出现在候选里，且候选二元组 ≥ 80% 出现在新正文里。
#: 实测标定（v006 锚点）：C2 = 95.2% / 85.1%（等价），C3 = 97.7% / 95.6%（等价）；
#: 真增量样本 escape_path = 69.0% / 87.9%（不满足），update_notes 超集 = 51.6% / 100%。
RECONCILE_EQUIV_MIN_COVER_NEW = 0.90
RECONCILE_EQUIV_MIN_COVER_CAND = 0.80

#: 兑底改判计数（进程内；跨进程回算走 refine_runs provider="reconcile" 的独立
#: 记录——不新增库表/列）。
RECONCILE_STATS: Counter = Counter()


def _norm_conflict_content(text: str | None) -> str:
    """归一化冲突比对正文（确定性，零 LLM）：

    - NFKC：全角→半角；
    - 反斜杠→正斜杠，MSYS 盘符写法 ``/d/work`` 与 ``D:\\work`` 统一为 ``d:/work``；
    - 去空白、中英标点，英文小写；保留 ``/ _ :`` 等路径/时间/标识符字符。

    仅用于「同一事实」的关系判定，不改变任何落库正文。
    """
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = s.replace("\\", "/")
    s = _MSYS_DRIVE_RE.sub(r"\1:/", s)
    s = _CONFLICT_PUNCT_RE.sub("", s)
    return s.lower()


def _conflict_bigrams(text: str) -> set[str]:
    """字符二元组集合（长度 1 的文本退化为单字符集）。"""
    if not text:
        return set()
    return {text[i:i + 2] for i in range(len(text) - 1)} or {text}


def _digit_tokens(text: str) -> tuple[str, ...]:
    """提取数字串（数量/时间/版本变化 = 增量，等价判定必须一致）。"""
    return tuple(re.findall(r"\d+(?:\.\d+)?", text))


def _is_strict_superset(new_norm: str, cand_norm: str) -> bool:
    """归一化后候选完整出现在新正文里，且多出的内容达到最小增量长度。"""
    if not cand_norm:
        return False
    return (
        cand_norm in new_norm
        and (len(new_norm) - len(cand_norm)) >= RECONCILE_SUPERSET_MIN_EXTRA
    )


def _is_conflict_equivalent(new_norm: str, cand_norm: str) -> bool:
    """归一化后是否「等价复述」：仅措辞/语序/路径写法差异，无信息增量。

    判定顺序（宁保守勿误合）：
    1. 完全相同 → True；
    2. 任何一方是另一方严格子串 → False（方向性差异 = 有增量或缺信息）；
    3. 数字串不同 → False（数量/时间/版本变化是增量）；
    4. 双向字符二元组覆盖率均达阈值 → True。
    """
    if not new_norm or not cand_norm:
        return False
    if new_norm == cand_norm:
        return True
    if new_norm in cand_norm or cand_norm in new_norm:
        return False
    if _digit_tokens(new_norm) != _digit_tokens(cand_norm):
        return False
    g_new, g_cand = _conflict_bigrams(new_norm), _conflict_bigrams(cand_norm)
    inter = len(g_new & g_cand)
    return (
        inter / len(g_new) >= RECONCILE_EQUIV_MIN_COVER_NEW
        and inter / len(g_cand) >= RECONCILE_EQUIV_MIN_COVER_CAND
    )


def _reconcile_confirm_update(
    action: str,
    new_content: str | None,
    candidates: list[dict],
) -> tuple[str, list[str], str]:
    """确定性纠正 LLM 的 confirm/update 边界误判（T-483，不调 LLM）。

    背景：v006 提示词把三条硬约束写进 prompt 后，q3s8 仍 3/3 把「有增量」判 confirm
    （update_notes）、3/3 把「零增量复述」判 update（C2/C3）——模型先验压过规则。
    因此把边界判定下沉为解析层后处理：

    - 判 confirm，但新正文是某候选的**严格超集**（新增数量/时间/范围/属性等）→ update；
    - 判 update，但与某候选**归一化等价**（仅措辞/语序/路径写法差异）→ confirm；
    - 其他情况零改判。

    Args:
        action: 模型给出的动作（只处理 confirm/update）。
        new_content: 新记忆正文。
        candidates: 已按 ``candidate_ids`` 解析出的候选 ``[{memory_id, content}, ...]``。

    Returns:
        ``(action, candidate_ids, note)``：
        - ``note`` 为空 = 未改判，调用方保留原 ``action`` / ``candidate_ids``；
        - ``note`` 非空 = 已改判，``candidate_ids`` 为改判后的单候选口径。
    """
    if action not in ("confirm", "update"):
        return action, [], ""
    new_norm = _norm_conflict_content(new_content)
    if not new_norm:
        return action, [], ""
    resolved = [
        (str(c.get("memory_id")), _norm_conflict_content(c.get("content")))
        for c in (candidates or [])
        if isinstance(c, dict) and c.get("memory_id")
    ]
    if not resolved:
        return action, [], ""

    if action == "confirm":
        # 严格超集取「最长的被包含候选」：多候选中信息最贴合的那条才是 update 目标
        supersets = [(cid, cn) for cid, cn in resolved if _is_strict_superset(new_norm, cn)]
        if supersets:
            cid, _ = max(supersets, key=lambda x: len(x[1]))
            return (
                "update", [cid],
                f"reconcile:confirm→update（新正文为候选 {cid} 的严格超集，含增量）",
            )
        return action, [], ""

    equivalents = [
        (cid, cn) for cid, cn in resolved if _is_conflict_equivalent(new_norm, cn)
    ]
    if equivalents:
        g_new = _conflict_bigrams(new_norm)

        def _coverage(item: tuple[str, str]) -> float:
            g_cand = _conflict_bigrams(item[1])
            return len(g_cand & g_new) / len(g_cand) if g_cand else 0.0

        cid, _ = max(equivalents, key=_coverage)
        return (
            "confirm", [cid],
            f"reconcile:update→confirm（归一化后与候选 {cid} 等价，仅措辞/路径差异）",
        )
    return action, [], ""


def _near_dup_check(
    mem_conn: sqlite3.Connection,
    content: str | None,
    cfg: dict,
    *,
    precomputed_sim: float | None = None,
) -> NearDupResult:
    """F1 近似查重（L1.5 P1，T-167 词法扩展）：落库前全池向量近似检索（limit=1）。

    动机：_exact_dup_check 只拦完全相同 content，换措辞重复漏过率 4.5%
    （副本库 400 条抽样 18 条）。判定运行于向量（bge-m3）口径，threshold=0.92
    为首发保守示值（宁少拦不误杀），向量口径首标定以 P1 观察期为准。

    四分支（fail-open，绝不阻塞落库主链）：
    1. embed 不可达（None/异常）→ 放行 + WARNING ``near_dup embed failed``；
    2. vector_search 异常 → 放行 + WARNING ``near_dup vector_search failed``；
    3. 检索空 → 放行（正常）；
    4. 有结果：score≥threshold → hit=True（调用方写隔离表）；gray_zone≤score<threshold
       → gray=True（放行落库，计数 + 10% 明细抽样日志）；score<gray_zone → 放行。
       E2（2026-11-05）追加正交标记：score ∈ [0.90, threshold) → shadow=True
       （只计数，判定仍按上面三分支走，行为零变化）。

    precomputed_sim（F3 复用位，P1 仅预留不接线）：传入值 < gray_zone 时直接放行
    免二次查询；≥ gray_zone 时正常检索（F1 需要 matched_id 与精确分数）。
    """
    nd = _near_dup_cfg(cfg)
    if nd["enabled"] is False:
        return NearDupResult(None, 0.0, False)

    # F3 复用位：低相似直接放行（免二次 embed+检索）；高相似继续正常检索
    if precomputed_sim is not None and precomputed_sim < nd["gray_zone"]:
        return NearDupResult(None, 0.0, False)

    try:
        vec = vector_mod.embed(content or "", cfg)
    except Exception as e:  # embed 内部已有降级链，此处兜底异常形态
        logger.warning("near_dup embed failed: %s", e)
        return NearDupResult(None, 0.0, False)
    if vec is None:
        logger.warning("near_dup embed failed")
        return NearDupResult(None, 0.0, False)

    try:
        rows = vector_mod.vector_search(mem_conn, vec, limit=1)
    except Exception as e:
        logger.warning("near_dup vector_search failed: %s", e)
        return NearDupResult(None, 0.0, False)
    if not rows:
        return NearDupResult(None, 0.0, False)

    top = rows[0]
    mid = top.get("memory_id")
    score = float(top.get("score", 0.0) or 0.0)
    if score >= nd["threshold"]:
        return NearDupResult(mid, score, hit=True)
    # E2 影子计数（2026-11-05）：[0.90, threshold) → shadow=True（若阈值=0.90 会被拦）。
    # 独立于 gray_zone 判定：默认 gray_zone=0.85 时 shadow 是灰区子集；若配置把
    # gray_zone 调到 0.90 以上，score ∈ [0.90, gray_zone) 仍记 shadow（定义优先）。
    shadow = score >= NEAR_DUP_SHADOW_THRESHOLD
    if score >= nd["gray_zone"]:
        # 灰区：调用方聚合计数；明细 10% 抽样日志（防日志淹没，用于阈值校准回算）
        if random.random() < 0.1:
            logger.info(
                "near_dup 灰区命中（抽样）: score=%s matched_id=%s shadow=%s content=%s",
                round(score, 4), mid, shadow, (content or "")[:80],
            )
        return NearDupResult(mid, score, hit=False, gray=True, shadow=shadow)
    if shadow:
        # 仅当配置把 gray_zone 抬到 0.90 以上才会走到这里：影子区间仍要留痕。
        return NearDupResult(mid, score, hit=False, shadow=True)
    return NearDupResult(None, 0.0, False)  # 低于灰区：放行，与修复前逐字一致


def _quarantine_if_near_dup(
    mem_conn: sqlite3.Connection,
    new_mem: dict,
    cfg: dict,
    result: AdjudicationResult,
    source_ref: str | None = None,
) -> bool:
    """F1 落库前守卫（L1.5 P1，T1.6）：近似重复命中 → 写隔离表 + 调用方 skip。

    返回 True = 调用方 skip 本记忆（不落 memories）；False = 照常落库。
    - 灰区（gray_zone ≤ score < threshold）：只聚合计数（result.near_dup_gray），放行；
    - 影子（score ∈ [0.90, threshold)）：额外计数（result.near_dup_shadow），放行——
      E2（2026-11-05）只记「阈值若=0.90 会被拦」的候选量，**不改判定**；
    - 命中（score ≥ threshold）：计数（result.near_dup_quarantined）+ 内容写隔离表
      （near_dup_dao.upsert_hit，UNIQUE 去重）；写入异常仅 WARNING（含 content 全文，
      留档待手工恢复），skip 照旧；
    - 判定整体 fail-open：判定异常 → WARNING + 放行 False，绝不阻塞落库主链。
    """
    content = new_mem.get("content") or ""
    try:
        nd = _near_dup_check(mem_conn, content, cfg)
    except Exception as e:  # 判定异常 → 放行（fail-open，绝不阻塞主链）
        logger.warning("L1.5 近似查重判定异常，放行（fail-open）: %s | content=%s", e, content)
        return False
    # E2 影子计数（2026-11-05）：先记 shadow（可能同时是灰区），再走既有灰区/命中分支——
    # 判定行为零变化，只是多一个计数。
    if nd.shadow:
        result.near_dup_shadow += 1
    if nd.gray:
        result.near_dup_gray += 1
        return False
    if not nd.hit:
        return False
    if nd.matched_id is None:  # 防御：hit 不变式（命中必带 matched_id）破坏 → 放行，与 fail-open 一致
        logger.warning("near_dup 命中缺 matched_id（不变式破坏），放行: score=%s | content=%s", nd.score, content)
        return False
    result.near_dup_quarantined += 1
    nd_cfg = _near_dup_cfg(cfg)
    auto = bool(nd_cfg.get("auto_discard"))
    if auto:
        result.near_dup_auto_discarded += 1
    try:
        near_dup_dao.upsert_hit(
            mem_conn, content, nd.matched_id, nd.score,
            source_ref=source_ref,
            dimension_ids=new_mem.get("dimension_ids", new_mem.get("dimensions")),
            status="discarded" if auto else "pending",
            discard_reason=(
                f"auto:score>={nd_cfg['threshold']:.2f}" if auto else None
            ),
        )
    except Exception as e:
        logger.warning(
            "L1.5 隔离表写入失败（skip 照旧，内容留档待手工恢复）: %s | content=%s",
            e, content,
        )
    return True


def _record_near_dup_run(
    mem_conn: sqlite3.Connection,
    bucket_key: str,
    result: AdjudicationResult,
    bucket_ctx,
) -> None:
    """F1 独立计数记录（L1.5 P1，T1.6）：近似查重拦截/灰区数写一条 refine_run。

    与 LLM 批裁决的 action_counts 分开记录（同型记录范式照 ``_record_prescreen_skip_run``），
    避免同名混淆、事后可检索；near_dup_quarantined + near_dup_gray + shadow > 0 才写
    （无信号不产噪音记录）。

    E2（2026-11-05）起 action_counts 恒带 near_dup_shadow_090（形如 0 也记录）——
    阈值调参需要「灰区总量 vs 影子量」配对回算，缺键会让 SQL 聚合漏行。
    """
    n, m = result.near_dup_quarantined, result.near_dup_gray
    s = result.near_dup_shadow
    a = result.near_dup_auto_discarded
    if n + m + s + a <= 0:
        return
    from sgme.data.refine_dao import RefineRunRecorder

    pv = PromptStore().get("l1_conflict", bucket_ctx)
    run_id = RefineRunRecorder.start(
        mem_conn, file_id=bucket_key, stage="l1_conflict",
        version=pv.version, variant=pv.variant,
        provider="near_dup", bucket_key=bucket_key,
    )
    RefineRunRecorder.finish(
        mem_conn, run_id, memories_count=n + m,
        # shadow ⊂ gray（默认 gray_zone=0.85 < 0.90），memories_count 不重复累加；
        # 键名带口径后缀 090：将来若观察 0.88/0.85 可并列加键，不覆盖历史语义。
        action_counts={
            "near_dup_quarantined": n,
            "near_dup_gray": m,
            "near_dup_shadow_090": s,
            "near_dup_auto_discarded": a,
        },
        status="ok", error=None,
    )


# ---------- F2：候选留痕与 empty_pool 记录（L1.5 P1，T1.7） ----------

def _candidate_ids_hash(candidate_ids: list[str]) -> str:
    """F2 候选集留痕（L1.5 P1，T1.7）：批内候选 memory_id 排序拼接后 sha256[:16]。

    排序保证同一候选集（与批内顺序无关）哈希稳定；写入 refine_runs.candidate_ids_hash，
    供「同候选集相同但裁决不同」异常批次排查 + 事后从归档反查同候选集批次（v4 §二.5）。
    """
    joined = "\x1f".join(sorted(candidate_ids))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def _record_empty_pool_run(
    mem_conn: sqlite3.Connection,
    bucket_key: str,
    stored_n: int,
    bucket_ctx,
) -> None:
    """F2 独立记录（L1.5 P1，T1.7）：全空短路分支执行即写一条 refine_run。

    该路径不调批级 finish（无 LLM 批），承载「查了确实无候选」的零候选事实 +
    本路径实际 store 条数（stored_n ≥ 0；同型记录范式照 ``_record_prescreen_skip_run``）。
    与 prescreen/near_dup 同型记录可共存（写入顺序无关）。
    """
    from sgme.data.refine_dao import RefineRunRecorder

    pv = PromptStore().get("l1_conflict", bucket_ctx)
    run_id = RefineRunRecorder.start(
        mem_conn, file_id=bucket_key, stage="l1_conflict",
        version=pv.version, variant=pv.variant,
        provider="empty_pool", bucket_key=bucket_key,
    )
    RefineRunRecorder.finish(
        mem_conn, run_id, memories_count=stored_n,
        action_counts={"empty_pool_store": stored_n}, status="ok", error=None,
    )


def _record_idempotent_skip_run(
    mem_conn: sqlite3.Connection,
    bucket_key: str,
    skipped_n: int,
    bucket_ctx,
) -> None:
    """T1（三缺口补齐 2026-11-14）：幂等跳过独立计数记录。

    幂等跳过（同 source_ref 同内容已存在）不进批、不进 LLM 裁决，批路径的
    action_counts 数不到它——此前与「LLM 判 skip」混在 result.skipped 里不可区分
    （清单：便于区分「没做」与「做了但幂等跳过」）。与 ``_record_prescreen_skip_run``
    / ``_record_empty_pool_run`` 同型：有信号才写一条 provider="idempotent_skip"
    的独立 run，action_counts={"idempotent_skipped": n}。
    """
    if skipped_n <= 0:
        return
    from sgme.data.refine_dao import RefineRunRecorder

    pv = PromptStore().get("l1_conflict", bucket_ctx)
    run_id = RefineRunRecorder.start(
        mem_conn, file_id=bucket_key, stage="l1_conflict",
        version=pv.version, variant=pv.variant,
        provider="idempotent_skip", bucket_key=bucket_key,
    )
    RefineRunRecorder.finish(
        mem_conn, run_id, memories_count=skipped_n,
        action_counts={"idempotent_skipped": skipped_n}, status="ok", error=None,
    )


def _record_no_candidate_run(
    mem_conn: sqlite3.Connection,
    bucket_key: str,
    stored_n: int,
    bucket_ctx,
) -> None:
    """T-321：主路径「无候选默认 store」独立留痕（有信号才写）。

    定位结论（T-321，2026-11-16）：3 文件诊断跑里后两个文件「记忆已落库但零裁决
    记录」是**分支未记账**，不是写入失败——``_record_empty_pool_run`` 只覆盖
    1.6 全空短路分支；主路径里候选组为空的新记忆走「无裁决默认 store」落库，
    批路径 run 的 memories_count 数不到它们、其余同型独立记录（prescreen_skip /
    near_dup / idempotent_skip）各管各的信号，于是这部分 store 在 refine_runs
    完全不可见（``batches==[]`` 的落库段最严重：整文件零 run）。

    本函数与 ``_record_empty_pool_run`` 同型：provider="no_candidate"，
    action_counts={"no_candidate_store": n}，memories_count=n。只统计**实际落库**
    的无候选 store（全池查重/近似重复隔离的 skip 由各自记录承载）。
    """
    if stored_n <= 0:
        return
    from sgme.data.refine_dao import RefineRunRecorder

    pv = PromptStore().get("l1_conflict", bucket_ctx)
    run_id = RefineRunRecorder.start(
        mem_conn, file_id=bucket_key, stage="l1_conflict",
        version=pv.version, variant=pv.variant,
        provider="no_candidate", bucket_key=bucket_key,
    )
    RefineRunRecorder.finish(
        mem_conn, run_id, memories_count=stored_n,
        action_counts={"no_candidate_store": stored_n}, status="ok", error=None,
    )


def _record_fallback_store_run(
    mem_conn: sqlite3.Connection,
    bucket_key: str,
    stored_n: int,
    skipped_n: int = 0,
    bucket_ctx=None,
) -> None:
    """T-321 收尾（2026-12-02）：L1.5 不可用 → 降级直存也必须留痕。

    ``_record_empty_pool_run`` / ``_record_no_candidate_run`` 覆盖的都是「裁决链
    正常跑完、只是没有候选」的分支；L1.5 直接不可用（LLM 链失败 / 裁决抛异常）
    时由 ``pipeline._fallback_direct_store`` 落库，此前**一条 refine_runs 都不
    写**——这是「记忆已落库但 l1_conflict 零记录」（3 文件诊断跑后两个文件的
    表观形态）唯一仍可复现的写入路径。

    与 empty_pool / no_candidate 同型：provider="fallback_direct_store"，
    action_counts={"fallback_direct_store": stored}，short_circuit_reason=
    "l15_fallback"。记账是旁路：本函数在 pipeline 的 ``except`` 分支内被调用，
    任何异常只 WARNING，绝不把降级直存本身炸掉。
    """
    if stored_n <= 0 and skipped_n <= 0:
        return
    try:
        from sgme.data.refine_dao import RefineRunRecorder

        pv = PromptStore().get("l1_conflict", bucket_ctx)
        run_id = RefineRunRecorder.start(
            mem_conn, file_id=bucket_key, stage="l1_conflict",
            version=pv.version, variant=pv.variant,
            provider="fallback_direct_store", bucket_key=bucket_key,
        )
        counts = {"fallback_direct_store": stored_n}
        if skipped_n:
            counts["fallback_idempotent_skip"] = skipped_n
        RefineRunRecorder.finish(
            mem_conn, run_id, memories_count=stored_n,
            action_counts=counts, status="ok", error=None,
            short_circuit_reason="l15_fallback",
        )
    except Exception as exc:  # noqa: BLE001 —— 记账旁路，绝不阻塞直存结果
        logger.warning("L1.5 降级直存留痕失败（不阻塞直存）: %s", exc)


def _record_local_precondition_run(
    mem_conn: sqlite3.Connection,
    bucket_key: str,
    denials: dict,
    bucket_ctx,
) -> None:
    """缺口二（2026-11-30）：本地档写前置降级按**原因**独立记账（有信号才写）。

    背景：真链路实测模型给 ``action=update`` 但 ``candidate_ids`` 为空 → 前置判
    ``no_candidate`` 后降级 store。方向安全（重复而非误合），但此前只涨
    ``precondition_downgraded`` 总数、不区分原因，事后无法回算「重复率被哪一类
    推高」，日志里也只是一行 INFO。

    与 ``_record_prescreen_skip_run`` / ``_record_empty_pool_run`` / ``_record_l3_rules_run``
    同型：provider="local_precondition"，action_counts=
    ``{f"local_precondition_{reason}": n}``，memories_count=降级条数。
    **有降级才写**（无信号不产噪音）；denials 里的 0 值键跳过。
    """
    counts = {
        f"local_precondition_{reason}": int(n)
        for reason, n in (denials or {}).items()
        if isinstance(n, int) and n > 0
    }
    if not counts:
        return
    from sgme.data.refine_dao import RefineRunRecorder

    pv = PromptStore().get("l1_conflict", bucket_ctx)
    run_id = RefineRunRecorder.start(
        mem_conn, file_id=bucket_key, stage="l1_conflict",
        version=pv.version, variant=pv.variant,
        provider="local_precondition", bucket_key=bucket_key,
    )
    RefineRunRecorder.finish(
        mem_conn, run_id, memories_count=sum(counts.values()),
        action_counts=counts, status="ok", error=None,
    )


def _record_reconcile_run(
    mem_conn: sqlite3.Connection,
    bucket_key: str,
    counts: dict,
    bucket_ctx,
) -> None:
    """T-483 残余（2026-12-03）：confirm/update 兜底改判数落 refine_runs 留痕。

    背景：``result.decisions`` / ``RECONCILE_STATS`` 只在进程内，批路径
    ``action_counts`` 又记的是**模型原动作**（``_finish_run`` 在改判前收尾），
    改判率在落库面不可回算。

    与 ``_record_prescreen_skip_run`` / ``_record_near_dup_run`` /
    ``_record_local_precondition_run`` 同型独立记录：provider="reconcile"，
    action_counts=``{"reconcile_confirm_to_update": n, "reconcile_update_to_confirm": m}``。
    **有改判才写**（零改判不产噪音）；模型原动作仍留在批记录里，两者可按
    bucket_key 配对回算改判率。
    """
    clean = {
        f"reconcile_{tag}": int(n)
        for tag, n in (counts or {}).items()
        if isinstance(n, int) and n > 0
    }
    if not clean:
        return
    from sgme.data.refine_dao import RefineRunRecorder

    pv = PromptStore().get("l1_conflict", bucket_ctx)
    run_id = RefineRunRecorder.start(
        mem_conn, file_id=bucket_key, stage="l1_conflict",
        version=pv.version, variant=pv.variant,
        provider="reconcile", bucket_key=bucket_key,
    )
    RefineRunRecorder.finish(
        mem_conn, run_id, memories_count=sum(clean.values()),
        action_counts=clean, status="ok", error=None,
    )


def _flush_local_guard_events(
    mem_conn: sqlite3.Connection,
    bucket_key: str,
    events: list[dict],
    new_memories: list[dict],
    lm: dict,
) -> None:
    """2026-11-30：把本次裁决收集的本地档护栏事件落 ``local_tier_events``。

    为什么循环后才写：事件要带 ``memory_id``，而软跳过 / 前置降级的实际落库 id
    在四动作分支执行后才写回 ``new_memories[i]["memory_id"]``。循环内只收集
    （记录 index），循环结束统一补 id、一次 executemany——避免 N 次 commit。

    ``run_id``（2026-11-30 收尾）：收集时按批号带上的 ``refine_runs.run_id``，
    原样落列；没带（事件来源拿不到 run 上下文）→ NULL，绝不编造、也不报错。

    审计面纪律：任何异常只 WARNING，绝不阻塞提炼主链（参考 l1_truncated_dao）。
    """
    if not events:
        return
    try:
        from sgme.data import local_tier_event_dao

        rows: list[dict] = []
        for e in events:
            idx = e.get("index")
            mem_id = None
            if isinstance(idx, int) and 0 <= idx < len(new_memories):
                mem_id = new_memories[idx].get("memory_id")
            detail = dict(e.get("detail") or {})
            detail.setdefault("provider", lm.get("provider"))
            detail.setdefault("model", lm.get("model"))
            rows.append({
                "stage": "l3",
                "kind": e.get("kind"),
                "file_id": bucket_key,
                "run_id": e.get("run_id"),
                "reason": e.get("reason"),
                "memory_id": mem_id,
                "detail": detail,
            })
        local_tier_event_dao.record_many(mem_conn, rows)
    except Exception:  # noqa: BLE001 —— 审计面不阻塞主链
        logger.warning("L3 本地档护栏事件落库异常（不阻塞主链）", exc_info=True)


def _record_l3_rules_run(
    mem_conn: sqlite3.Connection,
    bucket_key: str,
    decisions: dict[int, "ConflictDecision"],
    bucket_ctx,
) -> None:
    """T-316：L3 规则层命中独立记账（验收「规则命中率统计」的取数入口）。

    规则已决项不进批、批路径 action_counts 数不到——与 empty_pool / no_candidate /
    idempotent_skip 同型独立记录：provider="l3_rules"、action_counts={"rule_<action>": n}
    （update 即 supersede 落库动作，复用既有归档链）。规则零命中不写（无信号不产噪音）。
    """
    if not decisions:
        return
    from sgme.data.refine_dao import RefineRunRecorder

    counts: dict[str, int] = {}
    for d in decisions.values():
        key = f"rule_{getattr(d, 'action', 'unknown')}"
        counts[key] = counts.get(key, 0) + 1
    pv = PromptStore().get("l1_conflict", bucket_ctx)
    run_id = RefineRunRecorder.start(
        mem_conn, file_id=bucket_key, stage="l1_conflict",
        version=pv.version, variant=pv.variant,
        provider="l3_rules", bucket_key=bucket_key,
    )
    RefineRunRecorder.finish(
        mem_conn, run_id, memories_count=len(decisions),
        action_counts=counts, status="ok", error=None,
    )


_EXTRA_KEYS = (
    "type", "subject", "certainty", "derivation", "modality", "route",
    "feeling", "trait", "scene_key", "needs_review", "l2_facts_json",
    # D-68 软遗忘：正文不复述主题，靠这两列回溯「忘了什么」
    # （2026-11-29 补：2.0 链此前在解析/落库两处静默丢弃，遗忘机制空转）
    "forget_topic", "forget_kind",
    # ---- 2.1 追加（2026-11-25）：双轴 + 时间线五字段 + 证据 ----
    # 白名单四连锁之二（L3 落库 extra）——`_extra_of` 只取非 None 值，
    # 字段名拼错会**静默丢**（不报错），靠 tests/test_l2_field_passthrough.py 锁
    "type_axis", "scope", "owner_role_id", "evidence_count",
    "stated_at", "occurred_at_source", "occurred_precision", "occurred_range", "seq",
)


def _extra_of(mem: dict) -> dict:
    """取出一条记忆里的 2.0 元数据（未出现的键不写，避免覆盖列默认值）。"""
    return {k: mem[k] for k in _EXTRA_KEYS if mem.get(k) is not None}


# ---------- E1 向量回填（2026-11-05）：落库成功后同步 embed + upsert ----------

#: 回填单条 embed 的客户端超时（秒）。正常本地 bge-m3 ≈50ms/条；端点不可达时必须
#: **快速失败**（宁可本次不回填、交 scripts/backfill_vectors.py 兜底，也不让提炼主链
#: 等满 embed 默认的 30s×整条降级链）。
VECTOR_BACKFILL_TIMEOUT_S = 10.0


def _vector_backfill_enabled(cfg: dict | None) -> bool:
    """E1：仅部署启用向量检索（search.vector.enabled=true）时才回填。

    enabled=false 时向量索引本就不被读（/search 降级纯 BM25），回填零收益却要为
    每条记忆付一次 embed 成本——直接跳过。
    """
    try:
        return bool((((cfg or {}).get("search") or {}).get("vector") or {}).get("enabled"))
    except (AttributeError, TypeError):
        return False


def _backfill_memory_vector(
    mem_conn: sqlite3.Connection,
    memory_id: str,
    content: str | None,
    cfg: dict | None,
) -> bool:
    """E1（2026-11-05）：记忆落库成功后同步 embed + upsert 向量。

    背景（B314 待办 1）：_store_memory 只写 memories，向量靠 finalize_refinement
    批末统一回填 → 同一批里先落的记忆对后续 _near_dup_check 不可见（检出滞后一个
    finalize 周期），同批写入的重复内容互相看不见。

    做法参照 near_dup_dao.restore 的单条即时回填。幂等由
    memory_dao.upsert_vector 的 INSERT OR REPLACE（memory_id 主键）保证——
    与 finalize_refinement 的批量回填重复执行只覆盖同一条，不产生重复行、
    不会串到别的 memory_id。

    fail-open（绝不阻塞落库主链）：embed 不可达 / 异常 / DB 异常一律只 WARNING，
    返回 False；补数可无参重跑 scripts/backfill_vectors.py（LEFT JOIN 扫
    「active 且无向量」天然捡起）。content 为空或向量检索未启用 → 直接 False。
    """
    if not content or not _vector_backfill_enabled(cfg):
        return False
    started = time.monotonic()
    try:
        # 专用短超时客户端：端点不可达时快速失败（不拖垮提炼主链）；
        # 显式传入时 embed 内部不会自行关闭，这里负责收尾。
        client = llm_provider.make_client(timeout_s=VECTOR_BACKFILL_TIMEOUT_S)
        try:
            ok = bool(vector_mod.upsert_memory_vector(
                mem_conn, memory_id, content, cfg, client=client,
            ))
        finally:
            client.close()
    except Exception as e:  # noqa: BLE001 - 向量是增强项，异常一律 fail-open
        logger.warning(
            "L1.5 向量回填异常（fail-open，不阻塞落库）: memory_id=%s err=%s", memory_id, e,
        )
        return False
    elapsed_ms = (time.monotonic() - started) * 1000.0
    if not ok:
        logger.warning(
            "L1.5 向量回填失败（embed 不可达，fail-open 不阻塞落库）: memory_id=%s "
            "耗时=%.1fms；可无参重跑 scripts/backfill_vectors.py 兜底",
            memory_id, elapsed_ms,
        )
        return False
    # 单条耗时证据（E1 验收：文档口径 ≈50ms/条）：DEBUG 落日志，不淹没提炼 INFO 日志
    logger.debug("L1.5 向量回填完成: memory_id=%s 耗时=%.1fms", memory_id, elapsed_ms)
    return True


def _store_memory(
    mem_conn: sqlite3.Connection,
    new_mem: dict,
    dimensions: list[dict],
    source_ref: str | None = None,
    prompt_version: str | None = None,
    write_2_0: bool = True,
    cfg: dict | None = None,
    sources_override: list[tuple[str, str]] | None = None,
    commit: bool = True,
) -> str:
    """store 动作：INSERT 新记忆 + 落库成功后同步向量回填（E1）。

    cfg：L1.5 全局配置（回填读 search.vector.enabled）；缺省 None = 不回填
    （旧调用签名向后兼容——直接单测 _store_memory 时不触网、不写向量）。

    sources_override（D-29，2026-12-02）：update/merge 的**证据并集**。非 None 时
    直接作为溯源写入（调用方已按 source_ref 去重），取代默认的单条 source_ref。

    commit（T-458，2026-12-02）：False = 调用方已用 ``memory_dao.transaction``
    开启跨 DAO 事务（update/merge 的 store+archive 原子组合），本函数不提交、
    也不做向量回填——embed→upsert_vector 内部会 commit，进事务等于提前提交
    半程写入；调用方须在事务提交后自行调 ``_backfill_memory_vector``。
    """
    ttl = _backfill_ttl(
        new_mem.get("ttl_days"),
        new_mem.get("dimension_ids", new_mem.get("dimensions", [])),
        dimensions,
        memory_type=new_mem.get("memory_type"),
        # T-475：type_axis 分层（配置缺省时 ttl_policy 用内置默认表）
        type_axis=new_mem.get("type_axis"),
        type_axis_days=((cfg or {}).get("ttl") or {}).get("type_axis_days"),
    )
    if sources_override is not None:
        sources = list(sources_override)
    else:
        sources = [(source_ref, "session")] if source_ref else None

    extra = _extra_of(new_mem)
    # D-78 惊讶度先验：落库时算（纯词法零 LLM；旁路失败返回 None，不阻塞存储）。
    # forget_request 豁免（2026-12-02）：移除任何预置分数并跳过计算——遗忘请求
    # 的 surprise 必须保持 NULL，「永不计算」在落库口也成立（不只靠 compute 内判）。
    from sgme.engine.surprise import FORGET_REQUEST_TYPE, compute_for_store

    if str(new_mem.get("memory_type") or "") == FORGET_REQUEST_TYPE:
        extra.pop("surprise", None)
        surprise = None
    else:
        surprise = compute_for_store(
            mem_conn, new_mem.get("content"), new_mem.get("memory_type")
        )
    if surprise is not None:
        extra["surprise"] = surprise
    new_id = memory_dao.insert_memory(
        mem_conn,
        content=new_mem["content"],
        memory_type=new_mem.get("memory_type", "persona"),
        priority=new_mem.get("priority", 50),
        time_velocity=new_mem.get("time_velocity", "static"),
        ttl_days=ttl,
        dimension_ids=new_mem.get("dimension_ids", new_mem.get("dimensions", [])),
        sources=sources,
        agent_tag=new_mem.get("agent_tag"),
        created_at=new_mem.get("created_at"),
        updated_at=new_mem.get("updated_at"),
        prompt_version=prompt_version,
        occurred_at=new_mem.get("occurred_at"),
        # D-43 闸门 A（2026-12-13 修复）：主裁决路径必须传 valid_to——此前只有
        # L1.5 降级直存那条路径传（pipeline.py:442），本入口（覆盖 5 个调用点：
        # update/merge/pending_evidence/正常 store）漏传，导致生产 valid_to 全表
        # 0 命中、闸门 A 自建列起从未生效（断言只查降级路径那句字符串 → 假绿）。
        valid_to=new_mem.get("valid_to"),
        facts=new_mem.get("facts"),
        # 2.0（2026-10-31）：三轴/路由/七值类型/feeling/trait/needs_review 等
        # 由解析层算出，落库必须一并写入——此前这些字段在 INSERT 时被整体丢弃
        extra=extra,
        # 记忆 → 知识页/技能 关联（提炼阶段按会话内沉淀痕迹挂，零 LLM）
        sunk_refs=new_mem.get("_sunk_refs"),
        # D-55 阶段 2：双写灰度开关（关闭时不落 2.0 新字段）
        write_2_0=write_2_0,
        # T-458：commit=False 时并入调用方的跨 DAO 事务（不提交）
        commit=commit,
    )
    # E1（2026-11-05）：落库成功后同步回填向量——同批后续记忆的 near_dup 立即可见
    if commit:
        _backfill_memory_vector(mem_conn, new_id, new_mem.get("content"), cfg)
    return new_id


# ---------- D-29 证据并集（refine 而非覆盖） ----------

def _evidence_union(
    mem_conn: sqlite3.Connection,
    candidate_ids: list[str],
    source_ref: str | None,
    *,
    candidate_rows: list[dict | None] | None = None,
) -> list[tuple[str, str]]:
    """D-29 证据并集：候选 ``memory_sources`` + 本次新来源，按 source_ref 去重保序。

    - 候选来源在前（保留原溯源顺序），本次新来源在后；
    - 去重锚点 = source_ref（与 ``memory_sources`` 主键、proof_count 口径一致）；
      同一 source_ref 的 source_type 冲突时保留首条（候选优先，不改旧溯源类型）；
    - ``candidate_rows`` 可传已取到的候选详情，避免 merge 路径重复查库。
    """
    rows = (
        candidate_rows
        if candidate_rows is not None
        else [memory_dao.get_memory(mem_conn, cid) for cid in candidate_ids]
    )
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for cand in rows:
        for s in (cand or {}).get("sources") or []:
            ref = s.get("source_ref")
            if ref and ref not in seen:
                seen.add(ref)
                out.append((ref, s.get("source_type") or "session"))
    if source_ref and source_ref not in seen:
        seen.add(source_ref)
        out.append((source_ref, "session"))
    return out


def _update_memory(
    mem_conn: sqlite3.Connection,
    new_mem: dict,
    candidate_id: str,
    dimensions: list[dict],
    source_ref: str | None = None,
    prompt_version: str | None = None,
    write_2_0: bool = True,
    cfg: dict | None = None,
    merged_content: str | None = None,
) -> str:
    """update 动作：归档候选行 + INSERT 新记忆（含 E1 向量回填，透传 cfg）。

    ``merged_content``（2026-11-30，数据完整性）：模型在 update 时同样会给出
    「旧记忆 + 新记忆」的并集正文（探针 8/8 都给了），此前被整体丢弃 → 旧行的
    独有细节（端口 / 班级 / 时间 / 条件）随归档永久消失。非空时新行正文用并集。
    **不改共享的 ``new_mem`` 字典**（下游 unit_edges / 场景关联还要用它），
    只对副本替换 content。

    D-29（2026-12-02，refine 而非覆盖）：证据同样不随归档消失——候选的
    ``memory_sources`` 与本次新来源做并集写入新行；``proof_count``
    （COUNT(DISTINCT source_ref)）由读侧派生（memory_dao.get_memory），
    **不写 evidence_count**（该列语义属 D21-21 CONFIRM，未落地前不挪用）。

    归档范围（2026-11-30 记账口径）：**只归档 ``candidate_id`` 一个**，其余
    candidate_ids 不归档。原因：update 语义是「一条新记忆替换一条旧记忆」，
    ``superseded_by`` 也只能指向一个新行；模型在 update 时会把多条相关候选一并
    列出（真链路实测给了 5 个），但它们并未被替换，一并归档属过度删除。因此
    调用侧 ``result.archived`` 记账必须只记 ``candidate_id``，与实际
    ``memory_archive`` 新增行数严格一致。
    """
    evidence = _evidence_union(mem_conn, [candidate_id], source_ref)
    store_mem = dict(new_mem)
    if merged_content and isinstance(merged_content, str) and merged_content.strip():
        store_mem["content"] = merged_content
    # T-458（2026-12-02）：INSERT 新行 + 归档旧行必须同事务。此前两步各自
    # BEGIN…COMMIT——archive 失败时新行已提交、旧行仍在（新旧并存），重试提炼
    # 再插一条新行，重复越滚越多。现在任一步失败 → 整体回滚，库内不留半程态。
    with memory_dao.transaction(mem_conn):
        new_id = _store_memory(
            mem_conn, store_mem, dimensions, source_ref,
            prompt_version=prompt_version, write_2_0=write_2_0, cfg=cfg,
            sources_override=evidence, commit=False,
        )
        archived = memory_dao.archive_memory(
            mem_conn, candidate_id, superseded_by=new_id, commit=False,
        )
    if not archived:
        logger.warning(
            "L3 update 归档未命中（候选已不存在）: candidate=%s 新行=%s",
            candidate_id, new_id,
        )
    # 向量回填放在事务提交后：embed→upsert_vector 内部会 commit，进事务会提前
    # 提交半程写入（archive 失败的回滚就失效了）。
    _backfill_memory_vector(mem_conn, new_id, store_mem.get("content"), cfg)
    return new_id


def _update_use_merged_content(cfg: dict) -> bool:
    """读 ``l3.update_use_merged_content``（默认 True = 不丢并集正文）。

    非法值（字符串 / 数字 / 非 dict 段）一律回落 True——默认口径是「不丢数据」，
    配置写坏不能把它猜成 False 而重新开始丢内容。
    """
    try:
        l3 = (cfg or {}).get("l3") or {}
        val = l3.get("update_use_merged_content", True)
    except AttributeError:
        return True
    return val if isinstance(val, bool) else True


# ---------- D-78 × D-29 合并辅助判据（2026-12-02） ----------

def _surprise_merge_verdict(
    mem_conn: sqlite3.Connection,
    new_mem: dict,
    cfg: dict | None,
) -> tuple[bool, str]:
    """用惊讶度复核 LLM 的 merge 裁决（D-78 作 D-29 合并辅助判据）。

    口径（详见 ``engine/surprise.py::merge_gate``）：
    - **forget_request 恒拒绝**——不受开关/阈值影响（「永不因低惊讶合并」）；
    - ``l3.rules.surprise_merge_gate.enabled=false``（默认）→ 放行，零行为变化；
    - 开启：按当前内容重算惊讶度（与落库同一函数，含冷启动绝对值回退），
      低惊讶（与同类型已有记忆足够相似）放行，高惊讶拒绝 → 调用方降级 store。

    实现放在动作分发前而不是 ``_merge_memory`` 内部：拒绝时要复用唯一的 store
    分支（含查重短路/隔离），不能只让 `_merge_memory` 静默返回。
    """
    from sgme.engine.surprise import (
        DEFAULT_MERGE_GATE_MAX_SURPRISE,
        FORGET_REQUEST_TYPE,
        compute_for_store,
        merge_gate,
    )

    memory_type = str((new_mem or {}).get("memory_type") or "")
    if memory_type == FORGET_REQUEST_TYPE:
        # 阈值给到最宽也拒绝——显式走 merge_gate 保证理由文案与纯函数同源
        return merge_gate(memory_type, 0.0, max_surprise=1.0)

    gate: dict = {}
    try:
        rules = (((cfg or {}).get("l3") or {}).get("rules") or {})
        gate = rules.get("surprise_merge_gate") or {}
    except AttributeError:
        gate = {}
    if not bool(gate.get("enabled")):
        return True, "surprise_merge_gate 关闭"

    try:
        max_surprise = float(gate.get("max_surprise", DEFAULT_MERGE_GATE_MAX_SURPRISE))
    except (TypeError, ValueError):
        max_surprise = DEFAULT_MERGE_GATE_MAX_SURPRISE
    value = compute_for_store(
        mem_conn, (new_mem or {}).get("content"), memory_type or None
    )
    return merge_gate(memory_type or None, value, max_surprise=max_surprise)


def _merge_memory(
    mem_conn: sqlite3.Connection,
    new_mem: dict,
    candidate_ids: list[str],
    merged_content: str,
    dimensions: list[dict],
    source_ref: str | None = None,
    prompt_version: str | None = None,
    write_2_0: bool = True,
    cfg: dict | None = None,
) -> str:
    """merge 动作：INSERT 合并行 + 归档所有命中候选（含 E1 向量回填，透传 cfg）。

    合并行（D-29 refine 而非覆盖）：
    - content = merged_content
    - updated_at = 候选 + 新记忆时间戳并集（取最大）
    - priority = 新记忆 priority（或可提升，简单实现取新值）
    - **证据并集**：候选 memory_sources + 新来源；proof_count 读侧派生
    - **tags 并集**：候选维度标签并入，合并行不因只取新记忆标签而丢旧维度
    """
    # 取候选中最大 updated_at 作为合并行 updated_at（时间戳并集 = 取最大）
    max_updated = new_mem.get("updated_at")
    # v0.5：occurred_at 同样取并集最大值（会话真实发生时刻）
    max_occurred = new_mem.get("occurred_at")
    # V4（§10.5，2026-12-01）：时间取自候选行时，来源与精度必须**同行**跟候选——
    # 不许出现「有时间 + fallback」的矛盾行（merge 之前只搬时间、两列留新记忆的
    # fallback/unknown，库里留下 5,539+ 条 extract 时间挂 fallback 来源的历史脏数据）。
    occ_source = new_mem.get("occurred_at_source")
    occ_precision = new_mem.get("occurred_precision")
    # D-29 tags 并集：新记忆维度在前，候选独有维度追加（保持注册表顺序不可知，
    # 仅按首次出现顺序——注入侧只做过滤，不依赖顺序）。
    dim_ids = list(new_mem.get("dimension_ids") or new_mem.get("dimensions") or [])
    cand_rows: list[dict | None] = []
    for cid in candidate_ids:
        cand = memory_dao.get_memory(mem_conn, cid)
        cand_rows.append(cand)
        if cand and cand.get("updated_at"):
            if not max_updated or cand["updated_at"] > max_updated:
                max_updated = cand["updated_at"]
        if cand and cand.get("occurred_at"):
            if not max_occurred or cand["occurred_at"] > max_occurred:
                max_occurred = cand["occurred_at"]
                occ_source = cand.get("occurred_at_source")
                occ_precision = cand.get("occurred_precision")
        for tag in (cand or {}).get("tags") or []:
            if tag not in dim_ids:
                dim_ids.append(tag)

    evidence = _evidence_union(
        mem_conn, candidate_ids, source_ref, candidate_rows=cand_rows,
    )
    merged_mem = {
        **new_mem,
        "content": merged_content,
        "updated_at": max_updated,
        "occurred_at": max_occurred,
        "occurred_at_source": occ_source,
        "occurred_precision": occ_precision,
        "dimension_ids": dim_ids,
        "dimensions": dim_ids,
    }
    # T-458（2026-12-02）：合并行 INSERT 与候选归档必须同事务——任一候选归档
    # 失败即整体回滚，不留「合并行已提交、旧候选仍在」的半程态。
    with memory_dao.transaction(mem_conn):
        new_id = _store_memory(
            mem_conn, merged_mem, dimensions, source_ref,
            prompt_version=prompt_version, write_2_0=write_2_0, cfg=cfg,
            sources_override=evidence, commit=False,
        )
        # 归档所有命中候选
        archived_n = 0
        for cid in candidate_ids:
            if memory_dao.archive_memory(
                mem_conn, cid, superseded_by=new_id, commit=False,
            ):
                archived_n += 1
    if archived_n != len(candidate_ids):
        logger.warning(
            "L3 merge 归档未全部命中: 候选 %d 实际归档 %d（新行 %s）",
            len(candidate_ids), archived_n, new_id,
        )
    # 向量回填在事务提交后（embed→upsert_vector 内部会 commit）
    _backfill_memory_vector(mem_conn, new_id, merged_mem.get("content"), cfg)
    return new_id


# ---------- 替代联动（ST-18：L1 supersedes 声明 → 旧主体记忆标记） ----------

# 主体名最小长度（防御 LLM 输出空串/单字符，如「站」会大面积误伤）
MIN_SUBJECT_LEN = 2
# reject_reason 中替代者内容截断长度（保持 reason 简洁可读）
REASON_CONTENT_MAX = 100


def _normalize_subjects(supersedes) -> list[str]:
    """规整 L1 supersedes 字段为主体名列表（str → 单元素；list → 过滤空白/过短/重复）。"""
    if isinstance(supersedes, str):
        raw = [supersedes]
    elif isinstance(supersedes, list):
        raw = supersedes
    else:
        raw = []
    subjects: list[str] = []
    for s in raw:
        if not isinstance(s, str):
            continue
        s = s.strip()
        if len(s) >= MIN_SUBJECT_LEN and s not in subjects:
            subjects.append(s)
    return subjects


def _content_mentions(content: str, subject: str) -> bool:
    """content 是否提及主体名（大小写不敏感子串匹配，与 AIXM 清理脚本口径一致）。"""
    return subject.lower() in (content or "").lower()


def _build_reject_reason(new_content: str, new_id: str) -> str:
    """构造替代联动 reject_reason：记录替代者（新记忆内容）与溯源链（新 memory_id）。"""
    snippet = (new_content or "").strip()
    if len(snippet) > REASON_CONTENT_MAX:
        snippet = snippet[:REASON_CONTENT_MAX] + "…"
    return f"已被「{snippet}」替代（supersession 联动，替代记忆 {new_id}）"


def apply_supersession_linkage(
    mem_conn: sqlite3.Connection,
    new_memories: list[dict],
) -> list[str]:
    """L1 supersedes 替代联动（ST-18）：新记忆声明「X 已被 Y 替代」→ 旧主体 X 相关记忆自动标记。

    触发：L1 提炼输出带 supersedes 字段（提示词约定，见 prompts/l1_extraction.txt），
    表示该记忆的主体 Y 已取代旧主体 X。**在 L1.5 落库之后**（新记忆已带 memory_id）
    调用本函数，把仍 active 且内容提及 X 的旧记忆标记 status='rejected'（数据保留
    可溯源，可 unreject 恢复），reject_reason 记录替代者 Y（新记忆内容）与新记忆
    memory_id（溯源链）。标记后的记忆退出候选池/搜索/注入（既有过滤路径），
    防过时记忆长期存活（2026-08-11 AIXM 案例）。

    匹配口径（与 L1.5 候选池同构，铁律 #7 标签 OR 预过滤）：
    - 召回：与新记忆共享任一维度的全部非 rejected 记忆（含 TTL 过期，全量不截断）
    - 过滤：status='active' 且 content 包含主体名（大小写不敏感子串匹配）
    - 排除：本批新记忆自身（其 content 必然提及旧主体名，如「X 已被 Y 替代」）

    与现有 Supersession（memory_archive）机制协同不冲突（判等锚点 memory_id）：
    - 在 L1.5 落库之后运行：被 update/merge 归档的记忆已不在 memories 表，
      不会被重复处理；本函数也不触碰 memory_archive 表
    - 标记后的记忆 status='rejected'，天然退出后续候选池（status != 'rejected'），
      不会再被 L1.5 update/merge 归档 → 与 archive 链互不干扰

    返回被标记的旧 memory_id 列表（去重）。
    """
    batch_ids = {m.get("memory_id") for m in new_memories if m.get("memory_id")}
    rejected: list[str] = []
    seen: set[str] = set()
    for new_mem in new_memories:
        new_id = new_mem.get("memory_id")
        subjects = _normalize_subjects(new_mem.get("supersedes"))
        if not new_id or not subjects:
            continue
        dims = new_mem.get("dimension_ids", new_mem.get("dimensions", []))
        candidates: list[dict] = []
        if dims:
            candidates = memory_dao.list_memories_by_dimension(
                mem_conn, list(dims), match="any",
                # T-205 v0.4②：expired 退出候选池（替代标记只作用于在池记忆；
                # 已过期记忆即将出池，再标记无实质意义）
                limit=_UNLIMITED_RECALL_LIMIT, include_expired=False,
            )
        for subject in subjects:
            for cand in candidates:
                if cand["memory_id"] in batch_ids:
                    # 本批新记忆（含声明者自身）：刚经 L1.5 裁决落库，不标记
                    continue
                if cand.get("status") != "active":
                    continue
                if not _content_mentions(cand.get("content", ""), subject):
                    continue
                if cand["memory_id"] in seen:
                    continue
                seen.add(cand["memory_id"])
                # D-56（2026-11-04）：supersession 收口——lifecycle='archived' +
                # superseded_by 指针，**不写 status='rejected'**（质量轴不承载替代语义）。
                if memory_dao.mark_superseded(mem_conn, cand["memory_id"], new_id):
                    rejected.append(cand["memory_id"])
    return rejected


# ---------- 完整 L1.5 提炼 ----------

def _write_semantic_edges(
    mem_conn: sqlite3.Connection,
    new_mem: dict,
    decision: ConflictDecision,
    cfg: dict,
) -> int:
    """T-135：把 L1.5 裁决附带的关系判定写入 memory_edges（source='l1_conflict'）。

    零新增调用：关系判定复用冲突提炼同一次 LLM 输出（relations 字段）。
    脏边控制（AC）：
    - weight 阈值：confidence < `l3_adjudicate.semantic_edges.min_weight`（默认 0.6）丢弃
    - 被 update/merge 归档的候选跳过（已被取代，替代关系由 archive 链 supersedes 承载）
    - 候选非 active（rejected/过期）跳过
    - source='l1_conflict' 可溯源：delete_edges_by_source(conn, 'l1_conflict') 一键关闭该路
    返回写入边数。
    """
    from sgme.data import edge_dao
    se_cfg = (cfg.get("l3_adjudicate", {}) or {}).get("semantic_edges", {}) or {}
    if not se_cfg.get("enabled", True):
        return 0
    min_weight = float(se_cfg.get("min_weight", 0.6))
    new_id = new_mem.get("memory_id")
    if not new_id or not decision.relations:
        return 0
    archived = set(decision.candidate_ids)
    written = 0
    for rel in decision.relations:
        if rel.candidate_id in archived:
            continue
        if rel.confidence < min_weight:
            continue
        cand = memory_dao.get_memory(mem_conn, rel.candidate_id)
        if not cand or cand.get("status") != "active":
            continue
        edge_dao.create_edge(
            mem_conn, new_id, rel.candidate_id, rel.relation,
            weight=round(rel.confidence, 3), source=SEMANTIC_EDGE_SOURCE,
        )
        written += 1
    # create_edge 是裸 INSERT（隐式事务）：必须提交，否则下一条 insert_memory 的
    # BEGIN 会抛 "cannot start a transaction within a transaction"（多记忆批次实测）
    if written:
        mem_conn.commit()
    return written


def _write_unit_edges_safe(
    mem_conn: sqlite3.Connection,
    new_memories: list[dict],
) -> dict:
    """W05：四动作落库完成后按 L2 单元建 belongs_to / causes 边（source=l2_extract）。

    调用时机（契约 §4）：**最终 memory_id 确定之后**、且两条落库路径统一——
    - 空候选池短路（全部 store）：落库循环后调用一次；
    - 批裁决四动作（store / update / merge / 各自退化为 store）：全部动作跑完后调用一次。

    skip 与 quarantine 的记录没有 memory_id，l2_edges 会自动跳过（契约 §4「skip/
    quarantine 不建边」）；update/merge 的记录拿到的是**新 id**，旧候选的边由
    memory_dao.archive_memory 在归档同一事务里清掉（无悬挂边）。

    fail-open：边是增强项，任何异常只 WARNING，绝不改变落库结果（契约 §1.4）。
    """
    from sgme.engine import l2_edges

    try:
        return l2_edges.write_unit_edges(mem_conn, new_memories)
    except Exception as e:  # noqa: BLE001 —— 边写入失败不阻塞落库主链
        logger.warning("L2 单元边写入异常（不影响落库）: %s", e)
        return {"errors": 1}


def resolve_batch_budget(llm_cfg: dict, default: int = DEFAULT_BATCH_BUDGET) -> int:
    """计算上下文预算（tokens）：链首节点 context_window 折算；失败回退默认值。

    ST-58/T-296（D1）：由私有名 `_resolve_batch_budget` 提升为公开 API——
    `operations/browse` 需要同一口径的批预算来算 `batch_utilization`，
    跨层引用私有名是坏味道；同时避免各层各写一份（口径漂移风险）。

    Args:
        llm_cfg: `cfg["llm"]` 段。
        default: 折算失败时的兜底预算（各调用方历史默认值不同，故可覆盖）。
    """
    try:
        first_node = llm_cfg["chains"]["refinement"][0]
        return llm_chain.batch_budget(first_node, llm_cfg.get("rules", {}))
    except Exception:
        logger.warning("batch_budget 计算失败，回退默认预算 %d tokens", default)
        return default


# 向后兼容别名（既有引用沿用；新代码用公开名）
_resolve_batch_budget = resolve_batch_budget


# ---------- L3 规则裁决前置（2.0 D-28 / D-29）----------

# ---------- 候选去重 + D-29 语义闸（2026-11-05） ----------

def _dedupe_group_candidates(groups: list["CandidateGroup"]) -> int:
    """候选集内按归一化正文去重（保留首条，原地修改）；返回移除条数。

    只合并归一化后正文完全相同的候选：不减少不同候选、不改正文，无漏判风险。
    """
    from sgme.engine.l3_rules import normalize_text

    removed = 0
    for g in groups:
        if len(g.candidates) <= 1:
            continue
        seen: set[str] = set()
        kept: list[dict] = []
        for c in g.candidates:
            key = normalize_text(c.get("content", ""))
            if key and key in seen:
                removed += 1
                continue
            if key:
                seen.add(key)
            kept.append(c)
        g.candidates = kept
    return removed


def _semantic_gate_override(new_mem: dict, candidates: list[dict], gate: dict) -> tuple[str, str | None, str] | None:
    """D-29 语义闸（纯函数）：向量预筛带 score 时把明显无关/明显重复切出灰区。

    返回 (kind, target_id, reason)；None = 保持灰区交 LLM。无 score 不生效（不猜）。
    """
    if not gate or not gate.get("enabled"):
        return None
    scored = [(float(c["score"]), c) for c in candidates if isinstance(c.get("score"), (int, float))]
    if not scored:
        return None
    top_score, top_cand = max(scored, key=lambda x: x[0])
    low = float(gate.get("low", 0.55))
    high = float(gate.get("high", 0.95))
    from sgme.engine.l3_rules import has_change_signal
    if top_score < low:
        return ("store", None, f"L3 语义闸：最高相似度 {top_score:.2f} < {low:.2f} → 直接入库")
    if top_score >= high and not has_change_signal(new_mem.get("content")):
        return ("skip", str(top_cand.get("memory_id")), f"L3 语义闸：最高相似度 {top_score:.2f} >= {high:.2f} 且无改口信号 → 判重")
    return None

def _apply_l3_rules(
    mem_conn: sqlite3.Connection,
    groups: list["CandidateGroup"],
    idem_skip: set[int],
    cfg: dict,
) -> tuple[dict[int, ConflictDecision], list["CandidateGroup"]]:
    """把「明显重复 / 明显改口」先由规则消化，只把灰区留给 LLM。

    2.0 D-28 的口径：规则层不碰数据库、不调 LLM，只判「新记忆与给定候选的关系」。
    本函数负责两侧接线：把候选行转成规则层要的视图（含维度标签），再把
    RuleDecision 翻成 ConflictDecision（supersede → update，复用既有归档链）。

    Returns:
        (decisions, remaining_groups)
        - decisions：已决项（store/skip/update），key 为新记忆全局下标
        - remaining_groups：需要送 LLM 的候选组（规则判 llm 的）
    """
    from sgme.engine import l3_rules

    rule_cfg = ((cfg.get("l3") or {}).get("rules") or {}) if isinstance(cfg, dict) else {}
    overlap_gray = float(rule_cfg.get("overlap_gray", 0.30))
    overlap_same = float(rule_cfg.get("overlap_same", 0.85))

    decisions: dict[int, ConflictDecision] = {}
    remaining: list[CandidateGroup] = []
    tag_cache: dict[str, list[str]] = {}
    action_of = {"store": "store", "confirm": "confirm", "skip": "skip", "supersede": "update"}

    for g in groups:
        if g.new_memory_index in idem_skip or not g.candidates:
            continue  # 幂等跳过 / 无候选：交给既有落库段处理
        views = []
        for cand in g.candidates:
            cid = cand.get("memory_id")
            if not cid:
                continue
            views.append({
                "memory_id": cid,
                "content": cand.get("content"),
                "subject": cand.get("subject"),
                "dimensions": _memory_tags(mem_conn, cid, tag_cache),
            })
        decision = l3_rules.adjudicate(
            # 规则层只认 dimensions 键（2.0 {primary, secondary} 或缺省），
            # 而管线里的新记忆用 dimension_ids——这里统一映射，否则「同维度」判据永远为假，
            # 改口检测会退化成普通入库（接线实测踩到的坑）。
            {
                "content": g.new_memory.get("content"),
                "subject": g.new_memory.get("subject"),
                "dimensions": g.new_memory.get("dimensions")
                or g.new_memory.get("dimension_ids") or [],
            },
            views,
            overlap_gray=overlap_gray, overlap_same=overlap_same,
        )
        # D-29 语义闸（2026-11-05，l3.rules.semantic_gate，默认关；shadow 只记日志）
        gate_cfg = rule_cfg.get("semantic_gate") or {}
        if decision.kind == "llm" and isinstance(gate_cfg, dict) and gate_cfg.get("enabled"):
            override = _semantic_gate_override(g.new_memory, g.candidates, gate_cfg)
            if override is not None:
                kind, target_id, reason = override
                if gate_cfg.get("shadow"):
                    logger.info("L3 语义闸（shadow，不改判）: %s", reason)
                else:
                    decisions[g.new_memory_index] = ConflictDecision(
                        g.new_memory_index,
                        [target_id] if target_id and kind != "store" else [],
                        action_of.get(kind, "store"),
                        reason=reason,
                    )
                    continue
        if decision.kind == "llm":
            remaining.append(g)
            continue
        target = [decision.target_id] if (decision.target_id and decision.kind != "store") else []
        decisions[g.new_memory_index] = ConflictDecision(
            g.new_memory_index, target, action_of[decision.kind],
            reason=f"L3 规则：{decision.reason}",
        )
    return decisions, remaining


# ---------- L3 本地档（口径 P1：内容零出本机）+ 三条护栏（2026-11-29） ----------

#: 本地档需要过「写动作硬前置」的动作（都是**不可逆归档**：update 归档单候选，merge 归档多候选）
_LOCAL_WRITE_ACTIONS: tuple[str, ...] = ("update", "merge")

#: 出厂兜底（配置层已有同名默认；这里再兜一层，允许直调方传最小 cfg / 未来配置漂移）
DEFAULT_LOCAL_L3_THRESHOLD = 0.70
DEFAULT_LOCAL_L3_MAX_WRITES = 3


def _dimension_ids_of(mem: dict | None) -> list[str]:
    """取一条记忆的维度 id 列表（兼容 dimension_ids / dimensions / tags 三种键）。"""
    raw = (mem or {}).get("dimension_ids")
    if not raw:
        raw = (mem or {}).get("dimensions")
    if not raw:
        raw = (mem or {}).get("tags")
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(x) for x in raw if x]


def _local_l3_settings(cfg: dict) -> dict:
    """读本地档 L3 护栏参数（soft_skip / 写前置开关+阈值 / 单批上限）。

    配置层（config._merge_refine_config）已做类型校验；本函数再做一次兜底——
    ``resolve_conflicts`` 允许被脚本/评测直调，不能假设调用方一定先过配置合并。

    ``local_threshold``（2026-11-30，D-95 补丁）：本地档专用相似度阈值，
    ``None`` = 未配 / 非法 → 调用方回落 ``threshold``（现行为，零回归）；
    仅 ``config.LOCAL_L3_THRESHOLD_MIN..MAX`` 内的数值透出。

    ``dimension_escape_similarity``（2026-11-30）：维度逃生门，``None`` =
    未配 / 非法 → 严格保持「维度必须交集」（零行为变化）；仅
    ``config.LOCAL_L3_DIMENSION_ESCAPE_MIN..MAX`` 内的数值透出。

    ``merge_per_candidate``（2026-11-30）：merge 逐候选裁决，默认 False
    （= 任一候选不过闸就整条降级，与现行为一致）；只认 JSON true。
    """
    lm = local_tier.local_model_cfg(cfg)
    raw_l3 = lm.get("l3")
    l3: dict = raw_l3 if isinstance(raw_l3, dict) else {}
    raw_wp = l3.get("write_preconditions")
    wp: dict = raw_wp if isinstance(raw_wp, dict) else {}
    threshold = wp.get("threshold")
    if (not isinstance(threshold, (int, float)) or isinstance(threshold, bool)
            or not 0.0 <= float(threshold) <= 1.0):
        threshold = DEFAULT_LOCAL_L3_THRESHOLD
    # 本地档专用阈值：非法值不静默变成 0（那会把闸门拆了），回落 threshold。
    raw_local = wp.get("local_threshold")
    if raw_local is None:
        local_threshold: float | None = None
    elif (isinstance(raw_local, (int, float)) and not isinstance(raw_local, bool)
            and config.LOCAL_L3_THRESHOLD_MIN <= float(raw_local) <= config.LOCAL_L3_THRESHOLD_MAX):
        local_threshold = float(raw_local)
    else:
        logger.warning(
            "L3 本地档 local_threshold=%r 非法（需 %.2f–%.2f 数值）→ 回落 threshold=%.2f",
            raw_local, config.LOCAL_L3_THRESHOLD_MIN, config.LOCAL_L3_THRESHOLD_MAX,
            float(threshold),
        )
        local_threshold = None
    # 维度逃生门：同上不猜——非法值一律不启用（维度必须交集）。
    raw_escape = wp.get("dimension_escape_similarity")
    if raw_escape is None:
        dimension_escape: float | None = None
    elif (isinstance(raw_escape, (int, float)) and not isinstance(raw_escape, bool)
            and config.LOCAL_L3_DIMENSION_ESCAPE_MIN <= float(raw_escape)
            <= config.LOCAL_L3_DIMENSION_ESCAPE_MAX):
        dimension_escape = float(raw_escape)
    else:
        logger.warning(
            "L3 本地档 dimension_escape_similarity=%r 非法（需 %.2f–%.2f 数值）"
            "→ 不启用逃生门（维度必须交集）",
            raw_escape, config.LOCAL_L3_DIMENSION_ESCAPE_MIN,
            config.LOCAL_L3_DIMENSION_ESCAPE_MAX,
        )
        dimension_escape = None
    cap = l3.get("max_write_per_batch")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        cap = DEFAULT_LOCAL_L3_MAX_WRITES
    return {
        "soft_skip": bool(l3.get("soft_skip", True)),
        "preconditions_enabled": bool(wp.get("enabled", True)),
        "threshold": float(threshold),
        "local_threshold": local_threshold,
        "dimension_escape_similarity": dimension_escape,
        # merge 逐候选裁决（2026-11-30）：只认布尔，非法值保持默认 False
        # （= 现行为：任一候选不过闸就整条降级，零回归）。
        "merge_per_candidate": wp.get("merge_per_candidate") is True,
        "max_write_per_batch": cap,
    }


def _embed_cached(content: str, cfg: dict,
                  cache: dict[str, list[float] | None]) -> list[float] | None:
    """同一次裁决内按 content 缓存 embedding（新记忆与候选可能互为对方，避免重复编码）。

    embed 返回 None（端点不可达）或抛异常 → 缓存 None；调用方按「前置不满足」处理
    ——宁可降级 store，也不在相似度未知时做不可逆归档。
    """
    if content in cache:
        return cache[content]
    try:
        vec = vector_mod.embed(content or "", cfg)
    except Exception as e:  # noqa: BLE001 —— 前置判定 fail-closed，不阻塞主链
        logger.warning("L3 本地档写前置：embed 异常，视为不满足: %s", e)
        vec = None
    cache[content] = vec
    return vec


def _local_write_precondition(
    mem_conn: sqlite3.Connection,
    new_mem: dict,
    candidate_ids: list[str],
    cfg: dict,
    threshold: float,
    embed_cache: dict[str, list[float] | None],
    candidate_map: dict[str, dict],
    dimension_escape_similarity: float | None = None,
) -> tuple[bool, str, dict]:
    """本地档 update/merge 写动作硬前置：**相似度 ≥ 阈值 + 同维度**（条数上限在调用侧累计）。

    判据（且**每个**候选都要满足——merge 会把多个候选合并成一条，只要有一条候选
    和这条新记忆不像，合并文本就失真；宁可降级 store 留重复）：
    1. ``cosine_similarity(embed(new), embed(cand)) >= threshold``；embed 返回 None →
       不满足（相似度未知时不做不可逆归档）；
    2. ``new_mem.dimension_ids ∩ cand.dimension_ids`` 非空；候选取不到维度 → 不满足。

    维度逃生门（2026-11-30，``dimension_escape_similarity``）：
    - ``None``（默认）= 未配 / 非法 → 严格保持第 2 条，且维持原判定顺序（维度不交集
      时**不额外 embed 候选**），零行为变化；
    - 0.50–0.99 数值 = 候选维度不交集但 ``sim >= 该值`` → 放行该候选（逃生），
      **相似度仍必须 ≥ threshold**（两个门槛同时满足才放行：相似度阈值 + 逃生门，
      或相似度阈值 + 维度交集）。逃生依据写 ``detail["dimension_escape"]`` 供观测。

    候选正文/维度优先用候选池 dict（裁决时已带 tags），缺失或为空再按 candidate_id
    从 memory 表取（``memory_dao.get_memory``，不裸写 SQL）。

    ``threshold``：调用侧已决定用 ``threshold`` 还是 ``local_threshold``（见
    ``resolve_conflicts`` 落库段），本函数只认一个最终值，不再自己读配置。

    Returns:
        ``(allowed, deny_reason, detail)``；deny_reason ∈
        ``no_candidate`` / ``embed_unavailable`` / ``similarity`` / ``dimension``。
        ``detail`` 携带判定依据（实际阈值、候选 id、真实余弦、逃生门），由调用方并入
        ``local_tier_events.detail_json``——0.70 是离线标定的，线上必须能按实际
        分布回算（此前只有一个 logger.info，重启即丢）。
    """
    evaluated = _evaluate_candidates(
        mem_conn, new_mem, candidate_ids, cfg, threshold, embed_cache, candidate_map,
        dimension_escape_similarity=dimension_escape_similarity, per_candidate=False,
    )
    return evaluated["ok"], evaluated["deny"], evaluated["detail"]


def _judge_one_candidate(
    mem_conn: sqlite3.Connection,
    cid: str,
    new_dims: set[str],
    new_vec: list[float],
    cfg: dict,
    threshold: float,
    escape: float | None,
    embed_cache: dict[str, list[float] | None],
    candidate_map: dict[str, dict],
) -> dict:
    """单候选写前置判定（2026-11-30 抽出：严格「全过」与逐候选合并共用同一判据）。

    返回 ``{"ok", "deny", "escaped", "sim", "sim_set"}``：
    - ok=True / escaped=False → 相似度 ≥ 阈值 **且** 维度有交集；
    - ok=True / escaped=True → 相似度 ≥ 阈值、维度不交集但过维度逃生门；
    - ok=False → deny ∈ ``no_candidate`` / ``embed_unavailable`` / ``similarity`` /
      ``dimension``；
    - sim / sim_set：真实余弦；sim_set=False 表示没走到向量比较（可能为 None =
      cosine_similarity 返回 None）。
    """
    cand = candidate_map.get(cid) or {}
    if not cand.get("content") or not _dimension_ids_of(cand):
        fetched = memory_dao.get_memory(mem_conn, cid)  # 候选池外/字段缺失 → 表里取
        if fetched:
            cand = {**cand, **fetched}
    if not cand:
        return {"ok": False, "deny": "no_candidate", "escaped": False,
                "sim": None, "sim_set": False}
    cand_dims = set(_dimension_ids_of(cand))
    dims_ok = bool(cand_dims) and bool(new_dims & cand_dims)
    if not dims_ok and escape is None:
        # 逃生门未配：保持原判定顺序（维度先于向量），候选不额外 embed。
        return {"ok": False, "deny": "dimension", "escaped": False,
                "sim": None, "sim_set": False}
    cand_vec = _embed_cached(cand.get("content", ""), cfg, embed_cache)
    if cand_vec is None:
        return {"ok": False, "deny": "embed_unavailable", "escaped": False,
                "sim": None, "sim_set": False}
    sim = local_tier.cosine_similarity(new_vec, cand_vec)
    if sim is None or sim < threshold:
        # 记下真实余弦：阈值 0.70 是离线分布标定的，上线后要能按实际分布回算
        logger.info(
            "L3 本地档相似度不足: cand=%s sim=%s < %.2f",
            cid, ("%.3f" % sim) if sim is not None else "None", threshold,
        )
        return {"ok": False, "deny": "similarity", "escaped": False,
                "sim": sim, "sim_set": True}
    if not dims_ok:
        # 逃生门已配（否则上面已 return）：相似度过槛后按逃生门放行或按维度拒绝。
        escape_th = 2.0 if escape is None else escape  # None 不可达；2.0 = 恒拒
        if float(sim) >= escape_th:
            logger.info(
                "L3 本地档维度逃生门放行: cand=%s sim=%.3f >= %.2f（维度不交集）",
                cid, float(sim), escape_th,
            )
            return {"ok": True, "deny": "", "escaped": True,
                    "sim": float(sim), "sim_set": True}
        return {"ok": False, "deny": "dimension", "escaped": False,
                "sim": float(sim), "sim_set": True}
    return {"ok": True, "deny": "", "escaped": False,
            "sim": float(sim), "sim_set": True}


def _evaluate_candidates(
    mem_conn: sqlite3.Connection,
    new_mem: dict,
    candidate_ids: list[str],
    cfg: dict,
    threshold: float,
    embed_cache: dict[str, list[float] | None],
    candidate_map: dict[str, dict],
    dimension_escape_similarity: float | None = None,
    *,
    per_candidate: bool = False,
) -> dict:
    """写前置判定（一次算清候选），返回结构化 ``ok / deny / detail`` + 候选明细。

    ``per_candidate``：
    - False（默认，严格口径）= **每个**候选都要过闸；遇到第一个不过闸的直接停
      （不为后面的候选付 embed 成本），整条动作由调用侧降级 store；
    - True（``l3.write_preconditions.merge_per_candidate=true``）= 逐候选判定，
      ``ok`` 表示「至少一个候选过闸」；**无任何候选过闸时 ok=False**（调用侧仍
      降级 store，与现行为一致）。

    Returns:
        ``{"ok", "deny", "detail", "passed": [cid...],
        "failed": [{candidate_id, reason, similarity}...]}``
    """
    detail: dict = {"threshold": round(float(threshold), 3)}
    # 兜底校验（本函数允许被脚本/评测直调）：非法 → 等同未配，维度必须交集。
    escape: float | None = dimension_escape_similarity
    if escape is not None and (
        not isinstance(escape, (int, float)) or isinstance(escape, bool)
        or not config.LOCAL_L3_DIMENSION_ESCAPE_MIN <= float(escape)
        <= config.LOCAL_L3_DIMENSION_ESCAPE_MAX
    ):
        logger.warning(
            "L3 本地档写前置 dimension_escape_similarity=%r 非法（需 %.2f–%.2f）"
            "→ 不启用逃生门",
            escape, config.LOCAL_L3_DIMENSION_ESCAPE_MIN,
            config.LOCAL_L3_DIMENSION_ESCAPE_MAX,
        )
        escape = None
    elif escape is not None:
        escape = float(escape)
        detail["dimension_escape_threshold"] = round(escape, 3)
    out: dict = {"ok": False, "deny": "", "detail": detail,
                 "passed": [], "failed": []}
    if not candidate_ids:
        out["deny"] = "no_candidate"
        return out
    new_dims = set(_dimension_ids_of(new_mem))
    new_vec = _embed_cached(new_mem.get("content", ""), cfg, embed_cache)
    if new_vec is None:
        out["deny"] = "embed_unavailable"
        return out

    min_sim: float | None = None
    escapes: list[dict] = []
    for cid in candidate_ids:
        verdict = _judge_one_candidate(
            mem_conn, cid, new_dims, new_vec, cfg, threshold, escape,
            embed_cache, candidate_map,
        )
        if not verdict["ok"]:
            out["failed"].append({
                "candidate_id": cid,
                "reason": verdict["deny"],
                "similarity": (
                    round(float(verdict["sim"]), 4)
                    if verdict["sim_set"] and verdict["sim"] is not None else None
                ),
            })
            if not per_candidate:
                # 严格口径：第一个不过闸即整条降级（保持原判定顺序与成本）
                out["deny"] = verdict["deny"]
                detail["candidate_id"] = cid
                if verdict["sim_set"]:
                    detail["similarity"] = (
                        None if verdict["sim"] is None
                        else round(float(verdict["sim"]), 4)
                    )
                break
            continue
        out["passed"].append(cid)
        if verdict["escaped"]:
            escapes.append({
                "candidate_id": cid,
                "similarity": round(float(verdict["sim"]), 4),
            })
        if min_sim is None or float(verdict["sim"]) < min_sim:
            min_sim = float(verdict["sim"])
    if escapes and escape is not None:
        detail["dimension_escape"] = {
            "threshold": round(float(escape), 3),
            "candidates": escapes,
        }
    ok = bool(out["passed"]) if per_candidate else not out["failed"]
    if per_candidate:
        # 逐候选明细全量留痕（降级事件里可回算「哪个候选、差在维度还是余弦」）
        detail["merge_per_candidate"] = {
            "passed": list(out["passed"]),
            "failed": list(out["failed"]),
        }
        if not ok:
            out["deny"] = out["failed"][0]["reason"] if out["failed"] else "no_candidate"
            if out["failed"]:
                detail["candidate_id"] = out["failed"][0]["candidate_id"]
                if out["failed"][0]["similarity"] is not None:
                    detail["similarity"] = out["failed"][0]["similarity"]
    if not ok:
        return out
    if min_sim is not None:
        detail["min_similarity"] = round(min_sim, 4)
    out["ok"] = True
    return out


def resolve_conflicts(
    new_memories: list[dict],
    mem_conn: sqlite3.Connection,
    cfg: dict,
    client=None,
    top_k: int = DEFAULT_TOP_K,
    source_ref: str | None = None,
    bucket_ctx: BucketCtx | None = None,
    prompt_version: str | None = None,
) -> AdjudicationResult:
    """L1.5 冲突提炼：候选池（分组全量召回）→ 预算分批 → LLM 裁决 → 四动作落库。

    铁律 #7（T-18 治理）：
    - 候选池按新记忆分组全量召回（不整池截断），同一新记忆只进一批
    - 仅单记忆候选超上下文预算 → top-k 截断 + anomaly_warn
    - 无候选的新记忆不进 LLM 批 → 落库阶段默认 store（短路到单记忆粒度）

    - bucket_ctx：A/B 分流上下文（默认 file_id）
    - prompt_version：产出这些新记忆的 L1 版本（形如 `l1_extraction:v002`），
      随 store/update/merge 写入 memories.prompt_version（#33 透传）
    - 每候选批记录一条 refine_run（action 分布 + provider + version/variant）
    - 返回 AdjudicationResult。
    """
    from sgme.data.refine_dao import RefineRunRecorder

    result = AdjudicationResult()
    if not new_memories:
        return result

    # 0.0 本地档判定（口径 P1，2026-11-29）：L3 开关独立于 L1。
    #     - reason 非空 = 配置点名要本地档但 provider/model 不完整 → ERROR + 本批不调
    #       LLM，返回 error 让 pipeline 走 _fallback_direct_store（降级直存）；
    #       **绝不**静默回云端（内容零出本机是硬口径）。
    #     - 启用 → 只把 refinement 链换成本地单节点；cfg 原对象不动（answer/care 等
    #       其余链路不受影响），本地不可达由 LLMUnavailable 分支处理（不降级云端）。
    local_l3_on, local_l3_reason = local_tier.l3_status(cfg)
    lm = local_tier.local_model_cfg(cfg)
    local_llm_cfg: dict | None = None
    if local_l3_reason:
        logger.error(
            "L3 本地档配置不可用（不调 LLM、不降级云端，交上层降级直存）: %s", local_l3_reason,
        )
        result.error = f"local_tier_unavailable: {local_l3_reason}"
        result.anomaly_warn = True
        return result
    if local_l3_on:
        try:
            local_llm_cfg = local_tier.build_local_llm_cfg(cfg["llm"], lm)
        except local_tier.LocalTierError as e:
            logger.error(
                "L3 本地档链构造失败（不调 LLM、不降级云端，交上层降级直存）: %s", e,
            )
            result.error = f"local_tier_unavailable: {e}"
            result.anomaly_warn = True
            return result
        logger.info(
            "L3 裁决走本地档: tier=local provider=%s model=%s",
            lm.get("provider"), lm.get("model"),
        )

    # 0. 幂等预检（2026-08-22 修复）：同一 source_ref 重试抽出的「同源 + 同内容」记忆
    #    直接跳过落库（复用既有 active 记忆），杜绝重试造重复。确定性守卫，不依赖 LLM。
    #    source_ref 一个文件所有记忆共享 → 命中即「本文件此前已提炼出同一条记忆」。
    #    无 source_ref（异常路径）或不命中 → idem_skip 为空，行为完全不变。
    idem_skip: set[int] = set()
    if source_ref:
        for i, nm in enumerate(new_memories):
            existing = memory_dao.find_active_by_source_ref_content(
                mem_conn, source_ref, nm.get("content", "")
            )
            if existing:
                idem_skip.add(i)
                logger.info(
                    "L1.5 幂等跳过: new_memory#%d content 已存在 %s（source_ref=%s）",
                    i, existing, source_ref,
                )

    dimensions = cfg["dimensions"]
    llm_cfg = cfg["llm"]
    # 本地档只替换 refinement 链（本地单节点）；其余链路仍走 cfg["llm"]，原对象不改
    llm_cfg_for_call = local_llm_cfg if (local_l3_on and local_llm_cfg) else llm_cfg
    bucket_key = bucket_ctx.bucket_key if (bucket_ctx and bucket_ctx.bucket_key) else "unknown"

    # 1. 上下文预算（tokens，链首节点 context_window 折算；失败回退默认）
    #    本地档必须按**本地** context_window（8K）算预算，否则按云端 200K 装箱的批
    #    到了本地必然超上下文（表现为截断/解析失败），护栏等于白做。
    budget = _resolve_batch_budget(llm_cfg_for_call)
    # B1'（ST-58/T-300）：候选元数据行裁剪开关——只压缩呈现体积，候选集与正文均不动
    candidate_fields = resolve_candidate_fields(cfg.get("l3_adjudicate"))

    # 1.5 候选池（铁律 #7：按新记忆分组全量召回；
    #     仅单记忆候选超上下文预算 → top-k 截断 + anomaly_warn；
    #     2026-08-12 成本治理：l3_adjudicate.prescreen 配置开启向量预筛 → 候选受限，见 build_candidate_groups）
    prescreen = (cfg.get("l3_adjudicate", {}) or {}).get("prescreen")
    _prescreen_stats: dict = {}
    groups, pool_warn = build_candidate_groups(
        mem_conn, new_memories, top_k=top_k, per_memory_budget_tokens=budget,
        cfg=cfg, prescreen=prescreen, stats=_prescreen_stats,
    )
    prescreen_skipped = int(_prescreen_stats.get("prescreen_skipped", 0))
    result.prescreen_skipped = prescreen_skipped
    result.anomaly_warn = pool_warn
    # T-321：无候选新记忆集合（组级候选为空）——这些记忆不进批、走「无裁决默认
    # store」，须在 refine_runs 独立留痕（见 _record_no_candidate_run）。
    no_cand_indices = {g.new_memory_index for g in groups if not g.candidates}
    no_cand_store_n = 0

    # 1.55 候选集内去重（2026-11-05，l3_adjudicate.candidate_dedup，默认关）
    dedup_cfg = (cfg.get("l3_adjudicate", {}) or {}).get("candidate_dedup") or {}
    if isinstance(dedup_cfg, dict) and dedup_cfg.get("enabled"):
        removed = _dedupe_group_candidates(groups)
        if removed:
            logger.info("L3 候选集内去重: 移除 %d 条重复内容候选", removed)

    # 1.6 所有候选池为空 → 无冲突可能，直接全部 store（短路，不调 LLM）
    # 否则空 {{candidates}} 会让 LLM 困惑（输出非 JSON 文本），且浪费一次调用
    if not any(g.candidates for g in groups):
        logger.info("L1.5 候选池为空，全部 store（%d 条，短路）", len(new_memories))
        # T-132：若因预筛降级清空候选，独立记一条 refine_run 标记（否则完全不可见）
        if prescreen_skipped > 0:
            _record_prescreen_skip_run(mem_conn, bucket_key, prescreen_skipped, bucket_ctx)
        stored_n = 0  # T1.7：本路径实际 store 条数（empty_pool 独立记录承载）
        # ST-58/T-296：短路路径同样要有逐条留痕 —— 否则 A/B 对照会**静默丢样本**
        # （首轮实跑实测：该批 decisions 为空，一致率分母少一项）。
        def _rec(idx: int, action: str, reason: str, *, idem: bool = False) -> None:
            result.decisions.append({
                "new_memory_index": idx, "action": action, "candidate_ids": [],
                "reason": reason, "idempotent_skip": idem,
            })

        for i, new_mem in enumerate(new_memories):
            if i in idem_skip:
                result.skipped.append(i)
                _rec(i, "skip", "幂等跳过（同源同内容已存在）", idem=True)
                continue
            confirmed_id = _confirm_exact_duplicate(mem_conn, new_mem, source_ref)
            if confirmed_id:  # D21-21：全池同内容 = 再次确认，优先于近重复
                result.confirmed.append(confirmed_id)
                _rec(i, "confirm", "全池同内容 → CONFIRM（证据 +1，不新增行）")
                result.decisions[-1]["candidate_ids"] = [confirmed_id]
                continue
            if _quarantine_if_near_dup(mem_conn, new_mem, cfg, result, source_ref):  # L1.5 F1（T1.6）
                result.skipped.append(i)
                _rec(i, "skip", "近似重复隔离")
                continue
            new_id = _store_memory(
                mem_conn, new_mem, dimensions, source_ref,
                prompt_version=prompt_version,
                write_2_0=dual_write_enabled(cfg, new_mem.get("agent_tag")),
                cfg=cfg,
            )
            new_mem["memory_id"] = new_id
            result.stored.append(new_id)
            stored_n += 1
            _rec(i, "store", "候选池为空（无冲突可能，短路不调 LLM）")
        # W05（W01 §4）：本路径同样要在 memory_id 确定后按单元建边（不得绕过）
        result.unit_edges = _write_unit_edges_safe(mem_conn, new_memories)
        # T1.7：全空短路独立记录（无条件写——本分支执行即写，n≥0，承载零候选事实）
        _record_empty_pool_run(mem_conn, bucket_key, stored_n, bucket_ctx)
        # T1（三缺口补齐 2026-11-14）：幂等跳过独立记账（有信号才写）
        _record_idempotent_skip_run(mem_conn, bucket_key, len(idem_skip), bucket_ctx)
        # T1.6：F1 独立计数记录（拦截/灰区有信号才写；与上条可共存，写入顺序无关）
        _record_near_dup_run(mem_conn, bucket_key, result, bucket_ctx)
        return result

    # 1.7 L3 规则裁决前置（2.0 D-28 / D-29；开关 l3.rules.enabled，默认关）
    #     明显重复 / 明显改口由规则消化，只有灰区进 LLM——这是 2.0 砍裁决成本的主落点。
    l3_rule_decisions: dict[int, ConflictDecision] = {}
    l3_cfg = (cfg.get("l3", {}) or {}).get("rules", {}) or {}
    if l3_cfg.get("enabled", False):
        l3_rule_decisions, groups = _apply_l3_rules(mem_conn, groups, idem_skip, cfg)
        logger.info(
            "L3 规则先行: 已决 %d 条（%s），灰区 %d 条转 LLM",
            len(l3_rule_decisions),
            dict(Counter(d.action for d in l3_rule_decisions.values())),
            sum(1 for g in groups if g.candidates),
        )
        # T-316：规则命中独立记账（refine_runs 可查规则命中率；有信号才写）
        _record_l3_rules_run(mem_conn, bucket_key, l3_rule_decisions, bucket_ctx)

    # 2. 分批（铁律 #7：按上下文预算分批，同一新记忆只进一批）
    # 无候选的新记忆不进任何批 → 无裁决 → 落库阶段默认 store（无冲突可能，短路到单记忆粒度）
    # 幂等跳过的记忆不进批（已确定 skip，省一次 LLM 调用）
    batched_groups = [g for g in groups if g.candidates and g.new_memory_index not in idem_skip]
    # T-295（B3b）：装箱估算口径（union=默认并集口径 / sum=旧口径回退开关，config 层已校验）
    estimate_mode = str(
        ((cfg.get("l3_adjudicate") or {}).get("packing_estimate_mode")) or "union"
    )
    batches = build_batches(batched_groups, budget, estimate_mode=estimate_mode)
    if not batches:
        if batched_groups:
            # 理论上不可达（batched_groups 非空）；兜底：整批送检（宁超不丢）
            logger.warning("L1.5 build_batches 返回空（防御），退化为单批送检")
            batches = [Batch(
                new_memories=[g.new_memory for g in batched_groups],
                start_index=batched_groups[0].new_memory_index,
                candidates=_merge_group_candidates(batched_groups),
            )]
        else:
            # batched_groups 为空（全部幂等跳过 / 无候选）→ 不送检，落库阶段按 skip 处理
            batches = []

    # 3. 逐批 LLM 裁决（批内 new_memory_index 重映射回全局下标）
    #    L3 规则已决的项直接进 decisions（不送 LLM）
    all_decisions: list[ConflictDecision] = list(l3_rule_decisions.values())
    #: 2026-11-30：批号 → 该批 refine_runs.run_id（护栏事件落库时回填关联列；
    #: 拿不到就是 NULL，不为填值报错）。批号与 batch_of_index 同一套 enumerate 序。
    batch_run_ids: dict[int, str] = {}
    for bi, batch in enumerate(batches):
        pv = PromptStore().get("l1_conflict", bucket_ctx)
        prompt = _render_adjudication_text(pv.text, batch.new_memories, batch.candidates,
                                  candidate_fields)
        # ST-58/T-289：run 记账 `start()` 前移到 **LLM 调用之前**——原先在 LLM 返回
        # 后才 start，全表 `started_at == finished_at`，耗时不可度量。
        # provider 要走完降级链才知道命中哪家，起手置 "pending"，由 finish 回填。
        provider_name: str | None = None
        usage: dict | None = None
        decisions: list | None = None
        run_id = RefineRunRecorder.start(
            mem_conn, file_id=bucket_key, stage="l1_conflict",
            version=pv.version, variant=pv.variant,
            provider="pending", bucket_key=bucket_key,
        )
        batch_run_ids[bi] = run_id
        _run_done = False
        _batch_counts: dict[str, int] = {}  # T1：批内 action 分布（供收尾日志复用，防二次统计）

        def _finish_run(status: str, error: str | None, decs: list | None) -> None:
            """收尾记账（幂等：一批只写一次）。"""
            nonlocal _run_done, _batch_counts
            if _run_done:
                return
            # T1（三缺口补齐 2026-11-14）：action_counts 统计是旁路——异常只记日志、
            # 回退空计数，绝不打断裁决主流程。ConflictDecision / dict 两形态都认。
            counts: dict[str, int] = {}
            try:
                for d in (decs or []):
                    a = getattr(d, "action", None)
                    if a is None and isinstance(d, dict):
                        a = d.get("action")
                    a = str(a or "unknown")
                    counts[a] = counts.get(a, 0) + 1
            except Exception as exc:  # noqa: BLE001——旁路铁律，见上
                logger.warning("L1.5 action_counts 统计失败（run_id=%s）: %s", run_id, exc)
                counts = {}
            _batch_counts = counts
            RefineRunRecorder.finish(
                mem_conn, run_id, memories_count=len(batch.new_memories),
                action_counts=counts,
                status=status, error=error, usage=usage, provider=provider_name,
                # F2（T1.7）：批路径候选留痕（short_circuit_reason 仅短路记录承载，不传）
                candidate_count=len(batch.candidates),
                candidate_ids_hash=_candidate_ids_hash([c["memory_id"] for c in batch.candidates]),
            )
            _run_done = True

        try:
            try:
                text, provider_name, usage = llm_chain.call_with_fallback(
                    llm_cfg_for_call, prompt, chain_name="refinement", client=client,
                )
            except llm_provider.LLMUnavailable as e:
                result.error = str(e)
                result.anomaly_warn = True
                _finish_run("error", str(e), [])
                return result
            try:
                decisions = _parse_adjudication_with_repair(text, len(batch.new_memories))
                for d in decisions:
                    d.new_memory_index += batch.start_index
                all_decisions.extend(decisions)
                run_status = "ok"
                run_error = None
            except AdjudicationError as e:
                # 2026-08-18（T-53 免费托底）：zhipu 免费档偶发输出截断 → JSON 解析失败。
                # 同模型重试 1 次（提示只输出纯 JSON 数组）——截断是偶发，重试大概率拿完整输出；
                # 2 次仍失败才降级默认 store（保守，不丢数据）。
                logger.warning("L1.5 输出解析失败，重试 1 次: %s", e)
                try:
                    retry_prompt = prompt + "\n\n# 注意\n上次输出无法解析为 JSON 数组，请只输出纯 JSON 数组，无其他文字。"
                    text, provider_name, usage = llm_chain.call_with_fallback(
                        llm_cfg_for_call, retry_prompt, chain_name="refinement", client=client,
                    )
                    decisions = parse_adjudication_output(text)
                    for d in decisions:
                        d.new_memory_index += batch.start_index
                    all_decisions.extend(decisions)
                    run_status = "ok"
                    run_error = None
                    logger.info("L1.5 解析重试成功 provider=%s", provider_name)
                except (AdjudicationError, llm_provider.LLMUnavailable) as e2:
                    logger.warning("L1.5 输出解析重试仍失败: %s", e2)
                    # 解析失败 → 默认 store（保守，不丢数据）
                    decisions = [
                        ConflictDecision(
                            i + batch.start_index, [], "store", reason="L1.5 解析失败默认 store",
                        )
                        for i in range(len(batch.new_memories))
                    ]
                    all_decisions.extend(decisions)
                    run_status = "error"
                    run_error = str(e2)
            # 记录 refine_run（每候选批一条；action 分布 + 版本 + provider；memories_count=本批新记忆数）
            _finish_run(run_status, run_error, decisions)
            # T-295（B3 兜底断言）：实际 usage 超批预算 5% → anomaly_warn。
            # 装箱估算失准的直接信号（估算口径漂移 / 模板开销变化），只告警不回滚
            # ——超预算批本身已发出，此刻回滚反而丢裁决；观测驱动的口径再校准入口。
            _pt = (usage or {}).get("prompt_tokens") if isinstance(usage, dict) else None
            if isinstance(_pt, (int, float)) and _pt > budget * 1.05:
                result.anomaly_warn = True
                logger.warning(
                    "L1.5 批实际 prompt_tokens=%.0f 超批预算 %d 的 5%% → anomaly_warn"
                    "（装箱估算失准，复核 packing_estimate_mode 与 B3a 常量）",
                    _pt, budget,
                )
            logger.info(
                "L1.5 批完成: tier=%s version=%s variant=%s provider=%s model=%s actions=%s",
                "local" if local_l3_on else "cloud",
                pv.version, pv.variant, provider_name,
                lm.get("model") if local_l3_on else "-",
                dict(_batch_counts or {}),
            )
            if result.prompt_meta is None:
                result.prompt_meta = {"stage": "l1_conflict", "version": pv.version, "variant": pv.variant}
        finally:
            # 兜底：正常/已记账路径由 `_run_done` 短路；仅异常逃逸时补记 error，
            # 避免留下悬挂 running 行（T-289 把 start 前移后的主要风险面）。
            _finish_run("error", "批次未正常收尾（finally 兜底）", decisions)

    # 3.5 T-132：若本批发生预筛降级（embed 不可达 + skip_conflict），独立记一条
    # refine_run 标记，避免与 LLM 判「无变化」(action_counts["skip"]) 同名混淆、事后不可识别
    if prescreen_skipped > 0:
        _record_prescreen_skip_run(mem_conn, bucket_key, prescreen_skipped, bucket_ctx)

    # 4. 六动作落库（store / confirm / pending_evidence / skip / update / merge）
    # 同一新记忆只进一批 → 至多一个裁决；按 new_memory_index 聚合（防御跨批重复）
    by_index: dict[int, ConflictDecision] = {}
    for d in all_decisions:
        if d.new_memory_index not in by_index:
            by_index[d.new_memory_index] = d

    # 4.0 本地档护栏状态（口径 P1，2026-11-29）：
    # - batch_of_index：哪些新记忆由本地 LLM 批裁决（规则已决/无候选项不在其中——
    #   它们天然不过护栏，云端/规则行为不变）；
    # - batch_writes：单批已放行的**写动作**数（update/merge 都是不可逆归档，共用上限）；
    # - embed_cache：同一次调用内按 content 缓存向量（新记忆与候选互查不重复编码）。
    local_settings = _local_l3_settings(cfg)
    batch_of_index: dict[int, int] = {}
    for _bi, _b in enumerate(batches):
        for _k in range(len(_b.new_memories)):
            batch_of_index[_b.start_index + _k] = _bi
    batch_writes: Counter = Counter()
    #: 2026-11-30：本次裁决收集的护栏事件（循环内只有 index；memory_id 在落库分支
    #: 执行后才知道，故循环结束统一补 id 再落库，见 _flush_local_guard_events）。
    local_events: list[dict] = []
    embed_cache: dict[str, list[float] | None] = {}
    candidate_map: dict[str, dict] = {}
    for _b in batches:
        for _c in _b.candidates:
            _cid = _c.get("memory_id")
            if _cid:
                candidate_map.setdefault(_cid, _c)
    #: T-483 残余（2026-12-03）：本次兜底改判计数（按 tag 分桶；循环后落 refine_runs）。
    reconcile_counts: Counter = Counter()

    # 4.0b D21-21 落库守卫（唯一顺序口径）：**先 CONFIRM，再近重复，再 store**。
    # 全池同内容 = 同一事实再次出现 → 证据 +1（不新增行、不进隔离表）；
    # 只有不构成确认时才允许 0.92 近重复隔离。所有 store 退化路径共用此函数，
    # 防止某条路径漏掉顺序（update/merge 无候选时的退化最容易漏）。
    def _store_with_guards(mem: dict, *, soft: bool = False):
        """返回 (new_id, confirmed_id, quarantined) 三态之一。

        - confirmed_id 非空：调用方记 result.confirmed，不落库；
        - quarantined=True：已进近似重复隔离表，调用方记 skipped；
        - new_id 非空：已落库。
        """
        confirmed_id = _confirm_exact_duplicate(mem_conn, mem, source_ref)
        if confirmed_id:
            return None, confirmed_id, False
        if _quarantine_if_near_dup(mem_conn, mem, cfg, result, source_ref):  # L1.5 F1（T1.6）
            return None, None, True
        store_mem = dict(mem) if soft else mem
        if soft:
            store_mem["needs_review"] = 1
        new_id = _store_memory(
            mem_conn, store_mem, dimensions, source_ref,
            prompt_version=prompt_version,
            write_2_0=dual_write_enabled(cfg, store_mem.get("agent_tag")),
            cfg=cfg,
        )
        return new_id, None, False

    def _mark_decision_as(action: str, candidates: list[str], why: str) -> None:
        """把刚写入的逐条决策改写成**实际发生**的动作（store 被确认/隔离时用）。"""
        if result.decisions:
            result.decisions[-1].update({
                "action": action, "candidate_ids": list(candidates), "reason": why,
            })

    for i, new_mem in enumerate(new_memories):
        # 幂等跳过：同源同内容已存在 → 不落库（确定性守卫，覆盖 LLM 漏判 skip 的场景）
        if i in idem_skip:
            result.skipped.append(i)
            result.decisions.append({
                "new_memory_index": i, "action": "skip", "candidate_ids": [],
                "reason": "幂等跳过（同源同内容已存在）", "idempotent_skip": True,
            })
            continue
        decision = by_index.get(i, ConflictDecision(i, [], "store", reason="无裁决默认 store"))
        action = decision.action
        reason = decision.reason
        #: 本条的兜底改判标记（空 = 未改判；形如 confirm_to_update）。
        reconcile_tag = ""
        # T-483（2026-12-03）：confirm/update 归一化兑底（确定性后处理，不调 LLM）。
        # 只作用于 LLM 批裁决项（规则已决 / 无候选默认项不在 batch_of_index），
        # 按正文关系纠正模型边界误判：有增量必须 update、等价复述必须 confirm。
        # 改判后 result.decisions 与动作账（updated/confirmed/archived）按实际落库动作记录。
        # fail-open：兑底旁路任何异常只 WARNING，保留模型原动作，绝不打断主链。
        if action in ("confirm", "update") and i in batch_of_index:
            try:
                _cands = [
                    candidate_map[cid] for cid in (decision.candidate_ids or [])
                    if cid in candidate_map
                ]
                _new_action, _new_cids, _note = _reconcile_confirm_update(
                    action, new_mem.get("content"), _cands,
                )
                if _note:
                    reconcile_tag = f"{action}_to_{_new_action}"
                    RECONCILE_STATS[reconcile_tag] += 1
                    reconcile_counts[reconcile_tag] += 1
                    # 落库面留痕（T-483 残余）：item 带标记，供后续链路/Debug 回溯；
                    # 具体改判数在循环结束后写 refine_runs（provider="reconcile"）。
                    new_mem["_reconcile"] = reconcile_tag
                    logger.info(
                        "L3 confirm/update 归一化兑底: new_memory#%d %s → %s candidates=%s",
                        i, action, _new_action, _new_cids,
                    )
                    decision = ConflictDecision(
                        i, _new_cids, _new_action,
                        merged_content=decision.merged_content,
                        reason=(f"{reason} | {_note}" if reason else _note),
                        relations=decision.relations,
                    )
                    action, reason = _new_action, decision.reason
            except Exception as _exc:  # noqa: BLE001 —— 兑底旁路，绝不打断主链
                RECONCILE_STATS["error"] += 1
                logger.warning(
                    "L3 confirm/update 归一化兑底异常（fail-open，保留模型动作）: %s", _exc,
                )
        # D-78 × D-29（2026-12-02）：merge 前用惊讶度复核（辅助判据）。
        # 低惊讶（与已有高度相似）才允许合并；高惊讶降级 store（宁留重复，不误合并）；
        # forget_request 恒拒绝。默认开关关闭 → 此处对普通类型是零行为变化。
        if action == "merge":
            gate_allowed, gate_reason = _surprise_merge_verdict(mem_conn, new_mem, cfg)
            if not gate_allowed:
                action = "store"
                reason = (
                    f"{reason} | surprise_merge_gate:{gate_reason}" if reason
                    else f"surprise_merge_gate:{gate_reason}"
                )
                logger.info(
                    "L3 合并闸拒绝 → 降级 store: new_memory#%d %s", i, gate_reason
                )
        soft_skip = False
        #: 逃生门依据（仅本地档 + 配了 dimension_escape_similarity 且实际放行时非空），
        #: 供 local_decision 事件 detail 留痕；其余路径恒 None。
        escape_detail: dict | None = None
        #: 逐候选合并依据（仅 merge_per_candidate 开启且部分候选未过闸时非空），
        #: 供 local_decision 事件 detail 留痕 + reason 区分 merge_partial。
        partial_merge_info: dict | None = None
        if local_l3_on and i in batch_of_index:
            result.local_decisions += 1
            # B. 写动作硬前置：本地档的 update/merge 必须过「相似度 + 同维度 + 单批上限」，
            #    任一不满足 → 降级 store（只改 action，落库复用下面唯一 store 分支）。
            if action in _LOCAL_WRITE_ACTIONS and local_settings["preconditions_enabled"]:
                # 阈值取用的唯一决策点（2026-11-30，D-95 补丁）：
                # 配了合法 local_threshold → 本地档用它；未配/非法（已由
                # _local_l3_settings 归一为 None）→ 回落 threshold（现行为，零回归）。
                # 只在本地档分支里取，云端档根本走不到这里。
                wp_threshold = local_settings["local_threshold"]
                if wp_threshold is None:
                    wp_threshold = local_settings["threshold"]
                # 2026-11-30：merge 逐候选裁决（默认关）。开启后只合并/归档过闸
                # 候选，未过闸候选保持 active；全部不过闸仍降级 store（现行为）。
                per_candidate_merge = (
                    local_settings["merge_per_candidate"] and action == "merge"
                )
                if per_candidate_merge:
                    _evaluated = _evaluate_candidates(
                        mem_conn, new_mem, list(decision.candidate_ids or []),
                        cfg, wp_threshold, embed_cache, candidate_map,
                        dimension_escape_similarity=local_settings["dimension_escape_similarity"],
                        per_candidate=True,
                    )
                    allowed, deny = _evaluated["ok"], _evaluated["deny"]
                    wp_detail = _evaluated["detail"]
                    passed_ids = _evaluated["passed"]
                    failed_candidates = _evaluated["failed"]
                else:
                    allowed, deny, wp_detail = _local_write_precondition(
                        mem_conn, new_mem, list(decision.candidate_ids or []),
                        cfg, wp_threshold, embed_cache, candidate_map,
                        dimension_escape_similarity=local_settings["dimension_escape_similarity"],
                    )
                    passed_ids = list(decision.candidate_ids or [])
                    failed_candidates = []
                if allowed and batch_writes[batch_of_index[i]] >= local_settings["max_write_per_batch"]:
                    allowed, deny = False, "batch_cap"
                if allowed:
                    batch_writes[batch_of_index[i]] += 1
                    if per_candidate_merge and failed_candidates:
                        # 部分合并（2026-11-30）：只保留过闸候选做合并 + 归档，
                        # 未过闸候选原样 active；reason 用 merge_partial 区分。
                        _original_ids = list(decision.candidate_ids or [])
                        _skipped_ids = [f["candidate_id"] for f in failed_candidates]
                        partial_merge_info = {
                            "original_candidate_ids": _original_ids,
                            "merged_candidate_ids": list(passed_ids),
                            "skipped_candidate_ids": _skipped_ids,
                            "failed": list(failed_candidates),
                        }
                        decision = ConflictDecision(
                            i, list(passed_ids), "merge",
                            merged_content=decision.merged_content,
                            reason=decision.reason,
                            relations=decision.relations,
                        )
                        reason = (
                            f"{reason} | local_precondition:merge_partial" if reason
                            else "local_precondition:merge_partial"
                        )
                        logger.info(
                            "L3 本地档逐候选合并: new_memory#%d 合并 %d/%d 候选"
                            "（跳过 %s）",
                            i, len(passed_ids), len(_original_ids), _skipped_ids,
                        )
                    # 2026-11-30：维度逃生门放行留痕（决策理由 + 事件 detail）——本项
                    # 是「维度不交集仍放行」的唯一路径，必须可观测、可按线上分布回算。
                    escaped = wp_detail.get("dimension_escape")
                    if isinstance(escaped, dict) and escaped:
                        escape_detail = escaped
                        reason = (
                            f"{reason} | local_precondition:dimension_escape" if reason
                            else "local_precondition:dimension_escape"
                        )
                        logger.info(
                            "L3 本地档维度逃生门放行: new_memory#%d action=%s escaped=%s",
                            i, action, escaped.get("candidates"),
                        )
                else:
                    result.precondition_downgraded += 1
                    # 缺口二（2026-11-30）：按拒绝原因分桶——no_candidate（模型给
                    # update/merge 但 candidate_ids 空或不可解析）此前只涨总数、无
                    # 法回算，且日志看不出是哪一类在推高重复率。
                    result.precondition_denials[deny] = \
                        result.precondition_denials.get(deny, 0) + 1
                    # 2026-11-30：护栏事件逐条落库（原因 + 原动作可事后回算）
                    local_events.append({
                        "kind": "precondition_downgraded",
                        "index": i,
                        # 关联该批 refine_runs.run_id（拿不到 → NULL，不阻塞）
                        "run_id": batch_run_ids.get(batch_of_index[i]),
                        "reason": deny,
                        "detail": {
                            "original_action": action,
                            "candidate_ids": list(decision.candidate_ids or []),
                            "batch_index": batch_of_index[i],
                            # 2026-11-30：把判定依据（实际阈值 / 候选 / 真实余弦）随事件落
                            # detail_json，阈值调参可直接按线上分布回算，不再依赖瞬时日志。
                            "write_precondition": wp_detail,
                        },
                    })
                    reason = (
                        f"{reason} | local_precondition:{deny}" if reason
                        else f"local_precondition:{deny}"
                    )
                    logger.info(
                        "L3 本地档写前置不满足 → 降级 store: new_memory#%d action=%s "
                        "deny=%s candidates=%d",
                        i, action, deny, len(decision.candidate_ids or []),
                    )
                    if deny == "no_candidate":
                        # 真链路实测形态（验收 §四.1）：方向安全但必须可观测，
                        # 提升为 WARNING 便于日志侧按原因计数。
                        logger.warning(
                            "L3 本地档写前置：模型给出 action=%s 但 candidate_ids "
                            "为空/不可解析 → 明确降级 store（new_memory#%d），"
                            "不计 update/merge",
                            action, i,
                        )
                    action = "store"
            # C. skip 软跳过：本地档判 skip 且 soft_skip=true → **不丢弃**，
            #    以 needs_review=1 落库（不进注入/检索，属「延迟入库」）；云端档不变。
            elif action == "skip" and local_settings["soft_skip"]:
                soft_skip = True
                action = "store"
                reason = (
                    f"{reason} | local_soft_skip:skip→store(needs_review=1)" if reason
                    else "local_soft_skip:skip→store(needs_review=1)"
                )
                logger.info("L3 本地档软跳过: new_memory#%d → needs_review=1 落库（不丢弃）", i)
            # 2026-11-30：本地档逐条裁决留痕（落库版）——与 decisions 同口径，
            # memory_id 由 _flush_local_guard_events 统一补（此时尚未落库）。
            _local_decision_detail = {
                "action": action,
                "candidate_ids": list(decision.candidate_ids or []),
                "batch_index": batch_of_index[i],
            }
            if escape_detail is not None:
                # 维度逃生门放行依据（阈值 + 每个逃逸候选的真实余弦）
                _local_decision_detail["dimension_escape"] = escape_detail
            if partial_merge_info is not None:
                # 部分合并依据（原候选 / 实际合并 / 跳过 + 每个失败候选的判定）
                _local_decision_detail["partial_merge"] = partial_merge_info
            local_events.append({
                "kind": "local_decision",
                "index": i,
                # 关联该批 refine_runs.run_id（拿不到 → NULL，不阻塞）
                "run_id": batch_run_ids.get(batch_of_index[i]),
                # 部分合并用 reason 区分 merge_partial（kind 受表 CHECK 约束只有三类，
                # 不新增 kind；查询侧按 reason LIKE '%merge_partial%' 取数）
                "reason": (
                    (f"{decision.reason} | local_precondition:merge_partial"
                     if decision.reason else "local_precondition:merge_partial")
                    if partial_merge_info is not None
                    else (decision.reason or "")
                ),
                "detail": _local_decision_detail,
            })
        # ST-58/T-296：逐条决策留痕（G3-c「L1.5 决策一致率」门禁的必要使能——
        # 此前只有批次级 action_counts 聚合，无法逐条比对 A/B 两臂的裁决差异）。
        # 护栏改写后的 action/reason 在此留痕，便于事后回算降级/软跳过比例。
        result.decisions.append({
            "new_memory_index": i, "action": action,
            "candidate_ids": list(decision.candidate_ids or []),
            "reason": reason, "idempotent_skip": False,
            # T-483 残余：逐条改判留痕（仅改判项带键，零改判不改决策形态）
            **({"reconcile": reconcile_tag} if reconcile_tag else {}),
        })
        if action == "store":
            new_id, confirmed_id, quarantined = _store_with_guards(new_mem, soft=soft_skip)
            if confirmed_id:  # D21-21：全池同内容 → CONFIRM（优先于近重复）
                result.confirmed.append(confirmed_id)
                _mark_decision_as(
                    "confirm", [confirmed_id],
                    "全池同内容 → CONFIRM（证据 +1，不新增行）",
                )
                continue
            if quarantined:
                result.skipped.append(i)
                _mark_decision_as("skip", [], "近似重复隔离")
                continue
            assert new_id is not None  # 三态互斥：未确认、未隔离 → 必然已落库
            new_mem["memory_id"] = new_id  # 写回，供 L2 场景关联
            if soft_skip:
                result.soft_skipped += 1  # 独立计数（不计入 stored/skipped）
                # 2026-11-30：软跳过事件落库 + 理由持久化到 notes（此前只进日志与
                # decisions.reason，复核的人看不到「为什么判 skip 却仍入库」）。
                local_events.append({
                    "kind": "soft_skipped",
                    "index": i,
                    # 关联该批 refine_runs.run_id（拿不到 → NULL，不阻塞）
                    "run_id": batch_run_ids.get(batch_of_index[i]),
                    "reason": decision.reason or "",
                    "detail": {
                        "action": "skip→store",
                        "needs_review": 1,
                        "candidate_ids": list(decision.candidate_ids or []),
                    },
                })
                try:
                    from sgme.data import local_tier_event_dao

                    local_tier_event_dao.append_memory_note(
                        mem_conn, new_id,
                        f"软跳过：{decision.reason or '模型判 skip'}"
                        "（needs_review=1，待人工复核）",
                    )
                except Exception:  # noqa: BLE001 —— 审计面不阻塞主链
                    logger.warning(
                        "L3 本地档软跳过理由写 notes 异常（不阻塞）: memory=%s",
                        new_id, exc_info=True,
                    )
            else:
                result.stored.append(new_id)
                if i in no_cand_indices:  # T-321：无候选默认 store，独立留痕
                    no_cand_store_n += 1
        elif action == "confirm":
            # D21-21：不新增；升级候选。候选不可用（模型给了不存在/非 active 的 id）
            # 时退化为 store（先过 CONFIRM/近重复守卫），绝不丢数据。
            cid = decision.candidate_ids[0] if decision.candidate_ids else None
            if cid and memory_dao.confirm_memory(mem_conn, cid, source_ref=source_ref):
                result.confirmed.append(cid)
            else:
                logger.warning(
                    "L3 CONFIRM 候选不可用 → 退化 store: new_memory#%d candidate=%s",
                    i, cid,
                )
                new_id, confirmed_id, quarantined = _store_with_guards(new_mem)
                if confirmed_id:
                    result.confirmed.append(confirmed_id)
                    _mark_decision_as(
                        "confirm", [confirmed_id],
                        "CONFIRM 候选不可用，但全池同内容 → 改确认既有记忆",
                    )
                    continue
                if quarantined:
                    result.skipped.append(i)
                    _mark_decision_as("skip", [], "CONFIRM 候选不可用 → 近似重复隔离")
                    continue
                assert new_id is not None
                new_mem["memory_id"] = new_id
                result.stored.append(new_id)
                _mark_decision_as(
                    "store", [], f"{reason} | confirm_candidate_missing→store",
                )
        elif action == "pending_evidence":
            # D21-22：证据不足/冲突未决 → 保留候选进记忆侧候审队列（needs_review=1），
            # 不进注入；超期由 operations.review 按配置转低权或丢弃（不得自动升格）。
            # CONFIRM 仍优先：全池同内容说明证据已足够（同一事实再次出现）。
            confirmed_id = _confirm_exact_duplicate(mem_conn, new_mem, source_ref)
            if confirmed_id:
                result.confirmed.append(confirmed_id)
                _mark_decision_as(
                    "confirm", [confirmed_id],
                    "全池同内容 → CONFIRM（优先于 PENDING_EVIDENCE）",
                )
                continue
            store_mem = dict(new_mem)
            store_mem["needs_review"] = 1
            new_id = _store_memory(
                mem_conn, store_mem, dimensions, source_ref,
                prompt_version=prompt_version,
                write_2_0=dual_write_enabled(cfg, store_mem.get("agent_tag")),
                cfg=cfg,
            )
            new_mem["memory_id"] = new_id
            result.pending_evidence.append(new_id)
            try:
                from sgme.data import local_tier_event_dao

                local_tier_event_dao.append_memory_note(
                    mem_conn, new_id,
                    f"{PENDING_EVIDENCE_MARK}："
                    f"{decision.reason or '证据不足/冲突未决'}"
                    "（needs_review=1，不进注入，待补证）",
                )
            except Exception:  # noqa: BLE001 —— 审计面不阻塞主链
                logger.warning(
                    "L3 PENDING_EVIDENCE 理由写 notes 异常（不阻塞）: memory=%s",
                    new_id, exc_info=True,
                )
        elif action == "skip":
            # D21-21：模型判 skip 但全池存在同内容 → 仍是「同一事实再次出现」，
            # 应 CONFIRM（证据 +1）而非丢弃。非精确重复才走 skip。
            confirmed_id = _confirm_exact_duplicate(mem_conn, new_mem, source_ref)
            if confirmed_id:
                result.confirmed.append(confirmed_id)
                _mark_decision_as(
                    "confirm", [confirmed_id],
                    "LLM 判 skip，但全池同内容 → CONFIRM（证据 +1）",
                )
                continue
            result.skipped.append(i)
        elif action == "update":
            if decision.candidate_ids:
                # 2026-11-30（数据完整性）：模型在 update 时也常给出并集正文
                # （探针 8/8），默认采用 → 旧行独有细节不随归档丢失。开关
                # l3.update_use_merged_content=false 可完全回到旧行为。
                # getattr：裁决对象可能是鸭子类型（统计污染测试的 _EvilDecision），
                # 缺 merged_content 不能把主流程炸掉。
                merged = (
                    getattr(decision, "merged_content", None)
                    if _update_use_merged_content(cfg) else None
                )
                # 非字符串 / 空白一律视为未给出（JSON 里可能是 list/数字/null）
                if not isinstance(merged, str) or not merged.strip():
                    merged = None
                if merged:
                    logger.info(
                        "L3 update 采用并集正文: new_memory#%d candidate=%s "
                        "原长=%d 并集长=%d",
                        i, decision.candidate_ids[0],
                        len(new_mem.get("content") or ""), len(merged),
                    )
                new_id = _update_memory(
                    mem_conn, new_mem, decision.candidate_ids[0],
                    dimensions, source_ref, prompt_version=prompt_version,
                    cfg=cfg, merged_content=merged,
                )
                new_mem["memory_id"] = new_id
                result.updated.append(new_id)
                # 记账必须等于**实际归档行数**：`_update_memory` 只归档
                # candidate_ids[0]（update = 一条新记忆替换一条旧记忆），其余
                # 候选保持 active、不归档 → 这里只能记第一个。此前 extend
                # 全量导致真链路 5 个候选报 archived=5、memory_archive 实际
                # 只增 1 行（2026-11-30 可观测性缺陷，会误导运维判断）。
                result.archived.append(decision.candidate_ids[0])
            else:
                # 无候选 → 退化为 store（D21-21：先 CONFIRM，再近重复）
                new_id, confirmed_id, quarantined = _store_with_guards(new_mem)
                if confirmed_id:
                    result.confirmed.append(confirmed_id)
                    _mark_decision_as(
                        "confirm", [confirmed_id],
                        "update 无候选退化时全池同内容 → CONFIRM",
                    )
                    continue
                if quarantined:
                    result.skipped.append(i)
                    _mark_decision_as("skip", [], "update 退化 → 近似重复隔离")
                    continue
                assert new_id is not None
                new_mem["memory_id"] = new_id
                result.stored.append(new_id)
                _mark_decision_as("store", [], f"{reason} | update_no_candidate→store")
        elif action == "merge":
            if decision.candidate_ids and decision.merged_content:
                new_id = _merge_memory(
                    mem_conn, new_mem, decision.candidate_ids,
                    decision.merged_content, dimensions, source_ref, prompt_version=prompt_version,
                    cfg=cfg,
                )
                new_mem["memory_id"] = new_id
                result.merged.append(new_id)
                result.archived.extend(decision.candidate_ids)
            else:
                # 无候选/无 merged_content → 退化为 store（D21-21：先 CONFIRM，再近重复）
                new_id, confirmed_id, quarantined = _store_with_guards(new_mem)
                if confirmed_id:
                    result.confirmed.append(confirmed_id)
                    _mark_decision_as(
                        "confirm", [confirmed_id],
                        "merge 退化时全池同内容 → CONFIRM",
                    )
                    continue
                if quarantined:
                    result.skipped.append(i)
                    _mark_decision_as("skip", [], "merge 退化 → 近似重复隔离")
                    continue
                assert new_id is not None
                new_mem["memory_id"] = new_id
                result.stored.append(new_id)
                _mark_decision_as("store", [], f"{reason} | merge_fallback→store")

        # T-135：语义边（新记忆落库拿到 memory_id 后写入；skip/无裁决时 new_id 为空 → 0）
        result.semantic_edges_written += _write_semantic_edges(mem_conn, new_mem, decision, cfg)

    # W05（W01 §4）：四动作（store / update / merge / 退化 store）全部落库完成、
    # 每条记忆的最终 memory_id 已确定后，按 L2 单元统一建归属/因果边。
    result.unit_edges = _write_unit_edges_safe(mem_conn, new_memories)

    # 2026-11-30：本地档护栏事件落库（审计面；异步/云路径 local_events 恒空 →
    # 零写入、零回归）。放在四动作落库完成之后：软跳过/降级的 memory_id 已写回。
    _flush_local_guard_events(mem_conn, bucket_key, local_events, new_memories, lm)

    # T1.6：F1 独立计数记录（拦截/灰区有信号才写；出口与全空短路分支互斥，
    # 覆盖 batches 为空的落库段路径）
    _record_near_dup_run(mem_conn, bucket_key, result, bucket_ctx)
    # T1（三缺口补齐 2026-11-14）：幂等跳过独立记账（有信号才写）
    _record_idempotent_skip_run(mem_conn, bucket_key, len(idem_skip), bucket_ctx)
    # T-321：无候选默认 store 独立留痕（有信号才写——此后「记忆已落库但零裁决
    # 记录」不再可能出现：至少有一条 no_candidate run 承载）
    _record_no_candidate_run(mem_conn, bucket_key, no_cand_store_n, bucket_ctx)
    # 缺口二（2026-11-30）：本地档写前置降级按原因独立记账（no_candidate 等，
    # 有降级才写；云端档恒为空 dict，零影响）
    _record_local_precondition_run(mem_conn, bucket_key, result.precondition_denials, bucket_ctx)
    # T-483 残余（2026-12-03）：confirm/update 兜底改判独立留痕（有改判才写；
    # 模型原动作仍在批记录 action_counts 里，改判率可按 bucket_key 配对回算）。
    # 记账是旁路：新增审计面不得引入落库后的新失败点（异常只告警）。
    try:
        _record_reconcile_run(mem_conn, bucket_key, dict(reconcile_counts), bucket_ctx)
    except Exception as _exc:  # noqa: BLE001 —— 审计面不阻塞主链
        logger.warning("L3 兜底改判留痕失败（不阻塞落库）: %s", _exc)

    # 本地档观测汇总（一行；不新增库表/列，供日志侧回算护栏触发率）
    if local_l3_on:
        logger.info(
            "L3 本地档汇总: tier=local provider=%s model=%s local_decisions=%d "
            "precondition_downgraded=%d precondition_denials=%s soft_skipped=%d",
            lm.get("provider"), lm.get("model"),
            result.local_decisions, result.precondition_downgraded,
            dict(result.precondition_denials), result.soft_skipped,
        )

    logger.info(
        "L1.5 完成: store=%d confirm=%d pending_evidence=%d skip=%d update=%d "
        "merge=%d archived=%d warn=%s unit_edges=%s",
        len(result.stored), len(result.confirmed), len(result.pending_evidence),
        len(result.skipped), len(result.updated),
        len(result.merged), len(result.archived), result.anomaly_warn,
        {k: v for k, v in (result.unit_edges or {}).items() if v},
    )
    return result
