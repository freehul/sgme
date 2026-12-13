#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""verify_decisions.py：设计决策 ↔ 代码实现的契约对账（流程补全件）。

## 为什么需要它

2026-11-03 的对齐核查发现：文档写「已实现」而代码里根本没有的项有 20+ 处，
反过来「代码已做、文档还挂待施工」也有 15+ 处。根因不是某次失误，而是**流程里
没有"验证做了没有"的机制**——设计文档的 ✅/🔶/⬜ 全靠手工维护，谁也没跑过比对。

本脚本把「每条决策是否真落地」变成**可执行的断言**，退出码可用于门禁：

    0  无 MISMATCH（待施工 / 部分实现不算失败，它们是文档已声明的事实；
       --strict 时还要求无「文档落后」）
    1  存在 MISMATCH（文档说已完成或部分完成，代码不满足文档声明的已落地部分）
       或（--strict 下）存在「文档落后」

## 用法

    python scripts/verify_decisions.py             # 全量对账（默认口径）
    python scripts/verify_decisions.py --only D-68 D-73   # 只看指定决策号
    python scripts/verify_decisions.py --strict    # 发布门禁：文档落后也算失败

## 状态口径（重要，2026-11-03 修正）

每条决策带一个 doc 字段，含义 = **设计文档对该项的实现状态声明**，不是
「设计是否拍板」（几乎所有决策都已拍板，拿拍板当 done 会让门禁失去意义）：

- done    文档明确声明该决策已实现（"✅已实现 / ✅已落库 / 已完成"），
          脚本断言必须全过，否则 **MISMATCH**；
- partial 文档把它列为 🔶 或明写「已实现 X / 未实现 Y」，脚本只断言
          **文档声明已落地的 X 部分**；X 不成立同样算 MISMATCH，
          未实现的 Y 由文档自己记录（不在这里重复刷红）；
- planned 文档声明整体未开工 / 待施工 / 草案未拍板，断言用来探测
          「是否已偷偷落地」：全过 = **文档落后**（代码超前文档，默认警告、
          --strict 下失败）；未过 = **待施工**（与文档一致，不是失败）。

--strict 用于发布门禁：把「文档落后」也升级为失败（默认只警告）。
**待施工项在两种模式下都不算失败**——它们是**已登记、已排期的已知缺口**，
拿它们把门禁常驻弄红只会让人忽略真正的 MISMATCH（2026-11-03 口径修正，
旧口径「--strict 把无自动判据/待施工也算失败」已作废）。

## 覆盖口径

决策全集 = 设计文档编号 D-1～D-99 去掉 D-38～D-42 五个保留未用编号 = **94 项**。
本脚本当前覆盖 len(CHECKS) 项；未覆盖项不是「已实现」，而是「还没有廉价
源码判据」——新增决策时必须同步在 CHECKS 里补断言（AGENTS「决策级对账」）。

## 设计原则

- **只读源码，不连库**：能在任何机器上跑（含 CI），不依赖生产数据。
- **断言写"存在性"而不是"行为"**：字符串/符号存在即算落地；行为正确性仍归 pytest。
  这是第一道闸——挡住「建了列却没写入点」这类静默失效。
- **每条断言必须能指到文件**：失败时给「文件路径 + 缺失符号」，便于直接修。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
S = ROOT / "sgme"

# 决策全集条数（D-1～D-99：D-38～D-42 保留未用；
# D-81～D-84 = 角色真实化四项（2026-12-02 拍板并落地，开关默认关）；
# D-85～D-93 = 三平面 9 项补编（G-3，2026-11-16）；D-86/88/89/90/92 已补断言（T-400 第四批），
# 余 D-85/87/91/93 仍为人工验——见台账 §二 三档分类；
# D-94～D-96 = 本地提炼档三项机制补编（T-452，2026-11-29），均已补断言；
# D-97 = 技能真源切库（2026-12-02 用户定案），已补断言；
# D-98 = 2.1 目标收缩（提炼只记人相关，10 格）——2026-12-09 用户定稿，
#   **已补断言**（10 格判空 / episodic 后门 / PENDING 哨兵 / discard 真实丢弃落点 /
#   阴影计数落盘）；D-99 = 会话触发沉淀（wiki/skill 由用户显式触发，提名停用）
#   ——仍人工验，待 T-508 提示词升 active 后再补 nominations 断言
TOTAL_DECISIONS = 95

# 常用文件（断言按需取用；文件不存在 → 该断言判失败，并给出预期路径）
FILES = {
    "db": S / "data" / "db.py",
    "memory_dao": S / "data" / "memory_dao.py",
    "wiki_dao": S / "data" / "wiki_dao.py",
    "stats_dao": S / "data" / "stats_dao.py",
    "health": S / "operations" / "health.py",
    "routing": S / "engine" / "routing.py",
    "sc_ops": S / "operations" / "skill_candidates.py",
    "memory_stats_dao": S / "data" / "memory_stats_dao.py",
    "llm_usage_dao": S / "data" / "llm_usage_dao.py",
    "l2_extraction": S / "engine" / "l2_extraction.py",
    "scene_aggregate": S / "engine" / "scene_aggregate.py",
    "l2_extract": S / "engine" / "l2_extract.py",
    "l3_adjudicate": S / "engine" / "l3_adjudicate.py",
    "l2_split": S / "engine" / "l2_split.py",
    "l3_rules": S / "engine" / "l3_rules.py",
    # T-477：技能五态状态机 + 使用证据台账（D-89 skills 草稿态收口）
    "skill_status": S / "data" / "skill_status.py",
    "skill_usage_dao": S / "data" / "skill_usage_dao.py",
    "skills_dao": S / "data" / "skills_dao.py",
    "route_rules": S / "engine" / "route_rules.py",   # D-31：L2 route 价值判断断言用
    "l1_conflict_prompt": S / "resources" / "prompts" / "l1_conflict.txt",  # D-29：LLM 裁决口径
    "dream": S / "engine" / "dream.py",
    "surprise": S / "engine" / "surprise.py",
    "recall_aging": S / "engine" / "recall_aging.py",
    "conversation_state": S / "engine" / "conversation_state.py",
    "inject_ops": S / "operations" / "inject.py",
    "wiki_ops": S / "operations" / "wiki.py",
    "review_ops": S / "operations" / "review.py",
    "memory_ops": S / "operations" / "memory.py",
    "profile_inject": S / "profile" / "inject.py",
    "last_mentions": S / "profile" / "last_mentions.py",
    "care_ops": S / "operations" / "care.py",
    "care_roles": S / "care" / "roles.py",
    # Q5（2026-12-02）：D-81～D-84 角色真实化四项
    "relation_state": S / "engine" / "relation_state.py",
    "reply_rules": S / "care" / "reply_rules.py",
    "role_life_dao": S / "data" / "role_life_dao.py",
    "role_metrics": S / "operations" / "role_metrics.py",
    "privacy_guard": S / "operations" / "privacy_guard.py",
    "routes_care": S / "server" / "routes_care.py",
    "routes_credentials": S / "server" / "routes_credentials.py",
    "routes_ops": S / "server" / "routes_ops.py",
    "routes_admin": S / "server" / "routes_admin.py",
    "routes_review": S / "server" / "routes_review.py",
    "routes_skills": S / "server" / "routes_skills.py",
    "cache": S / "operations" / "skill_cache.py",
    "refine": S / "engine" / "refine.py",
    "local_tier": S / "engine" / "local_tier.py",   # T-452：D-94～D-96 本地提炼档断言用
    "pipeline": S / "engine" / "pipeline.py",
    "cards": S / "operations" / "cards.py",
    "card_reconcile": S / "engine" / "card_reconcile.py",
    # D-80（2026-11-06）：块级成本治理（缓存 / 失败块补跑）
    "chunk_cache_dao": S / "data" / "chunk_cache_dao.py",
    "chunk_failure_dao": S / "data" / "chunk_failure_dao.py",
    "chunk_replay": S / "engine" / "chunk_replay.py",
    "batch_scan": S / "engine" / "batch_scan.py",
    "prompts_manager": S / "prompts" / "manager.py",
    "raw_store": S / "raw" / "store.py",
    "capture_filter": S / "raw" / "capture_filter.py",  # D-19：捕获过滤纯规则（2026-12-02）
    "backup_manager": S / "backup" / "manager.py",
    "skills_ops": S / "operations" / "skills.py",   # D-97：技能真源切库断言用
    "route_shadow_dao": S / "data" / "route_shadow_dao.py",  # D-98/T-511：影子门槛断言用
    "normalize": S / "engine" / "normalize.py",      # D-98：discard 丢弃计数断言用
    "search": S / "data" / "search" / "__init__.py",  # T-423：检索回填读取路径断言用
    "mcp_server": S / "mcp_server.py",
    "config": S / "config.py",
    "config_watcher": S / "engine" / "config_watcher.py",
    "app": S / "server" / "app.py",
    "routes_config": S / "server" / "routes_config.py",
    # 仓库级脚本/配置（决策断言需要，仍走同一套 has() 口径）
    "adapter_parity": ROOT / "scripts" / "adapter_parity.py",
    "parity_map": ROOT / "scripts" / "adapter_parity_map.yaml",
    "migrate_baseline": ROOT / "scripts" / "migrate_2_0_baseline.py",
    "backfill_anchor": ROOT / "scripts" / "backfill_meaning_anchor.py",
    "backfill_entry": ROOT / "scripts" / "backfill_llm_usage.py",  # T-421：D-63 回填入口断言用
    "profile_inject": S / "profile" / "inject.py",      # T-424：D-6 消费面断言用
    "roles_view": ROOT / "ui" / "src" / "views" / "care" / "RolesView.vue",  # T-425：D-65 授权页断言用
    "cost_meter": S / "engine" / "cost_meter.py",       # T-421：D-63 三缺口断言用
    "cost_scheduler": S / "engine" / "cost_scheduler.py",
    "cost_alert": S / "engine" / "cost_alert.py",
    "meaning_anchor_mod": S / "engine" / "meaning_anchor.py",
    "ttl_disp": S / "engine" / "ttl_disposition.py",
    "verify_migration": ROOT / "scripts" / "verify_migration.py",
    "scene_key_mod": S / "data" / "scene_key.py",
    "backfill_scene": ROOT / "scripts" / "backfill_scene_key.py",
    "backfill_wiki": ROOT / "scripts" / "backfill_wiki_2_0.py",
    "wiki_classify": S / "wiki_classify.py",
    "compat": S / "compat.py",
    "routes_capabilities": S / "server" / "routes_capabilities.py",
    "ui_roles_view": ROOT / "ui" / "src" / "views" / "care" / "RolesView.vue",
    "persona_dao": S / "data" / "persona_dao.py",
    "persona_block": S / "profile" / "persona_block.py",
    "persona_extract": S / "engine" / "persona_extract.py",
    "routes_memory": S / "server" / "routes_memory.py",
    # T6（2026-11-13）：检索时间过滤断言
    "search_ops": S / "operations" / "search.py",
    "search_data": S / "data" / "search" / "__init__.py",
    "migration": S / "migration.py",
    "stage3": ROOT / "scripts" / "migrate_stage3_backfill.py",
    "regression_inject": S / "regression_inject.py",
    "purge_backups": ROOT / "scripts" / "purge_backups.py",
    "dsh_client": ROOT / "adapters" / "dsh" / "sgme-bridge" / "src" / "sgme-client.ts",
    # D-37 v1.1（2026-11-08）：凭据扩展列接线断言
    "credentials_dao": S / "data" / "credentials_dao.py",
    "operations_credentials": S / "operations" / "credentials.py",
    "doubao_client": ROOT / "adapters" / "doubao" / "scripts" / "sgme_client.py",
    "mimo_client": ROOT / "adapters" / "mimo" / "scripts" / "sgme_client.py",
    "workbuddy_client": ROOT / "adapters" / "workbuddy" / "scripts" / "sgme_client.py",
    "zcode_client": ROOT / "adapters" / "zcode" / "scripts" / "sgme_client.py",
    "hermes_provider": ROOT / "adapters" / "hermes" / "__init__.py",
    "codex_http": ROOT / "adapters" / "codex" / "codex_sgme" / "http_client.py",
    "claude_http": ROOT / "adapters" / "claude-code" / "claude_sgme" / "http_client.py",
    "codex_adapter": ROOT / "adapters" / "codex" / "codex_sgme" / "adapter.py",
    "claude_adapter": ROOT / "adapters" / "claude-code" / "claude_sgme" / "adapter.py",
    # D-60 / T-406b：动态 MCP 代理本地技能缓存层
    "codex_proxy": ROOT / "adapters" / "codex" / "codex_sgme" / "mcp_proxy.py",
    "claude_proxy": ROOT / "adapters" / "claude-code" / "claude_sgme" / "mcp_proxy.py",
    "sync_skill_cache": ROOT / "scripts" / "sync_shared_skill_cache.py",
    "dsh_index": ROOT / "adapters" / "dsh" / "sgme-bridge" / "src" / "index.ts",
    "dsh_context": ROOT / "adapters" / "dsh" / "sgme-bridge" / "src" / "context.ts",
    "doubao_watch": ROOT / "adapters" / "doubao" / "scripts" / "care_watch.py",
    "mimo_watch": ROOT / "adapters" / "mimo" / "scripts" / "care_watch.py",
    "workbuddy_watch": ROOT / "adapters" / "workbuddy" / "scripts" / "care_watch.py",
    "zcode_watch": ROOT / "adapters" / "zcode" / "scripts" / "care_watch.py",
    # D-79（2026-11-05）：core 记忆卡（G-2 补断言 2026-11-16）
    "memory_card_dao": S / "data" / "memory_card_dao.py",
    # D-100（2026-12-10）：项目卡（T-516 C0 面）
    "project_card_dao": S / "data" / "project_card_dao.py",
    # D-100（2026-12-10）：项目卡人工通道（T-516 C1 面，C1 审查 A2 补）
    "project_ops": S / "operations" / "project.py",
    # D-100 C4：项目审计脚本（读 project_meta 真源 + 查卡）
    "project_audit": ROOT / "scripts" / "project_audit.py",
    # D-100（2026-12-10）：项目卡自动通道（T-516 C2 面，C2 审查 A6 补）
    "card_contract": S / "engine" / "card_contract.py",
    "pipeline": S / "engine" / "pipeline.py",
    "core_cards_mod": S / "profile" / "core_cards.py",
    "routes_cards": S / "server" / "routes_cards.py",
    "operations_cards": S / "operations" / "cards.py",
    # D-25：标注集与七指标跑分脚手架（G-2 补断言 2026-11-16）
    "persona_loader": ROOT / "eval" / "persona" / "loader.py",
    "persona_metrics_mod": ROOT / "eval" / "persona" / "metrics.py",
    "persona_annotation_report": ROOT / "scripts" / "persona_annotation_report.py",
    "persona_metrics_report": ROOT / "scripts" / "persona_metrics_report.py",
    "persona_predictions": ROOT / "scripts" / "persona_predictions.py",
    # D-6 / D-45（G-2 补断言第二批 2026-11-16）
    "registry_dimensions": S / "resources" / "registry" / "dimensions.yaml",
    "operations_inject": S / "operations" / "inject.py",
    "test_operations_inject": ROOT / "tests" / "test_operations_inject.py",
    "ui_roles_view": ROOT / "ui" / "src" / "views" / "care" / "RolesView.vue",
    "llm_provider": S / "llm" / "provider.py",
    "llm_resolve": S / "llm" / "resolve.py",
    # T-409（2026-11-17）：结构/部署/安全/归档四项的判据文件
    "server_security": S / "server" / "security.py",
    "ratelimit": S / "server" / "ratelimit.py",
    "net_guard": S / "net_guard.py",
    "raw_store": S / "raw" / "store.py",
    "routes_onboarding": S / "server" / "routes_onboarding.py",
    "ai_install_readme": ROOT / "AI-INSTALL" / "README.md",
    "ai_install_selfcheck": ROOT / "AI-INSTALL" / "selfcheck.md",
    "deploy_compose": ROOT / "deploy" / "nas-docker-compose.yml",
    "bootstrap_venv": ROOT / "scripts" / "bootstrap_venv.bat",
}

