/**
 * 把订单/成交的 `detail` 快照翻成「买入理由 / 卖出条件」的人话 (v0.3.60, 用户 m36301)。
 *
 * 用户原话:
 *   「买入的理由, 卖出的条件, 达到什么条件买入的, 达到什么条件触发卖出的,
 *    这样我好知道具体的细节。」
 *
 * 设计约束:
 * - 后端只落盘原始事实 (zone/coefficient/stop/day_high/pnl_pct/rule_name...),
 *   措辞全部在这里决定 —— 改文案不用碰后端, 也不用改历史数据;
 * - 老数据没有 detail, 或 detail 里缺键 → 对应行直接不展示, 不能渲染出
 *   「undefined」「NaN」那种脏字符串;
 * - 数值一律带单位、百分比固定两位, 方便横向对比。
 */
import type { PaperOrderDetail } from '@/lib/api'

/** kind → 浮层标题 */
export const DETAIL_KIND_LABEL: Record<string, string> = {
  plan_buy: '按计划买入',
  plan_sell: '按计划卖出',
  auto_buy: '自动跟单买入',
  auto_sell: '自动跟单卖出',
  xueqiu_buy: '雪球跟单买入',
  xueqiu_sell: '雪球跟单卖出',
  manual: '手动下单',
}

function money(v: number, digits: number): string {
  return v.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

function num(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null
}

function str(v: unknown): string | null {
  return typeof v === 'string' && v ? v : null
}

/** detail 的浮层标题 (未知 kind 回落「决策依据」) */
export function detailTitle(d: PaperOrderDetail | null | undefined): string {
  return DETAIL_KIND_LABEL[String(d?.kind ?? '')] ?? '决策依据'
}

/** detail → 逐行说明; 空结果表示「没有可展示的依据」 */
export function detailLines(d: PaperOrderDetail | null | undefined): string[] {
  if (!d) return []
  const out: string[] = []
  const kind = str(d.kind)

  // ① 触发条件 / 理由 (最关键的「凭什么」)
  const trigger = str(d.trigger)
  const reason = str(d.reason)
  if (trigger) out.push(`条件: ${trigger}`)
  else if (reason) out.push(`理由: ${reason}`)

  // ② 买入侧: 区间 + 执行方式 + 仓位系数 + 三条线
  const zone = str(d.zone)
  if (zone) out.push(`买入区间: ${zone}`)
  const coef = num(d.coefficient)
  if (coef != null) {
    const why = str(d.coefficient_reason)
    out.push(`仓位系数 ${coef.toFixed(2)}${why ? ` (${why})` : ''}`)
  }
  const sizing = str(d.sizing_note)
  if (sizing) out.push(`股数: ${sizing}`)
  if (kind === 'plan_buy') {
    const parts: string[] = []
    const stop = num(d.stop)
    const t1 = num(d.target1)
    const t2 = num(d.target2)
    if (stop != null) parts.push(`止损 ${money(stop, 3)}`)
    if (t1 != null) parts.push(`目标1 ${money(t1, 3)}`)
    if (t2 != null) parts.push(`目标2 ${money(t2, 3)}`)
    if (parts.length) out.push(parts.join(' · '))
    const regime = str(d.regime)
    if (regime) {
      const rd = str(d.regime_date)
      out.push(`建仓时情绪: ${regime}${rd ? ` (${rd})` : ''}`)
    }
  }

  // ③ 卖出侧: 阈值对照与当时的浮盈浮亏
  if (kind === 'plan_sell') {
    const stop = num(d.stop)
    if (stop != null) out.push(`止损线: ${money(stop, 3)}`)
    const hi = num(d.day_high)
    if (hi != null) out.push(`当日最高: ${money(hi, 3)}`)
    const pnl = num(d.pnl_pct)
    const cost = num(d.cost)
    if (pnl != null) {
      const head = pnl >= 0 ? '浮盈' : '浮亏'
      out.push(`${head} ${Math.abs(pnl).toFixed(2)}%${cost != null ? ` (成本 ${money(cost, 3)})` : ''}`)
    }
    const cap = num(d.cap_pct)
    if (cap != null) out.push(`今日上限: ${cap.toFixed(2)}%`)
  }

  // ④ 自动跟单: 谁触发的
  const ruleName = str(d.rule_name)
  if (ruleName) out.push(`规则: ${ruleName}`)
  const matchKind = str(d.match_kind_label)
  const matchId = str(d.match_id)
  if (matchKind || matchId) {
    out.push(`跟随: ${matchKind ?? '—'}${matchId ? ` (${matchId})` : ''}`)
  }
  const eventLabel = str(d.event_label)
  if (eventLabel) out.push(`触发事件: ${eventLabel}`)

  // ⑤ 雪球跟单: 跟的是哪个组合、哪个用户、哪次调仓 (v0.3.68, 用户 m40611 第三条)
  const cube = str(d.cube)
  const cubeSymbol = str(d.cube_symbol)
  const owner = str(d.user_name)
  if (kind?.startsWith('xueqiu') || cube) {
    if (cube || cubeSymbol) {
      out.push(`雪球组合: ${cube ?? '—'}${cubeSymbol ? ` (${cubeSymbol})` : ''}`)
    }
    if (owner) out.push(`组合作者: ${owner}`)
    const rb = str(d.rb_id)
    if (rb) out.push(`调仓号: ${rb}`)
  }

  return out
}
