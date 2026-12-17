/**
 * 模拟盘「成交时刻」的展示口径 (v0.3.97, 用户 m03448)。
 *
 * 用户原话: 「持仓明细…只有到日期, 这样我不知道是什么时间点买的,
 * 最好时间能精确到几时几分秒」。
 *
 * 后端成交台账 `fills.jsonl` 一直记录精确到微秒的 `ts`
 * (例如 `2026-12-08T09:41:38.384092+08:00`), 现在持仓批次、回合明细、
 * 今日已清仓三处接口都会把它一并返回。这里统一把「日期 + 时刻」拼成
 * 界面文案, 老台账没有 ts 时退回只显示日期 —— 不编造时间。
 */

/** 从 ISO 时间戳取 `HH:MM:SS`; 取不到合法时刻返回空串。 */
export function clockOf(ts: string | null | undefined): string {
  const s = String(ts ?? '')
  if (s.length < 19) return ''
  if (s[10] !== 'T' && s[10] !== ' ') return ''
  const clock = s.slice(11, 19)
  if (!/^\d{2}:\d{2}:\d{2}$/.test(clock)) return ''
  return clock
}

/** 日期 + 时刻: 有 ts 时是 `2026-12-08 09:41:38`, 否则原样回日期。 */
export function stampText(date: string | null | undefined, ts: string | null | undefined): string {
  const day = String(date ?? '').trim()
  const clock = clockOf(ts)
  if (!clock) return day || '--'
  return day ? `${day} ${clock}` : clock
}

/** 只有时刻的部分: 用于「日期已在相邻列」的紧凑表格, 无 ts 时给破折号。
 *  第二个参数是后端算好的 HH:MM:SS (`*_time` 字段), 优先用它, 省一次解析。 */
export function timeText(ts: string | null | undefined, precomputed?: string | null): string {
  const given = String(precomputed ?? '').trim()
  if (/^\d{2}:\d{2}:\d{2}$/.test(given)) return given
  return clockOf(ts) || '--'
}

/**
 * 持仓批次的展示串。
 *
 * 表格列宽紧张, 所以默认只给「最早那批」的 `MM-DD HH:MM:SS`(建仓时刻),
 * 有加仓时补一个 `+N` 角标; 完整批次列表交给 `lotsTitle` 做悬浮提示。
 * 需要逐批展开时可把 `expanded` 置真, 退回 `12-08 09:41:38 ×100 · …`。
 */
export interface LotLike {
  date?: string | null
  ts?: string | null
  time?: string | null
  qty?: number | null
  /** v0.3.98 (用户 m04234): 涨停/跌停排队时「几点挂的单」。普通成交为空。 */
  queued_at?: string | null
  queued_time?: string | null
}

/** 排队批次的挂单时刻 `HH:MM:SS`; 不是排队成交则返回空串。 */
export function queueClockOf(l: LotLike | null | undefined): string {
  return String(l?.queued_time ?? '').trim() || clockOf(l?.queued_at)
}

function lotStamp(l: LotLike): string {
  const day = String(l?.date ?? '').trim()
  const queued = queueClockOf(l)
  // 排队成交: 入账时刻是收盘结算 (15:xx/16:xx), 用户真正想知道的是「几点挂上去排队」。
  if (queued) return `${day.slice(5)} ${queued} 排队`
  const clock = String(l?.time ?? '').trim() || clockOf(l?.ts)
  return clock ? `${day.slice(5)} ${clock}` : day.slice(5)
}

export function lotsText(lots: LotLike[] | null | undefined, opts?: { expanded?: boolean; limit?: number }): string {
  const list = Array.isArray(lots) ? lots : []
  if (!list.length) return '--'
  const sorted = [...list].sort((a, b) => String(a?.date ?? '').localeCompare(String(b?.date ?? '')))
  if (!opts?.expanded) {
    const head = lotStamp(sorted[0])
    return sorted.length > 1 ? `${head} +${sorted.length - 1}` : head
  }
  const limit = opts.limit ?? 3
  const head = sorted.slice(-limit).map(l => {
    const qty = Number(l?.qty)
    const stamp = lotStamp(l)
    return Number.isFinite(qty) ? `${stamp} ×${qty}` : stamp
  })
  return sorted.length > limit ? `… · ${head.join(' · ')}` : head.join(' · ')
}

/** 悬浮提示里的一批一行: `2026-12-08 09:41:38  100 股`。
 *
 * v0.3.98 (用户 m04234): 排队成交的批次写成
 * `2026-12-04 13:42:40 排队 → 16:35:57 成交  17100 股`,
 * 免得用户以为「16:35 才买入」。 */
export function lotsTitle(lots: LotLike[] | null | undefined): string {
  const list = Array.isArray(lots) ? lots : []
  if (!list.length) return ''
  return list
    .map(l => {
      const day = String(l?.date ?? '').trim()
      const queued = queueClockOf(l)
      const clock = String(l?.time ?? '').trim() || clockOf(l?.ts)
      const qty = Number(l?.qty)
      const stamp = queued
        ? (clock ? `${day} ${queued} 排队 → ${clock} 成交` : `${day} ${queued} 排队`)
        : (clock ? `${day} ${clock}` : day)
      return Number.isFinite(qty) ? `${stamp}  ${qty} 股` : stamp
    })
    .join('\n')
}
