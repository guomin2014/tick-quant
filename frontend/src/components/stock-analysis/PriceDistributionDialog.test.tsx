// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, type PriceDistributionResponse } from '@/lib/api'
import { cnToday } from '@/lib/kline'
import { PriceDistributionDialog } from './PriceDistributionDialog'
import { distributionPresetRange } from './price-distribution-chart-model'

const chart = vi.hoisted(() => ({
  setOption: vi.fn(),
  resize: vi.fn(),
  dispose: vi.fn(),
}))
vi.mock('echarts', () => ({
  init: () => chart,
  getInstanceByDom: () => chart,
}))

const response: PriceDistributionResponse = {
  symbol: '000001.SZ',
  asset_type: 'stock',
  granularity: 1,
  start: '2026-12-28',
  end: '2026-12-30',
  trading_days: 2,
  dates: ['2026-12-29', '2026-12-30'],
  points: [
    { time: '09:30', low_count: 1, low_ratio: 0.5, high_count: 0, high_ratio: 0 },
    { time: '09:31', low_count: 1, low_ratio: 0.5, high_count: 1, high_ratio: 0.5 },
    { time: '10:00', low_count: 0, low_ratio: 0, high_count: 1, high_ratio: 0.5 },
  ],
}

let host: HTMLDivElement
let root: Root
let client: QueryClient

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

async function flush() {
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })
}

async function renderDialog(onClose = vi.fn()) {
  await act(async () => root.render(
    <QueryClientProvider client={client}>
      <PriceDistributionDialog symbol="000001.SZ" name="平安银行" onClose={onClose} />
    </QueryClientProvider>,
  ))
  await flush()
}

function findButton(label: string) {
  return [...host.querySelectorAll('button')].find(button => button.textContent?.trim() === label)
}

describe('PriceDistributionDialog', () => {
  it('默认按本周+1分钟查询，切换时间范围与粒度会重新请求并渲染图表', async () => {
    const spy = vi.spyOn(api, 'stockPriceDistribution').mockResolvedValue(response)
    await renderDialog()

    const week = distributionPresetRange('week', cnToday())
    expect(spy).toHaveBeenCalledWith('000001.SZ', week.start, week.end, 1)
    expect(host.querySelector('[role="dialog"]')).not.toBeNull()
    expect(host.textContent).toContain('价格正态分布')
    expect(host.textContent).toContain('平安银行')
    expect(host.textContent).toContain('有效交易日：2 天')
    expect(chart.setOption).toHaveBeenCalled()

    await act(async () => findButton('5分钟')!.click())
    await flush()
    expect(spy).toHaveBeenLastCalledWith('000001.SZ', week.start, week.end, 5)

    await act(async () => findButton('本月')!.click())
    await flush()
    const today = cnToday()
    expect(spy).toHaveBeenLastCalledWith('000001.SZ', `${today.slice(0, 7)}-01`, today, 5)
  })

  it('自定义日期区间可展开，空数据与失败状态分别提示', async () => {
    const empty: PriceDistributionResponse = {
      ...response, trading_days: 0, dates: [],
      points: response.points.map(point => ({
        ...point, low_count: 0, low_ratio: 0, high_count: 0, high_ratio: 0,
      })),
    }
    const spy = vi.spyOn(api, 'stockPriceDistribution').mockResolvedValue(empty)
    await renderDialog()

    expect(host.textContent).toContain('所选时间范围内暂无分钟K数据')
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="自定义日期区间"]')!.click())
    expect(host.querySelector('[role="dialog"][aria-label="日期区间选择"]')).not.toBeNull()
    expect(host.querySelector('button[aria-label="自定义日期区间"]')?.getAttribute('aria-expanded')).toBe('true')

    spy.mockRejectedValueOnce(new Error('boom'))
    await act(async () => findButton('本月')!.click())
    await flush()
    expect(host.textContent).toContain('价格分布加载失败')
    expect(findButton('重试')).not.toBeNull()
  })
})
