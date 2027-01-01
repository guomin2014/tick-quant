// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, it, vi } from 'vitest'
import { api, type ConceptLeaderCycleAnalysis } from '@/lib/api'
import { ConceptLeader } from './Page'

// Node 25 在 jsdom 下暴露的全局 localStorage 不可靠(无 --localstorage-file 时方法缺失), 用内存实现覆盖
function createMemoryStorage(): Storage {
  const map = new Map<string, string>()
  return {
    get length() { return map.size },
    clear: () => map.clear(),
    getItem: key => map.get(key) ?? null,
    key: index => [...map.keys()][index] ?? null,
    removeItem: key => { map.delete(key) },
    setItem: (key, value) => { map.set(key, String(value)) },
  }
}
Object.defineProperty(globalThis, 'localStorage', {
  value: createMemoryStorage(),
  configurable: true,
})

const days = ['2026-12-01', '2026-12-02', '2026-12-03']

const leaderResult = {
  as_of: '2026-12-03',
  window_start: '2026-12-01',
  day_count: 3,
  trading_days: days,
  tabs: [
    {
      key: 'concept:测试',
      label: '测试',
      kind: 'concept',
      symbols: ['000001.SZ', '000002.SZ', '000003.SZ'],
      appear_days: 3,
      start_date: '2026-12-01',
      recent3: true,
      recent_streak: 7,
    },
  ],
  stocks: {
    '000001.SZ': {
      symbol: '000001.SZ', code: '000001', name: '龙头A',
      cells: [
        { type: '放量', concepts: ['测试'], groups: ['测试'], pct: 0.1 },
        { type: '放量', concepts: ['测试'], groups: ['测试'], pct: 0.1 },
        null,
      ],
      limit_count: 2, max_streak: 2, ret_5d: 0.1, ret_10d: 0.2, ret_20d: 0.3,
    },
    '000002.SZ': {
      symbol: '000002.SZ', code: '000002', name: '辅助B',
      cells: [
        { type: '放量', concepts: ['测试'], groups: ['测试'], pct: 0.1 },
        null,
        0.02,
      ],
      limit_count: 1, max_streak: 1, ret_5d: 0.05, ret_10d: 0.08, ret_20d: 0.1,
    },
    '000003.SZ': {
      symbol: '000003.SZ', code: '000003', name: '杂毛C',
      cells: [
        null,
        { type: '放量', concepts: ['测试'], groups: ['测试'], pct: 0.1 },
        -0.03,
      ],
      limit_count: 1, max_streak: 1, ret_5d: 0.02, ret_10d: 0.03, ret_20d: 0.04,
    },
  },
}

const cycle = {
  found: true,
  fingerprint: 'fp',
  tab_key: 'concept:测试',
  theme: '测试',
  window_end: '2026-12-03',
  as_of: '2026-12-03',
  params: { cycle: { leader_min_boards: 3 } },
  chains: [
    {
      chain: 1,
      status: '进行中',
      stages: [
        {
          chain: 1, stage: 1, leader: '000001.SZ', start: '2026-12-01', end: '2026-12-02',
          peak_boards: 3, peak_date: '2026-12-02', status: '已切换', end_kind: 'broken',
          members: [
            { symbol: '000001.SZ', name: '龙头A', code: '000001', role: 'leader', limit_count: 2, max_boards: 3, ret: 0.2 },
            { symbol: '000002.SZ', name: '辅助B', code: '000002', role: 'aux', limit_count: 1, max_boards: 1, ret: 0.1 },
          ],
        },
        {
          chain: 1, stage: 2, name: '', leader: '000002.SZ', start: '2026-12-03', end: '2026-12-03',
          peak_boards: 2, peak_date: '2026-12-03', status: '进行中', end_kind: 'window_end',
          members: [
            { symbol: '000002.SZ', name: '辅助B', code: '000002', role: 'leader', limit_count: 1, max_boards: 2, ret: 0.1 },
          ],
        },
      ],
    },
  ],
  daily: [
    { date: '2026-12-01', chain: 1, stage: 1, sentiment: '启动', limit_ups: 5, limit_downs: 0, leader: '000001.SZ', leader_name: '龙头A' },
    { date: '2026-12-02', chain: 1, stage: 1, sentiment: '分化', limit_ups: 8, limit_downs: 0, leader: '000001.SZ', leader_name: '龙头A' },
    { date: '2026-12-03', chain: 1, stage: 2, sentiment: '高潮', limit_ups: 12, limit_downs: 1, leader: '000002.SZ', leader_name: '辅助B' },
  ],
  events: [],
  series: {},
} as unknown as ConceptLeaderCycleAnalysis

