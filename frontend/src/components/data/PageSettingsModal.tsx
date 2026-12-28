import { useMemo, useState } from 'react'
import {
  DndContext,
  closestCenter,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
  type DragEndEvent,
} from '@dnd-kit/core'
import {
  arrayMove,
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { Check, GripVertical } from 'lucide-react'
import { storage } from '@/lib/storage'

export type CardGroup = 'stock' | 'index' | 'etf' | 'ext'

export type CardKey =
  | 'stock_instruments' | 'stock_daily' | 'stock_minute' | 'stock_adj' | 'stock_enriched' | 'stock_financials'
  | 'index_instruments' | 'index_daily' | 'index_minute' | 'index_enriched'
  | 'etf_instruments' | 'etf_daily' | 'etf_minute' | 'etf_adj' | 'etf_enriched'
  | 'regime' | 'mainline' | 'depth5' | 'dragon_tiger'
  | 'limit_up_pool' | 'limit_down_pool' | 'limit_break_pool'

export const DATA_CARD_GROUPS: { key: CardGroup; label: string }[] = [
  { key: 'stock', label: '个股' },
  { key: 'index', label: '指数' },
  { key: 'etf', label: 'ETF' },
  { key: 'ext', label: '扩展' },
]

interface CardDef {
  key: CardKey
  label: string
  desc: string
  group: CardGroup
  /** 档位能力不足时该卡片是否默认隐藏(减少干扰) */
  defaultHiddenIfNoCap: boolean
  /** 无条件默认隐藏(用户可在设置里手动开启) */
  defaultHidden?: boolean
}

/** 数据画像卡片定义 —— 按组排列, 组内顺序即默认顺序 */
export const DATA_CARD_DEFS: CardDef[] = [
  // ── 个股 ──
  { key: 'stock_instruments',  label: '个股维表',   desc: 'A 股股票元数据 · 盘前同步',        group: 'stock', defaultHiddenIfNoCap: false },
  { key: 'stock_daily',        label: '日 K',       desc: 'A 股日K线数据 · 全市场',           group: 'stock', defaultHiddenIfNoCap: false },
  { key: 'stock_minute',       label: '分钟 K',     desc: '个股分钟K(依赖分钟K批量数据)',     group: 'stock', defaultHiddenIfNoCap: true },
  { key: 'stock_adj',          label: '除权因子',   desc: '个股复权计算因子',                 group: 'stock', defaultHiddenIfNoCap: true },
  { key: 'stock_enriched',     label: '技术指标',   desc: '复权 OHLCV + 技术指标 + 信号',     group: 'stock', defaultHiddenIfNoCap: false },
  { key: 'stock_financials',   label: '财务数据',   desc: '财报 / 指标 / 历史股本',            group: 'stock', defaultHiddenIfNoCap: true },
  // ── 指数 ──
  { key: 'index_instruments',  label: '指数维表',   desc: 'CN_Index 指数元数据',              group: 'index', defaultHiddenIfNoCap: false },
  { key: 'index_daily',        label: '日 K',       desc: '指数日K线(不复权) · 全量',          group: 'index', defaultHiddenIfNoCap: false },
  { key: 'index_minute',       label: '分钟 K',     desc: '指数分钟K · 自选范围',             group: 'index', defaultHiddenIfNoCap: true },
  { key: 'index_enriched',     label: '技术指标',   desc: '指数技术指标(不复权)',             group: 'index', defaultHiddenIfNoCap: false },
  // ── ETF ──
  { key: 'etf_instruments',    label: 'ETF 维表',   desc: '场内基金元数据',                   group: 'etf',   defaultHiddenIfNoCap: false },
  { key: 'etf_daily',          label: '日 K',       desc: 'ETF 日K线(原始价) · 可复权',        group: 'etf',   defaultHiddenIfNoCap: false },
  { key: 'etf_minute',         label: '分钟 K',     desc: 'ETF 分钟K · 自选范围',             group: 'etf',   defaultHiddenIfNoCap: true },
  { key: 'etf_adj',            label: '除权因子',   desc: 'ETF 分红/拆分复权因子',            group: 'etf',   defaultHiddenIfNoCap: true },
  { key: 'etf_enriched',       label: '技术指标',   desc: 'ETF 前复权价 + 技术指标',          group: 'etf',   defaultHiddenIfNoCap: false },
  // ── 扩展 ──
  { key: 'regime',             label: '市场环境',   desc: '每日环境状态 · 本地计算',          group: 'ext',   defaultHiddenIfNoCap: false },
  { key: 'mainline',           label: '市场主线',   desc: '概念/行业涨停梯队 · 本地聚合',      group: 'ext',   defaultHiddenIfNoCap: false },
  { key: 'depth5',             label: '五档盘口',   desc: 'sealed 真假涨停快照 · 盘后定版',    group: 'ext',   defaultHiddenIfNoCap: true },
  { key: 'dragon_tiger',       label: '龙虎榜',     desc: '龙虎榜三榜 · fuyao 按日缓存',      group: 'ext',   defaultHiddenIfNoCap: false },
  { key: 'limit_up_pool',      label: '涨停股池',   desc: 'fuyao 涨停池 · 按日独立缓存',      group: 'ext',   defaultHiddenIfNoCap: false },
  { key: 'limit_down_pool',    label: '跌停股池',   desc: 'fuyao 跌停池 · 按日独立缓存',      group: 'ext',   defaultHiddenIfNoCap: false },
  { key: 'limit_break_pool',   label: '炸板股池',   desc: 'fuyao 炸板池 · 按日独立缓存',      group: 'ext',   defaultHiddenIfNoCap: false },
]

const DEFAULT_ORDER = DATA_CARD_DEFS.map(d => d.key)

/** 旧版扁平卡片 key → 新分组 key 的显隐/排序迁移表 */
const LEGACY_KEY_MAP: Record<string, CardKey[]> = {
  instruments: ['stock_instruments'],
  daily: ['stock_daily'],
  adj_factor: ['stock_adj'],
  enriched: ['stock_enriched'],
  financials: ['stock_financials'],
  index: ['index_instruments', 'index_daily', 'index_enriched'],
  etf: ['etf_instruments', 'etf_daily', 'etf_adj', 'etf_enriched'],
  minute: ['stock_minute', 'etf_minute', 'index_minute'],
  regime: ['regime'],
}

/** 新 key → 可能命中的旧 key(按优先级; 分钟K优先认旧 'minute') */
const LEGACY_CANDIDATES: Partial<Record<CardKey, string[]>> = {
  stock_instruments: ['instruments'],
  stock_daily: ['daily'],
  stock_minute: ['minute'],
  stock_adj: ['adj_factor'],
  stock_enriched: ['enriched'],
  stock_financials: ['financials'],
  index_instruments: ['index'],
  index_daily: ['index'],
  index_minute: ['minute'],
  index_enriched: ['index'],
  etf_instruments: ['etf'],
  etf_daily: ['etf'],
  etf_minute: ['minute'],
  etf_adj: ['etf'],
  etf_enriched: ['etf'],
  regime: ['regime'],
}

const CAP_KEY_MAP: Partial<Record<CardKey, string>> = {
  stock_adj: 'adj_factor',
  etf_adj: 'adj_factor',
  stock_minute: 'kline.minute.batch',
  etf_minute: 'kline.minute.batch',
  index_minute: 'kline.minute.batch',
  stock_financials: 'financial',
  depth5: 'depth5.batch',
}

const GROUP_OF = new Map<CardKey, CardGroup>(DATA_CARD_DEFS.map(d => [d.key, d.group]))

/** 卡片排序/显隐存储的键: 内置卡用 CardKey, 扩展数据卡用 `ext:<config_id>` */
export type CardOrderKey = CardKey | `ext:${string}`

export const extCardKey = (id: string): `ext:${string}` => `ext:${id}`
export const isExtCardKey = (k: string): k is `ext:${string}` => k.startsWith('ext:')
export const extCardId = (k: string) => k.slice(4)

/** 卡片所属分组(供页面按组渲染); 未知 key (含 ext:*) 归入扩展组 */
export function cardGroupOf(key: string): CardGroup {
  return GROUP_OF.get(key as CardKey) ?? 'ext'
}

/**
 * 读取卡片显隐状态。结合档位能力决定默认值:
 * - 用户显式设置过(新 key 或对应旧 key) → 用设置值
 * - 未设置 + defaultHidden → 隐藏(无条件默认隐藏)
 * - 未设置 + defaultHiddenIfNoCap + 当前无能力 → 隐藏
 * - 其他 → 显示
 */
export function getCardVisibility(
  caps: Record<string, unknown> | undefined,
): Record<string, boolean> {
  const has = (capKey: string) => !capKey || !!caps?.[capKey]
  const override = storage.dataCardVisible.get({})
  const result: Record<string, boolean> = {}
  for (const def of DATA_CARD_DEFS) {
    const legacy = LEGACY_CANDIDATES[def.key] ?? []
    const legacyHit = legacy.find(k => k in override)
    if (def.key in override) {
      result[def.key] = override[def.key]
    } else if (legacyHit !== undefined) {
      result[def.key] = override[legacyHit]
    } else if (def.defaultHidden) {
      result[def.key] = false
    } else {
      result[def.key] = def.defaultHiddenIfNoCap ? has(CAP_KEY_MAP[def.key] ?? '') : true
    }
  }
  return result
}

/**
 * 读取卡片显示顺序(组内相对顺序; 跨组顺序无意义, 页面按固定组序渲染)。
 * - 用户拖拽设置过 → 用设置值(旧 key 展开为新 key, 去重; 补齐新增 key)
 * - 未设置 → 用 DATA_CARD_DEFS 默认顺序
 */
export function getCardOrder(): string[] {
  const saved = storage.dataCardOrder.get([]) as string[]
  const known = new Set<string>(DEFAULT_ORDER)
  const expanded: string[] = []
  const push = (k: string) => { if (!expanded.includes(k)) expanded.push(k) }
  if (saved.length) {
    for (const raw of saved) {
      if (known.has(raw) || raw.startsWith('ext:')) {
        push(raw)
      } else {
        for (const k of LEGACY_KEY_MAP[raw] ?? []) push(k)
      }
    }
  }
  // 补齐未出现的内置 key(新增卡片按默认顺序追加; ext:* 由调用方按配置补齐)
  for (const k of DEFAULT_ORDER) push(k)
  return expanded
}

export interface ExtCardItem {
  id: string
  label: string
  description?: string
}

export function PageSettingsModal({
  caps,
  extItems = [],
}: {
  caps: Record<string, unknown> | undefined
  /** 扩展数据卡配置 (动态, key = `ext:<id>`) */
  extItems?: ExtCardItem[]
}) {
  const [visible, setVisible] = useState<Record<string, boolean>>(() => getCardVisibility(caps))
  const [order, setOrder] = useState<string[]>(() => getCardOrder())

  const extById = useMemo(() => new Map(extItems.map(e => [e.id, e])), [extItems])
  // 新增的扩展配置尚未进入已存排序 → 追加到末尾(扩展组内靠后)
  const displayOrder = useMemo(() => {
    const missing = extItems.map(e => extCardKey(e.id)).filter(k => !order.includes(k))
    return missing.length ? [...order, ...missing] : order
  }, [order, extItems])

  const persistVisible = (next: Record<string, boolean>) => {
    setVisible(next)
    storage.dataCardVisible.set(next)
    window.dispatchEvent(new CustomEvent('data-card-visible-change'))
  }
  const persistOrder = (next: string[]) => {
    setOrder(next)
    storage.dataCardOrder.set(next)
    window.dispatchEvent(new CustomEvent('data-card-visible-change'))
  }

  const toggle = (key: string) => persistVisible({ ...visible, [key]: !(visible[key] ?? true) })

  const reset = () => {
    // 恢复默认: 默认顺序 + 除 defaultHidden 外全部显示
    const defaultVisible: Record<string, boolean> = {}
    for (const def of DATA_CARD_DEFS) defaultVisible[def.key] = !def.defaultHidden
    storage.dataCardVisible.set(defaultVisible)
    storage.dataCardOrder.set([...DEFAULT_ORDER])
    setVisible(defaultVisible)
    setOrder([...DEFAULT_ORDER])
    window.dispatchEvent(new CustomEvent('data-card-visible-change'))
  }

  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  )

  const defByKey = new Map(DATA_CARD_DEFS.map(d => [d.key, d]))

  const handleDragEnd = (event: DragEndEvent) => {
    const { active, over } = event
    if (!over || active.id === over.id) return
    const oldIdx = displayOrder.indexOf(active.id as string)
    const newIdx = displayOrder.indexOf(over.id as string)
    if (oldIdx < 0 || newIdx < 0) return
    // 只允许组内排序 — 跨组拖动视为无效(页面按固定组序渲染)
    if (cardGroupOf(active.id as string) !== cardGroupOf(over.id as string)) return
    persistOrder(arrayMove(displayOrder, oldIdx, newIdx))
  }

  return (
    <div className="space-y-2.5">
      <p className="text-xs text-secondary leading-relaxed">
        拖动手柄调整组内卡片顺序,勾选控制显隐。未勾选的卡片将隐藏,不影响数据本身。
      </p>
      <DndContext
        sensors={sensors}
        collisionDetection={closestCenter}
        onDragEnd={handleDragEnd}
      >
        <div className="space-y-4">
          {DATA_CARD_GROUPS.map((group) => {
            const groupKeys = displayOrder.filter(k => cardGroupOf(k) === group.key)
            if (!groupKeys.length) return null
            return (
              <div key={group.key}>
                <div className="text-[10px] font-medium uppercase tracking-wider text-muted mb-1.5">
                  {group.label}
                </div>
                <SortableContext items={groupKeys} strategy={verticalListSortingStrategy}>
                  <div className="space-y-1.5">
                    {groupKeys.map((key) => {
                      const def = defByKey.get(key as CardKey)
                      const ext = def ? null : extById.get(extCardId(key))
                      if (!def && !ext) return null
                      const on = visible[key] ?? true
                      return (
                        <SortableCardRow
                          key={key}
                          id={key}
                          label={def?.label ?? ext!.label}
                          desc={def?.desc ?? (ext!.description || '扩展数据 · ext_data')}
                          on={on}
                          onToggle={() => toggle(key)}
                        />
                      )
                    })}
                  </div>
                </SortableContext>
              </div>
            )
          })}
        </div>
      </DndContext>
      <div className="flex items-center justify-end pt-1">
        <button
          onClick={reset}
          className="px-2 py-0.5 rounded-btn text-[10px] text-secondary hover:text-foreground transition-colors"
        >
          恢复默认
        </button>
      </div>
    </div>
  )
}

