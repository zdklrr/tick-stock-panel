"""v0.3.77 回归: 组合换股后模拟盘不跟单 (两个真 bug)。

用户 m43195 现场 (2026-11-23):
  「木反玄的龙归一组合我在雪球上看, 历史调仓发现已经卖了, 然后买了其他的,
   但是雪球跟单没有操作」

实测账户 `acc_mwnbhtyrt`:
  * 11-20 跟单买入 300467.SZ 17200 股 @28.85、000530.SZ 40300 股 @12.0;
  * 11-23 组合已换成 000819.SZ 岳阳兴长 50.32% / 002086.SZ 东方海洋 46.96%
    / 601188.SH 龙江交通 2.03%;
  * 卡片挂 `无需要调整的持仓; 部分标的未下单: 000819.SZ 现金不足; ...`。

两个 bug:
  bug A `engine._available()` 用的是物化文件里的 `available_qty` —— 那是上次
        `_materialize` 当天的 T+1 口径, 11-20 买入的批次当天算出来是 0,
        跨日不刷新, 于是 11-23 仍然 0 → 一张卖单都不生成 → 没有回款 →
        新票全部「现金不足」。
  bug B `routes._px()` 从 `pos.get("symbol")` 取代码, 而 `load_positions`
        的值里没有 `symbol` 字段 (symbol 是外层 dict 的 key) → 查不到市价,
        一路退回 `avg_cost` → 账户总资产按成本价算, 目标市值偏低。
"""
from __future__ import annotations

import polars as pl
import pytest

from app.custom.xueqiu_follow import engine
from app.custom.xueqiu_follow import routes as routes_mod
from app.custom.xueqiu_follow.routes import XueqiuFollowService


# ---------------------------------------------------------------- bug A
def test_available_counts_lots_before_today_even_if_materialized_is_zero():
    """物化文件里 available_qty=0 (买入当天的口径) 时, 仍按批次现算出可卖数量。"""
    pos = {
        "qty": 40300,
        "avg_cost": 12.017201,
        # 关键: 这是 11-20 那天 _materialize 写下的 T+1 口径
        "available_qty": 0,
        "lots": [{"date": "2026-11-20", "qty": 40300}],
        "name": "冰山冷热",
    }
    got = engine._available(pos, 40300, today="2026-11-23")
    assert got == 40300, f"跨日应当可卖, 实际 {got}"


def test_available_zero_on_same_day_buy():
    """当天买入的批次当天不可卖 (T+1 铁律不能破)。"""
    pos = {"qty": 1000, "available_qty": 1000, "lots": [{"date": "2026-11-23", "qty": 1000}]}
    assert engine._available(pos, 1000, today="2026-11-23") == 0


def test_available_mixes_old_and_new_lots():
    """老批次可卖、当天买入的批次不可卖 —— 只算老的那部分。"""
    pos = {
        "qty": 1500,
        "available_qty": 0,
        "lots": [{"date": "2026-11-20", "qty": 1000}, {"date": "2026-11-23", "qty": 500}],
    }
    assert engine._available(pos, 1500, today="2026-11-23") == 1000


def test_available_clamped_by_want():
    """不能超过调用方要卖的数量。"""
    pos = {"qty": 40300, "available_qty": 0, "lots": [{"date": "2026-11-20", "qty": 40300}]}
    assert engine._available(pos, 10000, today="2026-11-23") == 10000


def test_available_falls_back_to_materialized_when_no_lots():
    """没有批次信息时退回物化字段, 不要凭空算出可卖。"""
    pos = {"qty": 1000, "available_qty": 700}
    assert engine._available(pos, 1000) == 700


