"""SGME 2.1 地基契约测试：schema / DDL / 幂等迁移 / 枚举归一 / 配置键（WP1）。

设计依据（以架构 v1.1 修订为准）：
- `docs/design/SGME2.1-改造方案-V2.2.md` §5.1（记忆单元）、§5.3.1 / §5.3.3（wiki 出处与元数据）、
  §5.4（Skill 状态）、§6.0（剪枝台账）、§10.4（迁移日志）、附录 E-1 / E-2 / E-3（口径冻结）
- `docs/design/SGME2.1-技能管理整改意见-v0.1.md` §七-B0（技能全量入库四列）
- 架构 v1.1 三处修订：①类型轴列名 ``type_axis``（不用 mem_type）；②``certainty`` 复用旧列
  （读侧走 ``enum_alias.certainty_effective``）；③新增 ``sgme/data/enum_alias.py``。

覆盖契约：
1. 新建库 memories / memory_archive 都含 2.1 九列（归档链不许丢字段）+ 禁用列护栏
2. 迁移幂等：连续 init 两次不报错、列不重复、存量数据不丢
3. 三张新表存在且列齐全；l1_truncated.reason 非空约束真生效
4. skills / skill_files / wiki_pages / routing_inbox 2.1 新列存在
5. 老库（缺新列的精简表）跑迁移能补齐且存量行不丢
6. 时间线/作用域索引存在，且已废弃的 occurred_at_sort_key 索引**不**存在（护栏）
7. 配置默认值 = 现行口径（不配即零回归）+ write_enabled=false 解析 + 非法值抛错
8. skills.hot_names 类型校验（字符串显式拒绝，不做「静默转 list」）
9. enum_alias：route / certainty 存量别名归一，未知值原样返回（绝不抛错）
"""

from __future__ import annotations

import sqlite3

import pytest

from sgme import config
from sgme.data import db
from sgme.data import enum_alias
from sgme.skills.config import parse_skills_config

# 2.1 记忆单元九列（两表必须同步；架构 v1.1：12 列 → 9 列）
MEM_2_1_COLUMNS = (
    "type_axis",
    "scope",
    "owner_role_id",
    "evidence_count",
    "stated_at",
    "occurred_at_source",
    "occurred_precision",
    "occurred_range",
    "seq",
)

# v1.1 明确**不建**的列（同义护栏：出现即口径回退，必须炸）
FORBIDDEN_MEM_COLUMNS = ("mem_type", "certainty_level", "occurred_at_sort_key", "route_reason")

# 2.1 技能侧列（B0 四列 + skill_files.mode）
SKILL_2_1_COLUMNS = ("raw_md", "raw_sha256", "raw_mode", "raw_source")

# 2.1 wiki 出处与元数据六列（v1.1：8 列 → 6 列，links/backlinks 不落列）
WIKI_2_1_COLUMNS = (
    "origin_json",
    "derived_from",
    "page_version",
    "conflict_json",
    "occurred_at",
    "time_kind",
)

