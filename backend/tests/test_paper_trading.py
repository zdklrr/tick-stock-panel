"""虚拟账户(模拟盘)域模块测试 — 撮合口径 / 账务一致性 / 管道幂等。

设计文档: docs/paper-trading-plan.md。价格全程不复权 raw 价;
台账 append-only, 持仓/现金由重放推导, 修复以追加记录表达。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.strategy import paper
from app.tickflow.repository import DataStore, KlineRepository

SYM = "600519.SH"


def _cap_account(tmp_path, cash: float = 1_000_000.0) -> dict:
    return paper.create_account(tmp_path, cash)


def _write_daily(tmp_path, rows: list[tuple[date, float, float]]) -> None:
    """写 kline_daily 分区: [(day, open, close)] (不复权 raw 价)。"""
    repo = KlineRepository(DataStore(tmp_path))
    df = pl.DataFrame(
        {
            "symbol": [SYM] * len(rows),
            "date": [r[0] for r in rows],
            "open": [r[1] for r in rows],
            "high": [max(r[1], r[2]) for r in rows],
            "low": [min(r[1], r[2]) for r in rows],
            "close": [r[2] for r in rows],
            "volume": [10000.0] * len(rows),
            "amount": [r[2] * 10000.0 for r in rows],
        }
    )
    repo.append_daily(df)


def _write_factor(tmp_path, day: date, factor: float, asset_type: str = "stock") -> None:
    sub = "adj_factor_etf" if asset_type == "etf" else "adj_factor"
    out = tmp_path / sub / "all.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"symbol": [SYM], "trade_date": [day], "ex_factor": [factor]},
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(out)


# ── 纯函数口径 ──────────────────────────────────────────
def test_fees_min_commission_and_stamp_tax_sell_only():
    # 佣金最低 5 元: 100 股 x 10 元 x 万2.5 = 0.25 → 取 5
    assert paper.buy_fee(100, 10.0, 0.00025) == 5.0
    # 大额按比例: 10000 股 x 10 元 = 10万 x 万2.5 = 25
    assert paper.buy_fee(10000, 10.0, 0.00025) == 25.0
    # 印花税仅卖出: 25 + 10万 x 千1 = 125
    assert paper.sell_fee(10000, 10.0, 0.00025, 0.001) == 25.0 + 100.0
    assert paper.buy_fee(10000, 10.0, 0.001) == 100.0


def test_slippage_direction_adverse():
    assert paper.apply_slippage(10.0, "buy", 5) > 10.0
    assert paper.apply_slippage(10.0, "sell", 5) < 10.0
    assert paper.apply_slippage(10.0, "buy", 5) == pytest.approx(10.005)


def test_limit_prices_by_board():
    assert paper.limit_pct("600519.SH", "stock") == 0.10
    assert paper.limit_pct("000001.SZ", "stock") == 0.10
    assert paper.limit_pct("300750.SZ", "stock") == 0.20
    assert paper.limit_pct("688981.SH", "stock") == 0.20
    assert paper.limit_pct("832000.BJ", "stock") == 0.30
    assert paper.limit_pct("510300.SH", "etf") == 0.10
    up, down = paper.limit_prices(10.0, "600519.SH", "stock")
    assert (up, down) == (11.0, 9.0)
    up3, down3 = paper.limit_prices(1.0, "510300.SH", "etf")
    assert (up3, down3) == (1.1, 0.9)  # 3 位小数 round 不改变该值


def test_qty_from_amount_floors_to_lot():
    assert paper.qty_from_amount(9_999.0, 100.0) == 0  # 不足一手
    assert paper.qty_from_amount(10_500.0, 100.0) == 100
    assert paper.qty_from_amount(99_000.0, 100.0) == 900


# ── 下单校验 ────────────────────────────────────────────
def test_create_order_requires_account(tmp_path):
    with pytest.raises(ValueError, match="尚未创建"):
        paper.create_order(tmp_path, SYM, "buy", qty=100)


def test_create_order_rejects_bad_qty_and_insufficient_cash(tmp_path):
    _cap_account(tmp_path, 100_000.0)
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=150)  # 非百股整数倍
    assert "100 的整数倍" in err
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=2000, ref_price=100.0)
    assert "资金不足" in err


def test_create_order_etf_market_converts_to_next_open(tmp_path):
    _cap_account(tmp_path)
    order, err = paper.create_order(
        tmp_path, "510300.SH", "buy", qty=1000, order_type="market", asset_type="etf", ref_price=4.0,
    )
    assert err is None
    assert order["order_type"] == "next_open"


def test_sell_requires_holding_and_t1(tmp_path, monkeypatch):
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _cap_account(tmp_path)
    _, err = paper.create_order(tmp_path, SYM, "sell", qty=100)
    assert "不能卖出" in err

    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    buy_order, err = paper.create_order(tmp_path, SYM, "buy", qty=100, ref_price=10.0)
    assert err is None
    assert buy_order["status"] == "pending"
    assert len(paper.evaluate_intraday(tmp_path, {SYM: 10.0})) == 1
    # T+1: 当日买入当日不可卖
    _, err = paper.create_order(tmp_path, SYM, "sell", qty=100)
    assert "可卖数量不足" in err

    # 次日可卖
    monkeypatch.setattr(paper, "cn_today", lambda: day + timedelta(days=1))
    paper._materialize(tmp_path)
    sell, err = paper.create_order(tmp_path, SYM, "sell", qty=100)
    assert err is None and sell["status"] == "pending"


def test_cancel_pending_only(tmp_path, monkeypatch):
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _cap_account(tmp_path)
    order, _ = paper.create_order(tmp_path, SYM, "buy", qty=100, ref_price=10.0)
    cancelled, err = paper.cancel_order(tmp_path, order["id"])
    assert err is None and cancelled["status"] == "cancelled"
    _, err = paper.cancel_order(tmp_path, order["id"])
    assert "不可撤销" in err


# ── 撮合流程 ────────────────────────────────────────────
def test_immediate_fill_cash_and_positions_consistent(tmp_path, monkeypatch):
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    _cap_account(tmp_path)

    order, err = paper.create_order(tmp_path, SYM, "buy", qty=1000, ref_price=10.0)
    assert err is None
    events = paper.evaluate_intraday(tmp_path, {SYM: 10.0, "000002.SZ": 5.0})
    assert len(events) == 1
    # V3 成交事件: 字段对齐监控告警 (source=paper), ts 为毫秒, 文案中文可读
    ev = events[0]
    assert ev["source"] == "paper" and ev["type"] == "fill" and ev["severity"] == "info"
    assert ev["symbol"] == SYM and ev["side"] == "buy" and ev["qty"] == 1000
    assert ev["price"] == pytest.approx(10.005)
    assert isinstance(ev["ts"], int) and ev["ts"] > 0
    assert "买入成交" in ev["message"] and "1000股" in ev["message"]
    filled = paper.get_order(tmp_path, order["id"])
    # 滑点向上: 10 * 1.0005
    assert filled["fill_price"] == pytest.approx(10.005)
    fee = paper.buy_fee(1000, 10.005, paper.DEFAULT_COMMISSION_PCT)
    assert filled["fees"] == pytest.approx(fee)

    positions, cash = paper.replay_positions(tmp_path)
    assert cash == pytest.approx(1_000_000 - 1000 * 10.005 - fee)
    assert positions[SYM]["qty"] == 1000
    assert positions[SYM]["avg_cost"] == pytest.approx((1000 * 10.005 + fee) / 1000)
    # 台账重放 == 物化持仓 (账务一致性)
    mat = paper.load_positions(tmp_path)[SYM]
    assert mat["qty"] == positions[SYM]["qty"]
    assert mat["avg_cost"] == pytest.approx(positions[SYM]["avg_cost"])


def test_limit_up_buy_rejected(tmp_path, monkeypatch):
    """显式关闭排队 (queue_limit_orders=False) → 触及涨停直接过期, 覆盖 V1 拒单分支。

    默认已改为 True (排队次日重试), 排队路径由
    test_limit_queue_retries_next_open_then_expires 覆盖。
    """
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    paper.create_account(tmp_path, 1_000_000, queue_limit_orders=False)
    order, _ = paper.create_order(tmp_path, SYM, "buy", qty=100, ref_price=10.0)
    # 主板涨停 11.0; 快照 11 + 滑点 ≥ 涨停 → 拒单
    assert paper.evaluate_intraday(tmp_path, {SYM: 11.0}) == []
    got = paper.get_order(tmp_path, order["id"])
    assert got["status"] == "expired"
    assert "涨停" in got["reason"]


def test_limit_down_sell_rejected(tmp_path, monkeypatch):
    """显式关闭排队 → 触及跌停直接过期 (排队路径见 test_limit_queue_*)。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    paper.create_account(tmp_path, 1_000_000, queue_limit_orders=False)
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=100, ref_price=10.0)
    assert err is None
    paper.evaluate_intraday(tmp_path, {SYM: 10.0})
    monkeypatch.setattr(paper, "cn_today", lambda: day + timedelta(days=1))
    paper._materialize(tmp_path)
    sell, err = paper.create_order(tmp_path, SYM, "sell", qty=100)
    assert err is None
    # 跌停 9.0; 快照 9 减滑点后不高于跌停价 -> 拒单
    assert paper.evaluate_intraday(tmp_path, {SYM: 9.0}) == []
    got = paper.get_order(tmp_path, sell["id"])
    assert got["status"] == "expired" and "跌停" in got["reason"]


