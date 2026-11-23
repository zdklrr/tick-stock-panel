import { describe, expect, it } from 'vitest'

import { pendingTodayBadge } from './pendingToday'
import type { PaperOrderToday } from '../../lib/api'

function t(over: Partial<PaperOrderToday> = {}): PaperOrderToday {
  return {
    day: '2026-11-18',
    open: 15.91,
    close: 15.03,
    prev_close: 16.45,
    up: 18.10,
    down: 14.80,
    fillable: true,
    blocked: '',
    note: '今日按 15.91 可成交, 盘后结算时入账',
    ...over,
  }
}

describe('pendingTodayBadge', () => {
  it('没有判读数据时不渲染', () => {
    expect(pendingTodayBadge(null, 'sell')).toBeNull()
    expect(pendingTodayBadge(undefined, 'sell')).toBeNull()
  })

  it('今日可成交 → ok 色调 + 说明含今日开盘价', () => {
    const b = pendingTodayBadge(t(), 'sell')!
    expect(b.label).toBe('今日可成交')
    expect(b.tone).toBe('ok')
    expect(b.title).toContain('今日开盘 15.91')
    expect(b.title).toContain('盘后结算时入账')
  })

  it('仍被封住的卖单 → 「今日仍卖不出」并带今日跌停价', () => {
    const b = pendingTodayBadge(
      t({ fillable: false, open: 3.03, close: 3.03, prev_close: 3.37, up: 3.71, down: 3.03, blocked: '今日跌停 3.03', note: '今日仍被封住, 收盘结算时继续排队' }),
      'sell',
    )!
    expect(b.label).toBe('今日仍卖不出')
    expect(b.tone).toBe('blocked')
    expect(b.title).toContain('今日跌停 3.03')
    expect(b.title).toContain('继续排队')
  })

  it('仍被封住的买单 → 「今日仍买不进」', () => {
    const b = pendingTodayBadge(
      t({ side: undefined as never, fillable: false, blocked: '今日涨停 5.71' } as Partial<PaperOrderToday>),
      'buy',
    )!
    expect(b.label).toBe('今日仍买不进')
  })

  it('未被封住但因下单过晚顺延 → 「今日不成交」而不是「仍卖不出」', () => {
    const b = pendingTodayBadge(
      t({ fillable: false, blocked: '', note: '今天下的单已过开盘价打印时刻, 本日不成交, 顺延到下一交易日' }),
      'sell',
    )!
    expect(b.label).toBe('今日不成交')
    expect(b.tone).toBe('blocked')
    expect(b.title).toContain('顺延到下一交易日')
  })

  it('还没有日K → unknown 色调, 不瞎判', () => {
    const b = pendingTodayBadge(
      t({ open: null, close: null, fillable: null, blocked: '', note: '今日暂无日K (未开盘或停牌), 收盘结算后再判' }),
      'sell',
    )!
    expect(b.label).toBe('待开盘判定')
    expect(b.tone).toBe('unknown')
    expect(b.title).toContain('暂无日K')
  })

  it('缺昨收/涨跌停时整段省略, 不渲染 NaN 或 --', () => {
    const b = pendingTodayBadge(
      t({ open: null, prev_close: null, up: null, down: null, fillable: null, note: '' }),
      'buy',
    )!
    expect(b.title).not.toContain('NaN')
    expect(b.title).not.toContain('undefined')
    expect(b.title).not.toContain('--')
    expect(b.title).toContain('2026-11-18')
  })
})
