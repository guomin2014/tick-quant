import type {
  ConceptCycleConfig,
  ConceptCycleMember,
  ConceptCycleRole,
  ConceptCycleStage,
  ConceptCycleStageSetting,
  ConceptLeaderCycleAnalysis,
} from '@/lib/api'

/** 阶段背景色板 (低透明度, 亮/暗主题通用) */
const STAGE_COLORS = [
  '56, 189, 248',   // 天蓝
  '251, 191, 36',   // 琥珀
  '52, 211, 153',   // 翠绿
  '167, 139, 250',  // 紫罗兰
  '251, 113, 133',  // 玫红
  '34, 211, 238',   // 青
  '251, 146, 60',   // 橙
  '163, 230, 53',   // 黄绿
  '244, 114, 182',  // 粉
  '129, 140, 248',  // 靛蓝
] as const

/** 情绪周期算法默认配置 (与后端默认值一致) */
export const DEFAULT_CYCLE_CONFIG: ConceptCycleConfig = {
  climaxUps: 7,
  extremeUps: 15,
  icePointDowns: 5,
  oscClimaxUps: 7,
  relayMinBoards: 4,
}

function clampCycleInt(v: unknown, lo: number, hi: number, fallback: number): number {
  const n = Number(v)
  if (!Number.isFinite(n)) return fallback
  return Math.max(lo, Math.min(hi, Math.round(n)))
}

/** 规范化缓存的算法配置: 缺字段/非法值回退默认值, 保证极致阈值大于高潮阈值 */
export function normalizeCycleConfig(raw?: Partial<ConceptCycleConfig> | null): ConceptCycleConfig {
  const climaxUps = clampCycleInt(raw?.climaxUps, 1, 500, DEFAULT_CYCLE_CONFIG.climaxUps)
  let extremeUps = clampCycleInt(raw?.extremeUps, 2, 500, DEFAULT_CYCLE_CONFIG.extremeUps)
  if (extremeUps <= climaxUps) extremeUps = Math.min(500, climaxUps + 1)
  return {
    climaxUps,
    extremeUps,
    icePointDowns: clampCycleInt(raw?.icePointDowns, 1, 30, DEFAULT_CYCLE_CONFIG.icePointDowns),
    oscClimaxUps: clampCycleInt(raw?.oscClimaxUps, 0, 500, DEFAULT_CYCLE_CONFIG.oscClimaxUps),
    relayMinBoards: clampCycleInt(raw?.relayMinBoards, 1, 10, DEFAULT_CYCLE_CONFIG.relayMinBoards),
  }
}

const ROLE_TYPES = new Set<string>([
  'leader', 'trend', 'aux', 'rear', 'follow', 'patch_leader', 'patch', 'misc',
])

/** 股票名称旁展示的龙分类: 连板 / 趋势 / 辅助 */
const DRAGON_KIND: Partial<Record<ConceptCycleRole, { label: string; title: string; className: string }>> = {
  leader: {
    label: '连板',
    title: '连板龙',
    className: 'border-red-500/40 bg-red-500/10 text-red-600 dark:text-red-400',
  },
  trend: {
    label: '趋势',
    title: '趋势龙',
    className: 'border-violet-500/40 bg-violet-500/10 text-violet-600 dark:text-violet-400',
  },
  aux: {
    label: '辅助',
    title: '辅龙',
    className: 'border-sky-500/40 bg-sky-500/10 text-sky-600 dark:text-sky-400',
  },
}

const ROLE_ORDER: Record<string, number> = { leader: 0, trend: 1, aux: 2 }

/** 正整数 → 中文数字 (阶段标记: 1 → 一) */
export function chineseNumber(n: number): string {
  const digits = ['零', '一', '二', '三', '四', '五', '六', '七', '八', '九']
  const v = Math.floor(Number(n))
  if (!Number.isFinite(v) || v <= 0) return String(n)
  if (v < 10) return digits[v]
  if (v < 20) return `十${v % 10 ? digits[v % 10] : ''}`
  if (v < 100) return `${digits[Math.floor(v / 10)]}十${v % 10 ? digits[v % 10] : ''}`
  return String(v)
}

