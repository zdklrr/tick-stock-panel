"""涨停/跌停排队单的「排队时刻」展示口径 (v0.3.98, 用户 m04234)。

用户原话: 「涨停板买不进去, 就时间显示出来, 只不过是排队中,」

真实痛点: 涨停封死时买单不会当场成交, 只在收盘结算按板价入账, 于是成交台账的
`ts` 是 15:xx/16:xx。用户在持仓明细/成交台账看到「12-04 16:37:47 买入」, 以为
时间记错了 —— 其实是「13:42 挂单 → 全天封死排队 → 16:35 按板价成交」。

这组用例锁定三件事:
  1. 排队起点取的是**下单时刻**, 不是结算时刻 (`_queue_start_of`);
  2. 只有真按板价成交的 fill 才带 `queued_at`/`board_filled` (`_fill_order`);
  3. 展示层 `queue_view` / `fill_queue_view` 给出「几点挂单 → 几点成交」。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.strategy import paper
from app.tickflow.repository import DataStore, KlineRepository

SYM = "600410.SH"
DAY = date(2026, 12, 4)
NEXT = DAY + timedelta(days=1)
LIMIT = 11.0
# 前一日收 10.0 → 当日涨停 11.0
BARS = [(DAY - timedelta(days=1), 10.0, 10.0)]


def _frame(symbol: str, rows: list[tuple[date, float, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": [symbol] * len(rows),
            "date": [r[0] for r in rows],
            "open": [r[1] for r in rows],
            "high": [max(r[1], r[2]) for r in rows],
            "low": [min(r[1], r[2]) for r in rows],
            "close": [r[2] for r in rows],
            "volume": [10000.0] * len(rows),
            "amount": [r[2] * 10000.0 for r in rows],
        }
    )


def _freeze(monkeypatch, day: date, hhmm: time) -> datetime:
    now = datetime.combine(day, hhmm, tzinfo=CN_TZ)
    monkeypatch.setattr(paper, "cn_now", lambda: now)
    monkeypatch.setattr(paper, "cn_today", lambda: now.date())
    return now


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_daily(_frame(SYM, BARS))
    return tmp_path


# ── ① 排队起点 ────────────────────────────────────────
def test_queue_start_uses_created_at_for_same_day_order():
    order = {"created_at": "2026-12-04T13:42:40.622015+08:00"}
    assert paper._queue_start_of(order, "2026-12-04") == "2026-12-04T13:42:40.622015+08:00"


def test_queue_start_falls_back_to_open_for_cross_day_order():
    """隔日单 (created_at 是前一天) 排上队的是当天开盘 09:30。"""
    order = {"created_at": "2026-12-03T14:10:00+08:00"}
    assert paper._queue_start_of(order, "2026-12-04") == "2026-12-04T09:30:00+08:00"


def test_queue_start_never_returns_empty():
    assert paper._queue_start_of({}, "2026-12-04") == "2026-12-04T09:30:00+08:00"
    assert paper._queue_start_of({}, None)  # 没有任何线索时也不抛, 给非空串


# ── ② 挂单时把排队信息写进订单 ─────────────────────────
def test_intraday_board_seal_records_queue_clock(data_dir, monkeypatch):
    """盘中触及涨停: 单子挂起, 订单上留下「什么时候排上队」与板价。"""
    _freeze(monkeypatch, DAY, time(13, 42))
    paper.create_account(data_dir, 1_000_000, queue_limit_orders=True)
    order, err = paper.create_order(data_dir, SYM, "buy", qty=100, ref_price=10.5)
    assert err is None

    assert paper.evaluate_intraday(data_dir, {SYM: 11.0}) == []  # 涨停 11.0 → 挂起
    queued = paper.get_order(data_dir, order["id"])
    assert queued["status"] == "pending"
    assert queued["board_queued_at"] == "2026-12-04T13:42:00+08:00"
    assert queued["board_limit"] == pytest.approx(11.0)

    view = paper.queue_view(queued)
    assert view is not None
    assert view["state"] == "queued"
    assert view["queued_time"] == "13:42:00"
    assert view["filled_time"] == ""
    assert "排队中" in view["label"]


def test_queue_clock_is_not_overwritten_on_repeated_ticks(data_dir, monkeypatch):
    """同一张单被撮合循环多次: 排队起点保持第一次, 不能被后来的时刻覆盖。"""
    first = _freeze(monkeypatch, DAY, time(9, 34))
    paper.create_account(data_dir, 1_000_000, queue_limit_orders=True)
    order, err = paper.create_order(data_dir, SYM, "buy", qty=100, ref_price=10.5)
    assert err is None
    paper.evaluate_intraday(data_dir, {SYM: 11.0})
    assert paper.get_order(data_dir, order["id"])["board_queued_at"] == first.isoformat()

    later = datetime.combine(DAY, time(14, 55), tzinfo=CN_TZ)
    monkeypatch.setattr(paper, "cn_now", lambda: later)
    paper.evaluate_intraday(data_dir, {SYM: 11.0})
    got = paper.get_order(data_dir, order["id"])
    assert got["board_queued_at"] == first.isoformat(), "第一次排上队的时间才是真的"


# ── ③ 排队成交的台账留痕 ───────────────────────────────
def _write_minutes(data_dir: Path, bars: list[tuple[str, float, float]]) -> None:
    """写当日分钟分区 (HH:MM, high, low) —— v0.3.102 起结算判开板要分钟证据。"""
    folder = data_dir / "kline_minute" / f"date={DAY.isoformat()}"
    folder.mkdir(parents=True, exist_ok=True)
    times = [datetime.combine(DAY, time(int(h[:2]), int(h[3:5]))) for h, _, _ in bars]
    pl.DataFrame(
        {
            "symbol": [SYM] * len(bars),
            "datetime": times,
            "open": [LIMIT] * len(bars),
            "high": [h for _, h, _ in bars],
            "low": [lo for _, _, lo in bars],
            "close": [LIMIT] * len(bars),
            "volume": [1000.0] * len(bars),
            "amount": [1000.0 * LIMIT] * len(bars),
        }
    ).write_parquet(folder / "part.parquet")


def _full_day_minutes(*, dip_after: bool) -> list[tuple[str, float, float]]:
    """09:31–15:00 逐分钟的一字板; dip_after=True 时 13:00–13:30 开过板。"""
    out: list[tuple[str, float, float]] = []
    clock = datetime.combine(DAY, time(9, 31))
    end = datetime.combine(DAY, time(15, 0))
    while clock <= end:
        hhmm = clock.strftime("%H:%M")
        in_dip = dip_after and "13:00" <= hhmm <= "13:30"
        out.append((hhmm, LIMIT, 10.90 if in_dip else LIMIT))
        minute = clock.minute + 1
        hour = clock.hour + minute // 60
        clock = clock.replace(hour=hour % 24, minute=minute % 60)
    return out


def test_board_filled_ledger_row_carries_queue_clock(data_dir, monkeypatch):
    """挂单后真的开过板 → 按板价成交, 台账同时记下挂单时刻与成交时刻。"""
    _freeze(monkeypatch, DAY, time(9, 34))
    paper.create_account(data_dir, 1_000_000, queue_limit_orders=True)
    order, err = paper.create_order(data_dir, SYM, "buy", qty=100, ref_price=10.5)
    assert err is None
    paper.evaluate_intraday(data_dir, {SYM: 11.0})  # 盘中挂起

    # 收盘结算: 当日 bar 最低 10.6 < 涨停 11.0, 且分钟线证明 13:00 后开过板
    repo = KlineRepository(DataStore(data_dir))
    repo.append_daily(_frame(SYM, [(DAY, 11.0, 11.0)]).with_columns(
        pl.lit(10.6).alias("low"),
    ))
    _write_minutes(data_dir, _full_day_minutes(dip_after=True))
    monkeypatch.setattr(paper, "cn_now",
                        lambda: datetime.combine(DAY, time(15, 52), tzinfo=CN_TZ))
    summary = paper.settle_day(data_dir, DAY.isoformat())
    assert summary["filled"] == 1

    fills = [f for f in paper.load_fills(data_dir) if f.get("order_id") == order["id"]]
    assert len(fills) == 1
    fill = fills[0]
    assert fill["board_filled"] is True
    assert fill["queued_at"] == "2026-12-04T09:34:00+08:00"
    assert fill["ts"].startswith("2026-12-04T15:52")
    assert fill["board_limit"] == pytest.approx(11.0)

    view = paper.fill_queue_view(fill)
    assert view is not None
    assert view["queued_time"] == "09:34:00"
    assert view["filled_time"] == "15:52:00"
    assert view["label"] == "09:34:00 挂单排队 → 15:52:00 成交"


def test_plain_fill_has_no_queue_keys(data_dir, monkeypatch):
    """普通即时成交不能带排队字段 —— 老台账结构与新写入必须逐字节一致。"""
    _freeze(monkeypatch, DAY, time(10, 2))
    paper.create_account(data_dir, 1_000_000, queue_limit_orders=True)
    order, err = paper.create_order(data_dir, SYM, "buy", qty=100, ref_price=10.2)
    assert err is None
    paper.evaluate_intraday(data_dir, {SYM: 10.2})  # 没到涨停, 当场成交

    fill = next(f for f in paper.load_fills(data_dir) if f.get("order_id") == order["id"])
    assert "queued_at" not in fill
    assert "board_filled" not in fill
    assert paper.fill_queue_view(fill) is None


def test_expired_queue_does_not_leak_into_ledger(data_dir, monkeypatch):
    """全天封死到收盘作废: 订单留 board_queued_at, 但台账里不该出现这一笔。"""
    _freeze(monkeypatch, DAY, time(9, 34))
    paper.create_account(data_dir, 1_000_000, queue_limit_orders=True)
    order, err = paper.create_order(data_dir, SYM, "buy", qty=100, ref_price=10.5)
    assert err is None
    paper.evaluate_intraday(data_dir, {SYM: 11.0})

    # 一字板: 开=高=低=收=11.0
    repo = KlineRepository(DataStore(data_dir))
    repo.append_daily(_frame(SYM, [(DAY, 11.0, 11.0)]))
    summary = paper.settle_day(data_dir, DAY.isoformat())
    assert summary["filled"] == 0 and summary["expired"] == 1

    got = paper.get_order(data_dir, order["id"])
    assert got["status"] == "expired"
    assert got["board_queued_at"] == "2026-12-04T09:34:00+08:00"
    assert got.get("board_filled") in (None, False)
    assert [f for f in paper.load_fills(data_dir) if f.get("order_id") == order["id"]] == []

    view = paper.queue_view(got)
    assert view is not None and view["state"] == "expired"
    assert "当日作废" in view["label"]


# ── ④ 展示口径 ────────────────────────────────────────
def test_queue_view_returns_none_for_ordinary_orders():
    assert paper.queue_view({"status": "filled", "filled_at": "2026-12-04T10:02:43+08:00"}) is None


def test_queue_view_filled_prefers_reported_fill_time():
    view = paper.queue_view({
        "status": "filled",
        "side": "buy",
        "board_queued_at": "2026-12-08T09:34:13+08:00",
        "filled_at": "2026-12-08T15:52:42+08:00",
        "board_limit": 6.07,
    })
    assert view["state"] == "filled"
    assert view["filled_time"] == "15:52:42"
    assert view["label"] == "09:34:13 挂单排队 → 15:52:42 按涨停板 6.07 成交"


def test_queue_view_sell_side_says_limit_down():
    view = paper.queue_view({
        "status": "pending",
        "side": "sell",
        "board_queued_at": "2026-12-04T10:02:42+08:00",
        "board_limit": 7.37,
    })
    assert view["state"] == "queued"
    assert "跌停" in view["label"]


def test_queue_view_overnight_settlement_says_close_instead_of_clock():
    """老台账里有 ts 落在凌晨 02:47 的结算行 —— 那一刻没有盘, 不能当成交时刻展示。"""
    view = paper.queue_view({
        "status": "filled",
        "side": "buy",
        "board_queued_at": "2026-12-03T11:04:36+08:00",
        "filled_at": "2026-12-04T02:47:59+08:00",
        "board_limit": 30.64,
    })
    assert view["state"] == "filled"
    assert view["filled_time"] == ""
    assert view["label"] == "11:04:36 挂单排队 → 收盘按涨停板 30.64 成交"


def test_queue_view_postponed_order_marks_the_reset():
    """顺延单在次日 09:30:00 复位排队, 直接写 09:30:00 会被读成「今早才挂」。"""
    view = paper.queue_view({
        "status": "filled",
        "side": "buy",
        "postponed": 1,
        "board_queued_at": "2026-11-19T09:30:00+08:00",
        "filled_at": "2026-11-19T15:35:28+08:00",
        "board_limit": 34.67,
    })
    assert view["queued_time"] == "09:30:00", "字段本身保持原始时刻"
    assert view["label"].startswith("顺延至 11-19 09:30:00 挂单排队 → 15:35:28")


def test_queue_view_first_day_order_has_no_postponed_prefix():
    view = paper.queue_view({
        "status": "filled",
        "side": "buy",
        "postponed": 0,
        "board_queued_at": "2026-11-27T10:12:58+08:00",
        "filled_at": "2026-11-30T12:37:41+08:00",
        "board_limit": 20.9,
    })
    assert view["label"].startswith("10:12:58 挂单排队 → 12:37:41")


def test_fill_queue_view_returns_none_without_queue_clock():
    assert paper.fill_queue_view({"ts": "2026-12-04T10:02:43+08:00"}) is None


def test_fill_queue_view_overnight_settlement_says_close():
    view = paper.fill_queue_view({
        "ts": "2026-12-04T02:47:59+08:00",
        "queued_at": "2026-12-03T11:04:36+08:00",
    })
    assert view["filled_time"] == ""
    assert view["label"] == "11:04:36 挂单排队 → 收盘按板价成交"


def test_fill_queue_view_tolerates_missing_limit():
    view = paper.fill_queue_view({
        "ts": "2026-12-04T16:37:57+08:00",
        "queued_at": "2026-12-04T10:02:42+08:00",
    })
    assert view["limit"] is None
    assert view["queued_time"] == "10:02:42"


# ── ⑤ 持仓/回合/今日已清仓透传 ─────────────────────────
def test_holding_lot_carries_queue_clock(data_dir, monkeypatch):
    """持仓批次也要能回溯到「几点挂的单」, 否则持仓明细仍只显示结算时刻。"""
    _freeze(monkeypatch, DAY, time(13, 42))
    acc = paper.create_account(data_dir, 1_000_000, queue_limit_orders=True)["id"]
    paper._append_fill(data_dir, {
        "seq": 1, "ts": "2026-12-04T16:35:57.830287+08:00", "date": DAY.isoformat(),
        "order_id": "o1", "symbol": SYM, "side": "buy", "qty": 100, "price": 11.0,
        "fee": 5.0, "kind": "fill",
        "queued_at": "2026-12-04T13:42:40.622015+08:00", "board_filled": True,
        "board_limit": 11.0,
    }, acc)

    pos = paper.load_positions(data_dir, acc)[SYM]
    assert pos["lots"][0]["queued_at"] == "2026-12-04T13:42:40.622015+08:00"
    view = paper.lot_view(pos["lots"])[0]
    assert view["time"] == "16:35:57"
    assert view["queued_time"] == "13:42:40"


def test_round_trip_carries_queue_clocks(data_dir, monkeypatch):
    _freeze(monkeypatch, DAY, time(13, 42))
    acc = paper.create_account(data_dir, 1_000_000, queue_limit_orders=True)["id"]
    paper._append_fill(data_dir, {
        "seq": 1, "ts": "2026-12-04T16:35:57+08:00", "date": DAY.isoformat(),
        "order_id": "o1", "symbol": SYM, "side": "buy", "qty": 100, "price": 11.0,
        "fee": 5.0, "kind": "fill", "queued_at": "2026-12-04T13:42:40+08:00",
    }, acc)
    paper._append_fill(data_dir, {
        "seq": 2, "ts": "2026-12-07T10:02:11+08:00", "date": "2026-12-07",
        "order_id": "o2", "symbol": SYM, "side": "sell", "qty": 100, "price": 12.0,
        "fee": 5.0, "kind": "fill",
    }, acc)

    r = paper.round_trips(data_dir, acc)[0]
    assert r["open_queued_time"] == "13:42:40"
    assert r["close_queued_time"] == "", "卖方是普通成交, 没有排队时刻"


def test_closed_today_carries_queue_clocks(data_dir, monkeypatch):
    _freeze(monkeypatch, DAY, time(13, 42))
    acc = paper.create_account(data_dir, 1_000_000, queue_limit_orders=True)["id"]
    # 昨日排队买入 → 今日卖出清仓
    paper._append_fill(data_dir, {
        "seq": 1, "ts": f"{(DAY - timedelta(days=1)).isoformat()}T16:35:57+08:00",
        "date": (DAY - timedelta(days=1)).isoformat(),
        "order_id": "o1", "symbol": SYM, "side": "buy", "qty": 100, "price": 11.0,
        "fee": 5.0, "kind": "fill",
        "queued_at": f"{(DAY - timedelta(days=1)).isoformat()}T13:42:40+08:00",
    }, acc)
    paper._append_fill(data_dir, {
        "seq": 2, "ts": f"{DAY.isoformat()}T09:35:09+08:00", "date": DAY.isoformat(),
        "order_id": "o2", "symbol": SYM, "side": "sell", "qty": 100, "price": 12.0,
        "fee": 5.0, "kind": "fill",
    }, acc)
    paper._materialize(data_dir, acc)

    rows = paper.closed_today(data_dir, account_id=acc)
    assert len(rows) == 1
    row = rows[0]
    assert row["open_queued_time"] == "13:42:40"
    assert row["close_queued_time"] == ""
    assert row["open_time"] == "16:35:57"
