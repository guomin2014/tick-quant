import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { AlertCircle, ChevronDown, ChevronRight, Plus, RefreshCw, Repeat, RotateCcw, Settings2, Trash2, X } from 'lucide-react'
import {
  api,
  type ConceptCycleEvent,
  type ConceptCycleMember,
  type ConceptCycleRole,
  type ConceptCycleStage,
  type ConceptCycleStageSetting,
  type ConceptLeaderCycleAnalysis,
  type ConceptLeaderMappingRule,
  type ConceptLeaderStockMappingRule,
  type ConceptLeaderTab,
} from '@/lib/api'
import { storage } from '@/lib/storage'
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
  leader: '连板龙', trend: '趋势龙', aux: '辅龙', rear: '后排',
  follow: '跟风', patch_leader: '补涨龙', patch: '补涨', misc: '杂毛',
}
const ROLE_ORDER: Record<string, number> = {
  leader: 0, trend: 1, aux: 2, rear: 3,
  follow: 4, patch_leader: 5, patch: 6, misc: 7,
}
/** 标记类型下拉可选项 (与 ROLE_ORDER 一致) */
const ROLE_TYPES: readonly ConceptCycleRole[] = ['leader', 'trend', 'aux', 'rear', 'follow', 'patch_leader', 'patch', 'misc']
const ROLE_TYPE_SET = new Set<string>(ROLE_TYPES)

/** 事件行可编辑字段 */
type EditableEventField = 'event' | 'sentiment' | 'verdict'

/** 发送给后端的编辑负载 (snake_case 字段名与 api.conceptLeaderCycleEdit 对应) */
interface CycleEditPayload {
  memberRole?: { chain: number; stage: number; symbol: string; role: string | null } | null
  eventEdits?: { date: string; chain?: number; stage?: number; sentiment?: string; event?: string; verdict?: string }[] | null
}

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