/** 日期列情绪文字配色: 分化/分歧告警黄, 高潮/极致红, 冰点蓝, 其余中性 */
export function sentimentColorClass(sentiment: string): string {
  const s = sentiment.trim()
  if (s === '分化' || s === '分歧') return 'text-amber-600 dark:text-amber-400'
  if (s === '高潮' || s === '极致') return 'text-red-600 dark:text-red-400'
  if (s === '冰点') return 'text-sky-600 dark:text-sky-400'
  return 'text-secondary dark:text-muted'
}

/** 阶段展示名: 自定义阶段名优先, 否则用「阶段一/阶段二…」 */
export function stageDisplayName(stage: Pick<ConceptCycleStage, 'stage' | 'name'>): string {
  const name = (stage.name ?? '').trim()
  return name || `阶段${chineseNumber(stage.stage)}`
}

/** 同一阶段的日期列使用同一背景色 */
export function stageBackground(index: number): string {
  const len = STAGE_COLORS.length
  const rgb = STAGE_COLORS[((index % len) + len) % len]
  return `rgba(${rgb}, 0.14)`
}

export interface DayCycleMeta {
  stageKey: string
  stageNo: number
  stageLabel: string
  background: string
  isFirstDay: boolean
  marker: string
  sentiment: string
  leader: string | null
  leaderName: string
  title: string
}

export interface StockCycleBadge {
  key: string
  label: string
  className: string
  title: string
}

export interface CycleDecorations {
  days: Map<string, DayCycleMeta>
  badges: Map<string, StockCycleBadge[]>
}

function effectiveRole(m: ConceptCycleMember): string {
  const manual = m.manual_role
  return typeof manual === 'string' && ROLE_TYPES.has(manual) ? manual : m.role
}

/** 把周期分析结果转成列表页所需装饰: 日期列阶段元信息 + 股票名称旁龙头标识 */
export function buildCycleDecorations(
  analysis: ConceptLeaderCycleAnalysis | null | undefined,
  days: string[],
): CycleDecorations {
  const out: CycleDecorations = { days: new Map(), badges: new Map() }
  if (!analysis) return out

  const allStages: { chain: number; stage: ConceptCycleStage }[] = []
  for (const ch of analysis.chains ?? []) {
    for (const st of ch.stages ?? []) {
      allStages.push({ chain: ch.chain, stage: st })
    }
  }

  const stageByKey = new Map<string, ConceptCycleStage>()
  const colorByKey = new Map<string, number>()
  allStages.forEach(({ chain, stage }, idx) => {
    const key = `${chain}:${stage.stage}`
    stageByKey.set(key, stage)
    colorByKey.set(key, idx)
  })

  const dailyByDate = new Map<string, NonNullable<ConceptLeaderCycleAnalysis['daily']>[number]>()
  for (const row of analysis.daily ?? []) dailyByDate.set(row.date, row)

  for (const day of days) {
    const row = dailyByDate.get(day)
    let stage: ConceptCycleStage | undefined
    let stageKey = ''
    if (row) {
      stageKey = `${row.chain}:${row.stage}`
      stage = stageByKey.get(stageKey)
    }
    if (!stage) {
      const hit = allStages.find(({ stage: st }) => day >= st.start && day <= st.end)
      if (hit) {
        stage = hit.stage
        stageKey = `${hit.chain}:${stage.stage}`
      }
    }
    if (!stage && !row) continue
    const stageNo = stage?.stage ?? row!.stage
    const label = stage ? stageDisplayName(stage) : `阶段${chineseNumber(stageNo)}`
    const leader = row?.leader ?? stage?.leader ?? null
    const leaderName = row?.leader_name || (leader ? leader.split('.')[0] : '')
    const colorIdx = colorByKey.get(stageKey) ?? Math.max(0, stageNo - 1)
    const sentiment = row?.sentiment ?? ''
    out.days.set(day, {
      stageKey,
      stageNo,
      stageLabel: label,
      background: stageBackground(colorIdx),
      isFirstDay: Boolean(stage && day === stage.start),
      marker: `（${chineseNumber(stageNo)}）`,
      sentiment,
      leader,
      leaderName,
      title: `${label}${sentiment ? ` · ${sentiment}` : ''}${leaderName ? ` · 龙头 ${leaderName}` : ''}`,
    })
  }

  // 阶段内部顺序: 阶段时间顺序 → 龙分类顺序
  type BadgeEntry = StockCycleBadge & { order: number; roleOrder: number }
  const bySymbol = new Map<string, BadgeEntry[]>()
  const seen = new Set<string>()
  allStages.forEach(({ stage }, stageOrder) => {
    const stageLabel = stageDisplayName(stage)
    for (const m of stage.members ?? []) {
      const role = effectiveRole(m)
      const kind = DRAGON_KIND[role as ConceptCycleRole]
      if (!kind) continue
      const key = `${m.symbol}|${stageLabel}|${role}`
      if (seen.has(key)) continue
      seen.add(key)
      const list = bySymbol.get(m.symbol) ?? []
      list.push({
        key,
        label: `${stageLabel}·${kind.label}`,
        className: kind.className,
        title: `${stageLabel} · ${kind.title}`,
        order: stageOrder,
        roleOrder: ROLE_ORDER[role] ?? 9,
      })
      bySymbol.set(m.symbol, list)
    }
  })
  for (const [symbol, list] of bySymbol) {
    list.sort((a, b) => a.order - b.order || a.roleOrder - b.roleOrder)
    out.badges.set(symbol, list.map(({ order: _o, roleOrder: _r, ...badge }) => badge))
  }
  return out
}

