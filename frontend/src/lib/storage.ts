import type { EntryFilters, MarketFilterSource } from './entryFilterTypes'
import type { BacktestPriceBasis, ConceptCycleConfig, ConceptCycleStageSetting } from './api'
import type { DailyMarkerStyle } from './chart-types'

/**
 * 集中管理所有 localStorage 持久化。
 *
 * - key 在此注册，各页面只通过 storage.xxx.get/set 调用。
 * - 类型安全，不再散落 try/catch。
 */

function kv<T>(key: string) {
  return {
    get(fallback: T): T {
      try {
        const raw = localStorage.getItem(key)
        if (raw !== null) return JSON.parse(raw) as T
      } catch { /* ignore */ }
      return fallback
    },
    /** 仅在本地存有合法 JSON 时返回, 用于区分「未保存」与「已保存」 */
    getOrNull(): T | null {
      try {
        const raw = localStorage.getItem(key)
        if (raw !== null) return JSON.parse(raw) as T
      } catch { /* ignore */ }
      return null
    },
    set(val: T) {
      try { localStorage.setItem(key, JSON.stringify(val)) } catch { /* ignore */ }
    },
    remove() {
      try { localStorage.removeItem(key) } catch { /* ignore */ }
    },
  }
}

/** 新建策略默认基础过滤参数 (与策略 META.basic_filter 字段/单位一致: 价格元, 市值/成交额元, 换手%) */
export interface DefaultStrategyBasicFilter {
  price_min: number | null
  price_max: number | null
  float_cap_min: number | null
  float_cap_max: number | null
  amount_min: number | null
  amount_max: number | null
  turnover_min: number | null
  turnover_max: number | null
  exclude_st: boolean
  boards: string[]
}

export interface ConceptLeaderMappingRule {
  from: string
  to: string
  start_date?: string
  end_date?: string
}

export interface ConceptLeaderStockMappingRule {
  /** 标的代码 (支持 000555 或 000555.SZ) */
  symbol: string
  /** 标的名称 (仅前端展示, 不发送后端) */
  name?: string
  /** 归入的分组名 */
  to: string
  start_date?: string
  end_date?: string
}

export interface ConceptLeaderConfig {
  topN: number
  windowDays: number
  /** 特殊分组: 最近连续 N 个交易日都出现的概念 */
  recentDays: number
  leaderDays: number
  mappings: ConceptLeaderMappingRule[]
  /** 标的分组映射: 指定日期区间内该股每次涨停归入目标分组 */
  stockMappings: ConceptLeaderStockMappingRule[]
  /** 过滤概念分组名 (精确匹配, 命中后不出现在 tab 与统计中) */
  excludedConcepts: string[]
  /** 隐藏窗口内涨停次数小于该值的股票 (0=不过滤; 所有 tab 生效) */
  minLimitCount: number
  /** 最近 N 个交易日内无涨停则隐藏 (0=不过滤; 所有 tab 生效) */
  recentLimitDays: number
}