def test_settle_next_open_close_and_postpone_expire(tmp_path):
    day = date(2026, 9, 24)
    _cap_account(tmp_path)
    _write_daily(tmp_path, [
        (day - timedelta(days=1), 10.0, 10.0),
        (day, 10.2, 10.8),  # 涨跌幅内 (±10%): 开 10.2 收 10.8
    ])
    no_open, _ = paper.create_order(tmp_path, SYM, "buy", qty=100, order_type="next_open", ref_price=10.0)
    close_ord, _ = paper.create_order(tmp_path, SYM, "buy", qty=100, order_type="close", ref_price=10.0)
    summary = paper.settle_day(tmp_path, day.isoformat())
    assert summary["filled"] == 2
    assert paper.get_order(tmp_path, no_open["id"])["fill_price"] == pytest.approx(10.2 * 1.0005)
    assert paper.get_order(tmp_path, close_ord["id"])["fill_price"] == pytest.approx(10.8 * 1.0005)

    # 停牌顺延 → 连续无行情 4 日过期 (MAX_POSTPONE_DAYS=3)
    stuck, _ = paper.create_order(tmp_path, SYM, "buy", qty=100, order_type="next_open", ref_price=11.0)
    for i in range(4):
        s = paper.settle_day(tmp_path, (day + timedelta(days=i + 1)).isoformat())
    got = paper.get_order(tmp_path, stuck["id"])
    assert got["status"] == "expired" and "自动过期" in got["reason"]
    assert s["expired"] >= 1


def test_pending_sell_occupies_available_quota(tmp_path, monkeypatch):
    """超卖防护: pending 卖出单占用可卖额度, 第二张超额卖出单在下单时被拒。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    _cap_account(tmp_path)
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=200, ref_price=10.0)
    assert err is None
    assert len(paper.evaluate_intraday(tmp_path, {SYM: 10.0})) == 1
    # 次日: 可卖 200
    monkeypatch.setattr(paper, "cn_today", lambda: day + timedelta(days=1))
    paper._materialize(tmp_path)
    s1, err = paper.create_order(tmp_path, SYM, "sell", qty=100)
    assert err is None and s1["status"] == "pending"
    # 已 pending 100, 再挂 200 超出可卖 200 → 拒 (基础可卖校验或占用检查, 双闸任一)
    _, err = paper.create_order(tmp_path, SYM, "sell", qty=200)
    assert err is not None and ("可卖" in err or "占用" in err)
    # 撤单后额度释放, 可以再挂
    paper.cancel_order(tmp_path, s1["id"])
    s2, err = paper.create_order(tmp_path, SYM, "sell", qty=100)
    assert err is None and s2["status"] == "pending"


def test_pending_buy_occupies_cash_at_fill(tmp_path, monkeypatch):
    """资金占用兜底: 两张 pending 买入, 第一张成交后现金不够第二张 → 第二张拒单留痕。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _write_daily(tmp_path, [
        (day - timedelta(days=1), 10.0, 10.0),
        (day, 10.0, 10.0),  # 当日有行情, close 单才会在 settle 撮合
    ])
    _cap_account(tmp_path, 10_000.0)  # 只够一张 500 股 x 10 元 + 费用
    a, _ = paper.create_order(tmp_path, SYM, "buy", qty=500, order_type="close", ref_price=10.0)
    b, err = paper.create_order(tmp_path, SYM, "buy", qty=500, order_type="close", ref_price=10.0)
    assert err is None  # 预检按单张各自通过, 由撮合侧 (资金/占用双闸) 兜底
    paper.settle_day(tmp_path, day.isoformat())
    assert paper.get_order(tmp_path, a["id"])["status"] == "filled"
    got_b = paper.get_order(tmp_path, b["id"])
    # b 必须被拒且留痕: 现金已被 a 消耗, 基础资金校验或占用检查任一拦下都算防线生效
    assert got_b["status"] == "expired"
    assert got_b["reason"] is not None
    # 台账只有一张成交, 现金不透支
    fills = [f for f in paper.load_fills(tmp_path) if f.get("kind", "fill") == "fill"]
    assert len(fills) == 1
    _, cash = paper.replay_positions(tmp_path)
    assert cash >= 0


