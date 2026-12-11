// 项目注册表 API 封装（/v1/admin/projects/*）
import { api } from './client'
import type { Page } from './ideas'

export interface Project {
  project_id: string
  name: string
  path: string
  git_repo: string | null
  last_active_at: string | null
  milestone: string | null
  created_at: string
  updated_at: string
}

export interface ProjectQuery {
  page?: number
  limit?: number
  q?: string
  milestone?: string
  sort?: string
  order?: string
}

export function listProjects(params: ProjectQuery = {}) {
  const qs = new URLSearchParams()
  Object.entries(params).forEach(([k, v]) => {
    if (v !== undefined && v !== null && v !== '') qs.set(k, String(v))
  })
  return api.get<Page<Project>>(`/v1/admin/projects?${qs.toString()}`)
}

export function getProject(id: string) {
  return api.get<{ project: Project }>(`/v1/admin/projects/${id}`)
}

// 登记/创建项目（用户主动立项，2026-08-13 用户定；upsert，二次登记=更新）
export function createProject(body: {
  project_id: string
  path: string
  name?: string
  git_repo?: string
  milestone?: string
}) {
  return api.post<{ project: Project; created: boolean }>('/v1/admin/projects', body)
}

export function updateProject(id: string, body: Record<string, unknown>) {
  return api.patch<{ project: Project; updated_fields: string[] }>(`/v1/admin/projects/${id}`, body)
}

// ---------- 项目卡（D-100 / T-516 C3，2026-12-10） ----------

export interface ProjectCardSlotSpec {
  slots: string[]
  labels: Record<string, string>
  multi: string[]
  max_items: Record<string, number>
  limits: {
    card_max_chars: number
    slot_max_chars: number
    slot_max: Record<string, number>
  }
}

export interface ProjectCardPayload {
  project_id: string
  slots: Record<string, string | string[]>
  updated_at: string
  updated_by: string | null
  version: number
}

export interface ProjectCardResponse {
  project: Record<string, unknown>
  card: ProjectCardPayload | null
  exists: boolean
  schema: ProjectCardSlotSpec
  generated_at?: string
}

export interface ProjectCardHistoryItem {
  id: number
  project_id: string
  slot_key: string
  old_value: string | null
  new_value: string | null
  changed_at: string
  changed_by: string | null
  reason: string | null
}

export function getProjectCard(id: string) {
  return api.get<ProjectCardResponse>(`/v1/admin/projects/${id}/card`)
}

// 人工改一个槽位（整槽覆盖；value=null 清空）。多槽编辑要多次调用——每次独立事务，非原子。
export function updateProjectCard(
  id: string,
  body: { slot_key: string; value?: string | string[] | null; reason?: string },
) {
  return api.patch<{ card: ProjectCardPayload; result: Record<string, unknown> }>(
    `/v1/admin/projects/${id}/card`,
    body,
  )
}

export function getProjectCardHistory(id: string, limit = 20) {
  return api.get<{ items: ProjectCardHistoryItem[]; total: number; project_id: string }>(
    `/v1/admin/projects/${id}/card/history?limit=${limit}`,
  )
}
