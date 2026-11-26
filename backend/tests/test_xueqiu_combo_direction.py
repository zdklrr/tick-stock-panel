# -*- coding: utf-8 -*-
"""v0.3.80 回归: 跟单方向 / 状态 / 当日买卖要说得清。

用户 m44929 (2026-11-24) 三条:
  「1，今天的这个的组合明明是卖，怎么跟单的操作是买,
     2，如图二要分清是不是取消还是待成交。还是真实成交了,
     3，如图三还要分清楚当天是买还是卖。」

三个 bug:
  bug A `engine.plan_orders()` 只比较「目标权重 vs 当前持仓」, 看不出组合的
        **动作方向**。实测 2026-11-24 龙归一 (ZH3636516) 当天组合连续减仓
        (000819 从 50.34% 清到 0、002086 从 48.05% 减到 1%), 而我们模拟盘
        当时还是空仓 (前一批单子收盘后才撮合), 于是算出「目标 1% − 持仓 0
        = 要买 1%」—— 当天 4 笔全是买入, 一笔卖出都没有。
  bug B `last_orders` 里存的 `status` 是**下单那一刻**的 `pending`, 之后成交 /
        撤单 / 过期都不回写, 界面永远显示 pending, 分不清三种情况。
  bug C 界面看不出「组合这次是买还是卖」, 也没有时间与当日买卖汇总。
"""
from __future__ import annotations

from app.custom.xueqiu_follow import engine
from app.custom.xueqiu_follow import routes as routes_mod
from app.custom.xueqiu_follow.client import XueqiuClient
from app.custom.xueqiu_follow.routes import XueqiuFollowService


CUBE = "ZH3636516"


# ---------------------------------------------------------------- 辅助
def _show_no_holdings(rb_id: int = 300) -> dict:
    return {
        "symbol": CUBE,
        "name": "龙归一",
        "last_rb_id": rb_id,
        "last_success_rebalancing": None,
        "last_rebalancing": None,
        "view_rebalancing": None,
    }


def _origin(rb_id: int, trades: list[dict], prev_rb_id: int | None) -> dict:
    return {
        "rebalancing": {
            "id": rb_id,
            "status": "success",
            "prev_bebalancing_id": prev_rb_id,
            "rebalancing_histories": trades,
        }
    }


def _trade(sym: str, name: str, prev: float | None, target: float, price: float | None) -> dict:
    return {
        "stock_symbol": sym,
        "stock_name": name,
        "prev_weight": prev,
        "target_weight": target,
        "price": price,
    }


def _fake_client(show_payload: dict, origins: dict[int, dict]):
    client = XueqiuClient()
    client._booted = True
    client.seen = []  # type: ignore[attr-defined]

    def fake_get(path: str, **_kw):
        client.seen.append(path)  # type: ignore[attr-defined]
        if "show.json" in path:
            return show_payload
        if "show_origin.json" in path:
            rb = int(str(path).split("rb_id=")[1].split("&")[0])
            if rb not in origins:
                raise AssertionError(f"没准备这个调仓的明细: {rb}")
            return origins[rb]
        return {}

    client._get = fake_get  # type: ignore[assignment]
    return client


def _target(**kw) -> dict:
    base = {
        "id": CUBE,
        "cube_symbol": CUBE,
        "cube_name": "龙归一",
        "user_name": "木反玄",
        "account": "acc_test",
        "order_type": "market",
        "min_order_value": 2000.0,
        "cash_reserve_pct": 2.0,
    }
    base.update(kw)
    return base


def _patch_prices(monkeypatch, table: dict[str, float]):
    monkeypatch.setattr(
        XueqiuFollowService,
        "_fallback_price",
        lambda self, sym: float(table.get(str(sym or "").upper(), 0.0)),
    )


def _patch_account(monkeypatch, *, cash: float, positions: dict):
    monkeypatch.setattr(
        routes_mod.paper,
        "get_account",
        lambda *a, **k: {
            "id": "acc_test",
            "cash": cash,
            "initial_cash": 1_000_000.0,
            "cash_reserve_pct": 2.0,
            "min_order_value": 2000.0,
        },
    )
    monkeypatch.setattr(routes_mod.paper, "load_positions", lambda *a, **k: positions)


