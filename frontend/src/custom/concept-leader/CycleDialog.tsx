import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { AlertCircle, ChevronDown, ChevronRight, RefreshCw, Repeat, X } from 'lucide-react'
import {
  api,
  type ConceptCycleEvent,
  type ConceptCycleMember,
  type ConceptCycleStage,
  type ConceptLeaderCycleAnalysis,
  type ConceptLeaderMappingRule,
  type ConceptLeaderStockMappingRule,
  type ConceptLeaderTab,
} from '@/lib/api'
import { Modal } from '@/components/Modal'
import { cn } from '@/lib/cn'

interface Props {
  tab: ConceptLeaderTab
  /** 与页面查询完全一致的统计参数 (已 sanitize / 仅含有效映射) */
  params: {
    windowDays: number
    recentDays: number
    leaderDays: number
    topN: number
    mappings: ConceptLeaderMappingRule[]
    excludedConcepts: string[]
    stockMappings?: ConceptLeaderStockMappingRule[]
  }
  /** 当前统计窗口结束日 (data.as_of), 与缓存 window_end 比较判断是否过期 */
  asOf: string
  onClose: () => void
}

const ROLE_LABEL: Record<string, string> = {
  leader: '龙头', trend: '趋势龙', aux: '辅龙', rear: '后排',
  follow: '跟风', patch_leader: '补涨龙', patch: '补涨', misc: '杂毛',
}
const ROLE_ORDER: Record<string, number> = {
  leader: 0, trend: 1, aux: 2, rear: 3,
  follow: 4, patch_leader: 5, patch: 6, misc: 7,
}
const ROLE_GROUPS = ['leader', 'trend', 'aux', 'rear', 'follow', 'patch_leader', 'patch', 'misc'] as const
/** 展示连板数 (而非涨停次数) 的角色 */
const BOARD_ROLES = new Set(['leader', 'trend', 'patch_leader'])

interface MemberStat {
  member: ConceptCycleMember
  /** 截止点击行日期的连板数 (龙头口径) */
  boards: number | null
  /** 截止点击行日期的阶段内涨停次数 */
  limitUps: number | null
  /** 阶段起点前一日 → 点击行日期的区间涨幅 */
  ret: number | null
}

