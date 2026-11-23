/**
 * v0.3.63: 涨跌停排队单「今天到底能不能成交」的展示文案（纯函数，便于单测）。
 *
 * 背景: 排队单的 `reason` 是**被拒那天**留下的旧文案（例如「触及跌停 16.45 卖不出」），
 * 之后每天重试都在后端内部重算却不刷新它。界面整日显示旧跌停价，用户看到的
 * 就是「昨天跌停卖不出去，今天还挂着昨天的价格」。后端现在会随订单返回 `today`
 * 判读（今日开盘/涨跌停/可否成交），这里把它翻译成一句人话 + 一个色标。
 */
import type { PaperOrderToday } from '../../lib/api'

export type PendingTodayTone = 'ok' | 'blocked' | 'unknown'

export interface PendingTodayBadge {
  /** 徽标短文案 */
  label: string
  tone: PendingTodayTone
  /** 悬浮说明: 今日价格与结论 */
  title: string
}

function num(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(Number(v))) return '--'
  return Number(v).toFixed(2)
}

/**
 * 生成 pending 单的「今日判定」徽标；没有判读数据时返回 null（不渲染）。
 * @param today 后端 `PaperOrder.today`
 * @param side  买卖方向，用来区分「买不进 / 卖不出」的措辞
 */
export function pendingTodayBadge(
  today: PaperOrderToday | null | undefined,
  side: 'buy' | 'sell' | string,
): PendingTodayBadge | null {
  if (!today) return null
  const isSell = side === 'sell'
  const day = today.day || ''
  // 只拼真实存在的价: 缺的字段整段省略, 界面上不出现「-- / NaN」这种噪声。
  const prices = [
    today.open != null ? `今日开盘 ${num(today.open)}` : '',
    today.prev_close != null ? `昨收 ${num(today.prev_close)}` : '',
    today.up != null && today.down != null
      ? `涨跌停 ${num(today.down)} ~ ${num(today.up)}`
      : '',
  ].filter(Boolean).join(' · ')

  if (today.fillable === true) {
    return {
      label: '今日可成交',
      tone: 'ok',
      title: `${day} ${prices}\n${today.note || '今日可成交，盘后结算时入账'}`,
    }
  }

  if (today.fillable === false) {
    // 被封住 → 说「仍卖不出 / 仍买不进」；不是被封住而是顺延 → 说「今日不成交」
    const blocked = (today.blocked || '').trim()
    const label = blocked
      ? (isSell ? '今日仍卖不出' : '今日仍买不进')
      : '今日不成交'
    return {
      label,
      tone: 'blocked',
      title: `${day} ${prices}${blocked ? `\n${blocked}` : ''}\n${today.note || ''}`,
    }
  }

  return {
    label: '待开盘判定',
    tone: 'unknown',
    title: `${day} ${today.note || '今日还没有日K数据，开盘后自动判定'}`,
  }
}
