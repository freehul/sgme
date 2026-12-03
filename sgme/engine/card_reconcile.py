"""engine/card_reconcile.py：D-31 手动档案对账（T-491 卡片化重定义，2026-12-03）。

七条落地规则（用户 2026-12-03 拍板）：

1. **手动优先**：只在「用户改卡（upsert_slot 之后）」与「提炼晋升（pipeline
   persist 尾部）」两个点触发，无定时任务。
2. **触发苛刻**：同主体 + 明确冲突信号才动——改口词表（D-28 同源
   ``change_signals.yaml``）/ 数值冲突 / 同槽同主体互斥；判不了返回 False。
3. **动作**：改卡方向 = 软停用旧流水（``lifecycle='sleeping'`` + 审计）；
   提炼方向 = 新流水转待审（``needs_review=1`` + 审计）。不删证据。
4. **只存元数据**：审计落 ``reconcile_audit``，快照只含 hash / 长度 / 游标 /
   命中规则，不导入档案或记忆正文。
5. **批量上限**：单次最多 ``max_items`` 条 / ``max_chars`` 字符；截断时把本次
   起点与下批起点记进 ``reconcile_audit``（action=scan_cursor），可续查。
6. **召回快照去重**：软停用天然退出注入（memory_dao 的
   ``lifecycle IS NULL OR lifecycle='active'`` 谓词），不新增召回机制。
7. **角色档案不参与**：只对 ``CARD_SCHEMA`` 七卡 + 本人（subject=self/unknown）
   且非 ``scope=agent`` 的流水；role 相关表一概不碰。

保守原则（规则 2 的边界）：任何「像冲突但拿不准」的输入（无时段词的钟点、
多个数值仅部分重合、主语不同）都返回 None，不动手。宁可漏对账，不可错停用。
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import unicodedata
from typing import Any

from sgme.data import memory_card_dao
from sgme.data import memory_dao
from sgme.data import reconcile_dao
from sgme.data.db import CARD_SCHEMA
from sgme.engine.l3_rules import has_change_signal

logger = logging.getLogger("sgme.engine.card_reconcile")

ACTION_SLEEP = "sleep"
ACTION_NEEDS_REVIEW = "needs_review"
ACTION_SCAN_CURSOR = "scan_cursor"

DEFAULT_MAX_ITEMS = 100
DEFAULT_MAX_CHARS = 100_000

#: 锚点重叠阈值：低于它视为「主体不同」，不判冲突（保守）
_ANCHOR_MIN_OVERLAP = 0.5

#: 「不…了」句式（D-28 改口词表的补充形态，规则 2 明确点名）
_BULIAO_RE = re.compile(r"不.{0,8}了")

#: 否定/反向极性标记（同槽同主体互斥用）。
#: 刻意不含「没有」「不是」这类弱否定——它们常出现在与卡事实无关的句子里，
#: 误判会错停用流水（规则 2：判不了不动手）。
_NEG_MARKERS = (
    "不再", "已经不用", "不做了", "停止使用",
    "不喜欢", "讨厌", "不爱", "不吃", "不喝", "不用", "不做", "不玩", "不抽",
    "戒掉", "戒了", "忌口", "忌讳", "从不",
)

#: 锚点清洗用停用词（只去掉人称/时间副词/功能词，不碰内容词）
_STOPWORDS = (
    "用户", "本人", "我的", "我", "你", "他", "她", "每天", "天天", "现在",
    "目前", "已经", "之前", "以前", "其实", "就是", "还是", "可以", "觉得",
    "一个", "什么", "时候", "然后", "因为", "所以", "但是", "而且", "的", "了", "是",
)

#: 锚点清洗时一并抹掉的单位词（数值本身由 _numeric_signatures 负责）
_UNIT_WORDS = ("µg", "μg", "ug", "mg", "ml", "kg", "cm", "mm", "g", "公斤", "斤",
               "小时", "分钟", "岁", "次", "片", "粒", "杯")

#: 改口词表（D-28 注册表同源 + 内置 EN 兜底由 l3_rules 提供；这里只补
#: 与卡场景相关的显式改口词，保证不新造一套平行词表）
_EXTRA_CHANGE_MARKERS = ("改成", "换成", "改回", "改用", "现在用", "现在是",
                         "现在改", "以前是", "其实早就")

_CN_DIGITS = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

_HM_RE = re.compile(r"(\d{1,2})\s*[:：]\s*(\d{2})")
_TIME_POINT_RE = re.compile(
    r"(凌晨|早上|上午|中午|下午|傍晚|晚上|夜里)?\s*"
    r"(\d{1,2}|[零一二两三四五六七八九十]{1,3})\s*[点时]"
    r"(?:半|(\d{1,2})\s*分?)?"
)
_CN_NUM_RE = re.compile(
    r"([零一二两三四五六七八九十百]{1,4})\s*(岁|次|片|粒|杯|斤|公斤|小时|分钟)"
)
_NUM_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(µg|μg|ug|mg|ml|mL|kg|cm|mm|g|斤|公斤|岁|次|片|粒|杯|小时|分钟)?"
)
_UNIT_ALIASES = {"μg": "µg", "ug": "µg", "mL": "ml"}


def is_enabled(cfg: dict | None) -> bool:
    """``reconcile.enabled`` 开关（默认关；兼容 dict / 裸 bool 两种写法）。"""
    raw = (cfg or {}).get("reconcile")
    if isinstance(raw, dict):
        return bool(raw.get("enabled", False))
    if isinstance(raw, bool):
        return raw
    return False


def _limits(cfg: dict | None) -> tuple[int, int]:
    """单次对账上限（条 / 字符）；非法值回落默认，绝不把扫描锁死。"""
    section = (cfg or {}).get("reconcile") or {}
    if not isinstance(section, dict):
        return DEFAULT_MAX_ITEMS, DEFAULT_MAX_CHARS

    def _pick(key: str, default: int) -> int:
        val = section.get(key, default)
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            return default
        return val

    return _pick("max_items", DEFAULT_MAX_ITEMS), _pick("max_chars", DEFAULT_MAX_CHARS)


def _value_text(value: Any) -> str:
    """卡槽值 → 比较文本（multi 槽数组按顿号拼接）。"""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "；".join(str(x).strip() for x in value if str(x).strip())
    return str(value).strip()


def _now_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _assertion_hash(card_id: str, slot: str, value_text: str) -> str:
    """卡槽断言指纹（不含全文进审计；同断言重跑可去重）。"""
    return _now_hash(f"{card_id}.{slot}={value_text}")


# ---------- 冲突判定（规则 2：保守三态） ----------


def _cn_to_int(text: str) -> int | None:
    """简单中文数字 → int（支持 1–999：十五 / 二十 / 一百二十）。"""
    s = str(text or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total = 0
    current = 0
    for ch in s:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
        elif ch == "百":
            total += (current or 1) * 100
            current = 0
        else:
            return None
    return total + current


def _time_sets(text: str) -> tuple[set[int], bool]:
    """抽出可比较的钟点（当日分钟）与「是否含不可判定的模糊钟点」。

    - ``23:00`` / ``晚上 11 点`` → 1380（两者等价，不误判冲突）。
    - 无时段词的 ``11点`` → ambiguous=True（上午/下午拿不准），调用方跳过钟点判定。
    """
    s = unicodedata.normalize("NFKC", str(text or ""))
    found: set[int] = set()
    ambiguous = False
    for m in _HM_RE.finditer(s):
        hour, minute = int(m.group(1)), int(m.group(2))
        if hour > 23 or minute > 59:
            ambiguous = True
            continue
        found.add(hour * 60 + minute)
    for m in _TIME_POINT_RE.finditer(s):
        period, raw_hour, raw_minute = m.group(1), m.group(2), m.group(3)
        hour = int(raw_hour) if raw_hour.isdigit() else _cn_to_int(raw_hour)
        if hour is None or hour > 24:
            ambiguous = True
            continue
        minute = 0
        if m.group(0).endswith("半"):
            minute = 30
        elif raw_minute:
            minute = int(raw_minute)
        if period in ("下午", "傍晚", "晚上", "夜里") and hour < 12:
            hour += 12
        elif period is None and 1 <= hour <= 12:
            ambiguous = True  # 上午/下午拿不准
        found.add(hour * 60 + minute)
    return found, ambiguous


def _mask_times(text: str) -> str:
    """把钟点表达式从文本里抹掉，避免数字提取把它们当普通数值（防 7:00 vs 7点 误判）。"""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = _HM_RE.sub(" ", s)
    s = _TIME_POINT_RE.sub(" ", s)
    return s


def _numeric_signatures(text: str) -> set[tuple[float, str]]:
    """数值签名集合 {(值, 单位)}；含阿拉伯数字与「十五岁」类中文数字。"""
    s = _mask_times(text)
    out: set[tuple[float, str]] = set()
    for m in _NUM_RE.finditer(s):
        unit = m.group(2) or ""
        unit = _UNIT_ALIASES.get(unit, unit)
        try:
            out.add((float(m.group(1)), unit))
        except ValueError:
            continue
    for m in _CN_NUM_RE.finditer(s):
        val = _cn_to_int(m.group(1))
        if val is not None:
            out.add((float(val), m.group(2)))
    return out


def _clean_anchor(text: str) -> str:
    """抽出用于「同主体」比对的锚点文本：去改口词/否定词/数值/单位/功能词。"""
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    remove = (
        tuple(_EXTRA_CHANGE_MARKERS)
        + tuple(_NEG_MARKERS)
        + tuple(_UNIT_WORDS)
        + tuple(_STOPWORDS)
    )
    for phrase in sorted(set(remove), key=len, reverse=True):
        s = s.replace(phrase, "")
    s = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", s)
    s = re.sub(r"\d+", "", s)
    return s


def _anchor_overlap(a: str, b: str) -> float:
    """锚点重合度：包含关系记 1.0，否则按字符 bigram 交集 / 较短侧。"""
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 1.0
    a_grams = {a[i:i + 2] for i in range(len(a) - 1)}
    b_grams = {b[i:i + 2] for i in range(len(b) - 1)}
    if not a_grams or not b_grams:
        return 0.0
    return len(a_grams & b_grams) / min(len(a_grams), len(b_grams))


def _changed(text: str) -> bool:
    """是否含明确改口信号（D-28 注册表词表 + 「不…了」句式）。"""
    low = str(text or "").lower()
    if any(m in low for m in _EXTRA_CHANGE_MARKERS):
        return True
    if has_change_signal(low):
        return True
    return bool(_BULIAO_RE.search(low))


def _negated(text: str) -> bool:
    """是否含明确否定/反向极性。"""
    low = str(text or "").lower()
    return any(m in low for m in _NEG_MARKERS) or bool(_BULIAO_RE.search(low))


def _conflict_reason(
    card_value: Any,
    memory_content: str,
    *,
    slot: str | None = None,
) -> str | None:
    """判定卡槽断言与流水正文是否「高置信互斥」。

    Returns:
        ``numeric_conflict`` / ``time_conflict`` / ``change_signal`` /
        ``mutual_exclusion``；判不了返回 None（不动手）。
    """
    card_text = _value_text(card_value)
    mem_text = str(memory_content or "").strip()
    if not card_text or not mem_text:
        return None

    # 槽位名参与锚点：卡值可能只是「7:00」「50µg」，靠 slot 补主体线索
    card_probe = f"{slot} {card_text}" if slot else card_text
    overlap = _anchor_overlap(_clean_anchor(card_probe), _clean_anchor(mem_text))
    if overlap < _ANCHOR_MIN_OVERLAP:
        return None

    # 1) 钟点冲突：两边都可判定且不相等（无时段词的钟点视为不可判定）
    card_times, card_amb = _time_sets(card_text)
    mem_times, mem_amb = _time_sets(mem_text)
    if card_times and mem_times and not card_amb and not mem_amb:
        if card_times.isdisjoint(mem_times):
            return "time_conflict"

    # 2) 数值冲突：两边都有数值且没有任何一个签名重合（多值部分重合 → 拿不准）
    card_nums = _numeric_signatures(card_text)
    mem_nums = _numeric_signatures(mem_text)
    if card_nums and mem_nums and card_nums.isdisjoint(mem_nums):
        return "numeric_conflict"

    # 3) 极性互斥：一侧明确否定、另一侧明确肯定 → 同槽同主体互斥
    card_neg, mem_neg = _negated(card_text), _negated(mem_text)
    if card_neg != mem_neg:
        if _changed(card_text) or _changed(mem_text):
            return "change_signal"
        return "mutual_exclusion"

    # 4) 一侧显式改口、另一侧陈述稳定值（如卡「改成 7 点」vs 流水「8 点起床」）
    if _changed(card_text) != _changed(mem_text):
        return "change_signal"

    return None


def _conflicts(card_value: Any, memory_content: str, *, slot: str | None = None) -> bool:
    """``_conflict_reason`` 的布尔壳（对外契约保持 ``(card_value, content)``）。"""
    return _conflict_reason(card_value, memory_content, slot=slot) is not None


# ---------- 改卡触发：软停用旧流水 ----------

_SCAN_SQL = """
SELECT rowid AS scan_rowid, memory_id, content, subject, scope
FROM memories
WHERE rowid >= ?
  AND status='active'
  AND (lifecycle IS NULL OR lifecycle='active')
  AND COALESCE(scope, '') <> 'agent'
  AND COALESCE(subject, 'unknown') IN ('self', 'unknown')
