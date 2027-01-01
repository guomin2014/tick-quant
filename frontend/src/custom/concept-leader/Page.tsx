import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AlertCircle, ArrowDown, ArrowUp, ArrowUpDown, Crown, Flame, Plus, RefreshCw, Repeat, Settings2, X } from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { EmptyState } from '@/components/EmptyState'
import { ErrorState } from '@/components/ErrorState'
import { Modal } from '@/components/Modal'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'
import {
  api,
  type ConceptCycleConfig,
  type ConceptCycleStageSetting,
  type ConceptLeaderCell,
  type ConceptLeaderCycleAnalysis,
  type ConceptLeaderCycleStoredConfig,
  type ConceptLeaderStock,
  type ConceptLeaderTab,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import {
  storage,
  type ConceptLeaderConfig,
  type ConceptLeaderMappingRule,
  type ConceptLeaderStockMappingRule,
} from '@/lib/storage'
import { priceColorClass } from '@/lib/format'
import { cn } from '@/lib/cn'
import { toNavItems, type NavItem } from '@/lib/listNav'
import { AiAnalysisDialog } from './AiAnalysisDialog'
import { CycleDialog } from './CycleDialog'
import { CycleSettingsDialog, type CycleMode } from './CycleSettingsDialog'
import { buildCycleDecorations, cycleStagesToSettings, getLatestCycleStatus, normalizeCycleConfig, sentimentColorClass } from './cycleView'
import {
  BOARD_FILTER_TABS,
  DEFAULT_BOARD_FILTER_KEYS,
  matchesBoardFilters,
  type BoardFilterKey,
} from '@/lib/boardFilter'

const DEFAULT_CONFIG: ConceptLeaderConfig = {
  topN: 10,
  windowDays: 30,
  recentDays: 3,
  leaderDays: 5,
  mappings: [],
  stockMappings: [],
  excludedConcepts: [],
  minLimitCount: 0,
  recentLimitDays: 0,
}

function clampInt(v: unknown, lo: number, hi: number, fallback: number): number {
  const n = typeof v === 'number' ? v : Number(v)
  if (!Number.isFinite(n)) return fallback
  return Math.max(lo, Math.min(hi, Math.round(n)))
}

/** 规范化本地/后端配置 (缺字段补默认值, 数值收敛到合法区间) */
function parseConfig(raw: unknown): ConceptLeaderConfig {
  const c = (raw && typeof raw === 'object' ? raw : {}) as Partial<ConceptLeaderConfig>
  const mappings: ConceptLeaderMappingRule[] = Array.isArray(c.mappings)
    ? c.mappings.map(m => ({
        from: String(m?.from ?? ''),
        to: String(m?.to ?? ''),
        start_date: m?.start_date ? String(m.start_date) : undefined,
        end_date: m?.end_date ? String(m.end_date) : undefined,
      }))
    : []
  const stockMappings: ConceptLeaderStockMappingRule[] = Array.isArray(c.stockMappings)
    ? c.stockMappings.map(m => ({
        symbol: String(m?.symbol ?? ''),
        name: m?.name ? String(m.name) : undefined,
        to: String(m?.to ?? ''),
        start_date: m?.start_date ? String(m.start_date) : undefined,
        end_date: m?.end_date ? String(m.end_date) : undefined,
      }))
    : []
  const excludedConcepts = Array.isArray(c.excludedConcepts)
    ? Array.from(new Set(c.excludedConcepts.map(x => String(x ?? '').trim()).filter(Boolean)))
    : []
  return {
    topN: clampInt(c.topN, 1, 50, DEFAULT_CONFIG.topN),
    windowDays: clampInt(c.windowDays, 1, 250, DEFAULT_CONFIG.windowDays),
    recentDays: clampInt(c.recentDays, 1, 60, DEFAULT_CONFIG.recentDays),
    leaderDays: clampInt(c.leaderDays, 1, 60, DEFAULT_CONFIG.leaderDays),
    mappings,
    stockMappings,
    excludedConcepts,
    minLimitCount: clampInt(c.minLimitCount, 0, 999, DEFAULT_CONFIG.minLimitCount),
    recentLimitDays: clampInt(c.recentLimitDays, 0, 250, DEFAULT_CONFIG.recentLimitDays),
  }
}

function loadConfig(): ConceptLeaderConfig {
  return parseConfig(storage.conceptLeaderConfig.getOrNull())
}

/** 规范化情绪周期阶段列表 (丢弃起止时间缺失的旧数据) */
function parseCycleStages(raw: unknown): ConceptCycleStageSetting[] {
  if (!Array.isArray(raw)) return []
  const out: ConceptCycleStageSetting[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const r = item as Record<string, unknown>
    const start = String(r.start ?? '').trim()
    const end = String(r.end ?? '').trim()
    if (!start || !end) continue
    out.push({
      name: String(r.name ?? '').trim(),
      start,
      end,
      leader: String(r.leader ?? '').trim(),
    })
  }
  return out
}

/** 规范化后端/本地缓存中的情绪周期配置 (缺字段补默认值) */
function parseCycleStoredConfig(raw: unknown): ConceptLeaderCycleStoredConfig {
  const c = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>
  const modes: Record<string, 'default' | 'custom'> = {}
  if (c.modes && typeof c.modes === 'object' && !Array.isArray(c.modes)) {
    for (const [key, value] of Object.entries(c.modes as Record<string, unknown>)) {
      if (!key) continue
      if (value === 'default' || value === 'custom') modes[key] = value
    }
  }
  const manualStages: Record<string, ConceptCycleStageSetting[]> = {}
  if (c.manualStages && typeof c.manualStages === 'object' && !Array.isArray(c.manualStages)) {
    for (const [key, value] of Object.entries(c.manualStages as Record<string, unknown>)) {
      const stages = parseCycleStages(value)
      if (key && stages.length) manualStages[key] = stages
    }
  }
  const configs: Record<string, Partial<ConceptCycleConfig>> = {}
  if (c.configs && typeof c.configs === 'object' && !Array.isArray(c.configs)) {
    for (const [key, value] of Object.entries(c.configs as Record<string, unknown>)) {
      if (!key || !value || typeof value !== 'object') continue
      configs[key] = normalizeCycleConfig(value as Partial<ConceptCycleConfig>)
    }
  }
  return {
    modes,
    manualStages,
    configs,
    hideMisc: c.hideMisc === true,
  }
}

function readLocalCycleStoredConfig(): ConceptLeaderCycleStoredConfig {
  return parseCycleStoredConfig({
    modes: storage.conceptLeaderCycleModes.getOrNull() ?? {},
    manualStages: storage.conceptLeaderCycleManualStages.getOrNull() ?? {},
    configs: storage.conceptLeaderCycleConfigs.getOrNull() ?? {},
    hideMisc: storage.conceptLeaderCycleHideMisc.getOrNull() ?? false,
  })
}

function hasLocalCycleStoredConfig(): boolean {
  return (
    storage.conceptLeaderCycleModes.getOrNull() != null
    || storage.conceptLeaderCycleManualStages.getOrNull() != null
    || storage.conceptLeaderCycleConfigs.getOrNull() != null
    || storage.conceptLeaderCycleHideMisc.getOrNull() != null
  )
}

function writeLocalCycleStoredConfig(cfg: ConceptLeaderCycleStoredConfig): void {
  storage.conceptLeaderCycleModes.set(cfg.modes)
  storage.conceptLeaderCycleManualStages.set(cfg.manualStages)
  storage.conceptLeaderCycleConfigs.set(cfg.configs)
  storage.conceptLeaderCycleHideMisc.set(cfg.hideMisc)
}

/** 所有数值配置统一收敛为合法整数, 避免旧本地配置/热更新状态缺字段时拼出非法查询参数 */
function sanitizeConfig(c: ConceptLeaderConfig): ConceptLeaderConfig {
  return {
    ...c,
    topN: clampInt(c.topN, 1, 50, DEFAULT_CONFIG.topN),
    windowDays: clampInt(c.windowDays, 1, 250, DEFAULT_CONFIG.windowDays),
    recentDays: clampInt(c.recentDays, 1, 60, DEFAULT_CONFIG.recentDays),
    leaderDays: clampInt(c.leaderDays, 1, 60, DEFAULT_CONFIG.leaderDays),
    minLimitCount: clampInt(c.minLimitCount, 0, 999, DEFAULT_CONFIG.minLimitCount),
    recentLimitDays: clampInt(c.recentLimitDays, 0, 250, DEFAULT_CONFIG.recentLimitDays),
  }
}

/** 只把完整且日期区间有效的规则发给后端, 避免编辑中途触发 400 */
function activeMappings(mappings: ConceptLeaderMappingRule[]): ConceptLeaderMappingRule[] {
  const out: ConceptLeaderMappingRule[] = []
  for (const rule of mappings) {
    const from = rule.from.trim()
    const to = rule.to.trim()
    if (!from || !to) continue
    const start = rule.start_date?.trim() || undefined
    const end = rule.end_date?.trim() || undefined
    if (start && end && start > end) continue
    out.push({ from, to, start_date: start, end_date: end })
  }
  return out
}

/** 只把完整且日期区间有效的标的映射规则发给后端 */
function activeStockMappings(
  rules: ConceptLeaderStockMappingRule[],
): ConceptLeaderStockMappingRule[] {
  const out: ConceptLeaderStockMappingRule[] = []
  for (const rule of rules) {
    const symbol = rule.symbol.trim()
    const to = rule.to.trim()
    if (!symbol || !to) continue
    const start = rule.start_date?.trim() || undefined
    const end = rule.end_date?.trim() || undefined
    if (start && end && start > end) continue
    out.push({ symbol, to, start_date: start, end_date: end })
  }
  return out
}

const BOARD_FILTER_KEY_SET = new Set<string>(BOARD_FILTER_TABS.map(t => t.key))

function loadBoardFilters(): Set<BoardFilterKey> {
  const raw = storage.conceptLeaderBoard.get([])
  const valid = raw.filter((k): k is BoardFilterKey => BOARD_FILTER_KEY_SET.has(k))
  return new Set(valid.length ? valid : DEFAULT_BOARD_FILTER_KEYS)
}

/** 表格内百分比格式: 与参考表格一致, 正数不带 + 号 */
function fmtCellPct(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${(v * 100).toFixed(2)}%`
}

/** 涨跌停日配色: 跌停绿 / 一字紫 / T字橙 / 其余涨停红 */
function limitToneClass(type: string): string {
  if (type.includes('跌停')) return 'bg-green-600'
  if (type.includes('一字')) return 'bg-violet-700'
  if (type.includes('T字')) return 'bg-amber-500'
  return 'bg-red-600'
}

/** 固定列定义: 左右滚动时 sticky 的 6 列 (代码 / 名称 / 涨停统计 / 5日 / 10日 / 20日涨幅) */
const FIXED_TABLE_COLS = [
  { key: 'code', label: '代码', left: 0, width: 70, align: 'text-left' },
  { key: 'name', label: '名称', left: 70, width: 150, align: 'text-left' },
  { key: 'stats', label: '涨停统计', left: 220, width: 78, align: 'text-center' },
  { key: 'ret_5d', label: '5日涨幅', left: 298, width: 74, align: 'text-right' },
  { key: 'ret_10d', label: '10日涨幅', left: 372, width: 78, align: 'text-right' },
  { key: 'ret_20d', label: '20日涨幅', left: 450, width: 78, align: 'text-right' },
] as const

type SortKey = 'limit_count' | 'ret_5d' | 'ret_10d' | 'ret_20d'
interface SortSpec {
  key: SortKey
  dir: 'asc' | 'desc'
}

const COL_SORT_KEY: Partial<Record<(typeof FIXED_TABLE_COLS)[number]['key'], SortKey>> = {
  stats: 'limit_count',
  ret_5d: 'ret_5d',
  ret_10d: 'ret_10d',
  ret_20d: 'ret_20d',
}

const SORT_LABELS: Record<SortKey, string> = {
  limit_count: '涨停统计',
  ret_5d: '5日涨幅',
  ret_10d: '10日涨幅',
  ret_20d: '20日涨幅',
}

function sortValue(stock: ConceptLeaderStock, key: SortKey): number | null {
  switch (key) {
    case 'limit_count': return stock.limit_count
    case 'ret_5d': return stock.ret_5d
    case 'ret_10d': return stock.ret_10d
    case 'ret_20d': return stock.ret_20d
  }
}

/** 多字段排序: 按点击优先级依次比较; 空值始终沉底; 全部相等保持后端原始顺序 */
function sortStocks(rows: ConceptLeaderStock[], specs: SortSpec[]): ConceptLeaderStock[] {
  if (!specs.length) return rows
  return rows
    .map((stock, index) => ({ stock, index }))
    .sort((a, b) => {
      for (const spec of specs) {
        const av = sortValue(a.stock, spec.key)
        const bv = sortValue(b.stock, spec.key)
        if (av == null && bv == null) continue
        if (av == null) return 1
        if (bv == null) return -1
        if (av !== bv) return spec.dir === 'asc' ? av - bv : bv - av
      }
      return a.index - b.index
    })
    .map(item => item.stock)
}

function useNumberInput(
  value: number,
  min: number,
  max: number,
  onChange: (v: number) => void,
) {
  const [draft, setDraft] = useState(String(value))
  useEffect(() => setDraft(String(value)), [value])
  const commit = () => {
    const n = Number(draft)
    if (Number.isFinite(n) && Number.isInteger(n) && n >= min && n <= max) onChange(n)
    else setDraft(String(value))
  }
  const handleChange = (raw: string) => {
    setDraft(raw)
    const n = Number(raw)
    if (raw.trim() !== '' && Number.isFinite(n) && Number.isInteger(n) && n >= min && n <= max) {
      onChange(n)
    }
  }
  return { draft, commit, handleChange }
}

const NUMBER_INPUT_CLS =
  'h-7 w-20 rounded-md border border-border bg-base px-2 text-center text-xs tabular-nums text-foreground outline-none transition-colors focus:border-accent/50'

function NumberField({
  label,
  addonBefore,
  value,
  min,
  max,
  unit,
  onChange,
}: {
  label: string
  addonBefore?: string
  value: number
  min: number
  max: number
  unit?: string
  onChange: (v: number) => void
}) {
  const { draft, commit, handleChange } = useNumberInput(value, min, max, onChange)
  return (
    <label className="flex min-w-0 flex-col gap-1.5 text-[11px] text-muted">
      <span className="whitespace-pre-line">{label}</span>
      <span className="flex items-center gap-1.5 whitespace-nowrap">
        {addonBefore && <span className="text-[11px] text-muted">{addonBefore}</span>}
        <input
          type="number"
          min={min}
          max={max}
          value={draft}
          onChange={e => handleChange(e.target.value)}
          onBlur={commit}
          onKeyDown={e => {
            if (e.key === 'Enter') (e.target as HTMLInputElement).blur()
          }}
          className={NUMBER_INPUT_CLS}
        />
        {unit && <span className="text-[11px] text-muted">{unit}</span>}
      </span>
    </label>
  )
}

/** 行内数字条件: 前缀 输入框 后缀 (如「涨停次数 >= [ ] 次（0=不启用）」) */
function InlineNumberField({
  before,
  after,
  value,
  min,
  max,
  onChange,
}: {
  before: string
  after: string
  value: number
  min: number
  max: number
  onChange: (v: number) => void
}) {
  const { draft, commit, handleChange } = useNumberInput(value, min, max, onChange)
  return (
    <label className="flex items-center gap-1.5 text-[11px] text-muted">
      <span>{before}</span>
      <input
        type="number"
        min={min}
        max={max}
        value={draft}
        onChange={e => handleChange(e.target.value)}
        onBlur={commit}
        onKeyDown={e => {
          if (e.key === 'Enter') (e.target as HTMLInputElement).blur()
        }}
        className={NUMBER_INPUT_CLS}
      />
      <span>{after}</span>
    </label>
  )
}

function MappingEditor({
  rules,
  onChange,
}: {
  rules: ConceptLeaderMappingRule[]
  onChange: (rules: ConceptLeaderMappingRule[]) => void
}) {
  const updateRule = (idx: number, patch: Partial<ConceptLeaderMappingRule>) => {
    onChange(rules.map((r, i) => (i === idx ? { ...r, ...patch } : r)))
  }
  const inputCls =
    'h-7 rounded-md border border-border bg-base px-2 text-xs text-foreground outline-none focus:border-accent/50'
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="text-[13px] font-semibold text-foreground">分组名称映射</div>
          <div className="mt-0.5 text-[11px] text-muted">
            在指定交易日或时间段内，把A概念所有标的归入B概念统计（开始/结束留空表示不限，单日可将起止设为同一天）；
          </div>
        </div>
        <button
          onClick={() => onChange([...rules, { from: '', to: '' }])}
          className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-[11px] text-secondary transition-colors hover:border-accent/50 hover:text-accent"
        >
          <Plus className="h-3 w-3" />添加映射
        </button>
      </div>
      {rules.length === 0 ? (
        <div className="text-[11px] text-muted/60">未配置映射规则</div>
      ) : (
        <div className="flex flex-wrap gap-1.5">
          {rules.map((rule, idx) => (
            <div
              key={idx}
              className="flex flex-wrap items-center gap-1 rounded-lg border border-border/70 bg-base/40 px-2 py-1"
            >
              <input
                type="date"
                aria-label="映射开始日期"
                title="开始日期（留空=不限）"
                value={rule.start_date ?? ''}
                onChange={e => updateRule(idx, { start_date: e.target.value || undefined })}
                className={inputCls}
              />
              <span className="text-[11px] text-muted">~</span>
              <input
                type="date"
                aria-label="映射结束日期"
                title="结束日期（留空=不限）"
                value={rule.end_date ?? ''}
                onChange={e => updateRule(idx, { end_date: e.target.value || undefined })}
                className={inputCls}
              />
              <input
                type="text"
                placeholder="原概念名"
                aria-label="原概念名"
                value={rule.from}
                onChange={e => updateRule(idx, { from: e.target.value })}
                className={cn(inputCls, 'w-28')}
              />
              <span className="text-[11px] text-muted">→</span>
              <input
                type="text"
                placeholder="映射为"
                aria-label="映射后的分组名"
                value={rule.to}
                onChange={e => updateRule(idx, { to: e.target.value })}
                className={cn(inputCls, 'w-28')}
              />
              <button
                onClick={() => onChange(rules.filter((_, i) => i !== idx))}
                title="删除映射"
                className="rounded-md p-1 text-muted transition-colors hover:bg-bear/10 hover:text-bear"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

/** 标的代码/名称搜索选择框: 紧凑版, 选中后显示「名称 代码」 */
function StockRulePicker({
  symbol,
  name,
  onSelect,
  inputCls,
}: {
  symbol: string
  name?: string
  onSelect: (symbol: string, name: string) => void
  inputCls: string
}) {
  const [editing, setEditing] = useState(!symbol)
  const [query, setQuery] = useState('')
  const [open, setOpen] = useState(false)
  const [activeIdx, setActiveIdx] = useState(-1)
  const ref = useRef<HTMLDivElement>(null)

  const trimmed = query.trim()
  const search = useQuery({
    queryKey: QK.instrumentSearch(trimmed, 'stock'),
    queryFn: () => api.instrumentSearch(trimmed, 8, 'stock'),
    enabled: editing && trimmed.length > 0,
    staleTime: 30_000,
  })
  const results = search.data?.results ?? []

  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [])

  const pick = (r: { symbol: string; name: string }) => {
    onSelect(r.symbol, r.name)
    setQuery('')
    setOpen(false)
    setEditing(false)
    setActiveIdx(-1)
  }

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Escape') { setOpen(false); return }
    if (!open || results.length === 0) {
      if (e.key === 'Enter' && trimmed && /^\d{6}/.test(trimmed)) {
        e.preventDefault()
        onSelect(trimmed, '')
        setQuery('')
        setEditing(false)
      }
      return
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setActiveIdx(i => Math.min(i + 1, results.length - 1))
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setActiveIdx(i => Math.max(i - 1, -1))
    } else if (e.key === 'Enter') {
      e.preventDefault()
      pick(activeIdx >= 0 ? results[activeIdx] : results[0])
    }
  }

  if (symbol && !editing) {
    return (
      <button
        type="button"
        title="点击重新选择标的"
        onClick={() => { setEditing(true); setQuery(''); setOpen(false) }}
        className={cn(inputCls, 'flex items-center gap-1.5 px-2')}
      >
        {name && <span className="max-w-[80px] truncate text-foreground">{name}</span>}
        <span className="font-mono text-muted">{symbol}</span>
      </button>
    )
  }

  return (
    <div ref={ref} className="relative">
      <input
        autoFocus={editing}
        type="text"
        placeholder="代码/名称"
        aria-label="标的代码或名称"
        value={query}
        onChange={e => { setQuery(e.target.value); setOpen(true); setActiveIdx(-1) }}
        onFocus={() => setOpen(true)}
        onKeyDown={handleKeyDown}
        onBlur={() => {
          setOpen(false)
          if (!query.trim() && symbol) setEditing(false)
        }}
        className={cn(inputCls, 'w-32 font-mono')}
      />
      {open && trimmed && (
        <div className="absolute left-0 top-full z-50 mt-1 max-h-56 w-64 overflow-y-auto rounded-lg border border-border bg-base shadow-xl">
          {search.isFetching ? (
            <div className="px-3 py-2 text-[11px] text-muted">搜索中…</div>
          ) : results.length === 0 ? (
            <div className="px-3 py-2 text-[11px] text-muted">
              无匹配（回车可按代码录入）
            </div>
          ) : (
            results.map((r, i) => (
              <button
                key={r.symbol}
                type="button"
                onMouseDown={e => { e.preventDefault(); pick(r) }}
                className={cn(
                  'flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs transition-colors',
                  i === activeIdx ? 'bg-accent/10 text-accent' : 'text-foreground hover:bg-elevated',
                )}
              >
                <span className="w-[76px] shrink-0 font-mono">{r.symbol}</span>
                <span className="truncate">{r.name}</span>
              </button>
            ))
          )}
        </div>
      )}
    </div>
  )
}

function StockMappingEditor({
  rules,
  onChange,
}: {
  rules: ConceptLeaderStockMappingRule[]
  onChange: (rules: ConceptLeaderStockMappingRule[]) => void
}) {
  const updateRule = (idx: number, patch: Partial<ConceptLeaderStockMappingRule>) => {
    onChange(rules.map((r, i) => (i === idx ? { ...r, ...patch } : r)))
  }
  const inputCls =
    'h-7 rounded-md border border-border bg-base px-2 text-xs text-foreground outline-none focus:border-accent/50'
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="text-[13px] font-semibold text-foreground">标的分组映射</div>
          <div className="mt-0.5 text-[11px] text-muted">
            在指定交易日或时间段内，把该股的每次涨停归入目标分组统计（日期留空表示不限；可填 000555 或 000555.SZ）
          </div>
        </div>
        <button
          onClick={() => onChange([...rules, { symbol: '', to: '', start_date: undefined, end_date: undefined }])}
          className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-[11px] text-secondary transition-colors hover:border-accent/50 hover:text-accent"
        >
          <Plus className="h-3 w-3" />添加映射
        </button>
      </div>
      {rules.length === 0 ? (
        <div className="text-[11px] text-muted/60">未配置标的映射规则</div>
      ) : (
        <div className="flex flex-wrap gap-1.5">
          {rules.map((rule, idx) => (
            <div
              key={idx}
              className="flex flex-wrap items-center gap-1 rounded-lg border border-border/70 bg-base/40 px-2 py-1"
            >
              <input
                type="date"
                aria-label="标的映射开始日期"
                title="开始日期（留空=不限）"
                value={rule.start_date ?? ''}
                onChange={e => updateRule(idx, { start_date: e.target.value || undefined })}
                className={inputCls}
              />
              <span className="text-[11px] text-muted">~</span>
              <input
                type="date"
                aria-label="标的映射结束日期"
                title="结束日期（留空=不限）"
                value={rule.end_date ?? ''}
                onChange={e => updateRule(idx, { end_date: e.target.value || undefined })}
                className={inputCls}
              />
              <StockRulePicker
                symbol={rule.symbol}
                name={rule.name}
                onSelect={(s, n) => updateRule(idx, { symbol: s, name: n || undefined })}
                inputCls={inputCls}
              />
              <span className="text-[11px] text-muted">→</span>
              <input
                type="text"
                placeholder="目标分组"
                aria-label="目标分组名"
                value={rule.to}
                onChange={e => updateRule(idx, { to: e.target.value })}
                className={cn(inputCls, 'w-28')}
              />
              <button
                onClick={() => onChange(rules.filter((_, i) => i !== idx))}
                title="删除映射"
                className="rounded-md p-1 text-muted transition-colors hover:bg-bear/10 hover:text-bear"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

function LimitCell({
  cell,
  leader,
  group,
}: {
  cell: number | { type: string; concepts: string[]; groups?: string[]; pct?: number | null } | null
  leader: boolean
  /** 当前概念分组名; 总龙头 tab 传 undefined (涨停日一律显示类型) */
  group?: string
}) {
  if (cell == null) return <span className="text-muted/50">—</span>
  // 概念分组 tab: 涨停日的映射后概念分组不含当前分组时, 视为非本组涨停, 回退显示涨幅
  if (
    typeof cell === 'object' && group && Array.isArray(cell.groups)
    && !cell.groups.includes(group)
  ) {
    const pct = cell.pct
    if (pct == null) return <span className="text-muted/50">—</span>
    return (
      <span
        title={cell.groups.length ? `涨停概念: ${cell.groups.join('、')}` : cell.type}
        className={cn('font-mono text-[11px] tabular-nums', priceColorClass(pct))}
      >
        {fmtCellPct(pct)}
      </span>
    )
  }
  if (typeof cell === 'number') {
    return (
      <span className={cn('font-mono text-[11px] tabular-nums', priceColorClass(cell))}>
        {fmtCellPct(cell)}
      </span>
    )
  }
  const concepts = cell.concepts.filter(Boolean)
  return (
    <div
      title={concepts.length ? `${cell.type} · ${concepts.join('、')}` : cell.type}
      className={cn(
        'flex min-h-[26px] w-full flex-col items-center justify-center rounded-sm px-1 py-1 text-center leading-tight text-white',
        limitToneClass(cell.type),
      )}
    >
      <span className="whitespace-nowrap text-[11px] font-medium">{cell.type}</span>
      {leader && concepts.length > 0 && (
        <span className="mt-0.5 max-w-[88px] truncate whitespace-nowrap text-[10px] text-white/95">
          {concepts.join('/')}
        </span>
      )}
    </div>
  )
}

function ExcludedConceptsEditor({
  values,
  onChange,
}: {
  values: string[]
  onChange: (values: string[]) => void
}) {
  const [input, setInput] = useState('')
  const addTokens = (raw: string) => {
    const tokens = raw
      .split(/[,，\n]/)
      .map(s => s.trim())
      .filter(Boolean)
    if (!tokens.length) return
    const next = [...values]
    for (const token of tokens) {
      if (!next.includes(token)) next.push(token)
    }
    onChange(next)
    setInput('')
  }
  return (
    <div className="space-y-1.5">
      <div>
        <div className="text-[13px] font-semibold text-foreground">过滤概念</div>
        <div className="mt-0.5 text-[11px] text-muted">
          填入的概念不在页面展示（按映射后的分组名精确匹配；可填多个，回车或逗号分隔）
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-1.5 rounded-lg border border-border bg-base/40 px-2 py-1.5">
        {values.map(v => (
          <span
            key={v}
            className="inline-flex items-center gap-1 rounded-md bg-elevated px-2 py-0.5 text-[11px] text-foreground"
          >
            {v}
            <button
              onClick={() => onChange(values.filter(x => x !== v))}
              title="移除"
              className="text-muted transition-colors hover:text-bear"
            >
              <X className="h-3 w-3" />
            </button>
          </span>
        ))}
        <input
          value={input}
          onChange={e => {
            const val = e.target.value
            if (/[,，\n]/.test(val)) addTokens(val)
            else setInput(val)
          }}
          onKeyDown={e => {
            if (e.nativeEvent.isComposing) return
            if (e.key === 'Enter') {
              e.preventDefault()
              addTokens(input)
            } else if (e.key === 'Backspace' && !input && values.length) {
              onChange(values.slice(0, -1))
            }
          }}
          onBlur={() => addTokens(input)}
          placeholder={values.length ? '继续添加…' : '输入概念名后回车或逗号添加'}
          className="h-6 min-w-[10rem] flex-1 bg-transparent text-xs text-foreground outline-none placeholder:text-muted/50"
        />
      </div>
    </div>
  )
}

function ConfigDialog({
  config,
  onSave,
  onClose,
}: {
  config: ConceptLeaderConfig
  onSave: (next: ConceptLeaderConfig) => void | Promise<void>
  onClose: () => void
}) {
  const [draft, setDraft] = useState<ConceptLeaderConfig>(config)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const handleSave = async () => {
    if (saving) return
    setError('')
    setSaving(true)
    try {
      await onSave(draft)
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setSaving(false)
    }
  }
  return (
    <Modal
      onClose={onClose}
      labelledBy="concept-leader-config-title"
      panelClassName="w-[92vw] max-w-4xl max-h-[85vh] overflow-hidden rounded-2xl border border-border bg-surface shadow-xl"
    >
      <div className="flex max-h-[85vh] flex-col">
        <div className="flex items-center justify-between border-b border-border px-4 py-3">
          <h3 id="concept-leader-config-title" className="text-sm font-semibold text-foreground">
            概念龙头配置
          </h3>
          <button
            onClick={onClose}
            title="关闭"
            className="p-1 text-muted transition-colors hover:bg-elevated hover:text-foreground"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="space-y-4 overflow-y-auto px-4 py-4">
          <div className="grid grid-cols-1 gap-x-4 gap-y-4 rounded-xl border border-border/60 bg-base/25 p-3 sm:grid-cols-2 lg:grid-cols-4">
            <NumberField
              label="统计范围"
              addonBefore="最近"
              value={draft.windowDays}
              min={1}
              max={250}
              unit="个交易日"
              onChange={v => setDraft(d => ({ ...d, windowDays: v }))}
            />
            <NumberField
              label="显示普通分组"
              addonBefore="Top"
              value={draft.topN}
              min={1}
              max={50}
              unit="个"
              onChange={v => setDraft(d => ({ ...d, topN: v }))}
            />
            <NumberField
              label="显示特殊分组"
              addonBefore="最近"
              value={draft.recentDays}
              min={1}
              max={60}
              unit="个交易日出现"
              onChange={v => setDraft(d => ({ ...d, recentDays: v }))}
            />
            <NumberField
              label="晋级总龙条件"
              addonBefore="连续涨停"
              value={draft.leaderDays}
              min={1}
              max={60}
              unit="天"
              onChange={v => setDraft(d => ({ ...d, leaderDays: v }))}
            />
          </div>
          <div className="space-y-3 border-t border-border/60 pt-3">
            <div>
              <div className="text-[13px] font-semibold text-foreground">过滤条件</div>
              <div className="mt-0.5 text-[11px] text-muted">
                对所有概念分组生效（总龙头除外）；两个条件为或者关系：满足任意一个条件即显示（0=不启用该条件）
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
              <InlineNumberField
                before="涨停次数 >="
                after="次（0=不启用）"
                value={draft.minLimitCount}
                min={0}
                max={999}
                onChange={v => setDraft(d => ({ ...d, minLimitCount: v }))}
              />
              <InlineNumberField
                before="最近"
                after="个交易日内有涨停（0=不启用）"
                value={draft.recentLimitDays}
                min={0}
                max={250}
                onChange={v => setDraft(d => ({ ...d, recentLimitDays: v }))}
              />
            </div>
          </div>
          <div className="border-t border-border/60 pt-3">
            <ExcludedConceptsEditor
              values={draft.excludedConcepts}
              onChange={excludedConcepts => setDraft(d => ({ ...d, excludedConcepts }))}
            />
          </div>
          <div className="border-t border-border/60 pt-3">
            <MappingEditor
              rules={draft.mappings}
              onChange={mappings => setDraft(d => ({ ...d, mappings }))}
            />
          </div>
          <div className="border-t border-border/60 pt-3">
            <StockMappingEditor
              rules={draft.stockMappings}
              onChange={stockMappings => setDraft(d => ({ ...d, stockMappings }))}
            />
          </div>
          {error && (
            <div role="alert" className="flex items-start gap-1.5 rounded border border-danger/30 bg-danger/10 px-2 py-1.5 text-[11px] text-danger">
              <AlertCircle className="mt-px h-3.5 w-3.5 shrink-0" />
              <span>{error}</span>
            </div>
          )}
        </div>
        <div className="flex justify-end gap-2 border-t border-border px-4 py-3">
          <button
            onClick={onClose}
            disabled={saving}
            className="rounded-lg border border-border px-3 py-1.5 text-xs text-secondary transition-colors hover:bg-elevated hover:text-foreground disabled:opacity-50"
          >
            取消
          </button>
          <button
            onClick={() => { void handleSave() }}
            disabled={saving}
            className="rounded-lg border border-accent/50 bg-accent/15 px-3 py-1.5 text-xs font-medium text-accent transition-colors hover:bg-accent/25 disabled:opacity-50"
          >
            {saving ? '保存中…' : '保存'}
          </button>
        </div>
      </div>
    </Modal>
  )
}

/** 单元格事件是否归属当前分组: 涨停日 groups 不含分组名时视为非本组 (与单元格涨幅回退同口径)。
 *  跌停单元格与旧缓存无 groups 字段, 一律视为归属。 */
function cellInGroup(cell: ConceptLeaderCell, group?: string): boolean {
  if (cell == null || typeof cell !== 'object' || !group) return true
  if (!Array.isArray(cell.groups)) return true
  return cell.groups.includes(group)
}

/** 最近 recentDays 个交易日内是否有本组涨停 (跌停不算) */
function hasRecentLimitUp(
  stock: ConceptLeaderStock,
  days: string[],
  recentDays: number,
  group?: string,
): boolean {
  if (recentDays <= 0) return true
  const start = Math.max(0, days.length - recentDays)
  for (let i = start; i < days.length; i++) {
    const cell = stock.cells[i]
    if (cell != null && typeof cell === 'object' && !cell.type.includes('跌停') && cellInGroup(cell, group)) return true
  }
  return false
}

function LeaderTable({
  tab,
  stocks,
  days,
  boardKeys,
  minLimitCount,
  recentLimitDays,
  recentDays,
  cycle,
  cycleLoading,
  onStockClick,
  activeSymbol,
  onCycleSettings,
}: {
  tab: ConceptLeaderTab | undefined
  stocks: Record<string, ConceptLeaderStock>
  days: string[]
  boardKeys: Set<BoardFilterKey>
  minLimitCount: number
  recentLimitDays: number
  recentDays: number
  cycle?: ConceptLeaderCycleAnalysis | null
  cycleLoading?: boolean
  onStockClick: (symbol: string, name?: string, navList?: NavItem[]) => void
  activeSymbol: string | null
  onCycleSettings: (tab: ConceptLeaderTab) => void
}) {
  const [sortSpecs, setSortSpecs] = useState<SortSpec[]>([])
  const [filterDay, setFilterDay] = useState<string | null>(null)
  const [onlyTagged, setOnlyTagged] = useState(false)
  if (!tab) return null
  const isLeader = tab.kind === 'leader'
  const groupName = isLeader ? undefined : tab.label
  // 概念分组从概念在统计窗口内首次出现日开始: 日期列、单元格与涨停统计均按分组区间切片
  const rawStartIdx = tab.start_date ? days.indexOf(tab.start_date) : 0
  const tabStartIdx = rawStartIdx > 0 ? rawStartIdx : 0
  const tabDays = tabStartIdx > 0 ? days.slice(tabStartIdx) : days
  const cycleDecor = buildCycleDecorations(cycle, tabDays)
  const latestCycle = getLatestCycleStatus(cycle)
  const allRows = tab.symbols
    .map(sym => stocks[sym])
    .filter((s): s is ConceptLeaderStock => Boolean(s))
    .map(stock => {
      if (tabStartIdx <= 0) return stock
      const cells = stock.cells.slice(tabStartIdx)
      let limitCount = 0
      let maxStreak = 0
      let cur = 0
      for (const cell of cells) {
        if (cell != null && typeof cell === 'object' && !cell.type.includes('跌停') && cellInGroup(cell, groupName)) {
          limitCount += 1
          cur += 1
          if (cur > maxStreak) maxStreak = cur
        } else {
          cur = 0
        }
      }
      return { ...stock, cells, limit_count: limitCount, max_streak: maxStreak }
    })
  // 每个交易日按当前分组/表格口径统计: 涨停、跌停、上涨、下跌家数
  const dayStats = new Map<string, { limitUp: number; limitDown: number; up: number; down: number }>()
  for (const stock of allRows) {
    stock.cells.forEach((cell, idx) => {
      const day = tabDays[idx]
      if (!day || cell == null) return
      let stat = dayStats.get(day)
      if (!stat) {
        stat = { limitUp: 0, limitDown: 0, up: 0, down: 0 }
        dayStats.set(day, stat)
      }
      if (typeof cell === 'object') {
        const type = String(cell.type || '')
        if (type.includes('跌停')) {
          stat.limitDown += 1
          stat.down += 1
          return
        }
        if (cellInGroup(cell, groupName)) {
          stat.limitUp += 1
          stat.up += 1
          return
        }
        const pct = cell.pct
        if (pct != null && Number.isFinite(pct)) {
          if (pct > 0) stat.up += 1
          else if (pct < 0) stat.down += 1
        }
        return
      }
      if (typeof cell === 'number' && Number.isFinite(cell)) {
        if (cell > 0) stat.up += 1
        else if (cell < 0) stat.down += 1
      }
    })
  }
  // 涨停次数 / 最近涨停 过滤仅作用于概念分组 tab, 总龙头 tab 保持后端返回的完整龙头列表
  const configRows = isLeader ? allRows : allRows.filter(stock => {
    const countActive = minLimitCount > 0
    const recentActive = recentLimitDays > 0
    if (!countActive && !recentActive) return true
    // 两个条件为或者关系: 满足任意一个即显示 (未启用/0 的条件不参与判断)
    const keepByCount = countActive && stock.limit_count >= minLimitCount
    const keepByRecent = recentActive && hasRecentLimitUp(stock, tabDays, recentLimitDays, groupName)
    return keepByCount || keepByRecent
  })
  const boardRows = configRows.filter(stock => matchesBoardFilters(stock.symbol, stock.name, boardKeys))
  // 名称表头筛选: 只展示打了情绪周期标签的股票 (各阶段龙头)
  const taggedRows = onlyTagged
    ? boardRows.filter(stock => (cycleDecor.badges.get(stock.symbol)?.length ?? 0) > 0)
    : boardRows
  const filterIdx = filterDay ? tabDays.indexOf(filterDay) : -1
  const rawRows = filterIdx >= 0
    ? taggedRows.filter(stock => {
        const cell = stock.cells[filterIdx]
        return cell != null && typeof cell === 'object' && cellInGroup(cell, groupName)
      })
    : taggedRows
  const rows = sortStocks(rawRows, sortSpecs)
  const navList = toNavItems(rows)
  const fixedTh = 'sticky top-0 z-40 h-9 whitespace-nowrap border-b border-border bg-elevated px-2 text-[11px] font-medium text-muted'
  const fixedTd = 'sticky z-10 whitespace-nowrap border-b border-border/40 bg-surface px-2 group-hover:bg-elevated'
  const colStyle = (key: (typeof FIXED_TABLE_COLS)[number]['key']) => {
    const col = FIXED_TABLE_COLS.find(c => c.key === key)
    if (!col) return undefined
    return { left: col.left, width: col.width, minWidth: col.width, maxWidth: col.width }
  }
  const toggleSort = (key: SortKey) => {
    setSortSpecs(prev => {
      const idx = prev.findIndex(s => s.key === key)
      if (idx === -1) return [...prev, { key, dir: 'desc' }]
      if (prev[idx].dir === 'desc') return prev.map((s, i) => (i === idx ? { ...s, dir: 'asc' } : s))
      return prev.filter((_, i) => i !== idx)
    })
  }
  const returnCells: { key: 'ret_5d' | 'ret_10d' | 'ret_20d'; value: (s: ConceptLeaderStock) => number | null }[] = [
    { key: 'ret_5d', value: s => s.ret_5d },
    { key: 'ret_10d', value: s => s.ret_10d },
    { key: 'ret_20d', value: s => s.ret_20d },
  ]
  return (
    <section className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-2xl border border-border bg-surface">
      <div className="flex flex-wrap items-center gap-3 border-b border-border px-4 py-2.5">
        <div className="flex items-center gap-1.5 text-sm font-semibold text-foreground">
          {isLeader ? <Crown className="h-4 w-4 text-amber-400" /> : <Flame className="h-4 w-4 text-red-400" />}
          {tab.label}
        </div>
        <span className="text-[11px] text-muted">
          {rows.length !== allRows.length ? `${rows.length}/${allRows.length} 只` : `${allRows.length} 只`}
        </span>
        {tab.kind === 'concept' && tab.appear_days != null && (
          <span className="text-[11px] text-muted">窗口内出现 {tab.appear_days} 天</span>
        )}
        {(tab.start_date || tabDays[0]) && (
          <span className="text-[11px] text-muted">
            统计区间 {(tab.start_date ?? tabDays[0]).replace(/-/g, '')} ~ {(tab.end_date ?? tabDays[tabDays.length - 1]).replace(/-/g, '')}
          </span>
        )}
        {tab.recent3 && (
          <span className="rounded-full bg-amber-400/15 px-2 py-0.5 text-[10px] font-medium text-amber-400">
            最近连续{tab.recent_streak || recentDays}天出现
          </span>
        )}
        {latestCycle && (
          <span
            title={latestCycle.title}
            className="rounded-full bg-accent/15 px-2 py-0.5 text-[10px] font-medium text-accent"
          >
            当前周期 {latestCycle.label}
          </span>
        )}
        <div className="ml-auto flex flex-wrap items-center gap-2">
          {/*<button*/}
          {/*  onClick={() => onAiAnalyze(tab)}*/}
          {/*  disabled={allRows.length === 0}*/}
          {/*  title="按情绪周期分阶段分析本分组的龙头/跟风/后排梯队 (结果缓存在本地)"*/}
          {/*  className="inline-flex items-center gap-1 rounded-md border border-accent/30 bg-accent/10 px-2 py-1 text-[11px] text-accent transition-colors hover:bg-accent/20 disabled:cursor-not-allowed disabled:opacity-50"*/}
          {/*>*/}
          {/*  <Sparkles className="h-3 w-3" />*/}
          {/*  AI分析*/}
          {/*</button>*/}
          {cycleLoading && (
            <span className="text-[10px] text-muted">周期计算中…</span>
          )}
          <button
            onClick={() => onCycleSettings(tab)}
            disabled={allRows.length === 0}
            title="情绪周期设置: 选择默认值(算法自动划分)或自定义阶段/锚定龙头; 列表按阶段着色并标注情绪与龙头"
            className="inline-flex items-center gap-1 rounded-md border border-border bg-elevated/60 px-2 py-1 text-[11px] text-foreground transition-colors hover:bg-elevated disabled:cursor-not-allowed disabled:opacity-50"
          >
            <Repeat className="h-3 w-3" />
            情绪周期
          </button>
          {filterDay && (
            <div className="flex items-center gap-1 rounded-md bg-amber-400/15 px-2 py-0.5 text-[11px] text-amber-400">
              <span>当日涨跌停: {filterDay.replace(/-/g, '')}</span>
              <button
                onClick={() => setFilterDay(null)}
                title="清除日期筛选"
                className="ml-0.5 text-muted transition-colors hover:text-foreground"
              >
                <X className="h-3 w-3" />
              </button>
            </div>
          )}
          {onlyTagged && (
            <div className="flex items-center gap-1 rounded-md bg-accent/10 px-2 py-0.5 text-[11px] text-accent">
              <span>仅看阶段龙头</span>
              <button
                onClick={() => setOnlyTagged(false)}
                title="清除龙头筛选"
                className="ml-0.5 text-muted transition-colors hover:text-foreground"
              >
                <X className="h-3 w-3" />
              </button>
            </div>
          )}
          {sortSpecs.length > 0 && (
            <div className="flex items-center gap-1 rounded-md bg-accent/10 px-2 py-0.5 text-[11px] text-accent">
              <span>排序:</span>
              {sortSpecs.map((spec, idx) => (
                <span key={spec.key}>
                  {idx > 0 && <span className="text-muted"> · </span>}
                  {SORT_LABELS[spec.key]}{spec.dir === 'desc' ? '↓' : '↑'}
                </span>
              ))}
              <button
                onClick={() => setSortSpecs([])}
                title="清除排序"
                className="ml-0.5 text-muted transition-colors hover:text-foreground"
              >
                <X className="h-3 w-3" />
              </button>
            </div>
          )}
          <span className="text-[11px] text-muted">
            点击「名称」筛选阶段龙头；点击「日期」列可筛选当日涨停/跌停
          </span>
        </div>
      </div>
      <div className="min-h-0 flex-1 overflow-auto">
        {rows.length === 0 ? (
          <div className="flex h-40 items-center justify-center text-xs text-muted">
            {allRows.length === 0
              ? isLeader ? '统计窗口内没有满足连续涨停天数的股票' : '该分组在统计窗口内暂无涨停股票'
              : configRows.length === 0
                ? '当前涨停次数/最近涨停过滤条件下没有股票'
                : boardRows.length === 0
                  ? '当前板块/ST 过滤条件下没有股票'
                  : onlyTagged && taggedRows.length === 0
                    ? '当前没有打了标签的阶段龙头（请确认已启用情绪周期）'
                    : `该日期（${filterDay?.replace(/-/g, '') ?? ''}）没有涨停或跌停的股票`}
          </div>
        ) : (
          <table className="min-w-max border-separate border-spacing-0 text-xs">
            <thead>
              <tr>
                {FIXED_TABLE_COLS.map(col => {
                  const sortKey = COL_SORT_KEY[col.key]
                  const sortIdx = sortKey ? sortSpecs.findIndex(s => s.key === sortKey) : -1
                  const activeSpec = sortIdx >= 0 && sortKey ? sortSpecs[sortIdx] : null
                  const justify = col.align === 'text-center' ? 'justify-center' : col.align === 'text-right' ? 'justify-end' : 'justify-start'
                  return (
                    <th
                      key={col.key}
                      className={cn(fixedTh, col.align)}
                      style={colStyle(col.key)}
                      title={col.key === 'stats' ? '窗口内涨停次数 / 统计交易日数' : undefined}
                    >
                      {col.key === 'name' ? (
                        <button
                          onClick={() => setOnlyTagged(v => !v)}
                          title="点击筛选打了标签的股票（即各阶段龙头），再次点击取消"
                          className={cn(
                            'inline-flex w-full items-center gap-0.5 text-[11px] font-medium transition-colors',
                            justify,
                            onlyTagged ? 'text-accent' : 'text-muted hover:text-foreground',
                          )}
                        >
                          <span>{col.label}</span>
                        </button>
                      ) : sortKey ? (
                        <button
                          onClick={() => toggleSort(sortKey)}
                          title="点击排序：降序 → 升序 → 取消（可多列组合）"
                          className={cn(
                            'inline-flex w-full items-center gap-0.5 text-[11px] font-medium transition-colors',
                            justify,
                            activeSpec ? 'text-accent' : 'text-muted hover:text-foreground',
                          )}
                        >
                          <span>{col.label}</span>
                          {activeSpec ? (
                            <>
                              {activeSpec.dir === 'desc'
                                ? <ArrowDown className="h-3 w-3" />
                                : <ArrowUp className="h-3 w-3" />}
                              {sortSpecs.length > 1 && (
                                <span className="rounded bg-accent/20 px-1 text-[9px] leading-3 text-accent">
                                  {sortIdx + 1}
                                </span>
                              )}
                            </>
                          ) : (
                            <ArrowUpDown className="h-3 w-3 opacity-40" />
                          )}
                        </button>
                      ) : (
                        col.label
                      )}
                    </th>
                  )
                })}
                {tabDays.map(day => {
                  const active = filterDay === day
                  const meta = cycleDecor.days.get(day)
                  const stat = dayStats.get(day)
                  const statTitle = stat
                    ? `涨停（${stat.limitUp}家），跌停（${stat.limitDown}家），涨（${stat.up}家），跌（${stat.down}家）`
                    : ''
                  const dayTitle = [meta?.title, statTitle].filter(Boolean).join(' · ')
                  return (
                    <th
                      key={day}
                      style={meta ? {
                        // 表头 sticky 必须不透明: 以 surface 为底再叠加阶段色, 避免滚动时透出下方内容
                        backgroundColor: 'hsl(var(--surface))',
                        backgroundImage: `linear-gradient(${meta.background}, ${meta.background})`,
                      } : undefined}
                      title={dayTitle || undefined}
                      className={cn(
                        'sticky top-0 z-20 h-11 whitespace-nowrap border-b border-border px-2 text-[11px] font-medium',
                        !meta && (active ? 'bg-accent/15 text-accent' : 'bg-elevated text-muted'),
                        meta && 'text-foreground/90',
                        active && 'ring-1 ring-inset ring-accent/60',
                      )}
                    >
                      <button
                        onClick={() => setFilterDay(cur => (cur === day ? null : day))}
                        className={cn(
                          'inline-flex w-full flex-col items-center justify-center gap-0.5 leading-none transition-colors',
                          active ? 'font-semibold text-accent' : 'hover:text-foreground',
                        )}
                      >
                        <span className="tabular-nums">{day.replace(/-/g, '')}</span>
                        {meta && (
                          meta.isFirstDay ? (
                            <span className="text-[10px] font-semibold text-accent">{meta.marker}</span>
                          ) : meta.sentiment ? (
                            <span className={cn('text-[10px]', sentimentColorClass(meta.sentiment))}>{meta.sentiment}</span>
                          ) : null
                        )}
                      </button>
                    </th>
                  )
                })}
              </tr>
            </thead>
            <tbody>
              {rows.map(stock => {
                const stockBadges = cycleDecor.badges.get(stock.symbol) ?? []
                return (
                <tr
                  key={stock.symbol}
                  onClick={() => onStockClick(stock.symbol, stock.name || undefined, navList)}
                  className={cn(
                    'group cursor-pointer',
                    stock.symbol === activeSymbol && 'bg-accent/10',
                  )}
                >
                  <td className={cn(fixedTd, 'font-mono text-foreground')} style={colStyle('code')} title={stock.symbol}>
                    {stock.code}
                  </td>
                  <td
                    className={cn(fixedTd, 'font-medium text-foreground align-middle')}
                    style={colStyle('name')}
                    title={[stock.name, ...stockBadges.map(b => b.label)].filter(Boolean).join(' · ')}
                  >
                    <div className="min-w-0">
                      <div className="truncate">{stock.name || '—'}</div>
                      {stockBadges.length > 0 && (
                        <div className="mt-0.5 flex flex-wrap gap-0.5 whitespace-normal">
                          {stockBadges.map(badge => (
                            <span
                              key={badge.key}
                              title={badge.title}
                              className={cn(
                                'inline-flex items-center rounded border px-1 py-px text-[9px] font-medium leading-[13px]',
                                badge.className,
                              )}
                            >
                              {badge.label}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  </td>
                  <td className={cn(fixedTd, 'text-center font-mono tabular-nums text-secondary')} style={colStyle('stats')}>
                    {stock.limit_count}/{tabDays.length}
                  </td>
                  {returnCells.map(col => {
                    const ret = col.value(stock)
                    return (
                      <td
                        key={col.key}
                        className={cn(
                          fixedTd,
                          'text-right font-mono text-[11px] tabular-nums',
                          priceColorClass(ret),
                        )}
                        style={colStyle(col.key)}
                      >
                        {fmtCellPct(ret)}
                      </td>
                    )
                  })}
                  {stock.cells.map((cell: ConceptLeaderCell, idx) => {
                    const meta = cycleDecor.days.get(tabDays[idx] ?? '')
                    return (
                      <td
                        key={idx}
                        style={meta ? { backgroundColor: meta.background } : undefined}
                        className={cn(
                          'w-[92px] min-w-[92px] border-b border-border/40 px-1 py-1 text-center align-middle',
                          !meta && 'group-hover:bg-elevated/40',
                        )}
                      >
                        <LimitCell cell={cell} leader={isLeader} group={isLeader ? undefined : tab.label} />
                      </td>
                    )
                  })}
                </tr>
                )
              })}
            </tbody>
          </table>
        )}
      </div>
    </section>
  )
}

export function ConceptLeader() {
  const [config, setConfig] = useState<ConceptLeaderConfig>(loadConfig)
  const configTouchedRef = useRef(false)
  const [showConfig, setShowConfig] = useState(false)
  const [activeKey, setActiveKey] = useState('leader')
  const [previewSymbol, setPreviewSymbol] = useState<string | null>(null)
  const [previewName, setPreviewName] = useState('')
  const [previewNavList, setPreviewNavList] = useState<NavItem[]>([])
  const [boardKeys, setBoardKeys] = useState<Set<BoardFilterKey>>(loadBoardFilters)
  const [aiTab, setAiTab] = useState<ConceptLeaderTab | null>(null)
  const [cycleSettingsTab, setCycleSettingsTab] = useState<ConceptLeaderTab | null>(null)
  const [cycleDetailTab, setCycleDetailTab] = useState<ConceptLeaderTab | null>(null)
  const [cycleStored, setCycleStored] = useState<ConceptLeaderCycleStoredConfig>(
    readLocalCycleStoredConfig,
  )
  const cycleTouchedRef = useRef(false)
  const manualStagesMap = cycleStored.manualStages
  const cycleModesMap = cycleStored.modes
  const cycleConfigsMap = cycleStored.configs
  const [cycleState, setCycleState] = useState<{
    signature: string
    data: ConceptLeaderCycleAnalysis | null
    loading: boolean
    error?: string
  }>({ signature: '', data: null, loading: false })
  const [cycleRevision, setCycleRevision] = useState(0)
  const forceCycleRef = useRef(false)

  // 后端配置为准: 有配置则覆盖本地缓存; 首次启用后端配置时把本地旧配置迁移上传
  useEffect(() => {
    let cancelled = false
    ;(async () => {
      try {
        const res = await api.conceptLeaderConfigGet()
        if (cancelled || configTouchedRef.current) return
        if (res.exists) {
          const next = parseConfig(res.config)
          setConfig(next)
          storage.conceptLeaderConfig.set(next)
          return
        }
        const localRaw = storage.conceptLeaderConfig.getOrNull()
        if (localRaw == null) return
        const next = parseConfig(localRaw)
        const saved = await api.conceptLeaderConfigPut(next)
        if (cancelled || configTouchedRef.current) return
        const persisted = parseConfig(saved.config)
        setConfig(persisted)
        storage.conceptLeaderConfig.set(persisted)
      } catch {
        // 后端不可用时沿用本地缓存, 不阻塞页面
      }
    })()
    return () => { cancelled = true }
  }, [])

  const handleSaveConfig = useCallback(async (next: ConceptLeaderConfig) => {
    const safe = sanitizeConfig(next)
    configTouchedRef.current = true
    const res = await api.conceptLeaderConfigPut(safe)
    const persisted = parseConfig(res.config)
    setConfig(persisted)
    storage.conceptLeaderConfig.set(persisted)
  }, [])

  const applyCycleStored = useCallback((raw: ConceptLeaderCycleStoredConfig) => {
    const parsed = parseCycleStoredConfig(raw)
    setCycleStored(parsed)
    writeLocalCycleStoredConfig(parsed)
    return parsed
  }, [])

  const persistCycleStored = useCallback(async (next: ConceptLeaderCycleStoredConfig) => {
    const safe = parseCycleStoredConfig(next)
    cycleTouchedRef.current = true
    const res = await api.conceptLeaderCycleConfigPut(safe)
    return applyCycleStored(res.config)
  }, [applyCycleStored])

  // 情绪周期配置同样以后端为准; 后端尚无配置时把本地旧配置一次性迁移上传
  useEffect(() => {
    let cancelled = false
    ;(async () => {
      try {
        const res = await api.conceptLeaderCycleConfigGet()
        if (cancelled || cycleTouchedRef.current) return
        if (res.exists) {
          applyCycleStored(res.config)
          return
        }
        if (!hasLocalCycleStoredConfig()) return
        const local = readLocalCycleStoredConfig()
        const saved = await api.conceptLeaderCycleConfigPut(local)
        if (cancelled || cycleTouchedRef.current) return
        applyCycleStored(saved.config)
      } catch {
        // 后端不可用时沿用本地缓存, 不阻塞页面
      }
    })()
    return () => { cancelled = true }
  }, [applyCycleStored])

  const toggleBoard = useCallback((key: BoardFilterKey) => {
    setBoardKeys(prev => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      storage.conceptLeaderBoard.set([...next])
      return next
    })
  }, [])

  const sentMappings = useMemo(() => activeMappings(config.mappings), [config.mappings])
  const sentStockMappings = useMemo(
    () => activeStockMappings(config.stockMappings ?? []),
    [config.stockMappings],
  )
  const sentExcluded = useMemo(() => {
    const seen = new Set<string>()
    const out: string[] = []
    for (const v of config.excludedConcepts) {
      const trimmed = v.trim()
      if (trimmed && !seen.has(trimmed)) {
        seen.add(trimmed)
        out.push(trimmed)
      }
    }
    return out
  }, [config.excludedConcepts])
  const queryConfig = useMemo(() => sanitizeConfig(config), [config])
  // AI 分析参数与页面查询保持一致 (sent* 已过滤无效映射/空概念)
  const aiParams = useMemo(() => ({
    windowDays: queryConfig.windowDays,
    recentDays: queryConfig.recentDays,
    leaderDays: queryConfig.leaderDays,
    topN: queryConfig.topN,
    mappings: sentMappings,
    excludedConcepts: sentExcluded,
    stockMappings: sentStockMappings,
  }), [queryConfig, sentMappings, sentExcluded, sentStockMappings])
  const paramsKey = useMemo(
    () => JSON.stringify({
      windowDays: queryConfig.windowDays,
      recentDays: queryConfig.recentDays,
      leaderDays: queryConfig.leaderDays,
      topN: queryConfig.topN,
      mappings: sentMappings,
      excludedConcepts: sentExcluded,
      stockMappings: sentStockMappings,
    }),
    [queryConfig, sentMappings, sentExcluded, sentStockMappings],
  )

  const query = useQuery({
    queryKey: QK.conceptLeader(undefined, paramsKey),
    queryFn: () => api.conceptLeader({
      windowDays: queryConfig.windowDays,
      recentDays: queryConfig.recentDays,
      leaderDays: queryConfig.leaderDays,
      topN: queryConfig.topN,
      mappings: sentMappings,
      excludedConcepts: sentExcluded,
      stockMappings: sentStockMappings,
    }),
    placeholderData: prev => prev,
    staleTime: 30_000,
  })
  const data = query.data
  const tabs = data?.tabs ?? []
  const activeTab = tabs.find(t => t.key === activeKey) ?? tabs[0]

  useEffect(() => {
    if (tabs.length && !tabs.some(t => t.key === activeKey)) setActiveKey(tabs[0].key)
  }, [tabs, activeKey])

  const handleStockClick = useCallback((symbol: string, name?: string, navList?: NavItem[]) => {
    setPreviewSymbol(symbol)
    setPreviewName(name ?? '')
    setPreviewNavList(navList ?? [])
  }, [])

  const activeManualStages = useMemo(
    () => (activeTab ? manualStagesMap[activeTab.key] ?? [] : []),
    [activeTab, manualStagesMap],
  )
  // 模式未记录时默认不设置; 兼容早期已保存自定义阶段的本地数据
  const activeCycleMode: CycleMode = activeTab
    ? cycleModesMap[activeTab.key] ?? (activeManualStages.length ? 'custom' : 'off')
    : 'off'
  const manualStagesKey = useMemo(() => JSON.stringify(activeManualStages), [activeManualStages])
  const activeCycleConfig = useMemo(
    () => normalizeCycleConfig(activeTab ? cycleConfigsMap[activeTab.key] : undefined),
    [activeTab, cycleConfigsMap],
  )
  const cycleConfigKey = useMemo(() => JSON.stringify(activeCycleConfig), [activeCycleConfig])
  const cycleSignature = activeTab?.key && data?.as_of && activeCycleMode !== 'off'
    ? `${activeTab.key}|${paramsKey}|${activeCycleMode}|${manualStagesKey}|${cycleConfigKey}|${data.as_of}`
    : ''

  useEffect(() => {
    if (!activeTab?.key || !data?.as_of || activeCycleMode === 'off') {
      setCycleState({ signature: '', data: null, loading: false })
      return
    }
    const signature = cycleSignature
    const force = forceCycleRef.current
    forceCycleRef.current = false
    const manualStages = activeManualStages
    const reqBase = { tabKey: activeTab.key, ...aiParams, ...activeCycleConfig }
    let cancelled = false
    setCycleState(prev => ({
      signature,
      data: prev.signature === signature ? prev.data : null,
      loading: true,
    }))
    ;(async () => {
      try {
        let res: ConceptLeaderCycleAnalysis
        if (force) {
          res = await api.conceptLeaderCycleAnalyze({
            ...reqBase,
            manualStages: manualStages.length ? manualStages : undefined,
          })
        } else {
          const cached = await api.conceptLeaderCycleGet({
            ...reqBase,
            oscillationDays: 3,
            manualStages: manualStages.length ? manualStages : undefined,
          })
          const stale = Boolean(
            cached.found && cached.window_end && data.as_of && cached.window_end < data.as_of,
          )
          if (cached.found && cached.chains && !stale) {
            res = cached
          } else {
            res = await api.conceptLeaderCycleAnalyze({
              ...reqBase,
              manualStages: manualStages.length ? manualStages : undefined,
            })
          }
        }
        if (!cancelled) setCycleState({ signature, data: res, loading: false })
      } catch (e) {
        if (!cancelled) {
          setCycleState({
            signature,
            data: null,
            loading: false,
            error: e instanceof Error ? e.message : String(e),
          })
        }
      }
    })()
    return () => { cancelled = true }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cycleSignature, cycleRevision])

  const cycleData = cycleState.signature === cycleSignature ? cycleState.data : null
  const cycleLoading = Boolean(cycleSignature) && (
    cycleState.signature !== cycleSignature || cycleState.loading
  )

  const handleSaveCycleStages = useCallback(async (
    tabKey: string,
    mode: CycleMode,
    defs: ConceptCycleStageSetting[],
    cfg: ConceptCycleConfig,
  ) => {
    const nextModes = { ...cycleModesMap }
    if (mode === 'off') delete nextModes[tabKey]
    else nextModes[tabKey] = mode

    const nextStages = { ...manualStagesMap }
    if (mode === 'custom' && defs.length) nextStages[tabKey] = defs
    else delete nextStages[tabKey]

    const nextConfigs = { ...cycleConfigsMap, [tabKey]: normalizeCycleConfig(cfg) }
    await persistCycleStored({
      modes: nextModes,
      manualStages: nextStages,
      configs: nextConfigs,
      hideMisc: cycleStored.hideMisc,
    })

    setCycleSettingsTab(null)
    forceCycleRef.current = mode !== 'off'
    setCycleRevision(v => v + 1)
  }, [cycleModesMap, manualStagesMap, cycleConfigsMap, cycleStored.hideMisc, persistCycleStored])

  const handleHideMiscChange = useCallback(async (value: boolean) => {
    const prev = cycleStored
    setCycleStored({ ...cycleStored, hideMisc: value })
    storage.conceptLeaderCycleHideMisc.set(value)
    try {
      await persistCycleStored({ ...cycleStored, hideMisc: value })
    } catch {
      // 后端保存失败时回滚开关, 避免前后端状态不一致
      setCycleStored(prev)
      storage.conceptLeaderCycleHideMisc.set(prev.hideMisc)
    }
  }, [cycleStored, persistCycleStored])

  const settingsLeaderOptions = useMemo(() => {
    if (!cycleSettingsTab) return []
    const map = new Map<string, string>()
    for (const sym of cycleSettingsTab.symbols ?? []) {
      const st = data?.stocks?.[sym]
      map.set(sym, `${st?.name || sym.split('.')[0]} (${sym.split('.')[0]})`)
    }
    for (const ch of cycleData?.chains ?? []) {
      for (const st of ch.stages ?? []) {
        if (st.leader && !map.has(st.leader)) {
          const m = (st.members ?? []).find(x => x.symbol === st.leader)
          map.set(st.leader, `${m?.name || st.leader.split('.')[0]} (${st.leader.split('.')[0]})`)
        }
        for (const m of st.members ?? []) {
          if (!map.has(m.symbol)) map.set(m.symbol, `${m.name || m.code} (${m.code})`)
        }
      }
    }
    return [...map.entries()].map(([symbol, label]) => ({ symbol, label }))
  }, [cycleSettingsTab, data?.stocks, cycleData])

  const settingsAutoStages = useMemo(() => {
    if (!cycleSettingsTab || cycleSettingsTab.key !== activeTab?.key) return []
    return cycleStagesToSettings(cycleData)
  }, [cycleSettingsTab, activeTab?.key, cycleData])

  const settingsMode: CycleMode = cycleSettingsTab
    ? cycleModesMap[cycleSettingsTab.key] ??
      ((manualStagesMap[cycleSettingsTab.key]?.length ?? 0) > 0 ? 'custom' : 'off')
    : 'off'

  if (query.isLoading) {
    return (
      <div className="flex h-full items-center justify-center">
        <RefreshCw className="h-5 w-5 animate-spin text-muted" />
      </div>
    )
  }

  if (query.isError && !data) {
    return (
      <div className="flex h-full flex-col">
        <PageHeader title="概念龙头" />
        <ErrorState
          title="概念龙头数据加载失败"
          hint="行情接口暂时不可用，请重试；多次失败可检查数据源配置"
          retrying={query.isFetching}
          onRetry={() => query.refetch()}
        />
      </div>
    )
  }

  const days = data?.trading_days ?? []

  return (
    <div className="flex h-full flex-col overflow-hidden">
      <PageHeader
        title="概念龙头"
        subtitle={
          data?.day_count
            ? `${data.as_of} · 统计窗口 ${data.window_start} ~ ${data.as_of}（${data.day_count} 个交易日）`
            : undefined
        }
        right={
          <div className="flex items-center gap-1">
            <div className="flex items-center gap-0.5">
              {BOARD_FILTER_TABS.map(tab => (
                <button
                  key={tab.key}
                  onClick={() => toggleBoard(tab.key)}
                  title={boardKeys.has(tab.key) ? `点击取消${tab.label}` : `点击显示${tab.label}`}
                  className={cn(
                    'px-2 py-1 text-xs transition-colors',
                    boardKeys.has(tab.key)
                      ? 'bg-accent/15 font-medium text-accent'
                      : 'text-secondary hover:bg-surface hover:text-foreground',
                  )}
                >
                  {tab.label}
                </button>
              ))}
            </div>
            <div className="mx-1 h-4 w-px bg-border" />
            <button
              onClick={() => setShowConfig(true)}
              className="p-1.5 text-muted hover:bg-surface hover:text-accent"
              title="配置"
            >
              <Settings2 className="h-4 w-4" />
            </button>
            <button
              onClick={() => query.refetch()}
              disabled={query.isFetching}
              className="p-1.5 text-muted hover:bg-surface disabled:opacity-50"
              title="刷新"
            >
              <RefreshCw className={cn('h-4 w-4', query.isFetching && 'animate-spin')} />
            </button>
          </div>
        }
      />

      <div className="min-h-0 flex-1 overflow-hidden px-6 py-5">
        <div className="mx-auto flex h-full max-w-[1600px] flex-col gap-4">
          {!data || days.length === 0 ? (
            <EmptyState
              icon={Flame}
              title="暂无概念龙头数据"
              hint="本地尚无行情的涨停数据或「涨停股票按概念分组」扩展数据，请先在数据页完成同步"
            />
          ) : (
            <>
              <div className="flex shrink-0 items-center gap-1.5 overflow-x-auto pb-1">
                {tabs.map(tab => {
                  const active = tab.key === (activeTab?.key ?? '')
                  return (
                    <button
                      key={tab.key}
                      onClick={() => setActiveKey(tab.key)}
                      title={
                        tab.kind === 'leader'
                          ? `窗口内存在连续 ${config.leaderDays} 天涨停的股票`
                          : `${tab.label} · 窗口内出现 ${tab.appear_days ?? 0} 天${tab.recent3 ? ` · 最近连续${tab.recent_streak || config.recentDays}天出现` : ''}`
                      }
                      className={cn(
                        'inline-flex shrink-0 items-center gap-1 rounded-lg border px-3 py-1.5 text-xs transition-colors',
                        active
                          ? 'border-accent/50 bg-accent/15 font-medium text-accent'
                          : 'border-border bg-surface text-secondary hover:border-accent/30 hover:text-foreground',
                      )}
                    >
                      {tab.kind === 'leader' && <Crown className="h-3.5 w-3.5 text-amber-400" />}
                      <span>{tab.label}</span>
                      {tab.kind === 'concept' && tab.appear_days != null && (
                        <span className="text-[10px] text-muted">{tab.appear_days}天</span>
                      )}
                      {tab.recent3 && (
                        <span className="rounded bg-amber-400/15 px-1 text-[10px] text-amber-400">{tab.recent_streak || config.recentDays}连</span>
                      )}
                    </button>
                  )
                })}
              </div>

              <LeaderTable
                key={activeTab?.key ?? 'none'}
                tab={activeTab}
                stocks={data.stocks}
                days={days}
                boardKeys={boardKeys}
                minLimitCount={config.minLimitCount}
                recentLimitDays={config.recentLimitDays}
                recentDays={config.recentDays}
                cycle={cycleData}
                cycleLoading={cycleLoading}
                onStockClick={handleStockClick}
                activeSymbol={previewSymbol}
                onCycleSettings={setCycleSettingsTab}
              />
            </>
          )}
        </div>
      </div>

      {showConfig && (
        <ConfigDialog
          config={config}
          onSave={handleSaveConfig}
          onClose={() => setShowConfig(false)}
        />
      )}

      {aiTab && data?.as_of && (
        <AiAnalysisDialog
          key={aiTab.key}
          tab={aiTab}
          params={aiParams}
          asOf={data.as_of}
          onClose={() => setAiTab(null)}
        />
      )}

      {cycleSettingsTab && data?.as_of && (
        <CycleSettingsDialog
          key={cycleSettingsTab.key}
          tab={cycleSettingsTab}
          mode={settingsMode}
          manualStages={manualStagesMap[cycleSettingsTab.key] ?? []}
          autoStages={settingsAutoStages}
          leaderOptions={settingsLeaderOptions}
          cycleConfig={normalizeCycleConfig(cycleConfigsMap[cycleSettingsTab.key])}
          onSave={(mode, defs, cfg) => handleSaveCycleStages(cycleSettingsTab.key, mode, defs, cfg)}
          onClose={() => setCycleSettingsTab(null)}
          onViewDetail={() => {
            const tab = cycleSettingsTab
            setCycleSettingsTab(null)
            setCycleDetailTab(tab)
          }}
        />
      )}

      {cycleDetailTab && data?.as_of && (
        <CycleDialog
          key={cycleDetailTab.key}
          tab={cycleDetailTab}
          params={aiParams}
          cycleConfig={normalizeCycleConfig(cycleConfigsMap[cycleDetailTab.key])}
          manualStages={manualStagesMap[cycleDetailTab.key] ?? []}
          hideMisc={cycleStored.hideMisc}
          onHideMiscChange={value => { void handleHideMiscChange(value) }}
          asOf={data.as_of}
          onClose={() => {
            setCycleDetailTab(null)
            setCycleRevision(v => v + 1)
          }}
        />
      )}

      {previewSymbol && (
        <StockPreviewDialog
          symbol={previewSymbol}
          name={previewName}
          onClose={() => {
            setPreviewSymbol(null)
            setPreviewName('')
            setPreviewNavList([])
          }}
          navList={previewNavList}
          onNavigate={(sym, n) => {
            setPreviewSymbol(sym)
            setPreviewName(n ?? '')
          }}
        />
      )}
    </div>
  )
}
