// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import type { ConceptCycleStageSetting, ConceptLeaderTab } from '@/lib/api'
import { CycleSettingsDialog, validateCycleConfig, validateStageDraft } from './CycleSettingsDialog'
import { DEFAULT_CYCLE_CONFIG } from './cycleView'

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
  expect(onSave).toHaveBeenCalledWith('off', [], DEFAULT_CYCLE_CONFIG)

  const defaultRadio = host.querySelector<HTMLInputElement>('input[value="default"]')!
  act(() => defaultRadio.click())
  expect(host.textContent).toContain('系统自动根据算法生成各阶段')
  act(() => button('保存并重建').click())
  expect(onSave).toHaveBeenLastCalledWith('default', [], DEFAULT_CYCLE_CONFIG)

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
  expect(onSave).toHaveBeenCalledWith('custom', autoStages, DEFAULT_CYCLE_CONFIG)
})

it('算法配置: 展示默认阈值并保存修改后的配置, 校验阈值关系', () => {
  const onSave = vi.fn()
  renderDialog({ onSave })
  const label = (name: string) =>
    host.querySelector<HTMLInputElement>(`input[aria-label="${name}"]`)!
  expect(label('高潮涨停家数').value).toBe('7')
  expect(label('极致涨停家数').value).toBe('15')
  expect(label('冰点跌停家数').value).toBe('5')
  expect(label('候选首板/2板日高潮涨停家数').value).toBe('7')
  expect(label('候选确认连板数').value).toBe('4')
  expect(host.textContent).toContain('配置一 · 情绪')
  expect(host.textContent).toContain('配置二 · 候选首板/2板日高潮判定')
  expect(host.textContent).toContain('配置三 · 候选确认')

  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  const setInput = (name: string, value: string) => {
    const el = label(name)
    act(() => {
      setter.call(el, value)
      el.dispatchEvent(new Event('input', { bubbles: true }))
    })
  }
  // 切到默认值模式以便保存后按新配置重建
  act(() => host.querySelector<HTMLInputElement>('input[value="default"]')!.click())
  // 极致阈值 <= 高潮阈值 → 保存报错
  setInput('极致涨停家数', '7')
  act(() => button('保存并重建').click())
  expect(host.querySelector('[role="alert"]')?.textContent).toContain('极致涨停家数必须大于高潮涨停家数')
  expect(onSave).not.toHaveBeenCalled()

  setInput('高潮涨停家数', '8')
  setInput('极致涨停家数', '20')
  setInput('冰点跌停家数', '6')
  setInput('候选首板/2板日高潮涨停家数', '9')
  setInput('候选确认连板数', '5')
  act(() => button('保存并重建').click())
  expect(onSave).toHaveBeenLastCalledWith('default', [], {
    climaxUps: 8,
    extremeUps: 20,
    icePointDowns: 6,
    oscClimaxUps: 9,
    relayMinBoards: 5,
  })
})

it('validateCycleConfig 拒绝越界与非整数配置', () => {
  expect(validateCycleConfig(DEFAULT_CYCLE_CONFIG)).toBe('')
  expect(validateCycleConfig({ ...DEFAULT_CYCLE_CONFIG, climaxUps: 0 })).toContain('高潮涨停家数')
  expect(validateCycleConfig({ ...DEFAULT_CYCLE_CONFIG, extremeUps: 7 })).toContain('必须大于高潮')
  expect(validateCycleConfig({ ...DEFAULT_CYCLE_CONFIG, icePointDowns: 31 })).toContain('冰点跌停家数')
  expect(validateCycleConfig({ ...DEFAULT_CYCLE_CONFIG, oscClimaxUps: -1 })).toContain('候选首板/2板日高潮涨停家数')
  expect(validateCycleConfig({ ...DEFAULT_CYCLE_CONFIG, relayMinBoards: 11 })).toContain('候选确认连板数')
  // 配置二允许 0 (不要求高潮日)
  expect(validateCycleConfig({ ...DEFAULT_CYCLE_CONFIG, oscClimaxUps: 0 })).toBe('')
})