def test_position_symbol_cap(tmp_path, monkeypatch):
    """持仓标的数上限只在显式要求时生效 (默认不设限, 加仓已有持仓不受限)。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    _cap_account(tmp_path, 100_000_000.0)
    # 人为塞满 50 只持仓 (直接写台账, 绕过 100 股 x 价格的资金约束)
    for i in range(50):
        paper._append_fill(tmp_path, {
            "seq": i, "ts": "", "date": (day - timedelta(days=1)).isoformat(),
            "order_id": f"seed{i}", "symbol": f"{600000 + i:06d}.SH",
            "asset_type": "stock", "side": "buy", "qty": 100, "price": 1.0, "fee": 1.0,
            "kind": "fill",
        })
    paper._materialize(tmp_path)
    # 默认不设限: 第 51 只新开仓照常放行 (仓位交给策略与风险, 不靠人为只数闸门)
    ok, err = paper.create_order(tmp_path, "601999.SH", "buy", qty=100, ref_price=10.0)
    assert err is None and ok["status"] == "pending"
    # 显式要求上限时才拦 (调用方传入兜底常量)
    _, err = paper.create_order(
        tmp_path, "601999.SH", "buy", qty=100, ref_price=10.0,
        max_position_symbols=paper.MAX_POSITION_SYMBOLS,
    )
    assert err is not None and "上限" in err
    # 加仓已有持仓 → 放行
    ok, err = paper.create_order(
        tmp_path, "600000.SH", "buy", qty=100, ref_price=10.0,
        max_position_symbols=paper.MAX_POSITION_SYMBOLS,
    )
    assert err is None and ok["status"] == "pending"


def test_settle_idempotent_no_double_fill(tmp_path):
    day = date(2026, 9, 24)
    _cap_account(tmp_path)
    _write_daily(tmp_path, [(day, 10.0, 10.5)])
    paper.create_order(tmp_path, SYM, "buy", qty=100, order_type="next_open", ref_price=10.0)
    paper.settle_day(tmp_path, day.isoformat())
    paper.settle_day(tmp_path, day.isoformat())  # 重跑同日
    fills = [f for f in paper.load_fills(tmp_path) if f.get("kind", "fill") == "fill"]
    assert len(fills) == 1
    _, cash = paper.replay_positions(tmp_path)
    assert cash == pytest.approx(1_000_000 - fills[0]["qty"] * fills[0]["price"] - fills[0]["fee"])


def test_corporate_action_adjusts_position_and_idempotent(tmp_path):
    day = date(2026, 9, 24)
    _cap_account(tmp_path)
    _write_daily(tmp_path, [
        (day - timedelta(days=1), 10.0, 10.0),
        (day, 8.0, 8.0),  # 除权后价格
    ])
    order, _ = paper.create_order(tmp_path, SYM, "buy", qty=1000, order_type="close", ref_price=10.0)
    paper.settle_day(tmp_path, (day - timedelta(days=1)).isoformat())
    assert paper.load_positions(tmp_path)[SYM]["qty"] == 1000

    _write_factor(tmp_path, day, 1.25)
    paper.settle_day(tmp_path, day.isoformat())
    pos = paper.load_positions(tmp_path)[SYM]
    assert pos["qty"] == pytest.approx(1250)
    # 成本被因子摊薄: 总成本不变 (买入费已摊入), 数量乘 1.25 后 avg_cost 除以 1.25
    order_after = paper.get_order(tmp_path, order["id"])
    total_cost = 1000 * order_after["fill_price"] + order_after["fees"]
    replayed = paper.replay_positions(tmp_path)[0][SYM]
    assert replayed["avg_cost"] * 1250 == pytest.approx(total_cost, rel=1e-4)

    # 重跑同日: 不二次乘因子
    paper.settle_day(tmp_path, day.isoformat())
    assert paper.load_positions(tmp_path)[SYM]["qty"] == pytest.approx(1250)
    corp = [f for f in paper.load_fills(tmp_path) if f.get("kind") == "corp_action"]
    assert len(corp) == 1


def test_nav_and_overview_math(tmp_path, monkeypatch):
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _cap_account(tmp_path, 100_000.0)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=1000, ref_price=10.0)
    assert err is None
    paper.evaluate_intraday(tmp_path, {SYM: 10.0})
    fill = next(f for f in paper.load_fills(tmp_path) if f.get("kind", "fill") == "fill")

    # 盘中估算: 价格 11 → 市值 11000
    ov = paper.overview(tmp_path, {SYM: 11.0})
    assert ov["estimating"] is True
    assert ov["market_value"] == pytest.approx(11000.0)
    assert ov["cash"] == pytest.approx(100_000 - fill["qty"] * fill["price"] - fill["fee"])
    assert ov["total"] == pytest.approx(ov["cash"] + ov["market_value"])

    # 定版净值: 收盘价写 nav/daily.jsonl, 同日重写幂等
    nav = paper.daily_nav(tmp_path, day.isoformat(), {SYM: 10.5})
    paper._write_nav_line(tmp_path, day.isoformat(), nav)
    paper._write_nav_line(tmp_path, day.isoformat(), nav)
    lines = paper.load_nav(tmp_path)
    assert len(lines) == 1 and lines[0]["nav"] == pytest.approx(nav["nav"])


def test_overview_daily_valuation_gives_pnl_outside_session(tmp_path, monkeypatch):
    """非交易时段 (无 price_map) 也要有浮盈与今日盈亏。

    回归背景: overview 原先只有传入 price_map 才估值, 其余时刻退回成本价,
    导致盘前/收盘后/周末持仓浮盈全部显示 0, 用户以为「昨天的收益没了」。
    """
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _cap_account(tmp_path, 100_000.0)
    _write_daily(tmp_path, [(day - timedelta(days=2), 10.0, 10.0), (day - timedelta(days=1), 10.0, 10.5)])
    # 隔夜建仓: 这批用例验证的是「老仓对昨收算今日盈亏」, 当天买的票基准是买入价
    # (v0.3.62 修), 所以买入必须落在昨天, 否则量到的是另一套口径。
    monkeypatch.setattr(paper, "cn_today", lambda: day - timedelta(days=1))
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=1000, ref_price=10.0)
    assert err is None
    paper.evaluate_intraday(tmp_path, {SYM: 10.0})
    monkeypatch.setattr(paper, "cn_today", lambda: day)

    # 成本价口径 (内部调用方默认): 浮盈为 0, 保证计划/结算股数不变
    cost = paper.overview(tmp_path)
    assert cost["estimating"] is False
    assert cost["holdings"][0]["pnl"] == pytest.approx(0.0)
    assert cost["price_source"] == "cost"

    # 日线口径 (展示层): 用最近收盘 10.5 估值, 浮盈非 0, 且给出今日盈亏
    daily = paper.overview(tmp_path, valuation="daily")
    assert daily["estimating"] is False  # estimating 仅表示「盘中实时」
    assert daily["price_source"] == "daily"
    row = daily["holdings"][0]
    assert row["priced"] is True
    assert row["price_date"] == (day - timedelta(days=1)).isoformat()
    assert row["last_price"] == pytest.approx(10.5)
    assert row["pnl"] > 0
    assert row["prev_close"] == pytest.approx(10.0)
    assert row["day_pnl"] == pytest.approx(1000 * (10.5 - 10.0))
    assert daily["market_value"] > cost["market_value"]


def test_overview_live_price_still_gives_row_day_pnl(tmp_path, monkeypatch):
    """盘中实时口径 (price_map) 也要给出每只持仓的今日盈亏。

    回归背景: 实时分支原先 `prev = None if price_map is not None` 直接把昨收抹掉,
    NAS 上实测 2/2 持仓 day_pnl 全为 null, 前端持仓表「今日盈亏」列恒 `--`。
    实时快照只有现价, 昨收必须回日线取。
    """
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _cap_account(tmp_path, 100_000.0)
    _write_daily(
        tmp_path,
        [(day - timedelta(days=3), 10.0, 10.0), (day - timedelta(days=1), 10.0, 10.5)],
    )
    # 隔夜建仓 (同上一例): 老仓才用昨收当今日盈亏基准
    monkeypatch.setattr(paper, "cn_today", lambda: day - timedelta(days=1))
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=1000, ref_price=10.0)
    assert err is None
    paper.evaluate_intraday(tmp_path, {SYM: 10.0})
    monkeypatch.setattr(paper, "cn_today", lambda: day)

    live = paper.overview(tmp_path, {SYM: 11.0})
    assert live["estimating"] is True
    assert live["price_source"] == "live"
    row = live["holdings"][0]
    assert row["last_price"] == pytest.approx(11.0)
    # 昨收来自日线最后一根 (day-1 的 10.5), 不是成本价, 也不是 None
    assert row["prev_close"] == pytest.approx(10.5)
    assert row["day_pnl"] == pytest.approx(1000 * (11.0 - 10.5))
    assert row["day_pnl_pct"] == pytest.approx((11.0 / 10.5 - 1) * 100, abs=0.01)


def test_overview_live_prev_close_skips_intraday_bar(tmp_path, monkeypatch):
    """日线最新一根就是今天(盘中未定型 bar) 时, 昨收要退到再前一根。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _cap_account(tmp_path, 100_000.0)
    _write_daily(
        tmp_path,
        [(day - timedelta(days=1), 10.0, 10.5), (day, 10.5, 10.8)],
    )
    # 隔夜建仓: 今天的 bar 只是干扰项, 持仓必须是昨天建的才走昨收口径
    monkeypatch.setattr(paper, "cn_today", lambda: day - timedelta(days=1))
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=1000, ref_price=10.0)
    assert err is None
    paper.evaluate_intraday(tmp_path, {SYM: 10.0})
    monkeypatch.setattr(paper, "cn_today", lambda: day)

    live = paper.overview(tmp_path, {SYM: 11.0})
    row = live["holdings"][0]
    # 今天那根 10.8 不能当作昨收; 正确昨收是昨日收盘 10.5
    assert row["prev_close"] == pytest.approx(10.5)
    assert row["day_pnl"] == pytest.approx(1000 * (11.0 - 10.5))


