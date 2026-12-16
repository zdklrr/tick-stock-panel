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

# v0.3.83: 下限 60 → 10 (用户 m46478 / m46516「本机和 nas 要独立, 把偏差修好」,
# 方向是把读取频率加快)。防风控责任下移到 client 的全局请求节流 + 这里的自适应退避。


def test_poll_interval_uses_store_clamp(tmp_path):
    svc = _svc(tmp_path)
    assert svc.poll_interval() == 600
    tmp_path.mkdir(parents=True, exist_ok=True)
    from app.custom.xueqiu_follow import store

    store.save_config(tmp_path, {"interval_seconds": 5})
    assert svc.poll_interval() == store.MIN_INTERVAL_SECONDS


def test_poll_interval_floor_is_ten_seconds(tmp_path):
    from app.custom.xueqiu_follow import store

    assert store.MIN_INTERVAL_SECONDS == 10
    assert store._clamp_interval(1) == 10
    assert store._clamp_interval(15) == 15
    assert store._clamp_interval(999999) == 86400


def test_poll_interval_backoff_grows_then_resets(tmp_path):
    """连续出错时翻倍退避, 一轮成功立刻回到配置值 (v0.3.83)。"""
    from app.custom.xueqiu_follow import store

    svc = _svc(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)
    store.save_config(tmp_path, {"interval_seconds": 10})
    assert svc.poll_interval() == 10
    # 不传 backoff 时永远返回配置值 —— 界面展示「配置的间隔」用它
    svc._fail_streak = 3
    assert svc.poll_interval() == 10
    assert svc.poll_interval(backoff=True) == 80  # 10 * 2^3
    svc._fail_streak = 99  # 超过最大局数也不越界
    assert svc.poll_interval(backoff=True) == routes._MAX_BACKOFF_INTERVAL
    svc._fail_streak = 0
    assert svc.poll_interval(backoff=True) == 10


def test_tick_delay_aligns_to_interval_grid():
    """`_tick_delay` 把下一轮对齐到整 interval 边界, 且不超过一个间隔 (v0.3.83)。"""
    svc = routes.XueqiuFollowService.__new__(routes.XueqiuFollowService)
    delay = svc._tick_delay(10)
    assert 0 < delay <= 10
    assert svc._tick_delay(0) == 0.0


def test_cadence_exposed_in_status(tmp_path):
    """status() 必须给出实际节奏: 配置值 / 退避后值 / 下限 / 上轮耗时 / 下次倒计时。"""
    from app.custom.xueqiu_follow import store

    tmp_path.mkdir(parents=True, exist_ok=True)
    store.save_config(tmp_path, {"interval_seconds": 15, "enabled": False})
    svc = _svc(tmp_path)
    cadence = svc.status()["cadence"]
    assert cadence["configured_seconds"] == 15
    assert cadence["effective_seconds"] == 15
    assert cadence["min_seconds"] == 10
    assert cadence["fail_streak"] == 0
    assert cadence["last_tick_elapsed"] is None
    assert cadence["next_in_seconds"] is None


def test_config_schema_accepts_below_60(tmp_path):
    """PUT /config 的 Pydantic 边界必须跟着 store 走, 不能还写死 60 (v0.3.83 实测回归)。

    真实现场: 界面把间隔调成 15 秒 → 422 `Input should be greater than or equal
    to 60` → 配置根本落不了盘, 用户以为改了其实还是 60 秒。
    """
    from pydantic import ValidationError

    from app.custom.xueqiu_follow import store
    from app.custom.xueqiu_follow.routes import ConfigIn

    assert ConfigIn(interval_seconds=10).interval_seconds == 10
    assert ConfigIn(interval_seconds=15).interval_seconds == 15
    assert ConfigIn(interval_seconds=store.MAX_INTERVAL_SECONDS).interval_seconds == 86400
    for bad in (9, 0, -1, store.MAX_INTERVAL_SECONDS + 1):
        try:
            ConfigIn(interval_seconds=bad)
        except ValidationError:
            continue
        raise AssertionError(f"interval_seconds={bad} 本该被拒")