/** 截止 iso 之前的最后一个交易日 (dates 需升序) */
function prevTradingDay(dates: string[], iso: string): string | null {
  let prev: string | null = null
  for (const d of dates) {
    if (d < iso) prev = d
    else break
  }
  return prev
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
  const [hideMisc, setHideMisc] = useState(() => storage.conceptLeaderCycleHideMisc.get(false))
  const [editBusy, setEditBusy] = useState(false)
  const [editError, setEditError] = useState('')
  const startedAtRef = useRef(0)
  // 手动阶段划分: stageDefs 为已保存口径, stageDraft 为设置面板编辑草稿
  const [stageDefs, setStageDefs] = useState<ConceptCycleStageSetting[]>(
    () => storage.conceptLeaderCycleManualStages.get({})[tab.key] ?? [],
  )
  const [stageDraft, setStageDraft] = useState<ConceptCycleStageSetting[] | null>(null)
  const [showStageSettings, setShowStageSettings] = useState(false)

  /** 手动编辑 (角色标记/事件字段): 后端直接改写已存记录并返回最新内容 */
  const handleEdit = useCallback(async (payload: CycleEditPayload) => {
    const fp = data?.fingerprint
    if (!fp || editBusy) return
    setEditBusy(true)
    setEditError('')
    try {
      const res = await api.conceptLeaderCycleEdit({ fingerprint: fp, ...payload })
      setData(res)
    } catch (e) {
      setEditError(e instanceof Error ? e.message : String(e))
    } finally {
      setEditBusy(false)
    }
  }, [data?.fingerprint, editBusy])

  const handleHideMisc = useCallback((v: boolean) => {
    setHideMisc(v)
    storage.conceptLeaderCycleHideMisc.set(v)
  }, [])

  /** 按手动标记的连板龙重跑状态机: 阶段时间/情绪判定重算, 类型标记保留 */
  const handleRefresh = useCallback(async () => {
    const fp = data?.fingerprint
    if (!fp || editBusy || loading) return
    setEditBusy(true)
    setEditError('')
    try {
      const res = await api.conceptLeaderCycleRefresh({ fingerprint: fp })
      setData(res)
      setExpanded(null)
    } catch (e) {
      setEditError(e instanceof Error ? e.message : String(e))
    } finally {
      setEditBusy(false)
    }
  }, [data?.fingerprint, editBusy, loading])

  /** 锚定龙头候选: 当前结果中出现过的全部标的 (龙头 + 成员 + 事件个股) */
  const leaderOptions = useMemo(() => {
    const map = new Map<string, string>()
    const put = (sym?: string | null, name?: string | null, code?: string | null) => {
      if (!sym || map.has(sym)) return
      map.set(sym, `${name || sym.split('.')[0]}${code ? ` (${code})` : ''}`)
    }
    for (const ch of data?.chains ?? []) {
      for (const st of ch.stages ?? []) {
        put(st.leader)
        for (const m of st.members ?? []) put(m.symbol, m.name, m.code)
      }
    }
    for (const r of data?.daily ?? []) put(r.leader, r.leader_name)
    return [...map.entries()].map(([symbol, label]) => ({ symbol, label }))
  }, [data])

  /** 打开阶段设置页面: 以已保存口径为草稿, 无保存记录时给一行空记录 */
  const openStageSettings = useCallback(() => {
    setEditError('')
    setStageDraft((stageDefs.length ? stageDefs : [{ name: '', start: '', end: '', leader: '' }]).map(r => ({ ...r })))
    setShowStageSettings(true)
  }, [stageDefs])

  const closeStageSettings = useCallback(() => {
    setShowStageSettings(false)
    setStageDraft(null)
    setEditError('')
  }, [])

  const addStageRow = useCallback(() => {
    setStageDraft(prev => [...(prev ?? []), { name: '', start: '', end: '', leader: '' }])
  }, [])

  const removeStageRow = useCallback((i: number) => {
    setStageDraft(prev => (prev ?? []).filter((_, j) => j !== i))
  }, [])

  const updateDraftRow = useCallback((i: number, patch: Partial<ConceptCycleStageSetting>) => {
    setStageDraft(prev => (prev ?? []).map((r, j) => (j === i ? { ...r, ...patch } : r)))
  }, [])

  const requestParams = useCallback(() => ({
    tabKey: tab.key,
    windowDays: params.windowDays,
    recentDays: params.recentDays,
    leaderDays: params.leaderDays,
    topN: params.topN,
    mappings: params.mappings,
    excludedConcepts: params.excludedConcepts,
    stockMappings: params.stockMappings,
    manualStages: stageDefs.length ? stageDefs : undefined,
  }), [tab.key, params, stageDefs])

  const persistStageDefs = useCallback((defs: ConceptCycleStageSetting[]) => {
    const map = storage.conceptLeaderCycleManualStages.get({})
    if (defs.length) map[tab.key] = defs
    else delete map[tab.key]
    storage.conceptLeaderCycleManualStages.set(map)
  }, [tab.key])

  const compute = useCallback(async (nextOsc?: number, nextStages?: ConceptCycleStageSetting[]) => {
    const osc = nextOsc ?? oscDays
    const stages = nextStages ?? stageDefs
    setLoading(true)
    setError('')
    setElapsed(0)
    startedAtRef.current = Date.now()
    try {
      const res = await api.conceptLeaderCycleAnalyze({
        ...requestParams(),
        oscillationDays: osc,
        manualStages: stages.length ? stages : undefined,
      })
      setData(res)
      setExpanded(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }, [requestParams, oscDays, stageDefs])

  const handleOscChange = useCallback((value: number) => {
    setOscDays(value)
    if (!loading) void compute(value)
  }, [compute, loading])

  /** 保存手动阶段划分: 校验后持久化并按新口径重算 */
  const handleSaveStages = useCallback(() => {
    const draft = stageDraft ?? stageDefs
    const defs = draft
      .map(r => ({
        name: r.name.trim(),
        start: r.start.trim(),
        end: r.end.trim(),
        leader: r.leader.trim(),
      }))
      .filter(r => r.start || r.end || r.leader || r.name)
    for (const r of defs) {
      if (!r.start || !r.end) {
        setEditError('阶段设置: 每行必须填写开始与结束日期')
        return
      }
      if (r.start > r.end) {
        setEditError(`阶段设置: ${r.name || r.start} 开始日期晚于结束日期`)
        return
      }
    }
    // 阶段区间为闭区间, 排序后相邻区间不得重叠
    const ordered = [...defs].sort((a, b) => a.start.localeCompare(b.start))
    for (let i = 1; i < ordered.length; i++) {
      if (ordered[i].start <= ordered[i - 1].end) {
        setEditError(
          `阶段设置: ${ordered[i - 1].name || ordered[i - 1].start} 与 ${ordered[i].name || ordered[i].start} 日期区间重叠`,
        )
        return
      }
    }
    setEditError('')
    setStageDefs(defs)
    setStageDraft(null)
    setShowStageSettings(false)
    persistStageDefs(defs)
    void compute(undefined, defs)
  }, [stageDraft, stageDefs, compute, persistStageDefs])

  /** 清除手动阶段划分, 恢复算法自动划分 */
  const handleResetStages = useCallback(() => {
    setStageDefs([])
    setStageDraft(null)
    setShowStageSettings(false)
    persistStageDefs([])
    void compute(undefined, [])
  }, [compute, persistStageDefs])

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
  const dailyDates = useMemo(() => [...(data?.daily ?? []).map(d => d.date)].sort(), [data])
  const generatedAt = data?.generated_at ?? data?.updated_at
    ? new Date((data?.generated_at ?? data?.updated_at) as string).toLocaleString('zh-CN', { hour12: false })
    : null

  const toggleRow = (key: string) => setExpanded(prev => (prev === key ? null : key))

  return (
    <>
    <Modal
      active={!showStageSettings}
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
            情绪周期 · {tab.label}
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
          {editError && (
            <span className="text-[10px] text-danger max-w-[220px] truncate" title={editError}>
              编辑失败: {editError}
            </span>
          )}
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
          <label className="flex items-center gap-1 text-[11px] text-muted cursor-pointer">
            <input
              type="checkbox"
              checked={hideMisc}
              onChange={e => handleHideMisc(e.target.checked)}
              className="accent-accent"
            />
            隐藏杂毛
          </label>
          <button
            onClick={openStageSettings}
            disabled={loading}
            aria-label="设置"
            title={stageDefs.length
              ? `设置 (已保存 ${stageDefs.length} 个阶段, 点击修改阶段划分)`
              : '设置: 手动指定各阶段起止与锚定龙头, 保存后按此重建'}
            className={cn(
              'flex items-center justify-center rounded p-1 text-[11px] transition-colors cursor-pointer disabled:opacity-50',
              stageDefs.length
                ? 'text-accent bg-accent/10 hover:bg-accent/20'
                : 'text-muted hover:text-foreground hover:bg-elevated/60',
            )}
          >
            <Settings2 className="h-3.5 w-3.5" />
          </button>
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
                      dailyDates={dailyDates}
                      busy={editBusy}
                      hideMisc={hideMisc}
                      onEdit={handleEdit}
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
      <div className="flex items-center gap-3 px-4 py-1.5 border-t border-border shrink-0">
        <span className="text-[10px] text-muted">
          纯本地规则判定 (龙头生命周期 → 震荡观察 → 接力确认/退潮), 无 AI · 结果缓存在本地
        </span>
        <div className="ml-auto flex items-center gap-2">
          {data && !loading && (
            <button
              onClick={() => void handleRefresh()}
              disabled={editBusy}
              title="按手动标记的连板龙重跑状态机: 重算各阶段时间与情绪判定, 保留类型标记"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-btn text-[11px] font-medium text-foreground bg-elevated border border-border hover:bg-elevated/80 transition-colors cursor-pointer disabled:opacity-50"
            >
              <RefreshCw className={cn('h-3.5 w-3.5', editBusy && 'animate-spin')} />刷新
            </button>
          )}
          {data && !loading && (
            <button
              onClick={() => void handleResetStages()}
              disabled={editBusy}
              title="丢弃全部手动修改 (含阶段划分), 由后端算法重新生成各阶段"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-btn text-[11px] font-medium text-foreground bg-elevated border border-border hover:bg-elevated/80 transition-colors cursor-pointer disabled:opacity-50"
            >
              <RotateCcw className="h-3.5 w-3.5" />恢复默认
            </button>
          )}
          <button
            onClick={onClose}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-btn text-[11px] font-medium text-foreground bg-elevated border border-border hover:bg-elevated/80 transition-colors cursor-pointer"
          >
            <X className="h-3.5 w-3.5" />关闭
          </button>
        </div>
      </div>
    </Modal>

    {/* 阶段设置页面: 手动划分各阶段起止与锚定龙头 */}
    {showStageSettings && (
      <Modal
        onClose={closeStageSettings}
        labelledBy="concept-leader-stage-settings-title"
        overlayClassName="fixed inset-0 z-[60] flex items-center justify-center bg-black/50 backdrop-blur-sm"
        panelClassName="w-[92vw] max-w-[860px] max-h-[85vh] bg-surface border border-border rounded-card shadow-xl flex flex-col"
      >
        <div className="flex items-center gap-2 border-b border-border px-4 py-2.5 shrink-0">
          <Settings2 className="h-4 w-4 text-accent shrink-0" />
          <span id="concept-leader-stage-settings-title" className="text-sm font-medium text-foreground">
            阶段设置
          </span>
          <span className="text-[10px] text-muted truncate">
            {tab.label} · 保存后按给定区间与锚定龙头重新构建各阶段
          </span>
          <button
            aria-label="关闭"
            onClick={closeStageSettings}
            className="ml-auto p-1 rounded hover:bg-elevated transition-colors cursor-pointer"
          >
            <X className="h-4 w-4 text-muted" />
          </button>
        </div>
        <div className="flex-1 min-h-0 overflow-auto px-4 py-3">
          <table className="w-full border-collapse text-[11px]">
            <thead>
              <tr className="border-b border-border/60 text-left text-muted">
                <th className="px-1.5 py-1.5 font-medium w-36">阶段名称</th>
                <th className="px-1.5 py-1.5 font-medium w-40">开始时间</th>
                <th className="px-1.5 py-1.5 font-medium w-40">结束时间</th>
                <th className="px-1.5 py-1.5 font-medium">锚定龙头</th>
                <th className="w-8" />
              </tr>
            </thead>
            <tbody>
              {(stageDraft ?? []).map((r, i) => (
                <tr key={i} className="border-b border-border/30 last:border-0">
                  <td className="px-1 py-1">
                    <input
                      value={r.name}
                      disabled={loading}
                      placeholder={`阶段${i + 1}`}
                      onChange={e => updateDraftRow(i, { name: e.target.value })}
                      className="w-full rounded border border-border bg-elevated/60 px-1.5 py-1 text-[11px] text-foreground outline-none focus:border-accent/60 disabled:opacity-50"
                    />
                  </td>
                  <td className="px-1 py-1">
                    <input
                      type="date"
                      value={r.start}
                      disabled={loading}
                      onChange={e => updateDraftRow(i, { start: e.target.value })}
                      className="w-full rounded border border-border bg-elevated/60 px-1 py-1 text-[11px] text-foreground outline-none focus:border-accent/60 disabled:opacity-50"
                    />
                  </td>
                  <td className="px-1 py-1">
                    <input
                      type="date"
                      value={r.end}
                      disabled={loading}
                      onChange={e => updateDraftRow(i, { end: e.target.value })}
                      className="w-full rounded border border-border bg-elevated/60 px-1 py-1 text-[11px] text-foreground outline-none focus:border-accent/60 disabled:opacity-50"
                    />
                  </td>
                  <td className="px-1 py-1">
                    <input
                      value={r.leader}
                      disabled={loading}
                      list="cycle-stage-leader-options"
                      placeholder="代码 / 名称 / 留空按当日最高板自动选"
                      onChange={e => updateDraftRow(i, { leader: e.target.value })}
                      className="w-full rounded border border-border bg-elevated/60 px-1.5 py-1 text-[11px] text-foreground outline-none focus:border-accent/60 disabled:opacity-50"
                    />
                  </td>
                  <td className="px-1 py-1">
                    <button
                      onClick={() => removeStageRow(i)}
                      disabled={loading}
                      title="删除该阶段"
                      className="p-1 rounded text-muted hover:text-danger transition-colors cursor-pointer disabled:opacity-50"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </td>
                </tr>
              ))}
              {(stageDraft ?? []).length === 0 && (
                <tr>
                  <td colSpan={5} className="px-2 py-6 text-center text-[11px] text-muted">
                    暂无阶段记录, 点击下方「添加阶段」开始划分
                  </td>
                </tr>
              )}
            </tbody>
          </table>
          <datalist id="cycle-stage-leader-options">
            {leaderOptions.map(o => (
              <option key={o.symbol} value={o.symbol}>{o.label}</option>
            ))}
          </datalist>
          <p className="mt-2 text-[10px] text-muted/80">
            锚定龙头支持完整代码 / 代码前缀 / 名称; 留空则按开始日题材内最高板自动选定。区间按交易日闭区间生效, 不可重叠。
          </p>
          {editError && (
            <div className="mt-2 flex items-start gap-1.5 rounded border border-danger/30 bg-danger/10 px-2 py-1.5 text-[11px] text-danger">
              <AlertCircle className="mt-px h-3.5 w-3.5 shrink-0" />
              <span>{editError}</span>
            </div>
          )}
        </div>
        <div className="flex items-center gap-2 border-t border-border px-4 py-2.5 shrink-0">
          {stageDefs.length > 0 && (
            <button
              onClick={handleResetStages}
              disabled={loading || editBusy}
              className="inline-flex items-center gap-1 px-2 py-1.5 rounded-btn text-[11px] text-muted hover:text-foreground transition-colors cursor-pointer disabled:opacity-50"
            >
              <RotateCcw className="h-3 w-3" />恢复自动划分
            </button>
          )}
          <button
            onClick={addStageRow}
            disabled={loading}
            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-btn text-[11px] text-foreground bg-elevated border border-border hover:bg-elevated/80 transition-colors cursor-pointer disabled:opacity-50"
          >
            <Plus className="h-3 w-3" />添加阶段
          </button>
          <div className="ml-auto flex items-center gap-2">
            <button
              onClick={closeStageSettings}
              disabled={loading}
              className="px-3 py-1.5 rounded-btn text-[11px] text-muted hover:text-foreground transition-colors cursor-pointer disabled:opacity-50"
            >
              取消
            </button>
            <button
              onClick={handleSaveStages}
              disabled={loading || editBusy}
              className="inline-flex items-center gap-1 px-3 py-1.5 rounded-btn text-[11px] font-medium text-white bg-accent hover:bg-accent/90 transition-colors cursor-pointer disabled:opacity-50"
            >
              保存并重建
            </button>
          </div>
        </div>
      </Modal>
    )}
    </>
  )
}

interface RowStat extends MemberStat {
  /** 生效类型 (手动标记 manual_role 优先于算法 role) */
  effRole: string
  marked: boolean
}

function CycleEventRows({
  ev,
  stages,
  open,
  onToggle,
  series,
  dailyDates,
  busy,
  hideMisc,
  onEdit,
}: {
  ev: ConceptCycleEvent
  stages: ConceptCycleStage[]
  open: boolean
  onToggle: () => void
  series: ConceptLeaderCycleAnalysis['series']
  dailyDates: string[]
  busy: boolean
  hideMisc: boolean
  onEdit: (payload: CycleEditPayload) => void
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
    if (!open) return [] as { stage: ConceptCycleStage; stats: RowStat[] }[]
    return stages.map(stage => ({
      stage,
      stats: (stage.members ?? [])
        .map(m => {
          const mark = m.manual_role
          const marked = typeof mark === 'string' && ROLE_TYPE_SET.has(mark)
          const effRole = marked ? mark : m.role
          return { ...memberStatAt(m, stage, ev.date, series), effRole, marked }
        })
        .filter(s => !(hideMisc && s.effRole === 'misc'))
        .sort((a, b) => (ROLE_ORDER[a.effRole] ?? 9) - (ROLE_ORDER[b.effRole] ?? 9)
          || (b.ret ?? -999) - (a.ret ?? -999)),
    }))
  }, [open, stages, ev.date, series, hideMisc])

  // ---- 事件行字段行内编辑 (情绪/事件/判定) ----
  const [editCell, setEditCell] = useState<{ field: EditableEventField; draft: string } | null>(null)
  const editCancelRef = useRef(false)

  const fieldValue = (f: EditableEventField): string =>
    f === 'event' ? (ev.event ?? '') : f === 'sentiment' ? (ev.sentiment ?? '') : (ev.verdict ?? '')

  const startEdit = (field: EditableEventField) => {
    if (busy) return
    editCancelRef.current = false
    setEditCell({ field, draft: fieldValue(field) })
  }

  const saveEdit = () => {
    const cell = editCell
    setEditCell(null)
    if (!cell || editCancelRef.current) return
    const v = cell.draft.trim()
    if (!v || v === fieldValue(cell.field)) return
    onEdit({ eventEdits: [{ date: ev.date, chain: ev.chain, stage: ev.stage, [cell.field]: v }] })
  }

  const renderEditable = (field: EditableEventField, display: ReactNode, className?: string) => {
    if (editCell?.field === field) {
      return (
        <input
          autoFocus
          value={editCell.draft}
          disabled={busy}
          onClick={e => e.stopPropagation()}
          onChange={e => setEditCell(c => (c ? { ...c, draft: e.target.value } : c))}
          onBlur={saveEdit}
          onKeyDown={e => {
            if (e.key === 'Enter') {
              e.preventDefault()
              saveEdit()
            } else if (e.key === 'Escape') {
              editCancelRef.current = true
              setEditCell(null)
            }
          }}
          className="w-full min-w-[60px] rounded border border-accent/50 bg-elevated px-1 py-0.5 text-[11px] text-foreground outline-none"
        />
      )
    }
    return (
      <span
        onClick={e => {
          e.stopPropagation()
          startEdit(field)
        }}
        title="点击编辑"
        className={cn('cursor-text rounded px-0.5 -mx-0.5 hover:bg-elevated/70', className)}
      >
        {display}
      </span>
    )
  }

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
        <td className="px-2 py-1.5 text-foreground leading-4">
          {renderEditable('event', ev.event || '—', 'font-medium')}
        </td>
        <td className="px-2 py-1.5 leading-4" title={ev.name || undefined}>
          {ev.symbol ? (
            <span className="text-foreground">{ev.name || ev.symbol.split('.')[0]}</span>
          ) : (
            <span className="text-muted">—</span>
          )}
        </td>
        <td className="px-2 py-1.5 whitespace-nowrap text-muted">{ev.boards ?? '—'}</td>
        <td className="px-2 py-1.5 whitespace-nowrap">
          <span className="text-foreground/90">
            {renderEditable('sentiment', ev.sentiment || '—')}
            <span className="ml-1 text-[10px] text-muted">
              涨{ev.limit_ups ?? '—'}跌{ev.limit_downs ?? '—'}
            </span>
          </span>
        </td>
        <td className="px-2 py-1.5 max-w-[220px] truncate text-muted" title={ev.reason || undefined}>
          {ev.reason || '—'}
        </td>
        <td className="px-2 py-1.5 whitespace-nowrap text-muted">阶段 {ev.stage}</td>
        <td className={cn('px-2 py-1.5 whitespace-nowrap font-medium', verdictColor)}>
          {renderEditable('verdict', ev.verdict || '—')}
        </td>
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
                {statsByStage.map(({ stage, stats }) => {
                  const baseDay = prevTradingDay(dailyDates, stage.start)
                  return (
                    <div key={`${stage.chain}:${stage.stage}`} className="rounded-md border border-border/60 bg-surface/60">
                      {stats.length === 0 ? (
                        <div className="px-2 py-1.5 text-[10px] text-muted">
                          {hideMisc ? '阶段内成员均为杂毛 (已隐藏)' : '阶段内暂无涨停成员'}
                        </div>
                      ) : (
                        <table className="w-full border-collapse text-[11px]">
                          <thead>
                            <tr className="border-b border-border/60">
                              <th colSpan={6} className="px-2 py-1 text-left text-[10px] font-medium text-muted">
                                阶段{stage.stage}{stage.name ? ` · ${stage.name}` : ''} · {stage.status} · 统计区间 {fmtMD(stage.start)} ~ {fmtMD(ev.date)}
                                {baseDay ? ` · 涨幅基准 ${fmtMD(baseDay)} 收盘` : ''}
                              </th>
                            </tr>
                            <tr className="border-b border-border text-left text-muted">
                              <th className="px-2 py-1.5 font-medium">代码</th>
                              <th className="px-2 py-1.5 font-medium">名称</th>
                              <th className="px-2 py-1.5 font-medium">类型</th>
                              <th className="px-2 py-1.5 font-medium text-right">涨停次数</th>
                              <th className="px-2 py-1.5 font-medium text-right">涨幅</th>
                              <th className="px-2 py-1.5 font-medium">操作</th>
                            </tr>
                          </thead>
                          <tbody>
                            {stats.map(s => (
                              <tr key={s.member.symbol} className="border-b border-border/30 last:border-0 hover:bg-elevated/40">
                                <td className="px-2 py-1 whitespace-nowrap text-muted">{s.member.code}</td>
                                <td className="px-2 py-1 whitespace-nowrap text-foreground">{s.member.name}</td>
                                <td className="px-2 py-1 whitespace-nowrap">
                                  <span
                                    className={cn('font-medium', s.marked ? 'text-accent' : 'text-foreground/80')}
                                    title={s.marked ? '手动标记' : '自动判定'}
                                  >
                                    {ROLE_LABEL[s.effRole] ?? s.effRole}
                                  </span>
                                </td>
                                <td className="px-2 py-1 whitespace-nowrap text-right text-muted">
                                  {s.limitUps ?? s.member.limit_count}
                                </td>
                                <td className={cn('px-2 py-1 whitespace-nowrap text-right font-medium',
                                  (s.ret ?? s.member.ret ?? 0) >= 0 ? 'text-red-400' : 'text-emerald-400')}>
                                  {fmtPct(s.ret ?? s.member.ret)}
                                </td>
                                <td className="px-2 py-1 whitespace-nowrap">
                                  <select
                                    value={s.marked ? s.effRole : ''}
                                    disabled={busy}
                                    onChange={e => onEdit({
                                      memberRole: {
                                        chain: stage.chain,
                                        stage: stage.stage,
                                        symbol: s.member.symbol,
                                        role: e.target.value || null,
                                      },
                                    })}
                                    title="标记类型 (恢复自动 = 跟随算法判定; 标记连板龙会切换该阶段龙头)"
                                    className="rounded border border-border bg-elevated/60 px-1 py-0.5 text-[10px] text-foreground disabled:opacity-50"
                                  >
                                    <option value="">自动·{ROLE_LABEL[s.member.role] ?? s.member.role}</option>
                                    {ROLE_TYPES.map(r => (
                                      <option key={r} value={r}>{ROLE_LABEL[r]}</option>
                                    ))}
                                  </select>
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      )}
                    </div>
                  )
                })}
              </div>
            )}
          </td>
        </tr>
      )}
    </>
  )
}
