/**
 * T-526 清单与默认配置契约测试。
 * 版本兼容由 engines.dsh 独占；peers 保留名称/外置，但不再作为逐版硬门。
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { Config } from '../src/index.js'

const pkg = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8')) as {
  version: string
  engines?: Record<string, string>
  peerDependencies?: Record<string, string>
  devDependencies?: Record<string, string>
}
const patchText = readFileSync(new URL('../cordis.patch.yml', import.meta.url), 'utf8')

describe('manifest compatibility policy (T-526)', () => {
  it('版本号 bump 到 0.6.15', () => {
    expect(pkg.version).toBe('0.6.15')
  })

  it('engines.dsh 是当前实测运行版本下界且无上界', () => {
    expect(pkg.engines?.dsh).toBe('>=0.3.0-rc.4')
    expect(pkg.engines?.dsh).not.toMatch(/</)
  })

  it('保留运行时 peer 包名以维持外置与 linked 解析，但范围不再封顶', () => {
    const peers = pkg.peerDependencies ?? {}
    for (const name of ['@deepseek-ai/cordis', '@deepseek-ai/dsh-tools', '@deepseek-ai/dsh-commands']) {
      expect(peers[name], name).toBeTruthy()
      expect(peers[name]).toMatch(/^>=\d/)
      expect(peers[name]).not.toMatch(/</)
    }
  })

  it('devDependencies 锁当前 DSH rc.4 验证基线', () => {
    const dev = pkg.devDependencies ?? {}
    expect(dev['@deepseek-ai/cordis']).toBe('~4.2.1')
    for (const name of ['@deepseek-ai/dsh-commands', '@deepseek-ai/dsh-tools', '@deepseek-ai/dsh-llm']) {
      expect(dev[name], name).toBe('0.3.0-rc.4')
    }
  })
})

describe('cordis.patch.yml 默认配置', () => {
  it('默认 injectMode 是合法值且通过 Config schema 校验', () => {
    const match = /^\s*injectMode:\s*(\S+)\s*$/m.exec(patchText)
    expect(match).not.toBeNull()
    const injectMode = match![1]
    expect(injectMode).toBe('i1i2i3')
    expect(() => Config({ injectMode } as Parameters<typeof Config>[0])).not.toThrow()
    expect(() => Config({ injectMode: 'daily' } as unknown as Parameters<typeof Config>[0])).toThrow()
  })
})
