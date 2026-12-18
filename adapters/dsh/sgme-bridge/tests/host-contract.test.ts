/**
 * T-526 宿主契约跟踪器：pending → ok / degraded、计数、重置与固定摘要格式。
 */
import { describe, it, expect, vi } from 'vitest'
import { createHostContract, errorMessage, HOST_SURFACES } from '../src/host-contract.js'

function makeLogger() {
  return { info: vi.fn(), warn: vi.fn() }
}

describe('createHostContract', () => {
  it('初始所有契约面均为 pending，摘要标记为 pending', () => {
    const logger = makeLogger()
    const contract = createHostContract(logger)
    const snap = contract.snapshot()
    expect(snap.state).toBe('pending')
    expect(Object.keys(snap.surfaces)).toEqual([...HOST_SURFACES])
    for (const name of HOST_SURFACES) {
      expect(snap.surfaces[name].status).toBe('pending')
      expect(snap.surfaces[name].failures).toBe(0)
    }
    expect(contract.summary()).toEqual(snap)
    expect(logger.info).toHaveBeenCalledWith(
      '[dsh-sgme][host-contract] state=pending ok=none degraded=none pending=tools,commands,systemPrompt,context,session-sync',
    )
  })

  it('probe 发现方法缺失时降级，记录原因与次数', () => {
    const logger = makeLogger()
    const contract = createHostContract(logger)
    expect(contract.probe('commands', { 'commands.register': undefined, 'commands.list': () => {} })).toBe(false)
    const snap = contract.snapshot()
    expect(snap.surfaces.commands.status).toBe('degraded')
    expect(snap.surfaces.commands.reason).toContain('缺少 commands.register')
    expect(snap.surfaces.commands.failures).toBe(1)
    expect(logger.warn).toHaveBeenCalledWith(expect.stringContaining('surface=commands status=degraded'))
  })

  it('probe 发现非函数也降级；方法齐备返回 true 且不改状态', () => {
    const contract = createHostContract(makeLogger())
    expect(contract.probe('tools', { 'tools.register': 'not-a-function' })).toBe(false)
    expect(contract.snapshot().surfaces.tools.status).toBe('degraded')
    const second = createHostContract(makeLogger())
    expect(second.probe('tools', { 'tools.register': () => {} })).toBe(true)
    expect(second.snapshot().surfaces.tools.status).toBe('pending')
  })

  it('run 成功标记 ok；抛错只降级不向外抛并保留错误信息', () => {
    const logger = makeLogger()
    const contract = createHostContract(logger)
    expect(contract.run('tools', () => 42)).toBe(42)
    expect(contract.snapshot().surfaces.tools.status).toBe('ok')
    const failed = contract.run('commands', () => { throw new Error('register exploded') })
    expect(failed).toBeUndefined()
    const snap = contract.snapshot()
    expect(snap.surfaces.commands.status).toBe('degraded')
    expect(snap.surfaces.commands.reason).toBe('register exploded')
    expect(logger.warn).toHaveBeenCalledWith(expect.stringContaining('register exploded'))
  })

  it('重复降级累加失败次数并更新最近原因；ok 可恢复', () => {
    const contract = createHostContract(makeLogger())
    contract.degrade('context', new Error('first'))
    contract.degrade('context', 'second')
    let s = contract.snapshot().surfaces.context
    expect(s.status).toBe('degraded')
    expect(s.failures).toBe(2)
    expect(s.reason).toBe('second')
    contract.ok('context')
    s = contract.snapshot().surfaces.context
    expect(s.status).toBe('ok')
    expect(s.reason).toBeUndefined()
    expect(s.failures).toBe(2)
  })

  it('reset 回到 pending 并清空次数，可重新标 ok（服务替换/子域重载）', () => {
    const contract = createHostContract(makeLogger())
    contract.degrade('commands', new Error('boom'))
    contract.reset('commands')
    let s = contract.snapshot().surfaces.commands
    expect(s.status).toBe('pending')
    expect(s.failures).toBe(0)
    expect(s.reason).toBeUndefined()
    contract.ok('commands')
    expect(contract.snapshot().surfaces.commands.status).toBe('ok')
  })

  it('全部 ok 时 summary 输出固定机读标记（同一行只记一次）', () => {
    const logger = makeLogger()
    const contract = createHostContract(logger)
    for (const name of HOST_SURFACES) contract.ok(name)
    const snap = contract.summary()
    expect(snap.state).toBe('ok')
    const marker = '[dsh-sgme][host-contract] state=ok ok=tools,commands,systemPrompt,context,session-sync degraded=none pending=none'
    expect(logger.info).toHaveBeenLastCalledWith(marker)
    contract.summary()
    expect(logger.info.mock.calls.filter(c => c[0] === marker).length).toBe(1)
  })

  it('有降级时 state=degraded 并带面名与原因', () => {
    const logger = makeLogger()
    const contract = createHostContract(logger)
    contract.ok('tools')
    contract.degrade('commands', new Error('register failed'))
    const snap = contract.summary()
    expect(snap.state).toBe('degraded')
    expect(logger.warn).toHaveBeenLastCalledWith(
      '[dsh-sgme][host-contract] state=degraded ok=tools degraded=commands(register failed) pending=systemPrompt,context,session-sync',
    )
  })

  it('errorMessage 支持 Error/字符串/对象/空值', () => {
    expect(errorMessage(new Error('boom'))).toBe('boom')
    expect(errorMessage('plain')).toBe('plain')
    expect(errorMessage({ code: 500 })).toBe('{"code":500}')
    expect(errorMessage(null)).toBe('null')
    expect(errorMessage(undefined)).toBe('undefined')
  })
})