# 记忆体裁轴（memory_type，2.0 起 20+ 处读者）与 2.1 类型轴的取值集合。
# 注意语义：两轴**共享** `episodic` 这个词（memory_type=叙事体裁，type_axis=事件记忆类型），
# 所以只能断言「type_axis 不会取到 memory_type 独有的值」，不能断言两集合完全不相交。
MEMORY_TYPE_VALUES = {"persona", "episodic", "instruction", "fact", "forget_request"}
TYPE_AXIS_VALUES = {"semantic", "episodic", "procedural", "convention", "state"}


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    """取表列名集合（表不存在时返回空集）。"""
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _col_defs(conn: sqlite3.Connection, table: str) -> dict[str, tuple]:
    """取 (列名 -> (type, notnull, default, pk)) 映射，用于断言默认值口径。"""
    return {
        r[1]: ((r[2] or "").upper(), r[3], r[4], r[5])
        for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _indexes(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}


# ---------- 1. 新建库：两张记忆表都含 2.1 九列 ----------


def test_new_db_has_2_1_columns_on_both_memory_tables(tmp_path):
    """新建库 memories 与 memory_archive 必须同步含 2.1 九列。

    memory_archive 一并断言的原因：归档链是对账/回溯的唯一依据，归档表缺列
    等于「归档后还原不出这条记忆的类型轴、作用域、陈述时刻」。
    """
    conn = db.connect_memory(tmp_path / "data")
    try:
        for table in ("memories", "memory_archive"):
            missing = set(MEM_2_1_COLUMNS) - _cols(conn, table)
            assert not missing, f"{table} 缺 2.1 列: {missing}"
    finally:
        conn.close()


def test_forbidden_columns_absent(tmp_path):
    """v1.1 护栏：``mem_type`` / ``certainty_level`` / ``occurred_at_sort_key`` /
    ``route_reason``（memories 上）都不许出现。

    出现即意味着口径回退（certainty 该复用旧列、route_reason 该落 routing_inbox），
    这类回退会让 WP2/WP3 的写路径读到两套口径——宁可测试炸掉。
    """
    conn = db.connect_memory(tmp_path / "data")
    try:
        for table in ("memories", "memory_archive"):
            leaked = set(FORBIDDEN_MEM_COLUMNS) & _cols(conn, table)
            assert not leaked, f"{table} 出现 v1.1 已废弃列: {leaked}"
        # certainty 必须仍在（复用旧列，不是删列）
        assert "certainty" in _cols(conn, "memories"), "certainty 旧列必须保留（2.1 复用它）"
        # type 旧列（2.0 中文七值）也必须仍在（本包不动它）
        assert "type" in _cols(conn, "memories")
        assert "route" in _cols(conn, "memories")
    finally:
        conn.close()


def test_type_axis_and_memory_type_coexist_with_distinct_domains(tmp_path):
    """类型轴护栏：``type_axis`` 与 ``memory_type`` 是两个独立列，可分别写、互不覆盖。

    值域断言只做「type_axis 不取 memory_type 独有的四个值」——`episodic` 两轴同名
    （体裁 vs 记忆类型），不能断言完全不相交；真正防混淆的是**列名不同**（v1.1 变更 1
    的初衷：``mem_type`` 与 ``memory_type`` 只差 2 字符，拼错即成跨月 bug）。
    """
    assert TYPE_AXIS_VALUES - MEMORY_TYPE_VALUES, "type_axis 必须有 memory_type 没有的取值"
    assert not (MEMORY_TYPE_VALUES - {"episodic"}) & {"semantic", "procedural", "convention", "state"}

    conn = db.connect_memory(tmp_path / "data")
    try:
        conn.execute(
            "INSERT INTO memories (memory_id, content, memory_type, type_axis, priority, "
            "time_velocity, created_at, updated_at) VALUES ('m1','内容','persona','semantic',"
            "60,'static','2026-11-25T00:00:00Z','2026-11-25T00:00:00Z')"
        )
        row = conn.execute(
            "SELECT memory_type, type_axis FROM memories WHERE memory_id='m1'"
        ).fetchone()
        assert row[0] == "persona" and row[1] == "semantic", "两轴必须独立可写"
    finally:
        conn.close()


def test_new_db_2_1_column_defaults_are_backward_compatible(tmp_path):
    """列默认值口径（§5.1 / 附录 E-3）：TEXT 列可空无默认，evidence_count 默认 0。

    存量记忆一律 NULL = unknown（豁免必填校验）；evidence_count 取 0 而非 NULL，
    否则 CONFIRM 累计要做 NULL 特判。
    """
    conn = db.connect_memory(tmp_path / "data")
    try:
        defs = _col_defs(conn, "memories")
        for col in ("type_axis", "scope", "owner_role_id", "stated_at",
                    "occurred_at_source", "occurred_precision", "occurred_range", "seq"):
            assert defs[col][2] is None, f"{col} 不应带默认值（存量语义 = unknown/NULL）"
        assert defs["evidence_count"][1] == 1, "evidence_count 必须 NOT NULL"
        assert str(defs["evidence_count"][2]) == "0", "evidence_count 默认值必须为 0"
    finally:
        conn.close()


# ---------- 2. 幂等 ----------


def test_migration_is_idempotent_and_keeps_data(tmp_path):
    """连续两次 init：不报错、列集合不变、存量行不丢。"""
    d = tmp_path / "data"
    conn = db.connect_memory(d)
    try:
        conn.execute(
            "INSERT INTO memories (memory_id, content, memory_type, priority, "
            "time_velocity, created_at, updated_at) VALUES ('m1','旧记忆','persona',60,"
            "'static','2026-11-25T00:00:00Z','2026-11-25T00:00:00Z')"
        )
        conn.commit()
        cols_first = _cols(conn, "memories")
    finally:
        conn.close()

    conn2 = db.connect_memory(d)  # 第二次 init 不得抛错
    try:
        assert _cols(conn2, "memories") == cols_first, "重复迁移不得改变列集合"
        row = conn2.execute("SELECT content FROM memories WHERE memory_id='m1'").fetchone()
        assert row is not None and row[0] == "旧记忆", "重复迁移不得丢数据"
        # 2.1 新列在存量行上必须为 NULL / 0（未被凭空编造）
        row = conn2.execute(
            "SELECT type_axis, scope, evidence_count FROM memories WHERE memory_id='m1'"
        ).fetchone()
        assert row[0] is None and row[1] is None and row[2] == 0
    finally:
        conn2.close()


# ---------- 3. 三张新表 + 非空约束 ----------


def test_2_1_tables_and_columns_created(tmp_path):
    """l1_truncated / route_migration_log / skill_nominations 三表列齐全。"""
    conn = db.connect_memory(tmp_path / "data")
    try:
        assert _cols(conn, "l1_truncated") == {
            "id", "session_key", "source_ref", "msg_seq", "role",
            "reason", "original_chars", "kept_chars", "ts",
        }
        assert _cols(conn, "route_migration_log") == {
            "id", "memory_id", "old_route", "new_route", "old_dims",
            "batch_id", "reason", "ts",
        }
        # WP3（2026-11-25）授权补列：content_excerpt = 正文摘录（前 400 字符），
        # 供 adopt 句子重合校验比对（db.py DDL 常量 + _migrate_2_1_tables 幂等 ALTER）。
        assert _cols(conn, "skill_nominations") == {
            "nomination_id", "source_ref", "chunk_id", "content_hash",
            "status", "created_at", "adopted_at", "content_excerpt",
        }
        assert {
            "idx_l1_truncated_session", "idx_l1_truncated_ts",
            "idx_route_mig_batch", "idx_route_mig_memory",
            "idx_skill_nom_source", "idx_skill_nom_created", "idx_skill_nom_status",
        } <= _indexes(conn), "2.1 三表的索引必须建齐（否则台账按批/按源查不动）"
    finally:
        conn.close()


def test_l1_truncated_reason_is_not_null(tmp_path):
    """reason 是台账的分类键，必填——插 NULL 必须失败（不许静默省略）。"""
    conn = db.connect_memory(tmp_path / "data")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO l1_truncated (session_key, source_ref, msg_seq, role, "
                "reason, original_chars, kept_chars, ts) "
                "VALUES ('s1','f1',3,'user',NULL,5000,4000,'2026-11-25T00:00:00Z')"
            )
        conn.rollback()
        # 合法写入必须成功（负样本不能是「全都不让写」）
        conn.execute(
            "INSERT INTO l1_truncated (session_key, source_ref, msg_seq, role, "
            "reason, original_chars, kept_chars, ts) "
            "VALUES ('s1','f1',3,'user','max_msg_chars',5000,4000,'2026-11-25T00:00:00Z')"
        )
        assert conn.execute("SELECT COUNT(*) FROM l1_truncated").fetchone()[0] == 1
    finally:
        conn.close()


def test_skill_nominations_status_whitelist(tmp_path):
    """提名指针 status 只允许 pending/adopted/expired（CHECK 生效，防脏状态）。"""
    conn = db.connect_memory(tmp_path / "data")
    try:
        conn.execute(
            "INSERT INTO skill_nominations (nomination_id, source_ref, status, created_at) "
            "VALUES ('n1','sess-1#msg3','pending','2026-11-25T00:00:00Z')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO skill_nominations (nomination_id, source_ref, status, created_at) "
                "VALUES ('n2','sess-1#msg4','whatever','2026-11-25T00:00:00Z')"
            )
        conn.rollback()
    finally:
        conn.close()


# ---------- 4. skills / wiki / routing_inbox 新列 ----------


def test_skills_db_has_raw_columns_and_file_mode(tmp_path):
    """skills 四列（B0）+ skill_files.mode 必须就位（raw_md = 单一真相）。"""
    conn = db.connect_skills(tmp_path / "data")
    try:
        missing = set(SKILL_2_1_COLUMNS) - _cols(conn, "skills")
        assert not missing, f"skills 缺 B0 列: {missing}"
        assert "mode" in _cols(conn, "skill_files")
        defs = _col_defs(conn, "skills")
        assert str(defs["raw_mode"][2]) == "420", "raw_mode 默认必须是 420（0o644）"
        assert str(_col_defs(conn, "skill_files")["mode"][2]) == "420"
        # raw_md 必须是 BLOB（完整字节，不许被当文本截断）
        assert defs["raw_md"][0] == "BLOB"
    finally:
        conn.close()


def test_wiki_db_has_origin_columns(tmp_path):
    """wiki_pages 2.1 出处与元数据六列 + idx_wiki_occurred；links/backlinks 不落列。"""
    conn = db.connect_wiki(tmp_path / "data")
    try:
        missing = set(WIKI_2_1_COLUMNS) - _cols(conn, "wiki_pages")
        assert not missing, f"wiki_pages 缺 2.1 列: {missing}"
        # v1.1 护栏：边一律落 wiki_links，不许在 wiki_pages 上再建一套
        leaked = {"links", "backlinks", "origin_session_ids", "references_json"} & _cols(
            conn, "wiki_pages"
        )
        assert not leaked, f"wiki_pages 出现 v1.1 已废弃列: {leaked}"
        assert "idx_wiki_occurred" in _indexes(conn)
        assert str(_col_defs(conn, "wiki_pages")["page_version"][2]) == "1"
    finally:
        conn.close()


def test_routing_inbox_has_2_1_columns(tmp_path):
    """routing_inbox 补两列（pending_kind / route_reason）；WP3 的两列不预建。"""
    conn = db.connect_memory(tmp_path / "data")
    try:
        cols = _cols(conn, "routing_inbox")
        assert {"pending_kind", "route_reason"} <= cols, "routing_inbox 缺 2.1 两列"
        assert not ({"route_confidence", "shadow_route"} & cols), (
            "route_confidence / shadow_route 归 WP3 视需要再加，本包不预建"
        )
    finally:
        conn.close()


# ---------- 5. 老库迁移 ----------


def test_migration_upgrades_old_db_without_losing_rows(tmp_path):
    """模拟老库：memories / memory_archive 只有最小列 → 迁移补齐且存量行不丢。

    2.1 的九列走既有 `_migrate_memory_2_0_columns`（架构 v1.1：不另建 2.1 专用函数），
    索引在建列之后按「依赖列存在才建」的规则补（精简表没有 occurred_at/status 时跳过）。
    """
    d = tmp_path / "data"
    d.mkdir(parents=True)
    conn = sqlite3.connect(d / "memory.db")
    conn.row_factory = sqlite3.Row
    try:
        for table in ("memories", "memory_archive"):
            conn.execute(
                f"CREATE TABLE {table} (memory_id TEXT PRIMARY KEY, content TEXT NOT NULL)"
            )
        conn.execute("INSERT INTO memories(memory_id, content) VALUES ('m1','存量记忆')")
        conn.commit()

        db._migrate_memory_2_0_columns(conn)

        assert set(MEM_2_1_COLUMNS) <= _cols(conn, "memories")
        assert set(MEM_2_1_COLUMNS) <= _cols(conn, "memory_archive")
        row = conn.execute(
            "SELECT content, type_axis, evidence_count FROM memories WHERE memory_id='m1'"
        ).fetchone()
        assert row["content"] == "存量记忆"
        assert row["type_axis"] is None and row["evidence_count"] == 0
        # 精简表无 occurred_at/status → 两个 2.1 索引本轮跳过（不因缺列炸迁移）
        assert "idx_mem_timeline" not in _indexes(conn)
    finally:
        conn.close()


def test_2_1_tables_migration_is_standalone(tmp_path):
    """`_migrate_2_1_tables` 单独调用也能补表（迁移台账要能点名到函数）。"""
    conn = sqlite3.connect(tmp_path / "mem.db")
    try:
        db._migrate_2_1_tables(conn)
        db._migrate_2_1_tables(conn)  # 幂等
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"l1_truncated", "route_migration_log", "skill_nominations"} <= tables
    finally:
        conn.close()


