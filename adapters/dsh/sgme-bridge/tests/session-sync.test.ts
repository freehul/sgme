/**
 * session-sync.ts 测试 — turn/end 会话入库（v1.1 累积式）。
 *
 * 通过 registerSessionSync 公共 API 测试：
 * - syncOnTurnEnd=false 时不注册
 * - 事件触发时调用 client.append + triggerRefine
 * - 消息累积（user/message + assistant/message + tool/result）
 * - L0 格式化
 * - 容错处理（空消息 / system 消息 / append 失败）
 * - turn 隔离（前 turn 消息不污染后 turn）
 */
import { describe, it, expect, vi } from 'vitest'
import { registerSessionSync } from '../src/session-sync.js'
import type { SgmeClient, AppendResponse, RefineTriggerResponse } from '../src/sgme-client.js'

// ---------- mock 工具 ----------

interface MockCtx {
  on: ReturnType<typeof vi.fn>
  logger: { info: ReturnType<typeof vi.fn>; warn: ReturnType<typeof vi.fn> }
}

function makeMockCtx(): MockCtx & {
  handlerRef: { current: ((...args: unknown[]) => void) | null }
  handlers: Record<string, (...args: unknown[]) => void>
} {
  const handlerRef: { current: ((...args: unknown[]) => void) | null } = { current: null }
  const handlers: Record<string, (...args: unknown[]) => void> = {}
  return {
    handlerRef,
    handlers,
    on: vi.fn((event: string, handler: (...args: unknown[]) => void) => {
      handlers[event] = handler
      if (event === 'session/event') handlerRef.current = handler
      return () => {
        delete handlers[event]
        if (event === 'session/event') handlerRef.current = null
      }
    }),
    logger: {
      info: vi.fn(),
      warn: vi.fn(),
    },
  }
}

function makeMockClient(
  appendImpl?: () => AppendResponse | null,
  refineImpl?: () => RefineTriggerResponse | null,
  evolveImpl?: (() => Promise<{ status: string }>) | (() => { status: string }) | null,
): SgmeClient {
  return {
    append: vi.fn(appendImpl ?? (() => ({
      file_id: 'f1', path: 'raw/sessions/f1.md', status: 'new',
    }))) as unknown as SgmeClient['append'],
    triggerRefine: vi.fn(refineImpl ?? (() => ({
      triggered: 'async', file_id: 'batch', status: 'queued', note: '',
    }))) as unknown as SgmeClient['triggerRefine'],
    evolveTrigger: vi.fn(evolveImpl ?? (() => ({ status: 'done' }))) as unknown as SgmeClient['evolveTrigger'],
  } as unknown as SgmeClient
}

// 等待微任务（让 async handler 完成）
function flushMicrotasks(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0))
}

// 事件工厂（对齐 dsh session.jsonl 真实结构）
function ev(type: string, time: number, data: Record<string, unknown> = {}): Record<string, unknown> {
  return { type, seq: time, time, data }
}

function userMessageEvent(time: number, text: string): Record<string, unknown> {
  return ev('user/message', time, {
    content: [{ type: 'text', text }],
    source: { kind: 'user' },
    role: 'user',
    id: `u-${time}`,
  })
}

function assistantMessageEvent(time: number, text: string, reasoning?: string): Record<string, unknown> {
  const content: Array<Record<string, unknown>> = []
  if (reasoning) content.push({ type: 'reasoning', text: reasoning })
  content.push({ type: 'text', text })
  return ev('assistant/message', time, {
    turn: 1,
    step: 1,
    message: {
      role: 'assistant',
      content,
      source: { kind: 'model', provider: 'deepseek-official', model: 'deepseek-v4-flash' },
      id: `a-${time}`,
    },
    usage: { inputTokens: 100, outputTokens: 20 },
  })
}

function assistantWithToolCallEvent(time: number, callId: string, toolName: string, args: string): Record<string, unknown> {
  return ev('assistant/message', time, {
    turn: 1,
    step: 1,
    message: {
      role: 'assistant',
      content: [
        { type: 'reasoning', text: 'deciding to call tool' },
        { type: 'tool-call', id: callId, name: toolName, arguments: args },
      ],
      source: { kind: 'model' },
      id: `a-${time}`,
    },
  })
}

function toolResultEvent(time: number, callId: string, text: string): Record<string, unknown> {
  return ev('tool/result', time, {
    turn: 1,
    step: 1,
    message: {
      source: { kind: 'tool', callId },
      content: [{
        type: 'tool-result',
        toolCallId: callId,
        content: [{ type: 'text', text }],
      }],
    },
  })
}

function turnStartEvent(time: number, turn: number = 1): Record<string, unknown> {
  return ev('turn/start', time, { turn })
}

