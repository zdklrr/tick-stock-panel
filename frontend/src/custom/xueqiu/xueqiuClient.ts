/**
 * 雪球跟单扩展客户端 — 与 `backend/app/custom/xueqiu_follow` 的端点一一对应。
 *
 * 与模拟盘的关系: 只写模拟盘, 不碰实盘。实盘要跟单请自己开 live_trader 的镜像。
 *
 * 错误口径与 liveClient 一致: 后端 409 的 detail 是可读中文, 直接透出。
 */
import { ApiError } from '@/lib/api'

export interface XueqiuConfig {
  /** 总开关: 关掉后后台完全不轮询 */
  enabled: boolean
  /** 演练: 只算不下单 (全局兜底, 单目标也可以单独演练) */
  dry_run: boolean
  /** 轮询间隔秒数, 后端夹在 [60, 86400] */
  interval_seconds: number
  /** 可选: 用户贴的雪球登录 cookie (匿名也能用, 贴了更稳) */
  cookie: string
  max_targets: number
}

export interface XueqiuHolding {
  symbol: string
  name: string | null
  weight: number
  /** 行业板块 (雪球 segment_name), 仅展示 — v0.3.79 用户 m44475 */
  industry?: string | null
}

export interface XueqiuTrade {
  symbol: string
  name: string | null
  prev_weight: number
  target_weight: number
  price: number | null
  proactive: boolean
  action: 'buy' | 'sell' | 'hold'
}

export interface XueqiuCubeDetail {
  symbol: string | null
  name: string | null
  owner_id: number | null
  net_value: number | null
  total_gain: number | null
  last_rb_id: number | null
  last_success_rb_id: number | null
  last_success_at: string | null
  holdings: XueqiuHolding[]
}

export interface XueqiuRebalance {
  rb_id: number | null
  status: string | null
  created_at: string | null
  error_status: string | null
  trades: XueqiuTrade[]
}

export interface XueqiuCubeBrief {
  symbol: string
  name: string | null
  owner_id?: number | null
  description?: string | null
  last_rb_id?: number | null
}

export interface XueqiuProbeResult {
  cubes: XueqiuCubeBrief[]
  user?: { id: number; name: string; followers: number | null }
  found?: { symbol: string; name: string | null; owner_id: number | null }
  detail: XueqiuCubeDetail | null
  rebalance: XueqiuRebalance | null
  rebalance_error?: string
}

/** 一次执行产生的订单摘要 (演练时 order_id 为 null) */
export interface XueqiuOrderResult {
  symbol: string
  /** 股票名称 (来自雪球 stock_name; 拿不到就是 null, 界面只显示代码) — v0.3.68 */
  name?: string | null
  side: 'buy' | 'sell'
  qty: number
  price: number | null
  /** 成交金额 = qty × price (v0.3.68, 用户 m40611 第二条) */
  amount?: number | null
  weight: number | null
  target_value: number | null
  current_value: number | null
  /** 下单前手里有多少股 (v0.3.78, 用户 m43967: 好分清清仓/减仓/加仓) */
  qty_held?: number | null
  /** 这笔成交后还剩多少股 (卖出为 0 即清仓) — v0.3.78 */
  qty_after?: number | null
  ok: boolean
  dry_run?: boolean
  order_id?: string | null
  /**
   * 订单**当前**状态 (v0.3.80, 用户 m44929 第二条): pending 待成交 / filled 已成交 /
   * cancelled 已撤单 / expired 已过期。由后端读取时按订单号回台账刷新, 不是下单
   * 那一刻的快照。
   */
  status?: string | null
  /** 状态补充说明 (驳回/过期原因) — v0.3.80 */
  status_reason?: string | null
  /** 成交时间与成交价 (已成交时才有) — v0.3.80 */
  filled_at?: string | null
  fill_price?: number | null
  /** 已成交卖单的已实现盈亏 (FIFO, 含买卖费用; 买入单没有) — v0.3.107 */
  realized_pnl?: number | null
  /** 已实现盈亏率 (百分比, 如 5.23 表示 +5.23%) — v0.3.107 */
  pnl_pct?: number | null
  /** 已实现部分对应的买入成本 (含费) — v0.3.107 */
  pnl_cost?: number | null
  /**
   * 组合这次对这只票的动作: prev_weight → target_weight (v0.3.80, 用户 m44929 第三条)。
   * 界面显示「组合 50.34%→0%」, 一眼看出组合是在卖还是在买。
   */
  combo_from?: number | null
  combo_to?: number | null
  /** 这一批单的下单时间 (v0.3.80, 用户 m44929 第三条) */
  placed_at?: string | null
  error?: string | null
}

