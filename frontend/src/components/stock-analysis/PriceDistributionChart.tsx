import { useEffect, useMemo, useRef } from 'react'
import * as echarts from 'echarts'
import { useChartTheme } from '@/lib/theme'
import type { PriceDistributionPoint } from '@/lib/api'
import { buildPriceDistributionOption } from './price-distribution-chart-model'

interface Props {
  points: PriceDistributionPoint[]
  granularity: number
  height?: number
}

export function PriceDistributionChart({ points, granularity, height = 420 }: Props) {
  const ct = useChartTheme()
  const containerRef = useRef<HTMLDivElement>(null)
  const option = useMemo(
    () => buildPriceDistributionOption(points, ct),
    [points, ct],
  )

  useEffect(() => {
    const container = containerRef.current
    if (!container) return
    const chart = echarts.init(container, undefined, { renderer: 'canvas' })
    const observer = typeof ResizeObserver === 'undefined'
      ? null
      : new ResizeObserver(() => chart.resize())
    observer?.observe(container)
    return () => {
      observer?.disconnect()
      chart.dispose()
    }
  }, [])

  useEffect(() => {
    const container = containerRef.current
    if (!container) return
    echarts.getInstanceByDom(container)?.setOption(option, { notMerge: true })
  }, [option])

  return (
    <div
      ref={containerRef}
      role="img"
      aria-label={`价格正态分布图（${granularity}分钟）`}
      className="w-full"
      style={{ height }}
    />
  )
}
