import { describe, expect, it } from 'vitest'
import { closedHoldText, closedReasonsText, closedTotals } from './closedToday'

/** v0.3.61: 「今日已清仓」卡的展示口径 (用户 m37052 要求像同花顺手机那样看单票总盈亏与今日盈亏) */
describe('closedTotals', () => {
  it('累加两个口径并给出行数', () => {
    const t = closedTotals([
      { symbol: 'A', qty: 100, avg_cost: 10, sell_price: 12, pnl: 200, pnl_pct: 20, day_pnl: 50, day_pnl_pct: 4 },
      { symbol: 'B', qty: 200, avg_cost: 20, sell_price: 19, pnl: -200, pnl_pct: -5, day_pnl: -30, day_pnl_pct: -1 },
    ])
    expect(t.count).toBe(2)
    expect(t.daySum).toBe(20)
    expect(t.pnlSum).toBe(0)
  })

  it('空与缺值都不产出 NaN', () => {
    expect(closedTotals([])).toEqual({ count: 0, daySum: 0, pnlSum: 0 })
    expect(closedTotals(null)).toEqual({ count: 0, daySum: 0, pnlSum: 0 })
    expect(closedTotals(undefined)).toEqual({ count: 0, daySum: 0, pnlSum: 0 })
    const t = closedTotals([
      // 后端某天缺昨收时 day_pnl 可能是 null
      { symbol: 'A', qty: 1, avg_cost: 1, sell_price: 1, pnl: 5, pnl_pct: 0, day_pnl: null as unknown as number, day_pnl_pct: 0 },
    ])
    expect(Number.isFinite(t.daySum)).toBe(true)
    expect(t.daySum).toBe(0)
    expect(t.pnlSum).toBe(5)
  })
})

describe('closedReasonsText', () => {
  it('多条去重后用分号连接', () => {
    expect(closedReasonsText(['冲高回落 3.50%', '触及目标1 30.17 减半', '冲高回落 3.50%']))
      .toBe('冲高回落 3.50%；触及目标1 30.17 减半')
  })

  it('空值一律给破折号', () => {
    expect(closedReasonsText([])).toBe('—')
    expect(closedReasonsText(null)).toBe('—')
    expect(closedReasonsText(undefined)).toBe('—')
    expect(closedReasonsText(['  ', ''])).toBe('—')
  })
})

describe('closedHoldText', () => {
  it('0 天写成「当天」', () => {
    expect(closedHoldText(0)).toBe('当天')
  })

  it('正常天数取整', () => {
    expect(closedHoldText(3)).toBe('3天')
    expect(closedHoldText(2.6)).toBe('3天')
  })

  it('非法值不崩', () => {
    expect(closedHoldText(null)).toBe('--')
    expect(closedHoldText(undefined)).toBe('--')
    expect(closedHoldText(-1)).toBe('--')
    expect(closedHoldText(Number.NaN)).toBe('--')
  })
})
