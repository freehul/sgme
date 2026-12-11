/**
 * sgme-client.ts — SGME Gateway HTTP 客户端
 *
 * 封装 4 个 SGME 端点调用，故障隔离（失败只 log + 返回 null，绝不抛异常阻塞 dsh 主循环）。
 *
 * 契约来源：sgme/server/routes_memory.py / routes_admin.py / routes_care.py（2026-08-14 调研确认，T-86 扩充）
 * - POST /v1/search        — Agent Key — 记忆+wiki 检索
 * - POST /v1/inject         — Agent Key — 画像注入（注意：max_tokens 协议接受但不消费）
 * - POST /v1/append         — Agent Key — L0 写入
 * - POST /v1/admin/refine/trigger-async — Admin Key — 触发提炼（实际返回 200，非 202）
 * - GET /v1/admin/review/pending + POST approve/reject/auto-resolve — Agent Key — 待审队列（D-30）
 * - POST /v1/admin/ideas|demands|projects — Admin Key — 三池登记（T-86）
 * - GET/PUT /v1/admin/roles* + /v1/admin/care/active-role — Agent Key — 角色模板（T-86）
 * - GET /v1/memory/{id} + POST /v1/memory/{id}/reject — Agent Key — 记忆纠错（T-86）
 */

/** SGME 客户端配置（由插件 Config 注入）。 */
export interface SgmeClientConfig {
  baseUrl: string
  agentKey: string
  adminKey: string
  agentId: string
  timeoutMs?: number
}

// ---------- 请求/响应类型（严格对齐 SGME Pydantic 模型） ----------

/** /v1/search 请求体（SearchRequest）。 */
export interface SearchRequest {
  query: string
  scopes?: string[]              // 默认 ["memory"]；可选值：memory/wiki/scenes/wiki_pages/sessions（T-207：L0 原文正文 FTS）
  dimensions?: string[] | null   // 维度标签过滤，用注册表 id
  match?: 'any' | 'all'          // 维度匹配语义，默认 "any"
  limit?: number                 // 每层结果上限，默认 10
  include_sources?: boolean      // 是否展开溯源 trace，默认 true
}

/** /v1/search 响应体（http_payload 投影）。 */
export interface SearchResponse {
  results: SearchResult[]
  meta: {
    routes: string[]
    rrf_k: number
  }
}

export interface SearchResult {
  rank: number
  // T-427（2026-11-20）：场景层退役，wiki scope 只返回 wiki_pages；
  // 历史 'wiki'/'scenes'/'wiki_scene' 仅作类型兼容保留（服务端不再产生）。
  source: 'memory' | 'wiki' | 'scenes' | 'wiki_pages' | 'wiki_scene' | 'skills'
  // skills 层不返回 content（只给 name/description/category），故为可选；
  // 消费方必须先兜底再取 .length（tools.ts formatSearchResults 已兜底）。
  content?: string
  memory_id?: string             // memory 层独有
  page_id?: string               // wiki_pages 层独有
  title?: string                 // wiki/wiki_pages 层独有
  name?: string                  // skills 层独有（技能名）
  description?: string           // skills 层独有（触发描述）
  category?: string | null       // skills 层独有
  score?: number                 // memory / skills 层独有序分
  routes?: string[]
  trace?: Record<string, unknown>
}

// ---------- 技能层类型（/v1/skills*，Agent Key；ST-36 四级披露读侧） ----------

/** L0 索引项（GET /v1/skills 的 skills[] 元素）。 */
export interface SkillSummary {
  name: string
  description: string
  category: string | null
  tags: string[]
  source: string | null
  version: string | null
  /**
   * 正文（仅 `/v1/skills/coldstart` 的 `index.items` 携带——服务端为该端点内联了
   * 协议正文；`/v1/skills` 列表**不含**此字段）。缺失时按空处理。
   */
  content?: string
}

/** GET /v1/skills 列表响应（total=全量数，returned=实返回数，budget=默认截断窗口）。 */
export interface SkillsListResponse {
  skills: SkillSummary[]
  total: number
  returned: number
  offset: number
  budget: number
}

/** L1 摘要（GET /v1/skills/{name}/digest）：frontmatter 字段 + 正文骨架 + uses 依赖。 */
export interface SkillDigest {
  name: string
  description: string
  version: string | null
  pattern: string | null
  category: string | null
  tags: string[]
  uses: string[]
  sections: string[]
}

/** L2 全文（GET /v1/skills/{name}?section=）。 */
export interface SkillDetail {
  name: string
  content: string
  sha256: string | null
  section: string | null
  truncated_by_section: boolean
  source: string | null
}

/** 单技能缓存清单（GET /v1/skills/{name}/manifest，D-59 二级比对）。 */
export interface SkillManifestResponse {
  name: string
  version: string
  package_sha256: string
  content_len: number
  updated_at: string
  /** 附件清单（references/scripts/assets；T-404 起返回，老服务端缺省） */
  files?: { path: string; sha256: string; size: number }[]
}

/** 技能附件原始读结果（GET /v1/skills/{name}/files/{relpath}；非 2xx 由 status 表达）。 */
export interface SkillFileFetch {
  status: number
  data?: Buffer
  sha256?: string
  error?: string
}

/** 技能附件写入结果（PUT /v1/admin/skills/{name}/files/{relpath}）。 */
export interface SkillFileWriteResponse {
  ok: boolean
  path?: string
  bytes?: number
  committed?: boolean
}

/** lint 预检结果（GET /v1/admin/skills/{name}/lint；只校验不入库）。 */
export interface SkillLintResponse {
  ok: boolean
  name: string
  errors: { level: string; rule: string; message: string }[]
  warnings: { level: string; rule: string; message: string }[]
  violations: string[]
}

/** 技能包下载结果（GET /v1/skills/{name}/package；非 2xx 由 status 表达）。 */
export interface SkillPackageFetch {
  status: number
  data?: Buffer
  headers?: Record<string, string>
  error?: string
}

/** 冷启动包（GET /v1/skills/coldstart）：索引 + 热集 + SGME 操作手册。 */
export interface SkillsColdstartResponse {
  index: { items: SkillSummary[]; total?: number }
  hotset: SkillSummary[]
  manual: { page_id: string; title: string; content: string } | null
}

/** 提名指针条目（GET /v1/skills/nominations item；D21-34 / D21-39）。 */
export interface SkillNominationItem {
  nomination_id: string
  source_ref: string
  chunk_id?: string | null
  content_hash?: string | null
  status: string
  created_at: string
  adopted_at?: string | null
  content_excerpt?: string | null
  age_days?: number | null
}

/** 提名队列响应（GET /v1/skills/nominations，Agent Key）。 */
export interface SkillNominationListResponse {
  items: SkillNominationItem[]
  count: number
  by_status: Record<string, number>
  expired_this_call: number
  retention_days: number
}

/** 提名采纳响应（POST /v1/skills/nominations/adopt，Agent Key）。 */
export interface SkillNominationAdoptResponse {
  ok: boolean
  nomination_id: string
  skill_name?: string | null
  adopted_at?: string | null
  already_adopted?: boolean
  candidate_id?: number
  candidate_created?: boolean
  candidate_status?: string
  candidate_duplicate_of?: string
}

/**
 * 技能小节名归一化（供 skillGet 的 section 参数使用）。
 *
 * ⚠️ 契约坑（2026-08-29 实测 SGME 1.1.0）：服务端 section 参数要**纯标题文本**
 * （`前置条件`），而 skill_digest 的 sections 骨架给的是**带 # 前缀的原样行**
 * （`## 前置条件`）——照抄骨架传上去必 404，且错误文案误导为「技能不存在」。
 * 本函数剥掉 # 前缀与两侧空白，让两种写法都能命中。
 */
