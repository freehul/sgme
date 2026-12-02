"""sgme/skills/config.py：技能管理模块配置解析（ST-36 v0.2.1 两步门——暂缓建库）。

约定：配置 dict 形如 ``{"skills": {...}}``（即 sgme.config.load_config() 顶层结构），
section 缺失或类型错误时返回全默认配置（enabled=True、source_dirs 空、budget 40）。

索引层为可重建派生物：BM25 内存索引 + 向量缓存文件（data/cache/skill_vectors.json），
无独立数据库（skills.db 两步门：及格线达标则永不建，见设计 §二）。
"""
from __future__ import annotations

from dataclasses import dataclass, field

# 合法取值
VALID_CACHE_POLICIES = ("lazy", "refresh")

# 缺省值
DEFAULT_ENABLED = True
DEFAULT_BUDGET = 40
DEFAULT_CACHE_POLICY = "lazy"
# 2.1（WP1，2026-11-25）：写侧冻结闸默认关（= 允许写）——默认值必须保持旧行为不变。
DEFAULT_WRITE_ENABLED = True
# 2.1：常驻热度名单默认空 = 旧行为（L0 常驻只按 budget 截断，不插队）
DEFAULT_HOT_NAMES: list[str] = []
# 2.1：提名指针保留期（天）——WP3 清理 expired 提名用；此处只承载配置
DEFAULT_NOMINATIONS_RETENTION_DAYS = 30

DEFAULT_SKILLS_CONFIG = {
    "enabled": DEFAULT_ENABLED,
    # 额外扫描的本地 git 工作区目录（SKILL.md 技能树）；空 = 仅 wiki_pages 单源
    "source_dirs": [],
    # L0 常驻列表预算（条数上限，M2 披露端点消费，此处仅承载配置）
    "budget": DEFAULT_BUDGET,
    # 向量缓存策略：lazy（内容 SHA 变化才重嵌）/ refresh（每次全量重嵌，测试用）
    "vector_cache_policy": DEFAULT_CACHE_POLICY,
    # ---- 2.1 新增（方案 V2.2 §5.4 / 整改意见 §七-B，WP1 2026-11-25）----
    # 写侧总闸：false = 冻结一切写（新增/覆盖/晋升/删除/改名），读侧零影响。
    # **默认 true（不冻结）**——新增键不得改变既有行为。
    # 消费点（T-478）：skills/store.write_frozen → write_skill / write_skill_file /
    # remove_skill / rename_skill（入口层同口径 409 ERR_SKILL_FROZEN）+
    # operations/skill_candidates 的 promote 分支（B4 既有闸）。
    "write_enabled": DEFAULT_WRITE_ENABLED,
    # L0 常驻热度名单（技能名）；空 = 旧行为（纯 budget 截断，名单不插队）
    "hot_names": list(DEFAULT_HOT_NAMES),
    # 提名指针（skill_nominations）保留天数；0/负值非法
    "nominations_retention_days": DEFAULT_NOMINATIONS_RETENTION_DAYS,
    # ---- T-462（2026-12-02）----
    # L3 物化落盘服务端强制白名单（绝对路径列表）；**空 = 拒绝一切物化（缺省 deny）**。
    # 调用方 allowed_roots 只能在此基础上收窄，不能放宽。
    "materialize_roots": [],
}


@dataclass
class SkillsConfig:
    """技能管理模块配置（ST-36 设计 §二/§三；2.1 扩写侧闸与常驻名单）。

    Attributes:
        enabled: 模块开关；False 时 init() 返回 None，核心零影响。
        source_dirs: 额外扫描的本地技能目录列表（git 真源工作区）。
        budget: L0 索引常驻条数预算。
        vector_cache_policy: 向量缓存刷新策略（lazy/refresh）。
        write_enabled: 写侧总闸；False = 冻结写（WP4 消费），默认 True 保持旧行为。
        hot_names: L0 常驻热度名单（技能名）；空 = 旧行为（WP4 消费）。
        materialize_roots: L3 物化落盘服务端白名单（T-462）；空 = 拒绝一切物化。
    """

    enabled: bool = DEFAULT_ENABLED
    source_dirs: list[str] = field(default_factory=list)
    budget: int = DEFAULT_BUDGET
    vector_cache_policy: str = DEFAULT_CACHE_POLICY
    write_enabled: bool = DEFAULT_WRITE_ENABLED
    hot_names: list[str] = field(default_factory=list)
    materialize_roots: list[str] = field(default_factory=list)


def parse_skills_config(cfg: dict | None) -> SkillsConfig:
    """从配置 dict 解析技能管理配置（缺失/类型错误兜底全默认，镜像 skills_hub.config 模式）。

    非法值一律抛 ``ValueError``（与既有 ``enabled`` 同款口径；由上层决定降级策略）：
    2.1 新增的 ``write_enabled`` / ``hot_names`` 沿用同一规则——写侧闸宁可报错，
    不可静默把「冻结」误读成「可写」。
    """
    section = (cfg or {}).get("skills")
    if not isinstance(section, dict):
        return SkillsConfig()

    enabled = section.get("enabled", DEFAULT_ENABLED)
    if not isinstance(enabled, bool):
        raise ValueError(f"skills.enabled 必须为 bool（当前: {enabled!r}）")

    source_dirs = section.get("source_dirs", [])
    if not isinstance(source_dirs, list) or not all(isinstance(d, str) for d in source_dirs):
        raise ValueError(f"skills.source_dirs 必须为字符串列表（当前: {source_dirs!r}）")

    budget = section.get("budget", DEFAULT_BUDGET)
    if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
        raise ValueError(f"skills.budget 必须为正整数（当前: {budget!r}）")

    policy = str(section.get("vector_cache_policy", DEFAULT_CACHE_POLICY)).lower()
    if policy not in VALID_CACHE_POLICIES:
        raise ValueError(
            f"未知 skills.vector_cache_policy: {policy!r}（可选: {', '.join(VALID_CACHE_POLICIES)}）"
        )

    write_enabled = section.get("write_enabled", DEFAULT_WRITE_ENABLED)
    if not isinstance(write_enabled, bool):
        raise ValueError(f"skills.write_enabled 必须为 bool（当前: {write_enabled!r}）")

    # hot_names：字符串**不**当单元素列表处理——`hot_names: pdf` 更可能是笔误，
    # 静默转 list 会把「配错」变成「配上了」。显式报错让人改对（与 source_dirs 同口径）。
    hot_names = section.get("hot_names", list(DEFAULT_HOT_NAMES))
    if not isinstance(hot_names, list) or not all(isinstance(n, str) for n in hot_names):
        raise ValueError(f"skills.hot_names 必须为字符串列表（当前: {hot_names!r}）")

    # T-462：物化白名单。字符串不当单元素列表处理（与 hot_names 同口径）；空列表合法
    # 且语义为 deny——配错宁可报错，不可把「拒绝」静默读成「任意写」。
    materialize_roots = section.get("materialize_roots", [])
    if not isinstance(materialize_roots, list) or not all(
        isinstance(r, str) and r.strip() for r in materialize_roots
    ):
        raise ValueError(
            f"skills.materialize_roots 必须为字符串列表（当前: {materialize_roots!r}）"
        )

    return SkillsConfig(
        enabled=enabled,
        source_dirs=list(source_dirs),
        budget=budget,
        vector_cache_policy=policy,
        write_enabled=write_enabled,
        hot_names=[n.strip() for n in hot_names if n.strip()],
        materialize_roots=[r.strip() for r in materialize_roots],
    )

