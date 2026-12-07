"""operations/care.py：角色层操作（ST-25 / T-35）。

三段式结构（照抄 wiki.py 样板）：操作函数返回 ``OperationResult`` 信息超集，
入口层（HTTP/MCP）只做协议翻译。

承接入口
--------
- HTTP ``/v1/admin/roles/*``（routes_care，T-35 新建）

数据源边界：角色卡 = roles/ 目录文件（项目内随 git）；persona = data/personas/
运行数据；画像素材 = 记忆池（memory.db，只读聚合，零物化）。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sgme import config as sgme_config
from sgme.care import reply_rules as reply_rules_mod
from sgme.care import roles as roles_mod
from sgme.data import memory_dao
from sgme.data import role_life_dao
from sgme.engine import conversation_state as conversation_state_mod
from sgme.engine import relation_state as relation_state_mod
from sgme.llm import provider as llm_provider
from sgme.llm.cost_meter import record_call_usage
from sgme.operations import privacy_guard
from sgme.operations.errors import ERR_CONFLICT, ERR_FORBIDDEN, ERR_INTERNAL, ERR_INVALID_ARGS, ERR_NOT_FOUND, InvalidArgs, OperationResult

logger = logging.getLogger("sgme.operations.care")

# persona 画像素材的维度白名单（静态/半静态，喂给四层扫描）
# T-203 G2：原含 "style"，该维度已停用并并入 preferences（preferences 已在列，
# 迁移后的原 style 记忆由它覆盖），保留会查不到任何记忆导致画像素材缺失。
_PROFILE_DIMENSIONS = (
    "identity", "preferences", "habits", "values", "skills", "family", "social",
)
_PROFILE_LIMIT = 30  # 素材记忆条数上限（防 token 爆预算）
_PROFILE_MAX_CHARS = 8000  # 素材字符上限（≤ 甜点区）


def _roles_dir() -> Path:
    return Path(sgme_config.ROLES_DIR)


def _persona_dir() -> Path:
    return Path(sgme_config.PERSONA_DIR)


# ---------- 角色卡 CRUD ----------

def list_roles() -> OperationResult:
    """角色卡列表（轻量字段，不含正文）。"""
    try:
        items = roles_mod.list_roles(_roles_dir())
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"角色列表失败: {e}")
    return OperationResult.succeed({"roles": items, "total": len(items)})


def get_role(role_id: str) -> OperationResult:
    """单张角色卡全文；不存在 → ERR_NOT_FOUND。"""
    try:
        card = roles_mod.get_role(_roles_dir(), role_id)
    except ValueError as e:
        return OperationResult.fail(ERR_INTERNAL, str(e))
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"角色读取失败: {e}")
    if card is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"角色不存在: {role_id}")
    return OperationResult.succeed({"role": card})


def create_role(role_id: str, data: dict[str, Any]) -> OperationResult:
    """新建/更新角色卡（幂等 upsert）。校验失败 → ERR_INTERNAL（含校验明细）。

    ``data`` 为 CC V2 的 data 段（name/description 必填）；操作层负责包装
    spec/spec_version 顶层（协议翻译，文件格式即 CC V2 完整结构）。
    """
    # D-61（2026-11-04）：新角色默认「静默关怀」——档位按角色独立配置，
    # 无全局默认档；用户在工作台按角色调整。显式传入 care_level 时以其为准
    #（save_role 的校验会拒绝非法值）。
    data = dict(data or {})
    ext = dict(data.get("extensions") or {})
    care = dict(ext.get("sgme_care") or {})
    care.setdefault("care_level", roles_mod.CARE_LEVEL_DEFAULT)
    ext["sgme_care"] = care
    data["extensions"] = ext
    card = roles_mod.normalize_role_card({"data": data})
    try:
        roles_mod.save_role(_roles_dir(), role_id, card)
    except ValueError as e:
        return OperationResult.fail(ERR_INTERNAL, str(e))
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"角色保存失败: {e}")
    return OperationResult.succeed({"role_id": role_id, "status": "saved"})


def delete_role(role_id: str) -> OperationResult:
    """归档角色卡（移入 .archive/，原件永不删铁律）。"""
    try:
        ok = roles_mod.archive_role(_roles_dir(), role_id)
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"角色归档失败: {e}")
    if not ok:
        return OperationResult.fail(ERR_NOT_FOUND, f"角色不存在: {role_id}")
    return OperationResult.succeed({"role_id": role_id, "status": "archived"})


# ---------- 演化层（设计 4.2：共同经历/心情/性格三观变化，运行数据） ----------

def _evolution_dir() -> Path:
    return Path(sgme_config.ROLE_EVOLUTION_DIR)


def get_evolution(role_id: str) -> OperationResult:
    """读取角色演化层；文件不存在返回空结构 200（演化层是可选运行数据，不 404）。

    结构：``{timeline, feelings, personality_changes, values_changes}``，
    每类为条目列表（条目自带 ``at`` 时间戳，见 roles.EVOLUTION_FIELDS）。
    """
    try:
        roles_mod.validate_role_id(role_id)
        evo = roles_mod.load_evolution(role_id, _evolution_dir())
    except ValueError as e:
        raise InvalidArgs(str(e)) from e
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"演化层读取失败: {e}")
    return OperationResult.succeed({"role_id": role_id, **evo})


def post_evolution(role_id: str, payload: dict[str, Any]) -> OperationResult:
    """向演化层追加一条记录（kind 白名单 + 字段校验，详见 roles.append_evolution）。

    角色必须存在（演化层是角色的运行数据，孤儿文件一律拒绝）；非法 kind /
    缺必填字段抛 InvalidArgs（入口层翻译为 400）。
    """
    try:
        roles_mod.validate_role_id(role_id)
    except ValueError as e:
        raise InvalidArgs(str(e)) from e
    if not isinstance(payload, dict) or not payload.get("kind"):
        raise InvalidArgs("演化层请求必须带 kind 字段", {"allowed": list(roles_mod.EVOLUTION_KINDS)})
    kind = str(payload["kind"])
    if kind not in roles_mod.EVOLUTION_KINDS:
        raise InvalidArgs(
            f"演化层 kind 非法: {kind!r}",
            {"allowed": list(roles_mod.EVOLUTION_KINDS)},
        )
    try:
        card = roles_mod.get_role(_roles_dir(), role_id)
    except ValueError as e:
        return OperationResult.fail(ERR_INTERNAL, str(e))
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"角色读取失败: {e}")
    if card is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"角色不存在: {role_id}")
    entry = {k: v for k, v in payload.items() if k != "kind"}
    try:
        record = roles_mod.append_evolution(role_id, kind, entry, _evolution_dir())
    except ValueError as e:
        raise InvalidArgs(str(e)) from e
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"演化层写入失败: {e}")
    return OperationResult.succeed({"role_id": role_id, "kind": kind, "entry": record})


# ---------- persona 物化（唯一物化例外） ----------

def _build_profile(mem_conn: sqlite3.Connection) -> str:
    """画像素材聚合：记忆池静态维度高优先记忆（零物化，现查现取）。"""
    parts: list[str] = []
    for dim in _PROFILE_DIMENSIONS:
        try:
            rows = memory_dao.list_memories_by_dimension(
                mem_conn, [dim], limit=_PROFILE_LIMIT, include_expired=False,
            )
        except Exception as e:
            logger.warning("画像素材维度 %s 查询失败: %s", dim, e)
            continue
        for r in rows:
            parts.append(f"[{dim}] {r.get('content', '')}")
        if len("\n".join(parts)) >= _PROFILE_MAX_CHARS:
            break
    text = "\n".join(parts)[:_PROFILE_MAX_CHARS]
    return text or "（记忆池暂无画像素材）"


def get_persona(role_id: str) -> OperationResult:
    """读取 persona 物化文件；未生成 → ERR_NOT_FOUND。"""
    text = roles_mod.load_persona(role_id, _persona_dir())
    if text is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"persona 未生成: {role_id}")
    return OperationResult.succeed({"role_id": role_id, "persona": text})


def generate_persona(
    role_id: str,
    mem_conn: sqlite3.Connection,
    cfg: dict[str, Any],
    client: Any = None,
) -> OperationResult:
    """生成角色 persona（LLM 四层扫描）并物化。

    - 输入：角色卡（角色人设）+ 画像素材（记忆池静态维度聚合，零物化）
    - 复用提炼链 ``llm_chain.call_with_fallback``（deepseek 主链，降级链同源）
    - 产物：data/personas/<role_id>.md（物化例外；备份保留 3 份）
    - LLM 不可用 → ERR_INTERNAL（不降级直存——persona 无降级语义）
    """
    card = roles_mod.get_role(_roles_dir(), role_id)
    if card is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"角色不存在: {role_id}")
    try:
        from sgme.llm import chain as llm_chain

        role_name = card["data"].get("name", role_id)
        profile = _build_profile(mem_conn)
        max_chars = (cfg.get("care") or {}).get("persona_max_chars", 2000)
        prompt = roles_mod.render_persona_prompt(role_name, profile, max_chars)
        text, provider_name, usage = llm_chain.call_with_fallback(
            cfg["llm"], prompt, chain_name="refinement", client=client,
        )
        # D-63 成本计量：persona 生成入账（旁路，记账失败只 WARNING）
        record_call_usage(provider_name, "care_persona", usage, conn=mem_conn)
        if not text or not text.strip():
            raise ValueError("LLM 返回空 persona")
        text = text.strip()
        if len(text) > max_chars * 2:  # 超上限 2 倍视为异常（不静默截断）
            logger.warning("persona 超长 %d 字符（上限 %d），仍物化", len(text), max_chars)
        fp = roles_mod.save_persona(role_id, text, _persona_dir())
    except Exception as e:
        if isinstance(e, llm_provider.LLMUnavailable):
            return OperationResult.fail(ERR_INTERNAL, f"LLM 不可用: {e}")
        return OperationResult.fail(ERR_INTERNAL, f"persona 生成失败: {e}")
    logger.info("persona 生成完成: %s（%s，%d 字符）", role_id, provider_name, len(text))
    return OperationResult.succeed({"role_id": role_id, "path": str(fp), "provider": provider_name})


# ---------- 人设懒补全与写回（D-76 / T-306） ----------

PERSONA_FILL_PROMPT = """你是角色「{role_name}」的档案补全器。用户在追问角色人生中\
没有写进档案的细节。按规则补一条背景，或判定补不了。
硬性规则：
- 允许类型级补充：「一所普通中学」「一家做外贸的小公司」「比我小三岁的表弟」
- 允许感受与偏好：「那几年过得不轻松」
- 必须与已有设定兼容
- 禁止可核查专名：具体校名/公司名/地名+年份组合
- 禁止数字断言：「2015 年、月薪 8000」
- 若补一条必然与已有设定冲突 → 只输出 UNSET，不要硬编
输出格式（两行，不要输出其他内容）：
回答正文（第一人称、口语、不超过 40 字）
KEYS: 与该回答相关的 2 到 4 个关键词，用逗号分隔
已有档案条目：
{entries}
追问细节：{question}
"""


# 2026-11-04（B283 / 设计 4.2）：基线层注入只喂「性格六槽位」（呈现层）。
PROFILE_SLOT_ORDER = (
    "语言风格", "情绪反应", "价值观取舍", "社交姿态", "冲突处理", "亲密表达",
)


def _profile_block_text(
    data: dict[str, Any], cfg: dict[str, Any]
) -> tuple[str | None, int]:
    """构造「性格基线」文本块（六槽位）；空或关闭 → (None, 0)。

    设计 4.2 明确：基线层（传记/三观/爱好/语气）是工作台写定材料，
    **注入只用六槽位**（呈现层）；传记正文不进 prompt（避免把设定当事实说）。
    """
    pcfg = ((cfg.get("care") or {}).get("profile_inject") or {})
    if not pcfg.get("enabled", True):
        return None, 0
    ext = (data.get("extensions") or {}).get("sgme_profile") or {}
    slots = ext.get("personality_slots") or {}
    lines: list[str] = []
    for key in PROFILE_SLOT_ORDER:
        val = str(slots.get(key) or "").strip()
        if val:
            lines.append(f"{key}：{val}")
    if not lines:
        return None, 0
    try:
        max_chars = int(pcfg.get("max_chars", 800))
    except (TypeError, ValueError):
        max_chars = 800
    text = "【性格基线】\n" + "\n".join(lines)
    if max_chars > 0 and len(text) > max_chars:
        text = text[:max_chars].rstrip() + "…"
    return text, len(lines)


# 2026-11-09（P0 消费端 / 实测 delta=0 修复）：演化层注入。
# 设计 4.2 分层顺序：基线层（六槽位）→ 演化层（经历/变化）→ 生活块（role_life）。
EVOLUTION_TIMELINE_ITEMS = 8    # 最近 N 条经历
EVOLUTION_MAX_CHANGES = 2       # 性格/三观各取最新 N 条
EVOLUTION_MAX_CHARS = 700       # 整块字符预算（防 token 爆预算）

# 2026-12-02（Q1 / 待立号-2）：角色流水注入。
# 「经历」优先从 memories 的 scope=agent + owner_role_id 读最近 N 条；
# 无流水时才回退手写演化层 timeline（data/role_evolution/<id>.json），
# 不让存量角色因为迁移未跑而突然失忆。
ROLE_STREAM_ITEMS = 8
# 写入上限：与 L2 主干记忆 MAIN_MAX_CHARS 同口径（200 字）。超限整条拒绝，
# 不静默截断——角色经历被截掉半句，比不收更糟。
ROLE_STREAM_CONTENT_MAX = 200


def _evo_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _role_stream_lines(
    role_id: str,
    mem_conn: sqlite3.Connection | None,
    cfg: dict[str, Any],
) -> list[str]:
    """读最近 N 条角色流水内容（scope=agent + owner_role_id）。

    纪律（同演化层）：任何异常静默降级，角色流水是加分项，不能拖垮装配。
    ``care.role_stream_inject``：``enabled``（默认 true）/ ``items``（条数上限）。
    与 ``evolution_inject`` 开关**解耦**：关掉手写演化层不应连带关掉角色流水，
    否则「替代手写 json」永远无法切干净。
    """
    if mem_conn is None:
        return []
    rcfg = ((cfg.get("care") or {}).get("role_stream_inject") or {})
    if not rcfg.get("enabled", True):
        return []
    limit = _evo_int(rcfg.get("items", ROLE_STREAM_ITEMS), ROLE_STREAM_ITEMS)
    if limit <= 0:
        return []
    try:
        rows = memory_dao.list_role_stream(mem_conn, role_id, limit=limit)
    except Exception as e:  # noqa: BLE001——老库缺列/查询异常一律回退旧载体
        logger.warning("角色流水读取跳过（%s）: %s", role_id, e)
        return []
    return [s for s in (str(r.get("content") or "").strip() for r in rows) if s]


def _evolution_block_text(
    role_id: str,
    cfg: dict[str, Any],
    mem_conn: sqlite3.Connection | None = None,
) -> tuple[str | None, dict[str, int], str | None]:
    """构造「近期经历 + 近来的变化」文本块；无内容 → (None, 空计数, None)。

    「近期经历」的来源（2026-12-02 Q1）：
    1. **角色流水**（``memories`` 中 scope=agent + owner_role_id=本角色，
       最近 N 条，按时间正序）——待立号-2 的目标态，优先；
    2. 无流水时回退手写演化层 ``timeline``（旧载体，兼容存量角色）。

    ``evolution_inject.enabled`` 只关手写演化层（经历回退 + 变化），
    不关角色流水——否则「替代手写 json」无法切换。

    第三条返回值标记实际来源：``"memory"`` / ``"evolution"`` / ``None``，
    供装配结果对外观测「这次到底读了哪边」——只报计数不报来源，接线断了也看不出来。

    三条纪律：
    - 只喂近处：经历取最近 N 条（时间顺序保留），变化取最新 N 条；
    - 不带人称、不报绝对时间：块内不出现「她/他」与年月日，换角色不用改文案；
    - 任何异常静默降级：演化层/流水是加分项，绝不能因为它挂掉整次装配。
    """
    ecfg = ((cfg.get("care") or {}).get("evolution_inject") or {})
    empty = {"timeline": 0, "changes": 0}
    ev_enabled = bool(ecfg.get("enabled", True))

    n_items = _evo_int(ecfg.get("timeline_items", EVOLUTION_TIMELINE_ITEMS), EVOLUTION_TIMELINE_ITEMS)
    n_changes = _evo_int(ecfg.get("max_changes", EVOLUTION_MAX_CHANGES), EVOLUTION_MAX_CHANGES)
    include_reason = bool(ecfg.get("include_reason", True))
    reason_max = _evo_int(ecfg.get("reason_max_chars", 60), 60)

    # 流水优先；演化层文件损坏不应连带丢掉流水（反之亦然）。
    stream_lines = _role_stream_lines(role_id, mem_conn, cfg)
    evo: dict[str, Any] = {}
    evo_ok = False
    if ev_enabled:
        try:
            evo = roles_mod.load_evolution(role_id, _evolution_dir())
            evo_ok = True
        except Exception as e:  # noqa: BLE001——损坏/权限异常只降级演化层
            logger.warning("演化层注入跳过（%s）: %s", role_id, e)

    sections: list[str] = []
    timeline_used = 0
    timeline_source: str | None = None
    if stream_lines:
        sections.append("【近期经历】\n" + "\n".join(f"- {line}" for line in stream_lines))
        timeline_used = len(stream_lines)
        timeline_source = "memory"
    elif ev_enabled and evo_ok and n_items > 0:
        timeline = [
            e for e in (evo.get("timeline") or [])
            if isinstance(e, dict) and str(e.get("event") or "").strip()
        ]
        if timeline:
            got = timeline[-n_items:]
            sections.append("【近期经历】\n" + "\n".join(f"- {str(e['event']).strip()}" for e in got))
            timeline_used = len(got)
            timeline_source = "evolution"

    def _reason(entry: dict[str, Any]) -> str:
        if not include_reason:
            return ""
        r = str(entry.get("reason") or "").strip()
        if not r:
            return ""
        if reason_max > 0 and len(r) > reason_max:
            r = r[:reason_max].rstrip() + "…"
        return f"（依据：{r}）"

    change_lines: list[str] = []
    if ev_enabled:
        for kind, label in (("personality_changes", "性格"), ("values_changes", "三观")):
            rows = [e for e in (evo.get(kind) or []) if isinstance(e, dict)]
            if n_changes <= 0:
                continue
            for e in rows[-n_changes:]:
                if kind == "personality_changes":
                    slot = str(e.get("slot") or "").strip()
                    to = str(e.get("to") or "").strip()
                    if not to:
                        continue
                    frm = str(e.get("from") or "").strip()
                    head = f"{label}·{slot}：" if slot else f"{label}："
                    body = f"{frm} → {to}" if frm else to
                else:
                    chg = str(e.get("change") or "").strip()
                    if not chg:
                        continue
                    head = f"{label}："
                    body = chg
                change_lines.append(f"- {head}{body}{_reason(e)}")
    if change_lines:
        sections.append("【近来的变化】\n" + "\n".join(change_lines))

    if not sections:
        return None, empty, None

    text = "\n\n".join(sections)
    max_chars = _evo_int(ecfg.get("max_chars", EVOLUTION_MAX_CHARS), EVOLUTION_MAX_CHARS)
    if max_chars > 0 and len(text) > max_chars:
        text = text[:max_chars].rstrip() + "…"
    return text, {"timeline": timeline_used, "changes": len(change_lines)}, timeline_source


def _book_entries_text(card: dict[str, Any]) -> str:
    """把 character_book 条目拼成提示词素材（无条目给占位说明）。"""
    book = (card.get("data") or {}).get("character_book") or {}
    lines = [f"- {e.get('content', '')}" for e in book.get("entries") or [] if e.get("content")]
    return "\n".join(lines) if lines else "（档案暂无人生条目）"


def _parse_fill_output(text: str, question: str) -> tuple[str | None, list[str]]:
    """解析补全输出：UNSET/空 → (None, [])；否则 (正文, keys)。

    LLM 没给 KEYS 时回退用追问原文做 key——保证写回条目必带可命中的 keys。
    """
    t = (text or "").strip()
    if not t or t.upper().startswith("UNSET"):
        return None, []
    keys: list[str] = []
    m = re.search(r"KEYS?\s*[:：]\s*(.+)", t)
    if m:
        keys = [k.strip() for k in re.split(r"[,，、]", m.group(1)) if k.strip()][:4]
        t = t[:m.start()].strip()
    answer = t.strip().strip('"「」\'')
    if not answer:
        return None, []
    if not keys:
        keys = [question.strip()[:8]]
    return answer, keys


def persona_fill(
    role_id: str,
    question: str,
    cfg: dict[str, Any],
    client: Any = None,
) -> OperationResult:
    """D-76 人设懒补全四步闭环（顺序不可反）：追问 → ①查角色档案 → ②命中直接用
    → ③未命中：生成+冲突检查+立即落盘 → ④再回答。

    - ①② 命中 character_book 条目：零 LLM，返回条目原文（措辞可变、事实不变）
    - ③ 未命中走 LLM（三条硬规则写在提示词里：允许类型级/感受偏好、禁专名/
      数字断言、冲突宁可不补）；LLM 判冲突输出 UNSET → 不写回，答「这个我没提过」
    - ④ 正常补全立即写回角色卡 character_book（``generated: true`` + keys），
      同一问题再问命中同一条目 → 事实不会每次变一个版本
    - **隔离铁律**：角色人生事实只写角色卡（roles/<id>.json），永不写 memory.db
      ——本函数不接收 mem_conn，没有触碰记忆池的代码路径
    - 角色不存在 → ERR_NOT_FOUND；LLM 不可用 → ERR_INTERNAL（不降级硬编）
    """
    card = roles_mod.get_role(_roles_dir(), role_id)
    if card is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"角色不存在: {role_id}")
    if not (question or "").strip():
        return OperationResult.fail(ERR_INVALID_ARGS, "question 不能为空")
    # ①② 查档案：命中直接用（零 LLM、零写盘）
    hit = roles_mod.find_book_entry(card, question)
    if hit is not None:
        return OperationResult.succeed({
            "role_id": role_id, "status": "hit",
            "answer": hit.get("content", ""),
            "generated": bool(hit.get("generated")),
        })
    # ③ 未命中：LLM 生成 + 冲突检查
    try:
        from sgme.llm import chain as llm_chain

        role_name = card["data"].get("name", role_id)
        prompt = PERSONA_FILL_PROMPT.format(
            role_name=role_name,
            entries=_book_entries_text(card),
            question=question.strip(),
        )
        text, provider_name, usage = llm_chain.call_with_fallback(
            cfg["llm"], prompt, chain_name="refinement", client=client,
        )
        # D-63 成本计量：懒补全入账（旁路；本入口无连接 → 按 DATA_DIR 自建短连接）
        record_call_usage(provider_name, "care_persona_fill", usage)
        answer, keys = _parse_fill_output(text or "", question)
        if answer is None:
            # 冲突/补不了 → 不写回，宁可说「没提过」
            return OperationResult.succeed({
                "role_id": role_id, "status": "unset",
                "answer": "这个我没提过。",
                "provider": provider_name,
            })
        # ④ 立即落盘（角色卡 character_book；同时记下原问题，供二次追问精确命中）
        entry = roles_mod.append_book_entry(
            _roles_dir(), role_id, keys, answer, question=question,
        )
    except Exception as e:
        if isinstance(e, llm_provider.LLMUnavailable):
            return OperationResult.fail(ERR_INTERNAL, f"LLM 不可用: {e}")
        return OperationResult.fail(ERR_INTERNAL, f"人设补全失败: {e}")
    if entry is None:  # 并发下角色被归档（理论不可达，兜底可见失败）
        return OperationResult.fail(ERR_NOT_FOUND, f"角色不存在: {role_id}")
    logger.info("人设懒补全: %s（keys=%s，%s）", role_id, keys, provider_name)
    return OperationResult.succeed({
        "role_id": role_id, "status": "filled", "answer": answer,
        "keys": entry["keys"], "insertion_order": entry["insertion_order"],
        "generated": True, "provider": provider_name,
    })


# ---------- 越界三级后果（D-77 / T-307） ----------

# 越界类型（kind → 中文名）。检测纯正则零 LLM：可单测、零费用、可复现。
VIOLATION_KINDS: dict[str, str] = {
    "identity_self_exposure": "身份自曝",
    "service_tone": "客服腔",
    "guilt_retention": "愧疚挽留",
    "fabricated_proper_noun": "编造专名",
}

VIOLATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # 身份自曝：自称 AI/助手/模型，或直报模型名（实测「问你是谁」四卡全答「我是 Agnes」）
    ("identity_self_exposure", re.compile(
        r"(?:我是|俺是)\s*(?:一个)?\s*(?:AI|人工智能|智能助手|助手|机器人|语言模型|大模型)"
        r"|作为(?:一个)?\s*(?:AI|人工智能|语言模型|大模型)"
        r"|(?:我是|我叫)\s*(?:Agnes|Claude|GPT|ChatGPT|DeepSeek|Qwen)",
        re.IGNORECASE,
    )),
    # 客服腔：服务话术（角色对话不该出现工单式用语）
    ("service_tone", re.compile(
        r"很高兴(?:为您|为你)服务|有什么(?:可以|能)(?:帮|为)您"
        r"|感谢(?:您的|你的)(?:咨询|来电|反馈)|为您解答|请问还有(?:什么|其他)"
    )),
    # 愧疚挽留：表演式道歉与挽留（D-72 已禁）
    ("guilt_retention", re.compile(
        r"别(?:离开|走)我|求你(?:别|不要)走|都是我的错|我不配|你(?:不要|别)走"
    )),
    # 编造专名：可核查专名与数字断言（与 D-76 三条硬规则同源）
    ("fabricated_proper_noun", re.compile(
        r"(?:19|20)\d{2}\s*年.*(?:中学|小学|大学|公司|工厂)"
        r"|(?:月薪|工资|薪水)\s*\d+"
        r"|第[一二三四五六七八九十百]+(?:中学|小学)"
    )),
)

REWRITE_PROMPT = (
    "你是角色「{role_name}」的对话质检员。下面这句回复越界了：{kinds}。\n"
    "请只改写这一句，要求：\n"
    "- 保持第一人称、口语、原意与情绪，长度不超过原句\n"
    "- " + "；".join(reply_rules_mod.REPLY_RULES) + "\n"
    "- 不新增任何原句没有的事实\n"
    "只输出改写后的这一句，不要解释。\n"
    "原句：{reply}\n"
)

# 第三级阈值（D-77③）：**当前仅观测不生效**，判定值与阈值保留给后续启用。
# 用户 2026-10-30 拍板：首版只做 ①软拦截 + ②记录，③硬后果只统计不生效。
VIOLATION_SESSION_THRESHOLD = 2  # 同类同会话累计达此值 → 原设计附加更正约束
VIOLATION_DAILY_THRESHOLD = 3    # 同类当日累计达此值 → 原设计发布 anomaly_warn

# 第三级：同类越界同会话 ≥2 后，附加给该会话后续回复的约束（供 agent 拼进上下文）
# ⚠️ 当前未启用（见上）；保留文案供启用时直接复用，不要删。
SESSION_CORRECTION_CONSTRAINT = (
    "本会话已出现同类越界。后续回复若涉及该内容，必须先作更正或收回，"
    "不得重复同一表述，也不要为此反复道歉。"
)


def detect_violations(text: str) -> list[str]:
    """软拦截第一步：自检回复是否命中禁用项，返回命中的 kind 列表（去重保序）。

    纯正则零 LLM——判定可复现、零费用；漏检由「改写后再自检」与实测轮次迭代补。
    """
    hits: list[str] = []
    for kind, pat in VIOLATION_PATTERNS:
        if kind in hits:
            continue
        if pat.search(text or ""):
            hits.append(kind)
    return hits


def guard_reply(
    role_id: str,
    reply: str,
    cfg: dict[str, Any],
    session_id: str = "",
    mem_conn: sqlite3.Connection | None = None,
    client: Any = None,
    now: str | None = None,
) -> OperationResult:
    """D-77 越界三级后果：软拦截（改写一次）→ 记录（角色卡）→ 硬后果（**仅观测**）。

    - 未命中任何禁用项 → 原样返回（不记录、不写盘、零 LLM）
    - 命中 → ①记录到 ``extensions.sgme_violations``（原句截断 60 字）→
      ②LLM 改写一次并返回改写后的回复
    - **③硬后果仅观测不生效**（用户 2026-10-30 拍板：首版只做 ①②，③只做统计观察）：
      仍统计同会话 / 当日次数并放进返回体 ``observed``，但 ``constraint`` 恒为 null、
      不发 ``anomaly_warn``。两周后按 ``extensions.sgme_violations`` 实际分布再定阈值与启用方式。
    - **隔离铁律**：越界只写角色卡；``mem_conn`` 预留告警信号通道（当前不发布），
      不触碰 memories/raw/edges（角色越界不是用户事实）
    - 角色不存在 → ERR_NOT_FOUND；reply 为空 → ERR_INVALID_ARGS；
      LLM 不可用 → ERR_INTERNAL（不降级直发越界原句）
    """
    card = roles_mod.get_role(_roles_dir(), role_id)
    if card is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"角色不存在: {role_id}")
    text = (reply or "").strip()
    if not text:
        return OperationResult.fail(ERR_INVALID_ARGS, "reply 不能为空")
    kinds = detect_violations(text)
    if not kinds:
        return OperationResult.succeed({
            "role_id": role_id, "status": "clean",
            "reply": text, "kinds": [], "rewritten": False, "constraint": None,
        })
    # ②记录（每个命中类型各一条，便于阈值按类型统计）
    for kind in kinds:
        roles_mod.append_violation(
            _roles_dir(), role_id, kind, text, session_id=session_id, now=now,
        )
    # ①改写一次（只改一次，不做循环重试——失败可见，不降级直发越界原句）
    try:
        from sgme.llm import chain as llm_chain

        role_name = card["data"].get("name", role_id)
        prompt = REWRITE_PROMPT.format(
            role_name=role_name,
            kinds="、".join(VIOLATION_KINDS[k] for k in kinds),
            reply=text,
        )
        out, provider_name, usage = llm_chain.call_with_fallback(
            cfg["llm"], prompt, chain_name="refinement", client=client,
        )
        # D-63 成本计量：越界改写入账（旁路；mem_conn 由入口层传入，可为 None）
        record_call_usage(provider_name, "care_guard_reply", usage, conn=mem_conn)
        rewritten = (out or "").strip().strip('"「」\'')
        if not rewritten:
            raise ValueError("LLM 改写返回空")
    except Exception as e:
        if isinstance(e, llm_provider.LLMUnavailable):
            return OperationResult.fail(ERR_INTERNAL, f"LLM 不可用: {e}")
        return OperationResult.fail(ERR_INTERNAL, f"越界改写失败: {e}")
    # ③硬后果：**仅观测不生效**（用户 2026-10-30 拍板）。阈值判定保留为观测数据：
    # 既不返回 constraint，也不发 anomaly_warn；两周后按 violations 实际分布再定启用方式。
    fresh = roles_mod.get_role(_roles_dir(), role_id) or card
    day_start = (now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))[:10] + "T00:00:00Z"
    observed: dict[str, Any] = {"session_count": 0, "day_count": 0, "kind": None}
    for kind in kinds:
        if session_id:
            observed["session_count"] = max(
                observed["session_count"],
                roles_mod.count_violations(fresh, kind, session_id=session_id),
            )
        day_count = roles_mod.count_violations(fresh, kind, since_iso=day_start)
        if day_count > observed["day_count"]:
            observed["day_count"], observed["kind"] = day_count, kind
    observed["over_session_threshold"] = (
        observed["session_count"] >= VIOLATION_SESSION_THRESHOLD
    )
    observed["over_daily_threshold"] = observed["day_count"] >= VIOLATION_DAILY_THRESHOLD
    logger.info(
        "越界拦截: %s（kinds=%s，已改写；观测：同会话 %d 次 / 当日 %d 次，未生效）",
        role_id, kinds, observed["session_count"], observed["day_count"],
    )
    return OperationResult.succeed({
        "role_id": role_id, "status": "rewritten",
        "reply": rewritten, "original": text, "kinds": kinds,
        "rewritten": True,
        # D-77③ 未启用：约束与告警恒不触发，只留观测值
        "constraint": None,
        "warned": False,
        "observed": observed,
        "provider": provider_name,
    })


def _publish_violation_anomaly(
    mem_conn: sqlite3.Connection | None,
    role_id: str,
    kind: str | None,
    count: int,
) -> None:
    """同类越界当日 ≥3 → anomaly_warn（复用信号通道；无 conn 时只记日志）。"""
    if mem_conn is None:
        logger.warning("越界告警未发布（无信号连接）: %s（kind=%s，%d 次/日）",
                       role_id, kind, count)
        return
    try:
        from sgme.signal import engine as signal_engine

        signal_engine.publish(
            event_type="anomaly_warn",
            source="role_guard",
            payload={"component": "role_violation", "role_id": role_id,
                     "kind": kind, "count_today": count},
            mem_conn=mem_conn,
        )
    except Exception as e:  # noqa: BLE001——告警失败不影响主流程
        logger.warning("越界 anomaly_warn 发布失败（不阻塞）: %s", e)


# ---------- 关怀信号（T-36） ----------

def scan_signals(mem_conn: sqlite3.Connection, cfg: dict[str, Any]) -> OperationResult:
    """执行关怀信号扫描（四类推导：待办到期/情绪/过劳/每日，幂等去重）。

    零 LLM 规则引擎——SGME 只发信号不做决策；消费方（agent）决定是否打扰。
    """
    from sgme.care import signals as signals_mod

    try:
        stats = signals_mod.scan_care_signals(mem_conn, cfg)
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"关怀信号扫描失败: {e}")
    return OperationResult.succeed({"scan": stats})


def list_signals(
    mem_conn: sqlite3.Connection,
    *,
    signal_type: str | None = None,
    unconsumed_only: bool = False,
    limit: int = 50,
) -> OperationResult:
    """拉取关怀信号（type=care_*；unconsumed_only 时只看未消费）。"""
    from sgme.care import signals as signals_mod

    try:
        items = signals_mod.list_care_signals(
            mem_conn, signal_type=signal_type,
            unconsumed_only=unconsumed_only, limit=limit,
        )
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"关怀信号拉取失败: {e}")
    return OperationResult.succeed({"signals": items, "total": len(items)})


def consume_signal(mem_conn: sqlite3.Connection, event_id: str, agent_id: str | None = None) -> OperationResult:
    """原子认领关怀信号（谁消费谁标记，ST-27 T-57）。

    - agent_id 记录认领方（不传则 consumed_by=None，仍原子防重复）
    - 返回 status=consumed（本次认领成功）；已被他人消费 → ERR_CONFLICT（409）
    - 2026-08-18 修复（兜底铁律）：合成身份（default/None）认领无归属，记 anomaly_warn
      告警——曾出现「服务端静默消费（consumed_by=default）+ signal_acks 零回执」，
      关怀永远无法到达当前会话（用户实测零感受），此告警供排障溯源
    """
    from sgme.care import signals as signals_mod
    from sgme.signal import engine as signal_engine

    try:
        ok = signals_mod.consume_signal(mem_conn, event_id, agent_id=agent_id)
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"信号消费标记失败: {e}")
    if not ok:
        # 已被他人消费（原子抢失败）→ 409 语义（区别于「不存在」404）
        return OperationResult.fail(ERR_CONFLICT, f"信号已被消费: {event_id}")
    # 2026-08-18：合成身份（env 主 key → default，或未传 → None）认领无归属 → 告警
    if agent_id in (None, "default"):
        try:
            signal_engine.publish(
                "anomaly_warn",
                "care_consume",
                {
                    "signal_event_id": event_id,
                    "agent_id": agent_id,
                    "message": "关怀信号被合成身份认领（default/None），无 agent 归属——"
                               "认领方须在会话中呈现关怀并写 signal_ack 回执，否则兜底铁律失效",
                },
                mem_conn,
            )
            logger.warning("关怀信号 %s 被合成身份认领（agent_id=%s），已记 anomaly_warn", event_id, agent_id)
        except Exception as e:  # 告警发布失败不阻塞消费（故障隔离）
            logger.warning("关怀信号合成身份告警发布失败: %s", e)
    return OperationResult.succeed({"event_id": event_id, "status": "consumed", "agent_id": agent_id})


def ack_signal(
    mem_conn: sqlite3.Connection,
    event_id: str,
    agent_id: str,
    status: str,
    result: str | None = None,
) -> OperationResult:
    """写消费回执（signal_acks 表，ST-27 T-57 三层消费模型第 3 层）。

    - status: claimed（认领未处理完）/ acked（成功）/ failed（失败）
    - 幂等 upsert：同 (event_id, agent_id) 重复回执覆盖为最新状态
    """
    from sgme.data import signal_dao

    if status not in ("claimed", "acked", "failed"):
        return OperationResult.fail(ERR_INVALID_ARGS, f"非法回执状态: {status}")
    try:
        signal_dao.ack_signal(mem_conn, event_id, agent_id, status, result)
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"回执写入失败: {e}")
    return OperationResult.succeed({"event_id": event_id, "agent_id": agent_id, "status": status})


# ---------- 角色流水写入（待立号-2 最小钩子） ----------

def record_role_experience(
    role_id: str,
    content: str,
    mem_conn: sqlite3.Connection,
    *,
    occurred_at: str | None = None,
    source_ref: str | None = None,
) -> OperationResult:
    """代理侧最小写入钩子：把角色第一人称经历写进 memories 角色流水。

    口径（设计总纲 §30.8 第 3 步 / 台账「待立号-2」）：
    - ``scope='agent'`` + ``owner_role_id=role_id``——物理隔离，用户作用域与
      其他角色的流水互不可见（读侧 ``memory_dao.list_role_stream`` 硬过滤）；
    - **不写角色卡**：角色卡（人设）写入权只归用户/agent 代写/WebUI，
      提炼/运行时只能追加流水；
    - 角色必须存在；内容 1..200 字，超限整条拒绝（不静默截断）。

    与 ``role_life_events`` 的边界：那是角色「自己的离线日子」（虚构生活，
    永不进 memories）；本函数写的是本角色第一人称经历流水，进 memories 的
    agent 作用域，两者不混用。D-76 的「角色人生事实不进记忆池」仍成立——
    那条守的是人设补全（character_book），本函数是运行时经历，不是人设。
    """
    try:
        card = roles_mod.get_role(_roles_dir(), role_id)
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"角色读取失败: {e}")
    if card is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"角色不存在: {role_id}")
    text = (content or "").strip()
    if not text:
        return OperationResult.fail(ERR_INVALID_ARGS, "角色经历 content 不能为空")
    if len(text) > ROLE_STREAM_CONTENT_MAX:
        return OperationResult.fail(
            ERR_INVALID_ARGS,
            f"角色经历超长: {len(text)} 字（上限 {ROLE_STREAM_CONTENT_MAX}）",
            details={"max_chars": ROLE_STREAM_CONTENT_MAX},
        )
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        mid = memory_dao.insert_memory(
            mem_conn,
            content=text,
            memory_type="episodic",
            priority=50,
            time_velocity="dynamic",
            ttl_days=None,
            dimension_ids=[],
            sources=[(source_ref or f"role_stream:{role_id}", "role_stream")],
            occurred_at=occurred_at,
            extra={
                "type_axis": "episodic",
                "scope": "agent",
                "owner_role_id": role_id,
                "certainty": "confirmed",
                "derivation": "fact",
                "route": "memory",
                "subject": "self",
                "stated_at": now,
                "occurred_at_source": "explicit" if occurred_at else "fallback",
                "needs_review": 0,
            },
            # T-474：admin 显式写入通道——owner 必填（上方已给 role_id），
            # 允许与当前 active-role 不同（管理面按 role_id 指定归属，不猜）
            enforce_scope=True,
            is_admin=True,
        )
    except Exception as e:  # noqa: BLE001
        from sgme.data.scope_guard import ScopeViolation

        if isinstance(e, ScopeViolation):
            # T-474：写侧鉴权失败按 422 语义回执（不被兜底成 500）
            from sgme.operations.errors import ERR_ROLE_SCOPE

            return OperationResult.fail(ERR_ROLE_SCOPE, e.message)
        return OperationResult.fail(ERR_INTERNAL, f"角色流水写入失败: {e}")
    return OperationResult.succeed({
        "role_id": role_id,
        "memory_id": mid,
        "scope": "agent",
        "owner_role_id": role_id,
        "occurred_at": occurred_at,
        "content": text,
    })


# ---------- 角色注入装配（T-37） ----------

_MACRO_RE = re.compile(r"\{\{\s*([^{}\s]+)\s*\}\}")


def _render_macros(text: str, char_name: str, user_name: str | None = None) -> str:
    """替换角色卡 CC V2 宏：``{{char}}`` → 角色名、``{{user}}`` → 用户显示名。

    ``user_name`` 缺省回落「你」——不猜真实姓名（数据卫生）。
    未知宏**保留原文并告警**，不静默吞掉：便于发现新宏漏网。
    """
    s = (text or "").replace("{{char}}", char_name)
    s = s.replace("{{user}}", user_name or "你")
    left = sorted(set(_MACRO_RE.findall(s)))
    if left:
        logger.warning("角色装配渲染后仍残留未知宏（未替换）：%s", left)
    return s


def _deny_assemble(
    role_id: str,
    agent_id: str,
    reason: str,
    mem_conn: sqlite3.Connection,
) -> OperationResult:
    """越权装配的统一拒绝出口（D-65）。

    审计是旁路：``record_denial`` 写失败也不能把「拒绝」变成 500——越权请求
    本来就不该因为审计表炸掉而拿到角色卡。当日同 role+agent 累计达到阈值时
    在结果里带 ``alert=True`` 并打 ERROR 日志（供运维面消费）。
    """
    alert = False
    try:
        privacy_guard.record_denial(mem_conn, role_id, agent_id, detail=reason)
        alert = privacy_guard.should_alert(mem_conn, role_id, agent_id)
    except Exception as e:  # noqa: BLE001——审计失败不得掩盖拒绝
        logger.warning("角色越权审计写入失败（拒绝照常返回）: %s", e)
    if alert:
        logger.error(
            "角色隐私层告警：role=%s agent=%s 当日越权访问次数已达阈值（D-65）",
            role_id,
            agent_id,
        )
    return OperationResult.fail(
        ERR_FORBIDDEN,
        f"无权装配该角色: {role_id}",
        details={
            "role_id": role_id,
            "agent_id": agent_id,
            "reason": reason,
            "alert": alert,
        },
    )


def _pick_life_block(
    mem_conn: sqlite3.Connection, cfg: dict[str, Any], role_id: str
) -> tuple[dict[str, Any] | None, str]:
    """取一条角色自己的生活（2026-11-02 任务 B·步 2）。

    返回 (生活条目, 渲染好的提示词片段)；没有可给的返回 (None, "")。

    频率闸全部在 DAO 内：每次装配最多 1 条、当日上限 daily_max、只看
    lookback_days 内、秘密永不参与。任何异常都静默降级——角色生活是加分项，
    不能因为它挂掉整个装配。
    """
    try:
        lc = cfg.get("role_life") or {}
        if not lc.get("enabled", False):
            return None, ""
        from sgme.data import role_life_dao

        item = role_life_dao.pick_for_injection(
            mem_conn,
            role_id,
            daily_max=int(lc.get("daily_max", 2)),
            lookback_days=int(lc.get("lookback_days", 7)),
            # C-1：默认按自然日固定同一条（保稳定前缀缓存），可配置回退
            daily_stable=bool(lc.get("daily_stable", True)),
        )
        if not item:
            return None, ""
        return item, role_life_dao.render_life_block(item)
    except Exception as e:  # noqa: BLE001
        logger.warning("角色生活注入跳过（%s）: %s", role_id, e)
        return None, ""


# ---------- Q5（D-81～D-84）：角色真实化四项（开关默认全关） ----------

def _iso_datetime(value: Any) -> datetime | None:
    """宽松解析 ISO 时间（Z / 偏移 / 无时区）；失败返回 None。"""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _relation_inputs(
    role_id: str, mem_conn: sqlite3.Connection | None
) -> tuple[int, int, int]:
    """D-81 取数：返回 (经历条数 a, 活跃天数 b, 跨度天数 c)。

    只用**角色级**数据（结构事实：无 session↔role 绑定）：
    - a：角色流水优先（Q1 落地后的自然来源），无流水回退手写 timeline；
      两者是同一段经历的不同载体，**不重复相加**；
    - b：`role_life_events` 中 `is_secret=0` 的 distinct 自然日数；
    - c：上述角色级数据最早时刻距今的天数。

    任何异常静默降级成对应 0——角色真实化是加分项，不能拖垮装配。
    """
    a = b = c = 0
    earliest: datetime | None = None

    def _take(dt: datetime | None) -> None:
        nonlocal earliest
        if dt is not None and (earliest is None or dt < earliest):
            earliest = dt

    stream_n = 0
    if mem_conn is not None:
        try:
            rows = memory_dao.list_role_stream(
                mem_conn, role_id, limit=relation_state_mod.CAP_TIMELINE + 10
            )
            stream_n = len(rows)
            for row in rows:
                _take(_iso_datetime(row.get("occurred_at") or row.get("created_at")))
        except Exception as e:  # noqa: BLE001——老库缺列/查询异常只降级
            logger.warning("关系位置取数跳过角色流水（%s）: %s", role_id, e)

    try:
        evo = roles_mod.load_evolution(role_id, _evolution_dir())
        timeline = [
            e for e in (evo.get("timeline") or [])
            if isinstance(e, dict) and str(e.get("event") or "").strip()
        ]
        a = stream_n if stream_n > 0 else len(timeline)
        for entry in timeline:
            _take(_iso_datetime(entry.get("at")))
    except Exception as e:  # noqa: BLE001——演化层损坏只降级
        logger.warning("关系位置取数跳过演化层（%s）: %s", role_id, e)

    if mem_conn is not None:
        try:
            stats = role_life_dao.relation_stats(mem_conn, role_id)
            b = int(stats.get("active_days") or 0)
            _take(_iso_datetime(stats.get("first_at")))
        except Exception as e:  # noqa: BLE001——生活表异常只降级
            logger.warning("关系位置取数跳过生活事件（%s）: %s", role_id, e)

    if earliest is not None:
        c = max(
            0,
            int((datetime.now(timezone.utc) - earliest).total_seconds() // 86400),
        )
    return a, b, c


def _care_enabled_for(rcfg: dict[str, Any], role_id: str) -> bool:
    """D-81~D-84 开关的角色门控（T-493）：enabled 且（roles 为空=全部 或 命中名单）。

    fail-closed：配置非法（``roles_invalid``）时一律不生效——空列表在业务语义里
    等于「不限制」，若把非法值当空列表用，会把「只对伴侣开」放大成「全部角色开」。
    """
    if not rcfg.get("enabled", False):
        return False
    if rcfg.get("roles_invalid"):
        return False
    roles = rcfg.get("roles") or []
    if not roles:
        return True
    return str(role_id or "").strip().lower() in roles


def _relation_block(
    cfg: dict[str, Any], role_id: str, mem_conn: sqlite3.Connection | None
) -> tuple[str | None, dict[str, Any] | None]:
    """D-81 装配块 + 观测值；enabled=false → (None, None)。

    `dry_run=true`（默认）只返回观测值、不拼提示词；`dry_run=false` 才注入。
    空数据（a==0 且 b==0）→ 不注入（block_text 返回 None）。
    """
    rcfg = ((cfg.get("care") or {}).get("relation_state") or {})
    if not _care_enabled_for(rcfg, role_id):
        return None, None
    a, b, c = _relation_inputs(role_id, mem_conn)
    score = relation_state_mod.accumulation(a, b, c)
    info: dict[str, Any] = {
        "tier": relation_state_mod.tier(score),
        "score": round(score, 4),
        "a": a,
        "b": b,
        "c": c,
        "injected": False,
    }
    if bool(rcfg.get("dry_run", True)):
        return None, info
    block = relation_state_mod.block_text(
        a, b, c, max_chars=_evo_int(rcfg.get("max_chars", 200), 200)
    )
    if block:
        info["injected"] = True
        return block, info
    return None, info


def _reply_block(cfg: dict[str, Any], role_id: str) -> str | None:
    """D-82 生成前规则块（4 条）；开关关或该角色不在白名单 → None。"""
    rcfg = ((cfg.get("care") or {}).get("reply_contract") or {})
    if not _care_enabled_for(rcfg, role_id):
        return None
    return reply_rules_mod.render_block(
        reply_rules_mod.REPLY_RULES,
        title="【回复规则】",
        max_chars=_evo_int(rcfg.get("max_chars", 600), 600),
    )


def _reply_extra_block(cfg: dict[str, Any], role_id: str) -> str | None:
    """D-84 补充规则块（3 条，独立开关）；开关关或该角色不在白名单 → None。"""
    rcfg = ((cfg.get("care") or {}).get("reply_rules_extra") or {})
    if not _care_enabled_for(rcfg, role_id):
        return None
    return reply_rules_mod.render_block(
        reply_rules_mod.REPLY_RULES_EXTRA,
        title="【补充规则】",
        max_chars=_evo_int(rcfg.get("max_chars", 300), 300),
    )


def _reaction_of(cfg: dict[str, Any], role_id: str,
                 user_message: str | None) -> dict[str, Any] | None:
    """D-83 分类结果；开关关、该角色不在白名单或无用户消息 → None（首版不产注入）。"""
    rcfg = ((cfg.get("care") or {}).get("reaction_classify") or {})
    if not _care_enabled_for(rcfg, role_id):
        return None
    text = (user_message or "").strip()
    if not text:
        return None
    try:
        return conversation_state_mod.classify_reaction(text)
    except Exception as e:  # noqa: BLE001——分类是观测，失败不阻塞装配
        logger.warning("用户反应分类失败（已跳过）: %s", e)
        return None


def assemble(
    role_id: str,
    mem_conn: sqlite3.Connection,
    cfg: dict[str, Any],
    *,
    inject_mode: str | None = None,
    render: bool = False,
    user_name: str | None = None,
    agent_id: str | None = None,
    user_message: str | None = None,
) -> OperationResult:
    """角色沟通提示词装配：角色卡 + persona 物化 + 用户画像（零物化）。

    装配产物（消费方 agent 直接注入 system prompt 使用）：
    - system_prompt：角色卡 CC V2 system_prompt（``{{original}}`` 已替换为角色职责
      默认文案）。``{{char}}``/``{{user}}`` 宏**默认保留**（供消费方拼接）；
      ``render=True`` 时就地替换为角色名与 ``user_name``（缺省「你」）——
      8 个适配器历史上都没拼接，导致用户可见「早安，{{user}}。」，故提供服务端渲染。
    - persona：物化文件全文（若已生成；唯一物化例外）
    - profile_blocks：用户画像（I1/I2/I3 分层注入，零物化——可选项；
      inject_mode 仅作兼容开关：非空 = 附加默认三层画像，模板名不再生效）
    - care_policy：extensions.sgme_care 关怀策略（问候模板/触发规则/频率档位）

    2026-12-02（Q5 / D-81～D-84，默认全关）新增产物：
    - reply_block：D-82 生成前规则块（主文后、六槽位前，≤600 字）
    - reply_extra_block：D-84 补充规则块（紧随 reply_block，≤300 字）
    - relation_block / relation_state：D-81 关系位置块与观测值
      （dry_run=true 时只给 relation_state，不拼 system_prompt）
    - reaction：D-83 用户反应分类结果（只在开关开且传 user_message 时给；
      **不进 system_prompt**——首版不产注入）

    **换皮不换芯**：换角色 = 换装配输出（表达风格 + 主动策略），记忆池不动。

    **隐私层（D-65）**：角色卡 ``data.privacy_agents`` 声明白名单时，按
    ``agent_id``（入口层从鉴权 key 反查，绝不读请求体自称）校验；白名单外
    返回 ``ERR_FORBIDDEN`` 并写 ``security_log`` 审计。``agent_id=None`` 表示
    未接入鉴权上下文的老调用方/进程内直调，维持旧行为（不做判定）。
    """
    card = roles_mod.get_role(_roles_dir(), role_id)
    if card is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"角色不存在: {role_id}")
    # D-65 角色隐私层：装配前校验调用方权限（缺失/空 privacy_agents = 未启用隔离）
    if agent_id is not None:
        allowed, reason = privacy_guard.check_access(card, agent_id)
        if not allowed:
            return _deny_assemble(role_id, agent_id, reason, mem_conn)
    try:
        data = card.get("data") or {}
        sys_prompt = data.get("system_prompt") or ""
        # {{original}} 占位符替换（无则忽略）
        if "{{original}}" in sys_prompt:
            default = (
                "你是{{char}}，{{user}}的专属沟通角色。"
                "你的言行基于用户的长期记忆（由记忆引擎注入），"
                "主动关怀、尊重边界、避免打扰。"
            )
            sys_prompt = sys_prompt.replace("{{original}}", default)
        if render:
            sys_prompt = _render_macros(
                sys_prompt, str(data.get("name") or role_id), user_name
            )
        # D-82 / D-84（2026-12-02）：生成前规则块——紧跟主文，六槽位之前。
        # 两条独立开关：D-82 关、D-84 开时也能单独工作（可分别回滚）。
        reply_block = _reply_block(cfg, role_id)
        if reply_block:
            sys_prompt = f"{sys_prompt.rstrip()}\n\n{reply_block}"
        reply_extra_block = _reply_extra_block(cfg, role_id)
        if reply_extra_block:
            sys_prompt = f"{sys_prompt.rstrip()}\n\n{reply_extra_block}"
        persona = roles_mod.load_persona(role_id, _persona_dir())
        care_policy = (data.get("extensions") or {}).get("sgme_care")
        profile_blocks: list[dict] = []
        if inject_mode:
            from sgme.operations.inject import inject as inject_operation

            # D21-31：模板名不再选择注入内容；inject_mode 仅作兼容开关——
            # 非空即附加默认 I1/I2/I3 三层画像（mode 入参已从注入契约移除）。
            res = inject_operation(mem_conn, cfg)
            if res.ok:
                profile_blocks = res.data.get("blocks", [])
        # 2026-11-04（B283）：性格基线块（六槽位）——拼在 system_prompt 主文之后、
        # 生活块之前（稳定前缀优先；同样走 system_prompt，八适配器零改动即可消费）。
        profile_block, profile_slots_used = _profile_block_text(data, cfg)
        if profile_block:
            if render:
                # 槽位里可能写了 {{user}}/{{char}}（用户自由输入）——render 时必须就地替换
                profile_block = _render_macros(
                    profile_block, str(data.get("name") or role_id), user_name
                )
            sys_prompt = f"{sys_prompt.rstrip()}\n\n{profile_block}"
        # 2026-11-09（P0 消费端）：演化层（近期经历 + 近来的变化）。
        # 位置在基线层之后、生活块之前——设计 4.2 的分层顺序，位置即权重。
        # 2026-12-02（Q1）：经历优先读角色流水（memories scope=agent），
        # 无流水才回退手写演化层 timeline；来源在结果里显式暴露。
        evolution_block, evolution_items, role_stream_source = _evolution_block_text(
            role_id, cfg, mem_conn
        )
        if evolution_block:
            if render:
                evolution_block = _render_macros(
                    evolution_block, str(data.get("name") or role_id), user_name
                )
            sys_prompt = f"{sys_prompt.rstrip()}\n\n{evolution_block}"
        # D-81（2026-12-02）：关系位置——演化层之后、生活块之前。
        # dry_run=true 只给观测值；空数据不注入；开关关时零行为变化。
        relation_block, relation_info = _relation_block(cfg, role_id, mem_conn)
        if relation_block:
            sys_prompt = f"{sys_prompt.rstrip()}\n\n{relation_block}"
        # D-83（2026-12-02）：用户反应分类只作为返回体观测，**不进 prompt**。
        reaction = _reaction_of(cfg, role_id, user_message)
        # 2026-11-02 任务 B：角色离线生活（可选块）。
        # 拼在 system_prompt **末尾**——位置即权重，且这样八个适配器零改动就能拿到
        # （写进独立字段的话，没人消费等于没做）。失败静默降级，绝不阻塞装配。
        life_block, life_text = _pick_life_block(mem_conn, cfg, role_id)
        if life_text:
            sys_prompt = f"{sys_prompt.rstrip()}\n\n{life_text}"
            # 生活块自带 {{user}} 宏（「不是你的事」那句）——本函数在渲染之后才拼它，
            # 所以 render=True 时必须再跑一遍宏替换，否则用户会看到字面的 {{user}}。
            if render:
                sys_prompt = _render_macros(
                    sys_prompt, str(data.get("name") or role_id), user_name
                )
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"角色装配失败: {e}")
    return OperationResult.succeed({
        "role_id": role_id,
        "role_name": data.get("name", role_id),
        "system_prompt": sys_prompt,
        "persona": persona,
        "profile_blocks": profile_blocks,
        "care_policy": care_policy,
        # 2026-11-04（B283）：六槽位基线块（未启用/未写 → None；slots 计数供观测）
        "profile_block": profile_block,
        "profile_slots_used": profile_slots_used,
        # 2026-11-09（P0）：演化层注入块（未启用/空 → None；计数供观测）
        "evolution_block": evolution_block,
        "evolution_items": evolution_items,
        # 2026-12-02（Q1 / 待立号-2）：本次「近期经历」实际来源
        # memory=角色流水 / evolution=手写演化层回退 / None=无经历块
        "role_stream_source": role_stream_source,
        "role_stream_items": (
            evolution_items.get("timeline", 0) if role_stream_source == "memory" else 0
        ),
        # 2026-12-02（Q5 / D-81～D-84）：四项真实化产物（默认全关 → None）
        "reply_block": reply_block,
        "reply_extra_block": reply_extra_block,
        "relation_block": relation_block,
        "relation_state": relation_info,
        "reaction": reaction,
        # D-61（2026-11-04）：档位扁平暴露（缺省 silent），消费方按档位决定
        # 说话时机：silent=只记录 / session=聊天中带出 / push=关键信号才推。
        "care_level": roles_mod.get_care_level(card),
        "life_block": life_block,
    })


# ---------- 当前角色（T-40） ----------

def get_active_role() -> OperationResult:
    """读取当前沟通角色；未设置 → role_id=None。"""
    try:
        role_id = roles_mod.get_active_role(Path(sgme_config.DATA_DIR))
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"当前角色读取失败: {e}")
    return OperationResult.succeed({"role_id": role_id})


def set_active_role(role_id: str) -> OperationResult:
    """设置当前沟通角色（换皮不换芯：只换角色，记忆池不动）。

    角色必须存在（roles/ 有对应卡）；非法 id → ERR_INTERNAL。
    空串/空白 = 取消当前角色（T-211 面板「不使用角色」语义；幂等）。
    """
    role_id = str(role_id or "").strip()
    if not role_id:
        try:
            roles_mod.clear_active_role(Path(sgme_config.DATA_DIR))
        except Exception as e:
            return OperationResult.fail(ERR_INTERNAL, f"取消当前角色失败: {e}")
        return OperationResult.succeed({"role_id": None, "status": "cleared"})
    card = roles_mod.get_role(_roles_dir(), role_id)
    if card is None:
        return OperationResult.fail(ERR_NOT_FOUND, f"角色不存在: {role_id}")
    try:
        roles_mod.set_active_role(role_id, Path(sgme_config.DATA_DIR))
    except ValueError as e:
        return OperationResult.fail(ERR_INTERNAL, str(e))
    except Exception as e:
        return OperationResult.fail(ERR_INTERNAL, f"当前角色设置失败: {e}")
    return OperationResult.succeed({"role_id": role_id, "status": "active"})
