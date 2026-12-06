// @vitest-environment node

import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { createServer, resolveConfig } from 'vite'
import { afterEach, describe, expect, it } from 'vitest'

import {
  createViteConfig,
  resolveAppRevision,
  SMOKE_SAME_ORIGIN_API_ENV,
} from './vite.config'

describe('resolveAppRevision', () => {
  it('prefers the explicitly injected release revision', () => {
    expect(resolveAppRevision({
      explicitRevision: 'release123456',
      checkedOutRevision: 'checkedout123',
      workflowRevision: 'workflow12345',
    })).toBe('release123456')
  })

  it('uses the checked-out revision before the workflow trigger revision', () => {
    expect(resolveAppRevision({
      checkedOutRevision: 'oldtag123456',
      workflowRevision: 'defaultbranch',
    })).toBe('oldtag123456')
  })

  it('falls back when the build has no Git checkout', () => {
    expect(resolveAppRevision({
      workflowRevision: 'workflow12345',
    })).toBe('workflow12345')
    expect(resolveAppRevision({})).toBe('unknown')
  })
})

describe('createViteConfig smoke same-origin API isolation', () => {
  const originalViteApiUrl = process.env.VITE_API_URL
  const tempDirs: string[] = []

  const makeTempRoot = () => {
    const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'dsa-vite-iso-')))
    tempDirs.push(dir)
    return dir
  }

  afterEach(() => {
    if (originalViteApiUrl === undefined) {
      delete process.env.VITE_API_URL
    } else {
      process.env.VITE_API_URL = originalViteApiUrl
    }
    while (tempDirs.length > 0) {
      const dir = tempDirs.pop()!
      fs.rmSync(dir, { recursive: true, force: true })
    }
  })

  it('preserves default envDir and VITE_API_URL loading outside auth smoke mode', async () => {
    const tmpRoot = makeTempRoot()
    fs.writeFileSync(
      path.join(tmpRoot, '.env.local'),
      'VITE_API_URL=https://local-env-file.invalid\n',
      'utf-8',
    )
    delete process.env.VITE_API_URL

    const userConfig = createViteConfig({})
    expect(userConfig.envDir).toBeUndefined()

    const resolved = await resolveConfig(
      {
        root: tmpRoot,
        configFile: false,
        envDir: userConfig.envDir,
        plugins: userConfig.plugins?.filter(
          (plugin) =>
            plugin && typeof plugin === 'object' && 'name' in plugin
            && plugin.name === 'dsa-smoke-same-origin-api',
        ),
      },
      'serve',
    )
    expect(resolved.env.VITE_API_URL).toBe('https://local-env-file.invalid')
  })

  it('ignores .env.local and caller VITE_API_URL in Vite dev transform when smoke same-origin flag is set', async () => {
    const tmpRoot = makeTempRoot()
    fs.writeFileSync(
      path.join(tmpRoot, '.env'),
      'VITE_API_URL=https://dotenv.invalid\n',
      'utf-8',
    )
    fs.writeFileSync(
      path.join(tmpRoot, '.env.local'),
      'VITE_API_URL=https://dotenv-local.invalid\n',
      'utf-8',
    )
    fs.writeFileSync(
      path.join(tmpRoot, 'entry.ts'),
      'export const API_BASE_URL = import.meta.env.VITE_API_URL?.trim() || "";\n',
      'utf-8',
    )

    process.env.VITE_API_URL = 'https://caller-env.invalid'

    const userConfig = createViteConfig({ [SMOKE_SAME_ORIGIN_API_ENV]: 'true' })
    expect(userConfig.envDir).toBe(false)

    const smokePlugins = (userConfig.plugins ?? []).filter(
      (plugin) =>
        plugin && typeof plugin === 'object' && 'name' in plugin
        && plugin.name === 'dsa-smoke-same-origin-api',
    )
    expect(smokePlugins).toHaveLength(1)

    const server = await createServer({
      root: tmpRoot,
      configFile: false,
      envDir: userConfig.envDir,
      define: userConfig.define,
      plugins: smokePlugins,
      server: { middlewareMode: true, watch: null },
    })
    try {
      expect(server.config.env.VITE_API_URL).toBe('')
      const transformed = await server.transformRequest('/entry.ts')
      expect(transformed).not.toBeNull()
      expect(transformed!.code).toContain('"VITE_API_URL": ""')
      expect(transformed!.code).not.toContain('dotenv.invalid')
      expect(transformed!.code).not.toContain('dotenv-local.invalid')
      expect(transformed!.code).not.toContain('caller-env.invalid')
    } finally {
      await server.close()
    }
  })
})