def test_overview_daily_valuation_degrades_when_no_history(tmp_path, monkeypatch):
    """日线缺失时降级成本价, 不抛异常, price_source=cost。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _cap_account(tmp_path, 100_000.0)
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=1000, ref_price=10.0)
    assert err is None
    paper.evaluate_intraday(tmp_path, {SYM: 10.0})

    ov = paper.overview(tmp_path, valuation="daily")
    assert ov["initialized"] is True
    assert ov["price_source"] == "cost"
    assert ov["holdings"][0]["priced"] is False
    assert ov["holdings"][0]["pnl"] == pytest.approx(0.0)


def test_overview_day_pnl_from_prev_nav(tmp_path, monkeypatch):
    """今日盈亏优先用「当前总资产 − 上一交易日定版净值」(含当日已实现)。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _cap_account(tmp_path, 100_000.0)
    prev_day = (day - timedelta(days=1)).isoformat()
    paper._write_nav_line(tmp_path, prev_day, {"date": prev_day, "cash": 100_000.0, "mv": 0.0, "nav": 100_000.0})

    ov = paper.overview(tmp_path, valuation="daily")
    assert ov["day_pnl"] == pytest.approx(0.0)
    assert ov["day_pnl_pct"] == pytest.approx(0.0)


def test_overview_today_buy_day_pnl_uses_cost_basis(tmp_path, monkeypatch):
    """当天买入的持仓, 今日盈亏基准是**买入价**而不是昨收。

    真实现场 (用户 m37565, 2026-11-17, NAS 923「游资·龙头首阴低吸」):
      600892.SH 大晟文化 今天 5.6728 买入 10500 股, 现价 5.49, 昨收 6.10。
      旧逻辑 10500*(5.49-6.10) = -6,405.00 (-10.00%) —— 用户当场质疑
      「今天买的怎么可能亏十个点」; 真实亏损只有 -1,925.36 (-3.23%)。
    盘前那段 6.10 → 5.6728 的跌幅发生在建仓之前, 不该记进今天的盈亏。
    """
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _cap_account(tmp_path, 1_000_000.0)
    _write_daily(tmp_path, [(day - timedelta(days=1), 6.10, 6.10)])
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=10_500, ref_price=5.6728)
    assert err is None
    paper.evaluate_intraday(tmp_path, {SYM: 5.6728})

    live = paper.overview(tmp_path, {SYM: 5.49})
    row = live["holdings"][0]
    # 昨收仍然如实给出 (前端要显示), 但它不是今日盈亏的基准
    assert row["prev_close"] == pytest.approx(6.10)
    cost_unit = row["avg_cost"]
    assert row["day_pnl"] == pytest.approx(10_500 * (5.49 - cost_unit), abs=0.5)
    # 与「持仓总盈亏」同口径: 当天建仓的票, 今日盈亏 == 总盈亏
    assert row["day_pnl"] == pytest.approx(row["pnl"], abs=0.5)
    # 绝不能是 -6,405 那种把昨收当基准的数
    assert row["day_pnl"] > -3_000


