# -*- coding: utf-8 -*-
"""D-43 闸门 A 的输入：`valid_to` 写入点（2026-11-03 补齐）。

背景：`valid_to` 列 1.x 就有（ST-39/T-138），但**全仓没有写入点**——闸门 A 永远
无输入，「明年三月体检」这类计划记忆只能按维度 TTL 到期，而不是活到计划日。

口径（D-43）：
- planned → 取计划时间点（只认**未来**的 occurred_at，不编造）
- wished  → now + 90 天窗口
- 其余    → None（已发生/引用类无断言有效期）
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from sgme.engine.l2_extract import WISHED_WINDOW_DAYS, _valid_to_for


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_wished_gets_ninety_day_window():
    v = _valid_to_for("wished", None)
    assert v is not None
    target = datetime.now(timezone.utc) + timedelta(days=WISHED_WINDOW_DAYS)
    got = datetime.fromisoformat(v.replace("Z", "+00:00"))
    # 允许几秒误差
    assert abs((got - target).total_seconds()) < 300


def test_planned_future_date_kept():
    future = _iso(datetime.now(timezone.utc) + timedelta(days=120))
    assert _valid_to_for("planned", future) == future


def test_planned_past_date_ignored():
    past = _iso(datetime.now(timezone.utc) - timedelta(days=3))
    assert _valid_to_for("planned", past) is None


def test_planned_without_date_ignored():
    assert _valid_to_for("planned", None) is None
    assert _valid_to_for("planned", "") is None
    assert _valid_to_for("planned", "不是日期") is None


def test_other_modalities_have_no_validity():
    for m in ("done", "quoted", "unknown", None, ""):
        assert _valid_to_for(m, _iso(datetime.now(timezone.utc) + timedelta(days=30))) is None


def test_valid_to_persisted(tmp_path):
    """落库链路：insert_memory 收 valid_to 并写进列。"""
    from sgme import config as sgme_config
    from sgme.data import db as db_mod
    from sgme.data import memory_dao

    cfg = sgme_config.load_config()
    mem, sess, wiki = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    future = _iso(datetime.now(timezone.utc) + timedelta(days=120))
    mid = memory_dao.insert_memory(
        mem,
        content="用户计划明年三月去体检",
        memory_type="fact",
        priority=50,
        time_velocity="dynamic",
        ttl_days=90,
        dimension_ids=["goals"],
        occurred_at=future,
        prompt_version="test",
        valid_to=future,
        extra={"type": "想法", "subject": "self", "modality": "planned"},
    )
    row = mem.execute(
        "SELECT valid_to, modality FROM memories WHERE memory_id=?", (mid,)
    ).fetchone()
    assert row["valid_to"] == future
    assert row["modality"] == "planned"
    mem.close()


def test_store_memory_persists_valid_to(tmp_path):
    """管线级：L3 主落库入口 `_store_memory` 必须把 valid_to 传进 INSERT。

    背景（2026-12-13 审计）：`valid_to` 此前只在 L1.5 降级直存那条路径传参
    （pipeline.py:442），主裁决入口 `_store_memory`（覆盖 5 个调用点）漏传，
    生产 valid_to 全表 0 命中、D-43 闸门 A 自建列起从未生效；断言当时只查降级
    路径那句字符串，所以恒绿。

    **纯函数 + DAO 两层的绿证明不了管线接线**（DAO 收参数是上一层的责任），
    故本用例直接走 `_store_memory`，锁死「L2 记录带着 valid_to 进来 → 落进列」。
    """
    from datetime import datetime, timedelta, timezone

    from sgme import config as sgme_config
    from sgme.data import db as db_mod
    from sgme.data import memory_dao
    from sgme.engine.l3_adjudicate import _store_memory

    cfg = sgme_config.load_config()
    mem, _sess, _wiki = db_mod.init_databases(tmp_path / "data")
    memory_dao.import_registry(mem, cfg["dimensions"], cfg["aliases"])
    future = _iso(datetime.now(timezone.utc) + timedelta(days=120))
    record = {
        "content": "用户计划明年三月去体检",
        "memory_type": "fact",
        "priority": 50,
        "time_velocity": "dynamic",
        "ttl_days": 90,
        "dimension_ids": ["goals"],
        "occurred_at": future,
        "valid_to": future,
        "type": "想法",
        "subject": "self",
        "modality": "planned",
        "certainty": "stated",
        "derivation": "fact",
    }
    try:
        mid = _store_memory(
            mem,
            record,
            cfg["dimensions"],
            source_ref="test:0",
            prompt_version="test",
            write_2_0=True,
            cfg=None,
        )
        row = mem.execute(
            "SELECT valid_to, modality FROM memories WHERE memory_id=?", (mid,)
        ).fetchone()
        assert row["valid_to"] == future, "主落库入口丢了 valid_to（闸门 A 无输入）"
        assert row["modality"] == "planned"
    finally:
        mem.close()


# ---------- T-520：planned 给不出 valid_to → 降级 inferred（D-43 未实现条文） ----------

def test_planned_without_valid_to_downgrades_certainty():
    """D-43 原文「planned 必带 valid_to（给不出→降级 inferred）」的实现断言。

    没有可信有效期的计划不能冒充已确认事实——否则它会像普通事实一样按维度 TTL
    长期在役，而设计要的是「活到计划日、到期退出」；编一个假日期换取字段成立
    更糟（违反不编造）。
    """
    from sgme.engine.l2_extract import _certainty_for

    assert _certainty_for("planned", None, "confirmed") == "inferred"
    assert _certainty_for("planned", "", "confirmed") == "inferred"
    # 有有效期的计划保原值
    future = _iso(datetime.now(timezone.utc) + timedelta(days=30))
    assert _certainty_for("planned", future, "confirmed") == "confirmed"


def test_non_planned_modalities_keep_certainty():
    """降级只针对 planned：done / wished / quoted / unknown 不动 certainty。"""
    from sgme.engine.l2_extract import _certainty_for

    for m in ("done", "wished", "quoted", "unknown", "", None):
        assert _certainty_for(m, None, "confirmed") == "confirmed", m
    assert _certainty_for("done", None, "reported") == "reported"


def test_flatten_unit_downgrades_planned_without_date():
    """走真实拆条链路（`_flatten_unit`）：planned 且给不出未来点 → 落 inferred。

    覆盖两条落点（主干 + 拆出的 side record），任一漏了都算没实现。
    """
    from sgme.engine import l2_extract

    unit = {
        "route": "memory",
        "main_event": {
            "content": "打算下个月去体检，具体日子还没定",
            "modality": "planned",
            "certainty": "confirmed",
            "derivation": "fact",
            "occurred_at": None,
            "dimensions": ["health"],
            "type": "state",
        },
        "facts": [
            {
                "content": "准备换一台笔记本，日期未定",
                "type": "state",
                "modality": "planned",
                "certainty": "confirmed",
                "derivation": "fact",
                "occurred_at": None,
                "subject": "self",
            }
        ],
        "dimensions": ["health"],
    }
    dims = [{"id": "health", "name": "健康", "type": "dynamic"}]
    records = l2_extract._flatten_unit(unit, dims, unit_key="u1")

    assert records, "至少应产出主干记录"
    main = records[0]
    assert main["extra"]["modality"] == "planned"
    assert main["valid_to"] is None, "给不出未来日期 → 不得编造有效期"
    assert main["extra"]["certainty"] == "inferred", (
        f"planned 无 valid_to 应降级 inferred，实际 {main['extra']['certainty']}"
    )
    # 拆条与否由 decide_split 判（内容重叠时不拆），但凡拆出的侧事实也必须同口径
    for r in records[1:]:
        if r["extra"].get("modality") == "planned" and not r.get("valid_to"):
            assert r["extra"].get("certainty") == "inferred", f"侧事实未降级：{r['content']}"


def test_flatten_unit_keeps_confirmed_when_planned_has_future_date():
    """反向对照：计划给了未来日期 → 保 confirmed 且 valid_to 有值（降级不误伤）。"""
    from sgme.engine import l2_extract

    future = _iso(datetime.now(timezone.utc) + timedelta(days=60))
    unit = {
        "route": "memory",
        "main_event": {
            "content": "下下月体检已约好",
            "modality": "planned",
            "certainty": "confirmed",
            "derivation": "fact",
            "occurred_at": future,
            "dimensions": ["health"],
            "type": "state",
        },
        "facts": [],
        "dimensions": ["health"],
    }
    dims = [{"id": "health", "name": "健康", "type": "dynamic"}]
    records = l2_extract._flatten_unit(unit, dims, unit_key="u2")

    main = records[0]
    assert main["valid_to"] == future
    assert main["extra"]["certainty"] == "confirmed"
