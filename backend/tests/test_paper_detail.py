"""v0.3.60: 订单/成交带上「决策依据」(用户 m36301)。

用户原话:
  「模拟盘账户里的持仓, 下面有交易记录, 订单, 成交台账, 汇合明细, 我看买入和卖出,
   我觉得后面可以加入一些细节, 买入的理由, 卖出的条件, 达到什么条件买入的,
   达到什么条件触发卖出的, 这样我好知道具体的细节。」

设计约束 (本文件逐条锁住):
  1. `paper.create_order(detail=...)` 原样落盘到订单文件, 老订单没有 `detail`
     键时读取方不得报错 (向后兼容), 成交台账 `fill["detail"]` 同步一份;
  2. 计划买入: detail 里要有「买入区间 / 执行方式 / 仓位系数与原因」;
  3. 计划卖出: detail 里要有「触发原因 / 对应阈值 (止损/目标/当日最高)」;
  4. 自动跟单: detail 里要有「规则名 / 触发事件类型」—— 规则删了重建也能查来源。
"""
from __future__ import annotations

from datetime import date, datetime, time

import pytest

from app.market_time import CN_TZ
from app.strategy import paper, paper_auto, paper_plans, trade_plan

SYM = "600519.SH"
DAY = date(2026, 11, 2)
DAY2 = date(2026, 11, 3)


