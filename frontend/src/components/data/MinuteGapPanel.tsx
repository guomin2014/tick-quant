/**
 * 分钟数据缺口体检面板 (数据页 · 分钟 K 卡片 → 设置弹窗内)。
 *
 * 发现缺口后可按单只或当前筛选结果批量补拉, 不承诺所有缺口均可补齐:
 * 上游分钟源通常只提供最近 N 天, 超出窗口的历史缺口补不回来 —— 盲目重试会
 * 白等几十秒且返回空。因此这里把缺口如实列出、明确标注可尝试补齐, 让用户
 * 知道「同步完成」不等于「数据完整」。
 */
import { useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, CheckCircle2, Download, Loader2, RefreshCw, Search, ShieldCheck } from 'lucide-react'
import { api, type MinuteGapDay, type MinuteGapRow } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { ActiveJobCard } from '@/components/data/ActiveJobCard'
import './MinuteGapPanel.css'

const PAGE = 10

const DAY_STATUS_LABEL: Record<MinuteGapDay['status'], string> = {
  ok: '完整',
  incomplete: '不完整',
  missing: '缺失',
}
const DAY_STATUS_CLASS: Record<MinuteGapDay['status'], string> = {
  ok: 'text-bear',
  incomplete: 'text-warning',
  missing: 'text-danger',
}
// 深度体检逐日表的列模板: 表头与行必须共用同一模板, auto 列会各自按内容定宽导致错位
const DAY_GRID_COLS = 'grid-cols-[6.5rem_repeat(5,minmax(3.5rem,1fr))_3.5rem_9rem]'
// 异常明细行列模板: 与上级缺口列表同构 (标的 / 指标列 / 操作), 列间有明确间距
const DETAIL_GRID = 'grid grid-cols-[minmax(0,1.5fr)_3.5rem_6rem_5rem_4.5rem] items-center gap-x-3'

