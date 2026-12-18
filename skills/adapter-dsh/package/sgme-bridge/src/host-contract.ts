/**
 * T-526 宿主契约自检跟踪器（纯逻辑，不导入任何 DSH/Cordis 运行时值）。
 *
 * 每个契约面独立维护 pending → ok / degraded；异常只降级当前面，
 * 由 index.ts 决定是否继续其余能力。固定摘要格式供真宿主 smoke 检索：
 *   [dsh-sgme][host-contract] state=ok ok=... degraded=none pending=none
 */

export const HOST_SURFACES = ['tools', 'commands', 'systemPrompt', 'context', 'session-sync'] as const
export type HostSurface = (typeof HOST_SURFACES)[number]
export type HostSurfaceStatus = 'pending' | 'ok' | 'degraded'
export type HostContractState = 'ok' | 'degraded' | 'pending'

export interface HostSurfaceState {
  status: HostSurfaceStatus
  reason?: string
  failures: number
}

export interface HostContractSnapshot {
  state: HostContractState
  surfaces: Record<HostSurface, HostSurfaceState>
}

export interface HostContractLogger {
  info: (msg: string) => void
  warn: (msg: string) => void
}

export interface HostContract {
  expect: (surface: HostSurface) => void
  probe: (surface: HostSurface, checks: Record<string, unknown>) => boolean
  run: <T>(surface: HostSurface, action: () => T) => T | undefined
  ok: (surface: HostSurface) => void
  degrade: (surface: HostSurface, error: unknown) => void
  reset: (surface: HostSurface) => void
  snapshot: () => HostContractSnapshot
  summary: () => HostContractSnapshot
}

export function errorMessage(error: unknown): string {
  if (error instanceof Error) return error.message || error.name
  if (typeof error === 'string') return error
  try {
    return JSON.stringify(error) ?? String(error)
  } catch {
    return String(error)
  }
}

const MARKER = '[dsh-sgme][host-contract]'

export function createHostContract(logger: HostContractLogger): HostContract {
  type Internal = { status: HostSurfaceStatus; reason: string | undefined; failures: number }
  const states = Object.fromEntries(
    HOST_SURFACES.map((name) => [name, { status: 'pending', reason: undefined, failures: 0 } as Internal]),
  ) as Record<HostSurface, Internal>
  let lastSummary = ''

  const reset = (surface: HostSurface): void => {
    states[surface].status = 'pending'
    states[surface].reason = undefined
    states[surface].failures = 0
  }

  const ok = (surface: HostSurface): void => {
    const state = states[surface]
    const changed = state.status !== 'ok'
    state.status = 'ok'
    state.reason = undefined
    if (changed) logger.info(`${MARKER} surface=${surface} status=ok`)
  }

  const degrade = (surface: HostSurface, error: unknown): void => {
    const state = states[surface]
    const reason = errorMessage(error)
    const changed = state.status !== 'degraded' || state.reason !== reason
    state.status = 'degraded'
    state.reason = reason
    state.failures += 1
    if (changed) logger.warn(`${MARKER} surface=${surface} status=degraded reason=${reason.replace(/\s+/g, ' ')}`)
  }

  const snapshot = (): HostContractSnapshot => {
    const surfaces = {} as Record<HostSurface, HostSurfaceState>
    for (const name of HOST_SURFACES) {
      const state = states[name]
      surfaces[name] = state.reason === undefined
        ? { status: state.status, failures: state.failures }
        : { status: state.status, reason: state.reason, failures: state.failures }
    }
    const list = Object.values(surfaces)
    const state: HostContractState = list.some((s) => s.status === 'degraded') ? 'degraded'
      : list.every((s) => s.status === 'ok') ? 'ok' : 'pending'
    return { state, surfaces }
  }

  const summary = (): HostContractSnapshot => {
    const snap = snapshot()
    const okNames = HOST_SURFACES.filter((name) => snap.surfaces[name].status === 'ok')
    const pendingNames = HOST_SURFACES.filter((name) => snap.surfaces[name].status === 'pending')
    const degradedParts = HOST_SURFACES
      .filter((name) => snap.surfaces[name].status === 'degraded')
      .map((name) => `${name}(${(snap.surfaces[name].reason ?? '').replace(/\s+/g, ' ')})`)
    const line = `${MARKER} state=${snap.state} ok=${okNames.join(',') || 'none'} degraded=${degradedParts.join('|') || 'none'} pending=${pendingNames.join(',') || 'none'}`
    if (line !== lastSummary) {
      lastSummary = line
      if (snap.state === 'degraded') logger.warn(line)
      else logger.info(line)
    }
    return snap
  }

  return {
    expect: reset,
    probe(surface, checks) {
      for (const [label, value] of Object.entries(checks)) {
        if (typeof value !== 'function') {
          degrade(surface, new Error(`缺少 ${label}`))
          return false
        }
      }
      return true
    },
    run<T>(surface: HostSurface, action: () => T): T | undefined {
      try {
        const result = action()
        ok(surface)
        return result
      } catch (error) {
        degrade(surface, error)
        return undefined
      }
    },
    ok,
    degrade,
    reset,
    snapshot,
    summary,
  }
}
