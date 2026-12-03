"""storage/memory_dao.py：memory.db 的 DAO。

职责：
- dimension_registry / dimension_alias 启动时从 registry/*.yaml 幂等 upsert 导入
- memories CRUD（insert / update / archive / get）+ memory_tags + memory_sources 写入
- 模板查询的纯 SQL 执行（供 profile/inject.py 调用，本文件不依赖 LLM）

所有写入使用参数化查询，防 SQL 注入。
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator

from sgme.segment import segment
from sgme.data import db as db_mod
from sgme.data import scene_key as scene_key_mod

logger = logging.getLogger("sgme.data.memory_dao")

# T-222（2026-09-30 深度审查 P0-1）：memories 写路径的显式事务互斥锁。
#
# 连接以 check_same_thread=False 跨线程共享（HTTP threadpool / MCP 线程池 /
# 后台任务），两个线程在同一条连接上交错显式事务时：后者的 BEGIN 报
# OperationalError("cannot start a transaction within a transaction")，
# 且其 except 分支的 rollback() 会把前者半程写入一并回滚——前辈以为落库成功，
# 实际零行（探针 tmp/probe_t222_shared_conn.py 实测复现）。
#
# 提炼后台线程已改为自建独立连接（T-222 主体修复）；本锁兜住仍共享宿主连接的
# 同步路径（HTTP/MCP 请求线程）中 insert_memory / archive_memory 的交错——
# 这是本模块仅有的两个 memories 写入显式事务（import_registry 为启动期单线程
# 调用，不在此列）。粒度 = 一次显式事务（内部仅数条语句）；RLock 允许同线程
# 嵌套调用（如 L1.5 update/merge 先 insert 后 archive 的复合动作无需拆锁）。
_TXN_LOCK = threading.RLock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_utc_z(ts: str | None) -> str | None:
    """occurred_at 落库兜底归一（§10.5 V3，缺陷 2，2026-12-01）。

    与 `sgme.engine.l2_extraction._to_utc_z` 同逻辑的双实现——data 层禁 import
    engine 层（模块边界），故在此内嵌；两处改动需保持同步（已有测试双锁）。
    - 带偏移（+08:00/-05:00/Z）→ 转 UTC 输出 ``...Z``；
    - 无偏移（naive）→ 视作已是 UTC（不猜本地时区）；
    - 解析失败 → 原样返回（归一层不做数据守门，strip 后非空才用）。
    """
    s = str(ts or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return s
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _uuid() -> str:
    return str(uuid.uuid4())


def _facts_to_json(facts: Iterable[dict] | None) -> str | None:
    """T-136：三元组列表 → facts_json 列值（规范化后 JSON 序列化，None/空 → None）。"""
    if not facts:
        return None
    cleaned: list[dict] = []
    for f in facts:
        if not isinstance(f, dict):
            continue
        s = str(f.get("subject") or "").strip()
        p = str(f.get("predicate") or "").strip()
        o = str(f.get("object") or "").strip()
        if s and p and o:
            cleaned.append({"subject": s, "predicate": p, "object": o})
    if not cleaned:
        return None
    return json.dumps(cleaned, ensure_ascii=False)


# ---------- 维度注册表导入（幂等 upsert） ----------

def upsert_dimension(conn: sqlite3.Connection, dim: dict) -> None:
    """幂等 upsert 单条维度到 dimension_registry（含 boundaries，T-11）。"""
    conn.execute(
        """
        INSERT INTO dimension_registry
          (id, display_name, category, time_velocity, ttl_days, description, active,
           created_at, boundaries, priority)
        VALUES (?,?,?,?,?,?,1,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
          display_name=excluded.display_name,
          category=excluded.category,
          time_velocity=excluded.time_velocity,
          ttl_days=excluded.ttl_days,
          description=excluded.description,
          boundaries=excluded.boundaries,
          priority=excluded.priority
          -- active 不在此更新：保留 DB 现值（停用维度重启不复活）
        """,
        (
            dim["id"], dim["display_name"], dim["category"],
            dim["time_velocity"], dim["ttl_days"], dim["description"], _now_iso(),
            dim.get("boundaries"),
            # D-53 R1：主维度选取按 priority 升序；YAML 未声明时留 NULL（最低优先级）
            dim.get("priority"),
        ),
    )


def upsert_alias(conn: sqlite3.Connection, alias: str, dimension_id: str) -> None:
    """幂等 upsert 单条别名到 dimension_alias。"""
    conn.execute(
        """
        INSERT INTO dimension_alias (alias, dimension_id)
        VALUES (?,?)
        ON CONFLICT(alias) DO UPDATE SET dimension_id=excluded.dimension_id
        """,
        (alias, dimension_id),
    )


def import_registry(conn: sqlite3.Connection, dimensions: list[dict], aliases: dict[str, list[str]]) -> int:
    """从 registry/*.yaml 导入全部维度与别名（幂等）。

    返回导入的维度数量。在单事务内完成，失败回滚。
    """
    try:
        conn.execute("BEGIN")
        for d in dimensions:
            upsert_dimension(conn, d)
        # 先清空旧别名再重写（别名是 append-only 配置，重写最简单且幂等）
        # 注意：不 DELETE，避免事务内 FK 检查问题；用 INSERT OR IGNORE / ON CONFLICT 即可
        for dim_id, alias_list in aliases.items():
            for alias in alias_list:
                upsert_alias(conn, alias, dim_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return len(dimensions)


def count_dimensions(conn: sqlite3.Connection) -> int:
    cur = conn.execute("SELECT COUNT(*) AS c FROM dimension_registry WHERE active=1")
    return cur.fetchone()["c"]


#: 已从注册表正式删除的维度 id（D21-20：tech_stack/environment；D21-33：ideas）。
#: 种子不再导入它们；启动时若 YAML 未声明而 DB 仍是 active=1，则置 active=0，
#: 并清掉 DB 里的别名映射（否则 L1 仍会把「技术栈 / 创意」归一化回已删维度）。
#: 历史 memory_tags / 记忆行一律不动。回滚：恢复 YAML 条目 + 将对应行 active 置回 1；
#: 别名会由 import_registry 按 YAML 重新导入（整表回滚）。
RETIRED_DIMENSION_IDS = frozenset({"tech_stack", "environment", "ideas"})


def deactivate_retired_dimensions(
    conn: sqlite3.Connection, yaml_dim_ids: set[str] | frozenset[str]
) -> list[str]:
    """D21-20 / D21-33：停用注册表已删除、但 DB 存量行仍 active 的维度，并清其别名。

    YAML 只要重新声明该维度（回滚）就不在此处停用——rollback 时由运维把
    DB 行 active 置回 1（整表回滚），避免「停用维度重启复活」的旧语义被破坏。

    别名必须一并删除：``build_alias_map`` 读 DB，不删的话模型输出「技术栈」
    仍会被归一化回 ``tech_stack``，等于注册表删了但打标通道还在。

    Returns:
        实际被停用的维度 id 列表（幂等：已 active=0 / 行不存在 → 不计入）。
    """
    retired = sorted(RETIRED_DIMENSION_IDS - set(yaml_dim_ids))
    deactivated: list[str] = []
    changed = False
    for dim_id in retired:
        row = conn.execute(
            "SELECT active FROM dimension_registry WHERE id=?", (dim_id,)
        ).fetchone()
        if row is not None and row["active"] == 1:
            conn.execute(
                "UPDATE dimension_registry SET active=0 WHERE id=?", (dim_id,)
            )
            deactivated.append(dim_id)
            changed = True
        # 别名是配置不是历史数据：删除不影响溯源；回滚时 import_registry 会重建
        cur = conn.execute("DELETE FROM dimension_alias WHERE dimension_id=?", (dim_id,))
        if cur.rowcount:
            changed = True
    if changed:
        conn.commit()
    return deactivated


def get_dimension(conn: sqlite3.Connection, dim_id: str) -> dict | None:
    cur = conn.execute(
        "SELECT * FROM dimension_registry WHERE id=?", (dim_id,)
    )
    row = cur.fetchone()
    return dict(row) if row else None


def list_dimensions(conn: sqlite3.Connection, active_only: bool = True) -> list[dict]:
    sql = "SELECT * FROM dimension_registry"
    if active_only:
        sql += " WHERE active=1"
    sql += " ORDER BY id"
    return [dict(r) for r in conn.execute(sql).fetchall()]


def build_alias_map(conn: sqlite3.Connection) -> dict[str, str]:
    """返回 {alias: dimension_id}（归一化用）。"""
    cur = conn.execute("SELECT alias, dimension_id FROM dimension_alias")
    return {r["alias"]: r["dimension_id"] for r in cur.fetchall()}


# ---------- 维度维护（2026-08-07 模块化重构：路由层 SQL 收编，B30） ----------

def list_aliases_by_dimension(conn: sqlite3.Connection, dim_id: str) -> list[dict]:
    """查询维度别名列表（返回 sqlite3.Row 列表，调用方按 r["alias"] 取值）。"""
    return conn.execute(
        "SELECT alias FROM dimension_alias WHERE dimension_id=?", (dim_id,)
    ).fetchall()


def update_dimension_fields(conn: sqlite3.Connection, dim_id: str, updates: dict) -> None:
    """更新维度字段（白名单：active/display_name/ttl_days/description）。"""
    if "active" in updates:
        conn.execute(
            "UPDATE dimension_registry SET active=? WHERE id=?",
            (1 if updates["active"] else 0, dim_id),
        )
    for field in ("display_name", "ttl_days", "description"):
        if field in updates:
            conn.execute(
                f"UPDATE dimension_registry SET {field}=? WHERE id=?",
                (updates[field], dim_id),
            )


def check_dimension_consistency(
    conn: sqlite3.Connection, yaml_dim_ids: set[str]
) -> dict:
    """T-128：校验 DB 维度注册表与源 YAML 维度集的一致性（防 B81 漏停用复发）。

    语义（YAML=种子，DB=运行时真相，T-2 v0.7 裁决）：
    - YAML 声明「应当 active 的维度集」；DB active=1 集合应 == YAML 集
    - 孤儿：DB active=1 但 YAML 未声明 → 仍在打标（脏数据来源），须告警 + 禁用
    - 缺失：YAML 声明但 DB 完全无此行 → 导入遗漏，须告警 + 导入
    - 未激活：YAML 声明但 DB active!=1 → 启用遗漏，须告警 + 启用
    - DB 中 YAML 未声明且已停用（active=0）属预期（溯源保留），不告警

    Args:
        conn: memory.db 连接。
        yaml_dim_ids: registry/dimensions.yaml 声明的维度 id 集合（YAML 为种子）。

    Returns:
        {
          consistent: bool,
          yaml_count, db_total_count, db_active_count: int,
          orphan_active_in_db: list[str],   # 应禁用
          missing_in_db: list[str],         # 应导入
          inactive_in_db: list[str],        # 应启用
        }
    """
    rows = list_dimensions(conn, active_only=False)
    db_all = {r["id"]: r for r in rows}
    db_active = {r["id"] for r in rows if r.get("active") == 1}
    yaml_set = set(yaml_dim_ids)

    orphan_active = sorted(db_active - yaml_set)
    missing_in_db = sorted(yaml_set - set(db_all.keys()))
    inactive_in_db = sorted(yaml_set & {r["id"] for r in rows if r.get("active") != 1})

    return {
        "consistent": not (orphan_active or missing_in_db or inactive_in_db),
        "yaml_count": len(yaml_set),
        "db_total_count": len(db_all),
        "db_active_count": len(db_active),
        "orphan_active_in_db": orphan_active,
        "missing_in_db": missing_in_db,
        "inactive_in_db": inactive_in_db,
    }


def delete_alias(conn: sqlite3.Connection, alias: str):
    """删除别名（返回 cursor 供调用方检查 rowcount）。"""
    return conn.execute("DELETE FROM dimension_alias WHERE alias=?", (alias,))


# 2.0 元数据列（与 _migrate_memory_2_0_columns 保持一致；顺序即 INSERT 顺序）
_EXTRA_COLUMNS: tuple[str, ...] = (
    "type", "subject", "certainty", "derivation", "modality", "route",
    "feeling", "trait", "scene_key", "needs_review", "l2_facts_json",
    # D-78 惊讶度先验（0-1）：NULL = 未计算，存量记忆不编造
    "surprise",
    # D-68 软遗忘：正文不带 topic，靠这两列回溯「忘了什么」
    "forget_topic", "forget_kind",
    # ---- 2.1 追加（2026-11-25）：双轴 + 时间线五字段 + 证据 ----
    # 列名 `type_axis`（不用 mem_type，避免与 memory_type 拼错——memory_type 已有
    # 20+ 处读者）；certainty 复用旧列（enum_alias.certainty_effective 读侧归一）
    "type_axis", "scope", "owner_role_id",
    "evidence_count", "stated_at",
    "occurred_at_source", "occurred_precision", "occurred_range", "seq",
)


def _extra_values(extra: dict | None) -> tuple:
    """把 2.0/2.1 元数据字典摊成 INSERT 参数元组（缺省按列默认值）。"""
    data = extra or {}
    vals: list = []
    for col in _EXTRA_COLUMNS:
        v = data.get(col)
        if col == "needs_review":
            v = int(v or 0)
        elif col == "evidence_count":
            # 2.1：CONFIRM 累计，NOT NULL DEFAULT 0——None 必须落 0 而不是 NULL
            v = int(v or 0)
        elif col == "seq":
            v = int(v) if v is not None else None
        elif col in ("l2_facts_json",) and isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        vals.append(v)
    return tuple(vals)


# ---------- memories CRUD ----------

@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """跨多个 DAO 调用的统一事务（T-458，2026-12-02）。

    用于「要么全成、要么全不做」的复合写（如 L3 update/merge 的
    INSERT 新行 + 归档旧行）。事务内调用的 ``insert_memory`` /
    ``archive_memory`` 必须传 ``commit=False``——它们不再各自 BEGIN/COMMIT，
    否则会把半程写入提前提交，原子性失效。

    全程持 ``_TXN_LOCK``（与单 DAO 事务同一把锁，RLock 可重入），异常整体
    rollback 并原样抛出。

    用法::

        with memory_dao.transaction(conn):
            new_id = memory_dao.insert_memory(conn, ..., commit=False)
            memory_dao.archive_memory(conn, old_id, superseded_by=new_id, commit=False)
    """
    with _TXN_LOCK:
        conn.execute("BEGIN")
        try:
            yield conn
        except BaseException:
            conn.rollback()
            raise
        else:
            conn.commit()


def insert_memory(
    conn: sqlite3.Connection,
    content: str,
    memory_type: str,
    priority: int,
    time_velocity: str,
    ttl_days: int | None,
    dimension_ids: Iterable[str],
    sources: Iterable[tuple[str, str]] | None = None,
    agent_tag: str | None = None,
    memory_id: str | None = None,
    created_at: str | None = None,
    updated_at: str | None = None,
    prompt_version: str | None = None,
    occurred_at: str | None = None,
    facts: Iterable[dict] | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
    extra: dict | None = None,
    sunk_refs: Iterable[dict] | None = None,
    write_2_0: bool = True,
    commit: bool = True,
    enforce_scope: bool = False,
    active_role: str | None = None,
    is_admin: bool = False,
) -> str:
    """插入一条记忆 + 标签 + 溯源。

    - dimension_ids：维度 id 列表（必须存在于注册表）
    - sources：[(source_ref, source_type), ...]，可选
    - prompt_version：产出该记忆的 L1 提示词版本（形如 `l1_extraction:v002`），
      可选参数缺省 None（旧调用签名不变，向后兼容）
    - content_seg：同一事务内写 `segment(content)`（中文检索分词 v0.3 闭环，
      触发器只同步、不分词——写路径由 data 层填 content_seg）
    - occurred_at（v0.5，2026-08-06）：会话事件的真实发生时刻
      （vs created_at=提炼落库时刻）
    - occurred_at **不再兜底写回**（2.1 §7.4 规范 2，2026-11-25）：调用方传 None
      就落 NULL——「时间不明」写成「入库时刻」会把存量污染成看似精确的假时间；
      时间不明的表达 = ``occurred_at IS NULL`` + ``occurred_at_source='fallback'``，
      读时排序/展示用 ``stated_at``/``chunk_time`` 兜底，不动字段
    - facts（T-136，2026-08-31）：原子事实三元组列表
      [{"subject":..., "predicate":..., "object":...}, ...]，序列化为 JSON 写 facts_json 列
    - valid_from/valid_to（T-138，2026-08-31）：有效期间（事实何时开始/失效）；
      NULL=永久有效；检索侧过期过滤见 search/_filter_expired
    - extra（2.0，2026-10-31）：2.0 元数据字典，键为 type/subject/certainty/
      derivation/modality/route/feeling/trait/scene_key/needs_review/l2_facts_json。
      1.x 解析层已算出这些字段但此前**落库时全部丢弃**，2.0 要按它们做注入过滤
      与统计，故在此持久化；缺省 None 时按列默认值写入（向后兼容）
    - commit（T-458，2026-12-02）：False = 调用方已用 ``memory_dao.transaction``
      开启跨 DAO 事务，本函数只写不 BEGIN/COMMIT/ROLLBACK（由外层统一收尾）。
      默认 True 保持旧行为。
    - enforce_scope / active_role / is_admin（T-474）：True 时在 INSERT 前调用
      ``data.scope_guard.validate_agent_scope_write``——scope=agent 必须带
      owner_role_id 且与 active_role 一致（admin 可写显式任意 owner）；
      违规抛 ``ScopeViolation``（入口层映射 422 ERR_ROLE_SCOPE）。
      **默认 False = 旧调用方（夹具/内部工具）零影响**：校验在写链路生产者
      （L2 管线 / care 钩子 / 未来的记忆写端点）显式启用，避免 data 层隐式
      读运行配置（DAI 依赖反转）。
    - 返回 memory_id
    """
    if enforce_scope:
        from sgme.data import scope_guard

        scope_guard.validate_agent_scope_write(
            extra, active_role=active_role, is_admin=is_admin
        )
    mid = memory_id or _uuid()
    c_at = created_at or _now_iso()
    u_at = updated_at or c_at
    o_at = _norm_utc_z(occurred_at)  # 2.1：不再 `or c_at` 兜底写回；§10.5 V3 统一 UTC
    # 维度标签可能是生成器：先固化，下面 scene_key 计算与标签写入都要用
    dimension_ids = list(dimension_ids)
    # D-53（2026-11-04）：scene_key = 主维度 : 来源类，在**落库同一事务前**算好写入。
    # 调用方显式给了 scene_key（如测试夹具）则尊重；计算失败不阻塞落库（增强字段）。
    extra = dict(extra or {})
    # D-55 阶段 2（2026-11-04）：migration.dual_write 关闭时新写入不落 2.0 字段。
    # 判据由调用方（带 cfg）传入；本层不做配置读取（data 层无 cfg 依赖）。
    if not write_2_0:
        from sgme.migration import STAGE2_FIELDS

        extra = {k: v for k, v in extra.items() if k not in STAGE2_FIELDS}
    if write_2_0 and not extra.get("scene_key"):
        try:
            extra["scene_key"] = scene_key_mod.build_scene_key(
                dimension_ids, agent_tag, scene_key_mod.load_priorities(conn)
            )
        except Exception:  # noqa: BLE001 - 场景键是增强字段，失败只降级为 NULL
            logger.warning("scene_key 计算失败（该记忆场景键留空）", exc_info=True)
    # 2.0 扩展列从 _EXTRA_COLUMNS 常量生成——**不要再手写列清单**：
    # 2026-11-01 加 surprise 列时，硬编码的 26 个占位符与 12 个 extra 值对不上，
    # 直接 ProgrammingError（binding 数不符）。由常量推导可永久免疫。
    _base_cols = (
        "memory_id, content, content_seg, memory_type, priority, time_velocity, "
        "ttl_days, created_at, updated_at, agent_tag, prompt_version, occurred_at, "
        "facts_json, valid_from, valid_to"
    )
    _extra_cols_sql = ", ".join(_EXTRA_COLUMNS)
    _placeholders = ",".join("?" * (15 + len(_EXTRA_COLUMNS)))
    with _TXN_LOCK:  # T-222：BEGIN…COMMIT/ROLLBACK 全程互斥（含 rollback，防连带回滚他人事务）
        try:
            if commit:  # T-458：commit=False 时由外层 memory_dao.transaction 统一收尾
                conn.execute("BEGIN")
            conn.execute(
                f"""
                INSERT INTO memories
                  ({_base_cols},
                   {_extra_cols_sql})
                VALUES ({_placeholders})
                """,
                (mid, content, segment(content), memory_type, priority, time_velocity,
                 ttl_days, c_at, u_at, agent_tag, prompt_version, o_at,
                 _facts_to_json(facts), valid_from, valid_to,
                 *_extra_values(extra)),
            )
            for dim_id in dimension_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO memory_tags (memory_id, dimension_id) VALUES (?,?)",
                    (mid, dim_id),
                )
            if sources:
                for src_ref, src_type in sources:
                    conn.execute(
                        "INSERT OR IGNORE INTO memory_sources (memory_id, source_ref, source_type) VALUES (?,?,?)",
                        (mid, src_ref, src_type),
                    )
            if commit:
                conn.commit()
        except Exception:
            if commit:
                conn.rollback()
            raise
    # 记忆 → 知识页/技能 关联（2026-10-31）：技术细节在技能库/知识库，记忆只留索引。
    # 放在事务外：关联写失败不该回滚已落库的记忆（索引可后补，记忆丢了补不回来）。
    if sunk_refs:
        link_memory_pages(conn, mid, sunk_refs, commit=commit)
    return mid


def get_memory(conn: sqlite3.Connection, memory_id: str) -> dict | None:
    """返回单条记忆（含 tags / sources / D-29 proof_count）。"""
    cur = conn.execute("SELECT * FROM memories WHERE memory_id=?", (memory_id,))
    row = cur.fetchone()
    if not row:
        return None
    mem = dict(row)
    mem["tags"] = [
        r["dimension_id"]
        for r in conn.execute(
            "SELECT dimension_id FROM memory_tags WHERE memory_id=? ORDER BY dimension_id",
            (memory_id,),
        ).fetchall()
    ]
    # dimensions 别名（2026-08-18 修复）：列表 API（list_memories_page）返回
    # dimensions、详情 API（get_memory）返回 tags——字段名不一致导致 WebUI
    # 详情页读 detail.memory.dimensions 拿不到维度。加别名统一契约（只增不改）。
    mem["dimensions"] = mem["tags"]
    mem["sources"] = [
        {"source_ref": r["source_ref"], "source_type": r["source_type"]}
        for r in conn.execute(
            "SELECT source_ref, source_type FROM memory_sources WHERE memory_id=?",
            (memory_id,),
        ).fetchall()
    ]
    # D-29（Hindsight observations）：proof_count = COUNT(DISTINCT source ids)。
    # 读侧派生，不新增列——memory_sources 是证据真源，并集写入后计数自然增长。
    mem["proof_count"] = len({s["source_ref"] for s in mem["sources"] if s.get("source_ref")})
    return mem


def reject_memory(
    conn: sqlite3.Connection,
    memory_id: str,
    reason: str,
    my_notes: str | None = None,
) -> bool:
    """用户纠错「不采用」：标记记忆为 rejected（不删除、可恢复）。

    2026-08-06 新增（用户明确：删除会造成更多问题，打标记以后不加载显示）。
    - 只更新 status='rejected' + rejected_at + reject_reason，数据完整保留
    - 查询/搜索/候选池等读取路径过滤 status='rejected'
    - 幂等：重复 reject 更新 reject_reason，不报错
    - D-30（T-423，2026-11-18）：可选 my_notes 人工备注独立列——传值则写，
      None 则保留既有备注（COALESCE 语义，不覆写）；reject_reason 语义不变
    """
    cur = conn.execute(
        """
        UPDATE memories SET status='rejected', rejected_at=?, reject_reason=?,
          my_notes=COALESCE(?, my_notes)
        WHERE memory_id=?
        """,
        (_now_iso(), reason, my_notes, memory_id),
    )
    conn.commit()
    return cur.rowcount > 0


def mark_superseded(
    conn: sqlite3.Connection,
    memory_id: str,
    superseded_by: str,
) -> bool:
    """D-56（2026-11-04）：supersession 收口——lifecycle='archived' + 替代指针。

    2.0 起 supersession 不再塞进质量轴（不写 status='rejected'）：旧值退出注入/召回
    由生命周期轴表达，status 保持 active；superseded_by 保留替代链。
    """
    cur = conn.execute(
        "UPDATE memories SET lifecycle='archived', superseded_by=? "
        "WHERE memory_id=?",
        (superseded_by, memory_id),
    )
    conn.commit()
    return cur.rowcount > 0


def sleep_memory(
    conn: sqlite3.Connection,
    memory_id: str,
    *,
    commit: bool = True,
) -> bool:
    """T-491（D-31 手动档案对账）：把一条活跃记忆软停用为 ``lifecycle='sleeping'``。

    语义边界：
    - 只动 ``lifecycle IS NULL`` 或 ``active`` 的行——``archived`` 不回退，
      ``sleeping`` 重跑不重复处置（幂等兜底，规则 7）。
    - **不写 status / 不删证据**：休眠只影响注入可见性（memory_dao 的
      ``lifecycle IS NULL OR lifecycle='active'`` 谓词），检索与回溯仍可见。
    - 审计（谁/为什么）落在 reconcile_audit，由调用方写；本函数不猜原因。
    - ``commit=False`` 供调用方用 ``memory_dao.transaction`` 把「软停用 + 审计」
      包成同一事务（审计写失败则回滚软停用，不留无审计的处置）。
    """
    cur = conn.execute(
        "UPDATE memories SET lifecycle='sleeping' "
        "WHERE memory_id=? AND status='active' "
        "AND (lifecycle IS NULL OR lifecycle='active')",
        (memory_id,),
    )
    if commit:
        conn.commit()
    return cur.rowcount > 0


def mark_needs_review(
    conn: sqlite3.Connection,
    memory_id: str,
    *,
    commit: bool = True,
) -> bool:
    """T-491：把一条流水置为待审（``needs_review=1``），不进主注入块。

    只从 0/NULL 升到 1（幂等）；已是 1 返回 False，调用方据此不重复写审计。
    """
    cur = conn.execute(
        "UPDATE memories SET needs_review=1 "
        "WHERE memory_id=? AND status='active' AND COALESCE(needs_review, 0)=0",
        (memory_id,),
    )
    if commit:
        conn.commit()
    return cur.rowcount > 0


SUPERSESSION_REASON_MARK = "替代记忆 "


def close_supersession_rejected(
    conn: sqlite3.Connection,
    *,
    apply: bool = False,
) -> dict:
    """D-56（2026-11-04）：存量 supersession 收口（1.x 把替代错塞进质量轴）。

    对象：status='rejected' 且 reject_reason 含「supersession 联动」的行（§9.3 实测
    10,122 条）。收口规则：status 恢复 active + lifecycle='archived' +
    superseded_by 从原因串解析（缺指针 → NULL 并进清单，不猜）。真用户拒绝的
    rejected 行（原因不含该标记）不动。

    信号量：apply=False 只统计（dry-run）；apply=True 落库。
    返回 {"total","with_pointer","missing_pointer":[...],"applied"}。
    """
    rows = conn.execute(
        "SELECT memory_id, reject_reason FROM memories "
        "WHERE status='rejected' AND reject_reason LIKE '%supersession 联动%'"
    ).fetchall()
    parsed: list[tuple[str, str | None]] = []
    for row in rows:
        reason = row["reject_reason"] or ""
        idx = reason.rfind(SUPERSESSION_REASON_MARK)
        pointer = None
        if idx >= 0:
            tail = reason[idx + len(SUPERSESSION_REASON_MARK):].strip()
            pointer = tail.rstrip("）) ") or None
        parsed.append((row["memory_id"], pointer))
    missing = [mid for mid, ptr in parsed if not ptr]
    applied = 0
    if apply and parsed:
        with _TXN_LOCK:
            try:
                conn.execute("BEGIN")
                for mid, ptr in parsed:
                    conn.execute(
                        "UPDATE memories SET status='active', lifecycle='archived', "
                        "superseded_by=?, rejected_at=NULL, reject_reason=NULL "
                        "WHERE memory_id=?",
                        (ptr, mid),
                    )
                    applied += 1
                conn.commit()
            except Exception:
                conn.rollback()
                raise
    return {
        "total": len(parsed),
        "with_pointer": len(parsed) - len(missing),
        "missing_pointer": missing,
        "applied": applied,
    }


def unreject_memory(
    conn: sqlite3.Connection,
    memory_id: str,
) -> bool:
    """撤销「不采用」：恢复为 active（rejected 误操作时用）。"""
    cur = conn.execute(
        """
        UPDATE memories SET status='active', rejected_at=NULL, reject_reason=NULL
        WHERE memory_id=?
        """,
        (memory_id,),
    )
    conn.commit()
    return cur.rowcount > 0


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def record_deletion_audit(
    conn: sqlite3.Connection,
    *,
    memory_id: str,
    mode: str,
    triggered_by: str,
    agent_id: str | None = None,
    reason: str | None = None,
    content_sha256: str | None = None,
    snapshot_json: str | None = None,
) -> None:
    """写一条删除审计（D-44/D-54）：logical 只留事件，purge 带删除前快照。

    T-476（§10.13）：同一操作同步写通用 ``audit_log``（asset_type='memory'），
    让四模块统一历史可查；``deletion_audit`` 仍是删除语义的窄口径真源。
    """
    conn.execute(
        "INSERT INTO deletion_audit "
        "(memory_id, mode, triggered_by, agent_id, reason, content_sha256, "
        " snapshot_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (memory_id, mode, triggered_by, agent_id, reason, content_sha256,
         snapshot_json, _now_iso()),
    )
    conn.commit()
    # 统一审计：破坏性动作必须带 before 快照（logical 无快照则记事件本身）
    try:
        from sgme.data import governance_dao

        before = snapshot_json
        if snapshot_json:
            try:
                before = json.loads(snapshot_json)
            except (TypeError, ValueError):
                before = snapshot_json
        governance_dao.record_audit(
            conn, asset_type="memory", asset_id=memory_id,
            action=f"delete_{mode}", actor=triggered_by or agent_id,
            before=before, after={"mode": mode, "reason": reason},
        )
    except Exception:  # noqa: BLE001——统一审计失败不阻塞删除主链
        logger.warning("统一审计写入失败（deletion_audit 已写）: %s", memory_id)


def purge_memory(
    conn: sqlite3.Connection,
    memory_id: str,
    *,
    triggered_by: str = "user",
    agent_id: str | None = None,
    reason: str | None = None,
) -> dict | None:
    """彻底删除一条记忆（D-44 ②）：清主表/归档/子表/边 + 审计留事件与快照。

    - 只由用户显式触发（操作层与入口层负责「admin + 现场确认」校验，本层不判断）；
    - 原件（L0 raw）与备份**不在本函数清除**——结果页必须诚实列出剩余副本；
    - FTS 由 memories_ad 触发器同步删除（外部内容表）；
    - 返回 {"snapshot": ..., "content_sha256": ...}；不存在返回 None（幂等）。
    """
    row = conn.execute("SELECT * FROM memories WHERE memory_id=?", (memory_id,)).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM memory_archive WHERE memory_id=?", (memory_id,)
        ).fetchone()
    if row is None:
        return None
    tags = [
        r["dimension_id"]
        for r in conn.execute(
            "SELECT dimension_id FROM memory_tags WHERE memory_id=?", (memory_id,)
        ).fetchall()
    ]
    sources = [
        dict(r)
        for r in conn.execute(
            "SELECT source_ref, source_type FROM memory_sources WHERE memory_id=?",
            (memory_id,),
        ).fetchall()
    ]
    snapshot = {"memory": dict(row), "tags": tags, "sources": sources}
    content = row["content"] or ""
    content_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    snapshot_json = json.dumps(snapshot, ensure_ascii=False)
    now = _now_iso()
    with _TXN_LOCK:
        try:
            conn.execute("BEGIN")
            for table in ("memory_vectors", "memory_stats", "memory_tags",
                          "memory_sources", "memory_pages"):
                if _has_table(conn, table):
                    conn.execute(
                        f"DELETE FROM {table} WHERE memory_id=?", (memory_id,)
                    )
            if _has_table(conn, "memory_edges"):
                conn.execute(
                    "DELETE FROM memory_edges WHERE from_id=? OR to_id=?",
                    (memory_id, memory_id),
                )
            conn.execute("DELETE FROM memory_archive WHERE memory_id=?", (memory_id,))
            conn.execute("DELETE FROM memories WHERE memory_id=?", (memory_id,))
            conn.execute(
                "INSERT INTO deletion_audit "
                "(memory_id, mode, triggered_by, agent_id, reason, content_sha256, "
                " snapshot_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (memory_id, "purge", triggered_by, agent_id, reason, content_sha,
                 snapshot_json, now),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"snapshot": snapshot, "content_sha256": content_sha}


def update_memory_content(
    conn: sqlite3.Connection,
    memory_id: str,
    content: str,
    priority: int | None = None,
    ttl_days: int | None = None,
    bump_updated_at: bool = True,
) -> bool:
    """更新记忆内容（TTL 续期：bump_updated_at=True 时 updated_at=now）。

    content 变更时同一事务刷新 `content_seg = segment(content)`（中文检索
    分词 v0.3 闭环：写路径由 data 层填，触发器只同步、不分词）。
    """
    sets = ["content=?", "content_seg=?"]
    params: list[Any] = [content, segment(content)]
    if priority is not None:
        sets.append("priority=?")
        params.append(priority)
    if ttl_days is not None:
        sets.append("ttl_days=?")
        params.append(ttl_days)
    if bump_updated_at:
        sets.append("updated_at=?")
        params.append(_now_iso())
    params.append(memory_id)
    cur = conn.execute(
        f"UPDATE memories SET {', '.join(sets)} WHERE memory_id=?",
        params,
    )
    conn.commit()
    return cur.rowcount > 0


def confirm_memory(
    conn: sqlite3.Connection,
    memory_id: str,
    source_ref: str | None = None,
    *,
    source_type: str = "session",
) -> bool:
    """D21-21 CONFIRM：同一事实再次出现 → 不新增行，只升级既有记忆。

    口径（设计总纲 §10.3 六动作）：
    - `certainty` 升级为 `confirmed`（只升不降；已是 confirmed 时保持）；
    - `evidence_count` 累加 1（COALESCE 兜住存量 NULL）；
    - `updated_at` 续期（TTL 起算点随再次确认后移）；
    - 新来源写入 `memory_sources`（INSERT OR IGNORE，proof_count 读侧自然 +1）；
    - **不碰** `needs_review`：待补证行即使再次被陈述，也仍留在候审队列，
      不得借 CONFIRM 绕过 PENDING_EVIDENCE 的人工闸门。

    返回 True = 命中一条 active 记忆并完成升级；False = 记忆不存在 / 非 active
    （调用方退化为正常 store，绝不丢数据）。
    """
    mid = (memory_id or "").strip()
    if not mid:
        return False
    now = _now_iso()
    # T-222：与 insert/archive 共用同一把写锁——共享连接上若与他人的显式事务
    # 交错，隐式事务的 commit 可能提前提交半程写入。RLock 允许同线程嵌套。
    with _TXN_LOCK:
        cur = conn.execute(
            "UPDATE memories SET certainty='confirmed', "
            "evidence_count=COALESCE(evidence_count, 0) + 1, updated_at=? "
            "WHERE memory_id=? AND status='active'",
            (now, mid),
        )
        if cur.rowcount <= 0:
            # 无命中：可能有隐式事务未收尾，commit 空事务（不写任何行）
            conn.commit()
            return False
        if source_ref:
            conn.execute(
                "INSERT OR IGNORE INTO memory_sources (memory_id, source_ref, source_type) "
                "VALUES (?,?,?)",
                (mid, source_ref, source_type),
            )
        conn.commit()
    return True



def archive_memory(
    conn: sqlite3.Connection,
    memory_id: str,
    superseded_by: str,
    commit: bool = True,
) -> bool:
    """归档记忆：原行复制到 memory_archive + 从 memories 删除（事务）。

    supersession 锚点 = memory_id（归档前后同 id）。

    T-222：BEGIN…COMMIT/ROLLBACK 全程持 _TXN_LOCK（与 insert_memory 同一把锁），
    防跨线程同连接显式事务交错——后者 BEGIN 冲突后的 rollback 会连带回滚前者的
    半程写入（深度审查 P0-1 实测复现）。

    commit（T-458，2026-12-02）：False = 调用方已用 ``memory_dao.transaction``
    开启跨 DAO 事务（L3 update/merge 的 INSERT 新行 + 归档旧行同事务），本函数
    只写不 BEGIN/COMMIT/ROLLBACK。默认 True 保持旧行为。
    """
    with _TXN_LOCK:
        try:
            if commit:
                conn.execute("BEGIN")
            row = conn.execute("SELECT * FROM memories WHERE memory_id=?", (memory_id,)).fetchone()
            if not row:
                if commit:
                    conn.rollback()
                return False
            # 2.0（2026-10-31）：归档同样要保留 2.0 元数据——归档链是对账与回溯的
            # 唯一依据，缺字段等于「归档后无法还原这条记忆是什么」。
            _keys = set(row.keys())
            base_cols = (
                "memory_id", "content", "memory_type", "priority", "time_velocity", "ttl_days",
                "created_at", "updated_at", "agent_tag", "prompt_version", "archived_at",
                "superseded_by", "occurred_at", "facts_json", "valid_from", "valid_to",
            )
            base_vals = [
                row["memory_id"], row["content"], row["memory_type"], row["priority"],
                row["time_velocity"], row["ttl_days"], row["created_at"], row["updated_at"],
                row["agent_tag"], row["prompt_version"], _now_iso(), superseded_by,
                row["occurred_at"] if "occurred_at" in _keys else None,
                row["facts_json"] if "facts_json" in _keys else None,
                row["valid_from"] if "valid_from" in _keys else None,
                row["valid_to"] if "valid_to" in _keys else None,
            ]
            all_cols = base_cols + _EXTRA_COLUMNS
            all_vals = base_vals + [row[c] if c in _keys else None for c in _EXTRA_COLUMNS]
            conn.execute(
                f"INSERT OR REPLACE INTO memory_archive ({','.join(all_cols)}) "
                f"VALUES ({','.join('?' * len(all_cols))})",
                tuple(all_vals),
            )
            # 标签、溯源与向量一并清除（归档行保留可溯源；archive 表无 FK 到 memories）
            conn.execute("DELETE FROM memory_tags WHERE memory_id=?", (memory_id,))
            conn.execute("DELETE FROM memory_sources WHERE memory_id=?", (memory_id,))
            # memory_stats 是 v0.7 后加的表，有 FK 到 memories，归档时必须先清理
            conn.execute("DELETE FROM memory_stats WHERE memory_id=?", (memory_id,))
            # 向量是派生数据，随记忆归档删除（memory_vectors 有 FK 到 memories，必须先删）
            conn.execute("DELETE FROM memory_vectors WHERE memory_id=?", (memory_id,))
            # W03/W08（W01 §4，2026-11-08）：归档**统一清边**——旧 memory_id 的
            # from_id/to_id 边必须随归档消失，否则 update/merge/supersession 之后
            # 图召回会指向已不在 memories 表的 id（悬挂边）。与 purge（delete_memory）
            # 路径同口径，只是这里与归档同事务，避免「归档成功、清边失败」的半程态。
            if _has_table(conn, "memory_edges"):
                conn.execute(
                    "DELETE FROM memory_edges WHERE from_id=? OR to_id=?",
                    (memory_id, memory_id),
                )
            conn.execute("DELETE FROM memories WHERE memory_id=?", (memory_id,))
            if commit:
                conn.commit()
            return True
        except Exception:
            if commit:
                conn.rollback()
            raise


def get_archive_chain(conn: sqlite3.Connection, memory_id: str) -> list[dict]:
    """返回该 memory_id 的归档链（按 archived_at ASC）。

    注：归档时原 memory_id 写入 archive.memory_id（同 id），所以同一逻辑事实的
    多次归档行在 archive 表中 memory_id 重复（INSERT OR REPLACE 会覆盖）。
    本实现采用 INSERT OR REPLACE 保证归档行最新，溯源链通过 superseded_by 跳转。
    """
    cur = conn.execute(
        "SELECT * FROM memory_archive WHERE memory_id=? ORDER BY archived_at ASC",
        (memory_id,),
    )
    return [dict(r) for r in cur.fetchall()]


def find_by_superseded_by(conn: sqlite3.Connection, superseded_by: str) -> list[dict]:
    """查找被指定新 memory_id 取代的归档行。"""
    cur = conn.execute(
        "SELECT * FROM memory_archive WHERE superseded_by=? ORDER BY archived_at ASC",
        (superseded_by,),
    )
    return [dict(r) for r in cur.fetchall()]


def list_memories_by_dimension(
    conn: sqlite3.Connection,
    dimension_ids: Iterable[str],
    match: str = "any",
    limit: int = 50,
    include_expired: bool = False,
    time_window_start: str | None = None,
    order_by: str = "updated_at DESC",
    priority_min: int = 0,
    exclude_review: bool = False,
    routes: Iterable[str] | None = None,
    exclude_memory_types: Iterable[str] | None = None,
    subject_filter: Iterable[str] | None = None,
    lifecycle_active: bool = False,
    exclude_anchor: bool = False,
    exclude_valid_expired: bool = False,
    skip_ttl_filter: bool = False,
    agent_id: str | None = None,
    owner_role_id: str | None = None,
    role_scope: bool = False,
) -> list[dict]:
    """按维度过滤记忆（模板查询用，纯 SQL 零 LLM）。

    - match='any'：维度 OR（IN）
    - match='all'：维度 AND（GROUP BY HAVING COUNT(DISTINCT)=N）
    - include_expired=False：TTL 过滤（ttl_days IS NULL OR updated_at > now-ttl）
    - time_window_start：updated_at > 阈值
    - order_by：默认 updated_at DESC（T-203 F1：静态 section 亦按更新时间取新）
    - priority_min>0：**下推到 SQL**（T-203 G1）——修正前由注入侧在 LIMIT 之后
      过滤，导致「先截断后滤」使 section 缩水；下推到 SQL 后才能保证满载率。
    - exclude_review=True（2.0 D-23）：过滤 `needs_review=1` 的待审候选——
      **不进主注入块、不进人格证据**，只在待审候选页可见。默认 False 保持
      检索/统计等既有调用方行为不变。
    - routes（2.0 D-67）：只取这些 route 的记忆。注入侧传 ("memory",)——`skill_candidate`
      （可复用经验，该进技能库）与 `wiki_candidate`（该进知识库）**不得污染画像**；
      1.x 存量记忆 route 为 NULL，按 memory 对待（COALESCE）。默认 None 不过滤。
    - exclude_memory_types（2.0 D-68）：注入侧传 ("forget_request",)——用户要求遗忘的
      主题**保留可回溯但不主动提**；默认 None 不过滤（检索/管理面仍可见）。
    - subject_filter（2.0 D-66）：注入侧传 ("self",)——他人事实不进本人画像；
      存量/未标注记忆 subject 为 NULL 或 'unknown'，按「本人」对待（不误伤存量）。
    - lifecycle_active（2.0 D-52/3.6，2026-11-04）：注入侧传 True——统一可见性谓词
      （lifecycle IS NULL OR lifecycle='active'）：休眠/归档不注入，但检索与回溯
      始终保留（D-44 两种删除除外）。睡眠/归档只作用于注入与人格证据。
    - exclude_anchor（2.0 D-52 档 2/3）：注入主块传 True——inject_tier='anchor' 的
      长期记忆不进主块（进锚点块），避免过时状态霸占主注入槽。
    - exclude_valid_expired（2.0 D-52 闸门 A）：注入侧传 True——modality 为
      planned/wished 且 valid_to 已过的断言退出注入（保留检索与回溯）。
    - skip_ttl_filter（T-488 卡模式）：True = 移除 TTL 硬过滤——到期不再直接
      排除，降权交给 dream 的 ttl_disposition 置 lifecycle/inject_tier；
      lifecycle/exclude_anchor/exclude_valid_expired 等可见性条件**不变**。
      默认 False（现行 SQL 字节不变）。
    - agent_id（T-460）：多 Agent scope 过滤（NULL 无主 / 'default' 共享 /
      同 agent 可见）；下推到 SQL（**LIMIT 之前**），避免先截断后过滤导致
      section 缩水。默认 None 不过滤（scope 关闭时行为不变）。
    - owner_role_id（T-474）：角色作用域过滤——``scope='agent'`` 只留
      ``owner_role_id = 当前角色``；未设角色（None）→ 排除全部 agent 条目。
      同样是 LIMIT 前下推（否则角色流水会挤掉用户面记忆）。非 agent scope
      （NULL/user/project）不受影响。
    """
    dims = list(dimension_ids)
    if not dims:
        return []
    placeholders = ",".join("?" * len(dims))
    where = f"t.dimension_id IN ({placeholders})"
    sql = f"""
        SELECT m.* FROM memories m
        JOIN memory_tags t ON m.memory_id = t.memory_id
        WHERE {where}
    """
    params: list[Any] = list(dims)
    # 用户纠错「不采用」的记忆不参与候选池（2026-08-06）
    sql += " AND m.status != 'rejected'"
    if not include_expired and not skip_ttl_filter:
        # D-52（2026-11-04）：TTL 起算改用 COALESCE(ttl_renewed_at, updated_at)
        # ——续期基准列只影响「到期判定」，不动 updated_at（记录时刻/热度证据）。
        # T-488 卡模式（skip_ttl_filter=True）：整段省略——到期降权由 dream 处置。
        sql += (
            " AND (m.ttl_days IS NULL OR julianday(COALESCE(m.ttl_renewed_at, m.updated_at))"
            " > julianday('now') - m.ttl_days)"
        )
    if time_window_start:
        sql += " AND m.updated_at > ?"
        params.append(time_window_start)
    if priority_min > 0:
        # T-203 G1：priority_min 下推（LIMIT 之前过滤，防 section 缩水）
        sql += " AND m.priority >= ?"
        params.append(priority_min)
    if exclude_review:
        # 2.0 D-23：待审候选不进主注入块 / 人格证据（默认不过滤，检索仍可见）
        sql += " AND COALESCE(m.needs_review, 0) = 0"
    if routes:
        rt = tuple(routes)
        sql += f" AND COALESCE(NULLIF(m.route, ''), 'memory') IN ({','.join('?' * len(rt))})"  # 2.1 D2：'' 同 NULL
        params.extend(rt)
    if exclude_memory_types:
        # D-68：遗忘请求保留可回溯但不主动提（注入/人格证据一律排除）
        et = tuple(exclude_memory_types)
        sql += f" AND COALESCE(m.memory_type, '') NOT IN ({','.join('?' * len(et))})"
        params.extend(et)
    if lifecycle_active:
        # 3.6 唯一口径：不许按 1.x 惯性只写 status='active'
        sql += " AND (m.lifecycle IS NULL OR m.lifecycle='active')"
    if exclude_anchor:
        sql += " AND COALESCE(m.inject_tier, 'full') != 'anchor'"
    if exclude_valid_expired:
        # 闸门 A：失效的计划/愿望退出注入（检索与回溯保留）
        sql += (
            " AND NOT (COALESCE(m.modality, 'unknown') IN ('planned','wished')"
            " AND m.valid_to IS NOT NULL AND m.valid_to != ''"
            " AND julianday(m.valid_to) < julianday('now'))"
        )
    if subject_filter:
        # D-66：只留指定主体；NULL / 'unknown' 视为本人（不误伤存量与未标注记忆）
        sf = tuple(subject_filter)
        sql += (
            " AND (m.subject IS NULL OR m.subject = 'unknown'"
            f" OR lower(m.subject) IN ({','.join('?' * len(sf))}))"
        )
        params.extend(sf)
    if agent_id is not None:
        # T-460：多 Agent scope 过滤下推（LIMIT 前）——复用 data/search
        # 的单点 SQL 谓词（NULL 无主 / 'default' 共享 / 同 agent）。
        from sgme.data.search import agent_scope_sql

        sql += " AND " + agent_scope_sql("m.agent_tag")
        params.append(agent_id)
    if owner_role_id is not None and role_scope:
        # T-474：角色作用域过滤下推（LIMIT 前）；仅注入路径显式启用。
        cols = table_columns(conn, "memories")
        if {"scope", "owner_role_id"} <= cols:
            sql += " AND (COALESCE(m.scope,'') != 'agent' OR m.owner_role_id = ?)"
            params.append(owner_role_id)
    elif role_scope and "scope" in table_columns(conn, "memories"):
        # 未设角色：任何 scope=agent 条目都不得进注入（§10.10 读侧）
        sql += " AND COALESCE(m.scope,'') != 'agent'"
    if match == "all":
        sql += " GROUP BY m.memory_id HAVING COUNT(DISTINCT t.dimension_id)=?"
        params.append(len(dims))
    else:
        # OR 时 JOIN 会产生重复行，去重
        sql += " GROUP BY m.memory_id"
    # ORDER BY 必须在 GROUP BY 之后；m.* 在 GROUP BY 下取聚合行的字段
    sql += f" ORDER BY m.{order_by} LIMIT ?"
    params.append(limit)
    cur = conn.execute(sql, params)
    return [dict(r) for r in cur.fetchall()]


# ---------- 角色流水（3.0 卡片化 §30.8 第 3 步 / 待立号-2） ----------

ROLE_STREAM_DEFAULT_LIMIT = 8
ROLE_STREAM_MAX_LIMIT = 50


def list_role_stream(
    conn: sqlite3.Connection,
    role_id: str,
    *,
    limit: int = ROLE_STREAM_DEFAULT_LIMIT,
) -> list[dict]:
    """读取某角色的最近 N 条「角色流水」（按事件时刻正序返回）。

    口径（待立号-2）：角色流水 = ``memories`` 中 ``scope='agent'`` 且
    ``owner_role_id=角色 id`` 的条目；**物理隔离**，不与 user 作用域混读。
    只取 ``status='active'``、非遗忘请求、未标待审的条目——待审/已遗忘内容
    不该在装配时进角色嘴里。

    返回字段：memory_id / content / memory_type / type_axis / occurred_at /
    created_at。老库缺 2.1 列（scope/owner_role_id）时直接返回空列表，让上层
    静默回退到旧载体，不因迁移未跑而炸装配。
    """
    role = str(role_id or "").strip()
    if not role:
        return []
    cols = table_columns(conn, "memories")
    if not {"scope", "owner_role_id"} <= cols:
        return []
    limit = max(1, min(int(limit or ROLE_STREAM_DEFAULT_LIMIT), ROLE_STREAM_MAX_LIMIT))
    where = [
        "scope = 'agent'",
        "owner_role_id = ?",
        "content IS NOT NULL",
        "trim(content) != ''",
    ]
    args: list = [role]
    if "status" in cols:
        where.append("status = 'active'")
    if "memory_type" in cols:
        where.append("COALESCE(memory_type, '') != 'forget_request'")
    if "needs_review" in cols:
        where.append("COALESCE(needs_review, 0) = 0")
    sql = (
        "select memory_id, content, memory_type, type_axis, occurred_at, created_at "
        "from memories where " + " and ".join(where) +
        " order by coalesce(occurred_at, created_at) desc, created_at desc, memory_id desc "
        "limit ?"
    )
    args.append(limit)
    rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
    # 查询按「最近」倒序取 N 条；渲染按时间正序（旧→新），读起来是人物的时间线。
    rows.reverse()
    return rows


# ---------- route 消费（2.0 D-67） ----------


def list_memories_by_route(
    conn: sqlite3.Connection,
    route: str,
    limit: int = 200,
    after_memory_id: str | None = None,
    include_rejected: bool = False,
) -> list[dict]:
    """按 route 游标分页取记忆（技能候选消费管道用）。

    与 ``list_memories_by_dimension`` 的区别：不依赖维度标签（候选可能没打标签），
    用 ``memory_id`` 升序游标保证大表分页不重复、不跳过，也不把全表读进内存。

    Args:
        conn: memory.db 连接。
        route: 路由值（skill_candidate / wiki_candidate / memory）。
        limit: 单批上限。
        after_memory_id: 上一批最后一条的 memory_id（游标）；None = 从头。
        include_rejected: 是否包含用户标记「不采用」的记忆（默认排除）。

    Returns:
        记忆字典列表，含 ``tags`` 与 ``dimensions`` 别名。
    """
    sql = "SELECT * FROM memories WHERE COALESCE(NULLIF(route, ''), 'memory') = ?"  # 2.1 D2
    params: list = [route]
    if not include_rejected:
        sql += " AND status != 'rejected'"
    if after_memory_id:
        sql += " AND memory_id > ?"
        params.append(after_memory_id)
    sql += " ORDER BY memory_id ASC LIMIT ?"
    params.append(int(limit))
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    if not rows:
        return []
    tag_map = tags_by_memory(conn, [r["memory_id"] for r in rows])
    for row in rows:
        row["tags"] = tag_map.get(row["memory_id"], [])
        row["dimensions"] = row["tags"]
    return rows


def count_memories_by_route(conn: sqlite3.Connection, route: str) -> int:
    """统计某个 route 下未拒绝的记忆数（候选池总量口径）。"""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM memories "
        "WHERE COALESCE(NULLIF(route, ''), 'memory') = ? AND status != 'rejected'",  # 2.1 D2
        (route,),
    ).fetchone()
    return int(row["n"])


def upsert_vector(
    conn: sqlite3.Connection,
    memory_id: str,
    embedding_bytes: bytes,
    model: str,
    dims: int,
    embedded_at: str | None = None,
) -> None:
    """插入或替换记忆向量（INSERT OR REPLACE；模型切换后重嵌靠 dims 判断）。

    embedded_at 缺省取当前 UTC ISO 时间戳。
    """
    e_at = embedded_at or _now_iso()
    conn.execute(
        """
        INSERT OR REPLACE INTO memory_vectors
          (memory_id, embedding, model, dims, embedded_at)
        VALUES (?,?,?,?,?)
        """,
        (memory_id, embedding_bytes, model, dims, e_at),
    )
    conn.commit()


def get_vector(conn: sqlite3.Connection, memory_id: str) -> dict | None:
    """返回单条向量记录（含 embedding BLOB）或 None。"""
    cur = conn.execute(
        "SELECT * FROM memory_vectors WHERE memory_id=?", (memory_id,)
    )
    row = cur.fetchone()
    return dict(row) if row else None


def list_memories_without_vector(
    conn: sqlite3.Connection,
    limit: int | None = None,
) -> list[dict]:
    """找出缺向量的记忆（LEFT JOIN memory_vectors WHERE embedding IS NULL）。

    用于增量补嵌：新记忆入库后未生成 embedding 的待补列表。
    """
    sql = """
        SELECT m.* FROM memories m
        LEFT JOIN memory_vectors v ON m.memory_id = v.memory_id
        WHERE v.embedding IS NULL
        ORDER BY m.memory_id
    """
    params: list[Any] = []
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    cur = conn.execute(sql, params)
    return [dict(r) for r in cur.fetchall()]

# ---------- 浏览分页（0.8 T-15 / 契约 §5.3） ----------

#: 允许的排序字段 → 实际列名。**白名单是此处 SQL 注入的唯一防线**：
#: 排序字段无法参数化（占位符只能替值、不能替标识符），故调用方传入的字符串
#: 必须先经本表映射，绝不直接拼进 ORDER BY。
_BROWSE_SORT_COLUMNS: dict[str, str] = {
    "updated_at": "m.updated_at",
    "occurred_at": "m.occurred_at",
    "priority": "m.priority",
}

#: 0.8 ST-14 才加的列（创意池备注 / 人工标记）。本分支基线尚无，
#: 按存在性探测后决定是否 SELECT——保证「基线独立可跑」与「合并 ST-14 后
#: 自动生效」两种状态都正确，无需二次改码。
_BROWSE_OPTIONAL_COLUMNS: tuple[str, ...] = ("notes", "custom_flag", "my_notes")


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """返回表的列名集合（``PRAGMA table_info``）；表不存在时返回空集合。

    ⚠️ 表名无法参数化，``table`` 必须是**代码内常量**，不得接受外部输入。

    Args:
        conn: 数据库连接。
        table: 表名（内部常量）。

    Returns:
        列名集合；表不存在或查询失败时为空集合。
    """
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return set()
    return {row[1] for row in rows}


def tags_by_memory(
    conn: sqlite3.Connection,
    memory_ids: Iterable[str],
) -> dict[str, list[str]]:
    """批量取维度标签：``{memory_id: [dimension_id, ...]}``。

    一次 IN 查询取回整页标签，避免逐条 N+1。页大小上限 200（契约硬约束），
    远低于 SQLite 的变量数上限，无需分批。

    Args:
        conn: memory.db 连接。
        memory_ids: 记忆 id 集合。

    Returns:
        id → 维度列表（按 dimension_id 升序）；无标签的 id 不出现在结果中。
    """
    ids = list(memory_ids)
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    out: dict[str, list[str]] = {}
    rows = conn.execute(
        f"""
        SELECT memory_id, dimension_id FROM memory_tags
        WHERE memory_id IN ({placeholders})
        ORDER BY memory_id, dimension_id
        """,
        ids,
    ).fetchall()
    for r in rows:
        out.setdefault(r["memory_id"], []).append(r["dimension_id"])
    return out


def first_source_by_memory(
    conn: sqlite3.Connection,
    memory_ids: Iterable[str],
) -> dict[str, str]:
    """批量取**首条**溯源引用：``{memory_id: source_ref}``（契约 §5.3.3）。

    memory_sources 无显式序号列，以 ``rowid``（插入序）为「首条」口径——
    与 insert_memory 写入 sources 的顺序一致。

    Args:
        conn: memory.db 连接。
        memory_ids: 记忆 id 集合。

    Returns:
        id → 首条 source_ref；无溯源的 id 不出现在结果中（调用方补 null）。
    """
    ids = list(memory_ids)
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    out: dict[str, str] = {}
    rows = conn.execute(
        f"""
        SELECT memory_id, source_ref FROM memory_sources
        WHERE memory_id IN ({placeholders})
        ORDER BY memory_id, rowid
        """,
        ids,
    ).fetchall()
    for r in rows:
        out.setdefault(r["memory_id"], r["source_ref"])
    return out


def find_active_by_source_ref_content(
    conn: sqlite3.Connection,
    source_ref: str,
    content: str,
) -> str | None:
    """幂等去重查询：查是否存在「同源 + 同内容」的 active 记忆（2026-08-22 幂等修复）。

    用于 L1.5 落库前拦截「同一 source_ref 重抽出的重复记忆」：重试提炼时旧记忆
    已在库，新记忆内容相同 → 直接复用既有 id，不新增重复行。

    - 匹配口径：``memory_sources.source_ref`` 精确 + ``TRIM(memories.content)`` 精确
      （去除首尾空白后比对，容忍 L1 输出首尾空白差异）+ ``memories.status='active'``
    - ``source_ref`` 一个文件的所有记忆共享同一值（``file_id:{首个msg seq}``），
      故「同源 + 同内容」精确等价于「同一文件重试抽出的同一条记忆」
    - 返回既有 ``memory_id``；无匹配返回 None
    """
    norm = (content or "").strip()
    if not source_ref or not norm:
        return None
    row = conn.execute(
        """
        SELECT m.memory_id FROM memories m
        JOIN memory_sources s ON s.memory_id = m.memory_id
        WHERE s.source_ref = ? AND TRIM(m.content) = ? AND m.status = 'active'
        LIMIT 1
        """,
        (source_ref, norm),
    ).fetchone()
    return row["memory_id"] if row else None


def list_memories_page(
    conn: sqlite3.Connection,
    *,
    page: int = 1,
    limit: int = 50,
    dimension_ids: Iterable[str] | None = None,
    statuses: Iterable[str] = ("active",),
    sort: str = "updated_at",
    order: str = "desc",
    since: str | None = None,
    until: str | None = None,
    ttl_filter: bool = False,
) -> tuple[list[dict], int]:
    """记忆分页查询（契约 §5.3；WebUI 浏览 / SCSM 记忆面板数据源）。

    与 ``list_memories_by_dimension`` 的分工：那个是**注入候选池**查询
    （固定过滤 rejected、按模板语义取 TopN）；本函数是**浏览**查询
    （状态由调用方显式指定、需要 total 计数与稳定分页），语义不同故不合并。

    实现要点：
    - 维度过滤用 ``EXISTS`` 子查询而非 JOIN——JOIN 会因一记忆多标签产生重复行，
      使 COUNT 与 LIMIT 双双失真；多维度为 **AND 语义**（2026-08-13 用户定：
      每个勾选维度都必须命中，每维度一个 EXISTS AND 连接）；
    - ORDER BY 追加 ``memory_id`` 作为**决胜键**，保证同值时分页不重不漏；
    - ``since`` / ``until`` 作用于 ``sort`` 指定的列（契约明确语义，非固定 updated_at）。

    Args:
        conn: memory.db 连接。
        page: 页码（≥ 1，调用方已校验）。
        limit: 页大小（1..200，调用方已校验）。
        dimension_ids: 维度注册表 id 列表；空/None 不过滤（任一命中即入选）。
        statuses: 状态白名单；空集合表示不按状态过滤。
        sort: ``updated_at`` / ``occurred_at`` / ``priority``。
        order: ``desc`` / ``asc``。
        since / until: 作用于 sort 列的闭区间边界。
        ttl_filter: True 时额外应用 TTL 过滤（浏览语义默认 False）。

    Returns:
        ``(items, total)``——items 为当前页条目（含 dimensions / source_ref /
        notes / custom_flag），total 为过滤条件下的总条数。

    Raises:
        ValueError: ``sort`` 不在白名单内（正常路径下 operations 层已拦截）。
    """
    sort_col = _BROWSE_SORT_COLUMNS.get(sort)
    if sort_col is None:
        raise ValueError(f"不支持的排序字段: {sort}")
    direction = "DESC" if str(order).lower() == "desc" else "ASC"

    where: list[str] = []
    params: list[Any] = []
    dims = [d for d in (dimension_ids or ()) if d]
    # 多维度为 AND 语义（2026-08-13 用户定）：每个勾选维度都必须命中——
    # 每个维度一个独立 EXISTS 子查询 AND 连接（GROUP BY HAVING 会影响 COUNT 语义）
    for d in dims:
        where.append(
            "EXISTS (SELECT 1 FROM memory_tags t "
            "WHERE t.memory_id = m.memory_id AND t.dimension_id = ?)"
        )
        params.append(d)
    status_list = [s for s in (statuses or ())]
    if status_list:
        where.append(f"m.status IN ({','.join('?' * len(status_list))})")
        params.extend(status_list)
    if since:
        where.append(f"{sort_col} >= ?")
        params.append(since)
    if until:
        where.append(f"{sort_col} <= ?")
        params.append(until)
    if ttl_filter:
        where.append(
            "(m.ttl_days IS NULL OR "
            "julianday(m.updated_at) > julianday('now') - m.ttl_days)"
        )
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    total = conn.execute(
        f"SELECT COUNT(*) AS c FROM memories m{where_sql}", params
    ).fetchone()["c"]

    cols = [
        "m.memory_id", "m.content", "m.memory_type", "m.priority", "m.status",
        "m.created_at", "m.updated_at", "m.occurred_at",
    ]
    present = table_columns(conn, "memories")
    cols.extend(f"m.{c}" for c in _BROWSE_OPTIONAL_COLUMNS if c in present)

    rows = conn.execute(
        f"""
        SELECT {', '.join(cols)} FROM memories m{where_sql}
        ORDER BY {sort_col} {direction}, m.memory_id {direction}
        LIMIT ? OFFSET ?
        """,
        params + [int(limit), max(0, (int(page) - 1) * int(limit))],
    ).fetchall()

    items = [dict(r) for r in rows]
    for item in items:
        # 列不存在时补 null 占位，保证响应键集恒定（契约 §5.3.3）
        for c in _BROWSE_OPTIONAL_COLUMNS:
            item.setdefault(c, None)

    ids = [item["memory_id"] for item in items]
    tag_map = tags_by_memory(conn, ids)
    source_map = first_source_by_memory(conn, ids)
    for item in items:
        item["dimensions"] = tag_map.get(item["memory_id"], [])
        item["source_ref"] = source_map.get(item["memory_id"])

    return items, int(total)

# ---------- memory_pages：记忆 → 知识页/技能 关联（2026-10-31）----------

def link_memory_pages(
    conn: sqlite3.Connection,
    memory_id: str,
    refs: Iterable[dict],
    relation: str = "details",
    commit: bool = True,
) -> int:
    """把「这条记忆的详情在哪」写进 memory_pages（幂等：主键去重）。

    Args:
        refs: 形如 ``[{"kind": "wiki", "ref_id": "page-1", "title": "..."}]``
            （title 仅用于调试，不落库）
        commit: T-458——False = 调用方已开启外层事务（insert_memory 的
            ``commit=False`` 原子组合），本函数不提交，随外层一起提交/回滚。

    Returns:
        新写入条数（重复调用不重复计）。
    """
    now = datetime.now(timezone.utc).isoformat()
    n = 0
    for ref in refs or []:
        kind = (ref or {}).get("kind")
        ref_id = (ref or {}).get("ref_id")
        if not kind or not ref_id:
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO memory_pages (memory_id, kind, ref_id, relation, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (memory_id, kind, ref_id, relation, now),
        )
        n += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    if n and commit:
        conn.commit()
    return n


def get_memory_pages(conn: sqlite3.Connection, memory_id: str) -> list[dict]:
    """取一条记忆挂的详情页/技能（注入渲染「详情见 …」用）。"""
    rows = conn.execute(
        "SELECT kind, ref_id, relation FROM memory_pages WHERE memory_id = ? ORDER BY kind, ref_id",
        (memory_id,),
    ).fetchall()
    return [{"kind": r[0], "ref_id": r[1], "relation": r[2]} for r in rows]