let host: HTMLDivElement
let root: Root
let client: QueryClient

async function settle() {
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 30)) })
}

const defaultConfig = {
  topN: 10, windowDays: 30, recentDays: 3, leaderDays: 5,
  mappings: [], stockMappings: [], excludedConcepts: [],
  minLimitCount: 0, recentLimitDays: 0,
}

const defaultCycleStored = {
  modes: {}, manualStages: {}, configs: {}, hideMisc: false,
}

async function mount(
  setup?: () => void,
  opts?: {
    backendConfig?: Record<string, unknown> | null
    backendCycleConfig?: Record<string, unknown> | null
  },
) {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  localStorage.clear()
  setup?.()
  vi.spyOn(api, 'conceptLeader').mockResolvedValue(leaderResult as any)
  vi.spyOn(api, 'conceptLeaderConfigGet').mockResolvedValue(
    opts?.backendConfig
      ? { exists: true, config: { ...defaultConfig, ...opts.backendConfig } as any }
      : { exists: false, config: defaultConfig as any },
  )
  vi.spyOn(api, 'conceptLeaderConfigPut').mockImplementation(async cfg => ({ exists: true, config: cfg }))
  vi.spyOn(api, 'conceptLeaderCycleConfigGet').mockResolvedValue(
    opts?.backendCycleConfig
      ? {
          exists: true,
          config: { ...defaultCycleStored, ...opts.backendCycleConfig } as any,
        }
      : { exists: false, config: defaultCycleStored as any },
  )
  vi.spyOn(api, 'conceptLeaderCycleConfigPut').mockImplementation(
    async cfg => ({ exists: true, config: cfg }),
  )
  vi.spyOn(api, 'conceptLeaderCycleGet').mockResolvedValue(cycle)
  vi.spyOn(api, 'conceptLeaderCycleAnalyze').mockResolvedValue(cycle)
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  await act(async () => {
    root.render(<QueryClientProvider client={client}><ConceptLeader /></QueryClientProvider>)
  })
  await settle()
  await settle()
}

afterEach(async () => {
  await act(async () => root?.unmount())
  client?.clear()
  host?.remove()
  vi.restoreAllMocks()
})

it('默认不设置情绪周期: 不请求周期接口, 列表无阶段着色/情绪/龙头标识', async () => {
  await mount()
  const dateHeader = (date: string) =>
    [...host.querySelectorAll<HTMLElement>('th')].find(th => th.textContent?.includes(date))!
  expect(dateHeader('20261201').textContent).not.toContain('（一）')
  expect(dateHeader('20261202').textContent).not.toContain('分化')
  expect(dateHeader('20261201').style.backgroundColor).toBe('')
  expect(host.textContent).not.toContain('阶段一·连板')
  expect(host.textContent).not.toContain('当前周期')
  expect(api.conceptLeaderCycleGet).not.toHaveBeenCalled()
  expect(api.conceptLeaderCycleAnalyze).not.toHaveBeenCalled()
})

