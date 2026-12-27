/**
 * 板块 / ST 过滤 (连板梯队与概念龙头共用)。
 * 仅依赖 symbol + name, 不猜测行情数据。
 */
export type BoardFilterKey = 'main' | 'chinext' | 'star' | 'bj' | 'st'

export const BOARD_FILTER_TABS: { key: BoardFilterKey; label: string }[] = [
  { key: 'main', label: 'A主板' },
  { key: 'chinext', label: '创业板' },
  { key: 'star', label: '科创板' },
  { key: 'bj', label: '北交所' },
  { key: 'st', label: 'ST' },
]

/** 默认选中四个板块, 不选中 ST (即默认过滤 ST) */
export const DEFAULT_BOARD_FILTER_KEYS: BoardFilterKey[] = ['main', 'chinext', 'star', 'bj']

/** 板块/ST 过滤: 四个板块分类均排除 ST, ST 单独匹配 */
export function matchBoardFilter(
  symbol: string,
  name: string | null | undefined,
  key: BoardFilterKey,
): boolean {
  const s = symbol
  const n = (name ?? '').toUpperCase()
  switch (key) {
    case 'main':
      return !/^(300|301|688)/.test(s) && !/\.BJ$/.test(s) && !n.includes('ST')
    case 'chinext':
      return /^(300|301)/.test(s) && !n.includes('ST')
    case 'star':
      return /^688/.test(s) && !n.includes('ST')
    case 'bj':
      return /\.BJ$/.test(s) && !n.includes('ST')
    case 'st':
      return n.includes('ST')
  }
}

/** 多选语义: 命中任意已选分组即保留; 空集合视为不过滤 */
export function matchesBoardFilters(
  symbol: string,
  name: string | null | undefined,
  keys: Iterable<BoardFilterKey>,
): boolean {
  let any = false
  for (const key of keys) {
    any = true
    if (matchBoardFilter(symbol, name, key)) return true
  }
  return !any
}
