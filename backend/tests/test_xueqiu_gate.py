"""雪球跟单的时段闸门 (v0.3.67)。

用户 2026-11-19: 「跟单总开关打开后, 不交易的时间应该不去轮询吧...希望能改成
只在交易时段轮询, 收盘后就别再请求雪球接口了, 免得被限流。」

`XueqiuFollowService.session_gate()` 是这套门控的唯一判定点, 这里把它按
「周末 / 盘前 / 午休 / 收盘后 / 节假日 / 盘中」逐一钉住, 并验证
`_next_session_start()` 给出的下次开盘时刻。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from app.custom.xueqiu_follow import routes
from app.market_time import CN_TZ


def _svc(tmp_path):
    return routes.XueqiuFollowService(tmp_path)


def _at(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=CN_TZ)


# ---------------- _next_session_start ----------------


def test_next_session_start_skips_weekend():
    # 2026-11-21 是周六 → 下一个开盘是周一 09:30
    nxt = routes._next_session_start(_at(2026, 11, 21, 10, 0))
    assert nxt.isoformat() == "2026-11-23T09:30:00+08:00"


def test_next_session_start_from_morning_goes_afternoon():
    nxt = routes._next_session_start(_at(2026, 11, 19, 10, 0))
    assert nxt.isoformat() == "2026-11-19T13:00:00+08:00"


def test_next_session_start_after_close_goes_next_morning():
    nxt = routes._next_session_start(_at(2026, 11, 19, 16, 0))
    assert nxt.isoformat() == "2026-11-20T09:30:00+08:00"


# ---------------- session_gate: 不该轮询 ----------------


def test_gate_blocks_weekend(tmp_path):
    gate = _svc(tmp_path).session_gate(_at(2026, 11, 22, 10, 30))  # 周日
    assert gate["active"] is False
    assert gate["reason"] == "周末休市"
    assert 60 <= gate["sleep_seconds"] <= routes._IDLE_MAX_SLEEP


def test_gate_blocks_before_open(tmp_path):
    gate = _svc(tmp_path).session_gate(_at(2026, 11, 19, 9, 0))
    assert gate["active"] is False
    assert gate["reason"] == "非交易时段"


def test_gate_blocks_lunch_break(tmp_path):
    gate = _svc(tmp_path).session_gate(_at(2026, 11, 19, 12, 0))
    assert gate["active"] is False
    assert gate["reason"] == "非交易时段"


def test_gate_blocks_after_close(tmp_path):
    gate = _svc(tmp_path).session_gate(_at(2026, 11, 19, 15, 30))
    assert gate["active"] is False
    assert gate["reason"] == "非交易时段"


def test_gate_sleep_never_exceeds_idle_cap(tmp_path):
    """盘前 5 小时也要按 30 分钟复检一次 —— 节假日探测结论可能随时改变。"""
    gate = _svc(tmp_path).session_gate(_at(2026, 11, 19, 4, 0))
    assert gate["active"] is False
    assert gate["sleep_seconds"] == routes._IDLE_MAX_SLEEP


# ---------------- session_gate: 节假日 ----------------


def test_gate_blocks_holiday_when_calendar_says_closed(tmp_path, monkeypatch):
    """工作日但休市 (春节等) 由交易日探针兜住, 探针判 False 就不轮询。"""
    monkeypatch.setattr(routes.trading_day, "is_trading_day", lambda now=None: False)
    gate = _svc(tmp_path).session_gate(_at(2026, 11, 19, 10, 0))
    assert gate["active"] is False
    assert "休市" in gate["reason"]


def test_gate_allows_when_calendar_is_unknown(tmp_path, monkeypatch):
    """探针返回 None (未知) 时放行 —— 宁可多请求也不漏跟。"""
    monkeypatch.setattr(routes.trading_day, "is_trading_day", lambda now=None: None)
    gate = _svc(tmp_path).session_gate(_at(2026, 11, 19, 10, 0))
    assert gate["active"] is True
    assert gate["sleep_seconds"] == 0


# ---------------- session_gate: 该轮询 ----------------


@pytest.mark.parametrize("hh,mm", [(9, 30), (10, 0), (11, 29), (13, 0), (14, 59)])
def test_gate_active_during_session(tmp_path, monkeypatch, hh, mm):
    monkeypatch.setattr(routes.trading_day, "is_trading_day", lambda now=None: True)
    gate = _svc(tmp_path).session_gate(_at(2026, 11, 19, hh, mm))
    assert gate["active"] is True
    assert gate["reason"] == "交易时段"


# ---------------- poll_interval ----------------


def test_poll_interval_uses_store_clamp(tmp_path):
    svc = _svc(tmp_path)
    assert svc.poll_interval() == 600
    tmp_path.mkdir(parents=True, exist_ok=True)
    from app.custom.xueqiu_follow import store

    store.save_config(tmp_path, {"interval_seconds": 5})
    assert svc.poll_interval() == 60
