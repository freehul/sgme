"""SGME 配置加载：启动时读取 config/llm.yaml + registry/*.yaml。

输出统一字典供各模块使用。T-142 起程序资源（config/registry/templates/prompts）
内迁至 sgme/resources/（包内，随 wheel 分发）；只读资源经 RESOURCE_ROOT 取，
可写配置（sgme.yaml/.env/llm.yaml/providers.yaml）经 _config_overlay_dir() 取。
"""

from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any

import yaml
import logging

# T-257（ST-55）：复用 T-256 已落叶子 parse_trusted_proxies（纯函数，无环风险）
from sgme.net_guard import parse_trusted_proxies

logger = logging.getLogger("sgme.config")

# 配置读-写-重载互斥：D-8 热重载读盘与 persist_config 写盘可能并发（热重载定时器
# 与 PUT /v1/admin/config 同时发生），必须串行化，避免读到半截文件。
_CONFIG_IO_LOCK = threading.Lock()

# 项目根目录（本文件位于 sgme/config.py，根 = 父目录）
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# T-23 标准安装布局：SGME_HOME 重定向用户数据/配置（程序资源不跟随）
# 未设 → 项目根（零回归）；设置 → data/raw/logs/config 落到 $SGME_HOME
# 用法示例（Windows 惯例）：程序 %LOCALAPPDATA%\sgme，数据/配置 ~\.sgme
_env_home = os.environ.get("SGME_HOME", "").strip()
SGME_HOME = Path(_env_home).expanduser() if _env_home else None
# 用户根（相对路径基准）：未设 SGME_HOME = 项目根（零回归），设置后 = $SGME_HOME
USER_ROOT = SGME_HOME if SGME_HOME is not None else PROJECT_ROOT
_USER_ROOT = USER_ROOT

# ---------- T-142 修复 wheel 打包崩溃 ----------
# 原 config/registry/templates/prompts 位于项目根同级顶层目录，被 pyproject exclude
# 且未声明 package-data → wheel 不携带 → pip install . 后启动报
# FileNotFoundError: config/llm.yaml。现统一内迁至 sgme/resources/（包内），
# 随 wheel 分发；运行时只读资源从 RESOURCE_ROOT 取，
# 可写配置（sgme.yaml/.env/llm.yaml/providers.yaml）走 _config_overlay_dir() 覆盖目录。
PKG_DIR = Path(__file__).resolve().parent
RESOURCE_ROOT = PKG_DIR / "resources"


def _config_overlay_dir() -> Path:
    """可写配置覆盖目录（sgme.yaml/.env/llm.yaml/providers.yaml 运行时落盘位置）。

    解析优先级（与 T-23 标准安装布局一致）：
      1. SGME_HOME 设置 → $SGME_HOME/config（Docker/NAS/显式重定向，挂载卷可持久化）
      2. 源码开发态（项目根含 pyproject.toml/.git）→ 沿用项目根 config/（零回归，
         不污染包内只读资源）
      3. 只读安装（wheel/pip 安装到 site-packages）→ ~/.sgme/config（用户主目录，可写）
    """
    if SGME_HOME is not None:
        return SGME_HOME / "config"
    # 源码开发态判定：项目根存在 pyproject.toml 或 .git
    is_repo = (PROJECT_ROOT / "pyproject.toml").exists() or (PROJECT_ROOT / ".git").exists()
    if is_repo:
        return PROJECT_ROOT / "config"
    return Path.home() / ".sgme" / "config"


# 只读程序资源（随包分发，sgme/resources/ 内）
BUNDLE_LLM_CONFIG = RESOURCE_ROOT / "config" / "llm.yaml"
BUNDLE_PROVIDERS_CONFIG = RESOURCE_ROOT / "config" / "providers.yaml"
# 默认读取路径 = 包内默认；测试可 monkeypatch DEFAULT_* 重定向到临时文件
DEFAULT_LLM_CONFIG = BUNDLE_LLM_CONFIG
DEFAULT_PROVIDERS_CONFIG = BUNDLE_PROVIDERS_CONFIG
DEFAULT_DIMENSIONS_FILE = RESOURCE_ROOT / "registry" / "dimensions.yaml"
DEFAULT_ALIASES_FILE = RESOURCE_ROOT / "registry" / "aliases.yaml"
# 检索术语别名表（ST-19：查询端旧术语 → 标准术语归一化；与维度别名表语义不同）
DEFAULT_TERM_ALIASES_FILE = RESOURCE_ROOT / "registry" / "term_aliases.yaml"
# 关系类型注册表（T-14：wiki_links.rel_type 枚举权威来源，DB 不做 CHECK 约束）
DEFAULT_RELATIONS_FILE = RESOURCE_ROOT / "registry" / "relations.yaml"
# 可写用户配置（sgme.yaml/.env）跟随覆盖目录，不进包内只读资源
DEFAULT_SGME_CONFIG = _config_overlay_dir() / "sgme.yaml"
# 包内默认 sgme.yaml 模板（随 wheel 分发；覆盖目录缺失时回退，保证零回归 + 首次启动可用）
BUNDLE_SGME_CONFIG = RESOURCE_ROOT / "config" / "sgme.yaml"
# 密钥文件（gitignore；Gateway 自持，不依赖外部应用/服务环境注入）
SECRETS_FILE = _config_overlay_dir() / ".env"


def load_env_file() -> None:
    """启动时加载 config/.env 到进程环境（setdefault——已有环境变量优先）。

    密钥单一来源：SGME 自持密钥文件，服务环境注入（nssm）仅作可选叠加。
    2026-08-07 事故教训：nssm AppEnvironmentExtra 覆盖式 set 曾冲掉
    DEEPSEEK_API_KEY → 提炼链 401 静默降级本地模型。
    """
    if not SECRETS_FILE.exists():
        return
    for line in SECRETS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


load_env_file()

# L2 默认配置（sgme.yaml 缺失时兜底，保证测试可在无 sgme.yaml 环境运行）
# v0.7 扩展模块默认配置（sgme.yaml 缺失时兜底）
DEFAULT_WIKI_CONFIG = {
    "enabled": True,
    # T-461：本地文件导入根目录白名单（绝对路径列表）。
    # 空列表 = 拒绝任意路径的文件导入；仅 URL/文本来源不受影响。
    "ingest_roots": [],
}

# 凭据模块默认兜底（EP-11 T-272）：**默认关**——安全模块 opt-in，升级不惊扰
# 存量部署；启用后创建 data/credentials.db 并挂载 /v1/credentials（config/sgme.yaml 开关）
DEFAULT_CREDENTIALS_CONFIG = {
    "enabled": False,
    # D-37 v1.2（2026-11-08）：文件/二进制「重要数据」单条上限（解码后字节数）
    "max_file_bytes": 2 * 1024 * 1024,
}

DEFAULT_SKILLS_HUB_CONFIG = {
    "enabled": False,
    "path": "",
    "mode": "map",
    "sync_policy": "manual",
    # 0.8 ST-11：remote 段默认值（copy 模式同步；缺失时按此兜底）
    "remote": {
        "source": "",
        "cache": "",
        "branch": "main",
        "conflict_policy": "local_wins",
        "timeout_s": 60,
        "backup_refs": True,
    },
}

# ST-34：自动更新检测配置段默认值（sgme.yaml 缺失时兜底）
DEFAULT_UPDATE_CHECK_CONFIG = {
    "enabled": True,
    "interval_hours": 24,
    "source": "github",  # github 优先；可换 gitee
}

# D-8（2026-12-02）：配置热重载（磁盘 → 内存）。
# 既有「部分段热生效」= PUT /v1/admin/config 就地改内存 + 落盘；本段补反向：
# 运营直接改 sgme.yaml / llm.yaml / providers.yaml（NAS 挂载卷、SSH）后，
# 定时器按文件指纹检测并就地重载，无需重启。interval_s=0 无效（必须 >0）；
# enabled=false 时线程仍守候但跳过检测（配置可运行时切换，与其它 scheduler 同口径）。
DEFAULT_HOT_RELOAD_CONFIG = {
    "enabled": True,
    "interval_s": 10,
}



# ---------- env 覆盖字段（ST-20，2026-08-11：GitHub 发布前脱敏） ----------
# 键 = 配置点分路径，值 = 环境变量名。
# 语义：读取时 env 值优先于 yaml（部署时注入真实 NAS 地址，仓库内只留占位符）；
#       落盘（persist_config）恢复文件现值——env 注入值仅存于进程内存，防泄漏进 git；
#       更新接口（apply_section）在 env 设置期间忽略该字段（env 优先）。
ENV_OVERRIDES: dict[str, str] = {
    "skills_hub.remote.source": "SGME_SKILLS_HUB_REMOTE",
    "backup.remote_dir": "SGME_BACKUP_REMOTE",
}


def _get_dotted(data: dict, dotted: str) -> Any:
    """按点分路径读取嵌套 dict 值（路径断裂返回 None）。"""
    node: Any = data
    for p in dotted.split("."):
        if not isinstance(node, dict) or p not in node:
            return None
        node = node[p]
    return node


def _set_dotted(data: dict, dotted: str, value: Any) -> None:
    """按点分路径写入嵌套 dict（中间节点缺失时补 dict）。"""
    parts = dotted.split(".")
    node = data
    for p in parts[:-1]:
        nxt = node.get(p)
        if not isinstance(nxt, dict):
            nxt = {}
            node[p] = nxt
        node = nxt
    node[parts[-1]] = value


def env_override_value(dotted: str) -> str | None:
    """读取 env 覆盖字段的环境变量值（未设置/空串 → None，回落 yaml/默认）。"""
    name = ENV_OVERRIDES.get(dotted)
    if not name:
        return None
    return get_env(name)


def _merge_skills_hub_config(user_cfg: dict | None) -> dict:
    """合并 skills_hub 段默认值与用户配置（remote 子段深层合并，0.8 ST-11）。"""
    base = {
        "enabled": DEFAULT_SKILLS_HUB_CONFIG["enabled"],
        "path": DEFAULT_SKILLS_HUB_CONFIG["path"],
        "mode": DEFAULT_SKILLS_HUB_CONFIG["mode"],
        "sync_policy": DEFAULT_SKILLS_HUB_CONFIG["sync_policy"],
        "remote": dict(DEFAULT_SKILLS_HUB_CONFIG["remote"]),
    }
    if not isinstance(user_cfg, dict):
        return _apply_skills_hub_env_overrides(base)
    for key in ("enabled", "path", "mode", "sync_policy"):
        if key in user_cfg:
            base[key] = user_cfg[key]
    if isinstance(user_cfg.get("remote"), dict):
        # 旧配置无 remote 子段/缺字段 → 新字段按默认值兜底（§7 兼容性）
        base["remote"].update(
            {k: v for k, v in user_cfg["remote"].items() if v is not None}
        )
    return _apply_skills_hub_env_overrides(base)


def _apply_skills_hub_env_overrides(cfg: dict) -> dict:
    """ST-20：env 覆盖 skills_hub 段字段（当前仅 remote.source；env 值优先于 yaml）。"""
    env_source = env_override_value("skills_hub.remote.source")
    if env_source:
        cfg["remote"]["source"] = env_source
    return cfg

# ST-36 M1：skills 管理模块段解析（缺失兜底全默认；取值非法降级告警不阻断启动）
def _parse_skills_section(user_cfg) -> dict:
    """解析 skills 段（委托 parse_skills_config，转回 dict 并透传写侧扩展键）。

    2.1（WP1，2026-11-25）新增三键，默认值一律等于旧行为：
    - ``write_enabled``：写侧总闸（WP4 消费），默认 True = 不冻结；
    - ``hot_names``：L0 常驻热度名单（WP4 消费），默认 [] = 纯 budget 截断；
    - ``nominations_retention_days``：提名指针保留期（WP3 消费），默认 30 天。
      该键是纯计数，不进 ``SkillsConfig``（dataclass 只管模块开关与索引行为）；
      非法值降级为默认 + 告警——与 skills 段既有「不阻断启动」口径一致。
    """
    import logging

    from sgme.skills.config import (
        DEFAULT_NOMINATIONS_RETENTION_DAYS,
        DEFAULT_SKILLS_CONFIG,
        parse_skills_config,
    )

    try:
        sc = parse_skills_config({"skills": user_cfg} if isinstance(user_cfg, dict) else {})
        # 提名保留期：正整数才接受，其余（含 bool / 0 / 负数 / 字符串）降级默认值
        raw_days = user_cfg.get("nominations_retention_days") if isinstance(user_cfg, dict) else None
        if isinstance(raw_days, bool) or not isinstance(raw_days, int) or raw_days <= 0:
            if raw_days is not None:
                logging.getLogger("sgme.config").warning(
                    "skills.nominations_retention_days 必须为正整数，已兜底默认 %s（当前: %r）",
                    DEFAULT_NOMINATIONS_RETENTION_DAYS, raw_days,
                )
            retention_days = DEFAULT_NOMINATIONS_RETENTION_DAYS
        else:
            retention_days = raw_days
        parsed = {
            "enabled": sc.enabled,
            "source_dirs": list(sc.source_dirs),
            "budget": sc.budget,
            "vector_cache_policy": sc.vector_cache_policy,
            "write_enabled": sc.write_enabled,
            "hot_names": list(sc.hot_names),
            "nominations_retention_days": retention_days,
            # T-462：L3 物化落盘服务端强制白名单（空 = deny）
            "materialize_roots": list(sc.materialize_roots),
        }
        if isinstance(user_cfg, dict):
            for k, v in user_cfg.items():
                parsed.setdefault(k, v)
        return parsed
    except ValueError as e:
        logging.getLogger("sgme.config").warning("skills 配置非法，已兜底默认: %s", e)
        return dict(DEFAULT_SKILLS_CONFIG)


DEFAULT_LOGGING_CONFIG = {
    "level": "INFO",
    "format": "console",
    "output": None,
}

DEFAULT_SCENE_AGGREGATE_CONFIG = {
    # D-53 / A1（2026-11-05）：场景层冻结；该键为 refine.finalize_refinement 的总闸。
    "enabled": True,
    "max_scenes": 200,
    "warn_thresholds": {"yellow": 150, "orange": 180, "red": 200},
}

#: L3 裁决层默认配置（2.0 D-28/D-29 · T-320）
#: 规则前置：明显重复 / 明显改口由规则消化，灰区才付 LLM 成本。
#: enabled 默认 **False**——不配置时行为与 1.x 完全一致（灰度上线，避免默认改变现网裁决路径）。
DEFAULT_L3_CONFIG = {
    # update 动作是否采用模型给出的并集正文（merged_content，2026-11-30）。
    # 默认 **True**：不写并集就会丢旧记忆的独有细节（端口 / 班级 / 时间 / 条件），
    # 属数据丢失；探针 8/8 次 update 都给了并集却被代码丢弃（云端同样中招）。
    # False = 完全回到旧行为（新行只写新记忆自己的正文），仅供回滚/对照。
    "update_use_merged_content": True,
    "rules": {
        "enabled": False,
        "overlap_gray": 0.30,    # 相似度高于此值即灰区（交 LLM）
        "overlap_same": 0.85,
        # D-29 语义 top-5 阈值探测（2026-11-05）：向量预筛带 score 时，把明显无关/明显重复切出灰区；
        # shadow=true 只记日志不改判（先标定线上分布再启用，避免漏判）。
        "semantic_gate": {
            "enabled": False,
            "shadow": False,
            "low": 0.55,
            "high": 0.95,
        },
        # D-78 × D-29 合并辅助判据（2026-12-02）：LLM 判 merge 时，用惊讶度
        # 复核——惊讶度越低（与同类型已有记忆越相似）越适合合并；高惊讶
        # （新内容）拒绝合并、降级 store（宁留重复，不误合并）。
        # 默认 **False**：阈值 0.35 尚未按生产分布标定，先接线后灰度（与
        # semantic_gate 同款红线）；forget_request 的拒绝不受本开关影响（硬规则）。
        "surprise_merge_gate": {
            "enabled": False,
            "max_surprise": 0.35,
        },
    },
}


def _merge_l3_config(user_cfg: dict | None) -> dict:
    """合并 l3 段默认值与用户配置。

    只认 `rules` / `update_use_merged_content` 下的已知键，其余忽略
    （与其它段同一口径：未知键不落到运行期）。

    注：本地档写前置（``refine.local_model.l3.write_preconditions``，含
    ``local_threshold`` / ``dimension_escape_similarity`` / ``merge_per_candidate``）
    **不属于本段**（本段只承载 ``l3.rules`` 与云/本地共用的
    ``l3.update_use_merged_content``），其合并校验在 ``_merge_refine_config``——
    写到 ``l3:`` 段会被运行期读取方 ``_local_l3_settings`` 完全忽略（B121 系列
    静默丢弃缺陷的同类陷阱）。
    """
    base = copy.deepcopy(DEFAULT_L3_CONFIG)
    if not isinstance(user_cfg, dict):
        return base
    # update 是否采用并集正文（2026-11-30）：只认布尔。字符串/数字一律保持默认
    # True——默认是「不丢数据」，非法配置不能把它猜成 False 而重新开始丢内容。
    umc = user_cfg.get("update_use_merged_content")
    if isinstance(umc, bool):
        base["update_use_merged_content"] = umc
    rules = user_cfg.get("rules")
    if isinstance(rules, dict):
        if isinstance(rules.get("enabled"), bool):
            base["rules"]["enabled"] = rules["enabled"]
        for key in ("overlap_gray", "overlap_same"):
            val = rules.get(key)
            if isinstance(val, (int, float)) and 0 <= float(val) <= 1:
                base["rules"][key] = float(val)

        sg = rules.get("semantic_gate")
        if isinstance(sg, dict):
            tgt = base["rules"]["semantic_gate"]
            if isinstance(sg.get("enabled"), bool):
                tgt["enabled"] = sg["enabled"]
            if isinstance(sg.get("shadow"), bool):
                tgt["shadow"] = sg["shadow"]
            for key in ("low", "high"):
                val = sg.get(key)
                if isinstance(val, (int, float)) and 0 <= float(val) <= 1:
                    tgt[key] = float(val)
            if tgt["low"] >= tgt["high"]:
                tgt["low"], tgt["high"] = 0.55, 0.95

        smg = rules.get("surprise_merge_gate")
        if isinstance(smg, dict):
            tgt = base["rules"]["surprise_merge_gate"]
            if isinstance(smg.get("enabled"), bool):
                tgt["enabled"] = smg["enabled"]
            val = smg.get("max_surprise")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and 0 <= float(val) <= 1:
                tgt["max_surprise"] = float(val)
    return base


# 场景主动治理（T-97 治本）：后台自动合并 + 归档相似场景
DEFAULT_SCENE_GC_CONFIG = {
    "enabled": True,            # 总开关
    "merge_threshold": 0.70,    # 相似度入选阈值（>= 才合并）；B117 由 0.80 下调，收掉 AIRDT/SGME/hermes 等弱相似度重复场景（下限 min_threshold=0.70）
    "min_threshold": 0.70,      # 兜底下限（候选不足时可降至此重算，当前未启用降级）
    "trigger_at": None,         # 仅当 active >= 此值才执行；None = 回退 scene_aggregate.warn_thresholds.orange
    "max_merges": 20,           # 单次合并上限（防一次 LLM 消耗过大）
}


def _merge_scene_gc_config(user_cfg: dict | None) -> dict:
    """合并 scene_gc 段默认值与用户配置（T-97 场景主动治理）。

    类型校验规则：
    - enabled：必须 bool，否则回退默认
    - merge_threshold / min_threshold：数值，否则回退默认
    - trigger_at：int 或 None（None = 运行时回退 scene_aggregate 橙色阈值），否则回退默认
    - max_merges：正整数，否则回退默认
    """
    base = dict(DEFAULT_SCENE_GC_CONFIG)
    if not isinstance(user_cfg, dict):
        return base
    if isinstance(user_cfg.get("enabled"), bool):
        base["enabled"] = user_cfg["enabled"]
    if isinstance(user_cfg.get("merge_threshold"), (int, float)):
        base["merge_threshold"] = float(user_cfg["merge_threshold"])
    if isinstance(user_cfg.get("min_threshold"), (int, float)):
        base["min_threshold"] = float(user_cfg["min_threshold"])
    if user_cfg.get("trigger_at") is None or isinstance(user_cfg.get("trigger_at"), int):
        base["trigger_at"] = user_cfg.get("trigger_at")
    if isinstance(user_cfg.get("max_merges"), int) and user_cfg["max_merges"] > 0:
        base["max_merges"] = user_cfg["max_merges"]
    return base

