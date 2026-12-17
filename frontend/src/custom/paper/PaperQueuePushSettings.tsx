/** 模拟盘涨跌停排队状态变化推送偏好: 账户白名单 + 事件 + 渠道。
 *  数据走 Preferences (复用 QK.preferences / api.preferences), 保存走 api.updatePaperQueuePush。 */
import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Plus, X } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { Modal } from '@/components/Modal'
import { toast } from '@/components/Toast'

interface PaperQueuePushCfg {
  enabled: boolean
  accounts: string[]
  events: string[]
  channels: string[]
}

const DEFAULT_CFG: PaperQueuePushCfg = {
  enabled: false,
  accounts: ['arena_5553191dac'],
  events: ['fill', 'queued', 'queue_filled', 'expired'],
  channels: ['pushplus'],
}

// 事件全集 (顺序即 UI 顺序): 普通成交 / 排队开始 / 排队成交 / 排队作废
const EVENTS: Array<{ key: string; label: string }> = [
  { key: 'fill', label: '普通成交' },
  { key: 'queued', label: '排队开始' },
  { key: 'queue_filled', label: '排队成交' },
  { key: 'expired', label: '排队作废' },
]

// 推送渠道全集 (中文名集中映射, 避免在页面里散落硬编码)
const CHANNELS: Array<{ key: string; label: string }> = [
  { key: 'feishu', label: '飞书' },
  { key: 'wecom', label: '企业微信' },
  { key: 'custom', label: '自定义Webhook' },
  { key: 'email', label: '邮件' },
  { key: 'dingtalk', label: '钉钉' },
  { key: 'telegram', label: 'Telegram' },
  { key: 'pushplus', label: 'PushPlus微信' },
  { key: 'qqbot', label: 'QQ' },
]

function toggle(list: string[], key: string): string[] {
  return list.includes(key) ? list.filter(v => v !== key) : [...list, key]
}

export function PaperQueuePushSettings({ onClose }: { onClose: () => void }) {
  const qc = useQueryClient()
  const prefs = useQuery({ queryKey: QK.preferences, queryFn: api.preferences })
  const saved = prefs.data?.paper_queue_push
  const [enabled, setEnabled] = useState(saved?.enabled ?? DEFAULT_CFG.enabled)
  // accounts 也支持 display name 匹配, 所以是文本框输入, 不绑定账户 id 下拉。
  const [accounts, setAccounts] = useState<string[]>(saved?.accounts ?? DEFAULT_CFG.accounts)
  const [events, setEvents] = useState<string[]>(saved?.events ?? DEFAULT_CFG.events)
  const [channels, setChannels] = useState<string[]>(saved?.channels ?? DEFAULT_CFG.channels)
  const [accountDraft, setAccountDraft] = useState('')

  const m = useMutation({
    mutationFn: () => api.updatePaperQueuePush({ enabled, accounts, events, channels }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: QK.preferences })
      toast('模拟盘排队推送配置已保存', 'success')
      onClose()
    },
  })

  const addAccount = () => {
    const v = accountDraft.trim()
    if (v && !accounts.includes(v)) setAccounts(prev => [...prev, v])
    setAccountDraft('')
  }

  const inputCls = 'rounded-btn border border-border bg-base px-2 py-1 text-xs text-foreground outline-none focus:border-accent/50'

  return (
    <Modal onClose={onClose} labelledBy="paper-queue-push-title">
      <div className="p-5">
        <div className="flex items-center gap-2">
          <Plus className="h-4 w-4 text-accent" />
          <h3 id="paper-queue-push-title" className="text-sm font-semibold text-foreground">
            模拟盘排队推送
          </h3>
        </div>
        <p className="mt-2 text-[11px] leading-relaxed text-muted">
          涨跌停排队状态变化时, 把提醒推送到指定渠道。账户填 id 或名称均可。
        </p>

        <label className="mt-4 flex cursor-pointer items-center justify-between rounded-btn border border-border bg-base px-3 py-2">
          <span className="text-xs text-secondary">启用排队推送</span>
          <input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} className="h-4 w-4 shrink-0" />
        </label>

        <div className="mt-4">
          <div className="text-[11px] text-muted">账户白名单 (id 或名称, 留空表示不限制)</div>
          <div className="mt-2 flex flex-wrap gap-1.5">
            {accounts.map(a => (
              <span key={a} className="flex items-center gap-1 rounded-btn border border-border bg-base px-2 py-1 text-[11px] text-secondary">
                {a}
                <button
                  onClick={() => setAccounts(prev => prev.filter(v => v !== a))}
                  className="text-muted transition-colors hover:text-danger"
                  title="移除"
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            ))}
            {accounts.length === 0 && <span className="text-[11px] text-muted">未指定账户</span>}
          </div>
          <div className="mt-2 flex gap-2">
            <input
              value={accountDraft}
              onChange={e => setAccountDraft(e.target.value)}
              onKeyDown={e => { if (e.key === 'Enter') addAccount() }}
              placeholder="输入账户 id 或名称后回车"
              className={`${inputCls} flex-1`}
            />
            <button
              onClick={addAccount}
              disabled={!accountDraft.trim()}
              className="rounded-btn border border-border px-2.5 py-1 text-xs text-secondary transition-colors hover:border-accent/40 hover:text-accent disabled:opacity-50"
            >
              添加
            </button>
          </div>
        </div>

        <div className="mt-4">
          <div className="text-[11px] text-muted">事件类型</div>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-2">
            {EVENTS.map(ev => (
              <label key={ev.key} className="flex cursor-pointer items-center gap-1.5 text-xs text-secondary">
                <input
                  type="checkbox"
                  checked={events.includes(ev.key)}
                  onChange={() => setEvents(prev => toggle(prev, ev.key))}
                  className="h-3.5 w-3.5"
                />
                {ev.label}
              </label>
            ))}
          </div>
        </div>

        <div className="mt-4">
          <div className="text-[11px] text-muted">推送渠道</div>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-2">
            {CHANNELS.map(ch => (
              <label key={ch.key} className="flex cursor-pointer items-center gap-1.5 text-xs text-secondary">
                <input
                  type="checkbox"
                  checked={channels.includes(ch.key)}
                  onChange={() => setChannels(prev => toggle(prev, ch.key))}
                  className="h-3.5 w-3.5"
                />
                {ch.label}
              </label>
            ))}
          </div>
        </div>

        <div className="mt-5 flex gap-2">
          <button
            onClick={() => m.mutate()}
            disabled={m.isPending}
            className="flex-1 rounded-btn bg-accent py-2 text-sm font-medium text-white transition-opacity hover:bg-accent/90 disabled:opacity-50"
          >
            {m.isPending ? '保存中…' : '保存'}
          </button>
          <button onClick={onClose} className="rounded-btn border border-border px-4 text-sm text-secondary transition-colors hover:bg-elevated hover:text-foreground">
            取消
          </button>
        </div>
      </div>
    </Modal>
  )
}
