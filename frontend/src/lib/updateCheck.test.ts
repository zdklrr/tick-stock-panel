// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// useVersion 仅被 useUpdateCheck hook 使用; 打断 react-query 导入链, 单测只测命令式 API
vi.mock('@/lib/useSharedQueries', () => ({
  useVersion: () => ({ data: undefined }),
}))

import { checkForUpdate, compareVersion, fetchLatest, getUpdateState } from './updateCheck'

const CACHE_KEY = 'update_check_cache'

function seedCache(blob: Record<string, unknown>) {
  localStorage.setItem(CACHE_KEY, JSON.stringify(blob))
}

/** 模拟 GitHub Releases API 响应 (tag_name 可空以触发 latest.json 兜底) */
function mockFetchReleases(tagName: string) {
  return vi.fn(async (url: unknown) => {
    const u = String(url)
    if (u.includes('api.github.com')) {
      return { ok: true, json: async () => ({ tag_name: tagName, html_url: 'https://github.com/r/rel/1' }) }
    }
    if (u.includes('latest.json')) {
      return { ok: true, json: async () => ({ tag: tagName, notes_url: 'https://github.com/r/rel/1' }) }
    }
    return { ok: false, json: async () => ({}) }
  })
}

beforeEach(() => {
  localStorage.clear()
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('compareVersion', () => {
  it('按语义版本比较大小', () => {
    expect(compareVersion('0.3.2', '0.3.3')).toBe(-1)
    expect(compareVersion('0.4.0', '0.3.9')).toBe(1)
    expect(compareVersion('1.0.0', '1.0')).toBe(0)
  })

  it('容忍 v 前缀与非法输入 (按 0.0.0 处理)', () => {
    expect(compareVersion('0.3.2', 'v0.3.3')).toBe(-1)
    expect(compareVersion('v1.2.3', '1.2.3')).toBe(0)
    expect(compareVersion('', '0.0.1')).toBe(-1)
  })
})

// v0.3.82 (用户 m46010): 二次开发版彻底停用上游 GitHub 更新检查。
// 本组测试是这次改动的核心回归 —— 无论调用多少次/什么参数, 都不得发出任何网络请求。
describe('上游更新检查已关闭 (v0.3.82)', () => {
  it('checkForUpdate 不发起任何 fetch, 状态为 disabled', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)

    await checkForUpdate('0.3.82')

    expect(fetchMock).not.toHaveBeenCalled()
    expect(getUpdateState().status).toBe('disabled')
    expect(getUpdateState().info).toBeNull()
  })

  it('force 也不发请求 (手动点检查更新同样被拦)', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)

    await checkForUpdate('0.3.82', { force: true })

    expect(fetchMock).not.toHaveBeenCalled()
    expect(getUpdateState().status).toBe('disabled')
  })

  it('已有 24h 缓存也不再回放 found (避免旧缓存亮 NEW 徽标)', async () => {
    seedCache({
      current: '0.3.82', latest: '9.9.9', url: 'https://github.com/r/rel/9',
      found: true, checkedAt: Date.now() - 1000,
    })
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)

    await checkForUpdate('0.3.82')

    expect(fetchMock).not.toHaveBeenCalled()
    expect(getUpdateState().status).toBe('disabled')
    expect(getUpdateState().info).toBeNull()
  })

  it('状态为 disabled 时不会被当作 latest/found 处理', async () => {
    await checkForUpdate('0.3.82')
    expect(getUpdateState().status).not.toBe('found')
    expect(getUpdateState().status).not.toBe('latest')
  })
})

// ===== 以下为「上游更新检查尚未关闭时」的原有逻辑 =====
// v0.3.82 起生产代码不再走这条路 (UPSTREAM_UPDATES_ENABLED=false),
// 但实现原样保留, 单测直接打 fetchLatest / 内部逻辑, 保证将来恢复时不会退化。
describe('fetchLatest (上游抓取逻辑保留)' , () => {
  it('优先取 GitHub API 的 tag_name 与 html_url', async () => {
    vi.stubGlobal('fetch', mockFetchReleases('v0.9.0'))

    const info = await fetchLatest()

    expect(info.latest).toBe('v0.9.0')
    expect(info.url).toBe('https://github.com/r/rel/1')
  })

  it('GitHub API 字段为空时回退 latest.json 清单', async () => {
    const fetchMock = vi.fn(async (url: unknown) => {
      const u = String(url)
      if (u.includes('api.github.com')) {
        return { ok: true, json: async () => ({}) } // tag_name 缺失
      }
      if (u.includes('latest.json')) {
        return { ok: true, json: async () => ({ tag: '1.0.0', notes_url: 'https://github.com/r/notes' }) }
      }
      return { ok: false, json: async () => ({}) }
    })
    vi.stubGlobal('fetch', fetchMock)

    const info = await fetchLatest()

    expect(info.latest).toBe('1.0.0')
    expect(info.url).toBe('https://github.com/r/notes')
  })

  it('两个来源都拿不到版本号时抛错', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, json: async () => ({}) })))

    await expect(fetchLatest()).rejects.toThrow('no release info')
  })
})

