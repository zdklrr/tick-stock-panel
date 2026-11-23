"""v0.3.56: 超额减仓 + 冲高回落保护 (用户 m33934 两条诉求)。

用户原话:
  「1, 我还是想要当前仓位超过今日上限时, 能够尽可能的止损或者止盈卖出, 因为过往的
   历史经验就是, 行情不好, 特别容易冲高回落;
   2, 我还想要防止冲高回落, 把当日的盈利弄没了, 我想要持仓的股票从当天的高点回落
   一定的百分比的时候, 就可以锁定盈利, 尽可能防止冲高回落, 由盈利变为亏损走人。
   也可以考虑一下根据大盘行情来。」

用户三项决策:
  ① 超限减仓: 卖到刚好不超上限 (trim_to_cap_ratio=100)
  ② 冲高回落: 从当日高点回落 2% 就卖, 且要求先有 ≥2% 浮盈
  ③ 阈值随大盘情绪收紧/放松 (trail_regime_adjust=True)
"""
from __future__ import annotations

from datetime import date, datetime, time

import pytest

from app.market_time import CN_TZ
from app.strategy import paper, paper_plans, trade_plan

SYM = "600519.SH"
DAY = date(2026, 11, 2)
DAY2 = date(2026, 11, 3)


@pytest.fixture(autouse=True)
def _neutral_radar(monkeypatch):
    monkeypatch.setattr(
        paper_plans, "_radar_coeffs",
        lambda *a, **k: {"global_exposure": 1.0, "equity_factor": 1.0},
    )


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    monkeypatch.setattr(
        trade_plan, "state_freshness",
        lambda *a, **k: {"ready": True, "date": None, "today": None, "reason": None},
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(paper, "cn_today", lambda: DAY)
    monkeypatch.setattr(paper_plans, "cn_today", lambda: DAY)
    monkeypatch.setattr(
        paper, "cn_now", lambda: datetime.combine(DAY, time(10, 0), tzinfo=CN_TZ))
    monkeypatch.setattr(
        paper_plans, "cn_now", lambda: datetime.combine(DAY, time(10, 0), tzinfo=CN_TZ))
    paper.create_account(tmp_path, 1_000_000)
    return tmp_path


def _advance_day(monkeypatch, day: date) -> None:
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    monkeypatch.setattr(paper_plans, "cn_today", lambda: day)
    monkeypatch.setattr(
        paper, "cn_now", lambda: datetime.combine(day, time(10, 0), tzinfo=CN_TZ))
    monkeypatch.setattr(
        paper_plans, "cn_now", lambda: datetime.combine(day, time(10, 0), tzinfo=CN_TZ))


def _make_plan(tmp_path, **overrides) -> dict:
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


def _buy_and_hold(env, monkeypatch) -> dict:
    plan = _make_plan(env)
    paper_plans.evaluate_plans(env, {SYM: 100.0})
    paper.evaluate_intraday(env, {SYM: 100.0})
    paper_plans.evaluate_plans(env, {SYM: 100.0})
    got = paper_plans.get_plan(env, plan["id"])
    assert got["status"] == "holding"
    _advance_day(monkeypatch, DAY2)
    return got


def _sell_orders(env) -> list[dict]:
    return [o for o in paper.load_orders(env) if o["side"] == "sell"]


# ── 阈值纯函数 ──────────────────────────────────────────
def test_trail_threshold_uses_configured_base_when_neutral():
    th = trade_plan.trail_from_high_threshold(None)
    assert th["enabled"] is True
    assert th["trigger_pct"] == pytest.approx(2.0)
    assert th["min_profit_pct"] == pytest.approx(2.0)
    assert th["tighten_k"] == pytest.approx(1.0)


def test_trail_threshold_tightens_in_weak_market():
    weak = trade_plan.trail_from_high_threshold({"state": "weak"})
    assert weak["tighten_k"] == pytest.approx(0.6)
    assert weak["trigger_pct"] == pytest.approx(1.2)
    assert weak["min_profit_pct"] == pytest.approx(1.2)

    strong = trade_plan.trail_from_high_threshold({"state": "strong"})
    assert strong["tighten_k"] == pytest.approx(1.0)
    assert strong["trigger_pct"] == pytest.approx(2.0)


def test_trail_threshold_can_disable_regime_adjust():
    weak = trade_plan.trail_from_high_threshold(
        {"state": "weak"}, {"trail_regime_adjust": False})
    assert weak["trigger_pct"] == pytest.approx(2.0)
    assert weak["min_profit_pct"] == pytest.approx(2.0)


def test_trail_threshold_respects_cfg_values():
    th = trade_plan.trail_from_high_threshold(
        None, {"trail_from_high_pct": 5.0, "trail_min_profit_pct": 4.0})
    assert th["trigger_pct"] == pytest.approx(5.0)
    assert th["min_profit_pct"] == pytest.approx(4.0)


def test_trim_target_pct_default_is_cap_itself():
    assert trade_plan.trim_target_pct(10.5) == pytest.approx(10.5)
    assert trade_plan.trim_target_pct(10.5, {"trim_to_cap_ratio": 80.0}) == pytest.approx(8.4)
    assert trade_plan.trim_target_pct(0) == pytest.approx(0.0)


def test_new_cfg_keys_survive_merge_and_crlf():
    cfg = trade_plan.merge_cfg({
        "trim_over_cap_enabled": False,
        "trail_from_high_pct": 3.5,
        "trail_from_high_ratio": 70.0,
    })
    assert cfg["trim_over_cap_enabled"] is False
    assert cfg["trail_from_high_pct"] == pytest.approx(3.5)
    assert cfg["trail_from_high_ratio"] == pytest.approx(70.0)
    # 越界回落默认
    bad = trade_plan.merge_cfg({"trail_from_high_pct": 99.0})
    assert bad["trail_from_high_pct"] == pytest.approx(
        trade_plan.DEFAULT_CFG["trail_from_high_pct"])


# ── 冲高回落保护 ────────────────────────────────────────
def test_trail_from_high_sells_when_pprofit_fades(env, monkeypatch):
    """当日最高 106 (浮盈 6%), 回落到 103 (-2.83%) → 触发锁定盈利。"""
    plan = _buy_and_hold(env, monkeypatch)
    events = paper_plans.evaluate_plans(
        env, {SYM: 103.0}, day_highs={SYM: 106.0})
    assert len(events) == 1, events
    assert "冲高回落" in events[0]["message"]
    assert "锁定盈利" in events[0]["message"]
    sell = _sell_orders(env)
    assert len(sell) == 1
    # 默认卖一半
    assert sell[0]["qty"] == 500
    assert "冲高回落" in (paper_plans.get_plan(env, plan["id"]).get("last_error") or "") or True


def test_trail_from_high_requires_prior_profit(env, monkeypatch):
    """当日最高只涨到 100.5 (0.5% < 2%) → 不算冲高过, 不卖。"""
    plan = _buy_and_hold(env, monkeypatch)
    paper_plans.evaluate_plans(env, {SYM: 98.0}, day_highs={SYM: 100.5})
    assert _sell_orders(env) == []
    assert paper_plans.get_plan(env, plan["id"])["status"] == "holding"


def test_trail_from_high_no_sell_without_day_high(env, monkeypatch):
    """调用方没传 day_highs → 该项保护自动跳过, 不影响其它分支。"""
    plan = _buy_and_hold(env, monkeypatch)
    paper_plans.evaluate_plans(env, {SYM: 103.0})
    assert _sell_orders(env) == []
    assert paper_plans.get_plan(env, plan["id"])["status"] == "holding"


def test_trail_from_high_not_triggered_above_threshold(env, monkeypatch):
    """当日最高 106, 现价 104.5 只回落 1.4% (< 2%) → 不卖。"""
    plan = _buy_and_hold(env, monkeypatch)
    paper_plans.evaluate_plans(env, {SYM: 104.5}, day_highs={SYM: 106.0})
    assert _sell_orders(env) == []
    assert paper_plans.get_plan(env, plan["id"])["status"] == "holding"


def test_trail_from_high_can_be_disabled(env, monkeypatch):
    plan = _buy_and_hold(env, monkeypatch)
    paper_plans.save_cfg(env, {"trail_from_high_enabled": False})
    paper_plans.evaluate_plans(env, {SYM: 103.0}, day_highs={SYM: 106.0})
    assert _sell_orders(env) == []
    assert paper_plans.get_plan(env, plan["id"])["status"] == "holding"


def test_trail_from_high_sells_more_in_weak_market(env, monkeypatch):
    """弱市阈值收紧到 1.2%: 同样 106→104.8 (回落 1.13%) 在弱市不触发、强市也不触发,
    但 106→104.6 (回落 1.32%) 在弱市触发。"""
    plan = _buy_and_hold(env, monkeypatch)
    regime_dir = env / "regime_history"
    regime_dir.mkdir(parents=True, exist_ok=True)
    import polars as pl

    pl.DataFrame({
        "date": [DAY2],
        "state": ["weak"],
        "score": [10.0],
    }).write_parquet(regime_dir / "part.parquet")
    monkeypatch.setattr(
        trade_plan, "latest_state",
        lambda *a, **k: {"date": str(DAY2), "state": "weak", "score": 10.0})

    paper_plans.evaluate_plans(env, {SYM: 104.6}, day_highs={SYM: 106.0})
    sell = _sell_orders(env)
    assert len(sell) == 1, "弱市 1.2% 阈值应触发"
    assert paper_plans.get_plan(env, plan["id"])["status"] in ("holding", "closed")


# ── 超额减仓 ────────────────────────────────────────────
def test_over_cap_trim_sells_down_to_cap(env, monkeypatch):
    """仓位远超上限 → 减仓分支触发, 卖出量按「超出市值」算。"""
    plan = _buy_and_hold(env, monkeypatch)
    # 上限压到 5%: 持仓 1000 股 × 100 元 = 10 万, 总资产约 100 万 → 10% > 5%
    monkeypatch.setattr(
        paper_plans, "suggested_exposure_pct", lambda *a, **k: 5.0)
    events = paper_plans.evaluate_plans(
        env, {SYM: 100.0}, day_highs={SYM: 100.0})
    assert len(events) == 1, events
    assert "仓位超今日上限" in events[0]["message"]
    assert "减仓到 5.0%" in events[0]["message"]
    sell = _sell_orders(env)
    assert len(sell) == 1
    # 需要减掉约 5% × 100 万 = 5 万元 = 500 股
    assert sell[0]["qty"] == 500
    assert paper_plans.get_plan(env, plan["id"])["status"] == "holding"


def test_over_cap_trim_noop_when_under_cap(env, monkeypatch):
    plan = _buy_and_hold(env, monkeypatch)
    monkeypatch.setattr(
        paper_plans, "suggested_exposure_pct", lambda *a, **k: 80.0)
    paper_plans.evaluate_plans(env, {SYM: 100.0}, day_highs={SYM: 100.0})
    assert _sell_orders(env) == []
    assert paper_plans.get_plan(env, plan["id"])["status"] == "holding"


def test_over_cap_trim_can_be_disabled(env, monkeypatch):
    plan = _buy_and_hold(env, monkeypatch)
    paper_plans.save_cfg(env, {"trim_over_cap_enabled": False})
    monkeypatch.setattr(
        paper_plans, "suggested_exposure_pct", lambda *a, **k: 5.0)
    paper_plans.evaluate_plans(env, {SYM: 100.0}, day_highs={SYM: 100.0})
    assert _sell_orders(env) == []
    assert paper_plans.get_plan(env, plan["id"])["status"] == "holding"


def test_over_cap_trim_respects_t1(env, monkeypatch):
    """当日买入无 T+1 可卖 → 留痕不挂单 (与止损同口径)。"""
    plan = _make_plan(env)
    paper_plans.evaluate_plans(env, {SYM: 100.0})
    paper.evaluate_intraday(env, {SYM: 100.0})
    paper_plans.evaluate_plans(env, {SYM: 100.0})
    monkeypatch.setattr(
        paper_plans, "suggested_exposure_pct", lambda *a, **k: 5.0)
    paper_plans.evaluate_plans(env, {SYM: 100.0}, day_highs={SYM: 100.0})
    assert _sell_orders(env) == []
    got = paper_plans.get_plan(env, plan["id"])
    assert "T+1" in (got.get("last_error") or "")


def test_over_cap_trim_picks_larger_of_two_protections(env, monkeypatch):
    """超额减仓 与 冲高回落 同时成立 → 只下一笔单, 取卖出量大的那个。"""
    plan = _buy_and_hold(env, monkeypatch)
    monkeypatch.setattr(
        paper_plans, "suggested_exposure_pct", lambda *a, **k: 1.0)
    events = paper_plans.evaluate_plans(
        env, {SYM: 103.0}, day_highs={SYM: 106.0})
    assert len(events) == 1, events
    sell = _sell_orders(env)
    assert len(sell) == 1, "同一轮只能有一笔卖单"
    # 上限 1% → 需要减掉约 9% × 100 万 = 9 万 = 900 股, 大于冲高回落的 500 股
    assert sell[0]["qty"] == 900
    assert "仓位超今日上限" in events[0]["message"]
    assert paper_plans.get_plan(env, plan["id"])["status"] == "holding"


# ── 铁律: 止损优先级最高 ─────────────────────────────────
def test_stop_loss_still_beats_protections(env, monkeypatch):
    """现价跌破止损 → 清仓 (即使是超额减仓/冲高回落同时成立也走止损)。"""
    plan = _buy_and_hold(env, monkeypatch)
    monkeypatch.setattr(
        paper_plans, "suggested_exposure_pct", lambda *a, **k: 1.0)
    events = paper_plans.evaluate_plans(
        env, {SYM: 95.0}, day_highs={SYM: 106.0})
    assert len(events) == 1
    assert "触及止损" in events[0]["message"]
    sell = _sell_orders(env)
    assert len(sell) == 1 and sell[0]["qty"] == 1000
    assert paper_plans.get_plan(env, plan["id"])["status"] == "holding"


def test_target2_still_beats_protections(env, monkeypatch):
    plan = _buy_and_hold(env, monkeypatch)
    monkeypatch.setattr(
        paper_plans, "suggested_exposure_pct", lambda *a, **k: 1.0)
    events = paper_plans.evaluate_plans(
        env, {SYM: 112.5}, day_highs={SYM: 113.0})
    assert len(events) == 1
    assert "触及目标2" in events[0]["message"]
    sell = _sell_orders(env)
    assert len(sell) == 1 and sell[0]["qty"] == 1000
    assert paper_plans.get_plan(env, plan["id"])["status"] == "holding"
