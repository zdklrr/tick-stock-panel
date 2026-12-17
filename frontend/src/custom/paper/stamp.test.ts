import { describe, expect, it } from 'vitest'

import { clockOf, lotsText, lotsTitle, queueClockOf, stampText, timeText } from './stamp'

describe('clockOf', () => {
  it('从微秒级 ISO 时间戳取时分秒', () => {
    expect(clockOf('2026-12-08T09:41:38.384092+08:00')).toBe('09:41:38')
  })

  it('空格分隔的时间戳也能取', () => {
    expect(clockOf('2026-12-08 14:03:07')).toBe('14:03:07')
  })

  it('只有日期 / 空值 / 畸形值一律返回空串, 不编造时间', () => {
    expect(clockOf('2026-12-08')).toBe('')
    expect(clockOf('')).toBe('')
    expect(clockOf(null)).toBe('')
    expect(clockOf(undefined)).toBe('')
    expect(clockOf('2026-12-08T9:41:38')).toBe('')
  })
})

describe('stampText', () => {
  it('日期 + 时刻拼接', () => {
    expect(stampText('2026-12-08', '2026-12-08T09:41:38.1+08:00')).toBe('2026-12-08 09:41:38')
  })

  it('老台账没有 ts 时只显示日期', () => {
    expect(stampText('2026-12-07', '')).toBe('2026-12-07')
    expect(stampText('2026-12-07', null)).toBe('2026-12-07')
  })

  it('日期缺失时退化成时刻或破折号', () => {
    expect(stampText('', '2026-12-08T09:41:38')).toBe('09:41:38')
    expect(stampText('', '')).toBe('--')
  })
})

describe('timeText', () => {
  it('优先用后端算好的 HH:MM:SS', () => {
    expect(timeText('', '09:41:38')).toBe('09:41:38')
  })

  it('没有预计算值时自己解析', () => {
    expect(timeText('2026-12-08T09:41:38.384092+08:00')).toBe('09:41:38')
  })

  it('都没有时给破折号', () => {
    expect(timeText('', '')).toBe('--')
    expect(timeText(undefined, undefined)).toBe('--')
  })
})

describe('lotsText', () => {
  it('默认只给最早那批的建仓时刻, 有加仓时补 +N 角标', () => {
    const text = lotsText([
      { date: '2026-12-07', time: '13:31:05', qty: 1400 },
      { date: '2026-12-04', time: '10:02:11', qty: 10200 },
    ])
    expect(text).toBe('12-04 10:02:11 +1')
  })

  it('只有一批时不带角标', () => {
    expect(lotsText([{ date: '2026-12-08', time: '09:41:38', qty: 100 }])).toBe('12-08 09:41:38')
  })

  it('expanded 时逐批展开 MM-DD 时刻 ×数量', () => {
    const text = lotsText([
      { date: '2026-12-04', time: '10:02:11', qty: 10200 },
      { date: '2026-12-07', time: '13:31:05', qty: 1400 },
    ], { expanded: true })
    expect(text).toBe('12-04 10:02:11 ×10200 · 12-07 13:31:05 ×1400')
  })

  it('老批次没有时间时只显示日期', () => {
    expect(lotsText([{ date: '2026-12-03', qty: 100 }])).toBe('12-03')
  })

  it('expanded 超过 limit 时用省略号提示', () => {
    const lots = Array.from({ length: 5 }, (_, i) => ({
      date: `2026-12-0${i + 1}`, time: '09:30:00', qty: 100,
    }))
    const text = lotsText(lots, { expanded: true, limit: 2 })
    expect(text.startsWith('… · ')).toBe(true)
    expect(text).toContain('12-04 09:30:00 ×100')
    expect(text).toContain('12-05 09:30:00 ×100')
  })

  it('空批次给破折号', () => {
    expect(lotsText([])).toBe('--')
    expect(lotsText(null)).toBe('--')
  })
})

// v0.3.98 (用户 m04234): 「涨停板买不进去, 就时间显示出来, 只不过是排队中」
// 排队成交的入账时刻是收盘结算(15:xx/16:xx), 表格里必须给「几点挂单排队」。
describe('queueClockOf', () => {
  it('优先用后端算好的 queued_time', () => {
    expect(queueClockOf({ date: '2026-12-04', queued_time: '13:42:40' })).toBe('13:42:40')
  })

  it('没有预计算值时从 queued_at 解析', () => {
    expect(queueClockOf({ date: '2026-12-04', queued_at: '2026-12-04T13:42:40.622015+08:00' }))
      .toBe('13:42:40')
  })

  it('普通成交(没有排队字段)返回空串', () => {
    expect(queueClockOf({ date: '2026-12-04', time: '10:02:11' })).toBe('')
    expect(queueClockOf(null)).toBe('')
    expect(queueClockOf(undefined)).toBe('')
  })
})

describe('lotsText 的排队口径', () => {
  it('排队成交的批次显示挂单时刻并标「排队」', () => {
    const text = lotsText([{
      date: '2026-12-04', ts: '2026-12-04T16:35:57+08:00', time: '16:35:57',
      queued_at: '2026-12-04T13:42:40+08:00', queued_time: '13:42:40', qty: 17100,
    }])
    expect(text).toBe('12-04 13:42:40 排队')
  })

  it('普通批次不受影响', () => {
    expect(lotsText([{ date: '2026-12-04', time: '10:02:11', qty: 100 }]))
      .toBe('12-04 10:02:11')
  })
})

describe('lotsTitle 的排队口径', () => {
  it('排队批次写成「挂单 → 成交」', () => {
    const title = lotsTitle([{
      date: '2026-12-04', time: '16:35:57',
      queued_time: '13:42:40', qty: 17100,
    }])
    expect(title).toBe('2026-12-04 13:42:40 排队 → 16:35:57 成交  17100 股')
  })

  it('没有成交时刻时只写挂单', () => {
    expect(lotsTitle([{ date: '2026-12-04', queued_time: '13:42:40', qty: 100 }]))
      .toBe('2026-12-04 13:42:40 排队  100 股')
  })
})

describe('lotsTitle', () => {
  it('悬浮提示每批一行, 带完整日期与时刻', () => {
    const title = lotsTitle([
      { date: '2026-12-04', time: '10:02:11', qty: 10200 },
      { date: '2026-12-07', time: '13:31:05', qty: 1400 },
    ])
    expect(title.split('\n')).toEqual([
      '2026-12-04 10:02:11  10200 股',
      '2026-12-07 13:31:05  1400 股',
    ])
  })

  it('空批次给空串 (前端 title 属性会自动省略)', () => {
    expect(lotsTitle([])).toBe('')
    expect(lotsTitle(undefined)).toBe('')
  })
})
