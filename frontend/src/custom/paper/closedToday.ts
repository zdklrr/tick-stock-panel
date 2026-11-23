/**
 * 「今日已清仓」展示口径的纯函数 (v0.3.61, 用户 m37052)。
 *
 * 从页面组件里抽出来是为了能单测: 页面 3000+ 行, import 就会拖进整个 app。
 */
export interface ClosedLike {
  symbol: string
  name?: string | null
  qty: number
  avg_cost: number
  sell_price: number
  pnl: number
  pnl_pct: number
  day_pnl: number
  day_pnl_pct: number
  hold_days?: number
  reasons?: string[]
}

/** 今日已清仓的汇总: 只累加有数值的行, 缺字段按 0 处理, 绝不产出 NaN。 */
export function closedTotals(rows: ClosedLike[] | null | undefined): {
  count: number
  daySum: number
  pnlSum: number
} {
  const list = Array.isArray(rows) ? rows : []
  let daySum = 0
  let pnlSum = 0
  for (const r of list) {
    const d = Number(r?.day_pnl)
    const p = Number(r?.pnl)
    if (Number.isFinite(d)) daySum += d
    if (Number.isFinite(p)) pnlSum += p
  }
  return { count: list.length, daySum, pnlSum }
}

/**
 * 卖出条件的展示文案: 多条时用「；」连接, 空时给破折号。
 * 去重是有意的 —— 同一只票可能分多次卖出, 触发原因会重复。
 */
export function closedReasonsText(reasons: string[] | null | undefined): string {
  if (!Array.isArray(reasons)) return '—'
  const uniq: string[] = []
  for (const r of reasons) {
    const s = String(r ?? '').trim()
    if (s && !uniq.includes(s)) uniq.push(s)
  }
  return uniq.length ? uniq.join('；') : '—'
}

/** 持有天数文案: 当天买当天卖是 0 天, 显式写成「当天」更像人话。 */
export function closedHoldText(days: number | null | undefined): string {
  // 注意 Number(null) === 0: 不先挡掉 null/undefined, 缺字段会被当成「当天」
  if (days == null) return '--'
  const n = Number(days)
  if (!Number.isFinite(n) || n < 0) return '--'
  if (n === 0) return '当天'
  return `${Math.round(n)}天`
}