export function MinuteGapPanel({ hasCap = true, onReload, asset = 'stock' }: {
  asset?: 'stock' | 'etf'
  hasCap?: boolean
  onReload?: (target: Pick<MinuteGapRow, 'symbol' | 'date'>) => void
}) {
  const qc = useQueryClient()
  const [filter, setFilter] = useState('')
  const [page, setPage] = useState(0)

  const gaps = useQuery({
    queryKey: asset === 'etf' ? QK.etfMinuteGaps : QK.minuteGaps,
    queryFn: async () => {
      const report = await api.minuteGaps({ limit: 2000, asset_type: asset })
      void qc.invalidateQueries({ queryKey: QK.dataStatus })
      return report
    },
    staleTime: 30_000,
  })

  // 深度体检: 手动触发, 逐日核对「日线有成交但分钟缺失/不完整」的交易日
  const [deepOn, setDeepOn] = useState(false)
  const deep = useQuery({
    queryKey: [...(asset === 'etf' ? QK.etfMinuteGaps : QK.minuteGaps), 'deep'],
    queryFn: () => api.minuteGaps({ limit: 2000, asset_type: asset, deep: true }),
    enabled: deepOn,
    staleTime: 30_000,
  })
  const deepDays = useMemo(() => deep.data?.days ?? [], [deep.data])
  const anomalyDays = useMemo(() => deepDays.filter(d => d.status !== 'ok'), [deepDays])
  const gapQueryKey = asset === 'etf' ? QK.etfMinuteGaps : QK.minuteGaps

  // 补拉任务在弹窗内联跟踪进度 (不再回调 onJobStart 让父级关掉设置弹窗)
  const [jobId, setJobId] = useState<string | null>(null)
  const job = useQuery({
    queryKey: QK.pipelineJob(jobId ?? ''),
    queryFn: () => api.pipelineJob(jobId!),
    enabled: !!jobId,
    refetchInterval: (q) => {
      const j = q.state.data
      return j && (j.status === 'succeeded' || j.status === 'failed') ? false : 1_000
    },
  })
  const jobFinished = !!job.data && (job.data.status === 'succeeded' || job.data.status === 'failed')
  const jobRunning = !!jobId && !jobFinished
  useEffect(() => {
    if (!jobFinished) return
    void qc.invalidateQueries({ queryKey: gapQueryKey })
    void qc.invalidateQueries({ queryKey: QK.dataStatus })
    void qc.invalidateQueries({ queryKey: QK.pipelineJobs })
  }, [jobFinished, qc, gapQueryKey])

  const rangeRepair = useMutation({
    mutationFn: ({ start, end }: { start: string; end: string }) => api.syncMinuteRange(start, end),
    onSuccess: (result) => {
      qc.invalidateQueries({ queryKey: QK.pipelineJobs })
      setJobId(result.job_id)
    },
  })

  // 深度体检逐日「查看详情」: 拉取该日缺席/不完整标的明细
  const [detailDate, setDetailDate] = useState<string | null>(null)
  const detail = useQuery({
    queryKey: [...gapQueryKey, 'day-detail', detailDate],
    queryFn: () => api.minuteGapDay(detailDate!, asset, 1000),
    enabled: !!detailDate,
  })

  const all = gaps.data?.gaps ?? []
  const filtered = useMemo(() => {
    const kw = filter.trim().toUpperCase()
    return kw ? all.filter(g => g.symbol.toUpperCase().includes(kw) || g.date.includes(kw)) : all
  }, [all, filter])
  const repairTargets = useMemo(() => filtered.map(({ symbol, date }) => ({ symbol, date })), [filtered])
  const repair = useMutation({
    mutationFn: (targets: typeof repairTargets) => asset === 'etf' ? api.repairMinuteGaps(targets, asset) : api.repairMinuteGaps(targets),
    onSuccess: (result) => {
      qc.invalidateQueries({ queryKey: QK.pipelineJobs })
      setJobId(result.job_id)
    },
  })
  const pageCount = Math.max(1, Math.ceil(filtered.length / PAGE))
  const currentPage = Math.min(page, pageCount - 1)
  const pageRows = filtered.slice(currentPage * PAGE, (currentPage + 1) * PAGE)

  if (gaps.isLoading) {
    return (
      <div className="flex h-24 items-center justify-center gap-2 text-xs text-muted">
        <Loader2 className="h-3.5 w-3.5 animate-spin" />
        正在扫描分钟分区…
      </div>
    )
  }
  if (gaps.isError) {
    return (
      <div className="rounded-lg border border-danger/30 bg-danger/5 p-3 text-xs text-danger">
        体检失败：{String((gaps.error as Error)?.message ?? gaps.error)}
      </div>
    )
  }

  const summary = gaps.data?.summary_by_date ?? []
  const totalMissing = summary.reduce((n, c) => n + c.missing_bars, 0)

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3 text-[11px]">
        <div className="space-y-1.5">
          <span className="text-muted">
            扫描 {gaps.data?.scanned_dates ?? 0} 个交易日 · {gaps.data?.scanned_symbols ?? 0} 只标的
          </span>
          {all.length === 0 ? (
            <span className="flex items-center gap-1 text-bear">
              <CheckCircle2 className="h-3.5 w-3.5" />
              {gaps.data?.scanned_dates === 0 ? '暂无可体检的分钟数据' : '未发现分钟数据缺口'}
            </span>
          ) : (
            <span className="flex items-center gap-1 text-warning">
              <AlertTriangle className="h-3.5 w-3.5" />
              {all.length} 条缺口 · 合计缺 {totalMissing.toLocaleString()} 根
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {all.length > 0 && (
            <button
              type="button"
              onClick={() => repair.mutate(repairTargets)}
              disabled={!hasCap || repairTargets.length === 0 || repair.isPending || jobRunning || gaps.isFetching}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-btn bg-accent/90 px-3 py-1.5 text-[11px] font-medium text-white hover:bg-accent disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
            >
              {repair.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <Download className="h-3 w-3" />}
              {repair.isPending ? '正在启动…' : `一键补齐（${repairTargets.length} 条）`}
            </button>
          )}
          <button
            type="button"
            onClick={() => { setDeepOn(true); if (deepOn) void deep.refetch() }}
            disabled={deep.isFetching || gaps.isFetching || repair.isPending || jobRunning}
            title="从分钟K首个分区日到最新日线日逐日核对：日线有成交但分钟缺失或不完整的交易日记为异常"
            className="inline-flex shrink-0 items-center gap-1 rounded-btn border border-border px-2.5 py-1.5 text-[11px] text-secondary hover:text-accent disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
          >
            {deep.isFetching ? <Loader2 className="h-3 w-3 animate-spin" /> : <ShieldCheck className="h-3 w-3" />}
            {deep.isFetching ? '深度体检中…' : '深度体检'}
          </button>
          <button
            type="button"
            onClick={() => gaps.refetch()}
            disabled={gaps.isFetching || repair.isPending || jobRunning}
            className="inline-flex shrink-0 items-center gap-1 rounded-btn border border-border px-2.5 py-1.5 text-[11px] text-secondary hover:text-accent disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
          >
            <RefreshCw className={`h-3 w-3 ${gaps.isFetching ? 'animate-spin' : ''}`} />
            重新体检
          </button>
        </div>
      </div>

      {jobId && job.data && (
        <div className="space-y-1">
          <ActiveJobCard job={job.data} />
          {jobFinished && (
            <button
              type="button"
              onClick={() => setJobId(null)}
              className="text-[10px] text-muted hover:text-foreground"
            >
              关闭进度
            </button>
          )}
        </div>
      )}

      {deepOn && (
        <div className="space-y-2 rounded-card border border-border/60 p-3">
          {deep.isLoading || (deep.isFetching && !deep.data) ? (
            <div className="flex items-center gap-2 py-2 text-[11px] text-muted">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
              正在逐日核对分钟覆盖（分钟K首日 → 最新日线日）…
            </div>
          ) : deep.isError ? (
            <div className="text-[11px] text-danger">深度体检失败：{String((deep.error as Error)?.message ?? deep.error)}</div>
          ) : deep.data?.days ? (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-[11px] text-secondary">
                  {deep.data.range ? `${deep.data.range.from} ~ ${deep.data.range.to} · ` : ''}
                  共 {deepDays.length} 个交易日 · 异常 {anomalyDays.length} 天
                  {anomalyDays.length > 0 && (
                    <span className="text-muted">
                      （缺失 {anomalyDays.filter(d => d.status === 'missing').length} · 不完整 {anomalyDays.filter(d => d.status === 'incomplete').length}）
                    </span>
                  )}
                </span>
                {anomalyDays.length > 0 && (
                  <button
                    type="button"
                    disabled={!hasCap || rangeRepair.isPending || jobRunning || deep.isFetching}
                    onClick={() => rangeRepair.mutate({ start: anomalyDays[0].date, end: anomalyDays[anomalyDays.length - 1].date })}
                    className="inline-flex shrink-0 items-center gap-1.5 rounded-btn bg-accent/90 px-3 py-1.5 text-[11px] font-medium text-white hover:bg-accent disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
                  >
                    {rangeRepair.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <Download className="h-3 w-3" />}
                    {rangeRepair.isPending ? '正在启动…' : `补拉异常范围（${anomalyDays[0].date} ~ ${anomalyDays[anomalyDays.length - 1].date}）`}
                  </button>
                )}
              </div>
              {rangeRepair.isError && (
                <div role="alert" className="rounded-btn border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">
                  范围补拉启动失败：{String((rangeRepair.error as Error)?.message ?? rangeRepair.error)}
                </div>
              )}
              {anomalyDays.length === 0 ? (
                <span className="flex items-center gap-1 text-[11px] text-bear">
                  <CheckCircle2 className="h-3.5 w-3.5" />
                  所有交易日分钟覆盖完整
                </span>
              ) : (
                <div className="max-h-72 overflow-auto rounded-btn border border-border/60">
                  <div aria-hidden="true" className={`sticky top-0 z-10 grid ${DAY_GRID_COLS} items-center gap-x-3 border-b border-border bg-surface px-3 py-1.5 text-[10px] font-medium whitespace-nowrap text-muted`}>
                    <span>日期</span>
                    <span className="text-right">日线活跃</span>
                    <span className="text-right">分钟覆盖</span>
                    <span className="text-right">缺席</span>
                    <span className="text-right">不完整</span>
                    <span className="text-right">缺根</span>
                    <span className="text-right">状态</span>
                    <span className="text-right">操作</span>
                  </div>
                  <ul>
                    {anomalyDays.map(d => (
                      <li key={d.date} className={`grid ${DAY_GRID_COLS} items-center gap-x-3 border-b border-border/40 px-3 py-1.5 text-[11px] last:border-b-0`}>
                        <span className="whitespace-nowrap font-mono text-secondary">{d.date}</span>
                        <span className="text-right font-mono whitespace-nowrap text-muted">{d.daily_active ?? '—'}</span>
                        <span className="text-right font-mono whitespace-nowrap text-secondary">{d.minute_symbols}</span>
                        <span className="text-right font-mono whitespace-nowrap text-warning">{d.absent ?? '—'}</span>
                        <span className="text-right font-mono whitespace-nowrap text-warning">{d.incomplete_symbols}</span>
                        <span className="text-right font-mono whitespace-nowrap text-warning">{d.missing_bars || '—'}</span>
                        <span className={`text-right whitespace-nowrap text-[10px] font-medium ${DAY_STATUS_CLASS[d.status]}`}>{DAY_STATUS_LABEL[d.status]}</span>
                        <span className="flex items-center justify-end gap-1 whitespace-nowrap">
                          <button
                            type="button"
                            onClick={() => setDetailDate(detailDate === d.date ? null : d.date)}
                            className={`rounded-btn border px-2 py-1 text-[10px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 ${detailDate === d.date ? 'border-accent text-accent' : 'border-border text-secondary hover:border-accent hover:text-accent'}`}
                          >
                            {detailDate === d.date ? '收起详情' : '查看详情'}
                          </button>
                          <button
                            type="button"
                            disabled={!hasCap || rangeRepair.isPending || jobRunning}
                            onClick={() => rangeRepair.mutate({ start: d.date, end: d.date })}
                            className="rounded-btn border border-border px-2 py-1 text-[10px] text-secondary hover:border-accent hover:text-accent disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
                          >
                            补拉此日
                          </button>
                        </span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {detailDate && (
                <div className="rounded-btn border border-accent/30 bg-accent/5 p-3 space-y-2">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[11px] font-medium text-foreground">{detailDate} 异常明细</span>
                    {detail.isFetching && <Loader2 className="h-3 w-3 animate-spin text-muted" />}
                  </div>
                  {detail.isError ? (
                    <div className="text-[11px] text-danger">明细加载失败：{String((detail.error as Error)?.message ?? detail.error)}</div>
                  ) : detail.data ? (
                    <>
                      <p className="text-[10px] text-muted">
                        日线活跃 {detail.data.daily_active ?? '—'} 只 · 分钟覆盖 {detail.data.minute_symbols} 只
                        {detail.data.absent_total != null && ` · 缺席 ${detail.data.absent_total} 只`}
                        {` · 不完整 ${detail.data.incomplete_total} 只`}
                      </p>
                      {detail.data.absent.length > 0 && (
                        <div className="space-y-1">
                          <div className="text-[10px] font-medium text-warning">
                            缺席标的（日线有成交但无分钟数据）{detail.data.absent_truncated && ` · 仅显示前 ${detail.data.absent.length} 条`}
                          </div>
                          <div className="max-h-40 overflow-auto rounded-btn border border-border/60">
                            <div className={`${DETAIL_GRID} sticky top-0 z-10 border-b border-border/60 bg-surface px-2.5 py-1 text-[10px] font-medium text-muted`}>
                              <span>标的</span>
                              <span className="text-center">日K</span>
                              <span className="text-right">覆盖/应有</span>
                              <span className="text-right">缺失</span>
                              <span className="text-right">操作</span>
                            </div>
                            <ul>
                              {detail.data.absent.map(g => (
                                <li key={g.symbol} className={`${DETAIL_GRID} border-b border-border/40 px-2.5 py-1.5 text-[11px] last:border-b-0`}>
                                  <span className="min-w-0">
                                    <span className="block truncate font-mono text-secondary">{g.symbol}</span>
                                    <span className="block truncate text-[10px] text-muted">{g.name ?? '—'}</span>
                                  </span>
                                  <span className="text-center text-[10px] text-secondary">{g.daily_exists == null ? '—' : g.daily_exists ? '有' : '无'}</span>
                                  <span className="text-right font-mono whitespace-nowrap text-muted">0/{g.missing_bars}</span>
                                  <span className="text-right font-mono whitespace-nowrap text-warning">缺 {g.missing_bars} 根</span>
                                  <span className="text-right">
                                    <button
                                      type="button"
                                      disabled={!hasCap || repair.isPending || jobRunning}
                                      onClick={() => { if (detailDate) repair.mutate([{ symbol: g.symbol, date: detailDate }]) }}
                                      className="rounded-btn border border-border px-2 py-0.5 text-[10px] text-secondary hover:border-accent hover:text-accent disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
                                    >
                                      补齐
                                    </button>
                                  </span>
                                </li>
                              ))}
                            </ul>
                          </div>
                        </div>
                      )}
                      {detail.data.incomplete.length > 0 && (
                        <div className="space-y-1">
                          <div className="text-[10px] font-medium text-warning">
                            不完整标的{detail.data.incomplete_truncated && ` · 仅显示前 ${detail.data.incomplete.length} 条`}
                          </div>
                          <div className="max-h-48 overflow-auto rounded-btn border border-border/60">
                            <div className={`${DETAIL_GRID} sticky top-0 z-10 border-b border-border/60 bg-surface px-2.5 py-1 text-[10px] font-medium text-muted`}>
                              <span>标的</span>
                              <span className="text-center">日K</span>
                              <span className="text-right">覆盖/应有</span>
                              <span className="text-right">缺失</span>
                              <span className="text-right">操作</span>
                            </div>
                            <ul>
                              {detail.data.incomplete.map(g => (
                                <li key={g.symbol} className={`${DETAIL_GRID} border-b border-border/40 px-2.5 py-1.5 text-[11px] last:border-b-0`}>
                                  <span className="min-w-0">
                                    <span className="block truncate font-mono text-secondary">{g.symbol}</span>
                                    <span className="block truncate text-[10px] text-muted">{g.name ?? '—'}</span>
                                  </span>
                                  <span className="text-center text-[10px] text-secondary">{g.daily_exists == null ? '—' : g.daily_exists ? '有' : '无'}</span>
                                  <span className="text-right font-mono whitespace-nowrap text-warning">{g.covered_bars ?? g.actual_bars}/{g.expected_bars}</span>
                                  <span className="text-right font-mono whitespace-nowrap text-warning">缺 {g.missing_bars} 根</span>
                                  <span className="text-right">
                                    <button
                                      type="button"
                                      disabled={!hasCap || repair.isPending || jobRunning}
                                      onClick={() => { if (detailDate) repair.mutate([{ symbol: g.symbol, date: detailDate }]) }}
                                      className="rounded-btn border border-border px-2 py-0.5 text-[10px] text-secondary hover:border-accent hover:text-accent disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
                                    >
                                      补齐
                                    </button>
                                  </span>
                                </li>
                              ))}
                            </ul>
                          </div>
                        </div>
                      )}
                      {detail.data.absent.length === 0 && detail.data.incomplete.length === 0 && (
                        <span className="flex items-center gap-1 text-[11px] text-bear">
                          <CheckCircle2 className="h-3.5 w-3.5" />
                          该日未发现异常标的
                        </span>
                      )}
                    </>
                  ) : (
                    <div className="flex items-center gap-2 py-1 text-[11px] text-muted">
                      <Loader2 className="h-3 w-3 animate-spin" />
                      正在扫描该日明细…
                    </div>
                  )}
                </div>
              )}
              <p className="text-[10px] leading-relaxed text-muted">
                深度口径：以日线有成交的标的为期望集合，分钟分区缺失或有标的缺席/不完整即记为异常；缺席规模按日汇总，「补拉此日/范围」按整日全市场重拉（只增不改），「补齐」按单标的补拉。
              </p>
            </>
          ) : null}
        </div>
      )}

      {(gaps.data?.inactive_symbol_days ?? 0) > 0 && (
        <p className="rounded-btn border border-border/60 bg-base/30 px-3 py-2 text-[11px] leading-relaxed text-muted">
          另有 {gaps.data!.inactive_symbol_days} 组整日零成交记录（日线核对无成交，可能停牌），未计入缺口，无需补拉。
        </p>
      )}

      {repair.isError && (
        <div role="alert" className="rounded-btn border border-danger/30 bg-danger/5 px-3 py-2 text-xs text-danger">
          补拉启动失败：{String((repair.error as Error)?.message ?? repair.error)}
        </div>
      )}
      {all.length > 0 && (
        <p className="text-[11px] leading-relaxed text-muted">
          一键补齐处理{filter.trim() ? '当前筛选的' : '已列出的全部'} {filtered.length} 条缺口，按每条记录的标的和交易日补拉，结束后复查。
          {gaps.data?.truncated && <span className="text-warning"> 本次体检列表已截断，仅处理已列出的记录。</span>}
        </p>
      )}

      {summary.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {summary.map(c => (
            <span key={c.date} className="rounded bg-warning/10 px-2 py-0.5 text-[10px] text-warning">
              {c.date} · {c.gap_symbols} 只 · 缺 {c.missing_bars} 根
            </span>
          ))}
        </div>
      )}

      {all.length > 0 && (
        <>
          <div className="flex items-center gap-2 rounded-btn border border-border bg-base/30 px-3 focus-within:border-accent">
            <Search className="h-3.5 w-3.5 shrink-0 text-muted" />
            <input
              value={filter}
              onChange={e => { setFilter(e.target.value); setPage(0) }}
              placeholder="按代码 / 日期过滤"
              aria-label="按代码或日期过滤缺口"
              className="h-9 min-w-0 flex-1 bg-transparent text-xs text-foreground outline-none"
            />
          </div>

          {filtered.length === 0 ? (
            <div role="status" className="rounded-card border border-dashed border-border px-4 py-8 text-center text-xs text-muted">
              没有匹配的缺口记录，请尝试其他代码或日期。
            </div>
          ) : (
          <div className="minute-gap-list rounded-card border border-border/60">
            <div aria-hidden="true" className="minute-gap-columns rounded-t-card border-b border-border bg-base/50 px-3 py-2 text-[10px] font-medium text-muted">
              <span>代码</span><span>日期</span>
              <span className="text-right">覆盖 / 应有</span><span className="text-right">缺失</span>
              <span>数据范围</span><span className="text-right">操作</span>
            </div>
            <ul aria-label="分钟数据缺口" className="divide-y divide-border/40">
              {pageRows.map((g: MinuteGapRow) => (
                <li
                  key={`${g.symbol}-${g.date}`}
                  className="minute-gap-row px-3 py-2.5 text-[11px] hover:bg-elevated/40"
                >
                  <div className="minute-gap-identity">
                    <span className="break-all font-mono text-xs text-foreground">{g.symbol}</span>
                    <span className="whitespace-nowrap font-mono text-secondary">{g.date}</span>
                  </div>
                  <dl className="minute-gap-metrics">
                    <div className="minute-gap-metric">
                      <dt className="minute-gap-label text-[10px] text-muted">覆盖 / 应有</dt>
                      <dd className="whitespace-nowrap font-mono text-warning">{g.covered_bars ?? g.actual_bars}/{g.expected_bars}</dd>
                    </div>
                    <div className="minute-gap-metric">
                      <dt className="minute-gap-label text-[10px] text-muted">缺失</dt>
                      <dd className="font-mono text-warning">{g.missing_bars} 根</dd>
                    </div>
                    <div className="minute-gap-metric minute-gap-range">
                      <dt className="minute-gap-label text-[10px] text-muted">数据范围</dt>
                      <dd className="whitespace-nowrap font-mono text-secondary">{g.first_time ?? '—'} ~ {g.last_time ?? '—'}</dd>
                    </div>
                  </dl>
                  <div className="minute-gap-repair flex flex-col items-stretch gap-1">
                    <button
                      type="button"
                      disabled={!hasCap || repair.isPending}
                      onClick={() => repair.mutate([{ symbol: g.symbol, date: g.date }])}
                      className="whitespace-nowrap rounded-btn border border-border px-2 py-1.5 text-[10px] text-secondary hover:border-accent hover:text-accent disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
                    >
                      尝试补齐
                    </button>
                    {onReload && <button
                      type="button"
                      aria-label={`按日重拉 ${g.symbol} ${g.date}`}
                      disabled={!hasCap || repair.isPending}
                      onClick={() => onReload({ symbol: g.symbol, date: g.date })}
                      className="min-h-11 whitespace-nowrap rounded-btn px-2 py-1.5 text-[10px] text-secondary hover:bg-elevated hover:text-foreground disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60 sm:min-h-0"
                    >按日重拉</button>}
                  </div>
                </li>
              ))}
            </ul>
          </div>
          )}

          {filtered.length > 0 && (
            <div className="flex flex-wrap items-center justify-between gap-3 text-[11px] text-muted">
              <span>第 {currentPage * PAGE + 1}–{Math.min((currentPage + 1) * PAGE, filtered.length)} 条，共 {filtered.length} 条</span>
              {pageCount > 1 && (
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => setPage(Math.max(0, currentPage - 1))}
                    disabled={currentPage === 0}
                    className="rounded-btn border border-border px-2 py-1 disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
                  >
                    上一页
                  </button>
                  <span>{currentPage + 1} / {pageCount}</span>
                  <button
                    type="button"
                    onClick={() => setPage(Math.min(pageCount - 1, currentPage + 1))}
                    disabled={currentPage >= pageCount - 1}
                    className="rounded-btn border border-border px-2 py-1 disabled:opacity-40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60"
                  >
                    下一页
                  </button>
                </div>
              )}
            </div>
          )}
        </>
      )}

      {!hasCap && <p className="text-[11px] text-muted">当前分钟数据源不可用，可查看本地缺口；配置可用数据源后可尝试补齐。</p>}
      <p className="border-t border-border/60 pt-3 text-[11px] leading-relaxed text-muted">
        补拉按所选交易日向当前分钟源请求数据。若源已超出历史窗口或只返回部分时段，剩余缺口会保留在体检结果中。
      </p>
    </div>
  )
}