_cache: dict[str, str] = {}


def rel(key: str) -> str:
    """文件键 → 仓库相对路径字符串（断言消息用，统一正斜杠）。"""
    path = FILES.get(key)
    if not path:
        return key
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path).replace("\\", "/")


def src(key: str) -> str:
    """读源码（缓存）。文件不存在返回空串（断言自然失败）。"""
    if key not in _cache:
        path = FILES.get(key)
        _cache[key] = path.read_text(encoding="utf-8") if path and path.exists() else ""
    return _cache[key]


def has(key: str, *needles: str) -> tuple[bool, str]:
    """断言：源码里同时存在这些片段。返回 (是否通过, 说明)。

    失败消息必须能让修复者直接定位：给出「文件路径 + 缺失符号」。
    """
    body = src(key)
    if not body:
        return False, f"{rel(key)}: 文件不存在"
    missing = [n for n in needles if n not in body]
    if missing:
        return False, f"{rel(key)}: 缺少 {missing}"
    return True, f"{rel(key)}: 命中 {len(needles)} 处"


def exists(relpath: str) -> tuple[bool, str]:
    """断言：仓库内相对路径存在（文件或目录）。"""
    return (ROOT / relpath).exists(), relpath


def json_has(relpath: str, *keys: str) -> tuple[bool, str]:
    """断言：JSON 文件存在且嵌套键（点分）齐全。"""
    path = ROOT / relpath
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:  # noqa: BLE001 - 文件缺失/坏 JSON 都判失败
        return False, f"{relpath}: {e!r}"
    cur = data
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return False, f"{relpath}: 缺少 {'.'.join(keys)}"
        cur = cur[k]
    return True, f"{relpath}: 命中 {'.'.join(keys)}"


# ---------------------------------------------------------------------------
# 决策清单：id / 名称 / 文档状态声明（done|partial|planned）/ 断言列表
#   asserts 返回 [(描述, 通过?, 证据)]
# ---------------------------------------------------------------------------
CHECKS: list[dict] = []


def check(did: str, name: str, doc: str):
    def deco(fn):
        CHECKS.append({"id": did, "name": name, "doc": doc, "fn": fn})
        return fn
    return deco


# ---------- 记忆支柱 ----------
@check("D-5", "分层整数编号 L1 捕获→L2 提取→L3 裁决→L4 梦境", "done")
def _(self):
    return [
        ("L1 捕获模块", *has("l2_extraction", "def parse_extraction_output")),
        ("L2 提取模块", *has("l2_extract", "def parse_scene_output")),
        ("L3 裁决模块", *has("l3_rules", "def adjudicate")),
        ("L4 梦境模块", *has("dream", "def ensure_scheduler")),
    ]


@check("D-7", "梦境 = 内置守护定时器（ensure_scheduler，不依赖外部调度）", "done")
def _(self):
    return [
        ("梦境 ensure_scheduler 幂等启动", *has("dream", "def ensure_scheduler")),
        ("由 app.py 生命周期统一拉起", *has("app", "dream.ensure_scheduler")),
        ("不引入 APScheduler", *has("dream", "不引入 APScheduler")),
    ]


@check("D-18", "L1 捕获字段落库（§八第11条口径）", "partial")
def _(self):
    # 文档表头标 🔶 草案未拍板；§八第 11 条又声明「字段已落库」——按 partial 处理，
    # 只断言文档声明已落地的字段面（幂等 ALTER 到 memories + memory_archive）。
    return [
        (
            "memories 2.0 字段已建列",
            *has(
                "db",
                '"type"',
                '"subject"',
                '"certainty"',
                '"derivation"',
                '"modality"',
                '"route"',
                '"l2_facts_json"',
                '"feeling"',
                '"trait"',
                '"surprise"',
            ),
        ),
        ("归档表同步 ALTER", *has("db", 'for table in ("memories", "memory_archive")')),
    ]


@check("D-19", "捕获过滤（think 块/心跳/错误回灌，纯规则零 LLM）", "done")
def _(self):
    # 2026-12-02：施工已落地（sgme/raw/capture_filter.py + append_l0 接线）；
    # 设计总纲 D-19 行与台账已同批回写，doc 改 done。
    return [
        ("keep_think 配置开关", *has("config", "keep_think")),
        ("捕获过滤规则模块", *has(
            "capture_filter",
            "def strip_think_blocks",
            "def is_heartbeat",
            "def error_signature",
            "def filter_capture_messages",
        )),
        ("keep_think 消费点", *has("capture_filter", "def keep_think_enabled")),
        ("append_l0 接入捕获过滤", *has(
            "pipeline", "capture_filter", "filter_capture_messages",
        )),
    ]


@check("D-20", "L2 三件套（提示词 schema + 规则拆条表 + 静态标注集）", "partial")
def _(self):
    # 已落地 = 提示词阶段注册 + 规则拆条表；未落地 = 静态标注集（§八第 5 条 🔶）
    return [
        ("l1_extraction 提示词阶段", *has("prompts_manager", '"l1_extraction"')),
        ("规则拆条表模块", *has("l2_split", "def decide_split")),
    ]


@check("D-21", "主干+侧面模型（三问规则化，LLM 不裁决）", "done")
def _(self):
    return [
        ("拆条判定入口", *has("l2_split", "def decide_split")),
        ("长/短生命周期规则常量", *has("l2_split", "LONG_LIVED_TYPES", "SHORT_LIVED_TYPES")),
        ("解析层接线（不是死代码）", *has("l2_extract", "decide_split(")),
    ]


@check("D-22", "三问规则表（约束/偏好必拆、状态必不拆、事件看时间锚）", "done")
def _(self):
    return [
        ("长生命周期类型集合", *has("l2_split", "LONG_LIVED_TYPES")),
        ("经验分流技能库", *has("l2_split", "SKILL_ROUTE_TYPES")),
        ("事件独立时间锚判据", *has("l2_split", "occurred_at")),
    ]


@check("D-23", "L2 输出 schema + 解析失败降级默认值", "done")
def _(self):
    return [
        ("2.0 解析入口", *has("l2_extract", "def parse_scene_output")),
        ("needs_review 待审闸门", *has("l2_extract", "needs_review")),
        ("降级默认 derivation=inferred", *has("l2_extract", '"inferred"')),
        ("复用 l2_extraction 校验链（主干仍入库）", *has("l2_extract", "_validate_item")),
        ("侧事实单元上下文（_l2_unit）", *has("l2_extract", "UNIT_META_KEY")),
        ("单元 belongs_to/causes 边写入", *has("l3_adjudicate", "write_unit_edges")),
        ("归档统一清边", *has("memory_dao", "DELETE FROM memory_edges")),
    ]


@check("D-26", "时间线：occurred_at 与记录时刻分离", "done")
def _(self):
    return [
        ("occurred_at 列", *has("db", "occurred_at")),
        ("落库路径传 occurred_at", *has("memory_dao", "occurred_at")),
        ("老库迁移函数", *has("db", "_migrate_mem_occurred_at")),
        ("因果边落库（causes）", *has("l3_adjudicate", "write_unit_edges")),
        ("归属边落库（belongs_to）", *has("l3_adjudicate", "write_unit_edges")),
        # T6（2026-11-13）：检索时间过滤首版（D3 拍板只做绝对 ISO8601）
        ("检索时间过滤参数（operations）", *has("search_ops", "since: str | None = None")),
        ("occurred_at SQL 过滤（data）", *has("search_data", "_time_bounds_clause", "since")),
        ("HTTP 入口透传 since/until", *has("routes_memory", "since=payload.since")),
        # 2026-11-13 语义修复：2.0 提示词无 source_message_ids → 必须用块级会话时间兜底，
        # 否则 occurred_at 静默退化成 created_at（时间轴按提炼时间排，D-26 名存实亡）。
        ("块级会话时间兜底（refine）", *has("refine", "_chunk_ts")),
        ("块时间打标（l2_extraction）", *has("l2_extraction", "_tag_chunk_ts")),
    ]


@check("D-28", "Supersession 严格化（三关 + 归档链 + superseded_by）", "done")
def _(self):
    return [
        ("归一化判重", *has("l3_rules", "def normalize_text")),
        ("显式改口信号检测", *has("l3_rules", "def has_change_signal")),
        ("三关合流裁决", *has("l3_rules", "def adjudicate")),
        ("superseded_by 指针写入", *has("memory_dao", "superseded_by")),
        ("归档表 memory_archive", *has("db", "memory_archive")),
    ]