def test_overview_mixed_old_and_today_lots_split_basis(tmp_path, monkeypatch):
    """同标的既有老仓又有今天加仓: 老仓对昨收、新仓对买入价, 分段算。"""
    day = date(2026, 9, 24)
    yesterday = day - timedelta(days=1)
    monkeypatch.setattr(paper, "cn_today", lambda: yesterday)
    _cap_account(tmp_path, 1_000_000.0)
    _write_daily(tmp_path, [(yesterday, 10.0, 10.0), (day, 10.6, 11.0)])
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=1000, ref_price=10.0)
    assert err is None
    paper.evaluate_intraday(tmp_path, {SYM: 10.0})

    # 第二天再加 1000 股 @10.5 (涨停 11.0 以内, 能成交)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=1000, ref_price=10.5)
    assert err is None
    paper.evaluate_intraday(tmp_path, {SYM: 10.5})

    live = paper.overview(tmp_path, {SYM: 11.0})
    row = live["holdings"][0]
    assert row["qty"] == 2000
    # 老仓 1000 股: 昨收 10.0 → 11.0, 贡献 1,000
    # 新仓 1000 股: 今天买入价 ≈10.5 → 11.0, 贡献 500
    assert row["day_pnl"] == pytest.approx(1_500.0, abs=20.0)
    # 若错用纯昨收口径, 会是 2000*(11-10) = 2,000
    assert row["day_pnl"] < 1_900


def test_order_and_fill_and_position_carry_name(tmp_path, monkeypatch):
    """下单已知名称时随订单/成交落盘, 重放后持仓也带名称 (维表残缺时兜底)。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _cap_account(tmp_path, 100_000.0)
    order, err = paper.create_order(tmp_path, SYM, "buy", qty=1000, ref_price=10.0, name="贵州茅台")
    assert err is None
    assert order["name"] == "贵州茅台"

    paper.evaluate_intraday(tmp_path, {SYM: 10.0})
    fill = next(f for f in paper.load_fills(tmp_path) if f.get("kind", "fill") == "fill")
    assert fill["name"] == "贵州茅台"

    pos = paper.load_positions(tmp_path)[SYM]
    assert pos.get("name") == "贵州茅台"


def test_replay_keeps_existing_name_when_fill_lacks_it(tmp_path, monkeypatch):
    """老台账没 name 字段时不清空已有持仓名称。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _cap_account(tmp_path, 100_000.0)
    for f in (
        {"seq": 1, "ts": "", "date": day.isoformat(), "order_id": "o1", "symbol": SYM,
         "name": "贵州茅台", "asset_type": "stock", "side": "buy", "qty": 100,
         "price": 10.0, "fee": 5.0, "kind": "fill"},
        {"seq": 2, "ts": "", "date": day.isoformat(), "order_id": "o2", "symbol": SYM,
         "asset_type": "stock", "side": "buy", "qty": 100, "price": 10.0, "fee": 5.0, "kind": "fill"},
    ):
        paper._append_fill(tmp_path, f)
    paper.rebuild_positions(tmp_path)
    assert paper.load_positions(tmp_path)[SYM]["name"] == "贵州茅台"


def test_round_trips_fifo_stats(tmp_path):
    day = date(2026, 9, 1)
    _cap_account(tmp_path)
    _write_daily(tmp_path, [(day, 10.0, 10.0), (day + timedelta(days=1), 12.0, 12.0)])
    # 手工构造台账 (纯统计口径测试, 绕过撮合): 两次买入一次卖出
    for f in (
        {"seq": 1, "ts": "", "date": day.isoformat(), "order_id": "o1", "symbol": SYM,
         "asset_type": "stock", "side": "buy", "qty": 100, "price": 10.0, "fee": 5.0, "kind": "fill"},
        {"seq": 2, "ts": "", "date": day.isoformat(), "order_id": "o2", "symbol": SYM,
         "asset_type": "stock", "side": "buy", "qty": 100, "price": 11.0, "fee": 5.0, "kind": "fill"},
        {"seq": 3, "ts": "", "date": (day + timedelta(days=1)).isoformat(), "order_id": "o3", "symbol": SYM,
         "asset_type": "stock", "side": "sell", "qty": 150, "price": 12.0, "fee": 5.0 + 18.0, "kind": "fill"},
    ):
        paper._append_fill(tmp_path, f)
    rounds = paper.round_trips(tmp_path)
    assert len(rounds) == 2
    # FIFO: 先平 10 元批次 100 股, 再平 11 元批次 50 股
    assert rounds[0]["qty"] == 100 and rounds[0]["open_date"] == day.isoformat()
    assert rounds[0]["pnl"] == pytest.approx(12.0 * 100 - (10.0 * 100 + 5.0) - (5.0 + 18.0) * 100 / 150, rel=1e-3)
    assert rounds[1]["qty"] == 50
    st = paper.stats(tmp_path)
    assert st["rounds"] == 2 and st["win_rate"] == 100.0


# ── 自动跟单 (V2) ───────────────────────────────────────
def _auto_rule(**overrides) -> dict:
    base = {
        "name": "跟单测试",
        "match_kind": "strategy",
        "match_id": "strat_1",
        "side": "buy",
        "size_mode": "fixed_amount",
        "size_value": 5000.0,
        "order_type": "next_open",
        "cooldown_days": 5,
        "enabled": True,
    }
    base.update(overrides)
    return base


