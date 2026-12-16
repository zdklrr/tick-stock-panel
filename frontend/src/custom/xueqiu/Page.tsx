import { useCallback, useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle,
  Plus,
  RefreshCw,
  Search,
  ShieldAlert,
  Trash2,
  Users,
  X,
  Play,
  Eraser,
} from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { Modal } from '@/components/Modal'
import { EmptyState } from '@/components/EmptyState'
import { ErrorState } from '@/components/ErrorState'
import { toast } from '@/components/Toast'
import { cn } from '@/lib/cn'
import { priceColorClass } from '@/lib/format'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import {
  xueqiuApi,
  xueqiuKeys,
  type XueqiuConfig,
  type XueqiuCubeBrief,
  type XueqiuHolding,
  type XueqiuLoginState,
  type XueqiuOrderResult,
  type XueqiuProbeResult,
  type XueqiuTarget,
} from './xueqiuClient'

/** 金额: 大于 1 万显示「万」, 避免长串数字 */
function money(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return '—'
  const n = Number(v)
  if (Math.abs(n) >= 10000) return `${(n / 10000).toFixed(2)} 万`
  return n.toFixed(2)
}

const STATUS_LABEL: Record<string, string> = {
  ok: '正常',
  error: '出错',
  skipped: '已跳过',
}

/** 间隔秒数 → 人话。v0.3.83: 间隔能设到 10 秒, 一律按「分钟」显示会变成「0 分钟」 */
function formatInterval(seconds: number | null | undefined): string {
  const n = Number(seconds ?? 0)
  if (!Number.isFinite(n) || n <= 0) return '—'
  if (n < 60) return `${Math.round(n)} 秒`
  if (n % 60 === 0) return `${Math.round(n / 60)} 分钟`
  return `${(n / 60).toFixed(1)} 分钟`
}

function statusClass(status: string | null | undefined): string {
  // 注意: tailwind.config.ts 没有 success 色, 绿色统一用 bear, 否则样式不生效。
  if (status === 'ok') return 'bg-bear/10 text-bear'
  if (status === 'error') return 'bg-danger/10 text-danger'
  return 'bg-elevated text-muted'
}

function ToggleRow({
  label,
  hint,
  checked,
  disabled,
  danger,
  onChange,
}: {
  label: string
  hint?: string
  checked: boolean
  disabled?: boolean
  danger?: boolean
  onChange: (v: boolean) => void
}) {
  return (
    <div className="flex items-start justify-between gap-4 border-b border-border/60 py-2.5 last:border-0">
      <div className="min-w-0">
        <div className={cn('text-sm', danger && checked ? 'text-danger' : 'text-foreground')}>{label}</div>
        {hint && <div className="mt-0.5 text-[10px] leading-relaxed text-muted">{hint}</div>}
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-label={label}
        disabled={disabled}
        onClick={() => onChange(!checked)}
        className={cn(
          'relative mt-0.5 h-5 w-9 shrink-0 rounded-full transition-colors disabled:opacity-50',
          checked ? (danger ? 'bg-danger' : 'bg-accent') : 'bg-border',
        )}
      >
        {/*
          用 left 定位而不是 translate: 绝对定位元素没写 left 时会停在静态位置
          (按钮默认 text-align:center → 实测 18px), 再叠 translate-x-4(16px) 就
          会甩到轨道外面 (实测右边缘 371 vs 轨道 357, 溢出 14px, 手机上白点明显出框)。
          与 custom/live/Page.tsx 的写法保持一致。
        */}
        <span
          className={cn(
            'absolute top-0.5 h-4 w-4 rounded-full bg-white shadow transition-all',
            checked ? 'left-[1.125rem]' : 'left-0.5',
          )}
        />
      </button>
    </div>
  )
}

/** 下单方式: 雪球组合调仓要「尽快跟上」, 默认市价单 */
const ORDER_TYPES: Array<{ value: 'market' | 'next_open'; label: string; hint: string }> = [
  { value: 'market', label: '市价（盘中立即撮合）', hint: '默认; 开盘后随时可成交' },
  { value: 'next_open', label: '次日开盘', hint: '按下一交易日开盘价成交, 适合收盘后跟单' },
]

/** 浏览器登录的四步进度 (v0.3.74, 用户 m42323: 「登录成功 / 取回 cookie 要说清楚」)。
 *  下标就是后端 `login.step` 的语义: 完成第 i 步 = step > i。 */
const LOGIN_STEPS = [
  '已打开登录窗口',
  '在窗口里登录雪球（密码或扫码）',
  '取回登录 cookie',
  '校验登录态',
]

/** 持仓变化: 让用户一眼分清「清仓 / 减仓 / 加仓 / 建仓」(v0.3.78, 用户 m43967)。
 *  后端每条单都带 qty_held(下单前持仓) 与 qty_after(这笔成交后剩余)。
 *  0.3.77 及以前写的历史记录没有这两个字段, 退回用 current_value / price 反推
 *  —— `plan_orders` 一直都会把 current_value(下单前市值) 与 price 一起写进记录,
 *  所以老记录也能算出「变动前股数」, 不至于显示成一片「—」。 */
function positionChange(o: XueqiuOrderResult): {
  label: string
  detail: string
  tone: string
  title: string
} | null {
  let held = o.qty_held
  let after = o.qty_after
  if (held == null || after == null) {
    const px = o.price != null && o.price > 0 ? o.price : null
    const cur = o.current_value
    if (px != null && cur != null) {
      // current_value 是「下单前这笔票的市值」= held * 现价。
      // 老记录里买入方向常常是 0（本来就没持仓），直接按 0 股处理即可。
      const inferred = cur > 0 ? Math.round(cur / px) : 0
      if (held == null) held = inferred
      if (after == null) after = o.side === 'sell' ? Math.max(0, inferred - o.qty) : inferred + o.qty
    }
  }
  if (held == null || after == null) return null
  const fmt = (n: number) => n.toLocaleString('zh-CN')
  if (o.side === 'sell') {
    if (after <= 0) {
      return {
        label: '清仓',
        detail: `${fmt(held)}→0`,
        tone: 'text-danger',
        title: `卖出 ${fmt(o.qty)} 股, 卖光了手里的 ${fmt(held)} 股`,
      }
    }
    return {
      label: '减仓',
      detail: `${fmt(held)}→${fmt(after)}`,
      tone: 'text-warning',
      title: `卖出 ${fmt(o.qty)} 股, 手里还剩 ${fmt(after)} 股`,
    }
  }
  if (held > 0) {
    return {
      label: '加仓',
      detail: `${fmt(held)}→${fmt(after)}`,
      tone: 'text-danger',
      title: `买入 ${fmt(o.qty)} 股, 原有 ${fmt(held)} 股, 共 ${fmt(after)} 股`,
    }
  }
  return {
    label: '建仓',
    detail: `0→${fmt(after)}`,
    tone: 'text-danger',
    title: `新建仓, 买入 ${fmt(o.qty)} 股`,
  }
}

