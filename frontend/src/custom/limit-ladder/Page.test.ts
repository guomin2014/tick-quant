// @vitest-environment jsdom
import { expect, it } from 'vitest'
import { buildExtColumnsParam, matchFilter } from './Page'

it('requests a shared concept/industry field once while preserving both display configurations', () => {
  const fields = {
    concept: { field: 'ext_gn_ths.所属概念' },
    industry: { field: 'ext_gn_ths.所属概念' },
  }
  const before = JSON.stringify(fields)
  expect(buildExtColumnsParam(fields)).toBe('ext_gn_ths.所属概念')
  expect(JSON.stringify(fields)).toBe(before)
})

it('preserves distinct fields in concept/industry order', () => {
  expect(buildExtColumnsParam({
    concept: { field: 'ext_gn_ths.所属概念' },
    industry: { field: 'ext_hy_ths.所属行业' },
  })).toBe('ext_gn_ths.所属概念,ext_hy_ths.所属行业')
})

it('keeps an optional single field and omits the parameter when no field is selected', () => {
  expect(buildExtColumnsParam({ industry: { field: 'ext_hy_ths.所属行业' } }))
    .toBe('ext_hy_ths.所属行业')
  expect(buildExtColumnsParam({ concept: { field: '' } })).toBeUndefined()
})

it('ST 名称的股票不进入任何板块 tab，仅由 st tab 命中', () => {
  const boards = ['main', 'chinext', 'star', 'bj'] as const
  const stStocks = [
    { symbol: '600000.SH', name: 'ST测试' },
    { symbol: '300001.SZ', name: '*ST创业' },
    { symbol: '688001.SH', name: 'SST科创' },
    { symbol: '430001.BJ', name: 'ST北交' },
  ]
  for (const stock of stStocks) {
    for (const key of boards) {
      expect(matchFilter(stock, key), `${stock.symbol} 不应命中 ${key}`).toBe(false)
    }
    expect(matchFilter(stock, 'st')).toBe(true)
  }
  // 非 ST 股票不受影响
  expect(matchFilter({ symbol: '300002.SZ', name: '正常创业' }, 'chinext')).toBe(true)
  expect(matchFilter({ symbol: '600001.SH', name: '正常主板' }, 'main')).toBe(true)
  expect(matchFilter({ symbol: '600001.SH', name: '正常主板' }, 'st')).toBe(false)
})