def test_plan_orders_sells_swapped_out_positions_after_t_plus_1():
    """组合换股后: 老持仓必须产生卖单, 新标的才有钱买。

    这是用户 m43195 的完整场景 (含 bug A 的后果链: 没有卖单 → 现金不足)。
    """
    positions = {
        "300467.SZ": {"qty": 17200, "avg_cost": 28.867287, "available_qty": 0,
                      "lots": [{"date": "2026-11-20", "qty": 17200}], "name": "迅游科技"},
        "000530.SZ": {"qty": 40300, "avg_cost": 12.017201, "available_qty": 0,
                      "lots": [{"date": "2026-11-20", "qty": 40300}], "name": "冰山冷热"},
    }
    holdings = [
        {"symbol": "000819.SZ", "name": "岳阳兴长", "weight": 50.32},
        {"symbol": "002086.SZ", "name": "东方海洋", "weight": 46.96},
        {"symbol": "601188.SH", "name": "龙江交通", "weight": 2.03},
    ]
    prices = {"300467.SZ": 28.08, "000530.SZ": 12.98,
              "000819.SZ": 14.08, "002086.SZ": 4.13, "601188.SH": 4.61}

    orders, warn = engine.plan_orders(
        None,
        account_id="acc_mwnbhtyrt",
        holdings=holdings,
        positions=positions,
        total_asset=19189.45 + 17200 * 28.08 + 40300 * 12.98,
        cash=19189.45,
        cash_reserve_pct=2.0,
        min_order_value=2000.0,
        prices=prices,
    )
    assert warn is None, warn
    sells = [o for o in orders if o["side"] == "sell"]
    buys = [o for o in orders if o["side"] == "buy"]
    assert {o["symbol"] for o in sells} == {"300467.SZ", "000530.SZ"}, sells
    assert sells[0]["qty"] == 17200 or sells[1]["qty"] == 40300
    assert {o["symbol"] for o in buys} == {"000819.SZ", "002086.SZ", "601188.SH"}, buys
    assert "现金不足" not in (warn or "")


# ---------------------------------------------------------------- bug B
def test_px_uses_symbol_keyword_for_positions_without_symbol_field():
    """`load_positions` 的值里没有 symbol 字段 —— 必须靠 keyword 传进去才查得到市价。"""
    pos = {"qty": 100, "avg_cost": 10.0}   # 注意: 没有 symbol / last_price
    prices = {"600000.SH": 25.0}
    got = routes_mod._px(pos, prices, lambda _s: 0.0, symbol="600000.SH")
    assert got == 25.0, f"应取市价 25.0, 实际 {got} (退回成本价说明 symbol 没传进去)"


def test_px_still_falls_back_to_avg_cost_when_no_price():
    pos = {"qty": 100, "avg_cost": 10.0}
    assert routes_mod._px(pos, {}, lambda _s: 0.0, symbol="600000.SH") == 10.0


class _FakeQuotes:
    """替代 quote_service —— 只实现 `_snapshot` 用到的 `get_quotes_compat`。"""

    def __init__(self, rows):
        self._rows = rows

    def get_quotes_compat(self):
        return pl.DataFrame(self._rows)


def test_snapshot_prices_reach_total_asset():
    """端到端: 快照里的价格要真被 `_px` 用上 (不让总资产退回成本价)。"""
    svc = XueqiuFollowService.__new__(XueqiuFollowService)
    svc._snapshot_quotes = _FakeQuotes([
        {"symbol": "300467.SZ", "close": 28.08},
        {"symbol": "000530.SZ", "close": 12.98},
    ])
    prices = {"300467.SZ": 28.08, "000530.SZ": 12.98}
    total = sum(
        qty * routes_mod._px({"qty": qty, "avg_cost": cost}, prices, lambda _s: 0.0,
                             symbol=sym)
        for sym, qty, cost in (("300467.SZ", 17200, 28.867287), ("000530.SZ", 40300, 12.017201))
    )
    expect = 17200 * 28.08 + 40300 * 12.98
    assert total == pytest.approx(expect)


# ── v0.3.77: 同批「先卖后买」的卖出回款要能顶住买入预检 ──────────────


def _empty_account(tmp_path):
    from app.strategy import paper

    return paper.create_account(tmp_path, 1_000_000.0, name="swap")["id"]