# search 段默认兜底（向量检索 + RRF）
DEFAULT_SEARCH_CONFIG = {
    "vector": {
        "enabled": True,
        "model": "text-embedding-nomic-embed-text-v1.5",
    },
    "rrf": {"k": 60},
    # ST-38 T-134：图召回 v1（memory_edges 1-hop 邻居增量候选，独立权重键）
    "graph": {
        "enabled": True,   # 图路开关（A/B 双臂对照用；关闭时行为与 T-133 前逐字节等价）
        "weight": 1.0,     # graph 路 RRF 贡献权重（独立配置键；1.0=与 bm25 rank0 同权，
                           # A/B 实测最优：<1 排不进 top-10 无效果，>1.5 挤掉直接命中致 precision 劣化）
        "top_n": 20,       # graph 候选上限（防邻居洪泛；final limit 仍由调用方截断）
        "fill_only": True, # T-134 A/B 定夺（生产默认）：True=图候选 rank 从 len(bm25) 起算
                           # （fill-only 语义，只在直接命中稀疏时填空位、密集时零干预）——
                           # A/B 实测唯一同时满足「全量 recall@5 不劣化 + scene 类提升」的形态；
                           # False=与直接命中同台竞争（scene 增益更大但单跳 recall 劣化，弃用）
        # T-137 图召回 v2（纳入语义边）：关系级过滤/加权（edge_dao.neighbors 透传）
        # W07（2026-11-08）：belongs_to / causes 均参与联想召回；此处只排 contradicts
        # ——否定边（矛盾）是负信号，纳入会污染结果；其余五类关系（含 2.0 新增的
        # source='l2_extract' 归属边与因果边）全部纳入。
        "exclude_relations": ["contradicts"],  # 否定边不参与联想召回（矛盾是负信号，召回污染结果）
        # 关系级权重按**关系**统一缩放（neighbors() 不看 source）：
        # - 共现 belongs_to：weight=场景数 1-N，压到 0.3 防淹没有界置信的语义边；
        # - l2_extract belongs_to：weight=1.0（W01 §3 契约），此处同样 ×0.3 → 0.3，
        #   属 fill-only 路（graph.fill_only=True）的弱填充候选，不会挤占直接命中；
        # - causes 因果边：保持 1.0（语义因果强关联，本批重点要召回的边）。
        "relation_weights": {"belongs_to": 0.3},  # 共现边尺度压缩：LLM 置信 0-1 vs 场景数 1-N
                            # （语义边 similar/causes 保持 1.0；supersedes/evolves_from 1.0）
    },
    # ST-39 T-138：有效期间过滤（memories.valid_to 过期不召回；NULL=永久有效，
    # 存量记忆全 NULL → 过滤零影响，T-129 基线天然无回归）
    "valid_period": {
        "enabled": True,
    },
    # 三平面分流·检索侧过滤（v0.3 S3，2026-11-14）：`/v1/search` 只返回
    # route IS NULL OR route='memory' 的记忆——技能/知识候选不该污染记忆检索。
    #
    # ⚠️ **灰度默认关，且不能急着开**：生产存量里 route=skill_candidate 有 7,220 条，
    # 它们的知识还没迁进 skills/wiki（S7 存量治理才做）。先开过滤 = 这批内容在检索里
    # 暂时失联（问「LM Studio 怎么配」会查不到）。正确顺序是 S7 迁完再开。
    # 注入侧不受此开关影响——画像注入早在 D-67 就按 routes=('memory',) 过滤了。
    "routing": {
        "enabled": False,
    },
    # 2.1（方案 V2.2 §7.3 C-4，WP1 2026-11-25）：默认三源并检。
    # 顺序 = 拼装顺序（memory 先、wiki 次、skills 末），预算共享由 WP5a 实现。
    # 默认值即三源全开（= 2.1 目标行为）；需要回退单源时显式配 ["memory"]。
    "default_sources": ["memory", "wiki", "skills"],
}

# ---------- D-16 / D-19（2026-12-02）：L0 捕获过滤 ----------
# raw 段：捕获侧纯规则过滤（think 块 / 心跳 / 空消息 / 报错回灌）。
DEFAULT_RAW_CONFIG = {
    # think 块默认丢弃（D-16）；自用调试置 true 保留原样进 L0。
    "keep_think": False,
}


def _merge_raw_config(user_cfg: dict | None) -> dict:
    """合并 raw 段默认值与用户配置（只认布尔值，防字符串 "false" 被当 truthy）。"""
    base = dict(DEFAULT_RAW_CONFIG)
    if isinstance(user_cfg, dict):
        keep = user_cfg.get("keep_think")
        if isinstance(keep, bool):
            base["keep_think"] = keep
    return base


# ---------- 2.1 新增配置段（方案 V2.2 §6.0 / §7.1，WP1 2026-11-25） ----------
# prune 段：L1 剪枝的两处新行为（§6.0「新方案必须改两处」）。
# 默认值 = 现行实现口径（tool 保留 300 字符、逐条记账开启），保证不配也零回归。
DEFAULT_PRUNE_CONFIG = {
    # tool 消息保留的调用参数/输出头部字符数（只丢输出正文，不再连调用参数一起丢）
    "tool_keep_chars": 300,
    # 是否逐条写 l1_truncated 台账（D-47「不许静默省略」）；False = 退回只计数
    "record_truncation": True,
}

# memory 段：注入分层三档的预算/窗口（§7.1 注入 I1-I3；WP5a 消费）。
# 刻意放在 memory.inject 而不是复用顶层 inject 段：顶层 inject 装的是 D-70 记忆回指
# 与 D-52 锚点块（呈现细节），此处是**注入分层预算**（读路径骨架），语义不同不混段。
DEFAULT_MEMORY_CONFIG = {
    "inject": {
        # I1 常驻预算（token）：画像/铁律等「每轮都在」的内容上限
        "i1_budget_tokens": 300,
        # I2 focus 窗口（天）：近期关注类记忆的候选窗口
        "i2_focus_days": 30,
        # I2 status 窗口（天）：状态类记忆时效更短（状态会过期）
        "i2_status_days": 7,
    },
}


def _merge_prune_config(user_cfg: dict | None) -> dict:
    """合并 prune 段默认值与用户配置（只认已知键，未知键不落到运行期）。"""
    base = dict(DEFAULT_PRUNE_CONFIG)
    if not isinstance(user_cfg, dict):
        return base
    keep = user_cfg.get("tool_keep_chars")
    if isinstance(keep, int) and not isinstance(keep, bool) and keep >= 0:
        base["tool_keep_chars"] = keep
    rec = user_cfg.get("record_truncation")
    if isinstance(rec, bool):
        base["record_truncation"] = rec
    return base


def _merge_memory_config(user_cfg: dict | None) -> dict:
    """合并 memory 段默认值与用户配置（当前只有 inject 子段，逐键校验）。"""
    base = {"inject": dict(DEFAULT_MEMORY_CONFIG["inject"])}
    if not isinstance(user_cfg, dict):
        return base
    inject = user_cfg.get("inject")
    if isinstance(inject, dict):
        for key in ("i1_budget_tokens", "i2_focus_days", "i2_status_days"):
            val = inject.get(key)
            if isinstance(val, bool):
                continue
            if isinstance(val, int) and val > 0:
                base["inject"][key] = val
    return base


# 数据目录（T-23：未设 SGME_HOME = 项目根，零回归；设置后跟随 $SGME_HOME）
DATA_DIR = _USER_ROOT / "data"
# D-74 测量快照（T-494）：运行时数据，落 data/ 下——`/data/` 已整体 gitignore，不入库。
# 2026-12-07 前它写在 roles/<id>.json 的 extensions.sgme_metrics 里，导致每跑一次基线
# 就产生一次 git 改动、并把 provider/模型名带进公开仓。
ROLE_METRICS_DIR = DATA_DIR / "role_metrics"

RAW_DIR = _USER_ROOT / "raw"
# 日志目录（T-23：跟随 SGME_HOME，程序与运行数据分离）
LOG_DIR = _USER_ROOT / "logs"
# 角色层目录（T-35：角色卡 = 项目内文件随 git 管理；persona = 运行数据）
ROLES_DIR = _USER_ROOT / "roles"
PERSONA_DIR = DATA_DIR / "personas"
# 角色演化层目录（设计 4.2 演化层：共同经历/心情/性格三观变化，运行数据不入 git）
ROLE_EVOLUTION_DIR = DATA_DIR / "role_evolution"

# care 段默认兜底（T-35：角色层 + 关怀信号，ST-25）
DEFAULT_CARE_CONFIG = {
    "enabled": True,
    "persona_max_chars": 2000,   # persona 物化上限（TencentDB 方法论）
    # T-210（2026-12-02）：care 扫描独立调度（Dream 停摆/禁用时的兜底自动触发点）。
    # schedule = 本地时区 HH:MM，默认与 Dream 03:00 对齐；Dream 内调用保留，
    # 两者共用「同一本地自然日只扫一次」水位守卫（care_scan_state），不会重复扫描。
    "schedule": "03:00",
    # T-210：heartbeat care 产出水位阈值（小时）——超期未扫描 → anomaly_warn
    # （source=care_scan_stalled）；日更扫描允许 1 小时抖动。
    "scan_stale_hours": 25,
    # 2026-11-04（B283）：角色基线层注入——只喂「性格六槽位」（设计 4.2：
    # 呈现层，注入只用六槽位），预算内截断，空则不出块。
    "profile_inject": {"enabled": True, "max_chars": 800},
    # 2026-12-02（Q1 / 待立号-2）：角色流水注入——装配「近期经历」优先读
    # memories 中 scope=agent + owner_role_id 的最近 N 条；无流水才回退手写
    # 演化层 timeline。开关与 evolution_inject 解耦（可单独关旧载体）。
    "role_stream_inject": {"enabled": True, "items": 8},
    # ---------- 2026-12-02（Q5 / D-81～D-84）：角色真实化四项提案 ----------
    # 开关语义（四处统一）：`enabled` 是总闸；`dry_run` 仅在 enabled=true 时有效
    # （只把观测值放进装配返回体，不拼 system_prompt）。首版**出厂全关**——
    # 任何卡不得把 enabled 默认改成 true，否则等于替用户打开未验收的行为。
    # `roles`（T-493）：角色白名单，空列表 = 全部角色（向后兼容）；
    # 指定后只对名单内角色生效。**配置写错时 fail-closed**（该开关不生效），
    # 绝不能退化成「全部角色」——空列表本身语义就是「不限制」。
    #
    # D-81 关系位置注入：角色级「关系积累量」→ 四档 → 一段第三人称背景。
    # 只用 role_life_events / 角色流水 / 演化层；无 session↔role 绑定（结构事实）。
    "relation_state": {"enabled": False, "dry_run": True, "max_chars": 200, "roles": []},
    # D-82 生成前规则块：既有 4 条禁令前移，紧跟主文、六槽位之前（≤600 字）。
    "reply_contract": {"enabled": False, "max_chars": 600, "roles": []},
    # D-84 补充规则 3 条：独立开关，位置紧随【回复规则】（≤300 字）。
    "reply_rules_extra": {"enabled": False, "max_chars": 300, "roles": []},
    # D-83 用户反应分类：只分类不接闸、不产注入（首版范围，条件 C）。
    "reaction_classify": {"enabled": False, "roles": []},
}

# care 段的子字典键：深合并 + 类型兜底（T-374）。
# 浅合并会把 `relation_state: {enabled: true}` 里的 dry_run/max_chars 整段吃掉，
# 表现为「只改一个开关，别的默认值静默消失」——故在这里列全。
_CARE_SUBDICT_KEYS = frozenset({
    "profile_inject",
    "role_stream_inject",
    "relation_state",
    "reply_contract",
    "reply_rules_extra",
    "reaction_classify",
})
_CARE_BOOL_SUBKEYS = frozenset({"enabled", "dry_run"})
_CARE_INT_SUBKEYS = frozenset({"max_chars", "items"})
_CARE_LIST_SUBKEYS = frozenset({"roles"})

# 非法配置哨兵：与任何合法值（含空列表）都可区分，深合并后据此置 roles_invalid
_INVALID = object()

# ---------- 2026-11-02 任务 B：角色离线生活（注入侧频率闸） ----------
# 角色「自己过日子」的产物注入多少：每天最多 daily_max 条、每次装配最多 1 条（硬编码）、
# 只给 lookback_days 内的新鲜事。秘密（is_secret）**永远不进注入**，不给配置开关——
# 那是硬边界，不是可调参数。
# ---------- D-74 真实感测量（T-495/T-496）：测量用的参照模型 ----------
# 为什么单独配置而不复用提炼链：基线测的是**角色卡**的稳定性，参照模型必须固定；
# 借用 ``chain_name="refinement"`` 会随提炼链漂移（2026-12-07 实测：生产提炼已切本地
# local-extract/sgme-card-q8b，而 refinement 云端链仍是 agnes→zhipu→siliconflow，
# 结果测出来的基线代表的是云端模型，与生产不是一套）。
# 默认指向本地档：零成本、无限流。
#
# T-496（2026-12-08 横评实测，样本量 10 题 × 4 卡 × 单轮）：
#   1. 原默认 q8b 档在**四张卡上均出现崩坏样本**（自我复述、以「Assistant:」「AI:」续写、
#      把 system prompt 指令念进回复），未通过角色扮演可用性门槛，不能作参照模型；
#   2. 预算 512 时思考型模型会返回空串导致落卡失败（实测第 6 题），故取 1024；
#   3. 换参照模型后新旧基线不可比：``run.meta.provider_models`` 记录实际模型，
#      与旧基线不一致时由 T-492 标 ``baseline_meta_mismatch``（不覆盖旧基线）。
# 改这个值等于改测量口径（数据契约）：旧快照会被归档到 ``<id>.baselines.jsonl``，
# 但数值不可跨口径比较。设为空串则回退旧行为（refinement 链）。
DEFAULT_ROLE_METRICS_CONFIG = {
    "measure_model": {
        "provider": "local-extract",
        "model": "sgme-card-q6",
        "max_tokens": 1024,
    },
}


DEFAULT_INJECT_CONFIG = {
    # D-70 记忆回指：画像块末尾带 1-2 条「上次提到的事」。
    # **默认 off**——用户 2026-10-30 拍板「首月关闭」，先观察画像块长度与注入预算，
    # 之后再决定是否打开。
    "last_mentions": {
        "enabled": False,
        "limit": 2,        # 最多 2 条（D-70 第 4 条）
        "days": 7,         # 候选窗口：最近 7 天 updated_at
        "char_budget": 70, # 预算 60-100 token/轮 ≈ 40-70 汉字，超预算截断到 1 条
    },
    # D-52 档 2/3：长期锚点块（inject_tier='anchor' 的记忆不进主块，只进锚点块）。
    # 预算口径 = 注入总预算 × budget_ratio（设计 15%），条数上限 max_items 兜底。
    "anchor": {
        "enabled": True,
        "max_items": 5,
        "budget_ratio": 0.15,
    },
}


def _merge_inject_config(user_cfg: dict | None) -> dict:
    """合并 inject 段默认值与用户配置（只认已知键，未知键不落到运行期）。"""
    base = {k: (dict(v) if isinstance(v, dict) else v)
            for k, v in DEFAULT_INJECT_CONFIG.items()}
    if not isinstance(user_cfg, dict):
        return base
    lm = user_cfg.get("last_mentions")
    if isinstance(lm, dict):
        for k, v in lm.items():
            if k not in base["last_mentions"] or v is None:
                continue
            if k == "enabled":
                base["last_mentions"][k] = bool(v)
            else:
                try:
                    iv = int(v)
                except (TypeError, ValueError):
                    continue
                if iv > 0:
                    base["last_mentions"][k] = iv
    an = user_cfg.get("anchor")
    if isinstance(an, dict):
        for k, v in an.items():
            if k not in base["anchor"] or v is None:
                continue
            if k == "enabled":
                base["anchor"][k] = bool(v)
            elif k == "max_items":
                try:
                    iv = int(v)
                except (TypeError, ValueError):
                    continue
                if iv > 0:
                    base["anchor"][k] = iv
            elif k == "budget_ratio":
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                if 0.0 < fv <= 1.0:
                    base["anchor"][k] = fv
    return base


DEFAULT_ROLE_LIFE_CONFIG = {
    "enabled": True,
    "daily_max": 2,
    "lookback_days": 7,
    # 2026-11-03 冲突处置 C-1：生活块拼在 system_prompt 尾部，每轮变会破坏前缀缓存
    # （与 D-69「人格层=稳定前缀」冲突）。默认按自然日固定同一条，次日才换。
    "daily_stable": True,
}

# 备份段默认兜底（0.8 方案 B 每日自动备份；旧版 schedule cron 格式已升级为 HH:MM）
DEFAULT_BACKUP_CONFIG = {
    "enabled": True,
    "schedule": "04:00",       # 每日 HH:MM（本地时区），避开 Dream 03:00
    "level": "incremental",    # incremental / full / monthly
    "dir": "data/backups",     # 本地快照目录（既有契约字段，operations/backup 读取）
    "keep_full": 7,            # full 快照轮转保留份数
    # D-44 ③（2026-11-04）：增量快照按天保留（本机备份最长 30 天的前提）
    "keep_incremental_days": 30,
    "remote_dir": "",          # 异地目录（本机另一盘/NAS 挂载），空 = 跳过
    "raw_cold_days": 90,       # 原始层冷归档阈值（保留）
}


def resolve_backup_dir(cfg: dict | None) -> Path:
    """解析 backup 目录：相对路径基于 USER_ROOT，绝对路径原样返回（T-228）。

    手动备份（operations/backup）与定时备份（engine/backup_scheduler）共用本函数，
    保证同一配置两种触发方式落点一致——相对路径不再按进程工作目录解析
    （Docker WORKDIR=/app 时快照曾落容器层 /app/data/backups 而非 /data 卷，
    容器重建即丢）。dir 缺失/空串/类型非法 → DEFAULT_BACKUP_CONFIG["dir"]。
    """
    backup_cfg = (cfg or {}).get("backup") or {}
    if not isinstance(backup_cfg, dict):
        backup_cfg = {}
    dir_str = backup_cfg.get("dir")
    if not isinstance(dir_str, str) or not dir_str.strip():
        dir_str = DEFAULT_BACKUP_CONFIG["dir"]
    p = Path(dir_str)
    if not p.is_absolute():
        p = USER_ROOT / p
    return p


# L1 分块默认兜底（甜点区实测：qwythos-9b-v2-i1 输入 6-8K 字符最佳，2026-08-04）
# chunk_size：单块字符上限。回合感知（chunk_messages_by_turn）：按回合累加到 0.9× 后
#   下一回合装不下才落块，故实块 ∈ [0.9×chunk_size, chunk_size]；单回合超上界独立成块，
#   超 1.5× 才按消息边界拆（带 1 条消息重叠）。B162（2026-09-10）：8000 → 6000，
#   与 refine.py 代码内默认、包内资源默认 sgme.yaml 三方对齐。
# overlap：相邻块重叠字符——⚠️ 仅字符串路径 chunk_conversation 生效，
#   回合路径 chunk_messages_by_turn 不读此值（B162 记录的死配置，待清理）。
# context_fit（T-447①，2026-12-02）：按链首 provider 的 context_window 自动压块长。
#   背景：v026 空模板实测 ≈10.4k token（15.6k 字符 / 1.5），16K ctx 下 8K 字符块
#   + 2.5K 输出即超 16384，Strata 直接 panic（不是报错返回）。
#   口径：块长只降不升；chars_per_token=1.5 是**提示词侧实测口径**
#   （v026 空模板 15,587 字符 → 实测 prompt_tokens ≈10,404），对会话正文偏保守；
#   safety_tokens 留 tokenizer/模板漂移余量；min_chunk_size 不低于本地档训练/评测
#   口径 3000（再小会改变块语义与产出质量）。
DEFAULT_L2_EXTRACTION_CONFIG = {
    "chunk_size": 6000,
    "overlap": 1500,
    "context_fit": {
        "enabled": True,
        "min_chunk_size": 3000,
        "safety_tokens": 1024,
        "chars_per_token": 1.5,
    },
}

# L1.5 候选池向量预筛默认兜底（2026-08-12 T-25 成本治理）
# enabled：总开关（默认关=回退全量召回现状；生产 sgme.yaml 显式开启）
# vector_top_k：向量语义候选数；dimension_top_n：维度 OR 候选截断数（priority 降序）
# 预筛开启时单记忆候选 ≤ vector_top_k + dimension_top_n，embed 不可达自动回退全量（宁贵勿漏）
# fallback：embed 不可达时的降级策略（2026-08-16 T-4x 成本治理，搬家 401 实锤）：
#   - full_recall（默认，保持历史行为）：回退维度 OR 全量召回——单次 l1_conflict 可达
#     80 万+ tokens（08-11/12 单日 9800 万 tokens 的元凶），宁贵勿漏
#   - skip_conflict：跳过冲突检测直接 store（不调 LLM，零额外 token）——embed 不可达时
#     说明向量链路本身异常，冲突检测的召回质量不可信，先保数据落地，事后补检
DEFAULT_L3_ADJUDICATE_CONFIG = {
    "prescreen": {
        "enabled": False,
        "vector_top_k": 50,
        "dimension_top_n": 50,
        "fallback": "full_recall",
    },
    # 候选召回补强（2026-11-30，默认关 = 零回归）：向量近邻通道。
    # 背景（ab3 实测）：旧商业模式条 a2fc9aca 只打 focus 维，新条 cc8b9f57 打
    # goals/status；两者余弦 0.8777（全池排名第 2），但维度 OR 召回无交集 →
    # 旧值从未进候选池，模型连「可以 update 它」都看不到。本通道是**加法**：
    # 在既有维度 OR 全量召回之外，再按向量余弦 Top-N 补入「无维度交集但语义近」
    # 的旧记忆；不替换、不截断原候选集。
    # - 仅在 prescreen 未尝试时生效（prescreen 自带向量通道，避免重复编码）；
    # - embed 不可达 / 向量检索异常 → 补强为空，原候选集原样保留（fail-open，
    #   绝不走 skip_conflict 清空）；
    # - top_n 默认 5；min_similarity 默认 0.70（600 条生产 archive 配对：
    #   精确 95.1% / 召回 84.5%，见 tmp-report.md 与 D-95 台账）。
    # ⚠️ 与本地档写前置（refine.local_model.l3.write_preconditions）是两道独立闸：
    #   本开关只让旧值「进候选池」；本地档 update/merge 仍须过 D-95 的相似度 +
    #   同维度硬前置，跨维度候选默认会被降级 store（不在此开关内隐式放宽）。
    "candidate_recall": {
        "vector_neighbors": {
            "enabled": False,
            "top_n": 5,
            "min_similarity": 0.70,
        },
    },
    # T-135 语义边（搭 l1_conflict 顺风车，零新增调用）：关系判定写入 memory_edges
    # source='l1_conflict' 可溯源关闭（delete_edges_by_source）；min_weight 为 LLM confidence
    # 阈值（脏边控制，见 l3_adjudicate.py _write_semantic_edges）
    "semantic_edges": {
        "enabled": True,
        "min_weight": 0.6,
    },
    # F1 近似查重（L1.5 P1）：落库前向量近似判定——命中进隔离表人工复核（不静默丢弃）。
    # 出厂即保守开启；threshold/gray_zone 为首发保守示值（bigram 标定参照，向量口径
    # 首标定以 P1 观察期为准）；缺省键回退此组保守值（配置丢失不静默降档）。
    "near_dup": {
        "enabled": True,
        "threshold": 0.92,
        "gray_zone": 0.85,
        # 2026-11-08 用户定：≥threshold 直接 discarded（保留行可审计/可 restore）。
        "auto_discard": True,
    },
    # D21-22（2026-12-02）：PENDING_EVIDENCE 超期处置。
    # 「7 天保守直存」已删——超期**不得**把 needs_review 清零当成已放行（那等于
    # 自动升格为已确认）。只能按本配置二选一：
    #   low_weight（默认）= certainty 转 inferred + priority 降到低权档，仍可注入；
    #   discard           = 软删（status=rejected），可恢复、不物理删除。
    "pending_evidence": {
        "expire_action": "low_weight",
        "low_weight_priority": 20,
    },
    # ST-58/T-300（B1'）：候选元数据行裁剪 —— 只压缩**呈现体积**，不动候选集、
    # 不动正文（与「截断候选正文」路线相反，后者实测收益仅 4.4% 且会丢长记忆尾部差异）。
    # preset：full（现状）/ minimal（砍 dimensions + memory_type + priority，updated_at 缩为日期）
    # 单字段开关可显式覆盖 preset（用于三因子单变量对照）。
    "candidate_fields": {
        # T-398（2026-11-17，用户拍板）：默认取 B256 值——**保 dimensions**，关掉
        # memory_type 与 priority 两行。实测候均元数据 102.9 → 69.6 字符（省 33.4 字符
        # ≈ 10.4 tokens/候选，单批约省 4.5K tokens ≈ prompt 的 7.7%）。
        # preset 保持 full（不回退到被否决的 minimal：砍 dimensions 会 −10pp 准确率）。
        # 回滚：把下面两个显式键删掉即回旧行为（preset=full 本身已是旧默认）。
        "preset": "full",
        "show_memory_type": False,
        "show_priority": False,
        "updated_at_format": "iso",   # iso（完整时间戳）| date（YYYY-MM-DD）
    },
    # 候选集内按归一化正文去重（2026-11-05）：只合并内容完全相同的候选，不减少不同候选。
    "candidate_dedup": {
        "enabled": False,
    },
    # ST-58/T-295（B3b）：装箱估算口径。union（默认）= 批内候选**并集**去重计费，
    # 与实际 prompt 构成一致；sum = 旧口径回退开关（各组之和，共享候选重复计费，
    # 生产实测批级估算高估 1.3~1.8 倍）。⚠️ 与 B3a 常量标定（162/1.85/800）成对
    # 落地，禁止单落常量不落口径（单落会抬高单组估算 → 批数上升、成本反向增加）。
    "packing_estimate_mode": "union",
}

