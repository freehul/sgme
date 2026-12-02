"""sgme/data/enum_alias.py：2.1 枚举口径的读侧归一（WP1 独占，其余包只 import）。

为什么需要这一层（架构 v1.1 修订，2026-11-25）：

- **route**：2.0 存量把「技能/知识候选」记成 ``skill_candidate`` / ``wiki_candidate``，
  2.1 冻结成 6 值 ``memory / wiki / skill / project / discard / constraint``（附录 E-2）。
  存量**不批量改**（改 8 千行等于把可回滚的东西一次性烧掉），改在读侧归一对齐。
- **certainty**：2.0 存量是 ``confirmed / tentative / discussing``，2.1 冻结成**有序三值**
  ``inferred < reported < confirmed``（附录 E-2）。旧值 ``tentative`` / ``discussing``
  在语义上都是「未印证」→ 归一到 ``inferred``；``confirmed`` 同名同义直接复用。
  **不新增 ``certainty_level`` 列**（架构 v1.1 变更 2：复用旧列 + 本模块归一）。

设计纪律（别改成"聪明"的版本）：

1. **零依赖**：纯常量 + 两个纯函数，不 import sqlite / config / logging。
   读路径（检索、注入、时间线、管理面）到处都要用，任何依赖都会变成循环导入源。
2. **绝不抛错**：未知值**原样返回**。老数据、外部写入、未来的新枚举值都不该让读路径炸——
   归一层的职责是"尽力对齐"，不是"数据守门"（守门在写链路与体检任务）。
3. **不做双向映射**：只有存量 → 2.1 单向；写侧一律写 2.1 值（回写旧值等于让对齐失效）。

使用示例：
    >>> route_effective("skill_candidate")
    'skill'
    >>> route_effective(None)
    'memory'
    >>> certainty_effective("tentative")
    'inferred'
    >>> certainty_effective(None) is None
    True
"""
from __future__ import annotations

# ---------- route：2.0 存量 → 2.1 六值（附录 E-2） ----------

#: 2.1 冻结的 route 六值（写侧唯一合法取值；顺序仅作文档用途）
ROUTE_VALUES: tuple[str, ...] = (
    "memory",
    "wiki",
    "skill",
    "project",
    "discard",
    "constraint",
)

#: 2.0 存量别名 → 2.1 值。``skill_candidate`` 是「提名标记」（D-36：只记指针不建候选），
#: ``wiki_candidate`` 是「该进知识库」。两者在 2.1 都收敛为归属本身。
ROUTE_ALIASES: dict[str, str] = {
    "skill_candidate": "skill",
    "wiki_candidate": "wiki",
}

#: route 为空时的语义：2.0 存量（D-67 之前入库的记忆）没有 route 列值，
#: 按「就是普通记忆」处理（检索过滤路由时 route IS NULL OR route='memory' 同款口径）。
DEFAULT_ROUTE = "memory"


def route_effective(route: str | None) -> str:
    """把任意 route 取值归一为 2.1 六值之一。

    Args:
        route: 库里的原始值，可能是 2.1 六值、2.0 别名（``skill_candidate`` /
            ``wiki_candidate``）、空值，或未来新增的未知值。

    Returns:
        2.1 口径的 route 值：别名映射后的结果；``None`` / 空串 → ``"memory"``；
        已是 2.1 六值或**未知值**原样返回（不抛错，避免老数据/新枚举炸读路径）。
    """
    if route is None:
        return DEFAULT_ROUTE
    value = route.strip()
    if not value:
        return DEFAULT_ROUTE
    return ROUTE_ALIASES.get(value, value)


# ---------- certainty：2.0 三值 → 2.1 有序三值（附录 E-2） ----------

#: 2.1 冻结的 certainty 三值，**有序**（inferred < reported < confirmed；CONFIRM 只升不降）
CERTAINTY_VALUES: tuple[str, ...] = ("inferred", "reported", "confirmed")

#: 2.0 存量 → 2.1 值。``tentative``（含糊/未确认）与 ``discussing``（讨论中）在语义上
#: 都属「未印证」；``probable`` 是文档里出现过的第四种写法，同归 ``inferred``。
#: ``confirmed`` 同名同义 → 不写进映射（原样返回即正确）。
#: ``stated`` 是 v029 起提示词侧的新输入（用户明确说出）→ ``reported``（T-471）；
#: 正常写侧已在 l2_extraction 归一到 reported，这里兜历史/旁路写入值。
CERTAINTY_ALIASES: dict[str, str] = {
    "tentative": "inferred",
    "discussing": "inferred",
    "probable": "inferred",
    "stated": "reported",
}


def certainty_effective(v: str | None) -> str | None:
    """把任意 certainty 取值归一为 2.1 有序三值之一。

    Args:
        v: 库里的原始值，可能是 2.1 三值、2.0 存量（``tentative`` / ``discussing`` /
            ``probable``）、空值，或未知值。

    Returns:
        2.1 口径值：别名映射后的结果；``None`` / 空串 → ``None``（= 未知，不参与比较，
        也不许被当成 ``inferred`` 参与「升级」判断）；已是 2.1 三值或**未知值**原样返回。
    """
    if v is None:
        return None
    value = v.strip()
    if not value:
        return None
    return CERTAINTY_ALIASES.get(value, value)
