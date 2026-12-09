# -*- coding: utf-8 -*-
"""data/route_shadow_dao.py：`decide_route` 影子观察的按日聚合读写（T-511🔴-2）。

背景（审查 2026-12-09）
----------------------
`engine/routing.py` 的 `_shadow_compare` 算出 ``shadow_total / shadow_agree /
shadow_mismatch`` 后返回，但唯一调用方 ``pipeline._dispatch_after_persist_safe``
**丢弃了返回值**，全仓没有任何落点——于是设计文档写死的前置门槛
「shadow 不一致率 <10% 连续 3 天」（`engine/routing.py:141-142`）无法计算。

本模块把三计数按 UTC 自然日累加进 ``route_shadow_daily``（见 `data/db.py`
的 ``ROUTE_SHADOW_DDL``），并提供门槛判定口径：

- 单日口径：``mismatch_rate = mismatch / total``（total=0 时返回 None，不参与判定）
- 达标口径：**连续 N 天**每天 ``total >= min_total`` 且 ``mismatch_rate < threshold``；
  缺任一天、或某天样本不足、或某天不达标 → 整段不达标（从最近一天往前数）。

纪律
----
- 只做读写，不做判定以外的业务动作；不抛业务异常给调用方（调用方是提炼旁路）。
- ``total/agree/mismatch`` 由调用方保证一致（agree + mismatch == total）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

#: 表名（与 db.ROUTE_SHADOW_DDL 一致）
TABLE = "route_shadow_daily"


def _utc_day(day: str | None = None) -> str:
    """返回 UTC 自然日 ``YYYY-MM-DD``；传入则原样校验后返回。"""
    if day:
        return str(day).strip()
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def bump(
    conn: sqlite3.Connection,
    *,
    total: int,
    agree: int,
    mismatch: int,
    day: str | None = None,
    now: str | None = None,
) -> dict[str, Any] | None:
    """把一次影子对比的计数累加进当天（upsert）。返回当天整行；无增量返回 None。

    幂等性靠「累加」而非「覆盖」：同一文件重复提炼会重复累加，这与观察期语义一致
    （每次分发都是一次采样）；调用方应只在 ``total > 0`` 时调用，避免写入空行。
    """
    t = int(total or 0)
    if t <= 0:
        return None
    a = max(0, int(agree or 0))
    m = max(0, int(mismatch or 0))
    d = _utc_day(day)
    ts = now or _utc_now()
    conn.execute(
        f"INSERT INTO {TABLE} (day, total, agree, mismatch, updated_at) "
        "VALUES (?,?,?,?,?) "
        "ON CONFLICT(day) DO UPDATE SET "
        "  total = total + excluded.total, "
        "  agree = agree + excluded.agree, "
        "  mismatch = mismatch + excluded.mismatch, "
        "  updated_at = excluded.updated_at",
        (d, t, a, m, ts),
    )
    conn.commit()
    return get_day(conn, d)


def get_day(conn: sqlite3.Connection, day: str) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT * FROM {TABLE} WHERE day = ?", (str(day),)).fetchone()
    return dict(row) if row is not None else None


def recent(conn: sqlite3.Connection, days: int = 7) -> list[dict[str, Any]]:
    """最近 N 天（按 day 倒序），含 rate 派生字段。"""
    n = max(1, int(days or 7))
    rows = conn.execute(
        f"SELECT * FROM {TABLE} ORDER BY day DESC LIMIT ?", (n,)
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        row = dict(r)
        row["mismatch_rate"] = _rate(row)
        out.append(row)
    return out


def _rate(row: dict[str, Any]) -> float | None:
    t = int(row.get("total") or 0)
    if t <= 0:
        return None
    return round(int(row.get("mismatch") or 0) / t, 4)


def mismatch_rate(conn: sqlite3.Connection, day: str | None = None) -> float | None:
    """单日不一致率；当天无样本返回 None（**不当作 0**）。"""
    row = get_day(conn, _utc_day(day))
    return _rate(row) if row else None


def consecutive_ok(
    conn: sqlite3.Connection,
    *,
    days: int = 3,
    threshold: float = 0.10,
    min_total: int = 30,
    today: str | None = None,
) -> dict[str, Any]:
    """判定「连续 N 天 shadow 不一致率 < threshold 且日样本 >= min_total」是否达标。

    从 ``today``（缺省今天）**往前**逐日检查，遇到以下任一情况立即判不达标：
    - 该日无记录（观察期断档 → 不认，必须连续）
    - 该日 ``total < min_total``（样本不足，比率不可信）
    - 该日 ``mismatch / total >= threshold``

    Returns:
        ``{ok, days_checked, threshold, min_total, series: [{day,total,mismatch,rate,verdict}]}``
        —— ``series`` 供人工复核，``verdict`` ∈ ``ok / short_sample / over_threshold / missing``。
    """
    d0 = _utc_day(today)
    series: list[dict[str, Any]] = []
    ok = True
    for i in range(max(1, int(days))):
        d = (datetime.strptime(d0, "%Y-%m-%d") - timedelta(days=i)).strftime("%Y-%m-%d")
        row = get_day(conn, d)
        if row is None:
            series.append({"day": d, "total": 0, "mismatch": 0, "rate": None, "verdict": "missing"})
            ok = False
            continue
        t = int(row.get("total") or 0)
        m = int(row.get("mismatch") or 0)
        rate = round(m / t, 4) if t else None
        if t < int(min_total):
            verdict = "short_sample"
            ok = False
        elif rate is not None and rate >= float(threshold):
            verdict = "over_threshold"
            ok = False
        else:
            verdict = "ok"
        series.append({"day": d, "total": t, "mismatch": m, "rate": rate, "verdict": verdict})
    return {
        "ok": ok,
        "days_checked": len(series),
        "threshold": float(threshold),
        "min_total": int(min_total),
        "series": series,
    }


__all__ = [
    "TABLE",
    "bump",
    "consecutive_ok",
    "get_day",
    "mismatch_rate",
    "recent",
]