#: 本地档 L3 专用相似度阈值的有效区间（2026-11-30，D-95 补丁）。
#: config 合并校验与 engine 兜底共用这一对常量，防两处口径漂移：
#: 下限 0.30 = 再低就没有判别意义（随机配对 p99 都有 0.878，纯噪声）；
#: 上限 0.95 = 高于它等于关闭写动作（真配对 p90 才 0.985）。
LOCAL_L3_THRESHOLD_MIN = 0.30
LOCAL_L3_THRESHOLD_MAX = 0.95

#: 维度逃生门（dimension_escape_similarity）的有效区间（2026-11-30）。
#: 语义：本地档写前置里，相似度 ≥ 该值时可绕过「维度必须交集」这一条；
#: 0.50 = 再低就和随机配对噪声区分不开（实测 0.750 的误拒是本项起因）；
#: 0.99 = 高于它等于恒不启用，故不接受。config 合并与 engine 兜底共用这对常量。
LOCAL_L3_DIMENSION_ESCAPE_MIN = 0.50
LOCAL_L3_DIMENSION_ESCAPE_MAX = 0.99

# 提炼调度默认兜底（2026-08-04 新增：文件到达联动 + Batch 兜底扫描）
# refine_on_append：append 写入后是否立即触发该文件提炼（默认关——高频写入场景每轮提炼浪费）
# batch_scan.enabled：内部定时器扫 status=new 批量提炼（兜底，防会话异常退出导致记忆滞留）
# batch_scan.interval_min：扫描间隔（分钟）
#
# ⚠️ 口径说明（ST-58/T-296 D1，2026-10-17）：**本机生产态的 `/data/config/sgme.yaml`
#    显式覆盖为 `refine_on_append: true`，与仓库/包内默认 `false` 不同 —— 这不是漂移，
#    是刻意的保底策略**（ST-23⑥「保底型」：不依赖 agent 自觉调 refine，append 即提炼，
#    代价是高频写入场景每轮都触发一次提炼）。改这个默认值前请先确认生产策略是否需要同步；
#    反之改生产值时也需回看此处注释。
DEFAULT_REFINE_CONFIG = {
    # 提炼总闸（2026-11-14）：True = 全局暂停提炼。与 refine_on_append / batch_scan
    # 这类「入口开关」不同，本开关在**执行层**（refine_file / async_refine_worker /
    # batch_scan / append 联动）统一生效——已启动的批次也会在下一个文件前停下。
    # 语义沿用首链熔断的 deferred：文件保持 status=new、不计 fail_count、不调 LLM。
    # 背景（交接 2026-11-13）：此前唯一停法是重启 Gateway，而 dsh 适配器每 turn
    # 结束无条件 trigger-async（limit=50）——重启三秒后又被点着，等于停不住。
    "paused": False,
    # 三平面分流分发（v0.3 S2，2026-11-14）：落库后把 route=skill_candidate 的记忆
    # 自动转进技能候选池（skills.db），免去人工触发。**灰度默认关**——先观察，
    # 确认候选池不被灌爆再开。开关放 refine 段而非新开 routing 段，是因为它本就是
    # 提炼落库的一环，config_update(section="refine") 即可热切。
    "routing_enabled": False,
    # 调研类会话二次提取（T-439，2026-12-02）：本轮 0 记忆 + 剪枝后 ≥min_chars +
    # 块失败 0 时，用独立提示词 l1_research 再提取一次，产出落 wiki_pages 草稿
    # （category=research / status=draft），**不进记忆池**（不放宽 memory 口径）。
    # 灰度默认关：先少量文件验证，确认草稿质量后再开。
    "research_pass": {
        "enabled": False,
        # 触发门槛：剪枝后正文字符数（不含被丢的工具输出）
        "min_chars": 3000,
        # 单文件最多产出页数（超出丢弃）
        "max_pages": 3,
        # 页级置信度门槛（低于此值整页丢弃）
        "confidence_threshold": 0.5,
    },
    # 卡片化写入契约（§30.5，2026-12-02 第 2 步）：v030 提示词配套的解析/校验开关。
    # 默认关 = 现 v029 解析链字节不变（旧 schema 字段不被拒）；开 = 输出必须按
    # card_patches / stream / nominations 三数组契约，任一条不合规整块拒绝重试
    # （解析层见 engine/card_contract.py；落库与 TTL 属第 4 步，本开关不落库）。
    "card_contract": {
        "enabled": False,
        # T-509⑤（2.1 收缩定案）：技术内容不自动流入 wiki/skill——nominations
        # **解析兼容保留**（card_contract.py 校验层照常解析），但落库默认关：
        # kind=skill 不写 skill_nominations 指针、kind=wiki 不写 wiki_pages 草稿。
        # True = 恢复 T-489 波次 3 落库行为（灰度回退通道，仅显式开启时生效）。
        "persist_nominations": False,
        # 2026-12-14：卡片通道提示词版本覆盖。空串 = 用代码钉版
        # （`l2_extraction.CARD_CONTRACT_PROMPT_VERSION`，现 v030）；显式写 v036
        # 等候选版本才能在灰度里真正换提示词（此前配置对它零作用）。
        "prompt_version": "",
    },
    # 项目卡自动写入通道（D-100 / T-516 C2，2026-12-10）：v034 的 project_patches →
    # project_cards（一项目一卡）。**独立于 card_contract 的第二道闸**：卡片契约灰度开、
    # 项目卡不开是常见组合。默认关的硬理由：生产 project_meta 为空表（0 行）时一开就是
    # 100% 拒收（ProjectNotFoundError）+ 刷告警——先补登记项目再开。
    # max_patches_per_file 是护栏（防 8B 一次吐几百条刷爆卡），不是判定阈值。
    "project_card": {
        "enabled": False,
        "max_patches_per_file": 10,
    },
    "refine_on_append": False,
    "batch_scan": {
        "enabled": True,
        "interval_min": 10,
    },
    # T-43 提炼 LLM 动态链（2026-08-13 用户定）：
    # llm_override 为空 = 跟随 agent 声明模型（agent_model，provider/model）；
    # 用户指定专用提炼 LLM 时填 {"provider": "...", "model": "...", "max_tokens": N}，
    # 此时 agent 声明模型降为备用。provider 必须在 providers.yaml 有连接。
    "llm_override": {},
    # 本地提炼档（2026-11-29，口径：P1 内容零出本机）
    # 目的不是省钱，是让会话原文 / 记忆内容 / 提炼产物**零出本机**：L1 抽提、L3 裁决、
    # wiki 自进化（evolve_extraction）三个出网节点各有一个独立开关，默认全关
    # （关 = 行为与云端档字节一致）。
    # ⚠️ 与 llm_override 的关系：生产 refine.llm_override 把提炼主链钉死在云端，而
    # resolve 规则 1 是 override 优先——本地档必须在 apply_llm_override **之前**分档，
    # 且显式跳过 override 与 agent_model，否则本地档永不生效、而且测试可能全绿
    # （mock 不注入 override）。这是静默失效，不是报错。
    # 失败处置（P3 留痕不留数据）：本地不可达 / 空输出 / 解析失败 → **不降级云端**，
    # 走既有块级重试 + D-80 补跑队列，文件保持 status=new；配置不完整同款处置。
    "local_model": {
        "enabled": False,          # L1 抽提本地档
        "provider": "",            # providers.yaml 连接名（如 local-extract）
        "model": "",               # 供应商侧模型 tag（如 sgme-q3s8，须与 ollama list 一致）
        "prompt_version": "",      # 钉版提示词（如 v029）；空 = 跟随 manifest active
        "chunk_size": 3000,        # 与训练/评测口径一致（云端档 6000）
        "max_tokens": 3400,        # 8K 上下文下的输出预算
        # 思考预算（T-447②，2026-12-02）：固定档（512/2048/6144）在真实块上
        # 全部被吃满、正文近空；改为按块字符数动态给：budget ≈ 块字符数 /
        # chars_per_token，短块少给、长块多给，再钳到 [min, max]。
        # max_tokens_reserve：预算不得 ≥ max_tokens，至少给正文留这么多 token
        # （实测「思考吃满→content 空」的直接原因就是预算占满输出）。
        # 只注入本地档请求（provider 节点带 thinking_budget 才发），云端链零变化。
        # enabled=false 可一键回退到「不传该字段」。
        "thinking_budget": {
            "enabled": True,
            "min": 512,
            "max": 8192,
            "chars_per_token": 1.5,
            "max_tokens_reserve": 512,
        },
        # 本地档单块「空结果」最多问几次（缺口三，2026-11-30）。默认 3 = 现行
        # l2_extraction 的 max_attempts（零行为变化）；4B 对部分块连返 [] 时每次
        # 都加提示重问，单块耗时 ×3，本地档可配 1 → 只问一次。仅本地档生效。
        "l1_max_retries": 3,
        # 空结果/解析失败块「回退云端一次」开关（2026-11-30 A/B 实测驱动）。
        # 默认 false = 完全保持现行「本地链尾部不追加云端兜底」行为（零回归：
        # 本地空就空，不产生任何云端调用）。true = 某块本地重试耗尽仍为空 /
        # 解析失败时，**仅该块**改用云端 refinement 链重跑；其它块仍走本地，
        # 不把整文件改成云端。这是显式的隐私取舍（内容会出本机），默认关。
        "fallback_on_empty": False,
        # 空块回退云端的有界重试预算（2026-11-30）：云端一抖动就丢块，回退只给
        # 一次机会太脆；默认 3 = 与云端链自身重试预算同量级。有效范围 1..3，
        # 越界/非法 → 3；开关关闭时不产生任何云端调用（零行为变化）。
        "fallback_max_attempts": 3,
        "l3": {
            "enabled": False,      # L3 裁决本地档（独立开关，晚于 L1 上线）
            "max_write_per_batch": 3,   # 单批合并上限（治 21% 过度合并）
            "soft_skip": True,          # skip 不丢弃 → 落 needs_review=1 待审
            "write_preconditions": {
                # update/merge 硬前置：相似度 + 同维度 + 条数上限，不满足降级 store
                "enabled": True,
                # 600 条生产真实 archive 配对标定：0.70 → 精确 95.1% / 召回 84.5%；
                # 0.85 会漏 42% 真 update（253/600），故不复用 near_dup 灰区值
                "threshold": 0.70,
                # 本地档专用相似度阈值（2026-11-30，D-95 补丁）：
                # None = 回落实例 threshold（**现行为，零回归**）；
                # 0.30–0.95 内生效，非法值回落 None（等同未配）。
                # 为什么单独一档：云端标定的 0.70 来自「云端判 merge 的 archive 配对」，
                # 而本地 4B 的候选配对大量是「短旧 → 长新」扩展型改写，整段余弦天然偏低
                # （2026-11-30 ab3 实测 0.465/0.530/0.602 全被 0.70 挡回）。
                # 标定数据与建议值见 worktree `tmp-report.md` 与 D-95 台账。
                "local_threshold": None,
                # 维度逃生门（2026-11-30）：相似度 ≥ 此值时，update/merge 即使
                # 维度不交集也放行（解决实测「余弦 0.750 已过阈值，却被维度交集
                # 挡回 store」的误拒）。**默认 None = 不启用，零行为变化**；
                # 0.50–0.99 内生效，非法值回落 None（等同未配）。
                # 放行仍需同时满足生效相似度阈值（threshold / local_threshold）。
                "dimension_escape_similarity": None,
                # merge 逐候选裁决（2026-11-30）：false（默认）= 任一候选不过闸就
                # 整条降级 store（现行为，零回归）；true = 只合并/归档过闸候选，
                # 未过闸候选保持 active，全部不过闸才降级 store。
                # 背景：探针真链路 2 次 merge 被「一个候选差 0.02–0.04」整条打掉。
                "merge_per_candidate": False,
            },
        },
        "evolve": {
            # wiki 自进化（evolve_extraction）本地档（独立开关，与 L1/L3 同构）。
            # 默认 false = 恒走云端 refinement 链（与改造前字节一致）。
            "enabled": False,
        },
    },
    # 块级失败容忍度（2026-11-03）：单块提炼失败时，整份文件是否还算提炼完成。
    # 0.0（默认）= 零容忍，任何失败块都拦住提交、文件保持 status=new 待重跑；
    # >0 = 允许该比例的缺口（仍打 anomaly_warn + 告警日志，属显式接受）。
    "max_chunk_failure_ratio": 0.0,
    # 块级重试（2026-11-03）：限流/抖动是瞬时的，同一轮内退避重试比整份重跑划算。
    # chunk_retry_times=同块重试次数；backoff 按第 n 次 ×(n) 线性递增（秒）。
    "chunk_retry_times": 2,
    "chunk_retry_backoff_s": 5.0,
    # D-80（2026-11-06）块级成本治理：缓存 + 失败块补跑 + append 去抖。
    # 背景（实测）：2.0 上线后日均提炼 token 从 3.4M 涨到 36.1M，根因是「未提交增量
    # 反复重付」——块级失败零容忍 + 每次 append 触发 + 无块级缓存 = 同一批块被重发
    # （近 2,000 条样本平均 3.7 次、最坏文件 14.4h 内 23 轮 / 835 次调用）。
    "chunk_cache_enabled": True,        # 同 (prompt+模型) 的块结果复用，重跑零 token
    # T-440（2026-11-23）：空数组默认不缓存（[] 多是抖动，缓存 30 天会把随机空钉成
    # 确定性零记忆；生产实测缓存 2699 行中 1050 行为 []）。确需复用置 true。
    "chunk_cache_store_empty": False,
    "chunk_cache_ttl_days": 30,         # 缓存保留天数（Dream 周期清理）
    "chunk_cache_max_rows": 50000,      # 缓存行数上限（超出按 created_at 淘汰）
    "chunk_replay_enabled": True,       # 失败块入队补跑；成功块照常提交、游标照常推进
    "chunk_replay_max_failures": 20,    # 单次入队上限；超过回退「整份阻断」保守路径
    "chunk_replay_max_attempts": 3,     # 单块补跑上限；达上限保留记录停止重试
    # T-503（2026-12-09）：单条消息硬切（修复类开关，默认开）。
    # 背景：旧实现对「单条 > chunk_size」的消息不切（cur 为空时判断短路），
    # 连上「重叠无条件保留上一条」→ 单块可达 10,300 字符 ≈ 9,360 token > 8192 窗口 → 400 熔断。
    # ⚠️ fail-closed 方向**反转**：非法配置值保持默认 True（修复生效）+ ERROR 日志，
    # 绝不退回 False——那等于回到 400 事故行为（这是修复开关，不是灰度实验）。
    "hard_split": {
        "enabled": True,
        "overhead_chars": 200,   # 每段给 [msg#] 头 / 格式化前缀留的余量（字符）
    },
    "append_debounce_s": 300,           # append 联动去抖窗口（秒）：窗口内同文件只触发一次
    "append_min_new_messages": 20,      # 单次追加少于该条数不触发（交给 batch_scan）
    # E3 失败熔断（2026-11-05，B312 待办 1）：同一文件连续提炼失败达该次数 →
    # raw_files.status='error' 终止 batch_scan 重扫；成功（commit_refine）清零。
    # 背景：块级失败文件此前保持 status=new 无限重试，实测空转 5 天 / 4.9 万次。
    "max_file_attempts": 5,
    # T-448④（2026-11-26）：队列积压告警阈值——queue_depth ≥ 该值时心跳发
    # anomaly_warn（source=refine_queue_backlog）；昨晚瘫痪事故 queue 涨到 17 零告警。
    "queue_alert_threshold": 20,
    # 审查🟡-B（2026-12-09，采纳 B2）：routing_inbox 积压告警阈值。
    # 背景：T-511② 接通 PENDING_ROUTE 后，「判不了」会入 routing_inbox 等人判；
    # 该队列此前**无 TTL、无告警**，会悄悄涨到没人知道（同 T-448④ 队列积压事故族）。
    # 取 20 的依据：与 queue_alert_threshold 同档，且与审查计划里「人工抽查 10 条/批」
    # 同数量级。⚠️ 现网零速率数据（mode=shadow、inbox 恒 0），**该值是占位**——
    # enforce 切换后 7 天按实测日均入队速率校准。
    "inbox_pending_alert_threshold": 20,
    # E4 体积闸（2026-11-05，B312 待办 2）：单文件超过该字节数 → 直接标 error +
    # last_error='file_too_large'，不进 LLM（不消耗模型额度）。
    # 背景：>10MB 文件反复超时，3 个超大文件占失败风暴 92%。0 或负数 = 关闭体积闸。
    "max_file_bytes": 10 * 1024 * 1024,
    # A 组规则层（2026-11-28）：L2 解析后的零 LLM 后置守卫（engine/route_guard.py）。
    # mode: off 不判 / shadow 只计数 / enforce 命中即丢。
    # 2026-11-28 实测：heldout2 人工标注精确率 93.3% ≥ 90% 门槛 → 达标切 enforce。
    # 2.1 定案 Q7：route 由 (type_axis, scope) 规则派生，模型不输出 route。
    # off 不派生 | shadow 只计数（默认）| enforce 改写 route。
    # ⚠️ 不得切 enforce（2026-11-27 交接文档十四结论）：小模型 type/scope 判对率
    # 57.7% 未达标（目标 75%+）；2026-12-02 生产抽检 type 误标仍常见（过程流水标
    # procedural 等）。顺序必须是「先修模型把 type/scope 判对，再开派生」。
    "route_derive": {"mode": "shadow"},
    "route_guard": {
        "mode": "enforce",
        "rules": {
            "agent_scope_without_role": True,
            "env_fact_to_card": True,
            "transient_state": True,
        },
    },
}

# ST-39 T-139 Guardrail：敏感信息写前/召回后过滤层（顶层配置，pipeline 与 search 共用）
# ⚠️ 默认关（灰度）：误脱敏可控——先观察规则命中率再开；规则见 operations/guardrail.py
DEFAULT_GUARDRAIL_CONFIG = {
    "enabled": False,          # 总开关（默认关：行为与 T-139 前一致）
    "write_mode": "mask",      # 写前：block=拦截丢弃 | mask=脱敏放行
    "read_mode": "filter",     # 召回后：filter=敏感记忆不返回 | off
    "llm_fallback": {"enabled": False},  # 规则未命中时的 LLM 兜底判定（慢，默认关）
}

# ST-39 T-140 多 Agent scope：写侧按来源 agent 打标（raw_files.agent_id → memories.agent_tag），
# 读侧按请求方 agent 隔离（NULL=历史无主记忆全通 + 'default'=共享 + 同 agent 可见）
# ⚠️ 默认关（灰度）：enabled=False 时全通行为与 T-140 前逐字节一致（Hermes/DSH/Trae/WorkBuddy 共存不受影响）
DEFAULT_AGENT_SCOPE_CONFIG = {
    "enabled": False,          # 隔离开关（默认关=当前全通行为保留）
}

