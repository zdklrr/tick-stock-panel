"""停牌持仓的估值口径 (v0.3.87, 用户 m51095)。

背景 (2026-12-02): 本地模拟盘「木反玄」账户当日收益显示 +19.37%, 用户报「不对」。
根因是 603030.SH 全筑股份自 2026-12-01 起停牌:
  - `settle_day` / `daily_nav` 当天取不到 bar → 静默回落到**成本价** 2.6096;
  - 界面 `overview` 用 `recent_close_history` → 拿到停牌前最后一根收盘 3.48;
两处口径相差 231400 x (3.48 - 2.6096) = 201,419.35 元, 这笔差额被整块算进
「今日盈亏」(总资产 - 上一交易日定版 nav), 于是当日收益凭空多了 20 万。

修复原则 (本文件锁住):
  1. 当日无 bar 时, 定版净值改用「day 之前最近一根 raw close」(停牌日市值不变),
     只有连历史收盘价都没有时才退回成本价;
  2. 定版行带 `suspended` 与 `suspended_mv`, 让差额可解释;
  3. `overview` 对停牌行显式标 `suspended=True` 且 `day_pnl=0`, 不再把
     停牌前两根 K 线的涨跌算成「今天」;
  4. 判停牌的参照物是「该资产类型分区里最大的日期」, 不是 `cn_today()` ——
     收盘后过了零点、周末 `cn_today()` 根本不是交易日, 用它判会把全部持仓
     误标成停牌 (第一版就是这么错的, 被 test_overview_no_newer_partition 抓住);
     反过来「最新分区里这只票就在交易」时也不能算停牌, 否则盘前估值全乱。
  5. recompute_nav_days 能把历史写错的行按新口径改回来 (老版本在 12-01/12-02
     两行写的是成本价, 必须能自愈)。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.strategy import paper
from app.tickflow.repository import DataStore, KlineRepository

SYM = "603030.SH"      # 停牌股
OTHER = "600519.SH"    # 同一天正常交易的票 (用来让当天分区"存在")
D0 = date(2026, 11, 28)   # 隔夜建仓日
D1 = date(2026, 11, 30)   # 最后一个有行情的交易日
D2 = date(2026, 12, 1)    # 停牌日 (分区存在, 但没有 SYM)


def _append_bars(tmp_path: Path, rows: list[tuple[str, date, float]]) -> None:
    """rows: [(symbol, day, close)]; open/high/low 都等号化, 只要 close 对即可。"""
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_daily(pl.DataFrame({
        "symbol": [r[0] for r in rows],
        "date": [r[1] for r in rows],
        "open": [r[2] for r in rows],
        "high": [r[2] for r in rows],
        "low": [r[2] for r in rows],
        "close": [r[2] for r in rows],
        "volume": [10000.0] * len(rows),
        "amount": [r[2] * 10000.0 for r in rows],
    }))


def _fill(day: date, qty: int, price: float, fee: float = 0.0) -> dict:
    return {
        "seq": int(day.strftime("%Y%m%d")) * 1000 + qty,
        "ts": f"{day.isoformat()}T15:00:00+08:00",
        "date": day.isoformat(),
        "order_id": None,
        "symbol": SYM,
        "asset_type": "stock",
        "name": "全筑股份",
        "side": "buy",
        "qty": qty,
        "price": price,
        "fee": fee,
    }


@pytest.fixture
def env(tmp_path: Path) -> Path:
    _append_bars(tmp_path, [
        (SYM, D0, 9.0),
        (SYM, D1, 3.48),
        (OTHER, D0, 10.0),
        (OTHER, D1, 10.0),
        (OTHER, D2, 10.5),   # D2 分区存在, 但里面没有 SYM → 停牌
    ])
    paper.create_account(tmp_path, 1_000_000.0)
    paper._append_fill(tmp_path, _fill(D0, 231_400, 2.609562))
    paper.rebuild_positions(tmp_path)
    return tmp_path


def _write_nav(data_dir: Path, day: date, **kw) -> None:
    paper._write_nav_line(data_dir, day.isoformat(),
                          {"date": day.isoformat(), **kw})


def test_stale_close_falls_back_to_last_close(env):
    """当日无 bar 时取上一根收盘, 不是成本价。"""
    px = paper._stale_close(env, SYM, "stock", D2.isoformat())
    assert px == pytest.approx(3.48)


def test_daily_nav_uses_last_close_for_suspended(env):
    """定版净值给停牌股用停牌前收盘, 并标注 suspended。"""
    nav = paper.daily_nav(env, D2.isoformat())
    assert nav is not None
    assert nav["mv"] == pytest.approx(231_400 * 3.48, abs=0.01)
    assert nav["suspended"] == [SYM]
    assert nav["suspended_mv"] == pytest.approx(231_400 * 3.48, abs=0.01)


def test_settle_day_does_not_use_cost_for_suspended(env):
    """settle_day 定版 D2 时不能把停牌股按成本价计 (旧 bug 的现场)。"""
    paper.settle_day(env, D1.isoformat())
    out = paper.settle_day(env, D2.isoformat())
    row = out["nav"]
    assert row["mv"] == pytest.approx(231_400 * 3.48, abs=0.01)
    # 成本口径会得到 231400 x 2.609562 = 603,832.66, 差 20 万
    assert row["mv"] != pytest.approx(231_400 * 2.609562, abs=1.0)


def test_overview_marks_suspended_and_zero_day_pnl(env, monkeypatch):
    """停牌行 day_pnl 恒 0 且带 suspended 标记。"""
    monkeypatch.setattr(paper, "cn_today", lambda: D2)
    _write_nav(env, D1, cash=1_000_000.0 - 231_400 * 2.609562, mv=231_400 * 3.48,
               nav=1_000_000.0 - 231_400 * 2.609562 + 231_400 * 3.48)
    ov = paper.overview(env, valuation="daily")
    row = next(h for h in ov["holdings"] if h["symbol"] == SYM)
    assert row["suspended"] is True
    assert row["day_pnl"] == pytest.approx(0.0)
    assert row["last_price"] == pytest.approx(3.48)
    # 定版 nav 已经按停牌前收盘计 → 今日盈亏不再凭空多出 20 万
    assert ov["day_pnl"] == pytest.approx(0.0, abs=0.01)


def test_overview_no_newer_partition_is_not_suspended(env, monkeypatch):
    """盘前/隔夜 (最新分区里这只票就是在交易的) 不算停牌: 估值与今日盈亏照旧。

    判停牌的参照物是「分区里最大的日期」, 不是 `cn_today()` —— 收盘后过了零点、
    周末, `cn_today()` 根本不是交易日, 用它判会把所有持仓误标成停牌。
    """
    # 删掉 12-01 那个「只有 OTHER 在交易」的分区, 让最新分区回到 11-30,
    # 此时 SYM 在最新分区里有 bar → 不是停牌。
    import shutil
    shutil.rmtree(env / "kline_daily" / f"date={D2.isoformat()}")
    monkeypatch.setattr(paper, "cn_today", lambda: date(2026, 12, 5))
    ov = paper.overview(env, valuation="daily")
    row = next(h for h in ov["holdings"] if h["symbol"] == SYM)
    assert row["suspended"] is False
    assert row["last_price"] == pytest.approx(3.48)


def test_overview_intraday_also_marks_suspended(env, monkeypatch):
    """盘中路径 (给了实时快照 price_map) 同样要标停牌并冻结在停牌前收盘。

    第一版把判定写成 `if price_map is None and ...`, 结果盘中完全识别不出停牌:
    2026-12-03 实测本机盘中 603030.SH `suspended=False` (而 NAS 盘后是 True),
    两端同一只票表现不一致。更要紧的是停牌股在实时快照里往往还返回停牌前的
    旧价, 若照它估值, 市值又与定版净值 (走 `_stale_close`) 对不上 —— 裂缝复发。
    """
    monkeypatch.setattr(paper, "cn_today", lambda: D2)
    # 实时快照给的是停牌前的中间价 3.30 (不是收盘 3.48): 必须被忽略
    ov = paper.overview(env, price_map={SYM: 3.30, OTHER: 10.5})
    row = next(h for h in ov["holdings"] if h["symbol"] == SYM)
    assert row["suspended"] is True
    assert row["day_pnl"] == pytest.approx(0.0)
    assert row["last_price"] == pytest.approx(3.48)
    # 未停牌的那只仍按实时价算
    other = next(h for h in ov["holdings"] if h["symbol"] == OTHER) \
        if any(h["symbol"] == OTHER for h in ov["holdings"]) else None
    if other is not None:
        assert other["suspended"] is False
