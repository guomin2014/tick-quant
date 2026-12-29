import { useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Activity, Calendar, Loader2, RefreshCw } from 'lucide-react'
import { api, type IndexInstrument, type KlineRow, type MinuteKlineRow } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
// import { useCapabilities } from '@/lib/useSharedQueries'
import type { OHLC } from '@/lib/chart-types'
import { PageHeader } from '@/components/PageHeader'
import { LightweightDaily } from '@/components/charts/LightweightDaily'
import { LightweightIntraday } from '@/components/charts/LightweightIntraday'
import { DatePicker } from '@/components/DatePicker'
import { cnToday, klineDateRange } from '@/lib/kline'
import { BUILTIN_PERIODS, rangePresetsForPeriod } from '@/lib/kline-periods'

function toOHLC(rows: KlineRow[]): OHLC[] {
  return rows
    .filter(r => r?.date != null && r.open != null && r.close != null)
    .map(r => ({
      date: typeof r.date === 'string' ? r.date.slice(0, 10) : String(r.date),
      open: Number(r.open),
      high: Number(r.high),
      low: Number(r.low),
      close: Number(r.close),
      volume: Number(r.volume ?? 0),
      amount: r.amount != null ? Number(r.amount) : undefined,
      ma5: r.ma5 != null ? Number(r.ma5) : null,
      ma10: r.ma10 != null ? Number(r.ma10) : null,
      ma20: r.ma20 != null ? Number(r.ma20) : null,
      ma60: r.ma60 != null ? Number(r.ma60) : null,
      macd_dif: r.macd_dif != null ? Number(r.macd_dif) : null,
      macd_dea: r.macd_dea != null ? Number(r.macd_dea) : null,
      macd_hist: r.macd_hist != null ? Number(r.macd_hist) : null,
      rsi_6: r.rsi_6 != null ? Number(r.rsi_6) : null,
      rsi_14: r.rsi_14 != null ? Number(r.rsi_14) : null,
      rsi_24: r.rsi_24 != null ? Number(r.rsi_24) : null,
      kdj_k: r.kdj_k != null ? Number(r.kdj_k) : null,
      kdj_d: r.kdj_d != null ? Number(r.kdj_d) : null,
      kdj_j: r.kdj_j != null ? Number(r.kdj_j) : null,
      boll_upper: r.boll_upper != null ? Number(r.boll_upper) : null,
      boll_lower: r.boll_lower != null ? Number(r.boll_lower) : null,
    }))
}

function fmtPct(v: number | null | undefined) {
  if (v == null || Number.isNaN(Number(v))) return '--'
  return `${Number(v).toFixed(2)}%`
}

function fmtNum(v: number | null | undefined, digits = 2) {
  if (v == null || Number.isNaN(Number(v))) return '--'
  return Number(v).toFixed(digits)
}

const PINNED_INDEXES = [
  { symbol: '000001.SH', name: '上证指数' },
  { symbol: '399001.SZ', name: '深证成指' },
  { symbol: '399006.SZ', name: '创业板指' },
  { symbol: '000680.SH', name: '科创综指' },
  { symbol: '899050.BJ', name: '北证50' },
]

