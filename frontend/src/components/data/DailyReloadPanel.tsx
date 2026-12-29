import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Loader2 } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { MissingCapChip } from '@/lib/capability-labels'
import { DatePicker } from '@/components/DatePicker'

function pad(n: number) { return String(n).padStart(2, '0') }
function todayStr() {
  const d = new Date()
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}
function daysAgo(n: number): string {
  const d = new Date()
  d.setDate(d.getDate() - n)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

// hasCap: 日K批量能力当前是否可用 (路由矩阵判定, 生效源含插件/自定义源)
// assets: 重拉的资产类型 (缺省 stock); scopeLabel: 面板文案里的资产名
export function DailyReloadPanel({ hasCap, isRunning, onStart, assets, scopeLabel = 'A 股日K' }: {
  hasCap: boolean
  isRunning: boolean
  onStart: () => void
  assets?: string[]
  scopeLabel?: string
}) {
  const qc = useQueryClient()
  const [mode, setMode] = useState<'day' | 'range'>('day')
  const [day, setDay] = useState(todayStr())
  const [startDate, setStartDate] = useState(daysAgo(7))
  const [endDate, setEndDate] = useState(todayStr())

  const reload = useMutation({
    mutationFn: ({ start, end }: { start: string; end: string }) => api.reloadDaily(start, end, assets),
    onSuccess: () => {
      onStart()
      qc.invalidateQueries({ queryKey: QK.pipelineJobs })
    },
  })

  const today = todayStr()
  const rangeValid = startDate <= endDate && endDate <= today
  const canSubmit = hasCap && !isRunning && !reload.isPending
    && (mode === 'day' ? day !== '' && day <= today : rangeValid)
  const span = mode === 'range' && rangeValid
    ? Math.round((Date.parse(endDate) - Date.parse(startDate)) / 86400000) + 1
    : null

  return (
    <div className="space-y-3">
      <div className="rounded-card bg-accent/8 border border-accent/20 p-3 space-y-1.5">
        <div className="text-xs text-foreground">按日或按时间范围重拉{scopeLabel}，覆盖写回上游返回的数据。</div>
        <div className="text-[10px] text-muted leading-relaxed">
          上游未返回的标的保留本地原行；写回前自动备份原分区，完成后重算受影响指标。范围越大耗时越长。
        </div>
      </div>

      {/* 模式切换 */}
      <div className="flex rounded-btn border border-border overflow-hidden text-xs">
        {([['day', '按日重拉'], ['range', '按时间范围重拉']] as const).map(([m, label]) => (
          <button
            key={m}
            onClick={() => { setMode(m); reload.reset() }}
            className={`flex-1 px-2 py-1.5 transition-colors duration-150 ${
              mode === m ? 'bg-accent/15 text-accent font-medium' : 'text-secondary hover:bg-surface'
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {mode === 'day' ? (
        <div className="flex items-center justify-between gap-2">
          <span className="text-xs text-secondary">日期</span>
          <DatePicker
            value={day}
            onChange={setDay}
            max={today}
            align="right"
            buttonClassName="font-mono text-xs"
          />
        </div>
      ) : (
        <>
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs text-secondary">开始日期</span>
            <DatePicker
              value={startDate}
              onChange={setStartDate}
              max={today}
              align="right"
              buttonClassName="font-mono text-xs"
            />
          </div>
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs text-secondary">结束日期</span>
            <DatePicker
              value={endDate}
              onChange={setEndDate}
              max={today}
              align="right"
              buttonClassName="font-mono text-xs"
            />
          </div>
          {span !== null && (
            <div className="text-[10px] text-muted -mt-1">
              将重拉 <span className="font-mono text-secondary">{startDate}</span>
              {' → '}<span className="font-mono text-secondary">{endDate}</span>
              {span > 60 && <span className="ml-1 text-warning/90">（跨度 {span} 天，耗时较长）</span>}
            </div>
          )}
        </>
      )}

      <button
        onClick={() => reload.mutate(
          mode === 'day' ? { start: day, end: day } : { start: startDate, end: endDate },
        )}
        disabled={!canSubmit}
        className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-btn bg-accent/90 text-white text-xs font-medium hover:bg-accent disabled:opacity-40 disabled:pointer-events-none transition-colors duration-150"
      >
        {reload.isPending ? (
          <>
            <Loader2 className="h-3 w-3 animate-spin" />
            请求中…
          </>
        ) : (
          <>开始重拉</>
        )}
      </button>

      {!hasCap && (
        <span className="block text-center">
          <MissingCapChip capKey="kline.daily.batch" />
        </span>
      )}
    </div>
  )
}