def test_auto_rule_crud_and_validation(tmp_path):
    from app.strategy import paper_auto
    with pytest.raises(ValueError, match="不能为空"):
        paper_auto.create_auto_rule(tmp_path, _auto_rule(name=""))
    with pytest.raises(ValueError, match="match_kind"):
        paper_auto.create_auto_rule(tmp_path, _auto_rule(match_kind="xxx"))
    with pytest.raises(ValueError, match="不能超过 100"):
        paper_auto.create_auto_rule(tmp_path, _auto_rule(size_mode="pct_equity", size_value=150))
    rule = paper_auto.create_auto_rule(tmp_path, _auto_rule())
    assert rule["id"].startswith("arule_")
    assert len(paper_auto.load_auto_rules(tmp_path)) == 1
    paper_auto.set_enabled(tmp_path, rule["id"], False)
    assert paper_auto.load_auto_rules(tmp_path, enabled_only=True) == []
    assert paper_auto.delete_auto_rule(tmp_path, rule["id"]) is True
    assert paper_auto.delete_auto_rule(tmp_path, rule["id"]) is False


def test_auto_trigger_matches_strategy_event(tmp_path, monkeypatch):
    from app.strategy import paper_auto
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    _cap_account(tmp_path)
    paper_auto.create_auto_rule(tmp_path, _auto_rule())

    ev = {"source": "strategy", "strategy_id": "strat_1", "rule_id": "r1",
          "symbol": SYM, "price": 10.0}
    orders = paper_auto.on_rule_events(tmp_path, [ev])
    assert len(orders) == 1
    assert orders[0]["qty"] == 500        # 5000 元 / 10 元 → 500 股
    assert orders[0]["source"].startswith("auto:")
    assert orders[0]["order_type"] == "next_open"

    # 冷却期内同 symbol 不再触发
    assert paper_auto.on_rule_events(tmp_path, [ev]) == []
    # 冷却外 (6 天后) 恢复触发
    paper_auto._now_iso = lambda: ""  # no-op 防误用提示
    rule_id = orders[0]["source"].split(":", 1)[1]
    paper_auto.delete_auto_rule(tmp_path, rule_id) if False else None
    # 直接改订单 created_at 模拟 6 天前
    orders_loaded = paper.load_orders(tmp_path)
    for o in orders_loaded:
        o["created_at"] = "2026-09-18T10:00:00+08:00"
        paper.save_order(tmp_path, o)
    orders2 = paper_auto.on_rule_events(tmp_path, [ev])
    assert len(orders2) == 1


def test_auto_trigger_non_matching_events_ignored(tmp_path):
    from app.strategy import paper_auto
    _cap_account(tmp_path)
    paper_auto.create_auto_rule(tmp_path, _auto_rule())
    # strategy_id 不匹配
    ev1 = {"source": "strategy", "strategy_id": "other", "symbol": SYM, "price": 10.0}
    # 无 symbol (批量事件)
    ev2 = {"source": "strategy", "strategy_id": "strat_1", "symbol": "", "price": 10.0}
    # 无价格
    ev3 = {"source": "strategy", "strategy_id": "strat_1", "symbol": SYM}
    assert paper_auto.on_rule_events(tmp_path, [ev1, ev2, ev3]) == []


def test_auto_rule_disabled_not_triggered(tmp_path):
    from app.strategy import paper_auto
    _cap_account(tmp_path)
    rule = paper_auto.create_auto_rule(tmp_path, _auto_rule(enabled=False))
    ev = {"source": "strategy", "strategy_id": "strat_1", "symbol": SYM, "price": 10.0}
    assert paper_auto.on_rule_events(tmp_path, [ev]) == []
    paper_auto.set_enabled(tmp_path, rule["id"], True)
    assert len(paper_auto.on_rule_events(tmp_path, [ev])) == 1


def test_auto_frozen_account_rejects(tmp_path, monkeypatch):
    from app.strategy import paper_auto
    acc = _cap_account(tmp_path)
    acc["status"] = "frozen"
    paper.save_account(tmp_path, acc)
    paper_auto.create_auto_rule(tmp_path, _auto_rule())
    ev = {"source": "strategy", "strategy_id": "strat_1", "symbol": SYM, "price": 10.0}
    assert paper_auto.on_rule_events(tmp_path, [ev]) == []


def test_max_drawdown_pure():
    assert paper.max_drawdown([]) is None
    assert paper.max_drawdown([100]) == 0.0
    assert paper.max_drawdown([100, 110, 99, 105]) == pytest.approx(0.1)
    assert paper.max_drawdown([100, 120, 60, 90]) == pytest.approx(0.5)
    assert paper.max_drawdown([100, 100, 100]) == 0.0


# ── 涨跌停排队 (V2: queue_limit_orders) ─────────────────
def test_limit_queue_default_on_and_explicit_off(tmp_path, monkeypatch):
    """撮合口径默认排队: 新账户默认 queue_limit_orders=True; 显式 False 可退回拒单。

    语义变更: 用户要求「涨停板不能买得进去不符合逻辑」, 默认改为排队次日重试,
    显式关闭时仍保留 V1 直接过期行为 (由 test_limit_up_buy_rejected 锁定)。
    """
    acc = _cap_account(tmp_path)
    assert acc["queue_limit_orders"] is True
    off = paper.create_account(tmp_path, 1_000_000, account_id="acc_off", queue_limit_orders=False)
    assert off["queue_limit_orders"] is False
    assert paper.get_account(tmp_path, "acc_off")["queue_limit_orders"] is False


def test_limit_sealed_all_day_expires_same_day(tmp_path, monkeypatch):
    """v0.3.66 新语义: 一字板全天封死 → 当日结算就作废, 不再跨日顺延。

    用户理由: 「昨天选出来的反包板, 昨天没买到就该作废, 今天重新选出来继续买;
    隔天再追已经失去意义」。
    """
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    monkeypatch.setattr(paper, "cn_now", lambda: datetime.combine(day, time(10, 0), tzinfo=CN_TZ))
    paper.create_account(tmp_path, 1_000_000, queue_limit_orders=True)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    order, _ = paper.create_order(tmp_path, SYM, "buy", qty=100, ref_price=10.0)

    # 盘中触及涨停 11.0: 还不知道今天会不会开板, 先挂着 (不置 expired)
    assert paper.evaluate_intraday(tmp_path, {SYM: 11.0}) == []
    got = paper.get_order(tmp_path, order["id"])
    assert got["status"] == "pending"
    assert "当日作废" in got["reason"]
    assert got["postponed"] == 0, "涨跌停不再计入顺延计数"

    # 当日一字板: 开=高=低=收=涨停价 11.0 → 全天没开过板 → 当日作废
    _write_daily(tmp_path, [(day, 11.0, 11.0)])
    summary = paper.settle_day(tmp_path, day.isoformat())
    assert summary["filled"] == 0 and summary["expired"] == 1
    got = paper.get_order(tmp_path, order["id"])
    assert got["status"] == "expired"
    assert paper.LIMIT_EXPIRE_NOTE in got["reason"]
    assert got["postponed"] == 0