# 限流段默认兜底（§6 限流，T-7）：默认 120 req/min/Key；0 = 关闭
# T-257（ST-55）：§2.7 安全加固键全量就位——IP 限流 / 认证失败计数 / 封禁 /
# 可信代理 / 请求体上限 / LLM 端点低限 / 审计保留。缺省 = 观察期口径
# （封禁关：threshold=0 只计数不封；无 key 限流开；体限开；审计开）。
# SECURITY_STATE_MAX_ENTRIES=100000 为模块常量（T-258），不入配置面。
DEFAULT_SERVER_CONFIG = {
    "rate_limit_per_min": 120,
    # 浏览器跨源白名单（F-1，2026-09-24；T-465 收紧，2026-12-02）：
    # 默认空 = 不放行任何跨源来源（WebUI 同源，无需 CORS）；
    # 局域网/本机其它端口的 HTML 工具在此登记**精确**来源，
    # 例：["http://10.0.0.5:8080", "http://tools.example.com"]
    "cors_origins": [],
    # 无 key 请求按来源 IP 限流（§2.8）；0 = 关
    "ip_rate_limit_per_min": 60,
    # 认证失败封禁（§2.2）：观察期缺省 0 = 只计数不封；实测通过后转 20
    "auth_fail_threshold": 0,
    "auth_fail_window_sec": 300,
    "ban_seconds": 900,
    # 升级阶梯：逐次翻倍至 ban_max_seconds；ban_reset_sec 内无失败则归零
    "ban_escalation": True,
    "ban_max_seconds": 3600,
    "ban_reset_sec": 86400,
    # 可信代理 IP/CIDR（XFF 定稿算法前置条件）；空 = 不信任转发头。
    # T-257 D6：解析结果按原始值缓存（_trusted_proxies_cache），勿每请求重解析
    "trusted_proxies": [],
    # 请求体上限（§2.8-1）；0 = 关
    "max_body_bytes": 5242880,
    # LLM 端点分钟限（HTTP 按 key 前缀匹配；MCP 按工具名；§2.8-2）。
    # 嵌套 dict 拷贝防串改：_merge_server_config 深拷贝这两个键
    "llm_route_limits": {
        "/v1/answer": 10,
        "/v1/admin/refine": 5,
        "/v1/admin/dream": 5,
        "/v1/wiki": 5,
        "/v1/admin/skills": 5,
    },
    "llm_mcp_tool_limits": {
        "answer": 10,
        "refine_trigger": 5,
        "refine_batch": 2,
        "wiki_evolve_trigger": 5,
    },
    # 安全审计日志保留天数；0 = 不清理
    "security_log_keep_days": 90,
}

# T-257（ST-55）：_merge_server_config 数值键清单（非负整数校验，非法回退默认）。
# ban_escalation（bool）与列表/映射键不在此列。
_SERVER_INT_KEYS = (
    "rate_limit_per_min",
    "ip_rate_limit_per_min",
    "auth_fail_threshold",
    "auth_fail_window_sec",
    "ban_seconds",
    "ban_max_seconds",
    "ban_reset_sec",
    "max_body_bytes",
    "security_log_keep_days",
)

# T-257（ST-55）D6：trusted_proxies 解析缓存——键为归一化原始值 tuple，
# 值为（网络对象 tuple, 解析失败条数）。同原始值不重解析、不重复告警。
_trusted_proxies_cache: dict[tuple[str, ...], tuple[tuple[Any, ...], int]] = {}

# Dream 夜间整理段默认兜底（0.8 ST-10，设计文档 SGME-Dream夜间整理设计-v0.1.md §3）
# enabled：总开关；schedule：每日执行时刻（本地时区 HH:MM，空 = 不自动只手动）
# max_files：单次抽取上限；ttl_mark：是否执行 TTL 主动标记
# archive_days：冷归档阈值（raw_files refined 且 started_at 超期天数）
# report_dir：日报目录（相对项目根，如 data/reports/）
DEFAULT_DREAM_CONFIG = {
    "enabled": True,
    "schedule": "03:00",
    "max_files": 200,
    "ttl_mark": True,
    "archive_days": 90,
    "report_dir": "data/reports/",
    "purge_expired": False,  # T-205 v0.4②：expired 出池归档（默认关，灰度）
    # T-519（2026-12-13）：待审超期自动消化（D21-22）挂进梦境每日步骤。
    # **2026-12-13 收口后默认开**——原默认关的唯一顾虑是「low_weight 旧值不留痕、
    # 不可逆」，现已把被覆盖的 certainty/priority/updated_at 追加进 notes 留痕、
    # 可手工还原，故按设计打开。
    "auto_resolve": {"enabled": True},
    # T-521（2026-12-13）：技能五态 candidate→verified 自动晋升（D21-39）。
    # 默认开：判据是硬的（同一 raw_sha256 下 ≥3 个不同任务成功且无失败反例），
    # 证据不足时天然晋升不了；verified→approved 仍必须人工。
    "skill_verified": {"enabled": True, "max_skills": 200},
    # T-473（V2.2 §6.0.5 / G-S1）：L1 沉淀指针按 ts 保留天数，与 raw 冷归档同节奏。
    # <=0 视为非法（DAO 拒绝清理全表），merge 时回退默认。
    "sediment_retention_days": 180,
}


# T-491（2026-12-03）：D-31 手动档案对账（卡片化重定义）灰度参数。
# 默认关 = 零行为变化：改卡 / 提炼晋升都不扫描流水、不写 reconcile_audit。
# 开启后仍受 max_items / max_chars 双上限约束（规则 5），单次超限记游标续查。
DEFAULT_RECONCILE_CONFIG = {
    "enabled": False,
    "max_items": 100,       # 单次对账最多处置/检查的流水条数
    "max_chars": 100_000,   # 单次扫描累计正文字符上限
}


# D-52 / D-50（2026-11-04）：TTL 到期五档处置与意义锚 M 的运行参数。
# 分档阈值用**分位**而非绝对分：9.11.4 实测等权 M 的 p10–max 仅 0.268–0.865，
# 旧绝对阈值 0.80 / 0.50 会把 86% 打成一档（三档严重不均衡）。
DEFAULT_TTL_CONFIG = {
    # T-488 / §30.12（2026-12-03）：卡模式灰度总开关。
    # 关（默认）= 现行口径字节不变；开 = ① type_axis_days 整表切 §30.12
    # （semantic 永久 / episodic 90 / procedural 30 / convention 7 / state 7）
    # ② route 放行 state 入流水 ③ 注入侧移除 TTL 硬过滤（降权由 dream 处置）
    # ④ 注入命中写 ttl_renewed_at 续期。⚠️ 开启后 yaml 自定义 type_axis_days
    # 会被整表覆盖——灰度语义是「整机制切换」，不是逐键叠加。
    "card_mode": {
        "enabled": False,
    },
    # T-475 / 设计总纲 §10.11：TTL 按 type_axis 分层（值见 engine.ttl_policy：
    # inherit=随维度/记忆类型；None=不按时间淘汰；正整数=固定天数）。
    # state 由 route S0 判 discard，不在此表另造规则。
    "type_axis_days": {
        "semantic": None,
        "episodic": "inherit",
        "procedural": None,
        "convention": None,
    },
    "disposition": {
        "enabled": True,          # 五档处置（关 = 回退 1.x 「到期写 status=expired」）
        "renew_max": 2,           # 续期上限（累计 ≤3 个 TTL 周期）
        "tier_high_ratio": 0.67,  # 高档分位（M 分位 ≥ 该值 → 续期/锚点）
        "tier_low_ratio": 0.33,   # 低档分位（M 分位 < 该值 → 休眠）
        "sleep_days": 30,         # 休眠 30 天后转 archived
        "legacy_renew_periods": 1,  # 旧到期日超出「近 1 个 TTL 周期」的存量跳过续期档（防续期跑步机）
    },
    "meaning_anchor": {
        "enabled": True,          # 梦境任务先回填 meaning_anchor（D-50）
        "refresh_days": 1,        # 至少每 N 天重算一次（NULL 行随时补）
        # D-78 第五先验（只加分）：M += surprise_bonus × surprise（0–1）。
        # 0 = 关闭该加分项（回退到 D-78 接线前口径）。
        "surprise_bonus": 0.05,
        # D-50 v2 权重表（2026-12-02 具名）。2026-12-02 生产快照标定尝试结论：
        # 不可标定（目标方向未拍板；usage 代理下 M AUC 0.657 < 稳定性单料 0.669，
        # rc>=7 AUC 0.275）。维持 9.11.5 方案 B 暂定值，待 200 条人工标注重做。
        "weights": {
            "dimension_prior": 0.30,
            "stability": 0.20,
            "in_degree": 0.15,
            "detail": 0.10,
            "content_signal": 0.25,
        },
    },
    # D-73 召回加固幂律参数（2026-12-02 生产快照标定：p50=1→1.5、
    # p90=7→2.5 反解 coefficient=0.5；max=14 时 2.953<3.0，cap 仅作安全上限）。
    "recall_aging": {
        "coefficient": 0.5,
        "base": 2.0,
        "cap": 3.0,
    },
}


# D-53（2026-11-04）：scene_key 的「来源类」映射（D-8 可配）。
# 八适配器里 coding 占 5/8 是有意收窄：来源类只作「证据多样性」骨架，题材差异由主维度承担。
def _merge_cost_alert_config(user_cfg: dict | None) -> dict:
    """P1-9（2026-11-04）：成本告警段（默认值/合并的单一实现在 engine.cost_alert）。"""
    from sgme.engine.cost_alert import _cfg

    return _cfg({"cost_alert": user_cfg or {}})


def _merge_cost_config(user_cfg: dict | None) -> dict:
    """D-63（T-421，2026-11-18）：cost 段（默认值/合并的单一实现在 engine.cost_alert.cost_cfg）。"""
    from sgme.engine.cost_alert import cost_cfg

    return cost_cfg({"cost": user_cfg or {}})


def _merge_migration_config(user_cfg: dict | None) -> dict:
    """D-55（2026-11-04）：迁移阶段开关（默认值/合并逻辑的单一实现在 sgme.migration）。"""
    from sgme.migration import migration_cfg

    return migration_cfg({"migration": user_cfg or {}})


# D-48（2026-11-04）：人格沉淀四条件闸门与性格参考块注入。
# 四条件 = 多轮≥3 会话 / 跨天≥2 / 多场景≥2 / 来源可信且已发生；阈值可配（D-8）。
DEFAULT_PERSONA_CONFIG = {
    "enabled": True,
    "gate": {
        "enabled": True,
        "min_sessions": 3,
        "min_days": 2,
        "min_scenes": 2,
    },
    "inject_block": {"enabled": True},
}


def _merge_persona_config(user_cfg: dict | None) -> dict:
    """合并 persona 段（enabled / gate / inject_block / rules）。"""
    base = {
        "enabled": True,
        "gate": dict(DEFAULT_PERSONA_CONFIG["gate"]),
        "inject_block": dict(DEFAULT_PERSONA_CONFIG["inject_block"]),
    }
    if not isinstance(user_cfg, dict):
        return base
    if isinstance(user_cfg.get("enabled"), bool):
        base["enabled"] = user_cfg["enabled"]
    if isinstance(user_cfg.get("rules"), list):
        base["rules"] = user_cfg["rules"]
    gate = user_cfg.get("gate")
    if isinstance(gate, dict):
        if isinstance(gate.get("enabled"), bool):
            base["gate"]["enabled"] = gate["enabled"]
        for k in ("min_sessions", "min_days", "min_scenes"):
            v = gate.get(k)
            if v is None:
                continue
            try:
                iv = int(v)
            except (TypeError, ValueError):
                continue
            if iv >= 1:
                base["gate"][k] = iv
    ib = user_cfg.get("inject_block")
    if isinstance(ib, dict) and isinstance(ib.get("enabled"), bool):
        base["inject_block"]["enabled"] = ib["enabled"]
    return base


# D-58 / D-64（2026-11-04）：兼容期契约（capabilities + 409/410 处置）。
# 默认**不强制**：现役八适配器尚未全部声明 2.0 版本头；enforce 是部署期显式决策。
DEFAULT_COMPAT_CONFIG = {
    "api_family": "1.x",   # /v1/* 当前契约族（2.0 兼容期保持 1.x 语义，只增字段）
    "stable_since": "",    # 2.0 stable 上线日 YYYY-MM-DD；空 = 未上线（pre_stable）
    "window_days": 90,     # 兼容期长度（设计：三个自然月）
    "enforce": False,      # 409：旧客户端（未带版本头或 1）打到语义已变写端点时拒绝
    "enforce_gone": False,  # 410：场景层下线端点（9.6 实装后才建议打开）
}


def _merge_compat_config(user_cfg: dict | None) -> dict:
    """合并 compat 段（只认已知键）。"""
    base = dict(DEFAULT_COMPAT_CONFIG)
    if not isinstance(user_cfg, dict):
        return base
    for k, v in user_cfg.items():
        if k not in base or v is None:
            continue
        if k in ("enforce", "enforce_gone"):
            base[k] = bool(v)
        elif k == "window_days":
            try:
                iv = int(v)
            except (TypeError, ValueError):
                continue
            if iv > 0:
                base[k] = iv
        else:
            base[k] = str(v).strip()
    return base


DEFAULT_SCENE_CONFIG = {
    "origin_class": {
        "coding": ["codex", "claude-code", "zcode", "mimo", "dsh"],
        "desktop": ["hermes", "workbuddy"],
        "mobile": ["doubao"],
    },
    "default_class": "other",
}


def _merge_scene_config(user_cfg: dict | None) -> dict:
    """合并 scene 段（origin_class 全量替换语义：给了就按用户表，缺类保留默认）。"""
    base = {
        "origin_class": {},  # 不直接复用默认 dict，避免调用方原地修改污染默认值
        "default_class": DEFAULT_SCENE_CONFIG["default_class"],
    }
    for cls, tokens in DEFAULT_SCENE_CONFIG["origin_class"].items():
        base["origin_class"][cls] = list(tokens)
    if not isinstance(user_cfg, dict):
        return base
    dc = user_cfg.get("default_class")
    if isinstance(dc, str) and dc.strip():
        base["default_class"] = dc.strip()
    oc = user_cfg.get("origin_class")
    if isinstance(oc, dict):
        for cls, tokens in oc.items():
            if isinstance(tokens, list):
                base["origin_class"][str(cls)] = [str(t) for t in tokens if str(t).strip()]
    return base


def _merge_reconcile_config(user_cfg: dict | None) -> dict:
    """合并 reconcile 段默认值与用户配置（T-491；只认已知键）。

    支持 ``reconcile: true`` 裸布尔写法（等价 enabled=true）；上限非法
    （bool/0/负数/非整数）一律回落默认，避免把扫描锁死或一次扫全表。
    """
    base = dict(DEFAULT_RECONCILE_CONFIG)
    if isinstance(user_cfg, bool):
        base["enabled"] = user_cfg
        return base
    if not isinstance(user_cfg, dict):
        return base
    if isinstance(user_cfg.get("enabled"), bool):
        base["enabled"] = user_cfg["enabled"]
    for key in ("max_items", "max_chars"):
        val = user_cfg.get(key)
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            continue
        base[key] = val
    return base


def _merge_ttl_config(user_cfg: dict | None) -> dict:
    """合并 ttl 段默认值与用户配置（只认已知键，未知键不落到运行期）。"""
    base = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_TTL_CONFIG.items()}
    if not isinstance(user_cfg, dict):
        return base
    # T-475：type_axis_days 只认 2.1 四类型；值=None/never（不过期）、
    # inherit/dimension（随维度）、正整数（固定天数），非法值保留默认。
    axis_usr = user_cfg.get("type_axis_days")
    if isinstance(axis_usr, dict):
        axis_base = base.setdefault("type_axis_days", {})
        for key, value in axis_usr.items():
            key = str(key).strip().lower()
            if key not in axis_base:
                continue
            if value is None:
                axis_base[key] = None
            elif isinstance(value, bool):
                continue
            elif isinstance(value, int):
                if value > 0:
                    axis_base[key] = value
            elif isinstance(value, str):
                v = value.strip().lower()
                if v in ("inherit", "dimension"):
                    axis_base[key] = "inherit"
                elif v in ("none", "never"):
                    axis_base[key] = None
    for section in ("disposition", "meaning_anchor", "recall_aging"):
        usr = user_cfg.get(section)
        if not isinstance(usr, dict):
            continue
        for k, v in usr.items():
            if k not in base[section] or v is None:
                continue
            if k == "enabled":
                base[section][k] = bool(v)
            elif k == "weights" and isinstance(v, dict):
                # D-50：只认已知权重键，逐项校验非负；总和由代码表决定，不在这里归一
                w = dict(base[section].get("weights") or {})
                for wk in list(w):
                    if wk not in v:
                        continue
                    try:
                        fw = float(v[wk])
                    except (TypeError, ValueError):
                        continue
                    if fw >= 0.0:
                        w[wk] = fw
                base[section]["weights"] = w
            elif k in ("coefficient", "base", "cap"):
                # D-73：coefficient>0；base>1；cap>=1.0（1.0 = 不放大）
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                minimum = 0.0 if k == "coefficient" else 1.0
                if fv > minimum or (k == "cap" and fv >= 1.0):
                    base[section][k] = fv
            elif k in ("renew_max", "sleep_days", "legacy_renew_periods", "refresh_days"):
                try:
                    iv = int(v)
                except (TypeError, ValueError):
                    continue
                if iv >= 0:
                    base[section][k] = iv
            elif k == "surprise_bonus":
                # D-78：允许 0（关闭加分项），上限 1（不允许把 M 抬到失真）
                try:
                    sv = float(v)
                except (TypeError, ValueError):
                    continue
                if 0.0 <= sv <= 1.0:
                    base[section][k] = sv
            else:  # 分位比例
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                if 0.0 < fv < 1.0:
                    base[section][k] = fv
    # T-488 / §30.12（2026-12-03）：卡模式灰度总开关。
    # 兼容 dict（card_mode.enabled）与 bool（card_mode: true）两种写法。
    card_usr = user_cfg.get("card_mode")
    if isinstance(card_usr, dict):
        if isinstance(card_usr.get("enabled"), bool):
            base["card_mode"]["enabled"] = card_usr["enabled"]
    elif isinstance(card_usr, bool):
        base["card_mode"]["enabled"] = card_usr
    # 开关开 → type_axis_days 整表切 §30.12 分档表（延迟导入避免
    # config ↔ engine 模块加载期循环；与 _merge_cost_alert_config 同款）。
    if base["card_mode"]["enabled"]:
        from sgme.engine.ttl_policy import CARD_MODE_TYPE_AXIS_DAYS

        base["type_axis_days"] = dict(CARD_MODE_TYPE_AXIS_DAYS)
    return base


def _card_mode_flag(raw: object) -> bool:
    """解析 card_mode 配置值（dict.enabled / 裸 bool / 其它一律 False）。"""
    if isinstance(raw, dict):
        return raw.get("enabled") is True
    if isinstance(raw, bool):
        return raw
    return False


#: card_mode 磁盘读取缓存（仅未传 cfg 的低频路径用；mtime_ns+size 失效）。
_CARD_MODE_DISK_CACHE: dict[str, object] = {}


def card_mode_enabled(cfg: dict | None = None) -> bool:
    """读取卡模式灰度总开关 ``ttl.card_mode.enabled``（默认关，非法值按关）。

    - 传 ``cfg``（运行时配置）→ 直接读内存字典，零 I/O；
    - 不传 → 读 ``_runtime_config_path()`` 指向的 sgme.yaml（mtime_ns+size
      缓存，配置改写后下一次调用即生效）。供 route_rules / ttl_policy 这类
      拿不到 cfg 的判定层使用。
    """
    if isinstance(cfg, dict):
        return _card_mode_flag((cfg.get("ttl") or {}).get("card_mode"))
    try:
        path = _runtime_config_path()
        st = path.stat()
        fp = (str(path), st.st_mtime_ns, st.st_size)
        if _CARD_MODE_DISK_CACHE.get("fp") != fp:
            raw = _read_yaml(path)
            ttl_raw = raw.get("ttl") if isinstance(raw, dict) else None
            _CARD_MODE_DISK_CACHE["enabled"] = _card_mode_flag(
                (ttl_raw or {}).get("card_mode") if isinstance(ttl_raw, dict) else None
            )
            _CARD_MODE_DISK_CACHE["fp"] = fp
        return bool(_CARD_MODE_DISK_CACHE.get("enabled"))
    except Exception:  # noqa: BLE001——开关读取失败按关处理（绝不阻断判定）
        return False