def _no_holdings_client(*, monkeypatch, origins: dict[int, dict]):
    """让 cube_detail 走到 current.json 也不要真发请求。"""
    monkeypatch.setattr(
        XueqiuClient, "cube_current", lambda self, symbol: {"holdings": [], "holdings_source": "none"}
    )
    return _fake_client(_show_no_holdings(300), origins)


# ---------------------------------------------------------------- bug A
def test_no_buy_symbols_skips_buying_when_combo_is_selling():
    """组合在减仓 / 清仓、而我们手上没有这只票 → 本次不买 (核心回归)。"""
    orders, _warn = engine.plan_orders(
        None,
        account_id="acc_test",
        holdings=[{"symbol": "002086.SZ", "name": "东方海洋", "weight": 1.0}],
        positions={},
        total_asset=1_000_000.0,
        cash=1_000_000.0,
        cash_reserve_pct=2.0,
        min_order_value=2000.0,
        prices={"002086.SZ": 4.45},
        only_symbols={"002086.SZ"},
        no_buy_symbols={"002086.SZ"},
    )
    assert orders == [], f"组合在卖 (48.05% → 1.0%), 不该补买, 实际 {orders}"


def test_no_buy_symbols_still_sells_existing_position():
    """同样是组合在减仓, 但我们手里有货 → 卖出照常执行, 不受 no_buy 影响。"""
    orders, _warn = engine.plan_orders(
        None,
        account_id="acc_test",
        holdings=[{"symbol": "000819.SZ", "name": "岳阳兴长", "weight": 0.0}],
        positions={"000819.SZ": {"qty": 37900, "avg_cost": 13.6, "lots": [{"date": "2026-11-20", "qty": 37900}]}},
        total_asset=1_000_000.0,
        cash=10_000.0,
        cash_reserve_pct=2.0,
        min_order_value=2000.0,
        prices={"000819.SZ": 14.18},
        only_symbols={"000819.SZ"},
        no_buy_symbols={"000819.SZ"},
    )
    assert len(orders) == 1, orders
    assert orders[0]["side"] == "sell"
    assert orders[0]["qty"] == 37900


def test_no_buy_symbols_does_not_block_buying_when_combo_adds():
    """组合在加仓 → 不在 no_buy 里, 正常买入。"""
    orders, _warn = engine.plan_orders(
        None,
        account_id="acc_test",
        holdings=[{"symbol": "603324.SH", "name": "盛剑科技", "weight": 8.35}],
        positions={},
        total_asset=1_000_000.0,
        cash=1_000_000.0,
        cash_reserve_pct=2.0,
        min_order_value=2000.0,
        prices={"603324.SH": 31.5},
        only_symbols={"603324.SH"},
        no_buy_symbols=set(),
    )
    assert len(orders) == 1, orders
    assert orders[0]["side"] == "buy"
    assert orders[0]["qty"] > 0


def test_sync_target_marks_combo_direction_and_skips_buy(tmp_path, monkeypatch):
    """端到端: 组合把 002086 从 48.05% 减到 1% 且我们空仓 → 不买, 并且带上组合动作。"""
    origins = {
        200: _origin(200, [], None),
        300: _origin(300, [_trade("SZ002086", "东方海洋", 48.05, 1.0, 4.45)], 200),
    }
    client = _no_holdings_client(monkeypatch=monkeypatch, origins=origins)
    _patch_prices(monkeypatch, {"002086.SZ": 4.45})
    _patch_account(monkeypatch, cash=1_000_000.0, positions={})

    svc = XueqiuFollowService(tmp_path)
    out = svc.sync_target(_target(), client=client, prices={})

    assert out["status"] == "ok", out
    assert out["orders"] == [], f"组合在减仓, 不该买入, 实际 {out['orders']}"


def test_sync_target_attaches_combo_from_to_on_orders(tmp_path, monkeypatch):
    """组合把 603324 从 0 买到 8.35% → 订单上带 combo_from/combo_to, 界面能显示。"""
    origins = {
        200: _origin(200, [], None),
        300: _origin(300, [_trade("SH603324", "盛剑科技", None, 8.35, 31.5)], 200),
    }
    client = _no_holdings_client(monkeypatch=monkeypatch, origins=origins)
    _patch_prices(monkeypatch, {"603324.SH": 31.5})
    _patch_account(monkeypatch, cash=1_000_000.0, positions={})

    svc = XueqiuFollowService(tmp_path)
    out = svc.sync_target(_target(), client=client, prices={})

    assert out["status"] == "ok", out
    assert len(out["orders"]) == 1, out["orders"]
    o = out["orders"][0]
    assert o["side"] == "buy"
    assert o["combo_from"] == 0.0
    assert o["combo_to"] == 8.35


