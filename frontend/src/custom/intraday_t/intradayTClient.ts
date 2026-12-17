/**
 * 做T增强扩展客户端 — 与 `backend/app/custom/intraday_t` 的端点一一对应。
 *
 * 隔离约定 (用户 m49925): 本扩展只操作自己 `config.accounts` 里绑定的模拟账户,
 * 不改任何既有策略、不改任何既有账户。所以这里的每个接口都只写扩展自己的目录。
 *
 * 错误口径与 liveClient / xueqiuClient 一致: 后端 409 的 detail 是可读中文, 直接透出。
 */
import { ApiError } from '@/lib/api'

/** 22 个可调参数 — 与后端 store.DEFAULT_PARAMS 一一对应, 后续 AI 调参就改这里。 */
export interface IntradayTParams {
  /** 昨涨跌幅 <= 此值才进池 */
  prev_drop_pct: number
  /** 10:00 前累计成交额下限 (元) */
  amount_10min_min: number
  exclude_st: boolean
  exclude_bj: boolean
  max_price: number
  min_price: number
  /** 当日最多操作几只 */
  pool_size: number
  /** 振幅下限 (%) — 低于此值不做 (v0.3.89) */
  amp_min_pct: number
  /** 振幅回看天数 (v0.3.89) */
  amp_lookback_days: number
  /** 现价 >= VWAP*(1+x%) → 高抛 */
  sell_above_vwap_pct: number
  /** 现价 <= VWAP*(1-x%) → 低吸 */
  buy_below_vwap_pct: number
  /** T 仓占该票市值比例 */
  t_ratio_pct: number
  /** 强制回补时刻 (铁律) */
  force_buyback_hm: string
  /** 此前不动作 */
  first_action_hm: string
  hold_days_max: number
  stop_loss_pct: number
  take_profit_pct: number
  rotate_on_weak: boolean
  max_total_exposure_pct: number
  single_position_pct: number
  cash_reserve_pct: number
  min_order_value: number
}

export interface IntradayTConfig {
  enabled: boolean
  dry_run: boolean
  interval_seconds: number
  accounts: string[]
  params: IntradayTParams
  created_at: string | null
}

export interface IntradayTPoolItem {
  symbol: string
  name: string
  prev_close: number
  prev_chg: number
  amount_10m: number
  /** 20 日平均振幅 (%) — v0.3.89 优中选优的主排序键 */
  amp?: number | null
}

export interface IntradayTRound {
  symbol: string
  sell_px: number
  buy_px: number
  qty?: number
  pnl_pct: number
  pnl_amount?: number
  ts?: string
}

export interface IntradayTAction {
  symbol: string
  name?: string | null
  side: 'buy' | 'sell'
  qty: number
  price: number
  kind: string
  reason: string
  account: string
  at: string
  dry_run: boolean
  order_id?: string
  error?: string
}

export interface IntradayTState {
  day: string | null
  pool: IntradayTPoolItem[]
  rounds: IntradayTRound[]
  rotations: Array<{ out: string; in_?: string; reason: string; ts: string }>
  joins: Record<string, { date: string; sell_px: number; qty: number; buy_px?: number }>
  last_tick_at: string | null
  last_status: string | null
  last_message: string | null
  last_actions?: IntradayTAction[]
  halt_reason?: string | null
}

export interface IntradayTAccountRow {
  id: string
  name?: string | null
  missing?: boolean
  status?: string
  initial_cash?: number
  cash?: number | null
  total?: number | null
  total_pnl?: number | null
  day_pnl?: number | null
  positions?: number
}

export interface IntradayTGate {
  active: boolean
  reason: string
  sleep_seconds: number
}

export interface IntradayTStatus {
  config: IntradayTConfig
  state: IntradayTState
  accounts: IntradayTAccountRow[]
  gate: IntradayTGate
  now: string
}

const BASE = '/api/custom/intraday-t'

async function request<T>(endpoint: string, method = 'GET', body?: unknown, timeoutMs = 40_000): Promise<T> {
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), timeoutMs)
  try {
    const response = await fetch(`${BASE}/${endpoint}`, {
      method,
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    })
    const payload = await response.json().catch(() => null)
    if (!response.ok) {
      const detail = (payload as { detail?: unknown } | null)?.detail
      const message =
        typeof detail === 'string'
          ? detail
          : Array.isArray(detail)
            ? detail.map((v: { msg?: string }) => v?.msg ?? String(v)).join('；')
            : `做T扩展请求失败 (${response.status})`
      throw new ApiError(response.status === 401 ? `未登录 (401)：${message}` : message, response.status)
    }
    return payload as T
  } catch (error) {
    if (controller.signal.aborted) throw new Error('做T接口超时, 请稍后重试')
    throw error
  } finally {
    window.clearTimeout(timer)
  }
}

export const intradayTApi = {
  status: () => request<IntradayTStatus>('status'),
  config: (patch: Partial<Pick<IntradayTConfig, 'enabled' | 'dry_run' | 'interval_seconds' | 'accounts'>>) =>
    request<IntradayTStatus>('config', 'PUT', patch),
  params: (patch: Partial<IntradayTParams>) => request<IntradayTStatus>('config', 'PUT', { params: patch }),
  /** 手动跑一轮；force=true 时忽略交易时段闸门（收盘后验证用） */
  run: (force = true) => request<IntradayTState>(`run?force=${force ? 'true' : 'false'}`, 'POST', undefined, 90_000),
  reset: (what: 'state' | 'config' = 'state') => request<unknown>('reset', 'POST', { what }),
  rounds: (limit = 50) =>
    request<{ day: string | null; rounds: IntradayTRound[]; count: number; pnl_amount: number }>(
      `rounds?limit=${limit}`,
    ),
  createAccount: (body: { name?: string; initial_cash?: number; bind?: boolean }) =>
    request<{ account: { id: string; name: string }; status: IntradayTStatus }>('accounts', 'POST', body),
  unbindAccount: (id: string) => request<IntradayTStatus>(`accounts/${encodeURIComponent(id)}`, 'DELETE'),
}

export const intradayTKeys = {
  status: ['custom', 'intraday-t', 'status'] as const,
}
