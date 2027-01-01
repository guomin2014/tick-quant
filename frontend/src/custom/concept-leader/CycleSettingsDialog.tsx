import { useCallback, useState } from 'react'
import { AlertCircle, Eye, Plus, Settings2, Trash2, X } from 'lucide-react'
import type { ConceptCycleConfig, ConceptCycleStageSetting, ConceptLeaderTab } from '@/lib/api'
import { Modal } from '@/components/Modal'
import { cn } from '@/lib/cn'
import { normalizeCycleConfig } from './cycleView'

export type CycleMode = 'off' | 'default' | 'custom'

interface Props {
  tab: ConceptLeaderTab
  /** 当前模式: 不设置(默认) / 默认值(算法生成) / 自定义 */
  mode: CycleMode
  /** 当前已保存的自定义阶段 */
  manualStages: ConceptCycleStageSetting[]
  /** 切到自定义时用于预填的阶段 (通常为当前自动划分结果) */
  autoStages: ConceptCycleStageSetting[]
  leaderOptions: { symbol: string; label: string }[]
  /** 当前已保存的算法配置 (情绪阈值/候选判定/确认板数) */
  cycleConfig?: ConceptCycleConfig
  onSave: (mode: CycleMode, stages: ConceptCycleStageSetting[], config: ConceptCycleConfig) => void | Promise<void>
  onClose: () => void
  onViewDetail?: () => void
}

const INPUT_CLS =
  'w-full rounded border border-border bg-elevated/60 px-1.5 py-1 text-[11px] text-foreground outline-none focus:border-accent/60 disabled:opacity-50'

/** 校验并规范化自定义阶段草稿: 必填起止时间、起止顺序、区间不重叠 */
export function validateStageDraft(raw: ConceptCycleStageSetting[]): {
  stages: ConceptCycleStageSetting[]
  error: string
} {
  const defs = raw
    .map(r => ({
      name: r.name.trim(),
      start: r.start.trim(),
      end: r.end.trim(),
      leader: r.leader.trim(),
    }))
    .filter(r => r.name || r.start || r.end || r.leader)
  if (!defs.length) {
    return { stages: [], error: '自定义模式至少需要添加一个阶段' }
  }
  for (const r of defs) {
    if (!r.start || !r.end) {
      return { stages: [], error: '阶段设置: 每行必须填写开始时间与结束时间' }
    }
    if (r.start > r.end) {
      return { stages: [], error: `阶段设置: ${r.name || r.start} 开始时间晚于结束时间` }
    }
  }
  // 阶段区间为闭区间, 按开始时间排序后相邻区间不得重叠
  const ordered = [...defs].sort((a, b) => a.start.localeCompare(b.start))
  for (let i = 1; i < ordered.length; i++) {
    if (ordered[i].start <= ordered[i - 1].end) {
      return {
        stages: [],
        error: `阶段设置: ${ordered[i - 1].name || ordered[i - 1].start} 与 ${ordered[i].name || ordered[i].start} 日期区间重叠`,
      }
    }
  }
  return { stages: ordered, error: '' }
}

/** 校验算法配置: 整数范围与 极致阈值 > 高潮阈值 */
export function validateCycleConfig(cfg: ConceptCycleConfig): string {
  if (!Number.isInteger(cfg.climaxUps) || cfg.climaxUps < 1 || cfg.climaxUps > 500) {
    return '配置一: 高潮涨停家数必须为 1~500 的整数'
  }
  if (!Number.isInteger(cfg.extremeUps) || cfg.extremeUps < 2 || cfg.extremeUps > 500) {
    return '配置一: 极致涨停家数必须为 2~500 的整数'
  }
  if (cfg.extremeUps <= cfg.climaxUps) {
    return '配置一: 极致涨停家数必须大于高潮涨停家数'
  }
  if (!Number.isInteger(cfg.icePointDowns) || cfg.icePointDowns < 1 || cfg.icePointDowns > 30) {
    return '配置一: 冰点跌停家数必须为 1~30 的整数'
  }
  if (!Number.isInteger(cfg.oscClimaxUps) || cfg.oscClimaxUps < 0 || cfg.oscClimaxUps > 500) {
    return '配置二: 候选首板/2板日高潮涨停家数必须为 0~500 的整数'
  }
  if (!Number.isInteger(cfg.relayMinBoards) || cfg.relayMinBoards < 1 || cfg.relayMinBoards > 10) {
    return '配置三: 候选确认连板数必须为 1~10 的整数'
  }
  return ''
}

/**
 * 情绪周期设置弹窗: 不设置 (默认, 列表不展示周期信息) / 默认值 (算法自动生成各阶段) / 自定义。
 * 保存后由页面持久化并按新口径重建周期结果。
 */