function turnEndEvent(time: number, turn: number = 1): Record<string, unknown> {
  return ev('turn/end', time, { turn, reason: { kind: 'completed' } })
}

// ---------- registerSessionSync ----------

describe('registerSessionSync', () => {
  it('syncOnTurnEnd=false 时不注册监听', () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()
    registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: false, turnBatchSize: 1,
    })
    expect(ctx.on).not.toHaveBeenCalled()
    expect(ctx.logger.info).toHaveBeenCalledWith(expect.stringContaining('已禁用'))
  })

  it('syncOnTurnEnd=true 时注册 session/event 监听', () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()
    registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
    })
    expect(ctx.on).toHaveBeenCalledWith('session/event', expect.any(Function))
    expect(ctx.logger.info).toHaveBeenCalledWith(expect.stringContaining('已注册'))
  })

  it('返回 dispose 清理函数', () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()
    const dispose = registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
    })
    expect(typeof dispose).toBe('function')
  })

  it('完整 turn 流程（user + assistant → turn/end）触发 append + triggerRefine', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()

    registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
    })

    // 模拟完整 turn 事件流
    ctx.handlerRef.current!(turnStartEvent(1000))
    ctx.handlerRef.current!(userMessageEvent(1100, '你好'))
    ctx.handlerRef.current!(assistantMessageEvent(1200, '回答', '思考中'))
    ctx.handlerRef.current!(turnEndEvent(2000))

    await flushMicrotasks()

    expect(client.append).toHaveBeenCalledTimes(1)
    expect(client.append).toHaveBeenCalledWith(expect.objectContaining({
      session_key: expect.stringMatching(/^dsh-\d+$/),  // sessionKey 用首条 user 消息 time
      started_at: '1970-01-01T00:00:01.000Z',  // turnStart time=1000ms
      agent_id: 'dsh',
      ended_at: '1970-01-01T00:00:02.000Z',    // turnEnd time=2000ms
    }))
    expect(client.triggerRefine).toHaveBeenCalledWith({ limit: 50 })
  })

  it('累积 user/message + assistant/message + tool/result', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()

    registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
    })

    ctx.handlerRef.current!(turnStartEvent(1000))
    ctx.handlerRef.current!(userMessageEvent(1100, '查询 SGME'))
    ctx.handlerRef.current!(assistantWithToolCallEvent(1200, 'call_00', 'memory_search', '{"query":"SGME"}'))
    ctx.handlerRef.current!(toolResultEvent(1300, 'call_00', '## 1. [memory] SGME 是记忆引擎'))
    ctx.handlerRef.current!(assistantMessageEvent(1400, '已找到 SGME 相关记忆'))
    ctx.handlerRef.current!(turnEndEvent(2000))

    await flushMicrotasks()

    const callArgs = (client.append as ReturnType<typeof vi.fn>).mock.calls[0]![0] as { content: string }
    // user 消息
    expect(callArgs.content).toContain('查询 SGME')
    // assistant 文本消息（应包含两条）
    expect(callArgs.content).toContain('已找到 SGME 相关记忆')
    // tool 结果
    expect(callArgs.content).toContain('## 1. [memory] SGME 是记忆引擎')
    // 不应包含 reasoning 文本
    expect(callArgs.content).not.toContain('deciding to call tool')
  })

  it('append 传 L0 格式 content（user 用 # 前缀，assistant 用 ## 前缀）', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()

    registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
    })

    ctx.handlerRef.current!(turnStartEvent(1000))
    ctx.handlerRef.current!(userMessageEvent(1100, '测试内容'))
    ctx.handlerRef.current!(turnEndEvent(2000))

    await flushMicrotasks()

    const callArgs = (client.append as ReturnType<typeof vi.fn>).mock.calls[0]![0] as { content: string }
    // user 用 # 前缀
    expect(callArgs.content).toMatch(/^# 1970-01-01T00:00:01\.100Z user\n测试内容/m)
  })

  it('turn/start 重置 buffer（前 turn 消息不污染后 turn）', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()

    registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
    })

    // 第一个 turn
    ctx.handlerRef.current!(turnStartEvent(1000))
    ctx.handlerRef.current!(userMessageEvent(1100, 'turn1 消息'))
    ctx.handlerRef.current!(turnEndEvent(2000))

    await flushMicrotasks()

    // 第二个 turn
    ctx.handlerRef.current!(turnStartEvent(3000, 2))
    ctx.handlerRef.current!(userMessageEvent(3100, 'turn2 消息'))
    ctx.handlerRef.current!(turnEndEvent(4000, 2))

    await flushMicrotasks()

    expect(client.append).toHaveBeenCalledTimes(2)
    const secondCallArgs = (client.append as ReturnType<typeof vi.fn>).mock.calls[1]![0] as { content: string }
    expect(secondCallArgs.content).toContain('turn2 消息')
    expect(secondCallArgs.content).not.toContain('turn1 消息')
  })

  it('空内容消息被过滤', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()

    registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
    })

    ctx.handlerRef.current!(turnStartEvent(1000))
    ctx.handlerRef.current!(userMessageEvent(1100, ''))           // 空 user
    ctx.handlerRef.current!(userMessageEvent(1150, '   '))        // 空白 user
    ctx.handlerRef.current!(assistantMessageEvent(1200, '有效内容'))
    ctx.handlerRef.current!(turnEndEvent(2000))

    await flushMicrotasks()

    const callArgs = (client.append as ReturnType<typeof vi.fn>).mock.calls[0]![0] as { content: string }
    expect(callArgs.content).toContain('有效内容')
    // 不应包含空消息块（避免出现 # ... user\n$ 空行）
    expect(callArgs.content.match(/^# .* user\n$/m)).toBeNull()
  })

  it('无有效消息时不调用 append', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()

    registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
    })

    // turn/start 后没有任何消息事件，直接 turn/end
    ctx.handlerRef.current!(turnStartEvent(1000))
    ctx.handlerRef.current!(turnEndEvent(2000))

    await flushMicrotasks()

    expect(client.append).not.toHaveBeenCalled()
  })

  it('append 失败时不调用 triggerRefine', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient(() => null)

    registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
    })

    ctx.handlerRef.current!(turnStartEvent(1000))
    ctx.handlerRef.current!(userMessageEvent(1100, '你好'))
    ctx.handlerRef.current!(turnEndEvent(2000))

    await flushMicrotasks()

    expect(client.append).toHaveBeenCalled()
    expect(client.triggerRefine).not.toHaveBeenCalled()
    expect(ctx.logger.warn).toHaveBeenCalledWith(expect.stringContaining('append 失败'))
  })

  it('未触发 turn/start 时仍能用 turn/end 兜底（用首条消息 ts 作为 startedAt）', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()

    registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
    })

    // 跳过 turn/start，直接 user/message + turn/end
    ctx.handlerRef.current!(userMessageEvent(1100, '你好'))
    ctx.handlerRef.current!(turnEndEvent(2000))

    await flushMicrotasks()

    expect(client.append).toHaveBeenCalledTimes(1)
    // startedAt 兜底为首条消息 ts
    expect(client.append).toHaveBeenCalledWith(expect.objectContaining({
      started_at: '1970-01-01T00:00:01.100Z',
    }))
  })

  it('忽略未识别的事件类型', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()

    registerSessionSync(ctx, client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
    })

    // 发送未识别的事件
    ctx.handlerRef.current!(ev('session/title', 1000, { title: '测试' }))
    ctx.handlerRef.current!(ev('approval/policy', 1100, { kind: 'auto' }))
    ctx.handlerRef.current!(turnStartEvent(1200))
    ctx.handlerRef.current!(userMessageEvent(1300, '有效消息'))
    ctx.handlerRef.current!(turnEndEvent(2000))

    await flushMicrotasks()

    // 未识别事件不影响 turn 流程
    expect(client.append).toHaveBeenCalledTimes(1)
    const callArgs = (client.append as ReturnType<typeof vi.fn>).mock.calls[0]![0] as { content: string }
    expect(callArgs.content).toContain('有效消息')
  })
})