def test_limit_board_opened_fills_at_limit_price(tmp_path, monkeypatch):
    """当日开过板 (最低价 < 涨停价) → 按涨停价成交, 模拟「排涨停板」。

    构造: 昨日收 10.0 → 今日涨停价 11.0; 今日开盘就顶在 11.0, 但盘中砸到 10.9
    (low < 11.0 = 开过板), 收盘 10.9。挂在涨停价的买单排得上队, 成交价是 11.0。
    """
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    monkeypatch.setattr(paper, "cn_now", lambda: datetime.combine(day, time(10, 0), tzinfo=CN_TZ))
    paper.create_account(tmp_path, 1_000_000, queue_limit_orders=True)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    order, _ = paper.create_order(tmp_path, SYM, "buy", qty=100, order_type="next_open", ref_price=10.0)
    assert order["order_type"] == "next_open"

    # 次日开 11.0 (= 涨停)、盘中最低 10.9 (开过板)、收 10.9
    _write_daily(tmp_path, [(day + timedelta(days=1), 11.0, 10.9)])
    summary = paper.settle_day(tmp_path, (day + timedelta(days=1)).isoformat())
    assert summary["filled"] == 1
    got = paper.get_order(tmp_path, order["id"])
    assert got["status"] == "filled"
    assert got["fill_price"] == pytest.approx(11.0), "排板成交价就是涨停价, 不叠滑点"
    assert "开过板" in got["reason"]
    assert got["board_filled"] is True