ORDER BY rowid ASC
LIMIT ?
"""


def reconcile_after_card_update(
    card_id: str,
    slot: str,
    new_value: Any,
    mem_conn: sqlite3.Connection,
    cfg: dict | None,
    *,
    cursor: int = 0,
) -> dict:
    """用户改卡后的对账（规则 1/3/5）：找冲突旧流水 → 软停用 + 审计。

    Args:
        card_id/slot/new_value: 刚写入的卡槽断言（``value`` 为空表示清除，不扫描）。
        cursor: 本次扫描起点（memories.rowid，**含起点**）；上一批截断时从审计表
            的 ``scan_cursor.next_rowid`` 取。
    """
    stats = {
        "enabled": True, "scanned": 0, "conflicts": 0, "slept": 0,
        "skipped": 0, "audit": 0, "next_cursor": None,
    }
    if not is_enabled(cfg):
        stats["enabled"] = False
        return stats

    spec = CARD_SCHEMA.get(card_id)
    if spec is None or slot not in (spec.get("slots") or []):
        # 规则 7：只对七卡；角色卡/未知卡一律不参与
        return stats

    card_text = _value_text(new_value)
    if not card_text:
        return stats

    card = memory_card_dao.get_card(mem_conn, card_id)
    version = int((card or {}).get("version") or 0)
    assertion_hash = _assertion_hash(card_id, slot, card_text)
    max_items, max_chars = _limits(cfg)
    start_rowid = max(0, int(cursor or 0))

    rows = mem_conn.execute(_SCAN_SQL, (start_rowid, max_items)).fetchall()
    chars = 0
    last_rowid = start_rowid
    truncated = False

    for row in rows:
        content = str(row["content"] or "")
        if chars + len(content) > max_chars:
            # 本条放不下 → 不跳过，下一批从它继续（规则 5：游标续查）
            stats["next_cursor"] = int(row["scan_rowid"])
            truncated = True
            break
        chars += len(content)
        stats["scanned"] += 1
        last_rowid = int(row["scan_rowid"])

        reason = _conflict_reason(card_text, content, slot=slot)
        if reason is None:
            continue
        stats["conflicts"] += 1
        memory_id = str(row["memory_id"])

        if reconcile_dao.find_disposition(
            mem_conn, card_id=card_id, slot=slot, asset_id=memory_id,
            action=ACTION_SLEEP, assertion_hash=assertion_hash,
        ):
            stats["skipped"] += 1
            continue

        # 「软停用 + 审计」同事务：审计写失败则回滚软停用，不留无审计处置
        disposed = False
        with memory_dao.transaction(mem_conn):
            if memory_dao.sleep_memory(mem_conn, memory_id, commit=False):
                reconcile_dao.insert_audit(
                    mem_conn,
                    card_id=card_id,
                    slot=slot,
                    action=ACTION_SLEEP,
                    asset_type="memory",
                    asset_id=memory_id,
                    version=version,
                    assertion_hash=assertion_hash,
                    snapshot={
                        "content_sha256": _now_hash(content),
                        "content_chars": len(content),
                        "subject": row["subject"],
                        "scope": row["scope"],
                        "scan_rowid": int(row["scan_rowid"]),
                        "scan_start_rowid": start_rowid,
                    },
                    reason=reason,
                    commit=False,
                )
                disposed = True
        if not disposed:
            stats["skipped"] += 1
            continue
        stats["slept"] += 1
        stats["audit"] += 1

    if not truncated and len(rows) >= max_items:
        # 还有下一批（LIMIT 打满）→ 从最后一条之后续查
        stats["next_cursor"] = last_rowid + 1

    if stats["next_cursor"] is not None:
        reconcile_dao.insert_audit(
            mem_conn,
            card_id=card_id,
            slot=slot,
            action=ACTION_SCAN_CURSOR,
            asset_type="scan",
            version=version,
            assertion_hash=assertion_hash,
            snapshot={
                "start_rowid": start_rowid,
                "next_rowid": stats["next_cursor"],
                "scanned": stats["scanned"],
                "chars": chars,
                "max_items": max_items,
                "max_chars": max_chars,
            },
            reason="batch_cap",
        )

    return stats


# ---------- 提炼晋升触发：新流水转待审 ----------


def _memory_eligible(memory: dict) -> bool:
    """规则 7：只对本人、非角色作用域的活跃流水对账。"""
    if str(memory.get("status") or "active") != "active":
        return False
    lifecycle = memory.get("lifecycle")
    if lifecycle not in (None, "", "active"):
        return False
    if str(memory.get("scope") or "") == "agent":
        return False
    subject = str(memory.get("subject") or "unknown").strip().lower()
    if subject.startswith("others"):
        return False
    return subject in ("self", "unknown")


def _match_card_slot(content: str, cards: list[dict]) -> tuple[dict, str, str] | None:
    """在七卡已填槽位里找第一个高置信冲突槽；找不到返回 None。"""
    for card in cards:
        card_id = str(card.get("card_id") or "")
        spec = CARD_SCHEMA.get(card_id)
        if spec is None:
            continue
        for slot, value in (card.get("slots") or {}).items():
            if slot not in (spec.get("slots") or []):
                continue
            reason = _conflict_reason(value, content, slot=slot)
            if reason is not None:
                return card, slot, reason
    return None


def reconcile_after_persist(
    new_memory_ids: list[str],
    mem_conn: sqlite3.Connection,
    cfg: dict | None,
) -> dict:
    """提炼晋升后的对账（规则 1/3）：新流水与卡槽明确冲突 → needs_review=1 + 审计。

    手动优先：卡是人写的权威断言，新提炼出来的流水不能悄悄改写它——转待审，
    由用户决定是否回写卡片（不删证据、不自动覆盖）。
    """
    stats = {
        "enabled": True, "checked": 0, "conflicts": 0,
        "needs_review": 0, "skipped": 0, "audit": 0,
    }
    if not is_enabled(cfg):
        stats["enabled"] = False
        return stats

    ids = [str(x) for x in (new_memory_ids or []) if str(x).strip()]
    if not ids:
        return stats

    max_items, max_chars = _limits(cfg)
    cards = [
        c for c in memory_card_dao.list_cards(mem_conn)
        if c.get("filled") and c.get("slots")
    ]
    if not cards:
        return stats

    chars = 0
    for memory_id in ids[:max_items]:
        memory = memory_dao.get_memory(mem_conn, memory_id)
        if not memory:
            continue
        content = str(memory.get("content") or "")
        if chars + len(content) > max_chars:
            break
        chars += len(content)
        stats["checked"] += 1
        if not _memory_eligible(memory):
            continue

        matched = _match_card_slot(content, cards)
        if matched is None:
            continue
        card, slot, reason = matched
        stats["conflicts"] += 1
        value_text = _value_text((card.get("slots") or {}).get(slot))
        assertion_hash = _assertion_hash(card["card_id"], slot, value_text)

        if reconcile_dao.find_disposition(
            mem_conn, card_id=card["card_id"], slot=slot, asset_id=memory_id,
            action=ACTION_NEEDS_REVIEW, assertion_hash=assertion_hash,
        ):
            stats["skipped"] += 1
            continue

        # 「转待审 + 审计」同事务
        disposed = False
        with memory_dao.transaction(mem_conn):
            if memory_dao.mark_needs_review(mem_conn, memory_id, commit=False):
                reconcile_dao.insert_audit(
                    mem_conn,
                    card_id=card["card_id"],
                    slot=slot,
                    action=ACTION_NEEDS_REVIEW,
                    asset_type="memory",
                    asset_id=memory_id,
                    version=int(card.get("version") or 0),
                    assertion_hash=assertion_hash,
                    snapshot={
                        "content_sha256": _now_hash(content),
                        "content_chars": len(content),
                        "subject": memory.get("subject"),
                        "scope": memory.get("scope"),
                    },
                    reason=reason,
                    commit=False,
                )
                disposed = True
        if not disposed:
            stats["skipped"] += 1
            continue
        stats["needs_review"] += 1
        stats["audit"] += 1

    return stats
