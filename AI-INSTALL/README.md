# AI-INSTALL — 让 AI 独立完成 SGME 的部署、接入与初始化

> 本目录是**写给 AI 读的操作体系**：把本目录交给你的 AI（Hermes / DSH / Claude Code / 任意 Agent），它就能自主完成 —— 部署 SGME → 接入 → 初始化本地文件 → 进入日常使用循环 —— 全程不需要用户读技术文档。
>
> 中英双语：每个文件 = 中文正文 + English section。

## 快速开始

把下面这句话发给你的 AI（推荐）：

> 「读 `AI-INSTALL/README.md`，然后按 `prompts/` 里任务卡的顺序，帮我部署并接入 SGME；每步完成后按 `selfcheck.md` 自检并向我汇报。」

> 实例已在运行时更省事：无需仓库文件——SGME v1.7.2+ 把本目录内置进服务端，`GET {base}/v1/onboarding/docs` 拿索引、`GET {base}/v1/onboarding/docs/<文件名>` 拿全文（免 Key）。

## 任务卡清单

| # | 文件 | 任务 | 完成判据 |
|---|------|------|----------|
| ① | `prompts/01-install.md` | 部署 / 发现 SGME | 健康探针 200 + 版本号 |
| ② | `prompts/02-connect.md` | 接入与验证（通用 / Hermes / DSH 三路；含专属 Key 签发与 admin key 同步） | 专属 Key 已签发 + 4 项联通自检全绿 |
| ③ | `prompts/03-init-agent-files.md` | 初始化本地身份文件（SOUL / USER / MEMORY / AGENTS 等） | 文件生成 + 一轮读写回环 |
| ④ | `prompts/04-daily-loop.md` | 日常使用循环（检索 / 写入 / 提炼 / 技能） | 行为清单逐项勾选 |
| ⑤ | `resilience.md` | **故障自救**（SGME 离线/超时/注入缺失时：分级修复 + 降级 + 技能补位，纯命令清单，任何 agent 可用） | 按第 1 节判定出状态并完成第 2 节对应动作 |
| ✔ | `selfcheck.md` | 接入后自检 | **8 项**全绿（含自我配置 + 适配器） |

## 本目录文件

- `agent-onboarding.md` —— **协议层唯一真相**（服务发现 / 连接 / 写入 / 提炼 / 技能 / 2.0 管理面），所有任务卡以它为准，本目录不复制其内容。
- **在线读取（v1.7.2+ 服务端内置，免 Key）**：`GET {base}/v1/onboarding/docs` 拿索引；`GET {base}/v1/onboarding/docs/<文件名>` 拿全文（含本目录全部文件）。
- `免费模型Key申请指南.md` —— 免费 LLM / 向量 Key 申请（两款免费平台，零充值）。
- `prompts/` —— 可整段复制给 AI 的提示词（每份含中文 + English 两个复制块）。
- `selfcheck.md` —— 自检清单（**八项**：发现/连通/写入/检索/提炼/技能/**自我配置**/**适配器**）与常见失败处置。
- `skill_fetch.py` —— 跨机技能包拉取脚本（下载→校验→解包→本地落盘；本体可经在线文档端点获取）。
- 官方适配器经技能库自助获取：`skill_search("adapter")` → `skill_get` 读指引 → **取完整包**：同机 `skill_materialize` 落盘（服务端文件系统）/ 跨机 `skill_fetch.py` 拉取（`GET /v1/skills/{name}/package` 一键下载校验解包；详见 `agent-onboarding.md` §6.1）。
- **能力平面**：SGME 核心是 `memory / skills / wiki`（另有可选凭据模块 `credentials`——跨机共享重要 KEY，标准姿势 `sgme-cred run` 注入）；只安装宿主适配器，普通专业 skill 按需检索，不批量复制到本地。
- **内置开发能力**：技能库已纳入 `coding-workflow`、`sgme-development`、`sgme-adapter-development`、`sgme-docs-authoring`、`sgme-operations` 和 `skill-governance`；编码、运维和技能治理先从 SGME 检索，不要求宿主另装一套同名 skill。

## 2.0 新增能力速查

