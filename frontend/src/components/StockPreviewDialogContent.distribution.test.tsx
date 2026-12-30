// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { QK } from '@/lib/queryKeys'

vi.mock('./StockPanel', () => ({
  StockPanel: ({ symbol }: { symbol: string }) => <div data-testid="mock-panel">{symbol}</div>,
}))
vi.mock('./StockMultiDayIntradayChart', () => ({ StockMultiDayIntradayChart: () => null }))
vi.mock('./StockIntradayChart', () => ({ StockIntradayChart: () => null }))
vi.mock('./monitor/RuleEditor', () => ({ RuleEditor: () => null }))
vi.mock('./StockPreviewSettingsDialog', () => ({ StockPreviewSettingsDialog: () => null }))
vi.mock('./StockPreviewSideControls', () => ({ StockPreviewSideControls: () => null }))
vi.mock('./StockInfoBarCustomizer', () => ({ StockInfoBarCustomizer: () => null }))
vi.mock('@/components/stock-analysis/PriceDistributionDialog', () => ({
  PriceDistributionDialog: ({ symbol, name, onClose }: { symbol: string; name: string; onClose: () => void }) => (
    <div role="dialog" data-testid="mock-price-distribution" data-symbol={symbol} data-name={name}>
      <button type="button" onClick={onClose}>关闭分布弹窗</button>
    </div>
  ),
}))

let host: HTMLDivElement
let root: Root
let client: QueryClient
let onClose: ReturnType<typeof vi.fn>

function stubStorage() {
  const data = new Map<string, string>()
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => { data.set(key, value) },
    removeItem: (key: string) => { data.delete(key) },
    clear: () => { data.clear() },
  })
}

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  stubStorage()
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  onClose = vi.fn()
  client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } })
  client.setQueryData(QK.watchlist, { symbols: [] })
  client.setQueryData(QK.monitorRules, { rules: [] })
  client.setQueryData(QK.customSignals, { signals: [] })
  client.setQueryData(QK.preferences, {})
  client.setQueryData(QK.capabilities, {})
  client.setQueryData(QK.capabilityMatrix, { capabilities: [{ id: 'minute', usable: true }] })
})

afterEach(async () => {
  await act(async () => root.unmount())
  client.clear()
  host.remove()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.resetModules()
})

it('顶栏正态分布图标打开价格分布弹窗，按 ESC 只关闭弹窗不关闭个股详情', async () => {
  const registry = await import('@/extensions/registry')
  registry.finalizeFrontendExtensions(new Set())
  const { StockPreviewDialogContent } = await import('./StockPreviewDialogContent')
  await act(async () => root.render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <StockPreviewDialogContent symbol="600000.SH" name="浦发银行" onClose={onClose} />
      </QueryClientProvider>
    </MemoryRouter>,
  ))

  const entry = host.querySelector<HTMLButtonElement>('button[aria-label="价格正态分布"]')
  expect(entry).not.toBeNull()
  expect(entry!.title).toBe('价格正态分布')
  expect(host.querySelector('[data-testid="mock-price-distribution"]')).toBeNull()

  await act(async () => entry!.click())
  const dialog = host.querySelector('[data-testid="mock-price-distribution"]')
  expect(dialog).not.toBeNull()
  expect(dialog!.getAttribute('data-symbol')).toBe('600000.SH')
  expect(dialog!.getAttribute('data-name')).toBe('浦发银行')

  // 弹窗打开时按 ESC 不关闭个股详情（由弹窗自身处理关闭）
  await act(async () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })))
  expect(onClose).not.toHaveBeenCalled()

  await act(async () => host.querySelector<HTMLButtonElement>('[data-testid="mock-price-distribution"] button')!.click())
  expect(host.querySelector('[data-testid="mock-price-distribution"]')).toBeNull()
  expect(onClose).not.toHaveBeenCalled()
})