def test_old_db_reconnect_repairs_columns_and_keeps_rows(tmp_path):
    """真实 init 路径复演「上线前老库」：删掉 2.1 九列后再 connect 必须自动补齐。

    与上面直接调迁移函数不同，本用例走 ``connect_memory`` 全链路（先 executescript
    建表、再逐迁移函数补列），能抓住「索引先于列建立」这类顺序问题。
    需要 SQLite ≥ 3.35 的 DROP COLUMN（低版本跳过，不伪造成通过）。
    """
    if sqlite3.sqlite_version_info < (3, 35):
        pytest.skip("SQLite < 3.35 不支持 DROP COLUMN，无法复演老库")

    d = tmp_path / "data"
    conn = db.connect_memory(d)
    try:
        conn.execute(
            "INSERT INTO memories (memory_id, content, memory_type, priority, "
            "time_velocity, created_at, updated_at) VALUES ('m9','待保留','persona',60,"
            "'static','2026-11-25T00:00:00Z','2026-11-25T00:00:00Z')"
        )
        for idx in ("idx_mem_timeline", "idx_mem_scope_role"):
            conn.execute(f"DROP INDEX IF EXISTS {idx}")
        for table in ("memories", "memory_archive"):
            for col in MEM_2_1_COLUMNS:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
        conn.commit()
        assert not (set(MEM_2_1_COLUMNS) & _cols(conn, "memories"))
    finally:
        conn.close()

    conn2 = db.connect_memory(d)  # 老库重连 → 自动补齐
    try:
        for table in ("memories", "memory_archive"):
            assert set(MEM_2_1_COLUMNS) <= _cols(conn2, table), f"{table} 未补齐"
        idx = _indexes(conn2)
        assert {"idx_mem_timeline", "idx_mem_scope_role"} <= idx, "补列后必须重建 2.1 索引"
        row = conn2.execute("SELECT content FROM memories WHERE memory_id='m9'").fetchone()
        assert row is not None and row[0] == "待保留", "补列不得丢存量行"
    finally:
        conn2.close()


