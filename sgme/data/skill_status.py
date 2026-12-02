"""data/skill_status.py：技能生命周期五态 + 迁移表（T-477）。

设计总纲「Skill 状态机」：

    candidate ──(≥3 次不同任务成功 + 无失败反例)──> verified ──(人审)──> approved
        └────────────────(出现失败反例)────────────────> rejected
                                                          approved ──(退役)──> deprecated

与 2.0 存量的关系
-----------------
- ``active``：建表默认值 / 2.0 存量在役态，**不是五态之一**，但必须继续合法；
  存量技能可显式进入状态机（active → candidate/verified/...），也可被软删
  （active → deprecated）。
- ``tombstone``：改名/废弃墓碑（T-401/402），只允许恢复为 active。

检索可见性（D-89）
------------------
``RETRIEVABLE_STATUSES = active / verified / approved``；``candidate`` 是自动写入的
草稿、``rejected`` 是失败反例件——两者默认不进检索/列表；``deprecated`` / ``tombstone``
本来就排除。``is_retrievable`` 是读侧单点口径，SQL 侧用 ``RETRIEVABLE_SQL`` 保持同源。

本模块是**叶子**：零内部依赖（data 层与 skills 层共用，防循环）。
"""

from __future__ import annotations

# ---------- 状态常量 ----------

STATUS_ACTIVE = "active"
STATUS_CANDIDATE = "candidate"
STATUS_VERIFIED = "verified"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_DEPRECATED = "deprecated"
STATUS_TOMBSTONE = "tombstone"

#: 全部合法取值（白名单；frontmatter / DAO / 端点共用同一份）
VALID_STATUSES: tuple[str, ...] = (
    STATUS_ACTIVE,
    STATUS_CANDIDATE,
    STATUS_VERIFIED,
    STATUS_APPROVED,
    STATUS_REJECTED,
    STATUS_DEPRECATED,
    STATUS_TOMBSTONE,
)

#: 检索/列表可见（在役）——草稿与失败件不在内
RETRIEVABLE_STATUSES: tuple[str, ...] = (
    STATUS_ACTIVE,
    STATUS_VERIFIED,
    STATUS_APPROVED,
)

#: 草稿（自动写入待验证）
DRAFT_STATUSES: tuple[str, ...] = (STATUS_CANDIDATE,)

#: 退役/失败件（检索与列表一概不返回）
INACTIVE_STATUSES: tuple[str, ...] = (
    STATUS_REJECTED,
    STATUS_DEPRECATED,
    STATUS_TOMBSTONE,
)

#: 读侧 SQL 谓词片段（列名由调用方给；值必须是本模块常量，不得拼外部输入）
RETRIEVABLE_SQL_VALUES: str = ", ".join(f"'{s}'" for s in RETRIEVABLE_STATUSES)

# ---------- 迁移表 ----------
# 设计口径：
# - candidate：验证通过 → verified；失败反例 → rejected；直接退役 → deprecated
# - verified：人审通过 → approved；失败反例/撤销 → rejected
# - approved：退役 → deprecated；发现失败反例 → rejected
# - rejected：复审可回 candidate（重走验证）；也可直接退役 → deprecated
# - active（2.0 存量）：可进入状态机任一态，也可软删/墓碑
# - deprecated：恢复 → active
# - tombstone：恢复 → active
STATUS_TRANSITIONS: dict[str, frozenset[str]] = {
    STATUS_CANDIDATE: frozenset({STATUS_VERIFIED, STATUS_REJECTED, STATUS_DEPRECATED}),
    STATUS_VERIFIED: frozenset({STATUS_APPROVED, STATUS_REJECTED}),
    STATUS_APPROVED: frozenset({STATUS_DEPRECATED, STATUS_REJECTED}),
    STATUS_REJECTED: frozenset({STATUS_CANDIDATE, STATUS_DEPRECATED}),
    STATUS_ACTIVE: frozenset(
        {
            STATUS_CANDIDATE,
            STATUS_VERIFIED,
            STATUS_APPROVED,
            STATUS_REJECTED,
            STATUS_DEPRECATED,
            STATUS_TOMBSTONE,
        }
    ),
    STATUS_DEPRECATED: frozenset({STATUS_ACTIVE}),
    STATUS_TOMBSTONE: frozenset({STATUS_ACTIVE}),
}


def normalize_status(status: str | None) -> str:
    """归一状态值（strip + lower）；空值按 active（建表默认，存量语义）。"""
    s = str(status or "").strip().lower()
    return s or STATUS_ACTIVE


def validate_status(status: str | None) -> str:
    """校验状态取值；非法 → ``ValueError``（不静默回落，写侧宁可报错）。"""
    s = normalize_status(status)
    if s not in VALID_STATUSES:
        raise ValueError(f"非法技能状态: {status!r}（合法值: {list(VALID_STATUSES)}）")
    return s


def is_retrievable(status: str | None) -> bool:
    """状态是否在检索/列表可见（草稿 / rejected / deprecated / tombstone → False）。"""
    return normalize_status(status) in RETRIEVABLE_STATUSES


def allowed_transitions(current: str | None) -> frozenset[str]:
    """当前状态的合法目标集合（未知状态按 active 的宽松表处理）。"""
    cur = normalize_status(current)
    return STATUS_TRANSITIONS.get(cur, STATUS_TRANSITIONS[STATUS_ACTIVE])


def can_transition(current: str | None, new: str | None) -> bool:
    """判断 ``current → new`` 是否合法；同值视为幂等合法（no-op）。"""
    cur, nxt = normalize_status(current), normalize_status(new)
    if cur == nxt:
        return True
    return nxt in allowed_transitions(cur)


def validate_transition(current: str | None, new: str | None) -> str:
    """校验状态迁移；非法 → ``ValueError``（DAO/端点统一调用）。

    返回归一后的目标状态，便于调用方直接落库。
    """
    cur, nxt = normalize_status(current), validate_status(new)
    if cur == nxt:
        return nxt
    if nxt not in allowed_transitions(cur):
        raise ValueError(
            f"非法技能状态迁移: {cur} → {nxt}"
            f"（允许: {sorted(allowed_transitions(cur))}）"
        )
    return nxt
