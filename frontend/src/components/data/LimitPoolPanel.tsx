import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Loader2, RefreshCw, TrendingUp, TrendingDown, AlertTriangle, Layers } from 'lucide-react'
import { api, type LimitPoolPayload, type LimitUpLadderPayload } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

const STATE_LABEL: Record<string, string> = {
  ok: '正常',
  fallback_prev: '当日未发布 · 已回退上一交易日',
  partial: '部分池失败 · 已得池数据仍可用',
  no_data: '拉取失败',
  source_unavailable: '数据源未配置 (需 fuyao API Key)',
}

const POOL_KIND_LABEL: Record<string, string> = {
  up: '涨停',
  down: '跌停',
  break: '炸板',
}

/**
 * 涨跌停三池卡片设置 —— 按需拉取 fuyao 三池 (历史日按服务端
 * limit_pool/{up,down,break}/date=*.json 独立缓存; 当日不落盘)。
 * 没有盘后定时任务: 池数据随梯队页按需加载, 这里提供手动拉取/补历史入口。
 */
export function LimitPoolPanel() {
  const qc = useQueryClient()
  const [date, setDate] = useState('')
  const [result, setResult] = useState<LimitPoolPayload | null>(null)
  const [ladder, setLadder] = useState<LimitUpLadderPayload | null>(null)

  const refreshCards = () => qc.invalidateQueries({ queryKey: QK.dataStatus })

  const fetchPools = useMutation({
    mutationFn: () => api.limitPools(date || undefined),
    onSuccess: (r) => { setResult(r); setLadder(null); refreshCards() },
  })

  const fetchLadder = useMutation({
    mutationFn: () => api.limitUpLadder(),
    onSuccess: (r) => { setLadder(r); refreshCards() },
  })

  const r = result
  const poolCount = (key: 'up' | 'down' | 'break') => Object.keys(r?.[key] ?? {}).length
  const ladderDays = ladder?.days ? Object.keys(ladder.days).length : 0

  return (
    <div className="space-y-3">
      <p className="text-xs text-secondary leading-relaxed">
        涨停/跌停/炸板三池由 fuyao 数据源提供, 收盘后发布。
        历史日期首次拉取后按池独立缓存到本地 (limit_pool/涨停|跌停|炸板/date=*.json),
        当日数据不落盘以保证现拉最新; 指定非交易日自动回退上一交易日。
      </p>

      <div className="flex items-center gap-2">
        <input
          type="date"
          value={date}
          onChange={(e) => setDate(e.target.value)}
          className="h-8 px-2 rounded-lg border border-border/50 bg-elevated/40 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent/40"
        />
        <button
          onClick={() => fetchPools.mutate()}
          disabled={fetchPools.isPending}
          className="flex-1 inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-btn bg-accent/90 text-white text-xs font-medium hover:bg-accent disabled:opacity-40 transition-colors"
        >
          {fetchPools.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
          {fetchPools.isPending ? '拉取中…' : date ? `拉取 ${date}` : '拉取最新交易日'}
        </button>
      </div>

      {r && (
        <div className="rounded-card border border-border bg-base/30 p-3 space-y-1.5">
          <div className="flex items-center justify-between text-xs">
            <span className="text-secondary">{STATE_LABEL[r.state] ?? r.state}</span>
            <span className="font-mono text-secondary">{r.trade_date ?? '—'}</span>
          </div>
          {(r.state === 'ok' || r.state === 'fallback_prev' || r.state === 'partial') && (
            <div className="flex items-center gap-3 text-[11px] text-muted">
              <span className="inline-flex items-center gap-1 text-red-400">
                <TrendingUp className="h-3 w-3" />涨停 {poolCount('up')}
              </span>
              <span className="inline-flex items-center gap-1 text-green-400">
                <TrendingDown className="h-3 w-3" />跌停 {poolCount('down')}
              </span>
              <span className="inline-flex items-center gap-1 text-amber-400">
                <AlertTriangle className="h-3 w-3" />炸板 {poolCount('break')}
              </span>
            </div>
          )}
          {r.pool_states && r.state === 'partial' && (
            <div className="text-[10px] text-muted space-y-0.5">
              {Object.entries(r.pool_states).map(([kind, meta]) => (
                <div key={kind} className="flex justify-between">
                  <span>{POOL_KIND_LABEL[kind] ?? kind}</span>
                  <span className="font-mono">{meta.state}{meta.trade_date ? ` · ${meta.trade_date}` : ''}</span>
                </div>
              ))}
            </div>
          )}
          {r.message && <div className="text-[11px] text-danger/80">{r.message}</div>}
        </div>
      )}
      {fetchPools.isError && (
        <p className="text-xs text-danger">{String((fetchPools.error as Error)?.message ?? '拉取失败')}</p>
      )}

      <div className="pt-2 border-t border-border/60">
        <button
          onClick={() => fetchLadder.mutate()}
          disabled={fetchLadder.isPending}
          className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-btn border border-border bg-elevated text-xs font-medium text-foreground hover:bg-border/30 disabled:opacity-40 transition-colors"
        >
          {fetchLadder.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <Layers className="h-3 w-3" />}
          {fetchLadder.isPending ? '拉取中…' : '拉取连板天梯矩阵'}
        </button>
        {ladder && (
          <div className="mt-2 rounded-card border border-border bg-base/30 p-3 space-y-1">
            <div className="flex items-center justify-between text-xs">
              <span className="text-secondary">{STATE_LABEL[ladder.state] ?? ladder.state}</span>
              <span className="font-mono text-secondary">{ladder.fetched_date ?? '—'}</span>
            </div>
            {ladder.state === 'ok' && (
              <div className="text-[11px] text-muted">覆盖 {ladderDays} 个交易日</div>
            )}
            {ladder.message && <div className="text-[11px] text-danger/80">{ladder.message}</div>}
          </div>
        )}
        {fetchLadder.isError && (
          <p className="mt-1 text-xs text-danger">{String((fetchLadder.error as Error)?.message ?? '拉取失败')}</p>
        )}
      </div>
    </div>
  )
}