def test_wiki_origin_migration_on_old_page_table(tmp_path):
    """老 wiki_pages（有 updated_at、无 2.0/2.1 列）跑合并迁移：列补齐、存量页不丢。

    建表带 ``updated_at``：2.0 的 ``idx_wiki_pages_type`` 依赖它，真实老库的
    WIKI_DDL 也一定建了该列（这里只缺 2.0/2.1 新增列，才是真实可复演的形态）。
    """
    conn = sqlite3.connect(tmp_path / "wiki.db")
    try:
        conn.execute(
            "CREATE TABLE wiki_pages (page_id TEXT PRIMARY KEY, title TEXT, content TEXT, "
            "category TEXT, tags TEXT, updated_at TEXT)"
        )
        conn.execute(
            "INSERT INTO wiki_pages(page_id, title, content, updated_at) "
            "VALUES ('p1','旧页','正文','2026-11-25T00:00:00Z')"
        )
        conn.commit()
        db._migrate_wiki_2_0_columns(conn)
        assert set(WIKI_2_1_COLUMNS) <= _cols(conn, "wiki_pages")
        assert "idx_wiki_occurred" in _indexes(conn)
        row = conn.execute("SELECT content FROM wiki_pages WHERE page_id='p1'").fetchone()
        assert row[0] == "正文"
    finally:
        conn.close()


