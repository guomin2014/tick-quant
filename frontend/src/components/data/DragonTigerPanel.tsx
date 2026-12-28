import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Loader2, RefreshCw } from 'lucide-react'
import { api, type DragonTigerPayload } from '@/lib/api'

const STATE_LABEL: Record<DragonTigerPayload['state'], string> = {
  ok: '正常',
  fallback_prev: '当日未发布 · 已回退上一期',
  source_unavailable: '数据源未配置',
  no_data: '拉取失败',
}

/**
 * 龙虎榜卡片设置 —— 按需拉取 fuyao 三榜 (历史日按服务端 date=*.json 缓存)。
 * 没有盘后定时任务: 龙虎榜收盘后才发布, 这里提供手动刷新入口。
 */
export function DragonTigerPanel() {
  const [result, setResult] = useState<DragonTigerPayload | null>(null)

  const fetchLatest = useMutation({
    mutationFn: () => api.dragonTiger(),
    onSuccess: setResult,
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
        历史日期首次拉取后按日缓存到本地, 当日数据不落盘以保证现拉最新。
      </p>
      <button
        onClick={() => fetchLatest.mutate()}
        disabled={fetchLatest.isPending}
        className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-btn bg-accent/90 text-white text-xs font-medium hover:bg-accent disabled:opacity-40 transition-colors"
      >
        {fetchLatest.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
        {fetchLatest.isPending ? '拉取中…' : '拉取最新一期'}
      </button>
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
