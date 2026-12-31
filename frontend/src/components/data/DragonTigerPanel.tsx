import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Loader2, RefreshCw } from 'lucide-react'
import { api, type DragonTigerPayload } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

const STATE_LABEL: Record<DragonTigerPayload['state'], string> = {
  ok: '正常',
  fallback_prev: '当日未发布 · 已回退上一期',
  source_unavailable: '数据源未配置',
  no_data: '拉取失败',
}

/**
 * 龙虎榜卡片设置 —— 按需拉取 fuyao 三榜 (按服务端 date=*.json 缓存)。
 * 没有盘后定时任务: 龙虎榜收盘后才发布, 这里提供手动刷新入口:
 * 可指定日期拉取, 不填日期则拉最新交易日; 拉取后直接覆盖对应日期本地缓存。
 */
export function DragonTigerPanel() {
  const qc = useQueryClient()
  const [date, setDate] = useState('')
  const [result, setResult] = useState<DragonTigerPayload | null>(null)

  const fetchLatest = useMutation({
    mutationFn: () => api.dragonTiger(date || undefined, true),
    onSuccess: (r) => {
      setResult(r)
      qc.invalidateQueries({ queryKey: QK.dataStatus })
      qc.invalidateQueries({ queryKey: ['dragon-tiger'] })
    },
  })

  const r = result
  const counts = r
    ? [
        r.all?.count != null ? `全榜 ${r.all.count}` : null,
        r.org?.count != null ? `机构 ${r.org.count}` : null,
        r.hot_money?.count != null ? `游资 ${r.hot_money.count}` : null,
      ].filter(Boolean).join(' · ')
    : ''

  return (
    <div className="space-y-3">
      <p className="text-xs text-secondary leading-relaxed">
        龙虎榜三榜(全榜/机构/游资)由 fuyao 数据源提供, 收盘后发布。
        可指定日期拉取, 不填则拉最新交易日; 拉取后直接覆盖对应日期本地缓存,
        非交易日自动回退上一交易日。
      </p>
      <div className="flex items-center gap-2">
        <input
          type="date"
          value={date}
          onChange={(e) => setDate(e.target.value)}
          aria-label="拉取日期"
          className="h-8 px-2 rounded-lg border border-border/50 bg-elevated/40 text-xs text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent/40"
        />
        <button
          onClick={() => fetchLatest.mutate()}
          disabled={fetchLatest.isPending}
          className="flex-1 inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-btn bg-accent/90 text-white text-xs font-medium hover:bg-accent disabled:opacity-40 transition-colors"
        >
          {fetchLatest.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
          {fetchLatest.isPending ? '拉取中…' : date ? `拉取 ${date}` : '拉取最新一期'}
        </button>
      </div>
      {r && (
        <div className="rounded-card border border-border bg-base/30 p-3 space-y-1.5">
          <div className="flex items-center justify-between text-xs">
            <span className="text-secondary">{STATE_LABEL[r.state]}</span>
            <span className="font-mono text-secondary">{r.trade_date ?? '—'}</span>
          </div>
          {counts && <div className="text-[11px] text-muted">{counts}</div>}
          {r.message && <div className="text-[11px] text-danger/80">{r.message}</div>}
        </div>
      )}
      {fetchLatest.isError && (
        <p className="text-xs text-danger">{String((fetchLatest.error as Error)?.message ?? '拉取失败')}</p>
      )}
    </div>
  )
}
