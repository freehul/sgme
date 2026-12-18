/**
 * T-526 插件入口契约自检与局部降级测试（mock Cordis 上下文）。
 * 可选服务 commands/systemPrompt 通过 ctx.inject 子作用域挂载；任一面失败不拖垮其余能力。
 */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { apply, inject, name } from '../src/index.js'

const baseConfig = {
  baseUrl: 'http://127.0.0.1:1',
  agentKey: 'test',
  adminKey: '',
  agentId: 'dsh',
  injectMode: 'i1i2i3' as const,
  injectMaxTokens: 800,
  searchLimit: 5,
  syncOnTurnEnd: true,
  turnBatchSize: 1,
  eventSubscribe: false,
  roleInject: false,
}

const tempDirs: string[] = []
function makeRulesFile(): string {
  const dir = mkdtempSync(join(tmpdir(), 't526-rules-'))
  tempDirs.push(dir)
  const file = join(dir, 'rules.md')
  writeFileSync(file, '# test rules\nhello', 'utf8')
  return file
}
afterEach(() => {
  vi.unstubAllGlobals()
  for (const dir of tempDirs.splice(0)) rmSync(dir, { recursive: true, force: true })
})

function makeHost(overrides: {
  commandsRegister?: (...args: any[]) => any
  systemPromptSection?: (...args: any[]) => any
  toolsRegister?: (...args: any[]) => any
  inject?: any
  omitInject?: boolean
} = {}) {
  const info: string[] = []
  const warn: string[] = []
  const listeners = new Map<string, (...args: any[]) => any>()
  const registrations = { tools: [] as any[], commands: [] as any[], sections: [] as any[] }
  const logger = () => ({
    info: (m: string) => info.push(String(m)),
    warn: (m: string) => warn.push(String(m)),
  })
  const toolsRegister = overrides.toolsRegister ?? ((tool: any) => { registrations.tools.push(tool); return () => {} })
  const commandsRegister = overrides.commandsRegister ?? ((def: any) => { registrations.commands.push(def); return () => {} })
  const systemPromptSection = overrides.systemPromptSection ?? ((section: any) => { registrations.sections.push(section); return () => {} })
  const host: any = {
    logger,
    effect: vi.fn((fn: () => any) => {
      const ret = fn()
      return ret
    }),
    on: vi.fn((event: string, handler: (...args: any[]) => any) => {
      listeners.set(event, handler)
      return () => { listeners.delete(event) }
    }),
    tools: { register: vi.fn(toolsRegister) },
    commands: { register: vi.fn(commandsRegister) },
    systemPrompt: { section: vi.fn(systemPromptSection) },
    registrations,
    info,
    warn,
    listeners,
  }
  host.inject = overrides.omitInject ? undefined : (overrides.inject ?? vi.fn((deps: string[], cb: (sub: any) => void) => {
    const sub: any = {
      logger: host.logger,
      effect: host.effect,
      on: host.on,
    }
    if (deps.includes('commands')) sub.commands = host.commands
    if (deps.includes('systemPrompt')) sub.systemPrompt = host.systemPrompt
    cb(sub)
    return { dispose: () => {} }
  }))
  if (overrides.omitInject) delete host.inject
  return host
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 30))
const hasSummary = (host: any, state: string) => host.info.concat(host.warn).some((l: string) => l.includes(`[dsh-sgme][host-contract] state=${state}`))