export function Indices() {
  const qc = useQueryClient()
  const [searchParams, setSearchParams] = useSearchParams()
  const symbolParam = searchParams.get('symbol') ?? ''
  const [selected, setSelected] = useState<string>(symbolParam)
  const [range, setRange] = useState(() => klineDateRange(6))
  const [rangeMenuOpen, setRangeMenuOpen] = useState(false)
  const rangeMenuRef = useRef<HTMLDivElement>(null)
  // DatePicker 弹层经 Portal 挂在 body 下, 不在 rangeMenuRef 内; 用捕获阶段
  // 记录的原生事件识别「区间内按下」, 避免点日期格被误判为点击外部而关闭。
  const rangeMenuMouseDown = useRef<MouseEvent | null>(null)
  const [selectedDate, setSelectedDate] = useState<string | null>(null)
  const [linkedPrice, setLinkedPrice] = useState<number | null>(null)

  // 分时不再以 kline.minute.batch 能力门控: 源挂掉时后端仍能返回本地分区
  // 与快照累积分钟K, 能力只影响实时补拉, 不应隐藏本地数据。
  // const caps = useCapabilities()
  // const hasMinuteCap = !!caps.data?.capabilities?.['kline.minute.batch']

  // 指数标的固定核心四只 (产品契约, 不再提供全指数搜索/浏览)
  const topRows: IndexInstrument[] = PINNED_INDEXES.map(p => ({
    symbol: p.symbol, name: p.name, asset_type: 'index' as const,
  }))

  const selectedSymbol = selected || topRows[0]?.symbol || ''

  useEffect(() => {
    if (symbolParam && symbolParam !== selected) setSelected(symbolParam)
  }, [selected, symbolParam])

  const selectIndex = (symbol: string) => {
    setSelected(symbol)
    setSearchParams({ symbol })
  }

  const quotes = useQuery({
    queryKey: QK.indexQuotes,
    queryFn: () => api.indexQuotes(),
    placeholderData: (prev) => prev,
  })

  const daily = useQuery({
    queryKey: QK.indexDaily(selectedSymbol, range.start, range.end),
    queryFn: () => api.indexDaily(selectedSymbol, 180, range),
    enabled: !!selectedSymbol,
    placeholderData: (prev) => prev,
  })

  const minute = useQuery({
    queryKey: QK.indexMinute(selectedSymbol, selectedDate ?? ''),
    queryFn: () => api.indexMinute(selectedSymbol, selectedDate ?? undefined),
    enabled: !!selectedSymbol && !!selectedDate,
  })

  // 指数日K同步为异步任务: 立即拿 job_id, 轮询进度, 终态后刷新指数查询
  const [syncJobId, setSyncJobId] = useState<string | null>(null)
  const syncJob = useQuery({
    queryKey: QK.pipelineJob(syncJobId ?? ''),
    queryFn: () => api.pipelineJob(syncJobId!),
    enabled: !!syncJobId,
    refetchInterval: (q: any) => {
      const j = q.state.data
      return j && (j.status === 'succeeded' || j.status === 'failed') ? false : 1_000
    },
  })
  const syncDaily = useMutation({
    mutationFn: () => api.syncIndexDaily(365),
    onSuccess: ({ job_id }) => { if (job_id) setSyncJobId(job_id) },
  })
  const syncRunning = syncDaily.isPending
    || syncJob.data?.status === 'running'
    || syncJob.data?.status === 'pending'
  const syncCoverage = syncJob.data?.result?.custom_coverage

  useEffect(() => {
    if (syncJob.data?.status === 'succeeded' || syncJob.data?.status === 'failed') {
      qc.invalidateQueries({ queryKey: QK.indexQuotes })
      qc.invalidateQueries({ queryKey: ['index-daily'] })
    }
  }, [syncJob.data?.status, qc])

  const quoteBySymbol = useMemo(() => {
    const m = new Map<string, any>()
    for (const q of quotes.data?.rows ?? []) m.set(q.symbol, q)
    return m
  }, [quotes.data?.rows])
  const selectedQuote = selectedSymbol ? quoteBySymbol.get(selectedSymbol) : null
  const selectedQuoteValue = selectedQuote?.last_price ?? selectedQuote?.price ?? selectedQuote?.close
  const selectedQuotePct = selectedQuote?.change_pct ?? selectedQuote?.pct

  const chartRows = useMemo(() => toOHLC(daily.data?.rows ?? []), [daily.data?.rows])
  const selectedInfo = topRows.find(r => r.symbol === selectedSymbol) || daily.data?.index_info
  const minuteRows: MinuteKlineRow[] = minute.data?.symbol === selectedSymbol
    && minute.data?.date === selectedDate && daily.data?.symbol === selectedSymbol
    ? minute.data.rows : []
  const selectedIdx = selectedDate ? chartRows.findIndex(r => r.date === selectedDate) : -1
  const prevClose = selectedIdx > 0
    ? chartRows[selectedIdx - 1].close
    : chartRows.length >= 2
      ? chartRows[chartRows.length - 2].close
      : undefined

  // 日期区间预设与个股预览弹窗同口径: 日K → 半年/1年/3年 + 自定义
  const today = cnToday()
  const rangePresets = useMemo(() => rangePresetsForPeriod(BUILTIN_PERIODS[0]), [])
  const matchedPreset = useMemo(
    () => rangePresets.find(p => {
      const candidate = klineDateRange(p.months, today)
      return range.end === today && range.start === candidate.start
    }) ?? null,
    [rangePresets, today, range],
  )

  const selectPreset = (months: number) => {
    setRange(klineDateRange(months, today))
    setRangeMenuOpen(false)
  }

  // 点击外部关闭自定义日期浮层 (Portal 内按下不算外部, 同 StockPreviewDialogContent)
  useEffect(() => {
    if (!rangeMenuOpen) return
    const onDown = (e: MouseEvent) => {
      if (rangeMenuMouseDown.current !== e
          && rangeMenuRef.current && !rangeMenuRef.current.contains(e.target as Node)) {
        setRangeMenuOpen(false)
      }
      rangeMenuMouseDown.current = null
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [rangeMenuOpen])

  useEffect(() => {
    setSelectedDate(null)
    setLinkedPrice(null)
  }, [selectedSymbol])

  useEffect(() => {
    if ((!selectedDate || !chartRows.some(r => r.date === selectedDate)) && chartRows.length > 0 && daily.data?.symbol === selectedSymbol) {
      setSelectedDate(chartRows[chartRows.length - 1].date)
    }
  }, [chartRows, daily.data?.symbol, selectedDate, selectedSymbol])
  const renderIndexItem = (item: IndexInstrument) => {
    const q = quoteBySymbol.get(item.symbol)
    const pct = q?.change_pct ?? q?.pct
    const current = q?.last_price ?? q?.price ?? q?.close
    const active = item.symbol === selectedSymbol
    return (
      <button
        key={item.symbol}
        onClick={() => selectIndex(item.symbol)}
        className={`w-full rounded-btn px-2 py-2 text-left transition-colors ${active ? 'bg-accent/15 text-foreground' : 'hover:bg-elevated text-secondary'}`}
      >
        <div className="flex items-center justify-between gap-2">
          <span className="truncate text-xs font-medium">{item.name || item.symbol}</span>
          <span className={`text-[10px] font-mono ${Number(pct ?? 0) >= 0 ? 'text-bull' : 'text-bear'}`}>{fmtPct(pct)}</span>
        </div>
        <div className="mt-0.5 flex items-center justify-between text-[10px] font-mono text-muted">
          <span>{item.symbol}</span>
          <span>{fmtNum(current)}</span>
        </div>
      </button>
    )
  }

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-col bg-base">
      <PageHeader
        title="指数"
        subtitle="核心指数行情 · 日K与分时"
        className="shrink-0 max-md:pl-16"
        right={<div className="flex min-w-0 flex-wrap items-center justify-end gap-2">
          <button
            type="button"
            onClick={() => syncDaily.mutate()}
            disabled={syncRunning}
            aria-busy={syncRunning}
            className="inline-flex min-h-8 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-btn bg-accent px-2.5 text-xs font-medium text-white transition-colors hover:bg-accent/90 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:cursor-not-allowed disabled:opacity-50 [@media(pointer:coarse)]:min-h-9"
          >
            {syncRunning ? <Loader2 aria-hidden="true" className="size-3.5 animate-spin" /> : <RefreshCw aria-hidden="true" className="size-3.5" />}
            同步指数日K
          </button>
          {syncDaily.isError && <span role="alert" className="text-xs text-danger">{syncDaily.error.message}</span>}
          {syncJob.data?.status === 'failed' && <span role="alert" className="text-xs text-danger">{syncJob.data.error}</span>}
          {!!syncCoverage?.missing_symbol_days && <span role="status" className="text-xs text-warning">
            指数日 K 还有 {syncCoverage.missing_symbol_days} 条待核实，最早 {syncCoverage.earliest_gap}
          </span>}
          {!!syncCoverage?.missing && <span role="status" className="text-xs text-warning">
            自定义源返回 {syncCoverage.received}/{syncCoverage.requested} 只
          </span>}
        </div>}
      />

      <div className="grid min-h-0 flex-1 grid-cols-1 content-start gap-3 overflow-auto p-3 md:px-5 lg:grid-cols-[15rem_minmax(0,1fr)]">
        <aside className="rounded-card border border-border bg-surface p-3">
          <div className="mb-2 px-1 text-[11px] uppercase tracking-wider text-muted">核心指数</div>
          <div className="grid grid-cols-2 gap-1 lg:block lg:space-y-1">
            {topRows.map(renderIndexItem)}
          </div>
        </aside>

        <section aria-label="指数行情" className="min-w-0 rounded-card border border-border bg-surface p-3">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <Activity className="h-4 w-4 text-accent" />
                <h2 className="truncate text-sm font-semibold text-foreground">
                  {selectedInfo?.name || selectedSymbol || '未选择指数'}
                </h2>
                {selectedSymbol && <span className="font-mono text-xs text-muted">{selectedSymbol}</span>}
                {selectedSymbol && <span className="font-mono text-xs text-foreground">{fmtNum(selectedQuoteValue)}</span>}
                {selectedSymbol && <span className={`font-mono text-xs ${Number(selectedQuotePct ?? 0) >= 0 ? 'text-bull' : 'text-bear'}`}>{fmtPct(selectedQuotePct)}</span>}
              </div>
              <div className="mt-1 text-xs text-muted">
                实时缓存 {quotes.data?.count ?? 0} 只指数 · 日K来源 {daily.data?.source ?? '--'}
              </div>
            </div>
            <div
              ref={rangeMenuRef}
              className="relative flex min-w-0 items-center gap-1"
              onMouseDownCapture={e => {
                // 日历通过 Portal 挂在 body 下，沿 React 组件树捕获才能识别区间内的按下事件。
                if (rangeMenuOpen) rangeMenuMouseDown.current = e.nativeEvent
              }}
            >
              <div className="inline-flex items-center rounded border border-border/60 bg-base/60 p-0.5">
                {rangePresets.map(p => {
                  const isActive = matchedPreset?.months === p.months
                  return (
                    <button
                      key={p.label}
                      type="button"
                      aria-pressed={isActive}
                      onClick={() => selectPreset(p.months)}
                      className={`h-5 shrink-0 whitespace-nowrap rounded px-2 text-[10px] transition-colors cursor-pointer ${
                        isActive
                          ? 'bg-accent/20 text-accent font-medium'
                          : 'text-muted hover:text-secondary hover:bg-elevated/60'
                      }`}
                    >
                      {p.label}
                    </button>
                  )
                })}
              </div>
              <button
                type="button"
                aria-haspopup="dialog"
                aria-expanded={rangeMenuOpen}
                aria-label="自定义日期区间"
                title="自定义起止日期"
                onClick={() => setRangeMenuOpen(v => !v)}
                className={`inline-flex h-6 items-center gap-1 rounded border px-1.5 text-[10px] transition-colors ${
                  !matchedPreset
                    ? 'border-accent/40 bg-accent/10 text-accent font-medium'
                    : 'border-border/60 bg-base/60 text-secondary hover:border-border hover:text-foreground'
                }`}
              >
                <Calendar className="h-3 w-3" />
                {!matchedPreset && <span>{range.start.slice(2)}~{range.end.slice(2)}</span>}
              </button>
              {rangeMenuOpen && (
                <div
                  role="dialog"
                  aria-label="日期区间选择"
                  className="absolute right-0 top-full z-30 mt-1 w-72 rounded-card border border-border bg-surface p-3 shadow-xl"
                >
                  <div className="mb-2 text-[11px] font-medium text-secondary">自定义起止日期</div>
                  <div className="flex items-center justify-between gap-1.5">
                    <DatePicker
                      value={range.start}
                      onChange={start => setRange(r => ({ ...r, start }))}
                      max={range.end}
                    />
                    <span className="text-[10px] text-muted">~</span>
                    <DatePicker
                      value={range.end}
                      onChange={end => setRange(r => ({ ...r, end }))}
                      min={range.start}
                      max={today}
                    />
                  </div>
                </div>
              )}
            </div>
          </div>

          {daily.isLoading && <div className="py-10 text-center text-sm text-muted">日K加载中…</div>}
          {daily.isError && <div className="py-4 text-sm text-danger">指数日K加载失败</div>}
          {!daily.isLoading && !daily.isError && chartRows.length === 0 && (
            <div className="rounded-card bg-elevated p-6 text-center text-sm text-muted">
              暂无日K数据。可以先同步指数日K，或选择其他指数。
            </div>
          )}
          {chartRows.length > 0 && (
            <div className="flex flex-col gap-3 lg:flex-row lg:items-start">
              <div className="min-w-0 flex-1">
                <LightweightDaily
                  data={chartRows}
                  height={620}
                  showMA={true}
                  showInfoBar={true}
                  symbol={selectedSymbol}
                  linkedPrice={linkedPrice}
                  onDateClick={(date) => {
                    setSelectedDate(date)
                    setLinkedPrice(null)
                  }}
                  visibleBars={48}
                  activeIndicators={['vol', 'macd']}
                />
              </div>
              <div className="min-w-0 lg:flex-1 lg:border-l lg:border-border lg:pl-3" style={{ height: 620 }}>
                <>
                  {minute.isLoading && <div className="py-2 text-xs text-muted">分时加载中…</div>}
                  {!minute.isLoading && minuteRows.length === 0 && (
                    <div className="flex h-full items-center justify-center text-xs text-muted">
                      暂无分时数据
                    </div>
                  )}
                  {minuteRows.length > 0 && (
                    <LightweightIntraday
                      key={`${selectedSymbol}:${selectedDate}`}
                      symbol={selectedSymbol}
                      assetType="index"
                      data={minuteRows}
                      height={620}
                      prevClose={prevClose}
                      date={selectedDate ?? undefined}
                      showLimitLines={false}
                      showAvgLine={false}
                      hideToolbar
                      onPriceHover={setLinkedPrice}
                    />
                  )}
                </>
              </div>
            </div>
          )}
        </section>
      </div>
    </div>
  )
}
