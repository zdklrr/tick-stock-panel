"""v0.3.54 「情绪周期没更新到今天 → 不买入」闸门 + 开盘加密补算。

用户诉求 (m33052 / m33054 逐字):
    「如果在的时候买入卖出股票, 情绪周期这个因素不是昨天的吗, 会影响准确度的,
      需要想个好办法完善一下逻辑。我想的是 1, 把情绪周期尽可能早点更新,
      2, 等情绪周期更新了模拟盘再生成交易计划。」

口径:
  - `trade_plan.state_freshness(state)` 判断 regime_history 最后一行是不是今天;
  - 计划驱动 (`_try_buy`) 与自动跟单 (`on_rule_events` 买入分支) 都先看它,
    没就绪就这一笔不买、计划留 pending、写中文原因;
  - **卖出永不受影响** (铁律);
  - 完全没有 regime 数据 (state=None) 视为就绪 —— 不能因为没开情绪周期管道
    就把所有买入永久堵死;
  - `require_fresh_state` 可在计划参数里关掉 (回旧行为)。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.market_time import (
    CN_TZ,
    data_refresh_interval_seconds,
    seconds_until_next_refresh,
)
from app.strategy import paper, paper_auto, paper_plans, trade_plan

SYM = "600519.SH"
SYM2 = "000002.SZ"
DAY = date(2026, 11, 13)
PREV = DAY - timedelta(days=1)


# ── 夹具 ────────────────────────────────────────────────
def _write_regime(data_dir: Path, rows: list[dict]) -> None:
    d = data_dir / "regime_history"
    d.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "date": [date.fromisoformat(r["date"]) for r in rows],
            "state": [r["state"] for r in rows],
            "score": [float(r["score"]) for r in rows],
        },
        schema={"date": pl.Date, "state": pl.String, "score": pl.Float64},
    ).write_parquet(d / "part.parquet")


@pytest.fixture(autouse=True)
def _clean_caches(monkeypatch):
    paper_plans._TIMING_CACHE.clear()
    paper_plans.invalidate_radar_cache()
    # `trade_plan.state_freshness` 内部是 `from app.market_time import cn_today`
    # (调用时读属性), 所以只 patch paper/paper_plans 的同名函数不够 —— 这里把
    # 源头也钉到 DAY。否则本文件会随真实日期漂移而整体失败。
    monkeypatch.setattr("app.market_time.cn_today", lambda: DAY)
    yield
    paper_plans._TIMING_CACHE.clear()
    paper_plans.invalidate_radar_cache()


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(paper, "cn_today", lambda: DAY)
    monkeypatch.setattr(paper_plans, "cn_today", lambda: DAY)
    monkeypatch.setattr(paper, "cn_now", lambda: datetime.combine(DAY, time(10, 0), tzinfo=CN_TZ))
    monkeypatch.setattr(
        paper_plans, "cn_now", lambda: datetime.combine(DAY, time(10, 0), tzinfo=CN_TZ)
    )
    monkeypatch.setattr(
        paper_plans, "_radar_coeffs", lambda *a, **kw: {**paper_plans._NEUTRAL_RADAR}
    )
    monkeypatch.setattr(paper_plans, "suggested_exposure_pct", lambda *a, **kw: 100.0)
    paper.create_account(tmp_path, 1_000_000)
    return tmp_path


def _make_plan(tmp_path: Path, **overrides) -> dict:
    payload = {
        "symbol": SYM,
        "name": "贵州茅台",
        "entry_low": 98.0,
        "entry_high": 102.0,
        "stop": 96.0,
        "qty_planned": 1000,
    }
    payload.update(overrides)
    return paper_plans.create_plan(tmp_path, payload)


def _rule(**over) -> dict:
    base = {
        "name": "跟策略", "match_kind": "strategy", "match_id": "strat_1",
        "side": "buy", "size_mode": "fixed_amount", "size_value": 10000,
        "order_type": "market", "cooldown_days": 0, "enabled": True,
    }
    base.update(over)
    return base


def _ev(symbol: str, price: float = 10.0) -> dict:
    return {"source": "strategy", "strategy_id": "strat_1", "symbol": symbol, "price": price}


# ── ① state_freshness 纯函数口径 ─────────────────────────

def test_state_freshness_none_state_is_ready():
    """完全没有情绪周期数据 → 视为就绪 (否则缺表就把买入永久堵死)。"""
    got = trade_plan.state_freshness(None)
    assert got["ready"] is True and got["reason"] is None


def test_state_freshness_today_is_ready():
    got = trade_plan.state_freshness({"date": DAY.isoformat(), "state": "weak"})
    assert got["ready"] is True
    assert got["date"] == DAY.isoformat() and got["today"] == DAY.isoformat()


def test_state_freshness_yesterday_is_stale_with_reason():
    got = trade_plan.state_freshness({"date": PREV.isoformat(), "state": "strong"})
    assert got["ready"] is False
    # 原因要能直接给用户看: 含旧日期、新日期、以及「先不买入」
    assert PREV.isoformat() in got["reason"]
    assert DAY.isoformat() in got["reason"]
    assert "先不买入" in got["reason"]
    assert "09:35" in got["reason"]


def test_state_freshness_accepts_date_object_and_none_date():
    assert trade_plan.state_freshness({"date": DAY})["ready"] is True
    missing = trade_plan.state_freshness({"date": None, "state": "weak"})
    assert missing["ready"] is False and "未知日期" in missing["reason"]


def test_state_freshness_respects_explicit_today():
    got = trade_plan.state_freshness({"date": "2026-11-10"}, today=date(2026, 11, 10))
    assert got["ready"] is True


# ── ② 计划驱动买入路径被闸门挡住 ─────────────────────────

def test_plan_buy_blocked_when_state_is_yesterday(env):
    """情绪周期停在前一天 → 计划这一笔不买, 留 pending 并写原因。"""
    _write_regime(env, [{"date": PREV.isoformat(), "state": "strong", "score": 80.0}])
    _make_plan(env)

    events = paper_plans.evaluate_plans(env, {SYM: 100.0})
    assert events == []
    assert paper.load_orders(env) == []
    got = paper_plans.list_plans(env)[0]
    assert got["status"] == "pending"       # 等数据到了自动触发, 不用重建计划
    assert PREV.isoformat() in (got["last_error"] or "")
    assert "先不买入" in (got["last_error"] or "")


def test_plan_buy_resumes_when_state_catches_up(env):
    """同一份计划: 情绪周期更新到今天后, 下一轮自动买入。"""
    _write_regime(env, [{"date": PREV.isoformat(), "state": "strong", "score": 80.0}])
    plan = _make_plan(env)
    assert paper_plans.evaluate_plans(env, {SYM: 100.0}) == []

    # 把当天的 regime 行补上 (模拟 09:35 补算完成)
    _write_regime(env, [
        {"date": PREV.isoformat(), "state": "strong", "score": 80.0},
        {"date": DAY.isoformat(), "state": "weak", "score": 20.0},
    ])
    events = paper_plans.evaluate_plans(env, {SYM: 100.0})
    assert len(events) == 1 and events[0]["type"] == "plan_buy"
    assert paper_plans.get_plan(env, plan["id"])["status"] == "bought"


def test_plan_buy_not_blocked_when_no_regime_table(env):
    """没开情绪周期管道 (无 regime_history) → 闸门放行, 与旧行为一致。"""
    _make_plan(env)
    events = paper_plans.evaluate_plans(env, {SYM: 100.0})
    assert len(events) == 1 and events[0]["type"] == "plan_buy"


def test_plan_buy_can_opt_out_with_require_fresh_state(env):
    """require_fresh_state=False → 回旧行为 (昨天也算数)。"""
    _write_regime(env, [{"date": PREV.isoformat(), "state": "strong", "score": 80.0}])
    paper_plans.save_cfg(env, {"require_fresh_state": False})
    _make_plan(env)
    events = paper_plans.evaluate_plans(env, {SYM: 100.0})
    assert len(events) == 1 and events[0]["type"] == "plan_buy"


def test_state_gate_never_blocks_plan_sells(env, monkeypatch):
    """铁律: 情绪周期停在前一天时, 止损卖出照样放行、数量不变。"""
    # 先在「就绪」状态下建仓并进入 holding
    _write_regime(env, [{"date": DAY.isoformat(), "state": "strong", "score": 80.0}])
    plan = _make_plan(env)
    paper_plans.evaluate_plans(env, {SYM: 100.0})
    paper.evaluate_intraday(env, {SYM: 100.0})
    paper_plans.evaluate_plans(env, {SYM: 100.0})
    assert paper_plans.get_plan(env, plan["id"])["status"] == "holding"

    # 跨日 T+1, 并把情绪周期退回到「只有前一天」
    monkeypatch.setattr(paper, "cn_today", lambda: DAY + timedelta(days=1))
    monkeypatch.setattr(paper_plans, "cn_today", lambda: DAY + timedelta(days=1))
    paper._materialize(env)

    events = paper_plans.evaluate_plans(env, {SYM: 95.0})   # 跌破止损 96
    assert len(events) == 1 and events[0]["type"] == "plan_sell"
    sells = [o for o in paper.load_orders(env) if o["side"] == "sell"]
    assert len(sells) == 1 and sells[0]["qty"] == 1000


# ── ③ 自动跟单买入路径被闸门挡住 ─────────────────────────

def test_auto_buy_blocked_when_state_is_yesterday(env):
    _write_regime(env, [{"date": PREV.isoformat(), "state": "strong", "score": 80.0}])
    paper_auto.create_auto_rule(env, _rule())
    created = paper_auto.on_rule_events(env, [_ev(SYM, 10.0)])
    assert created == []
    assert paper.load_orders(env) == []


def test_auto_buy_allowed_when_state_is_today(env):
    _write_regime(env, [{"date": DAY.isoformat(), "state": "weak", "score": 20.0}])
    paper_auto.create_auto_rule(env, _rule())
    created = paper_auto.on_rule_events(env, [_ev(SYM, 10.0)])
    assert len(created) == 1 and created[0]["side"] == "buy"


def test_state_gate_never_blocks_auto_sells(env, monkeypatch):
    """铁律: 情绪周期停在前一天时, 自动卖出照样清仓。"""
    monkeypatch.setattr(paper, "cn_today", lambda: PREV)
    paper.create_order(env, SYM, "buy", qty=500, ref_price=10.0)
    paper.evaluate_intraday(env, {SYM: 10.0})
    monkeypatch.setattr(paper, "cn_today", lambda: DAY)
    paper._materialize(env)
    _write_regime(env, [{"date": PREV.isoformat(), "state": "strong", "score": 80.0}])
    paper_auto.create_auto_rule(env, _rule(
        side="sell", size_mode="fixed_amount", size_value=10_000_000.0))

    created = paper_auto.on_rule_events(env, [_ev(SYM, 12.0)])
    assert len(created) == 1 and created[0]["side"] == "sell"


# ── ④ 开盘初期加密补算 (「情绪周期尽可能早点更新」) ─────────

def _cn(h: int, m: int = 0) -> datetime:
    return datetime(2026, 11, 13, h, m, tzinfo=CN_TZ)


def test_opening_burst_uses_one_minute_interval():
    """09:30-09:50 是「等当天 enriched 落盘」的关键窗口 → 1 分钟一次。"""
    assert data_refresh_interval_seconds(_cn(9, 30)) == 60
    assert data_refresh_interval_seconds(_cn(9, 45)) == 60
    assert data_refresh_interval_seconds(_cn(9, 50)) == 60
    # 过了 09:50 回到 3 分钟
    assert data_refresh_interval_seconds(_cn(9, 51)) == 180
    assert data_refresh_interval_seconds(_cn(10, 30)) == 180


def test_next_refresh_before_auction_never_sleeps_past_915():
    """09:09 这一轮跑完绝不能睡 30 分钟 (那样 09:25 打开页面还是昨天的)。"""
    now = _cn(9, 9)
    sleep = seconds_until_next_refresh(now)
    assert 60 <= sleep <= 361
    assert now + timedelta(seconds=sleep) >= _cn(9, 15)


def test_next_refresh_inside_window_uses_interval():
    assert seconds_until_next_refresh(_cn(10, 0)) == 180
    assert seconds_until_next_refresh(_cn(9, 35)) == 60


# ── ⑤ 前端可见性: 生成计划/计划参数都要回报新鲜度 ─────────────

def test_create_plans_reports_state_freshness(env):
    """建计划时同步回报「情绪周期是不是今天的」, 供前端提示「先不买, 等 09:35」。"""
    _write_regime(env, [{"date": PREV.isoformat(), "state": "strong", "score": 80.0}])
    created, state = paper_plans.create_plans_from_rows(
        env,
        [{"symbol": SYM, "name": "贵州茅台", "close": 100.0, "atr_14": 2.0, "low": 97.0}],
        top_n=1,
    )
    fresh = created.state_freshness
    assert len(created) == 1          # 计划照建, 只是先不买
    assert state is not None
    assert fresh["ready"] is False
    assert "先不买入" in fresh["reason"]


def test_create_plans_freshness_ready_when_no_regime(env):
    created, _ = paper_plans.create_plans_from_rows(
        env,
        [{"symbol": SYM, "name": "贵州茅台", "close": 100.0, "atr_14": 2.0, "low": 97.0}],
        top_n=1,
    )
    assert created.state_freshness["ready"] is True