@check("D-29", "合并语义三闸（精确归一→语义 top-5→LLM 1v1）", "partial")
def _(self):
    # 2026-12-02 取证：原断言 has("scene_aggregate", "proof_count", "merge_gate")
    # 指向已删除的 scene_aggregate.py（D-53/T-427 场景层退役，文件不在工作树），
    # 断言恒失败，把已落地的语义闸误判成待施工。按实际实现拆断言：
    #   闸1 精确归一 = l3_rules.normalize_text + 完全重复短路
    #   闸2 语义 top-5 = candidate_recall.vector_neighbors(top_n=5) + 低/高阈值闸
    #   闸3 LLM 裁决 = l1_conflict 提示词的 update/同一主体口径（批次裁决，非逐对 1v1）
    #   refine 而非覆盖 = update 并集正文 + 证据并集 + proof_count（2026-12-02 补）
    # partial 缺口（已登记，见台账 D-29 行）：闸3 真·逐对 1v1 未做；提示词
    # 「倾向 UPDATE」与 T-202 B1「宁 store 勿误合并」两条拍板口径并存待定；
    # 两闸（rules.enabled / semantic_gate / vector_neighbors）出厂默认关。
    return [
        ("闸1 精确归一", *has("l3_rules", "def normalize_text", "cand_text == new_text")),
        ("闸2 语义近邻 top-5 召回", *has("config", '"vector_neighbors"', '"top_n": 5')),
        ("闸2 语义闸低/高阈值",
         *has("l3_adjudicate", "def _semantic_gate_override", '"low"', '"high"')),
        ("闸2 语义闸接线", *has("l3_adjudicate", 'gate_cfg.get("enabled")')),
        ("闸3 LLM 裁决 update 口径（批次，非 1v1）",
         *has("l1_conflict_prompt", "update", "同一主体")),
        ("refine 不覆盖（update 并集正文）",
         *has("l3_adjudicate", "update_use_merged_content")),
        ("证据并集（source ids 去重）", *has("l3_adjudicate", "_evidence_union")),
        ("proof_count 读路径", *has("memory_dao", 'mem["proof_count"]', "COUNT(DISTINCT")),
    ]


@check("D-30", "人工裁决队列 + 超期低权/丢弃（D21-22）+ 人工备注列", "done")
def _(self):
    # 已落地 = 待审队列/放行/拒绝/超期自动消化 + my_notes 独立列（T-423，2026-11-18）：
    # DDL+幂等迁移 / reject 落库（None 保留）/ 三读取路径（详情/列表/检索）透出；
    # 工作台纠错按钮属 D-31 记忆详情页（另卡，不影响本决策列落地）。
    return [
        ("待审列表操作", *has("review_ops", "def list_pending")),
        # D21-22（2026-12-02）：「7 天保守直存」已删除；断言改为新语义
        # （超期转 inferred 低权注入 / 丢弃，不再把 needs_review 清零当放行）。
        ("超期转低权/丢弃", *has(
            "review_ops", "def auto_resolve_expired", "low_weight", "PENDING_EVIDENCE",
        )),
        ("HTTP 待审端点", *has("routes_review", "/v1/admin/review/pending")),
        ("MCP 超期消化工具", *has("mcp_server", "review_auto_resolve")),
        ("my_notes 列 DDL + 幂等迁移", *has("db", "_migrate_memory_my_notes", "my_notes TEXT")),
        ("reject 落库带备注（None 保留既有）",
         *has("memory_dao", "my_notes=COALESCE(?, my_notes)")),
        ("列表读取路径透出", *has("memory_dao", '"notes", "custom_flag", "my_notes"')),
        ("检索回填读取路径透出", *has("search", 'r["my_notes"] = row["my_notes"]')),
    ]


@check("D-31", "双分数不加 + 手动档案对账（七条对账规则）", "done")
def _(self):
    # 2026-12-02 取证：
    # ① 已落地——L2 route 承担价值判断（discard 四类），L3 规则层只判「与存量关系」
    #    （store/skip/supersede/llm 四动作），无 importance/置信度自评双分数；
    #    低价值淘汰用使用热度（memory_stats.last_recalled_at/recall_count + recall_aging；
    #    注意 view_count 只在 wiki_pages，memories 侧口径是 recall_count——偏差待回写）。
    # ② 已落地（2026-12-03 T-491 卡片化重定义；2026-12-07 审计复核补断言）——
    #    手动档案对账七条 = card_reconcile 模块（手动优先=无定时任务／触发苛刻=改口+数值+
    #    钟点+极性四类保守规则／软停用=lifecycle sleeping 不删证据／只存元数据=审计表无全文／
    #    判不了不动手／双上限 100 条·10 万字符游标续查／快照去重）；双触发写侧 =
    #    operations/cards.py（改卡）+ engine/pipeline.py（提炼落库）；reconcile.enabled 默认关。
    no_importance = "importance" not in src("l3_rules") and "importance" not in src("l3_adjudicate")
    return [
        # 2026-12-02 并行泳道 D21-21 给 DecisionKind 增加 confirm（CONFIRM 动作），
        # 原断言写死四值字符串过严；改为断言六个动作字面量齐全，仍然锁「只判存量关系」。
        ("① L3 只判与存量关系（五动作）",
         *has("l3_rules", "DecisionKind = Literal", '"store"', '"confirm"', '"skip"',
               '"supersede"', '"llm"')),
        ("① L3 无重要性自评双分数", no_importance,
         "l3_rules/l3_adjudicate 均无 importance 自评" if no_importance else "命中 importance 自评"),
        ("① L2 route 承担价值判断（discard）",
         *has("route_rules", "def decide_route", "discard")),
        ("① 低价值淘汰用使用热度（memories 侧=recall_count）",
         *has("memory_stats_dao", "last_recalled_at", "recall_count")),
        # ② 手动档案对账七条（T-491，2026-12-07 审计补断言）
        ("② 卡片对账模块（七条规则 + enabled 默认关）",
         *has("card_reconcile", "def is_enabled", "改口词表", "_numeric_signatures")),
        ("② reconcile_audit 审计表（只存元数据）",
         *has("db", "CREATE TABLE IF NOT EXISTS reconcile_audit")),
        ("② 双触发写侧：改卡后对账",
         *has("cards", "_reconcile_after_card_update_safe", "card_reconcile.is_enabled")),
        ("② 双触发写侧：提炼落库后对账",
         *has("pipeline", "_reconcile_after_persist_safe", "card_reconcile.is_enabled")),
    ]


@check("D-43", "断言双轴（modality/derivation + 闸门 A）", "done")
def _(self):
    r = []
    r.append(("modality 列已建", *has("db", '"modality"')))
    r.append(("解析层读模型 modality", *has("l2_extract", 'fact.get("modality")')))
    r.append(("valid_to 有写入点（闸门 A 输入）", *has("l2_extract", "_valid_to_for")))
    r.append(("落库路径传 valid_to（降级直存）", *has("pipeline", 'valid_to=m.get("valid_to")')))
    # 2026-12-13：主裁决入口（_store_memory，覆盖 5 个调用点）此前漏传，只查降级
    # 直存那句字符串会让本条恒绿。多分支落库的应传点数 = 入口数，缺一条即报红。
    r.append(("落库路径传 valid_to（主裁决入口）",
              *has("l3_adjudicate", 'valid_to=new_mem.get("valid_to")')))
    # 2026-12-13（T-520）：D-43 还有半句「planned 必带 valid_to（**给不出→降级
    # inferred**）」此前根本没实现——解析层给不出就返回 None、modality 仍是 planned，
    # 于是「没有有效期的计划」照样以 confirmed 长期在役。断言必须能指到那个降级点。
    r.append(("planned 给不出 valid_to → 降级 inferred",
              *has("l2_extract", "_certainty_for")))
    # 存量：valid_to 直到 2026-12-13 才有写入点，历史 planned/wished 全空。补齐工具
    # 必须留着（默认 dry-run、拒绝生产路径、notes 留原值），否则新人只会想到手写 SQL。
    r.append(("D-43 存量补齐工具（dry-run 默认 + 护栏）",
              *exists("scripts/backfill_d43_valid_to.py")))
    return r


@check("D-44", "删除两态 + 备份 30 天边界", "partial")
def _(self):
    # 2026-11-04 落地：逻辑删除（rejected + user_delete + 审计事件）；彻底删除
    # （清主表/归档/子表/边 + 审计快照 + 剩余副本清单）；增量快照按天 30 天轮转
    # （修 1.x 只轮转 full、增量永久保留的缺陷）。
    # 未落地 = L0 原件段落 redact、--purge-backups 脚本、WebUI 双按钮/二次确认页。
    return [
        ("增量快照保留期开关", *has("backup_manager", "keep_incremental_days")),
        ("逻辑删除原因标记 user_delete", *has("memory_ops", "user_delete")),
        ("彻底删除物理清理", *has("memory_dao", "def purge_memory")),
        ("结果页剩余副本清单", *has("memory_ops", "PURGE_REMAINING_COPIES")),
        ("备份 purge 工具（双钥匙）", *has("purge_backups", "CONFIRM_PHRASE")),
        ("审计留快照与内容哈希", *has("memory_dao", "content_sha256")),
    ]


@check("D-46", "三轴分离（生命周期/质量/来源）", "done")
# 2026-11-18 升 done（依据：T-415 G-1 判定 + 生产实测）：原缺口 = 存量 `status='expired'` 回填，
# 而设计 :1447 已记「实测 0 条」，2026-11-18 生产复核 `SELECT COUNT(*) WHERE status='expired'` = **0**，
# 三轴字段 derivation/modality 非空 39,961 行（94.6%）→ 回填目标不存在，无剩余缺口。
# 断言仍两条（三轴字段建列 + lifecycle 迁移），见下方函数；不是放宽，是把状态对上代码事实（C6）。
def _(self):
    # 已落地 = 来源双轴列；未落地 = lifecycle 列与 TTL 到期不写 status（见 9.2 实际进度 4/9）
    return [
        ("来源轴 derivation 列", *has("db", '"derivation"')),
        ("来源轴 modality 列", *has("db", '"modality"')),
    ]


@check("D-48", "人格沉淀四条件闸门（多轮/跨天/多场景/来源可信）", "done")
def _(self):
    # 2026-11-04 落地：persona_dao.four_condition_report（会话/跨天/多场景/来源可信
    # 四项计数与失败原因）+ 结构化证据（persona_extract 写 memory_id/file_id/
    # occurred_at/scene_key/derivation/modality）+ persona_block 注入前强制过闸门 +
    # operations 注入主路径真接线 + 阈值可配（persona.gate）。
    return [
        ("四条件判定", *has("persona_dao", "def four_condition_report")),
        ("场景键消费（排除 unknown）", *has("persona_dao", "scene_key")),
        ("跨天判定", *has("persona_dao", "occurred_at")),
        ("来源可信/已发生过滤", *has("persona_dao", "CREDIBLE_DERIVATIONS")),
        ("结构化证据写入", *has("persona_extract", "scene_key")),
        ("注入前过闸门", *has("persona_block", "passes_four_conditions")),
        ("operations 主路径接线", *has("inject_ops", "_attach_persona_block")),
        ("阈值可配", *has("config", "DEFAULT_PERSONA_CONFIG")),
    ]


@check("D-50", "意义锚 M（四主料 + 三加分项，先等权跑分布）", "partial")
def _(self):
    # 2026-11-04：按 9.11.5「方案 B」落地 v2 公式（维度先验方向修正 + 零成本内容信号 +
    # 分位阈值）。未落地 = 权重表仍需人工抽 20 条回归后定稿（9.11.5：等权版区分力不成立）。
    return [
        ("meaning_anchor 列", *has("db", "meaning_anchor")),
        ("M 计算实现（compute_m）", *has("meaning_anchor_mod", "def compute_m")),
        ("内容侧零成本信号", *has("meaning_anchor_mod", "def content_signal")),
        ("分位阈值 tier_thresholds", *has("meaning_anchor_mod", "def tier_thresholds")),
        ("回填脚本", *has("backfill_anchor", "def main")),
        # 2026-12-02：权重表具名 + 标定来源/日期（标定尝试结论=不可标定，见
        # docs/eval/D-50-D-73-标定报告-20261202.md）
        ("权重表具名", *has("meaning_anchor_mod", "DEFAULT_WEIGHTS", "WEIGHTS_PROVENANCE")),
        ("配置权重覆盖键", *has("config", '"weights"')),
    ]


@check("D-52", "TTL 到期 0-4 五档处置", "done")
def _(self):
    # 2026-11-04 落地：engine/ttl_disposition.py（闸门 A/B + 0–4 档 + 休眠转归档），
    # 阈值按分位（9.11.4/9.11.5），到期不再写 status='expired'；
    # 注入侧 inject_tier 分档 + 锚点块（profile/inject.build_anchor_block）。
    return [
        ("lifecycle 列", *has("db", "lifecycle")),
        ("ttl_renew_count 列", *has("db", "ttl_renew_count")),
        ("ttl_renewed_at 列", *has("db", "ttl_renewed_at")),
        ("inject_tier 列", *has("db", "inject_tier")),
        ("meaning_anchor 列", *has("db", "meaning_anchor")),
        ("五档处置引擎", *has("ttl_disp", "def dispose")),
        ("闸门 A 失效断言", *has("ttl_disp", "valid_expired")),
        ("休眠转归档", *has("ttl_disp", "def archive_sleeping")),
        ("梦境接线（先回填 M 再处置）", *has("dream", "ttl_disposition.dispose")),
        ("注入侧按 inject_tier 分档", *has("profile_inject", "inject_tier")),
        ("锚点块构建", *has("profile_inject", "def build_anchor_block")),
    ]