// ── 可拖拽的卡片行 ──
function SortableCardRow({
  id, label, desc, on, onToggle,
}: {
  id: string
  label: string
  desc: string
  on: boolean
  onToggle: () => void
}) {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id })

  const style = {
    transform: CSS.Transform.toString(transform),
    transition,
    opacity: isDragging ? 0.6 : 1,
    zIndex: isDragging ? 10 : undefined,
  }

  return (
    <div
      ref={setNodeRef}
      style={style}
      className={`flex items-center gap-2 rounded-card border px-3 py-2 transition-colors ${
        isDragging ? 'bg-elevated shadow-lg' : ''
      } ${on ? 'border-accent/40 bg-accent/[0.05]' : 'border-border bg-base/30'}`}
    >
      {/* 拖拽手柄 */}
      <button
        type="button"
        {...attributes}
        {...listeners}
        className="cursor-grab active:cursor-grabbing text-muted hover:text-foreground transition-colors shrink-0"
        title="拖动排序"
      >
        <GripVertical className="h-4 w-4" />
      </button>
      {/* 显隐勾选 */}
      <button
        type="button"
        onClick={onToggle}
        className={`flex h-4 w-4 shrink-0 items-center justify-center rounded border transition-colors ${
          on ? 'bg-accent border-accent' : 'bg-base border-border'
        }`}
        role="checkbox"
        aria-checked={on}
      >
        {on && <Check className="h-3 w-3 text-white" strokeWidth={3} />}
      </button>
      <div className="min-w-0 flex-1">
        <div className="text-xs font-medium text-foreground">{label}</div>
        <div className="text-[10px] text-muted leading-snug">{desc}</div>
      </div>
    </div>
  )
}
