# -*- coding: utf-8 -*-
"""engine/route_guard.py：L2 提取后的零 LLM 后置守卫（A 组规则层，2026-11-28）。

定位
----
SGME 2.1 判据表要求「分流」：人 → 记忆池、技术/知识 → wiki、方法 → skill、
一次性状态与环境事实不该进长期库。实测（heldout2 人工判读）显示小模型在
**三类边界**上稳定出错，而这三类恰好是字符级规则可判的——把它们交给模型学
是浪费样本，改用规则拦：

===============  ============================================  ==================
规则             判据（字段齐备才判，缺则空转放行）              命中去向
===============  ============================================  ==================
R1 agent_scope   筛 ``scope=agent`` 但当前会话**没有** active_role  丢弃（无角色会话的
                 ——角色会话之外不存在「助手自述」这类长期记忆      助手自述不是长期记忆）
R2 env_fact      硬件/设备/路径/安装状态词 + 拥有或部署动词        丢弃（应进环境卡，
                 （「用户有 RTX 4080S」「本机装在 D:\\AI」）        不进记忆池）
R3 transient     时间锚或状态词 + 数值快照 + 无长期判据            丢弃（一次性运维观察：
                 （「当前 up 11 天」「5 failed / 0 banned」）      此刻状态不是事实）
===============  ============================================  ==================

三档模式（``refine.route_guard.mode``）：

- ``off``：完全不判（零开销）；
- ``shadow``（默认）：照判但**不改写结果**，只计数 + 抽样日志——先用真实数据
  量精确率，达标再切强制（与 ``route_rules.decide_route`` 影子期同一套纪律）；
- ``enforce``：命中即丢，丢弃数计入 ``dropped_*`` 统计（A-4 定案：丢弃+计数，
  不许静默）。

硬约束
------
1. **绝不抛异常**：任何内部错误一律按「放行」处理——守卫是旁路，不许打断提炼；
2. **字段存在性空转**（A-1）：缺 ``type`` / ``scope`` / 正文即放行，不靠猜；
3. **不删原逻辑**：本模块只做「拦或不拦」，不改写单元的 type/scope/route。
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

#: 规则名 → 稳定标识（写进统计与日志，改名等于破坏历史可比性）
R_AGENT = "agent_scope_without_role"
R_ENV = "env_fact_to_card"
R_TRANSIENT = "transient_state"

ALL_RULES: tuple[str, ...] = (R_AGENT, R_ENV, R_TRANSIENT)
MODES: tuple[str, ...] = ("off", "shadow", "enforce")

# ---------- R2 环境事实 ----------
# 硬件/设备/路径标识（强特征，缺了就不判环境）
_ENV_TOKEN = re.compile(
    r"(RTX\s?\d|GTX\s?\d|显存|显卡|DDR\d|主板|CPU\s?\d|"
    r"[A-Z]:[\\/]|安装目录|盘符|"
    r"\bNAS\b|飞牛|fnOS|群晖|"
    r"本机|这台机器|主机名|公网\s?IP|内网\s?IP|端口\s?\d{2,5})"
)
# 拥有 / 安装 / 部署动词：把「用户有婚姻」与「用户有 RTX 4080S」分开
_ENV_POSSESS = re.compile(
    r"(有|拥有|装了|装在|已装|安装|部署在|运行在|配了|配置为|接入|挂载在|形态为|为)"
)
# 约束/规则语气：这类句子是「允许干什么」，不是环境事实——R2 必须放过
_CONSTRAINT_TONE = re.compile(r"(仅限|禁止|不得|必须|允许|授权|铁律|规则|一律|只允许)")
#: R2 的邻近窗口：环境标识与拥有动词必须挨得足够近，避免长句里远距离误配
_ENV_WINDOW = 24


def _near_env(text: str) -> bool:
    """环境标识与拥有动词在窗口内相邻出现才算环境事实（防远距离误配）。"""
    tokens = [m.start() for m in _ENV_TOKEN.finditer(text)]
    if not tokens:
        return False
    poss = [m.start() for m in _ENV_POSSESS.finditer(text)]
    if not poss:
        return False
    for t in tokens:
        for p in poss:
            if abs(t - p) <= _ENV_WINDOW:
                return True
    return False

# ---------- R3 一次性状态 ----------
_TIME_ANCHOR = re.compile(
    r"(当前|目前|此刻|现在|刚刚|本次|今天|今日|昨天|昨晚|今早|上午|下午|晚上|"
    r"\d{4}-\d{2}-\d{2}|\d{1,2}:\d{2})"
)
_SNAPSHOT = re.compile(
    r"(up\s?\d+\s?(天|小时)|负载\s?\d|\d+\s?failed|\d+\s?条|\d+\s?次|"
    r"\d+(\.\d+)?\s?%|耗时\s?\d|延迟\s?\d|\d+\s?ms|\d+\s?个|\d+/\d+)"
)
_STATE_WORD = re.compile(
    r"(正常|异常|偏高|抖动|停机|已停|停了|停运|离线|告警|误报|已达|达标|清零|剩余|"
    r"已落库|写库完成|暂无|为空|待确认|待评审)"
)
# 长期判据：命中即**不**当作一次性状态（这些是在描述规律/设计，不是此刻快照）
_LONGTERM = re.compile(r"(应|必须|规则|规范|原则|设计|架构|机制|原理|流程|定义|指的是|属于|包含|组成|分为)")

#: 统计（进程内累计；reset_guard_stats 清零）
_STATS: dict[str, int] = {}
_STATS_LOCK = threading.Lock()

_CFG_CACHE: dict[str, Any] = {"at": 0.0, "mode": "shadow", "rules": dict.fromkeys(ALL_RULES, True)}
_CFG_TTL = 60.0


def _bump(key: str, n: int = 1) -> None:
    with _STATS_LOCK:
        _STATS[key] = _STATS.get(key, 0) + n


def guard_stats() -> dict[str, int]:
    """当前进程内的守卫计数（``checked`` / ``dropped`` / ``dropped_<rule>`` / ``error``）。"""
    with _STATS_LOCK:
        return dict(_STATS)


def reset_guard_stats() -> None:
    with _STATS_LOCK:
        _STATS.clear()


def _read_cfg() -> tuple[str, dict[str, bool]]:
    """读 ``refine.route_guard`` 配置（60 秒缓存；读失败回落 shadow 全开）。"""
    now = time.time()
    if now - float(_CFG_CACHE["at"]) < _CFG_TTL:
        return str(_CFG_CACHE["mode"]), dict(_CFG_CACHE["rules"])
    mode, rules = "shadow", dict.fromkeys(ALL_RULES, True)
    try:
        from sgme.config import load_config  # 局部导入：避免循环依赖

        cfg = (load_config() or {}).get("refine") or {}
        rg = cfg.get("route_guard") or {}
        m = str(rg.get("mode") or "shadow").strip().lower()
        if m in MODES:
            mode = m
        raw = rg.get("rules") or {}
        for name in ALL_RULES:
            if name in raw:
                rules[name] = bool(raw[name])
    except Exception as e:  # noqa: BLE001——配置读失败按默认，绝不抛
        logger.debug("route_guard 配置读取失败（按 shadow 全开）: %s", e)
    _CFG_CACHE.update({"at": now, "mode": mode, "rules": rules})
    return mode, rules


def _text(item: dict) -> str:
    """取正文：兼容 2.0 单元（main_event.content）与扁平结构（content）。"""
    if not isinstance(item, dict):
        return ""
    main = item.get("main_event")
    if isinstance(main, dict) and str(main.get("content") or "").strip():
        return str(main.get("content")).strip()
    return str(item.get("content") or "").strip()


def _hit(rule: str, text: str, item: dict) -> bool:
    """单条规则的判据；异常由调用方兜住。"""
    if rule == R_AGENT:
        scope = str(item.get("scope") or "").strip().lower()
        return scope == "agent"
    if rule == R_ENV:
        if _CONSTRAINT_TONE.search(text):
            return False  # 约束/允许类句子归 constraint，不是环境事实
        return _near_env(text)
    if rule == R_TRANSIENT:
        if _LONGTERM.search(text):
            return False
        has_anchor = bool(_TIME_ANCHOR.search(text))
        has_snapshot = bool(_SNAPSHOT.search(text))
        has_state = bool(_STATE_WORD.search(text))
        # 一次性状态的判据：有「此刻」的时间/状态语气 + 有数值快照；
        # 或时间锚+状态词同时出现（「今天巡检：进程已停」这种没有数字也算）。
        return (has_snapshot and (has_anchor or has_state)) or (has_anchor and has_state)
    return False


def _active_role_or_none(active_role: Any = None) -> tuple[str | None, bool]:
    """返回 (角色 id, 是否已判定)。显式传入优先，否则读服务端当前角色。"""
    if active_role is not None:
        return (str(active_role) or None), True
    try:
        from sgme.care.roles import get_active_role

        return get_active_role(), True
    except Exception as e:  # noqa: BLE001——读不到角色就不判 R1（空转），绝不抛
        logger.debug("route_guard 读 active_role 失败（R1 空转）: %s", e)
        return None, False


def guard_unit(
    item: dict,
    *,
    active_role: Any = None,
    mode: str | None = None,
    rules: dict[str, bool] | None = None,
) -> tuple[bool, str | None]:
    """判定一条单元是否该被拦下。

    Args:
        item: 解析后的单元（2.0 结构或扁平结构均可）。
        active_role: 当前会话角色 id；``None`` 表示「未显式给」→ 现场读配置。
            读不到时 R1 空转（宁放不误杀）。
        mode: 覆盖配置的 ``off/shadow/enforce``；``None`` 走配置。
        rules: 覆盖配置的规则开关。

    Returns:
        ``(keep, rule)``：``keep=False`` 表示按当前模式应丢弃，``rule`` 为命中的规则名
        （未命中为 ``None``）。**注意**：``shadow`` 模式下即便命中，``keep`` 仍可能为
        True——是否丢由 ``decide()`` 统一决定，本函数只回答「命中与否」。

    不抛异常：任何内部错误按「放行」处理。
    """
    try:
        cfg_mode, cfg_rules = _read_cfg()
        mode = (mode or cfg_mode).strip().lower()
        rules = {**cfg_rules, **(rules or {})}
        if mode == "off":
            return (True, None)

        text = _text(item)
        if not text:
            return (True, None)  # 字段存在性空转
        _bump("checked")

        role, role_known = _active_role_or_none(active_role)
        for rule in ALL_RULES:
            if not rules.get(rule, True):
                continue
            if rule == R_AGENT:
                if not role_known or role:
                    continue  # 角色不明或确有角色 → R1 不适用
            if _hit(rule, text, item):
                _bump(f"hit_{rule}")
                return (False, rule)
        return (True, None)
    except Exception as e:  # noqa: BLE001——守卫绝不打断提炼
        _bump("error")
        logger.debug("route_guard 判定异常（放行）: %s", e)
        return (True, None)


def decide(item: dict, *, active_role: Any = None) -> tuple[bool, str | None]:
    """按配置模式执行守卫：返回 ``(keep, reason)``，``keep=False`` 表示真的丢弃。

    ``shadow`` 模式下命中只计数与抽样日志，返回 ``(True, None)``——保持线上行为
    不变，用于量精确率；``enforce`` 下命中返回 ``(False, reason)`` 并计入
    ``dropped`` / ``dropped_<rule>``。
    """
    try:
        mode, _rules = _read_cfg()
        keep, rule = guard_unit(item, active_role=active_role, mode=mode)
        if keep or rule is None:
            return (True, None)
        if mode == "enforce":
            _bump("dropped")
            _bump(f"dropped_{rule}")
            return (False, rule)
        _bump("would_drop")
        _bump(f"would_drop_{rule}")
        logger.debug("route_guard 影子命中（未丢弃）rule=%s text=%.60s", rule, _text(item))
        return (True, None)
    except Exception as e:  # noqa: BLE001
        _bump("error")
        logger.debug("route_guard decide 异常（放行）: %s", e)
        return (True, None)
