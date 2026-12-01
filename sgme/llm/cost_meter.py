"""llm/cost_meter.py：单次 LLM 调用 → 成本看板的便利记账（D-63 补全）。

职责边界（与 ``engine/cost_meter.py`` 分工，勿混）：
- ``engine/cost_meter.py``：**批次视角**——refine_runs 行抽取 + 历史回填；
- 本模块：**单次调用视角**——``llm.chain.call_with_fallback`` 返回的 usage dict
  直接记入 ``llm_usage_daily``，供没有 refine_runs 行的调用点（care/answer/
  evolve 等）一行接入。

D-63 台账自注「care/answer/evolve 等 5+ 处 LLM 调用不入账」——这些调用点此前
拿到 usage 后直接丢弃，看板低估。接线时只在此处做记账元组拼装，调用点保持
「LLM 调用 → 一行记账」形态。

旁路铁律（同 ``refine_dao.RefineRunRecorder.finish`` 的记账分支）：记账失败
只 WARNING，**永不向上抛**——成本计量是观测，不得影响主功能结果。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("sgme.llm.cost_meter")


def _today_utc() -> str:
    """记账日（UTC ``YYYY-MM-DD``，与 refine 的 finished_at 前 10 位同口径）。"""
    return datetime.now(UTC).date().isoformat()


def _open_ledger_conn() -> sqlite3.Connection:
    """打开账本所在库（memory.db）的短连接。

    llm_usage_daily 属 memory.db（v0.7 三库拆分：账本随记忆库），无既有连接可
    复用时按 ``config.DATA_DIR`` 打开——一行 UPSERT 用完即关，不改 schema 版本。
    """
    from sgme import config as sgme_config

    path = Path(sgme_config.DATA_DIR) / "memory.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    # busy_timeout 与 db._connect 同口径：提炼持写锁时等待而非立刻 locked
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def record_call_usage(
    provider: str,
    stage: str,
    usage: Any,
    *,
    conn: sqlite3.Connection | None = None,
    model: str | None = None,
) -> bool:
    """把一次 ``call_with_fallback`` 的 usage 记入 ``llm_usage_daily``。

    - ``usage`` 非 dict，或 prompt/completion tokens 均缺失 → 不记账、不建表
      （rule 兜底与测试 mock 不虚增调用数）
    - tokens 为 None 归 0（调用次数仍要记，防调用数漏计）
    - day = 记账时刻的 UTC 日期；model 缺省回退 provider（与批次记账同口径）
    - ``conn=None`` → 按 ``config.DATA_DIR/memory.db`` 开短连接
    - **永不抛**：任何异常只 WARNING 并返回 False（旁路铁律）
    - 返回是否真正写入（供观测/测试）
    """
    try:
        if not isinstance(usage, dict):
            return False
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        if prompt_tokens is None and completion_tokens is None:
            return False
        provider_name = str(provider or "unknown")
        own_conn = conn is None
        ledger = _open_ledger_conn() if own_conn else conn
        try:
            from sgme.data import llm_usage_dao

            llm_usage_dao.ensure_table(ledger)
            llm_usage_dao.record_usage(
                ledger,
                day=_today_utc(),
                provider=provider_name,
                model=str(model or provider_name),
                stage=stage,
                prompt_tokens=int(prompt_tokens or 0),
                completion_tokens=int(completion_tokens or 0),
            )
        finally:
            if own_conn:
                ledger.close()
        return True
    except Exception as exc:  # noqa: BLE001
        # 账本是旁路：任何异常只 WARNING，绝不向上阻塞主功能
        logger.warning(
            "LLM 用量记账失败（stage=%s provider=%s）: %s", stage, provider, exc,
        )
        return False
