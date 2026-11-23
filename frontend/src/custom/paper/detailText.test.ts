/**
 * v0.3.60: 「买入理由 / 卖出条件」文案生成 (用户 m36301)。
 *
 * 这里只测纯函数 —— 用户最终看到的就是这几行字, 所以逐条锁住:
 * 计划买入要说清「区间/执行方式/仓位系数/三条线」, 计划卖出要说清
 * 「触发原因/阈值/当时浮盈浮亏」, 自动跟单要说清「哪条规则哪个事件」。
 * 同时保证脏数据 (null/undefined/缺键) 不会渲染出 NaN。
 */
import { describe, expect, it } from 'vitest'

import { detailLines, detailTitle } from './detailText'

describe('detailTitle', () => {
  it('已知 kind 给中文标题', () => {
    expect(detailTitle({ kind: 'plan_buy' })).toBe('按计划买入')
    expect(detailTitle({ kind: 'plan_sell' })).toBe('按计划卖出')
    expect(detailTitle({ kind: 'auto_buy' })).toBe('自动跟单买入')
    expect(detailTitle({ kind: 'xueqiu_buy' })).toBe('雪球跟单买入')
    expect(detailTitle({ kind: 'xueqiu_sell' })).toBe('雪球跟单卖出')
    expect(detailTitle({ kind: 'manual' })).toBe('手动下单')
  })

  it('未知 kind / 空值回落「决策依据」', () => {
    expect(detailTitle({ kind: 'whatever' })).toBe('决策依据')
    expect(detailTitle(null)).toBe('决策依据')
    expect(detailTitle(undefined)).toBe('决策依据')
  })
})

describe('detailLines — 空与脏数据', () => {
  it('没有 detail 时不产出任何行', () => {
    expect(detailLines(null)).toEqual([])
    expect(detailLines(undefined)).toEqual([])
    expect(detailLines({})).toEqual([])
  })

  it('缺键或类型不对时跳过该行, 不渲染 NaN', () => {
    const lines = detailLines({
      kind: 'plan_buy',
      coefficient: 'oops' as unknown as number,
      stop: null,
      zone: '',
    })
    expect(lines.join('\n')).not.toMatch(/NaN|undefined|null/)
  })
})

describe('detailLines — 计划买入', () => {
  it('给出区间 / 执行方式条件 / 仓位系数 / 三条线 / 情绪', () => {
    const lines = detailLines({
      kind: 'plan_buy',
      trigger: '价格进入买入区间才成交',
      zone: '98.00~102.00',
      coefficient: 0.75,
      coefficient_reason: '无择时×0.75',
      sizing_note: '按 20% 仓位取整到 100 股',
      stop: 96,
      target1: 105,
      target2: 112.5,
      regime: 'range',
      regime_date: '2026-11-02',
    })
    const text = lines.join('\n')
    expect(text).toContain('条件: 价格进入买入区间才成交')
    expect(text).toContain('买入区间: 98.00~102.00')
    expect(text).toContain('仓位系数 0.75 (无择时×0.75)')
    expect(text).toContain('股数: 按 20% 仓位取整到 100 股')
    expect(text).toContain('止损 96.000')
    expect(text).toContain('目标1 105.000')
    expect(text).toContain('目标2 112.500')
    expect(text).toContain('建仓时情绪: range (2026-11-02)')
  })

  it('没有 trigger 时用 reason 兜底', () => {
    const lines = detailLines({ kind: 'plan_buy', reason: '信号触发' })
    expect(lines).toContain('理由: 信号触发')
  })
})

describe('detailLines — 计划卖出', () => {
  it('止损卖出要说清条件、止损线、当时浮亏', () => {
    const lines = detailLines({
      kind: 'plan_sell',
      trigger: '触及止损 96.00',
      stop: 96,
      cost: 100,
      pnl_pct: -4,
    })
    const text = lines.join('\n')
    expect(text).toContain('条件: 触及止损 96.00')
    expect(text).toContain('止损线: 96.000')
    expect(text).toContain('浮亏 4.00% (成本 100.000)')
    // 浮亏不带负号 (文字已经说明了方向)
    expect(text).not.toContain('-4.00%')
  })

  it('冲高回落要带上当日最高价与浮盈', () => {
    const lines = detailLines({
      kind: 'plan_sell',
      trigger: '冲高回落 2.31% — 当日最高 106.00, 现价 103.55',
      day_high: 106,
      cost: 100,
      pnl_pct: 3.55,
    })
    const text = lines.join('\n')
    expect(text).toContain('当日最高: 106.000')
    expect(text).toContain('浮盈 3.55%')
  })

  it('超额减仓要带今日上限', () => {
    const lines = detailLines({
      kind: 'plan_sell',
      trigger: '仓位超今日上限 10.5% 减仓到 10.5%',
      cap_pct: 10.5,
    })
    expect(lines.join('\n')).toContain('今日上限: 10.50%')
  })
})

describe('detailLines — 自动跟单', () => {
  it('要说清规则名、跟随对象、触发事件', () => {
    const lines = detailLines({
      kind: 'auto_buy',
      reason: '跟策略-突破 触发策略买入信号',
      rule_name: '跟策略-突破',
      match_kind_label: '跟策略',
      match_id: 'strat_9',
      event_label: '策略买入信号',
    })
    const text = lines.join('\n')
    expect(text).toContain('理由: 跟策略-突破 触发策略买入信号')
    expect(text).toContain('规则: 跟策略-突破')
    expect(text).toContain('跟随: 跟策略 (strat_9)')
    expect(text).toContain('触发事件: 策略买入信号')
  })
})

describe('detailLines — 雪球跟单 (v0.3.68)', () => {
  it('要说清跟的是哪个组合、谁、哪次调仓', () => {
    const lines = detailLines({
      kind: 'xueqiu_buy',
      reason: '跟随雪球组合 龙归一 调仓 (调仓号 243107227)',
      cube: '龙归一',
      cube_symbol: 'ZH3636516',
      user_name: '木反玄',
      rb_id: '243107227',
      symbol_name: '九阳股份',
      weight: 55.51,
    })
    const text = lines.join('\n')
    expect(text).toContain('理由: 跟随雪球组合 龙归一 调仓 (调仓号 243107227)')
    expect(text).toContain('雪球组合: 龙归一 (ZH3636516)')
    expect(text).toContain('组合作者: 木反玄')
    expect(text).toContain('调仓号: 243107227')
  })

  it('缺组合代码/作者时也不渲染脏字', () => {
    const lines = detailLines({ kind: 'xueqiu_sell', cube: '无问西东' })
    const text = lines.join('\n')
    expect(text).toContain('雪球组合: 无问西东')
    expect(text).not.toContain('undefined')
    expect(text).not.toContain('null')
  })
})