it('已启用默认值时, 列表日期列按阶段着色并显示首日标记与每日情绪, 名称旁显示阶段龙分类', async () => {
  await mount(() => {
    localStorage.setItem('concept-leader-cycle-modes', JSON.stringify({ 'concept:测试': 'default' }))
  })
  const dateHeader = (date: string) =>
    [...host.querySelectorAll<HTMLElement>('th')].find(th => th.textContent?.includes(date))!
  const d1 = dateHeader('20261201')
  const d2 = dateHeader('20261202')
  const d3 = dateHeader('20261203')
  expect(d1.textContent).toContain('（一）')
  expect(d2.textContent).toContain('分化')
  expect(d2.querySelector('span.text-amber-600')).toBeTruthy()
  expect(d3.textContent).toContain('（二）')
  // 表头不能透明: 使用不透明 surface 底色 + 阶段色渐变覆盖, 同阶段表头背景一致
  expect(d1.style.backgroundColor).not.toBe('')
  expect(d1.style.backgroundColor).not.toContain('rgba')
  expect(d1.style.backgroundColor).toBe(d2.style.backgroundColor)
  expect(d1.style.backgroundImage).toBe(d2.style.backgroundImage)
  expect(d1.style.backgroundImage).not.toBe(d3.style.backgroundImage)
  // 同一阶段日期列的单元格使用对应阶段背景色
  const firstCellInFirstDate = host.querySelectorAll<HTMLTableCellElement>('tbody tr:first-child td')[6]
  expect(firstCellInFirstDate.style.backgroundColor).toContain('rgba')
  expect(d1.style.backgroundImage).toContain(firstCellInFirstDate.style.backgroundColor)

  expect(host.textContent).toContain('阶段一·连板')
  expect(host.textContent).toContain('阶段一·辅助')
  expect(host.textContent).toContain('阶段二·连板')

  // 最新周期状态展示在「最近连续7天出现」标签后面
  const recentTag = [...host.querySelectorAll<HTMLSpanElement>('span')]
    .find(el => el.textContent?.trim() === '最近连续7天出现')!
  const statusTag = recentTag.nextElementSibling as HTMLElement
  expect(statusTag.textContent?.trim()).toBe('当前周期 阶段二 · 第1天 · 高潮')
  expect(statusTag.title).toContain('2026-12-03')
  expect(statusTag.title).toContain('阶段二')
  expect(statusTag.title).toContain('第1天')
  expect(statusTag.title).toContain('高潮')
})

it('情绪周期按钮打开设置弹窗, 自定义阶段保存后持久化并触发重建', async () => {
  await mount(() => {
    localStorage.setItem('concept-leader-cycle-modes', JSON.stringify({ 'concept:测试': 'default' }))
  })
  const trigger = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.trim() === '情绪周期')!
  await act(async () => trigger.click())

  const dialog = host.querySelector('[role="dialog"]')!
  expect(dialog.getAttribute('aria-labelledby')).toBe('concept-leader-cycle-settings-title')
  expect(dialog.textContent).toContain('情绪周期设置')
  expect(dialog.querySelector('input[value="off"]')).toBeTruthy()
  expect(dialog.querySelector('input[value="default"]')).toBeTruthy()
  expect(dialog.querySelector('input[value="custom"]')).toBeTruthy()
  // 不再直接打开旧的周期明细弹窗
  expect(host.querySelector('#concept-leader-cycle-title')).toBeNull()

  const customRadio = dialog.querySelector<HTMLInputElement>('input[value="custom"]')!
  await act(async () => {
    customRadio.click()
  })
  expect(dialog.querySelector<HTMLInputElement>('input[aria-label="阶段1开始时间"]')!.value).toBe('2026-12-01')
  expect(dialog.querySelector<HTMLInputElement>('input[aria-label="阶段2开始时间"]')!.value).toBe('2026-12-03')

  const save = [...dialog.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.includes('保存并重建'))!
  await act(async () => save.click())
  await settle()

  expect(host.querySelector('#concept-leader-cycle-settings-title')).toBeNull()
  expect(api.conceptLeaderCycleAnalyze).toHaveBeenCalledWith(expect.objectContaining({
    tabKey: 'concept:测试',
    climaxUps: 7,
    extremeUps: 15,
    icePointDowns: 5,
    oscClimaxUps: 7,
    relayMinBoards: 4,
    manualStages: expect.arrayContaining([
      expect.objectContaining({ start: '2026-12-01', end: '2026-12-02' }),
      expect.objectContaining({ start: '2026-12-03', end: '2026-12-03' }),
    ]),
  }))
  const stored = JSON.parse(localStorage.getItem('concept-leader-cycle-manual-stages')!)
  expect(stored['concept:测试']).toHaveLength(2)
  const modes = JSON.parse(localStorage.getItem('concept-leader-cycle-modes')!)
  expect(modes['concept:测试']).toBe('custom')
})

it('设置弹窗选择不设置后保存, 清除配置且不再请求周期接口', async () => {
  await mount(() => {
    localStorage.setItem('concept-leader-cycle-modes', JSON.stringify({ 'concept:测试': 'default' }))
  })
  const trigger = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.trim() === '情绪周期')!
  await act(async () => trigger.click())
  const dialog = host.querySelector('[role="dialog"]')!
  const offRadio = dialog.querySelector<HTMLInputElement>('input[value="off"]')!
  await act(async () => offRadio.click())
  const save = [...dialog.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.trim() === '保存')!
  await act(async () => save.click())
  await settle()

  expect(JSON.parse(localStorage.getItem('concept-leader-cycle-modes') ?? '{}')).toEqual({})
  expect(JSON.parse(localStorage.getItem('concept-leader-cycle-manual-stages') ?? '{}')).toEqual({})
  const callsAfterClear = vi.mocked(api.conceptLeaderCycleGet).mock.calls.length
  await settle()
  expect(vi.mocked(api.conceptLeaderCycleGet).mock.calls.length).toBe(callsAfterClear)
  expect(host.textContent).not.toContain('阶段一·连板')
})

