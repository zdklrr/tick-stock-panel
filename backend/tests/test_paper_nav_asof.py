"""模拟盘净值必须按「该日」的持仓与现金定版, 不能用当前状态 (v0.3.61)。

背景 (2026-11-17): 923 上「心法框架·动态多头板块」等账户的「今日盈亏」不对。
根因是 settle_day 补历史日期时, daily_nav 读的是 load_positions() (当前物化持仓)
与 acc["cash"] (当前现金) —— 只要那天之后账户又买卖过, 写出来的历史净值就是错的。
实测 21 个账户里 13 个的 2026-11-16 行偏差 120~9648 元; overview 的今日盈亏
又是 `total - 上一条 nav` 算的, 于是连带算错。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.strategy import paper
from app.tickflow.repository import DataStore, KlineRepository

SYM = "600519.SH"
D1 = date(2026, 11, 13)
D2 = date(2026, 11, 16)
D3 = date(2026, 11, 17)
# (day, open, close)
BARS = [(D1, 10.0, 10.0), (D2, 11.0, 12.0), (D3, 13.0, 13.0)]


def _write_daily(tmp_path: Path, rows) -> None:
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_daily(pl.DataFrame({
        "symbol": [SYM] * len(rows),
        "date": [r[0] for r in rows],
        "open": [r[1] for r in rows],
        "high": [max(r[1], r[2]) for r in rows],
        "low": [min(r[1], r[2]) for r in rows],
        "close": [r[2] for r in rows],
        "volume": [10000.0] * len(rows),
        "amount": [r[2] * 10000.0 for r in rows],
    }))


def _fill(day: date, side: str, qty: int, price: float, fee: float = 0.0) -> dict:
    return {
        "seq": int(day.strftime("%Y%m%d")) * 1000 + qty,
        "ts": f"{day.isoformat()}T15:00:00+08:00",
        "date": day.isoformat(),
        "order_id": None,
        "symbol": SYM,
        "asset_type": "stock",
        "name": "贵州茅台",
        "side": side,
        "qty": qty,
        "price": price,
        "fee": fee,
    }


@pytest.fixture
def env(tmp_path: Path) -> Path:
    _write_daily(tmp_path, BARS)
    paper.create_account(tmp_path, 1_000_000.0)
    return tmp_path


def _append(data_dir: Path, *fills: dict) -> None:
    for f in fills:
        paper._append_fill(data_dir, f)
    # 真实链路里账户现金由 _fill_order 维护; 这里手工落台账, 用官方重建口径同步
    # 物化持仓与 cash, 否则 overview 会拿 create_account 时的初始现金去加市值。
    paper.rebuild_positions(data_dir)


def test_settle_day_backfill_uses_as_of_state(env):
    """补历史日期必须按当日状态定版: 之后又买过, 也不能影响那天的净值。"""
    data_dir = env
    _append(data_dir, _fill(D1, "buy", 1000, 10.0, fee=5.0))
    # D1: 现金 1_000_000-10_005 = 989_995; 持仓 1000x10.0=10_000
    first = paper.settle_day(data_dir, D1.isoformat())
    assert first["nav"]["cash"] == pytest.approx(989_995.0, abs=0.01)
    assert first["nav"]["mv"] == pytest.approx(10_000.0, abs=0.01)
    assert first["nav"]["nav"] == pytest.approx(999_995.0, abs=0.01)

    # D2 又买了一笔 —— 当前状态已经和 D1 完全不同
    _append(data_dir, _fill(D2, "buy", 1000, 11.0, fee=5.0))
    paper.settle_day(data_dir, D2.isoformat())

    # 重跑 D1 (幂等): 必须仍然得到 D1 的数, 不能拿 D2 之后的持仓/现金
    again = paper.settle_day(data_dir, D1.isoformat())
    assert again["nav"]["cash"] == pytest.approx(989_995.0, abs=0.01)
    assert again["nav"]["mv"] == pytest.approx(10_000.0, abs=0.01)
    assert again["nav"]["nav"] == pytest.approx(999_995.0, abs=0.01)


def test_settle_day_after_sell_keeps_history_intact(env):
    """卖出之后重跑更早的日期, 历史行不能被当前现金污染。"""
    data_dir = env
    _append(data_dir,
            _fill(D1, "buy", 1000, 10.0, fee=5.0),
            _fill(D2, "buy", 1000, 11.0, fee=5.0))
    paper.settle_day(data_dir, D1.isoformat())
    paper.settle_day(data_dir, D2.isoformat())
    d2_row = {n["date"]: n for n in paper.load_nav(data_dir)}[D2.isoformat()]

    # D3 全部卖出, 现金大幅变化
    _append(data_dir, _fill(D3, "sell", 2000, 13.0, fee=26.0))
    paper.settle_day(data_dir, D3.isoformat())

    paper.settle_day(data_dir, D2.isoformat())  # 重跑 D2
    d2_again = {n["date"]: n for n in paper.load_nav(data_dir)}[D2.isoformat()]
    assert d2_again["cash"] == pytest.approx(d2_row["cash"], abs=0.01)
    assert d2_again["nav"] == pytest.approx(d2_row["nav"], abs=0.01)


def test_recompute_nav_days_fixes_wrong_line(env):
    """旧版本写错的历史行能被 recompute_nav_days 纠正, 且只改净值不碰台账。"""
    data_dir = env
    _append(data_dir,
            _fill(D1, "buy", 1000, 10.0, fee=5.0),
            _fill(D2, "buy", 1000, 11.0, fee=5.0))
    # 手工造一行「用当前状态算 D1」的错误净值 (模拟旧 bug)
    wrong = {"date": D1.isoformat(), "cash": 978_990.0, "mv": 24_000.0, "nav": 1_002_990.0}
    paper._write_nav_line(data_dir, D1.isoformat(), wrong)
    fills_before = paper.load_fills(data_dir)
    cash_before = paper.get_account(data_dir)["cash"]

    out = paper.recompute_nav_days(data_dir, [D1.isoformat()])

    assert out["changed"] == 1
    assert out["before"][D1.isoformat()] == pytest.approx(1_002_990.0)
    row = {n["date"]: n for n in paper.load_nav(data_dir)}[D1.isoformat()]
    assert row["cash"] == pytest.approx(989_995.0, abs=0.01)
    assert row["mv"] == pytest.approx(10_000.0, abs=0.01)
    assert row["nav"] == pytest.approx(999_995.0, abs=0.01)
    # 只改净值行: 台账与现金一个字节都不能动
    assert len(paper.load_fills(data_dir)) == len(fills_before)
    assert paper.get_account(data_dir)["cash"] == pytest.approx(cash_before, abs=0.01)


def test_recompute_nav_days_is_idempotent(env):
    data_dir = env
    _append(data_dir, _fill(D1, "buy", 1000, 10.0, fee=5.0))
    paper.settle_day(data_dir, D1.isoformat())
    out = paper.recompute_nav_days(data_dir, [D1.isoformat()])
    assert out["changed"] == 0  # 已经正确, 不重写


def test_recompute_nav_days_skips_missing_days(env):
    """只纠正已有行, 不凭空造历史。"""
    data_dir = env
    out = paper.recompute_nav_days(data_dir, [D1.isoformat()])
    assert out["changed"] == 0 and out["days"] == []
    assert paper.load_nav(data_dir) == []


def test_overview_day_pnl_reflects_fixed_nav(env):
    """今日盈亏 = 总资产 - 上一条 nav; nav 修对, 今日盈亏自动就对。"""
    data_dir = env
    _append(data_dir,
            _fill(D1, "buy", 1000, 10.0, fee=5.0),
            _fill(D2, "buy", 1000, 11.0, fee=5.0),
            _fill(D3, "sell", 2000, 13.0, fee=26.0))
    # D1 行按「当时还没买第二批」的错口径写死 (旧 bug 现场: 用当前状态算过去)
    paper._write_nav_line(data_dir, D1.isoformat(),
                          {"date": D1.isoformat(), "cash": 1_000_000.0, "mv": 0.0, "nav": 1_000_000.0})

    before = paper.overview(data_dir, price_map={SYM: 13.0})
    paper.recompute_nav_days(data_dir, [D1.isoformat()])
    after = paper.overview(data_dir, price_map={SYM: 13.0})

    # 当前: 现金 978_990+26_000-26 = 1_004_964, 无持仓 -> total 1_004_964
    # 修前上一条 nav 是错的 1_000_000 -> 今日盈亏被算成 4_964
    # 修后上一条 nav = 989_995+10_000 = 999_995 -> 今日盈亏 4_969
    assert after["day_pnl"] == pytest.approx(4_969.0, abs=0.01)
    assert before["day_pnl"] == pytest.approx(4_964.0, abs=0.01)
    assert after["day_pnl"] != before["day_pnl"]