@pytest.fixture(autouse=True)
def _neutral_radar(monkeypatch):
    monkeypatch.setattr(
        paper_plans, "_radar_coeffs",
        lambda *a, **k: {"global_exposure": 1.0, "equity_factor": 1.0},
    )
    monkeypatch.setattr(
        trade_plan, "state_freshness",
        lambda *a, **k: {"ready": True, "date": None, "today": None, "reason": None},
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    now = datetime.combine(DAY, time(10, 0), tzinfo=CN_TZ)
    monkeypatch.setattr(paper, "cn_today", lambda: DAY)
    monkeypatch.setattr(paper_plans, "cn_today", lambda: DAY)
    monkeypatch.setattr(paper, "cn_now", lambda: now)
    monkeypatch.setattr(paper_plans, "cn_now", lambda: now)
    paper.create_account(tmp_path, 1_000_000)
    return tmp_path


def _advance(monkeypatch, day: date) -> None:
    now = datetime.combine(day, time(10, 0), tzinfo=CN_TZ)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    monkeypatch.setattr(paper_plans, "cn_today", lambda: day)
    monkeypatch.setattr(paper, "cn_now", lambda: now)
    monkeypatch.setattr(paper_plans, "cn_now", lambda: now)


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


# ── ① 落盘与向后兼容 ────────────────────────────────────
def test_create_order_persists_detail(env):
    order, err = paper.create_order(
        env, SYM, "buy", qty=100, ref_price=100.0,
        detail={"kind": "manual", "reason": "单元测试"},
    )
    assert err is None
    assert order["detail"] == {"kind": "manual", "reason": "单元测试"}
    # 重新从磁盘读 → 依然在 (证明真的落盘, 不是只在内存)
    got = paper.get_order(env, order["id"])
    assert got is not None
    assert got["detail"]["reason"] == "单元测试"


def test_create_order_without_detail_is_none(env):
    order, err = paper.create_order(env, SYM, "buy", qty=100, ref_price=100.0)
    assert err is None
    assert order["detail"] is None
    assert paper.get_order(env, order["id"])["detail"] is None


def test_old_order_without_detail_key_is_readable(env):
    """老订单文件里根本没有 detail 键 → 读取方用 .get 判空, 不得 KeyError。"""
    order, _ = paper.create_order(env, SYM, "buy", qty=100, ref_price=100.0)
    raw = paper.get_order(env, order["id"])
    raw.pop("detail", None)
    paper.save_order(env, raw)
    got = paper.get_order(env, order["id"])
    assert got.get("detail") is None
    # 结算/撮合路径也要能跑通
    paper.evaluate_intraday(env, {SYM: 100.0})
    assert paper.load_fills(env) or True


def test_fill_carries_detail_from_order(env):
    order, _ = paper.create_order(
        env, SYM, "buy", qty=100, order_type="market", ref_price=100.0,
        detail={"kind": "manual", "reason": "带进成交台账"},
    )
    paper.evaluate_intraday(env, {SYM: 100.0})
    fills = paper.load_fills(env)
    assert len(fills) == 1
    assert fills[0]["order_id"] == order["id"]
    assert fills[0]["detail"]["reason"] == "带进成交台账"


def test_fill_detail_is_none_for_legacy_order(env):
    order, _ = paper.create_order(env, SYM, "buy", qty=100, ref_price=100.0)
    paper.evaluate_intraday(env, {SYM: 100.0})
    fills = paper.load_fills(env)
    assert fills[0]["order_id"] == order["id"]
    assert fills[0]["detail"] is None


# ── ② 计划买入的依据 ────────────────────────────────────
def test_plan_buy_detail_has_zone_mode_and_coefficient(env):
    _make_plan(env)
    paper_plans.evaluate_plans(env, {SYM: 100.0})
    buys = [o for o in paper.load_orders(env) if o["side"] == "buy"]
    assert len(buys) == 1
    d = buys[0]["detail"]
    assert d is not None
    assert d["kind"] == "plan_buy"
    assert d["zone"] == "98.00~102.00"
    assert d["entry_mode"] in ("zone", "next_open", "market")
    assert d["trigger"]  # 人话里的「什么条件买」
    assert d["px"] == pytest.approx(100.0)
    assert d["qty"] == buys[0]["qty"]
    assert d["coefficient"] > 0
    assert d["coefficient_reason"]  # 如「无择时×1.00 外围×1.00 回撤×1.00 → 1.00」
    # 计划里画的三条线一起存下, 事后能核对
    assert d["stop"] is not None
    assert d["target1"] is not None
    assert d["target2"] is not None
    assert d["plan_id"]


def test_plan_buy_detail_survives_into_fill(env):
    _make_plan(env)
    paper_plans.evaluate_plans(env, {SYM: 100.0})
    paper.evaluate_intraday(env, {SYM: 100.0})
    fills = [f for f in paper.load_fills(env) if f["side"] == "buy"]
    assert len(fills) == 1
    assert fills[0]["detail"]["kind"] == "plan_buy"
    assert fills[0]["detail"]["zone"] == "98.00~102.00"


# ── ③ 计划卖出的触发条件 ────────────────────────────────
def _buy_and_hold(env, monkeypatch) -> dict:
    plan = _make_plan(env)
    paper_plans.evaluate_plans(env, {SYM: 100.0})
    paper.evaluate_intraday(env, {SYM: 100.0})
    paper_plans.evaluate_plans(env, {SYM: 100.0})
    got = paper_plans.get_plan(env, plan["id"])
    assert got["status"] == "holding"
    _advance(monkeypatch, DAY2)
    return got


def _sell_orders(env) -> list[dict]:
    return [o for o in paper.load_orders(env) if o["side"] == "sell"]


def test_plan_sell_detail_records_stop_trigger(env, monkeypatch):
    _buy_and_hold(env, monkeypatch)
    paper_plans.evaluate_plans(env, {SYM: 95.0})
    sells = _sell_orders(env)
    assert len(sells) == 1
    d = sells[0]["detail"]
    assert d["kind"] == "plan_sell"
    assert "止损" in d["trigger"]
    assert d["stop"] is not None
    assert d["px"] == pytest.approx(95.0)
    assert d["held"] >= d["qty"] > 0
    # 亏损幅度也算好存下
    assert d["cost"] is not None
    assert d["pnl_pct"] < 0


def test_plan_sell_detail_records_trail_from_high(env, monkeypatch):
    _buy_and_hold(env, monkeypatch)
    paper_plans.evaluate_plans(env, {SYM: 103.0}, day_highs={SYM: 106.0})
    sells = _sell_orders(env)
    assert len(sells) == 1
    d = sells[0]["detail"]
    assert "冲高回落" in d["trigger"]
    assert d["day_high"] == pytest.approx(106.0)
    assert d["cost"] is not None
    assert d["pnl_pct"] > 0  # 锁的是利润, 不是亏损


def test_plan_sell_detail_records_target2(env, monkeypatch):
    _buy_and_hold(env, monkeypatch)
    plan = paper_plans.list_plans(env)[0]
    t2 = float(plan["target2"])
    paper_plans.evaluate_plans(env, {SYM: t2 + 1.0})
    sells = _sell_orders(env)
    assert len(sells) == 1
    d = sells[0]["detail"]
    assert "目标2" in d["trigger"]
    assert d["target2"] == pytest.approx(t2)


# ── ④ 自动跟单的依据 ────────────────────────────────────
def test_auto_order_detail_has_rule_and_event(env, monkeypatch):
    monkeypatch.setattr(
        paper_auto, "_auto_sizing_coeffs",
        lambda *a, **k: {"timing": 1.0, "phase": 1.0, "radar_adj": 1.0, "ok": True},
    )
    monkeypatch.setattr(
        "app.strategy.paper_plans._radar_coeffs",
        lambda *a, **k: {"ok": True, "global_exposure": 1.0, "equity_factor": 1.0},
    )
    rule = paper_auto.create_auto_rule(env, {
        "name": "跟策略-突破", "match_kind": "strategy", "match_id": "strat_9",
        "side": "buy", "size_mode": "fixed_amount", "size_value": 10000,
        "order_type": "market", "cooldown_days": 0,
    })
    created = paper_auto.on_rule_events(env, [{
        "source": "strategy", "strategy_id": "strat_9",
        "symbol": SYM, "price": 100.0, "type": "buy_signal",
    }])
    assert len(created) == 1
    got = paper.get_order(env, created[0]["id"])
    d = got["detail"]
    assert d is not None
    assert d["kind"] == "auto_buy"
    assert d["rule_name"] == "跟策略-突破"
    assert d["rule_id"] == rule["id"]
    assert d["match_kind"] == "strategy"
    assert d["event_type"] == "buy_signal"
    assert d["event_label"] == "策略买入信号"
    assert "触发" in d["reason"]


# ── ⑤ 纯函数边界 ────────────────────────────────────────
def test_mode_phrase_covers_three_modes():
    assert "区间" in paper_plans._mode_phrase("zone")
    assert "次日开盘" in paper_plans._mode_phrase("next_open")
    assert "市价" in paper_plans._mode_phrase("market")
    assert paper_plans._mode_phrase("其它")  # 未知也有兜底文案


def test_sell_detail_without_optional_inputs():
    d = paper_plans._sell_detail(
        {"id": "p1", "stop": 9.0}, 10.0, 100, 200, "触及止损 9.00")
    assert d["kind"] == "plan_sell"
    assert d["trigger"] == "触及止损 9.00"
    assert d["qty"] == 100 and d["held"] == 200
    assert "day_high" not in d and "cost" not in d and "cap_pct" not in d


def test_sell_detail_includes_cap_when_over_limit():
    d = paper_plans._sell_detail(
        {"id": "p1"}, 10.0, 100, 200, "仓位超今日上限 10.5% 减仓到 10.5%",
        cost=9.5, protect={"cap_pct": 10.5, "target_pct": 10.5},
    )
    assert d["cap_pct"] == pytest.approx(10.5)
    assert d["cap_target_pct"] == pytest.approx(10.5)
    assert d["pnl_pct"] == pytest.approx(5.26, abs=0.01)


# ── ⑥ 汇合明细 (round_trips) 也带两端依据 ───────────────
def test_round_trips_carry_open_and_close_detail(env):
    """用户说的「汇合明细」= round_trips: 开仓依据与平仓依据都要能看到。"""
    open_d = {"kind": "plan_buy", "reason": "计划买入", "zone": "9.80~10.20"}
    close_d = {"kind": "plan_sell", "reason": "触及止损 9.20", "trigger": "触及止损 9.20"}
    for seq, (side, qty, px, detail) in enumerate((
        ("buy", 100, 10.0, open_d), ("sell", 100, 12.0, close_d)), start=1):
        paper._append_fill(env, {
            "seq": seq, "ts": "", "date": DAY.isoformat(), "order_id": f"o{seq}",
            "symbol": SYM, "name": "贵州茅台", "asset_type": "stock",
            "side": side, "qty": qty, "price": px, "fee": 5.0, "kind": "fill",
            "detail": detail,
        })
    rounds = paper.round_trips(env)
    assert len(rounds) == 1
    r = rounds[0]
    assert r["open_detail"]["zone"] == "9.80~10.20"
    assert r["close_detail"]["trigger"] == "触及止损 9.20"
    assert r["pnl"] > 0  # 10 买 12 卖


def test_round_trips_detail_is_none_for_legacy_fills(env):
    """老台账没有 detail 键 → round_trips 仍能算, 两个依据字段为 None。"""
    for seq, (side, qty, px) in enumerate(
            (("buy", 100, 10.0), ("sell", 100, 12.0)), start=1):
        paper._append_fill(env, {
            "seq": seq, "ts": "", "date": DAY.isoformat(), "order_id": f"o{seq}",
            "symbol": SYM, "name": "贵州茅台", "asset_type": "stock",
            "side": side, "qty": qty, "price": px, "fee": 5.0, "kind": "fill",
        })
    rounds = paper.round_trips(env)
    assert len(rounds) == 1
    assert rounds[0]["open_detail"] is None
    assert rounds[0]["close_detail"] is None
    assert rounds[0]["pnl"] > 0


def test_round_trips_plan_flow_carries_real_reasons(env, monkeypatch):
    """端到端: 走计划买入→止损卖出, 汇合明细里应是真实理由而不是空壳。"""
    _buy_and_hold(env, monkeypatch)
    paper_plans.evaluate_plans(env, {SYM: 95.0})
    paper.evaluate_intraday(env, {SYM: 95.0})
    rounds = paper.round_trips(env)
    assert len(rounds) == 1
    r = rounds[0]
    assert r["open_detail"]["kind"] == "plan_buy"
    assert r["open_detail"]["trigger"]
    assert r["close_detail"]["kind"] == "plan_sell"
    assert "止损" in r["close_detail"]["trigger"]