| 能力 | 入口 | 详见 |
|---|---|---|
| 待审队列 | `GET /v1/admin/review/pending`；`POST .../{memory_id}/approve` / `reject`；`POST .../auto-resolve` | `agent-onboarding.md` §8.5.1 |
| 运维看板 | `GET /v1/admin/ops/ttl-disposition`、`GET /v1/admin/ops/llm-cost`（Admin Key） | §8.5.2 |
| 凭证管理 | `GET/POST /v1/credentials`、`GET/DELETE /v1/credentials/{key}`、`POST .../restore`、`GET /v1/credentials/export` | §4.3 |
| 角色演化 | `GET/POST /v1/admin/roles/{role_id}/evolution`；基线层 `extensions.sgme_profile` | §8.5.3 |
| 技能包通道 | `GET /v1/skills/catalog-version`、`.../{name}/manifest`、`.../{name}/package`、`.../{name}/files/{relpath}` | §6.3 |
| 技能编写 | `scripts/skill_workspace.py pull/status/push`（仓库内，不随镜像） | §6.4 |

> 数据卫生：地址一律用 `<NAS_IP>` / `{base}` 占位；凭据列表永不含明文值，`export` 是危险操作（批量明文）。

## 2.1 版本基线与增量

> **版本基线 2.1.0**（本节全部能力以 2.1.0 为准；协议细节仍以 `agent-onboarding.md` 为准，本节只做编排与速查）。

### 2.1 schema 增量

| 库 / 表 | 2.1 增量 |
|---|---|
| `memory.db` `memories` / `memory_archive` | **九列**：`type_axis` / `scope` / `owner_role_id` / `evidence_count`（NOT NULL，默认 0）/ `stated_at` / `occurred_at_source` / `occurred_precision` / `occurred_range` / `seq`；索引 `idx_mem_timeline(occurred_at, seq)` 与 `idx_mem_scope_role(scope, owner_role_id, status)`。存量行全部 NULL = unknown（豁免必填校验，不编造）。 |
| `memory.db` **新表 ×3** | `l1_truncated`（L1 截断台账）/ `route_migration_log`（路由迁移台账）/ `skill_nominations`（提名指针，status 只允许 pending/adopted/expired） |
| `skills.db` `skills` | **raw 四列**：`raw_md`（SKILL.md 完整字节，单一真相）/ `raw_sha256` / `raw_mode`（默认 420 = 0o644）/ `raw_source`（file / reconstructed / drift）；`skill_files` 增 `mode` 列 |
| `wiki.db` `wiki_pages` | **出处与元数据六列**：`origin_json` / `derived_from` / `page_version` / `conflict_json` / `occurred_at` / `time_kind`（stated / ingested）+ 索引 `idx_wiki_occurred`。links/backlinks 刻意不落列（边一律走 `wiki_links`） |
| `memory.db` `routing_inbox` | `pending_kind` / `route_reason` 两列（把「停在哪一类 PENDING」说清；分流动作记账落本表，不落 memories） |

**2.1 新配置键 ×9**（不配置 = 2.0 行为，缺省零回归）：`skills.write_enabled` / `skills.hot_names` / `skills.nominations_retention_days` / `prune.tool_keep_chars` / `prune.record_truncation` / `memory.inject.i1_budget_tokens` / `memory.inject.i2_focus_days` / `memory.inject.i2_status_days` / `search.default_sources`。

### 2.1 新 HTTP 端点

> 现状照抄自服务端路由注册（`sgme/server/routes_memory.py` / `routes_admin.py`）；错误码 → HTTP 状态映射见 `agent-onboarding.md` §9。

| 端点 | 鉴权 | 说明 |
|---|---|---|
| `GET /v1/timeline` | Agent Key | 时间线视图：记忆侧 + wiki 侧事件按 `occurred_at` 归并排序。参数：`scope`（默认 user）/ `owner_role_id` / `from` / `to` / `limit` / `offset`；`scope=agent` 时 `owner_role_id` **必填**（缺 → 422 `ERR_INVALID_ARGS`）。`occurred_at IS NULL` 条目恒排末尾并标 `time_unknown=true`；`occurred_precision=approx` 条目带 `occurred_display="约 YYYY"` |
| `GET /v1/admin/skill-nominations` | Admin Key | 提名指针队列：pending 列表（含 `age_days`，先来先处理）+ `by_status` 状态计数。查询时**惰性过期清理**（默认 30 天未采纳自动过期，`skills.nominations_retention_days` 可调）。参数：`limit`（1–500，默认 50） |
| `POST /v1/admin/skill-candidates/adopt` | Admin Key | 采纳入口，**按 body 形态分流**：`{"nomination_id", "content"}`（2.1 提名指针采纳，幂等键 = nomination_id；scripts 禁声明 / gates 门禁 / 句子重合约束强制执行）或 `{"memory_id", ...}`（D-67 旧通道：skill_candidate 记忆转技能候选，幂等） |
| `GET /v1/admin/pending-route` | Admin Key | PENDING_ROUTE 人工分类队列分页列表（与既有低置信兜底队列 `GET /v1/admin/inbox` **互不可见**）。参数：`limit`（1–500，默认 50）/ `offset` |
| `POST /v1/admin/pending-route/{entry_id}/resolve` | Admin Key | 人工收尾一条 PENDING_ROUTE：body `{"resolved_to": "memory\|wiki\|skill\|project\|discard\|constraint\|<去向>"}`（必填，缺 → 400），可选 `{"reviewer": "..."}` 留痕。已处理 → 400，不存在 → 404 |

