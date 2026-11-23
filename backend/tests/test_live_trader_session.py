"""锁屏探测器 + 锁屏时 _gui_call 报错误报错。

真机背景 (2026-11-14 06:50): 用户远程时屏幕是锁的, 前台窗口是 LockApp.exe,
`AttachThreadInput` 返回 0, 于是 easytrader 全线报 SetForegroundWindow / 找不到
控件, 用户完全看不出原因是「锁屏」。
"""

from __future__ import annotations

import pytest

from app.custom.live_trader import broker as B
from app.custom.live_trader.broker import BrokerError, LiveBroker


def test_session_locked_returns_bool_on_windows():
    """真实调用: 要么 True/False, 要么 None (查不到), 不能抛。"""
    got = B.session_locked()
    assert got is None or isinstance(got, bool)


def test_gui_call_blocks_when_session_locked(monkeypatch):
    """锁屏时必须直接抛「屏幕锁定」, 且一条 GUI 操作都不许执行。"""
    monkeypatch.setattr(B, "session_locked", lambda: True)
    ran: list[str] = []
    monkeypatch.setattr(B, "dismiss_noise_dialogs", lambda: ran.append("dismiss") or 0)

    broker = LiveBroker()
    broker._user = object()
    with pytest.raises(BrokerError) as info:
        broker._gui_call("读取资金", lambda: ran.append("run") or 1)

    msg = str(info.value)
    assert "锁定" in msg or "锁屏" in msg
    assert "解锁" in msg
    assert ran == []  # 连 dismiss 都不该跑


def test_gui_call_runs_when_session_unlocked(monkeypatch):
    monkeypatch.setattr(B, "session_locked", lambda: False)
    monkeypatch.setattr(B, "dismiss_noise_dialogs", lambda: 0)

    broker = LiveBroker()
    broker._user = object()
    assert broker._gui_call("测试", lambda: 7) == 7


def test_gui_call_ignores_unknown_lock_state(monkeypatch):
    """探测不到 (None) 时不能拦截, 否则非 Windows/老系统全废。"""
    monkeypatch.setattr(B, "session_locked", lambda: None)
    monkeypatch.setattr(B, "dismiss_noise_dialogs", lambda: 0)

    broker = LiveBroker()
    broker._user = object()
    assert broker._gui_call("测试", lambda: 9) == 9