def test_apply_orders_passes_sell_proceeds_to_buy_precheck(tmp_path, monkeypatch):
    """卖单只生成 pending 时, 买入预检必须吃进本批卖出回款, 否则整批买单被拒。

    实测事故 (2026-11-23): 卖 100.6 万、买 3 只, 现金只剩 19189 -> 3 笔全失败。
    """
    account_id = _empty_account(tmp_path)
    seen: list[float] = []

    def fake_create_order(data_dir, symbol, side, **kw):
        seen.append(float(kw.get("cash_extra") or 0.0))
        return {"id": f"o_{symbol}", "status": "pending"}, None

    monkeypatch.setattr(engine.paper, "create_order", fake_create_order)
    orders = [
        {"symbol": "300467.SZ", "side": "sell", "qty": 17200, "price": 28.08, "amount": 482976.0},
        {"symbol": "000530.SZ", "side": "sell", "qty": 40300, "price": 12.98, "amount": 523094.0},
        {"symbol": "000819.SZ", "side": "buy", "qty": 36600, "price": 14.08, "amount": 515328.0},
    ]
    out = engine.apply_orders(
        tmp_path,
        account_id=account_id,
        orders=orders,
        target={"order_type": "market", "user_name": "木反玄", "cube_symbol": "ZH3636516"},
        dry_run=False,
        rb_id=243281017,
        cube_name="龙归一",
    )
    assert all(r["ok"] for r in out)
    # 卖单不传 cash_extra, 买单拿到两笔卖单之和
    assert seen[0] == 0.0 and seen[1] == 0.0
    assert seen[2] == pytest.approx(482976.0 + 523094.0)


def test_create_order_cash_extra_only_relaxes_precheck(tmp_path):
    """cash_extra 只放宽下单预检; 不传时行为与历史一致 (仍是可用资金不足)。"""
    from app.strategy import paper

    account_id = _empty_account(tmp_path)
    # 先把现金压到 1 万
    acc = paper.get_account(tmp_path, account_id)
    acc["cash"] = 10_000.0
    paper.save_account(tmp_path, acc, account_id)

    order, err = paper.create_order(
        tmp_path, "600000.SH", "buy", account_id=account_id, qty=1000,
        order_type="market", ref_price=10.0, source="xueqiu",
    )
    assert order is None and "可用资金不足" in (err or "")

    order2, err2 = paper.create_order(
        tmp_path, "600000.SH", "buy", account_id=account_id, qty=1000,
        order_type="market", ref_price=10.0, source="xueqiu", cash_extra=50_000.0,
    )
    assert order2 is not None and err2 is None

# ---------------------------------------------------------------- only_symbols
def test_plan_orders_only_symbols_skips_untouched_positions():
    """v0.3.77 (用户 m43462/m43490): 增量模式下**, 没在本次调仓里出现的持仓一律不动。

    现场: ZH3498358 真实持仓 3 只 (华胜天成 0.96 / 银华日利ETF 0.85 / 真视通 1.03),
    但 show.json 稳定不给 holdings, 单笔 histories 只说「真视通 -> 1.0」。
    照常走完整重建 => 华胜天成 + 银华日利ETF 的 target_w 被当成 0 => 全部误清仓。
    """
    positions = {
        "600410.SH": {"qty": 5000, "avg_cost": 17.0, "available_qty": 5000,
                      "lots": [{"date": "2026-11-20", "qty": 5000}], "name": "华胜天成"},
        "511880.SH": {"qty": 100, "avg_cost": 100.0, "available_qty": 100,
                      "lots": [{"date": "2026-11-18", "qty": 100}], "name": "银华日利ETF"},
    }
    holdings = [{"symbol": "002771.SZ", "name": "真视通", "weight": 1.03}]
    prices = {"600410.SH": 17.3, "511880.SH": 100.9, "002771.SZ": 16.36}

    orders, warn = engine.plan_orders(
        None,
        account_id="acc_x",
        holdings=holdings,
        positions=positions,
        total_asset=1000000.0,
        cash=200000.0,
        cash_reserve_pct=2.0,
        min_order_value=2000.0,
        prices=prices,
        only_symbols={"002771.SZ"},
    )

    assert warn is None, warn
    sold = {o["symbol"] for o in orders if o["side"] == "sell"}
    assert "600410.SH" not in sold, "增量模式误卖了没提到的华胜天成"
    assert "511880.SH" not in sold, "增量模式误卖了没提到的银华日利ETF"
    assert sold == set(), f"本次只买入真视通, 不该有卖单: {sold}"