### MCP 工具：wiki_page_add / wiki_page_update 的 origin 参数（2.1 出处铁律）

- **`wiki_page_add`**（原样入库，幂等 upsert，page_id = 标题 slug + 内容哈希）：
  - 出处铁律（§5.3.1）：必须提供来源——`origin.session_ids`（≥1）或 `source_url` / `source_file` 之一，三者全无则**拒绝建页**（`ERR_WIKI_ORIGIN_REQUIRED`）。
  - `origin`（dict）：`{"session_ids": [...], "source_ref": "..."}`；`references`（list[dict]）：`{"type": "url"|"file", "value": ..., "ts": ...}` 数组；`derived_from`（list[page_id]）；`conflict`（dict，冲突并存人工裁决入口）。
  - 时间轴：会话产物页传 `occurred_at=会话时间` + `time_kind="stated"`；导入 / 聚合页缺省 `time_kind="ingested"`（`occurred_at` 缺省取入库时刻）。
- **`wiki_page_update`**（append=true 默认追加；ADD-only + entry hash 去重幂等）：
  - 出处追加（§4.3）：`origin.session_ids` 或 `references` 传入时，references **合并去重**（同 type+value 不重复）+ `page_version` +1，正文结论不动（noop 时也追加出处）。
  - `occurred_at` / `time_kind`（stated / ingested）**显式传入才落**（None 保持原值）。

### 运维操作步骤（O 系列）

> O 系列是运维向操作步骤编排：O1 部署由 `prompts/01-install.md` 覆盖（单一真相源，此处不复制）；O2 / O3 是 2.1 新增的两步。命令原文复制自脚本 docstring；`<target_dir>` 一律占位，**脚本绝不默认指向生产路径**——生产 NAS 侧由人工在维护窗口执行。

**O2 · 全新建库（`scripts/init_db.py`）**

```
python scripts/init_db.py <target_dir> [--no-seed] [--force]
```

- `<target_dir>` 必填显式传参；护栏四道：①目标目录命中生产路径黑名单 / `$SGME_HOME`（含其子目录）→ 拒绝（exit 2）；②目录已存在任一 `.db` 且无 `--force` → 拒绝；③`--force` 覆盖前把旧库 rename 成 `<name>.db.bak-<YYYYMMDD-HHMMSS>`（**不删除**）；④目录不存在自动创建。
- `--no-seed`：跳过注册表种子导入（`dimension_registry` / `dimension_alias` 保持空表，导入维度数打印 0）；默认导入 `sgme/resources/registry/*.yaml` 全部维度与别名。
- 自证：建完打印 `memories` / `skills` / `wiki_pages` 三表 `COUNT`（全新库必须全 0，任一非 0 → exit 1）与导入维度数。
- **验收判据**：退出码 0 + 三表 COUNT = 0 + 维度数 > 0（未给 `--no-seed` 时）。
- 环境隔离：脚本加载配置前自动摘除 `SGME_HOME`（防串台读到用户覆盖配置），结束后还原。

**O3 · 2.1 回填升级（`scripts/backfill_2_1.py`）**

```
python scripts/backfill_2_1.py <target_dir>                 # dry-run（默认，零写入）
python scripts/backfill_2_1.py <target_dir> --apply         # 真写（wiki 先自动备份）
python scripts/backfill_2_1.py <target_dir> --wiki-only     # 只跑 wiki 回填
python scripts/backfill_2_1.py <target_dir> --skills-only   # 只跑 skills 回填
```