def _read_yaml(path: Path) -> Any:
    """读取 YAML 文件并返回解析结果。"""
    if not path.exists():
        raise FileNotFoundError(f"配置文件不存在: {path}")
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_llm_config(
    path: Path | str | None = None,
    providers_path: Path | str | None = None,
) -> dict:
    """加载 LLM 降级链配置（v0.7 §13：llm.yaml 编排层 + providers.yaml 连接层合并）。

    返回字段：
      chains: dict[str, list[dict]]   # 各链 provider 列表（连接字段已注入）
      rules: dict                     # timeout/retries/budget/allowed_models

    合并规则：
      1. 读取 providers.yaml 建供应商连接表；文件缺失 → 原样返回（兼容旧内联结构）
      2. chains 节点按 provider 名注入连接字段（base_url/api_key_env/context_window 等）
      3. 节点内已显式字段优先（新旧格式可混用）
      4. 引用未知供应商且节点无内联 base_url → ValueError（rule 节点除外）
    """
    cfg_path = Path(path) if path else DEFAULT_LLM_CONFIG
    # T-142：未显式重定向（含测试 monkeypatch DEFAULT_LLM_CONFIG）时才考虑运行时覆盖目录。
    # 覆盖文件损坏/结构非法时回退包内默认，避免启动崩溃（NAS 旧布局遗留无效 llm.yaml 等）。
    if path is None and cfg_path == BUNDLE_LLM_CONFIG:
        ov = _config_overlay_dir() / "llm.yaml"
        if ov.exists() and ov.stat().st_size > 0:
            try:
                _ov = _read_yaml(ov)
                if isinstance(_ov, dict) and "chains" in _ov and "rules" in _ov:
                    cfg_path = ov
                else:
                    logger.warning("覆盖 llm.yaml 缺 chains/rules，回退包内默认: %s", ov)
            except Exception as e:
                logger.warning("覆盖 llm.yaml 读取失败，回退包内默认: %s (%s)", ov, e)
    def _build(cfg: Path) -> dict:
        """读取 + 合并供应商连接表 + 白名单校验；任一步 ValueError 由调用方决策。"""
        _raw = _read_yaml(cfg)
        if not isinstance(_raw, dict) or "chains" not in _raw or "rules" not in _raw:
            raise ValueError(f"LLM 配置缺失必要字段: {cfg}")
        # 供应商连接表（v0.7 §13.1）
        providers = load_providers_config(providers_path)
        if providers:
            for chain_name, nodes in _raw.get("chains", {}).items():
                if not isinstance(nodes, list):
                    continue
                for node in nodes:
                    if isinstance(node, dict):
                        _merge_provider_into_node(node, providers, chain_name)
            # T-43：连接表随配置保留（动态链构造 resolve_refinement_chain 用）
            _raw["providers"] = providers
        # 白名单校验：命中 deny_prefixes/deny_exact 的模型拒绝加载（铁律 #9）
        from sgme.llm.chain import validate_models

        validate_models(_raw)
        return _raw

    try:
        raw = _build(cfg_path)
    except ValueError as e:
        # T-142 后续（2026-09-04 生产实证）：覆盖层的历史 llm.yaml 可能引用
        # providers.yaml 中已移除的供应商（如 NAS 遗留 zhipu 单链），合并即抛错
        # → 服务启动崩溃 → 自动更新健康验证失败并回滚。
        # 覆盖层属用户可编辑数据，配置漂移不应导致服务不可用：降级为
        #「警告 + 回退包内默认」，保证与升级前行为一致。
        # 包内默认自身非法则照常抛出（属发布缺陷，必须暴露而非掩盖）。
        if cfg_path == BUNDLE_LLM_CONFIG:
            raise
        logger.warning(
            "覆盖 llm.yaml 与当前供应商表不兼容（%s），回退包内默认配置: %s -> %s",
            e,
            cfg_path,
            BUNDLE_LLM_CONFIG,
        )
        cfg_path = BUNDLE_LLM_CONFIG
        raw = _build(cfg_path)
    return raw


def load_providers_config(path: Path | str | None = None) -> dict:
    """加载 config/providers.yaml 供应商连接表（v0.7 §13.1/13.2）。

    返回 {provider_name: {连接字段...}}；文件缺失返回 {}（触发 llm.yaml 内联回退）。
    结构校验：必须含顶层 `providers` 字典，每个供应商节点必须含 base_url。
    """
    cfg_path = Path(path) if path else DEFAULT_PROVIDERS_CONFIG
    # T-142：未显式重定向时才考虑运行时覆盖目录（sentinel 守卫，测试 monkeypatch 不受影响）
    if path is None and cfg_path == BUNDLE_PROVIDERS_CONFIG:
        ov = _config_overlay_dir() / "providers.yaml"
        if ov.exists() and ov.stat().st_size > 0:
            try:
                _ov = _read_yaml(ov)
                if isinstance(_ov, dict) and isinstance(_ov.get("providers"), dict):
                    cfg_path = ov
                else:
                    logger.warning("覆盖 providers.yaml 缺 providers 段，回退包内默认: %s", ov)
            except Exception as e:
                logger.warning("覆盖 providers.yaml 读取失败，回退包内默认: %s (%s)", ov, e)
    if not cfg_path.exists():
        return {}
    raw = _read_yaml(cfg_path)
    if not isinstance(raw, dict) or not isinstance(raw.get("providers"), dict):
        raise ValueError(f"providers.yaml 格式错误: {cfg_path}")
    providers = raw["providers"]
    for name, p in providers.items():
        if not isinstance(p, dict):
            raise ValueError(f"供应商 {name!r} 配置必须是字典: {cfg_path}")
        if "base_url" not in p:
            raise ValueError(f"供应商 {name!r} 缺 base_url: {cfg_path}")
    return providers


def write_providers_config(providers: dict[str, dict], path: Path | str | None = None) -> Path:
    """写回 config/providers.yaml 供应商连接表（供应商管理页添删用）。

    - 密钥不落盘铁律：#10——本函数只落**连接字段**（含 api_key_env 环境变量名），
      调用方负责校验不得写入明文 key 值。
    - 用 ``yaml.safe_dump`` 落盘会丢失原有注释（项目仅依赖 pyyaml），
      作为管理功能取舍，写回前基于现值 merge。
    - **保留 embedding 段**（2026-08-13 修复）：providers.yaml 顶层除 ``providers``
      外还有 ``embedding`` 段（向量提供商，T-43）。写回时只覆盖 ``providers``，
      其余段原样保留，避免供应商管理操作抹掉向量配置。

    Args:
        providers: {provider_name: {连接字段...}}，须含 base_url。
        path: 目标文件；默认 DEFAULT_PROVIDERS_CONFIG。

    Returns:
        写入的文件路径。
    """
    # T-142：未重定向（含测试 monkeypatch DEFAULT_PROVIDERS_CONFIG）→ 写到可写覆盖目录，
    # 不写包内只读默认；读现有段优先覆盖目录，否则包内默认（保留 embedding 等其余段）
    if path is not None:
        cfg_path = Path(path)
    elif DEFAULT_PROVIDERS_CONFIG == BUNDLE_PROVIDERS_CONFIG:
        cfg_path = _config_overlay_dir() / "providers.yaml"
    else:
        cfg_path = Path(DEFAULT_PROVIDERS_CONFIG)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {"providers": providers}
    src = cfg_path if cfg_path.exists() else BUNDLE_PROVIDERS_CONFIG
    if src.exists():
        try:
            existing = _read_yaml(src)
            if isinstance(existing, dict):
                for k, v in existing.items():
                    if k != "providers":
                        data[k] = v
        except Exception:
            pass  # 文件损坏 → 仅写 providers（不丢主数据）
    for name, p in providers.items():
        if not isinstance(p, dict):
            raise ValueError(f"供应商 {name!r} 配置必须是字典: {cfg_path}")
        if "base_url" not in p:
            raise ValueError(f"供应商 {name!r} 缺 base_url: {cfg_path}")
    cfg_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False),
        encoding="utf-8",
    )
    logger.info("供应商连接表已落盘: %s（%s 个供应商）", cfg_path, len(providers))
    return cfg_path


# ---------- LLM 链编排字段白名单 ----------
# 连接字段（base_url/api_key_env/context_window/timeout_s/...）由 providers.yaml 注入，
# 写盘时剥离，防 WebUI 编辑把注入字段落盘（内联旧值会覆盖 providers.yaml 新值，
# 复发「降级链与 provider 不一致」）。rule 节点只含 provider+rule。
CHAIN_ORCH_FIELDS = {
    "provider", "model", "max_tokens", "extra_body", "sampling", "rule",
}


def _strip_chain_conn_fields(node: dict) -> dict:
    """剥离链节点连接字段，只留编排字段（与 load 注入语义对称）。"""
    return {k: v for k, v in node.items() if k in CHAIN_ORCH_FIELDS}


def write_llm_config(chains: dict[str, list[dict]], path: Path | str | None = None) -> Path:
    """写回 config/llm.yaml 降级链（T-44 降级链编辑用）。

    - 只覆盖顶层 ``chains`` 段；``rules`` 等其余段原样保留（避免管理操作抹掉链级参数）。
    - 密钥/连接字段不落 llm.yaml——链节点只存 provider 名 + 模型/采样等编排字段，
      连接信息由 providers.yaml 注入（与 load_llm_config 的合并语义对称）。
    - **写盘前剥离连接字段**（2026-08-14 修复）：入参节点可能已带 load 时注入的
      连接字段（WebUI 编辑链路传回），统一按 ``CHAIN_ORCH_FIELDS`` 白名单清洗，
      防止内联旧值覆盖 providers.yaml 的新配置。

    Args:
        chains: {chain_name: [节点...]}，每个节点须含 provider（rule 节点含 rule）。
        path: 目标文件；默认 DEFAULT_LLM_CONFIG。

    Returns:
        写入的文件路径。
    """
    # T-142：未重定向（含测试 monkeypatch DEFAULT_LLM_CONFIG）→ 写到可写覆盖目录，
    # 不写包内只读默认；读现有段优先覆盖目录，否则包内默认（保留 rules 等其余段）
    if path is not None:
        cfg_path = Path(path)
    elif DEFAULT_LLM_CONFIG == BUNDLE_LLM_CONFIG:
        cfg_path = _config_overlay_dir() / "llm.yaml"
    else:
        cfg_path = Path(DEFAULT_LLM_CONFIG)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {}
    src = cfg_path if cfg_path.exists() else BUNDLE_LLM_CONFIG
    if src.exists():
        try:
            existing = _read_yaml(src)
            if isinstance(existing, dict):
                data = existing
        except Exception:
            data = {}
    cleaned: dict[str, list[dict]] = {}
    for name, nodes in chains.items():
        if isinstance(nodes, list):
            cleaned[name] = [
                _strip_chain_conn_fields(n) if isinstance(n, dict) else n for n in nodes
            ]
        else:
            cleaned[name] = nodes
    data["chains"] = cleaned
    cfg_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False),
        encoding="utf-8",
    )
    logger.info("降级链已落盘: %s（链: %s）", cfg_path, sorted(cleaned.keys()))
    return cfg_path


def _merge_provider_into_node(node: dict, providers: dict, chain_name: str) -> None:
    """把供应商连接字段注入链节点（节点内联字段优先，向后兼容旧 llm.yaml）。

    - rule 节点（provider=rule，无连接需求）跳过
    - 供应商在表中 → 注入其全部连接字段（name 由节点 provider 字段承载，不重复）
    - 供应商不在表中：节点带内联 base_url → 保持原样；否则抛 ValueError
    """
    p_name = node.get("provider")
    if not p_name or p_name == "rule":
        return
    p = providers.get(p_name)
    if p is None:
        # 供应商表未定义：节点内联连接字段兜底（兼容旧 llm.yaml 内联结构）
        if "base_url" not in node:
            raise ValueError(
                f"链 {chain_name} 节点引用了未知供应商 {p_name!r}"
                "（providers.yaml 未定义且节点无内联 base_url）"
            )
        return
    for k, v in p.items():
        if k == "name":
            continue
        if k not in node:
            node[k] = v


def load_dimensions(path: Path | str | None = None) -> list[dict]:
    """加载维度注册表，返回维度列表。"""
    cfg_path = Path(path) if path else DEFAULT_DIMENSIONS_FILE
    raw = _read_yaml(cfg_path)
    if not isinstance(raw, dict) or "dimensions" not in raw:
        raise ValueError(f"维度注册表格式错误: {cfg_path}")
    dims = raw["dimensions"]
    if not isinstance(dims, list) or not dims:
        raise ValueError(f"维度注册表为空: {cfg_path}")
    return dims


def load_aliases(path: Path | str | None = None) -> dict[str, list[str]]:
    """加载别名表，返回 {dimension_id: [alias,...]}。"""
    cfg_path = Path(path) if path else DEFAULT_ALIASES_FILE
    raw = _read_yaml(cfg_path)
    if not isinstance(raw, dict) or "aliases" not in raw:
        raise ValueError(f"别名表格式错误: {cfg_path}")
    return raw["aliases"]


def load_term_aliases(path: Path | str | None = None) -> dict[str, str]:
    """加载检索术语别名表（ST-19），返回 {旧术语: 标准术语}。

    与 load_aliases（维度别名表）语义不同：本表是检索层查询端归一化用，
    键为旧术语（如 daemon / SGME Server），值为标准术语（如 gateway）。
    键值均须为字符串，否则抛 ValueError（防格式漂移）。
    """
    cfg_path = Path(path) if path else DEFAULT_TERM_ALIASES_FILE
    raw = _read_yaml(cfg_path)
    if not isinstance(raw, dict) or "term_aliases" not in raw:
        raise ValueError(f"检索术语别名表格式错误: {cfg_path}")
    aliases = raw["term_aliases"]
    if not isinstance(aliases, dict):
        raise ValueError(f"检索术语别名表须为字典: {cfg_path}")
    for k, v in aliases.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError(f"检索术语别名表键值须为字符串: {cfg_path} ({k!r} -> {v!r})")
    return aliases


def load_relations(path: Path | str | None = None) -> list[dict]:
    """加载关系类型注册表（T-14），返回关系类型列表。

    与维度注册表同模式；wiki_links.rel_type 枚举由此文件定义（注册表权威，
    DB 不做 CHECK 约束，支持热扩展）。
    """
    cfg_path = Path(path) if path else DEFAULT_RELATIONS_FILE
    raw = _read_yaml(cfg_path)
    if not isinstance(raw, dict) or "relations" not in raw:
        raise ValueError(f"关系注册表格式错误: {cfg_path}")
    rels = raw["relations"]
    if not isinstance(rels, list) or not rels:
        raise ValueError(f"关系注册表为空: {cfg_path}")
    return rels


def load_sgme_config(path: Path | str | None = None) -> dict:
    """加载主配置 sgme.yaml（L2 场景聚合阈值等）。

    文件缺失时返回 DEFAULT_SCENE_AGGREGATE_CONFIG 兜底（保证测试可在无 sgme.yaml 环境运行）。
    目前识别顶层 `scene_aggregate` 与 `search` 字段，其余字段忽略。
    """
    cfg_path = Path(path) if path else DEFAULT_SGME_CONFIG
    # T-142：覆盖目录（SGME_HOME/config 或 ~/.sgme/config）优先；缺失时回退包内默认模板，
    # 保证源码开发态 / 首次 wheel 安装读到与旧 repo/config/sgme.yaml 同内容的默认配置（零回归）
    if not path and not cfg_path.exists() and BUNDLE_SGME_CONFIG.exists():
        cfg_path = BUNDLE_SGME_CONFIG
    if not cfg_path.exists():
        return {
            "scene_aggregate": dict(DEFAULT_SCENE_AGGREGATE_CONFIG),
            "search": _merge_search_config(None),
            "backup": dict(DEFAULT_BACKUP_CONFIG),
            "l2_extraction": copy.deepcopy(DEFAULT_L2_EXTRACTION_CONFIG),
            "l3_adjudicate": dict(DEFAULT_L3_ADJUDICATE_CONFIG),
            "refine": _merge_refine_config(None),
            "server": dict(DEFAULT_SERVER_CONFIG),
            "dream": _merge_dream_config(None),
            "care": _merge_care_config(None),
            "role_metrics": _merge_role_metrics_config(None),
            "role_life": _merge_role_life_config(None),
            "update_check": dict(DEFAULT_UPDATE_CHECK_CONFIG),
            "scene_gc": _merge_scene_gc_config(None),
            "credentials": _merge_credentials_config(None),
            # T-461：wiki 段（ingest_roots 缺省空列表 = 拒文件导入）
            "wiki": _merge_wiki_config(None),
            # 2.1（WP1）：剪枝参数与注入分层预算（缺省 = 现行口径，零回归）
            "prune": _merge_prune_config(None),
            "memory": _merge_memory_config(None),
            # D-16/D-19：捕获过滤（think 块开关）
            "raw": _merge_raw_config(None),
        }
    raw = _read_yaml(cfg_path)
    if not isinstance(raw, dict):
        raise ValueError(f"sgme.yaml 格式错误: {cfg_path}")
    # 缺 scene_aggregate 段时用默认兜底
    if "scene_aggregate" not in raw or not isinstance(raw["scene_aggregate"], dict):
        raw["scene_aggregate"] = dict(DEFAULT_SCENE_AGGREGATE_CONFIG)
    else:
        # 合并默认值（保证缺字段时兜底）
        merged = dict(DEFAULT_SCENE_AGGREGATE_CONFIG)
        merged.update(raw["scene_aggregate"])
        raw["scene_aggregate"] = merged
    # search 段合并默认值
    raw["search"] = _merge_search_config(raw.get("search"))
    # backup 段合并默认值
    raw["backup"] = _merge_backup_config(raw.get("backup"))
    # l2_extraction 段合并默认值
    raw["l2_extraction"] = _merge_l2_extraction_config(raw.get("l2_extraction"))
    # l3_adjudicate 段合并默认值（T-25 候选池向量预筛）
    raw["l3_adjudicate"] = _merge_l3_adjudicate_config(raw.get("l3_adjudicate"))
    raw["l3"] = _merge_l3_config(raw.get("l3"))
    # refine 段合并默认值
    raw["refine"] = _merge_refine_config(raw.get("refine"))
    # server 段合并默认值（T-7 §6 限流阈值）
    raw["server"] = _merge_server_config(raw.get("server"))
    # dream 段合并默认值（0.8 ST-10 夜间整理）
    raw["dream"] = _merge_dream_config(raw.get("dream"))
    # care 段合并默认值（ST-25 角色层）
    raw["care"] = _merge_care_config(raw.get("care"))
    raw["role_metrics"] = _merge_role_metrics_config(raw.get("role_metrics"))
    # role_life 段合并默认值（2026-11-02 任务 B 角色离线生活）
    raw["role_life"] = _merge_role_life_config(raw.get("role_life"))
    # update_check 段合并默认值（ST-34 自动更新检测）
    raw["update_check"] = _merge_update_check_config(raw.get("update_check"))
    # scene_gc 段合并默认值（T-97 场景主动治理）
    raw["scene_gc"] = _merge_scene_gc_config(raw.get("scene_gc"))
    # credentials 段合并默认值（EP-11 凭据模块）
    raw["credentials"] = _merge_credentials_config(raw.get("credentials"))
    # T-461：wiki 段合并默认值（ingest_roots 缺省空列表）
    raw["wiki"] = _merge_wiki_config(raw.get("wiki"))
    # 2.1（WP1，2026-11-25）：prune 段（剪枝两处新行为）与 memory 段（注入分层预算）
    raw["prune"] = _merge_prune_config(raw.get("prune"))
    raw["memory"] = _merge_memory_config(raw.get("memory"))
    # D-16/D-19（2026-12-02）：raw 段（捕获过滤开关）
    raw["raw"] = _merge_raw_config(raw.get("raw"))
    return raw


def _merge_update_check_config(user_cfg: dict | None) -> dict:
    """合并 update_check 段默认值与用户配置。"""
    base = dict(DEFAULT_UPDATE_CHECK_CONFIG)
    if isinstance(user_cfg, dict):
        base.update({k: v for k, v in user_cfg.items() if v is not None})
    return base


def _merge_hot_reload_config(user_cfg: dict | None) -> dict:
    """合并 hot_reload 段（D-8）：enabled 只认 bool；interval_s 只认正数。

    非法值一律回落默认——热重载是旁路能力，配置写坏不得把服务打挂，也不得
    退化成 0 秒忙轮询。
    """
    base = dict(DEFAULT_HOT_RELOAD_CONFIG)
    if not isinstance(user_cfg, dict):
        return base
    if isinstance(user_cfg.get("enabled"), bool):
        base["enabled"] = user_cfg["enabled"]
    interval = user_cfg.get("interval_s")
    if isinstance(interval, (int, float)) and not isinstance(interval, bool) and interval > 0:
        base["interval_s"] = float(interval)
    return base



def _care_subvalue(subkey: str, value, default):
    """care 子字典单键合并：bool/int 做类型兜底，非法值回退默认。

    深合并的理由（T-374）：浅合并会把 `relation_state: {enabled: true}` 的
    `dry_run` / `max_chars` 整段吃掉，表现为「只改一个开关，其它默认值静默消失」。
    """
    if subkey in _CARE_BOOL_SUBKEYS:
        return value if isinstance(value, bool) else default
    if subkey in _CARE_INT_SUBKEYS:
        if isinstance(value, bool):
            return default
        try:
            iv = int(value)
        except (TypeError, ValueError):
            return default
        return iv if iv >= 0 else default
    if subkey in _CARE_LIST_SUBKEYS:
        # fail-closed（T-493）：类型/元素非法时返回哨兵，由 _merge_care_config
        # 统一置 roles_invalid + enabled=False，绝不回退成「空列表=全部角色」。
        if isinstance(value, (list, tuple)):
            cleaned: list[str] = []
            bad = False
            for x in value:
                if not isinstance(x, str):
                    bad = True
                    break
                t = x.strip().lower()
                if not t:
                    bad = True
                    break
                cleaned.append(t)
            if not bad:
                return cleaned
        logger.error("care.%s 配置非法（%r）：该开关将不生效", subkey, value)
        return _INVALID
    return value


def _merge_role_metrics_config(user_cfg: dict | None) -> dict:
    """合并 role_metrics 段（T-495）。只认 measure_model 子段，未知键不落运行期。"""
    base = {k: (dict(v) if isinstance(v, dict) else v)
            for k, v in DEFAULT_ROLE_METRICS_CONFIG.items()}
    if not isinstance(user_cfg, dict):
        return base
    mm = user_cfg.get("measure_model")
    if isinstance(mm, dict):
        cur = dict(base.get("measure_model") or {})
        for k in ("provider", "model"):
            v = mm.get(k)
            # 空串/纯空白不算有效覆盖：否则测量模型会被写成空串，_measure_llm_cfg
            # 判定 (prov and model) 为假 → 静默回退 refinement 云端链（基线失真）
            if isinstance(v, str) and v.strip():
                cur[k] = v.strip()
        v = mm.get("max_tokens")
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            cur["max_tokens"] = v
        base["measure_model"] = cur
    return base