# ── 多账户 (V2) ─────────────────────────────────────────
def test_multi_account_isolation(tmp_path, monkeypatch):
    """两账户完全隔离: 订单/持仓/现金/统计互不可见。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    paper.create_account(tmp_path, 1_000_000, account_id="default", name="主账户")
    paper.create_account(tmp_path, 500_000, account_id="acc_a", name="策略A")

    # 同一标的分别在两个账户各买一笔
    assert paper.evaluate_intraday(tmp_path, {SYM: 10.0}, account_id="default") == []  # 无订单
    o1, err = paper.create_order(tmp_path, SYM, "buy", qty=100, account_id="default")
    o2, err = paper.create_order(tmp_path, SYM, "buy", qty=200, account_id="acc_a")
    assert err is None
    assert len(paper.evaluate_intraday(tmp_path, {SYM: 10.0}, account_id="default")) == 1
    assert len(paper.evaluate_intraday(tmp_path, {SYM: 10.0}, account_id="acc_a")) == 1

    # 订单互不可见
    assert [o["id"] for o in paper.load_orders(tmp_path, "default")] == [o1["id"]]
    assert [o["id"] for o in paper.load_orders(tmp_path, "acc_a")] == [o2["id"]]
    # 持仓互不可见
    assert paper.load_positions(tmp_path, "default")[SYM]["qty"] == 100
    assert paper.load_positions(tmp_path, "acc_a")[SYM]["qty"] == 200
    # 现金互不可见 (含费用扣减不同)
    ov1 = paper.overview(tmp_path, account_id="default")
    ov2 = paper.overview(tmp_path, account_id="acc_a")
    assert ov1["cash"] > ov2["cash"]
    assert ov1["account_name"] == "主账户" and ov2["account_name"] == "策略A"

    # 账户列表与遍历
    assert paper.list_account_ids(tmp_path) == ["default", "acc_a"]
    infos = {a["id"]: a for a in paper.list_accounts(tmp_path)}
    assert set(infos) == {"default", "acc_a"} and infos["acc_a"]["name"] == "策略A"

    # settings 只影响目标账户 (默认已为 True, 这里显式关掉 default 再单独开 acc_a)
    paper.update_settings(tmp_path, "default", queue_limit_orders=False)
    paper.update_settings(tmp_path, "acc_a", queue_limit_orders=True)
    assert paper.get_account(tmp_path, "default")["queue_limit_orders"] is False
    assert paper.get_account(tmp_path, "acc_a")["queue_limit_orders"] is True

    # 净值隔离
    paper.settle_day(tmp_path, day.isoformat(), account_id="default")
    paper.settle_day(tmp_path, day.isoformat(), account_id="acc_a")
    nav1 = paper.load_nav(tmp_path, "default")
    nav2 = paper.load_nav(tmp_path, "acc_a")
    assert len(nav1) == 1 and len(nav2) == 1 and nav1[0]["nav"] != nav2[0]["nav"]


def test_account_id_validation_blocks_traversal(tmp_path):
    import pytest as _pytest
    for bad in ("../evil", "a/b", "", "x" * 33, "a b"):
        with _pytest.raises(ValueError):
            paper.get_account(tmp_path, bad)
        with _pytest.raises(ValueError):
            paper.create_account(tmp_path, 100.0, account_id=bad)


def test_legacy_single_account_layout_migrates(tmp_path, monkeypatch):
    """旧版 data/paper/* 单账户布局首次访问自动迁移到 accounts/default/。"""
    monkeypatch.setattr(paper, "_MIGRATION_DONE", False)
    legacy = tmp_path / "paper"
    legacy.mkdir()
    (legacy / "account.json").write_text(
        __import__("json").dumps({
            "id": "default", "initial_cash": 800000.0, "cash": 750000.0,
            "commission_pct": 0.00025, "stamp_tax_pct": 0.001, "slippage_bps": 5.0,
            "status": "active", "created_at": "2026-09-01T10:00:00",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (legacy / "orders").mkdir()
    (legacy / "orders" / "order_x.json").write_text("{}", encoding="utf-8")

    acc = paper.get_account(tmp_path)
    assert acc is not None and acc["cash"] == 750000.0
    # 物理迁移到位
    assert (tmp_path / "paper" / "accounts" / "default" / "account.json").exists()
    assert (tmp_path / "paper" / "accounts" / "default" / "orders" / "order_x.json").exists()
    assert not (legacy / "account.json").exists()
    # 幂等: 重复访问不报错
    assert paper.get_account(tmp_path)["cash"] == 750000.0


# ── V3 补全: 结算成交留痕 / 自动跟单下单事件 ──────────
def test_day_fill_events_returns_todays_fills(tmp_path, monkeypatch):
    """day_fill_events: 只取指定交易日、kind=fill 的台账行, 转 AlertEvent 同构事件。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    _cap_account(tmp_path)

    # 当日无成交 → 空列表
    assert paper.day_fill_events(tmp_path, day.isoformat()) == []

    _, err = paper.create_order(tmp_path, SYM, "buy", qty=1000, ref_price=10.0)
    assert err is None
    assert len(paper.evaluate_intraday(tmp_path, {SYM: 10.0})) == 1

    events = paper.day_fill_events(tmp_path, day.isoformat())
    assert len(events) == 1
    ev = events[0]
    assert ev["source"] == "paper" and ev["type"] == "fill" and ev["severity"] == "info"
    assert ev["symbol"] == SYM and ev["side"] == "buy" and ev["qty"] == 1000
    assert isinstance(ev["ts"], int) and ev["ts"] > 0
    assert "买入成交" in ev["message"]
    # 幂等 (结算重跑同日不重复追加事件)
    assert paper.day_fill_events(tmp_path, day.isoformat()) == events


def test_auto_order_events_shape(tmp_path):
    """auto_order_events: 订单 → AlertEvent 同构事件, rule_id 从 source 还原。"""
    from app.strategy import paper_auto

    orders = [
        {"symbol": "600000.SH", "side": "buy", "qty": 500,
         "order_type": "next_open", "source": "auto:rule_abc"},
        {"symbol": "000001.SZ", "side": "sell", "qty": 200,
         "order_type": "market", "source": "manual"},
    ]
    events = paper_auto.auto_order_events(orders, account_id="acc1")
    assert len(events) == 2
    buy_ev, sell_ev = events
    assert buy_ev["source"] == "paper" and buy_ev["type"] == "auto_order"
    assert buy_ev["rule_id"] == "rule_abc" and buy_ev["account_id"] == "acc1"
    assert "买入" in buy_ev["message"] and "次日开盘" in buy_ev["message"] and "500股" in buy_ev["message"]
    assert isinstance(buy_ev["ts"], int) and buy_ev["ts"] > 0
    assert sell_ev["rule_id"] == "" and "卖出" in sell_ev["message"] and "即时" in sell_ev["message"]
    # 空列表 → 空
    assert paper_auto.auto_order_events([]) == []


def test_limit_pct_chinext_302():
    # 创业板 302 号段 (2025-02-17 起的 302132.SZ 中航成飞) 为 ±20%
    assert paper.limit_pct("302132.SZ", "stock") == 0.20


def test_limit_pct_star_689():
    # 科创板 689 号段 (存托凭证, 如 689009.SH 九号公司) 为 ±20%,
    # 与 price_limits.board_limit_pct 一致
    assert paper.limit_pct("689009.SH", "stock") == 0.20


# ── 成交事件账户名 / overview 仓位占比 ──────────────────
def test_fill_event_account_name_prefix_and_field(tmp_path, monkeypatch):
    """_fill_event: 带账户名时 message 前缀 [账户名] 且事件带 account_name;
    不带时保持原文案 (向后兼容), account_name 回落 account_id。"""
    day = date(2026, 9, 24)
    monkeypatch.setattr(paper, "cn_today", lambda: day)
    _write_daily(tmp_path, [(day - timedelta(days=1), 10.0, 10.0)])
    _cap_account(tmp_path)
    _, err = paper.create_order(tmp_path, SYM, "buy", qty=1000, ref_price=10.0)
    assert err is None
    assert len(paper.evaluate_intraday(tmp_path, {SYM: 10.0})) == 1

    fill = next(f for f in paper.load_fills(tmp_path) if f.get("kind") == "fill")
    price = float(fill["price"])
    ev = paper._fill_event(fill, "default")
    assert ev["account_name"] == "default"          # 无账户名 → 回落 account_id
    assert ev["message"] == f"模拟盘买入成交 1000股 @ {price:.2f}"   # 无滑点前缀 (向后兼容)

    ev_named = paper._fill_event(fill, "default", account_name="主账户")
    assert ev_named["account_name"] == "主账户"
    assert ev_named["message"] == f"[主账户] 模拟盘买入成交 1000股 @ {price:.2f}"

    # day_fill_events (盘后结算路径) 也带账户名
    acc = paper.get_account(tmp_path)
    paper.save_account(tmp_path, {**acc, "name": "主账户"})
    (ev2,) = paper.day_fill_events(tmp_path, day.isoformat())
    assert ev2["account_name"] == "主账户"
    assert "[主账户]" in ev2["message"]


def test_overview_holdings_position_pct(tmp_path):
    """overview holdings 行带 position_pct (市值 / (现金+市值)); 分母 0 不炸。"""
    acc = _cap_account(tmp_path, cash=100_000.0)
    # 手工造持仓: 1000 股 @ 10 → mv=10000, total=110000 → 9.09%
    root = paper._root(tmp_path)
    (root / "positions.json").write_text(
        __import__("json").dumps(
            {"positions": {SYM: {"asset_type": "stock", "qty": 1000, "avg_cost": 10.0,
                                 "available_qty": 1000, "lots": [{"date": "2026-01-01", "qty": 1000}]}}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ov = paper.overview(tmp_path, {SYM: 10.0})
    h = ov["holdings"][0]
    assert h["position_pct"] == 9.09
    assert ov["market_value"] == 10000.0 and ov["total"] == 110000.0
    assert acc is not None

    # 分母 = 0 (现金 0 + 无持仓) → 全行 0.0, 不抛
    paper.create_account(tmp_path, 100.0, account_id="zero")  # create_account 拒绝 0 本金
    acc0 = paper.get_account(tmp_path, "zero")
    acc0["cash"] = 0.0
    paper.save_account(tmp_path, acc0, "zero")
    (paper._root(tmp_path, "zero") / "positions.json").write_text(
        __import__("json").dumps({"positions": {}}, ensure_ascii=False), encoding="utf-8",
    )
    ov0 = paper.overview(tmp_path, account_id="zero")
    assert ov0["holdings"] == [] and ov0["total"] == 0.0
