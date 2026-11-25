# SGME 2.1 接口统一审计报告（HTTP / MCP / 适配器三层对账）

- 审计基线：SGME 2.1.0（commit ddd66e0）
- 审计日期：2026-11-30
- 审计人：T3 接口统一审计（软件工程师·第二路）
- 结论速览：**MCP 面 ✅ ／ HTTP 面 ✅ ／ 适配器面 ❌（3 处调用面漂移 + 1 处文档面缺口）**

---

## 一、MCP 面（`sgme/mcp_server.py`）——✅ 一致

**核查对象**：ONBOARDING_TOOLS 能力清单（619 行起）vs 各 `@tool` handler 实际签名/行为。

| 工具 | 注册表描述 | handler 签名 | 结论 |
| --- | --- | --- | --- |
| `wiki_page_add` | 描述含「必须提供来源：origin.session_ids 或 source_url/source_file」 | 已带 `origin / references / derived_from / conflict / occurred_at / time_kind` 全部 2.1 参数，并逐参数透传 `operations.wiki.create_page` | ✅ |
| `wiki_page_update` | 描述含出处追加语义 | 已带 `origin / references / occurred_at / time_kind`，逐参数透传 `operations.wiki.update_page` | ✅ |
| 其余 63 个工具 | ONBOARDING_TOOLS 与 `@tool` 一一对应 | 有测试断言防漂移（既有机制） | ✅ |

- FastMCP 工具 schema 由函数签名自动生成，2.1 新参数已随签名暴露给客户端。
- **判定**：timeline / adopt / pending-route 为管理操作，遵循既有先例**不加 MCP 工具**
  （同 `skill_candidate_*`、purge 走 HTTP 管理面的口径），MCP 面无需变更。

## 二、HTTP 面（`sgme/server/routes_*.py`）——✅ 一致

**2.1 新端点全部实装**：

| 端点 | 位置 | 鉴权 | 状态 |
| --- | --- | --- | --- |
| `GET /v1/timeline` | routes_memory.py:378 | agent key | ✅（scope=agent 缺 owner_role_id → 422 预检） |
| `GET /v1/admin/skill-nominations` | routes_admin.py:2107 | admin key | ✅（含惰性过期清理 + by_status 计数） |
| `POST /v1/admin/skill-candidates/adopt` | routes_admin.py:1522 | admin key | ✅ body 双形态分流：`{nomination_id, content}`（D-36 提名采纳）／`{memory_id,...}`（D-67 旧通道） |
| `GET /v1/admin/pending-route` | routes_admin.py:2144 | admin key | ✅（WP3 F-4 人工分类队列出口） |
| `POST /v1/admin/pending-route/{id}/resolve` | routes_admin.py:2162 | admin key | ✅（resolved_to 必填校验在 operations 层） |

**响应体「向后兼容只增不改」核查**：

- wiki 写端点（POST/PATCH `/v1/wiki/pages*`）已透传 origin/references/derived_from/conflict/occurred_at/time_kind，
  出处铁律在 operations 层强制（`ERR_WIKI_ORIGIN_REQUIRED` → HTTP 422）。✅
- skills 面 `raw_md / raw_mode / raw_source`（2.1 B0）在 `operations/skills.py` 读路径随记录带出。✅
- timeline 响应带 `occurred_precision=approx → occurred_display`、`time_unknown=true`（P-4）。✅
- `/v1/capabilities`：**无需**登记 2.1 新端点。该端点的 endpoints 清单只收「语义已变的处置项」
  （conflict 409 / gone 410，D-64 口径），2.1 新端点均为纯新增（无旧语义可冲突），不属处置对象。✅

## 三、适配器面（`adapters/`）——❌ 3 处调用面漂移 + 1 处文档面缺口

### 漂移点清单