def test_skill_raw_migration_on_old_skills_table(tmp_path):
    """老 skills / skill_files（B0 前形态）跑迁移：四列 + mode 补齐，存量行不丢。"""
    conn = sqlite3.connect(tmp_path / "skills.db")
    try:
        conn.execute("CREATE TABLE skills (name TEXT PRIMARY KEY, content TEXT NOT NULL)")
        conn.execute("CREATE TABLE skill_files (skill_name TEXT, rel_path TEXT, "
                     "content BLOB, size INTEGER, sha256 TEXT, updated_at TEXT, "
                     "PRIMARY KEY (skill_name, rel_path))")
        conn.execute("INSERT INTO skills(name, content) VALUES ('pdf','# PDF')")
        conn.commit()

        db._migrate_skills_raw_md(conn)

        assert set(SKILL_2_1_COLUMNS) <= _cols(conn, "skills")
        assert "mode" in _cols(conn, "skill_files")
        assert conn.execute("SELECT content FROM skills WHERE name='pdf'").fetchone()[0] == "# PDF"
    finally:
        conn.close()


# ---------- 6. 索引 ----------


def test_timeline_and_scope_indexes_exist(tmp_path):
    """2.1 索引必须在：``idx_mem_timeline(occurred_at, seq)`` 供时间线排序，
    ``idx_mem_scope_role(scope, owner_role_id, status)`` 供角色基线隔离过滤。"""
    conn = db.connect_memory(tmp_path / "data")
    try:
        idx = _indexes(conn)
        assert {"idx_mem_timeline", "idx_mem_scope_role"} <= idx
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_mem_timeline'"
        ).fetchone()[0]
        assert "occurred_at" in sql and "seq" in sql
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_mem_scope_role'"
        ).fetchone()[0]
        assert "scope" in sql and "owner_role_id" in sql and "status" in sql
        # v1.1 护栏：已取消的 occurred_at_sort_key 索引不许残留
        assert "idx_mem_occurred_sort" not in idx
    finally:
        conn.close()