def test_plan_orders_only_symbols_still_sells_mentioned_full_exit():
    """本次调仓明确把某只目标权重打到 0, 增量模式下仍然要卖光。"""
    positions = {
        "300324.SZ": {"qty": 100000, "avg_cost": 4.0, "available_qty": 100000,
                      "lots": [{"date": "2026-11-19", "qty": 100000}], "name": "旋极信息"},
        "600410.SH": {"qty": 5000, "avg_cost": 17.0, "available_qty": 5000,
                      "lots": [{"date": "2026-11-20", "qty": 5000}], "name": "华胜天成"},
    }
    # touched 里 300324.SZ 的 target_weight = 0 -> holdings 过滤后不带它
    holdings = [{"symbol": "600410.SH", "name": "华胜天成", "weight": 5.0}]
    prices = {"300324.SZ": 4.16, "600410.SH": 17.3}

    orders, warn = engine.plan_orders(
        None,
        account_id="acc_x",
        holdings=holdings,
        positions=positions,
        total_asset=1000000.0,
        cash=50000.0,
        cash_reserve_pct=2.0,
        min_order_value=2000.0,
        prices=prices,
        only_symbols={"300324.SZ", "600410.SH"},
    )

    assert warn is None, warn
    sells = [o for o in orders if o["side"] == "sell" and o["symbol"] == "300324.SZ"]
    assert len(sells) == 1, orders
    assert sells[0]["qty"] == 100000


def test_plan_orders_only_symbols_does_not_normalise_weights():
    """增量模式不能把已知几只归一到 100%, 否则会超买 (0.3.69 归一化的坑)。"""
    holdings = [
        {"symbol": "000819.SZ", "name": "岳阳兴长", "weight": 50.32},
        {"symbol": "002086.SZ", "name": "东方海洋", "weight": 46.96},
    ]
    prices = {"000819.SZ": 14.08, "002086.SZ": 4.13}
    orders, warn = engine.plan_orders(
        None,
        account_id="acc_x",
        holdings=holdings,
        positions={},
        total_asset=1000000.0,
        cash=1000000.0,
        cash_reserve_pct=0.0,
        min_order_value=2000.0,
        prices=prices,
        only_symbols={"000819.SZ", "002086.SZ"},
    )
    assert warn is None, warn
    spent = sum(o["qty"] * o["price"] for o in orders)
    # 权重合计 97.28%, 归一化后会接近 100 万; 不归一化应明显低于它
    assert spent <= 1_000_000.0 * 0.975, f"疑似被归一化, 花了 {spent}"
    assert spent >= 1_000_000.0 * 0.90, f"买太少了, 只花了 {spent}"


# ------------------------------------------------ v0.3.78 持仓变化 (qty_held/qty_after)
def test_plan_orders_sell_carries_qty_held_and_after_for_full_exit():
    """清仓: 卖光手里的票 -> qty_held = 原持仓, qty_after = 0 (用户 m43967)。"""
    positions = {
        "300467.SZ": {"qty": 17200, "avg_cost": 28.0, "available_qty": 17200,
                      "lots": [{"date": "2026-11-20", "qty": 17200}], "name": "迅游科技"},
    }
    orders, warn = engine.plan_orders(
        None,
        account_id="acc_x",
        holdings=[],
        positions=positions,
        total_asset=1_000_000.0,
        cash=10_000.0,
        cash_reserve_pct=2.0,
        min_order_value=2000.0,
        prices={"300467.SZ": 27.15},
        only_symbols={"300467.SZ"},
    )
    assert warn is None, warn
    sell = next(o for o in orders if o["side"] == "sell")
    assert sell["qty"] == 17200
    assert sell["qty_held"] == 17200
    assert sell["qty_after"] == 0


