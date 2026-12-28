import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Check, Loader2, RefreshCw } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { toast } from '@/components/Toast'

/**
 * 市场主线(概念/行业涨停梯队)设置 —— 控制盘后管道是否自动计算 + 过滤口径。
 *
 * 主线是本地聚合计算(窄扫描连板股): 开关独立于市场环境 regime;
 * 过滤配置(min/max 成员数、黑名单、ST 剔除)修改后需手动重算生效。
 */
export function MainlineConfigCard() {
  const qc = useQueryClient()
  const prefs = useQuery({ queryKey: QK.preferences, queryFn: api.preferences })

  const updateEnabled = useMutation({
    mutationFn: (enabled: boolean) => api.updatePipelineMainlineEnabled(enabled),
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.preferences }),
  })

  const recompute = useMutation({
    mutationFn: () => api.regimeMainlineRecompute(),
    onSuccess: (data) => {
      qc.invalidateQueries({ queryKey: ['regime-mainline'] })
      qc.invalidateQueries({ queryKey: QK.dataStatus })
      toast(`主线重算完成,${data.rows} 行`, 'success')
    },
    onError: () => toast('主线重算失败', 'error'),
  })

  const filter = prefs.data?.mainline_filter

  const saveFilter = useMutation({
    mutationFn: (payload: { min_members?: number; max_members?: number; blacklist?: string[]; exclude_st?: boolean }) =>
      api.mainlineFilterUpdate(payload),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: QK.preferences })
      toast('过滤配置已保存,点「重算主线」生效', 'success')
    },
    onError: () => toast('保存失败,请检查输入', 'error'),
  })

  const on = prefs.data?.pipeline_mainline_enabled ?? false

  const commitNum = (field: 'min_members' | 'max_members', raw: string) => {
    const n = Math.floor(Number(raw))
    if (!Number.isFinite(n) || n <= 0) {
      toast('请输入正整数', 'error')
      return
    }
    saveFilter.mutate({ [field]: n })
  }

  const commitBlacklist = (raw: string) => {
    const list = raw.split(/[,，、;；\s]+/).map(s => s.trim()).filter(Boolean)
    saveFilter.mutate({ blacklist: list })
  }

  const toggleSt = () => {
    if (filter) saveFilter.mutate({ exclude_st: !filter.exclude_st })
  }

  return (
    <div className="space-y-3">
      {/* 盘后自动计算开关 */}
      <label className={`flex items-start gap-2.5 rounded-card border px-3 py-2.5 transition-colors cursor-pointer ${
        on ? 'border-accent/40 bg-accent/[0.05]' : 'border-border bg-base/30 hover:border-border/70'
      }`}>
        <button
          type="button"
          onClick={() => updateEnabled.mutate(!on)}
          disabled={updateEnabled.isPending}
          className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border transition-colors ${
            on ? 'bg-accent border-accent' : 'bg-base border-border'
          }`}
          role="checkbox"
          aria-checked={on}
        >
          {on && <Check className="h-3 w-3 text-white" strokeWidth={3} />}
        </button>
        <span className="min-w-0">
          <span className="block text-xs font-medium text-foreground">盘后管道自动计算</span>
          <span className="block text-[10px] text-muted leading-snug mt-0.5">
            每个交易日收盘后增量聚合概念/行业涨停梯队。默认跟随「市场环境」开关,可在此独立控制。
          </span>
        </span>
      </label>

      {/* 过滤口径 */}
      {filter && (
        <div className="rounded-card border border-border bg-base/30 p-3 space-y-2.5">
          <div className="text-xs font-medium text-foreground">过滤口径</div>
          <div className="grid grid-cols-2 gap-2">
            <label className="space-y-1">
              <span className="text-[10px] text-muted">成员数下限(过滤微型标签)</span>
              <input
                type="number"
                min={1}
                max={200}
                defaultValue={filter.min_members}
                key={`min-${filter.min_members}`}
                onBlur={e => commitNum('min_members', e.target.value)}
                onKeyDown={e => { if (e.key === 'Enter') (e.target as HTMLInputElement).blur() }}
                className="w-full px-2 py-1 rounded-btn bg-elevated border border-border text-xs font-mono text-foreground outline-none focus:border-accent"
              />
            </label>
            <label className="space-y-1">
              <span className="text-[10px] text-muted">成员数上限(过滤宽基/风格标签)</span>
              <input
                type="number"
                min={50}
                max={5000}
                defaultValue={filter.max_members}
                key={`max-${filter.max_members}`}
                onBlur={e => commitNum('max_members', e.target.value)}
                onKeyDown={e => { if (e.key === 'Enter') (e.target as HTMLInputElement).blur() }}
                className="w-full px-2 py-1 rounded-btn bg-elevated border border-border text-xs font-mono text-foreground outline-none focus:border-accent"
              />
            </label>
          </div>
          <label className="block space-y-1">
            <span className="text-[10px] text-muted">自定义屏蔽维度(逗号/顿号分隔)</span>
            <input
              type="text"
              defaultValue={filter.blacklist.join('、')}
              key={`bl-${filter.blacklist.join(',')}`}
              onBlur={e => commitBlacklist(e.target.value)}
              onKeyDown={e => { if (e.key === 'Enter') (e.target as HTMLInputElement).blur() }}
              placeholder="如: 融资融券、沪股通"
              className="w-full px-2 py-1 rounded-btn bg-elevated border border-border text-xs text-foreground outline-none focus:border-accent"
            />
          </label>
          <label className="flex items-center gap-2 cursor-pointer" onClick={toggleSt}>
            <button
              type="button"
              onClick={toggleSt}
              className={`flex h-4 w-4 shrink-0 items-center justify-center rounded border transition-colors ${
                filter.exclude_st ? 'bg-accent border-accent' : 'bg-base border-border'
              }`}
              role="checkbox"
              aria-checked={filter.exclude_st}
            >
              {filter.exclude_st && <Check className="h-3 w-3 text-white" strokeWidth={3} />}
            </button>
            <span className="text-[11px] text-secondary">统计剔除 ST 股(同步影响市场环境口径)</span>
          </label>
        </div>
      )}

      {/* 手动重算 */}
      <button
        onClick={() => recompute.mutate()}
        disabled={recompute.isPending}
        className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-btn bg-elevated border border-border text-xs text-secondary hover:text-foreground disabled:opacity-40 transition-colors"
      >
        {recompute.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
        {recompute.isPending ? '重算中…' : '重算主线(概念+行业)'}
      </button>
      <p className="text-[10px] text-muted leading-snug">
        过滤配置修改后需重算才生效; 盘后管道开启后每日自动增量计算, 无需手动。
      </p>
    </div>
  )
}
