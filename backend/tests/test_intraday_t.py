"""做T扩展的回归测试。

覆盖面:
- 选股过滤 (隔夜跌幅/价格带/北交所/ST)
- 决策优先级 (止损 > 到期 > 换出 > 高抛 > 回补 > 建仓) 与 T+1 限制
- 强制回补铁律 (14:55 必须买回)
- 配置/状态落盘的夹取与跨日滚动

所有用例的数量都取 ≥ 10000 股 —— 下单金额要越过 `min_order_value`(5000 元)
门槛，否则引擎会按设计直接跳过（那是另一条独立用例）。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import polars as pl
import pytest

from app.custom.intraday_t import engine, store

DAY = date(2026, 12, 2)
PARAMS = dict(store.DEFAULT_PARAMS)
QTY = 10000


def _at(hh: int, mm: int) -> datetime:
    return datetime(2026, 12, 2, hh, mm)


# ── 选股 ────────────────────────────────────────────────


def _frame(rows: list[tuple[str, float, float, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "close": [r[1] for r in rows],
            "change_pct": [r[2] for r in rows],
            "amount": [r[3] for r in rows],
        }
    )


def test_filter_keeps_only_prev_drop_candidates():
    frame = _frame([
        ("600000.SH", 10.0, -3.0, 5e8),
        ("600001.SH", 10.0, -1.0, 5e8),   # 跌幅不够
        ("600002.SH", 10.0, 2.0, 5e8),    # 上涨
    ])
    out = engine.filter_candidates(frame, PARAMS, {})
    assert out["symbol"].to_list() == ["600000.SH"]


def test_filter_excludes_bj_and_st():
    frame = _frame([
        ("920118.BJ", 10.0, -5.0, 5e8),   # 北交所
        ("830799.BJ", 10.0, -5.0, 5e8),   # 北交所
        ("600003.SH", 10.0, -5.0, 5e8),   # ST
        ("600004.SH", 10.0, -5.0, 5e8),   # 正常
    ])
    names = {"600003.SH": "ST某某", "600004.SH": "正常股份"}
    out = engine.filter_candidates(frame, PARAMS, names)
    assert out["symbol"].to_list() == ["600004.SH"]


def test_filter_price_band():
    frame = _frame([
        ("600005.SH", 1.2, -5.0, 5e8),    # 低于 min_price
        ("600006.SH", 500.0, -5.0, 5e8),  # 高于 max_price
        ("600007.SH", 20.0, -5.0, 5e8),
    ])
    out = engine.filter_candidates(frame, PARAMS, {})
    assert out["symbol"].to_list() == ["600007.SH"]


def test_filter_empty_frame_returns_typed_empty():
    out = engine.filter_candidates(pl.DataFrame(), PARAMS, {})
    assert out.is_empty()
    # v0.3.89 (用户 m51898): 新增 amp 列, 振幅是选「适合做T的票」的主指标
    assert out.columns == ["symbol", "prev_close", "prev_chg", "prev_amount", "amp"]


def test_filter_ranks_by_amplitude_times_amount():
    """振幅 × 成交额 决定排序 (用户 m51898「股票活跃, 振幅较大适合做t的」)。

    实证 19 天分钟: 同批候选按「振幅(20日) × 成交额」取每日 top1 → 均 +1.046% /
    胜率 78.9%; 按「跌幅最深」只有 +0.716% / 68.4%。所以跌幅够深只是入场券,
    真正决定谁排第一的是振幅与活跃度。
    """
    frame = _frame([
        ("600010.SH", 10.0, -2.5, 3e8),   # 振幅小
        ("600011.SH", 10.0, -2.5, 3e8),   # 振幅大
        ("600012.SH", 10.0, -2.5, 3e8),   # 振幅中等
    ])
    amps = {"600010.SH": 4.0, "600011.SH": 12.0, "600012.SH": 8.0}
    out = engine.filter_candidates(frame, PARAMS, {}, amps)
    assert out["symbol"].to_list() == ["600011.SH", "600012.SH", "600010.SH"]
    assert out["amp"].to_list() == [12.0, 8.0, 4.0]


def test_filter_drops_low_amplitude():
    """振幅低于 amp_min_pct 的票直接淘汰 —— 扣掉 0.53% 成本后不剩什么。"""
    frame = _frame([
        ("600020.SH", 10.0, -5.0, 5e8),
        ("600021.SH", 10.0, -5.0, 5e8),
    ])
    amps = {"600020.SH": 1.5, "600021.SH": 9.0}
    out = engine.filter_candidates(frame, PARAMS, {}, amps)
    assert out["symbol"].to_list() == ["600021.SH"]


def test_filter_keeps_unknown_amplitude():
    """振幅数据还没到的票不直接丢 (排在最后), 否则数据延迟会让当天池子空掉。"""
    frame = _frame([
        ("600030.SH", 10.0, -5.0, 5e8),
        ("600031.SH", 10.0, -5.0, 5e8),
    ])
    out = engine.filter_candidates(frame, PARAMS, {}, {"600030.SH": 9.0})
    assert set(out["symbol"].to_list()) == {"600030.SH", "600031.SH"}
    assert out["symbol"].to_list()[0] == "600030.SH"


# ── 时间 ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("hh", "mm", "expected"),
    [
        (9, 29, False), (9, 30, True), (10, 0, True),
        (11, 30, True), (11, 31, False), (12, 0, False),
        (13, 0, True), (14, 59, True), (15, 0, True), (15, 1, False),
    ],
)
def test_in_session(hh, mm, expected):
    assert engine.in_session(_at(hh, mm)) is expected


# ── 决策 ────────────────────────────────────────────────


def _positions(qty: int = QTY, cost: float = 10.0, lot_day: str = "2026-12-01") -> dict:
    return {"600000.SH": {
        "asset_type": "stock", "qty": qty, "avg_cost": cost,
        "available_qty": qty, "lots": [{"date": lot_day, "qty": qty}],
    }}


def _decide(**over):
    base = dict(
        now=_at(10, 30), day=DAY, params=PARAMS, pool=["600000.SH"],
        prices={"600000.SH": 10.0}, vwaps={"600000.SH": 10.0},
        positions=_positions(), available={"600000.SH": QTY},
        equity=1_000_000.0, cash=900_000.0, state={},
    )
    base.update(over)
    return engine.decide(**base)


def test_stop_loss_exits_position_first():
    acts = _decide(prices={"600000.SH": 9.0})   # −10% ≤ −7%
    assert acts[0].side == "sell" and acts[0].kind == "intraday_t_stop"
    assert acts[0].qty == QTY


def test_take_profit_exits_position():
    acts = _decide(prices={"600000.SH": 12.0})  # +20% ≥ +15%
    assert acts[0].side == "sell" and acts[0].qty == QTY


def test_expired_hold_rotates_out():
    acts = _decide(
        positions=_positions(lot_day="2026-11-20"),
        prices={"600000.SH": 10.0},
    )
    assert acts[0].kind == "intraday_t_rotate"
    assert "到期换股" in acts[0].reason


def test_today_lot_cannot_be_sold_t_plus_1():
    acts = _decide(
        positions=_positions(lot_day="2026-12-02"),
        available={"600000.SH": 0},
        prices={"600000.SH": 9.0},
    )
    assert all(a.side != "sell" for a in acts)


def test_high_sell_triggers_above_vwap():
    acts = _decide(prices={"600000.SH": 10.10})   # +1.0% ≥ +0.5%
    sells = [a for a in acts if a.kind == "intraday_t_sell"]
    assert len(sells) == 1
    assert sells[0].qty == 3000                   # 10000 × 30%


def test_hold_not_in_pool_can_still_do_t():
    """底仓不在今日选股池时, 只要 t_ok 里有它就能做T。

    v0.3.89 (用户 m51759) 的致命 bug 回归: 原实现把「今日选股池」当成「可做T
    范围」, 而池内票次日留存率实测只有 2.4% → 底仓永远等不到能做T那天, 三周
    零一笔回转。选股池只决定「今天能新建哪些底仓」。
    """
    acts = _decide(
        pool=[],                                   # 今日池里没有这只票
        t_ok={"600000.SH"},                        # 但持仓昨日跌够 → 可做T
        prices={"600000.SH": 10.10},
    )
    sells = [a for a in acts if a.kind == "intraday_t_sell"]
    assert len(sells) == 1 and sells[0].qty == 3000


def test_hold_not_in_t_ok_is_only_held():
    """有底仓但今日不做T (昨日没跌到阈值) → 只持有, 不高抛也不卖。"""
    acts = _decide(
        pool=[],
        t_ok=set(),
        prices={"600000.SH": 10.10},
    )
    assert acts == []


def test_hold_not_in_pool_is_not_rotated_out():
    """不在池里 ≠ 该换股。退出只看止损/止盈/到期, 否则底仓活不到能做T那天。"""
    acts = _decide(pool=[], t_ok=set(), prices={"600000.SH": 10.0})
    assert not [a for a in acts if a.kind == "intraday_t_rotate"]


def test_expired_hold_still_rotates_without_pool():
    """到期换股仍然生效 (不依赖选股池)。"""
    acts = _decide(
        pool=[],
        t_ok=set(),
        positions=_positions(lot_day="2026-11-20"),   # 持有 > 5 个交易日
        prices={"600000.SH": 10.0},
    )
    rots = [a for a in acts if a.kind == "intraday_t_rotate"]
    assert len(rots) == 1 and "到期换股" in rots[0].reason


def test_no_sell_below_threshold():
    acts = _decide(prices={"600000.SH": 10.02})   # +0.2% < +0.5%
    assert not [a for a in acts if a.kind == "intraday_t_sell"]


def test_buyback_triggers_below_vwap():
    acts = _decide(
        positions={},
        available={},
        state={"joins": {"600000.SH": {
            "date": DAY.isoformat(), "sell_px": 10.2, "qty": 3000,
        }}},
        prices={"600000.SH": 9.85},               # −1.5% ≤ −1.0%
    )
    assert len(acts) == 1
    assert acts[0].kind == "intraday_t_buyback" and acts[0].qty == 3000


def test_force_buyback_after_1455_even_without_dip():
    acts = _decide(
        positions={},
        available={},
        state={"joins": {"600000.SH": {
            "date": DAY.isoformat(), "sell_px": 10.2, "qty": 3000,
        }}},
        now=_at(14, 56),
        prices={"600000.SH": 10.5},               # 没有低吸也要回补
    )
    assert len(acts) == 1 and acts[0].kind == "intraday_t_buyback"


def test_no_action_before_first_action_hm():
    acts = _decide(now=_at(9, 40), positions={}, available={},
                   prices={"600000.SH": 9.5})
    assert acts == []


def test_seed_position_only_below_vwap():
    acts = _decide(positions={}, available={}, prices={"600000.SH": 10.2})
    assert acts == []                             # 高于均价 → 不追
    acts = _decide(positions={}, available={}, prices={"600000.SH": 9.85})
    seeds = [a for a in acts if a.kind == "intraday_t_seed"]
    assert len(seeds) == 1 and seeds[0].side == "buy"


def test_small_order_is_skipped():
    """金额低于 min_order_value 的调仓一律跳过（避免碎单被手续费吃掉）。"""
    acts = _decide(
        positions=_positions(qty=100, cost=10.0),
        available={"600000.SH": 100},
        prices={"600000.SH": 10.10},
    )
    assert not [a for a in acts if a.kind == "intraday_t_sell"]


def test_trim_excess_positions_beyond_pool_size():
    """v0.3.92 (用户 m53723): 持仓数超过 pool_size 时要减到刚好不超。

    现场: NAS 做T账户 12-02 建了 7 只底仓(pool_size 当天还是 8), 之后 pool_size
    收紧到 2, 但已有持仓不受影响 —— 退出只看止损/止盈/到期, 于是 7 只要躺到
    12-09 才分批到期, 期间「池 2 只」形同虚设, T仓也被摊薄到赚不到钱。
    """
    many = {
        f"60000{i}.SH": {
            "asset_type": "stock", "qty": 1000, "avg_cost": 10.0,
            "available_qty": 1000, "lots": [{"date": "2026-12-01", "qty": 1000}],
        }
        for i in range(5)
    }
    acts = _decide(
        positions=many,
        available={s: 1000 for s in many},
        pool=[],
        t_ok=set(),
        prices={s: 10.0 for s in many},
        vwaps={s: 10.0 for s in many},
    )
    trims = [a for a in acts if a.kind == "intraday_t_trim"]
    # pool_size=2 → 5 只要减 3 只
    assert len(trims) == 3, [a.reason for a in acts]
    assert all(a.side == "sell" for a in trims)
    assert all("底仓超限减仓" in a.reason and "上限 2 只" in a.reason for a in trims)


def test_trim_prefers_worst_performer_first():
    """超限减仓先卖浮亏最大的那只 (跌幅刻意控制在止损线 −7% 以内)。"""
    pos = {
        "600000.SH": {"asset_type": "stock", "qty": 1000, "avg_cost": 10.0,
                      "available_qty": 1000, "lots": [{"date": "2026-12-01", "qty": 1000}]},
        "600001.SH": {"asset_type": "stock", "qty": 1000, "avg_cost": 10.0,
                      "available_qty": 1000, "lots": [{"date": "2026-12-01", "qty": 1000}]},
        "600002.SH": {"asset_type": "stock", "qty": 1000, "avg_cost": 10.0,
                      "available_qty": 1000, "lots": [{"date": "2026-12-01", "qty": 1000}]},
    }
    acts = _decide(
        positions=pos,
        available={s: 1000 for s in pos},
        pool=[],
        t_ok=set(),
        prices={"600000.SH": 10.0, "600001.SH": 9.5, "600002.SH": 10.5},
        vwaps={s: 10.0 for s in pos},
    )
    trims = [a for a in acts if a.kind == "intraday_t_trim"]
    assert len(trims) == 1
    assert trims[0].symbol == "600001.SH"   # −5% 最差


def test_trim_skips_t_plus_1_locked_lot():
    """今天刚建的底仓卖不掉 (T+1), 不因超限而违规下单。"""
    pos = {
        "600000.SH": {"asset_type": "stock", "qty": 1000, "avg_cost": 10.0,
                      "available_qty": 0, "lots": [{"date": "2026-12-02", "qty": 1000}]},
        "600001.SH": {"asset_type": "stock", "qty": 1000, "avg_cost": 10.0,
                      "available_qty": 1000, "lots": [{"date": "2026-12-01", "qty": 1000}]},
        "600002.SH": {"asset_type": "stock", "qty": 1000, "avg_cost": 10.0,
                      "available_qty": 1000, "lots": [{"date": "2026-12-01", "qty": 1000}]},
    }
    acts = _decide(
        positions=pos,
        available={"600000.SH": 0, "600001.SH": 1000, "600002.SH": 1000},
        pool=[],
        t_ok=set(),
        prices={s: 10.0 for s in pos},
        vwaps={s: 10.0 for s in pos},
    )
    trims = [a for a in acts if a.kind == "intraday_t_trim"]
    assert len(trims) == 1
    assert trims[0].symbol != "600000.SH"


def test_no_trim_when_within_limit():
    """持仓没超限时绝不多卖。"""
    acts = _decide(
        positions=_positions(),
        available={"600000.SH": QTY},
        pool=["600000.SH"],
        prices={"600000.SH": 10.0},
    )
    assert not [a for a in acts if a.kind == "intraday_t_trim"]


def test_sells_sorted_before_buys():
    acts = _decide(
        positions=_positions(),
        available={"600000.SH": QTY},
        pool=["600000.SH", "600001.SH"],
        prices={"600000.SH": 10.10, "600001.SH": 9.85},
        vwaps={"600000.SH": 10.0, "600001.SH": 10.0},
    )
    sides = [a.side for a in acts]
    assert "sell" in sides and "buy" in sides
    assert sides == sorted(sides, key=lambda s: 0 if s == "sell" else 1)


# ── 纯函数 ──────────────────────────────────────────────


def test_vwap_uses_lot_unit_of_volume():
    frame = pl.DataFrame({
        "symbol": ["600000.SH"],
        "amount": [10_000_000.0],   # 1000 万元
        "volume": [100_000.0],      # 10 万手 = 1000 万股
    })
    # 10_000_000 / (100_000 × 100) = 1.0 元/股
    assert engine.vwap_from_daily(frame)["600000.SH"] == pytest.approx(1.0)


def test_action_token_is_stable_and_day_scoped():
    a = engine.Action("600000.SH", "sell", 300, "x", "intraday_t_sell")
    assert a.token("2026-12-02") == a.token("2026-12-02")
    assert a.token("2026-12-02") != a.token("2026-12-03")


def test_limit_up_price_uses_board_specific_pct():
    # 创业板 20%、主板 10%
    assert engine.limit_up_price(10.0, "300750.SZ", DAY, None) == pytest.approx(12.0)
    assert engine.limit_up_price(10.0, "600000.SH", DAY, None) == pytest.approx(11.0)


# ── 配置 / 状态 ─────────────────────────────────────────


def test_default_config_is_safe(tmp_path: Path):
    config = store.load_config(tmp_path)
    assert config["enabled"] is False
    assert config["dry_run"] is True
    assert config["accounts"] == []
    assert config["interval_seconds"] == 30


def test_interval_is_clamped(tmp_path: Path):
    store.save_config(tmp_path, {"interval_seconds": 1})
    assert store.load_config(tmp_path)["interval_seconds"] == store.MIN_INTERVAL_SECONDS
    store.save_config(tmp_path, {"interval_seconds": 99999})
    assert store.load_config(tmp_path)["interval_seconds"] == store.MAX_INTERVAL_SECONDS


def test_params_partial_update_keeps_others(tmp_path: Path):
    store.save_config(tmp_path, {"params": {"t_ratio_pct": 20.0}})
    params = store.load_config(tmp_path)["params"]
    assert params["t_ratio_pct"] == 20.0
    assert params["sell_above_vwap_pct"] == store.DEFAULT_PARAMS["sell_above_vwap_pct"]


def test_invalid_params_fall_back_to_default(tmp_path: Path):
    store.save_config(tmp_path, {"params": {"pool_size": "abc", "stop_loss_pct": 5.0}})
    params = store.load_config(tmp_path)["params"]
    assert params["pool_size"] == store.DEFAULT_PARAMS["pool_size"]
    assert params["stop_loss_pct"] == 0.0          # 正数被夹到 0（止损不能为正）


def test_roll_state_clears_daily_but_keeps_joins(tmp_path: Path):
    state = store.load_state(tmp_path)
    state["pool"] = [{"symbol": "600000.SH"}]
    state["joins"] = {"600000.SH": {"date": "2026-12-01", "sell_px": 10.0, "qty": 100}}
    state["rounds"] = [{"symbol": "600000.SH", "pnl_pct": 1.0}]
    state, changed = store.roll_state(state, "2026-12-02")
    assert changed is True
    assert state["pool"] == []
    assert state["rounds"] == []
    assert state["joins"]                     # joins 由 service 结算后清理


def test_state_roundtrip(tmp_path: Path):
    state = store.load_state(tmp_path)
    state["pool"] = [{"symbol": "600000.SH", "prev_chg": -3.0}]
    store.save_state(tmp_path, state)
    again = store.load_state(tmp_path)
    assert again["pool"] == [{"symbol": "600000.SH", "prev_chg": -3.0}]
    on_disk = json.loads(
        (tmp_path / "user_data" / "extensions" / "intraday_t" / "state.json")
        .read_text(encoding="utf-8")
    )
    assert on_disk["pool"][0]["symbol"] == "600000.SH"
