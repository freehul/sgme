/**
 * T-526 真实 Cordis Context 集成测试（非 mock 生命周期）：
 * - 可选服务缺失时父插件仍 active，补上服务后子域激活
 * - 服务撤销/插件卸载时清理注册并重置 tracker
 * - 异步 section 获取未完成时卸载：完成后无迟到注册/泄漏
 * - 单个子域注册抛错不影响父插件与工具注册
 */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Context } from '@deepseek-ai/cordis'
import { apply } from '../src/index.js'
import { SgmeClient } from '../src/sgme-client.js'

const wait = (ms = 30) => new Promise((resolve) => setTimeout(resolve, ms))
const tempDirs: string[] = []
function makeRulesFile(): string {
  const dir = mkdtempSync(join(tmpdir(), 't526-cordis-'))
  tempDirs.push(dir)
  const file = join(dir, 'rules.md')
  writeFileSync(file, '# rules\nhello cordis', 'utf8')
  return file
}
afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  for (const dir of tempDirs.splice(0)) rmSync(dir, { recursive: true, force: true })
})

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

function makeTools() {
  const names: string[] = []
  return {
    names,
    service: {
      register(tool: any) {
        names.push(tool.name)
        let active = true
        return () => {
          if (!active) return
          active = false
          const i = names.indexOf(tool.name)
          if (i >= 0) names.splice(i, 1)
        }
      },
    },
  }
}

function makeCommands(throwOnRegister = false) {
  const defs: any[] = []
  return {
    defs,
    service: {
      register(def: any) {
        if (throwOnRegister) throw new Error('real cordis command exploded')
        defs.push(def)
        let active = true
        return () => {
          if (!active) return
          active = false
          const i = defs.indexOf(def)
          if (i >= 0) defs.splice(i, 1)
        }
      },
    },
  }
}

function makeSystemPrompt() {
  const sections: any[] = []
  return {
    sections,
    service: {
      section(section: any) {
        sections.push(section)
        let active = true
        return () => {
          if (!active) return
          active = false
          const i = sections.indexOf(section)
          if (i >= 0) sections.splice(i, 1)
        }
      },
    },
  }
}

function logLines(ctx: any): string[] {
  const buffer = ctx.logger?.buffer ?? []
  return buffer.map((m: any) => (m.args ?? []).map((a: any) => typeof a === 'string' ? a : String(a)).join(' '))
}

async function makeHarness(options: { commands?: boolean | 'throwing'; systemPrompt?: boolean; rulesPath?: string } = {}) {
  vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('offline') }))
  const ctx = new Context() as any
  const disposers: Array<() => any> = []
  const tools = makeTools()
  disposers.push(ctx.provide('tools', tools.service))
  let commands: ReturnType<typeof makeCommands> | null = null
  if (options.commands) {
    commands = makeCommands(options.commands === 'throwing')
    disposers.push(ctx.provide('commands', commands.service))
  }
  const systemPrompt = options.systemPrompt ? makeSystemPrompt() : null
  if (systemPrompt) disposers.push(ctx.provide('systemPrompt', systemPrompt.service))
  const cfg = { ...baseConfig, rulesPath: options.rulesPath ?? makeRulesFile() }
  const fiber = ctx.plugin({
    name: 'dsh-sgme-t526-test',
    inject: ['tools'],
    apply: (child: any) => apply(child, cfg as any),
  })
  await wait(40)
  return {
    ctx, fiber, tools, commands, systemPrompt, disposers,
    async cleanup() {
      try { await fiber.dispose() } catch { /* already disposed */ }
      for (const dispose of disposers.splice(0).reverse()) {
        try { await dispose() } catch { /* ignore */ }
      }
    },
  }
}

