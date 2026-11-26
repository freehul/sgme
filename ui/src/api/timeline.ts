// 时间线 API 封装（2.1 §7.4 / WP6：记忆侧 + wiki 侧事件按 occurred_at 归并排序）
import { api } from './client'

export interface TimelineEvent {
  // 记忆侧条目字段
  memory_id?: string
  content?: string
  seq?: number
  occurred_at: string | null
  stated_at?: string | null
  occurred_precision?: string | null
  occurred_range?: string | null
  type_axis?: string | null
  scope?: string
  owner_role_id?: string | null
  time_unknown?: boolean
  occurred_display?: string | null
  // wiki 侧条目字段
  page_id?: string
  title?: string
  time_kind?: string | null
  // 归并来源标记（memory / wiki）
  source?: string
}

export interface TimelinePage {
  events: TimelineEvent[]
  count: number
  total: number
  scope: string
  owner_role_id: string | null
  limit: number
  offset: number
}

export function listTimeline(params: {
  scope?: string
  owner_role_id?: string
  from?: string
  to?: string
  limit?: number
  offset?: number
} = {}) {
  const qs = new URLSearchParams()
  if (params.scope) qs.set('scope', params.scope)
  if (params.owner_role_id) qs.set('owner_role_id', params.owner_role_id)
  if (params.from) qs.set('from', params.from)
  if (params.to) qs.set('to', params.to)
  if (params.limit) qs.set('limit', String(params.limit))
  if (params.offset) qs.set('offset', String(params.offset))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return api.get<TimelinePage>(`/v1/timeline${suffix}`)
}