it('点击名称表头筛选打了标签的阶段龙头, 再次点击取消', async () => {
  await mount(() => {
    localStorage.setItem('concept-leader-cycle-modes', JSON.stringify({ 'concept:测试': 'default' }))
  })
  const bodyRows = () => [...host.querySelectorAll('tbody tr')]
  expect(bodyRows()).toHaveLength(3)
  const nameBtn = [...host.querySelectorAll<HTMLButtonElement>('th button')]
    .find(b => b.textContent?.trim() === '名称')!
  expect(nameBtn).toBeTruthy()
  expect(nameBtn.querySelector('svg')).toBeNull()
  await act(async () => nameBtn.click())
  expect(bodyRows()).toHaveLength(2)
  expect(host.textContent).toContain('龙头A')
  expect(host.textContent).toContain('辅助B')
  expect(host.textContent).not.toContain('杂毛C')
  expect(host.textContent).toContain('仅看阶段龙头')
  await act(async () => nameBtn.click())
  expect(bodyRows()).toHaveLength(3)
  expect(host.textContent).toContain('杂毛C')
})

it('设置弹窗修改算法配置后保存, 持久化并按新配置重建', async () => {
  await mount(() => {
    localStorage.setItem('concept-leader-cycle-modes', JSON.stringify({ 'concept:测试': 'default' }))
  })
  const trigger = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.trim() === '情绪周期')!
  await act(async () => trigger.click())
  const dialog = host.querySelector('[role="dialog"]')!
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  const setInput = async (name: string, value: string) => {
    const el = dialog.querySelector<HTMLInputElement>(`input[aria-label="${name}"]`)!
    await act(async () => {
      setter.call(el, value)
      el.dispatchEvent(new Event('input', { bubbles: true }))
    })
  }
  await setInput('高潮涨停家数', '8')
  await setInput('极致涨停家数', '18')
  await setInput('冰点跌停家数', '6')
  await setInput('候选首板/2板日高潮涨停家数', '9')
  await setInput('候选确认连板数', '5')
  const save = [...dialog.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.includes('保存并重建'))!
  await act(async () => save.click())
  await settle()
  expect(api.conceptLeaderCycleAnalyze).toHaveBeenLastCalledWith(expect.objectContaining({
    tabKey: 'concept:测试',
    climaxUps: 8,
    extremeUps: 18,
    icePointDowns: 6,
    oscClimaxUps: 9,
    relayMinBoards: 5,
  }))
  const stored = JSON.parse(localStorage.getItem('concept-leader-cycle-configs')!)
  expect(stored['concept:测试']).toEqual({
    climaxUps: 8,
    extremeUps: 18,
    icePointDowns: 6,
    oscClimaxUps: 9,
    relayMinBoards: 5,
  })
})

it('日期表头提示显示当日涨停/跌停/上涨/下跌家数, 并移除点击筛选提示', async () => {
  await mount(() => {
    localStorage.setItem('concept-leader-cycle-modes', JSON.stringify({ 'concept:测试': 'default' }))
  })
  const dateHeader = (date: string) =>
    [...host.querySelectorAll<HTMLElement>('th')].find(th => th.textContent?.includes(date))!
  const d1 = dateHeader('20261201')
  const d3 = dateHeader('20261203')
  expect(d1.title).toContain('涨停（2家），跌停（0家），涨（2家），跌（0家）')
  expect(d3.title).toContain('涨停（0家），跌停（0家），涨（1家），跌（1家）')
  expect(d1.title).not.toContain('点击筛选当日有涨停或跌停的股票')
  expect(d3.title).not.toContain('点击筛选当日有涨停或跌停的股票')
  // 阶段信息仍保留在提示中
  expect(d1.title).toContain('阶段')
})


