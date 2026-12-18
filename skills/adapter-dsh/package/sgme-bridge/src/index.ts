/**
 * dsh-sgme — SGME 记忆引擎 × DeepSeek Harness 桥接插件
 *
 * 把 SGME 的多 Agent 共享长期记忆能力接入 dsh：
 * - 画像 + 相关记忆首步注入（agent/pre-step 拦截）
 * - memory_search / wiki_search 工具
 * - /sgme 综合检索命令
 * - 每轮对话结束自动入库（session/event turn/end → /v1/append + 触发提炼）
 *
 * 运行时零 Python 依赖，全部通过 HTTP 调 SGME Gateway。
 *
 * 契约来源：sgme/server/routes_memory.py / routes_admin.py（2026-08-14 调研确认）
 */
import Schema from 'schemastery'
import type { ToolDefinition } from '@deepseek-ai/dsh-tools'
import { SgmeClient } from './sgme-client.js'
import { registerTools } from './tools.js'
import { registerContextInjection } from './context.js'
import type { InjectMode } from './context.js'
import { registerSgmeCommand } from './commands.js'
import type { CommandResult, CommandInvocation } from './commands.js'
import { registerSessionSync } from './session-sync.js'
import { registerRulesSection, defaultRulesPath } from './rules.js'
import { registerSkillProtocolSection } from './skill-protocol.js'
import { SgmeEventSubscriber } from './events.js'
import { createHostContract } from './host-contract.js'
import type { HostSurface } from './host-contract.js'

export const name = 'dsh-sgme'

// 依赖声明：tools 是核心必需服务；commands/systemPrompt 改为 ctx.inject 可选子作用域（T-526）
export const inject = ['tools']

// Cordis Context 类型（对齐 dsh-tools / dsh-commands / dsh-system-prompt 实际注册签名）
type Cleanup = () => void
interface HostCommands {
  register: (definition: {
    name: string
    description: string
    handler: (invocation: CommandInvocation) => Promise<CommandResult>
  }) => () => void
}
interface HostSystemPrompt {
  section: (section: {
    name: string
    order: number
    text: string | ((context: Record<string, unknown>) => string)
  }) => () => void
}
interface CordisContext {
  logger: (name: string) => { info: (msg: string) => void; warn: (msg: string) => void }
  effect: (fn: () => void | Cleanup | Promise<void | Cleanup>, label?: string) => unknown
  on: (event: string, handler: (...args: any[]) => any) => () => void
  inject?: (services: string[], callback: (scope: CordisContext) => void) => unknown
  systemPrompt?: HostSystemPrompt
  tools?: { register: (tool: ToolDefinition) => () => void }
  commands?: HostCommands
}

/** 插件配置（由 cordis.yml 的 config 注入，install.py 写入 .env 后 dsh 加载）。 */
export interface Config {
  baseUrl: string
  agentKey: string
  adminKey: string
  agentId: string
  injectMode: InjectMode
  roleInject?: boolean             // 首步自动注入当前激活角色人设（默认 true）
  injectMaxTokens: number
  searchLimit: number
  projectHint?: string             // 项目名提示（用于相关记忆检索，可空）
  rulesPath?: string               // DSH 用户级规则文件（缺省 ~/.dsh/dsg-rules/rules.md）
  syncOnTurnEnd: boolean
  turnBatchSize: number
  evolveEnabled?: boolean          // W4 自进化自动触发（默认 true）
  evolveMinRounds?: number         // 费用门禁：会话消息块下限（默认 5）
  eventSubscribe?: boolean          // 2026-08-18：SGME 事件流订阅（SSE 长连，默认 true）
  eventNotifyTypes?: string[]       // F2（2026-11-05）：注入事件提醒的类型白名单（精确 type 或 前缀_*；缺省 anomaly_warn + care_*）
}