| 编号 | 范围 | 问题 | 严重度 |
| --- | --- | --- | --- |
| **D-1** | doubao / mimo / workbuddy / zcode 四个 `scripts/sgme_client.py` | `wiki_page_add(title, content, category)` 不透传 origin/source_url/source_file → 2.1 出处铁律下必然 `422 ERR_WIKI_ORIGIN_REQUIRED`（CLI `wiki-page-add` 同样无出处参数） | **P0（写通道全断）** |
| **D-2** | dsh `sgme-bridge`（src/tools.ts + src/sgme-client.ts） | `wiki_page_add` / `wiki_page_update` 工具参数与 `WikiPageCreateRequest` 类型均无 origin → 同上（add 必挂；update 缺出处追加能力） | **P0（add）／P2（update 出处追加缺失）** |
| **D-3** | hermes `__init__.py` | `sgme_wiki_page_add` / `sgme_wiki_page_update` 工具 schema 与 `_t_*` handler 均无 origin 透传 → 同上 | **P0（add）** |
| **D-4** | hermes `plugin.yaml` | `version: "2.0.31"` ≠ `sgme.__version__`（2.1.0），`test_plugin_yaml_version_follows_sgme_version` 当前**红** | P1 |
| **D-5** | MCP `agent_onboarding` 正文 + `AI-INSTALL/agent-onboarding.md` | 未提及 2.1 管理面 HTTP 入口（timeline / skill-nominations / adopt 分流 / pending-route + resolve，含鉴权等级），agent 无法自助发现 | P2 |

### 核查通过项（无需修）

- **route 六值口径**：八适配器调用面 grep 无 `skill_candidate` / `wiki_candidate` **枚举值字面量**
  （SKILL.md 中的 `skill_candidate_*` 是工具名、DSH 的 `routes` 字段是检索路 bm25/vector，均与 route 枚举无关）；
  数据存量的旧值归一由读侧 `sgme/data/enum_alias.py` 承担，展示层无判非法逻辑。✅
- **claude-code / codex**：MCP 动态代理（mcp_proxy）对工具 schema 全量透传，origin 参数自动可用。✅
- **机器对账基线**（审计时点留档）：
  - `python scripts/adapter_parity.py`：✅ 无漂移（所有基准工具在 8 适配器均有实现/透传/豁免声明）；
    注：parity 只对齐**工具存在性**，参数级漂移（D-1~D-3）不在其覆盖面，属本审计新发现。
  - `python scripts/check_adapter_freshness.py --json`：✅ ok=true，findings/gaps 空（deploy 指向本机 dsh profile）。

## 四、修复项（按编号）

| 修复项 | 对应漂移 | 内容 | 影响文件 |
| --- | --- | --- | --- |
| F-1 | D-1 | 四 python 客户端 `wiki_page_add` 加 origin/source_url/source_file/occurred_at/time_kind 透传；CLI `wiki-page-add` 加 `--session-ids/--source-url/--source-file/--origin-json`；SKILL.md 命令行矩阵与铁律提示同步 | `adapters/{doubao,mimo,workbuddy,zcode}/scripts/sgme_client.py`、各 `SKILL.md` |
| F-2 | D-2 | DSH bridge 两 wiki 工具加 origin 参数与类型、测试补断言 → `npm build`（tsdown）重建 `lib/` | `adapters/dsh/sgme-bridge/src/{tools,sgme-client}.ts`、`tests/wiki-tools.test.ts`、`lib/` |
| F-3 | D-3 | hermes 两 wiki 工具 schema + handler 补 origin 透传 | `adapters/hermes/__init__.py` |
| F-4 | D-4 | `plugin.yaml` version → 2.1.0（跟随 SGME 版本口径，T-227 教训） | `adapters/hermes/plugin.yaml` |
| F-5 | D-5 | `agent_onboarding` quickstart 增 2.1 管理面 HTTP 入口（含鉴权等级）；`AI-INSTALL/agent-onboarding.md` 同步 | `sgme/mcp_server.py`、`AI-INSTALL/agent-onboarding.md` |
| F-6 | 全部 | 重打包：`publish_adapter_skills.py` 重建 `skills/adapter-*`（派生物）→ freshness --strict-deploy 全绿 → parity 零漂移复核 | `skills/adapter-*`、`adapters/dsh/sgme-bridge/lib/` |

修复后复核与 commit 记录见各修复 commit 说明；最终机器校验输出以 F-6 回执为准。