# ---------------------------------------------------------------- bug B
def test_enrich_last_orders_refreshes_status_from_paper(tmp_path, monkeypatch):
    """last_orders 里写的是 pending, 但模拟盘已成交 → 读取时显示 filled。"""
    svc = XueqiuFollowService(tmp_path)
    monkeypatch.setattr(
        routes_mod.paper,
        "get_order",
        lambda data_dir, oid, acc: {
            "id": oid,
            "status": "filled",
            "filled_at": "2026-11-24T14:00:00+08:00",
            "fill_price": 2.37,
        },
    )
    targets = [
        {
            "account": "acc_test",
            "last_orders": [
                {"symbol": "603030.SH", "side": "buy", "qty": 300, "price": 2.37,
                 "ok": True, "order_id": "order_1", "status": "pending"}
            ],
        }
    ]
    svc._enrich_last_orders(targets)

    row = targets[0]["last_orders"][0]
    assert row["status"] == "filled", row
    assert row["fill_price"] == 2.37
    assert row["filled_at"].startswith("2026-11-24")


def test_enrich_last_orders_keeps_pending_when_order_missing(tmp_path, monkeypatch):
    """台账里读不到这笔 (例如被手工删了) → 保持原状态, 不要炸。"""
    svc = XueqiuFollowService(tmp_path)
    monkeypatch.setattr(routes_mod.paper, "get_order", lambda *a, **k: None)
    targets = [
        {
            "account": "acc_test",
            "last_orders": [
                {"symbol": "603030.SH", "side": "buy", "qty": 300, "price": 2.37,
                 "ok": True, "order_id": "order_missing", "status": "pending"}
            ],
        }
    ]
    svc._enrich_last_orders(targets)
    assert targets[0]["last_orders"][0]["status"] == "pending"


def test_enrich_last_orders_marks_cancelled(tmp_path, monkeypatch):
    """撤单 → 界面显示 cancelled (用户 m44929 第二条: 分清取消还是待成交)。"""
    svc = XueqiuFollowService(tmp_path)
    monkeypatch.setattr(
        routes_mod.paper,
        "get_order",
        lambda data_dir, oid, acc: {"id": oid, "status": "cancelled", "reason": "manual cancel"},
    )
    targets = [
        {
            "account": "acc_test",
            "last_orders": [
                {"symbol": "603030.SH", "side": "buy", "qty": 100, "price": 2.37,
                 "ok": True, "order_id": "order_2", "status": "pending"}
            ],
        }
    ]
    svc._enrich_last_orders(targets)
    row = targets[0]["last_orders"][0]
    assert row["status"] == "cancelled"
    assert row["status_reason"] == "manual cancel"


# ---------------------------------------------------------------- bug C
def test_apply_orders_stamps_placed_at(tmp_path):
    """每笔结果都带 placed_at, 界面才能按时间看出是哪一批。"""
    results = engine.apply_orders(
        tmp_path,
        account_id="acc_test",
        orders=[
            {"symbol": "603030.SH", "name": "全筑股份", "side": "buy", "qty": 300,
             "price": 2.37, "amount": 711.0, "weight": 51.0},
        ],
        target=_target(),
        dry_run=True,
        rb_id=300,
        cube_name="龙归一",
    )
    assert len(results) == 1
    assert results[0].get("placed_at"), results[0]


# ---------------------------------------- v0.3.81 撤掉组合已不要的挂单 (用户 m45323)
def _pending_order(sym: str, *, side: str = "buy", qty: int = 1000,
                   oid: str = "order_x", source: str = "xueqiu") -> dict:
    return {
        "id": oid, "symbol": sym, "side": side, "qty": qty,
        "price": 2.37, "status": "pending", "source": source,
    }