function HoldingsTable({
  holdings,
  source,
  at,
}: {
  holdings: XueqiuHolding[]
  source?: string | null
  at?: string | null
}) {
  const rows = [...holdings].sort((a, b) => (b.weight ?? 0) - (a.weight ?? 0))
  const total = rows.reduce((acc, r) => acc + (r.weight ?? 0), 0)
  const cashPct = Math.max(0, 100 - total)
  return (
    <div className="mt-2 overflow-hidden rounded border border-border/60">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 border-b border-border/60 bg-elevated/40 px-2 py-1 text-[10px] text-muted">
        <span className="text-secondary">组合当天持仓</span>
        <span>· {rows.length} 只</span>
        <span>· 股票 {total.toFixed(2)}%{cashPct >= 0.5 && <> / 现金 {cashPct.toFixed(2)}%</>}</span>
        {source === 'none' && (
          <span className="text-warning" title="雪球没给这个组合的完整持仓, 只能按调仓明细增量跟随">
            · 雪球未给完整持仓
          </span>
        )}
        {at && <span>· {at.replace('T', ' ')}</span>}
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-[11px]">
          <thead className="bg-elevated/60 text-muted">
            <tr>
              <th className="px-2 py-1 text-left font-normal">股票</th>
              <th className="px-2 py-1 text-left font-normal">行业</th>
              <th className="px-2 py-1 text-right font-normal">权重</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((h, i) => (
              <tr key={`${h.symbol}-${i}`} className="border-t border-border/40">
                <td className="px-2 py-1">
                  <span className="font-mono text-foreground">{h.symbol}</span>
                  {h.name && <span className="ml-1.5 text-secondary">{h.name}</span>}
                </td>
                <td className="px-2 py-1 text-muted">{h.industry || '—'}</td>
                <td className="px-2 py-1 text-right font-mono">{h.weight != null ? `${h.weight.toFixed(2)}%` : '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

/** 订单状态的人话标签 (v0.3.80, 用户 m44929 第二条: 要分清待成交/已成交/已取消)。 */
function statusLabel(o: XueqiuOrderResult): { text: string; tone: string; title?: string } | null {
  if (!o.ok) return null
  if (o.dry_run) return { text: '演练未下单', tone: 'text-warning' }
  const st = String(o.status ?? '').toLowerCase()
  const tip = o.status_reason ?? undefined
  if (st === 'filled') {
    const when = o.filled_at ? ` · ${o.filled_at.replace('T', ' ').slice(5, 16)}` : ''
    const px = o.fill_price != null ? ` · 成交价 ${o.fill_price}` : ''
    return { text: `已成交${when}${px}`, tone: 'text-bear', title: tip }
  }
  if (st === 'pending') return { text: '待成交', tone: 'text-accent', title: tip ?? '已报单, 还没撮合' }
  if (st === 'cancelled') return { text: '已撤单', tone: 'text-muted', title: tip }
  if (st === 'expired') return { text: '已过期', tone: 'text-muted', title: tip ?? '当日未成交, 已作废' }
  if (!st) return { text: '已下单', tone: 'text-secondary' }
  return { text: st, tone: 'text-secondary', title: tip }
}

function OrderTable({
  orders,
  cubeName,
  cubeSymbol,
}: {
  orders: XueqiuOrderResult[]
  cubeName?: string | null
  cubeSymbol?: string | null
}) {  if (!orders.length) {
    return <div className="px-2 py-2 text-[11px] text-muted">这次没有需要下的单</div>
  }
  // v0.3.80 (用户 m44929 第三条): 当天可能有很多轮, 顶部给一句「买几笔 / 卖几笔」,
  // 一眼就能确认这一天到底是买还是卖, 不用逐行数。
  const buyCount = orders.filter((o) => o.side === 'buy').length
  const sellCount = orders.length - buyCount
  const buyAmount = orders
    .filter((o) => o.side === 'buy')
    .reduce((s, o) => s + (o.amount ?? (o.price != null ? o.qty * o.price : 0)), 0)
  const sellAmount = orders
    .filter((o) => o.side === 'sell')
    .reduce((s, o) => s + (o.amount ?? (o.price != null ? o.qty * o.price : 0)), 0)
  // v0.3.107 (用户 m12573): 已成交卖单的已实现盈亏合计 (FIFO, 含买卖费用)。
  const realizedRows = orders.filter(
    (o) => o.side === 'sell' && o.status === 'filled' && o.realized_pnl != null,
  )
  const realizedSum = realizedRows.reduce((s, o) => s + (o.realized_pnl ?? 0), 0)
  return (
    <div className="overflow-x-auto">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-2 pb-1 text-[10px] text-muted">
        <span>当天共 {orders.length} 笔</span>
        <span className="text-danger">买 {buyCount} 笔 · {money(buyAmount)}</span>
        <span className="text-bear">卖 {sellCount} 笔 · {money(sellAmount)}</span>
        {realizedRows.length > 0 && (
          <span className={priceColorClass(realizedSum)}>
            已实现盈亏 {realizedSum > 0 ? '+' : ''}{money(realizedSum)}
            <span className="ml-1 text-muted">({realizedRows.length} 笔已成交卖出)</span>
          </span>
        )}
      </div>
      <table className="w-full text-[11px]">
        <thead className="bg-elevated/60 text-muted">
          <tr>
            <th className="px-2 py-1 text-left font-normal">时间</th>
            <th className="px-2 py-1 text-left font-normal">股票</th>
            <th className="px-2 py-1 text-left font-normal">方向</th>
            <th className="px-2 py-1 text-right font-normal">股数</th>
            <th className="px-2 py-1 text-right font-normal">持仓变化</th>
            <th className="px-2 py-1 text-right font-normal">组合动作</th>
            <th className="px-2 py-1 text-right font-normal">价格</th>
            <th className="px-2 py-1 text-right font-normal">金额</th>
            <th className="px-2 py-1 text-right font-normal" title="已成交卖单相对买入成本(含买卖费用)的已实现盈亏">盈亏</th>
            <th className="px-2 py-1 text-right font-normal">目标权重</th>
            <th className="px-2 py-1 text-left font-normal">结果</th>
          </tr>
        </thead>
        <tbody>
          {orders.map((o, i) => (
            <tr key={`${o.symbol}-${o.side}-${i}`} className="border-t border-border/40">
              {/* v0.3.80 (用户 m44929 第三条): 当天多轮跟单, 必须能看出每笔是哪一批。 */}
              <td className="px-2 py-1 font-mono text-[10px] text-muted">
                {o.placed_at ? String(o.placed_at).replace('T', ' ').slice(5, 16) : '—'}
              </td>
              {/* v0.3.68 (用户 m40611 第二条): 代码 + 名称一起显示, 不再只有号码 */}
              <td className="px-2 py-1">
                <span className="font-mono text-foreground">{o.symbol}</span>
                {o.name && <span className="ml-1.5 text-secondary">{o.name}</span>}
              </td>
              {/* v0.3.80 (用户 m44929 第三条): 买卖用色块, 不再只靠一个字区分 */}
              <td className="px-2 py-1">
                <span
                  className={cn(
                    'rounded px-1.5 py-0.5 text-[10px] font-medium',
                    o.side === 'buy' ? 'bg-danger/15 text-danger' : 'bg-bear/15 text-bear',
                  )}
                >
                  {o.side === 'buy' ? '买入' : '卖出'}
                </span>
              </td>
              <td className="px-2 py-1 text-right font-mono">{o.qty.toLocaleString('zh-CN')}</td>
              <td className="px-2 py-1 text-right">
                {(() => {
                  const ch = positionChange(o)
                  if (!ch) return <span className="font-mono text-muted">—</span>
                  return (
                    <span className={ch.tone} title={ch.title}>
                      <span className="mr-1">{ch.label}</span>
                      <span className="font-mono text-secondary">{ch.detail}</span>
                    </span>
                  )
                })()}
              </td>
              {/* v0.3.80 (用户 m44929 第三条): 组合这次对这只票的动作 — 一眼看出
                  组合是在卖还是在买, 不用自己去雪球对照。 */}
              <td className="px-2 py-1 text-right font-mono text-[10px]">
                {o.combo_from != null && o.combo_to != null ? (
                  <span
                    /* 组合降权 = 在卖 → 绿(bear); 加仓 = 在买 → 红(danger)。
                       tailwind.config.ts 里没有 success 色, 绿色统一用 bear。 */
                    className={o.combo_to < o.combo_from ? 'text-bear' : 'text-danger'}
                    title={`组合这次把 ${o.symbol} 从 ${o.combo_from}% 调到 ${o.combo_to}%`}
                  >
                    {o.combo_from}%→{o.combo_to}%
                  </span>
                ) : (
                  <span className="text-muted">—</span>
                )}
              </td>
              <td className="px-2 py-1 text-right font-mono">
                {o.price != null ? o.price.toFixed(o.price < 10 ? 3 : 2) : '—'}
              </td>
              <td className="px-2 py-1 text-right font-mono">
                {o.amount != null ? money(o.amount) : o.price != null ? money(o.qty * o.price) : '—'}
              </td>
              {/* v0.3.107 (用户 m12573): 每笔已成交卖单的已实现盈亏 (含费, FIFO) */}
              <td className="px-2 py-1 text-right font-mono">
                {o.realized_pnl != null ? (
                  <span
                    className={priceColorClass(o.realized_pnl)}
                    title={`已实现盈亏 ${o.realized_pnl > 0 ? '+' : ''}${o.realized_pnl.toFixed(2)}${o.pnl_pct != null ? ` (${o.pnl_pct > 0 ? '+' : ''}${o.pnl_pct.toFixed(2)}%)` : ''}${o.pnl_cost != null ? ` · 成本 ${o.pnl_cost.toFixed(2)}` : ''}`}
                  >
                    {o.realized_pnl > 0 ? '+' : ''}{money(o.realized_pnl)}
                    {o.pnl_pct != null && (
                      <span className="ml-1 text-[10px]">
                        {o.pnl_pct > 0 ? '+' : ''}{o.pnl_pct.toFixed(2)}%
                      </span>
                    )}
                  </span>
                ) : (
                  <span className="text-muted" title={o.side === 'buy' ? '买入建仓没有已实现盈亏' : '未成交或暂无成本记录'}>—</span>
                )}
              </td>
              <td className="px-2 py-1 text-right font-mono">{o.weight != null ? `${o.weight.toFixed(2)}%` : '—'}</td>
              <td className="px-2 py-1">
                {(() => {
                  const st = statusLabel(o)
                  if (!st) return <span className="text-danger">{o.error ?? '失败'}</span>
                  const title = [
                    o.status_reason ?? '',
                    cubeName ? `${cubeName}${cubeSymbol ? ` (${cubeSymbol})` : ''} 触发` : '',
                  ]
                    .filter(Boolean)
                    .join(' · ')
                  return (
                    <span className={st.tone} title={title || st.title || undefined}>
                      {o.dry_run ? '演练未下单' : st.text}
                    </span>
                  )
                })()}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export function Xueqiu() {
  const qc = useQueryClient()
  const statusQ = useQuery({
    queryKey: xueqiuKeys.status,
    queryFn: xueqiuApi.status,
    refetchInterval: 20_000,
    retry: false,
  })
  const accountsQ = useQuery({ queryKey: QK.paperAccounts, queryFn: api.paperAccounts, retry: false })

  const cfg: XueqiuConfig | undefined = statusQ.data?.config
  const targets: XueqiuTarget[] = statusQ.data?.targets ?? []
  const accounts = accountsQ.data?.accounts ?? []
  /** 已改成「真实下单」但被全局演练开关挡住的目标数 (v0.3.72, 用户 m42054) */
  const overriddenTargets = useMemo(
    () => targets.filter((t) => !t.dry_run && cfg?.dry_run).length,
    [targets, cfg?.dry_run],
  )
  /** 账户 id → 名称; 拿不到就把 id 原样显示 (用户 m40611 第一条: 看不出跟的是哪个账户) */
  const accountLabel = useCallback(
    (id: string | null | undefined): string | null => {
      const key = (id ?? '').trim()
      if (!key) return null
      const hit = accounts.find((a) => a.id === key)
      const nm = (hit?.name ?? '').trim()
      return nm || key
    },
    [accounts],
  )

  // 轮询间隔只在本地编辑, 失焦/回车才提交, 避免每敲一个数字就打一次接口
  const [intervalDraft, setIntervalDraft] = useState('600')
  useEffect(() => {
    if (cfg) setIntervalDraft(String(cfg.interval_seconds))
  }, [cfg?.interval_seconds])

  // v0.3.83 (用户 m46478 / m46516): 间隔下限从 60 秒降到 10 秒, 以后端给的同一条
  // 常量渲染, 不在前端另写死数字 —— 否则改了后端这一处会静静地对不上。
  const cadence = statusQ.data?.cadence ?? null
  const minInterval = cadence?.min_seconds ?? 10
  /** 实际节奏与配置不一致时说清楚为什么 (v0.3.83) */
  const cadenceLabel = useMemo(() => {
    if (!cadence) return null
    const parts: string[] = []
    if (cadence.fail_streak > 0) {
      parts.push(
        `已连续 ${cadence.fail_streak} 轮出错, 自动退避到每 ${formatInterval(cadence.effective_seconds)} 一次（恢复后自动回到 ${formatInterval(cadence.configured_seconds)}）`,
      )
    }
    if (cadence.last_tick_elapsed != null) {
      parts.push(`上一轮耗时 ${cadence.last_tick_elapsed} 秒`)
    }
    if (cadence.next_in_seconds != null && cadence.next_in_seconds > 0) {
      parts.push(`约 ${Math.ceil(cadence.next_in_seconds)} 秒后跑下一轮`)
    }
    return parts.length ? parts.join(' · ') : null
  }, [cadence])

  const patchCfg = useMutation({
    mutationFn: (p: Partial<XueqiuConfig>) => xueqiuApi.config(p),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: xueqiuKeys.status })
      toast('跟单配置已保存', 'success')
    },
    onError: (e: Error) => toast(e.message),
  })

  const patchTarget = useMutation({
    mutationFn: ({ id, patch }: { id: string; patch: Partial<XueqiuTarget> }) => xueqiuApi.updateTarget(id, patch),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: xueqiuKeys.status })
      toast('跟随目标已更新', 'success')
    },
    onError: (e: Error) => toast(e.message),
  })

  const deleteTarget = useMutation({
    mutationFn: (id: string) => xueqiuApi.deleteTarget(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: xueqiuKeys.status })
      toast('跟随目标已删除', 'success')
    },
    onError: (e: Error) => toast(e.message),
  })

  const runAll = useMutation({
    mutationFn: () => xueqiuApi.runAll(),
    onSuccess: (r) => {
      qc.invalidateQueries({ queryKey: xueqiuKeys.status })
      toast(r.message || '已执行一轮跟单', 'success')
    },
    onError: (e: Error) => toast(e.message),
  })

  const runOne = useMutation({
    mutationFn: (id: string) => xueqiuApi.runTarget(id),
    onSuccess: (r) => {
      qc.invalidateQueries({ queryKey: xueqiuKeys.status })
      toast(r.message || '已跟一次', r.status === 'error' ? 'error' : 'success')
    },
    onError: (e: Error) => toast(e.message),
  })

  const [addOpen, setAddOpen] = useState(false)
  const [cookieOpen, setCookieOpen] = useState(false)
  const [cookieDraft, setCookieDraft] = useState('')

  return (
    <div className="flex h-full flex-col">
      <PageHeader
        title="雪球跟单"
        subtitle="跟随雪球组合的调仓, 自动在本机模拟盘下同样的单 · 只写模拟盘, 不碰实盘"
        right={
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => runAll.mutate()}
              disabled={runAll.isPending || !cfg?.enabled}
              title={cfg?.enabled ? '立刻跑一轮所有启用目标' : '先打开上面的「总开关」'}
              className="inline-flex items-center gap-1.5 rounded-md border border-accent/60 bg-accent/10 px-3 py-1.5 text-sm text-accent hover:bg-accent/20 disabled:opacity-50"
            >
              <Play className="h-3.5 w-3.5" /> {runAll.isPending ? '执行中…' : '立即跟一次'}
            </button>
            <button
              type="button"
              onClick={() => statusQ.refetch()}
              disabled={statusQ.isFetching}
              className="inline-flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-sm text-secondary hover:bg-elevated disabled:opacity-50"
            >
              <RefreshCw className={cn('h-3.5 w-3.5', statusQ.isFetching && 'animate-spin')} /> 刷新
            </button>
          </div>
        }
      />

      <div className="min-h-0 flex-1 overflow-auto px-5 py-4">
        {statusQ.isError ? (
          <ErrorState
            title="雪球跟单扩展未就绪"
            hint={(statusQ.error as Error)?.message}
            retrying={statusQ.isFetching}
            onRetry={() => statusQ.refetch()}
          />
        ) : (
          <div className="mx-auto max-w-6xl space-y-4">
            {/* 状态横幅 */}
            {cfg?.enabled && !cfg.dry_run && (
              <div className="flex items-start gap-2 rounded-lg border border-warning/40 bg-warning/10 px-3 py-2.5">
                <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-warning" />
                <div className="text-[11px] leading-relaxed text-warning">
                  <b>跟单已开启并会真实下单到模拟盘。</b>
                  每{' '}
                  <span className="font-mono">{formatInterval(cfg?.interval_seconds ?? 600)}</span>{' '}
                  检查一次雪球组合（仅交易时段）, 有新调仓就按目标权重调整模拟盘持仓。
                  {cadenceLabel && (
                    <>
                      <br />
                      <span className="text-warning/80">{cadenceLabel}</span>
                    </>
                  )}
                  想先看效果就把下面的「演练模式」打开。
                </div>
              </div>
            )}
            {cfg?.dry_run && (
              <div className="flex items-start gap-2 rounded-lg border border-border bg-elevated/40 px-3 py-2.5">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-muted" />
                <div className="text-[11px] leading-relaxed text-secondary">
                  <b>演练模式。</b>权重换算与订单计划会完整算一遍并显示在下面的目标卡片里, 但不会真正下单。
                  {overriddenTargets > 0 && (
                    <>
                      {' '}
                      <span className="text-warning">
                        注意: 下面有 {overriddenTargets}{' '}
                        个目标你已经改成「真实下单」, 但这个总开关还开着, 它们仍然只演练。要真的下单到模拟盘,
                        请把这个开关关掉。
                      </span>
                    </>
                  )}
                </div>
                {overriddenTargets > 0 && (
                  <button
                    type="button"
                    onClick={() => patchCfg.mutate({ dry_run: false })}
                    disabled={patchCfg.isPending}
                    className="ml-auto shrink-0 rounded border border-warning/60 bg-warning/10 px-2 py-1 text-[11px] text-warning hover:bg-warning/20 disabled:opacity-50"
                  >
                    关闭全局演练
                  </button>
                )}
              </div>
            )}

            {/* 全局配置 */}
            <section className="rounded-lg border border-border bg-elevated/20 p-3">
              <div className="mb-1 flex items-center gap-2">
                <Users className="h-4 w-4 text-accent" />
                <h2 className="text-sm font-medium text-foreground">全局设置</h2>
                {statusQ.data?.last_tick_at != null && (
                  <span className="text-[10px] text-muted">
                    上次检查 {new Date(statusQ.data.last_tick_at * 1000).toLocaleString('zh-CN')}
                  </span>
                )}
                {statusQ.data?.last_error && (
                  <span className="text-[10px] text-danger">上次错误：{statusQ.data.last_error}</span>
                )}
                {statusQ.data?.gate && !statusQ.data.gate.active && !!cfg?.enabled && (
                  <span className="text-[10px] text-muted" title={statusQ.data.gate.reason}>
                    当前暂停轮询：{statusQ.data.gate.reason}，下次开盘后再跟
                  </span>
                )}
              </div>
              <ToggleRow
                label="跟单总开关"
                hint="关掉后后台完全不轮询雪球, 也不会下单"
                checked={!!cfg?.enabled}
                disabled={patchCfg.isPending}
                onChange={(v) => patchCfg.mutate({ enabled: v })}
              />
              <ToggleRow
                label="演练模式（只算不下单）"
                hint="建议先开着跑一天, 确认权重换算和下单方向都对再关"
                checked={!!cfg?.dry_run}
                disabled={patchCfg.isPending}
                onChange={(v) => patchCfg.mutate({ dry_run: v })}
              />
              <div className="flex items-start justify-between gap-4 border-b border-border/60 py-2.5">
                <div className="min-w-0">
                  <div className="text-sm text-foreground">检查间隔（秒）</div>
                  <div className="mt-0.5 text-[10px] leading-relaxed text-muted">
                    最短 {minInterval} 秒, 最长 86400 秒。默认 600（10 分钟）
                    <br />
                    想更贴近组合调仓那一刻的实时价, 就调小一点（10~30 秒）；间隔越小, 两台机器各自成交的价差越小
                    <br />
                    只在交易日的 9:30-11:30 / 13:00-15:00 才真正请求雪球；收盘后、周末、节假日一律不请求
                    <br />
                    连续出错会自动把间隔翻倍退避（最多 300 秒）, 恢复正常后自动回到你设的值
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  <input
                    type="number"
                    min={minInterval}
                    max={86400}
                    value={intervalDraft}
                    onChange={(e) => setIntervalDraft(e.target.value)}
                    onBlur={() => {
                      const n = Number(intervalDraft)
                      if (!Number.isFinite(n) || n < minInterval) {
                        setIntervalDraft(String(cfg?.interval_seconds ?? 600))
                        toast(`间隔不能小于 ${minInterval} 秒`, 'error')
                        return
                      }
                      if (n !== cfg?.interval_seconds) patchCfg.mutate({ interval_seconds: Math.round(n) })
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') (e.target as HTMLInputElement).blur()
                    }}
                    className="h-8 w-24 rounded-btn border border-border bg-surface px-2 text-right font-mono text-xs text-foreground outline-none focus:border-accent"
                  />
                </div>
              </div>
              <ToggleRow
                label="贴登录 cookie（可选）"
                hint="匿名也能读组合与调仓；贴了登录态更稳、更不容易被限流。不会上传到任何第三方"
                checked={!!cfg?.cookie}
                disabled={patchCfg.isPending}
                onChange={(v) => {
                  if (v) {
                    setCookieDraft('')
                    setCookieOpen(true)
                  } else {
                    patchCfg.mutate({ cookie: '' })
                  }
                }}
              />
            </section>

            {/* 跟随目标 */}
            <section>
              <div className="mb-2 flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <h2 className="text-sm font-medium text-foreground">跟随目标</h2>
                  <span className="text-[10px] text-muted">
                    一条 = 一个雪球组合 → 一个模拟盘账户；共 {targets.length} 条
                  </span>
                </div>
                <button
                  type="button"
                  onClick={() => setAddOpen(true)}
                  className="inline-flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-sm text-secondary hover:bg-elevated"
                >
                  <Plus className="h-3.5 w-3.5" /> 添加跟随
                </button>
              </div>

              {!targets.length ? (
                <div className="rounded-lg border border-dashed border-border px-3 py-10">
                  <EmptyState
                    icon={Users}
                    title="还没有跟随目标"
                    hint="点右上角「添加跟随」：输入雪球用户名 → 选中他的组合 → 选一个模拟盘账户，就开始了。"
                  />
                </div>
              ) : (
                <div className="space-y-3">
                  {targets.map((t) => (
                    <TargetCard
                      key={t.id}
                      target={t}
                      accountName={accountLabel(t.account)}
                      running={runOne.isPending && runOne.variables === t.id}
                      onToggle={(v) => patchTarget.mutate({ id: t.id, patch: { enabled: v } })}
                      onDryRun={(v) => patchTarget.mutate({ id: t.id, patch: { dry_run: v } })}
                      onRun={() => runOne.mutate(t.id)}
                      onDelete={() => deleteTarget.mutate(t.id)}
                      busy={patchTarget.isPending || deleteTarget.isPending}
                    />
                  ))}
                </div>
              )}
            </section>

            <p className="pb-4 text-[10px] leading-relaxed text-muted">
              口径说明：雪球组合的权重是「目标仓位占总资产比例」，本扩展按{' '}
              <b>账户总资产 × 目标权重 − 当前持仓市值</b> 反推要买卖的股数，所以漏掉一次调仓也能在下次自动对齐。
              卖出不受大盘择时/风险系数影响；买入同样不受影响（跟单就是照抄，不需要再打折）。
            </p>
          </div>
        )}
      </div>

      {/* 贴 cookie 弹窗 */}
      {cookieOpen && (
        <Modal
          onClose={() => setCookieOpen(false)}
          ariaLabel="贴雪球登录 cookie"
          panelClassName="w-[520px] max-w-[92vw] rounded-modal border border-border bg-surface p-4"
        >
          <CookieDialog
            busy={patchCfg.isPending}
            value={cookieDraft}
            onChange={setCookieDraft}
            onCancel={() => setCookieOpen(false)}
            onLoggedIn={() => setCookieOpen(false)}
            onSave={() => {
              patchCfg.mutate(
                { cookie: cookieDraft.trim() },
                {
                  onSuccess: () => {
                    setCookieOpen(false)
                    toast('登录态已保存', 'success')
                  },
                },
              )
            }}
          />
        </Modal>
      )}

      {/* 添加目标弹窗 */}
      {addOpen && (
        <Modal
          onClose={() => setAddOpen(false)}
          ariaLabel="添加雪球跟随目标"
          panelClassName="flex max-h-[88dvh] w-[680px] max-w-[94vw] flex-col overflow-hidden rounded-modal border border-border bg-surface p-4"
        >
          <AddTargetDialog
            accounts={accounts.map(a => ({ id: a.id, name: a.name || a.id }))}
            onClose={() => setAddOpen(false)}
            onSaved={() => {
              setAddOpen(false)
              qc.invalidateQueries({ queryKey: xueqiuKeys.status })
              toast('跟随目标已创建', 'success')
            }}
          />
        </Modal>
      )}
    </div>
  )
}

// ---------------------------------------------------------------- 目标卡片

function TargetCard({
  target,
  accountName,
  running,
  busy,
  onToggle,
  onDryRun,
  onRun,
  onDelete,
}: {
  target: XueqiuTarget
  accountName?: string | null
  running: boolean
  busy: boolean
  onToggle: (v: boolean) => void
  onDryRun: (v: boolean) => void
  onRun: () => void
  onDelete: () => void
}) {
  const [confirmDel, setConfirmDel] = useState(false)
  const orders = target.last_orders ?? []
  const cubeLabel = target.cube_name || target.cube_symbol || '（未命名组合）'

  return (
    <div className="rounded-lg border border-border bg-elevated/20 p-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          {/* v0.3.68 (用户 m40611 第一条): 组合名/代码/来源用户 + 跟到哪个账户, 一行看清 */}
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium text-foreground">{cubeLabel}</span>
            <span className="rounded bg-elevated px-1.5 py-0.5 font-mono text-[10px] text-secondary">
              {target.cube_symbol || '—'}
            </span>
            {target.user_name && (
              <span className="text-[10px] text-muted">来自雪球用户 {target.user_name}</span>
            )}
            <span className={cn('rounded px-1.5 py-0.5 text-[10px]', statusClass(target.last_status))}>
              {STATUS_LABEL[target.last_status ?? ''] ?? '未检查'}
            </span>
            {target.dry_run && <span className="rounded bg-warning/10 px-1.5 py-0.5 text-[10px] text-warning">演练</span>}
            {/* v0.3.72 (用户 m42054): 目标设了真实下单, 却被全局演练挡住 —— 必须显式标出来,
                否则用户改完目标以为在真实下单, 实际一笔没下 */}
            {!target.dry_run && target.effective_dry_run && (
              <span
                className="rounded bg-warning/10 px-1.5 py-0.5 text-[10px] text-warning"
                title={target.dry_reason ?? undefined}
              >
                演练中（全局开关）
              </span>
            )}
            {!target.enabled && <span className="rounded bg-elevated px-1.5 py-0.5 text-[10px] text-muted">已停用</span>}
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-muted">
            <span>
              跟到账户{' '}
              <span className="text-secondary" title={target.account || ''}>
                {accountName || target.account || '—'}
              </span>
            </span>
            <span>方式 {target.order_type === 'next_open' ? '次日开盘' : '市价'}</span>
            <span>最小单 {money(target.min_order_value)}</span>
            <span>留现金 {target.cash_reserve_pct}%</span>
            {target.last_check_at && <span>上次 {target.last_check_at.replace('T', ' ')}</span>}
          </div>
          {/* v0.3.72 (用户 m42054): 把「被全局演练挡住」的原因直接写出来 */}
          {!target.dry_run && target.effective_dry_run && target.dry_reason && (
            <div className="mt-1 rounded border border-warning/40 bg-warning/5 px-2 py-1 text-[10px] leading-relaxed text-warning">
              {target.dry_reason}
            </div>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          <button
            type="button"
            onClick={onRun}
            disabled={running}
            className="inline-flex items-center gap-1 rounded border border-accent/60 bg-accent/10 px-2 py-1 text-[11px] text-accent hover:bg-accent/20 disabled:opacity-50"
          >
            <Play className="h-3 w-3" /> {running ? '执行中…' : '跟一次'}
          </button>
          <button
            type="button"
            onClick={() => onDryRun(!target.dry_run)}
            disabled={busy}
            title={
              !target.dry_run && target.effective_dry_run
                ? '这个目标已设成真实下单, 但全局「演练模式」还开着 → 实际仍只演练'
                : undefined
            }
            className="rounded border border-border px-2 py-1 text-[11px] text-secondary hover:bg-elevated disabled:opacity-50"
          >
            {target.dry_run ? '改真实下单' : '改演练'}
          </button>
          <button
            type="button"
            onClick={() => onToggle(!target.enabled)}
            disabled={busy}
            className="rounded border border-border px-2 py-1 text-[11px] text-secondary hover:bg-elevated disabled:opacity-50"
          >
            {target.enabled ? '停用' : '启用'}
          </button>
          <button
            type="button"
            onClick={() => setConfirmDel(true)}
            className="rounded border border-border px-2 py-1 text-[11px] text-muted hover:bg-danger/10 hover:text-danger"
            aria-label="删除跟随目标"
          >
            <Trash2 className="h-3 w-3" />
          </button>
        </div>
      </div>

      {target.last_message && (
        <div
          className={cn(
            'mt-2 rounded border px-2 py-1.5 text-[11px] leading-relaxed',
            target.last_status === 'error'
              ? 'border-danger/30 bg-danger/[0.06] text-danger'
              : 'border-border bg-surface/60 text-secondary',
          )}
        >
          {target.last_message}
        </div>
      )}

      {/* v0.3.79 (用户 m44475 第二条): 「雪球持仓显示的还不够详细, 应该还要有当天的持仓股」——
          把组合当天完整持仓直接列出来, 不必先「跟一次」才看得到。 */}
      {(target.last_holdings?.length ?? 0) > 0 && (
        <HoldingsTable
          holdings={target.last_holdings ?? []}
          source={target.last_holdings_source}
          at={target.last_holdings_at}
        />
      )}

      {orders.length > 0 && (
        <div className="mt-2 overflow-hidden rounded border border-border/60">
          <div className="flex flex-wrap items-center gap-2 border-b border-border/60 bg-elevated/40 px-2 py-1 text-[10px] text-muted">
            <span>
              跟单记录 · 由{' '}
              <span className="text-secondary">{cubeLabel}</span>
              {target.cube_symbol && <span className="ml-1 font-mono">({target.cube_symbol})</span>}
              {target.user_name && <span className="ml-1">/ 雪球用户 {target.user_name}</span>} 触发
            </span>
            {target.last_check_at && <span>· {target.last_check_at.replace('T', ' ')}</span>}
          </div>
          <OrderTable orders={orders} cubeName={cubeLabel} cubeSymbol={target.cube_symbol} />
        </div>
      )}

      {confirmDel && (
        <Modal
          onClose={() => setConfirmDel(false)}
          ariaLabel="确认删除跟随目标"
          panelClassName="w-[420px] max-w-[92vw] rounded-modal border border-border bg-surface p-4"
        >
          <h3 className="text-sm font-medium text-foreground">删除这个跟随目标？</h3>
          <p className="mt-2 text-[11px] leading-relaxed text-secondary">
            只会删掉「{cubeLabel}」的跟单配置，不会动已经下过的模拟盘订单和持仓。
          </p>
          <div className="mt-4 flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setConfirmDel(false)}
              className="rounded-btn border border-border px-3 py-1.5 text-sm text-secondary hover:bg-elevated"
            >
              取消
            </button>
            <button
              type="button"
              onClick={() => {
                setConfirmDel(false)
                onDelete()
              }}
              className="rounded-btn border border-danger/60 bg-danger/10 px-3 py-1.5 text-sm text-danger hover:bg-danger/20"
            >
              删除
            </button>
          </div>
        </Modal>
      )}
    </div>
  )
}

// ---------------------------------------------------------------- cookie 弹窗

function CookieDialog({
  busy,
  value,
  onChange,
  onCancel,
  onSave,
  onLoggedIn,
}: {
  busy: boolean
  value: string
  onChange: (v: string) => void
  onCancel: () => void
  onSave: () => void
  /** 浏览器登录成功 (后端已把 cookie 存进配置) — v0.3.72 */
  onLoggedIn: () => void
}) {
  const qc = useQueryClient()
  const loginQ = useQuery({
    queryKey: xueqiuKeys.login,
    queryFn: xueqiuApi.loginStatus,
    retry: false,
    // 只在「正在开/等登录」时才轮询, 平时不打接口
    refetchInterval: (query) => {
      const st = query.state.data?.login?.state
      return st === 'starting' || st === 'waiting' ? 1500 : false
    },
  })
  const login: XueqiuLoginState | undefined = loginQ.data?.login

  const openLogin = useMutation({
    mutationFn: xueqiuApi.loginOpen,
    onSuccess: (r) => {
      qc.setQueryData(xueqiuKeys.login, r)
      toast(r.login?.message || '已打开登录窗口, 请在弹出的窗口里登录雪球', 'success')
    },
    onError: (e: Error) => toast(e.message),
  })
  const cancelLogin = useMutation({
    mutationFn: xueqiuApi.loginCancel,
    onSuccess: (r) => qc.setQueryData(xueqiuKeys.login, r),
    onError: (e: Error) => toast(e.message),
  })
  // v0.3.77 (用户 m43659): 「我想扫码登录雪球, 怎么是微软自带的, 不能用 google 浏览器吗,
  // 因为我登录上会记录登录状态」→ 后端已改成优先 Chrome + 持久 profile;
  // 这里给一个「忘记登录」出口, 换账号 / 换浏览器时清掉 profile 和 cookie。
  const forgetLogin = useMutation({
    mutationFn: xueqiuApi.loginForget,
    onSuccess: (r) => {
      qc.setQueryData(xueqiuKeys.login, r)
      qc.invalidateQueries({ queryKey: xueqiuKeys.status })
      onChange('')
      toast(r.cleared_profile ? '已清掉浏览器登录态和 cookie' : '已清掉保存的 cookie', 'success')
    },
    onError: (e: Error) => toast(e.message),
  })

  // 登录成功的瞬间: 刷新状态并关掉弹窗
  const settled = login?.state === 'success'
  useEffect(() => {
    if (!settled) return
    qc.invalidateQueries({ queryKey: xueqiuKeys.status })
    toast('已从浏览器取得登录态', 'success')
    onLoggedIn()
  }, [settled])

  const waiting = login?.state === 'starting' || login?.state === 'waiting'
  const failed = login?.state === 'failed'

  return (
    <div>
      <h3 className="text-sm font-medium text-foreground">雪球登录</h3>
      <p className="mt-1.5 text-[11px] leading-relaxed text-secondary">
        不登录也能用：组合详情、调仓明细、净值曲线都是匿名可读的。登录后更不容易被风控拦，
        也能读到关注列表。
      </p>

      {/* 方式一: 开浏览器窗口登录, 程序自动取 cookie (v0.3.72, 用户 m41668 第二条) */}
      <div className="mt-3 rounded-btn border border-accent/40 bg-accent/5 p-2.5">
        <div className="flex items-center justify-between gap-2">
          <div className="min-w-0">
            <div className="text-xs font-medium text-foreground">方式一：用浏览器登录（推荐）</div>
            <div className="mt-0.5 text-[10px] leading-relaxed text-secondary">
              弹出独立浏览器窗口，你在里面输密码或扫码登录雪球，程序自动取回登录态。不保存账号密码。
            </div>
          </div>
          {waiting ? (
            <button
              type="button"
              onClick={() => cancelLogin.mutate()}
              disabled={cancelLogin.isPending}
              className="shrink-0 rounded-btn border border-border px-3 py-1.5 text-xs text-secondary hover:bg-elevated disabled:opacity-50"
            >
              关闭窗口
            </button>
          ) : (
            <button
              type="button"
              onClick={() => openLogin.mutate()}
              disabled={openLogin.isPending}
              className="shrink-0 rounded-btn border border-accent/60 bg-accent/10 px-3 py-1.5 text-xs text-accent hover:bg-accent/20 disabled:opacity-50"
            >
              {openLogin.isPending ? '打开中…' : settled ? '重新登录' : '打开登录窗口'}
            </button>
          )}
        </div>

        {/* v0.3.74 (用户 m42323): 明确报「登录成功 / cookie 已取回」, 并给出四步进度。
            原来只把 message 用小字显示, 用户扫码后看到绿点却找不到「成功了」这句话。 */}
        {(waiting || settled || failed) && (
          <ol className="mt-2 space-y-1">
            {LOGIN_STEPS.map((label, i) => {
              const n = login?.step ?? 0
              const done = settled || n > i
              const active = !settled && !failed && n === i
              return (
                <li key={label} className="flex items-center gap-1.5 text-[10px] leading-relaxed">
                  <span
                    className={cn(
                      'inline-flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded-full border text-[8px]',
                      done
                        ? 'border-bear/60 bg-bear/15 text-bear'
                        : active
                          ? 'border-accent/60 bg-accent/15 text-accent'
                          : 'border-border text-muted',
                    )}
                  >
                    {done ? '✓' : i + 1}
                  </span>
                  <span
                    className={cn(
                      done ? 'text-bear' : active ? 'text-accent' : 'text-muted',
                      active && 'font-medium',
                    )}
                  >
                    {label}
                  </span>
                  {active && <span className="text-accent">…</span>}
                </li>
              )
            })}
          </ol>
        )}

        {settled && (
          <div className="mt-2 rounded-btn border border-bear/50 bg-bear/10 px-2 py-1.5">
            <div className="flex items-center gap-1 text-[11px] font-medium text-bear">
              ✓ 登录成功，cookie 已取回并保存
            </div>
            <div className="mt-0.5 font-mono text-[10px] leading-relaxed text-bear/90">
              {login?.cookie_len ?? 0} 字节 · {login?.cookie_brief || '已写入配置'}
              {login?.verified ? ' · 已用需登录接口复核通过' : ''}
            </div>
            <div className="mt-0.5 text-[10px] leading-relaxed text-secondary">
              关掉这个窗口就会按这个登录态去跟单；下方的「方式二」可以不用管。
            </div>
          </div>
        )}

        {(waiting || failed) && !settled && login?.message && (
          <div
            className={cn(
              'mt-1.5 text-[10px] leading-relaxed',
              failed ? 'text-danger' : 'text-accent',
            )}
          >
            {login.message}
          </div>
        )}
        {failed && (
          <div className="mt-1 text-[10px] leading-relaxed text-muted">
            在 NAS 上没有桌面，用不了这个方式；请在本机登录后把下面的 cookie 贴过来。
          </div>
        )}
        {!waiting && !settled && !failed && login?.saved && (
          <div className="mt-1.5 flex items-start justify-between gap-2 text-[10px] leading-relaxed text-muted">
            <span>
              当前配置里已存有一份登录 cookie（{login.saved_len ?? 0} 字节
              {login.saved_keys?.length ? ` · ${login.saved_keys.join(', ')}` : ''}）。要换账号就点「重新登录」。
            </span>
            <button
              type="button"
              onClick={() => forgetLogin.mutate()}
              disabled={forgetLogin.isPending}
              className="shrink-0 rounded-btn border border-border px-2 py-0.5 text-[10px] text-secondary hover:bg-elevated disabled:opacity-50"
              title="清掉浏览器登录态 (profile) 和保存的 cookie，换账号时用"
            >
              {forgetLogin.isPending ? '清理中…' : '忘记登录'}
            </button>
          </div>
        )}
      </div>

      {/* 方式二: 手动贴 cookie */}
      <div className="mt-3 text-xs font-medium text-foreground">方式二：手动贴 cookie</div>
      <ol className="mt-1 list-decimal space-y-0.5 pl-4 text-[11px] leading-relaxed text-muted">
        <li>浏览器登录雪球 → F12 打开开发者工具 → Network 面板</li>
        <li>刷新页面，点任一 xueqiu.com 请求，找到 Request Headers 里的 Cookie</li>
        <li>整段复制粘贴到下面（形如 <span className="font-mono">xq_a_token=…; xqat=…</span>）</li>
      </ol>
      <textarea
        value={value}
        onChange={(e) => onChange(e.target.value)}
        rows={4}
        placeholder="xq_a_token=…; xqat=…"
        className="mt-2 w-full resize-y rounded-btn border border-border bg-surface px-2 py-1.5 font-mono text-[11px] text-foreground outline-none focus:border-accent"
      />
      <div className="mt-3 flex justify-end gap-2">
        <button
          type="button"
          onClick={onCancel}
          className="rounded-btn border border-border px-3 py-1.5 text-sm text-secondary hover:bg-elevated"
        >
          取消
        </button>
        <button
          type="button"
          onClick={onSave}
          disabled={busy || !value.trim()}
          className="rounded-btn border border-accent/60 bg-accent/10 px-3 py-1.5 text-sm text-accent hover:bg-accent/20 disabled:opacity-50"
        >
          {busy ? '保存中…' : '保存'}
        </button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------- 添加目标弹窗

function AddTargetDialog({
  accounts,
  onClose,
  onSaved,
}: {
  accounts: Array<{ id: string; name: string }>
  onClose: () => void
  onSaved: () => void
}) {
  const [userName, setUserName] = useState('')
  const [cubeName, setCubeName] = useState('')
  const [probe, setProbe] = useState<XueqiuProbeResult | null>(null)
  const [picked, setPicked] = useState<XueqiuCubeBrief | null>(null)
  const [account, setAccount] = useState('')
  const [orderType, setOrderType] = useState<'market' | 'next_open'>('market')
  const [dryRun, setDryRun] = useState(true)
  const [minOrder, setMinOrder] = useState('2000')
  const [reserve, setReserve] = useState('2')

  const probeMut = useMutation({
    mutationFn: () =>
      xueqiuApi.probe({
        user_name: userName.trim() || undefined,
        cube_name: !userName.trim() && cubeName.trim() ? cubeName.trim() : undefined,
      }),
    onSuccess: (r) => {
      setProbe(r)
      if (r.cubes.length === 1) setPicked(r.cubes[0])
      if (!r.cubes.length) toast('没找到组合, 换个用户名试试', 'error')
    },
    onError: (e: Error) => toast(e.message),
  })

  const createMut = useMutation({
    mutationFn: () =>
      xueqiuApi.createTarget({
        user_name: userName.trim(),
        cube_symbol: picked?.symbol ?? '',
        cube_name: picked?.name ?? '',
        account,
        order_type: orderType,
        dry_run: dryRun,
        enabled: true,
        min_order_value: Number(minOrder) || 2000,
        cash_reserve_pct: Number(reserve) || 0,
      }),
    onSuccess: () => onSaved(),
    onError: (e: Error) => toast(e.message),
  })

  const cubes = useMemo(() => probe?.cubes ?? [], [probe])
  const canCreate = !!picked && !!account && !createMut.isPending

  return (
    // v0.3.106 (用户 m12445): 组合多/持仓多时弹窗会超过手机视口, 原先是整块不可滚、底部「保存跟随」被挤出屏幕。
    // 改成 flex 列: 头部固定, 中间内容区自己滚, 底部按钮永远可见可点。
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex shrink-0 items-start justify-between">
        <h3 className="text-sm font-medium text-foreground">添加雪球跟随目标</h3>
        <button type="button" onClick={onClose} aria-label="关闭" className="text-muted hover:text-foreground">
          <X className="h-4 w-4" />
        </button>
      </div>

      <div className="mt-3 min-h-0 flex-1 space-y-3 overflow-y-auto pr-1">
        <div>
          <label className="text-[11px] text-secondary" htmlFor="xq-user">
            1. 雪球用户名（要跟随的人）
          </label>
          <div className="mt-1 flex gap-2">
            <input
              id="xq-user"
              value={userName}
              onChange={(e) => setUserName(e.target.value)}
              placeholder="例如：木反玄"
              className="h-8 min-w-0 flex-1 rounded-btn border border-border bg-surface px-2 text-sm text-foreground outline-none focus:border-accent"
            />
            <button
              type="button"
              onClick={() => probeMut.mutate()}
              disabled={probeMut.isPending || (!userName.trim() && !cubeName.trim())}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-btn border border-accent/60 bg-accent/10 px-3 text-sm text-accent hover:bg-accent/20 disabled:opacity-50"
            >
              <Search className="h-3.5 w-3.5" /> {probeMut.isPending ? '查询中…' : '查询组合'}
            </button>
          </div>
          <div className="mt-1 text-[10px] text-muted">
            不知道用户名时，可以直接填组合名（下一步按组合名搜）。
          </div>
          <input
            value={cubeName}
            onChange={(e) => setCubeName(e.target.value)}
            placeholder="或直接填组合名，例如：龙归一"
            className="mt-1.5 h-8 w-full rounded-btn border border-border bg-surface px-2 text-sm text-foreground outline-none focus:border-accent"
          />
        </div>

        {probe?.user && (
          <div className="rounded border border-border bg-surface/60 px-2 py-1.5 text-[11px] text-secondary">
            找到用户 <b className="text-foreground">{probe.user.name}</b>
            <span className="ml-2 text-muted">id {probe.user.id}</span>
            {probe.user.followers != null && <span className="ml-2 text-muted">{probe.user.followers} 粉丝</span>}
          </div>
        )}

        {cubes.length > 0 && (
          <div>
            <div className="text-[11px] text-secondary">2. 选择要跟随的组合</div>
            <div className="mt-1 max-h-52 space-y-1 overflow-auto rounded border border-border bg-surface/40 p-1.5">
              {cubes.map((c) => {
                const active = picked?.symbol === c.symbol
                return (
                  <button
                    key={c.symbol}
                    type="button"
                    onClick={() => setPicked(c)}
                    aria-pressed={active}
                    className={cn(
                      'flex w-full items-center justify-between gap-2 rounded px-2 py-1.5 text-left text-[11px] transition-colors',
                      active ? 'bg-accent/15 text-foreground' : 'text-secondary hover:bg-elevated',
                    )}
                  >
                    <span className="min-w-0 truncate">
                      <span className="text-foreground">{c.name || c.symbol}</span>
                      <span className="ml-2 font-mono text-[10px] text-muted">{c.symbol}</span>
                    </span>
                    {c.last_rb_id != null && (
                      <span className="shrink-0 font-mono text-[10px] text-muted">调仓 {c.last_rb_id}</span>
                    )}
                  </button>
                )
              })}
            </div>
          </div>
        )}

        {probe?.detail && (
          <div className="rounded border border-border bg-surface/60 p-2">
            <div className="flex items-center justify-between text-[11px]">
              <span className="text-secondary">
                当前持仓 <b className="text-foreground">{probe.detail.holdings.length}</b> 只
              </span>
              {probe.detail.last_success_at && (
                <span className="text-muted">最近调仓 {probe.detail.last_success_at.replace('T', ' ')}</span>
              )}
            </div>
            <div className="mt-1 flex flex-wrap gap-1.5">
              {probe.detail.holdings.map((h) => (
                <span
                  key={h.symbol}
                  className="rounded bg-elevated px-1.5 py-0.5 text-[10px] text-secondary"
                  title={h.symbol}
                >
                  {h.name || h.symbol} {h.weight.toFixed(1)}%
                </span>
              ))}
            </div>
            {probe.rebalance && probe.rebalance.trades.length > 0 && (
              <div className="mt-1.5 border-t border-border/60 pt-1.5 text-[10px] text-muted">
                最近一次调仓：
                {probe.rebalance.trades.map((t) => (
                  <span
                    key={t.symbol}
                    className={cn('ml-1.5', t.action === 'buy' ? 'text-danger' : t.action === 'sell' ? 'text-bear' : '')}
                  >
                    {t.action === 'buy' ? '买' : t.action === 'sell' ? '卖' : '持'} {t.name || t.symbol}{' '}
                    {t.prev_weight.toFixed(1)}%→{t.target_weight.toFixed(1)}%
                  </span>
                ))}
              </div>
            )}
          </div>
        )}

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <div>
            <label className="text-[11px] text-secondary" htmlFor="xq-account">
              3. 下单到哪个模拟盘账户
            </label>
            <select
              id="xq-account"
              value={account}
              onChange={(e) => setAccount(e.target.value)}
              className="mt-1 h-8 w-full rounded-btn border border-border bg-surface px-2 text-sm text-foreground outline-none focus:border-accent"
            >
              <option value="">请选择…</option>
              {accounts.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.name}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label className="text-[11px] text-secondary" htmlFor="xq-ordertype">
              4. 下单方式
            </label>
            <select
              id="xq-ordertype"
              value={orderType}
              onChange={(e) => setOrderType(e.target.value as 'market' | 'next_open')}
              className="mt-1 h-8 w-full rounded-btn border border-border bg-surface px-2 text-sm text-foreground outline-none focus:border-accent"
            >
              {ORDER_TYPES.map((o) => (
                <option key={o.value} value={o.value}>
                  {o.label}
                </option>
              ))}
            </select>
            <div className="mt-1 text-[10px] text-muted">
              {ORDER_TYPES.find((o) => o.value === orderType)?.hint}
            </div>
          </div>
          <div>
            <label className="text-[11px] text-secondary" htmlFor="xq-min">
              最小下单金额（元）
            </label>
            <input
              id="xq-min"
              type="number"
              min={0}
              value={minOrder}
              onChange={(e) => setMinOrder(e.target.value)}
              className="mt-1 h-8 w-full rounded-btn border border-border bg-surface px-2 text-right font-mono text-sm text-foreground outline-none focus:border-accent"
            />
            <div className="mt-1 text-[10px] text-muted">小于这个金额的调整直接忽略，避免零碎单</div>
          </div>
          <div>
            <label className="text-[11px] text-secondary" htmlFor="xq-reserve">
              预留现金（%）
            </label>
            <input
              id="xq-reserve"
              type="number"
              min={0}
              max={50}
              value={reserve}
              onChange={(e) => setReserve(e.target.value)}
              className="mt-1 h-8 w-full rounded-btn border border-border bg-surface px-2 text-right font-mono text-sm text-foreground outline-none focus:border-accent"
            />
            <div className="mt-1 text-[10px] text-muted">留一点防手续费/滑点导致资金不足</div>
          </div>
        </div>

        <label className="flex items-center gap-2 rounded border border-border bg-surface/60 px-2 py-1.5">
          <input
            type="checkbox"
            checked={dryRun}
            onChange={(e) => setDryRun(e.target.checked)}
            className="h-3.5 w-3.5 accent-[var(--accent)]"
          />
          <span className="text-[11px] text-secondary">
            先以<b className="text-foreground">演练模式</b>创建（只算不下单，推荐）
          </span>
        </label>
      </div>

      <div className="mt-3 flex shrink-0 justify-end gap-2 border-t border-border/60 pt-3">
        <button
          type="button"
          onClick={onClose}
          className="rounded-btn border border-border px-3 py-1.5 text-sm text-secondary hover:bg-elevated"
        >
          取消
        </button>
        <button
          type="button"
          onClick={() => createMut.mutate()}
          disabled={!canCreate}
          className="inline-flex items-center gap-1.5 rounded-btn border border-accent/60 bg-accent/10 px-3 py-1.5 text-sm text-accent hover:bg-accent/20 disabled:opacity-50"
        >
          <Eraser className="h-3.5 w-3.5" /> {createMut.isPending ? '保存中…' : '保存跟随'}
        </button>
      </div>
    </div>
  )
}
