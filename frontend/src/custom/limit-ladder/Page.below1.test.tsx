// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { QK } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import { DEFAULT_LOW_PRICE_THRESHOLD, isLowPriceStock, LimitUpLadder } from './Page'

vi.mock('@/components/StockPreviewDialog', () => ({
  StockPreviewDialog: () => null,
}))

let host: HTMLDivElement | null = null
let root: ReturnType<typeof createRoot> | null = null
let client: QueryClient | null = null

function stubStorage() {
  const data = new Map<string, string>()
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => { data.set(key, value) },
    removeItem: (key: string) => { data.delete(key) },
    clear: () => { data.clear() },
  })
}

afterEach(async () => {
  if (root) await act(async () => root!.unmount())
  client?.clear()
  root = null
  client = null
  host?.remove()
  host = null
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it('低价股判定按阈值生效，默认阈值为1元', () => {
  expect(DEFAULT_LOW_PRICE_THRESHOLD).toBe(1)
  expect(isLowPriceStock({ close: 0.99 })).toBe(true)
  expect(isLowPriceStock({ close: 1 })).toBe(false)
  expect(isLowPriceStock({ close: 2.5 })).toBe(false)
  expect(isLowPriceStock({ close: 2.5 }, 3)).toBe(true)
  expect(isLowPriceStock({ close: 3 }, 3)).toBe(false)
  expect(isLowPriceStock({ close: 0.5 }, 0)).toBe(true)
  expect(isLowPriceStock({ close: null })).toBe(false)
  expect(isLowPriceStock({ close: undefined })).toBe(false)
})

it('低价股分组位于 ST 后面，默认选中显示，取消选中后隐藏，并可在配置中调整阈值', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  stubStorage()
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(QK.capabilities, {})
  client.setQueryData(QK.preferences, {})
  client.setQueryData(QK.monitorRules, { rules: [] })
  client.setQueryData(QK.extDataSchemaAll, { items: [] })
  client.setQueryData([...QK.limitLadder(undefined), 'ext_hy_ths.所属同花顺行业', 'up', 'chart'], {
    as_of: '2026-12-30',
    tiers: [{ boards: 2, count: 2, stocks: [
      { symbol: '600001.SH', name: '低价测试', close: 0.85, status: 'limit_up', consecutive_limit_ups: 2 },
      { symbol: '600002.SH', name: '正常测试', close: 12.5, status: 'limit_up', consecutive_limit_ups: 2 },
    ] }],
  })
  const scrollTo = vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  try {
    await act(async () => root!.render(
      <QueryClientProvider client={client!}>
        <MemoryRouter initialEntries={['/limit-ladder']}>
          <LimitUpLadder />
        </MemoryRouter>
      </QueryClientProvider>,
    ))

    const buttons = [...host.querySelectorAll('button')]
    const stIndex = buttons.findIndex(button => button.textContent?.trim() === 'ST')
    const belowBtn = buttons.find(button => button.textContent?.trim() === '低价股')
    expect(stIndex).toBeGreaterThanOrEqual(0)
    expect(belowBtn).toBeTruthy()
    expect(buttons.indexOf(belowBtn!)).toBeGreaterThan(stIndex)
    expect(belowBtn!.getAttribute('aria-pressed')).toBe('true')
    expect(belowBtn!.getAttribute('title')).toContain('低于1元')
    expect(host.textContent).toContain('低价测试')
    expect(host.textContent).toContain('正常测试')

    await act(async () => belowBtn!.click())
    expect(belowBtn!.getAttribute('aria-pressed')).toBe('false')
    expect(storage.limitLadderLowPrice.get(true)).toBe(false)
    expect(host.textContent).not.toContain('低价测试')
    expect(host.textContent).toContain('正常测试')

    await act(async () => belowBtn!.click())
    expect(belowBtn!.getAttribute('aria-pressed')).toBe('true')
    expect(storage.limitLadderLowPrice.get(false)).toBe(true)
    expect(host.textContent).toContain('低价测试')

    // 配置中调整低价股阈值，映射到过滤与提示文案
    const settingsBtn = [...host.querySelectorAll('button')].find(button => button.title === '配置')!
    await act(async () => settingsBtn.click())
    const thresholdLabel = [...host.querySelectorAll('label')].find(label => label.textContent?.includes('股价低于'))!
    expect(thresholdLabel).toBeTruthy()
    const thresholdInput = thresholdLabel.querySelector('input')!
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    await act(async () => {
      setValue.call(thresholdInput, '13')
      thresholdInput.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const saveBtn = [...host.querySelectorAll('button')].find(button => button.textContent?.trim() === '保存')!
    await act(async () => saveBtn.click())
    expect((storage.limitLadderExtFields.get({}) as { lowPriceThreshold?: number }).lowPriceThreshold).toBe(13)
    const lowPriceBtn = [...host.querySelectorAll('button')].find(button => button.textContent?.trim() === '低价股')!
    expect(lowPriceBtn.getAttribute('title')).toContain('低于13元')

    await act(async () => lowPriceBtn.click())
    expect(host.textContent).not.toContain('低价测试')
    expect(host.textContent).not.toContain('正常测试')
  } finally {
    scrollTo.mockRestore()
  }
})
