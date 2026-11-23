"""v0.3.76：ETF/指数兜底取价（本地 stock 表查不到 → 查 etf 表 → 腾讯免费日K）。

用户 m42898 现场：雪球组合 ZH3259672 持有 1% 的货币 ETF 511880 银华日利，
本地 kline_etf_daily 整段没有这只，`_fallback_price` 只查 stock 表 → 返回 0
→ plan_orders 记「511880.SH 无最新价」→ 整次跟单被判成 error。
"""
from __future__ import annotations

import sys
import types

import pytest

from app.custom.xueqiu_follow.routes import XueqiuFollowService


def _svc(tmp_path, *, bars: dict | None = None, remote: float = 0.0, seen: list | None = None):
    svc = XueqiuFollowService(tmp_path)
    calls = seen if seen is not None else []

    def fake_read(_data_dir, symbol, asset_type, day):
        calls.append((asset_type, day))
        table = (bars or {}).get(asset_type) or {}
        return table.get((symbol, day))

    def fake_remote(symbol):
        calls.append(("remote", symbol))
        return remote

    svc._read_bar = fake_read
    svc._remote_price = fake_remote
    return svc, calls


def _patch_paper(monkeypatch, svc):
    """把 app.strategy.paper.read_daily_bar 换成 svc._read_bar。"""
    def read_daily_bar(_data_dir, symbol, asset_type, day):
        return svc._read_bar(_data_dir, symbol, asset_type, day)

    monkeypatch.setattr(
        "app.strategy.paper.read_daily_bar", read_daily_bar, raising=True)


def test_tencent_symbol_mapping():
    assert XueqiuFollowService._tencent_symbol("511880.SH") == "sh511880"
    assert XueqiuFollowService._tencent_symbol("300324.SZ") == "sz300324"
    assert XueqiuFollowService._tencent_symbol("sh000300") == "sh000300"
    assert XueqiuFollowService._tencent_symbol("") == ""


def test_fallback_reads_etf_table_for_etf_symbol(tmp_path, monkeypatch):
    """stock 表没有、etf 表有 → 用 etf 表的价格（这就是 511880 的场景）。"""
    from app.market_time import cn_today

    today = cn_today().isoformat()
    svc, calls = _svc(tmp_path, bars={"etf": {("511880.SH", today): {"close": 100.991}}})
    _patch_paper(monkeypatch, svc)

    px = svc._fallback_price("511880.SH")
    assert px == pytest.approx(100.991)
    assert ("etf", today) in calls


def test_fallback_prefers_stock_table_then_etf(tmp_path, monkeypatch):
    """两张表都有时优先 stock（股票不可能在 etf 表里，顺序只是保守）。"""
    from app.market_time import cn_today

    today = cn_today().isoformat()
    svc, _ = _svc(tmp_path, bars={
        "stock": {("300324.SZ", today): {"close": 4.21}},
        "etf": {("300324.SZ", today): {"close": 9.99}},
    })
    _patch_paper(monkeypatch, svc)
    assert svc._fallback_price("300324.SZ") == pytest.approx(4.21)


def test_fallback_uses_remote_when_both_tables_miss(tmp_path, monkeypatch):
    """本地两张表都没有 → 走腾讯免费日K兜底（不再返回 0）。"""
    svc, calls = _svc(tmp_path, remote=100.991)
    _patch_paper(monkeypatch, svc)

    px = svc._fallback_price("511880.SH")
    assert px == pytest.approx(100.991)
    assert ("remote", "511880.SH") in calls


def test_fallback_returns_zero_when_everything_misses(tmp_path, monkeypatch):
    svc, _ = _svc(tmp_path, remote=0.0)
    _patch_paper(monkeypatch, svc)
    assert svc._fallback_price("999999.SH") == 0.0


def test_remote_price_is_cached(tmp_path, monkeypatch):
    """60 秒内同一个标的不重复打接口（跟单一次可能问很多遍同一只票）。"""
    import datetime as _dt

    import polars as pl

    from app.services import index_daily_free

    svc = XueqiuFollowService(tmp_path)
    calls: list[str] = []

    def fake_fetch(ts_symbol, bars=3):
        calls.append(ts_symbol)
        return [["2026-11-20", "100.9", "100.991", "101.0", "100.9", "2375572"]]

    def fake_frame(rows, symbol):
        return pl.DataFrame([{
            "symbol": symbol, "date": _dt.date(2026, 11, 20),
            "open": 100.9, "high": 101.0, "low": 100.9, "close": 100.991,
            "volume": 2375572.0, "amount": 0.0, "quote_ts": 0,
        }])

    monkeypatch.setattr(index_daily_free, "fetch_tencent_daily", fake_fetch)
    monkeypatch.setattr(index_daily_free, "to_kline_frame", fake_frame)

    first = svc._remote_price("511880.SH")
    second = svc._remote_price("511880.SH")
    assert first == pytest.approx(100.991)
    assert second == pytest.approx(100.991)
    assert calls == ["sh511880"]  # 第二次命中缓存


def test_remote_price_never_raises(tmp_path, monkeypatch):
    """兜底链任何一环炸掉都只能返回 0，不能把跟单本身搞崩。"""
    from app.services import index_daily_free

    svc = XueqiuFollowService(tmp_path)

    def boom(*_a, **_k):
        raise RuntimeError("腾讯挂了")

    monkeypatch.setattr(index_daily_free, "fetch_tencent_daily", boom)
    assert svc._remote_price("511880.SH") == 0.0


def test_sell_side_gets_price_for_position_not_in_holdings(tmp_path, monkeypatch):
    """账户里还拿着、组合已清掉的票，卖出方向也必须有价。

    这是 m42898 的同源问题：`plan_orders` 卖出分支用
    `_price_of(sym, prices, pos)`，而 prices 原来只填了 holdings + trades 里
    出现过的标的。组合把一只 ETF 清掉之后，我们手里还留着它，它就永远没价
    → `qty * price < min_order_value` 恒成立 → 清仓单被静默跳过，
    界面显示「无需要调整的持仓」，可账户里那笔一直躺着。
    """
    from app.market_time import cn_today

    today = cn_today().isoformat()
    svc, _ = _svc(tmp_path, bars={"etf": {("511880.SH", today): {"close": 100.0}}})
    _patch_paper(monkeypatch, svc)

    # holdings 空（组合已清仓）+ 账户里还剩 5 手 511880
    positions = {"511880.SH": {"symbol": "511880.SH", "qty": 500, "available_qty": 500}}
    resolved: dict[str, float] = {}
    for sym in positions:
        px = svc._fallback_price(sym)
        if px > 0:
            resolved[sym] = px

    assert resolved == {"511880.SH": pytest.approx(100.0)}

    from app.custom.xueqiu_follow import engine

    orders, warn = engine.plan_orders(
        tmp_path,
        account_id="acc",
        holdings=[],
        positions=positions,
        total_asset=50_000.0,
        cash=0.0,
        cash_reserve_pct=0.0,
        min_order_value=2000.0,
        prices=resolved,
    )
    assert warn is None
    assert len(orders) == 1
    assert orders[0]["side"] == "sell"
    assert orders[0]["qty"] == 500
    assert orders[0]["amount"] == pytest.approx(50_000.0)
