"""engine/card_contract.py：卡片化写入契约的解析/校验层（§30.5，2026-12-02）。

定位
----
第 2 步「写入契约」的服务端半边：把提炼模型的新格式输出解析成三个数组，并在
**落库之前**做结构校验。本模块不调 LLM、不写数据库、不做 TTL/降权（第 4 步）。

新格式（§30.5）::

    {
      "card_patches": [{"card": "health", "slot": "用药", "value": "…", "confidence": 0.9}],
      "stream": [{"scope": "user", "owner": null, "content": "…", "tags": ["goals"],
                  "type": "episodic"}],
      "nominations": [{"kind": "wiki", "title": "…", "gist": "…", "source_ref": "<chunk>"}]
    }

``stream[].type``（§30.12）是**可选**五值枚举 semantic / episodic / procedural /
state / convention，缺省/空 → episodic；归一化输出恒带 ``type`` 供落库层按类型
分档取 TTL。

纪律
----
- **整块拒绝**：任一条不合规 → ``CardContractError``（调用方重试），绝不静默丢弃。
- 校验面（§30.5）：卡存在、槽存在、单槽/整卡字数、枚举合法（scope / tags / kind）、
  必填字段与类型。
- 兼容现 v029：旧 ``main_event`` 单元数组不经过本层；即便调用，未知/旧字段也**不**
  在本层被拒（任务口径：旧 schema 字段暂不被拒，仅新格式校验）。
- 开关：``refine.card_contract.enabled``，默认关；``is_enabled`` / ``parse_if_enabled``
  是唯一入口，关 = 完全不解析新格式（现 v029 链路零变化）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from sgme.data.project_card_dao import PROJECT_ID_MAX_LEN, PROJECT_ID_RE
from sgme.data.db import (
    CARD_MAX_CHARS,
    CARD_SCHEMA,
    PROJECT_CARD_SCHEMA,
    PROJECT_SLOT_MAX_CHARS,
    SLOT_MAX_CHARS,
)

#: stream 条目的 scope 枚举（与 v029 单元级 scope 同值，但语义是流水条目归属）
VALID_SCOPES: tuple[str, ...] = ("user", "agent", "project", "none")

#: stream 条目的类型轴枚举（§30.12 五值，语义与 route_rules 的 2.1 type_axis 一致）：
#: semantic=身份/偏好/能力/事实｜episodic=一次经历｜procedural=可复用做法｜
#: state=一次性中间态｜convention=对 agent 行为的约束。
VALID_STREAM_TYPES: tuple[str, ...] = (
    "semantic", "episodic", "procedural", "state", "convention",
)

#: type 可省略：缺省/空串按「一次经历」处理（与波次 1 的流水口径兼容）
DEFAULT_STREAM_TYPE = "episodic"

#: 提名类型（§30.2 提名队列：技能库 / 知识库）
VALID_NOMINATION_KINDS: tuple[str, ...] = ("wiki", "skill")

#: 流水分条正文字数上限（与 v029 main_event 的 200 字口径对齐）
STREAM_MAX_CHARS = 200

#: 提名字段上限（标题 / 摘要）
NOMINATION_TITLE_MAX_CHARS = 60
NOMINATION_GIST_MAX_CHARS = 120

#: 契约三个数组的键名（缺一即整块拒绝：空输出也必须显式三个空数组）
CONTRACT_KEYS: tuple[str, ...] = ("card_patches", "stream", "nominations")

#: 项目卡补丁键名（v034 起，D-100 / T-516 C2）。**可选**：
#: v030/v031/v033 的输出没有这个键 —— 缺字段按空列表（宽松），一旦存在就逐条严格校验。
#: 为什么不强制：``card_contract.enabled`` 打开时若强制四数组，旧 prompt 的所有输出
#: 会被整块拒绝（整块拒绝语义见模块头）。
PROJECT_CONTRACT_KEY = "project_patches"

#: 项目卡 patch 的 reason 上限（比槽位值宽一点：要写清依据）
PROJECT_REASON_MAX_CHARS = 120

#: 项目卡槽位白名单与单条上限（**从 db 常量取，不抄第二份**——db.PROJECT_CARD_SCHEMA 是唯一真源）
PROJECT_SLOT_KEYS: tuple[str, ...] = tuple(PROJECT_CARD_SCHEMA["slots"])


def project_slot_max(slot_key: str) -> int:
    """项目卡某槽位的单条字数上限（stack 60，其余走全局 120）。"""
    overrides = PROJECT_CARD_SCHEMA.get("slot_max") or {}
    return int(overrides.get(slot_key) or PROJECT_SLOT_MAX_CHARS)


class CardContractError(ValueError):
    """契约不合规（整块拒绝，不部分接受）。

    ``errors`` 保留全部违规项，供调用方写日志 / 拼重试提示；``str(e)`` 是合并串。
    """

    def __init__(self, errors: Sequence[str]):
        self.errors = list(errors)
        super().__init__("卡片契约整块拒绝：" + "；".join(self.errors))


@dataclass
class CardContract:
    """解析并校验通过的四数组契约（值为归一化后的副本）。

    ``project_patches`` 是 v034 起的可选第四数组（D-100 / T-516 C2）；旧版本输出没有
    该键时恒为 ``[]``。
    """

    card_patches: list[dict[str, Any]] = field(default_factory=list)
    stream: list[dict[str, Any]] = field(default_factory=list)
    nominations: list[dict[str, Any]] = field(default_factory=list)
    project_patches: list[dict[str, Any]] = field(default_factory=list)

    def is_empty(self) -> bool:
        """四数组全空 = 「无新人信息」的高频空输出。"""
        return not (
            self.card_patches or self.stream or self.nominations or self.project_patches
        )


# ---------- 开关 ----------

def is_enabled(refine_cfg: Mapping[str, Any] | None) -> bool:
    """读 ``refine.card_contract.enabled``；缺段/非 bool 一律按关处理。

    默认关是刻意的：v030 是 candidate，提示词未切 active；关 = 现 v029 解析链
    字节不变。开启后调用方必须接 ``parse_card_contract`` 的整块重试语义。
    """
    section = (refine_cfg or {}).get("card_contract")
    if not isinstance(section, Mapping):
        return False
    return section.get("enabled") is True


def parse_if_enabled(
    text: str,
    *,
    refine_cfg: Mapping[str, Any] | None,
    dimensions: Sequence[Mapping[str, Any]] | None = None,
) -> CardContract | None:
    """开关关 → 返回 None（调用方走旧解析链）；开 → 严格解析/校验。"""
    if not is_enabled(refine_cfg):
        return None
    return parse_card_contract(text, dimensions=dimensions)


# ---------- 解析 ----------

def _extract_json_object(text: str) -> dict[str, Any]:
    """从模型输出提取 JSON 对象（容忍思考块 / 代码围栏 / 前后废话 / 尾逗号）。

    与 l2_extraction._extract_json_array 同款鲁棒性，但只接受**对象**：
    顶层数组是旧 v029 结构，不能混进卡片契约。
    """
    if not text or not text.strip():
        raise ValueError("空输出，无法解析 JSON 对象")
    cleaned = re.sub(r"<\s*think\s*>.*?<\s*/\s*think\s*>", "", text,
                     flags=re.DOTALL | re.IGNORECASE)
    fm = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.DOTALL)
    candidate = (fm.group(1) if fm else cleaned).strip()

    # 顶层数组 = 旧 v029 单元结构，不能把内层对象拆出来当契约（否则会「假通过」）。
    # 先整体解析；整段不是 JSON 时，再检查「首个 [ 到末个 ]」是否是完整数组
    # （容忍 JSON 前后有 [user] 这类非 JSON 废话，不误伤正文）。
    try:
        whole = json.loads(candidate)
    except json.JSONDecodeError:
        whole = None
    if isinstance(whole, dict):
        return whole
    if isinstance(whole, list):
        raise ValueError("顶层是 JSON 数组（旧 v029 结构），本层只接受 JSON 对象")

    attempts = [candidate]
    # 尾逗号（本地小模型高频）
    attempts.append(re.sub(r",(\s*[}\]])", r"\1", candidate))
    # 首个 { 到最后一个 }（容忍前后废话 / 尾随杂字符——2026-12-03 实测模型会在
    # 合法对象后多输出一个引号或一句废话，此切片是唯一可靠恢复路径，必须排在
    # 「数组误判」之前：对象内部的三空数组会命中 find("[") 造成假数组拒绝）。
    s, e = candidate.find("{"), candidate.rfind("}")
    if s != -1 and e > s:
        attempts.append(candidate[s:e + 1])

    for cand in attempts:
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data

    # 所有对象恢复路径都失败后，才判断是否为旧 v029 数组：只有**整体**以 [ 开头
    # 才判数组（对象内部的 [] 不算；否则合法对象+尾随废话会被误判成数组拒绝）。
    s_arr = candidate.lstrip().find("[")
    if s_arr == 0:
        try:
            maybe_arr, _end = json.JSONDecoder().raw_decode(candidate.lstrip())
        except json.JSONDecodeError:
            maybe_arr = None
        if isinstance(maybe_arr, list):
            raise ValueError("顶层是 JSON 数组（旧 v029 结构），本层只接受 JSON 对象")
    raise ValueError("无法从输出中提取 JSON 对象（顶层必须是 {...}，不是数组）")


def _dimension_ids(dimensions: Sequence[Mapping[str, Any]] | None) -> set[str]:
    """合法维度 id 集：优先调用方传入（提取链已有），否则读注册表 YAML。"""
    if dimensions is None:
        from sgme import config

        dimensions = config.load_dimensions()
    return {
        str(d.get("id"))
        for d in dimensions
        if isinstance(d, Mapping) and d.get("id")
    }


def parse_card_contract(
    text: str,
    *,
    dimensions: Sequence[Mapping[str, Any]] | None = None,
    schema: Mapping[str, Mapping[str, Any]] | None = None,
) -> CardContract:
    """解析 + 校验 v030 输出；不合规抛 :class:`CardContractError`（整块拒绝）。"""
    try:
        data = _extract_json_object(text)
    except (json.JSONDecodeError, ValueError) as e:
        raise CardContractError([f"JSON 解析失败: {e}"]) from e
    return validate_card_contract(data, dimensions=dimensions, schema=schema)


# ---------- 校验 ----------

def validate_card_contract(
    data: Any,
    *,
    dimensions: Sequence[Mapping[str, Any]] | None = None,
    schema: Mapping[str, Mapping[str, Any]] | None = None,
) -> CardContract:
    """校验已解析的对象；收集**全部**违规项后一次性拒绝（便于日志/重试提示）。"""
    schema = schema or CARD_SCHEMA
    if not isinstance(data, Mapping):
        raise CardContractError(
            [f"顶层必须是 JSON 对象，当前是 {type(data).__name__}"]
        )

    errors: list[str] = []
    for key in CONTRACT_KEYS:
        if key not in data:
            errors.append(f"缺字段 {key}（空输出也必须显式输出三个空数组）")
        elif not isinstance(data[key], list):
            errors.append(f"{key} 必须是数组，当前是 {type(data[key]).__name__}")
    if errors:
        raise CardContractError(errors)

    patches = _validate_card_patches(data["card_patches"], schema, errors)
    dim_ids = _dimension_ids(dimensions) if data["stream"] else set()
    stream = _validate_stream(data["stream"], dim_ids, errors)
    nominations = _validate_nominations(data["nominations"], errors)

    # 可选第四数组（v034，C2）：缺字段 = 空列表（兼容旧 prompt）；存在则逐条严格校验。
    project_patches: list[dict[str, Any]] = []
    raw_project = data.get(PROJECT_CONTRACT_KEY)
    if raw_project is not None:
        if not isinstance(raw_project, list):
            errors.append(
                f"{PROJECT_CONTRACT_KEY} 必须是数组，当前是 {type(raw_project).__name__}"
            )
        else:
            project_patches = _validate_project_patches(raw_project, errors)

    if errors:
        raise CardContractError(errors)
    return CardContract(
        card_patches=patches,
        stream=stream,
        nominations=nominations,
        project_patches=project_patches,
    )


def _validate_card_patches(
    items: list[Any],
    schema: Mapping[str, Mapping[str, Any]],
    errors: list[str],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    per_card_chars: dict[str, int] = {}
    allowed_cards = ", ".join(schema)

    for idx, item in enumerate(items):
        where = f"card_patches[{idx}]"
        if not isinstance(item, Mapping):
            errors.append(f"{where} 必须是对象")
            continue

        card = str(item.get("card") or "").strip()
        spec = schema.get(card)
        if spec is None:
            errors.append(f"{where}.card 未注册: {card!r}（允许: {allowed_cards}）")
            continue

        slot = str(item.get("slot") or "").strip()
        if slot not in (spec.get("slots") or []):
            errors.append(
                f"{where}.slot 未注册: {card}.{slot}（允许: {spec.get('slots')}）"
            )
            continue

        multi = slot in (spec.get("multi") or [])
        raw_value = item.get("value")
        if multi:
            if isinstance(raw_value, str):
                values = [raw_value.strip()] if raw_value.strip() else []
            elif isinstance(raw_value, (list, tuple)):
                values = [
                    str(v).strip() for v in raw_value if str(v).strip()
                ]
            else:
                errors.append(f"{where}.value 多值槽需要字符串或字符串数组")
                continue
            chars = sum(len(v) for v in values)
            value: Any = values
            if not values:
                errors.append(f"{where}.value 不能为空（清除槽位不走卡 patch）")
                continue
        else:
            if isinstance(raw_value, (list, tuple)):
                errors.append(f"{where}.value 单值槽不接受数组")
                continue
            if not isinstance(raw_value, str):
                errors.append(f"{where}.value 必须是字符串")
                continue
            value = raw_value.strip()
            chars = len(value)
            if not value:
                errors.append(f"{where}.value 不能为空（清除槽位不走卡 patch）")
                continue

        slot_limit = int((spec.get("slot_max") or {}).get(slot) or SLOT_MAX_CHARS)
        if chars > slot_limit:
            errors.append(
                f"{where} 超槽位上限: {card}.{slot} {chars}/{slot_limit} 字"
            )
            continue

        confidence = item.get("confidence")
        if confidence is not None:
            if (
                not isinstance(confidence, (int, float))
                or isinstance(confidence, bool)
                or not 0.0 <= float(confidence) <= 1.0
            ):
                errors.append(f"{where}.confidence 必须是 0~1 的数字")
                continue

        per_card_chars[card] = per_card_chars.get(card, 0) + chars
        out.append({
            "card": card,
            "slot": slot,
            "value": value,
            "confidence": confidence,
        })

    for card, total in per_card_chars.items():
        if total > CARD_MAX_CHARS:
            errors.append(
                f"card_patches 中 {card} 合计 {total}/{CARD_MAX_CHARS} 字，超单卡上限"
            )
    return out


def _validate_project_patches(items: list[Any], errors: list[str]) -> list[dict[str, Any]]:
    """校验 v034 的 ``project_patches``（D-100 / T-516 C2）。

    与 ``card_patches`` 的差别（都是刻意的）：
    - ``project_id`` 只校验**格式**（去空白 + 大写 + 字符集），**不查存在性** —— 存在性
      要连库，属运行时 DAO 的事（``project_card_dao._require_project``）。解析层不碰库。
    - ``value`` **只收字符串**（D-100 §11.2.2「C2 的 patch value 恒为字符串」）。数组/对象
      一律拒，不留给 DAO 去兜——否则会形成「解析过 → DAO 拒 → 计数 blocked_card_invalid」
      的死路径，且两条校验口径会漂移。
    - 同一 ``(project_id, slot_key)`` 在**同一输出内**最多一条：模型自我矛盾的重复条目
      （「已完成」+「进行中」）在这里就拒，比落库后由 append 叠两条更好排查。跨次提炼
      的重复不受此限（append 幂等去重 + 演进语义照旧）。

    超出 ``max_items`` 不在这里拒：条数上限由 DAO 的滚动淘汰承担（C0 定稿口径）。
    """
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    allowed_slots = ", ".join(PROJECT_SLOT_KEYS)

    for idx, item in enumerate(items):
        where = f"{PROJECT_CONTRACT_KEY}[{idx}]"
        if not isinstance(item, Mapping):
            errors.append(f"{where} 必须是对象")
            continue

        raw_pid = item.get("project_id")
        if not isinstance(raw_pid, str) or not raw_pid.strip():
            errors.append(f"{where}.project_id 必填（字符串，纯英文）")
            continue
        project_id = raw_pid.strip().upper()
        if len(project_id) > PROJECT_ID_MAX_LEN or not PROJECT_ID_RE.match(project_id):
            errors.append(
                f"{where}.project_id 非法: {raw_pid!r}"
                f"（仅英文字母/数字/下划线/连字符，最长 {PROJECT_ID_MAX_LEN}）"
            )
            continue

        slot_key = str(item.get("slot_key") or "").strip()
        if slot_key not in PROJECT_SLOT_KEYS:
            errors.append(
                f"{where}.slot_key 未注册: {slot_key!r}（允许: {allowed_slots}）"
            )
            continue

        raw_value = item.get("value")
        if not isinstance(raw_value, str):
            errors.append(
                f"{where}.value 必须是字符串（数组/对象不允许）: "
                f"{type(raw_value).__name__}"
            )
            continue
        value = raw_value.strip()
        if not value:
            errors.append(f"{where}.value 不能为空（清除槽位不走 patch）")
            continue
        limit = project_slot_max(slot_key)
        if len(value) > limit:
            errors.append(
                f"{where} 超槽位上限: {slot_key} {len(value)}/{limit} 字"
            )
            continue

        reason = item.get("reason")
        if reason is not None:
            if not isinstance(reason, str):
                errors.append(f"{where}.reason 必须是字符串")
                continue
            reason = reason.strip() or None
            if reason is not None and len(reason) > PROJECT_REASON_MAX_CHARS:
                errors.append(
                    f"{where}.reason 超上限（{len(reason)}/{PROJECT_REASON_MAX_CHARS} 字）"
                )
                continue

        key = (project_id, slot_key)
        if key in seen:
            errors.append(
                f"{where} 同项目同槽重复: {project_id}.{slot_key}"
                "（同一输出内每项目每槽最多一条，取最新一条）"
            )
            continue
        seen.add(key)

        out.append({
            "project_id": project_id,
            "slot_key": slot_key,
            "value": value,
            "reason": reason,
        })
    return out


def _validate_stream(
    items: list[Any],
    dimension_ids: set[str],
    errors: list[str],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        where = f"stream[{idx}]"
        if not isinstance(item, Mapping):
            errors.append(f"{where} 必须是对象")
            continue

        scope = str(item.get("scope") or "").strip()
        if scope not in VALID_SCOPES:
            errors.append(
                f"{where}.scope 非法: {scope!r}（允许: {list(VALID_SCOPES)}）"
            )
            continue

        owner = item.get("owner")
        if owner is not None and not isinstance(owner, str):
            errors.append(f"{where}.owner 必须是字符串或 null")
            continue
        owner_norm = (owner or "").strip() or None
        if scope == "agent" and not owner_norm:
            errors.append(f"{where}.owner scope=agent 时必须给角色 id")
            continue
        if scope != "agent" and owner_norm:
            errors.append(f"{where}.owner 仅 scope=agent 允许非空")
            continue

        # type（§30.12）：可选，五值枚举，缺省/空 → episodic；非法值整块拒绝。
        raw_type = item.get("type")
        if raw_type is None:
            stream_type = DEFAULT_STREAM_TYPE
        elif isinstance(raw_type, str):
            stream_type = raw_type.strip().lower() or DEFAULT_STREAM_TYPE
        else:
            # 非字符串不能被 `or ""` 吞成缺省（[]/0/False 都是脏结构）
            errors.append(f"{where}.type 必须是字符串或省略")
            continue
        if stream_type not in VALID_STREAM_TYPES:
            errors.append(
                f"{where}.type 非法: {raw_type!r}（允许: {list(VALID_STREAM_TYPES)}）"
            )
            continue

        content = item.get("content")
        if not isinstance(content, str) or not content.strip():
            errors.append(f"{where}.content 必须是非空字符串")
            continue
        content = content.strip()
        if len(content) > STREAM_MAX_CHARS:
            errors.append(
                f"{where}.content 超上限: {len(content)}/{STREAM_MAX_CHARS} 字"
            )
            continue

        tags = item.get("tags")
        if tags is None:
            tags = []
        if not isinstance(tags, list):
            errors.append(f"{where}.tags 必须是数组")
            continue
        tag_list: list[str] = []
        bad_tags: list[str] = []
        for tag in tags:
            tag_s = str(tag).strip()
            if not tag_s:
                continue
            if tag_s not in dimension_ids:
                bad_tags.append(tag_s)
            tag_list.append(tag_s)
        if bad_tags:
            errors.append(
                f"{where}.tags 含未注册维度: {bad_tags}"
            )
            continue

        out.append({
            "scope": scope,
            "owner": owner_norm,
            "content": content,
            "tags": tag_list,
            "type": stream_type,
        })
    return out


def _validate_nominations(items: list[Any], errors: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        where = f"nominations[{idx}]"
        if not isinstance(item, Mapping):
            errors.append(f"{where} 必须是对象")
            continue

        kind = str(item.get("kind") or "").strip()
        if kind not in VALID_NOMINATION_KINDS:
            errors.append(
                f"{where}.kind 非法: {kind!r}（允许: {list(VALID_NOMINATION_KINDS)}）"
            )
            continue

        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            errors.append(f"{where}.title 必须是非空字符串")
            continue
        title = title.strip()
        if len(title) > NOMINATION_TITLE_MAX_CHARS:
            errors.append(
                f"{where}.title 超上限: {len(title)}/{NOMINATION_TITLE_MAX_CHARS} 字"
            )
            continue

        gist = item.get("gist")
        if not isinstance(gist, str) or not gist.strip():
            errors.append(f"{where}.gist 必须是非空字符串")
            continue
        gist = gist.strip()
        if len(gist) > NOMINATION_GIST_MAX_CHARS:
            errors.append(
                f"{where}.gist 超上限: {len(gist)}/{NOMINATION_GIST_MAX_CHARS} 字"
            )
            continue

        source_ref = item.get("source_ref")
        if not isinstance(source_ref, str) or not source_ref.strip():
            errors.append(f"{where}.source_ref 必须是非空字符串")
            continue

        out.append({
            "kind": kind,
            "title": title,
            "gist": gist,
            "source_ref": source_ref.strip(),
        })
    return out


__all__ = [
    "CardContract",
    "CardContractError",
    "CONTRACT_KEYS",
    "DEFAULT_STREAM_TYPE",
    "NOMINATION_GIST_MAX_CHARS",
    "NOMINATION_TITLE_MAX_CHARS",
    "STREAM_MAX_CHARS",
    "VALID_NOMINATION_KINDS",
    "VALID_SCOPES",
    "VALID_STREAM_TYPES",
    "is_enabled",
    "parse_card_contract",
    "parse_if_enabled",
    "validate_card_contract",
]
