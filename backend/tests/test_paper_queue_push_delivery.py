"""模拟盘排队推送链测试: 按账户/事件/渠道过滤 + 事件标题映射 + 盘后共用入口。

不触网: 用同步假 executor 替代投递线程池, monkeypatch 偏好读取与渠道适配器,
断言真正提交到 PushPlus 的 (token, title, body)。
"""
from __future__ import annotations

from app.services import preferences, quote_service, webhook_adapter


class _SyncExecutor:
    """把 submit(fn, *a, **kw) 变成同步调用, 便于断言。"""

    def __init__(self):
        self.count = 0

    def submit(self, fn, *args, **kwargs):
        self.count += 1
        fn(*args, **kwargs)


def _stub_prefs(monkeypatch, cfg, *, pushplus="token-abc", feishu="", wecom="", custom="",
                dingtalk="", telegram_token="", telegram_chat="", qqbot=""):
    monkeypatch.setattr(quote_service, "_WEBHOOK_EXECUTOR", _SyncExecutor())
    monkeypatch.setattr(preferences, "get_paper_queue_push_config", lambda: cfg)
    monkeypatch.setattr(
        preferences, "account_matches_paper_queue_push",
        lambda aid, aname="", cfg=None: bool(aid) and aid in (cfg or {}).get("accounts", []),
    )
    monkeypatch.setattr(preferences, "get_feishu_webhook_url", lambda: feishu)
    monkeypatch.setattr(preferences, "get_wecom_webhook_url", lambda: wecom)
    monkeypatch.setattr(preferences, "get_custom_webhook_url", lambda: custom)
    monkeypatch.setattr(preferences, "get_dingtalk_webhook_url", lambda: dingtalk)
    monkeypatch.setattr(preferences, "get_telegram_bot_token", lambda: telegram_token)
    monkeypatch.setattr(preferences, "get_telegram_chat_id", lambda: telegram_chat)
    monkeypatch.setattr(preferences, "get_pushplus_token", lambda: pushplus)
    monkeypatch.setattr(preferences, "get_qqbot_endpoint", lambda: qqbot)
    monkeypatch.setattr(preferences, "get_qqbot_target_id", lambda: qqbot)


def _ev(account_id, pet, symbol="600519", message="排队", source="paper"):
    return {
        "source": source,
        "account_id": account_id,
        "account_name": "游资·低位补涨",
        "symbol": symbol,
        "message": message,
        "paper_event_type": pet,
    }


def test_filters_by_account_and_event_type(monkeypatch):
    calls = []
    cfg = {
        "enabled": True,
        "accounts": ["arena_5553191dac"],
        "events": ["queued", "expired"],
        "channels": ["pushplus"],
    }
    _stub_prefs(monkeypatch, cfg)
    monkeypatch.setattr(
        webhook_adapter, "send_pushplus",
        lambda tok, title, body: calls.append((tok, title, body)),
    )

    events = [
        _ev("arena_5553191dac", "queued", symbol="600519", message="涨停排队买入中"),
        _ev("arena_5553191dac", "queue_filled", symbol="000001"),  # 事件未勾选
        _ev("other_account", "queued", symbol="600000"),           # 账户不匹配
        _ev("arena_5553191dac", "expired", symbol="300750", message="全天封死未开板"),
    ]
    n = quote_service.push_paper_queue_events(events)

    assert n == 2
    assert [c[1] for c in calls] == ["模拟盘排队提醒", "模拟盘排队作废"]
    assert calls[0][0] == "token-abc"
    assert "600519" in calls[0][2]


def test_disabled_config_delivers_nothing(monkeypatch):
    calls = []
    cfg = {"enabled": False, "accounts": ["arena_5553191dac"],
           "events": ["queued"], "channels": ["pushplus"]}
    _stub_prefs(monkeypatch, cfg)
    monkeypatch.setattr(
        webhook_adapter, "send_pushplus",
        lambda tok, title, body: calls.append((tok, title, body)),
    )
    assert quote_service.push_paper_queue_events([_ev("arena_5553191dac", "queued")]) == 0
    assert calls == []


def test_channel_filter_delivers_only_selected(monkeypatch):
    calls = []
    cfg = {"enabled": True, "accounts": ["arena_5553191dac"],
           "events": ["fill"], "channels": ["feishu"]}
    # 配了 pushplus + feishu, 但只勾 feishu
    _stub_prefs(monkeypatch, cfg, pushplus="token-abc", feishu="https://feishu.example/hook")
    monkeypatch.setattr(
        webhook_adapter, "send_pushplus",
        lambda tok, title, body: calls.append(("pushplus", title, body)),
    )
    monkeypatch.setattr(
        webhook_adapter, "send_feishu",
        lambda url, title, body, secret=None: calls.append(("feishu", title, body)),
    )
    n = quote_service.push_paper_queue_events([_ev("arena_5553191dac", "fill")])
    assert n == 1
    assert [c[0] for c in calls] == ["feishu"]


def test_non_paper_source_bypasses_account_event_filter(monkeypatch):
    """risk 等非 paper 来源沿用旧语义: 不受账户/事件过滤, 但仍受渠道过滤。"""
    calls = []
    cfg = {"enabled": True, "accounts": ["arena_5553191dac"],
           "events": ["queued"], "channels": ["pushplus"]}
    _stub_prefs(monkeypatch, cfg)
    monkeypatch.setattr(
        webhook_adapter, "send_pushplus",
        lambda tok, title, body: calls.append((tok, title, body)),
    )
    risk_ev = dict(_ev("risk_source", "fill", source="risk"), message="风控提示")
    assert quote_service.push_paper_queue_events([risk_ev]) == 1
    assert len(calls) == 1


def test_cfg_argument_reused_without_reread(monkeypatch):
    """传入 cfg 时不再读偏好 (盘中钩子已读一次)。"""
    calls = []
    cfg = {"enabled": True, "accounts": ["a1"], "events": ["fill"], "channels": ["pushplus"]}
    _stub_prefs(monkeypatch, cfg)
    monkeypatch.setattr(
        preferences, "get_paper_queue_push_config",
        lambda: (_ for _ in ()).throw(AssertionError("不应重复读偏好")),
    )
    monkeypatch.setattr(
        webhook_adapter, "send_pushplus",
        lambda tok, title, body: calls.append((tok, title, body)),
    )
    assert quote_service.push_paper_queue_events([_ev("a1", "fill")], cfg=cfg) == 1
    assert len(calls) == 1


def test_instance_method_delegates_to_module_function(monkeypatch):
    seen = []
    monkeypatch.setattr(
        quote_service, "push_paper_queue_events",
        lambda events: seen.append(events) or 3,
    )
    evs = [_ev("arena_5553191dac", "queued")]
    # 复用真实 QuoteService 实例方法无需构造, 直接取未绑定方法以 self=None 调用
    quote_service.QuoteService._maybe_send_paper_webhook(None, evs)
    assert seen == [evs]
