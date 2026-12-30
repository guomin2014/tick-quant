import type { EChartsOption } from 'echarts'
import type { PriceDistributionPoint } from '@/lib/api'
import type { ChartTheme } from '@/lib/theme'
import { cnToday, klineDateRange } from '@/lib/kline'

export const DISTRIBUTION_GRANULARITIES = [1, 5, 15, 30, 60] as const
export type DistributionGranularity = (typeof DISTRIBUTION_GRANULARITIES)[number]

export const DISTRIBUTION_PRESETS = [
  { key: 'week', label: '本周' },
  { key: 'month', label: '本月' },
  { key: 'quarter', label: '三个月' },
] as const
export type DistributionPresetKey = (typeof DISTRIBUTION_PRESETS)[number]['key'] | 'custom'

export interface DistributionRange {
  start: string
  end: string
}

export const LOW_COLOR = '#22c55e'
export const HIGH_COLOR = '#ef4444'

/** 本周=周一到今天；本月=1日到今天；三个月=三个自然月前到今天。 */
export function distributionPresetRange(
  key: Exclude<DistributionPresetKey, 'custom'>,
  today = cnToday(),
): DistributionRange {
  if (key === 'week') {
    const [year, month, day] = today.split('-').map(Number)
    const date = new Date(Date.UTC(year, month - 1, day))
    const offset = (date.getUTCDay() + 6) % 7
    date.setUTCDate(date.getUTCDate() - offset)
    return { start: date.toISOString().slice(0, 10), end: today }
  }
  if (key === 'month') return { start: `${today.slice(0, 7)}-01`, end: today }
  return klineDateRange(3, today)
}

type CurveKind = 'low' | 'high'

function curveKeys(kind: CurveKind) {
  return kind === 'low'
    ? { ratio: 'low_ratio' as const, count: 'low_count' as const }
    : { ratio: 'high_ratio' as const, count: 'high_count' as const }
}

/** 仅在有出现的时段中找曲线的最低点与最高点（全零时段不是有效观测值）。 */
export function curveExtremes(
  points: PriceDistributionPoint[],
  kind: CurveKind,
): { min: PriceDistributionPoint; max: PriceDistributionPoint } | null {
  const keys = curveKeys(kind)
  let min: PriceDistributionPoint | null = null
  let max: PriceDistributionPoint | null = null
  for (const point of points) {
    if (point[keys.count] <= 0) continue
    if (!min || point[keys.ratio] < min[keys.ratio]) min = point
    if (!max || point[keys.ratio] > max[keys.ratio]) max = point
  }
  return min && max ? { min, max } : null
}

function pctValue(point: PriceDistributionPoint, kind: CurveKind): number {
  return Number((point[curveKeys(kind).ratio] * 100).toFixed(2))
}

function buildGuides(points: PriceDistributionPoint[], kind: CurveKind, times: string[]) {
  const extremes = curveExtremes(points, kind)
  if (!extremes || times.length === 0) return { lines: [], marks: [] }
  const curveName = kind === 'low' ? '最低价' : '最高价'
  const ratioKey = curveKeys(kind).ratio
  const samePoint = extremes.min.time === extremes.max.time
    && extremes.min[ratioKey] === extremes.max[ratioKey]
  const entries = samePoint
    ? [{ tag: '峰值/谷值', point: extremes.max }]
    : [{ tag: '峰值', point: extremes.max }, { tag: '谷值', point: extremes.min }]

  const lines: unknown[] = []
  const marks: unknown[] = []
  for (const { tag, point } of entries) {
    const pct = pctValue(point, kind)
    // 虚线同时连接横轴（时间）与纵轴（百分比）
    lines.push(
      [{ coord: [point.time, pct] }, { coord: [point.time, 0] }],
      [{ coord: [point.time, pct] }, { coord: [times[0], pct] }],
    )
    marks.push({
      name: tag,
      coord: [point.time, pct],
      value: pct,
      label: {
        show: true,
        position: 'top',
        distance: 4,
        formatter: `${curveName}${tag} ${point.time} ${pct.toFixed(2)}%`,
      },
    })
  }
  return { lines, marks }
}