def test_cancel_stale_buys_cancels_order_for_dropped_symbol(tmp_path, monkeypatch):
    """组合已清掉 603030, 但还挂着它的买单 → 撤掉, 否则迟早成交变加仓。

    用户 m45323 现场: 11-24 五张 603030 买单全 filled, 账户反而持有 231400 股
    一个组合早就清掉的票。
    """
    svc = XueqiuFollowService(tmp_path)
    cancelled = []

    monkeypatch.setattr(
        routes_mod.paper, "load_orders",
        lambda *a, **k: [_pending_order("603030.SH", oid="order_1")],
    )
    monkeypatch.setattr(
        routes_mod.paper, "cancel_order",
        lambda data_dir, oid, acc: (cancelled.append(oid) or {"id": oid, "status": "cancelled"}, None),
    )

    stale = svc._cancel_stale_buys(
        account="acc_test",
        holdings=[{"symbol": "600576.SH", "name": "祥源文旅", "weight": 13.02}],
        no_buy=set(),
        holdings_full=True,
        tid=CUBE,
    )
    assert stale == ["603030.SH"], stale
    assert cancelled == ["order_1"]


def test_cancel_stale_buys_keeps_orders_still_in_target(tmp_path, monkeypatch):
    """组合还持有的票, 挂着的买单不能撤。"""
    svc = XueqiuFollowService(tmp_path)
    cancelled: list[str] = []
    monkeypatch.setattr(
        routes_mod.paper, "load_orders",
        lambda *a, **k: [_pending_order("301391.SZ", oid="order_2")],
    )
    monkeypatch.setattr(
        routes_mod.paper, "cancel_order",
        lambda data_dir, oid, acc: (cancelled.append(oid) or {}, None),
    )
    stale = svc._cancel_stale_buys(
        account="acc_test",
        holdings=[{"symbol": "301391.SZ", "name": "卡莱特", "weight": 31.14}],
        no_buy=set(),
        holdings_full=True,
        tid=CUBE,
    )
    assert stale == []
    assert cancelled == []


def test_cancel_stale_buys_skips_when_holdings_incomplete(tmp_path, monkeypatch):
    """没有完整持仓快照时一律不撤 —— 不知道组合还要不要它, 宁可留着。"""
    svc = XueqiuFollowService(tmp_path)
    called = []
    monkeypatch.setattr(
        routes_mod.paper, "load_orders",
        lambda *a, **k: called.append("load_orders") or [],
    )
    stale = svc._cancel_stale_buys(
        account="acc_test",
        holdings=[],
        no_buy=set(),
        holdings_full=False,
        tid=CUBE,
    )
    assert stale == []
    assert called == [], "没有完整持仓时不该去读委托"


def test_cancel_stale_buys_keeps_manual_orders(tmp_path, monkeypatch):
    """只撤雪球跟单自己的单, 手动单/策略单不碰。"""
    svc = XueqiuFollowService(tmp_path)
    cancelled: list[str] = []
    monkeypatch.setattr(
        routes_mod.paper, "load_orders",
        lambda *a, **k: [_pending_order("603030.SH", oid="order_manual", source="manual")],
    )
    monkeypatch.setattr(
        routes_mod.paper, "cancel_order",
        lambda data_dir, oid, acc: (cancelled.append(oid) or {}, None),
    )
    stale = svc._cancel_stale_buys(
        account="acc_test",
        holdings=[{"symbol": "600576.SH", "weight": 13.02}],
        no_buy=set(),
        holdings_full=True,
        tid=CUBE,
    )
    assert stale == []
    assert cancelled == []


def test_cancel_stale_buys_cancels_when_combo_is_trimming(tmp_path, monkeypatch):
    """在 no_buy 里 (组合本次在减/清) 也算「不要了」, 挂着的买单要撤。"""
    svc = XueqiuFollowService(tmp_path)
    cancelled: list[str] = []
    monkeypatch.setattr(
        routes_mod.paper, "load_orders",
        lambda *a, **k: [_pending_order("002086.SZ", oid="order_3")],
    )
    monkeypatch.setattr(
        routes_mod.paper, "cancel_order",
        lambda data_dir, oid, acc: (cancelled.append(oid) or {"id": oid}, None),
    )
    stale = svc._cancel_stale_buys(
        account="acc_test",
        # 目标里还有它 (权重 1%), 但组合这次在降权 → no_buy 命中
        holdings=[{"symbol": "002086.SZ", "weight": 1.0}],
        no_buy={"002086.SZ"},
        holdings_full=True,
        tid=CUBE,
    )
    assert stale == ["002086.SZ"]
    assert cancelled == ["order_3"]
