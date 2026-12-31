import type { ChartRange } from './chart-types'
import type { StockConceptCycleStage, StockConceptCyclesResult } from './api'

/** 与概念龙头列表的阶段色板保持一致；蒙板使用低透明度背景色。 */
const STAGE_MASK_RGB = [
  '56, 189, 248',
  '251, 191, 36',
  '52, 211, 153',
  '167, 139, 250',
  '251, 113, 133',
  '34, 211, 238',
  '251, 146, 60',
  '163, 230, 53',
  '244, 114, 182',
  '129, 140, 248',
] as const

const STAGE_MASK_ALPHA = 0.16

export function cycleChineseNumber(n: number): string {
  const digits = ['零', '一', '二', '三', '四', '五', '六', '七', '八', '九']
  const v = Math.floor(Number(n))
  if (!Number.isFinite(v) || v <= 0) return String(n)
  if (v < 10) return digits[v]
  if (v < 20) return `十${v % 10 ? digits[v % 10] : ''}`
  if (v < 100) return `${digits[Math.floor(v / 10)]}十${v % 10 ? digits[v % 10] : ''}`
  return String(v)
}

export function stockCycleStageLabel(stage: Pick<StockConceptCycleStage, 'stage' | 'name'>): string {
  // 蒙板标签只显示阶段序号 (一、二、三…)，不放「阶段」前缀或自定义阶段名。
  return cycleChineseNumber(stage.stage)
}

export function stockCycleMaskColor(index: number): string {
  const len = STAGE_MASK_RGB.length
  const rgb = STAGE_MASK_RGB[((index % len) + len) % len]
  return `rgba(${rgb}, ${STAGE_MASK_ALPHA})`
}

/** 将后端返回的个股涨停概念周期转换为日K全高背景蒙板。 */
export function buildStockCycleRanges(result: StockConceptCyclesResult | null | undefined): ChartRange[] {
  if (!result || !Array.isArray(result.items)) return []
  const validItems = result.items.filter(item => item && typeof item.concept === 'string' && Array.isArray(item.stages))
  const multiConcept = validItems.length > 1
  const ranges: ChartRange[] = []
  let colorIndex = 0
  for (const item of validItems) {
    for (const stage of item.stages) {
      if (!stage || typeof stage.start !== 'string' || typeof stage.end !== 'string') continue
      const start = stage.start.slice(0, 10)
      const end = stage.end.slice(0, 10)
      if (!start || !end || start > end) continue
      const stageLabel = stockCycleStageLabel(stage)
      ranges.push({
        start,
        end,
        label: multiConcept ? `${item.concept}·${stageLabel}` : stageLabel,
        color: stockCycleMaskColor(colorIndex),
      })
      colorIndex += 1
    }
  }
  return ranges
}