// ---------- 自进化触发（W4） ----------

describe('session-sync 自进化触发', () => {
  it('turn/end 同步后触发 evolve（默认开启，带 session_key + min_rounds）', async () => {
    const evolve = vi.fn(async () => ({ status: 'done' }))
    const client = makeMockClient(undefined, undefined, evolve) as unknown as SgmeClient
    const ctx = makeMockCtx()
    registerSessionSync(ctx as unknown as Parameters<typeof registerSessionSync>[0], client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
      evolveEnabled: true, evolveMinRounds: 5,
    })
    ctx.handlerRef.current?.(
      ev('user/message', 1000, { content: [{ type: 'text', text: '第一条' }] }),
    )
    ctx.handlerRef.current?.(ev('turn/end', 2000, { turn: 1 }))
    await flushMicrotasks()
    expect(evolve).toHaveBeenCalledWith('dsh-1000', 5)
  })

  it('evolveEnabled=false 时不触发', async () => {
    const evolve = vi.fn(async () => ({ status: 'done' }))
    const client = makeMockClient(undefined, undefined, evolve) as unknown as SgmeClient
    const ctx = makeMockCtx()
    registerSessionSync(ctx as unknown as Parameters<typeof registerSessionSync>[0], client, {
      agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1,
      evolveEnabled: false,
    })
    ctx.handlerRef.current?.(ev('user/message', 1000, { content: [{ type: 'text', text: 'x' }] }))
    ctx.handlerRef.current?.(ev('turn/end', 2000, { turn: 1 }))
    await flushMicrotasks()
    expect(evolve).not.toHaveBeenCalled()
  })
})