def _merge_care_config(user_cfg: dict | None) -> dict:
    """合并 care 段默认值与用户配置（T-374：子字典深合并 + 类型兜底）。"""
    base = {
        k: (dict(v) if isinstance(v, dict) else v)
        for k, v in DEFAULT_CARE_CONFIG.items()
    }
    if not isinstance(user_cfg, dict):
        return base
    for k, v in user_cfg.items():
        if v is None:
            continue
        if k in _CARE_SUBDICT_KEYS:
            if not isinstance(v, dict):
                continue  # 整段类型非法 → 保留默认，不静默清空
            cur = dict(base.get(k) or {})
            for sk, sv in v.items():
                if sv is None:
                    continue
                cur[sk] = _care_subvalue(sk, sv, cur.get(sk))
            if cur.get("roles") is _INVALID:
                cur["roles"] = []          # 哨兵不外泄到运行期
                cur["roles_invalid"] = True
                cur["enabled"] = False     # fail-closed：该开关不生效
            base[k] = cur
        else:
            base[k] = v
    return base


def _merge_role_life_config(user_cfg: dict | None) -> dict:
    """合并 role_life 段默认值与用户配置（2026-11-02 任务 B）。

    数值字段做类型兜底：非法值（负数/非整数）回退默认——频率闸算错会把
    「每天 2 条」变成「每天 0 条或无限条」，属静默劣化，不如回默认。
    """
    base = dict(DEFAULT_ROLE_LIFE_CONFIG)
    if isinstance(user_cfg, dict):
        for k, v in user_cfg.items():
            if v is None:
                continue
            if k in ("enabled", "daily_stable"):
                base[k] = bool(v)
            elif k in ("daily_max", "lookback_days"):
                try:
                    iv = int(v)
                except (TypeError, ValueError):
                    continue
                if iv >= 0:
                    base[k] = iv
            else:
                base[k] = v
    return base


def _merge_credentials_config(user_cfg: dict | None) -> dict:
    """合并 credentials 段默认值与用户配置（EP-11；enabled 仅接受 bool，非法回退默认）。"""
    base = dict(DEFAULT_CREDENTIALS_CONFIG)
    if isinstance(user_cfg, dict):
        if isinstance(user_cfg.get("enabled"), bool):
            base["enabled"] = user_cfg["enabled"]
        mf = user_cfg.get("max_file_bytes")
        if isinstance(mf, int) and not isinstance(mf, bool) and mf > 0:
            base["max_file_bytes"] = mf
    return base


def _merge_wiki_config(user_cfg: dict | None) -> dict:
    """合并 wiki 段默认值与用户配置（T-461）。

    - enabled：仅接受 bool，非法回退默认 True；
    - ingest_roots：仅接受 list 中的非空字符串项；非法类型回退空列表
      （空列表语义 = 拒绝任意本地文件导入，安全侧失败）。
    """
    base = dict(DEFAULT_WIKI_CONFIG)
    base["ingest_roots"] = list(DEFAULT_WIKI_CONFIG["ingest_roots"])
    if not isinstance(user_cfg, dict):
        return base
    if isinstance(user_cfg.get("enabled"), bool):
        base["enabled"] = user_cfg["enabled"]
    roots = user_cfg.get("ingest_roots")
    if isinstance(roots, list):
        base["ingest_roots"] = [x.strip() for x in roots if isinstance(x, str) and x.strip()]
    return base


def _merge_search_config(user_cfg: dict | None) -> dict:
    """合并 search 段默认值与用户配置（深层 merge）。

    T-43：search.vector 缺 base_url/api_key_env 时从 providers.yaml 的
    embedding 段补默认（供应商设置里指定向量模型的位置；显式配置优先）。
    """
    base = {
        "vector": dict(DEFAULT_SEARCH_CONFIG["vector"]),
        "rrf": dict(DEFAULT_SEARCH_CONFIG["rrf"]),
        "graph": dict(DEFAULT_SEARCH_CONFIG["graph"]),
        "routing": dict(DEFAULT_SEARCH_CONFIG["routing"]),
        # 2.1（§7.3 C-4）：默认三源并检（memory/wiki/skills），顺序即拼装顺序
        "default_sources": list(DEFAULT_SEARCH_CONFIG["default_sources"]),
    }
    if not isinstance(user_cfg, dict):
        user_cfg = {}
    if isinstance(user_cfg.get("vector"), dict):
        base["vector"].update(user_cfg["vector"])
    if isinstance(user_cfg.get("rrf"), dict):
        base["rrf"].update(user_cfg["rrf"])
    if isinstance(user_cfg.get("graph"), dict):
        base["graph"].update(user_cfg["graph"])
    if isinstance(user_cfg.get("routing"), dict):
        base["routing"].update(user_cfg["routing"])
    # default_sources：非空字符串列表才接受；空列表/类型错 → 保持默认（三源全开）
    sources = user_cfg.get("default_sources")
    if isinstance(sources, list) and sources and all(isinstance(s, str) for s in sources):
        base["default_sources"] = [s.strip() for s in sources if s.strip()] or list(
            DEFAULT_SEARCH_CONFIG["default_sources"]
        )
    # embedding 段兜底（providers.yaml）：search.vector.provider 引用优先，
    # 否则缺连接字段时取默认（volc-plan）补
    if not base["vector"].get("base_url") or not base["vector"].get("api_key_env"):
        try:
            provider_ref = (user_cfg.get("vector") or {}).get("provider") or "volc-plan"
            emb = _load_embedding_config(provider_ref)
            if emb:
                base["vector"].setdefault("base_url", emb.get("base_url"))
                base["vector"].setdefault("api_key_env", emb.get("api_key_env"))
                base["vector"].setdefault("model", emb.get("default_model") or base["vector"]["model"])
        except Exception:
            pass  # providers.yaml 缺失/格式问题 → 保持现状（向后兼容）
    return base


def load_embeddings_config(path: Path | str | None = None) -> dict:
    """读 providers.yaml 顶层 embedding 段（向量提供商，T-43）。

    返回 {provider_name: {连接字段...}}；文件缺失 / 无 embedding 段 → {}。
    供向量模型管理（WebUI T-43）读取全部向量提供商；密钥只复制环境变量名引用（铁律 #10）。
    """
    cfg_path = Path(path) if path else DEFAULT_PROVIDERS_CONFIG
    if not cfg_path.exists():
        return {}
    raw = _read_yaml(cfg_path)
    emb = (raw or {}).get("embedding") or {}
    if not isinstance(emb, dict):
        return {}
    return {k: v for k, v in emb.items() if isinstance(v, dict)}


def _load_embedding_config(provider: str = "volc-plan") -> dict:
    """读 providers.yaml 顶层 embedding 段的指定提供商（向量，T-43）。

    provider 不存在 → {}（调用方保持现状）；密钥只复制环境变量名引用（铁律 #10）。
    """
    return load_embeddings_config().get(provider, {})


def _merge_l2_extraction_config(user_cfg: dict | None) -> dict:
    """合并 l2_extraction 段默认值与用户配置（分块参数 + 上下文配平）。"""
    base = copy.deepcopy(DEFAULT_L2_EXTRACTION_CONFIG)
    if not isinstance(user_cfg, dict):
        return base
    for k in ("chunk_size", "overlap"):
        if k in user_cfg and isinstance(user_cfg[k], int) and user_cfg[k] > 0:
            base[k] = user_cfg[k]
    # T-447①：context_fit 逐键校验（非法值退回默认，不静默放行错配置）
    cf = user_cfg.get("context_fit")
    if isinstance(cf, dict):
        dst = base["context_fit"]
        if isinstance(cf.get("enabled"), bool):
            dst["enabled"] = cf["enabled"]
        for key, minimum in (("min_chunk_size", 200), ("safety_tokens", 0)):
            val = cf.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= minimum:
                dst[key] = val
        ratio = cf.get("chars_per_token")
        if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and ratio > 0:
            dst["chars_per_token"] = float(ratio)
    return base


def _merge_l3_adjudicate_config(user_cfg: dict | None) -> dict:
    """合并 l3_adjudicate 段默认值与用户配置（候选池预筛 T-25；语义边 T-135；近似查重 F1；候选字段裁剪 B1'）。

    校验原则：**非法值一律退回默认**（不静默放行错配置）——preset 只认 `full`/`minimal`，
    开关只认 bool，`updated_at_format` 只认 `iso`/`date`。
    """
    base = {
        "prescreen": dict(DEFAULT_L3_ADJUDICATE_CONFIG["prescreen"]),
        # 候选召回补强（2026-11-30）：嵌套 dict 需逐层拷贝，防可变默认共享
        "candidate_recall": {
            "vector_neighbors": dict(
                DEFAULT_L3_ADJUDICATE_CONFIG["candidate_recall"]["vector_neighbors"]
            ),
        },
        "semantic_edges": dict(DEFAULT_L3_ADJUDICATE_CONFIG["semantic_edges"]),
        # dict() 浅拷贝防可变默认共享（near_dup 内层暂为标量，与 prescreen 同款）
        "near_dup": dict(DEFAULT_L3_ADJUDICATE_CONFIG["near_dup"]),
        # D21-22：PENDING_EVIDENCE 超期处置（低权 / 丢弃）
        "pending_evidence": dict(DEFAULT_L3_ADJUDICATE_CONFIG["pending_evidence"]),
        "candidate_fields": dict(DEFAULT_L3_ADJUDICATE_CONFIG["candidate_fields"]),
        "candidate_dedup": dict(DEFAULT_L3_ADJUDICATE_CONFIG["candidate_dedup"]),
        # T-295（B3b）：union / sum 二值，非法值退回默认
        "packing_estimate_mode": DEFAULT_L3_ADJUDICATE_CONFIG["packing_estimate_mode"],
    }
    if not isinstance(user_cfg, dict):
        return base
    pem = user_cfg.get("packing_estimate_mode")
    if pem in ("union", "sum"):
        base["packing_estimate_mode"] = pem
    cf = user_cfg.get("candidate_fields")
    if isinstance(cf, dict):
        tgt = base["candidate_fields"]
        if cf.get("preset") in ("full", "minimal"):
            tgt["preset"] = cf["preset"]
        for k in ("show_dimensions", "show_memory_type", "show_priority"):
            if isinstance(cf.get(k), bool):
                tgt[k] = cf[k]
        if cf.get("updated_at_format") in ("iso", "date"):
            tgt["updated_at_format"] = cf["updated_at_format"]
    ps = user_cfg.get("prescreen")
    if isinstance(ps, dict):
        for k in ("enabled", "vector_top_k", "dimension_top_n", "fallback"):
            if k in ps:
                base["prescreen"][k] = ps[k]
    cr = user_cfg.get("candidate_recall")
    if isinstance(cr, dict):
        vn = cr.get("vector_neighbors")
        if isinstance(vn, dict):
            tgt = base["candidate_recall"]["vector_neighbors"]
            if isinstance(vn.get("enabled"), bool):
                tgt["enabled"] = vn["enabled"]
            top_n = vn.get("top_n")
            if (isinstance(top_n, int) and not isinstance(top_n, bool)
                    and 1 <= top_n <= 50):
                tgt["top_n"] = top_n
            min_sim = vn.get("min_similarity")
            if (isinstance(min_sim, (int, float)) and not isinstance(min_sim, bool)
                    and 0.0 <= float(min_sim) <= 1.0):
                tgt["min_similarity"] = float(min_sim)
    se = user_cfg.get("semantic_edges")
    if isinstance(se, dict):
        for k in ("enabled", "min_weight"):
            if k in se:
                base["semantic_edges"][k] = se[k]
    nd = user_cfg.get("near_dup")
    if isinstance(nd, dict):
        for k in ("enabled", "threshold", "gray_zone", "auto_discard"):
            if k in nd:
                base["near_dup"][k] = nd[k]

    # D21-22：PENDING_EVIDENCE 超期处置（只认 low_weight / discard；优先级 0-100）
    pe = user_cfg.get("pending_evidence")
    if isinstance(pe, dict):
        tgt = base["pending_evidence"]
        if pe.get("expire_action") in ("low_weight", "discard"):
            tgt["expire_action"] = pe["expire_action"]
        prio = pe.get("low_weight_priority")
        if isinstance(prio, int) and not isinstance(prio, bool) and 0 <= prio <= 100:
            tgt["low_weight_priority"] = prio

    cd = user_cfg.get("candidate_dedup")
    if isinstance(cd, dict) and isinstance(cd.get("enabled"), bool):
        base["candidate_dedup"]["enabled"] = cd["enabled"]
    return base


def _merge_agent_scope_config(user_cfg: dict | None) -> dict:
    """合并 agent_scope 段默认值（T-140：多 Agent 隔离；默认关=灰度全通）。"""
    base = {"enabled": DEFAULT_AGENT_SCOPE_CONFIG["enabled"]}
    if isinstance(user_cfg, dict) and "enabled" in user_cfg:
        base["enabled"] = bool(user_cfg["enabled"])
    return base


def _merge_guardrail_config(user_cfg: dict | None) -> dict:
    """合并 guardrail 段默认值（T-139：敏感信息过滤层；默认关=灰度安全）。"""
    base = {
        "enabled": DEFAULT_GUARDRAIL_CONFIG["enabled"],
        "write_mode": DEFAULT_GUARDRAIL_CONFIG["write_mode"],
        "read_mode": DEFAULT_GUARDRAIL_CONFIG["read_mode"],
        "llm_fallback": dict(DEFAULT_GUARDRAIL_CONFIG["llm_fallback"]),
    }
    if not isinstance(user_cfg, dict):
        return base
    for k in ("enabled", "write_mode", "read_mode"):
        if k in user_cfg:
            base[k] = user_cfg[k]
    lf = user_cfg.get("llm_fallback")
    if isinstance(lf, dict) and "enabled" in lf:
        base["llm_fallback"]["enabled"] = lf["enabled"]
    return base


def _normalize_llm_override(raw: object) -> dict | None:
    """把用户填的 llm_override 归一化；非法形态返回 None（调用方丢弃该键）。

    2026-11-06 抽成公共函数：此前只有启动加载路径校验它，而更新接口的
    白名单根本不收这个键 → 接口写 max_tokens 被静默丢弃（实测 16384 改不动）。
    """
    if not isinstance(raw, dict):
        return None
    provider = raw.get("provider")
    model = raw.get("model")
    if not (isinstance(provider, str) and provider.strip() and isinstance(model, str) and model.strip()):
        return None
    merged: dict[str, object] = {"provider": provider.strip(), "model": model.strip()}
    max_tokens = raw.get("max_tokens")
    if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens > 0:
        merged["max_tokens"] = max_tokens
    return merged


