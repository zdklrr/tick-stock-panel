"""「今日已清仓」列表 (v0.3.61, 用户 m37052)。

需求原话: 「当天的票，最好也能显示在持仓中，可以单独弄一期为今日已清仓的票。
然后可以看到这个票总的盈亏，以及今日的盈亏，就跟同花顺手机界面显示的那种」。

口径要点:
  - 今天有卖出的标的都列出来; 当天卖光或部分卖出都算 (v0.3.105 用户 m12552:
    部分卖出的也要进卡片, 否则卡片合计和账户 day_pnl 对不上), 剩余持仓由
    still_held/remaining_qty 标明。
  - 每行同时给两个盈亏: pnl = 这趟总盈亏 (卖出净额 - 买入成本, 含费用);
    day_pnl = 今日盈亏 (卖出净额 - 昨收×股数), 当天买当天卖的基准用买入价。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.strategy import paper
from app.tickflow.repository import DataStore, KlineRepository

SYM = "600519.SH"
SYM2 = "000001.SZ"
D_PREV = date(2026, 11, 13)
D_TODAY = date(2026, 11, 16)


def _write_daily(tmp_path: Path, rows) -> None:
    """rows: [(symbol, day, open, close)]"""
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_daily(pl.DataFrame({
        "symbol": [r[0] for r in rows],
        "date": [r[1] for r in rows],
        "open": [r[2] for r in rows],
        "high": [max(r[2], r[3]) for r in rows],
        "low": [min(r[2], r[3]) for r in rows],
        "close": [r[3] for r in rows],
        "volume": [10000.0] * len(rows),
        "amount": [r[3] * 10000.0 for r in rows],
    }))


def _fill(day: date, symbol: str, side: str, qty: int, price: float,
          fee: float = 0.0, detail: dict | None = None, seq: int = 0) -> dict:
    return {
        "seq": int(day.strftime("%Y%m%d")) * 1000 + seq,
        "ts": f"{day.isoformat()}T10:00:00+08:00",
        "date": day.isoformat(),
        "order_id": None,
        "symbol": symbol,
        "asset_type": "stock",
        "name": "测试股" if symbol == SYM else "平安银行",
        "side": side,
        "qty": qty,
        "price": price,
        "fee": fee,
        "detail": detail,
    }


@pytest.fixture
def env(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(paper, "cn_today", lambda: D_TODAY)
    _write_daily(tmp_path, [
        (SYM, D_PREV, 10.0, 10.0),
        (SYM, D_TODAY, 12.0, 12.5),
        (SYM2, D_PREV, 5.0, 5.0),
        (SYM2, D_TODAY, 5.2, 5.3),
    ])
    paper.create_account(tmp_path, 1_000_000.0)
    return tmp_path


def _append(data_dir: Path, *fills: dict) -> None:
    for f in fills:
        paper._append_fill(data_dir, f)
    paper.rebuild_positions(data_dir)


def test_closed_today_reports_both_pnl(env):
    """昨天买、今天卖光: pnl 是这趟总盈亏, day_pnl 只算今天(相对昨收)。"""
    data_dir = env
    _append(data_dir,
            _fill(D_PREV, SYM, "buy", 1000, 10.0, fee=5.0),
            _fill(D_TODAY, SYM, "sell", 1000, 12.5, fee=6.0, seq=1,
                  detail={"kind": "plan_sell", "trigger": "触及目标1 12.50 减半"}))

    rows = paper.closed_today(data_dir)

    assert len(rows) == 1
    r = rows[0]
    assert r["symbol"] == SYM
    assert r["qty"] == 1000
    # 总盈亏 = 卖出净额 - 买入成本(含费) = 12.5*1000-6 - (10*1000+5) = 12494-10005
    assert r["pnl"] == pytest.approx(2_489.0, abs=0.01)
    # 今日盈亏 = 相对昨收 10.0 的涨幅部分 = 12494 - 10000
    assert r["day_pnl"] == pytest.approx(2_494.0, abs=0.01)
    assert r["prev_close"] == pytest.approx(10.0)
    assert r["avg_cost"] == pytest.approx(10.005, abs=0.001)
    assert r["sell_price"] == pytest.approx(12.494, abs=0.001)
    assert "目标1" in r["reasons"][0]
    assert r["name"] == "测试股"


def test_closed_today_includes_partially_held(env):
    """v0.3.105 (用户 m12552): 部分卖出也要列进「今日已清仓」卡片。

    还有剩余持仓的标的不消失 (持仓表里也有它), 但今日已卖出的那部分已实现
    盈亏必须能看到, 否则卡片合计与账户级 day_pnl 对不上。
    剩余持仓的浮动盈亏在持仓表里, 这里只统计已卖出部分。
    """
    data_dir = env
    _append(data_dir,
            _fill(D_PREV, SYM, "buy", 1000, 10.0, fee=5.0),
            _fill(D_TODAY, SYM, "sell", 400, 12.5, fee=2.0, seq=1))

    rows = paper.closed_today(data_dir)
    assert len(rows) == 1
    r = rows[0]
    assert r["symbol"] == SYM
    assert r["qty"] == 400                 # 今日只卖了 400 股
    assert r["still_held"] is True
    assert r["remaining_qty"] == 600
    # 已实现部分: 这趟 = 400*(12.5 - 2/400) - 400*(10 + 5/1000) = 4998 - 4002
    assert r["pnl"] == pytest.approx(996.0, abs=0.01)
    # 今日盈亏 = 卖出净额 - 昨收*400 = 4998 - 4000
    assert r["day_pnl"] == pytest.approx(998.0, abs=0.01)


def test_closed_today_fully_sold_marks_not_held(env):
    """卖光时 still_held False / remaining_qty 0, 与旧行为一致。"""
    data_dir = env
    _append(data_dir,
            _fill(D_PREV, SYM, "buy", 1000, 10.0, fee=5.0),
            _fill(D_TODAY, SYM, "sell", 1000, 12.5, fee=6.0, seq=1))

    rows = paper.closed_today(data_dir)
    assert len(rows) == 1
    assert rows[0]["still_held"] is False
    assert rows[0]["remaining_qty"] == 0


def test_closed_today_intraday_buy_sell_uses_cost_basis(env):
    """当天买当天卖: 没有昨收, 今日盈亏基准用买入价 (只算价差减去费用)。"""
    data_dir = env
    _append(data_dir,
            _fill(D_TODAY, SYM2, "buy", 1000, 5.0, fee=5.0),
            _fill(D_TODAY, SYM2, "sell", 1000, 5.3, fee=6.0, seq=1))

    rows = paper.closed_today(data_dir)

    assert len(rows) == 1
    r = rows[0]
    assert r["symbol"] == SYM2
    assert r["open_date"] == D_TODAY.isoformat()
    assert r["hold_days"] == 0
    # 买入成本 5005, 卖出净额 5294 -> 总盈亏 289
    assert r["pnl"] == pytest.approx(289.0, abs=0.01)
    # 无昨收: 基准=成本价 5.005 -> day_pnl 与 pnl 一致
    assert r["day_pnl"] == pytest.approx(289.0, abs=0.01)


def test_closed_today_respects_price_map(env):
    """传实时价时, 昨收取「实时价对应的前一交易日」, 避免把今天涨幅算进昨日基准。"""
    data_dir = env
    _append(data_dir,
            _fill(D_PREV, SYM, "buy", 1000, 10.0, fee=5.0),
            _fill(D_TODAY, SYM, "sell", 1000, 12.5, fee=6.0, seq=1))

    rows = paper.closed_today(data_dir, {SYM: 12.5})

    assert rows[0]["prev_close"] == pytest.approx(10.0)
    assert rows[0]["day_pnl"] == pytest.approx(2_494.0, abs=0.01)


def test_closed_today_empty_when_nothing_sold(env):
    data_dir = env
    _append(data_dir, _fill(D_PREV, SYM, "buy", 1000, 10.0, fee=5.0))
    assert paper.closed_today(data_dir) == []


def test_closed_today_handles_missing_prev_close(env):
    """昨收取不到时不崩, 退回成本价当基准。"""
    data_dir = env
    _append(data_dir,
            _fill(D_PREV, SYM, "buy", 1000, 10.0, fee=5.0),
            _fill(D_TODAY, SYM, "sell", 1000, 12.5, fee=6.0, seq=1))
    rows = paper.closed_today(data_dir)
    assert rows and rows[0]["day_pnl"] is not None


def test_overview_carries_closed_today(env):
    """API 的 total/positions 口径不变, 只是多一个 closed_today 列表。"""
    data_dir = env
    _append(data_dir,
            _fill(D_PREV, SYM, "buy", 1000, 10.0, fee=5.0),
            _fill(D_PREV, SYM2, "buy", 2000, 5.0, fee=5.0, seq=1),
            _fill(D_TODAY, SYM, "sell", 1000, 12.5, fee=6.0, seq=2),
            _fill(D_TODAY, SYM2, "sell", 2000, 5.3, fee=6.0, seq=3))

    ov = paper.overview(data_dir, valuation="daily")
    rows = paper.closed_today(data_dir)
    ov["closed_today"] = rows

    assert len(ov["closed_today"]) == 2
    assert ov["holdings"] == []          # 全卖光了
    assert ov["market_value"] == 0.0
    # closed_today 不影响总资产口径
    assert ov["total"] == pytest.approx(ov["cash"])
