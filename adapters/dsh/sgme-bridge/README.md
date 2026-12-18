# dsh-sgme — SGME 记忆引擎 DSH 插件

> 当前版本 **0.6.15**（2026-12-18）：连续兼容版——DSH `0.3.0-rc.4` 实测通过（typecheck 0 错 + 358 测试全绿 + 隔离真宿主冒烟 PASS（真实注册 dsg:rules section））；`engines.dsh` 宽下界，不再逐 RC 抬 peer 基线。

把 [SGME 拾光记忆引擎](https://github.com/freehul/sgme) 接入 DeepSeek Harness（DSH），让 DSH 拥有**多智能体共享的长期记忆**与**主动关怀**能力。

你的 AI，从此记得你——聊过的事，它都记得，还会主动关心你。

## 能力

| 能力 | 说明 |
|---|---|
| **画像自动注入** | `agent/pre-step` middleware：会话首步自动拉取 SGME 画像 + 相关记忆注入模型上下文（v2，2026-08-16 从"打日志"升级为真注入） |
| **能力面自检** | D-58（v0.6.5）：启动 fire-and-forget 读 `GET /v1/capabilities`，与适配器声明的 `api_compat`（1.x）比较；不一致只打日志提示、不阻塞；旧版服务端无该端点按 1.x 继续 |
| **宿主契约自检** | T-526（v0.6.15）：tools / commands / systemPrompt / context / session-sync 五面独立跟踪 `pending → ok / degraded`；commands、systemPrompt 用 Cordis `ctx.inject` 可选子域。在核心 `tools` 服务存在的前提下，单面方法缺失或注册失败只降级该面（`tools` 服务整体缺失时插件不激活，无自检输出）；输出固定机读摘要 `[dsh-sgme][host-contract]`，不让其余能力一起消失 |
| **对话冷场修复** | D-72（v0.6.4）：首步注入后仅当本地启发式判定可能冷场（最近 2 条 user 均 ≤6 字无问号 / 寒暄词）时，附带会话 `history` 额外探测一次 `/v1/inject`；收到 `kind=coldstart_repair` 块则注入 1 条修补提示（同一会话最多 1 次；普通长对话零额外请求） |
| **自动捕获** | session-sync 监听会话事件，每轮对话自动 `append` 落盘（零 LLM 成本） |
| **记忆检索** | `memory_search` 检索 L1.5 标签化记忆池（带溯源） |
| **知识库检索** | `wiki_search` 检索 L2 场景知识库（比记忆更精炼） |
| **技能按需注入** | `skill_search` / `skill_digest` / `skill_get` / `skill_list` / `skill_coldstart` 五工具（v0.4.0）——对齐 SGME 1.1.0 范式：技能不预载，按需检索 → 拉全文注入 |
| **聚合答案** | `answer`（v0.5.0）——跨会话计数/列举/时序推理（「我一共提过几次 X」），比记忆检索多一步 LLM 答案合成 |
| **运维观测** | `health` / `stats` / `config_get` / `config_update` / `refine_status` / `refine_trigger` / `refine_batch` / `signal_clear`（v0.5.0）——连接自检、记忆水位、提炼监控与配置读写 |
| **技能写侧** | `skill_materialize`（L3 字节保真落盘成真文件）/ `skill_put` / `skill_delete` / `skill_rename`（v0.5.0） |
| **主动关怀** | `signal_pull` / `signal_claim` / `signal_ack` 三工具，消费 SGME 关怀信号——信号消费 = 主动关怀，谁消费谁标记 |
| **待审队列** | `review_list` / `review_approve` / `review_reject` / `review_auto_resolve` 四工具（D-30）——needs_review 闸门的人工放行/拒绝与超期低权/丢弃消化（D21-22） |
| **DSH 规则注入** | 读取 `~/.dsh/dsg-rules/rules.md` 注册为 `dsg:rules` system section（order -70）——身份/铁律/SGME手册/偏好/环境进稳定层，前缀缓存全命中（v0.2，2026-08-16） |

## 前置条件

> ⚠️ **兼容性（连续兼容策略，2026-12-18 实测）**：
>
> | DSH 版本 | 验证状态 |
> |---|---|
> | `0.3.0-rc.4` | ✅ **已验证 / 当前构建基线**（dsh-sgme 0.6.15：typecheck 0 错 + 358 测试全绿 + 隔离真宿主冒烟 PASS） |
> | `0.3.0-rc.2` | 历史基线（dsh-sgme 0.6.14；接口零变更的纯版本基线抬升） |
> | `0.3.0-rc.1` | 历史基线（dsh-sgme 0.6.13；同批适配 DSH 0.3 v4 会话导入） |
> | `0.2.0-rc.2` | 历史基线（dsh-sgme 0.6.0 ~ 0.6.12；0.2.x 用 0.6.4） |
>
> **可加载范围**由 `engines.dsh` 单独决定：`>=0.3.0-rc.4`（下界 = 当前实测运行基线，无上界）。`peerDependencies` 中的 `@deepseek-ai/cordis`、`dsh-tools`、`dsh-commands` 保留包名/宽范围仅为构建外置与 linked 安装解析，**不再是 DSH 版本闸**（DSH 存在 `engines.dsh` 时忽略这些 DSH peer 范围）。
>
> 旧版用户：0.2.x 请使用 `dsh-sgme@0.6.4`；DSH `0.3.0-rc.1` / `rc.2` 分别对应 `0.6.13` / `0.6.14`（未在本适配器验证的旧 RC 上运行 0.6.15，不把历史矩阵算作当前基线）。
>
> ### 版本策略：什么时候才需要更新适配器（T-526）
>
> - **DSH 发新版本**：先读官方 `upgrade-guide/v<T>` 是否触及下方契约面，再在隔离环境跑冒烟（`python scripts/smoke_dsh_sgme.py --timeout 75 --dump-log tmp/smoke-dsh-sgme.log`）。通过后只更新本 README 的“已验证矩阵”，**不改代码、不 bump 适配器版本、不抬 `engines.dsh` / peer 下界**。
> - **只有真实影响以下契约面才改代码发版**：
>   1. **模块加载硬依赖（无法局部降级）**：`@deepseek-ai/dsh-tools` 的 `defineTool`/`ToolDefinition`、`@deepseek-ai/cordis` 的 `Context`/`effect`/`on`/`logger`/`inject`、内联的 `@deepseek-ai/dsh-llm` `createUserMessage` 消息形状。模块求值期破坏会阻止插件进入 `apply`，由装载日志/真宿主冒烟暴露。
>   2. **服务面（可局部降级）**：`ctx.tools.register`、`ctx.commands.register`、`ctx.systemPrompt.section`。启动自检按五面独立记录；缺失方法或注册抛错只把该面标为 `degraded`。
>   3. **事件运行期契约**：`agent/pre-step`、`turn/start`、`session/event`（`turn/start`、`user/message`、`assistant/message`、`tool/result`、`turn/end`）。自身逻辑/负载访问/消息构造异常被 try/catch，记 warn 并返回基线 decision/不向派发方抛，不打断 turn。
>   4. **持久化数据格式**：`import_history.py` 依赖的 DSH 会话文件（`session.jsonl.zstd` / `session.v4.jsonl.zstd`）。未知的 `session[.vN].jsonl[.zstd]` 候选会告警并以退出码 2 结束，不静默漏导。
>   5. **bundle/patch 方言与配置 schema**：按官方升级指南评估。
> - **降级怎么看**：日志检索 `[dsh-sgme][host-contract]`。全绿为 `state=ok ok=tools,commands,systemPrompt,context,session-sync degraded=none pending=none`；`surface=<name> status=degraded reason=...` 指明面与原因。commands/systemPrompt 是异步子域，启动瞬间可能短暂 `state=pending`，服务就绪后自动转 `state=ok`。
> - **冒烟边界**：脚本用隔离 `DSH_HOME` + 临时 `HOME` + 临时 shipped `web` profile + 最小环境白名单 + 关闭回环 `SGME_BASE_URL=http://127.0.0.1:1`，写入临时 `dsg-rules/rules.md` 强制真实调用 `systemPrompt.section`，采集即脱敏（URL token/Authorization/Bearer/X-API-Key → `<REDACTED>`）；不调用真实 LLM、不写真实 SGME、不改桌面档；只验证真宿主装载/激活/注册期契约，不替代首步注入与 turn 落盘单测。

> ⚠️ **本插件依赖 SGME 本体（Python 服务 :9910），没有它插件是空壳**——先装本体，再装插件。两种路径任选：

**路径 A：Docker 一键部署（推荐）**

```bash
git clone https://github.com/freehul/sgme.git
cd sgme
docker compose up -d                      # 首次自动构建镜像并启动（HTTP 9910）
curl http://localhost:9910/v1/health      # 返回 {"status":"ok"} 即就绪
```

> 需要本机已装 Docker；若 SGME 部署在其他机器/NAS，跳过本机安装，直接把下面的 `SGME_BASE_URL` 指过去即可。

**路径 B：Python 本地开发**

```bash
git clone https://github.com/freehul/sgme.git
cd sgme
python -m venv .venv                      # 需 Python 3.12（项目基准解释器）
.venv\Scripts\activate                # Windows；Linux/macOS: source .venv/bin/activate
pip install -e .
cp config/.env.example .env               # 填入 DEEPSEEK_API_KEY / VOLC_API_KEY 等密钥
python -m sgme                            # 启动服务（HTTP 9910 常驻）
curl http://localhost:9910/v1/health
```

**注册 agent 拿密钥**（两条路径都需要）：本体启动后运行 `adapters/dsh/install.py`，注册 DSH agent，把 `SGME_AGENT_KEY` / `SGME_ADMIN_KEY` 写入 `.env`。

**服务地址**：插件 `baseUrl` 由环境变量 `SGME_BASE_URL` 注入，缺省指向本机 Gateway `http://127.0.0.1:9910`；SGME 部署在 NAS 或其他机器时设 `SGME_BASE_URL` 即可，无需改代码。

## 安装

```bash
# 安装到 profile（dsh plugin 转发 pnpm）
dsh plugin --profile <你的profile> add dsh-sgme
```

## 安装后验证（三步自检）

1. **确认插件已挂载**：`dsh --profile <你的profile> --dump-config`，输出应含 `dsh-sgme`；
2. **一条命令自检**：会话内输入 `/sgme`（或 `/sgme status`）——显示 SGME 连接状态、版本、LLM、记忆水位；不可达时直接给出本体安装指引；
3. **首次对话观察**：对话开始会自动注入画像与相关记忆；可先 `/sgme 试试` 确认检索链路。

> 冷启动提示：新装后记忆池是空的，前几轮对话后记忆才开始积累；`wiki_search` 可立即查到 SGME 自带的操作手册，`skill_coldstart` 可拉到技能检索协议 + SGME 操作手册。

## 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `/sgme status` 显示不可达 | SGME 本体未启动或地址不对 | 按「前置条件」装好本体，确认 `curl /v1/health` 返回 200；本地部署设 `SGME_BASE_URL=http://127.0.0.1:9910` |
| 401 / key 无效 | agent key 未注册或过期 | 运行 `adapters/dsh/install.py` 重新注册 |
| 插件加载报版本不兼容 | 运行中 DSH 不满足 `engines.dsh`（当前 `>=0.3.0-rc.4`） | 升级 DSH 或使用对应历史适配器：DSH 0.2.x → 0.6.4；0.3.0-rc.1 → 0.6.13；0.3.0-rc.2 → 0.6.14 |
| 注入/检索超时或异常走外网 | 代理劫持 localhost | 插件 fetch 显式禁用代理；检查系统代理是否拦截 127.0.0.1 |
| 日志去哪看 | — | 宿主契约摘要/告警搜 `[dsh-sgme][host-contract]`（同时镜像到终端与 Cordis logger）；其余插件日志在 Cordis logger / dsh 诊断；SGME 日志在 `logs/`（本机）或 `docker logs sgme`（容器） |

## 配置

`cordis.patch.yml` 默认值：

```yaml
baseUrl: process.env.SGME_BASE_URL ?? 'http://127.0.0.1:9910'   # 环境变量注入，缺省本机 Gateway
agentKey: process.env.SGME_AGENT_KEY   # 环境变量注入，密钥不落盘
adminKey: process.env.SGME_ADMIN_KEY
agentId: dsh
injectMode: i1i2i3   # 画像注入分层（i1 常驻 / i2 信号 / i3 按需，可组合）；SGME 2.1 只收 i1/i2/i3 及组合，旧值 daily 已非法
syncOnTurnEnd: true
eventNotifyTypes: [anomaly_warn, care_*]   # F2：事件提醒类型白名单（精确 type 或 前缀_*）
```

- `baseUrl` 与密钥均通过环境变量注入（符合 SGME 密钥不落盘铁律）；`SGME_BASE_URL` 缺省指向本机 Gateway `http://127.0.0.1:9910`，SGME 部署在其他机器时改环境变量即可，无需改代码；
- `cordis.patch.yml` 的默认 `injectMode` 已从非法的 `daily` 修正为 `i1i2i3`（与 Config schema 默认及下方示例一致）；
- 生产环境请用 SGME 的 `adapters/dsh/install.py` 注册 agent 后覆盖 dev key（install.py 已把 `SGME_BASE_URL` 一并写入 `.env`）。
- **事件提醒白名单（F2）**：`eventNotifyTypes` 决定哪些事件类型会拼进「【SGME 事件提醒】」注入块，缺省 `[anomaly_warn, care_*]`；`memory_updated` 这类每轮都可能产生的高频事件**默认不提醒**（仍可 `signal_pull` 查看）。支持精确 type 与「前缀_*」前缀匹配，写空数组 = 彻底关掉事件提醒。

## 用法

接入后，DSH 自动拥有 64 个工具（与 SGME 能力面对齐，适配器平级对账零漂移；下表按能力分组列全）：

**检索与知识库（7）**
- `memory_search(query, limit, dimensions, match)` — 查历史事实/偏好/决策，涉及「之前/以前/还记得」时必用；
- `conversation_search(query, limit)` — 检索 L0 原始会话正文（FTS 原文层），与 memory_search 互补（v0.6.0 起）；
- `wiki_search(query, limit)` — 查提炼后的场景知识（FTS5 BM25 + 中文分词）；
- `wiki_pages(category, limit)` — 按 category 列知识库手册目录（如 skill/sgme），渐进式披露 L2 索引层（W5）；
- `wiki_page(page_id)` — 按 page_id 拉取知识库手册全文（技能手册/踩坑记录），索引 skill 引导的加载通道（W5）；
- `wiki_page_update(page_id, content, append, [origin], [occurred_at], [time_kind])` — 追加/覆盖知识库手册正文（W5 回写通道；origin 传入时出处追加，2.1 §4.3）；
- `wiki_page_add(title, content, category, tags, origin, [source_url], [source_file], [occurred_at], [time_kind])` — 新建知识库页面（幂等 upsert；2.1 出处铁律：origin.session_ids / source_url / source_file 三者至少其一，否则 422）。

**技能检索与提名（7，v0.4.0 起；提名通道对齐 D21-34/D21-39）**
- `skill_search(query, limit)` — 检索 SGME 技能库，只返回技能名与触发描述；
- `skill_digest(name)` — 技能摘要：字段 + 正文骨架 + uses 依赖，执行前审核用；
- `skill_get(name, section)` — 拉技能全文注入上下文（section 可只取一节省 token）；
- `skill_list(limit, offset)` — 分页浏览技能库索引；
- `skill_coldstart()` — 冷启动包：1 个《技能检索协议》+ SGME 操作手册；
- `skill_nomination_list(limit)` — 查看技能提名队列（本轮未提名时为 0，不制造噪音）；
- `skill_nomination_adopt(nomination_id, content)` — 凭提名 id 提交 SKILL.md 全文，过门禁后建候选（人审 promote 才进检索主面）。

> ⚠️ 技能**不预载**，按需「先 `skill_search` 检索 → 再 `skill_get` 拉全文」注入——这是 SGME 1.1.0 的既定范式（B114 技能去 wiki 化后，技能正文已不在 wiki 里，wiki 通道搜不到技能手册）。

**主动关怀（3）**
- `signal_pull(signal_type, limit)` — 会话开始拉未消费关怀信号；
- `signal_claim(event_id)` — 原子认领信号（谁消费谁标记）；
- `signal_ack(event_id, status, result)` — 写消费回执。

**三池登记与项目卡（5，Agent 主动维护）**
- `idea_add(content, priority, source_ref)` — 创意池（仅用户主动提出才记）；
- `demand_create(title, content, priority, project_id)` — 待办池（跨项目统一，会话中遇到要办的事主动登记）；
- `project_register(project_id, path, name, git_repo, milestone)` — 项目池（用户立项时登记）；
- `project_card_get(project_id)` — 读项目卡（一项目一卡 + 6 槽位）；
- `project_card_update(project_id, slot_key, value, reason)` — 人工改项目卡一个槽位（整槽覆盖，需 Admin Key）。

**角色与记忆纠错（11）**
- `inject(profile)` — 按 I1/I2/I3 分层拉画像（`i1` / `i2` / `i3` 及组合，缺省 `i1i2i3`）；
- `role_list()` / `role_assemble(role_id, inject_mode)` / `role_active_get()` / `role_active_set(role_id)` — 角色模板（换皮不换芯）；
- `persona_fill(role_id, question)` — 人设懒补全（D-76 / T-306）：追问没写过的人生细节，命中直接用 / 生成类型级背景写回角色卡；
- `guard_reply(role_id, reply, session_id?)` — 越界三级后果（D-77 / T-307）：回复发送前自检，命中禁用项则记录角色卡并改写一次；
- `memory_get(memory_id)` / `memory_reject(memory_id, reason)` / `memory_unreject(memory_id)` — 记忆详情、纠错与撤销纠错；
- `memory_delete(memory_id, reason)` — 逻辑删除记忆（仅 logical：退出主注入、可经 `memory_unreject` 恢复；彻底 purge 只走 WebUI 管理员两道门）。

**聚合答案（1，v0.5.0 对齐 T-149）**
- `answer(query, question_type, limit)` — 聚合型问题直接拿答案（跨会话计数/列举/时序推理）；比 `memory_search` 多一步 LLM 答案合成，适合「我一共提过几次 X」「Y 是什么时候改的」。

**运维观测与配置（7，v0.5.0）**
- `health()` — 连接自检：版本 / LLM / 提炼水位与停摆 / 向量水位；
- `stats()` — 记忆与原始层计数、维度分布、提炼水位、已注册 agent；
- `config_get(section)` / `config_update(section, values)` — 读/写服务端运行时配置（热生效）；
- `refine_status(limit, status)` / `refine_trigger(file_id, limit)` / `refine_batch(file_id, limit)` — 提炼监控与触发（前者只读；后两者**消耗 LLM 额度**）。

**信号清理与自进化（2，v0.5.0）**
- `signal_clear(signal_type, subscriber_id)` — 批量清空未消费信号（幂等）；
- `wiki_evolve_trigger(session_key, min_rounds)` — 手动补触发自进化（每轮已自动触发）。

**技能物化与写侧（4，v0.5.0 对齐 ST-36 M3）**
- `skill_materialize(name, dest_dir)` — L3 字节保真落盘 `<dest_dir>/<name>/`，返回路径 + sha256（要按真文件路径执行脚本时用）；**落盘在 agent 本地**（D-59：走包通道 + 两级缓存，目录版本短路 + 服务端 `package_sha256` 指纹比对——清单记作 `remote_sha`，与包内 MANIFEST 聚合哈希 `content_hash` 口径不同、不可互比；命中零下载；旧版服务端自动回退服务端物化）。也可直接用包通道 `GET /v1/skills/{name}/package`（或 `skill_fetch.py --name <name> --dest <工作区>` 一键下载校验解包）；
- `skill_put(name, content, skip_limits)` — 写入/覆盖技能（过 lint 门禁 + 三层查重后落盘并提交技能源仓）；
- `skill_delete(name, hard, force)` — 删除技能（默认软删；有入向引用需 force）；
- `skill_rename(name, new_name)` — 墓碑制改名。

**技能缓存与附件（5，2.0 D-59 / T-404）**
- `skill_catalog_version()` — 目录版本（两级缓存第 1 级，<100 字节；相同即零请求复用本地目录）；
- `skill_manifest(name)` — 单技能清单（`package_sha256` + `files[]` 附件清单 path/sha256/size）；
- `skill_file_get(name, relpath)` — 附件原文（文本回原文；二进制/超 64 KiB 只回摘要并指路 HTTP 原字节通道）；
- `skill_file_put(name, relpath, content)` — 写附件（`references/` `scripts/` `assets/` 白名单，需 Admin Key）；
- `skill_lint(name, content)` — 格式预检（只校验不入库，需 Admin Key；返回 ok/errors/warnings/violations）。

**凭据读侧（2，T-277 对齐 EP-11）**
- `credential_list()` — 凭据键名 + 元数据（**不含值**；需服务端 `credentials.enabled` 已启用）；
- `credential_get(name)` — 取凭据单值（服务端记 read 审计）。⚠️ **值不得进入对话正文**——标准姿势是客户端注入（`sgme-cred run`，值不落盘不进对话）；本工具仅限「必须显式查看」场景，取用后勿复述值。

**待审队列（4，D-30 对齐 MCP review_*）**
- `review_list(limit, offset, dimension)` — 列出待审记忆（needs_review=1，未进主注入块，等待人工放行或拒绝）；
- `review_approve(memory_id, note)` — 放行（恢复进主注入；幂等，已放行为 no-op）；
- `review_reject(memory_id, reason)` — 拒绝（软删 status=rejected，可恢复；reason 必填，幂等不覆盖首次理由）；
- `review_auto_resolve(days, action?)` — 超期待审处置（D21-22）：`low_weight`=转 inferred 低权注入（绝不写 confirmed）/ `discard`=软删可恢复；`action` 缺省读服务端配置（出厂 `low_weight`）。notes 追加「未经人工确认」标记可复查。

**近似重复隔离区（3，v0.6.8 对齐 B313 灰区人工批复通道）**
- `near_dup_list(status, limit, offset)` — 列隔离区（灰区）待人工裁决的新记忆：提炼时判定「像重复但拿不准」的不进记忆池，每条带 `matched_content`（被撞上的既有记忆原文）供左右对照；
- `near_dup_discard(qid, reason)` — 丢弃（确认是重复，不写进记忆池；`reason` 落 `discard_reason`，调阈值时靠它回算）；
- `near_dup_restore(qid, reason)` — 放行（判定是独立事实，补录进记忆池并即时回填向量；已补录的行不重复补录）。

**core 记忆卡（3，v0.6.8 对齐 D-79）**
- `card_list()` — 六张卡（identity/family/routine/preferences/principles/goals）内容 + 槽位定义 + 字数上限——即每次注入必带的那批「关于用户本人」的稳定事实；
- `card_update(card_id, slot_key, value, reason)` — 覆盖式写一个槽位（旧值进历史；多值槽传 JSON 数组，空值清除）；**只装「人」不装「事」**，项目进度与技术细节走记忆池，写卡需用户明确授权；
- `card_history(card_id, limit)` — 卡片修改历史（谁在何时改了什么、为什么）。

> ⚠️ 写侧工具（`config_update` / `skill_put` / `skill_delete` / `skill_rename` / `refine_*` / `signal_clear`）需 **Admin Key**，且会真实改变服务端状态或消耗额度——工具描述内已加护栏，仅在用户明确要求时调用。

自进化（W4）：每个 turn 结束自动触发 SGME 经验回写（`/v1/wiki/evolve/trigger`，evolveEnabled 默认 true）——会话中的踩坑/新流程由 LLM 提炼后追加到知识库手册「踩坑记录」，多 agent 共享。

## 接入纪律

DSH 接入 SGME 后应遵守五条铁律（详见 [SGME 接入文档](https://github.com/freehul/sgme/blob/main/AI-INSTALL/agent-onboarding.md)）：

1. 每轮对话结束 `append` 当前轮次；
2. 会话结束 `refine_trigger(async_mode=true)`；
3. 对话开始 `inject` / `search` 取画像与记忆；
4. 主动关怀靠消费信号：`signal_pull` → `signal_claim` → 关怀 → `signal_ack`；
5. 角色模板：`role_list` / `role_assemble` 换皮不换芯。

**通信渠道兜底**：当前会话是兜底通信渠道，任何主动消息都必须在当前会话也发一条，直到用户取消。

## 协议

- HTTP API（:9910）+ MCP（:9913），鉴权 `X-API-Key`；
- 事件对接：SSE 长连 `GET /v1/events/stream` / 游标拉取 `GET /v1/events/pull`（常驻 agent 首选 SSE）。

## 开发

```bash
pnpm install
pnpm run verify   # typecheck + test + build
```

## 许可证

[MIT](LICENSE) © 2026 freehul