/** 组合当天完整持仓快照 (v0.3.79, 用户 m44475 第二条)。 */
export interface XueqiuTarget {
  id: string
  enabled: boolean
  dry_run: boolean
  user_name: string
  cube_symbol: string
  cube_name: string
  account: string
  order_type: 'market' | 'next_open'
  min_order_value: number
  cash_reserve_pct: number
  last_rb_id: number | null
  last_check_at: string | null
  last_status: 'ok' | 'error' | 'skipped' | null
  last_message: string | null
  last_orders: XueqiuOrderResult[]
  /** 实际是否只演练 = 目标自己的 dry_run OR 全局 dry_run (v0.3.72, 用户 m42054) */
  effective_dry_run?: boolean
  /** 被谁挡住真实下单的可读原因; 真实下单时为 null */
  dry_reason?: string | null
  /** 组合当天完整持仓快照 (v0.3.79, 用户 m44475 第二条) */
  last_holdings?: XueqiuHolding[]
  /** 快照来源: show / current:last_rb / current:last_success_rb / none */
  last_holdings_source?: string | null
  /** 快照时间 (ISO) */
  last_holdings_at?: string | null
}

export interface XueqiuAppliedEntry {
  rb_ids: (string | number)[]
  at: number
  last_rb_id: string
  last_summary?: Record<string, unknown>
}

/** 后台轮询的时段闸门 (v0.3.67): 只在 A 股连续竞价时段真正请求雪球。 */
export interface XueqiuGate {
  /** true = 现在会轮询; false = 已暂停 */
  active: boolean
  /** 暂停原因 (周末休市 / 非交易时段 / 今天休市 (交易日历判定)) */
  reason: string
  /** 非交易时段下一次性睡多久再复检 (秒) */
  sleep_seconds: number
}

/** 后台实际跑成什么节奏 (v0.3.83, 用户 m46478 / m46516)。
 *
 * 间隔可以设到 10 秒之后, 「设了多少」和「实际跑了多少」会分叉:
 * 连续出错会自适应翻倍退避, 单轮耗时过大也会把真实周期拖长。界面把四项一起显示,
 * 用户才不会以为关掉退避不了问题。
 */
export interface XueqiuCadence {
  /** 配置里的间隔 (已夹紧到 [10, 86400]) */
  configured_seconds: number
  /** 退避之后本轮真正用的间隔 */
  effective_seconds: number
  /** 允许的最小间隔 (秒) */
  min_seconds: number
  /** 上一轮 tick 实际耗时 (秒), 还没跑过为 null */
  last_tick_elapsed: number | null
  /** 距下一轮还有几秒 */
  next_in_seconds: number | null
  /** 连续出错的轮数 (0 = 正常) */
  fail_streak: number
}

export interface XueqiuStatus {
  config: XueqiuConfig
  targets: XueqiuTarget[]
  applied: Record<string, XueqiuAppliedEntry>
  last_tick_at: number | null
  last_error: string | null
  gate?: XueqiuGate | null
  /** 实际轮询节奏 — v0.3.83 */
  cadence?: XueqiuCadence | null
  /** 浏览器登录窗口的实时状态 — v0.3.72 (用户 m41668 第二条) */
  login?: XueqiuLoginState | null
}

/** 浏览器登录窗口状态机 (v0.3.72, 用户 m41668 第二条)。
 *
 * 用户在弹窗里点「打开登录窗口」→ 后端起一个独立 profile 的 Edge/Chrome,
 * 用户在窗口里自己输密码或扫码, 后端抓到 cookie 后自动保存并回填。
 * NAS (无桌面) 上 start 会直接返回 failed + 可读原因, 此时仍可手动贴 cookie。
 */