export const storage = {
  /** 查询轮询 / SSE 配置 */
  queryConfig:          kv<unknown>('tf-stocks-query-config'),

  /** 策略池 (screener) — v2 起为后端存储的影子副本 (回滚保险), 池本体见 /api/strategy-pool */
  strategyPool:         kv<string[]>('strategy-pool'),
  /** 旧分钟隔离池 — 仅作一次性迁移读取源, 迁移完成后移除该 key */
  strategyPoolMinute:   kv<string[]>('strategy-pool-1m'),
  /** 策略池 → 后端存储的一次性上载完成标记 (旧本地池先于后端偏好同步时兜底) */
  strategyPoolV2Migrated: kv<boolean>('tsp-strategy-pool-v2-migrated'),
  /** 策略库弹窗·左侧策略池排序 (视图偏好: 默认 / 加入时间 / 名称) */
  screenerPoolSort:     kv<string>('screener-pool-sort'),
  /** 策略页卡片区·分组 tab (视图偏好: all=全部 / none=未分组 / 分组id) */
  screenerPoolGroupTab: kv<string>('screener-pool-group-tab'),
  /** 即使没有已选策略也在策略页显示的自定义分组 ID。 */
  screenerVisibleEmptyGroups: kv<string[]>('screener-visible-empty-groups'),

  /** 自选列表列配置 */
  watchlistColumns:     kv<unknown[]>('watchlist_columns'),
  /** 自选列表「默认方案」快照 — 恢复默认时回到这份, 而非内置默认 */
  watchlistColumnsBaseline: kv<unknown[] | null>('watchlist_columns_baseline'),

  /** 个股日K信息条指标配置 */
  stockInfoBarFields:   kv<unknown[]>('stock_info_bar_fields'),
  /** 信息条指标「默认方案」快照 */
  stockInfoBarFieldsBaseline: kv<unknown[] | null>('stock_info_bar_fields_baseline'),

  /** 个股日K成交量对比设置 */
  stockVolumeCompare:   kv<{ enabled: boolean; days: number }>('stock_volume_compare'),

  /** 个股详情日K异动显示方式 */
  stockDailyMarkerStyle: kv<DailyMarkerStyle>('stock_daily_marker_style'),

  /** 个股 K 线未回补跳空缺口显示状态（默认关闭） */
  stockDailyShowGaps: kv<boolean>('stock_daily_show_gaps'),
  /** 个股 K 线涨停概念显示状态（默认关闭） */
  stockDailyShowConcepts: kv<boolean>('stock_daily_show_concepts'),
  /** 个股 K 线所属涨停概念情绪周期蒙板显示状态（默认关闭） */
  stockDailyShowCycles: kv<boolean>('stock_daily_show_cycles'),
  /** 个股详情副图的未回补跳空缺口显示状态 */
  stockPreviewSideShowGaps: kv<boolean>('stock_preview_side_show_gaps'),

  /** 个股详情多日分时周期 */
  stockPreviewIntradayDays: kv<number>('stock_preview_intraday_days'),

  /** 个股详情外链 URL 模板 (支持 {code}/{market}/{symbol}; 留空关闭) */
  stockExternalTemplate: kv<string>('stock_external_template'),

  /** 策略结果列表列配置 */
  screenerResultColumns: kv<unknown[]>('screener_result_columns'),
  /** 策略结果列表「默认方案」快照 */
  screenerResultColumnsBaseline: kv<unknown[] | null>('screener_result_columns_baseline'),
  screenerProfileBaselines: kv<Record<string, unknown[]>>('screener_profile_baselines'),

  /** 自选列表视图模式 table | card (分组卡片为临时模式, 不持久化) */
  watchlistView:        kv<string>('watchlist_view'),

  /** 自选列表日K蜡烛图显示状态 */
  watchlistCandle:      kv<boolean>('watchlist_showCandle'),

  /** 自选列表分时图显示状态 */
  watchlistIntraday:    kv<boolean>('watchlist_showIntraday'),

  /** 策略结果列表日K蜡烛图显示状态 */
  screenerCandle:       kv<boolean>('screener_showCandle'),

  /** 策略结果列表分时图显示状态 */
  screenerIntraday:     kv<boolean>('screener_showIntraday'),

  /** 自选列表分时纵轴模式: adaptive | limit */
  watchlistIntradayYMode: kv<string>('watchlist_intradayYMode'),

  /** 策略结果列表分时纵轴模式: adaptive | limit */
  screenerIntradayYMode:  kv<string>('screener_intradayYMode'),

  /** 策略结果列表"策略"列标签展开状态 (false=默认收起: 每行首个+计数, 行内可单独展开) */
  screenerStrategyTags: kv<boolean>('screener_strategyTagsExpanded'),

  /** 策略结果列表视图层条件过滤 (板块/排除ST/自定义扩展与指标条件, 跨策略持久化) */
  screenerConditionFilter: kv<unknown>('screener_condition_filter'),

  /** 自选列表板块筛选 */
  watchlistBoardFilter: kv<string[]>('watchlist_boardFilter'),

  /** 自选列表排除 ST 标的 (默认不排除) */
  watchlistExcludeST:    kv<boolean>('watchlist_excludeST'),

  /** 自选分组统计条配置 (metric: 统计指标, sort: 排序方式, card*: 分组卡片显示项) */
  watchlistGroupStats: kv<{ metric: string; sort: string; cardTopN?: number; cardColorBar?: boolean; cardRank?: boolean }>('watchlist_groupStats'),

  /** 异动监控: 主开关 (默认关, 开启后才轮询计算; 告警走监控中心规则) */
  abnormalEnabled:      kv<boolean>('abnormal_enabled'),

  /** 异动监控: 上次计算结果 (关闭开关后仍展示, 含 asof 计算时间戳) */
  abnormalLastResult:   kv<unknown>('abnormal_last_result'),

  /** Screener 卡片尺寸 */
  screenerCardSize:     kv<string>('screener-card-size'),

  /** 界面整体缩放 (0.8–1.5, 设置→系统→界面缩放; 桌面客户端无浏览器缩放快捷键) */
  pageZoom:             kv<number>('tf-page-zoom'),

  /** 连板梯队板块筛选 */
  limitLadderBoard:     kv<string[]>('limit-ladder-board-filter'),

  /** 连板梯队 是否显示低价股 (默认显示; 阈值在连板梯队配置中定义) */
  limitLadderLowPrice:  kv<boolean>('limit-ladder-low-price'),

  /** 连板梯队 ext 字段配置 */
  limitLadderExtFields: kv<Record<string, any>>('limit-ladder-ext-fields'),

  /** 连板梯队 概念/行业 显示开关 */
  limitLadderShowExt:   kv<{ concept: boolean; industry: boolean }>('limit-ladder-show-ext'),

  /** 连板梯队 分组方式: none=按板数梯队, concept/industry=按概念/行业分组 */
  limitLadderGroupBy:   kv<'none' | 'concept' | 'industry'>('limit-ladder-group-by'),

  /** 连板梯队 涨停/跌停 切换方向 */
  limitLadderDirection: kv<'up' | 'down'>('limit-ladder-direction'),

  /** 连板梯队 封单显示模式: vol=按成交量(手), amount=按金额(元) */
  limitLadderSealMode:  kv<'vol' | 'amount'>('limit-ladder-seal-mode'),

  /** 连板梯队 展示模式: chart=卡片图, table=明细表格 */
  limitLadderViewMode:  kv<'chart' | 'table'>('limit-ladder-view-mode'),

  /** 连板梯队 与昨日晋级对比视图开关 */
  limitLadderCompare:   kv<boolean>('limit-ladder-compare'),

  /** 概念龙头配置: 前 N 分组 / 统计交易日窗口 / 总龙头连续涨停天数 / 分组名称映射 */
  conceptLeaderConfig:  kv<ConceptLeaderConfig>('concept-leader-config'),

  /** 概念龙头 板块/ST 过滤 (多选; 默认四个板块, 过滤 ST) */
  conceptLeaderBoard:   kv<string[]>('concept-leader-board-filter'),

  /** 接力周期 弹窗展开成员统计是否隐藏杂毛 */
  conceptLeaderCycleHideMisc: kv<boolean>('concept-leader-cycle-hide-misc'),

  /** 接力周期 手动阶段划分 (tab_key → 阶段设置列表) */
  conceptLeaderCycleManualStages: kv<Record<string, ConceptCycleStageSetting[]>>('concept-leader-cycle-manual-stages'),
  /** 各分组情绪周期模式: 未记录的 key 视为不设置(off) */
  conceptLeaderCycleModes: kv<Record<string, 'default' | 'custom'>>('concept-leader-cycle-modes'),
  /** 各分组情绪周期算法配置: 未记录的 key 使用默认阈值 */
  conceptLeaderCycleConfigs: kv<Record<string, Partial<ConceptCycleConfig>>>('concept-leader-cycle-configs'),

  /** 策略创建草稿（新建专用） */
  strategyDraft: kv<{ name: string; description: string; direction: string; style?: string; rules: string; code: string; step: number; strategyId: string; source?: 'ai' | 'custom' } | null>('strategy-draft'),

  /** 新建策略默认基础过滤参数 (策略页「默认基础参数」设置; null=未自定义, 用内置默认) */
  defaultStrategyBasicFilter: kv<DefaultStrategyBasicFilter | null>('default-strategy-basic-filter'),

  /** 策略修改草稿（AI修改专用，不影响创建按钮） */
  strategyModify: kv<{ name: string; description: string; direction: string; style?: string; rules: string; code: string; step: number; strategyId: string; source?: 'ai' | 'custom' } | null>('strategy-modify'),

  /** 策略构建器草稿（旧版兼容，逐渐废弃） */
  strategyBuilderDraft: kv<{ name: string; description: string; direction: string; style?: string; rules: string; code: string; step: number; strategyId: string; source?: 'ai' | 'custom' } | null>('strategy-builder-draft'),

  /** 已保存策略的原始规则（策略ID → 规则文本） */
  strategyRules: kv<Record<string, string>>('strategy-rules'),

  /** 策略回测快捷区间按钮配置 */
  strategyBacktestQuickRanges: kv<unknown>('strategy-backtest-quick-ranges'),

  /** 策略回测最后一次成功结果和参数 */
  strategyBacktestLast: kv<{
    selectedStrategy: string | null
    symbols: string
    assetType?: 'stock' | 'etf'
    priceBasis?: BacktestPriceBasis
    start: string
    end: string
    matching: 'close_t' | 'open_t' | 'open_t+1'
    entryFill: 'close_t' | 'open_t' | 'open_t+1'
    exitFill: 'close_t' | 'open_t+1' | 'signal_next_minute'
    fees: string
    stampTax?: string
    slippage: string
    maxPositions: string
    maxExposure: string
    initialCapital: string
    positionSizing: 'equal' | 'score_weight' | 'policy'
    positionPolicyId?: string
    positionPolicyParams?: Record<string, number | boolean | string>
    mode: 'position' | 'full'
    holdingDays: string
    minuteFill?: boolean
    regimeStates?: string[]
    regimeMinScore?: number | ''
    marketFilterSource?: MarketFilterSource
    entryFilters?: EntryFilters
    auditFutureLeak?: boolean
    params?: Record<string, any>
    overrides?: Record<string, any>
    strategyConfigSignature?: string
    result: any
  } | null>('strategy-backtest-last'),

  /** 概念分析页面字段配置 */
  conceptAnalysisConfig: kv<Record<string, any>>('concept-analysis-config'),

  /** 行业分析页面字段配置 */
  industryAnalysisConfig: kv<Record<string, any>>('industry-analysis-config'),

  /** 数据页画像卡片显隐 (卡片key → 是否显示) */
  dataCardVisible: kv<Record<string, boolean>>('data-card-visible'),
  /** 数据页画像卡片顺序 (卡片key 数组, 长度=卡片总数) */
  dataCardOrder: kv<string[]>('data-card-order'),
} as const