it('后端已保存配置时优先使用后端配置并同步回本地缓存', async () => {
  await mount(
    () => {
      localStorage.setItem('concept-leader-config', JSON.stringify({ ...defaultConfig, topN: 5 }))
    },
    {
      backendConfig: {
        topN: 12,
        windowDays: 20,
        recentDays: 4,
        leaderDays: 6,
        minLimitCount: 2,
        recentLimitDays: 5,
        excludedConcepts: ['其他'],
        mappings: [{ from: '算力', to: '机器人' }],
        stockMappings: [{ symbol: '000001.SZ', to: '机器人' }],
      },
    },
  )
  await settle()
  expect(api.conceptLeader).toHaveBeenLastCalledWith(expect.objectContaining({
    topN: 12,
    windowDays: 20,
    recentDays: 4,
    leaderDays: 6,
    excludedConcepts: ['其他'],
    mappings: [{ from: '算力', to: '机器人' }],
    stockMappings: [{ symbol: '000001.SZ', to: '机器人' }],
  }))
  const local = JSON.parse(localStorage.getItem('concept-leader-config')!)
  expect(local.topN).toBe(12)
  expect(local.windowDays).toBe(20)
  expect(local.minLimitCount).toBe(2)
  expect(api.conceptLeaderConfigPut).not.toHaveBeenCalled()
})

it('后端尚无配置时把本地旧配置迁移保存到后端', async () => {
  await mount(() => {
    localStorage.setItem('concept-leader-config', JSON.stringify({
      ...defaultConfig, topN: 15, excludedConcepts: ['旧概念'],
    }))
  })
  await settle()
  expect(api.conceptLeaderConfigPut).toHaveBeenCalledWith(expect.objectContaining({
    topN: 15,
    excludedConcepts: ['旧概念'],
  }))
  expect(api.conceptLeader).toHaveBeenLastCalledWith(expect.objectContaining({ topN: 15 }))
})

it('配置弹窗保存时写入后端并以后端返回值为准; 保存失败不关闭弹窗', async () => {
  await mount()
  await act(async () => {
    host.querySelector<HTMLButtonElement>('button[title="配置"]')!.click()
  })
  const dialog = host.querySelector('[role="dialog"]')!
  expect(dialog.textContent).toContain('概念龙头配置')
  const numberInputs = dialog.querySelectorAll<HTMLInputElement>('input[type="number"]')
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  await act(async () => {
    setter.call(numberInputs[1], '16')
    numberInputs[1].dispatchEvent(new Event('input', { bubbles: true }))
    numberInputs[1].dispatchEvent(new Event('blur', { bubbles: true }))
  })

  vi.mocked(api.conceptLeaderConfigPut).mockRejectedValueOnce(new Error('保存失败测试'))
  const saveBtn = () => [...dialog.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.trim() === '保存')!
  await act(async () => { saveBtn().click() })
  await settle()
  expect(host.querySelector('[role="dialog"]')).toBeTruthy()
  expect(host.querySelector('[role="alert"]')?.textContent).toContain('保存失败测试')

  await act(async () => { saveBtn().click() })
  await settle()
  expect(api.conceptLeaderConfigPut).toHaveBeenLastCalledWith(expect.objectContaining({ topN: 16 }))
  expect(host.querySelector('[role="dialog"]')).toBeNull()
  expect(JSON.parse(localStorage.getItem('concept-leader-config')!).topN).toBe(16)
})


it('后端已保存情绪周期配置时优先使用后端配置并同步回本地缓存', async () => {
  const backendStages = [
    { name: '启动', start: '2026-12-01', end: '2026-12-02', leader: '000001.SZ' },
  ]
  await mount(
    () => {
      localStorage.setItem('concept-leader-cycle-modes', JSON.stringify({ 'concept:测试': 'default' }))
    },
    {
      backendCycleConfig: {
        modes: { 'concept:测试': 'custom' },
        manualStages: { 'concept:测试': backendStages },
        configs: {
          'concept:测试': {
            climaxUps: 9, extremeUps: 20, icePointDowns: 6, oscClimaxUps: 8, relayMinBoards: 5,
          },
        },
        hideMisc: true,
      },
    },
  )
  await settle()
  expect(api.conceptLeaderCycleGet).toHaveBeenCalledWith(expect.objectContaining({
    tabKey: 'concept:测试',
    climaxUps: 9,
    extremeUps: 20,
    icePointDowns: 6,
    oscClimaxUps: 8,
    relayMinBoards: 5,
    manualStages: backendStages,
  }))
  expect(JSON.parse(localStorage.getItem('concept-leader-cycle-modes')!)).toEqual({
    'concept:测试': 'custom',
  })
  expect(JSON.parse(localStorage.getItem('concept-leader-cycle-manual-stages')!)).toEqual({
    'concept:测试': backendStages,
  })
  expect(JSON.parse(localStorage.getItem('concept-leader-cycle-hide-misc')!)).toBe(true)
  expect(api.conceptLeaderCycleConfigPut).not.toHaveBeenCalled()
})