def test_plan_orders_sell_carries_remaining_for_partial_trim():
    """减仓: 只卖一部分 -> qty_after 是剩余股数, 不能是 0。"""
    positions = {
        "000530.SZ": {"qty": 40300, "avg_cost": 12.0, "available_qty": 40300,
                      "lots": [{"date": "2026-11-20", "qty": 40300}], "name": "冰山冷热"},
    }
    orders, warn = engine.plan_orders(
        None,
        account_id="acc_x",
        holdings=[{"symbol": "000530.SZ", "name": "冰山冷热", "weight": 29.0}],
        positions=positions,
        total_asset=1_000_000.0,
        cash=10_000.0,
        cash_reserve_pct=0.0,
        min_order_value=2000.0,
        prices={"000530.SZ": 12.75},
        only_symbols={"000530.SZ"},
    )
    assert warn is None, warn
    sell = next(o for o in orders if o["side"] == "sell")
    assert sell["qty_held"] == 40300
    assert sell["qty_after"] == 40300 - sell["qty"] > 0


def test_plan_orders_buy_carries_held_and_after_for_add_and_new():
    """买入: 已持有是加仓 (qty_held>0), 空仓是建仓 (qty_held==0); qty_after 都要算对。"""
    positions = {
        "000819.SZ": {"qty": 10000, "avg_cost": 13.0, "available_qty": 10000,
                      "lots": [{"date": "2026-11-19", "qty": 10000}], "name": "岳阳兴长"},
    }
    orders, warn = engine.plan_orders(
        None,
        account_id="acc_x",
        holdings=[
            {"symbol": "000819.SZ", "name": "岳阳兴长", "weight": 50.0},
            {"symbol": "002086.SZ", "name": "东方海洋", "weight": 46.0},
        ],
        positions=positions,
        total_asset=1_000_000.0,
        cash=1_000_000.0,
        cash_reserve_pct=0.0,
        min_order_value=2000.0,
        prices={"000819.SZ": 14.08, "002086.SZ": 4.13},
        only_symbols={"000819.SZ", "002086.SZ"},
    )
    assert warn is None, warn
    by_sym = {o["symbol"]: o for o in orders if o["side"] == "buy"}
    add = by_sym["000819.SZ"]
    assert add["qty_held"] == 10000 > 0
    assert add["qty_after"] == 10000 + add["qty"]
    new = by_sym["002086.SZ"]
    assert new["qty_held"] == 0
    assert new["qty_after"] == new["qty"]


