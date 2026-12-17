import { useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  Play,
  Plus,
  RefreshCw,
  ShieldAlert,
  Trash2,
  X,
} from 'lucide-react'
import { PageHeader } from '@/components/PageHeader'
import { Modal } from '@/components/Modal'
import { EmptyState } from '@/components/EmptyState'
import { ErrorState } from '@/components/ErrorState'
import { toast } from '@/components/Toast'
import { cn } from '@/lib/cn'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import {
  intradayTApi,
  intradayTKeys,
  type IntradayTAccountRow,
  type IntradayTConfig,
  type IntradayTParams,
  type IntradayTPoolItem,
  type IntradayTRound,
} from './intradayTClient'

function money(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return '—'
  const n = Number(v)
  if (Math.abs(n) >= 10000) return `${(n / 10000).toFixed(2)} 万`
  return n.toFixed(2)
}

function signed(v: number | null | undefined, digits = 2): string {
  if (v == null || Number.isNaN(v)) return '—'
  const n = Number(v)
  return `${n >= 0 ? '+' : ''}${n.toFixed(digits)}`
}

function toneClass(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v) || v === 0) return 'text-secondary'
  return v > 0 ? 'text-danger' : 'text-bear'
}

/** 间隔秒数 → 人话（做T 轮询可能只有几秒） */
function formatInterval(seconds: number | null | undefined): string {
  const n = Number(seconds ?? 0)
  if (!Number.isFinite(n) || n <= 0) return '—'
  if (n < 60) return `${Math.round(n)} 秒`
  if (n % 60 === 0) return `${Math.round(n / 60)} 分钟`
  return `${(n / 60).toFixed(1)} 分钟`
}

const STATUS_LABEL: Record<string, string> = {
  ok: '正常',
  error: '出错',
  idle: '休市待机',
  disabled: '总开关关闭',
  no_account: '未绑定账户',
}

function statusClass(status: string | null | undefined): string {
  // tailwind.config.ts 没有 success 色, 绿色统一用 bear。
  if (status === 'ok') return 'bg-bear/10 text-bear'
  if (status === 'error') return 'bg-danger/10 text-danger'
  return 'bg-elevated text-muted'
}

