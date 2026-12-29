import { CheckCircle2, XCircle, Loader2, AlertCircle } from 'lucide-react'
import { formatDuration } from '@/lib/format'

export function SectionTitle({ icon: Icon, children }: { icon: React.ComponentType<{ className?: string }>; children: React.ReactNode }) {
  return (
    <h2 className="flex items-center gap-2 text-xs font-medium uppercase tracking-widest text-secondary">
      <Icon className="h-3.5 w-3.5" />
      {children}
    </h2>
  )
}

/** 任务类型 → 中文名; kind 缺省(历史任务)时按 result 字段推断 */
const JOB_KIND_LABELS: Record<string, string> = {
  pipeline: '盘后管道',
  adj_factor: '除权因子同步',
  minute_sync: '分钟K同步',
  extend_history: '历史扩展',
  etf_extend: 'ETF 历史扩展',
  repair_daily: '日K修补',
  daily_reload: '日K重拉',
  index_daily_sync: '指数日K同步',
  rebuild_enriched: 'enriched 重建',
  etf_sync: 'ETF 同步',
  integrity_scan: '数据自检',
  integrity_repair: '数据修补',
  etf_adj_check: 'ETF 前复权核对',
  instruments_sync: '维表同步',
}

function jobKindLabel(job: { kind?: string | null; result?: Record<string, any> | null }): string {
  if (job.kind && JOB_KIND_LABELS[job.kind]) return JOB_KIND_LABELS[job.kind]
  const r = job.result
  if (r && typeof r === 'object') {
    if (r.etf_sync) return 'ETF 同步'
    if (r.etf_repaired != null) return 'ETF 数据修补'
    if (r.adj_factor_symbols != null || r.adj_factor_rows != null || r.adj_written != null) {
      if (r.daily_days == null) return '除权因子同步'
    }
    if (r.minute_rows != null || r.coverage_by_day != null) return '分钟K同步'
    if (r.instruments_rows != null) return '维表同步'
    if (r.daily_days != null || r.enriched_days != null) return '盘后管道'
  }
  return '数据任务'
}

export function HistoryRow({ job, onClick }: { job: any; onClick: () => void }) {
  const statusIcon = {
    succeeded: { icon: CheckCircle2, color: 'text-bear' },
    failed:    { icon: XCircle, color: 'text-danger' },
    running:   { icon: Loader2, color: 'text-accent', spinning: true },
    pending:   { icon: Loader2, color: 'text-muted', spinning: true },
  }[job.status as 'succeeded'] ?? { icon: AlertCircle, color: 'text-muted' }
  const Icon = statusIcon.icon

  return (
    <button
      onClick={onClick}
      className="w-full px-5 py-3 hover:bg-elevated/50 transition-colors duration-150 ease-smooth text-left flex items-center justify-between gap-4"
    >
      <div className="flex items-center gap-3 min-w-0">
        <Icon className={`h-4 w-4 shrink-0 ${statusIcon.color} ${(statusIcon as any).spinning ? 'animate-spin' : ''}`} />
        <div className="min-w-0">
          <div className="text-xs text-foreground">
            {jobKindLabel(job)}
            <span className="ml-2 font-mono text-[10px] text-muted">{job.id}</span>
          </div>
          <div className="text-[11px] text-muted">
            {job.started_at ? new Date(job.started_at).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—'}
            {' · '}
            {job.duration_s != null ? formatDuration(job.duration_s) : '...'}
          </div>
        </div>
      </div>
      <div className="text-right shrink-0">
        {job.result && (() => {
          const r = job.result as Record<string, any>
          const parts: string[] = []
          if (r.asset_type === 'etf') {
            parts.push(`ETF 日K ${r.daily_days}日`)
            if (r.earliest_after) parts.push(`${r.earliest_after} 起`)
          } else if (r.daily_days != null) parts.push(`日K ${r.daily_days}日`)
          // 独立除权因子同步任务 (无日K字段): 摘要以除权因子开头便于区分
          if (r.adj_factor_symbols != null && r.daily_days == null) parts.push(`除权因子 ${r.adj_factor_symbols}只`)
          if (r.enriched_days != null) parts.push(`enriched ${r.enriched_days}行`)
          if (r.minute_rows != null) parts.push(`分钟K ${r.minute_rows}行`)
          if (r.coverage_status === 'partial') parts.push('覆盖不完整或待核实')
          if (r.asset_type !== 'etf' && r.earliest_after && r.earliest_before) {
            const a = String(r.earliest_after).slice(0, 10)
            const b = String(r.earliest_before).slice(0, 10)
            const days = r.daily_days ?? r.minute_days ?? 0
            parts.push(days <= 1 ? a : `${a}~${b}`)
          }
          return parts.length > 0 ? (
            <div className="text-xs text-secondary font-mono">{parts.join(' · ')}</div>
          ) : null
        })()}
        {job.error && (
          <div className="text-xs text-danger truncate max-w-xs">{job.error}</div>
        )}
      </div>
    </button>
  )
}
