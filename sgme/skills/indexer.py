"""sgme/skills/indexer.py：技能记录收集 + 记录模型（ST-36 M1，可重建派生索引）。

技能**唯一来源** = 本地 git 工作区目录（<root>/<name>/SKILL.md，frontmatter 为准），
由配置 ``skills.source_dirs`` 指定；``index_all`` 仅扫该目录树。

⚠️ wiki 桥接已移除（2026-08-28）：此前技能曾通过 wiki_pages 的 ``skill`` 标签识别并
寄居在 wiki 库，现技能由 skills 模块自有 SKILL.md 管理。``collect_from_wiki`` 保留为
独立函数（测试 / 历史回滚用），**不再**被 ``index_all`` 调用——wiki 不再是技能来源。

索引器只做「扫描→结构化」，检索排序在 bm25.py / vectors.py；
全部纯函数无全局状态，测试与调用方自由组合。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from sgme.data import skill_status

# 技能清单文件（约定同 Hermes / progressive-skill）
SKILL_FILE = "SKILL.md"
# 名称白名单：字母/数字/下划线/中划线/点（防路径穿越，镜像 skills_hub._validate_name）
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
# frontmatter 围栏
_FM_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
# wiki skill 页 title 前缀
WIKI_TITLE_PREFIX = "skill:"


@dataclass
class SkillRecord:
    """单条技能索引记录（四级披露的数据底座）。

    Attributes:
        name: 技能名（kebab-case 白名单内）。
        description: 简介（frontmatter description，触发词窗口校验留给 M3 门禁）。
        tags: 标签列表（含固定首标 "skill"，供统一搜索过滤与展示）。
        category: 分类（git 版来自 frontmatter；wiki 版取 category 段去掉 skill/ 前缀）。
        version/pattern/uses: frontmatter 直传字段（uses = 显式依赖声明，入向引用一级信号源）。
        content: **正文**（已剥离 frontmatter，L2 直接下发；由 raw_md 投影而来的可重建缓存）。
        sha256: 正文指纹（缓存失效判据——commit SHA 的文件级等价物）。
        source: 来源标记（git | wiki）。
        origin_path: 来源路径（git 文件路径或 wiki page_id，溯源用）。
        raw_md: **单一真相**——SKILL.md 完整原字节（含 frontmatter 原文）。2.1 起写路径
            只认它：``content`` 由它解析 frontmatter 后重建，不再被直接写入。
        raw_mode: 原文件 POSIX 权限位（``& 0o777``；缺省 0o644=420，Windows 侧忽略）。
        raw_source: 字节来源留痕 ``file`` / ``reconstructed`` / ``drift``——
            **仅记录产线，不参与运行时判定**（判定只看 raw_sha256 与正文投影）。
    """

    name: str
    description: str = ""
    tags: list[str] = field(default_factory=list)
    category: str = ""
    version: str = ""
    pattern: str = ""
    uses: list[str] = field(default_factory=list)
    # T-402：{dst: 'strong'|'weak'} 依赖强度标记；缺省按 weak
    use_strengths: dict[str, str] = field(default_factory=dict)
    content: str = ""
    sha256: str = ""
    source: str = ""
    origin_path: str = ""
    # 生命周期状态（active / deprecated / tombstone）：frontmatter 的
    # deprecated: true 或 status 字段映射而来；检索与列表默认只出 active
    status: str = "active"
    # ---- B0（2.1）：raw 单一真相随记录携带（写路径只写它） ----
    raw_md: bytes = b""
    raw_mode: int = 0o644
    raw_source: str = "file"


def validate_name(name: str) -> str:
    """技能名安全校验（非空/无路径分隔符/无穿越/白名单字符），非法抛 ValueError。"""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("技能名不能为空")
    name = name.strip()
    if name in (".", "..") or "/" in name or "\\" in name or ".." in name:
        raise ValueError(f"非法技能名（路径分隔符/穿越）: {name!r}")
    if not _NAME_RE.match(name):
        raise ValueError(f"技能名含非法字符（仅允许字母/数字/下划线/中划线/点）: {name!r}")
    return name


def parse_skill_md(text: str) -> dict:
    """解析 SKILL.md：返回 {meta: dict, body: str}；无 frontmatter 时 meta 为空 dict。"""
    m = _FM_RE.match(text or "")
    if not m:
        return {"meta": {}, "body": text or ""}
    meta: dict = {}
    try:
        import yaml  # 项目已有依赖（config 层在用）

        loaded = yaml.safe_load(m.group(1))
        if isinstance(loaded, dict):
            meta = loaded
    except Exception:
        meta = {}
    return {"meta": meta, "body": text[m.end():]}


def _to_list(v) -> list[str]:
    """YAML 标量/列表归一为字符串列表。"""
    if v is None:
        return []
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    s = str(v).strip()
    return [s] if s else []


def _parse_uses(v) -> tuple[list[str], dict[str, str]]:
    """解析 frontmatter uses，返回 (目标名列表, {目标: strength})（T-402）。

    支持两种写法（默认 weak，保持存量技能零改动）：
        uses: [beta, gamma]
        uses:
          - name: beta
            strength: strong
    """
    names: list[str] = []
    strengths: dict[str, str] = {}
    items = v if isinstance(v, list) else ([v] if v is not None else [])
    for item in items:
        strength = "weak"
        raw = item
        if isinstance(item, dict):
            raw = item.get("name") or item.get("skill") or ""
            if str(item.get("strength") or "").strip().lower() == "strong":
                strength = "strong"
        s = str(raw or "").strip()
        if not s:
            continue
        name = validate_name(s)
        if name not in names:
            names.append(name)
        strengths[name] = strength
    return names, strengths


def _record_from_meta(
    name: str,
    meta: dict,
    body: str,
    source: str,
    origin: str,
    raw_md: bytes = b"",
    raw_mode: int = 0o644,
    raw_source: str = "file",
) -> SkillRecord:
    """frontmatter + 正文 → SkillRecord（可选携带原字节，供写路径直写 raw_md）。

    Args:
        name: 技能名。
        meta: frontmatter dict。
        body: 正文（已剥离 frontmatter）。
        source: 来源标记（git / wiki）。
        origin: 来源路径。
        raw_md: SKILL.md **完整原字节**；为空时由调用方/DAO 按正文重建。
        raw_mode: 原文件权限位（``& 0o777``）。
        raw_source: 字节来源留痕（file / reconstructed / drift）。
    """
    full = body.strip()
    uses, use_strengths = _parse_uses(meta.get("uses"))
    return SkillRecord(
        name=name,
        description=str(meta.get("description", "") or "").strip(),
        tags=_to_list(meta.get("tags")) or ["skill"],
        category=str(meta.get("category", "") or "").strip(),
        version=str(meta.get("version", "") or "").strip(),
        pattern=str(meta.get("pattern", "") or "").strip(),
        uses=uses,
        use_strengths=use_strengths,
        content=full,
        sha256=hashlib.sha256(full.encode("utf-8")).hexdigest(),
        source=source,
        origin_path=origin,
        status=_status_from_meta(meta),
        raw_md=raw_md,
        raw_mode=raw_mode,
        raw_source=raw_source,
    )


_VALID_STATUSES = skill_status.VALID_STATUSES


def _status_from_meta(meta: dict) -> str:
    """frontmatter → 生命周期状态（五态 + 2.0 存量 active/deprecated/tombstone）。

    ``deprecated: true`` 优先（remove_skill 软删写的就是这个标记），否则读
    ``status`` 字段；非法值回落 active，保证老库/手写 frontmatter 不炸。
    T-477：白名单与 DAO 同源（``data.skill_status.VALID_STATUSES``），
    candidate / verified / approved / rejected 均可由 frontmatter 声明
    （sync_index 只在新插入行生效；库内状态升级不被同步覆盖）。
    """
    deprecated = meta.get("deprecated")
    if isinstance(deprecated, str):
        deprecated = deprecated.strip().lower() in ("true", "1", "yes", "y")
    if deprecated:
        return skill_status.STATUS_DEPRECATED
    raw = str(meta.get("status", "") or "").strip().lower()
    return raw if raw in _VALID_STATUSES else skill_status.STATUS_ACTIVE


#: SKILL.md 默认权限位（0o644）；Windows 侧无 POSIX 语义时按此值回填，**不得**因此拒绝加载
DEFAULT_RAW_MODE = 0o644
#: 合法 raw_source 取值（回填期留痕；不参与运行时判定）
RAW_SOURCES: tuple[str, ...] = ("file", "reconstructed", "drift")


def file_mode(path: Path | str, default: int = DEFAULT_RAW_MODE) -> int:
    """取文件 POSIX 权限位（``& 0o777``）；stat 失败/Windows 语义缺失时回默认。

    权限位**只**承载 rwx 三位组，不记 owner/group——跨平台分发时 tar 保留原值，
    Windows 侧适配器忽略它（缺权限位绝不构成加载失败的理由）。
    """
    try:
        return int(Path(path).stat().st_mode) & 0o777 or default
    except OSError:
        return default


def collect_from_dir(root: str | Path) -> list[SkillRecord]:
    """扫描目录树：<root>/<name>/SKILL.md（两级分类目录也支持，取末段为名）。

    2.1 起每条记录携带 ``raw_md``（SKILL.md **完整原字节**）与 ``raw_mode``——
    写路径据此直写 ``skills.raw_md``（单一真相），正文 ``content`` 由它投影得到。
    """
    rootp = Path(root)
    out: list[SkillRecord] = []
    if not rootp.is_dir():
        return out
    for f in sorted(rootp.rglob(SKILL_FILE)):
        rel = f.relative_to(rootp)
        name = validate_name(rel.parent.name)
        try:
            raw = f.read_bytes()
        except OSError:
            continue
        # 非法编码不让整棵树扫描失败：原字节仍是真相，解析侧以替换符降级
        text = raw.decode("utf-8", errors="replace")
        parsed = parse_skill_md(text)
        rec = _record_from_meta(
            name, parsed["meta"], parsed["body"], "git", str(f),
            raw_md=raw, raw_mode=file_mode(f),
        )
        if "skill" not in rec.tags:
            rec.tags.insert(0, "skill")
        out.append(rec)
    return out


def _is_clean_name(s: str) -> bool:
    """是否全由技能名白名单字符组成（[A-Za-z0-9_.-]）。"""
    return bool(s) and bool(re.fullmatch(r"[A-Za-z0-9_.-]+", s or ""))


def _ascii_slug(s: str) -> str:
    """仅保留白名单字符，折叠连续分隔符，去首尾分隔符。

    用于把中文 title / page_id 规整为 ASCII 片段（如 '技能库-ff769a90' → 'ff769a90'）。
    """
    kept = [c for c in (s or "") if _NAME_RE.match(c)]
    out = re.sub(r"[-_.]+", "-", "".join(kept))
    return out.strip("-._")


def _wiki_skill_name(title: str, category: str, page_id: str) -> str:
    """为 wiki skill 页推导合法 ASCII 技能名（白名单 [A-Za-z0-9_.-]）。

    优先级：title 的 'skill:' 前缀 > category 子段(skill/X) > 净化 title > page_id ASCII 残段；
    全部失败返回 ''（调用方跳过并记告警）。
    """
    title = (title or "").strip()
    category = (category or "").strip()
    low_cat = category.lower()

    if title.lower().startswith(WIKI_TITLE_PREFIX):
        cand = title[len(WIKI_TITLE_PREFIX):].strip()
    elif low_cat.startswith("skill/") and len(category) > len("skill/"):
        cand = category[len("skill/"):].strip()
    elif low_cat == "skill":
        cand = ""
    else:
        cand = ""

    # 非全 ASCII 名（如中文 title）→ 回退净化 title，再回退 page_id 残段
    if not _is_clean_name(cand):
        cand = _ascii_slug(title) or _ascii_slug(page_id)
    if not _is_clean_name(cand):
        cand = _ascii_slug(cand)
    return cand


def collect_from_wiki(conn: sqlite3.Connection | None) -> list[SkillRecord]:
    """【已弃用 / 不再接入 index_all】从 wiki_pages 收集 skill 标记活跃页。

    ⚠️ 2026-08-28 起 **wiki 不再是技能来源**：``index_all`` 已不再调用本函数，
    技能统一由 ``source_dirs`` 的 SKILL.md 管理。本函数仅保留供历史回滚与
    单测使用（``tests/test_skills_indexer.py`` 直接调用验证其逻辑）。

    历史判定条件（仅作留存参考）：tags 含 'skill' 或 category 以 'skill' 开头。
    连接为 None 或查询异常时返回空列表（容错隔离）。
    """
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT page_id, title, content, category, tags FROM wiki_pages "
            "WHERE status='active' AND (tags LIKE '%skill%' OR lower(category) LIKE 'skill%') "
            "ORDER BY title"
        ).fetchall()
    except Exception:
        return []
    out: list[SkillRecord] = []
    seen: set[str] = set()
    for r in rows:
        # ⚠️ 不依赖外部 row_factory（裸 sqlite3.connect 调用时 r 是元组；
        #    生产 FastAPI wiki_conn 设了 row_factory。此处按位置取列 + Row 兼容）
        if isinstance(r, sqlite3.Row):
            page_id, title, content, category, tags = (
                r["page_id"], r["title"], r["content"], r["category"], r["tags"])
        else:
            page_id, title, content, category, tags = (r[0], r[1], r[2], r[3], r[4])
        title = title or ""
        name = _wiki_skill_name(title, category or "", str(page_id))
        if not name:
            continue
        # 同名消歧：追加 page_id 稳定哈希末 4 位（hashlib 非进程随机，可复现）
        if name in seen:
            suffix = hashlib.sha256(str(page_id).encode("utf-8")).hexdigest()[:4]
            name = f"{name}-{suffix}"
        seen.add(name)
        cat = (category or "").strip().removeprefix("skill/")
        out.append(SkillRecord(
            name=name,
            description="",
            tags=["skill"],
            category=cat,
            content=(content or "").strip(),
            sha256=hashlib.sha256((content or "").encode("utf-8")).hexdigest(),
            source="wiki",
            origin_path=title,
        ))
    return out


def merge_records(*groups: list[SkillRecord]) -> list[SkillRecord]:
    """多源合并去重：同名时先出现的组优先（调用方把 git 组放前面）。"""
    seen: dict[str, SkillRecord] = {}
    for g in groups:
        for rec in g:
            if rec.name not in seen:
                seen[rec.name] = rec
    return [seen[k] for k in sorted(seen)]


def index_all(source_dirs: list[str], wiki_conn=None) -> list[SkillRecord]:
    """技能索引入口：仅扫描 git 工作区 ``source_dirs``（按名排序返回）。

    2026-08-28 起 wiki 桥接已移除——技能唯一来源为 source_dirs 的 SKILL.md；
    ``wiki_conn`` 形参保留仅为兼容旧调用签名，不再参与索引。
    """
    groups = [collect_from_dir(d) for d in (source_dirs or [])]
    return merge_records(*groups)