// ---------- 2026-11-13：会话身份绑定（避免长驻进程内多会话混写） ----------

describe('session identity（turn/start header）', () => {
  it('header.id 决定 session_key（去掉 session- 前缀）', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()
    registerSessionSync(ctx, client, { agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1 })

    ctx.handlers['turn/start']!({ agent: { session: { header: { id: 'session-abc-123' } } } })
    ctx.handlerRef.current!(turnStartEvent(1000))
    ctx.handlerRef.current!(userMessageEvent(1100, '你好'))
    ctx.handlerRef.current!(turnEndEvent(2000))
    await flushMicrotasks()

    expect(client.append).toHaveBeenCalledTimes(1)
    expect(client.append).toHaveBeenCalledWith(expect.objectContaining({
      session_key: 'dsh-abc-123',
    }))
  })

  it('同一进程切换会话 → session_key 随之切换，不再混写', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()
    registerSessionSync(ctx, client, { agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1 })

    ctx.handlers['turn/start']!({ agent: { session: { header: { id: 'session-s1' } } } })
    ctx.handlerRef.current!(turnStartEvent(1000))
    ctx.handlerRef.current!(userMessageEvent(1100, '第一条'))
    ctx.handlerRef.current!(turnEndEvent(2000))
    await flushMicrotasks()

    ctx.handlers['turn/start']!({ agent: { session: { header: { id: 'session-s2' } } } })
    ctx.handlerRef.current!(turnStartEvent(3000))
    ctx.handlerRef.current!(userMessageEvent(3100, '第二条'))
    ctx.handlerRef.current!(turnEndEvent(4000))
    await flushMicrotasks()

    const calls = (client.append as unknown as { mock: { calls: Array<[Record<string, unknown>]> } }).mock.calls
    expect(calls.map((c) => c[0].session_key)).toEqual(['dsh-s1', 'dsh-s2'])
  })

  it('无 header 时回退到首条消息时间戳（旧行为不回归）', async () => {
    const ctx = makeMockCtx()
    const client = makeMockClient()
    registerSessionSync(ctx, client, { agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1 })

    ctx.handlerRef.current!(turnStartEvent(1000))
    ctx.handlerRef.current!(userMessageEvent(1100, '你好'))
    ctx.handlerRef.current!(turnEndEvent(2000))
    await flushMicrotasks()

    expect(client.append).toHaveBeenCalledWith(expect.objectContaining({
      session_key: expect.stringMatching(/^dsh-\d+$/),
    }))
  })
})

// ---------- T-526 运行期降级保护 ----------

describe('session-sync 运行期降级保护（T-526）', () => {
  it('session/event 负载异常：handler 不抛出、warn 降级，后续有效事件仍可落盘', async () => {
    const client = makeMockClient()
    const ctx = makeMockCtx()
    registerSessionSync(ctx, client, { agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1 })
    const badEvent = new Proxy({ type: 'user/message' }, {
      get(target, prop, receiver) {
        if (prop === 'data') throw new Error('event data shape changed')
        return Reflect.get(target, prop, receiver)
      },
    })
    expect(() => ctx.handlerRef.current!(badEvent as any)).not.toThrow()
    expect(ctx.logger.warn).toHaveBeenCalledWith(expect.stringContaining('[SGME session-sync] 事件处理降级: event data shape changed'))

    ctx.handlerRef.current!(turnStartEvent(1000))
    ctx.handlerRef.current!(userMessageEvent(1100, '仍可记录'))
    ctx.handlerRef.current!(turnEndEvent(2000))
    await flushMicrotasks()
    expect(client.append).toHaveBeenCalledTimes(1)
    const call = (client.append as ReturnType<typeof vi.fn>).mock.calls[0]![0] as { content: string }
    expect(call.content).toContain('仍可记录')
  })

  it('turn/start 身份载荷异常：不向外抛、warn 身份解析降级', () => {
    const client = makeMockClient()
    const ctx = makeMockCtx()
    registerSessionSync(ctx, client, { agentId: 'dsh', syncOnTurnEnd: true, turnBatchSize: 1 })
    const bad = new Proxy({}, {
      get(_target, prop) {
        if (prop === 'agent') throw new Error('identity payload changed')
        return undefined
      },
    })
    expect(() => ctx.handlers['turn/start']!(bad)).not.toThrow()
    expect(ctx.logger.warn).toHaveBeenCalledWith(expect.stringContaining('[SGME session-sync] 会话身份解析降级: identity payload changed'))
  })
})
