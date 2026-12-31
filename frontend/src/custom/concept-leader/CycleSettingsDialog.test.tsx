// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import type { ConceptCycleStageSetting, ConceptLeaderTab } from '@/lib/api'
import { CycleSettingsDialog, validateStageDraft } from './CycleSettingsDialog'

const tab: ConceptLeaderTab = {
  key: 'concept:测试',
  label: '测试概念',
  kind: 'concept',
  symbols: ['000001.SZ'],
  appear_days: 3,
} as ConceptLeaderTab

const autoStages: ConceptCycleStageSetting[] = [
  { name: '启动', start: '2026-12-01', end: '2026-12-02', leader: '000001.SZ' },
  { name: '主升', start: '2026-12-03', end: '2026-12-05', leader: '000002.SZ' },
]

let root: Root | null = null
const host = document.createElement('div')
document.body.appendChild(host)

afterEach(() => {
  if (root) { act(() => root!.unmount()); root = null }
  host.innerHTML = ''
})

function renderDialog(props: Partial<Parameters<typeof CycleSettingsDialog>[0]> = {}) {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  const onSave = props.onSave ?? vi.fn()
  const onClose = props.onClose ?? vi.fn()
  root = createRoot(host)
  act(() => {
    root!.render(
      <CycleSettingsDialog
        tab={tab}
        mode="off"
        manualStages={[]}
        autoStages={autoStages}
        leaderOptions={[{ symbol: '000001.SZ', label: '龙头A (000001)' }]}
        onSave={onSave}
        onClose={onClose}
        {...props}
      />,
    )
  })
  return { onSave, onClose }
}

const button = (text: string) =>
  [...host.querySelectorAll<HTMLButtonElement>('button')].find(b => b.textContent?.includes(text))!

it('默认不设置, 可直接保存关闭; 切换默认值/自定义时行为正确', () => {
  const { onSave } = renderDialog()
  expect(host.querySelector<HTMLInputElement>('input[value="off"]')!.checked).toBe(true)
  expect(host.textContent).toContain('不设置')
  // 不设置模式没有阶段表格
  expect(host.querySelector('input[aria-label="阶段1名称"]')).toBeNull()

  act(() => button('保存').click())
  expect(onSave).toHaveBeenCalledWith('off', [])

  const defaultRadio = host.querySelector<HTMLInputElement>('input[value="default"]')!
  act(() => defaultRadio.click())
  expect(host.textContent).toContain('系统自动根据算法生成各阶段')
  act(() => button('保存并重建').click())
  expect(onSave).toHaveBeenLastCalledWith('default', [])

  const customRadio = host.querySelector<HTMLInputElement>('input[value="custom"]')!
  act(() => customRadio.click())
  expect((host.querySelector<HTMLInputElement>('input[aria-label="阶段1名称"]')!).value).toBe('启动')
  expect((host.querySelector<HTMLInputElement>('input[aria-label="阶段2名称"]')!).value).toBe('主升')
})

it('自定义模式校验必填时间、起止顺序与区间重叠', () => {
  expect(validateStageDraft([]).error).toContain('至少需要添加一个阶段')
  expect(validateStageDraft([{ name: '', start: '', end: '', leader: '' }]).error).toContain('至少需要添加一个阶段')
  expect(validateStageDraft([{ name: 'A', start: '2026-12-01', end: '', leader: '' }]).error).toContain('必须填写开始时间与结束时间')
  expect(validateStageDraft([{ name: 'A', start: '2026-12-03', end: '2026-12-01', leader: '' }]).error).toContain('开始时间晚于结束时间')
  expect(validateStageDraft([
    { name: 'A', start: '2026-12-01', end: '2026-12-03', leader: '' },
    { name: 'B', start: '2026-12-03', end: '2026-12-05', leader: '' },
  ]).error).toContain('日期区间重叠')
  expect(validateStageDraft([
    { name: 'B', start: '2026-12-04', end: '2026-12-05', leader: '' },
    { name: 'A', start: '2026-12-01', end: '2026-12-03', leader: '' },
  ]).stages.map(s => s.name)).toEqual(['A', 'B'])
})

it('自定义模式保存规范化后的阶段并展示校验错误', () => {
  const onSave = vi.fn()
  renderDialog({ onSave })
  const customRadio = host.querySelector<HTMLInputElement>('input[value="custom"]')!
  act(() => customRadio.click())

  // 清空第一行结束时间 → 校验报错
  const endInput = host.querySelector<HTMLInputElement>('input[aria-label="阶段1结束时间"]')!
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  act(() => {
    setter.call(endInput, '')
    endInput.dispatchEvent(new Event('input', { bubbles: true }))
  })
  act(() => button('保存并重建').click())
  expect(host.querySelector('[role="alert"]')?.textContent).toContain('必须填写开始时间与结束时间')
  expect(onSave).not.toHaveBeenCalled()

  act(() => { setter.call(endInput, '2026-12-02'); endInput.dispatchEvent(new Event('input', { bubbles: true })) })
  act(() => button('保存并重建').click())
  expect(onSave).toHaveBeenCalledWith('custom', autoStages)
})