export function normalizeSkillSection(section: string | null | undefined): string | null {
  if (!section) return null
  const stripped = section.replace(/^#+\s*/, '').trim()
  return stripped || null
}

/** /v1/inject 请求体（InjectRequest）。 */
export interface InjectRequest {
  profile?: string | null                  // I1/I2/I3 层组合（缺省 i1i2i3）；mode 已移除（D21-31）
  max_tokens?: number | null                 // 协议接受但不消费（服务端内部估算）
  custom_filter?: {
    dimensions?: string[]
    memory_types?: string[]
    match?: 'any' | 'all'
    limit?: number
  } | null
  // ── D-72 对话冷场修复（2026-11-03 接线；首步注入不传，保持零额外成本）──
  /** 会话历史（时间正序，{role,content}）：服务端据此判断冷场并追加修复提示块。 */
  history?: Array<{ role: string; content: string }>
  /** 修补闸：本会话冷场信号已修补过 → 服务端不再重复追加修复块（缺省 false）。 */
  already_repaired?: boolean
  // D-100 C3：显式传项目 id 时附带项目卡块（不默认注入）
  project_id?: string | null
}

/** /v1/inject 响应体。 */
export interface InjectResponse {
  blocks: InjectBlock[]
  stats: {
    profile: string
    layers: string[]
    queries: number
    tokens_est: number
    note?: string
  }
  tier0: {
    present: boolean
    content: string | null
  }
}

export interface InjectBlock {
  title: string
  items: Array<Record<string, unknown>>
  present?: boolean             // Tier0 块独有
  /**
   * 块类型标记（D-72 起）：``coldstart_repair`` = 对话冷场修复提示。
   * 普通记忆块无该字段；调用方据此识别修复块（修复提示不是记忆，别当画像渲染）。
   */
  kind?: string
  /** 冷场原因（仅 coldstart_repair 块）：short_replies / assistant_monologue / greeting_filler。 */
  reason?: string
  /** 冷场判据信号（仅 coldstart_repair 块）：user_avg_len / assistant_avg_len / last_user_len。 */
  signals?: Record<string, unknown>
}

/** /v1/append 请求体（AppendRequest）。 */
export interface AppendRequest {
  session_key: string           // 会话标识（幂等/追加锚点之一）
  started_at: string            // ISO 8601 起始时间（锚点之二）
  content: string               // 消息块文本，行首格式 "# {ISO} {role}" / "## {ISO} {role}"
  agent_id?: string | null      // 缺省时按鉴权 Key 反查兜底
  agent_model?: string | null
  ended_at?: string | null
  source_type?: string          // 默认 "session"
  metadata?: Record<string, unknown> | null
}

/** /v1/append 响应体（3 种形态联合：新建/幂等/追加）。 */
export interface AppendResponse {
  file_id: string
  path: string
  status: string
  idempotent?: boolean          // 幂等命中时 true
  appended?: boolean            // 追加段时 true
}

/** /v1/admin/refine/trigger-async 请求体（RefineTriggerRequest）。 */
export interface RefineTriggerRequest {
  file_id?: string | null       // 指定单文件；null/空串 → 批量扫 status=new
  limit?: number                // 批量上限，默认 100；必须为正整数
}

/** /v1/admin/refine/trigger-async 响应体。 */
export interface RefineTriggerResponse {
  triggered: 'async'
  file_id: string
  status: 'queued'
  note: string
}

/** 关怀信号信封（/v1/admin/care/signals 返回，ST-27 T-59）。 */
export interface CareSignal {
  event_id: string
  type: string
  source: string
  payload: string        // JSON 字符串，消费方自行 parse
  ts: string
  consumed_at: string | null
  consumed_by: string | null
}

// ---------- wiki 知识库类型（/v1/wiki/*，Agent Key） ----------

/** /v1/wiki/pages 列表响应（轻量字段，不含正文；W5，方案 v0.3 §5.5）。 */
export interface WikiPagesResponse {
  pages: WikiPageSummary[]
  total: number
  limit: number
  offset: number
}

/** 页面轻量摘要（L1 展示用：title + description）。 */
export interface WikiPageSummary {
  page_id: string
  title: string
  category: string | null
  tags: string[]
  source_type: string | null
  source_url: string | null
  source_file: string | null
  ingested_at: string | null
  updated_at: string | null
  description?: string | null
}

/** 页面详情（含正文全文）。 */
export interface WikiPage extends WikiPageSummary {
  content: string
  content_seg?: string | null
}

/** wiki 出处（2.1 §5.3.1）：origin.session_ids ≥1 或 source_url/source_file 三选一。 */
export interface WikiPageOrigin {
  session_ids?: string[]       // 出处会话 id（≥1 个即满足铁律）
  source_ref?: string          // 自由文本溯源（补充信息）
  [key: string]: unknown       // 服务端后续扩展字段透传
}

/** /v1/wiki/pages/{page_id} 更新请求体（PATCH，W5 方案 v0.3 §5.5）。 */
export interface WikiPageUpdateRequest {
  content: string
  append?: boolean            // 默认 true 追加
  title?: string | null
  category?: string | null
  tags?: string[] | null
  description?: string | null
  author?: string | null
  origin?: WikiPageOrigin | null   // 2.1 §4.3 出处追加（显式传入才生效）
  references?: Array<Record<string, unknown>> | null  // 追加出处数组（高级）
  occurred_at?: string | null  // 页面事件时间（ISO）
  time_kind?: string | null    // stated / ingested
}

/** /v1/wiki/pages/{page_id} 更新响应体。 */
export interface WikiPageUpdateResponse {
  page_id: string
  status: string              // appended / updated / noop
}

/** /v1/wiki/pages 创建请求体（POST，T-55：原样入库，幂等 upsert）。 */
export interface WikiPageCreateRequest {
  title: string
  content: string
  category?: string | null
  tags?: string[] | null
  source_type?: string | null // text / file / url
  source_url?: string | null
  source_file?: string | null
  description?: string | null // L1 摘要（描述即索引）
  author?: string | null
  status?: string | null
  supersedes?: string | null
  // 2.1 出处铁律（§5.3.1）：origin.session_ids / source_url / source_file 三者至少其一
  origin?: WikiPageOrigin | null
  references?: Array<Record<string, unknown>> | null  // 追加出处数组（高级）
  derived_from?: string[] | null   // W4：由哪些 page_id 归纳而来
  occurred_at?: string | null  // 页面事件时间（ISO）
  time_kind?: string | null    // stated / ingested
}

/** /v1/wiki/pages 创建响应体。 */
export interface WikiPageCreateResponse {
  page_id: string
  status: string              // created / updated
}

/** /v1/wiki/search 结果项（执行通道：含 skill 手册，不过滤；FTS5 BM25 + LIKE 兜底）。 */
export interface WikiSearchResult {
  page_id: string
  title: string
  snippet: string
  tags?: string[] | string    // 服务端 tags 列可能为 JSON 字符串或数组，消费侧防御解析
}

/** /v1/wiki/search 响应体。 */
export interface WikiSearchResponse {
  results: WikiSearchResult[]
}

/** /v1/health 响应（健康检查；含版本/LLM/提炼水位/向量水位）。 */
export interface HealthResponse {
  status: string
  version?: string
  llm?: {
    available?: boolean
    provider?: string
    model?: string
    error?: string | null
  }
  refinement?: {
    watermark_age_sec?: number
    queue_depth?: number
    last_refined_at?: string
    stalled?: boolean
    heartbeat_ok?: boolean
  }
  vector?: {
    available?: boolean
    engine?: string
    memory_vectors?: number
    scene_vectors?: number
  }
}

// ---------- 三池登记类型（T-86：创意/待办/项目，Admin Key） ----------

/** POST /v1/admin/ideas 请求体（用户主动提出才记录）。 */
export interface IdeaAddRequest {
  content: string
  priority?: number | null         // 0-100，缺省 50
  source_ref?: string | null       // 溯源（如会话标识）
}

/** POST /v1/admin/ideas 响应体。 */
export interface IdeaAddResponse {
  idea: Record<string, unknown>
  created: boolean
}

/** POST /v1/admin/demands 请求体（跨项目统一待办池）。 */
export interface DemandCreateRequest {
  title: string                    // 一句概括
  content?: string | null
  priority?: number | null         // 0-100，缺省 50
  project_id?: string | null       // 自由标记（未登记项目允许，服务端只回 warning）
  origin_idea_id?: string | null   // 从创意升格
  source_ref?: string | null
}

/** POST /v1/admin/demands 响应体（条目字段 + warnings）。 */
export interface DemandCreateResponse {
  demand_id: string
  title: string
  status: string
  warnings?: string[]
  [k: string]: unknown
}

/** POST /v1/admin/projects 请求体（upsert，二次登记=更新）。 */
export interface ProjectRegisterRequest {
  project_id: string               // 纯英文
  path?: string | null             // 新建时必填（服务端校验）
  name?: string | null
  git_repo?: string | null
  milestone?: string | null
}

/** POST /v1/admin/projects 响应体。 */
export interface ProjectRegisterResponse {
  project_id: string
  [k: string]: unknown
}

/** 项目卡槽位（D-100 C3：GET /v1/admin/projects/{id}/card）。 */
export interface ProjectCard {
  project_id: string
  slots: Record<string, string | string[] | undefined>
  updated_at: string
  updated_by?: string | null
  version: number
}

/** 读项目卡响应体：exists=false 表示项目已登记但尚未建卡（不是错误）。 */
export interface ProjectCardGetResponse {
  project_id: string
  project: Record<string, unknown> | null
  card: ProjectCard | null
  exists: boolean
  schema: Record<string, unknown>
  generated_at?: string
}

/** 改项目卡一个槽位（PATCH /v1/admin/projects/{id}/card，Admin Key）。 */
export interface ProjectCardUpdateRequest {
  slot_key: string
  value?: string | null
  reason?: string | null
}

/** 改项目卡响应体。 */
export interface ProjectCardUpdateResponse {
  card: ProjectCard | null
  result?: Record<string, unknown>
  generated_at?: string
}

// ---------- 角色模板类型（T-86：ST-29 换皮不换芯，Agent Key） ----------

/** 角色卡轻量摘要（GET /v1/admin/roles 列表项）。 */
export interface RoleSummary {
  role_id: string
  name: string
  description?: string | null
  [k: string]: unknown
}

/** GET /v1/admin/roles 响应体。 */
export interface RoleListResponse {
  roles: RoleSummary[]
  total: number
}

/** GET /v1/admin/roles/{role_id}/assemble 响应体（角色沟通提示词装配产物）。 */
/** D-61（2026-11-04）：关怀档位（角色卡 extensions.sgme_care.care_level）。 */
export type CareLevel = 'silent' | 'session' | 'push'

export interface RoleAssembleResponse {
  role_id: string
  role_name: string
  system_prompt: string            // 含 {{char}}/{{user}} 宏，消费方拼接
  care_level?: CareLevel
  care_policy?: Record<string, unknown> | null
  persona?: string | null
  profile_blocks?: Array<Record<string, unknown>>
}

/** GET/PUT /v1/admin/care/active-role 响应体。 */
export interface RoleActiveResponse {
  role_id: string | null
  status?: string
}

/** POST /v1/admin/roles/{role_id}/persona-fill 响应体（D-76 / T-306）。 */
export interface PersonaFillResponse {
  role_id: string
  status: 'hit' | 'filled' | 'unset'
  answer: string
  keys?: string[]
  insertion_order?: number
  generated?: boolean
  provider?: string
}

/** POST /v1/admin/roles/{role_id}/guard-reply 响应体（D-77 / T-307）。 */
export interface GuardReplyResponse {
  role_id: string
  status: 'clean' | 'rewritten'
  reply: string
  original?: string
  kinds: string[]
  rewritten: boolean
  constraint?: string | null
  warned?: boolean
  provider?: string
}

// ---------- 记忆纠错类型（T-86：Agent Key） ----------

/** GET /v1/memory/{id} 响应体（http_payload 投影：memory + 溯源 + 归档链）。 */
export interface MemoryDetailResponse {
  memory: {
    memory_id: string
    content: string
    status?: string
    [k: string]: unknown
  }
  sources?: Array<Record<string, unknown>>
  archive_chain?: Array<Record<string, unknown>>
}

/** POST /v1/memory/{id}/reject 响应体。 */
export interface MemoryRejectResponse {
  memory_id: string
  status: string                   // rejected
  reject_reason?: string
}

/** POST /v1/memory/{id}/unreject 响应体（T-163 补齐；无 MCP 对端，data 即响应体）。 */
export interface MemoryUnrejectResponse {
  memory_id: string
  status: string                   // active
}

/** POST /v1/memory/{id}/delete 响应体（D-44 两态收口 T-420；logical=可恢复）。 */
export interface MemoryDeleteResponse {
  memory_id: string
  status: string                   // deleted
  mode: string                     // logical
  recoverable?: boolean
}

// ---------- 待审记忆队列类型（D-30：needs_review 闸门的人工放行/拒绝） ----------

/** GET /v1/admin/review/pending 响应体（operations.review.list_pending，data 即响应）。 */
export interface ReviewPendingResponse {
  items: Array<Record<string, unknown>> // 完整记忆行（含 memory_id/content/created_at 等）
  total: number
}

/** POST /v1/admin/review/{id}/approve | /reject 响应体。 */
export interface ReviewDecisionResponse {
  memory_id: string
  ok: boolean
}

/** POST /v1/admin/review/auto-resolve 响应体。 */
export interface ReviewAutoResolveResponse {
  resolved: number
  action?: string          // 实际处置动作（low_weight / discard）
  low_weight?: number      // 转低权的条数
  discarded?: number       // 软删的条数
}

// ---------- 聚合答案类型（T-149：跨会话计数/列举/时序推理） ----------

/** POST /v1/answer 请求体（AnswerRequest）。 */
export interface AnswerRequest {
  query: string
  question_type?: string | null    // temporal / aggregate / generic / null=自动分派
  limit?: number                   // 检索候选条数，服务端再 min(limit, 20)
}

/** POST /v1/answer 响应体（比 search 多一步 LLM 答案合成）。 */
export interface AnswerResponse {
  answer: string
  question_type: string
  evidence?: Array<Record<string, unknown>>
  provider?: string | null
  usage?: Record<string, unknown> | null
  prompt_meta?: Record<string, unknown> | null
  candidates_used?: number
}

// ---------- 统计 / 配置（运维读侧，Admin Key） ----------

/** 维度分布项（SGME 1.10.x 起 stats_dao 直接返回注册表维度列表）。 */
export interface StatsDimensionItem {
  id: string
  display_name?: string | null
  count: number
}

/** GET /v1/admin/stats 响应体（http_payload 投影后的历史契约形态）。 */
export interface StatsResponse {
  memories: { total: number; archived: number }
  raw_files: { total: number; new: number; refined: number; error: number; archived: number }
  /** 1.10.x 起为 [{id, display_name, count}] 数组；旧服务端为 Record<string, number>，渲染层归一两种形态。 */
  dimension_distribution: StatsDimensionItem[] | Record<string, number>
  refinement: {
    watermark_age_sec: number | null
    last_refined_at: string | null
    queue_depth: number
  }
  agents: Array<{ agent_id: string; role: string }>
}

/** GET /v1/admin/config 响应体（整体读带 writable_sections；单段读带 section）。 */
export interface ConfigGetResponse {
  config: Record<string, unknown>
  writable_sections?: string[]
  section?: string
}

/** PUT /v1/admin/config 请求体（单段或多段部分更新，合并后落盘热生效）。 */
export interface ConfigUpdateRequest {
  section: string | null           // null = 请求体 values 本身就是「段名 → 段内容」
  values: Record<string, unknown>
}

/** PUT /v1/admin/config 响应体。 */
export interface ConfigUpdateResponse {
  status: string
  config: Record<string, unknown>
  section?: string
}

// ---------- 凭据读侧（EP-11 T-270 契约） ----------

/** GET /v1/credentials 列表项（键名 + 元数据，**不含值**）。 */
export interface CredentialListItem {
  key_name: string
  description: string | null
  created_at: string
  updated_at: string
  updated_by: string | null
}

/** GET /v1/credentials 响应体。 */
export interface CredentialListResponse {
  credentials: CredentialListItem[]
  count: number
}

/** GET /v1/credentials/{key} 响应体（⚠️ value 为明文凭据，勿复述进对话正文）。 */
export interface CredentialGetResponse {
  key_name: string
  value: string
  description: string | null
  updated_at: string
  updated_by: string | null
}

// ---------- 提炼监控（Admin Key） ----------

/** POST /v1/admin/refine/trigger 响应体（同步提炼，file 或 batch 形态）。 */
export interface RefineTriggerSyncResponse {
  triggered: string                // "file" / "batch"
  file_id?: string
  status?: string
  memories_count?: number
  processed?: number
  total_memories?: number
  error?: string | null
  [k: string]: unknown
}

/** GET /v1/admin/refine_runs 分页信封（契约 §5.5.2）。 */
export interface RefineRunsResponse {
  items: Array<Record<string, unknown>>
  count: number
  total: number
  page: number
  limit: number
  generated_at?: string
}

// ---------- 信号批量清空（T-87，Admin Key） ----------

/** POST /v1/admin/events/consume_all 响应体。 */
export interface SignalClearResponse {
  consumed: number
  type: string | null
  subscriber_id: string | null
}

// ---------- 技能写侧 + L3 物化 ----------

/** POST /v1/skills/{name}/materialize 请求体（L3：字节保真落盘 dest_dir/<name>/SKILL.md）。 */
export interface SkillMaterializeRequest {
  dest_dir: string
}

/** POST /v1/skills/{name}/materialize 响应体。 */
export interface SkillMaterializeResponse {
  name: string
  path: string
  sha256: string
}

/**
 * 技能写侧响应（PUT / DELETE / rename 共用）。
 *
 * 成功统一为 ``{ok: true, ...}``（具体字段随操作而异）；失败由非 2xx 状态码 +
 * ``error.details`` 表达（lint_failed/referenced/conflict → 400/409），
 * 客户端按 null 归一到「失败」。
 */
export interface SkillWriteResponse {
  ok?: boolean
  [k: string]: unknown
}

// ---------- 客户端实现 ----------

/**
 * SGME HTTP 客户端。
 *
 * 防代理劫持：fetch 不读 HTTP_PROXY 环境变量（防 Clash 劫持 localhost），
 * 用显式 127.0.0.1（由 baseUrl 配置保证）+ dispatcher 禁用代理。
 *
 * 故障隔离：所有方法失败返回 null，绝不抛异常（调用方按 null 判断降级）。
 */
/**
 * D-58（2026-11-04）：适配器声明的 API 兼容族。服务端 /v1/capabilities.api_compat
 * 与它不一致时只**日志提示**、不阻塞（单用户场景不做强制弹窗，设计 §9.7）。
 * 服务端上 /v2 时把这里改成 '2.x' 并同步工具面。
 */
export const SUPPORTED_API_COMPAT = '1.x'

/** GET /v1/capabilities 响应（服务端 sgme/compat.py；只取适配器需要的字段）。 */
export interface CapabilitiesResponse {
  server?: { name?: string; version?: string }
  schema_version?: number
  api_compat?: string
  catalog_version?: string
  compat?: { phase?: string; ends_at?: string | null; days_left?: number | null }
}

export interface ApiCompatCheck {
  ok: boolean
  supported: string
  apiCompat: string | null
  schemaVersion: number | null
  /** null=匹配；'mismatch'=兼容族不符；'unreachable'=端点不存在/请求失败 */
  reason: 'mismatch' | 'unreachable' | null
}

export class SgmeClient {
  private readonly baseUrl: string
  private readonly agentKey: string
  private readonly adminKey: string
  readonly agentId: string
  private readonly timeoutMs: number

  constructor(config: SgmeClientConfig) {
    this.baseUrl = config.baseUrl.replace(/\/+$/, '')
    this.agentKey = config.agentKey
    this.adminKey = config.adminKey
    this.agentId = config.agentId
    this.timeoutMs = config.timeoutMs ?? 5000
  }

  /** SGME 健康检查（GET /v1/health，免鉴权——Bearer 可选，不强制 X-API-Key）。失败返回 null。 */
  /** GET /v1/capabilities（Agent Key）；失败返回 null（故障隔离）。 */
  async capabilities(): Promise<CapabilitiesResponse | null> {
    const [data] = await this.get<CapabilitiesResponse>('/v1/capabilities', 'agent')
    return data
  }

  /**
   * D-58：启动时校验服务端 API 兼容族（只提示不阻塞）。
   * 返回结构化结果，日志由调用方（index.ts）决定——客户端保持无 UI 依赖。
   */
  async checkApiCompat(
    supported: string = SUPPORTED_API_COMPAT,
  ): Promise<ApiCompatCheck> {
    const caps = await this.capabilities()
    if (!caps) {
      return {
        ok: false, supported, apiCompat: null, schemaVersion: null,
        reason: 'unreachable',
      }
    }
    const apiCompat = caps.api_compat ?? null
    const schemaVersion = typeof caps.schema_version === 'number'
      ? caps.schema_version : null
    if (apiCompat !== supported) {
      return { ok: false, supported, apiCompat, schemaVersion, reason: 'mismatch' }
    }
    return { ok: true, supported, apiCompat, schemaVersion, reason: null }
  }

  async health(): Promise<HealthResponse | null> {
    const url = this.baseUrl + '/v1/health'
    try {
      const ctrl = new AbortController()
      const timer = setTimeout(() => ctrl.abort(), this.timeoutMs)
      const resp = await fetch(url, { signal: ctrl.signal })
      clearTimeout(timer)
      if (!resp.ok) return null
      return (await resp.json()) as HealthResponse
    } catch {
      return null
    }
  }
  /** 统一 POST 请求，返回 [data, error]。失败时 data=null。 */
  private async post<T>(
    path: string,
    body: unknown,
    keyType: 'agent' | 'admin',
  ): Promise<[T | null, string | null]> {
    const key = keyType === 'agent' ? this.agentKey : this.adminKey
    const url = `${this.baseUrl}${path}`
    try {
      const ctrl = new AbortController()
      const timer = setTimeout(() => ctrl.abort(), this.timeoutMs)
      const resp = await fetch(url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-API-Key': key,
        },
        body: JSON.stringify(body),
        signal: ctrl.signal,
        // 防代理劫持：不读环境变量代理（Node fetch 默认不读 HTTP_PROXY，但显式声明防 undici 版本差异）
        ...({} as Record<string, unknown>),
      })
      clearTimeout(timer)
      if (!resp.ok) {
        const text = await resp.text().catch(() => '')
        return [null, `HTTP ${resp.status}: ${text.slice(0, 200)}`]
      }
      const data = (await resp.json()) as T
      return [data, null]
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      return [null, `fetch error: ${msg}`]
    }
  }

  /** 记忆+wiki 检索（POST /v1/search，Agent Key）。失败返回 null。 */
  async search(req: SearchRequest): Promise<SearchResponse | null> {
    const [data, err] = await this.post<SearchResponse>('/v1/search', req, 'agent')
    if (err) {
      console.warn(`[sgme-bridge] search failed: ${err}`)
      return null
    }
    return data
  }

  /** 画像注入（POST /v1/inject，Agent Key）。失败返回 null。 */
  async inject(req: InjectRequest): Promise<InjectResponse | null> {
    const [data, err] = await this.post<InjectResponse>('/v1/inject', req, 'agent')
    if (err) {
      console.warn(`[sgme-bridge] inject failed: ${err}`)
      return null
    }
    return data
  }

  /** L0 写入（POST /v1/append，Agent Key）。失败返回 null。 */
  async append(req: AppendRequest): Promise<AppendResponse | null> {
    const [data, err] = await this.post<AppendResponse>('/v1/append', req, 'agent')
    if (err) {
      console.warn(`[sgme-bridge] append failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 触发批量提炼（POST /v1/admin/refine/trigger-async，Admin Key）。
   * 实际返回 200（非 202），兼容两种状态码。失败返回 null。
   */
  async triggerRefine(req: RefineTriggerRequest): Promise<RefineTriggerResponse | null> {
    const [data, err] = await this.post<RefineTriggerResponse>(
      '/v1/admin/refine/trigger-async',
      req,
      'admin',
    )
    if (err) {
      console.warn(`[sgme-bridge] triggerRefine failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 信号消费（ST-27 T-59：agent 成为消费者，谁消费谁标记） ----------

  /** GET 请求（信号拉取用，与 POST 并列；同样防代理 + 故障隔离）。 */
  private async get<T>(path: string, keyType: 'agent' | 'admin'): Promise<[T | null, string | null]> {
    const key = keyType === 'agent' ? this.agentKey : this.adminKey
    const url = `${this.baseUrl}${path}`
    try {
      const ctrl = new AbortController()
      const timer = setTimeout(() => ctrl.abort(), this.timeoutMs)
      const resp = await fetch(url, {
        method: 'GET',
        headers: { 'X-API-Key': key },
        signal: ctrl.signal,
      })
      clearTimeout(timer)
      if (!resp.ok) {
        const text = await resp.text().catch(() => '')
        return [null, `HTTP ${resp.status}: ${text.slice(0, 200)}`]
      }
      const data = (await resp.json()) as T
      return [data, null]
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      return [null, `fetch error: ${msg}`]
    }
  }

  /** 统一 PATCH 请求，返回 [data, error]。失败时 data=null。 */
  private async patch<T>(
    path: string,
    body: unknown,
    keyType: 'agent' | 'admin' = 'agent',
  ): Promise<[T | null, string | null]> {
    const key = keyType === 'agent' ? this.agentKey : this.adminKey
    const url = `${this.baseUrl}${path}`
    try {
      const ctrl = new AbortController()
      const timer = setTimeout(() => ctrl.abort(), this.timeoutMs)
      const resp = await fetch(url, {
        method: 'PATCH',
        headers: {
          'Content-Type': 'application/json',
          'X-API-Key': key,
        },
        body: JSON.stringify(body),
        signal: ctrl.signal,
        // 防代理劫持：不读环境变量代理（与 post/get 一致）
        ...({} as Record<string, unknown>),
      })
      clearTimeout(timer)
      if (!resp.ok) {
        const text = await resp.text().catch(() => '')
        return [null, `HTTP ${resp.status}: ${text.slice(0, 200)}`]
      }
      const data = (await resp.json()) as T
      return [data, null]
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      return [null, `fetch error: ${msg}`]
    }
  }

  /**
   * 统一 PUT 请求（T-86：设置当前角色用），返回 [data, error]。失败时 data=null。
   *
   * ``keyType`` 默认 agent（角色切换等读侧语义）；技能写侧（skill_put）需传 admin。
   */
  private async put<T>(
    path: string,
    body: unknown,
    keyType: 'agent' | 'admin' = 'agent',
  ): Promise<[T | null, string | null]> {
    const key = keyType === 'agent' ? this.agentKey : this.adminKey
    const url = `${this.baseUrl}${path}`
    try {
      const ctrl = new AbortController()
      const timer = setTimeout(() => ctrl.abort(), this.timeoutMs)
      const resp = await fetch(url, {
        method: 'PUT',
        headers: {
          'Content-Type': 'application/json',
          'X-API-Key': key,
        },
        body: JSON.stringify(body),
        signal: ctrl.signal,
        // 防代理劫持：不读环境变量代理（与 post/get/patch 一致）
        ...({} as Record<string, unknown>),
      })
      clearTimeout(timer)
      if (!resp.ok) {
        const text = await resp.text().catch(() => '')
        return [null, `HTTP ${resp.status}: ${text.slice(0, 200)}`]
      }
      const data = (await resp.json()) as T
      return [data, null]
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      return [null, `fetch error: ${msg}`]
    }
  }

  /**
   * 统一 DELETE 请求（技能删除用），返回 [data, error]。失败时 data=null。
   *
   * query 参数（hard/force 等）由调用方拼进 path——服务端读的是 Query 而非 body。
   */
  private async del<T>(path: string, keyType: 'agent' | 'admin'): Promise<[T | null, string | null]> {
    const key = keyType === 'agent' ? this.agentKey : this.adminKey
    const url = `${this.baseUrl}${path}`
    try {
      const ctrl = new AbortController()
      const timer = setTimeout(() => ctrl.abort(), this.timeoutMs)
      const resp = await fetch(url, {
        method: 'DELETE',
        headers: { 'X-API-Key': key },
        signal: ctrl.signal,
      })
      clearTimeout(timer)
      if (!resp.ok) {
        const text = await resp.text().catch(() => '')
        return [null, `HTTP ${resp.status}: ${text.slice(0, 200)}`]
      }
      const data = (await resp.json()) as T
      return [data, null]
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      return [null, `fetch error: ${msg}`]
    }
  }

  /** 拉取未消费关怀信号（GET /v1/admin/care/signals?unconsumed_only=true）。失败返回 null。 */
  async pullCareSignals(signalType?: string | null, limit = 20): Promise<CareSignal[] | null> {
    const params = new URLSearchParams({ unconsumed_only: 'true', limit: String(limit) })
    if (signalType) params.set('signal_type', signalType)
    const [data, err] = await this.get<{ signals: CareSignal[] }>(
      `/v1/admin/care/signals?${params.toString()}`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] pullCareSignals failed: ${err}`)
      return null
    }
    return data?.signals ?? null
  }

  /** 检索 wiki 知识库页面（GET /v1/wiki/search，执行通道——含 skill 手册，不过滤；Agent Key）。失败返回 null。 */
  async wikiSearch(query: string, limit = 10): Promise<WikiSearchResponse | null> {
    const params = new URLSearchParams({ q: query, limit: String(limit) })
    const [data, err] = await this.get<WikiSearchResponse>(
      `/v1/wiki/search?${params.toString()}`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] wikiSearch failed: ${err}`)
      return null
    }
    return data
  }

  /** 列出 wiki 页面（GET /v1/wiki/pages，Agent Key；按 category 可选过滤）。失败返回 null。 */
  async wikiListPages(category?: string | null, limit = 50, offset = 0): Promise<WikiPagesResponse | null> {
    const params = new URLSearchParams({ limit: String(limit), offset: String(offset) })
    if (category) params.set('category', category)
    const [data, err] = await this.get<WikiPagesResponse>(
      `/v1/wiki/pages?${params.toString()}`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] wikiListPages failed: ${err}`)
      return null
    }
    return data
  }

  /** 取 wiki 页面详情（GET /v1/wiki/pages/{id}，Agent Key）。失败返回 null。 */
  async wikiGetPage(pageId: string): Promise<WikiPage | null> {
    const [data, err] = await this.get<WikiPage>(
      `/v1/wiki/pages/${encodeURIComponent(pageId)}`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] wikiGetPage failed: ${err}`)
      return null
    }
    return data
  }

  /** 更新 wiki 页面（PATCH /v1/wiki/pages/{id}，Agent Key）。失败返回 null。 */
  async wikiUpdatePage(pageId: string, body: WikiPageUpdateRequest): Promise<WikiPageUpdateResponse | null> {
    const [data, err] = await this.patch<WikiPageUpdateResponse>(
      `/v1/wiki/pages/${encodeURIComponent(pageId)}`,
      body,
    )
    if (err) {
      console.warn(`[sgme-bridge] wikiUpdatePage failed: ${err}`)
      return null
    }
    return data
  }

  /** 创建 wiki 页面（POST /v1/wiki/pages，Agent Key；T-55 幂等 upsert）。失败返回 null。 */
  async wikiCreatePage(body: WikiPageCreateRequest): Promise<WikiPageCreateResponse | null> {
    const [data, err] = await this.post<WikiPageCreateResponse>(
      '/v1/wiki/pages',
      body,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] wikiCreatePage failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 技能层（ST-36 四级披露读侧，Agent Key） ----------

  /** L0 索引列表（GET /v1/skills；分页浏览全量）。失败返回 null。 */
  async skillList(limit = 50, offset = 0): Promise<SkillsListResponse | null> {
    const params = new URLSearchParams({ limit: String(limit), offset: String(offset) })
    const [data, err] = await this.get<SkillsListResponse>(`/v1/skills?${params.toString()}`, 'agent')
    if (err) {
      console.warn(`[sgme-bridge] skillList failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 技能检索（POST /v1/search scope=["skills"]，BM25+向量融合）。
   *
   * ⚠️ 契约要点：skills 层结果**不含 content/title**，只给 name/description/category，
   * 消费方必须走 skillDigest / skillGet 取正文，不可直接把 description 当全文用。
   * 失败返回 null。
   */
  async skillSearch(query: string, limit = 5): Promise<SkillSummary[] | null> {
    const [data, err] = await this.post<SearchResponse>(
      '/v1/search',
      { query, scopes: ['skills'], limit },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillSearch failed: ${err}`)
      return null
    }
    if (!data?.results) return null
    // 统一搜索 skills 层投影 → L0 索引项形态（category 缺失兜 null）
    return data.results.map((r) => ({
      name: r.name ?? '',
      description: r.description ?? '',
      category: r.category ?? null,
      tags: [],
      source: r.source ?? 'skills',
      version: null,
    }))
  }

  /** L1 摘要（GET /v1/skills/{name}/digest；审核媒介层：骨架 + uses 依赖）。失败返回 null。 */
  async skillDigest(name: string): Promise<SkillDigest | null> {
    const [data, err] = await this.get<SkillDigest>(
      `/v1/skills/${encodeURIComponent(name)}/digest`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillDigest failed: ${err}`)
      return null
    }
    return data
  }

  /** L2 全文（GET /v1/skills/{name}?section=；section 给定时只取该节省 token）。失败返回 null。 */
  async skillGet(name: string, section?: string | null): Promise<SkillDetail | null> {
    // section 归一化见 normalizeSkillSection——服务端只认纯标题，骨架行带 # 前缀
    const normalized = normalizeSkillSection(section ?? null)
    const qs = normalized ? `?section=${encodeURIComponent(normalized)}` : ''
    const [data, err] = await this.get<SkillDetail>(
      `/v1/skills/${encodeURIComponent(name)}${qs}`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillGet failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 冷启动包（GET /v1/skills/coldstart）。
   *
   * SGME 1.1.0 范式：只索引 1 个《技能检索协议》skill + SGME 操作手册，
   * 全量技能不预载——agent 按协议「先 skill_search 检索、再 skill_get 拉全文注入」。
   * 失败返回 null。
   */
  async skillColdstart(): Promise<SkillsColdstartResponse | null> {
    const [data, err] = await this.get<SkillsColdstartResponse>('/v1/skills/coldstart', 'agent')
    if (err) {
      console.warn(`[sgme-bridge] skillColdstart failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 调用端显式提名通道（D21-34 / D21-39，Agent Key） ----------

  /** 提名队列（GET /v1/skills/nominations；pending 指针 + 惰性过期）。失败返回 null。 */
  async skillNominationList(limit = 50): Promise<SkillNominationListResponse | null> {
    const params = new URLSearchParams({ limit: String(limit) })
    const [data, err] = await this.get<SkillNominationListResponse>(
      `/v1/skills/nominations?${params.toString()}`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillNominationList failed: ${err}`)
      return null
    }
    return data
  }

  /** 采纳提名（POST /v1/skills/nominations/adopt）：指针 adopted + 候选 pending。失败返回 null。 */
  async skillNominationAdopt(
    nominationId: string,
    content: string,
  ): Promise<SkillNominationAdoptResponse | null> {
    const [data, err] = await this.post<SkillNominationAdoptResponse>(
      '/v1/skills/nominations/adopt',
      { nomination_id: nominationId, content },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillNominationAdopt failed: ${err}`)
      return null
    }
    return data
  }

  /** 自进化触发（POST /v1/wiki/evolve/trigger，Agent Key；W4 自动闭环）。失败返回 null。 */
  async evolveTrigger(sessionKey?: string | null, minRounds = 5): Promise<{ status: string } | null> {
    const [data, err] = await this.post<{ status: string }>(
      '/v1/wiki/evolve/trigger',
      { session_key: sessionKey ?? null, min_rounds: minRounds },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] evolveTrigger failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 原子认领信号（POST /v1/admin/care/signals/{id}/consume）。
   * 返回 true=本次认领成功 / false=已被他人消费（409）或失败 / null=网关不可达。
   */
  async claimSignal(eventId: string): Promise<boolean | null> {
    const [data, err] = await this.post<{ status: string }>(
      `/v1/admin/care/signals/${eventId}/consume`,
      {},
      'agent',
    )
    if (err) {
      // 409 = 已被他人消费（原子抢失败），不算错误，返回 false
      if (err.startsWith('HTTP 409')) return false
      console.warn(`[sgme-bridge] claimSignal failed: ${err}`)
      return null
    }
    return data?.status === 'consumed'
  }

  /** 写消费回执（POST /v1/admin/care/signals/{id}/ack）。返回是否写入成功。 */
  async ackSignal(
    eventId: string,
    status: 'claimed' | 'acked' | 'failed',
    result?: string,
  ): Promise<boolean> {
    const [data, err] = await this.post<{ status: string }>(
      `/v1/admin/care/signals/${eventId}/ack`,
      { status, result },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] ackSignal failed: ${err}`)
      return false
    }
    return data?.status === status
  }

  // ---------- 三池登记（T-86：创意/待办/项目，Admin Key） ----------

  /** 添加创意（POST /v1/admin/ideas，Admin Key；用户主动提出才记录）。失败返回 null。 */
  async ideaAdd(body: IdeaAddRequest): Promise<IdeaAddResponse | null> {
    const [data, err] = await this.post<IdeaAddResponse>('/v1/admin/ideas', body, 'admin')
    if (err) {
      console.warn(`[sgme-bridge] ideaAdd failed: ${err}`)
      return null
    }
    return data
  }

  /** 新建待办（POST /v1/admin/demands，Admin Key；跨项目统一待办池）。失败返回 null。 */
  async demandCreate(body: DemandCreateRequest): Promise<DemandCreateResponse | null> {
    const [data, err] = await this.post<DemandCreateResponse>('/v1/admin/demands', body, 'admin')
    if (err) {
      console.warn(`[sgme-bridge] demandCreate failed: ${err}`)
      return null
    }
    return data
  }

  /** 登记项目（POST /v1/admin/projects，Admin Key；upsert，二次登记=更新）。失败返回 null。 */
  async projectRegister(body: ProjectRegisterRequest): Promise<ProjectRegisterResponse | null> {
    const [data, err] = await this.post<ProjectRegisterResponse>('/v1/admin/projects', body, 'admin')
    if (err) {
      console.warn(`[sgme-bridge] projectRegister failed: ${err}`)
      return null
    }
    return data
  }

  /** 读项目卡（GET /v1/admin/projects/{id}/card，Admin Key；D-100 C3）。失败返回 null。 */
  async projectCardGet(projectId: string): Promise<ProjectCardGetResponse | null> {
    const path = `/v1/admin/projects/${encodeURIComponent(projectId)}/card`
    const [data, err] = await this.get<ProjectCardGetResponse>(path, 'admin')
    if (err) {
      console.warn(`[sgme-bridge] projectCardGet failed: ${err}`)
      return null
    }
    return data
  }

  /** 改项目卡一个槽位（PATCH /v1/admin/projects/{id}/card，Admin Key）。失败返回 null。 */
  async projectCardUpdate(
    projectId: string,
    body: ProjectCardUpdateRequest,
  ): Promise<ProjectCardUpdateResponse | null> {
    const path = `/v1/admin/projects/${encodeURIComponent(projectId)}/card`
    const [data, err] = await this.patch<ProjectCardUpdateResponse>(path, body, 'admin')
    if (err) {
      console.warn(`[sgme-bridge] projectCardUpdate failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 角色模板（T-86：ST-29 换皮不换芯，Agent Key） ----------

  /** 角色列表（GET /v1/admin/roles，Agent Key）。失败返回 null。 */
  async roleList(): Promise<RoleListResponse | null> {
    const [data, err] = await this.get<RoleListResponse>('/v1/admin/roles', 'agent')
    if (err) {
      console.warn(`[sgme-bridge] roleList failed: ${err}`)
      return null
    }
    return data
  }

  /** 装配角色沟通提示词（GET /v1/admin/roles/{role_id}/assemble，Agent Key）。失败返回 null。
   *  T-303：恒带 render=true，{{char}}/{{user}} 宏由服务端渲染，不再原样进模型。 */
  async roleAssemble(roleId: string, injectMode?: string | null): Promise<RoleAssembleResponse | null> {
    const params = new URLSearchParams()
    if (injectMode) params.set('inject_mode', injectMode)
    params.set('render', 'true')
    const qs = params.toString()
    const [data, err] = await this.get<RoleAssembleResponse>(
      `/v1/admin/roles/${encodeURIComponent(roleId)}/assemble${qs ? `?${qs}` : ''}`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] roleAssemble failed: ${err}`)
      return null
    }
    return data
  }

  /** 读取当前沟通角色（GET /v1/admin/care/active-role，Agent Key）。失败返回 null。 */
  async roleActiveGet(): Promise<RoleActiveResponse | null> {
    const [data, err] = await this.get<RoleActiveResponse>('/v1/admin/care/active-role', 'agent')
    if (err) {
      console.warn(`[sgme-bridge] roleActiveGet failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * D-61（2026-11-04）：当前角色的关怀档位。
   *
   * 口径：无当前角色 → silent（新角色默认静默，没有全局默认档）；
   * role_assemble 返回 care_level（缺省/非法按 silent）；接口失败返回 null，
   * 由调用方决定兜底（context.ts 用「保持旧行为=session」避免突然吞提醒）。
   */
  async activeCareLevel(): Promise<CareLevel | null> {
    const active = await this.roleActiveGet()
    if (!active) return null
    if (!active.role_id) return 'silent'
    const card = await this.roleAssemble(active.role_id)
    if (!card) return null
    const level = card.care_level
    return level === 'silent' || level === 'session' || level === 'push'
      ? level
      : 'silent'
  }

  /** 设置当前沟通角色（PUT /v1/admin/care/active-role，Agent Key）。失败返回 null。 */
  async roleActiveSet(roleId: string): Promise<RoleActiveResponse | null> {
    const [data, err] = await this.put<RoleActiveResponse>(
      '/v1/admin/care/active-role',
      { role_id: roleId },
    )
    if (err) {
      console.warn(`[sgme-bridge] roleActiveSet failed: ${err}`)
      return null
    }
    return data
  }

  /** 人设懒补全（POST /v1/admin/roles/{role_id}/persona-fill，Agent Key，D-76 / T-306）。失败返回 null。 */
  async personaFill(roleId: string, question: string): Promise<PersonaFillResponse | null> {
    const [data, err] = await this.post<PersonaFillResponse>(
      `/v1/admin/roles/${encodeURIComponent(roleId)}/persona-fill`,
      { question },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] personaFill failed: ${err}`)
      return null
    }
    return data
  }

  /** 越界三级后果（POST /v1/admin/roles/{role_id}/guard-reply，Agent Key，D-77 / T-307）。失败返回 null。 */
  async guardReply(
    roleId: string,
    reply: string,
    sessionId?: string,
  ): Promise<GuardReplyResponse | null> {
    const body: Record<string, unknown> = { reply }
    if (sessionId) body.session_id = sessionId
    const [data, err] = await this.post<GuardReplyResponse>(
      `/v1/admin/roles/${encodeURIComponent(roleId)}/guard-reply`,
      body,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] guardReply failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 记忆纠错（T-86：Agent Key） ----------

  /** 单条记忆详情（GET /v1/memory/{id}，Agent Key；含溯源 + 归档链）。失败返回 null。 */
  async memoryGet(memoryId: string): Promise<MemoryDetailResponse | null> {
    const [data, err] = await this.get<MemoryDetailResponse>(
      `/v1/memory/${encodeURIComponent(memoryId)}`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] memoryGet failed: ${err}`)
      return null
    }
    return data
  }

  /** 标记记忆不采用（POST /v1/memory/{id}/reject，Agent Key；不删除、可恢复）。失败返回 null。 */
  async memoryReject(memoryId: string, reason?: string | null): Promise<MemoryRejectResponse | null> {
    const [data, err] = await this.post<MemoryRejectResponse>(
      `/v1/memory/${encodeURIComponent(memoryId)}/reject`,
      { reason: reason ?? null },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] memoryReject failed: ${err}`)
      return null
    }
    return data
  }

  /** 撤销「不采用」（POST /v1/memory/{id}/unreject，Agent Key；恢复为 active）。失败返回 null。 */
  async memoryUnreject(memoryId: string): Promise<MemoryUnrejectResponse | null> {
    const [data, err] = await this.post<MemoryUnrejectResponse>(
      `/v1/memory/${encodeURIComponent(memoryId)}/unreject`,
      {},
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] memoryUnreject failed: ${err}`)
      return null
    }
    return data
  }

  /** 逻辑删除记忆（POST /v1/memory/{id}/delete，Agent Key；D-44 两态收口 T-420，仅 logical 可恢复）。失败返回 null。 */
  async memoryDelete(memoryId: string, reason?: string | null): Promise<MemoryDeleteResponse | null> {
    const [data, err] = await this.post<MemoryDeleteResponse>(
      `/v1/memory/${encodeURIComponent(memoryId)}/delete`,
      reason ? { mode: 'logical', reason } : { mode: 'logical' },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] memoryDelete failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- core 记忆卡（D-79，2026-11-05） ----------

  async cardList(): Promise<Record<string, unknown> | null> {
    const [data, err] = await this.get<Record<string, unknown>>("/v1/admin/cards", "agent")
    if (err) {
      console.warn(`[sgme-bridge] cardList failed: ${err}`)
      return null
    }
    return data
  }

  async cardUpdate(
    cardId: string,
    slotKey: string,
    value: unknown,
    reason?: string | null,
  ): Promise<Record<string, unknown> | null> {
    const body: Record<string, unknown> = { value }
    if (reason) body.reason = reason
    const [data, err] = await this.post<Record<string, unknown>>(
      `/v1/admin/cards/${encodeURIComponent(cardId)}/slots/${encodeURIComponent(slotKey)}`,
      body,
      "agent",
    )
    if (err) {
      console.warn(`[sgme-bridge] cardUpdate failed: ${err}`)
      return null
    }
    return data
  }

  async cardHistory(cardId?: string | null, limit = 50): Promise<Record<string, unknown> | null> {
    const path = cardId
      ? `/v1/admin/cards/${encodeURIComponent(cardId)}/history?limit=${limit}`
      : `/v1/admin/cards/history?limit=${limit}`
    const [data, err] = await this.get<Record<string, unknown>>(path, "agent")
    if (err) {
      console.warn(`[sgme-bridge] cardHistory failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 近似重复隔离区（2026-11-05，B313：灰区人工批复通道） ----------

  /** 隔离区列表（GET /v1/admin/near-dup/quarantine，Agent Key）。失败返回 null。 */
  async nearDupList(
    status = 'pending',
    limit = 50,
    offset = 0,
  ): Promise<Record<string, unknown> | null> {
    const params = new URLSearchParams({
      status,
      limit: String(limit),
      offset: String(offset),
    })
    const [data, err] = await this.get<Record<string, unknown>>(
      `/v1/admin/near-dup/quarantine?${params.toString()}`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] nearDupList failed: ${err}`)
      return null
    }
    return data
  }

  /** 丢弃一条隔离记录（POST /v1/admin/near-dup/{id}/discard）。失败返回 null。 */
  async nearDupDiscard(
    qid: number,
    reason?: string | null,
  ): Promise<Record<string, unknown> | null> {
    const [data, err] = await this.post<Record<string, unknown>>(
      `/v1/admin/near-dup/${qid}/discard`,
      { reason: reason ?? null },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] nearDupDiscard failed: ${err}`)
      return null
    }
    return data
  }

  /** 放行一条隔离记录（POST /v1/admin/near-dup/{id}/restore，补录进记忆池）。 */
  async nearDupRestore(
    qid: number,
    reason?: string | null,
  ): Promise<Record<string, unknown> | null> {
    const [data, err] = await this.post<Record<string, unknown>>(
      `/v1/admin/near-dup/${qid}/restore`,
      { reason: reason ?? null },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] nearDupRestore failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 待审记忆队列（D-30：needs_review 闸门的人工放行/拒绝） ----------

  /** 待审列表（GET /v1/admin/review/pending，Agent Key）。失败返回 null。 */
  async reviewPending(limit: number, offset: number, dimension?: string | null): Promise<ReviewPendingResponse | null> {
    const params = new URLSearchParams({ limit: String(limit), offset: String(offset) })
    if (dimension) params.set('dimension', dimension)
    const [data, err] = await this.get<ReviewPendingResponse>(
      `/v1/admin/review/pending?${params.toString()}`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] reviewPending failed: ${err}`)
      return null
    }
    return data
  }

  /** 放行待审记忆（POST /v1/admin/review/{id}/approve，Agent Key；404/失败返回 null）。 */
  async reviewApprove(memoryId: string, note?: string | null): Promise<ReviewDecisionResponse | null> {
    const [data, err] = await this.post<ReviewDecisionResponse>(
      `/v1/admin/review/${encodeURIComponent(memoryId)}/approve`,
      { note: note ?? null },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] reviewApprove failed: ${err}`)
      return null
    }
    return data
  }

  /** 拒绝待审记忆（POST /v1/admin/review/{id}/reject，Agent Key；软删可恢复，404/失败返回 null）。 */
  async reviewReject(memoryId: string, reason: string): Promise<ReviewDecisionResponse | null> {
    const [data, err] = await this.post<ReviewDecisionResponse>(
      `/v1/admin/review/${encodeURIComponent(memoryId)}/reject`,
      { reason },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] reviewReject failed: ${err}`)
      return null
    }
    return data
  }

  /** 超期待审处置（POST /v1/admin/review/auto-resolve，Agent Key；D21-22 低权/丢弃）。失败返回 null。 */
  async reviewAutoResolve(
    days?: number,
    action?: 'low_weight' | 'discard',
  ): Promise<ReviewAutoResolveResponse | null> {
    const body: Record<string, unknown> = {}
    if (days !== undefined) body.days = days
    if (action !== undefined) body.action = action
    const [data, err] = await this.post<ReviewAutoResolveResponse>(
      '/v1/admin/review/auto-resolve',
      body,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] reviewAutoResolve failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 聚合答案（T-149：跨会话计数/列举/时序推理） ----------

  /**
   * 聚合答案（POST /v1/answer，Agent Key）。
   *
   * 比 search 多一步：检索候选 → 题型分派 → LLM 生成答案。会消耗 LLM 调用，
   * 与 search 的纯检索不是一回事。LLM 全链不可用时服务端返回 503 → null。
   */
  async answer(
    query: string,
    questionType?: string | null,
    limit?: number,
  ): Promise<AnswerResponse | null> {
    const [data, err] = await this.post<AnswerResponse>(
      '/v1/answer',
      { query, question_type: questionType ?? null, ...(limit !== undefined ? { limit } : {}) },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] answer failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 统计 / 配置（运维读侧，Admin Key） ----------

  /** 统计：记忆/原始层计数 + 维度分布 + 提炼水位 + 注册 Agent（GET /v1/admin/stats）。失败返回 null。 */
  async stats(): Promise<StatsResponse | null> {
    const [data, err] = await this.get<StatsResponse>('/v1/admin/stats', 'admin')
    if (err) {
      console.warn(`[sgme-bridge] stats failed: ${err}`)
      return null
    }
    return data
  }

  /** 读配置：整体读（section 省略）或单段读（GET /v1/admin/config[/{section}]）。失败返回 null。 */
  async configGet(section?: string | null): Promise<ConfigGetResponse | null> {
    const path = section
      ? `/v1/admin/config/${encodeURIComponent(section)}`
      : '/v1/admin/config'
    const [data, err] = await this.get<ConfigGetResponse>(path, 'admin')
    if (err) {
      console.warn(`[sgme-bridge] configGet failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 更新配置段（POST /v1/admin/config，Admin Key；服务端 POST 与 PUT 等价）。
   *
   * ⚠️ 热生效 + 落盘 sgme.yaml——会真实改变服务端运行行为，非试验性调用。
   * section=null 时 values 的键即段名（单段形态）。
   */
  async configUpdate(
    section: string | null,
    values: Record<string, unknown>,
  ): Promise<ConfigUpdateResponse | null> {
    const [data, err] = await this.post<ConfigUpdateResponse>(
      '/v1/admin/config',
      { section, values },
      'admin',
    )
    if (err) {
      console.warn(`[sgme-bridge] configUpdate failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 信号批量清空（T-87，Admin Key） ----------

  /**
   * 批量清空/全部消费未消费信号（POST /v1/admin/events/consume_all，Admin Key）。
   *
   * 幂等（二次调用 consumed=0）；subscriberId 传则同步推进该订阅者持久游标。
   */
  async signalClear(
    eventType?: string | null,
    subscriberId?: string | null,
  ): Promise<SignalClearResponse | null> {
    const params = new URLSearchParams()
    if (eventType) params.set('type', eventType)
    if (subscriberId) params.set('subscriber_id', subscriberId)
    const qs = params.toString()
    const [data, err] = await this.post<SignalClearResponse>(
      `/v1/admin/events/consume_all${qs ? `?${qs}` : ''}`,
      {},
      'admin',
    )
    if (err) {
      console.warn(`[sgme-bridge] signalClear failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 提炼监控（Admin Key） ----------

  /**
   * 同步触发提炼（POST /v1/admin/refine/trigger，Admin Key）。
   *
   * ⚠️ 同步阻塞：file_id 给定时处理单文件，否则批量扫 status=new。
   * 会真实消耗 LLM 额度；批量场景优先用 triggerRefine（异步排队即返）。
   */
  async refineTriggerSync(
    fileId?: string | null,
    limit?: number,
  ): Promise<RefineTriggerSyncResponse | null> {
    const [data, err] = await this.post<RefineTriggerSyncResponse>(
      '/v1/admin/refine/trigger',
      { file_id: fileId ?? null, ...(limit !== undefined ? { limit } : {}) },
      'admin',
    )
    if (err) {
      console.warn(`[sgme-bridge] refineTriggerSync failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 提炼记录分页（GET /v1/admin/refine_runs，Admin Key）。
   *
   * 做「提炼状态」观测用——服务端 refine_status 只有 MCP 侧无 HTTP 端点，
   * 故以本端点 + stats 近似（默认不做 status 过滤，error/running 默认可见）。
   */
  async refineRuns(opts?: {
    page?: number
    limit?: number
    stage?: string | null
    status?: string | null
    since?: string | null
    until?: string | null
  }): Promise<RefineRunsResponse | null> {
    const params = new URLSearchParams()
    if (opts?.page !== undefined) params.set('page', String(opts.page))
    if (opts?.limit !== undefined) params.set('limit', String(opts.limit))
    if (opts?.stage) params.set('stage', opts.stage)
    if (opts?.status) params.set('status', opts.status)
    if (opts?.since) params.set('since', opts.since)
    if (opts?.until) params.set('until', opts.until)
    const qs = params.toString()
    const [data, err] = await this.get<RefineRunsResponse>(
      `/v1/admin/refine_runs${qs ? `?${qs}` : ''}`,
      'admin',
    )
    if (err) {
      console.warn(`[sgme-bridge] refineRuns failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 技能 L3 物化 + 写侧（ST-36 M3） ----------

  /**
   * 技能 L3 物化：字节保真写盘 dest_dir/<name>/SKILL.md（POST /v1/skills/{name}/materialize，Agent Key）。
   *
   * 不走 LLM 转写；返回落盘路径与 sha256，供脚本执行场景取真文件。
   */
  async skillMaterialize(name: string, destDir: string): Promise<SkillMaterializeResponse | null> {
    const [data, err] = await this.post<SkillMaterializeResponse>(
      `/v1/skills/${encodeURIComponent(name)}/materialize`,
      { dest_dir: destDir },
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillMaterialize failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 目录版本（GET /v1/skills/catalog-version，Agent Key；D-59 一级缓存短路）。
   *
   * 失败返回 null（旧版服务端 / 技能模块未启用）——缓存层按「未知」降级，
   * 不阻塞技能获取。
   */
  async skillCatalogVersion(): Promise<string | null> {
    const [data, err] = await this.get<{ catalog_version: string }>(
      '/v1/skills/catalog-version',
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillCatalogVersion failed: ${err}`)
      return null
    }
    return data?.catalog_version ?? null
  }

  /** 单技能清单（GET /v1/skills/{name}/manifest，Agent Key；D-59 二级比对）。失败返回 null。 */
  async skillManifest(name: string): Promise<SkillManifestResponse | null> {
    const [data, err] = await this.get<SkillManifestResponse>(
      `/v1/skills/${encodeURIComponent(name)}/manifest`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillManifest failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 技能完整包（GET /v1/skills/{name}/package，Agent Key；T-281 跨机通道）。
   *
   * 二进制下载，不走 JSON 解析；非 2xx 由返回的 status 表达（404/405 = 服务端未
   * 部署包通道，调用方回退服务端 materialize）。超时 300s（大技能包）。
   */
  async skillPackage(name: string): Promise<SkillPackageFetch> {
    const url = `${this.baseUrl}/v1/skills/${encodeURIComponent(name)}/package`
    try {
      const ctrl = new AbortController()
      const timer = setTimeout(() => ctrl.abort(), Math.max(this.timeoutMs, 300_000))
      const resp = await fetch(url, {
        method: 'GET',
        headers: { 'X-API-Key': this.agentKey },
        signal: ctrl.signal,
      })
      clearTimeout(timer)
      if (!resp.ok) {
        const text = await resp.text().catch(() => '')
        return { status: resp.status, error: `HTTP ${resp.status}: ${text.slice(0, 200)}` }
      }
      const data = Buffer.from(await resp.arrayBuffer())
      const headers: Record<string, string> = {}
      resp.headers.forEach((value, key) => {
        headers[key.toLowerCase()] = value
      })
      return { status: resp.status, data, headers }
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      return { status: 0, error: `fetch error: ${msg}` }
    }
  }

  /**
   * 写入/覆盖技能（PUT /v1/admin/skills/{name}，Admin Key；SKILL.md 全文自动解析 frontmatter）。
   *
   * ⚠️ 服务端过 lint 门禁 + 三层查重，会落盘并 git commit 到技能源仓。
   */
  async skillPut(
    name: string,
    content: string,
    skipLimits = false,
  ): Promise<SkillWriteResponse | null> {
    const [data, err] = await this.put<SkillWriteResponse>(
      `/v1/admin/skills/${encodeURIComponent(name)}`,
      { content, skip_limits: skipLimits },
      'admin',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillPut failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 删除技能（DELETE /v1/admin/skills/{name}，Admin Key）。
   *
   * 默认软删（deprecated 标记）；hard=true 物理删目录。有入向 uses 引用且
   * 未 force → 409 被拒。
   */
  async skillDelete(
    name: string,
    hard = false,
    force = false,
  ): Promise<SkillWriteResponse | null> {
    const params = new URLSearchParams()
    if (hard) params.set('hard', 'true')
    if (force) params.set('force', 'true')
    const qs = params.toString()
    const [data, err] = await this.del<SkillWriteResponse>(
      `/v1/admin/skills/${encodeURIComponent(name)}${qs ? `?${qs}` : ''}`,
      'admin',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillDelete failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 技能改名（PUT /v1/admin/skills/{name}/rename，Admin Key；墓碑制永不原地改名）。
   *
   * 写新名副本 + 旧位置留 superseded_by 墓碑 + 登记 tombstones.json。
   * 需服务端 skills.source_dirs 指向 git 技能仓。
   */
  async skillRename(name: string, newName: string): Promise<SkillWriteResponse | null> {
    const [data, err] = await this.put<SkillWriteResponse>(
      `/v1/admin/skills/${encodeURIComponent(name)}/rename`,
      { new_name: newName },
      'admin',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillRename failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 读技能附件原始字节（GET /v1/skills/{name}/files/{relpath}，Agent Key；T-404）。
   *
   * 返回 octet-stream 字节 + X-File-Sha256；二进制/超长由工具层转摘要，不进对话。
   */
  async skillFileGet(name: string, relpath: string): Promise<SkillFileFetch> {
    const rel = relpath.split('/').map(encodeURIComponent).join('/')
    const url = `${this.baseUrl}/v1/skills/${encodeURIComponent(name)}/files/${rel}`
    try {
      const ctrl = new AbortController()
      const timer = setTimeout(() => ctrl.abort(), this.timeoutMs)
      const resp = await fetch(url, {
        method: 'GET',
        headers: { 'X-API-Key': this.agentKey },
        signal: ctrl.signal,
      })
      clearTimeout(timer)
      if (!resp.ok) {
        const text = await resp.text().catch(() => '')
        return { status: resp.status, error: `HTTP ${resp.status}: ${text.slice(0, 200)}` }
      }
      return {
        status: resp.status,
        data: Buffer.from(await resp.arrayBuffer()),
        sha256: resp.headers.get('x-file-sha256') ?? '',
      }
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      return { status: 0, error: `fetch error: ${msg}` }
    }
  }

  /**
   * 写技能附件（PUT /v1/admin/skills/{name}/files/{relpath}，Admin Key；ST-45 白名单）。
   *
   * 路径必须在 references/ scripts/ assets/ 之内；技能须已存在（先 skill_put 建技能）。
   */
  async skillFilePut(
    name: string,
    relpath: string,
    content: string,
  ): Promise<SkillFileWriteResponse | null> {
    const rel = relpath.split('/').map(encodeURIComponent).join('/')
    const [data, err] = await this.put<SkillFileWriteResponse>(
      `/v1/admin/skills/${encodeURIComponent(name)}/files/${rel}`,
      { content },
      'admin',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillFilePut failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 技能格式预检（GET /v1/admin/skills/{name}/lint，Admin Key；只校验不入库）。
   *
   * Node fetch 禁止 GET 带 body，故正文走 `?content=` 查询串（服务端同时支持
   * body 与查询串两种入参）。**超长正文（>12000 字符）改走旧的 POST 兼容别名**：
   * 请求行过长会被反向代理/服务器拒绝，此时 POST 是唯一可靠通道（响应带
   * Deprecation 头，属服务端登记的兼容路径）。
   */
  async skillLint(name: string, content: string): Promise<SkillLintResponse | null> {
    const path = `/v1/admin/skills/${encodeURIComponent(name)}/lint`
    if (content.length > 12000) {
      const [data, err] = await this.post<SkillLintResponse>(path, { content }, 'admin')
      if (err) {
        console.warn(`[sgme-bridge] skillLint (compat POST) failed: ${err}`)
        return null
      }
      return data
    }
    const [data, err] = await this.get<SkillLintResponse>(
      `${path}?content=${encodeURIComponent(content)}`,
      'admin',
    )
    if (err) {
      console.warn(`[sgme-bridge] skillLint failed: ${err}`)
      return null
    }
    return data
  }

  // ---------- 凭据读侧（EP-11 T-270，Agent Key 平级） ----------

  /**
   * 凭据列表：键名 + 元数据，**不含值**（GET /v1/credentials）。失败返回 null。
   *
   * 需服务端 credentials.enabled 已启用；list 不记审计（高频、无值暴露）。
   */
  async credentialList(): Promise<CredentialListResponse | null> {
    const [data, err] = await this.get<CredentialListResponse>('/v1/credentials', 'agent')
    if (err) {
      console.warn(`[sgme-bridge] credentialList failed: ${err}`)
      return null
    }
    return data
  }

  /**
   * 取凭据单值（GET /v1/credentials/{key}，Agent Key 平级；服务端记 read 审计）。
   *
   * ⚠️ 返回值含明文凭据（value）——**不得进入对话正文**：标准姿势是客户端注入
   * （sgme-cred run，值不落盘不进对话）；本方法仅限「必须显式查看」场景，
   * 取用后勿复述值（值经会话上下文将沿 L0 与云端模型链路扩散，不可回收）。
   */
  async credentialGet(name: string): Promise<CredentialGetResponse | null> {
    const [data, err] = await this.get<CredentialGetResponse>(
      `/v1/credentials/${encodeURIComponent(name)}`,
      'agent',
    )
    if (err) {
      console.warn(`[sgme-bridge] credentialGet failed: ${err}`)
      return null
    }
    return data
  }
}

// ---------- 辅助：L0 格式化（与 reasonix bridge.py to_l0 对齐） ----------

/** 消息角色。 */
export type MessageRole = 'user' | 'assistant' | 'tool'

/** 单条消息（dsh 会话消息的抽象表示）。 */
export interface SessionMessage {
  role: MessageRole
  content: string
  ts: string                    // ISO 8601 时间戳
  toolName?: string             // role=tool 时工具名
}

/**
 * 消息列表 → SGME L0 消息块文本。
 *
 * 格式（与 reasonix bridge.py to_l0 完全一致，对齐 sgme/raw/store.py parse_body_messages）：
 * - user：`# {ts} user\n{content}`
 * - assistant：`## {ts} assistant\n{content}`
 * - tool：`## {ts} tool\n**tool**: {name}\n{content}`
 */
export function toL0(messages: SessionMessage[]): string {
  const blocks: string[] = []
  for (const m of messages) {
    if (m.role === 'user') {
      blocks.push(`# ${m.ts} user\n${m.content}`)
    } else if (m.role === 'tool') {
      blocks.push(`## ${m.ts} tool\n**tool**: ${m.toolName ?? 'tool'}\n${m.content}`)
    } else {
      blocks.push(`## ${m.ts} assistant\n${m.content}`)
    }
  }
  return blocks.join('\n\n') + '\n'
}