# ---------- 7. 配置默认值（不配 = 旧行为） ----------


def test_config_defaults_without_yaml(tmp_path, monkeypatch):
    """不写 yaml 时 9 个新键必须取到冻结默认值（缺省即零回归）。"""
    monkeypatch.setenv("SGME_CONFIG_PATH", str(tmp_path / "absent.yaml"))
    cfg = config.load_config()

    assert cfg["skills"]["write_enabled"] is True
    assert cfg["skills"]["hot_names"] == []
    assert cfg["skills"]["nominations_retention_days"] == 30
    assert cfg["prune"]["tool_keep_chars"] == 300
    assert cfg["prune"]["record_truncation"] is True
    assert cfg["memory"]["inject"]["i1_budget_tokens"] == 300
    assert cfg["memory"]["inject"]["i2_focus_days"] == 30
    assert cfg["memory"]["inject"]["i2_status_days"] == 7
    assert cfg["search"]["default_sources"] == ["memory", "wiki", "skills"]


def test_config_write_enabled_false_parses(tmp_path):
    """skills.write_enabled=false 必须解析为 False（写侧冻结闸，WP4 消费）。"""
    path = tmp_path / "sgme.yaml"
    path.write_text("skills:\n  write_enabled: false\n", encoding="utf-8")
    raw = config.load_sgme_config(path)
    parsed = config._parse_skills_section(raw["skills"])
    assert parsed["write_enabled"] is False
    assert parse_skills_config({"skills": {"write_enabled": False}}).write_enabled is False


def test_config_invalid_values_raise_value_error():
    """非法值抛 ValueError（与既有 skills.enabled 同款口径，便于上层降级）。"""
    with pytest.raises(ValueError):
        parse_skills_config({"skills": {"write_enabled": "yes"}})
    with pytest.raises(ValueError):
        parse_skills_config({"skills": {"enabled": "yes"}})
    with pytest.raises(ValueError):
        parse_skills_config({"skills": {"hot_names": "pdf"}})