export function buildPriceDistributionOption(
  points: PriceDistributionPoint[],
  ct: ChartTheme,
): EChartsOption {
  const times = points.map(point => point.time)
  const lowValues = points.map(point => pctValue(point, 'low'))
  const highValues = points.map(point => pctValue(point, 'high'))
  const maxPct = Math.max(0, ...lowValues, ...highValues)
  const yMax = maxPct <= 0 ? 100 : Math.min(100, Math.max(10, Math.ceil(maxPct * 1.15 / 10) * 10))

  const buildSeries = (kind: CurveKind, name: string, color: string, values: number[]): any => {
    const guides = buildGuides(points, kind, times)
    return {
      name,
      type: 'line',
      data: values,
      smooth: 0.2,
      showSymbol: false,
      connectNulls: true,
      lineStyle: { color, width: 2 },
      itemStyle: { color },
      emphasis: { focus: 'series' },
      markLine: {
        silent: true,
        symbol: ['none', 'none'],
        animation: false,
        lineStyle: { color, type: 'dashed', width: 1, opacity: 0.7 },
        label: { show: false },
        data: guides.lines,
      },
      markPoint: {
        silent: true,
        symbol: 'circle',
        symbolSize: 5,
        itemStyle: { color },
        label: { show: true, color, fontSize: 10, fontWeight: 500 },
        data: guides.marks,
      },
    }
  }

  return {
    animation: false,
    legend: {
      top: 4,
      right: 8,
      itemWidth: 14,
      itemHeight: 8,
      textStyle: { color: ct.text, fontSize: 11 },
      data: ['最低价', '最高价'],
    },
    grid: { left: 56, right: 24, top: 54, bottom: 36 },
    tooltip: {
      trigger: 'axis',
      backgroundColor: ct.tooltipBg,
      borderColor: ct.tooltipBorder,
      textStyle: { color: ct.tooltipText, fontSize: 11 },
      axisPointer: { type: 'line', lineStyle: { color: ct.crosshair } },
      formatter: (params: unknown) => {
        const list = (Array.isArray(params) ? params : [params]) as Array<{
          dataIndex?: number
          seriesName?: string
          color?: string
        }>
        const first = list[0]
        const point = first?.dataIndex != null ? points[first.dataIndex] : undefined
        if (!point) return ''
        // 仅展示图例中当前可见的曲线，隐藏某条曲线后 tooltip 不再出现它的数据。
        const rows = list.flatMap(item => {
          if (item.seriesName !== '最低价' && item.seriesName !== '最高价') return []
          const count = item.seriesName === '最低价' ? point.low_count : point.high_count
          const ratio = item.seriesName === '最低价' ? point.low_ratio : point.high_ratio
          const marker = item.color
            ? `<span style="display:inline-block;margin-right:5px;border-radius:50%;width:8px;height:8px;background-color:${item.color}"></span>`
            : ''
          return [`${marker}${item.seriesName}：${count} 次 (${(ratio * 100).toFixed(2)}%)`]
        })
        if (rows.length === 0) return ''
        return [point.time, ...rows].join('<br/>')
      },
    },
    xAxis: {
      type: 'category',
      boundaryGap: false,
      data: times,
      axisTick: { show: false },
      axisLine: { lineStyle: { color: ct.border } },
      axisLabel: { color: ct.text, fontSize: 10, hideOverlap: true },
    },
    yAxis: {
      type: 'value',
      min: 0,
      max: yMax,
      axisLabel: { color: ct.text, fontSize: 10, formatter: '{value}%' },
      splitLine: { lineStyle: { color: ct.grid } },
    },
    series: [
      buildSeries('low', '最低价', LOW_COLOR, lowValues),
      buildSeries('high', '最高价', HIGH_COLOR, highValues),
    ],
  }
}
