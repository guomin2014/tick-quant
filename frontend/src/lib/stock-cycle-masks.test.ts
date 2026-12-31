import { expect, it } from 'vitest'
import type { StockConceptCyclesResult } from './api'
import { buildStockCycleRanges, cycleChineseNumber, stockCycleMaskColor, stockCycleStageLabel } from './stock-cycle-masks'

const stage = (patch: Partial<StockConceptCyclesResult['items'][number]['stages'][number]> = {}) => ({
  chain: 1,
  stage: 1,
  name: '',
  leader: null,
  leader_name: '',
  start: '2026-11-13',
  end: '2026-11-19',
  ...patch,
})

it('Chinese stage numbers match the concept leader display', () => {
  expect([1, 2, 9, 10, 12, 21].map(cycleChineseNumber)).toEqual(['一', '二', '九', '十', '十二', '二十一'])
  expect(stockCycleStageLabel({ stage: 3, name: '' })).toBe('三')
  expect(stockCycleStageLabel({ stage: 3, name: '主升' })).toBe('三')
})

it('converts concept cycle stages into colored full-height ranges', () => {
  const result: StockConceptCyclesResult = {
    symbol: '603370.SH',
    items: [{
      concept: '机器人',
      stages: [
        stage({ stage: 1, start: '2026-11-13', end: '2026-11-19' }),
        stage({ stage: 2, name: ' 主升 ', start: '2026-12-09', end: '2026-12-16' }),
      ],
    }],
  }
  const ranges = buildStockCycleRanges(result)
  expect(ranges).toEqual([
    { start: '2026-11-13', end: '2026-11-19', label: '一', color: stockCycleMaskColor(0) },
    { start: '2026-12-09', end: '2026-12-16', label: '二', color: stockCycleMaskColor(1) },
  ])
  expect(ranges[0].color).not.toBe(ranges[1].color)
  expect(ranges[0].color).toBe('rgba(56, 189, 248, 0.16)')
})

it('prefixes the concept name when a stock belongs to multiple limit-up concepts', () => {
  const result: StockConceptCyclesResult = {
    symbol: '600000.SH',
    items: [
      { concept: '机器人', stages: [stage({ stage: 1, start: '2026-11-13', end: '2026-11-19' })] },
      { concept: '算力', stages: [stage({ stage: 2, start: '2026-11-20', end: '2026-11-26' })] },
    ],
  }
  expect(buildStockCycleRanges(result).map(range => range.label)).toEqual(['机器人·一', '算力·二'])
})

it('ignores malformed or reversed stages and accepts empty results', () => {
  expect(buildStockCycleRanges(undefined)).toEqual([])
  expect(buildStockCycleRanges({ symbol: '603370.SH', items: [] })).toEqual([])
  expect(buildStockCycleRanges({
    symbol: '603370.SH',
    items: [{
      concept: '机器人',
      stages: [
        stage({ start: '2026-11-20', end: '2026-11-19' }),
        stage({ start: '', end: '2026-11-19' }),
      ],
    }],
  })).toEqual([])
})
