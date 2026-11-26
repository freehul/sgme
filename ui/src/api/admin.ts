// 配置与管理 API 封装（数据源见 SGME-WebUI设计-v0.1 §4 ④）
import { api } from './client'

// ---------- 模板 ----------
export interface TemplateItem {
  name: string
  display_name: string | null
  memory_types: string[]
  token_budget: number | null
  sections: unknown[]
  content: string
  builtin: boolean
  valid: boolean
  error: string | null
}
export interface TemplatesPage {
  items: TemplateItem[]
  count: number
  total: number
  generated_at: string
}
export function listTemplates() {
  return api.get<TemplatesPage>('/v1/admin/templates')
}
export function createTemplate(body: Record<string, unknown>) {
  return api.post<Record<string, unknown>>('/v1/admin/templates', body)
}
export function updateTemplate(name: string, body: Record<string, unknown>) {
  return api.put<Record<string, unknown>>(`/v1/admin/templates/${name}`, body)
}
export function deleteTemplate(name: string) {
  return api.delete<Record<string, unknown>>(`/v1/admin/templates/${name}`)
}

// ---------- 维度注册表 ----------
export interface Dimension {
  id: string
  display_name: string
  category: string
  time_velocity: string
  ttl_days: number | null
  description: string | null
  active: boolean
  created_at: string
  aliases: string[]
}
export function listRegistry() {
  return api.get<{ total: number; dimensions: Dimension[] }>('/v1/admin/registry')
}
export function createDimension(body: Partial<Dimension>) {
  return api.post<Record<string, unknown>>('/v1/admin/registry/dimensions', body)
}
export function updateDimension(id: string, updates: Record<string, unknown>) {
  return api.put<Record<string, unknown>>(`/v1/admin/registry/dimensions/${id}`, updates)
}
export function createAlias(alias: string, dimension_id: string) {
  return api.post<Record<string, unknown>>('/v1/admin/registry/aliases', { alias, dimension_id })
}
export function deleteAlias(alias: string) {
  return api.delete<Record<string, unknown>>(`/v1/admin/registry/aliases/${alias}`)
}

// ---------- Agent 管理 ----------
export interface Agent {
  agent_id: string
  role: string
  scope: string[]
  endpoint: string | null
  status: string
  registered_at: string
  last_seen_at: string | null
  last_seen_source: string | null
  key_count: number
  key_ref: string
  agent_model: string
}
export function listAgents() {
  return api.get<{ agents: Agent[]; count: number }>('/v1/admin/agents')
}
export function registerAgent(agent_id: string, scope: string[], agent_model?: string) {
  return api.post<{ agent_id: string; api_key: string; role: string; scope: string[]; note: string }>(
    '/v1/admin/agents/register',
    { agent_id, scope, agent_model: agent_model || '' },
  )
}
export function revokeAgent(agent_id: string) {
  return api.delete<{ status: string; agent_id: string; revoked: number }>(`/v1/admin/agents/${agent_id}`)
}

// ---------- 提示词 ----------
export interface PromptVersion {
  version: string
  file: string
  sha256: string
  created_at: string
  note?: string
}
export interface PromptStage {
  stage: string
  active: string
  ab: { enabled: boolean }
  versions: PromptVersion[]
}
export function listPrompts() {
  return api.get<{ stages: PromptStage[] }>('/v1/admin/prompts')
}
export function publishPrompt(body: Record<string, unknown>) {
  return api.post<Record<string, unknown>>('/v1/admin/prompts/publish', body)
}
export function activatePrompt(body: Record<string, unknown>) {
  return api.post<Record<string, unknown>>('/v1/admin/prompts/activate', body)
}
export function getPromptMetrics() {
  return api.get<{ stage?: string; since?: string; groups: unknown[] }>('/v1/admin/prompts/metrics')
}

// ---------- 系统配置 ----------
export function getConfig() {
  return api.get<{ config: Record<string, unknown>; writable_sections: string[] }>('/v1/admin/config')
}
export function updateConfig(section: string, config: Record<string, unknown>) {
  // 2026-11-06 实测 OpenAPI：/v1/admin/config/{section} 只有 GET（methods=['get']），
  // 而写入口是 POST /v1/admin/config（body {section, values}）。此前 PUT 到该路径 →
  // 405，设置页的开关/保存按钮在生产上一直是哑的（静默失败）。
  return api.post<Record<string, unknown>>('/v1/admin/config', { section, values: config })
}

// ---------- 备份与技能 ----------
export interface Snapshot {
  snapshot_id: string
  level: string
  path: string
}
export function createBackup(level = 'incremental') {
  return api.post<Record<string, unknown>>('/v1/admin/backup/create', { level })
}
export function listBackups() {
  return api.get<{ snapshots: Snapshot[]; total: number }>('/v1/admin/backup/list')
}
export function restoreBackup(snapshot_id: string) {
  return api.post<Record<string, unknown>>('/v1/admin/backup/restore', { snapshot_id })
}
export function syncSkills(direction = 'both') {
  return api.post<Record<string, unknown>>('/v1/admin/skills/sync', { direction })
}
// ---------- 2.1 提名队列（WP3 路由规则化 / WP6 管理面） ----------
// PENDING_ROUTE 人工分类队列（F-4：与既有低置信兜底队列 /v1/admin/inbox 互不可见）
export interface PendingRouteEntry {
  inbox_id: number
  source_ref: string
  source_type: string
  content: string
  route_guess: string | null
  confidence: number
  reason: string | null
  status: string
  pending_kind: string | null
  route_reason: string | null
  created_at: string
}
export interface PendingRoutePage {
  items: PendingRouteEntry[]
  count: number
  total: number
  limit: number
  offset: number
}
export function listPendingRoute(limit = 50, offset = 0) {
  const qs = new URLSearchParams({ limit: String(limit), offset: String(offset) })
  return api.get<PendingRoutePage>(`/v1/admin/pending-route?${qs.toString()}`)
}
// 人工收尾：resolved_to ∈ memory|wiki|skill|project|discard|constraint|<去向>
export function resolvePendingRoute(entryId: number, resolvedTo: string, reviewer?: string) {
  return api.post<{ entry_id: number; status: string; resolved_to: string; before_status: string }>(
    `/v1/admin/pending-route/${entryId}/resolve`,
    reviewer ? { resolved_to: resolvedTo, reviewer } : { resolved_to: resolvedTo },
  )
}

// 技能提名指针队列（D-36：pending 列表含 age_days，30 天未采纳自动过期）
export interface SkillNomination {
  nomination_id: string
  source_ref: string
  chunk_id: string | null
  content_hash: string | null
  status: string
  created_at: string
  adopted_at: string | null
  content_excerpt: string | null
  age_days: number | null
}
export interface SkillNominationsPage {
  items: SkillNomination[]
  count: number
  by_status: Record<string, number>
  expired_this_call: number
  retention_days: number
}
export function listSkillNominations(limit = 50) {
  return api.get<SkillNominationsPage>(`/v1/admin/skill-nominations?limit=${limit}`)
}
