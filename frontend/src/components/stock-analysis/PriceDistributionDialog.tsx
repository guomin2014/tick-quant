import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Activity, AlertTriangle, Calendar, Loader2, X } from 'lucide-react'
import { DatePicker } from '@/components/DatePicker'
import { api } from '@/lib/api'
import { cnToday } from '@/lib/kline'
import { QK } from '@/lib/queryKeys'
import { useDialogBackdrop } from '@/lib/useDialogBackdrop'
import { PriceDistributionChart } from './PriceDistributionChart'
import {
  DISTRIBUTION_GRANULARITIES,
  DISTRIBUTION_PRESETS,
  distributionPresetRange,
  type DistributionGranularity,
  type DistributionPresetKey,
  type DistributionRange,
} from './price-distribution-chart-model'

interface Props {
  symbol: string
  name: string
  onClose: () => void
}

export function PriceDistributionDialog({ symbol, name, onClose }: Props) {
  const backdrop = useDialogBackdrop(onClose)
  const today = useMemo(() => cnToday(), [])
  const [preset, setPreset] = useState<DistributionPresetKey>('week')
  const [customRange, setCustomRange] = useState<DistributionRange>(() => distributionPresetRange('week', today))
  const [customOpen, setCustomOpen] = useState(false)
  const [granularity, setGranularity] = useState<DistributionGranularity>(1)
  const rangeMenuRef = useRef<HTMLDivElement>(null)
  const rangeMenuMouseDown = useRef<MouseEvent | null>(null)

  const range = useMemo(
    () => (preset === 'custom' ? customRange : distributionPresetRange(preset, today)),
    [preset, customRange, today],
  )

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      if (customOpen) {
        setCustomOpen(false)
        return
      }
      onClose()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [customOpen, onClose])

  useEffect(() => {
    if (!customOpen) return
    const onMouseDown = (event: MouseEvent) => {
      const target = event.target as Node
      if (rangeMenuMouseDown.current !== event && !rangeMenuRef.current?.contains(target)) {
        setCustomOpen(false)
      }
      rangeMenuMouseDown.current = null
    }
    document.addEventListener('mousedown', onMouseDown)
    return () => document.removeEventListener('mousedown', onMouseDown)
  }, [customOpen])

  const distributionQ = useQuery({
    queryKey: QK.stockPriceDistribution(symbol, range.start, range.end, granularity),
    queryFn: () => api.stockPriceDistribution(symbol, range.start, range.end, granularity),
    enabled: !!symbol && range.start <= range.end,
    staleTime: 60_000,
  })

  const selectPreset = (key: Exclude<DistributionPresetKey, 'custom'>) => {
    setPreset(key)
    setCustomOpen(false)
  }

  const toggleCustom = () => {
    if (!customOpen) {
      setCustomRange(range)
      setPreset('custom')
    }
    setCustomOpen(open => !open)
  }

  const updateCustomRange = (patch: Partial<DistributionRange>) => {
    setCustomRange(previous => ({ ...previous, ...patch }))
    setPreset('custom')
  }

  const data = distributionQ.data
  const hasData = (data?.trading_days ?? 0) > 0
    && (data?.points.some(point => point.low_count > 0 || point.high_count > 0) ?? false)

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-3 backdrop-blur-sm sm:p-4" {...backdrop}>
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="price-distribution-title"
        className="flex max-h-[92vh] w-full max-w-5xl flex-col overflow-hidden rounded-lg border border-border bg-surface shadow-2xl"
        onClick={event => event.stopPropagation()}
      >
        <header className="flex items-center gap-3 border-b border-border/60 px-5 py-3.5">
          <span className="grid h-8 w-8 shrink-0 place-items-center rounded-md border border-sky-400/25 bg-sky-400/10 text-sky-400">
            <Activity className="h-4 w-4" />
          </span>
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <h2 id="price-distribution-title" className="text-sm font-semibold text-foreground">价格正态分布</h2>
              <span className="truncate text-xs text-secondary">{name || symbol}</span>
              <span className="shrink-0 font-mono text-[10px] text-muted">{symbol}</span>
            </div>
            <div className="mt-0.5 text-[10px] text-muted">
              按时间粒度统计每日最低价、最高价首次出现的时段占比
            </div>
          </div>
          <button
            onClick={onClose}
            className="rounded-md p-1.5 text-muted transition-colors hover:bg-elevated hover:text-foreground"
            title="关闭"
          >
            <X className="h-4 w-4" />
          </button>
        </header>

        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border/60 px-5 py-3">
          <div
            ref={rangeMenuRef}
            className="relative flex flex-wrap items-center gap-2"
            onMouseDownCapture={event => {
              // 日历弹层通过 Portal 挂到 body 下，需沿 React 树捕获以区分内外点击。
              if (customOpen) rangeMenuMouseDown.current = event.nativeEvent
            }}
          >
            <span className="text-[11px] text-muted">时间范围</span>
            <div role="group" aria-label="时间范围" className="inline-flex items-center rounded border border-border/60 bg-base/60 p-0.5">
              {DISTRIBUTION_PRESETS.map(item => {
                const active = preset === item.key
                return (
                  <button
                    key={item.key}
                    type="button"
                    aria-pressed={active}
                    onClick={() => selectPreset(item.key)}
                    className={`h-6 shrink-0 whitespace-nowrap rounded px-2.5 text-[11px] transition-colors cursor-pointer ${
                      active
                        ? 'bg-accent/20 text-accent font-medium'
                        : 'text-muted hover:bg-elevated/60 hover:text-secondary'
                    }`}
                  >
                    {item.label}
                  </button>
                )
              })}
            </div>
            <button
              type="button"
              aria-haspopup="dialog"
              aria-expanded={customOpen}
              aria-label="自定义日期区间"
              title="自定义起止日期"
              onClick={toggleCustom}
              className={`inline-flex h-7 items-center gap-1 rounded border px-2 text-[10px] transition-colors ${
                preset === 'custom'
                  ? 'border-accent/40 bg-accent/10 text-accent font-medium'
                  : 'border-border/60 bg-base/60 text-secondary hover:border-border hover:text-foreground'
              }`}
            >
              <Calendar className="h-3 w-3" />
              {preset === 'custom' && <span>{range.start.slice(2)}~{range.end.slice(2)}</span>}
            </button>

            {customOpen && (
              <div
                role="dialog"
                aria-label="日期区间选择"
                className="absolute left-0 top-full z-30 mt-1 w-72 rounded-card border border-border bg-surface p-3 shadow-xl"
              >
                <div className="mb-2 text-[11px] font-medium text-secondary">自定义起止日期</div>
                <div className="flex items-center justify-between gap-1.5">
                  <DatePicker
                    value={customRange.start}
                    onChange={start => updateCustomRange({ start })}
                    max={customRange.end}
                  />
                  <span className="text-[10px] text-muted">~</span>
                  <DatePicker
                    value={customRange.end}
                    onChange={end => updateCustomRange({ end })}
                    min={customRange.start}
                  />
                </div>
              </div>
            )}
          </div>

          <div className="flex items-center gap-2">
            <span className="text-[11px] text-muted">粒度</span>
            <div role="group" aria-label="时间粒度" className="inline-flex items-center rounded border border-border/60 bg-base/60 p-0.5">
              {DISTRIBUTION_GRANULARITIES.map(item => {
                const active = granularity === item
                return (
                  <button
                    key={item}
                    type="button"
                    aria-pressed={active}
                    onClick={() => setGranularity(item)}
                    className={`h-6 shrink-0 whitespace-nowrap rounded px-2.5 text-[11px] transition-colors cursor-pointer ${
                      active
                        ? 'bg-accent/20 text-accent font-medium'
                        : 'text-muted hover:bg-elevated/60 hover:text-secondary'
                    }`}
                  >
                    {item}分钟
                  </button>
                )
              })}
            </div>
          </div>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4 sm:px-5">
          {distributionQ.isLoading ? (
            <div className="flex items-center justify-center py-24">
              <Loader2 className="h-5 w-5 animate-spin text-muted" />
            </div>
          ) : distributionQ.isError ? (
            <div className="flex flex-col items-center justify-center py-20 text-center">
              <AlertTriangle className="h-6 w-6 text-muted/50" />
              <p className="mt-2 text-xs text-muted">价格分布加载失败</p>
              <button
                type="button"
                onClick={() => distributionQ.refetch()}
                className="mt-3 text-xs text-sky-400 hover:text-sky-300"
              >
                重试
              </button>
            </div>
          ) : !hasData ? (
            <div className="flex flex-col items-center justify-center py-20 text-center">
              <AlertTriangle className="h-6 w-6 text-muted/50" />
              <p className="mt-2 text-xs text-muted">所选时间范围内暂无分钟K数据</p>
              <p className="mt-1 text-[10px] text-muted/60">请先在数据页同步该标的分钟K，或调整时间范围。</p>
            </div>
          ) : (
            <>
              <div className="mb-1 flex items-center justify-between text-[10px] text-muted">
                <span>统计区间：{range.start} ~ {range.end}</span>
                <span>有效交易日：{data?.trading_days ?? 0} 天</span>
              </div>
              <PriceDistributionChart
                points={data?.points ?? []}
                granularity={data?.granularity ?? granularity}
                height={420}
              />
              <p className="mt-2 text-[10px] text-muted/70">
                占比 = 该时段出现次数 / 有效交易日数；每日最低价、最高价取当日首次出现的分钟。
              </p>
            </>
          )}
        </div>
      </div>
    </div>
  )
}