const KIND_LABEL: Record<string, string> = {
  intraday_t_seed: '建底仓',
  intraday_t_sell: '正T高抛',
  intraday_t_buyback: '低吸回补',
  intraday_t_exit: '离场换股',
  intraday_t_rotate: '到期换股',
  intraday_t_stop: '底仓止损',
  intraday_t_trim: '超限减仓',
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
        {/* 绝对定位元素必须写 left: 否则停在静态位置(居中 18px), 再叠 translate 会溢出轨道 */}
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

function Card({
  title,
  hint,
  right,
  children,
}: {
  title: string
  hint?: string
  right?: React.ReactNode
  children: React.ReactNode
}) {
  return (
    <section className="rounded-lg border border-border bg-surface">
      <div className="flex items-start justify-between gap-3 border-b border-border/60 px-3 py-2.5">
        <div className="min-w-0">
          <h2 className="text-sm font-medium text-foreground">{title}</h2>
          {hint && <p className="mt-0.5 text-[10px] leading-relaxed text-muted">{hint}</p>}
        </div>
        {right}
      </div>
      <div className="px-3 py-2.5">{children}</div>
    </section>
  )
}

/** 参数分组 — 只在这里集中维护「哪些参数可以调」，避免与后端漂移 */
const PARAM_GROUPS: Array<{
  title: string
  rows: Array<{ key: keyof IntradayTParams; label: string; hint: string; step?: number }>
}> = [
  {
    title: '选股（隔夜筛，无前视）',
    rows: [
      { key: 'prev_drop_pct', label: '昨日跌幅达', hint: '昨涨跌幅 ≤ 此值才进池，实证最优 −2%', step: 0.1 },
      { key: 'amount_10min_min', label: '10:00 前成交额 ≥', hint: '单位元；6000 万 = 6e7', step: 1e6 },
      { key: 'pool_size', label: '当日最多操作', hint: '优中选优只做前 N 只 (默认 2)；做T范围仍由持仓决定', step: 1 },
      { key: 'amp_min_pct', label: '振幅下限 %', hint: '20 日平均振幅低于此值不做；实证 3% 起有效', step: 0.5 },
      { key: 'amp_lookback_days', label: '振幅回看天数', hint: '实证 20 日最优（振幅×成交额 秩积降序）', step: 1 },
      { key: 'min_price', label: '股价下限', hint: '排除仙股', step: 0.1 },
      { key: 'max_price', label: '股价上限', hint: '避免一手过重', step: 1 },
    ],
  },
  {
    title: '做T阈值（VWAP 口径）',
    rows: [
      { key: 'sell_above_vwap_pct', label: '高抛线 +', hint: '现价 ≥ 均价×(1+x%) 卖出 T 仓', step: 0.1 },
      { key: 'buy_below_vwap_pct', label: '低吸线 −', hint: '现价 ≤ 均价×(1−x%) 买回', step: 0.1 },
      { key: 't_ratio_pct', label: 'T 仓占比', hint: '占该票市值；实证 30% 月增强约 5.8%', step: 5 },
      { key: 'force_buyback_hm', label: '强制回补时刻', hint: '铁律：到点没低吸也得按价买回', step: 0 },
      { key: 'first_action_hm', label: '最早动作时刻', hint: '此前不动作，等早盘方向确定', step: 0 },
    ],
  },
  {
    title: '换股与风控',
    rows: [
      { key: 'hold_days_max', label: '底仓最多持有', hint: '交易日；到期换股', step: 1 },
      { key: 'stop_loss_pct', label: '止损线', hint: '浮亏到此值离场', step: 0.5 },
      { key: 'take_profit_pct', label: '止盈线', hint: '浮盈到此值离场换股', step: 0.5 },
      { key: 'cash_reserve_pct', label: '留现金', hint: '防手续费与滑点', step: 1 },
      { key: 'min_order_value', label: '最小调仓金额', hint: '小于此金额忽略', step: 500 },
    ],
  },
]

function ParamRow({
  row,
  value,
  disabled,
  onCommit,
}: {
  row: { key: keyof IntradayTParams; label: string; hint: string; step?: number }
  value: string | number | boolean
  disabled?: boolean
  onCommit: (key: keyof IntradayTParams, v: string) => void
}) {
  const [draft, setDraft] = useState(String(value))
  useEffect(() => {
    setDraft(String(value))
  }, [value])
  if (typeof value === 'boolean') {
    return (
      <ToggleRow
        label={row.label}
        hint={row.hint}
        checked={value}
        disabled={disabled}
        onChange={(v) => onCommit(row.key, v ? 'true' : 'false')}
      />
    )
  }
  return (
    <div className="flex items-start justify-between gap-4 border-b border-border/60 py-2 last:border-0">
      <div className="min-w-0">
        <div className="text-sm text-foreground">{row.label}</div>
        <div className="mt-0.5 text-[10px] leading-relaxed text-muted">{row.hint}</div>
      </div>
      <input
        value={draft}
        disabled={disabled}
        inputMode={typeof value === 'number' ? 'decimal' : 'text'}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={() => {
          if (draft !== String(value)) onCommit(row.key, draft)
        }}
        onKeyDown={(e) => {
          if (e.key === 'Enter') {
            e.currentTarget.blur()
          }
        }}
        className="w-24 shrink-0 rounded-md border border-border bg-base px-2 py-1 text-right font-mono text-sm text-foreground outline-none focus:border-accent disabled:opacity-50"
      />
    </div>
  )
}

function PoolTable({ pool }: { pool: IntradayTPoolItem[] }) {
  if (!pool.length) {
    return <div className="py-6 text-center text-[11px] text-muted">今天还没选出标的（10:00 之后第一次成功选股即定型）</div>
  }
  return (
    <div className="overflow-auto">
      <table className="w-full min-w-[520px] border-collapse text-sm">
        <thead>
          <tr className="border-b border-border text-[10px] text-muted">
            <th className="py-1.5 pr-3 text-left font-medium">股票</th>
            <th className="py-1.5 pr-3 text-right font-medium">昨收</th>
            <th className="py-1.5 pr-3 text-right font-medium">昨涨跌</th>
            <th className="py-1.5 pr-3 text-right font-medium">20 日振幅</th>
            <th className="py-1.5 text-right font-medium">10 点前成交额</th>
          </tr>
        </thead>
        <tbody>
          {pool.map((p) => (
            <tr key={p.symbol} className="border-b border-border/40 last:border-0">
              <td className="py-1.5 pr-3">
                <span className="font-mono text-foreground">{p.symbol}</span>
                {p.name && <span className="ml-1.5 text-secondary">{p.name}</span>}
              </td>
              <td className="py-1.5 pr-3 text-right font-mono text-secondary">{p.prev_close.toFixed(2)}</td>
              <td className={cn('py-1.5 pr-3 text-right font-mono', toneClass(p.prev_chg))}>
                {signed(p.prev_chg)}%
              </td>
              <td className="py-1.5 pr-3 text-right font-mono text-secondary">
                {p.amp == null ? '—' : `${p.amp.toFixed(1)}%`}
              </td>
              <td className="py-1.5 text-right font-mono text-secondary">{money(p.amount_10m)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function RoundsTable({ rounds }: { rounds: IntradayTRound[] }) {
  if (!rounds.length) {
    return <div className="py-6 text-center text-[11px] text-muted">今天还没有完成一次「高抛→回补」回转</div>
  }
  const total = rounds.reduce((s, r) => s + Number(r.pnl_amount ?? 0), 0)
  return (
    <div className="overflow-auto">
      <table className="w-full min-w-[560px] border-collapse text-sm">
        <thead>
          <tr className="border-b border-border text-[10px] text-muted">
            <th className="py-1.5 pr-3 text-left font-medium">股票</th>
            <th className="py-1.5 pr-3 text-right font-medium">卖出价</th>
            <th className="py-1.5 pr-3 text-right font-medium">买回价</th>
            <th className="py-1.5 pr-3 text-right font-medium">股数</th>
            <th className="py-1.5 pr-3 text-right font-medium">回转收益</th>
            <th className="py-1.5 text-right font-medium">金额</th>
          </tr>
        </thead>
        <tbody>
          {rounds
            .slice()
            .reverse()
            .map((r, i) => (
              <tr key={`${r.symbol}-${r.ts ?? i}`} className="border-b border-border/40 last:border-0">
                <td className="py-1.5 pr-3 font-mono text-foreground">{r.symbol}</td>
                <td className="py-1.5 pr-3 text-right font-mono text-secondary">{r.sell_px?.toFixed(2)}</td>
                <td className="py-1.5 pr-3 text-right font-mono text-secondary">{r.buy_px?.toFixed(2)}</td>
                <td className="py-1.5 pr-3 text-right font-mono text-secondary">
                  {(r.qty ?? 0).toLocaleString('zh-CN')}
                </td>
                <td className={cn('py-1.5 pr-3 text-right font-mono', toneClass(r.pnl_pct))}>
                  {signed(r.pnl_pct)}%
                </td>
                <td className={cn('py-1.5 text-right font-mono', toneClass(r.pnl_amount))}>
                  {money(r.pnl_amount)}
                </td>
              </tr>
            ))}
        </tbody>
        <tfoot>
          <tr className="border-t border-border text-[11px] text-muted">
            <td className="pt-1.5" colSpan={5}>
              共 {rounds.length} 次回转
            </td>
            <td className={cn('pt-1.5 text-right font-mono', toneClass(total))}>{money(total)}</td>
          </tr>
        </tfoot>
      </table>
    </div>
  )
}

export function IntradayT() {
  const qc = useQueryClient()
  const statusQ = useQuery({
    queryKey: intradayTKeys.status,
    queryFn: intradayTApi.status,
    refetchInterval: 15_000,
    retry: false,
  })
  const accountsQ = useQuery({ queryKey: QK.paperAccounts, queryFn: api.paperAccounts, retry: false })

  const cfg: IntradayTConfig | undefined = statusQ.data?.config
  const state = statusQ.data?.state
  const rows: IntradayTAccountRow[] = statusQ.data?.accounts ?? []
  const gate = statusQ.data?.gate
  const allAccounts = accountsQ.data?.accounts ?? []

  const [intervalDraft, setIntervalDraft] = useState('30')
  useEffect(() => {
    if (cfg) setIntervalDraft(String(cfg.interval_seconds))
  }, [cfg?.interval_seconds])

  const [paramsOpen, setParamsOpen] = useState(false)
  const [addOpen, setAddOpen] = useState(false)
  const [newName, setNewName] = useState('')
  const [newCash, setNewCash] = useState('1000000')

  /** 未绑定的账户候选（排除已经绑过的） */
  const bindable = useMemo(
    () => allAccounts.filter((a) => !(cfg?.accounts ?? []).includes(a.id)),
    [allAccounts, cfg?.accounts],
  )

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: intradayTKeys.status })
    qc.invalidateQueries({ queryKey: QK.paperAccounts })
  }

  const patchCfg = useMutation({
    mutationFn: (p: Partial<Pick<IntradayTConfig, 'enabled' | 'dry_run' | 'interval_seconds' | 'accounts'>>) =>
      intradayTApi.config(p),
    onSuccess: () => {
      invalidate()
      toast('做T配置已保存', 'success')
    },
    onError: (e: Error) => toast(e.message),
  })

  const patchParams = useMutation({
    mutationFn: (p: Partial<IntradayTParams>) => intradayTApi.params(p),
    onSuccess: () => {
      invalidate()
      toast('参数已保存', 'success')
    },
    onError: (e: Error) => toast(e.message),
  })

  const runNow = useMutation({
    mutationFn: () => intradayTApi.run(true),
    onSuccess: (s) => {
      invalidate()
      toast(s.last_message || '已跑一轮', s.last_status === 'error' ? 'error' : 'success')
    },
    onError: (e: Error) => toast(e.message),
  })

  const createAcc = useMutation({
    mutationFn: () =>
      intradayTApi.createAccount({
        name: newName.trim() || undefined,
        initial_cash: Number(newCash) || 1_000_000,
        bind: true,
      }),
    onSuccess: (r) => {
      invalidate()
      setAddOpen(false)
      setNewName('')
      toast(`已新建并绑定账户「${r.account.name}」`, 'success')
    },
    onError: (e: Error) => toast(e.message),
  })

  const unbind = useMutation({
    mutationFn: (id: string) => intradayTApi.unbindAccount(id),
    onSuccess: () => {
      invalidate()
      toast('已解绑（账户本身没删，需要删除请到模拟盘页面操作）', 'success')
    },
    onError: (e: Error) => toast(e.message),
  })

  const commitParam = (key: keyof IntradayTParams, raw: string) => {
    const current = cfg?.params?.[key]
    let value: number | string | boolean
    if (typeof current === 'boolean') {
      value = raw === 'true'
    } else if (typeof current === 'number') {
      const n = Number(raw)
      if (!Number.isFinite(n)) {
        toast('请输入数字', 'error')
        return
      }
      value = n
    } else {
      value = raw.trim()
    }
    patchParams.mutate({ [key]: value } as Partial<IntradayTParams>)
  }

  const pool = state?.pool ?? []
  const rounds = state?.rounds ?? []
  const actions = state?.last_actions ?? []
  const busy = patchCfg.isPending || patchParams.isPending

  return (
    <div className="flex h-full flex-col">
      <PageHeader
        title="做T增强"
        subtitle="独立策略 · 只操作下面绑定的专用模拟账户 · 不改任何既有策略与既有账户"
        right={
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => runNow.mutate()}
              disabled={runNow.isPending}
              title="忽略交易时段闸门, 立刻按当前行情跑一轮（收盘后验证用）"
              className="inline-flex items-center gap-1.5 rounded-md border border-accent/60 bg-accent/10 px-3 py-1.5 text-sm text-accent hover:bg-accent/20 disabled:opacity-50"
            >
              <Play className="h-3.5 w-3.5" /> {runNow.isPending ? '执行中…' : '立即跑一轮'}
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
            title="做T扩展未就绪"
            hint={(statusQ.error as Error)?.message}
            retrying={statusQ.isFetching}
            onRetry={() => statusQ.refetch()}
          />
        ) : (
          <div className="mx-auto max-w-6xl space-y-4">
            {/* 横幅 */}
            {cfg?.enabled && !cfg.dry_run && (
              <div className="flex items-start gap-2 rounded-lg border border-warning/40 bg-warning/10 px-3 py-2.5">
                <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-warning" />
                <div className="text-[11px] leading-relaxed text-warning">
                  <b>做T已开启并会真实下单到绑定的模拟账户。</b>
                  每 <span className="font-mono">{formatInterval(cfg.interval_seconds)}</span> 跑一轮（仅交易时段），
                  高抛后必须在 <span className="font-mono">{String(cfg.params.force_buyback_hm)}</span> 前买回，
                  否则等于减仓。想先看效果就把下面的「演练模式」打开。
                </div>
              </div>
            )}
            {cfg?.dry_run && (
              <div className="flex items-start gap-2 rounded-lg border border-border bg-elevated/40 px-3 py-2.5">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-muted" />
                <div className="text-[11px] leading-relaxed text-secondary">
                  <b>演练模式。</b>选股、阈值判定与下单计划都会完整算一遍并显示在「本轮动作」里，但不会真正下单。
                </div>
              </div>
            )}

            {/* 运行状态 */}
            <Card
              title="运行状态"
              hint="做T 是独立策略，只作用于下方绑定的账户"
              right={
                <span
                  className={cn(
                    'rounded px-1.5 py-0.5 text-[10px] font-medium',
                    statusClass(state?.last_status),
                  )}
                >
                  {STATUS_LABEL[String(state?.last_status ?? '')] ?? state?.last_status ?? '—'}
                </span>
              }
            >
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                <div>
                  <div className="text-[10px] text-muted">上次跑</div>
                  <div className="mt-0.5 font-mono text-sm text-foreground">
                    {state?.last_tick_at ? state.last_tick_at.slice(11, 19) : '—'}
                  </div>
                </div>
                <div>
                  <div className="text-[10px] text-muted">时段</div>
                  <div className={cn('mt-0.5 text-sm', gate?.active ? 'text-bear' : 'text-muted')}>
                    {gate?.active ? '交易时段' : (gate?.reason ?? '—')}
                  </div>
                </div>
                <div>
                  <div className="text-[10px] text-muted">今日池</div>
                  <div className="mt-0.5 font-mono text-sm text-foreground">{pool.length} 只</div>
                </div>
                <div>
                  <div className="text-[10px] text-muted">今日回转</div>
                  <div className="mt-0.5 font-mono text-sm text-foreground">{rounds.length} 次</div>
                </div>
              </div>
              {state?.last_message && (
                <div className="mt-2 rounded border border-border/60 bg-elevated/40 px-2 py-1.5 text-[10px] leading-relaxed text-secondary">
                  {state.last_message}
                </div>
              )}
              {state?.halt_reason && (
                <div className="mt-2 rounded border border-warning/40 bg-warning/10 px-2 py-1.5 text-[10px] leading-relaxed text-warning">
                  已暂停：{state.halt_reason}
                </div>
              )}
              {!!actions.length && (
                <div className="mt-3 space-y-1">
                  <div className="text-[10px] text-muted">本轮动作</div>
                  {actions.slice(-10).reverse().map((a, i) => (
                    <div
                      key={`${a.symbol}-${a.kind}-${i}`}
                      className="flex flex-wrap items-center gap-x-2 gap-y-0.5 rounded border border-border/50 px-2 py-1 text-[11px]"
                    >
                      <span className={cn('font-mono', a.side === 'sell' ? 'text-bear' : 'text-danger')}>
                        {a.side === 'sell' ? '卖' : '买'}
                      </span>
                      <span className="font-mono text-foreground">{a.symbol}</span>
                      {a.name && <span className="text-secondary">{a.name}</span>}
                      <span className="font-mono text-secondary">{a.qty.toLocaleString('zh-CN')} 股</span>
                      <span className="rounded bg-elevated px-1 py-0.5 text-[10px] text-muted">
                        {KIND_LABEL[a.kind] ?? a.kind}
                      </span>
                      {a.dry_run && <span className="text-[10px] text-warning">演练</span>}
                      {a.error && <span className="text-[10px] text-danger">失败：{a.error}</span>}
                      <span className="min-w-0 flex-1 truncate text-[10px] text-muted" title={a.reason}>
                        {a.reason}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </Card>

            {/* 开关与账户 */}
            <Card title="开关与账户" hint="总开关关掉后后台完全不轮询；账户列表为空时不会动任何账户">
              <ToggleRow
                label="总开关"
                hint="打开后按下方间隔在交易时段轮询行情并执行做T"
                checked={!!cfg?.enabled}
                disabled={busy}
                onChange={(v) => patchCfg.mutate({ enabled: v })}
              />
              <ToggleRow
                label="演练模式"
                hint="只算不下单。确认选股与阈值都正常后再关掉"
                checked={cfg?.dry_run !== false}
                disabled={busy}
                onChange={(v) => patchCfg.mutate({ dry_run: v })}
              />
              <div className="flex items-start justify-between gap-4 border-b border-border/60 py-2.5">
                <div className="min-w-0">
                  <div className="text-sm text-foreground">轮询间隔</div>
                  <div className="mt-0.5 text-[10px] leading-relaxed text-muted">
                    做T 需要比日线策略密得多；后端限制 5 秒 ~ 1 小时
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  <input
                    value={intervalDraft}
                    disabled={busy}
                    inputMode="numeric"
                    onChange={(e) => setIntervalDraft(e.target.value)}
                    onBlur={() => {
                      const n = Number(intervalDraft)
                      if (Number.isFinite(n) && n !== cfg?.interval_seconds) {
                        patchCfg.mutate({ interval_seconds: Math.round(n) })
                      }
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') e.currentTarget.blur()
                    }}
                    className="w-20 rounded-md border border-border bg-base px-2 py-1 text-right font-mono text-sm text-foreground outline-none focus:border-accent disabled:opacity-50"
                  />
                  <span className="text-[10px] text-muted">秒</span>
                </div>
              </div>
              <div className="pt-2.5">
                <div className="mb-1.5 flex items-center justify-between">
                  <div className="text-sm text-foreground">绑定账户</div>
                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      onClick={() => setAddOpen(true)}
                      className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-[11px] text-secondary hover:bg-elevated"
                    >
                      <Plus className="h-3 w-3" /> 新建专用账户
                    </button>
                  </div>
                </div>
                <div className="mb-2 text-[10px] leading-relaxed text-muted">
                  只操作这里列出的账户。建议用「做T-」前缀单独建账户测试，不要用跑其它策略的账户。
                </div>
                {!rows.length ? (
                  <div className="rounded border border-dashed border-border px-3 py-4 text-center text-[11px] text-muted">
                    还没有绑定任何账户 —— 点上面的「新建专用账户」，或从下面已存在的账户里选一个绑定
                  </div>
                ) : (
                  <div className="space-y-1.5">
                    {rows.map((a) => (
                      <div
                        key={a.id}
                        className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded border border-border/60 px-2 py-1.5 text-[11px]"
                      >
                        <span className="text-sm text-foreground">{a.name || a.id}</span>
                        <span className="font-mono text-muted">{a.id}</span>
                        {a.missing ? (
                          <span className="text-danger">账户不存在</span>
                        ) : (
                          <>
                            <span className="font-mono text-secondary">总资产 {money(a.total)}</span>
                            <span className={cn('font-mono', toneClass(a.total_pnl))}>
                              累计 {money(a.total_pnl)}
                            </span>
                            <span className={cn('font-mono', toneClass(a.day_pnl))}>
                              今日 {money(a.day_pnl)}
                            </span>
                            <span className="text-muted">{a.positions ?? 0} 只持仓</span>
                          </>
                        )}
                        <button
                          type="button"
                          onClick={() => unbind.mutate(a.id)}
                          disabled={unbind.isPending}
                          title="只解绑，不删除账户"
                          className="ml-auto inline-flex items-center gap-1 rounded border border-border px-1.5 py-0.5 text-[10px] text-muted hover:border-danger/50 hover:text-danger disabled:opacity-50"
                        >
                          <Trash2 className="h-3 w-3" /> 解绑
                        </button>
                      </div>
                    ))}
                  </div>
                )}
                {!!bindable.length && (
                  <div className="mt-2">
                    <div className="mb-1 text-[10px] text-muted">从现有账户绑定：</div>
                    <div className="flex flex-wrap gap-1.5">
                      {bindable.slice(0, 20).map((a) => (
                        <button
                          key={a.id}
                          type="button"
                          disabled={busy}
                          onClick={() => patchCfg.mutate({ accounts: [...(cfg?.accounts ?? []), a.id] })}
                          className="rounded border border-border px-2 py-0.5 text-[10px] text-secondary hover:border-accent/60 hover:text-accent disabled:opacity-50"
                        >
                          {a.name || a.id}
                        </button>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            </Card>

            {/* 今日池 */}
            <Card title="今日做T池" hint="昨日跌幅达标 + 10:00 前成交额达标 + 价格带/板块过滤，10:00 后第一次成功即定型">
              <PoolTable pool={pool} />
            </Card>

            {/* 回转记录 */}
            <Card title="今日回转记录" hint="一次完整的「高抛 → 回补」记为一次回转；14:55 强制回补也会计入">
              <RoundsTable rounds={rounds} />
            </Card>

            {/* 参数 */}
            <Card
              title="策略参数"
              hint="全部可调，后续可按指令优化；改完立刻生效，下一轮就用新值"
              right={
                <button
                  type="button"
                  onClick={() => setParamsOpen((v) => !v)}
                  className="inline-flex items-center gap-1 rounded border border-border px-2 py-1 text-[11px] text-secondary hover:bg-elevated"
                >
                  {paramsOpen ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
                  {paramsOpen ? '收起' : '展开'}
                </button>
              }
            >
              {!paramsOpen ? (
                <div className="text-[11px] leading-relaxed text-muted">
                  当前：昨跌 ≤ {String(cfg?.params.prev_drop_pct ?? '—')}% · 高抛 +
                  {String(cfg?.params.sell_above_vwap_pct ?? '—')}% · 低吸 −
                  {String(cfg?.params.buy_below_vwap_pct ?? '—')}% · T 仓{' '}
                  {String(cfg?.params.t_ratio_pct ?? '—')}% ·{' '}
                  {String(cfg?.params.force_buyback_hm ?? '—')} 强制回补
                </div>
              ) : (
                <div className="space-y-4">
                  {PARAM_GROUPS.map((g) => (
                    <div key={g.title}>
                      <div className="mb-1 text-[10px] font-medium uppercase tracking-wide text-muted">
                        {g.title}
                      </div>
                      {g.rows.map((row) => (
                        <ParamRow
                          key={String(row.key)}
                          row={row}
                          value={(cfg?.params?.[row.key] ?? '') as string | number | boolean}
                          disabled={busy}
                          onCommit={commitParam}
                        />
                      ))}
                    </div>
                  ))}
                  <div className="flex flex-wrap gap-2 pt-1">
                    <button
                      type="button"
                      onClick={() =>
                        patchParams.mutate({
                          exclude_st: true,
                          exclude_bj: true,
                        } as Partial<IntradayTParams>)
                      }
                      className="rounded-md border border-border px-2 py-1 text-[11px] text-secondary hover:bg-elevated"
                    >
                      恢复排除 ST / 北交所
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        if (window.confirm('重置策略参数为默认值？（不影响账户与今日状态）')) {
                          intradayTApi
                            .reset('config')
                            .then(() => {
                              invalidate()
                              toast('参数已重置为默认', 'success')
                            })
                            .catch((e: Error) => toast(e.message))
                        }
                      }}
                      className="rounded-md border border-border px-2 py-1 text-[11px] text-secondary hover:bg-elevated"
                    >
                      重置为默认参数
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        if (window.confirm('清空今日选股池与回转记录？已下的单不会撤。')) {
                          intradayTApi
                            .reset('state')
                            .then(() => {
                              invalidate()
                              toast('今日状态已清空', 'success')
                            })
                            .catch((e: Error) => toast(e.message))
                        }
                      }}
                      className="rounded-md border border-border px-2 py-1 text-[11px] text-muted hover:border-danger/50 hover:text-danger"
                    >
                      清空今日状态
                    </button>
                  </div>
                </div>
              )}
            </Card>

            {/* 说明 */}
            <Card title="这套规则怎么来的" hint="实证依据，改参数前建议先看一眼">
              <ul className="space-y-1 text-[11px] leading-relaxed text-secondary">
                <li>· 只做<b>正T（先卖后买）</b>：反T 实测 9 天样本月化 −34%、胜率 34%、0 天正日。</li>
                <li>
                  · 收益来自<b>日内波动</b>而非猜方向：昨跌 ≥2% 的票「开→最高」+5.67%，而「开→收」与大盘几乎无差。
                </li>
                <li>
                  · 阈值对称（0.8%/0.8%）月化 +20.5%、不对称（0.5%/1.0%）+19.7% 但胜率更高，所以默认走不对称。
                </li>
                <li>
                  · <b>底仓本身是亏钱的</b>（263 天样本：昨跌≥2% 池持有 20 日 −3.3%，多头过滤后 −5.4%），
                  所以必须靠 <b>止损 / 持有上限 / 换股</b> 控制底仓风险，T 增强是唯一的正期望来源。
                </li>
                <li>
                  · 样本只有 9 个交易日的分钟数据，滑点最敏感（10bp→+0.95%，20bp→−3.34%），
                  实盘先用演练模式观察几天再关。
                </li>
              </ul>
            </Card>
          </div>
        )}
      </div>

      {addOpen && (
        <Modal onClose={() => setAddOpen(false)} ariaLabel="新建做T专用模拟账户">
          <div className="space-y-3">
            <div className="text-sm font-medium text-foreground">新建做T专用模拟账户</div>
            <div>
              <label className="text-[11px] text-muted">账户名</label>
              <input
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                placeholder="例如 做T-测试1（留空自动命名）"
                className="mt-1 w-full rounded-md border border-border bg-base px-2 py-1.5 text-sm text-foreground outline-none focus:border-accent"
              />
              <div className="mt-1 text-[10px] text-muted">会自动加「做T-」前缀，方便在账户列表里认出来</div>
            </div>
            <div>
              <label className="text-[11px] text-muted">初始资金</label>
              <input
                value={newCash}
                inputMode="decimal"
                onChange={(e) => setNewCash(e.target.value)}
                className="mt-1 w-full rounded-md border border-border bg-base px-2 py-1.5 font-mono text-sm text-foreground outline-none focus:border-accent"
              />
            </div>
            <div className="rounded border border-border/60 bg-elevated/40 px-2 py-1.5 text-[10px] leading-relaxed text-secondary">
              新建的账户是全新的，不会影响你现有的任何模拟账户与策略。
            </div>
            <div className="flex justify-end gap-2 pt-1">
              <button
                type="button"
                onClick={() => setAddOpen(false)}
                className="inline-flex items-center gap-1 rounded-md border border-border px-3 py-1.5 text-sm text-secondary hover:bg-elevated"
              >
                <X className="h-3.5 w-3.5" /> 取消
              </button>
              <button
                type="button"
                onClick={() => createAcc.mutate()}
                disabled={createAcc.isPending}
                className="inline-flex items-center gap-1 rounded-md border border-accent/60 bg-accent/10 px-3 py-1.5 text-sm text-accent hover:bg-accent/20 disabled:opacity-50"
              >
                <Plus className="h-3.5 w-3.5" /> {createAcc.isPending ? '创建中…' : '创建并绑定'}
              </button>
            </div>
          </div>
        </Modal>
      )}

      {/* 空态兜底：查询成功但两天都没数据时也不至于一片空白 */}
      {!statusQ.isLoading && !statusQ.isError && !cfg && (
        <EmptyState title="做T扩展还没返回配置" hint="稍后再刷新，或检查后端日志里是否有 intraday_t 的报错" />
      )}
    </div>
  )
}