def _merge_refine_config(user_cfg: dict | None) -> dict:
    """合并 refine 段默认值与用户配置（提炼调度）。

    llm_override（T-43 防劫持：显式指定优先于 agent_model 声明）2026-08-29 起
    参与合并——此前该键被静默丢弃，sgme.yaml 里的专用提炼 LLM 从未生效（B121）。
    """
    base = dict(DEFAULT_REFINE_CONFIG)
    if not isinstance(user_cfg, dict):
        return base
    if isinstance(user_cfg.get("paused"), bool):
        base["paused"] = user_cfg["paused"]
    if isinstance(user_cfg.get("routing_enabled"), bool):
        base["routing_enabled"] = user_cfg["routing_enabled"]
    if isinstance(user_cfg.get("refine_on_append"), bool):
        base["refine_on_append"] = user_cfg["refine_on_append"]
    bs = user_cfg.get("batch_scan")
    if isinstance(bs, dict):
        if isinstance(bs.get("enabled"), bool):
            base["batch_scan"]["enabled"] = bs["enabled"]
        if isinstance(bs.get("interval_min"), int) and bs["interval_min"] > 0:
            base["batch_scan"]["interval_min"] = bs["interval_min"]
    ov = _normalize_llm_override(user_cfg.get("llm_override"))
    if ov is not None:
        base["llm_override"] = ov
    # A 组规则层（2026-11-28）：route_guard 段此前不在合并白名单里——写了也会被静默
    # 丢弃（与 B121 llm_override 同类缺陷）。这里显式透传 mode 与三规则开关。
    _rd = user_cfg.get("route_derive")
    if isinstance(_rd, dict):
        _m = str(_rd.get("mode") or "").strip().lower()
        if _m in ("off", "shadow", "enforce"):
            base["route_derive"]["mode"] = _m
    _rg = user_cfg.get("route_guard")
    if isinstance(_rg, dict):
        mode = str(_rg.get("mode") or "").strip().lower()
        if mode in ("off", "shadow", "enforce"):
            base["route_guard"]["mode"] = mode
        rules = _rg.get("rules")
        if isinstance(rules, dict):
            for name, val in rules.items():
                if name in base["route_guard"]["rules"] and isinstance(val, bool):
                    base["route_guard"]["rules"][name] = val
    # 2026-11-05（收尾 E3/E4 + 口径补漏）：以下键此前**从未参与合并**——sgme.yaml 里
    # 显式写了也会被静默丢弃（与 B121 llm_override 同类缺陷）。一并透传：
    #   max_chunk_failure_ratio（≥0 浮点）、chunk_retry_times（≥0 整数）、
    #   chunk_retry_backoff_s（≥0 数值）、max_file_attempts（≥1 整数）、
    #   max_file_bytes（≥0 整数，0 = 关闭体积闸）。
    ratio = user_cfg.get("max_chunk_failure_ratio")
    if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and ratio >= 0:
        base["max_chunk_failure_ratio"] = float(ratio)
    times = user_cfg.get("chunk_retry_times")
    if isinstance(times, int) and not isinstance(times, bool) and times >= 0:
        base["chunk_retry_times"] = times
    backoff = user_cfg.get("chunk_retry_backoff_s")
    if isinstance(backoff, (int, float)) and not isinstance(backoff, bool) and backoff >= 0:
        base["chunk_retry_backoff_s"] = float(backoff)
    attempts = user_cfg.get("max_file_attempts")
    if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 1:
        base["max_file_attempts"] = attempts
    fsize = user_cfg.get("max_file_bytes")
    if isinstance(fsize, int) and not isinstance(fsize, bool) and fsize >= 0:
        base["max_file_bytes"] = fsize
    # D-80（2026-11-06）：块级成本治理键（此前不在合并表 → sgme.yaml 里写了也会被
    # 静默丢弃，与 B121 llm_override / 2026-11-05 那批同款缺陷）。布尔与整数分开校。
    for key in ("chunk_cache_enabled", "chunk_cache_store_empty", "chunk_replay_enabled"):
        val = user_cfg.get(key)
        if isinstance(val, bool):
            base[key] = val
    for key, minimum in (
        ("chunk_cache_ttl_days", 0),
        ("chunk_cache_max_rows", 0),
        ("chunk_replay_max_failures", 1),
        ("chunk_replay_max_attempts", 1),
        ("append_debounce_s", 0),
        ("append_min_new_messages", 0),
    ):
        val = user_cfg.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= minimum:
            base[key] = val
    # T-448④（2026-11-26）：队列积压告警阈值（check_heartbeat 消费；
    # 不在合并表 → sgme.yaml 里写了也会被静默丢弃，同 B121 系列缺陷）
    q_thr = user_cfg.get("queue_alert_threshold")
    if isinstance(q_thr, int) and not isinstance(q_thr, bool) and q_thr >= 1:
        base["queue_alert_threshold"] = q_thr
    # T-503（2026-12-09）：单条硬切段。修复类开关 → fail-closed 方向反转：
    # 非法值**保持默认 True**（修复继续生效）并打 ERROR，绝不退回 False（= 回到 400 事故行为）。
    # base 是浅拷贝，嵌套 dict 先 deepcopy 再改（同 research_pass 先例）。
    hs = user_cfg.get("hard_split")
    if isinstance(hs, dict):
        dst_hs = copy.deepcopy(base["hard_split"])
        en = hs.get("enabled")
        if isinstance(en, bool):
            dst_hs["enabled"] = en
        elif en is not None:
            logger.error("refine.hard_split.enabled 非法（%r）→ 保持默认 True", en)
        ov = hs.get("overhead_chars")
        if isinstance(ov, int) and not isinstance(ov, bool) and ov >= 0:
            dst_hs["overhead_chars"] = ov
        elif ov is not None:
            logger.error("refine.hard_split.overhead_chars 非法（%r）→ 保持默认 200", ov)
        base["hard_split"] = dst_hs
    elif hs is not None:
        logger.error("refine.hard_split 应为 dict（得到 %s）→ 保持默认 True", type(hs).__name__)
    # T-439（2026-12-02）：调研类会话二次提取灰度段。新嵌套段不在合并白名单 →
    # sgme.yaml 里写了也会被静默丢弃（B121 系列同款缺陷）。逐键透传 + 范围校验；
    # base 是浅拷贝，嵌套 dict 先 deepcopy 再改，避免污染模块级默认值。
    rp = user_cfg.get("research_pass")
    if isinstance(rp, dict):
        dst_rp = copy.deepcopy(base["research_pass"])
        if isinstance(rp.get("enabled"), bool):
            dst_rp["enabled"] = rp["enabled"]
        for key, minimum in (("min_chars", 1), ("max_pages", 1)):
            val = rp.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= minimum:
                dst_rp[key] = val
        conf = rp.get("confidence_threshold")
        if (isinstance(conf, (int, float)) and not isinstance(conf, bool)
                and 0.0 <= float(conf) <= 1.0):
            dst_rp["confidence_threshold"] = float(conf)
        base["research_pass"] = dst_rp
    # 卡片化写入契约开关（§30.5，2026-12-02）：与 research_pass 同款的嵌套灰度段。
    # 只在显式 enabled=true 时开启；缺省/非法值一律 false（旧 v029 路径零变化）。
    cc = user_cfg.get("card_contract")
    if isinstance(cc, dict):
        dst_cc = copy.deepcopy(base["card_contract"])
        if isinstance(cc.get("enabled"), bool):
            dst_cc["enabled"] = cc["enabled"]
        # T-509⑤：nominations 落库开关（默认关）；非法/缺省值一律保持默认 False，
        # 绝不因配置写错而把落库静默打开（fail-closed）。
        if isinstance(cc.get("persist_nominations"), bool):
            dst_cc["persist_nominations"] = cc["persist_nominations"]
        # 2026-12-14（G2 冒烟发现）：卡片通道此前**只能**用代码常量 CARD_CONTRACT_PROMPT_VERSION，
        # 配置里的 local_model.prompt_version 对它零作用——v033/v035/v036 根本无法灰度上线。
        # 这里放一个显式覆盖口：空串/缺省 = 继续用代码钉版（旧行为零变化）。
        if isinstance(cc.get("prompt_version"), str):
            dst_cc["prompt_version"] = cc["prompt_version"].strip()
        base["card_contract"] = dst_cc
    # 项目卡自动写入开关（D-100 / T-516 C2，2026-12-10）：与 card_contract 同款嵌套灰度段。
    # 缺段/非法值一律按默认（关），不静默沿用用户乱写的值。
    pc = user_cfg.get("project_card")
    if isinstance(pc, dict):
        dst_pc = copy.deepcopy(base["project_card"])
        if isinstance(pc.get("enabled"), bool):
            dst_pc["enabled"] = pc["enabled"]
        raw_limit = pc.get("max_patches_per_file")
        if (isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
                and raw_limit >= 1):
            dst_pc["max_patches_per_file"] = raw_limit
        base["project_card"] = dst_pc
    # 本地提炼档（2026-11-29，P1 内容零出本机）：新段不在合并白名单 → sgme.yaml 里
    # 写了也会被静默丢弃（B121 系列同款缺陷）。逐键显式透传 + 类型校验。
    # ⚠️ base 是 `dict(DEFAULT_REFINE_CONFIG)` 浅拷贝——嵌套字典与模块级默认值共享，
    # 原地改会污染进程内后续所有加载（batch_scan/route_guard 已存在同款隐患）；
    # 本段先 deepcopy 再改，不落这个坑。
    lm = user_cfg.get("local_model")
    if isinstance(lm, dict):
        dst = copy.deepcopy(base["local_model"])
        if isinstance(lm.get("enabled"), bool):
            dst["enabled"] = lm["enabled"]
        for key in ("provider", "model", "prompt_version"):
            val = lm.get(key)
            if isinstance(val, str):
                dst[key] = val.strip()
        for key, minimum in (("chunk_size", 200), ("max_tokens", 256)):
            val = lm.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= minimum:
                dst[key] = val
        # T-447②（2026-12-02）：思考预算动态策略。新嵌套段不在合并白名单 →
        # sgme.yaml 里写了也会被静默丢弃（B121 系列同款缺陷），逐键显式透传。
        # 约束：min ≤ max；max_tokens_reserve ≥ 0 且 < max_tokens（否则正文零预算）。
        tb = lm.get("thinking_budget")
        if isinstance(tb, dict):
            dst_tb = dict(dst["thinking_budget"])
            if isinstance(tb.get("enabled"), bool):
                dst_tb["enabled"] = tb["enabled"]
            for key, minimum in (("min", 0), ("max", 1), ("max_tokens_reserve", 0)):
                val = tb.get(key)
                if isinstance(val, int) and not isinstance(val, bool) and val >= minimum:
                    dst_tb[key] = val
            ratio = tb.get("chars_per_token")
            if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and ratio > 0:
                dst_tb["chars_per_token"] = float(ratio)
            if dst_tb["min"] > dst_tb["max"]:
                dst_tb["min"] = dst["thinking_budget"]["min"]
                dst_tb["max"] = dst["thinking_budget"]["max"]
            if dst_tb["max_tokens_reserve"] >= dst["max_tokens"]:
                dst_tb["max_tokens_reserve"] = dst["thinking_budget"]["max_tokens_reserve"]
            dst["thinking_budget"] = dst_tb
        # 缺口三（2026-11-30）：本地档空结果最多问几次。有效范围 1..3（>3 无意义：
        # 解析重试循环上限就是 3）；非法/越界 → 保持默认 3（零行为变化）。
        lr = lm.get("l1_max_retries")
        if isinstance(lr, int) and not isinstance(lr, bool) and 1 <= lr <= 3:
            dst["l1_max_retries"] = lr
        # 2026-11-30：空块回退云端的有界重试预算。有效范围 1..3（与云端链自身
        # 重试预算同量级）；非法/越界 → 保持默认 3（零行为变化）。开关关闭时
        # 该值不产生任何调用。
        fma = lm.get("fallback_max_attempts")
        if isinstance(fma, int) and not isinstance(fma, bool) and 1 <= fma <= 3:
            dst["fallback_max_attempts"] = fma
        # 2026-11-30：空结果/解析失败块回退云端开关（默认 false = 零行为变化）。
        # 只认布尔；字符串 "true" / 数字等一律回落默认 false——回退会让内容出
        # 本机，非法配置绝不能把隐私口径「猜」成开。
        fb = lm.get("fallback_on_empty")
        if isinstance(fb, bool):
            dst["fallback_on_empty"] = fb
        l3 = lm.get("l3")
        if isinstance(l3, dict):
            if isinstance(l3.get("enabled"), bool):
                dst["l3"]["enabled"] = l3["enabled"]
            if isinstance(l3.get("soft_skip"), bool):
                dst["l3"]["soft_skip"] = l3["soft_skip"]
            cnt = l3.get("max_write_per_batch")
            if isinstance(cnt, int) and not isinstance(cnt, bool) and cnt >= 1:
                dst["l3"]["max_write_per_batch"] = cnt
            wp = l3.get("write_preconditions")
            if isinstance(wp, dict):
                if isinstance(wp.get("enabled"), bool):
                    dst["l3"]["write_preconditions"]["enabled"] = wp["enabled"]
                thr = wp.get("threshold")
                if (isinstance(thr, (int, float)) and not isinstance(thr, bool)
                        and 0.0 <= float(thr) <= 1.0):
                    dst["l3"]["write_preconditions"]["threshold"] = float(thr)
                # 本地档专用相似度阈值（2026-11-30，D-95 补丁）：
                # 未配 / 显式 null / 非法值一律保持 None（运行期回落 threshold，
                # 现行为零回归）；仅 0.30–0.95 的数值生效。
                # 注意 bool 是 int 子类，显式排除——True 不能被当成 1.0 写入。
                lt = wp.get("local_threshold")
                if lt is None:
                    dst["l3"]["write_preconditions"]["local_threshold"] = None
                elif (isinstance(lt, (int, float)) and not isinstance(lt, bool)
                        and LOCAL_L3_THRESHOLD_MIN <= float(lt) <= LOCAL_L3_THRESHOLD_MAX):
                    dst["l3"]["write_preconditions"]["local_threshold"] = float(lt)
                else:
                    dst["l3"]["write_preconditions"]["local_threshold"] = None
                    logger.warning(
                        "local_model.l3.write_preconditions.local_threshold=%r 非法"
                        "（需 %s–%s 数值）→ 回落 threshold",
                        lt, LOCAL_L3_THRESHOLD_MIN, LOCAL_L3_THRESHOLD_MAX,
                    )
                # 维度逃生门（2026-11-30）：未配 / 显式 null / 非法值一律 None
                # （不启用，维度必须交集——现行为零回归）；仅 0.50–0.99 数值生效。
                # bool 是 int 子类，显式排除（True 不能被当成 1.0）。
                des = wp.get("dimension_escape_similarity")
                if des is None:
                    dst["l3"]["write_preconditions"]["dimension_escape_similarity"] = None
                elif (isinstance(des, (int, float)) and not isinstance(des, bool)
                        and LOCAL_L3_DIMENSION_ESCAPE_MIN <= float(des)
                        <= LOCAL_L3_DIMENSION_ESCAPE_MAX):
                    dst["l3"]["write_preconditions"]["dimension_escape_similarity"] = float(des)
                else:
                    dst["l3"]["write_preconditions"]["dimension_escape_similarity"] = None
                    logger.warning(
                        "local_model.l3.write_preconditions.dimension_escape_similarity=%r 非法"
                        "（需 %s–%s 数值）→ 不启用逃生门（维度必须交集）",
                        des, LOCAL_L3_DIMENSION_ESCAPE_MIN, LOCAL_L3_DIMENSION_ESCAPE_MAX,
                    )
                # merge 逐候选裁决（2026-11-30）：只认布尔；字符串/数字/其它一律
                # 回落默认 false（= 整条降级，零行为变化）。不接受 "true" 这类
                # 宽松解析——它会静默改变不可逆的归档范围。
                mpc = wp.get("merge_per_candidate")
                if isinstance(mpc, bool):
                    dst["l3"]["write_preconditions"]["merge_per_candidate"] = mpc
        # wiki 自进化本地档（2026-11-30，第三个出网节点）：与 l3 段同款逐键透传。
        # 不在合并白名单 → sgme.yaml / config_update 写的 evolve.enabled 会被静默丢弃。
        ev = lm.get("evolve")
        if isinstance(ev, dict) and isinstance(ev.get("enabled"), bool):
            dst["evolve"]["enabled"] = ev["enabled"]
        base["local_model"] = dst
    return base


def _merge_dream_config(user_cfg: dict | None) -> dict:
    """合并 dream 段默认值与用户配置（0.8 ST-10 夜间整理）。

    类型校验规则：
    - enabled / ttl_mark：必须 bool，否则回退默认
    - schedule：str（可为空串 = 不自动只手动）；非法类型回退默认
    - max_files / archive_days：正整数，否则回退默认
    - report_dir：str，否则回退默认
    """
    base: dict[str, Any] = dict(DEFAULT_DREAM_CONFIG)
    if not isinstance(user_cfg, dict):
        return base
    if isinstance(user_cfg.get("enabled"), bool):
        base["enabled"] = user_cfg["enabled"]
    if isinstance(user_cfg.get("schedule"), str):
        base["schedule"] = user_cfg["schedule"]
    if isinstance(user_cfg.get("max_files"), int) and user_cfg["max_files"] > 0:
        base["max_files"] = user_cfg["max_files"]
    if isinstance(user_cfg.get("ttl_mark"), bool):
        base["ttl_mark"] = user_cfg["ttl_mark"]
    if isinstance(user_cfg.get("archive_days"), int) and user_cfg["archive_days"] > 0:
        base["archive_days"] = user_cfg["archive_days"]
    if isinstance(user_cfg.get("report_dir"), str) and user_cfg["report_dir"].strip():
        base["report_dir"] = user_cfg["report_dir"]
    if isinstance(user_cfg.get("purge_expired"), bool):
        base["purge_expired"] = user_cfg["purge_expired"]
    if (
        isinstance(user_cfg.get("sediment_retention_days"), int)
        and not isinstance(user_cfg.get("sediment_retention_days"), bool)
        and user_cfg["sediment_retention_days"] > 0
    ):
        base["sediment_retention_days"] = user_cfg["sediment_retention_days"]
    # T-519（2026-12-13）：auto_resolve.enabled 只认 bool；嵌套 dict 先拷贝再落，
    # 否则会改到模块级 DEFAULT_DREAM_CONFIG 本身（浅拷贝陷阱）。
    _ar = user_cfg.get("auto_resolve")
    if isinstance(_ar, dict) and isinstance(_ar.get("enabled"), bool):
        _dst = dict(base.get("auto_resolve") or {})
        _dst["enabled"] = _ar["enabled"]
        base["auto_resolve"] = _dst
    # T-521：技能自动晋升灰度（enabled 只认 bool；max_skills 只认正整数）
    _sv = user_cfg.get("skill_verified")
    if isinstance(_sv, dict):
        _sdst = dict(base.get("skill_verified") or {})
        if isinstance(_sv.get("enabled"), bool):
            _sdst["enabled"] = _sv["enabled"]
        _ms = _sv.get("max_skills")
        if isinstance(_ms, int) and not isinstance(_ms, bool) and _ms > 0:
            _sdst["max_skills"] = _ms
        base["skill_verified"] = _sdst
    return base


def _merge_backup_config(user_cfg: dict | None) -> dict:
    """合并 backup 段默认值与用户配置（0.8 方案 B 每日自动备份）。

    类型校验规则：
    - enabled：必须 bool，否则回退默认
    - schedule：str（可为空串 = 不自动只手动）；非法类型回退默认
    - level：str 且 in (incremental/full/monthly)，否则回退默认
    - dir / remote_dir：str（remote_dir 空 = 跳过异地）
    - keep_full：正整数，否则回退默认

    T-228（M-1）：键名统一为 ``dir``（默认值/文档/写白名单口径）——此处
    曾误读 ``dest_dir``，用户写的 ``backup.dir`` 被静默丢弃（回落默认）。
    """
    base = dict(DEFAULT_BACKUP_CONFIG)
    if not isinstance(user_cfg, dict):
        return base
    if isinstance(user_cfg.get("enabled"), bool):
        base["enabled"] = user_cfg["enabled"]
    if isinstance(user_cfg.get("schedule"), str):
        base["schedule"] = user_cfg["schedule"]
    if isinstance(user_cfg.get("level"), str) and user_cfg["level"] in (
        "incremental",
        "full",
        "monthly",
    ):
        base["level"] = user_cfg["level"]
    if isinstance(user_cfg.get("dir"), str) and user_cfg["dir"].strip():
        base["dir"] = user_cfg["dir"]
    if isinstance(user_cfg.get("remote_dir"), str):
        base["remote_dir"] = user_cfg["remote_dir"]
    if isinstance(user_cfg.get("keep_full"), int) and user_cfg["keep_full"] > 0:
        base["keep_full"] = user_cfg["keep_full"]
    return base


def _merge_server_config(user_cfg: dict | None) -> dict:
    """合并 server 段默认值与用户配置（T-7 §6 限流阈值 + F-1 CORS 白名单）。

    ``rate_limit_per_min`` 必须为非负整数；非法值（负数/非整数/缺失）回退默认 120。
    ``cors_origins``（F-1，2026-09-24；T-465 收紧）只接受非空字符串列表；非法项过滤，
    非法类型（非 list）回退默认空表（空表 = 不放行任何跨源来源；WebUI 同源无需 CORS）。

    T-257（ST-55）：§2.7 安全加固键全量纳入校验——
    - 数值键（*_per_min/*_sec/keep_days/max_body_bytes）：非负整数，否则回退默认；
      bool 是 int 子类，显式排除（True 不能冒充 1 秒/1 分钟）。
    - ``ban_escalation``：仅接受 bool；非 bool 回退默认 True。
    - ``trusted_proxies``：list 才采纳；经 net_guard.parse_trusted_proxies 复析，
      过滤前后条数差 >0 打 WARNING（CIDR 非法项对用户可见）；非 list 回退默认空表。
    - ``llm_route_limits`` / ``llm_mcp_tool_limits``：{str key: 非负 int} 结构，
      非法项（非 dict / key 非 str / 值为负数、非 int、bool）逐项丢弃，全空回退默认表；
      子集合并——用户只写部分路由时其余路由保留默认限额。

    D6 缓存：trusted_proxies 解析结果按原始值缓存（_trusted_proxies_cache），
    同原始值不重解析；缓存键为归一化 tuple（去重保持顺序），命中不触发复析与告警。
    """
    base = dict(DEFAULT_SERVER_CONFIG)
    # 防可变默认值串改：浅拷贝仍与 DEFAULT_SERVER_CONFIG 共享同一 list 引用
    base["cors_origins"] = list(DEFAULT_SERVER_CONFIG["cors_origins"])
    base["trusted_proxies"] = list(DEFAULT_SERVER_CONFIG["trusted_proxies"])
    # 嵌套 dict 同理：逐键拷贝，防调用方串改 DEFAULT_SERVER_CONFIG 内层表
    base["llm_route_limits"] = dict(DEFAULT_SERVER_CONFIG["llm_route_limits"])
    base["llm_mcp_tool_limits"] = dict(DEFAULT_SERVER_CONFIG["llm_mcp_tool_limits"])
    if not isinstance(user_cfg, dict):
        return base

    def _nonneg_int(value: Any) -> bool:
        # bool 是 int 子类：isinstance(True, int) 为真，须显式排除
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0

    # ---- 数值键：非负整数，非法回退默认（照 rate_limit_per_min 先例） ----
    for _key in _SERVER_INT_KEYS:
        val = user_cfg.get(_key)
        if _nonneg_int(val):
            base[_key] = val
        elif val is not None:
            logger.warning(
                "config server.%s 非法值 %r（须非负整数），回退默认 %s",
                _key,
                val,
                DEFAULT_SERVER_CONFIG[_key],
            )

    # ---- ban_escalation：仅 bool（观察期口径默认开） ----
    esc = user_cfg.get("ban_escalation")
    if isinstance(esc, bool):
        base["ban_escalation"] = esc
    elif esc is not None:
        logger.warning(
            "config server.ban_escalation 非法值 %r（须布尔），回退默认 %s",
            esc,
            DEFAULT_SERVER_CONFIG["ban_escalation"],
        )

    # ---- cors_origins：照既有先例（非空字符串列表，非法项过滤） ----
    cors = user_cfg.get("cors_origins")
    if isinstance(cors, list):
        base["cors_origins"] = [
            str(x).strip() for x in cors if isinstance(x, str) and str(x).strip()
        ]
    elif cors is not None:
        logger.warning(
            "config server.cors_origins 非法类型 %s（须列表），回退默认空表",
            type(cors).__name__,
        )

    # ---- trusted_proxies：CIDR 解析（复用 T-256 net_guard 叶子）+ D6 缓存 ----
    proxies = user_cfg.get("trusted_proxies")
    if proxies is None:
        pass  # 键缺失：保留默认空表，不动缓存
    elif not isinstance(proxies, list):
        logger.warning(
            "config server.trusted_proxies 非法类型 %s（须列表），回退默认空表",
            type(proxies).__name__,
        )
    else:
        # D6 缓存：原始值归一化为 tuple 作缓存键（同原始值不重解析）
        cache_key = tuple(str(x).strip() for x in proxies)
        cached = _trusted_proxies_cache.get(cache_key)
        if cached is None:
            nets = parse_trusted_proxies(proxies)
            dropped = len(cache_key) - len(nets)
            if dropped > 0:
                logger.warning(
                    "config server.trusted_proxies %d 项 CIDR 解析失败已过滤（%d/%d 有效）",
                    dropped,
                    len(nets),
                    len(cache_key),
                )
            cached = (tuple(nets), dropped)
            # 简单上限防膨胀：非法值无限变异时旧键先出（LRU 语义按插入序近似）
            if len(_trusted_proxies_cache) >= 16:
                _trusted_proxies_cache.pop(next(iter(_trusted_proxies_cache)))
            _trusted_proxies_cache[cache_key] = cached
        base["trusted_proxies"] = list(cache_key)

    # ---- llm_route_limits / llm_mcp_tool_limits：{str: 非负 int} 子集合并 ----
    for _lkey in ("llm_route_limits", "llm_mcp_tool_limits"):
        table = user_cfg.get(_lkey)
        if table is None:
            continue  # 键缺失：保留默认表
        if not isinstance(table, dict):
            logger.warning(
                "config server.%s 非法类型 %s（须映射），回退默认表",
                _lkey,
                type(table).__name__,
            )
            continue
        merged = dict(base[_lkey])
        for rk, rv in table.items():
            if not isinstance(rk, str) or not rk.strip():
                logger.warning("config server.%s 非法键 %r，已丢弃", _lkey, rk)
                continue
            if not _nonneg_int(rv):
                logger.warning(
                    "config server.%s[%r] 非法值 %r（须非负整数），已丢弃",
                    _lkey,
                    rk,
                    rv,
                )
                continue
            merged[rk] = rv
        base[_lkey] = merged
    return base


