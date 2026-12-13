"""sgme/data/skills_dao.py：skills.db 数据访问层（T-112 技能索引持久化）。

架构约束：data 层是**唯一**数据库操作出口（AGENTS.md 模块边界），
operations 层不得直接写 SQL；本模块只管库，不管业务语义与降级策略。

设计要点（2026-08-29）：
- 全文检索走 FTS5 外部内容表 `skills_fts`，索引列为 jieba 分词后的 `*_seg`
  （分词由 `sgme.segment` 统一提供，写入时计算，触发器同步虚表）。
- **列加权**：技能名是最强信号，BM25 按 `name_seg:description_seg:content_seg = 10:5:1`
  加权——修「库里有名为 pdf 的技能却搜不到」这类长句稀释问题。
- **停用词过滤**：中文虚词/口语填料（帮我、一下、里的…）不进查询串，
  否则长句里噪声词累加会盖过高 IDF 的实词（实测长句 vs 关键词 top-5 交集仅 33%）。
- 向量读写**不在本模块**（走 `data/search/vector.py`，sqlite-vec + numpy 双路）。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any

from sgme.segment import segment, segment_terms

# ---------- B0（2.1）：raw_md 单一真相的常量与解析内核 ----------
#: 默认权限位（0o644 = 420）；Windows 侧无 POSIX 语义时按此值落盘
DEFAULT_RAW_MODE = 0o644
#: raw_source 合法取值（回填期留痕，不参与运行时判定）
RAW_SOURCE_FILE = "file"
RAW_SOURCE_RECONSTRUCTED = "reconstructed"
RAW_SOURCE_DRIFT = "drift"
RAW_SOURCES: tuple[str, ...] = (RAW_SOURCE_FILE, RAW_SOURCE_RECONSTRUCTED, RAW_SOURCE_DRIFT)

# frontmatter 围栏（与 sgme.skills.indexer._FM_RE 同口径：剥围栏只认文件开头的 ---）
_RAW_FM_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)

# ---------- 中文停用词（保守：只滤虚词与口语填料，保留动词/名词实词） ----------
# 收录原则：①语法性虚词（助词/介词/代词/量词）②高频口语填料（帮我、一下）
# 不收录：可能承载检索意图的实词（如「读取」「生成」「分析」）
_STOPWORDS: frozenset[str] = frozenset(
    {
        # 助词 / 语气词
        "的", "了", "着", "过", "得", "地", "吧", "呢", "啊", "哦", "嗯", "嘛", "呀",
        # 代词
        "我", "你", "他", "她", "它", "我们", "你们", "他们", "咱", "人家",
        "这", "那", "哪", "这个", "那个", "哪个", "这些", "那些", "此", "该", "其",
        # 介词 / 连词
        "在", "从", "到", "向", "往", "对", "对于", "关于", "给", "让", "被", "把",
        "和", "与", "或", "及", "而", "且", "则", "若", "如", "为", "为了", "以",
        "之", "所", "由", "于",
        # 副词 / 程度
        "很", "太", "非", "不", "没", "无", "也", "都", "就", "还", "又", "再",
        "更", "最", "只", "才", "已", "正", "正在",
        # 疑问 / 泛指
        "什么", "怎么", "怎样", "如何", "为什么", "哪", "谁",
        # 量词 / 泛指数量
        "一", "一个", "一下", "一些", "一点", "个", "们", "些", "种",
        # 口语填料（长句查询的主要噪声源）
        "帮", "帮我", "帮我看", "我想", "我要", "可以", "能否", "麻烦", "请",
        "里", "里面", "中的", "上面", "下面", "这里", "那里",
    }
)

# BM25 列权重（顺序对应 skills_fts 的列：name_seg, description_seg, content_seg, name）
# 技能名命中权重最高——name 是唯一性最强、噪声最小的信号。
_BM25_WEIGHTS = (10.0, 5.0, 1.0)

# T-401：依赖强度白名单——strong=缺了就跑不通（写侧删除应拦），weak=顺带一提（只提示）
VALID_STRENGTHS: frozenset[str] = frozenset({"strong", "weak"})


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- raw_md 内核（单一真相的解析 / 重建 / 校验） ----------


def _as_text(v: Any) -> str:
    """任意标量 → 去空白字符串（None → ''，YAML 的 1.0 之类也归一成文本）。"""
    if v is None:
        return ""
    return str(v).strip()


def _as_tags(v: Any) -> list[str]:
    """frontmatter/记录里的 tags → 字符串列表（list 直取，标量按逗号切分）。"""
    if v is None:
        return []
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    return [t.strip() for t in str(v).split(",") if t.strip()]


def split_raw_md(raw: bytes | str | None) -> tuple[dict[str, Any], str]:
    """SKILL.md 原字节/原文 → ``(frontmatter dict, 正文原文)``。

    与 ``sgme.skills.indexer.parse_skill_md`` **同口径**（同一条围栏正则）：无 frontmatter
    时 meta 为空 dict、body 为全文；YAML 不可用/损坏时 meta 退化为空 dict（正文照读，
    绝不因 frontmatter 坏掉而丢技能）。
    """
    if raw is None:
        return {}, ""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    m = _RAW_FM_RE.match(text)
    if not m:
        return {}, text
    meta: dict[str, Any] = {}
    try:
        import yaml

        loaded = yaml.safe_load(m.group(1))
        if isinstance(loaded, dict):
            meta = loaded
    except Exception:
        meta = {}
    return meta, text[m.end():]


def render_raw_md(meta: dict[str, Any], body: str) -> bytes:
    """``meta + body`` → SKILL.md 字节（``reconstructed`` 场景的最小重建格式）。

    格式与 ``sgme.skills.store.render_skill_md`` 一致（``---`` 围栏 + 空行 + 正文 + LF），
    保证「重建字节 → 再解析」的投影可逆（content 不变）。
    """
    items = {k: v for k, v in (meta or {}).items() if v not in (None, "", [], {})}
    try:
        import io

        import yaml

        buf = io.StringIO()
        yaml.safe_dump(items, buf, allow_unicode=True, sort_keys=False)
        fm = buf.getvalue().rstrip("\n")
    except Exception:
        # yaml 不可用：手写最简序列化（标量 / 字符串列表）
        lines: list[str] = []
        for k, v in items.items():
            if isinstance(v, list):
                lines.append(f"{k}:")
                lines.extend(f"  - {x}" for x in v)
            else:
                lines.append(f"{k}: {v}")
        fm = "\n".join(lines)
    return f"---\n{fm}\n---\n\n{(body or '').strip()}\n".encode("utf-8")


def raw_sha256(raw: bytes) -> str:
    """对**原字节**算 sha256（与 content 的正文指纹是两套口径，勿混用）。"""
    return hashlib.sha256(raw).hexdigest()


def raw_drift_reason_of(row: dict[str, Any]) -> str | None:
    """单行漂移判定：返回人可读原因串；无漂移返回 ``None``（纯函数，读路径与脚本共用）。

    判定两条（B0 口径）：
    1. ``raw_sha256`` 对 ``raw_md`` 重算**必须相等**——不等即原始字节被改写；
    2. ``content`` 必须等于 ``raw_md`` 的**正文投影**（strip 后比较）——不等即缓存被污染。

    **老行（``raw_md IS NULL``，回填脚本尚未跑）不算漂移**：此时 ``content`` 是唯一可用
    源，判定为漂移会让全库读路径瘫痪（迁移期兼容，回填后该分支自然消失）。
    """
    raw = row.get("raw_md")
    if not raw:
        return None
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    stated = _as_text(row.get("raw_sha256"))
    actual = raw_sha256(raw)
    if not stated:
        return "raw_sha256 缺失（raw_md 无法校验完整性）"
    if stated != actual:
        return (
            f"raw_sha256 与 raw_md 重算不符（存 {stated[:12]}… / 实 {actual[:12]}…）"
        )
    _, body = split_raw_md(raw)
    content = row.get("content")
    content_text = content if isinstance(content, str) else ""
    if body.strip() != content_text.strip():
        return "content 与 raw_md 的正文投影不一致（派生缓存已污染）"
    return None


class RawDriftError(Exception):
    """原始字节与派生缓存指纹不一致（2.1：**拒绝服务**，不是「标 drift 继续跑」）。

    data 层只表达事实，错误码翻译（``ERR_SKILL_RAW_DRIFT``）由 operations 层负责。
    """

    def __init__(self, name: str, reason: str):
        super().__init__(f"技能原始字节校验失败: {name}——{reason}")
        self.name = name
        self.reason = reason


def _row_to_skill(r: sqlite3.Row) -> dict[str, Any]:
    """库行 → 技能字典（tags 由 JSON 字符串还原为列表）。

    ⚠️ 必删 ``raw_md``（BLOB）：``dict(row)`` 会把整列字节带给端点，JSON 序列化直接
    500。需要原始字节的调用方走显式 ``get_skill_raw`` / ``get_skill_row``。
    ``raw_sha256`` / ``raw_mode`` / ``raw_source`` 是标量，保留给管理面看产线。
    """
    d = dict(r)
    tags = d.get("tags")
    if isinstance(tags, str):
        try:
            d["tags"] = json.loads(tags)
        except Exception:
            d["tags"] = [t for t in tags.split(",") if t]
    elif tags is None:
        d["tags"] = []
    # 分词列不对外（内部索引列）
    d.pop("content_seg", None)
    d.pop("description_seg", None)
    # 原始字节不对外（BLOB，端点序列化会炸）；要字节用 get_skill_raw / get_skill_row
    d.pop("raw_md", None)
    return d


# ---------- 写入 ----------


def upsert_skill(conn: sqlite3.Connection, rec: dict[str, Any]) -> None:
    """写入/更新单条技能（幂等，按 name 主键冲突即更新）。

    **2.1 写路径铁律：只写 ``raw_md``**（SKILL.md 完整原字节，单一真相），
    ``content`` 不再由调用方直接落库，而是**由 raw_md 解析 frontmatter 后投影重建**
    （正文，不含 frontmatter）。元数据（description/category/tags/version/pattern）
    同样以 raw_md 的 frontmatter 为准，缺失时回退记录里给的字段。

    Args:
        rec: 含 name / sha256（正文指纹）与 content；可选
             raw_md（bytes，原字节）/ raw_mode（权限位）/ raw_source（file|reconstructed|drift）
             / description / category / tags / version / pattern / source / origin_path。
             只给正文（无 raw_md）时按既有行为重建最小 frontmatter 写入 raw_md，
             并标 ``raw_source='reconstructed'``。
    """
    raw_md = rec.get("raw_md")
    if isinstance(raw_md, str):
        raw_md = raw_md.encode("utf-8")
    raw_source = _as_text(rec.get("raw_source"))
    content_in = rec.get("content") or ""
    if not isinstance(content_in, str):
        content_in = str(content_in)

    if not raw_md:
        # 只给了正文：按既有行为重建最小 frontmatter（投影回来仍是同一份正文）
        meta: dict[str, Any] = {"name": rec["name"]}
        if _as_text(rec.get("description")):
            meta["description"] = _as_text(rec.get("description"))
        if _as_text(rec.get("version")):
            meta["version"] = _as_text(rec.get("version"))
        if _as_text(rec.get("pattern")):
            meta["pattern"] = _as_text(rec.get("pattern"))
        if _as_text(rec.get("category")):
            meta["category"] = _as_text(rec.get("category"))
        tags_for_md = _as_tags(rec.get("tags"))
        if tags_for_md:
            meta["tags"] = tags_for_md
        raw_md = render_raw_md(meta, content_in)
        raw_source = RAW_SOURCE_RECONSTRUCTED
    if raw_source not in RAW_SOURCES:
        raw_source = RAW_SOURCE_FILE

    # 权限位只取 rwx 三位组（不记 owner/group）；非法/缺失回默认 0o644
    try:
        raw_mode = int(rec.get("raw_mode") or DEFAULT_RAW_MODE) & 0o777
    except (TypeError, ValueError):
        raw_mode = DEFAULT_RAW_MODE
    if not raw_mode:
        raw_mode = DEFAULT_RAW_MODE

    fm, body = split_raw_md(raw_md)
    # content 降级为「raw_md 的可重建缓存」：正文投影（strip 口径与 indexer 一致）
    content = body.strip()

    tags = _as_tags(fm.get("tags")) or _as_tags(rec.get("tags"))
    # 固定首标 "skill" 是检索侧口径（indexer 会补）；frontmatter 没写时不丢
    rec_tags = _as_tags(rec.get("tags"))
    if "skill" in rec_tags and "skill" not in tags:
        tags.insert(0, "skill")
    tags_json = json.dumps(tags, ensure_ascii=False)
    description = _as_text(fm.get("description")) or _as_text(rec.get("description"))
    category = _as_text(fm.get("category")) or _as_text(rec.get("category")) or None
    version = _as_text(fm.get("version")) or _as_text(rec.get("version")) or None
    pattern = _as_text(fm.get("pattern")) or _as_text(rec.get("pattern")) or None

    now = _now()
    conn.execute(
        """
        INSERT INTO skills (name, sha256, name_seg, description, description_seg, category, tags,
                            version, pattern, source, origin_path, content, content_seg,
                            content_len, updated_at, synced_at, status,
                            raw_md, raw_sha256, raw_mode, raw_source)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(name) DO UPDATE SET
          sha256=excluded.sha256, name_seg=excluded.name_seg,
          description=excluded.description,
          description_seg=excluded.description_seg, category=excluded.category,
          tags=excluded.tags, version=excluded.version, pattern=excluded.pattern,
          source=excluded.source, origin_path=excluded.origin_path,
          content=excluded.content, content_seg=excluded.content_seg,
          content_len=excluded.content_len, updated_at=excluded.updated_at,
          synced_at=excluded.synced_at,
          raw_md=excluded.raw_md, raw_sha256=excluded.raw_sha256,
          raw_mode=excluded.raw_mode, raw_source=excluded.raw_source
        """,
        (
            rec["name"],
            rec.get("sha256") or "",
            segment(rec["name"]),
            description,
            segment(description),
            category,
            tags_json,
            version,
            pattern,
            rec.get("source") or None,
            rec.get("origin_path") or None,
            content,
            segment(content),
            len(content),
            now,
            now,
            rec.get("status") or "active",
            sqlite3.Binary(raw_md),
            raw_sha256(raw_md),
            raw_mode,
            raw_source,
        ),
    )


def delete_skill(conn: sqlite3.Connection, name: str) -> None:
    """删除技能（连带清向量与 uses 边；FTS 由触发器同步）。"""
    conn.execute("DELETE FROM skills WHERE name=?", (name,))
    conn.execute("DELETE FROM skill_vectors WHERE name=?", (name,))
    conn.execute("DELETE FROM skill_uses WHERE src=? OR dst=?", (name, name))


def set_status(
    conn: sqlite3.Connection,
    name: str,
    status: str,
    *,
    enforce_transition: bool = True,
) -> bool:
    """改技能生命周期状态（五态状态机 + 2.0 存量 active/tombstone）。

    软删/恢复的入口用它，让删除动作**立即**在检索层生效，而不必等下一次
    sync_index 才把 frontmatter 的 deprecated 标记带进库。
    返回是否命中一行；老库没有 status 列时直接返回 False（不抛错）。

    T-477：``status`` 走 ``data.skill_status`` 白名单 + 迁移表校验——
    ``candidate → approved`` 这类跳级、``approved → candidate`` 这类回退
    一律 ``ValueError``（同值幂等放行）。``enforce_transition=False`` 仅供
    迁移/回填脚本在已知历史态时绕过（默认必须校验）。
    """
    from sgme.data import skill_status

    target = skill_status.validate_status(status)
    if not _has_status_column(conn):
        return False
    row = conn.execute("SELECT status FROM skills WHERE name=?", (name,)).fetchone()
    if row is None:
        return False
    if enforce_transition:
        skill_status.validate_transition(row[0] or skill_status.STATUS_ACTIVE, target)
    cur = conn.execute("UPDATE skills SET status=? WHERE name=?", (target, name))
    return cur.rowcount > 0


def replace_uses(
    conn: sqlite3.Connection,
    name: str,
    uses: list[str],
    strengths: dict[str, str] | None = None,
    strength: str = "weak",
) -> None:
    """全量替换某技能的 uses 出向依赖（幂等）。

    Args:
        name: 源技能名。
        uses: 依赖目标名列表（空/None = 清空出边）。
        strengths: {dst: 'strong'|'weak'} 按边指定强度（T-402），优先于 strength。
        strength: 统一强度兜底（T-401），默认 weak——存量 frontmatter 无强度信息时
            按最宽松语义落库，不阻塞既有删除/改名。
        strengths/strength 均先校验后删边，避免「删了旧边却写不进新边」的半截状态。
    """
    from sgme.data.skill_gate import normalize_strength

    strengths = strengths or {}
    if strength not in VALID_STRENGTHS:
        raise ValueError(
            f"非法依赖强度: {strength!r}（合法值: {sorted(VALID_STRENGTHS)}）"
        )
    conn.execute("DELETE FROM skill_uses WHERE src=?", (name,))
    for dst in uses or []:
        if dst:
            conn.execute(
                "INSERT OR IGNORE INTO skill_uses (src, dst, strength) VALUES (?,?,?)",
                (name, dst, normalize_strength(strengths.get(dst, strength))),
            )


def set_skill_status(conn: sqlite3.Connection, name: str, status: str) -> None:
    """标记技能状态（active/tombstone，T-402 门禁用）。"""
    conn.execute("UPDATE skills SET status=? WHERE name=?", (status, name))


# ---------- 读取 ----------


def get_skill(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    """取单条技能（含 content 全文，**不含** raw_md 字节）。不存在返回 None。"""
    cur = conn.execute("SELECT * FROM skills WHERE name=?", (name,))
    r = cur.fetchone()
    return _row_to_skill(r) if r else None


def get_skill_row(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    """取单条技能的**全列行**（含 raw_md 原始字节），供读路径做指纹校验/字节流转。

    与 ``get_skill`` 的分工：``get_skill`` 是端点/列表用的可序列化投影（已剔 BLOB），
    本函数是「需要字节或需要校验」的调用方入口；老库无 raw 列时按缺省值兜底，
    不因迁移未跑而炸。
    """
    cur = conn.execute("SELECT * FROM skills WHERE name=?", (name,))
    r = cur.fetchone()
    if r is None:
        return None
    d = dict(r)
    tags = d.get("tags")
    if isinstance(tags, str):
        try:
            d["tags"] = json.loads(tags)
        except Exception:
            d["tags"] = [t for t in tags.split(",") if t]
    elif tags is None:
        d["tags"] = []
    d.pop("content_seg", None)
    d.pop("description_seg", None)
    # 老库可能没有 raw 四列（迁移未跑）→ 补齐为「无原始字节」形态
    d.setdefault("raw_md", None)
    d.setdefault("raw_sha256", None)
    d.setdefault("raw_source", None)
    # raw_mode 缺省即合法默认值（420 = 0o644）
    if d.get("raw_mode") is None:
        d["raw_mode"] = DEFAULT_RAW_MODE
    return d


def get_skill_raw(conn: sqlite3.Connection, name: str) -> bytes | None:
    """取技能 SKILL.md 的**原始字节**（raw_md）；无行/无字节返回 None。

    显式字节出口（材料化、包通道、回填脚本都用它）——BLOB 不走 ``get_skill``，
    避免被带到端点响应里炸 JSON 序列化。
    """
    row = conn.execute("SELECT raw_md FROM skills WHERE name=?", (name,)).fetchone()
    if row is None:
        return None
    raw = row["raw_md"] if isinstance(row, sqlite3.Row) else row[0]
    if not raw:
        return None
    return raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)


def verify_raw(conn: sqlite3.Connection, name: str) -> str | None:
    """读路径指纹校验：无漂移返回 ``None``，漂移返回原因串；行不存在返回 None。

    调用方（operations 层）在**取记录时**调用它——不一致即拒绝服务
    （``ERR_SKILL_RAW_DRIFT``），绝不返回可疑正文。
    """
    row = get_skill_row(conn, name)
    if row is None:
        return None
    return raw_drift_reason_of(row)


def mark_raw_source(conn: sqlite3.Connection, name: str, source: str) -> int:
    """改 ``raw_source`` 留痕（回填脚本用）；返回受影响行数，非法取值抛 ValueError。

    只动留痕列，**不动** raw_md / raw_sha256 / content——留痕与真相分离。
    """
    if source not in RAW_SOURCES:
        raise ValueError(f"非法 raw_source: {source!r}（合法值: {sorted(RAW_SOURCES)}）")
    cur = conn.execute("UPDATE skills SET raw_source=? WHERE name=?", (source, name))
    return cur.rowcount


def _has_status_column(conn: sqlite3.Connection) -> bool:
    """skills 表是否有 status 列（T-402 迁移后才会有；老库/只读测试库可能没有）。

    不假设列一定存在，避免在未迁移的库上直接抛 "no such column: status"。
    """
    try:
        return any(r[1] == "status" for r in conn.execute("PRAGMA table_info(skills)"))
    except sqlite3.Error:
        return False


_LIST_COLUMNS = (
    "name, description, category, tags, version, pattern, source, updated_at"
)


def _list_conds(
    conn: sqlite3.Connection,
    category: str | None,
    include_tombstone: bool,
    include_deprecated: bool,
    include_drafts: bool = False,
) -> tuple[list[str], list[Any]]:
    """L0 列表的过滤条件（list_skills 的两条分支共用，保证口径一致）。

    T-477：``include_drafts=False``（默认）时排除草稿（candidate）与失败反例件
    （rejected）——D-89「检索默认不返回草稿」对列表同样成立；管理面显式传
    ``include_drafts=True`` 才可见。
    """
    conds: list[str] = []
    params: list[Any] = []
    if category:
        conds.append("category=?")
        params.append(category)
    if not include_tombstone and _has_status_column(conn):
        conds.append("COALESCE(status,'active') != 'tombstone'")
    if not include_deprecated and _has_status_column(conn):
        conds.append("COALESCE(status,'active') != 'deprecated'")
    if not include_drafts and _has_status_column(conn):
        conds.append("COALESCE(status,'active') NOT IN ('candidate','rejected')")
    return conds, params


def _hot_rows(
    conn: sqlite3.Connection,
    hot: list[str],
    conds: list[str],
    params: list[Any],
    limit: int | None,
) -> list[dict[str, Any]]:
    """热名单优先段：按给定顺序逐名取行（跳过不在库/墓碑/重复名）。"""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    where = (" WHERE " + " AND ".join(["name=?", *conds])) if conds else " WHERE name=?"
    sql = f"SELECT {_LIST_COLUMNS} FROM skills{where}"
    for name in hot:
        if name in seen:
            continue
        seen.add(name)
        if limit is not None and len(rows) >= limit:
            break
        r = conn.execute(sql, [name, *params]).fetchone()
        if r is not None:
            rows.append(_row_to_skill(r))
    return rows


def list_skills(
    conn: sqlite3.Connection,
    offset: int = 0,
    limit: int | None = None,
    category: str | None = None,
    include_tombstone: bool = False,
    include_deprecated: bool = True,
    hot_first: list[str] | None = None,
    include_drafts: bool = False,
) -> list[dict[str, Any]]:
    """L0 索引列表（轻量投影，不含 content；按名排序，支持 category 过滤）。

    T-401/T-402 生命周期：默认**排除 tombstone**（已改名/已废弃的墓碑技能不该
    出现在列表里让人误以为可用）；``include_tombstone=True`` 供管理面/排查用。
    ``include_deprecated=False`` 时连 deprecated 一起排除——面向 Agent 的列表
    走这个口径（停用件不该出现在可选项里）；管理面/追溯保持默认 True。
    老库没有 status 列时按 active 处理（COALESCE 兜底）。
    T-477：``include_drafts=False``（默认）排除 candidate / rejected（D-89）。

    B0（2.1）热名单优先（``hot_first``）：
    - 非空且 ``offset == 0`` → 先按**给定顺序**输出这批名字（跳过不在库/墓碑/
      已废弃/重复的），再按 ``name ASC`` 补足到 ``limit``；
    - 空/None → 行为与旧实现**逐条一致**（零回归）；``offset > 0`` → 忽略热名单，
      纯字典序分页（分页不重复不遗漏）。
    """
    conds, params = _list_conds(
        conn, category, include_tombstone, include_deprecated, include_drafts
    )
    hot = [str(n).strip() for n in (hot_first or []) if str(n).strip()]

    if hot and offset == 0:
        rows = _hot_rows(conn, hot, conds, params, limit)
        remaining = None if limit is None else max(0, limit - len(rows))
        if remaining is None or remaining > 0:
            used = {r["name"] for r in rows}
            sql = f"SELECT {_LIST_COLUMNS} FROM skills"
            base_conds = list(conds)
            base_params = list(params)
            if used:
                placeholders = ",".join("?" for _ in used)
                base_conds.append(f"name NOT IN ({placeholders})")
                base_params.extend(sorted(used))
            if base_conds:
                sql += " WHERE " + " AND ".join(base_conds)
            sql += " ORDER BY name ASC"
            if remaining is not None:
                sql += " LIMIT ?"
                base_params.append(remaining)
            rows.extend(_row_to_skill(r) for r in conn.execute(sql, base_params).fetchall())
        return rows

    sql = f"SELECT {_LIST_COLUMNS} FROM skills"
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY name ASC"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    return [_row_to_skill(r) for r in conn.execute(sql, params).fetchall()]


def count_skills(
    conn: sqlite3.Connection, category: str | None = None, include_tombstone: bool = False,
    include_deprecated: bool = True, include_drafts: bool = False,
) -> int:
    """技能总数（可选按 category 过滤；与 list_skills 口径一致，默认排除墓碑）。

    T-477：``include_drafts=False``（默认）排除 candidate / rejected。
    """
    sql = "SELECT COUNT(*) AS n FROM skills"
    conds: list[str] = []
    params: list[Any] = []
    if category:
        conds.append("category=?")
        params.append(category)
    if not include_tombstone and _has_status_column(conn):
        conds.append("COALESCE(status,'active') != 'tombstone'")
    if not include_deprecated and _has_status_column(conn):
        conds.append("COALESCE(status,'active') != 'deprecated'")
    if not include_drafts and _has_status_column(conn):
        conds.append("COALESCE(status,'active') NOT IN ('candidate','rejected')")
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    return int(conn.execute(sql, params).fetchone()["n"])


def list_categories(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """分类目录（含每类计数）——冷启动「地图」的结构化数据源。"""
    cur = conn.execute(
        """
        SELECT COALESCE(category,'(uncategorized)') AS category, COUNT(*) AS n
        FROM skills GROUP BY category ORDER BY n DESC, category ASC
        """
    )
    return [{"category": r["category"], "count": int(r["n"])} for r in cur.fetchall()]


# ---------- 全文检索（FTS5 + BM25 列加权 + 停用词过滤） ----------


def fts_query_terms(query: str) -> list[str]:
    """查询拆词：jieba 分词 → 去停用词 → 去重保序。

    停用词过滤是长句召回的关键（噪声词累加会盖过实词）。
    """
    terms: list[str] = []
    for t in segment_terms(query):
        t = t.strip()
        if not t or t in _STOPWORDS:
            continue
        if t not in terms:
            terms.append(t)
    return terms


def fts_search(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 10,
    category: str | None = None,
    include_deprecated: bool = False,
) -> list[dict[str, Any]]:
    """FTS5 BM25 检索（列加权 10:5:1，支持 category 结构化过滤）。

    返回 [{name, score, description, category, ...}]。⚠️ score 为 bm25() 原始
    **负分**，越小越相关（调用方若做 min-max 归一必须先取反，见 T-217 教训）。
    停用词过滤后无有效词 → 返回空列表（不报错）。

    ``include_deprecated=False``（默认）时排除 ``status='deprecated'`` 的技能：
    软删只是「停用」，停用件不该继续抢占召回位；``skill_get`` 仍可按名取全文。
    T-477：默认只返回在役态（active / verified / approved）——草稿 candidate
    与失败反例件 rejected 不进召回（D-89）；``include_deprecated=True`` 时
    仅放宽退役/墓碑，草稿与 rejected 仍被排除（管理面请走 list_skills）。
    """
    terms = fts_query_terms(query)
    if not terms:
        return []
    # OR 语义（对称 wiki_fts）；每个词加引号防 FTS5 语法注入
    match_expr = " OR ".join(f'"{t.replace(chr(34), chr(34) * 2)}"' for t in terms)
    weights = ", ".join(str(w) for w in _BM25_WEIGHTS)
    sql = f"""
        SELECT s.*, bm25(skills_fts, {weights}) AS score
        FROM skills_fts f
        JOIN skills s ON s.rowid = f.rowid
        WHERE skills_fts MATCH ?
    """
    params: list[Any] = [match_expr]
    if category:
        sql += " AND s.category=?"
        params.append(category)
    if _has_status_column(conn):
        # T-477：草稿/失败件恒不进召回；include_deprecated 只放宽退役/墓碑
        if include_deprecated:
            sql += " AND COALESCE(s.status,'active') NOT IN ('candidate','rejected')"
        else:
            sql += (
                " AND COALESCE(s.status,'active') IN"
                " ('active','verified','approved')"
            )
    sql += " ORDER BY score ASC LIMIT ?"  # bm25() 返回负值，越小越相关
    params.append(limit)
    return [_row_to_skill(r) for r in conn.execute(sql, params).fetchall()]


# ---------- 增量同步支撑 ----------


def list_all_sha(conn: sqlite3.Connection) -> dict[str, str]:
    """返回 {name: sha256} 全表指纹（增量比对用）。"""
    return {r["name"]: r["sha256"] for r in conn.execute("SELECT name, sha256 FROM skills")}


def all_skill_names(conn: sqlite3.Connection) -> set[str]:
    """主表全部技能名（T5c apply_skill_names 撞名校验用）。"""
    return {r[0] for r in conn.execute("SELECT name FROM skills").fetchall()}


def diff_records(conn: sqlite3.Connection, records: list[dict[str, Any]]) -> dict[str, list[str]]:
    """比对源记录与库内指纹，返回需要变更的名字集合。

    Returns:
        {"insert": [...], "update": [...], "delete": [...], "unchanged": [...]}
        —— insert/update 需要（重）计算向量；delete 需要清理向量与 uses 边。

    T-124b：sha 口径为 body（不含 frontmatter），category/version/pattern/description/
    tags 等元数据变更不改变 sha——sha 相同者追加元数据指纹比对，防 sync_index 对
    元数据变更失明（T-123 分类治理实测撞出）。
    T-402：uses 边与 strength 同样纳入指纹——只改 frontmatter.uses（body 不变）
    时依赖图也会刷新。
    """
    db_sha = list_all_sha(conn)
    src = {r["name"]: (r.get("sha256") or "") for r in records}

    def _meta_fp(r: dict[str, Any]) -> tuple:
        return (
            r.get("category") or "",
            r.get("version") or "",
            r.get("pattern") or "",
            r.get("description") or "",
            ",".join(sorted(r.get("tags") or [])),
            # T-402：uses 边与强弱标记也是同步判据——否则只改 frontmatter.uses
            # （body sha 不变）时依赖图永不更新
            ",".join(sorted(r.get("uses") or [])),
            ",".join(
                f"{k}:{v}" for k, v in sorted((r.get("uses_strength") or {}).items())
            ),
        )

    update: list[str] = []
    unchanged: list[str] = []
    for rec in records:
        n = rec["name"]
        s = rec.get("sha256") or ""
        if n not in db_sha:
            continue
        if db_sha[n] != s:
            update.append(n)
            continue
        # sha 相同：元数据指纹比对（frontmatter 五字段 + T-402 uses/strength）
        row = conn.execute(
            "SELECT category, version, pattern, description, tags FROM skills WHERE name=?",
            (n,),
        ).fetchone()
        if row is None:
            unchanged.append(n)
            continue
        try:
            db_tags = json.loads(row[4]) if row[4] else []
        except (json.JSONDecodeError, TypeError):
            db_tags = []
        db_edges = conn.execute(
            "SELECT dst, strength FROM skill_uses WHERE src=? ORDER BY dst", (n,)
        ).fetchall()
        db_fp = (
            row[0] or "",
            row[1] or "",
            row[2] or "",
            row[3] or "",
            ",".join(sorted(db_tags)),
            ",".join(r["dst"] for r in db_edges),
            ",".join(f"{r['dst']}:{r['strength'] or 'weak'}" for r in db_edges),
        )
        (update if db_fp != _meta_fp(rec) else unchanged).append(n)

    return {
        "insert": [n for n in src if n not in db_sha],
        "update": update,
        "delete": [n for n in db_sha if n not in src],
        "unchanged": unchanged,
    }


def vector_covered(conn: sqlite3.Connection) -> set[str]:
    """已有向量的技能名集合（避免重复 embed）。"""
    return {r["name"] for r in conn.execute("SELECT name FROM skill_vectors")}


def vector_state(conn: sqlite3.Connection) -> dict[str, tuple[str | None, str]]:
    """已有向量的 {name: (content_sha256, model)} 状态（T-287 版本化判据用）。

    与 vector_covered 的区别：带出向量对应的**内容指纹与模型**——
    判「是否需重嵌」= 无行 ‖ 指纹 ≠ 当前内容指纹 ‖ 模型 ≠ 当前配置模型。
    存量行 content_sha256 为 NULL（老库迁移后）→ 自然判待重嵌（清欠账）。
    """
    return {
        r["name"]: (r["content_sha256"], r["model"])
        for r in conn.execute(
            "SELECT name, content_sha256, model FROM skill_vectors"
        )
    }


# ---------- 依赖图 ----------


def find_incoming(conn: sqlite3.Connection, name: str) -> list[str]:
    """入向引用：哪些技能 uses 了 name（写侧删除/改名的阻塞信号源）。"""
    cur = conn.execute("SELECT src FROM skill_uses WHERE dst=? ORDER BY src", (name,))
    return [r["src"] for r in cur.fetchall()]


def find_incoming_edges(conn: sqlite3.Connection, name: str) -> list[dict[str, Any]]:
    """入向引用边（含 strength，T-401）：strong=硬拦，weak=只提示。

    与 find_incoming 同源同序；需要分级门禁的调用方用本函数。
    """
    cur = conn.execute(
        "SELECT src, strength FROM skill_uses WHERE dst=? ORDER BY src", (name,)
    )
    return [dict(r) for r in cur.fetchall()]


def find_outgoing(conn: sqlite3.Connection, name: str) -> list[str]:
    """出向依赖：name uses 了哪些技能。"""
    cur = conn.execute("SELECT dst FROM skill_uses WHERE src=? ORDER BY dst", (name,))
    return [r["dst"] for r in cur.fetchall()]


def find_outgoing_edges(conn: sqlite3.Connection, name: str) -> list[dict[str, Any]]:
    """出向依赖边（含 strength，T-402 读侧）：name uses 了哪些技能、各是什么强度。

    与 ``find_incoming_edges`` 对称；库优先读路径用它把 ``SkillRecord.uses`` /
    ``use_strengths`` 从 ``skill_uses`` 还原（扫盘路径是解析 frontmatter 得到）。
    """
    cur = conn.execute(
        "SELECT dst, strength FROM skill_uses WHERE src=? ORDER BY dst", (name,)
    )
    return [dict(r) for r in cur.fetchall()]


# ---------- 同步水位（对账 cron 用） ----------


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    cur = conn.execute("SELECT value FROM skill_sync_meta WHERE key=?", (key,))
    r = cur.fetchone()
    return r["value"] if r else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO skill_sync_meta (key, value, updated_at) VALUES (?,?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
        """,
        (key, value, _now()),
    )


def list_by_status(
    conn: sqlite3.Connection, status: str, limit: int = 200
) -> list[dict[str, Any]]:
    """按生命周期态列技能（轻量投影：name / status / raw_sha256）。

    用途：D21-39 的 ``candidate → verified`` 自动晋升扫描（梦境每日步骤）——判据
    按 ``raw_sha256`` 版本锚点算，所以把该列一并取出，调用方不必二次查库。
    """
    rows = conn.execute(
        "SELECT name, status, raw_sha256 FROM skills"
        " WHERE status = ? ORDER BY name LIMIT ?",
        (str(status or "").strip(), int(limit)),
    ).fetchall()
    return [dict(r) for r in rows]
