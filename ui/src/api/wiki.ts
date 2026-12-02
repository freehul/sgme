// Wiki 知识库 API 封装（数据源见 sgme/wiki/routes.py；走 agent key 鉴权）
import { api } from './client'

export interface WikiPage {
  page_id: string
  title: string
  content: string
  category?: string | null
  tags?: string[]
  description?: string | null
  status?: string | null
  supersedes?: string | null
  author?: string | null
  created_at: string
  updated_at: string
  links?: { page_id: string; title: string; rel_type: string }[]
}

export interface WikiPages {
  pages: WikiPage[]
  total: number
  limit: number
  offset: number
  status?: string
}

export function listWikiPages(params: { category?: string; status?: string; limit?: number; offset?: number } = {}) {
  const qs = new URLSearchParams()
  if (params.category) qs.set('category', params.category)
  if (params.status) qs.set('status', params.status)
  if (params.limit) qs.set('limit', String(params.limit))
  if (params.offset) qs.set('offset', String(params.offset))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return api.get<WikiPages>(`/v1/wiki/pages${suffix}`)
}

export function getWikiPage(pageId: string) {
  return api.get<WikiPage>(`/v1/wiki/pages/${pageId}`)
}

export function searchWiki(q: string, limit = 10) {
  const qs = new URLSearchParams({ q, limit: String(limit) })
  return api.get<{ results: Array<{ page_id: string; title: string; snippet?: string }> }>(`/v1/wiki/search?${qs.toString()}`)
}

export function exportWikiPage(pageId: string) {
  return api.get<string>(`/v1/wiki/pages/${pageId}/export`)
}

// ---------- POST /v1/wiki/pages/{id}/promote（人审转正） ----------
// D21-23：W4 综合结论先落 status='draft' 待审，人审通过后 draft → active（compiled）。
// 只接受 draft → active；已 active 重复调用 promoted=false（幂等）；superseded 400。
export function promoteWikiPage(pageId: string, reviewer?: string) {
  return api.post<{ page_id: string; promoted: boolean; status_before: string; status: string; reviewer?: string | null }>(
    `/v1/wiki/pages/${pageId}/promote`,
    reviewer ? { reviewer } : {},
  )
}

// ---------- POST /v1/wiki/pages（T-55 wiki 直接写入，不走提炼） ----------
// 2.1 出处铁律（§5.3.1）：origin.session_ids ≥1 或 source_url / source_file
// 三者至少其一，否则 422 ERR_WIKI_ORIGIN_REQUIRED。
export function createWikiPage(body: {
  title: string
  content: string
  category?: string | null
  tags?: string[]
  description?: string | null
  source_type?: string // text / file / url
  source_url?: string | null
  source_file?: string | null
  origin?: { session_ids: string[]; source_ref?: string } | null
  references?: { type: string; value: string; ts?: string }[] | null
  occurred_at?: string | null
  time_kind?: string | null
}) {
  return api.post<{ page_id: string; status: string }>('/v1/wiki/pages', body)
}