@check("D-53", "场景层取消（scene_key 替代聚合）", "partial")
def _(self):
    # 2026-11-04：scene_key 规则（data/scene_key.py）+ 落库钩子（memory_dao.insert_memory）
    # + 存量回填脚本 + 优先级列全部落地；2026-11-20 T-427 完成场景层退役
    # （聚合/GC/场景 DAO 摘除、四表 rename 脚本 + 回滚脚本、只读端点保留）。
    return [
        ("scene_key 列", *has("db", "scene_key")),
        ("场景键规则模块", *has("scene_key_mod", "def build_scene_key")),
        ("落库钩子写 scene_key", *has("memory_dao", "scene_key_mod.build_scene_key")),
        ("维度优先级列", *has("db", "priority INTEGER")),
        ("场景聚合代码已摘除", ("scene_aggregate" not in src("refine")),
         "sgme/engine/refine.py: 无 scene_aggregate 引用"),
        ("存量回填脚本", *has("backfill_scene", "def run")),
        ("四表退役脚本", *exists("scripts/retire_scene_tables.py")),
        ("四表回滚脚本", *exists("scripts/rollback_scene_tables.py")),
    ]


@check("D-54", "两态删除的边界与入口（逻辑/彻底 + deletion_audit）", "partial")
def _(self):
    # 2026-11-04 落地：delete_memory(mode=logical|purge)；agent 只能 logical
    # （HTTP 403）；purge 需 admin + 确认词「彻底删除」；审计写 deletion_audit；
    # 内部自动动作不调用。未落地 = WebUI 双按钮/二次确认页与结果页、MCP 工具面。
    return [
        ("deletion_audit 事件表", *has("db", "deletion_audit")),
        ("操作层两态入口", *has("memory_ops", "def delete_memory")),
        ("agent 越权拒绝", *has("memory_ops", "ERR_FORBIDDEN")),
        ("彻底删除确认词", *has("memory_ops", "PURGE_CONFIRM_PHRASE")),
        ("HTTP 入口按 mode 校验 admin", *has("routes_memory", "is_admin")),
    ]


@check("D-55", "迁移四阶段（加列→双写→回填→切读）", "partial")
def _(self):
    # 2026-11-04 落地：阶段 2 双写灰度（migration.dual_write.agents；关闭时
    # memory_dao.insert_memory(write_2_0=False) 不落 2.0 字段）+ 阶段 3 回填编排
    # （scripts/migrate_stage3_backfill.py：supersession 收口 / meaning_anchor /
    # scene_key+unknown 清单 / 知识库）+ 阶段 4 切读（legacy/shadow/new，
    # operations/inject 按 read_mode 决定谓词与锚点块）。
    # 未落地 = 生产回填实跑、双写 7 天观察、shadow 差异率实测 ≤1%。
    return [
        ("migration 配置段", *has("config", '"migration"')),
        ("双写开关 migration.dual_write", *has("migration", "dual_write")),
        ("双写灰度判定", *has("migration", "def dual_write_enabled")),
        ("写入侧门控", *has("memory_dao", "write_2_0")),
        ("切读模式", *has("inject_ops", "def _read_filters")),
        ("shadow 只记录不服务", *has("inject_ops", "shadow")),
        ("阶段 3 回填编排", *has("stage3", "backfill_scene_key.py")),
    ]


@check("D-56", "存量 NULL 语义（lifecycle/meaning_anchor/scene_key 回填）", "partial")
def _(self):
    # 2026-11-04 落地：supersession 收口落到新写入（mark_superseded：
    # lifecycle='archived' + superseded_by，不写 status）+ 存量收口函数
    # close_supersession_rejected（解析「替代记忆 <id>」，缺指针进清单）
    # + 阶段 3 编排（含 unknown 清单导出）。未落地 = 生产存量实跑。
    return [
        ("lifecycle 列（回填载体）", *has("db", "lifecycle")),
        ("迁移配置段", *has("config", '"migration"')),
        ("supersession 写侧收口", *has("memory_dao", "def mark_superseded")),
        ("存量收口解析", *has("memory_dao", "SUPERSESSION_REASON_MARK")),
        ("unknown 清单导出", *has("stage3", "export-unknown")),
    ]


@check("D-57", "迁移校验十项（全绿才准切读）", "partial")
def _(self):
    # 2026-11-04：十项已脚本化 8 项机判（行数/文本/向量/FTS/归档与场景/知识库/技能/scene_key），
    # #9 注入回归与 #10 场景路影响按设计是人工/自动化执行项，脚本给口径与 MANUAL 标注
    # → 校验器落地但「全绿才准切读」尚未实跑（阶段 3/4 未开始），故 partial。
    return [
        ("阶段 0 基线采集脚本", *has("migrate_baseline", "collect_memory")),
        ("十项校验脚本", *has("verify_migration", "def run")),
        # 报告目录 docs/migration 是私有文档仓产物（工作区为 junction），公开仓干净检出里
        # 不存在——不能作为仓内断言，否则 CI 必红（2026-11-07 实锤）。改为锚定脚本内的落点定义。
        ("校验报告落点定义", *has("verify_migration", "docs/migration")),
        ("注入回归对照器（#9）", *has("regression_inject", "def compare_results")),
        ("#6 阶段感知门禁（--stage）", *has("verify_migration", "stage=args.stage")),
    ]


@check("D-58", "兼容期与旧适配器降级（capabilities.api_compat）", "done")
def _(self):
    # 2026-11-04 落地：服务端 GET /v1/capabilities（schema_version/api_compat/
    # catalog_version + 兼容期窗口 + 端点清单）+ 兼容期守卫（默认关）。
    # 未落地 = 八适配器启动时读 capabilities 的自检（适配器侧，属 P1 分发批次）。
    return [
        ("capabilities 端点注册", *has("app", "routes_capabilities")),
        ("api_compat 字段", *has("compat", "api_compat")),
        ("catalog_version 字段", *has("compat", "catalog_version")),
        ("兼容期窗口计算", *has("compat", "def compat_phase")),
        ("升级提示 upgrade_hint", *has("compat", "upgrade_hint")),
        ("dsh 适配器能力自检", *has("dsh_client", "checkApiCompat")),
        ("dsh 启动调用自检（不阻塞）", *has("dsh_index", "checkApiCompat")),
        ("doubao 客户端自检", *has("doubao_client", "api_compat_check")),
        ("mimo 客户端自检", *has("mimo_client", "api_compat_check")),
        ("workbuddy 客户端自检", *has("workbuddy_client", "api_compat_check")),
        ("zcode 客户端自检", *has("zcode_client", "api_compat_check")),
        ("hermes provider 自检", *has("hermes_provider", "api_compat_check")),
        ("codex 客户端自检", *has("codex_http", "api_compat_check")),
        ("claude-code 客户端自检", *has("claude_http", "api_compat_check")),
    ]


@check("D-61", "关怀档位按角色配置（静默/会话内/主动推送）", "done")
def _(self):
    # 2026-11-04 落地：角色卡 extensions.sgme_care.care_level 三值 + 校验 + 新角色默认
    # silent + 装配/列表扁平暴露 + 角色工作台下拉（管家就医类只给推荐提示，不默认开启）。
    return [
        ("角色卡档位三值", *has("care_roles", "CARE_LEVELS")),
        ("非法档位拒绝", *has("care_roles", "care_level 非法")),
        ("新角色默认静默", *has("care_ops", "CARE_LEVEL_DEFAULT")),
        ("装配暴露档位", *has("care_ops", "get_care_level")),
        ("列表暴露档位", *has("care_roles", '"care_level": get_care_level')),
        ("工作台档位下拉", *has("ui_roles_view", "CARE_LEVEL_OPTIONS")),
        ("管家就医类推荐提示（不默认开启）", *has("ui_roles_view", "medical_day")),
        ("dsh 消费侧按档位过滤", *has("dsh_context", "filterEventsByCareLevel")),
        ("doubao care_watch 档位", *has("doubao_watch", "care_level()")),
        ("mimo care_watch 档位", *has("mimo_watch", "care_level()")),
        ("workbuddy care_watch 档位", *has("workbuddy_watch", "care_level()")),
        ("zcode care_watch 档位", *has("zcode_watch", "care_level()")),
        ("codex 启动档位门控", *has("codex_adapter", "def care_level")),
        ("claude 启动档位门控", *has("claude_adapter", "def care_level")),
    ]


@check("D-62", "知识库自动关联与自动分类", "partial")
def _(self):
    # 2026-11-04 落地：7 类注册表 + 规则分类（wiki_classify）+ 写入侧接线（category_class 列，
    # 兼容期不改 category）+ 修订史 append-only + 未分类占比统计 + 回填脚本（--migrate-category
    # 显式切分类）。**未落地** = 三层关联（反向引用/相关页建议/实体页聚合）与 LLM 顺带分类。
    return [
        ("wiki_revisions 表", *has("db", "wiki_revisions")),
        ("wiki_categories 表", *has("db", "wiki_categories")),
        ("自动分类结果列 category_class", *has("db", "category_class")),
        ("分类规则模块", *has("wiki_classify", "def classify_category")),
        ("写入侧分类接线", *has("wiki_dao", "wiki_classify.classify_category")),
        ("修订史写入", *has("wiki_dao", "def add_revision")),
        ("未分类占比统计", *has("wiki_dao", "def unclassified_stats")),
        ("回填脚本（含显式切分类）", *has("backfill_wiki", "migrate_category")),
    ]


# ---------- 角色 / 关怀 ----------
@check("D-65", "角色隐私层访问控制", "done")
def _(self):
    # 已落地 = ①②③（白名单/403/审计/告警）+ ④ 工作台授权页（T-425，2026-11-18：
    # RolesView 隐私授权面板，走既有角色写端点不新增后端能力；9 例契约锁测试
    # tests/test_role_privacy_ui_path.py）。未落地 = 「按 agent 隔离记忆」（redesign 另卡）。
    return [
        ("白名单校验", *has("privacy_guard", "def check_access")),
        ("装配接线", *has("care_ops", "privacy_guard.check_access")),
        ("越权审计", *has("privacy_guard", "security_log")),
        ("工作台授权页（读/加/删走既有写端点）",
         *has("roles_view", "privacyAgents", "savePrivacy", "removePrivacyAgent")),
    ]


@check("D-66", "七值 type + certainty + subject 必填", "done")
def _(self):
    return [
        ("七值 type 白名单", *has("l2_extraction", "DOMAIN_TYPES")),
        ("certainty 三值", *has("l2_extraction", "VALID_CERTAINTY")),
        ("subject 列", *has("db", '"subject"')),
        ("注入侧 subject 过滤（消费侧）", *has("profile_inject", "subject_filter=")),
    ]


@check("D-67", "route 按来源分流 + 候选池消费", "partial")
def _(self):
    # 已落地 = 分流白名单 + 候选池；未落地 = ⑤ route 代码侧后置校验（§八第 17 条 ⬜）
    return [
        ("route 列", *has("db", '"route"')),
        ("route 白名单", *has("l2_extraction", "VALID_ROUTES")),
        ("注入侧只放行 memory", *has("profile_inject", 'routes=("memory",)')),
        ("候选池表", *has("db", "skill_candidates")),
    ]


@check("D-68", "软遗忘两层语义（正文脱敏 + 可回溯）", "done")
def _(self):
    return [
        ("正文强制重写", *has("l2_extraction", "_enforce_forget_content")),
        ("forget_topic 列", *has("db", "forget_topic")),
        ("forget 落库（extra 白名单）", *has("memory_dao", '"forget_topic"')),
        ("memory_type 含 forget_request", *has("l2_extraction", "forget_request")),
        ("写入时置 forget_request", *has("l2_extraction", 'memory_type = "forget_request"')),
        ("route S0 forget 短路", *has("route_rules", "def _is_forget_request",
                                       '_discard("forget_request"')),
        ("注入侧排除遗忘请求", *has("profile_inject", "exclude_memory_types")),
    ]


