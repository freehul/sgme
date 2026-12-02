"""召回加固：幂律有效期放大 + TTL 处置审计（D-73，2026-11-01）。

设计决策 D-73（`SGME2.0-设计方案-V1.0.md`）：记忆被检索/注入命中越多
（recall_count 越大），有效期按幂律放大——热度即生命力，常被消费的记忆
不应机械地按同一 TTL 过期出池；上限 3×，防「滚雪球式永生」。

- ``compute_ttl_multiplier``：纯计算。系数 = 1 + min(cap-1,
  log(1+recall_count)/log(base) * coefficient)；默认 coefficient=0.5、
  base=2、cap=3.0。单调递增、有上限；recall_count<=0 归一（1.0）。
- ``apply_recall_aging``：读 memory_stats.recall_count 与 memories.memory_type，
  返回放大后的 ttl_days。``forget_request`` 类型**豁免**（永不放大）——
  「用户要求遗忘」的清理指令若被「记得要去删」这个动作本身续命，
  被遗忘的信息就会赖在池里不走，违背遗忘语义。
- ``ensure_ttl_disposition_table`` / ``record_disposition``：审计表
  ttl_disposition 逐次记录 TTL 处置（过期判定/续期/锚定/休眠/归档），
  供 Dream 日报与运维排查回溯「每条记忆为何活/为何死」。

## 2026-12-02 标定（生产只读快照 tmp/audit_212/memory_snapshot.db）

active 7,071 条中 1,116 条有 recall_count（15.78%）：p50=1、p75/p90=7、
p99=8、max=14。按两个分位锚点反解：
- p50=1 → 1.5×：c = 0.5 / log2(2) = 0.5
- p90=7 → 2.5×：c = 1.5 / log2(8) = 0.5
max=14 → 1+0.5×log2(15)=2.953 < 3.0；cap 在快照 0 条触发，只作防永生上限。
结论：保留 coefficient=0.5 / base=2 / cap=3.0（标定报告
`docs/eval/D-50-D-73-标定报告-20261202.md`）。

边界：快照 max=14 是重建后统计被截断的结果（2026-10-30 旧分布 max=541），
cap 的尾部行为无法在本快照验证；30 天后统计抬升需复标。

边界：本模块只计算与审计，**不写 memories 表**——放大结果如何落库、
何时与 dream._mark_expired_ttl 联动，由接线方负责（职责分离）。
"""
from __future__ import annotations

import logging
import math
import sqlite3
from datetime import UTC, datetime

logger = logging.getLogger("sgme.engine.recall_aging")

#: D-73 标定后的默认参数（2026-12-02，生产只读快照）
DEFAULT_COEFFICIENT = 0.5
DEFAULT_BASE = 2.0
DEFAULT_CAP = 3.0

#: 标定来源与日期（verify_decisions 的存在性断言用；改参数必须同批改这里）
CALIBRATION = {
    "date": "2026-12-02",
    "source": "tmp/audit_212/memory_snapshot.db",
    "n_active": 7071,
    "n_with_stats": 1116,
    "p50": 1,
    "p90": 7,
    "max": 14,
    "note": "p50/p90 锚点反解 coefficient=0.5；cap 在快照 0 条触发，仅作安全上限",
}

# forget_request 豁免判定依据的 memory_type 值（memories.memory_type）
_FORGET_REQUEST_TYPE = "forget_request"


def resolve_params(cfg: dict | None) -> dict:
    """从运行时配置读 D-73 参数（``ttl.recall_aging``），缺省回落标定默认值。

    只接受正数且 base>1；非法值一律回落默认，不猜用户意图。
    """
    base_cfg = {
        "coefficient": DEFAULT_COEFFICIENT,
        "base": DEFAULT_BASE,
        "cap": DEFAULT_CAP,
    }
    if not isinstance(cfg, dict):
        return base_cfg
    node = ((cfg.get("ttl") or {}).get("recall_aging") or {}) if isinstance(cfg.get("ttl"), dict) else {}
    if not isinstance(node, dict):
        return base_cfg
    for key in ("coefficient", "base", "cap"):
        if key not in node:
            continue
        try:
            val = float(node[key])
        except (TypeError, ValueError):
            continue
        if key == "coefficient" and val > 0.0:
            base_cfg[key] = val
        elif key == "base" and val > 1.0:
            base_cfg[key] = val
        elif key == "cap" and val >= 1.0:
            base_cfg[key] = val
    return base_cfg

# ttl_disposition 合法处置集（契约固定五值；大小写敏感，不静默纠错）
VALID_DISPOSITIONS = frozenset({"valid_expired", "renewed", "anchor", "sleeping", "archived"})

# 审计表 DDL（IF NOT EXISTS 幂等；照 db.py 独立 DDL 常量先例，不进 MEMORY_DDL）
TTL_DISPOSITION_DDL = """
CREATE TABLE IF NOT EXISTS ttl_disposition(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  memory_id TEXT,
  disposition TEXT,
  m_score REAL,
  renew_count INTEGER,
  old_expire_at TEXT,
  new_expire_at TEXT,
  created_at TEXT
);
"""