describe('apply 宿主契约自检（mock Cordis）', () => {
  it('只把 tools 作为静态必需依赖，commands/systemPrompt 不再进 inject', () => {
    expect(name).toBe('dsh-sgme')
    expect(inject).toEqual(['tools'])
  })

  it('全绿路径：工具全部注册，commands/systemPrompt 子域激活，摘要最终 state=ok', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
    const host = makeHost()
    expect(() => apply(host, { ...baseConfig, rulesPath: makeRulesFile() } as any)).not.toThrow()
    await flush()
    expect(host.registrations.tools.length).toBe(64)
    expect(host.registrations.commands.length).toBe(1)
    expect(host.registrations.sections.some((s: any) => s.name === 'dsg:rules')).toBe(true)
    expect(host.listeners.has('agent/pre-step')).toBe(true)
    expect(host.listeners.has('session/event')).toBe(true)
    expect(hasSummary(host, 'ok')).toBe(true)
    const okLine = host.info.find((l: string) => l.includes('[dsh-sgme][host-contract] state=ok'))!
    expect(okLine).toContain('ok=tools,commands,systemPrompt,context,session-sync')
    expect(okLine).toContain('degraded=none')
    expect(hasSummary(host, 'degraded')).toBe(false)
    expect(host.info.some((l: string) => l.includes('工具已注册（64）'))).toBe(true)
  })

  it('commands.register 抛错：apply 不抛，工具/systemPrompt 正常，告警含原因', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
    const host = makeHost({ commandsRegister: () => { throw new Error('commands register exploded') } })
    expect(() => apply(host, { ...baseConfig, rulesPath: makeRulesFile() } as any)).not.toThrow()
    await flush()
    expect(host.registrations.tools.length).toBe(64)
    expect(host.registrations.sections.some((s: any) => s.name === 'dsg:rules')).toBe(true)
    expect(host.listeners.has('agent/pre-step')).toBe(true)
    expect(host.warn.some((l: string) => l.includes('surface=commands status=degraded') && l.includes('commands register exploded'))).toBe(true)
    expect(hasSummary(host, 'degraded')).toBe(true)
  })

  it('systemPrompt.section 抛错（异步注册期）：被捕获告警，tools/commands 正常，无 unhandledRejection', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
    const unhandled: unknown[] = []
    const onUnhandled = (reason: unknown) => { unhandled.push(reason) }
    process.on('unhandledRejection', onUnhandled)
    try {
      const host = makeHost({
        systemPromptSection: () => { throw new Error('section exploded') },
      })
      expect(() => apply(host, { ...baseConfig, rulesPath: makeRulesFile() } as any)).not.toThrow()
      await flush()
      expect(host.warn.some((l: string) => l.includes('surface=systemPrompt status=degraded') && l.includes('section exploded'))).toBe(true)
      expect(host.registrations.tools.length).toBe(64)
      expect(host.registrations.commands.length).toBe(1)
      expect(hasSummary(host, 'degraded')).toBe(true)
      expect(unhandled).toEqual([])
    } finally {
      process.off('unhandledRejection', onUnhandled)
    }
  })

  it('tools.register 抛错：apply 不抛，commands/systemPrompt/事件仍注册', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
    const host = makeHost({ toolsRegister: () => { throw new Error('tools exploded') } })
    expect(() => apply(host, { ...baseConfig, rulesPath: makeRulesFile() } as any)).not.toThrow()
    await flush()
    expect(host.warn.some((l: string) => l.includes('surface=tools status=degraded') && l.includes('tools exploded'))).toBe(true)
    expect(host.registrations.commands.length).toBe(1)
    expect(host.listeners.has('agent/pre-step')).toBe(true)
    expect(host.listeners.has('session/event')).toBe(true)
    expect(hasSummary(host, 'degraded')).toBe(true)
  })

  it('ctx.inject 缺失：commands/systemPrompt 明确降级，其余能力正常', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
    const host = makeHost({ omitInject: true })
    expect(() => apply(host, { ...baseConfig } as any)).not.toThrow()
    await flush()
    expect(host.warn.some((l: string) => l.includes('surface=commands status=degraded'))).toBe(true)
    expect(host.warn.some((l: string) => l.includes('surface=systemPrompt status=degraded'))).toBe(true)
    expect(host.registrations.tools.length).toBe(64)
    expect(host.listeners.has('agent/pre-step')).toBe(true)
    expect(hasSummary(host, 'degraded')).toBe(true)
  })

  it('ctx.inject 从不回调：可选面保持 pending，摘要不误报 ok，tools 仍注册', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
    const host = makeHost({ inject: vi.fn(() => ({ dispose: () => {} })) })
    expect(() => apply(host, { ...baseConfig } as any)).not.toThrow()
    await flush()
    expect(host.registrations.tools.length).toBe(64)
    expect(hasSummary(host, 'ok')).toBe(false)
    const pendingLine = host.info.find((l: string) => l.includes('[dsh-sgme][host-contract] state=pending'))!
    expect(pendingLine).toContain('pending=commands,systemPrompt')
    expect(pendingLine).toContain('degraded=none')
  })
})