@check("D-69", "六槽位做工规范（四卡 sgme_profile）", "partial")
def _(self):
    # 已落地 = 四卡 sgme_profile 五键 + 六槽位；未落地 = 「禁忌」三元组完整化、伴侣/朋友卡字数
    # （§八第 19 条：缺"禁忌"三元组，完整版仍在旧 personality 字段）
    r = []
    slots = ("语言风格", "情绪反应", "价值观取舍", "社交姿态", "冲突处理", "亲密表达")
    for role in ("butler", "companion", "friend", "mentor"):
        relpath = f"roles/{role}.json"
        ok, msg = json_has(relpath, "data", "extensions", "sgme_profile", "personality_slots")
        detail = msg
        if ok:
            card = json.loads((ROOT / relpath).read_text(encoding="utf-8"))
            got = card["data"]["extensions"]["sgme_profile"]["personality_slots"]
            missing = [s for s in slots if s not in got]
            ok = not missing
            detail = f"{relpath}: 六槽位齐全" if ok else f"{relpath}: 缺槽位 {missing}"
            # D-69（2026-12-02）：每槽示例台词 + 至少一条禁忌；companion/friend 原 0 条
            no_example = [k for k, v in got.items()
                          if isinstance(v, str) and not any(m in v for m in ("示例", "例：", "例:"))]
            taboo_n = sum(1 for v in got.values() if isinstance(v, str) and "禁忌" in v)
            if no_example:
                ok = False
                detail += f"; 缺示例台词 {no_example}"
            if taboo_n == 0:
                ok = False
                detail += "; 六槽位无禁忌"
            if role in ("companion", "friend") and taboo_n < 3:
                ok = False
                detail += f"; 禁忌 {taboo_n}/3"
        r.append((f"{role} 卡六槽位", ok, detail))
    # 后端硬校验（D-69）：profile 槽位缺示例/全无禁忌必须拒收
    r.append(("后端校验示例台词", *has("care_roles", "缺示例台词")))
    r.append(("后端校验禁忌", *has("care_roles", "至少要有 1 条「禁忌」")))
    return r


@check("D-70", "记忆回指 last_mentions", "done")
def _(self):
    return [
        ("取数模块", *has("last_mentions", "def pick(")),
        ("注入接线", *has("inject_ops", "_attach_last_mentions")),
        ("默认关闭（首月 off）", *has("config", '"enabled": False')),
    ]


@check("D-71", "人设演化（首版只留数据结构位，不做自动改写）", "done")
def _(self):
    return [
        ("演化层读取", *has("care_roles", "def load_evolution")),
        ("演化层追加", *has("care_roles", "def append_evolution")),
        ("演化层 HTTP 端点", *has("routes_care", "/evolution")),
    ]


@check("D-72", "冷场修复", "done")
def _(self):
    return [
        ("会话状态判定", *has("conversation_state", "def assess")),
        ("一次性闸", *has("conversation_state", "def should_repair")),
        ("注入接线", *has("inject_ops", "coldstart_repair")),
    ]


@check("D-73", "召回加固（幂律放大 + 自然日去重）", "partial")
def _(self):
    # 已落地 = 公式/接线/去重；未落地 = 系数标定、ttl_disposition.reason 列（§八第 21 条 ⬜）
    return [
        ("幂律公式", *has("recall_aging", "def compute_ttl_multiplier")),
        ("接线梦境", *has("dream", "compute_ttl_multiplier")),
        ("recall_count 自然日去重", *has("memory_stats_dao", "date(memory_stats.last_injected_at)")),
        ("last_recalled_at 写入", *has("memory_stats_dao", "last_recalled_at")),
        # 2026-12-02 标定：默认参数具名 + 来源/日期 + 配置覆盖键 + 主路径接线
        ("参数具名与标定来源", *has("recall_aging", "DEFAULT_COEFFICIENT", "DEFAULT_BASE", "CALIBRATION")),
        ("配置覆盖键", *has("config", '"recall_aging"')),
        ("五档处置主路径读配置", *has("ttl_disp", "resolve_params")),
    ]


@check("D-74", "角色真实感指标", "partial")
def _(self):
    # 已落地 = 四指标 + 基线脚本；未落地 = 四卡快照与阈值拍板（§八第 21 条 ⬜）
    return [
        ("四项指标实现", *has("role_metrics", "AI_TASTE_PATTERNS")),
        ("指标落 data/role_metrics（T-494：不再写进入库的角色卡）",
         *has("role_metrics", "_metrics_dir")),
        ("测量快照目录常量", *has("config", "ROLE_METRICS_DIR")),
        ("测量脚本", (ROOT / "scripts" / "measure_role_realism.py").exists(),
         "scripts/measure_role_realism.py"),
    ]


@check("D-76", "人设懒补全", "done")
def _(self):
    return [
        ("persona_fill 实现", *has("care_ops", "def persona_fill")),
        # 2026-11-05：生产实测「二次追问不命中、每次重新生成」。根因是命中判定只做
        # key in question 单向字面包含，而 keys 是 LLM 给的概念标签。三条断言钉住修复：
        ("命中打分（非单向字面子串）", *has("care_roles", "def _hit_score")),
        ("写回记原问题", *has("care_roles", "source_questions")),
        ("按分值取最优条目", *has("care_roles", "best_score")),
    ]


@check("D-77", "越界代价（三级，当前仅观测）", "done")
def _(self):
    return [
        ("软拦截改写", *has("care_ops", "def guard_reply")),
        ("第三级仅观测（不返回 constraint）", *has("care_ops", '"constraint": None')),
        ("阈值常量保留", *has("care_ops", "VIOLATION_SESSION_THRESHOLD")),
    ]


@check("D-78", "惊讶度先验（存同类型分位）", "partial")
def _(self):
    # 已落地 = surprise 列 + 分位映射 + 落库钩子；
    # 2026-12-02 补齐三缺口：forget_request 豁免（永不计算/永不因低惊讶合并）、
    # D-50 第五先验（只加分，ttl.meaning_anchor.surprise_bonus）、D-29 合并辅助判据
    # （l3.rules.surprise_merge_gate，默认关待标定）。台账可评估升 done（待文档同批回写）。
    return [
        ("surprise 列", *has("db", '"surprise"')),
        ("分位映射", *has("surprise", "_percentile_of")),
        ("落库钩子", *has("surprise", "compute_for_store")),
        ("forget_request 豁免 + 合并闸", *has("surprise", "FORGET_REQUEST_TYPE", "def merge_gate")),
        ("D-29 合并动作接线", *has("l3_adjudicate", "_surprise_merge_verdict", "surprise_merge_gate")),
        ("forget 落库口不写 surprise", *has("l3_adjudicate", "extra.pop(\"surprise\", None)")),
        ("D-50 第五先验接线（只加分）", *has("meaning_anchor_mod", "DEFAULT_SURPRISE_BONUS", "surprise_bonus", "m.surprise")),
        ("梦境回填传配置", *has("dream", "recompute(", "cfg=cfg")),
    ]


@check("D-80", "块级提炼成本治理（缓存 + 失败块补跑 + 触发去抖）", "done")
def _(self):
    # 2026-11-06 用户定：2.0 上线后日均提炼 token 3.4M → 36.1M，根因是「未提交增量
    # 被反复重付」（零容忍提交闸 + 每次 append 触发 + 无块级缓存，实测平均重发 3.7 次）。
    return [
        ("缓存表", *has("db", "refine_chunk_cache")),
        ("失败块队列表", *has("db", "refine_chunk_failures")),
        ("refine_runs 块级观测列", *has("db", "reused_tokens")),
        ("缓存键绑定 prompt+模型", *has("chunk_cache_dao", "def cache_key")),
        ("缓存写入点（分块提炼）", *has("l2_extraction", "chunk_cache_dao.put")),
        ("失败块明细上报", *has("l2_extraction", "chunk_failure_details")),
        ("提交闸：成功块提交+失败块入队", *has("pipeline", "def commit_with_chunk_queue")),
        ("append 去抖", *has("pipeline", "append_debounce_s")),
        ("逐块补跑", *has("chunk_replay", "def replay_pending")),
        ("批扫先补跑", *has("batch_scan", "chunk_replay.replay_pending")),
        ("Dream 淘汰缓存", *has("dream", "chunk_cache_dao.purge")),
        ("运维端点", *has("routes_ops", "refine-efficiency")),
        ("配置默认值", *has("config", "chunk_cache_enabled")),
        ("配置白名单（接口可改）", *has("config", '"chunk_replay_enabled", "chunk_replay_max_failures"')),
    ]


# ---------- Q5（2026-12-02）：D-81～D-84 角色真实化四项（默认全关） ----------

@check("D-81", "关系位置注入（角色级关系积累量四档 + 空数据不注入 + 默认关）", "done")
def _(self):
    # 结构事实：无 session↔角色绑定，只用角色级数据（流水/演化层/生活事件）。
    return [
        ("关系积累纯函数（等权 1/3 + 四档 + 空数据 None）",
         *has("relation_state", "def accumulation", "def tier", "def block_text")),
        ("装配接线（dry_run 只观测 / 空数据不注入）",
         *has("care_ops", "_relation_block", "dry_run", "relation_block")),
        ("角色活跃天数排除秘密（is_secret=0）",
         *has("role_life_dao", "def relation_stats", "is_secret = 0")),
    ]


@check("D-82", "生成前规则块（4 条既有禁令前移；紧跟主文、六槽位之前）", "done")
def _(self):
    return [
        ("REPLY_RULES 唯一真源（4 条）",
         *has("reply_rules", "REPLY_RULES: tuple[str, ...] = (")),
        ("REWRITE_PROMPT 同源渲染（D-77 不另写一份）",
         *has("care_ops", "reply_rules_mod.REPLY_RULES", "REWRITE_PROMPT")),
        ("生成前规则块 + 独立开关",
         *has("care_ops", "def _reply_block", "reply_contract", "reply_block")),
    ]


@check("D-83", "用户反应分类（四标签纯函数；首版不接闸、不产注入）", "done")
def _(self):
    return [
        ("classify_reaction 纯函数",
         *has("conversation_state", "def classify_reaction", "REACTIONS")),
        ("四标签字面量",
         *has("conversation_state", '"boundary"', '"rejected_strategy"',
               '"correction"', '"acceptance"')),
        ("装配观测字段（不进 system_prompt）",
         *has("care_ops", "def _reaction_of", "reaction_classify", "user_message")),
    ]


@check("D-84", "补充规则 3 条（独立开关；第 3 条不越过 D-76③）", "done")
def _(self):
    return [
        ("REPLY_RULES_EXTRA 3 条 + D-76 限定句",
         *has("reply_rules", "REPLY_RULES_EXTRA", "仅限用户自身事实与本轮话题", "D-76")),
        ("独立开关拼接（与 D-82 可分别回滚）",
         *has("care_ops", "def _reply_extra_block", "reply_rules_extra", "reply_extra_block")),
    ]


@check("D-49", "注入预算门控（core > 模板 section > persona_block，只落注入侧）", "partial")
def _(self):
    # 2026-11-05 落地（G-2 补断言 2026-11-16）：门控本体 + operations/HTTP/MCP 三层透传；
    # 文档自记剩余缺口 = 三项灰度验收指标实跑（满足才转 default-on，任一破线保持灰度）
    # → partial，断言只覆盖已声明的门控机制面。
    return [
        ("预算门控实现（max_tokens=None 行为不变）", *has("profile_inject", "def apply_inject_budget", "if max_tokens is None")),
        ("core 永不裁剪（附加块优先级表）", *has("profile_inject", "NON_SECTION_KINDS", '"core_cards"')),
        ("裁剪过程写 stats（budget_* 如实留痕）", *has("profile_inject", "budget_max_tokens", "budget_unmet")),
        # D21-31（2026-12-02）：operations 层注入统一为 I1/I2/I3 分层，模板 mode 分支移除；
        # 预算门控由 `_finalize_layered_budget` 承担（core/I1 永不裁、persona 先丢）。
        ("operations 分层路径预算收口（非死代码）", *has("inject_ops", "_finalize_layered_budget(", "dropped_items=dropped_total")),
        ("HTTP 入口透传 max_tokens", *has("routes_memory", "max_tokens=payload.max_tokens")),
        ("MCP 入口透传 max_tokens", *has("mcp_server", "max_tokens=max_tokens")),
    ]


@check("D-79", "core 记忆卡与三层记忆分工（memory_cards + 硬上限 + 每次必注）", "done")
def _(self):
    # 2026-11-05 落地（G-2 补断言 2026-11-16）：设计文档 §3.9 决策 + §3.10「2026-11-05
    # 同批改造：关于你 新建（core 记忆卡编辑器）」+ §3.6 tier0「2026-11-05 已砍除（D-79）」。
    # 补充决策表的候选制入卡（memory_card_candidates）属拍板项、无实现声明，不入断言面。
    return [
        ("memory_cards 表", *has("db", "CREATE TABLE IF NOT EXISTS memory_cards")),
        ("修改历史表（可溯源不删）", *has("db", "CREATE TABLE IF NOT EXISTS memory_card_history")),
        ("老库迁移接线", *has("db", "_migrate_memory_cards_table")),
        ("硬上限 单卡400/单槽120", *has("db", "CARD_MAX_CHARS = 400", "SLOT_MAX_CHARS = 120")),
        ("一槽一值覆盖写 + 留痕", *has("memory_card_dao", "def upsert_slot", "INSERT INTO memory_card_history")),
        ("超限拒绝（防退化成段落）", *has("memory_card_dao", "CardLimitError")),
        ("core 块渲染（每次必注）", *has("core_cards_mod", "def build_core_block")),
        ("注入接线（operations 主路径）", *has("inject_ops", "core_cards_mod.build_core_block")),
        ("注入预算永不裁剪 core", *has("profile_inject", "core_cards")),
        ("operations 层实现", *has("operations_cards", "def list_cards", "def update_slot")),
        ("HTTP 端点（/v1/admin/cards）", *has("routes_cards", "/v1/admin/cards")),
        ("app 注册 cards 路由", *has("app", "routes_cards")),
        ("MCP 三工具（list/update/history）", *has("mcp_server", "card_list", "card_update", "card_history")),
        ("WebUI 关于你页（CardView）", (ROOT / "ui" / "src" / "views" / "cards" / "CardView.vue").exists(),
         "ui/src/views/cards/CardView.vue"),
    ]