- **两阶段纪律**：先 dry-run 看将变更行数与样例（只读连接，零写入），确认后再 `--apply`；`--apply` 前自动把 `wiki.db` 备份成 `wiki.db.bak-<YYYYMMDD-HHMMSS>`（拷贝，不删原库）。
- wiki 回填口径：有来源页（`source_url` / `source_file`）合成 references 型 `origin_json`（格式与运行时写入逐字段对齐）；无来源页 `origin_json` 留 NULL 标 legacy（**不编造出处**）；`ingested_at` 缺失的页 `occurred_at` 逐级回退到 `updated_at` 并进 warning 清单。
- 幂等：UPDATE 仅命中 `WHERE time_kind IS NULL AND origin_json IS NULL`，重跑零变更；wiki 单事务，`--apply` 失败整体 ROLLBACK。
- skills 回填**委托复用** `scripts/skills_backfill_raw_md.py`（complete / mismatch（仅标 drift）/ missing_source（由列重建）三清单，避免两套实现漂移）。
- **memory 排除声明：memory 库 2.1 无需回填，本脚本永不连接 `memory.db`。**
- **验收判据**：dry-run 退出码 0 且目标库未写入 → `--apply` 后「更新 N 行」与 dry-run 计数一致 → 重跑 `--apply` 报「更新 0 行」。

## 四条原则

1. **写给 AI**：指令式、步骤化、每步带验收；不允许跳步。
2. **单一真相源**：协议细节以 `agent-onboarding.md` 为准，其余文件只做编排与引用。
3. **安全默认**：密钥只走环境变量；每 Agent 专属 Key（接入时签发，不复用共享/默认 Key）；AI 不得要求用户把 Key 贴进对话；写入内容遵循「数据卫生」规范（真实值一律占位符）。
4. **约定不由 agent 自己定**（v2.1 起）：接入铁律的唯一真源是用户维护的规则集 `sgme/resources/rules/rules.yaml`；agent **不得自行新增、改写或删除铁律**，发现冲突只能上报。配置文件中只允许存在受管区块（`<!-- SGME:RULES vN BEGIN/END -->`），由 `sgme-rules sync` 重写，区块外内容不动。

---

## English

**AI-INSTALL — hand your SGME setup to an AI.** This directory is a set of AI-facing instructions: give it to any agent (Hermes / DSH / Claude Code / any) and it can deploy SGME → connect → initialize the agent's local identity files → run the daily memory loop — without the user reading technical docs. Every file is bilingual (Chinese body + English section).

**Quick start** — send this to your AI:

> "Read `AI-INSTALL/README.md`, then follow the task cards under `prompts/` in order to deploy and connect SGME for me; self-check against `selfcheck.md` after each step and report back."

> Faster when an instance already runs — no repo files needed: SGME v1.7.2+ ships this directory inside the server. `GET {base}/v1/onboarding/docs` (index) / `GET {base}/v1/onboarding/docs/<file>` (full text), no key required.

**Task cards**: `01-install` (deploy/discover → health 200 + version) → `02-connect` (connect & verify — dedicated key minting + admin key sync included; generic / Hermes / DSH → dedicated key minted + 4 green checks) → `03-init-agent-files` (initialize SOUL / USER / MEMORY / AGENTS → files created + one read/write round-trip) → `04-daily-loop` (retrieve / append / refine / skills → checklist).

**Capability plane**: SGME's three core modules are `memory / skills / wiki` (plus an optional `credentials` module for cross-machine KEY sharing, injected via `sgme-cred run`). Install only the host adapter; retrieve ordinary specialist skills from SGME on demand instead of copying many skills locally.

**Files**: `agent-onboarding.md` (protocol source of truth, including the 2.0 management surface), `免费模型Key申请指南.md` (free API keys), `prompts/` (copy-paste prompts), `selfcheck.md` (post-setup checks). **Online (v1.7.2+, no key)**: `GET /v1/onboarding/docs` (index) / `GET /v1/onboarding/docs/<file>` (full text).

**What's new in 2.0**