describe('真实 Cordis Context 生命周期（T-526）', () => {
  it('可选服务缺失：父插件 active + tools 注册，摘要 pending 不误报 ok/degraded', async () => {
    const h = await makeHarness()
    try {
      expect(h.tools.names.length).toBe(64)
      const logs = logLines(h.ctx)
      expect(logs.some((l) => l.includes('[dsh-sgme][host-contract] state=pending') && l.includes('ok=tools,context,session-sync') && l.includes('degraded=none') && l.includes('pending=commands,systemPrompt'))).toBe(true)
      expect(logs.some((l) => l.includes('[dsh-sgme][host-contract] state=ok'))).toBe(false)
      expect(logs.some((l) => l.includes('state=degraded'))).toBe(false)
    } finally { await h.cleanup() }
  })

  it('服务后补/撤销/再补：子域激活→清理→重新激活，tracker 随之 ok→pending→ok', async () => {
    const h = await makeHarness()
    try {
      const cmds = makeCommands()
      const disposeCommands = h.ctx.provide('commands', cmds.service)
      await wait(40)
      expect(cmds.defs.length).toBe(1)
      expect(cmds.defs[0].name).toBe('sgme')
      let logs = logLines(h.ctx)
      expect(logs.some((l) => l.includes('[dsh-sgme][host-contract] state=pending') && l.includes('ok=tools,commands,context,session-sync') && l.includes('pending=systemPrompt'))).toBe(true)

      await disposeCommands()
      await wait(40)
      expect(cmds.defs.length).toBe(0)
      logs = logLines(h.ctx)
      expect(logs.some((l) => l.includes('[dsh-sgme][host-contract] state=pending') && l.includes('pending=commands,systemPrompt'))).toBe(true)

      const cmds2 = makeCommands()
      const dispose2 = h.ctx.provide('commands', cmds2.service)
      await wait(40)
      expect(cmds2.defs.length).toBe(1)
      logs = logLines(h.ctx)
      expect(logs.some((l) => l.includes('ok=tools,commands,context,session-sync') && l.includes('pending=systemPrompt'))).toBe(true)
      await dispose2()
    } finally { await h.cleanup() }
  })

  it('全部服务就绪：两个 section + 命令注册，摘要最终稳定 state=ok，卸载后清理', async () => {
    vi.spyOn(SgmeClient.prototype, 'skillColdstart').mockResolvedValue({
      index: { items: [{ content: '# protocol body' }] },
    } as any)
    const h = await makeHarness({ commands: true, systemPrompt: true })
    try {
      expect(h.tools.names.length).toBe(64)
      expect(h.commands!.defs.length).toBe(1)
      expect(h.systemPrompt!.sections.length).toBe(2)
      expect(h.systemPrompt!.sections.some((s) => s.name === 'dsg:rules')).toBe(true)
      expect(h.systemPrompt!.sections.some((s) => typeof s.text === 'string' && s.text.includes('protocol body'))).toBe(true)
      const logs = logLines(h.ctx)
      const okLine = logs.find((l) => l.includes('[dsh-sgme][host-contract] state=ok'))
      expect(okLine).toBeTruthy()
      expect(okLine).toContain('ok=tools,commands,systemPrompt,context,session-sync')
      expect(okLine).toContain('degraded=none')
      expect(okLine).toContain('pending=none')
      expect(logs.some((l) => l.includes('state=degraded'))).toBe(false)
    } finally { await h.cleanup() }
    expect(h.commands!.defs.length).toBe(0)
    expect(h.systemPrompt!.sections.length).toBe(0)
  })

  it('异步 section 拉取未完成时卸载：完成后无迟到注册/泄漏', async () => {
    let release!: (value: any) => void
    const pending = new Promise((resolve) => { release = resolve })
    vi.spyOn(SgmeClient.prototype, 'skillColdstart').mockImplementation(() => pending as any)
    const h = await makeHarness({ commands: true, systemPrompt: true })
    try {
      await wait(30)
      // rules 先完成占 1 个；skill 拉取仍 pending → systemPrompt 保持 pending
      expect(h.systemPrompt!.sections.length).toBe(1)
      const logsBefore = logLines(h.ctx)
      expect(logsBefore.some((l) => l.includes('[dsh-sgme][host-contract] state=ok'))).toBe(false)

      const disposing = h.fiber.dispose()
      await wait(15)
      release({ index: { items: [{ content: '# late protocol' }] } })
      await disposing
      await wait(30)
      // 卸载后既不能留下 rules，也不能留下迟到的协议 section
      expect(h.systemPrompt!.sections.length).toBe(0)
      expect(h.commands!.defs.length).toBe(0)
      // T-526 回归：迟释放不得把已卸载的 systemPrompt 重新标为 ok/degraded
      const logs = logLines(h.ctx)
      expect(logs.some((l) => l.includes('surface=systemPrompt status=ok'))).toBe(false)
      const summaries = logs.filter((l) => l.includes('[dsh-sgme][host-contract] state='))
      const last = summaries[summaries.length - 1]
      expect(last).toBeTruthy()
      expect(last).toContain('state=pending')
      expect(last).toContain('ok=tools,context,session-sync')
      expect(last).toContain('pending=commands,systemPrompt')
      expect(last).toContain('degraded=none')
    } finally { await h.cleanup() }
  })

  it('子域 commands.register 抛错：父插件继续 active，tools 注册，systemPrompt 仍可工作', async () => {
    const h = await makeHarness({ commands: 'throwing', systemPrompt: true })
    try {
      expect(h.tools.names.length).toBe(64)
      expect(h.systemPrompt!.sections.length).toBe(1)
      const logs = logLines(h.ctx)
      expect(logs.some((l) => l.includes('surface=commands status=degraded') && l.includes('real cordis command exploded'))).toBe(true)
      expect(logs.some((l) => l.includes('[dsh-sgme][host-contract] state=degraded'))).toBe(true)
      expect(logs.some((l) => l.includes('surface=systemPrompt status=degraded'))).toBe(false)
    } finally { await h.cleanup() }
  })
})