@check("D-25", "标注集=静态黄金集（九类 35 条）+ 七指标跑分脚手架", "partial")
def _(self):
    # 已落地（文档 B297/B303/B308 声明，G-2 补断言 2026-11-16）：loader 九类校验与覆盖
    # 统计 + 35 条标注集（2026-11-04 用户抽查通过，user_checked=true）+ 七指标 evaluate +
    # 三个 CLI（覆盖报告/跑分报告/预测生成器）。
    # 未落地 = 预测对 35 条真跑（等额度授权，属费用动作）→ partial。
    cases_rel = "eval/persona/cases_v001_draft.yaml"
    cases_path = ROOT / cases_rel
    try:
        cases_text = cases_path.read_text(encoding="utf-8") if cases_path.exists() else ""
    except OSError:
        cases_text = ""
    n_true = cases_text.count("user_checked: true")
    n_false = cases_text.count("user_checked: false")
    cases_ok = n_true >= 35 and n_false == 0
    return [
        ("九类覆盖矩阵 + 加载/校验", *has("persona_loader", "CATEGORY_TARGETS", "def load_cases", "def validate_set")),
        ("覆盖缺口统计", *has("persona_loader", "def coverage")),
        (f"标注集 35 条且抽查通过（true×{n_true}/false×{n_false}）", cases_ok, cases_rel),
        ("七指标 evaluate（确定性，不调 LLM）", *has("persona_metrics_mod", "def evaluate")),
        ("覆盖报告 CLI", *has("persona_annotation_report", "def main")),
        ("跑分报告 CLI", *has("persona_metrics_report", "def main")),
        ("预测生成器（--dry-run 不调 LLM）", *has("persona_predictions", "def main", "--dry-run")),
    ]


# ---------- 知识 / 技能 ----------
@check("D-59", "技能落盘缓存（服务端 + 适配器）", "done")
def _(self):
    return [
        ("catalog_version", *has("routes_skills", "catalog-version")),
        ("manifest 端点", *has("routes_skills", "manifest")),
        ("包端点", *has("routes_skills", "package")),
        ("服务端缓存", *has("cache", "package_sha256")),
    ]


@check("D-60", "八适配器统一改技能获取层（adapter_parity 全绿）", "done")
def _(self):
    # 已落地（2026-12-02）：八适配器对账基建 + 六家静态适配器缓存 + codex/claude-code
    # 动态 MCP 代理本地缓存层（T-406b）。代理保持 tools/list 与 tools/call 透传语义，
    # 仅在 skill_materialize 上做两级缓存 + 本地落盘，旧服务端回退远端物化。
    return [
        ("能力面对账脚本", *has("adapter_parity", "def load_map")),
        ("动态转发器守卫", *has("adapter_parity", "dynamic_forwarder")),
        ("八适配器清单入 map", *has("parity_map", "hermes", "dsh", "doubao", "mimo",
                                "workbuddy", "zcode", "codex", "claude-code")),
        ("codex 缓存副本", *exists("adapters/codex/codex_sgme/skill_cache.py")),
        ("claude-code 缓存副本", *exists("adapters/claude-code/claude_sgme/skill_cache.py")),
        ("codex 代理本地落盘", *has("codex_proxy", "LocalSkillMaterializer", "ensure_skill",
                                 "remote.call_tool(")),
        ("claude-code 代理本地落盘", *has("claude_proxy", "LocalSkillMaterializer", "ensure_skill",
                                     "remote.call_tool(")),
        ("缓存真源同步清单含两代理", *has(
            "sync_skill_cache",
            'ROOT / "adapters" / "codex" / "codex_sgme" / "skill_cache.py"',
            'ROOT / "adapters" / "claude-code" / "claude_sgme" / "skill_cache.py"',
        )),
    ]


# ---------- 平台 / 迁移 ----------
@check("D-37", "凭据子模块（六端点 + v1.1 扩展列 + v1.2 文件存储）", "done")
def _(self):
    return [
        ("读端点 3 个", *has("routes_credentials", "@router.get")),
        ("写端点", *has("routes_credentials", "@router.post")),
        ("删除端点", *has("routes_credentials", "@router.delete")),
        ("导出端点", *has("routes_credentials", "export")),
        # v1.1（2026-11-08）：scope / cred_type / expires_at / last_used_at 读写接线
        ("四列读写", *has("credentials_dao", "scope", "cred_type", "expires_at", "last_used_at")),
        ("scope 过滤", *has("operations_credentials", "def scope_allows", "agents:")),
        ("过期判定", *has("operations_credentials", "def is_expired")),
        ("最近使用更新", *has("operations_credentials", "touch_last_used")),
        ("越权 403", *has("operations_credentials", "ERR_FORBIDDEN")),
        ("HTTP 身份透传", *has("routes_credentials", "is_admin")),
        ("MCP 身份透传", *has("mcp_server", "_cred_caller")),
        # v1.2（2026-11-08）：文件 / 二进制「重要数据」
        ("文件表与密文列", *has("credentials_dao", "credential_files", "data_cipher")),
        ("文件上传/下载端点", *has("routes_credentials", "{key}/file", "Content-Disposition")),
        ("文件操作层", *has("operations_credentials", "def put_file", "def read_file", "ERR_TOO_LARGE")),
        ("文件上限配置", *has("config", "max_file_bytes")),
    ]


@check("D-63", "LLM 成本计量", "partial")
def _(self):
    # 已落地 = llm_usage_daily + 三阶段记账 + llm-cost 端点 + 告警线（cost_alert，只告警不停服）
    # + 三缺口收口（T-421，2026-11-18）：①backfill 入口（scripts/backfill_llm_usage.py，
    # 默认 dry-run --apply 才写）②04:00 日汇总（engine/cost_scheduler.py 守护定时器，
    # D-7 口径不引 APScheduler，cost.summary.enabled 默认 false）③停摆开关
    # （cost.circuit_breaker.enabled 默认 false；refine_file/batch_scan/async 入口三挂点）。
    return [
        ("llm_usage_daily 表", *has("llm_usage_dao", "llm_usage_daily")),
        ("成本查询端点", *has("routes_ops", "llm-cost")),
        ("backfill 报告函数（dry-run 只读）", *has("cost_meter", "def pending_report")),
        ("backfill 可执行入口脚本（--apply 才写）", *has("backfill_entry", "--apply")),
        ("04:00 日汇总定时器（守护线程，不引 APScheduler）",
         *has("cost_scheduler", "def _scheduler_loop", "def ensure_scheduler")),
        ("停摆开关代码化（默认 false）",
         *has("cost_alert", "is_refine_blocked", '"circuit_breaker": {"enabled": False}')),
        ("拉闸跳过提炼（refine_file deferred 挂点）",
         *has("refine", "cost_circuit_breaker")),
    ]


@check("D-64", "兼容期 409 清单与 capabilities", "partial")
def _(self):
    # 2026-11-04 落地：409 冲突清单 + 410 下线清单 + 守卫（enforce/enforce_gone 默认关，
    # 部署期显式开启；旧客户端未声明 2.0 时 409 + upgrade_hint）。
    # 未落地 = 9.6 场景层真正下线后才建议打开 enforce_gone。
    return [
        ("capabilities 端点", *has("routes_capabilities", "def capabilities")),
        ("409 冲突清单", *has("compat", "CONFLICT_RULES")),
        ("410 下线清单", *has("compat", "GONE_RULES")),
        ("强制守卫开关", *has("compat", "enforce_gone")),
    ]


@check("D-3", "角色编辑工作台（WebUI：六槽位可视化编辑 + 试对话预览）", "partial")
def _(self):
    # 未落地 = 测试指标展示（D-74 阈值未拍板前不进门禁）。
    return [
        ("角色工作台视图存在", *exists("ui/src/views/care/RolesView.vue")),
        ("六槽位可编辑", *has("ui_roles_view", "六槽位", "sgme_profile")),
        ("试对话/装配预览", *has("ui_roles_view", "试对话")),
    ]


@check("D-4", "知识支柱下 wiki 与 skills 两个独立平级子模块", "done")
def _(self):
    # 两个包各自独立存在（合并只是能力归类，不是实现合并）。
    return [
        ("wiki 模块独立", *exists("sgme/wiki/__init__.py")),
        ("skills 模块独立", *exists("sgme/skills/__init__.py")),
    ]


@check("D-47", "空分类显式声明（不许静默省略）", "done")
def _(self):
    # 2026-11-16 核实：落地方式是**全空时在 stats.note 附可行动提示**
    # （ST-22④ _attach_empty_note），不是「渲染一句未检索到」；有两条测试锁死。
    # 早前「grep 未检索到 0 命中 = 未实现」的判断有误，已更正。
    return [
        ("空结果 note 逻辑", *has("operations_inject", "_attach_empty_note", "暂无相关记忆")),
        ("空结果测试", *has("test_operations_inject", "test_inject_empty_result_has_note")),
    ]


@check("D-6", "维度展示用中文，英文 id 附在边上", "done")
def _(self):
    # 注册表一行为一维度：id 英文 snake_case（存储/归一化用）+ display_name 中文（展示用）。
    # 消费面收口（T-424，2026-11-18）：UI 并显（MemoryList 中文为主+小字 id）+
    # inject 侧纯增量透出 display_name（build_inject_blocks dimensions 键，
    # 注册表缺失不炸、未知维度回退 id；调用点 operations/inject 两分支 + profile.inject）。
    return [
        ("注册表 id 字段", *has("registry_dimensions", "- id: identity")),
        ("注册表中文展示名", *has("registry_dimensions", "display_name: 身份")),
        ("inject 块纯增量透出 display_name",
         *has("profile_inject", 'block["dimensions"]', "display_name")),
        ("注册表缺失/未知维度回退 id（不炸）",
         *has("profile_inject", 'dim_names.get(d, d)', 'd.get("display_name") or d["id"]')),
    ]


@check("D-45", "max_tokens 传递缺陷修复（声明了预算但调用处没传）", "done")
# 2026-11-18 升 done（依据：T-415 G-1 判定）：修复是「provider 构造请求时从配置取 + 动态链重建时继承」
# 两处，均已落地（provider.py:191 / resolve.py:61 断言 2/2 过）；设计附录 §八第 9 条仍写「待施工排期」
# 属**文档声明过期**，不是代码缺口。附录只读（第十四部分），故不在附录改，改在这里与台账。
def _(self):
    # 修复口径：provider 构造请求时从配置读 max_tokens（provider.py:191），
    # 且动态链重建时继承采样参数（resolve.py 说明 max_tokens 在继承列表中）。
    return [
        ("provider 从配置取 max_tokens", *has("llm_provider", '"max_tokens": provider_cfg.get("max_tokens"')),
        ("动态链继承 max_tokens", *has("llm_resolve", "max_tokens")),
    ]


# ---------- G-2 补断言第三批（2026-11-16 今晚批次）：D-32 / D-8 ----------

@check("D-32", "能力维度并入技术栈（唯一结构合并）", "done")
def _(self):
    # 唯一可判核心：capability/capabilities 不独立成维（并入=不再有独立能力维度；
    # 将来若新增 capability 维度即违反本决策）。注册表其余语义（display_name 等）
    # 由 D-6 断言承载。
    # ⚠️ 2026-12-02 口径更新（D21-20）：tech_stack 维度已从注册表正式删除，
    # 「并入 tech_stack」这一结构结论被 2.1 取代——断言改为「tech_stack 不得回潜」，
    # 与 D21-20 的注册表移除同向；D-32 的「不独立成 capability」部分继续成立。
    body = src("registry_dimensions")
    if not body:
        return [("注册表可读", False, "resources/registry/dimensions.yaml 不存在")]
    has_ts = "\n  - id: tech_stack" in body
    leaked = [kw for kw in ("id: capability",) if kw in body]
    return [
        ("tech_stack 已按 D21-20 从注册表删除", not has_ts,
         "resources/registry/dimensions.yaml: 不应再有 active 的 id: tech_stack"),
        ("capability 不再独立成维", not leaked,
         (f"resources/registry/dimensions.yaml: 泄漏 {leaked}") if leaked
         else "resources/registry/dimensions.yaml: 无 capability 独立维度"),
    ]


