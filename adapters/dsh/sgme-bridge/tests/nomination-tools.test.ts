/**
 * T-479/D21-34 提名工具测试 — skill_nomination_list / skill_nomination_adopt。
 *
 * 分两层：
 * - 客户端层：mock fetch，断言 method / URL / Agent Key / 失败归一为 null；
 * - 工具层：mock SgmeClient，断言参数传递、结果格式化与降级路径。
 *
 * 契约来源：sgme/server/routes_skills.py（GET /v1/skills/nominations；
 * POST /v1/skills/nominations/adopt，均 Agent Key）。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { SgmeClient } from '../src/sgme-client.js'
import {
  createSkillNominationListTool,
  createSkillNominationAdoptTool,
} from '../src/tools.js'
import type { SgmeClient as SgmeClientType, SkillNominationItem } from '../src/sgme-client.js'

type ToolLike = {
  name: string
  description: string
  parameters: {
    type?: string
    properties?: Record<string, { type?: string; description?: string }>
    required?: string[]
  }
  execute: (args: unknown, exec?: unknown) => Promise<unknown>
}

function asToolLike(tool: unknown): ToolLike {
  return tool as unknown as ToolLike
}

function makeMockClient(overrides: Partial<SgmeClientType>): SgmeClientType {
  return overrides as unknown as SgmeClientType
}

function nomination(overrides: Partial<SkillNominationItem> = {}): SkillNominationItem {
  return {
    nomination_id: 'nom-1',
    source_ref: 'raw:sessions/s1.md#L10',
    chunk_id: 'chunk-1',
    content_hash: 'abc',
    status: 'pending',
    created_at: '2026-12-01T00:00:00Z',
    adopted_at: null,
    content_excerpt: '这里是一条可复用的排障步骤，长度足够。',
    age_days: 3,
    ...overrides,
  }
}

// ---------- 客户端层：请求契约（mock fetch） ----------

interface MockResp {
  ok: boolean
  status: number
  body: unknown
}

let calls: Array<{ url: string; init?: RequestInit }> = []

function callAt(n: number) {
  const c = calls[n]
  if (!c) throw new Error(`期望第 ${n} 次 fetch 调用，实际只有 ${calls.length} 次`)
  return c
}

function makeFetchMock(resp: MockResp) {
  return vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
    calls.push({ url: String(url), ...(init ? { init } : {}) })
    return {
      ok: resp.ok,
      status: resp.status,
      json: async () => resp.body,
      text: async () => JSON.stringify(resp.body),
    } as Response
  })
}

function makeClient(): SgmeClient {
  return new SgmeClient({
    baseUrl: 'http://127.0.0.1:9910',
    agentKey: 'agt_test',
    adminKey: 'adm_test',
    agentId: 'dsh',
    timeoutMs: 1000,
  })
}

describe('SgmeClient 提名通道（请求契约）', () => {
  let originalFetch: typeof globalThis.fetch

  beforeEach(() => {
    originalFetch = globalThis.fetch
    calls = []
  })

  afterEach(() => {
    globalThis.fetch = originalFetch
  })

  it('skillNominationList 走 GET /v1/skills/nominations + Agent Key', async () => {
    globalThis.fetch = makeFetchMock({
      ok: true,
      status: 200,
      body: {
        items: [nomination()],
        count: 1,
        by_status: { pending: 1 },
        expired_this_call: 0,
        retention_days: 30,
      },
    }) as unknown as typeof globalThis.fetch
    const resp = await makeClient().skillNominationList(20)
    expect(callAt(0).url).toBe('http://127.0.0.1:9910/v1/skills/nominations?limit=20')
    expect(callAt(0).init?.method).toBe('GET')
    const headers = (callAt(0).init?.headers ?? {}) as Record<string, string>
    expect(headers['X-API-Key']).toBe('agt_test')
    expect(resp?.count).toBe(1)
    expect(resp?.items[0]?.nomination_id).toBe('nom-1')
  })

  it('skillNominationList 缺省 limit=50', async () => {
    globalThis.fetch = makeFetchMock({
      ok: true, status: 200,
      body: { items: [], count: 0, by_status: {}, expired_this_call: 0, retention_days: 30 },
    }) as unknown as typeof globalThis.fetch
    await makeClient().skillNominationList()
    expect(callAt(0).url).toBe('http://127.0.0.1:9910/v1/skills/nominations?limit=50')
  })

  it('skillNominationAdopt 走 POST adopt，body 带 nomination_id + content', async () => {
    globalThis.fetch = makeFetchMock({
      ok: true,
      status: 200,
      body: {
        ok: true,
        nomination_id: 'nom-1',
        skill_name: 'demo-skill',
        candidate_id: 7,
        candidate_created: true,
        candidate_status: 'pending',
        already_adopted: false,
      },
    }) as unknown as typeof globalThis.fetch
    const resp = await makeClient().skillNominationAdopt('nom-1', '---\nname: demo-skill\n---\n正文')
    expect(callAt(0).url).toBe('http://127.0.0.1:9910/v1/skills/nominations/adopt')
    expect(callAt(0).init?.method).toBe('POST')
    const headers = (callAt(0).init?.headers ?? {}) as Record<string, string>
    expect(headers['X-API-Key']).toBe('agt_test')
    const body = JSON.parse(String(callAt(0).init?.body)) as Record<string, unknown>
    expect(body['nomination_id']).toBe('nom-1')
    expect(body['content']).toContain('name: demo-skill')
    expect(resp?.candidate_id).toBe(7)
  })

  it('非 2xx 归一为 null（故障隔离）', async () => {
    globalThis.fetch = makeFetchMock({
      ok: false, status: 400, body: { detail: '门禁未通过' },
    }) as unknown as typeof globalThis.fetch
    expect(await makeClient().skillNominationList(20)).toBeNull()
    expect(await makeClient().skillNominationAdopt('nom-1', 'x')).toBeNull()
  })
})

// ---------- 工具层：格式化与降级 ----------

describe('skill_nomination_list tool', () => {
  it('列出 pending 指针（id / 来源 / age_days / 摘录）', async () => {
    const client = makeMockClient({
      skillNominationList: vi.fn(async () => ({
        items: [nomination()],
        count: 1,
        by_status: { pending: 1, adopted: 2 },
        expired_this_call: 4,
        retention_days: 30,
      })),
    })
    const tool = asToolLike(createSkillNominationListTool(client))
    const result = (await tool.execute({ limit: 10 })) as string
    expect(client.skillNominationList).toHaveBeenCalledWith(10)
    expect(tool.name).toBe('skill_nomination_list')
    expect(result).toContain('nom-1')
    expect(result).toContain('raw:sessions/s1.md#L10')
    expect(result).toContain('3 天')
    expect(result).toContain('惰性过期 4')
    expect(result).toContain('skill_nomination_adopt')
  })

  it('缺省 limit=50；空队列给出明确提示', async () => {
    const client = makeMockClient({
      skillNominationList: vi.fn(async () => ({
        items: [], count: 0, by_status: { pending: 0 },
        expired_this_call: 0, retention_days: 30,
      })),
    })
    const tool = asToolLike(createSkillNominationListTool(client))
    const result = (await tool.execute({})) as string
    expect(client.skillNominationList).toHaveBeenCalledWith(50)
    expect(result).toContain('无待采纳提名')
  })

  it('Gateway 不可达 / 技能模块未启用时返回降级提示', async () => {
    const client = makeMockClient({ skillNominationList: vi.fn(async () => null) })
    const tool = asToolLike(createSkillNominationListTool(client))
    const result = (await tool.execute({})) as string
    expect(result).toContain('失败')
    expect(result).toContain('不可达')
  })
})

describe('skill_nomination_adopt tool', () => {
  it('透传 nomination_id + content，并回显候选落库结果', async () => {
    const client = makeMockClient({
      skillNominationAdopt: vi.fn(async () => ({
        ok: true,
        nomination_id: 'nom-1',
        skill_name: 'demo-skill',
        candidate_id: 7,
        candidate_created: true,
        candidate_status: 'pending',
        already_adopted: false,
      })),
    })
    const tool = asToolLike(createSkillNominationAdoptTool(client))
    const content = '---\nname: demo-skill\n---\n步骤一'
    const result = (await tool.execute({ nomination_id: 'nom-1', content })) as string
    expect(client.skillNominationAdopt).toHaveBeenCalledWith('nom-1', content)
    expect(tool.name).toBe('skill_nomination_adopt')
    expect(tool.parameters.required).toContain('nomination_id')
    expect(tool.parameters.required).toContain('content')
    expect(result).toContain('已采纳')
    expect(result).toContain('candidate_id=7')
    expect(result).toContain('pending')
  })

  it('幂等重放（already_adopted）明确提示', async () => {
    const client = makeMockClient({
      skillNominationAdopt: vi.fn(async () => ({
        ok: true,
        nomination_id: 'nom-1',
        skill_name: 'demo-skill',
        candidate_id: 7,
        candidate_created: false,
        candidate_status: 'pending',
        already_adopted: true,
      })),
    })
    const tool = asToolLike(createSkillNominationAdoptTool(client))
    const result = (await tool.execute({ nomination_id: 'nom-1', content: 'x' })) as string
    expect(result).toContain('幂等')
    expect(result).toContain('candidate_id=7')
  })

  it('Gateway 不可达 / 门禁拒绝时返回降级提示', async () => {
    const client = makeMockClient({ skillNominationAdopt: vi.fn(async () => null) })
    const tool = asToolLike(createSkillNominationAdoptTool(client))
    const result = (await tool.execute({ nomination_id: 'nom-1', content: 'x' })) as string
    expect(result).toContain('失败')
    expect(result).toContain('门禁')
  })
})
