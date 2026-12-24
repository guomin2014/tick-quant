import { useQuery } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { CheckCircle2, CircleHelp, Loader2, XCircle } from 'lucide-react'
import {
  api,
  type StrategyBacktestTrade,
  type StrategySignalDetail,
  type TradeTriggerCondition,
} from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { useCustomSignalNames } from '@/lib/useCustomSignalNames'
import { cnSignal } from '@/lib/signals'

/** 信号条件取值的通用格式化: 数字去浮点噪声, 字符串原样, 缺失显示 —。 */
function fmtVal(v: number | string | null | undefined): string {
  if (v == null) return '—'
  if (typeof v === 'number') {
    if (!Number.isFinite(v)) return '—'
    return Number.isInteger(v) ? String(v) : String(Number(v.toFixed(4)))
  }
  return String(v)
}

function fmtPctVal(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${(v * 100).toFixed(2)}%`
}

function PassIcon({ passed }: { passed: boolean | null | undefined }) {
  if (passed === true) return <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-bull" />
  if (passed === false) return <XCircle className="h-3.5 w-3.5 shrink-0 text-bear" />
  return <CircleHelp className="h-3.5 w-3.5 shrink-0 text-muted" />
}

type SignalQuery = ReturnType<typeof useSignalDetailQuery>
type EntryQuery = ReturnType<typeof useEntryDetailQuery>

function QueryState({ loading, error, errorMessage, empty, children }: {
  loading: boolean
  error: boolean
  errorMessage?: string | null
  empty?: boolean
  children: ReactNode
}) {
  if (loading) {
    return (
      <div className="flex items-center gap-1.5 py-1 text-[11px] text-muted">
        <Loader2 className="h-3 w-3 animate-spin" />条件重放中…
      </div>
    )
  }
  if (error) {
    return (
      <div className="py-1 text-[11px] text-muted">
        {errorMessage || '条件定义不可用 (可能已删除或改名)'}
      </div>
    )
  }
  if (empty) return <div className="py-1 text-[11px] text-muted">无条件定义</div>
  return <>{children}</>
}

function exprText(side: 'left' | 'right', c: StrategySignalDetail['conditions'][number]): string {
  const name = side === 'left' ? c.left : c.right
  const days = side === 'left' ? c.left_days : c.right_days
  return days > 0 ? `${name}(${days}日前)` : name
}

/** 信号列条件重放 (csg_/signal_ 输出列) */
function SignalLeg({ title, signalLabel, query }: {
  title: string
  signalLabel?: string
  query: SignalQuery
}) {
  const { data, isLoading, isError } = query
  return (
    <div>
      {signalLabel && (
        <div className="mb-1 text-[10px] text-muted">
          {title}信号 <span className="text-accent/80">{signalLabel}</span>
        </div>
      )}
      <QueryState loading={isLoading} error={isError} empty={!!data && !data.conditions.length && data.supported !== false}>
        {data?.supported === false ? (
          <div className="py-1 text-[11px] text-muted">{title}为盘中信号, 暂不支持按日重放条件</div>
        ) : (
          <div>
            <div className="mb-1 flex items-center gap-1.5 text-[11px] font-medium text-secondary">
              {title}
              <span className="font-mono text-[10px] text-muted">{data?.signal_column}</span>
              <span className="text-muted">· {data?.date}</span>
              {data?.passed != null && (
                <span className={`ml-auto inline-flex items-center gap-1 text-[10px] ${data.passed ? 'text-bull' : 'text-bear'}`}>
                  <PassIcon passed={data.passed} />{data.passed ? '全部满足' : '未全部满足'}
                </span>
              )}
            </div>
            <ul className="space-y-1">
              {(data?.conditions ?? []).map((c, i) => (
                <li key={i} className="rounded border border-border/50 bg-base/40 px-2 py-1 text-[11px] leading-4">
                  <div className="flex items-center gap-1.5">
                    <PassIcon passed={c.passed} />
                    <span className="font-mono text-foreground">{exprText('left', c)}</span>
                    <span className="text-secondary">{c.op_label}</span>
                    <span className="font-mono text-foreground">{exprText('right', c)}</span>
                  </div>
                  <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 pl-5 text-[10px] text-muted">
                    <span>左值 <span className="num text-secondary">{fmtVal(c.left_value)}</span>{c.left_date ? ` @${c.left_date.slice(5)}` : ''}</span>
                    <span>右值 <span className="num text-secondary">{fmtVal(c.right_value)}</span></span>
                  </div>
                </li>
              ))}
            </ul>
          </div>
        )}
      </QueryState>
    </div>
  )
}

function TriggerConditionRow({ c }: { c: TradeTriggerCondition }) {
  const valueText = `${fmtVal(c.value)}${c.unit ? ` ${c.unit}` : ''}`
  const thresholdText = c.threshold != null ? `${fmtVal(c.threshold)}${c.unit ? ` ${c.unit}` : ''}` : null
  return (
    <li className="rounded border border-border/50 bg-base/40 px-2 py-1 text-[11px] leading-4">
      <div className="flex items-center gap-1.5">
        <PassIcon passed={c.passed} />
        <span className="text-foreground">{c.label}</span>
        {c.op && <span className="text-secondary">{c.op_label || c.op}</span>}
        {thresholdText && <span className="font-mono text-foreground">{thresholdText}</span>}
      </div>
      {(c.expression || c.value != null || c.detail) && (
        <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 pl-5 text-[10px] text-muted">
          {c.expression && <span className="font-mono">{c.expression}</span>}
          {c.value != null && (
            <span>取值 <span className="num text-secondary">{valueText}</span></span>
          )}
          {c.detail && <span>{c.detail}</span>}
        </div>
      )}
    </li>
  )
}

/** filter_history 类策略入场条件重放 (entry-detail) */
function EntryLeg({ title, query }: { title: string; query: EntryQuery }) {
  const { data, isLoading, isError, error } = query
  return (
    <div>
      <QueryState loading={isLoading} error={isError}
        errorMessage={isError ? String((error as Error)?.message ?? '') : null}
        empty={!!data && !data.conditions.length && !data.rules && !Object.keys(data.fields ?? {}).length}>
        {data && (
          <div>
            <div className="mb-1 flex items-center gap-1.5 text-[11px] font-medium text-secondary">
              {title}
              <span className="text-muted">· {data.date}</span>
              <span className={`ml-auto inline-flex items-center gap-1 text-[10px] ${data.passed ? 'text-bull' : 'text-bear'}`}>
                <PassIcon passed={data.passed} />{data.passed ? '条件满足' : '条件未全部满足'}
              </span>
            </div>
            {data.conditions.length > 0 ? (
              <ul className="space-y-1">
                {data.conditions.map((c, i) => <TriggerConditionRow key={c.key ?? i} c={c} />)}
              </ul>
            ) : data.rules ? (
              <details className="text-[11px] text-muted">
                <summary className="cursor-pointer text-accent/80">查看策略规则</summary>
                <pre className="mt-1 whitespace-pre-wrap rounded border border-border/50 bg-base/40 p-2 text-[10px] leading-4">{data.rules}</pre>
              </details>
            ) : null}
            {Object.keys(data.fields ?? {}).length > 0 && (
              <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-0.5 text-[10px] text-muted">
                {Object.entries(data.fields).map(([k, v]) => (
                  <span key={k}>{k} <span className="num text-secondary">{fmtVal(v)}</span></span>
                ))}
              </div>
            )}
          </div>
        )}
      </QueryState>
    </div>
  )
}

const EXIT_REASON_LABELS: Record<string, string> = {
  stop_loss: '止损',
  take_profit: '止盈',
  trailing_stop: '移动止损',
  trailing_take_profit: '回撤止盈',
  max_hold: '超期平仓',
  pending_exit: '待卖出',
  end: '期末平仓',
}

interface ExitRuleInfo {
  key: string
  label: string
  threshold: string
  actual: string
  fired: boolean
}

/** 规则类卖出 (止损/止盈/超期等): 用 strategy_info 阈值 + 实际盈亏/持仓天数对照。 */
function ExitRuleLeg({ trade, strategyInfo }: {
  trade: StrategyBacktestTrade
  strategyInfo?: Props['strategyInfo']
}) {
  const reason = trade.exit_reason || ''
  const label = EXIT_REASON_LABELS[reason] ?? reason
  const pnl = trade.pnl_pct
  const duration = trade.duration
  const rules: ExitRuleInfo[] = []

  const push = (key: string, ruleLabel: string, threshold: string, actual: string, fired: boolean) => {
    rules.push({ key, label: ruleLabel, threshold, actual, fired })
  }

  if (strategyInfo?.stop_loss != null) {
    push('stop_loss', '止损', `盈亏 ≤ ${fmtPctVal(strategyInfo.stop_loss)}`,
      `盈亏 ${fmtPctVal(pnl)}`, reason === 'stop_loss')
  }
  if (strategyInfo?.take_profit != null) {
    push('take_profit', '止盈', `盈亏 ≥ ${fmtPctVal(strategyInfo.take_profit)}`,
      `盈亏 ${fmtPctVal(pnl)}`, reason === 'take_profit')
  }
  if (strategyInfo?.trailing_stop != null) {
    push('trailing_stop', '移动止损', `回撤 ≥ ${fmtPctVal(strategyInfo.trailing_stop)}`,
      `盈亏 ${fmtPctVal(pnl)}`, reason === 'trailing_stop')
  }
  if (strategyInfo?.trailing_take_profit_activate != null || strategyInfo?.trailing_take_profit_drawdown != null) {
    push('trailing_take_profit', '回撤止盈',
      `激活 ${fmtPctVal(strategyInfo.trailing_take_profit_activate)} / 回撤 ${fmtPctVal(strategyInfo.trailing_take_profit_drawdown)}`,
      `盈亏 ${fmtPctVal(pnl)}`, reason === 'trailing_take_profit')
  }
  if (strategyInfo?.max_hold_days != null) {
    push('max_hold', '最长持有', `≥ ${strategyInfo.max_hold_days} 个交易日`,
      `持仓 ${duration ?? '—'} 天`, reason === 'max_hold')
  }

  return (
    <div>
      <div className="mb-1 flex items-center gap-1.5 text-[11px] font-medium text-secondary">
        卖出 · {label}
        <span className="text-muted">· {String(trade.exit_date).slice(0, 10)}</span>
      </div>
      {rules.length === 0 ? (
        <div className="py-1 text-[11px] text-muted">该策略未配置规则类卖出条件</div>
      ) : (
        <ul className="space-y-1">
          {rules.map(r => (
            <li key={r.key} className={`rounded border px-2 py-1 text-[11px] leading-4 ${
              r.fired ? 'border-accent/30 bg-accent/5' : 'border-border/50 bg-base/40 opacity-70'
            }`}>
              <div className="flex items-center gap-1.5">
                {r.fired
                  ? <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-bull" />
                  : <CircleHelp className="h-3.5 w-3.5 shrink-0 text-muted" />}
                <span className="text-foreground">{r.label}</span>
                <span className="text-secondary">{r.threshold}</span>
                {r.fired && <span className="ml-auto text-[10px] text-accent">本次触发</span>}
              </div>
              <div className="mt-0.5 pl-5 text-[10px] text-muted">{r.actual}</div>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function useSignalDetailQuery(signal: string | null | undefined, symbol: string, date: string | null | undefined) {
  return useQuery({
    queryKey: QK.signalDetail(signal ?? '', symbol, date ?? ''),
    queryFn: () => api.strategySignalDetail(signal!, symbol, date!),
    enabled: !!signal && !!date,
    staleTime: 60_000,
    retry: false,
  })
}

function useEntryDetailQuery(args: {
  strategyId: string | null | undefined
  symbol: string
  date: string | null | undefined
  params?: Record<string, any> | null
  overrides?: Record<string, any> | null
  assetType?: string
  enabled?: boolean
}) {
  const { strategyId, symbol, date, params, overrides, assetType, enabled = true } = args
  return useQuery({
    queryKey: ['backtest-entry-detail', strategyId, symbol, date,
      JSON.stringify(params ?? null), JSON.stringify(overrides ?? null), assetType ?? 'stock'] as const,
    queryFn: () => api.strategyEntryDetail({
      strategy_id: strategyId!, symbol, date: date!,
      params, overrides, asset_type: assetType,
    }),
    enabled: enabled && !!strategyId && !!date,
    staleTime: 60_000,
    retry: false,
  })
}

interface Props {
  trade: StrategyBacktestTrade
  config?: {
    strategy_id?: string
    params?: Record<string, any> | null
    overrides?: Record<string, any> | null
    asset_type?: string
  } | null
  strategyInfo?: {
    name?: string
    stop_loss?: number | null
    take_profit?: number | null
    trailing_stop?: number | null
    trailing_take_profit_activate?: number | null
    trailing_take_profit_drawdown?: number | null
    max_hold_days?: number | null
  } | null
}

/** 交易回放触发条件面板: 买入/卖出各自展示触发条件与当日取值。
 *  入场: 信号列走 signal-detail 重放; filter_history 策略走 entry-detail。
 *  卖出: 信号卖出走 signal-detail; 规则卖出用 strategy_info 阈值对照实际盈亏/持仓。 */
export function TradeTriggerPanel({ trade, config, strategyInfo }: Props) {
  const signalNames = useCustomSignalNames()
  const symbol = trade.symbol
  const entryDate = String(trade.entry_signal_date ?? trade.entry_date ?? '').slice(0, 10)
  const exitDate = String(trade.exit_signal_date ?? trade.exit_date ?? '').slice(0, 10)

  const entrySignalQuery = useSignalDetailQuery(trade.entry_signal_id, symbol, entryDate)
  const entryFilterQuery = useEntryDetailQuery({
    strategyId: config?.strategy_id,
    symbol,
    date: entryDate,
    params: config?.params,
    overrides: config?.overrides,
    assetType: config?.asset_type,
    enabled: !trade.entry_signal_id,
  })
  const exitSignalQuery = useSignalDetailQuery(
    trade.exit_reason === 'signal' ? trade.exit_signal_id : null,
    symbol,
    exitDate,
  )

  const hasEntry = !!trade.entry_signal_id || !!config?.strategy_id
  const hasExit = trade.exit_reason === 'signal'
    ? !!trade.exit_signal_id
    : ['stop_loss', 'take_profit', 'trailing_stop', 'trailing_take_profit', 'max_hold', 'pending_exit', 'end'].includes(trade.exit_reason)

  if (!hasEntry && !hasExit) return null

  return (
    <div className="space-y-3">
      {hasEntry && (
        <div>
          <div className="mb-1 text-[10px] text-muted">买入 · {entryDate}</div>
          {trade.entry_signal_id ? (
            <SignalLeg
              title="买入"
              signalLabel={cnSignal(trade.entry_signal_id, signalNames)}
              query={entrySignalQuery}
            />
          ) : (
            <EntryLeg title="买入" query={entryFilterQuery} />
          )}
        </div>
      )}
      {hasExit && (
        <div>
          {trade.exit_reason === 'signal' && trade.exit_signal_id ? (
            <SignalLeg
              title="卖出"
              signalLabel={cnSignal(trade.exit_signal_id, signalNames)}
              query={exitSignalQuery}
            />
          ) : (
            <ExitRuleLeg trade={trade} strategyInfo={strategyInfo} />
          )}
        </div>
      )}
    </div>
  )
}