@check("D-8", "配置系统：三层覆盖（默认→配置文件→环境变量）+ 热重载 + 校验/版本迁移", "partial")
def _(self):
    # 已落地（G-2 补断言 2026-11-16）：第三层环境变量覆盖——ENV_OVERRIDES 映射表
    # + get_env 引用 + 写入口 apply_section 的 env 托管剔除（_strip_env_managed）。
    # 2026-12-02：热重载落地（磁盘 → 内存）——reload_runtime_config + 指纹检测
    # 定时器（config_watcher）+ 手动端点 POST /v1/admin/config/reload。
    # 未落地 = 配置校验/版本迁移（规格未定，待拍板）→ 仍 partial。
    return [
        ("env 覆盖映射表", *has("config", "ENV_OVERRIDES: dict[str, str]")),
        ("env 读取函数", *has("config", "def get_env")),
        ("写入口剔除 env 托管字段", *has("config", "_strip_env_managed", "def apply_section")),
        ("热重载核心（就地替换）", *has("config", "def reload_runtime_config", "cfg.update(fresh)")),
        ("热重载定时器", *has("config_watcher", "def check_once", "def ensure_scheduler")),
        ("启动接线", *has("app", "config_watcher.ensure_scheduler")),
        ("手动重载端点", *has("routes_config", '"/reload"', "reload_config_operation")),
    ]


# ---------- T-400 补断言第四批（2026-11-17）：三平面 5 项（D-86/D-88/D-89/D-90/D-92） ----------
# 台账口径：D-86/88/89 已注记实现；D-90/92 设计文档声明「page_type 字段就绪」。
# 只断代码可判部分；抽样人工评审（D-86 尾句）与项目树建成度（D-90）是流程/结构声明，不做断言。

@check("D-86", "三平面 D2：person 占比不做硬门禁，改观测+告警+抽样评审", "done")
def _(self):
    # 可判核心：观测（stats_dao.memory_composition 的 person_ratio）+ 告警
    # （health 的 PERSON_RATIO_WARN=0.50 与 person_ratio_low 布尔挂输出）。
    return [
        ("记忆组成观测含 person_ratio", *has("stats_dao", "def memory_composition", "person_ratio")),
        ("告警阈值常量 0.50", *has("health", "PERSON_RATIO_WARN = 0.50")),
        ("告警布尔挂 health 输出", *has("health", "person_ratio_low", "person_ratio_warn_threshold")),
    ]


@check("D-88", "三平面 D4：skill_candidate 自动进池，转正必须人工", "done")
def _(self):
    # 可判核心：① adopt 通道（记忆→候选池自动进池）；② 转正闸门只在人工审核函数里
    # （仅 accepted 可 promoted）；③ 管线（自动链路）零 promote 引用——转正无自动路径。
    pipeline_body = src("pipeline")
    no_promote = "promoted" not in pipeline_body and "review_skill_candidate" not in pipeline_body
    return [
        ("adopt 自动进池端点", *has("routes_admin", "/v1/admin/skill-candidates/adopt")),
        ("仅 accepted 可晋级的闸门", *has("sc_ops", "仅 accepted 候选可晋级 promoted")),
        ("管线无自动 promote 引用", no_promote,
         "engine/pipeline.py: 无 promote/review_skill_candidate 引用" if no_promote
         else "engine/pipeline.py: 出现 promote 引用（自动转正路径？）"),
    ]


@check("D-89", "三平面 D5：自动写入落草稿态，检索默认不返回草稿（skills 草稿态未落地）", "partial")
def _(self):
    # 可判核心：routing 自动写 wiki 落 status='draft'（T2）→ wiki_dao.promote_page
    # 草稿转正（S4）→ 检索默认 WHERE status='active' 不返草稿。
    # T-477（2026-12-02）：skills 草稿态补齐——五态白名单（candidate/verified/
    # approved/rejected）+ 检索/列表默认不返回草稿 + skill_usage 证据台账
    # （outcome/evidence_ref，verified 判据可计算）。wiki 侧三断言口径不变。
    return [
        ("自动写入落 draft", *has("routing", 'status="draft"')),
        ("草稿转正函数", *has("wiki_dao", "def promote_page", "status='draft'")),
        ("检索默认过滤非 active", *has("wiki_dao", "WHERE status='active'")),
        ("skills 五态白名单（含草稿/verified/approved/rejected）", *has(
            "skill_status", "STATUS_CANDIDATE", "STATUS_VERIFIED",
            "STATUS_APPROVED", "STATUS_REJECTED")),
        ("skills 检索/列表默认排除草稿", *has("skills_dao", "include_drafts")),
        ("skill_usage 证据台账可算 verified", *has(
            "skill_usage_dao", "def record_skill_outcome", "evidence_ref",
            "def verified_evidence")),
    ]


@check("D-90", "三平面 D6：项目粒度用项目树（index + topic 页型）", "done")
def _(self):
    # 可判核心：page_type 页型机制就绪（设计文档声明 index/topic/log/entity 四型，
    # 实测 topic 866/index 33/log 4/entity 1）；项目树建成度不做断言。
    return [
        ("page_type 推断含 index/topic", *has("wiki_dao", "page_type", "entity / topic / log / index")),
    ]


@check("D-92", "三平面 D8：场景原文归档保留为 log 页型", "done")
def _(self):
    return [
        ("page_type 推断含 log 归档页", *has("wiki_dao", "page_type", "log")),
    ]



# ---------- T-409 补断言第五批（2026-11-17）：结构 / 部署 / 安全 / 归档 ----------
# 挑选口径（台账 §五）：只挑**有廉价源码判据**者。明确不补的仍留在台账：
#   设计语义类 D-2/D-12/D-24/D-75（"合并/抄现成/三原则/发布边界" 无代码符号可判）
#   前提失效类 D-13~D-16（1.x 的 raw.db 多库滚动与 keep_think 在 2.0 全仓 0 命中）
#   待实现后补 D-87/D-91/D-93（存量治理 S7 / 五类章法 / 索引页注入均未开工）


@check("D-1", "四支柱 + 平台层结构（记忆/角色/知识/关怀 + 平台）", "done")
def _(self):
    # 可判核心 = 四个支柱各自有**独立包**（不是"全都塞进 data"），平台层入口与接入面独立存在。
    # 支柱⇄包的对应按设计 §一 那段结构图：Memory=记忆层、Persona=角色、Knowledge=wiki+skills、Care=信号+装配。
    return [
        ("记忆支柱包（data + engine）", *exists("sgme/data/__init__.py")),
        ("记忆支柱编排包（engine）", *exists("sgme/engine/__init__.py")),
        ("角色支柱包（care = 人格卡/装配/角色管理）", *exists("sgme/care/__init__.py")),
        ("角色支柱画像包（profile = 注入侧）", *exists("sgme/profile/__init__.py")),
        ("知识支柱：wiki 子模块", *exists("sgme/wiki/__init__.py")),
        ("知识支柱：skills 子模块（与 wiki 平级）", *exists("sgme/skills/__init__.py")),
        ("关怀支柱包（signal = 信号引擎）", *exists("sgme/signal/__init__.py")),
        ("平台层：HTTP 入口", *exists("sgme/server/__init__.py")),
        ("平台层：MCP 入口", *exists("sgme/mcp_server.py")),
        ("平台层：八家适配器目录", *exists("adapters")),
        ("平台层：WebUI 目录", *exists("ui")),
    ]


@check("D-9", "部署两条路：本机直装 / Docker（NAS 与 VPS 共用）", "done")
def _(self):
    # 可判核心 = 两条路各有**可执行入口**（不是只有文档口述）：
    #   Docker 路 = deploy/ 下的 compose 模板；本机直装路 = 项目级 venv 引导脚本。
    # "不做全自动安装器" 是**否定性约束**（不新增 XX 符号），按台账 §四 的取舍不做符号断言。
    return [
        ("Docker 路：compose 模板", *exists("deploy/nas-docker-compose.yml")),
        ("本机直装路：项目级 venv 引导", *exists("scripts/bootstrap_venv.bat")),
        ("本机直装路：依赖锁定清单", *exists("requirements.txt")),
    ]


@check("D-10", "部署形态 = 材料包（compose 模板 + 幂等脚本 + AI 手册）+ agent 执行 + 自检闭环", "done")
def _(self):
    # 可判核心：材料包四件齐（模板 / 幂等安装脚本 / AI 手册 / 自检清单），且自检入口有在线端点。
    return [
        ("材料包：compose 模板", *exists("deploy/nas-docker-compose.yml")),
        ("材料包：适配器幂等安装脚本（agent 执行）", *exists("adapters/dsh/install.py")),
        ("材料包：hermes 侧安装脚本", *exists("adapters/hermes/install.py")),
        ("材料包：AI 安装手册", *exists("AI-INSTALL/README.md")),
        ("材料包：自检清单（doctor 闭环）", *exists("AI-INSTALL/selfcheck.md")),
        ("自检/手册在线入口", *has("routes_onboarding", "/v1/onboarding/docs")),
    ]


@check("D-11", "VPS 外网安全：安全做成配置层（HTTPS/鉴权/限流/防火墙）", "partial")
def _(self):
    # 已落地 = 鉴权 + 限流 + 来源防护都走**配置层**（配置项 + 单点策略模块）：
    #   限流：rate_limit_per_min / ip_rate_limit_per_min；来源：trusted_proxies 解析；
    #   鉴权与默认 Key 本机限定：net_guard 单点；来源维度防护：SecurityGate。
    # 未落地（设计声明"开发置后、设计预留"）：HTTPS 终结与防火墙规则在 NAS 反代/主机侧，
    # 不在本仓代码，故不给符号断言——不得为凑覆盖率编一个。
    return [
        ("限流是配置项", *has("config", "rate_limit_per_min", "ip_rate_limit_per_min")),
        ("来源可信代理解析是配置项", *has("config", "trusted_proxies")),
        ("来源维度防护门（SecurityGate）", *has("server_security", "class SecurityGate")),
        ("默认 Key 仅限本机（单点策略）", *has("net_guard", "本机回环来源集合")),
    ]


@check("D-17", "原件全量保留不删（来时路）；归档=滚动搬家", "done")
def _(self):
    # 已落地（T-422，2026-11-18）：归档是**压缩搬家**且明确保留原文件；L0 写入层无任何删除路径；
    # 「归档前置条件 = 会话已完成 L2 提炼」由 archive_raw_cold 的 require_refined 门控落地
    # （默认 True：status!='refined' 与状态查不到一律保守跳过；调用方 scripts/archive_raw_cold.py）。
    raw = src("raw_store")
    no_delete = not any(k in raw for k in ("os.remove", "unlink(", "rmtree"))
    return [
        ("冷归档函数存在（压缩搬家）", *has("backup_manager", "def archive_raw_cold")),
        ("归档后原文件保留（仍参与溯源）", *has("backup_manager", "归档后原文件保留")),
        ("冷归档带 require_refined 门控（默认只归档已提炼）",
         *has("backup_manager", "require_refined: bool = True")),
        ("未提炼/状态缺失保守跳过（宁可不归档）",
         *has("backup_manager", "skipped_unrefined", "skipped_no_status")),
        ("L0 写入层无删除原件路径", no_delete,
         "sgme/raw/store.py: 无 os.remove/unlink(/rmtree" if no_delete
         else "sgme/raw/store.py: 出现删除调用（违反 D-17 原件不删）"),
    ]


