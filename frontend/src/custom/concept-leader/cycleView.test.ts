import { expect, it } from 'vitest'
import type { ConceptLeaderCycleAnalysis } from '@/lib/api'
import {
  buildCycleDecorations,
  chineseNumber,
  cycleStagesToSettings,
  getLatestCycleStatus,
  sentimentColorClass,
  stageBackground,
  stageDisplayName,
} from './cycleView'

const analysis: ConceptLeaderCycleAnalysis = {
  found: true,
  chains: [
    {
      chain: 1,
      status: '进行中',
      stages: [
        {
          chain: 1,
          stage: 1,
          name: '',
          leader: '000001.SZ',
          start: '2026-12-01',
          end: '2026-12-02',
          peak_boards: 3,
          peak_date: '2026-12-02',
          status: '已切换',
          end_kind: 'broken',
          members: [
            { symbol: '000001.SZ', name: '龙头A', code: '000001', role: 'leader', limit_count: 2, max_boards: 3, ret: 0.2 },
            { symbol: '000002.SZ', name: '辅助B', code: '000002', role: 'aux', limit_count: 1, max_boards: 1, ret: 0.1 },
            { symbol: '000003.SZ', name: '杂毛C', code: '000003', role: 'misc', limit_count: 1, max_boards: 1, ret: 0.01 },
          ],
        },
        {
          chain: 1,
          stage: 2,
          name: '主升期',
          leader: '000004.SZ',
          start: '2026-12-03',
          end: '2026-12-03',
          peak_boards: 2,
          peak_date: '2026-12-03',
          status: '进行中',
          end_kind: 'window_end',
          members: [
            { symbol: '000004.SZ', name: '趋势D', code: '000004', role: 'trend', manual_role: 'leader', limit_count: 1, max_boards: 2, ret: 0.15 },
          ],
        },
      ],
    },
  ],
  daily: [
    { date: '2026-12-01', chain: 1, stage: 1, sentiment: '启动', limit_ups: 5, limit_downs: 0, leader: '000001.SZ', leader_name: '龙头A' },
    { date: '2026-12-02', chain: 1, stage: 1, sentiment: '发酵', limit_ups: 8, limit_downs: 0, leader: '000001.SZ', leader_name: '龙头A' },
    { date: '2026-12-03', chain: 1, stage: 2, sentiment: '高潮', limit_ups: 12, limit_downs: 1, leader: '000004.SZ', leader_name: '趋势D' },
  ],
}

it('同一阶段日期列使用相同背景色, 首日标记阶段序号, 其余日期显示情绪', () => {
  const decor = buildCycleDecorations(analysis, ['2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04'])
  const d1 = decor.days.get('2026-12-01')!
  const d2 = decor.days.get('2026-12-02')!
  const d3 = decor.days.get('2026-12-03')!
  expect(d1.isFirstDay).toBe(true)
  expect(d1.marker).toBe('（一）')
  expect(d1.sentiment).toBe('启动')
  expect(d2.isFirstDay).toBe(false)
  expect(d2.sentiment).toBe('发酵')
  expect(d1.background).toBe(d2.background)
  expect(d1.background).not.toBe(d3.background)
  expect(d3.isFirstDay).toBe(true)
  expect(d3.marker).toBe('（二）')
  expect(d3.title).toContain('主升期')
  expect(decor.days.has('2026-12-04')).toBe(false)
})

it('股票名称标识阶段与龙分类, 手动标记优先于算法角色', () => {
  const decor = buildCycleDecorations(analysis, ['2026-12-01', '2026-12-02', '2026-12-03'])
  expect(decor.badges.get('000001.SZ')?.map(b => b.label)).toEqual(['阶段一·连板'])
  expect(decor.badges.get('000002.SZ')?.map(b => b.label)).toEqual(['阶段一·辅助'])
  expect(decor.badges.get('000003.SZ')).toBeUndefined()
  // manual_role=leader 覆盖原 trend, 阶段自定义名称优先
  expect(decor.badges.get('000004.SZ')?.map(b => b.label)).toEqual(['主升期·连板'])
})

it('阶段设置转换、中文序号和阶段名回退保持稳定', () => {
  expect(cycleStagesToSettings(analysis)).toEqual([
    { name: '', start: '2026-12-01', end: '2026-12-02', leader: '000001.SZ' },
    { name: '主升期', start: '2026-12-03', end: '2026-12-03', leader: '000004.SZ' },
  ])
  expect(chineseNumber(1)).toBe('一')
  expect(chineseNumber(10)).toBe('十')
  expect(chineseNumber(12)).toBe('十二')
  expect(chineseNumber(23)).toBe('二十三')
  expect(stageDisplayName({ stage: 1, name: '' })).toBe('阶段一')
  expect(stageDisplayName({ stage: 1, name: ' 启动期 ' })).toBe('启动期')
  expect(stageBackground(0)).toBe(stageBackground(10))
})

it('最新周期状态取最新交易日的阶段与情绪, 无 daily 时回退到最后一个阶段', () => {
  expect(getLatestCycleStatus(null)).toBeNull()
  const latest = getLatestCycleStatus(analysis)!
  expect(latest.date).toBe('2026-12-03')
  expect(latest.stageLabel).toBe('主升期')
  expect(latest.sentiment).toBe('高潮')
  expect(latest.dayNo).toBe(1)
  expect(latest.label).toBe('主升期 · 第1天 · 高潮')
  expect(latest.title).toContain('第1天')
  expect(latest.title).toContain('龙头 趋势D')

  const fallback = getLatestCycleStatus({ ...analysis, daily: [] })!
  expect(fallback.label).toBe('主升期')
  expect(fallback.date).toBe('2026-12-03')
})

it('日期列情绪配色按情绪分类', () => {
  expect(sentimentColorClass('分化')).toContain('amber')
  expect(sentimentColorClass('分歧')).toContain('amber')
  expect(sentimentColorClass('高潮')).toContain('red')
  expect(sentimentColorClass('极致')).toContain('red')
  expect(sentimentColorClass('冰点')).toContain('sky')
  expect(sentimentColorClass('发酵')).toContain('text-secondary')
})