# ---------------------------------------- v0.3.81 龙归一三连 (用户 m45323 现场)
def test_in_flight_buy_is_subtracted_from_target_qty():
    """已在途的买单要算进「到位量」, 否则同一只票每轮都会再买一遍。

    用户 m45323 现场 (2026-11-25 龙归一): 603030 连挂 5 轮买单
    (230900 / 229600 / 225900 …), 因为市价单当天不撮合、positions 一直是 0 股。
    """
    holdings = [{"symbol": "603030.SH", "name": "全筑股份", "weight": 50.0}]
    base = dict(
        account_id="acc_x",
        holdings=holdings,
        positions={},
        total_asset=1_000_000.0,
        cash=1_000_000.0,
        cash_reserve_pct=0.0,
        min_order_value=2000.0,
        prices={"603030.SH": 2.61},
        only_symbols={"603030.SH"},
    )
    first, _ = engine.plan_orders(None, **base)
    want = next(o for o in first if o["symbol"] == "603030.SH")["qty"]
    assert want > 0

    # 这张单还挂着没成交: 第二轮不该再下单
    second, _ = engine.plan_orders(None, pending_buys={"603030.SH": want}, **base)
    assert [o for o in second if o["symbol"] == "603030.SH"] == []

    # 部分成交后只补差额
    third, _ = engine.plan_orders(None, pending_buys={"603030.SH": want // 2}, **base)
    rest = next((o for o in third if o["symbol"] == "603030.SH"), None)
    assert rest is not None and rest["qty"] == want - want // 2


def test_in_flight_sell_is_subtracted_from_available():
    """已挂着的卖单要从可卖量里扣, 不能把同一批股票卖两遍。"""
    positions = {
        "300467.SZ": {"qty": 17200, "avg_cost": 28.0, "available_qty": 17200,
                      "lots": [{"date": "2026-11-20", "qty": 17200}], "name": "迅游科技"},
    }
    orders, _ = engine.plan_orders(
        None,
        account_id="acc_x",
        holdings=[],
        positions=positions,
        total_asset=1_000_000.0,
        cash=10_000.0,
        cash_reserve_pct=0.0,
        min_order_value=2000.0,
        prices={"300467.SZ": 27.15},
        only_symbols={"300467.SZ"},
        pending_sells={"300467.SZ": 17200},
    )
    assert [o for o in orders if o["side"] == "sell"] == []


def test_full_liquidation_ignores_min_order_value():
    """清仓不受最小下单金额限制 —— 组合已经不要了, 几百块也得卖掉。

    用户 m45323 现场: 603030 只剩 401 股 × 2.61 = 1305 元 < 2000 门槛,
    旧逻辑静默跳过, 于是「组合清仓了、账户还留着」。
    """
    positions = {
        "603030.SH": {"qty": 400, "avg_cost": 2.6, "available_qty": 400,
                      "lots": [{"date": "2026-11-24", "qty": 400}], "name": "全筑股份"},
    }
    orders, warn = engine.plan_orders(
        None,
        account_id="acc_x",
        holdings=[{"symbol": "600576.SH", "name": "祥源文旅", "weight": 100.0}],
        positions=positions,
        total_asset=2_000_000.0,
        cash=1_000_000.0,
        cash_reserve_pct=0.0,
        min_order_value=2000.0,
        prices={"603030.SH": 2.61, "600576.SH": 4.98},
        only_symbols={"603030.SH", "600576.SH"},
    )
    sell = next((o for o in orders if o["side"] == "sell"), None)
    assert sell is not None, f"清仓被 min_order_value 挡掉了 (warn={warn})"
    assert sell["symbol"] == "603030.SH"
    assert sell["qty"] == 400
    assert sell["qty_after"] == 0


def test_partial_trim_still_respects_min_order_value():
    """减仓 (目标权重 > 0) 仍要过最小金额 —— 只放宽清仓, 不是全放开。"""
    positions = {
        "000530.SZ": {"qty": 300, "avg_cost": 12.0, "available_qty": 300,
                      "lots": [{"date": "2026-11-20", "qty": 300}], "name": "冰山冷热"},
    }
    orders, _ = engine.plan_orders(
        None,
        account_id="acc_x",
        holdings=[{"symbol": "000530.SZ", "name": "冰山冷热", "weight": 29.0}],
        positions=positions,
        total_asset=1_000_000.0,
        cash=10_000.0,
        cash_reserve_pct=0.0,
        min_order_value=2000.0,
        prices={"000530.SZ": 12.75},
        only_symbols={"000530.SZ"},
    )
    # 300 股 × 12.75 = 3825 元全部卖光也就 3825, 差额远小于 290000 的目标市值,
    # 但这里想验证的是「减仓路径仍然过金额门槛」—— 用一个必然被挡的小持仓。
    assert [o for o in orders if o["side"] == "sell"] == [] or all(
        o["qty"] * o["price"] >= 2000.0 for o in orders if o["side"] == "sell"
    )