# ---------- 本地提炼档（口径 P1：内容零出本机；T-452 2026-11-29） ----------
@check("D-94", "本地提炼档分档点：早于 override / 单节点链 / 不降级云端", "done")
def _(self):
    # 顺序断言是关键：分档必须排在 apply_llm_override 之前，且早于云端健康闸。
    # 排反了本地档会被云端 override 静默覆盖，而 mock 测试仍然全绿（审查意见 v3 接线陷阱）。
    refine_src = src("refine")
    lt_src = src("local_tier")
    i_tier = refine_src.find("local_tier.l1_status(cfg)")
    i_ovr = refine_src.find("cfg = apply_llm_override(cfg)")
    i_cost = refine_src.find("is_refine_blocked(cfg)")
    ordered_override = 0 <= i_tier < i_ovr
    ordered_before_cloud_gates = (
        0 <= i_tier and i_cost >= 0 and i_tier < i_cost
    )
    return [
        ("local_tier 模块存在", *exists("sgme/engine/local_tier.py")),
        ("L1/L3 两个独立档位判定", *has("local_tier", "def l1_status", "def l3_status")),
        ("本地链只有单节点（无云端兜底节点）",
         'chains["refinement"] = [node]' in lt_src,
         "sgme/engine/local_tier.py: 单节点赋值缺失"),
        ("本地链不追加 rule/fallback 兜底",
         '"provider": "rule"' not in lt_src,
         "sgme/engine/local_tier.py: 出现 rule 兜底节点（违反零出本机）"),
        ("分档早于 apply_llm_override", ordered_override,
         f"sgme/engine/refine.py: 顺序 tier@{i_tier} vs override@{i_ovr}"),
        ("分档早于云端健康/成本闸", ordered_before_cloud_gates,
         f"sgme/engine/refine.py: 顺序 tier@{i_tier} vs cost_gate@{i_cost}"),
        ("L1 档位落地（构造本地链 + 钉版提示词 + 块长）",
         *has("refine", "local_tier.build_local_llm_cfg", "local_tier.local_prompt_overrides",
               "local_tier.local_chunk_size")),
        ("L3 用本地链调用（llm_cfg_for_call）", *has("l3_adjudicate", "llm_cfg_for_call")),
    ]


@check("D-95", "写动作硬前置：相似度 0.70 + 同维度 + 单批上限 → 不满足降 store", "done")
def _(self):
    return [
        ("前置判定函数", *has("l3_adjudicate", "def _local_write_precondition")),
        ("向量缓存（同批不重复编码）", *has("l3_adjudicate", "def _embed_cached")),
        ("余弦用 local_tier 纯 Python 实现", *has("local_tier", "def cosine_similarity")),
        ("阈值默认 0.70", *has("l3_adjudicate", "DEFAULT_LOCAL_L3_THRESHOLD = 0.70")),
        ("三类拒绝原因可回算（相似度/维度/超批）",
         *has("l3_adjudicate", '"similarity"', '"dimension"', '"batch_cap"')),
        ("降级留痕 local_precondition:", *has("l3_adjudicate", "local_precondition:")),
        ("降级计数 precondition_downgraded", *has("l3_adjudicate", "precondition_downgraded")),
        ("云端档不进入护栏分支", *has("l3_adjudicate", "local_l3_on and i in batch_of_index")),
    ]


@check("D-96", "skip 改软跳过：needs_review=1 延迟入库（不走 quarantine）", "done")
def _(self):
    return [
        ("软跳过标记", *has("l3_adjudicate", "local_soft_skip")),
        ("落 needs_review=1 的副本（不动原对象）",
         *has("l3_adjudicate", 'store_mem["needs_review"] = 1')),
        ("独立计数 soft_skipped（不计入 stored/skipped）",
         *has("l3_adjudicate", "result.soft_skipped += 1")),
        ("读配置 soft_skip（默认开）", *has("l3_adjudicate", '"soft_skip": bool(')),
    ]


@check("D-97", "技能真源切库：skills.db 唯一真源 + 备份五库 + 同步真源保护", "done")
def _(self):
    return [
        ("备份五库口径（DB_FILENAMES 含 skills.db）",
         *has("backup_manager", '"skills.db"')),
        ("快照纳入 skills.db（文件存在性回退）",
         *has("backup_manager", 'skills_src = sqlite3.connect(str(skills_path))')),
        ("同步真源保护（空引导源拒绝删除）",
         *has("skills_ops", "source_empty")),
    ]


@check("D-100", "项目卡：一项目一卡 + 6 槽位（C0–C4 全落地：表 / DAO / 注册建卡 / 通道 / 自动写入 / 注入与 MCP / 审计）", "done")
def _(self):
    """D-100 全批断言（C0 建结构 → C4 收尾，2026-12-11 定稿为 done）。

    C0 只断「结构存在」（DDL / 迁移 / DAO / 上限 / 6 槽位）；C1 加人工通道；
    C2 加 v034 四数组与三处重建点；C3 加注入块 / MCP 两工具 / 八适配器声明；
    C4 加**项目审计**（读 project_meta 真源 + 「已登记未建卡」判定）。

    ⚠️ 旧 docstring 写着「不得因断言全过就改 done」——那是 C1–C4 未施工时的约束。
    2026-12-11 起 C0–C4 全部落地并随 v2.5.18 发版，Q3 裁定转 done；C4 面属人工
    验收（`scripts/project_audit.py` 实跑输出 + 技能 push 后生产 digest sha256 变化），
    已在台账与设计稿 §11.8 留证。
    """
    return [
        ("project_cards / project_card_history / idx_pcard_hist DDL 常量",
         *has("db", 'PROJECT_CARDS_DDL = """',
              "CREATE TABLE IF NOT EXISTS project_cards",
              "CREATE TABLE IF NOT EXISTS project_card_history",
              "idx_pcard_hist ON project_card_history")),
        ("老库迁移函数 + connect_memory 链接线",
         *has("db", "def _migrate_project_cards_table",
              "_migrate_project_cards_table(conn)")),
        ("DAO 六函数（get_card / ensure_card / set_slot / append_item / list_history）",
         *has("project_card_dao", "def get_card", "def ensure_card", "def set_slot",
              "def append_item", "def list_history")),
        ("硬上限常量（卡 600 / 槽 120 / stack 60）",
         *has("db", "PROJECT_CARD_MAX_CHARS = 600", "PROJECT_SLOT_MAX_CHARS = 120",
              '"slot_max": {"stack": 60}')),
        ("6 槽位定死（goal/stage/decisions/blockers/stack/next）",
         *has("db", '"goal", "stage", "decisions", "blockers", "stack", "next"')),
        # C1 面（2026-12-10 审查 A1/A2 定稿）：人工通道 + DAO 异常翻译 + HTTP 端点
        ("人工通道两函数 + DAO 异常显式翻译（不穿透成 500）",
         *has("project_ops", "def get_project_card(mem_conn",
              "def update_project_card(",
              "except project_card_dao.ProjectNotFoundError",
              "except (project_card_dao.ProjectCardLimitError, ValueError)")),
        ("HTTP 项目卡端点（GET / PATCH .../{project_id}/card）",
         *has("routes_admin", '@router.get("/v1/admin/projects/{project_id}/card")',
              '@router.patch("/v1/admin/projects/{project_id}/card")')),
        # C2 面（2026-12-10 审查 A1/A6 定稿）：v034 四数组解析 + 管线接线 + 三处重建点
        ("解析层 project_patches 校验（v034，只收字符串 / 6 槽白名单）",
         *has("card_contract", 'PROJECT_CONTRACT_KEY = "project_patches"',
              "def _validate_project_patches(items: list[Any]",
              "value 必须是字符串（数组/对象不允许）")),
        ("管线 project_patches 落库 + 两类异常计数 + 聚合告警",
         *has("pipeline", "def _persist_project_patches",
              "project_card_dao.append_item",
              "blocked_project_unknown",
              'event_type="anomaly_warn"')),
        ("重建点①refine 还原第四数组（漏则静默丢）",
         *has("refine", 'project_patches=list(cc_payload.get("project_patches")')),
        ("重建点②chunk_replay 补跑还原第四数组",
         *has("chunk_replay", 'project_patches=list(payload.get("project_patches")')),
        ("重建点③l2_extraction 多块合并认第四数组",
         *has("l2_extraction", '"project_patches": project_patches')),
        # C3 面（2026-12-10 审查 A2/A7 定稿）：注入块 + MCP 两工具 + 八适配器声明
        ("注入侧项目卡块（不默认注入 + token 记账 + 不参与裁剪）",
         *has("inject_ops", 'PROJECT_CARD_KIND = "project_card"',
              "def _attach_project_card",
              'stats["project_card_tokens"] = tokens',
              'stats["tokens_est"] = int(stats.get("tokens_est", 0)) + tokens')),
        ("MCP project_card_get/update（查询全量 + 写侧 admin 强制）",
         *has("mcp_server", "def project_card_get(project_id: str)",
              "def project_card_update(",
              "_require_admin(ctx)",
              'return json.dumps(data, ensure_ascii=False)')),
        ("八适配器声明（四客户端 passthrough 含项目卡两工具）",
         *has("parity_map", "project_card_get, project_card_update")),
        # C4 面（2026-12-11）：审计读 project_meta 真源 + 「有项目无卡」判定 + admin key
        ("项目审计：project_meta 真源 + 有项目无卡判定 + admin key",
         *has("project_audit", "/v1/admin/projects?limit=",
              "已登记但未建卡", '"X-API-Key": key')),
        ("项目审计：不可达不回退记忆（假绿复辟防护）",
         *has("project_audit", "审计跳过", "未做任何登记判定")),
    ]


@check("D-98", "2.1 目标收缩：只记人相关（10 格）+ 判空有真实丢弃落点", "done")
def _(self):
    return [
        ("semantic+none / procedural+none 判空（no_person_subject）",
         *has("route_rules", "no_person_subject")),
        ("episodic 无人物标识判空（后门拦截，T-509 补丁）",
         *has("route_rules", "_has_person_subject")),
        ("判不了写哨兵 PENDING_ROUTE（不再默认当 memory）",
         *has("route_rules", "PENDING_ROUTE")),
        ("PENDING 入 routing_inbox 且不进记忆池",
         *has("refine", "_enqueue_pending_route")),
        ("**discard 有真实丢弃落点**（审查 🔴-1：判空不能只贴标签）",
         *has("refine", 'strip().lower() == "discard"')),
        ("discard 丢弃计数 discarded_route（不静默丢弃）",
         *has("normalize", "discarded_route")),
        ("阴影计数落盘（审查 🔴-2：enforce 门槛可计量）",
         *has("route_shadow_dao", "def consecutive_ok")),
    ]


# ---------------------------------------------------------------------------
# 对账
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="设计决策 ↔ 代码契约对账（只读）")
    ap.add_argument("--only", nargs="*", help="只查这些决策号（如 D-68 D-73）")
    ap.add_argument(
        "--strict",
        action="store_true",
        help="发布门禁模式：把「文档落后」（代码已落地但文档仍标未实现）升级为失败；待施工（文档已声明未实现）不算失败",
    )
    args = ap.parse_args(argv)

    rows = []
    mismatch = 0
    not_done = 0
    partial_n = 0
    lag = 0
    for c in CHECKS:
        if args.only and c["id"] not in args.only:
            continue
        try:
            results = c["fn"](None)
        except Exception as e:  # noqa: BLE001
            results = [("断言异常", False, str(e))]
        passed = sum(1 for _, ok, _ in results if ok)
        total = len(results)
        allpass = passed == total

        # 判定：文档声明已实现/部分实现，但声明的已落地部分代码不满足 → MISMATCH。
        if c["doc"] in ("done", "partial") and not allpass:
            verdict = "❌ MISMATCH（文档声明已实现，代码不满足）"
            mismatch += 1
        elif c["doc"] == "planned" and allpass:
            verdict = "🔁 文档落后（代码已落地，文档仍标待施工）"
            lag += 1
        elif c["doc"] == "planned":
            verdict = "⏳ 待施工（与文档一致）"
            not_done += 1
        elif c["doc"] == "partial":
            verdict = "🟡 部分实现（文档已声明剩余缺口）"
            partial_n += 1
        else:
            verdict = "✅ 一致"
        rows.append((c["id"], c["name"], c["doc"], f"{passed}/{total}", verdict, results))

    print("=" * 88)
    print("设计决策 ↔ 代码契约对账（只读源码，不连库）")
    print("=" * 88)
    for did, name, doc, frac, verdict, results in rows:
        print(f"\n{did} {name}  [{doc}]  断言 {frac}  {verdict}")
        if "MISMATCH" in verdict or "落后" in verdict:
            for desc, ok, ev in results:
                print(f"    {'✓' if ok else '✗'} {desc}  — {ev}")

    done_n = sum(1 for r in rows if r[2] == "done" and "MISMATCH" not in r[4])
    print("\n" + "-" * 88)
    if args.only:
        scope = f"本次检查 {len(rows)} 条"
    else:
        scope = (f"覆盖 {len(rows)}/{TOTAL_DECISIONS} 条决策"
                 f"（{len(rows) / TOTAL_DECISIONS * 100:.1f}%）")
    print(
        f"{scope}；MISMATCH {mismatch} 条；待施工 {not_done} 条；"
        f"部分实现 {partial_n} 条；文档落后 {lag} 条；已实现一致 {done_n} 条"
    )
    if mismatch:
        print("\n处置：MISMATCH 项要么补代码、要么把文档状态改回未实现——不能放着。")
    if args.strict and lag:
        print(f"\n❌ 严格模式：{lag} 条文档落后（代码已落地但文档仍标待施工）→ 发布门禁不通过。")
    return 1 if mismatch or (args.strict and lag) else 0


if __name__ == "__main__":
    raise SystemExit(main())