def _now_iso() -> str:
    """UTC ISO 8601 时间戳（对齐 memory_stats_dao._now_iso 口径）。"""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_ttl_multiplier(
    recall_count: int,
    cap: float = DEFAULT_CAP,
    coefficient: float = DEFAULT_COEFFICIENT,
    base: float = DEFAULT_BASE,
) -> float:
    """幂律放大系数：命中越多放大越大，封顶 cap。

    公式：``1 + min(cap - 1, ln(1+recall_count)/ln(base) * coefficient)``。
    默认参数（2026-12-02 按快照 p50/p90 锚点标定）：coefficient=0.5、base=2、
    cap=3.0。锚点：n=0→1.0、n=1→1.5、n=3→2.0、n=7→2.5、n=14→2.953、
    n≥15→3.0（默认 cap）。

    Args:
        recall_count: 累计命中次数（memory_stats.recall_count；<=0 视为未命中）。
        cap: 放大上限（默认 3.0）；cap=1.0 时恒为 1.0（min 项归零）。
        coefficient: 幂律系数（默认 0.5，须 >0）。
        base: 对数底数（默认 2.0，须 >1）。

    Returns:
        float 放大系数，范围 [1.0, cap]，单调递增。
    """
    if recall_count <= 0:
        return 1.0
    try:
        coef = float(coefficient)
        b = float(base)
        top = float(cap)
    except (TypeError, ValueError):
        coef, b, top = DEFAULT_COEFFICIENT, DEFAULT_BASE, DEFAULT_CAP
    if coef <= 0 or b <= 1.0 or top < 1.0:
        coef, b, top = DEFAULT_COEFFICIENT, DEFAULT_BASE, DEFAULT_CAP
    grow = math.log(1.0 + recall_count) / math.log(b) * coef
    return 1.0 + min(top - 1.0, grow)


def apply_recall_aging(conn: sqlite3.Connection, memory_id: str, base_ttl_days: int) -> dict:
    """按召回热度计算放大后的有效期（只计算，不落库）。

    Args:
        conn: memory.db 连接（memories 与 memory_stats 同库）。
        memory_id: 记忆 id。
        base_ttl_days: 基础有效期（天；通常取 memories.ttl_days 当前值）。

    Returns:
        普通记忆：``{"ttl_days": int, "multiplier": float, "exempt": False}``；
        forget_request：``{"ttl_days": base_ttl_days, "multiplier": 1.0,
        "exempt": True, "reason": "forget_request"}``。
        memories 无此行或从未被命中（无 memory_stats 行）→ 倍率 1.0 原样返回。
    """
    # memory_type 决定豁免与否（memories 无此行 → memory_type 为 None → 不豁免）
    row = conn.execute(
        "SELECT memory_type FROM memories WHERE memory_id = ?", (memory_id,)
    ).fetchone()
    memory_type = row["memory_type"] if row is not None else None

    if memory_type == _FORGET_REQUEST_TYPE:
        logger.debug("recall_aging 豁免：memory_id=%s (forget_request)", memory_id)
        return {"ttl_days": base_ttl_days, "multiplier": 1.0, "exempt": True,
                "reason": "forget_request"}

    stats = conn.execute(
        "SELECT recall_count FROM memory_stats WHERE memory_id = ?", (memory_id,)
    ).fetchone()
    recall_count = int(stats["recall_count"] or 0) if stats is not None else 0

    multiplier = compute_ttl_multiplier(recall_count)
    return {
        "ttl_days": int(base_ttl_days * multiplier),  # int 截断：宁短勿长
        "multiplier": multiplier,
        "exempt": False,
    }


def ensure_ttl_disposition_table(conn: sqlite3.Connection) -> None:
    """建 ttl_disposition 审计表（CREATE TABLE IF NOT EXISTS，重复建无害）。"""
    conn.executescript(TTL_DISPOSITION_DDL)
    conn.commit()


def record_disposition(
    conn: sqlite3.Connection,
    memory_id: str,
    disposition: str,
    old_expire_at: str | None,
    new_expire_at: str | None,
    m_score: float = 0.0,
    renew_count: int = 0,
    reason: str | None = None,
) -> None:
    """写一条 TTL 处置审计（谁因何被判定为何种去向，逐次留痕）。

    Args:
        conn: memory.db 连接。
        memory_id: 处置的记忆 id。
        disposition: 处置类型，必须是 VALID_DISPOSITIONS 之一
            （valid_expired/renewed/anchor/sleeping/archived），其他值抛 ValueError。
        old_expire_at: 处置前过期时刻（ISO；可 None）。
        new_expire_at: 处置后过期时刻（ISO；可 None）。
        m_score: 记忆活跃度分（M 分；缺省 0.0）。
        renew_count: 累计续期次数（缺省 0）。
        reason: 处置来源（D-73 召回加固记 'recall_reinforced'；D-52 五档留空）。

    Raises:
        ValueError: disposition 不在合法集合内（含大小写不符）。
    """
    if disposition not in VALID_DISPOSITIONS:
        raise ValueError(
            f"非法 disposition: {disposition!r}（合法值：{sorted(VALID_DISPOSITIONS)}）"
        )
    # 写前确保表就绪（幂等；调用方漏调 ensure 时兜底，避免审计静默丢失）
    ensure_ttl_disposition_table(conn)
    conn.execute(
        """
        INSERT INTO ttl_disposition
          (memory_id, disposition, reason, m_score, renew_count,
           old_expire_at, new_expire_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (memory_id, disposition, reason, float(m_score), int(renew_count),
         old_expire_at, new_expire_at, _now_iso()),
    )
    conn.commit()
