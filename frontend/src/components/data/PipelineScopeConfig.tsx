import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Check, Loader2 } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

type PullKey = 'pipeline_pull_a_share' | 'pipeline_pull_etf' | 'pipeline_pull_index'

interface ScopeItem {
  key: PullKey
  label: string
  desc: string
  defaultOn: boolean
}

const ITEMS: ScopeItem[] = [
  { key: 'pipeline_pull_a_share', label: 'A股', desc: '沪深京 A 股日K(约 5500 只)', defaultOn: true },
  { key: 'pipeline_pull_index', label: '指数', desc: '主要市场指数(默认全量约 600 只)', defaultOn: true },
  { key: 'pipeline_pull_etf', label: 'ETF', desc: '场内交易基金(约 1500 只,首次较慢)', defaultOn: false },
]

export function PipelineScopeConfig() {
  const qc = useQueryClient()
  const prefs = useQuery({ queryKey: QK.preferences, queryFn: api.preferences })

  const updateToggle = useMutation({
    mutationFn: (cfg: Partial<Record<PullKey, boolean>>) => api.updatePipelinePullTypes(cfg),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: QK.preferences })
      qc.invalidateQueries({ queryKey: QK.dataStatus })
    },
  })

  // v0.3.64: 只算不拉开关。开启后三个子项由后端一并落成 false, 且管道完全不发起外部拉取。
  const updateOnlyLocal = useMutation({
    mutationFn: (enabled: boolean) => api.updatePipelinePullOnlyLocal(enabled),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: QK.preferences })
      qc.invalidateQueries({ queryKey: QK.dataStatus })
    },
  })

  const onlyLocal = prefs.data?.pipeline_pull_only_local ?? false
  const busy = updateToggle.isPending || updateOnlyLocal.isPending

  const getValue = (key: PullKey, def: boolean) => prefs.data?.[key] ?? def

  return (
    <div className="space-y-2.5">
      <p className="text-xs text-secondary leading-relaxed">
        勾选盘后管道每次自动拉取的数据类型。仅影响后续同步,已存储的历史数据不受影响。
      </p>

      <label
        className={`flex items-start gap-2.5 rounded-card border px-3 py-2.5 cursor-pointer transition-colors ${
          onlyLocal ? 'border-warning/40 bg-warning/[0.06]' : 'border-border bg-base/30 hover:border-border/70'
        }`}
      >
        <button
          type="button"
          onClick={() => updateOnlyLocal.mutate(!onlyLocal)}
          disabled={busy}
          className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border transition-colors ${
            onlyLocal ? 'bg-warning border-warning' : 'bg-base border-border'
          }`}
          role="checkbox"
          aria-checked={onlyLocal}
        >
          {onlyLocal && <Check className="h-3 w-3 text-white" strokeWidth={3} />}
        </button>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5">
            <span className="text-xs font-medium text-foreground">只算不拉(本实例不联网取数)</span>
          </div>
          <div className="text-[10px] text-muted leading-snug mt-0.5">
            开启后盘后管道<b>完全不发起外部拉取</b>(日K / 指数 / ETF / 除权 / 维表),只用本地已有分区跑
            enriched、情绪周期和模拟盘结算。适用于本实例的数据由另一个实例(如 rsync)供给的场景,
            可避免两个实例抢同一份数据源配额。开启时下面三个勾选项会被自动取消。
          </div>
        </div>
      </label>

      <div className={`space-y-1.5 ${onlyLocal ? 'opacity-50' : ''}`}>
        {ITEMS.map((item) => {
          const on = getValue(item.key, item.defaultOn) && !onlyLocal
          return (
            <div key={item.key}>
              <label
                className={`flex items-start gap-2.5 rounded-card border px-3 py-2.5 transition-colors ${
                  onlyLocal
                    ? 'border-border bg-base/20 cursor-not-allowed'
                    : on
                      ? 'border-accent/40 bg-accent/[0.05] cursor-pointer'
                      : 'border-border bg-base/30 hover:border-border/70 cursor-pointer'
                }`}
              >
                <button
                  type="button"
                  onClick={() => updateToggle.mutate({ [item.key]: !on } as never)}
                  disabled={busy || onlyLocal}
                  className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border transition-colors ${
                    on ? 'bg-accent border-accent' : 'bg-base border-border'
                  }`}
                  role="checkbox"
                  aria-checked={on}
                  title={onlyLocal ? '已开启「只算不拉」, 本实例不拉这些数据' : undefined}
                >
                  {on && <Check className="h-3 w-3 text-white" strokeWidth={3} />}
                </button>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-1.5">
                    <span className="text-xs font-medium text-foreground">{item.label}</span>
                  </div>
                  <div className="text-[10px] text-muted leading-snug mt-0.5">{item.desc}</div>
                </div>
              </label>
            </div>
          )
        })}
      </div>
      {onlyLocal && (
        <div className="text-[10px] text-warning leading-relaxed">
          当前为只算不拉模式: 上面的勾选不生效,行情数据由共享同步提供。关掉这个开关后才会恢复自行拉取。
        </div>
      )}
      {busy && (
        <div className="flex items-center gap-1.5 text-[10px] text-muted">
          <Loader2 className="h-3 w-3 animate-spin" />保存中…
        </div>
      )}
      <div className="text-[10px] text-muted leading-relaxed pt-1">
        数据通道基于免费接口,所有档位均可拉取。
      </div>
    </div>
  )
}