export const Config: Schema<Config> = Schema.object({
  baseUrl: Schema.string().default('http://localhost:9910').description('SGME Gateway 地址（本机部署默认 localhost；SGME 在其他机器请改成对应 IP）'),
  agentKey: Schema.string().default('').description('SGME agent key（/v1/admin/agents/register 签发）'),
  adminKey: Schema.string().default('').description('SGME admin key（触发提炼用）'),
  agentId: Schema.string().default('dsh').description('SGME agent id'),
  injectMode: Schema.union(['i1', 'i2', 'i3', 'i1i2', 'i1i3', 'i2i3', 'i1i2i3']).default('i1i2i3').description('画像注入分层（D21-31：i1 常驻 / i2 信号 / i3 按需，可组合）'),
  roleInject: Schema.boolean().default(true).description('首步自动注入当前激活角色的人设（/v1/admin/care/active-role 非空时；换皮不换芯）'),
  injectMaxTokens: Schema.number().default(800).description('画像注入 token 上限'),
  searchLimit: Schema.number().default(5).description('检索返回条数上限'),
  projectHint: Schema.string().default('').description('项目名提示（用于相关记忆检索，可空；缺省按会话 cwd 目录名推断）'),
  rulesPath: Schema.string().default('').description('DSH 用户级规则文件（缺省 ~/.dsh/dsg-rules/rules.md，注册为 dsg:rules system section）'),
  syncOnTurnEnd: Schema.boolean().default(true).description('是否在 turn/end 时同步入库'),
  turnBatchSize: Schema.number().default(1).description('入库攒批大小（v1=1 即每 turn 即 append）'),
  evolveEnabled: Schema.boolean().default(true).description('自进化自动触发（W4：turn/end 后调 /v1/wiki/evolve/trigger，evolve 侧幂等+费用门禁兜底）'),
  evolveMinRounds: Schema.number().default(5).description('自进化费用门禁：会话消息块下限'),
  eventSubscribe: Schema.boolean().default(true).description('SGME 事件流订阅（SSE 长连，实时接收 care_*/anomaly_warn，注入提醒）'),
  eventNotifyTypes: Schema.array(Schema.string()).default(['anomaly_warn', 'care_*']).description('注入事件提醒的类型白名单（精确 type 或 前缀_*）；memory_updated 默认不提醒（仍可 signal_pull 查看）'),
})

/**
 * 插件入口（Cordis apply）。
 *
 * 拼装 5 类能力：
 * 1. sgmeClient — HTTP 客户端（其他能力共享）
 * 2. tools — memory_search + wiki_search 工具注册（核心，必需）
 * 3. context — 画像首步注入（agent/pre-step 拦截）
 * 4. commands — /sgme 综合检索命令（可选子作用域）
 * 5. systemPrompt + sessionSync — 规则/协议 section 与会话入库
 *
 * T-526 故障隔离：契约自检按面独立降级；SGME 调用失败只 log，绝不阻塞 dsh 主循环。
 */
