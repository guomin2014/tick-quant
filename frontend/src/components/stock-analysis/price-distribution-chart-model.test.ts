import { describe, expect, it } from 'vitest'
import type { PriceDistributionPoint } from '@/lib/api'
import type { ChartTheme } from '@/lib/theme'
import {
  buildPriceDistributionOption,
  curveExtremes,
  distributionPresetRange,
} from './price-distribution-chart-model'

const ct = {
  text: '#A1A1AA',
  grid: 'rgba(255,255,255,0.06)',
  border: '#27272A',
  crosshair: 'rgba(255,255,255,0.25)',
  tooltipBg: 'rgba(24,24,27,0.95)',
  tooltipBorder: 'rgba(255,255,255,0.1)',
  tooltipText: '#E4E4E7',
} as ChartTheme

const points: PriceDistributionPoint[] = [
  { time: '09:35', low_count: 1, low_ratio: 0.25, high_count: 0, high_ratio: 0 },
  { time: '10:00', low_count: 2, low_ratio: 0.5, high_count: 1, high_ratio: 0.25 },
  { time: '10:30', low_count: 0, low_ratio: 0, high_count: 3, high_ratio: 0.75 },
]

describe('distributionPresetRange', () => {
  it('本周取周一到今天，本周日仍回到周一', () => {
    expect(distributionPresetRange('week', '2026-12-30')).toEqual({ start: '2026-12-28', end: '2026-12-30' })
    expect(distributionPresetRange('week', '2026-12-27')).toEqual({ start: '2026-12-21', end: '2026-12-27' })
  })

  it('本月从1号开始，三个月按自然月回退并处理月末', () => {
    expect(distributionPresetRange('month', '2026-12-30')).toEqual({ start: '2026-12-01', end: '2026-12-30' })
    expect(distributionPresetRange('quarter', '2026-12-30')).toEqual({ start: '2026-09-30', end: '2026-12-30' })
    expect(distributionPresetRange('quarter', '2026-05-31')).toEqual({ start: '2026-02-28', end: '2026-05-31' })
  })
})

describe('curveExtremes', () => {
  it('只在有出现的时段中取最低点和最高点', () => {
    expect(curveExtremes(points, 'low')).toEqual({ min: points[0], max: points[1] })
    expect(curveExtremes(points, 'high')).toEqual({ min: points[1], max: points[2] })
    expect(curveExtremes([
      { time: '09:35', low_count: 0, low_ratio: 0, high_count: 0, high_ratio: 0 },
    ], 'low')).toBeNull()
  })
})

describe('buildPriceDistributionOption', () => {
  it('生成最低价/最高价两条曲线及虚线极值标注', () => {
    const option = buildPriceDistributionOption(points, ct) as any
    expect(option.xAxis.data).toEqual(['09:35', '10:00', '10:30'])
    expect(option.yAxis.max).toBe(90)
    expect(option.series.map((s: any) => s.name)).toEqual(['最低价', '最高价'])
    expect(option.series[0].data).toEqual([25, 50, 0])
    expect(option.series[1].data).toEqual([0, 25, 75])

    const low = option.series[0]
    expect(low.markLine.lineStyle.type).toBe('dashed')
    // 最低点与最高点各有竖直到横轴、水平到纵轴两条虚线
    expect(low.markLine.data).toHaveLength(4)
    expect(low.markLine.data[0]).toEqual([{ coord: ['10:00', 50] }, { coord: ['10:00', 0] }])
    expect(low.markLine.data[1]).toEqual([{ coord: ['10:00', 50] }, { coord: ['09:35', 50] }])
    expect(low.markPoint.data.map((m: any) => m.label.formatter))
      .toEqual(['最低价峰值 10:00 50.00%', '最低价谷值 09:35 25.00%'])

    const high = option.series[1]
    expect(high.markPoint.data.map((m: any) => m.label.formatter))
      .toEqual(['最高价峰值 10:30 75.00%', '最高价谷值 10:00 25.00%'])
    expect(high.markLine.data[1]).toEqual([{ coord: ['10:30', 75] }, { coord: ['09:35', 75] }])

    const both = option.tooltip.formatter([
      { dataIndex: 1, seriesName: '最低价' },
      { dataIndex: 1, seriesName: '最高价' },
    ])
    expect(both).toContain('最低价：2 次 (50.00%)')
    expect(both).toContain('最高价：1 次 (25.00%)')

    // 图例隐藏最高价后，ECharts 不会把隐藏曲线传入 params，tooltip 只显示最低价。
    const lowOnly = option.tooltip.formatter([{ dataIndex: 1, seriesName: '最低价' }])
    expect(lowOnly).toContain('最低价：2 次 (50.00%)')
    expect(lowOnly).not.toContain('最高价')
    expect(option.tooltip.formatter([])).toBe('')
  })

  it('单一时段同时为峰值/谷值时只画一次标注，全零数据不生成极值线', () => {
    const single = buildPriceDistributionOption([
      { time: '09:35', low_count: 1, low_ratio: 1, high_count: 1, high_ratio: 1 },
    ], ct) as any
    expect(single.series[0].markLine.data).toHaveLength(2)
    expect(single.series[0].markPoint.data[0].label.formatter).toBe('最低价峰值/谷值 09:35 100.00%')

    const zero = buildPriceDistributionOption([
      { time: '09:35', low_count: 0, low_ratio: 0, high_count: 0, high_ratio: 0 },
    ], ct) as any
    expect(zero.yAxis.max).toBe(100)
    expect(zero.series[0].markLine.data).toEqual([])
    expect(zero.series[0].markPoint.data).toEqual([])
  })
})