export interface XueqiuLoginState {
  state: 'idle' | 'starting' | 'waiting' | 'success' | 'failed' | 'cancelled'
  /** 给用户看的一句话 (失败原因 / 进度) */
  message: string
  /** 登录成功后抓到的 cookie (已保存, 仅用于回显长度) */
  cookie: string
  cookie_len: number
  started_at: string | null
  updated_at: string | null
  browser: string | null
  account_hint: string | null
  /** v0.3.74 (用户 m42323): 进度步骤 0未开始 / 1已开窗口 / 2等待登录 / 3已取回 cookie / 4校验通过 */
  step?: number
  /** 进度步骤的可读文案 */
  step_text?: string
  /** 实际写进配置的 cookie 字段名 (例: xq_a_token / xqat / u …) */
  cookie_keys?: string[]
  /** 形如「xq_a_token, xqat, u … 共 12 个字段」 */
  cookie_brief?: string
  /** 是否已用「需要登录」的接口复核通过 */
  verified?: boolean
  verified_at?: string | null
  /** 配置里当前是否已有登录 cookie (关掉弹窗再打开也能看到) */
  saved?: boolean
  /** 已存 cookie 的字节数 */
  saved_len?: number
  /** 已存 cookie 里命中的关键字段 */
  saved_keys?: string[]
}

const BASE = '/api/custom/xueqiu-follow'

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
            : `雪球跟单请求失败 (${response.status})`
      throw new ApiError(response.status === 401 ? `未登录 (401)：${message}` : message, response.status)
    }
    return payload as T
  } catch (error) {
    if (controller.signal.aborted) throw new Error('雪球接口较慢或网络不通, 请求超时, 请稍后重试')
    throw error
  } finally {
    window.clearTimeout(timer)
  }
}

export const xueqiuApi = {
  status: () => request<XueqiuStatus>('status'),
  config: (patch: Partial<XueqiuConfig>) => request<{ config: XueqiuConfig }>('config', 'PUT', patch),
  probe: (body: { user_name?: string; cube_name?: string; cube_symbol?: string }) =>
    request<XueqiuProbeResult>('probe', 'POST', body),
  targets: () => request<{ targets: XueqiuTarget[] }>('targets'),
  createTarget: (body: Partial<XueqiuTarget>) => request<{ target: XueqiuTarget }>('targets', 'POST', body),
  updateTarget: (id: string, body: Partial<XueqiuTarget>) =>
    request<{ target: XueqiuTarget }>(`targets/${encodeURIComponent(id)}`, 'PUT', body),
  deleteTarget: (id: string) => request<{ deleted: boolean }>(`targets/${encodeURIComponent(id)}`, 'DELETE'),
  runAll: () => request<{ enabled: boolean; results: unknown[]; message: string }>('run', 'POST', undefined, 90_000),
  runTarget: (id: string) =>
    request<{ id: string; status: string; message: string; orders: XueqiuOrderResult[]; target: XueqiuTarget }>(
      `targets/${encodeURIComponent(id)}/run`,
      'POST',
      undefined,
      90_000,
    ),
  /** 打开浏览器登录窗口 (本机有桌面才可用) — v0.3.72 (用户 m41668 第二条) */
  loginOpen: () => request<{ login: XueqiuLoginState }>('login/open', 'POST', undefined, 60_000),
  /** 轮询登录进度 */
  loginStatus: () => request<{ login: XueqiuLoginState }>('login/status'),
  /** 关掉登录窗口, 放弃这次登录 */
  loginCancel: () => request<{ login: XueqiuLoginState }>('login/cancel', 'POST'),
  /** v0.3.77 (用户 m43659): 清掉浏览器 profile + 保存的 cookie, 换账号或换浏览器时用 */
  loginForget: () =>
    request<{ cleared_profile: boolean; login: XueqiuLoginState }>('login/forget', 'POST'),
}

export const xueqiuKeys = {
  status: ['custom', 'xueqiu-follow', 'status'] as const,
  login: ['custom', 'xueqiu-follow', 'login'] as const,
}