| Capability | Entry points | Details |
|---|---|---|
| Review queue | `GET /v1/admin/review/pending`; `POST .../{memory_id}/approve` / `reject`; `POST .../auto-resolve` (7-day conservative auto-store) | `agent-onboarding.md` §8.5.1 |
| Ops dashboards | `GET /v1/admin/ops/ttl-disposition`, `GET /v1/admin/ops/llm-cost` (admin key; empty tables return zero totals, not 500) | §8.5.2 |
| Credentials | `GET/POST /v1/credentials`, `GET/DELETE /v1/credentials/{key}`, `POST .../restore`, `GET /v1/credentials/export` | §4.3 |
| Role evolution | `GET/POST /v1/admin/roles/{role_id}/evolution`; baseline layer lives in the role card's `extensions.sgme_profile` | §8.5.3 |
| Skill package channel | `GET /v1/skills/catalog-version`, `.../{name}/manifest`, `.../{name}/package` (tar.gz), `.../{name}/files/{relpath}`; two-level cache (catalog-version short-circuit + `package_sha256` compare) with atomic local landing | §6.3 |
| Skill authoring | `scripts/skill_workspace.py pull/status/push` (repo checkout only, not shipped in the image) | §6.4 |

**What's new in 2.1** (baseline **2.1.0**; protocol details still live in `agent-onboarding.md`)

| Area | What changed |
|---|---|
| Schema | `memories` + 9 columns (`type_axis`, `scope`, `owner_role_id`, `evidence_count`, `stated_at`, `occurred_at_source`, `occurred_precision`, `occurred_range`, `seq`); 3 new tables (`l1_truncated` / `route_migration_log` / `skill_nominations`); `skills` raw block (`raw_md` / `raw_sha256` / `raw_mode` / `raw_source`); `wiki_pages` provenance block (`origin_json` / `derived_from` / `page_version` / `conflict_json` / `occurred_at` / `time_kind`); `routing_inbox` + `pending_kind` / `route_reason` |
| Config | 9 new keys, all defaulting to 2.0 behavior: `skills.write_enabled`, `skills.hot_names`, `skills.nominations_retention_days`, `prune.tool_keep_chars`, `prune.record_truncation`, `memory.inject.i1_budget_tokens`, `memory.inject.i2_focus_days`, `memory.inject.i2_status_days`, `search.default_sources` |
| HTTP endpoints | `GET /v1/timeline` (Agent Key; memory + wiki events merged by `occurred_at`; `scope=agent` requires `owner_role_id`, else 422); `GET /v1/admin/skill-nominations` (Admin Key; lazy 30-day expiry on read); `POST /v1/admin/skill-candidates/adopt` (body-dispatched: `{nomination_id, content}` = 2.1 nomination adopt / `{memory_id, ...}` = D-67 legacy channel); `GET /v1/admin/pending-route` + `POST /v1/admin/pending-route/{entry_id}/resolve` (body `{"resolved_to": ...}` required) |
| MCP tools | `wiki_page_add`: provenance is mandatory — `origin.session_ids` (≥1) or `source_url` / `source_file`, otherwise rejected (`ERR_WIKI_ORIGIN_REQUIRED`); `wiki_page_update`: passing `origin.session_ids` / `references` merges references (dedup by type+value) and bumps `page_version`, body untouched; `occurred_at` / `time_kind` only land when passed explicitly |
| Ops steps | **O2** fresh database build: `python scripts/init_db.py <target_dir> [--no-seed] [--force]` (explicit target only; production paths / `$SGME_HOME` rejected; `--force` renames old DBs to `*.bak-<timestamp>` instead of deleting; self-checks all three tables are empty). **O3** 2.1 backfill: `python scripts/backfill_2_1.py <target_dir> [--apply] [--wiki-only|--skills-only]` — **dry-run by default, zero writes**; two-phase (dry-run → `--apply`); auto-backs up `wiki.db` before applying; idempotent (`WHERE time_kind IS NULL AND origin_json IS NULL`); skills side delegates to `scripts/skills_backfill_raw_md.py`; **the memory store needs no 2.1 backfill and the script never opens `memory.db`** |

> Data hygiene: use `<NAS_IP>` / `{base}` placeholders only; credential listings never contain plaintext values, and `export` is a dangerous bulk-plaintext operation.

**Principles**: AI-first instructions with acceptance criteria per step; single source of truth (this directory references, never duplicates, the protocol doc); secrets only via environment variables — each agent mints its own dedicated key at connect time (never a shared or default key). **Since v2.1**: access rules live in one place (`sgme/resources/rules/rules.yaml`) maintained by the user; agents must never invent or edit hard rules — only a managed block (`<!-- SGME:RULES vN BEGIN/END -->`) inside their config files, rewritten by `sgme-rules sync`.