def test_config_section_parser_falls_back_on_invalid_skills():
    """段解析层遇非法值降级为全默认（skills 段既有「不阻断启动」口径）。"""
    parsed = config._parse_skills_section({"write_enabled": "yes"})
    assert parsed["write_enabled"] is True
    assert parsed["hot_names"] == []


# ---------- 8. hot_names 类型校验 ----------


def test_hot_names_rejects_string_and_keeps_list():
    """hot_names 传字符串**显式拒绝**（不做静默转 list：配错要报错，不要猜）。

    传合法列表时按名去空白后保留顺序（顺序即热度优先级，由 WP4 消费）。
    """
    with pytest.raises(ValueError):
        parse_skills_config({"skills": {"hot_names": "pdf"}})
    with pytest.raises(ValueError):
        parse_skills_config({"skills": {"hot_names": ["pdf", 3]}})

    sc = parse_skills_config({"skills": {"hot_names": ["pdf", " xlsx ", ""]}})
    assert sc.hot_names == ["pdf", "xlsx"]


# ---------- 9. enum_alias：存量枚举归一 ----------


def test_route_effective_maps_legacy_aliases():
    """2.0 存量 route 别名 → 2.1 六值。"""
    assert enum_alias.route_effective("skill_candidate") == "skill"
    assert enum_alias.route_effective("wiki_candidate") == "wiki"


def test_route_effective_defaults_and_passthrough():
    """空值 → memory；2.1 六值原样；未知值原样（绝不抛错，避免老数据炸读路径）。"""
    assert enum_alias.route_effective(None) == "memory"
    assert enum_alias.route_effective("") == "memory"
    for value in enum_alias.ROUTE_VALUES:
        assert enum_alias.route_effective(value) == value
    assert enum_alias.route_effective("legacy_unknown_route") == "legacy_unknown_route"


def test_certainty_effective_maps_legacy_aliases():
    """2.0 存量 certainty → 2.1 有序三值（tentative/discussing/probable → inferred）。"""
    assert enum_alias.certainty_effective("tentative") == "inferred"
    assert enum_alias.certainty_effective("discussing") == "inferred"
    assert enum_alias.certainty_effective("probable") == "inferred"
    # confirmed 同名同义：复用旧列后不需要映射
    assert enum_alias.certainty_effective("confirmed") == "confirmed"
    assert enum_alias.certainty_effective("reported") == "reported"


def test_certainty_effective_empty_and_unknown():
    """空值 → None（未知不许被当成 inferred 参与升级判断）；未知值原样返回。"""
    assert enum_alias.certainty_effective(None) is None
    assert enum_alias.certainty_effective("   ") is None
    assert enum_alias.certainty_effective("brand_new_value") == "brand_new_value"


def test_enum_alias_has_no_side_dependencies():
    """枚举归一层必须零 DB / 零配置依赖（读路径到处 import，不能引环）。

    断言模块不引入 sqlite3 / sgme.config：这层被检索、注入、时间线、管理面共用，
    任何重依赖都会把轻量读路径拖成"导入即连库"。
    """
    import inspect

    src = inspect.getsource(enum_alias)
    for forbidden in ("import sqlite3", "from sgme.config", "import sgme.config"):
        assert forbidden not in src, f"enum_alias 不许依赖 {forbidden}"


# ---------- 附加：配置新段不会改变既有键 ----------


def test_prune_and_memory_merge_ignores_unknown_keys():
    """合并函数只认已知键（未知键不落到运行期，防拼写错静默生效）。"""
    merged = config._merge_prune_config(
        {"tool_keep_chars": 120, "record_truncation": False, "typo_key": 1}
    )
    assert merged == {"tool_keep_chars": 120, "record_truncation": False}

    merged = config._merge_memory_config({"inject": {"i1_budget_tokens": 500, "bogus": 1}})
    assert merged["inject"]["i1_budget_tokens"] == 500
    assert "bogus" not in merged["inject"]


def test_search_default_sources_rejects_empty_list():
    """空列表非法 → 兜底三源全开（避免「配了空数组 → 检索什么都不查」）。"""
    merged = config._merge_search_config({"default_sources": []})
    assert merged["default_sources"] == config.DEFAULT_SEARCH_CONFIG["default_sources"]