function fmtPct(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${v >= 0 ? '+' : ''}${(v * 100).toFixed(1)}%`
}

function fmtMD(iso: string): string {
  return iso ? iso.slice(5) : ''
}

/** 计算某成员截至 cutoff 日期 (含) 的阶段内统计; 数据缺失返回 null 兜底。 */
function memberStatAt(
  member: ConceptCycleMember,
  stage: ConceptCycleStage,
  cutoff: string,
  series: ConceptLeaderCycleAnalysis['series'],
): MemberStat {
  const s = series?.[member.symbol]
  const fallback: MemberStat = { member, boards: null, limitUps: null, ret: null }
  if (!s || !s.dates.length) return fallback

  // cutoff 及之前的最后一个序列下标
  let endIdx = -1
  for (let i = 0; i < s.dates.length; i++) {
    if (s.dates[i] <= cutoff) endIdx = i
    else break
  }
  if (endIdx < 0) return fallback

  // 阶段起点在序列中的位置; 起点前一日为涨幅基准
  const startIdx = s.dates.indexOf(stage.start)
  if (startIdx < 0) return fallback
  const baseIdx = startIdx - 1

  let ups = 0
  for (let i = startIdx; i <= endIdx; i++) if (s.up[i]) ups++

  const boards = s.boards[endIdx] ?? null
  let ret: number | null = null
  if (baseIdx >= 0) {
    const base = s.close[baseIdx]
    const end = s.close[endIdx]
    if (base != null && end != null && base > 0) ret = end / base - 1
  }
  return { member, boards, limitUps: ups, ret }
}

/**
 * 题材接力周期弹窗 (纯规则确定性分析, 无 AI)。
 * 打开时先读本地缓存: 命中直接展示; 未命中同步计算并落盘。
 * 顶部概览栏 + 事件表 (点击行展开该阶段成员的截止统计)。
 */
export function CycleDialog({ tab, params, asOf, onClose }: Props) {
  const [data, setData] = useState<ConceptLeaderCycleAnalysis | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [expanded, setExpanded] = useState<string | null>(null)
  const [elapsed, setElapsed] = useState(0)
  const [oscDays, setOscDays] = useState(3)
  const startedAtRef = useRef(0)

  const requestParams = useCallback(() => ({
    tabKey: tab.key,
    windowDays: params.windowDays,
    recentDays: params.recentDays,
    leaderDays: params.leaderDays,
    topN: params.topN,
    mappings: params.mappings,
    excludedConcepts: params.excludedConcepts,
    stockMappings: params.stockMappings,
  }), [tab.key, params])

  const compute = useCallback(async (nextOsc?: number) => {
    const osc = nextOsc ?? oscDays
    setLoading(true)
    setError('')
    setElapsed(0)
    startedAtRef.current = Date.now()
    try {
      const res = await api.conceptLeaderCycleAnalyze({ ...requestParams(), oscillationDays: osc })
      setData(res)
      setExpanded(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }, [requestParams, oscDays])

  const handleOscChange = useCallback((value: number) => {
    setOscDays(value)
    if (!loading) void compute(value)
  }, [compute, loading])

  // 挂载时先查缓存: 命中展示; 未命中自动计算
  useEffect(() => {
    let cancelled = false
    ;(async () => {
      try {
        const res = await api.conceptLeaderCycleGet({ ...requestParams(), oscillationDays: 3 })
        if (cancelled) return
        if (res.found && res.chains) {
          setData(res)
        } else {
          void compute()
        }
      } catch {
        if (!cancelled) void compute()
      }
    })()
    return () => { cancelled = true }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // 计算中: 每秒刷新已用时长
  useEffect(() => {
    if (!loading) return
    const timer = window.setInterval(() => {
      setElapsed(Math.floor((Date.now() - startedAtRef.current) / 1000))
    }, 1000)
    return () => window.clearInterval(timer)
  }, [loading])

  const stageMap = useMemo(() => {
    const m = new Map<string, ConceptCycleStage>()
    for (const ch of data?.chains ?? []) {
      for (const st of ch.stages ?? []) m.set(`${ch.chain}:${st.stage}`, st)
    }
    return m
  }, [data])

  const windowEnd = data?.window_end ?? data?.as_of ?? null
  const stale = Boolean(windowEnd && asOf && asOf > windowEnd)
  const overview = data?.overview
  const events = data?.events ?? []
  const generatedAt = data?.generated_at ?? data?.updated_at
    ? new Date((data?.generated_at ?? data?.updated_at) as string).toLocaleString('zh-CN', { hour12: false })
    : null

  const toggleRow = (key: string) => setExpanded(prev => (prev === key ? null : key))

  return (
    <Modal
      onClose={onClose}
      labelledBy="concept-leader-cycle-title"
      overlayClassName="fixed inset-0 z-50 flex items-center justify-center bg-black/50"
      panelClassName="w-[94vw] max-w-[1100px] h-[85vh] bg-surface border border-border rounded-card shadow-xl flex flex-col"
    >
      {/* 标题栏 */}
      <div className="flex items-center justify-between px-4 py-2.5 border-b border-border shrink-0">
        <div className="flex items-center gap-2 min-w-0">
          <Repeat className={cn('h-4 w-4 text-accent shrink-0', loading && 'animate-pulse')} />
          <span id="concept-leader-cycle-title" className="text-sm font-medium text-foreground truncate">
            接力周期 · {tab.label}
          </span>
          {overview && (
            <span className="text-[11px] text-muted truncate">
              {overview.theme} · {overview.stage} · {overview.status}
              {generatedAt && ` · 更新于 ${generatedAt}`}
            </span>
          )}
          {stale && (
            <span className="rounded-full bg-amber-400/15 px-2 py-0.5 text-[10px] font-medium text-amber-400 shrink-0">
              数据已更新
            </span>
          )}
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {stale && !loading && data && (
            <button
              onClick={() => void compute()}
              className="inline-flex items-center gap-1 px-2 py-1 rounded-btn text-[11px] bg-accent/10 text-accent border border-accent/30 hover:bg-accent/20 transition-colors cursor-pointer"
            >
              <RefreshCw className="h-3 w-3" />重新分析
            </button>
          )}
          <button aria-label="关闭" onClick={onClose} className="p-1 rounded hover:bg-elevated transition-colors cursor-pointer">
            <X className="h-4 w-4 text-muted" />
          </button>
        </div>
      </div>

      {/* 顶部概览栏 */}
      {overview && (
        <div className="flex flex-wrap items-center gap-x-5 gap-y-1 border-b border-border/60 px-4 py-2 shrink-0">
          <span className="text-[12px] font-medium text-foreground">{overview.theme}</span>
          {data?.analysis_start && (
            <span className="text-[11px] text-muted">分析起点 <b className="text-foreground">{data.analysis_start}</b></span>
          )}
          <span className="text-[11px] text-muted">当前阶段 <b className="text-foreground">{overview.stage}</b></span>
          <span className="text-[11px] text-muted">状态 <b className={cn('font-medium', overview.status === '已退潮' ? 'text-muted' : 'text-accent')}>{overview.status}</b></span>
          <span className="text-[11px] text-muted">置信度 <b className="text-foreground">{Math.round((overview.confidence ?? 0) * 100)}%</b></span>
          {overview.leader_name && (
            <span className="text-[11px] text-muted">龙头 <b className="text-foreground">{overview.leader_name}</b></span>
          )}
          <label className="ml-auto flex items-center gap-1 text-[11px] text-muted">
            震荡超时
            <select
              value={oscDays}
              disabled={loading}
              onChange={e => handleOscChange(Number(e.target.value))}
              title="连续震荡超过该交易日数且期间无新首板 → 判定退潮"
              className="rounded border border-border bg-elevated/60 px-1 py-0.5 text-[11px] text-foreground disabled:opacity-50"
            >
              {[1, 2, 3, 4, 5, 7, 10, 15].map(v => (
                <option key={v} value={v}>{v}日</option>
              ))}
            </select>
          </label>
          <span className="text-[10px] text-muted/70">点击事件行展开阶段成员统计</span>
        </div>
      )}

      {/* 内容区 */}
      <div className="flex-1 min-h-0 overflow-auto">
        {loading && (
          <div className="sticky top-0 z-10 flex items-center gap-2 border-b border-border/60 bg-surface/95 px-4 py-1.5 backdrop-blur">
            <span className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-accent" />
            <span className="text-[11px] text-muted">
              正在计算题材接力周期…（已用时 {elapsed}s）
            </span>
          </div>
        )}
        {error ? (
          <div className="flex items-center gap-2 px-4 py-4 text-[11px] text-danger">
            <AlertCircle className="h-3.5 w-3.5 shrink-0" />
            <span>{error}</span>
            <button onClick={() => void compute()} className="ml-auto text-accent hover:underline shrink-0 cursor-pointer">重试</button>
          </div>
        ) : data ? (
          events.length === 0 ? (
            <div className="px-4 py-10 text-center text-[11px] text-muted">
              窗口内未检测到满足条件的阶段龙头 (最低 {data.params?.cycle?.leader_min_boards ?? 3} 板)
            </div>
          ) : (
            <table className="w-full border-collapse text-[11px]">
              <thead>
                <tr className="border-b border-border text-left text-muted">
                  <th className="w-8 px-2 py-1.5" />
                  <th className="px-2 py-1.5 font-medium">日期</th>
                  <th className="px-2 py-1.5 font-medium">事件</th>
                  <th className="px-2 py-1.5 font-medium">个股</th>
                  <th className="px-2 py-1.5 font-medium">板数</th>
                  <th className="px-2 py-1.5 font-medium">情绪</th>
                  <th className="px-2 py-1.5 font-medium">涨停原因</th>
                  <th className="px-2 py-1.5 font-medium">阶段</th>
                  <th className="px-2 py-1.5 font-medium">判定</th>
                </tr>
              </thead>
              <tbody>
                {events.map((ev, i) => {
                  const key = `${ev.date}-${i}`
                  // 一日期一条记录: 展开时覆盖 sub_events 涉及的全部阶段
                  const subs = ev.sub_events ?? [ev]
                  const seen = new Map<string, ConceptCycleStage>()
                  for (const s of subs) {
                    const st = stageMap.get(`${s.chain}:${s.stage}`)
                    if (st) seen.set(`${s.chain}:${s.stage}`, st)
                  }
                  const dayStages = [...seen.values()]
                  const open = expanded === key
                  return (
                    <CycleEventRows
                      key={key}
                      ev={ev}
                      stages={dayStages}
                      open={open}
                      onToggle={() => toggleRow(key)}
                      series={data.series}
                    />
                  )
                })}
              </tbody>
            </table>
          )
        ) : (
          <div className="flex items-center justify-center py-16">
            <div className="w-5 h-5 border-2 border-accent/30 border-t-accent rounded-full animate-spin" />
          </div>
        )}
      </div>

      {/* 底部说明 */}
      <div className="px-4 py-1.5 border-t border-border shrink-0">
        <span className="text-[10px] text-muted">
          纯本地规则判定 (龙头生命周期 → 震荡观察 → 接力确认/退潮), 无 AI · 结果缓存在本地
        </span>
      </div>
    </Modal>
  )
}

function CycleEventRows({
  ev,
  stages,
  open,
  onToggle,
  series,
}: {
  ev: ConceptCycleEvent
  stages: ConceptCycleStage[]
  open: boolean
  onToggle: () => void
  series: ConceptLeaderCycleAnalysis['series']
}) {
  const verdictColor =
    ev.verdict === '退潮' || ev.verdict === '窗口失效'
      ? 'text-danger'
      : ev.verdict === '确认' || ev.verdict === '启动' || ev.verdict === '高潮' || ev.verdict === '极致'
        ? 'text-red-400'
        : ev.verdict === '分化'
          ? 'text-orange-400'
          : ev.verdict === '冰点'
            ? 'text-sky-400'
            : ev.verdict === '修复'
              ? 'text-emerald-400'
              : ev.verdict === '分歧' || ev.verdict === '发酵' || ev.verdict === '进入窗口' || ev.verdict === '启动观察' || ev.verdict === '震荡'
                ? 'text-amber-400'
                : 'text-muted'
  const statsByStage = useMemo(() => {
    if (!open) return [] as { stage: ConceptCycleStage; stats: MemberStat[] }[]
    return stages.map(stage => ({
      stage,
      stats: (stage.members ?? [])
        .map(m => memberStatAt(m, stage, ev.date, series))
        .sort((a, b) => (ROLE_ORDER[a.member.role] ?? 9) - (ROLE_ORDER[b.member.role] ?? 9)
          || (b.ret ?? -999) - (a.ret ?? -999)),
    }))
  }, [open, stages, ev.date, series])

  return (
    <>
      <tr
        onClick={onToggle}
        className={cn(
          'border-b border-border/40 cursor-pointer transition-colors hover:bg-elevated/60',
          open && 'bg-elevated/40',
        )}
      >
        <td className="px-2 py-1.5 text-muted">
          {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
        </td>
        <td className="px-2 py-1.5 whitespace-nowrap text-muted">{fmtMD(ev.date)}</td>
        <td className="px-2 py-1.5 text-foreground leading-4">{ev.event}</td>
        <td className="px-2 py-1.5 leading-4" title={ev.name || undefined}>
          {ev.symbol ? (
            <span className="text-foreground">{ev.name || ev.symbol.split('.')[0]}</span>
          ) : (
            <span className="text-muted">—</span>
          )}
        </td>
        <td className="px-2 py-1.5 whitespace-nowrap text-muted">{ev.boards ?? '—'}</td>
        <td className="px-2 py-1.5 whitespace-nowrap">
          {ev.sentiment ? (
            <span className="text-foreground/90" title={`涨停${ev.limit_ups ?? '—'} 跌停${ev.limit_downs ?? '—'}`}>
              {ev.sentiment}
              <span className="ml-1 text-[10px] text-muted">
                涨{ev.limit_ups ?? '—'}跌{ev.limit_downs ?? '—'}
              </span>
            </span>
          ) : (
            <span className="text-muted">—</span>
          )}
        </td>
        <td className="px-2 py-1.5 max-w-[220px] truncate text-muted" title={ev.reason || undefined}>
          {ev.reason || '—'}
        </td>
        <td className="px-2 py-1.5 whitespace-nowrap text-muted">阶段 {ev.stage}</td>
        <td className={cn('px-2 py-1.5 whitespace-nowrap font-medium', verdictColor)}>{ev.verdict}</td>
      </tr>
      {open && (
        <tr className="border-b border-border/40 bg-elevated/30">
          <td colSpan={8} className="px-6 py-2">
            {statsByStage.length === 0 ? (
              <div className="py-1 text-[10px] text-muted">该事件无对应阶段成员数据</div>
            ) : (
              <div className="flex flex-col gap-3">
                {ev.sub_events && ev.sub_events.length > 1 && (
                  <div className="rounded-md border border-border/60 bg-surface/60 px-2 py-1.5">
                    <div className="mb-1 text-[10px] font-medium text-muted">当日事件明细</div>
                    <div className="flex flex-col gap-0.5">
                      {ev.sub_events.map((s, i) => (
                        <div key={i} className="text-[10px] text-muted">
                          <span className="text-foreground/80">{s.event}</span>
                          {s.name && <span> · {s.name}</span>}
                          {s.boards != null && s.boards !== '' && <span> · {s.boards}</span>}
                          <span className="text-muted/60"> · {s.verdict} · 阶段{s.stage}</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
                {statsByStage.map(({ stage, stats }) => (
                  <div key={`${stage.chain}:${stage.stage}`}>
                    {statsByStage.length > 1 && (
                      <div className="mb-1 text-[10px] font-medium text-muted">
                        阶段 {stage.stage} · {stage.status}
                      </div>
                    )}
                    {stats.length === 0 ? (
                      <div className="py-1 text-[10px] text-muted">阶段内暂无涨停成员</div>
                    ) : (
                      <div className="grid grid-cols-1 gap-2 md:grid-cols-3">
                        {ROLE_GROUPS.map(role => {
                          const rows = stats.filter(s => s.member.role === role)
                          if (!rows.length) return null
                          return (
                            <div key={role} className="rounded-md border border-border/60 bg-surface/60">
                              <div className="border-b border-border/40 px-2 py-1 text-[10px] font-medium text-muted">
                                {ROLE_LABEL[role]} · 截至 {fmtMD(ev.date)}
                              </div>
                              <div className="max-h-56 overflow-auto">
                                <table className="w-full border-collapse text-[10px]">
                                  <tbody>
                                    {rows.map(s => (
                                      <tr key={s.member.symbol} className="border-b border-border/30 last:border-0">
                                        <td className="px-2 py-1 whitespace-nowrap">
                                          <span className="text-foreground">{s.member.name}</span>
                                          <span className="ml-1 text-muted/60">{s.member.code}</span>
                                        </td>
                                        <td className="px-2 py-1 whitespace-nowrap text-right text-muted">
                                          {BOARD_ROLES.has(role)
                                            ? `${s.boards ?? s.member.max_boards}板`
                                            : `${s.limitUps ?? s.member.limit_count}次`}
                                        </td>
                                        <td className={cn('px-2 py-1 whitespace-nowrap text-right font-medium',
                                          (s.ret ?? 0) >= 0 ? 'text-red-400' : 'text-emerald-400')}>
                                          {fmtPct(s.ret ?? s.member.ret)}
                                        </td>
                                      </tr>
                                    ))}
                                  </tbody>
                                </table>
                              </div>
                            </div>
                          )
                        })}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </td>
        </tr>
      )}
    </>
  )
}