def load_config(
    llm_path: Path | str | None = None,
    dimensions_path: Path | str | None = None,
    aliases_path: Path | str | None = None,
    term_aliases_path: Path | str | None = None,
    relations_path: Path | str | None = None,
    sgme_path: Path | str | None = None,
    quiet: bool = False,
) -> dict:
    """加载全部配置并组装为统一字典。

    返回结构：
      {
        "llm": {chains, rules},
        "dimensions": [dim_dict, ...],
        "aliases": {dim_id: [alias,...]},
        "term_aliases": {旧术语: 标准术语},  # ST-19 检索术语别名表
        "relations": [rel_dict, ...],  # T-14 关系类型注册表
        "scene_aggregate": {max_scenes, warn_thresholds},  # 来自 sgme.yaml，缺失用默认兜底
        "paths": {"project_root", "data_dir", "raw_dir"}
      }
    启动时打印加载摘要（维度数/链长）。``quiet=True`` 供热重载用——不打启动摘要，
    避免每次重载把日志当启动记录。
    """
    llm_cfg = load_llm_config(llm_path)
    dimensions = load_dimensions(dimensions_path)
    aliases = load_aliases(aliases_path)
    term_aliases = load_term_aliases(term_aliases_path)
    relations = load_relations(relations_path)
    sgme_cfg = load_sgme_config(sgme_path)

    # 一致性校验：别名表的 key 必须都在注册表 id 中
    dim_ids = {d["id"] for d in dimensions}
    for alias_key in aliases:
        if alias_key not in dim_ids:
            raise ValueError(f"别名表引用了未知维度 id: {alias_key}")

    # 确保运行时目录存在（data/ 由 storage 层创建 db 文件时使用）
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    cfg = {
        "llm": llm_cfg,
        "dimensions": dimensions,
        "aliases": aliases,
        "term_aliases": term_aliases,
        "relations": relations,
        "scene_aggregate": sgme_cfg.get("scene_aggregate", dict(DEFAULT_SCENE_AGGREGATE_CONFIG)),
        "l3": _merge_l3_config(sgme_cfg.get("l3")),
        "search": sgme_cfg.get("search", _merge_search_config(None)),
        "backup": sgme_cfg.get("backup", dict(DEFAULT_BACKUP_CONFIG)),
        "l2_extraction": sgme_cfg.get("l2_extraction", copy.deepcopy(DEFAULT_L2_EXTRACTION_CONFIG)),
        "l3_adjudicate": sgme_cfg.get("l3_adjudicate", dict(DEFAULT_L3_ADJUDICATE_CONFIG)),
        "refine": sgme_cfg.get("refine", _merge_refine_config(None)),
        "guardrail": _merge_guardrail_config(sgme_cfg.get("guardrail")),
        "agent_scope": _merge_agent_scope_config(sgme_cfg.get("agent_scope")),
        "server": sgme_cfg.get("server", dict(DEFAULT_SERVER_CONFIG)),
        "dream": sgme_cfg.get("dream", _merge_dream_config(None)),
        # T-210：care 段此前只在 load_sgme_config 合并默认值，load_config 组装时
        # **漏掉整段**——care.schedule / scan_stale_hours / profile_inject 等配置
        # 全部到不了运行时（各调用点靠 .get 默认值兜底）。补齐后配置项才真正生效。
        "care": _merge_care_config(sgme_cfg.get("care")),
        "role_metrics": _merge_role_metrics_config(sgme_cfg.get("role_metrics")),
        # D-52/D-50（2026-11-04）：TTL 五档与意义锚参数（梦境与注入两侧读）
        "ttl": _merge_ttl_config(sgme_cfg.get("ttl")),
        # T-491（2026-12-03）：D-31 手动档案对账开关与批量上限（默认关）
        "reconcile": _merge_reconcile_config(sgme_cfg.get("reconcile")),
        # D-53（2026-11-04）：scene_key 来源类映射
        "scene": _merge_scene_config(sgme_cfg.get("scene")),
        # D-58/D-64（2026-11-04）：兼容期契约（capabilities + 409/410）
        "compat": _merge_compat_config(sgme_cfg.get("compat")),
        # D-48（2026-11-04）：人格沉淀四条件闸门（此前该段未进 load_config，
        # 特质抽取一直用内置缺省；本次正式纳入配置面）
        "persona": _merge_persona_config(sgme_cfg.get("persona")),
        # D-55（2026-11-04）：迁移阶段开关（阶段 2 双写 / 阶段 4 切读）
        "migration": _merge_migration_config(sgme_cfg.get("migration")),
        # P1-9（2026-11-04）：成本告警线（1.2× 提示 / 2× 告警，只告警不停服）
        "cost_alert": _merge_cost_alert_config(sgme_cfg.get("cost_alert")),
        # D-63（T-421，2026-11-18）：cost 段——日汇总定时器 + 停摆开关（默认全 false）
        "cost": _merge_cost_config(sgme_cfg.get("cost")),
        "scene_gc": sgme_cfg.get("scene_gc", _merge_scene_gc_config(None)),
        "credentials": sgme_cfg.get("credentials", _merge_credentials_config(None)),
        # 2026-11-02 任务 B：角色离线生活注入闸（assemble 读 cfg["role_life"]）
        "role_life": _merge_role_life_config(sgme_cfg.get("role_life")),
        # D-70 记忆回指开关（inject 侧读 cfg["inject"]["last_mentions"]）
        "inject": _merge_inject_config(sgme_cfg.get("inject")),
        "wiki": _merge_wiki_config(sgme_cfg.get("wiki")),
        "skills": sgme_cfg.get("skills", {"enabled": False}),
        "skills_hub": _merge_skills_hub_config(sgme_cfg.get("skills_hub")),
        # ST-36 M1：skills 管理模块配置（parse_skills_config 缺失/类型错误兜底全默认）
        "skills": _parse_skills_section(sgme_cfg.get("skills")),
        # 2.1（WP1，2026-11-25）：L1 剪枝参数（WP2 消费）与注入分层预算（WP5a 消费）。
        # 走 _merge_* 而非 sgme_cfg.get(...)：即使 yaml 缺段也必须拿到默认值，
        # 且新键默认值 = 现行口径（不配即零行为变化）。
        "prune": _merge_prune_config(sgme_cfg.get("prune")),
        "memory": _merge_memory_config(sgme_cfg.get("memory")),
        # D-16/D-19（2026-12-02）：捕获过滤开关（append_l0 消费）
        "raw": _merge_raw_config(sgme_cfg.get("raw")),
        # D-8（2026-12-02）：配置热重载（磁盘 → 内存）
        "hot_reload": _merge_hot_reload_config(sgme_cfg.get("hot_reload")),
        "logging": sgme_cfg.get("logging", dict(DEFAULT_LOGGING_CONFIG)),
        "paths": {
            "project_root": str(PROJECT_ROOT),
            "data_dir": str(DATA_DIR),
            "raw_dir": str(RAW_DIR),
        },
    }

    # 启动加载摘要（热重载 quiet=True 时不打，避免把重载当启动记录）
    if not quiet:
        chain_names = list(llm_cfg.get("chains", {}).keys())
        print(
            f"[SGME config] 加载完成: 维度数={len(dimensions)} "
            f"关系类型数={len(relations)} "
            f"别名维度={len(aliases)} 术语别名={len(term_aliases)} 链={chain_names} "
            f"链长={ {n: len(v) for n, v in llm_cfg.get('chains', {}).items()} }"
        )
    return cfg


def get_env(name: str) -> str | None:
    """读取环境变量（密钥不落盘，只引用变量名）。"""
    val = os.environ.get(name)
    return val if val else None


# ---------- 配置写入（2026-08-07 模块化重构 B30：config = 配置唯一读写方） ----------

# 可写段白名单（sgme.yaml 顶层键；llm.yaml/registry 属机密与注册表，不由接口改）
CONFIG_SECTIONS = {"l2_extraction", "l3_adjudicate", "l3", "scene_aggregate", "refine", "search", "backup", "wiki", "skills_hub", "logging", "dream", "scene_gc", "ttl"}

# 各段可写字段（防未知键注入；缺省 = 整段白名单）
SECTION_KEYS: dict[str, set[str]] = {
    "l2_extraction": {"chunk_size", "overlap", "context_fit"},
    "l3_adjudicate": {"prescreen", "candidate_recall", "semantic_edges", "near_dup",
                      "pending_evidence", "candidate_fields", "candidate_dedup"},
    "l3": {"rules", "update_use_merged_content"},
    "scene_aggregate": {"enabled", "max_scenes", "warn_thresholds"},
    "refine": {
        # 2026-11-14：提炼总闸（执行层生效，含运行中批次）+ 三平面分流分发
        "paused", "routing_enabled",
        "refine_on_append", "batch_scan",
        # 2026-11-06：llm_override 此前不在白名单 → 接口改提炼模型被静默丢弃
        # （agnes 把 max_tokens 上限降到 4096 后，生产改不回来、整条链全 400）。
        "llm_override",
        # E3/E4（2026-11-05）：失败熔断阈值 + 单文件体积闸
        "max_file_attempts", "max_file_bytes",
        # 2026-11-05：块级失败容忍度与重试（此前不在白名单 → 接口改这两个键被静默丢弃，
        # 只能手改 /data/config/sgme.yaml 再重启，见 SGME 运维手册 §踩坑 4）
        "max_chunk_failure_ratio", "chunk_retry_times", "chunk_retry_backoff_s",
        # D-80（2026-11-06）：块级成本治理（缓存 / 失败块补跑 / append 去抖）
        "chunk_cache_enabled", "chunk_cache_store_empty", "chunk_cache_ttl_days", "chunk_cache_max_rows",
        "chunk_replay_enabled", "chunk_replay_max_failures", "chunk_replay_max_attempts",
        "append_debounce_s", "append_min_new_messages",
        # T-448④（2026-11-26）：队列积压告警阈值（不在白名单 → 接口写被静默过滤，
        # 与 B121 / 2026-11-05 那批同款缺陷）
        "queue_alert_threshold",
        # 2026-11-29：本地提炼档（L1 抽提 + L3 裁决 + 写动作前置）
        "local_model",
        # T-439（2026-12-02）：调研类会话二次提取（默认关，灰度开关）
        "research_pass",
        # §30.5（2026-12-02）：卡片化写入契约（默认关）
        "card_contract",
    },
    "search": {"vector", "rrf", "graph", "routing"},
    "backup": {"dir", "schedule", "raw_cold_days", "remote_dir"},
    "dream": {"enabled", "schedule", "max_files", "ttl_mark", "archive_days", "report_dir", "purge_expired", "sediment_retention_days"},
    "scene_gc": {"enabled", "merge_threshold", "min_threshold", "trigger_at", "max_merges"},
    # T-488 残余（2026-12-12）：ttl 段纳入 admin 可写白名单。只放**顶层**键——
    # 嵌套 dict（type_axis_days / disposition / meaning_anchor / recall_aging /
    # card_mode）由 apply_section 深合并写入，嵌套键合法性在 _merge_ttl_config
    # 加载/热重载时校验（与 search 段「顶层键白名单 + 嵌套由 merge 校验」同款）。
    "ttl": {"card_mode", "type_axis_days", "disposition", "meaning_anchor", "recall_aging"},
}


def filter_keys(section: str, values: dict) -> dict:
    """按段白名单过滤可写键（防未知键注入）。"""
    allowed = SECTION_KEYS.get(section)
    if allowed is None:
        return values  # 未知段：交给段校验
    return {k: v for k, v in values.items() if k in allowed}


def apply_section(cfg: dict, section: str, values: dict) -> None:
    """把 values 合并进 cfg[section]（深层合并，缺键保留）。

    ST-20：env 覆盖字段（如 skills_hub.remote.source）在对应环境变量设置期间
    不接受更新接口写入——env 优先，且防 NAS 地址经接口落盘（脱敏）。
    """
    current = cfg.get(section)
    if not isinstance(current, dict):
        current = {}
    updates = _strip_env_managed(section, values)
    # llm_override 是嵌套对象，直接写非法形态会让提炼链在运行时崩——统一归一化，
    # 非法即丢弃（与启动加载路径同一校验口径，2026-11-06）。
    if section == "refine" and "llm_override" in updates:
        normalized = _normalize_llm_override(updates.get("llm_override"))
        if normalized is None:
            updates = {k: v for k, v in updates.items() if k != "llm_override"}
            logger.warning("配置更新忽略 refine.llm_override：形态非法（需 provider+model，max_tokens>0 可选）")
        else:
            updates = {**updates, "llm_override": normalized}
    _deep_merge(current, updates)
    cfg[section] = current


def _strip_env_managed(section: str, values: dict) -> dict:
    """剔除 values 中被 env 覆盖管理的字段（返回新 dict，不污染调用方）。"""
    if not isinstance(values, dict):
        return values
    result = dict(values)
    prefix = section + "."
    for dotted, name in ENV_OVERRIDES.items():
        if not dotted.startswith(prefix) or not os.environ.get(name):
            continue
        parts = dotted[len(prefix):].split(".")
        node: Any = result
        for p in parts[:-1]:
            nxt = node.get(p)
            if not isinstance(nxt, dict):
                node = None
                break
            nxt = dict(nxt)  # 复制嵌套 dict，避免污染调用方 values
            node[p] = nxt
            node = nxt
        if node is not None and parts[-1] in node:
            del node[parts[-1]]
            logger.warning("配置更新忽略 %s：由环境变量 %s 管理（env 优先）", dotted, name)
    return result


def _deep_merge(base: dict, updates: dict) -> None:
    """递归合并 updates 进 base。"""
    for k, v in updates.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v


def persist_config(cfg: dict, config_path: str | Path | None = None) -> None:
    """把可写段写回 sgme.yaml（保留注释与其他段）。

    config_path 缺省用 DEFAULT_SGME_CONFIG；测试可用环境变量
    SGME_CONFIG_PATH 覆盖写入路径（防污染真实配置）。
    """
    with _CONFIG_IO_LOCK:
        override = os.environ.get("SGME_CONFIG_PATH")
        path: Path = Path(override) if override else (config_path or DEFAULT_SGME_CONFIG)
        data: dict = {}
        if path.exists():
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except Exception:
                data = {}
        if not isinstance(data, dict):
            data = {}
        # ST-20：env 覆盖字段（skills_hub.remote.source）落盘前记录文件现值，
        # 写回时恢复——env 注入值仅存于进程内存，防 NAS 地址泄漏进 git。
        file_values = {dotted: _get_dotted(data, dotted) for dotted in ENV_OVERRIDES}
        # 只覆盖白名单段
        for s in CONFIG_SECTIONS:
            if s in cfg:
                data[s] = _scrub_section_for_persist(s, cfg[s], file_values)
        path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False),
            encoding="utf-8",
        )
    logger.info("配置已落盘: %s（段: %s）", path, sorted(CONFIG_SECTIONS))


# ---------- D-8（2026-12-02）：配置热重载（磁盘 → 内存） ----------

#: 运行时真相不由 YAML 覆盖的键：
#: - dimensions：启动时已从 DB 回刷（含运行时新增维度），YAML 只是种子；
#: - _yaml_dimension_ids：启动期一致性校验用的原始 YAML 维度集快照。
_RUNTIME_ONLY_KEYS = ("dimensions", "_yaml_dimension_ids")


def _runtime_config_path() -> Path:
    """本次进程实际读取的 sgme.yaml 路径（与 load_sgme_config 解析口径一致）。

    - SGME_CONFIG_PATH 优先（与 persist_config 的写路径对称：测试/多实例隔离时
      读写的必须是同一份文件，否则「PUT 后再热重载」会把刚写的值读丢）；
    - 未显式覆盖且缺省文件不存在 → 回退包内出厂模板（与启动加载一致）。
    """
    override = os.environ.get("SGME_CONFIG_PATH")
    if override:
        return Path(override)
    path = DEFAULT_SGME_CONFIG
    if not path.exists() and BUNDLE_SGME_CONFIG.exists():
        return BUNDLE_SGME_CONFIG
    return path


def watched_config_paths() -> list[Path]:
    """热重载监视的文件集合（去重保序）。

    只监视「业务配置」：sgme.yaml + llm.yaml + providers.yaml（含覆盖层与包内
    默认两份，覆盖层后创建也能被下一轮发现）。注册表（dimensions/aliases/...）
    不在此列——它是启动期导入 DB 的种子，运行时真相在 DB，热改 YAML 需要
    reload + 重新 import_registry，属变更面更大的操作（保持重启口径）。
    """
    paths: list[Path] = [_runtime_config_path()]
    if paths[0] != BUNDLE_SGME_CONFIG and BUNDLE_SGME_CONFIG.exists():
        paths.append(BUNDLE_SGME_CONFIG)
    overlay = _config_overlay_dir()
    for base in (DEFAULT_LLM_CONFIG, DEFAULT_PROVIDERS_CONFIG):
        paths.append(base)
        ov = overlay / base.name
        if ov != base:
            paths.append(ov)
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths:
        key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def config_file_fingerprint(
    paths: list[Path] | None = None,
) -> dict[str, tuple[int, int] | None]:
    """配置文件的轻量指纹：``{路径: (mtime_ns, size)}``；不存在记 None。

    只 stat 不读内容——定时器每个周期都跑，读文件会把热重载变成 I/O 负担。
    mtime_ns + size 足以识别「写了一次配置」；同尺寸同纳秒的改写不可能是人工编辑。
    """
    out: dict[str, tuple[int, int] | None] = {}
    for p in (paths if paths is not None else watched_config_paths()):
        try:
            st = p.stat()
            out[str(p)] = (st.st_mtime_ns, st.st_size)
        except OSError:
            out[str(p)] = None
    return out


def reload_runtime_config(cfg: dict) -> dict:
    """从磁盘重载配置并**就地替换** ``cfg``（D-8 热重载核心）。

    语义：
    - 先在锁内 ``load_config`` 构建完整新字典（任何解析/校验异常都在替换前抛出，
      旧 cfg 保持原样——坏配置不得把运行中的服务清空）；
    - 再 ``clear()+update()``：调用方持有的 dict 引用继续有效，各模块无需重新取
      ``app.state.cfg``；
    - dimensions / _yaml_dimension_ids 保留运行时值（DB 是真相，见 _RUNTIME_ONLY_KEYS）。
    - ``SGME_CONFIG_PATH`` 指向的文件不存在时回落启动期同一解析（DEFAULT → 包内
      模板），避免「配置了覆盖路径但文件还没创建」把运行时配置重载成空默认。

    生效范围（如实说明）：每次调用/每轮现读 ``cfg`` 的消费方立即生效；启动期一次性
    读取的项（日志级别、CORS 白名单、模块开关、调度器线程创建）仍需重启——热重载
    不改变启动期结构。

    返回同一个 ``cfg`` 对象（便于调用方链式使用）。
    """
    path = _runtime_config_path()
    sgme_path: Path | None = path if path.exists() else None
    with _CONFIG_IO_LOCK:
        fresh = load_config(sgme_path=sgme_path, quiet=True)
        for key in _RUNTIME_ONLY_KEYS:
            if key in cfg:
                fresh[key] = cfg[key]
        cfg.clear()
        cfg.update(fresh)
    logger.info("配置热重载完成: %s", path)
    return cfg


# ---------- T-23② 安装清单 install.json（ST-23⑦ 服务发现落地） ----------

def install_json_path() -> Path:
    """安装清单路径：SGME_HOME 设置时写其下，未设时固定 ~/.sgme/install.json。

    语义（ST-23⑦）：Agent 找不到 SGME 时按此固定位置读安装清单——
    地址/端口/Key 引用，零人工依赖。本机不泄露目录结构等个人信息。
    """
    if SGME_HOME is not None:
        return SGME_HOME / "install.json"
    return Path.home() / ".sgme" / "install.json"


def write_install_json(
    cfg: dict,
    host: str = "127.0.0.1",
    port: int = 9910,
) -> Path:
    """生成安装清单 install.json（agent 服务发现，ST-23⑦ 落地）。

    内容：版本 / HTTP 地址端口 / MCP 端口 / data_dir / raw_dir /
    Key 的**环境变量名引用**（SGME_ADMIN_KEY/SGME_AGENT_KEY/SGME_BEARER_TOKEN）——
    不落任何明文密钥（铁律 #10：密钥不落盘）。

    Args:
        cfg: load_config() 返回的完整配置（paths 段含 data_dir/raw_dir）。
        host: HTTP 绑定地址（__main__ 传入 SGME_HOST 生效值）。
        port: HTTP 端口（__main__ 传入 SGME_PORT 生效值）。

    Returns:
        写入的 install.json 路径。
    """
    import sgme  # 延迟导入取版本（避免模块加载期循环）

    paths = cfg.get("paths", {}) if isinstance(cfg, dict) else {}
    data = {
        "schema_version": 1,
        "sgme_version": getattr(sgme, "__version__", "unknown"),
        "http": {
            "host": host,
            "port": port,
        },
        "mcp": {
            "port": int(os.environ.get("SGME_MCP_PORT", "9913")),
        },
        "data_dir": str(paths.get("data_dir") or DATA_DIR),
        "raw_dir": str(paths.get("raw_dir") or RAW_DIR),
        "keys": {
            "admin": "SGME_ADMIN_KEY",
            "agent": "SGME_AGENT_KEY",
            "bearer": "SGME_BEARER_TOKEN",
        },
    }
    path = install_json_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    logger.info("安装清单已生成: %s", path)
    return path


def write_client_install_json(
    host: str,
    port: int = 9910,
    mcp_port: int | None = None,
) -> Path:
    """生成**客户端模式**安装清单 install.json（T-121：纯远程接入端服务发现）。

    分工（T-121）：
      - 服务端模式 write_install_json：本机跑 SGME，生产启动时 app.py lifespan
        自动调用生成，data_dir/raw_dir 指向本机数据目录。
      - 客户端模式 write_client_install_json：本机**不跑 SGME**、只作为远程
        接入端，由 CLI（scripts/install_client.py）手动生成——http 记录远程
        SGME 地址，data_dir/raw_dir 置 None（表示本地无数据目录，防止接入机
        上残留的本机安装清单误导服务发现第二步）。

    结构与 write_install_json 同 schema（schema_version=1），Key 仍为
    **环境变量名引用**，不落任何明文密钥（铁律 #10：密钥不落盘）。

    Args:
        host: 远程 SGME 主机地址（如 <NAS_IP>）。
        port: 远程 HTTP 端口（默认 9910）。
        mcp_port: 远程 MCP 端口；未传时取 SGME_MCP_PORT env（默认 9913），
            与 write_install_json 同逻辑。

    Returns:
        写入的 install.json 路径。
    """
    import sgme  # 延迟导入取版本（避免模块加载期循环）

    data = {
        "schema_version": 1,
        "sgme_version": getattr(sgme, "__version__", "unknown"),
        "http": {
            "host": host,
            "port": port,
        },
        "mcp": {
            "port": int(mcp_port if mcp_port is not None
                        else os.environ.get("SGME_MCP_PORT", "9913")),
        },
        "data_dir": None,  # 客户端模式：本地无数据目录（服务发现不得误读本机路径）
        "raw_dir": None,   # 同上
        "keys": {
            "admin": "SGME_ADMIN_KEY",
            "agent": "SGME_AGENT_KEY",
            "bearer": "SGME_BEARER_TOKEN",
        },
    }
    path = install_json_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    logger.info("客户端模式安装清单已生成: %s（http://%s:%s）", path, host, port)
    return path


def _scrub_section_for_persist(section: str, section_cfg: dict, file_values: dict) -> dict:
    """落盘前处理段内 env 覆盖字段：env 设置期间恢复文件现值（占位符），否则原样返回。

    返回新 dict 且嵌套节点逐层复制——不就地修改 cfg，env 注入值必须留在进程内存。
    """
    prefix = section + "."
    managed = [d for d in ENV_OVERRIDES if d.startswith(prefix)]
    if not managed or not any(os.environ.get(ENV_OVERRIDES[d]) for d in managed):
        return section_cfg
    scrubbed = dict(section_cfg)
    for dotted in managed:
        if not os.environ.get(ENV_OVERRIDES[dotted]):
            continue
        parts = dotted[len(prefix):].split(".")
        node = scrubbed
        for p in parts[:-1]:
            nxt = node.get(p)
            if not isinstance(nxt, dict):
                nxt = {}
            else:
                nxt = dict(nxt)  # 复制嵌套 dict，避免污染 cfg
            node[p] = nxt
            node = nxt
        file_val = file_values.get(dotted)
        node[parts[-1]] = file_val if file_val is not None else ""
    return scrubbed
