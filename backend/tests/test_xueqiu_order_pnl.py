"""雪球跟单每笔盈亏 (v0.3.107, 用户 m12573)。

需求原话: 「雪球跟单里面的，每次账户跟随一次操作，能把每笔这个盈亏给显示出来吗」。

口径:
  - `paper.fill_realized_pnl` 按卖出成交的 order_id 汇总已实现盈亏, FIFO 消耗买入
    批次, 买入成本含买入费、卖出净额扣卖出费 (与 round_trips 同口径);
  - `XueqiuFollowService._enrich_last_orders` 给已成交卖单补 realized_pnl/pnl_pct/pnl_cost;
    买入单、未成交单不带盈亏字段。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

from app.custom.xueqiu_follow import routes as routes_mod
from app.custom.xueqiu_follow.routes import XueqiuFollowService
from app.strategy import paper

SYM = "600519.SH"
D1 = date(2026, 12, 15)
D2 = date(2026, 12, 16)


def _fill(day: date, symbol: str, side: str, qty: int, price: float,
          fee: float = 0.0, order_id: str | None = None, seq: int = 0) -> dict:
    return {
        "seq": int(day.strftime("%Y%m%d")) * 1000 + seq,
        "ts": f"{day.isoformat()}T10:00:00+08:00",
        "date": day.isoformat(),
        "order_id": order_id,
        "symbol": symbol,
        "asset_type": "stock",
        "name": "测试股",
        "side": side,
        "qty": qty,
        "price": price,
        "fee": fee,
        "kind": "fill",
        "detail": None,
    }


def _env(tmp_path: Path) -> Path:
    paper.create_account(tmp_path, 1_000_000.0)
    return tmp_path


def test_fill_realized_pnl_single_round_trip(tmp_path):
    data_dir = _env(tmp_path)
    paper._append_fill(data_dir, _fill(D1, SYM, "buy", 1000, 10.0, fee=5.0, order_id="b1"))
    paper._append_fill(data_dir, _fill(D2, SYM, "sell", 1000, 12.0, fee=6.0, order_id="s1", seq=1))
    out = paper.fill_realized_pnl(data_dir)
    assert set(out) == {"s1"}, out
    # cost = 1000*10 + 5 = 10005; proceeds = 1000*12 - 6 = 11994
    assert out["s1"]["pnl"] == round(11994.0 - 10005.0, 2)
    assert out["s1"]["pnl_pct"] == round(1989.0 / 10005.0 * 100, 2)
    assert out["s1"]["cost"] == 10005.0
    assert out["s1"]["proceeds"] == 11994.0
    assert out["s1"]["qty"] == 1000


def test_fill_realized_pnl_fifo_two_lots(tmp_path):
    data_dir = _env(tmp_path)
    paper._append_fill(data_dir, _fill(D1, SYM, "buy", 100, 10.0, fee=0.0, order_id="b1"))
    paper._append_fill(data_dir, _fill(D1, SYM, "buy", 100, 12.0, fee=0.0, order_id="b2", seq=1))
    paper._append_fill(data_dir, _fill(D2, SYM, "sell", 150, 13.0, fee=0.0, order_id="s1", seq=2))
    out = paper.fill_realized_pnl(data_dir)
    # FIFO: 100 @10 + 50 @12 = 1600 cost, 150*13 = 1950 proceeds → pnl 350
    assert out["s1"]["pnl"] == 350.0
    assert out["s1"]["qty"] == 150


def test_fill_realized_pnl_loss_and_buy_not_listed(tmp_path):
    data_dir = _env(tmp_path)
    paper._append_fill(data_dir, _fill(D1, SYM, "buy", 1000, 10.0, fee=5.0, order_id="b1"))
    paper._append_fill(data_dir, _fill(D2, SYM, "sell", 1000, 9.0, fee=6.0, order_id="s1", seq=1))
    out = paper.fill_realized_pnl(data_dir)
    assert "b1" not in out
    assert out["s1"]["pnl"] < 0


def test_fill_realized_pnl_accumulates_same_order_id(tmp_path):
    data_dir = _env(tmp_path)
    paper._append_fill(data_dir, _fill(D1, SYM, "buy", 1000, 10.0, fee=0.0, order_id="b1"))
    paper._append_fill(data_dir, _fill(D2, SYM, "sell", 400, 11.0, fee=0.0, order_id="s1", seq=1))
    paper._append_fill(data_dir, _fill(D2, SYM, "sell", 600, 12.0, fee=0.0, order_id="s1", seq=2))
    out = paper.fill_realized_pnl(data_dir)
    # 400*1 + 600*2 = 1600
    assert out["s1"]["pnl"] == 1600.0
    assert out["s1"]["qty"] == 1000


def test_enrich_last_orders_adds_realized_pnl_for_filled_sell(tmp_path, monkeypatch):
    svc = XueqiuFollowService(tmp_path)
    orders = {
        "o_sell": {"id": "o_sell", "status": "filled", "filled_at": "2026-12-16T10:00:00+08:00",
                   "fill_price": 12.0},
        "o_buy": {"id": "o_buy", "status": "filled", "fill_price": 10.0},
        "o_pending": {"id": "o_pending", "status": "pending"},
    }
    monkeypatch.setattr(routes_mod.paper, "get_order", lambda data_dir, oid, acc: orders.get(oid))
    monkeypatch.setattr(
        routes_mod.paper, "fill_realized_pnl",
        lambda data_dir, acc=None: {"o_sell": {"pnl": 1989.0, "pnl_pct": 19.88, "cost": 10005.0,
                                                "proceeds": 11994.0, "qty": 1000}},
    )
    targets = [{
        "account": "acc_test",
        "last_orders": [
            {"symbol": SYM, "side": "sell", "qty": 1000, "price": 12.0, "ok": True,
             "order_id": "o_sell", "status": "pending"},
            {"symbol": SYM, "side": "buy", "qty": 1000, "price": 10.0, "ok": True,
             "order_id": "o_buy", "status": "pending"},
            {"symbol": SYM, "side": "sell", "qty": 1000, "price": 12.0, "ok": True,
             "order_id": "o_pending", "status": "pending"},
        ],
    }]
    svc._enrich_last_orders(targets)
    rows = targets[0]["last_orders"]
    assert rows[0]["status"] == "filled"
    assert rows[0]["realized_pnl"] == 1989.0
    assert rows[0]["pnl_pct"] == 19.88
    assert rows[0]["pnl_cost"] == 10005.0
    assert "realized_pnl" not in rows[1]
    assert "realized_pnl" not in rows[2]
