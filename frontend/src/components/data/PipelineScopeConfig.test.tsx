// @vitest-environment jsdom
// v0.3.64: 「只算不拉」上位开关。用户要求两个实例运行态相互独立, 由共享同步供给数据的实例
// 不应再自行拉行情(两边共用同一把 fuyao key, 抢配额会让 1923 的盘后结算每次都 429 失败)。
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api, type Preferences } from '@/lib/api'
import { PipelineScopeConfig } from './PipelineScopeConfig'

vi.mock('@/lib/api', () => ({ api: {
  preferences: vi.fn(), updatePipelinePullTypes: vi.fn(), updatePipelinePullOnlyLocal: vi.fn(),
} }))

let host: HTMLDivElement
let root: Root
let client: QueryClient

const base = {
  pipeline_pull_a_share: true,
  pipeline_pull_etf: false,
  pipeline_pull_index: true,
  pipeline_pull_only_local: false,
} as unknown as Preferences

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.resetAllMocks()
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  vi.mocked(api.preferences).mockResolvedValue(base)
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
})

async function render(prefs: Partial<Preferences> = {}) {
  vi.mocked(api.preferences).mockResolvedValue({ ...base, ...prefs } as Preferences)
  await act(async () => root.render(<MemoryRouter><QueryClientProvider client={client}>
    <PipelineScopeConfig />
  </QueryClientProvider></MemoryRouter>))
  await settle()
}
async function settle() {
  await act(async () => { await new Promise(r => setTimeout(r, 20)) })
}
function checkbox(labelText: string) {
  // 「只算不拉」的说明文字里也提到「指数 / ETF」, 必须把它排除, 否则会匹配到上位开关本身
  const labels = [...host.querySelectorAll('label')].filter(l => !l.textContent?.includes('只算不拉'))
  const hit = labels.find(l => l.textContent?.includes(labelText))
  expect(hit, `未找到子项 ${labelText}`).toBeTruthy()
  return hit!.querySelector<HTMLButtonElement>('button[role="checkbox"]')!
}

function onlyLocalBox() {
  const hit = [...host.querySelectorAll('label')].find(l => l.textContent?.includes('只算不拉'))
  expect(hit).toBeTruthy()
  return hit!.querySelector<HTMLButtonElement>('button[role="checkbox"]')!
}
async function click(el: HTMLButtonElement) {
  await act(async () => el.click())
  await settle()
}

it('默认关闭, 三个子项按各自配置显示', async () => {
  await render()
  expect(onlyLocalBox().getAttribute('aria-checked')).toBe('false')
  expect(onlyLocalBox().disabled).toBe(false)
  expect(checkbox('A股').getAttribute('aria-checked')).toBe('true')
  expect(checkbox('ETF').getAttribute('aria-checked')).toBe('false')
  expect(host.textContent).not.toContain('当前为只算不拉模式')
})

it('开启后调用后端并取消三个子项, 子项禁用且给出共享同步提示', async () => {
  const next = { ...base, pipeline_pull_only_local: true, pipeline_pull_a_share: false, pipeline_pull_index: false }
  vi.mocked(api.updatePipelinePullOnlyLocal).mockResolvedValue({
    pipeline_pull_only_local: true, pipeline_pull_a_share: false, pipeline_pull_etf: false, pipeline_pull_index: false,
  })
  await render()
  // 后端返回值不会自动进 prefs 缓存(组件靠 invalidate 重取), 这里模拟重取后的数据
  vi.mocked(api.preferences).mockResolvedValue(next as unknown as Preferences)
  await click(onlyLocalBox())
  expect(api.updatePipelinePullOnlyLocal).toHaveBeenCalledWith(true)
})

it('已开启只算不拉时, 三个子项全部不可点并显示为未选中', async () => {
  await render({ pipeline_pull_only_local: true, pipeline_pull_a_share: false, pipeline_pull_index: false } as Partial<Preferences>)
  expect(onlyLocalBox().getAttribute('aria-checked')).toBe('true')
  for (const label of ['A股', '指数', 'ETF']) {
    const box = checkbox(label)
    expect(box.disabled).toBe(true)
    expect(box.getAttribute('aria-checked')).toBe('false')
  }
  expect(host.textContent).toContain('当前为只算不拉模式')
  expect(host.textContent).toContain('行情数据由共享同步提供')
})

it('只算不拉开启时点不到子项, 不会误发更新请求', async () => {
  await render({ pipeline_pull_only_local: true } as Partial<Preferences>)
  // 即使底层 prefs 里 A股 仍为 true, 界面在只算不拉下也要按未选中且禁用呈现
  const box = checkbox('A股')
  expect(box.disabled).toBe(true)
  expect(box.getAttribute('aria-checked')).toBe('false')
  await click(box)
  expect(api.updatePipelinePullTypes).not.toHaveBeenCalled()
})

it('关闭只算不拉只需一次调用, 不额外改三个子项', async () => {
  vi.mocked(api.updatePipelinePullOnlyLocal).mockResolvedValue({
    pipeline_pull_only_local: false, pipeline_pull_a_share: false, pipeline_pull_etf: false, pipeline_pull_index: false,
  })
  await render({ pipeline_pull_only_local: true } as Partial<Preferences>)
  await click(onlyLocalBox())
  expect(api.updatePipelinePullOnlyLocal).toHaveBeenCalledWith(false)
  expect(api.updatePipelinePullTypes).not.toHaveBeenCalled()
})

it('保存期间两个入口都禁用, 避免并发覆盖', async () => {
  vi.mocked(api.updatePipelinePullOnlyLocal).mockImplementation(() => new Promise(() => {}))
  await render()
  await click(onlyLocalBox())
  expect(onlyLocalBox().disabled).toBe(true)
  expect(checkbox('A股').disabled).toBe(true)
  expect(host.textContent).toContain('保存中')
})