/** 周期分析的当前最新状态 (用于列表顶部表头展示) */
export interface LatestCycleStatus {
  date: string
  stageNo: number
  stageLabel: string
  /** 当前日期是所在阶段的第几个交易日; 无 daily 时为 null */
  dayNo: number | null
  sentiment: string
  label: string
  title: string
}

/** 取最新交易日的阶段与情绪作为当前周期状态; 无 daily 时回退到最后一个阶段 */
export function getLatestCycleStatus(
  analysis: ConceptLeaderCycleAnalysis | null | undefined,
): LatestCycleStatus | null {
  if (!analysis) return null
  const stages = new Map<string, ConceptCycleStage>()
  let lastStage: ConceptCycleStage | null = null
  for (const ch of analysis.chains ?? []) {
    for (const st of ch.stages ?? []) {
      stages.set(`${ch.chain}:${st.stage}`, st)
      lastStage = st
    }
  }

  const daily = analysis.daily ?? []
  const latestDaily = [...daily].sort((a, b) => a.date.localeCompare(b.date)).pop()
  if (latestDaily) {
    const stage = stages.get(`${latestDaily.chain}:${latestDaily.stage}`)
    const stageNo = stage?.stage ?? latestDaily.stage
    const stageLabel = stage ? stageDisplayName(stage) : `阶段${chineseNumber(stageNo)}`
    const sentiment = (latestDaily.sentiment ?? '').trim()
    const leaderName = latestDaily.leader_name || (latestDaily.leader ? latestDaily.leader.split('.')[0] : '')
    // 阶段内第几天: 同一链同一阶段中不晚于最新交易日的交易日条数
    const dayCount = daily.filter(
      d => d.chain === latestDaily.chain && d.stage === latestDaily.stage && d.date <= latestDaily.date,
    ).length
    const dayNo = dayCount > 0 ? dayCount : null
    const dayPart = dayNo ? `第${dayNo}天` : ''
    const labelParts = [stageLabel, dayPart, sentiment].filter(Boolean)
    const titleParts = [
      `情绪周期最新状态 ${latestDaily.date}`,
      stageLabel,
      dayPart,
      sentiment,
      leaderName ? `龙头 ${leaderName}` : '',
    ].filter(Boolean)
    return {
      date: latestDaily.date,
      stageNo,
      stageLabel,
      dayNo,
      sentiment,
      label: labelParts.join(' · '),
      title: titleParts.join(' · '),
    }
  }

  if (lastStage) {
    const stageLabel = stageDisplayName(lastStage)
    return {
      date: lastStage.end,
      stageNo: lastStage.stage,
      stageLabel,
      dayNo: null,
      sentiment: '',
      label: stageLabel,
      title: `情绪周期最新状态 ${lastStage.end} · ${stageLabel}`,
    }
  }
  return null
}

/** 当前分析结果中的阶段 → 设置表单草稿 (用于切到自定义时预填) */
export function cycleStagesToSettings(
  analysis: ConceptLeaderCycleAnalysis | null | undefined,
): ConceptCycleStageSetting[] {
  const out: ConceptCycleStageSetting[] = []
  for (const ch of analysis?.chains ?? []) {
    for (const st of ch.stages ?? []) {
      out.push({
        name: st.name ?? '',
        start: st.start,
        end: st.end,
        leader: st.leader ?? '',
      })
    }
  }
  return out
}