it('后端尚无情绪周期配置时把本地旧配置迁移保存到后端', async () => {
  const stages = [{ name: '自定义', start: '2026-12-01', end: '2026-12-03', leader: '' }]
  await mount(() => {
    localStorage.setItem('concept-leader-cycle-modes', JSON.stringify({ 'concept:测试': 'custom' }))
    localStorage.setItem('concept-leader-cycle-manual-stages', JSON.stringify({ 'concept:测试': stages }))
    localStorage.setItem('concept-leader-cycle-configs', JSON.stringify({
      'concept:测试': { climaxUps: 8, extremeUps: 16, icePointDowns: 4, oscClimaxUps: 6, relayMinBoards: 3 },
    }))
    localStorage.setItem('concept-leader-cycle-hide-misc', 'true')
  })
  await settle()
  expect(api.conceptLeaderCycleConfigPut).toHaveBeenCalledWith({
    modes: { 'concept:测试': 'custom' },
    manualStages: { 'concept:测试': stages },
    configs: {
      'concept:测试': {
        climaxUps: 8, extremeUps: 16, icePointDowns: 4, oscClimaxUps: 6, relayMinBoards: 3,
      },
    },
    hideMisc: true,
  })
})

it('情绪周期设置保存失败不关闭弹窗, 重试成功后写入后端并关闭', async () => {
  await mount(() => {
    localStorage.setItem('concept-leader-cycle-modes', JSON.stringify({ 'concept:测试': 'default' }))
  })
  await settle()
  const trigger = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.trim() === '情绪周期')!
  await act(async () => trigger.click())
  const dialog = host.querySelector('[role="dialog"]')!
  vi.mocked(api.conceptLeaderCycleConfigPut).mockRejectedValueOnce(new Error('周期保存失败测试'))
  const saveBtn = () => [...dialog.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.includes('保存并重建'))!
  await act(async () => saveBtn().click())
  await settle()
  expect(host.querySelector('[role="dialog"]')).toBeTruthy()
  expect(host.querySelector('[role="alert"]')?.textContent).toContain('周期保存失败测试')

  await act(async () => saveBtn().click())
  await settle()
  expect(api.conceptLeaderCycleConfigPut).toHaveBeenLastCalledWith(expect.objectContaining({
    modes: { 'concept:测试': 'default' },
    manualStages: {},
  }))
  expect(host.querySelector('[role="dialog"]')).toBeNull()
})

it('周期明细隐藏杂毛开关持久化到后端并同步本地缓存', async () => {
  await mount(() => {
    localStorage.setItem('concept-leader-cycle-modes', JSON.stringify({ 'concept:测试': 'default' }))
  })
  await settle()
  const trigger = [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.trim() === '情绪周期')!
  await act(async () => trigger.click())
  const settingsDialog = host.querySelector('[role="dialog"]')!
  const detailBtn = [...settingsDialog.querySelectorAll<HTMLButtonElement>('button')]
    .find(b => b.textContent?.includes('查看周期明细'))!
  vi.mocked(api.conceptLeaderCycleGet).mockResolvedValue({
    ...cycle,
    overview: { theme: '测试', stage: '阶段一', status: '进行中', confidence: 0.8 },
  } as any)
  await act(async () => detailBtn.click())
  await settle()
  const card = host.querySelector('#concept-leader-cycle-title')!.closest('[role="dialog"]')!
  const hideLabel = [...card.querySelectorAll('label')]
    .find(l => l.textContent?.includes('隐藏杂毛'))!
  const checkbox = hideLabel.querySelector<HTMLInputElement>('input[type="checkbox"]')!
  expect(checkbox.checked).toBe(false)
  await act(async () => checkbox.click())
  await settle()
  expect(api.conceptLeaderCycleConfigPut).toHaveBeenLastCalledWith(expect.objectContaining({
    hideMisc: true,
  }))
  expect(JSON.parse(localStorage.getItem('concept-leader-cycle-hide-misc')!)).toBe(true)
})