export function apply(ctx: CordisContext, config: Config): void {
  const logger = ctx.logger('sgme-bridge')
  // 契约摘要同时镜像到 console（info/warn）：DSH 默认可能不把插件 logger.info 输出到终端，
  // 真宿主 smoke 需要稳定可观测的机读标记；其余运行日志仍只走 Cordis logger。
  const contract = createHostContract({
    info: (msg) => {
      logger.info(msg)
      if (msg.startsWith('[dsh-sgme][host-contract]')) console.info(msg)
    },
    warn: (msg) => {
      logger.warn(msg)
      if (msg.startsWith('[dsh-sgme][host-contract]')) console.warn(msg)
    },
  })
  logger.info(
    `SGME bridge loaded: baseUrl=${config.baseUrl} agentId=${config.agentId} mode=${config.injectMode}`,
  )

  // 0. 创建共享 HTTP 客户端
  const client = new SgmeClient({
    baseUrl: config.baseUrl,
    agentKey: config.agentKey,
    adminKey: config.adminKey,
    agentId: config.agentId,
  })

  // 2.5. SGME 事件流订阅（2026-08-18 SSE 长连）：实时接收 care_*/anomaly_warn
  const eventSubscriber = config.eventSubscribe !== false
    ? new SgmeEventSubscriber({
        baseUrl: config.baseUrl,
        agentKey: config.agentKey,
        agentId: config.agentId,
      })
    : null
  if (eventSubscriber) {
    eventSubscriber.start()
    try {
      ctx.effect(() => () => {
        eventSubscriber.stop()
      }, 'sgme-event-subscribe')
      logger.info(`SGME 事件订阅已启动（SSE: ${config.baseUrl}/v1/events/stream`)
    } catch (e) {
      eventSubscriber.stop()
      logger.warn(`[dsh-sgme] 事件订阅清理注册失败（已停止订阅）: ${e instanceof Error ? e.message : String(e)}`)
    }
  }

  /** 把一次性清理函数交给 Cordis effect 托管；失败则立即释放已注册资源并降级该面。 */
  const bindEffect = (surface: HostSurface, target: CordisContext, label: string, cleanup: Cleanup): boolean => {
    try {
      if (typeof target.effect !== 'function') throw new Error('缺少 effect')
      target.effect(() => cleanup, label)
      return true
    } catch (e) {
      try { cleanup() } catch { /* 清理失败不覆盖原始降级原因 */ }
      contract.degrade(surface, e)
      return false
    }
  }

  // 1. 注册工具（核心面，静态 inject=['tools']；方法缺失/注册抛错只降级 tools）
  contract.expect('tools')
  const tools = ctx.tools
  if (contract.probe('tools', { 'tools.register': tools?.register })) {
    const registered = contract.run('tools', () => registerTools({ tools: tools! }, client, config.searchLimit, eventSubscriber))
    if (registered) {
      logger.info(`工具已注册（${registered.count}）：${registered.names.join(', ')}`)
    }
  }

  // 2. 画像首步注入与 session-sync（事件面；handler 内部再包运行期 try/catch）
  const projectHint = config.projectHint
    || (process.env.SGME_PROJECT_HINT ?? '')
  contract.expect('context')
  if (contract.probe('context', { 'ctx.on': ctx.on })) {
    const contextCtx = {
      on: ctx.on,
      logger: { info: logger.info, warn: logger.warn },
    }
    const disposeContext = contract.run('context', () => registerContextInjection(contextCtx, client, {
      injectMode: config.injectMode,
      injectMaxTokens: config.injectMaxTokens,
      ...(config.roleInject !== undefined ? { roleInject: config.roleInject } : {}),
      searchLimit: config.searchLimit,
      eventSubscriber,
      ...(config.eventNotifyTypes ? { eventNotifyTypes: config.eventNotifyTypes } : {}),
      ...(projectHint ? { projectHint } : {}),
    }))
    if (typeof disposeContext === 'function') bindEffect('context', ctx, 'sgme-context-injection', disposeContext)
  }

  contract.expect('session-sync')
  if (contract.probe('session-sync', { 'ctx.on': ctx.on })) {
    const syncCtx = {
      on: ctx.on,
      logger: { info: logger.info, warn: logger.warn },
    }
    const disposeSync = contract.run('session-sync', () => registerSessionSync(syncCtx, client, {
      agentId: config.agentId,
      syncOnTurnEnd: config.syncOnTurnEnd,
      turnBatchSize: config.turnBatchSize,
      ...(config.evolveEnabled !== undefined ? { evolveEnabled: config.evolveEnabled } : {}),
      ...(config.evolveMinRounds !== undefined ? { evolveMinRounds: config.evolveMinRounds } : {}),
    }))
    if (typeof disposeSync === 'function') bindEffect('session-sync', ctx, 'sgme-session-sync', disposeSync)
  }

  const rulesPath = config.rulesPath || defaultRulesPath()

  /** 可选子域：/sgme 命令（Cordis 在 commands 服务可用时激活；缺失时父插件仍 active）。 */
  const attachCommands = (scope: CordisContext): void => {
    contract.expect('commands')
    const commands = scope.commands
    if (!contract.probe('commands', { 'commands.register': commands?.register })) {
      contract.summary()
      return
    }
    try {
      scope.effect(() => () => { contract.reset('commands'); contract.summary() }, 'sgme-contract-commands-reset')
    } catch (e) {
      contract.degrade('commands', e)
    }
    const dispose = contract.run('commands', () => registerSgmeCommand({ commands: commands! }, client, {
      searchLimit: config.searchLimit,
      baseUrl: config.baseUrl,
      agentKeySet: !!config.agentKey,
      adminKeySet: !!config.adminKey,
    }))
    if (typeof dispose === 'function') {
      bindEffect('commands', scope, 'sgme-command', dispose)
    }
    if (contract.snapshot().surfaces.commands.status === 'ok') logger.info('命令已注册：/sgme（status 自检 + 检索）')
    contract.summary()
  }

  /** 可选子域：systemPrompt 两个 section（异步读取/拉取用 subCtx.effect(async) 托管清理）。 */
  const attachSystemPrompt = (scope: CordisContext): void => {
    contract.expect('systemPrompt')
    const systemPrompt = scope.systemPrompt
    if (!contract.probe('systemPrompt', { 'systemPrompt.section': systemPrompt?.section })) {
      contract.summary()
      return
    }
    const promptCtx = { systemPrompt: systemPrompt!, logger: { info: logger.info, warn: logger.warn } }
    // 激活代号：Cordis 卸载时并发 dispose 各 effect（不保证顺序）。reset 清理会置 active=false；
    // 在途的 async section 完成后必须检查 active，已卸载就不再改写 tracker/摘要，并立刻释放迟到 section。
    let active = true
    const disposeAll = (disposers: Cleanup[]): void => {
      for (const dispose of disposers.splice(0).reverse()) {
        try { dispose() } catch (e) {
          logger.warn(`[dsh-sgme] systemPrompt section 清理失败: ${e instanceof Error ? e.message : String(e)}`)
        }
      }
    }
    try {
      scope.effect(() => () => {
        active = false
        contract.reset('systemPrompt')
        contract.summary()
      }, 'sgme-contract-systemPrompt-reset')
      scope.effect(async () => {
        const disposers: Cleanup[] = []
        try {
          const results = await Promise.allSettled([
            registerRulesSection(promptCtx, rulesPath),
            registerSkillProtocolSection(promptCtx, client),
          ])
          for (const result of results) {
            if (result.status === 'fulfilled' && typeof result.value === 'function') disposers.push(result.value)
          }
          if (!active) {
            // 已在异步注册期间卸载：清理已成功注册部分，跳过 ok/degrade/summary（防迟到回调污染状态）
            disposeAll(disposers)
            return () => {}
          }
          const rejected = results.find((result): result is PromiseRejectedResult => result.status === 'rejected')
          if (rejected) contract.degrade('systemPrompt', rejected.reason)
          else contract.ok('systemPrompt')
          contract.summary()
        } catch (e) {
          if (active) {
            // 理论上 allSettled 不抛；兜底保证 async effect 永不向外 reject
            contract.degrade('systemPrompt', e)
            contract.summary()
          }
        }
        return () => {
          active = false
          disposeAll(disposers)
        }
      }, 'sgme-system-prompt-sections')
    } catch (e) {
      active = false
      contract.degrade('systemPrompt', e)
    }
    contract.summary()
  }

  const startOptional = (surface: 'commands' | 'systemPrompt', services: string[], callback: (scope: CordisContext) => void): void => {
    contract.expect(surface)
    if (typeof ctx.inject !== 'function') {
      contract.degrade(surface, new Error('ctx.inject 不可用'))
      contract.summary()
      return
    }
    try {
      ctx.inject(services, callback)
    } catch (e) {
      contract.degrade(surface, e)
    }
    contract.summary()
  }
  startOptional('commands', ['commands'], attachCommands)
  startOptional('systemPrompt', ['systemPrompt'], attachSystemPrompt)

  // 6. 启动连接探测（fire-and-forget，不阻塞插件加载；不可达给出本体安装指引）
  void client.health().then((h) => {
    if (h) {
      logger.info(
        'SGME 连接正常: v' + (h.version ?? '?') + ' llm=' + (h.llm?.model ?? '?') + ' 记忆向量=' + (h.vector?.memory_vectors ?? '?'),
      )
    } else {
      logger.warn(
        '[dsh-sgme] SGME Gateway 不可达（baseUrl=' + config.baseUrl + '）——'
        + '本插件是桥接插件，依赖 SGME 本体（Python 服务 :9910），没有本体是空壳。'
        + '安装指引见 README 前置条件：https://github.com/freehul/sgme',
      )
    }
  }).catch((e) => {
    const msg = e instanceof Error ? e.message : String(e)
    logger.warn('[dsh-sgme] 启动连接探测异常: ' + msg)
  })

  // 7. D-58（2026-11-04）：能力面自检——GET /v1/capabilities，比较 api_compat。
  //    设计 §9.7：不匹配只打日志提示、不阻塞。旧版服务端无该端点 → 按 1.x 继续。
  void client.checkApiCompat().then((c) => {
    if (c.ok) {
      logger.info(
        'SGME 能力面匹配: api_compat=' + c.apiCompat
        + ' schema=v' + (c.schemaVersion ?? '?'),
      )
    } else if (c.reason === 'mismatch') {
      logger.warn(
        '[dsh-sgme] API 兼容族不匹配：服务端 api_compat=' + (c.apiCompat ?? '?')
        + '，适配器支持 ' + c.supported
        + '——请升级适配器或核对 /v1/capabilities（不阻塞，仅提示）',
      )
    } else {
      logger.info(
        '[dsh-sgme] 服务端未提供 /v1/capabilities（旧版 SGME）——按 1.x 语义继续，'
        + '升级 2.0 后自动校验',
      )
    }
  }).catch((e) => {
    const msg = e instanceof Error ? e.message : String(e)
    logger.warn('[dsh-sgme] 能力面自检异常（忽略）: ' + msg)
  })

  contract.summary()
  logger.info('SGME bridge 初始化完成（画像注入 + 工具 + 命令 + 会话同步 + dsg-rules + 连接探测 + 能力自检）')
}