export function CycleSettingsDialog({
  tab,
  mode: initialMode,
  manualStages,
  autoStages,
  leaderOptions,
  cycleConfig,
  onSave,
  onClose,
  onViewDetail,
}: Props) {
  const [mode, setMode] = useState<CycleMode>(initialMode)
  const [rows, setRows] = useState<ConceptCycleStageSetting[]>(() =>
    manualStages.length
      ? manualStages.map(r => ({ ...r }))
      : [],
  )
  const [cfg, setCfg] = useState<ConceptCycleConfig>(() => normalizeCycleConfig(cycleConfig))
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  const switchMode = useCallback((next: CycleMode) => {
    setError('')
    setMode(next)
    if (next === 'custom') {
      setRows(prev => {
        if (prev.length) return prev
        if (autoStages.length) return autoStages.map(r => ({ ...r }))
        return [{ name: '', start: '', end: '', leader: '' }]
      })
    }
  }, [autoStages])

  const addRow = useCallback(() => {
    setRows(prev => [...prev, { name: '', start: '', end: '', leader: '' }])
  }, [])

  const removeRow = useCallback((idx: number) => {
    setRows(prev => prev.filter((_, i) => i !== idx))
  }, [])

  const updateRow = useCallback((idx: number, patch: Partial<ConceptCycleStageSetting>) => {
    setRows(prev => prev.map((r, i) => (i === idx ? { ...r, ...patch } : r)))
  }, [])

  const updateCfg = useCallback((patch: Partial<ConceptCycleConfig>) => {
    setCfg(prev => ({ ...prev, ...patch }))
  }, [])

  const handleSave = useCallback(async () => {
    if (saving) return
    const cfgErr = validateCycleConfig(cfg)
    if (cfgErr) {
      setError(cfgErr)
      return
    }
    let stages: ConceptCycleStageSetting[] = []
    if (mode === 'custom') {
      const validated = validateStageDraft(rows)
      if (validated.error) {
        setError(validated.error)
        return
      }
      stages = validated.stages
    }
    setError('')
    setSaving(true)
    try {
      const result = onSave(mode, mode === 'custom' ? stages : [], cfg)
      if (result && typeof (result as PromiseLike<void>).then === 'function') {
        await result
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setSaving(false)
    }
  }, [cfg, mode, onSave, rows, saving])

  return (
    <Modal
      onClose={onClose}
      labelledBy="concept-leader-cycle-settings-title"
      overlayClassName="fixed inset-0 z-[60] flex items-center justify-center bg-black/50 backdrop-blur-sm"
      panelClassName="w-[92vw] max-w-[900px] max-h-[85vh] bg-surface border border-border rounded-card shadow-xl flex flex-col"
    >
      <div className="flex items-center gap-2 border-b border-border px-4 py-2.5 shrink-0">
        <Settings2 className="h-4 w-4 text-accent shrink-0" />
        <span id="concept-leader-cycle-settings-title" className="text-sm font-medium text-foreground">
          情绪周期设置
        </span>
        <span className="text-[10px] text-muted truncate">{tab.label}</span>
        <button
          aria-label="关闭"
          onClick={onClose}
          className="ml-auto p-1 rounded hover:bg-elevated transition-colors cursor-pointer"
        >
          <X className="h-4 w-4 text-muted" />
        </button>
      </div>

      <div className="flex-1 min-h-0 overflow-auto px-4 py-3">
        <div className="grid gap-2 sm:grid-cols-3">
          <label
            className={cn(
              'flex cursor-pointer items-start gap-2 rounded-lg border p-3 transition-colors',
              mode === 'off'
                ? 'border-accent/60 bg-accent/10'
                : 'border-border bg-elevated/30 hover:border-accent/30',
            )}
          >
            <input
              type="radio"
              name="concept-cycle-stage-mode"
              value="off"
              checked={mode === 'off'}
              onChange={() => switchMode('off')}
              className="mt-0.5 accent-accent"
            />
            <span>
              <span className="block text-[12px] font-medium text-foreground">不设置</span>
              <span className="mt-0.5 block text-[11px] leading-4 text-muted">
                默认不启用，列表不展示阶段着色、情绪与龙头标识
              </span>
            </span>
          </label>
          <label
            className={cn(
              'flex cursor-pointer items-start gap-2 rounded-lg border p-3 transition-colors',
              mode === 'default'
                ? 'border-accent/60 bg-accent/10'
                : 'border-border bg-elevated/30 hover:border-accent/30',
            )}
          >
            <input
              type="radio"
              name="concept-cycle-stage-mode"
              value="default"
              checked={mode === 'default'}
              onChange={() => switchMode('default')}
              className="mt-0.5 accent-accent"
            />
            <span>
              <span className="block text-[12px] font-medium text-foreground">默认值</span>
              <span className="mt-0.5 block text-[11px] leading-4 text-muted">
                系统自动根据算法生成各阶段
              </span>
            </span>
          </label>
          <label
            className={cn(
              'flex cursor-pointer items-start gap-2 rounded-lg border p-3 transition-colors',
              mode === 'custom'
                ? 'border-accent/60 bg-accent/10'
                : 'border-border bg-elevated/30 hover:border-accent/30',
            )}
          >
            <input
              type="radio"
              name="concept-cycle-stage-mode"
              value="custom"
              checked={mode === 'custom'}
              onChange={() => switchMode('custom')}
              className="mt-0.5 accent-accent"
            />
            <span>
              <span className="block text-[12px] font-medium text-foreground">自定义</span>
              <span className="mt-0.5 block text-[11px] leading-4 text-muted">
                手动设置阶段名称、开始时间、结束时间与锚定龙头
              </span>
            </span>
          </label>
        </div>

        <div className="mt-3 grid gap-2 rounded-lg border border-border/70 bg-elevated/20 p-3 text-[11px]">
          <div className="text-[12px] font-medium text-foreground">算法配置</div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-muted">
            <span className="font-medium text-foreground/90">配置一 · 情绪</span>
            <label className="flex items-center gap-1">
              高潮：涨停家数 ≥
              <input
                aria-label="高潮涨停家数"
                type="number"
                min={1}
                max={500}
                value={cfg.climaxUps}
                onChange={e => updateCfg({ climaxUps: Number(e.target.value) })}
                className={cn(INPUT_CLS, '!w-16 px-1 text-center')}
              />
            </label>
            <label className="flex items-center gap-1">
              极致：涨停家数 ≥
              <input
                aria-label="极致涨停家数"
                type="number"
                min={2}
                max={500}
                value={cfg.extremeUps}
                onChange={e => updateCfg({ extremeUps: Number(e.target.value) })}
                className={cn(INPUT_CLS, '!w-16 px-1 text-center')}
              />
            </label>
            <label className="flex items-center gap-1">
              冰点：跌停家数 ≥
              <input
                aria-label="冰点跌停家数"
                type="number"
                min={1}
                max={30}
                value={cfg.icePointDowns}
                onChange={e => updateCfg({ icePointDowns: Number(e.target.value) })}
                className={cn(INPUT_CLS, '!w-16 px-1 text-center')}
              />
            </label>
          </div>
          <p className="text-[10px] leading-4 text-muted/80">
            跌停家数超过冰点阈值时：龙头当日仍涨停，且昨日涨停个股今日有一半继续涨停 → 分化；否则 → 分歧。跌停家数等于阈值 → 冰点。
          </p>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-muted">
            <span className="font-medium text-foreground/90">配置二 · 候选首板/2板日高潮判定</span>
            <label className="flex items-center gap-1">
              涨停家数 ≥
              <input
                aria-label="候选首板/2板日高潮涨停家数"
                type="number"
                min={0}
                max={500}
                value={cfg.oscClimaxUps}
                onChange={e => updateCfg({ oscClimaxUps: Number(e.target.value) })}
                className={cn(INPUT_CLS, '!w-16 px-1 text-center')}
              />
              <span className="text-[10px] text-muted/70">（0 表示不要求高潮日）</span>
            </label>
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-muted">
            <span className="font-medium text-foreground/90">配置三 · 候选确认</span>
            <label className="flex items-center gap-1">
              候选连板达到
              <input
                aria-label="候选确认连板数"
                type="number"
                min={1}
                max={10}
                value={cfg.relayMinBoards}
                onChange={e => updateCfg({ relayMinBoards: Number(e.target.value) })}
                className={cn(INPUT_CLS, '!w-16 px-1 text-center')}
              />
              板，则确认晋级为龙头
            </label>
          </div>
        </div>

        {mode === 'off' ? (
          <p className="mt-3 rounded-md border border-border/60 bg-elevated/30 px-3 py-2 text-[11px] leading-5 text-muted">
            保存后将关闭当前分组的情绪周期展示，清除已保存的自定义阶段，也不再自动计算周期。
          </p>
        ) : mode === 'default' ? (
          <p className="mt-3 rounded-md border border-border/60 bg-elevated/30 px-3 py-2 text-[11px] leading-5 text-muted">
            保存后将清除当前分组已保存的自定义阶段，按系统算法重新生成各阶段。
          </p>
        ) : (
          <>
            <div className="mt-3 overflow-x-auto">
              <table className="w-full border-collapse text-[11px]">
                <thead>
                  <tr className="border-b border-border/60 text-left text-muted">
                    <th className="px-1.5 py-1.5 font-medium w-36">阶段</th>
                    <th className="px-1.5 py-1.5 font-medium w-40">开始时间</th>
                    <th className="px-1.5 py-1.5 font-medium w-40">结束时间</th>
                    <th className="px-1.5 py-1.5 font-medium">锚定龙头</th>
                    <th className="w-8" />
                  </tr>
                </thead>
                <tbody>
                  {rows.map((r, i) => (
                    <tr key={i} className="border-b border-border/30 last:border-0">
                      <td className="px-1 py-1">
                        <input
                          aria-label={`阶段${i + 1}名称`}
                          value={r.name}
                          placeholder={`阶段${i + 1}`}
                          onChange={e => updateRow(i, { name: e.target.value })}
                          className={INPUT_CLS}
                        />
                      </td>
                      <td className="px-1 py-1">
                        <input
                          aria-label={`阶段${i + 1}开始时间`}
                          type="date"
                          value={r.start}
                          onChange={e => updateRow(i, { start: e.target.value })}
                          className={INPUT_CLS}
                        />
                      </td>
                      <td className="px-1 py-1">
                        <input
                          aria-label={`阶段${i + 1}结束时间`}
                          type="date"
                          value={r.end}
                          onChange={e => updateRow(i, { end: e.target.value })}
                          className={INPUT_CLS}
                        />
                      </td>
                      <td className="px-1 py-1">
                        <input
                          aria-label={`阶段${i + 1}锚定龙头`}
                          value={r.leader}
                          list="cycle-stage-leader-options"
                          placeholder="代码 / 名称 / 留空按当日最高板自动选"
                          onChange={e => updateRow(i, { leader: e.target.value })}
                          className={INPUT_CLS}
                        />
                      </td>
                      <td className="px-1 py-1">
                        <button
                          aria-label={`删除阶段${i + 1}`}
                          onClick={() => removeRow(i)}
                          title="删除该阶段"
                          className="p-1 rounded text-muted hover:text-danger transition-colors cursor-pointer"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </td>
                    </tr>
                  ))}
                  {rows.length === 0 && (
                    <tr>
                      <td colSpan={5} className="px-2 py-6 text-center text-[11px] text-muted">
                        暂无阶段记录, 点击下方「添加阶段」开始划分
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
              <datalist id="cycle-stage-leader-options">
                {leaderOptions.map(o => (
                  <option key={o.symbol} value={o.symbol}>{o.label}</option>
                ))}
              </datalist>
            </div>
            <button
              onClick={addRow}
              className="mt-2 inline-flex items-center gap-1 px-2.5 py-1.5 rounded-btn text-[11px] text-foreground bg-elevated border border-border hover:bg-elevated/80 transition-colors cursor-pointer"
            >
              <Plus className="h-3 w-3" />添加阶段
            </button>
            <p className="mt-2 text-[10px] text-muted/80">
              锚定龙头支持完整代码 / 代码前缀 / 名称; 留空则按开始日题材内最高板自动选定。区间按交易日闭区间生效, 不可重叠。
            </p>
          </>
        )}

        {error && (
          <div role="alert" className="mt-2 flex items-start gap-1.5 rounded border border-danger/30 bg-danger/10 px-2 py-1.5 text-[11px] text-danger">
            <AlertCircle className="mt-px h-3.5 w-3.5 shrink-0" />
            <span>{error}</span>
          </div>
        )}
      </div>

      <div className="flex items-center gap-2 border-t border-border px-4 py-2.5 shrink-0">
        {onViewDetail && (
          <button
            onClick={onViewDetail}
            className="inline-flex items-center gap-1 px-2 py-1.5 rounded-btn text-[11px] text-muted hover:text-foreground transition-colors cursor-pointer"
          >
            <Eye className="h-3.5 w-3.5" />查看周期明细
          </button>
        )}
        <div className="ml-auto flex items-center gap-2">
          <button
            onClick={onClose}
            disabled={saving}
            className="px-3 py-1.5 rounded-btn text-[11px] text-muted hover:text-foreground transition-colors cursor-pointer disabled:opacity-50"
          >
            取消
          </button>
          <button
            onClick={() => { void handleSave() }}
            disabled={saving}
            className="inline-flex items-center gap-1 px-3 py-1.5 rounded-btn text-[11px] font-medium text-white bg-accent hover:bg-accent/90 transition-colors cursor-pointer disabled:opacity-50"
          >
            {saving ? '保存中…' : mode === 'off' ? '保存' : '保存并重建'}
          </button>
        </div>
      </div>
    </Modal>
  )
}
