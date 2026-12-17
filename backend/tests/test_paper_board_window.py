"""涨停排队只看「挂单之后」有没有开过板 (v0.3.99, 用户 m04935)。

用户原话: 「怎么每次涨停板排队买的，收盘了只能还能成交，这是什么原因，不是应该当天
排队作废吗？帮我查一下收盘结算是不是把没成交的排单按涨停板价强行入账了。」

真机核查结果: 本地 76 笔板价成交里 53 笔「挂单之后一路封死到收盘」仍然成交, NAS 80 笔
里 52 笔同样。根因是 `_board_opened` 只看当日日线 low < 涨停价 —— 等于「全天任何时点
开过板都算我们排到了」。14:27 才挂的涨停买单, 只要当天早盘探过板下就照样收盘成交。

这组用例锁定:
  1. 挂单之后一路封死 → 收盘结算必须作废 (`_minute_board_opened` 判 False);
  2. 挂单之前开过板、之后封死 → 同样作废 (这才是用户看到的假象);
  3. 挂单之后真的开过板 → 按板价成交;
  4. 分钟线不完整 (只灌到 09:5x) → 退回日线口径, 不误杀;
  5. 分钟线缺失 → 退回日线口径 (老行为不变)。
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
PREV = date(2026, 12, 3)
DAY = date(2026, 12, 4)
# 前一日收 10.0 → 当日涨停 11.0
LIMIT = 11.0


def _daily(symbol: str, rows: list[tuple[date, float, float, float, float]]) -> pl.DataFrame:
    """rows: (date, open, high, low, close)"""
    return pl.DataFrame(
        {
            "symbol": [symbol] * len(rows),
            "date": [r[0] for r in rows],
            "open": [r[1] for r in rows],
            "high": [r[2] for r in rows],
            "low": [r[3] for r in rows],
            "close": [r[4] for r in rows],
            "volume": [10000.0] * len(rows),
            "amount": [r[4] * 10000.0 for r in rows],
        }
    )


def _write_minutes(
    data_dir: Path,
    symbol: str,
    day: date,
    bars: list[tuple[str, float, float, float]],
) -> None:
    """bars: (HH:MM, high, low, close) —— 写 kline_minute/date=…/part.parquet。"""
    rows = [
        {
            "symbol": symbol,
            "datetime": datetime.combine(day, time.fromisoformat(hhmm)),
            "open": close,
            "high": high,
            "low": low,
            "close": close,
            "volume": 1000.0,
            "amount": close * 1000.0,
        }
        for hhmm, high, low, close in bars
    ]
    part = data_dir / "kline_minute" / f"date={day.isoformat()}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).with_columns(pl.col("datetime").cast(pl.Datetime("us"))).write_parquet(part)


def _minutes_full_day(
    *, sealed_after: str | None = None, dip_before: bool = True, dip_after: bool = False
) -> list[tuple[str, float, float, float]]:
    """造一天的分钟线 (09:31–15:00)。

    dip_before=True  → 早盘 (11:30 之前) 开过板, low 探到 10.90
    dip_after=True   → 11:30 之后也开板
    sealed_after     → 该时刻之后一律 11.0 一字封死 (high=low=close=11.0)
    """
    out: list[tuple[str, float, float, float]] = []
    t = datetime.combine(DAY, time(9, 31))
    while t.time() <= time(15, 0):
        hhmm = t.strftime("%H:%M")
        started = t.time() >= time(9, 31)
        # 09:31 起先封板一小段, 10:00–10:28 开板 (dip_before), 之后回封
        opened = (dip_before and time(10, 0) <= t.time() <= time(10, 28)) or (
            dip_after and time(13, 0) <= t.time() <= time(13, 30)
        )
        if sealed_after and t.time() > time.fromisoformat(sealed_after):
            opened = dip_after and time(13, 0) <= t.time() <= time(13, 30)
        if opened and started:
            out.append((hhmm, 11.0, 10.90, 10.95))
        else:
            out.append((hhmm, 11.0, 11.0, 11.0))
        t += timedelta(minutes=1)
    return out


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_daily(_daily(SYM, [(PREV, 10.0, 10.0, 10.0, 10.0)]))
    return tmp_path


def _seal_day(data_dir: Path) -> None:
    """当日日线: 开=高=低=收=11.0 一字板 (日线口径看不出开板)。"""
    repo = KlineRepository(DataStore(data_dir))
    repo.append_daily(_daily(SYM, [(DAY, 11.0, 11.0, 11.0, 11.0)]))


def _open_day(data_dir: Path) -> None:
    """当日日线: 早盘探到 10.90 (日线口径 = 开过板)。"""
    repo = KlineRepository(DataStore(data_dir))
    repo.append_daily(_daily(SYM, [(DAY, 11.0, 11.0, 10.90, 11.0)]))


# ── ① 分钟级判据本身 ───────────────────────────────────
def test_minute_board_opened_ignores_dip_before_queue(data_dir):
    """早盘开过板、13:42 才挂单、之后一路封死 → 挂单后没开板。"""
    _write_minutes(data_dir, SYM, DAY, _minutes_full_day(dip_before=True))
    got = paper._minute_board_opened(
        data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT, "2026-12-04T13:42:40+08:00"
    )
    assert got is False, "早盘的开板不算我们排到队"


def test_minute_board_opened_sees_dip_after_queue(data_dir):
    """挂单之后真的开过板 → True。"""
    _write_minutes(data_dir, SYM, DAY, _minutes_full_day(dip_before=False, dip_after=True))
    got = paper._minute_board_opened(
        data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT, "2026-12-04T10:00:00+08:00"
    )
    assert got is True


def test_minute_board_opened_respects_queue_inside_the_dip(data_dir):
    """挂单时刻落在开板窗口之后 → 那波开板也不算。"""
    _write_minutes(data_dir, SYM, DAY, _minutes_full_day(dip_before=True))
    assert (
        paper._minute_board_opened(
            data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT,
            "2026-12-04T10:30:00+08:00",
        )
        is False
    )
    # 挂单在窗口内 → 之后那几根 still low=10.90
    assert (
        paper._minute_board_opened(
            data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT,
            "2026-12-04T10:10:00+08:00",
        )
        is True
    )


def test_minute_board_opened_returns_none_when_partition_incomplete(data_dir):
    """分钟线只灌到 09:52 (真机 12-04/12-08 的样子) → 不可判定, 返 None。"""
    _write_minutes(
        data_dir, SYM, DAY,
        [("09:31", 11.0, 11.0, 11.0), ("09:52", 11.0, 11.0, 11.0)],
    )
    got = paper._minute_board_opened(
        data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT, "2026-12-04T09:35:00+08:00"
    )
    assert got is None


def test_minute_board_opened_returns_none_without_partition(data_dir):
    assert (
        paper._minute_board_opened(
            data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT, "2026-12-04T09:35:00+08:00"
        )
        is None
    )


def test_minute_board_opened_returns_none_when_symbol_missing(data_dir):
    _write_minutes(data_dir, "000001.SZ", DAY, _minutes_full_day())
    assert (
        paper._minute_board_opened(
            data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT, "2026-12-04T09:35:00+08:00"
        )
        is None
    )


# ── ② 结算路径的实际行为 ───────────────────────────────
def _queue_buy_at(data_dir: Path, monkeypatch, hhmm: time):
    monkeypatch.setattr(paper, "cn_now", lambda: datetime.combine(DAY, hhmm, tzinfo=CN_TZ))
    monkeypatch.setattr(paper, "cn_today", lambda: DAY)
    paper.create_account(data_dir, 1_000_000, queue_limit_orders=True)
    order, err = paper.create_order(data_dir, SYM, "buy", qty=100, ref_price=10.5)
    assert err is None
    paper.evaluate_intraday(data_dir, {SYM: LIMIT})  # 涨停 → 挂起
    assert paper.get_order(data_dir, order["id"])["status"] == "pending"
    return order


def test_settle_expires_when_board_sealed_after_queue(data_dir, monkeypatch):
    """核心用例: 早盘开过板, 13:42 挂单, 之后一字封死到收盘 → 必须当日作废。

    这正是用户看到的「挂单后买不进却成交了」。日线 low=10.90 < 11.0 会判开过板,
    分钟线证明 13:42 之后一路 11.0。
    """
    _open_day(data_dir)  # 日线口径: 开过板
    _write_minutes(data_dir, SYM, DAY, _minutes_full_day(dip_before=True))
    order = _queue_buy_at(data_dir, monkeypatch, time(13, 42))

    summary = paper.settle_day(data_dir, DAY.isoformat())
    assert summary["filled"] == 0, "挂单后一路封死不该成交"
    assert summary["expired"] == 1
    got = paper.get_order(data_dir, order["id"])
    assert got["status"] == "expired"
    assert paper.LIMIT_EXPIRE_NOTE in got["reason"]
    assert "挂单后一直封死到收盘" in got["reason"]
    assert got.get("board_filled") is not True


def test_settle_fills_when_board_reopened_after_queue(data_dir, monkeypatch):
    """挂单后真的开过板 → 仍按板价成交, reason 标明是「挂单后」。"""
    _open_day(data_dir)
    _write_minutes(
        data_dir, SYM, DAY, _minutes_full_day(dip_before=False, dip_after=True)
    )
    order = _queue_buy_at(data_dir, monkeypatch, time(10, 30))

    summary = paper.settle_day(data_dir, DAY.isoformat())
    assert summary["filled"] == 1
    got = paper.get_order(data_dir, order["id"])
    assert got["status"] == "filled"
    assert got["fill_price"] == pytest.approx(LIMIT)
    assert got["board_filled"] is True
    assert got["board_basis"] == "minute"
    assert "挂单后开过板" in got["reason"]


def test_settle_expires_when_minutes_incomplete_and_board_seen(data_dir, monkeypatch):
    """分钟线只到 09:52、日线又看到开过板 → 不能按日线拍板成交, 当日作废。

    v0.3.102 (用户 m08613) 之前的实现「退回日线口径」直接认为排到队了, 于是
    10:27 挂的涨停买单在 15:51 照样按板价成交 —— 用户原话「收盘过后肯定不能成交啊」。
    日线 low 只能证明「全天开过板」, 说不出开板发生在挂单之前还是之后。
    """
    _open_day(data_dir)
    _write_minutes(
        data_dir, SYM, DAY, [("09:31", 11.0, 11.0, 11.0), ("09:52", 11.0, 11.0, 11.0)]
    )
    order = _queue_buy_at(data_dir, monkeypatch, time(13, 42))

    summary = paper.settle_day(data_dir, DAY.isoformat())
    assert summary["filled"] == 0, "缺分钟证据时不得按日线冒充排到队"
    assert summary["expired"] == 1
    got = paper.get_order(data_dir, order["id"])
    assert got["status"] == "expired"
    assert got.get("board_filled") is not True
    assert "无法确认挂单后开过板" in got["reason"]


def test_settle_without_minutes_expires_instead_of_daily_fill(data_dir, monkeypatch):
    """完全没有分钟分区、日线开过板 → 同样当日作废 (旧行为是照成交)。"""
    _open_day(data_dir)
    order = _queue_buy_at(data_dir, monkeypatch, time(13, 42))
    summary = paper.settle_day(data_dir, DAY.isoformat())
    assert summary["filled"] == 0
    assert summary["expired"] == 1
    got = paper.get_order(data_dir, order["id"])
    assert got["status"] == "expired"
    assert got.get("board_filled") is not True


def test_settle_without_minutes_fills_when_queued_from_open(data_dir, monkeypatch):
    """开盘前就挂上 (09:30 进场排队) + 日线看到开过板 + 无分钟线 → 仍可成交。

    v0.3.102 的取舍: 日线证明不了开板时刻, 但挂单发生在开盘那一刻时,「全天开过板」
    与「挂单后开过板」等价 —— `next_open` 这类隔日顺延单正是这种形态, 不能因为
    当日分钟分区缺失就把它们全部误杀。盘中才挂的单一律当日作废 (见上一个用例)。
    """
    _open_day(data_dir)
    order = _queue_buy_at(data_dir, monkeypatch, time(9, 30))
    queued = paper.get_order(data_dir, order["id"])["board_queued_at"]
    assert queued.startswith("2026-12-04T09:30:00"), queued

    summary = paper.settle_day(data_dir, DAY.isoformat())
    assert summary["filled"] == 1, "开盘即进场的单不能因缺分钟线被误杀"
    got = paper.get_order(data_dir, order["id"])
    assert got["status"] == "filled"
    assert got["fill_price"] == pytest.approx(LIMIT)
    assert got["board_filled"] is True
    assert got["board_basis"] == "daily"
    assert "当日开过板" in got["reason"]


def test_queued_from_open_only_accepts_open_clock():
    """`_queued_from_open` 只认 09:30 及更早; 时刻缺失/盘中一律 False。"""
    assert paper._queued_from_open("2026-12-04T09:30:00+08:00") is True
    assert paper._queued_from_open("2026-12-04T09:15:00+08:00") is True
    assert paper._queued_from_open("2026-12-04T09:30:01+08:00") is False
    assert paper._queued_from_open("2026-12-04T10:27:01+08:00") is False
    assert paper._queued_from_open("") is False
    assert paper._queued_from_open("2026-12-04") is False


def test_settle_without_minutes_still_expires_when_sealed_all_day(data_dir, monkeypatch):
    """日线本身就是一字板 (low == 涨停价) 且无分钟线 → 一路封死, 当日作废。"""
    _seal_day(data_dir)
    order = _queue_buy_at(data_dir, monkeypatch, time(13, 42))
    summary = paper.settle_day(data_dir, DAY.isoformat())
    assert summary["filled"] == 0
    got = paper.get_order(data_dir, order["id"])
    assert got["status"] == "expired"
    assert "全天封死未开板" in got["reason"]


# ── ③ 挂单前提示 (pending_today_hint) 同口径 ─────────────
def test_pending_hint_uses_the_same_window(data_dir, monkeypatch):
    _open_day(data_dir)
    _write_minutes(data_dir, SYM, DAY, _minutes_full_day(dip_before=True))
    order = _queue_buy_at(data_dir, monkeypatch, time(13, 42))

    hint = paper.pending_today_hint(data_dir, paper.get_order(data_dir, order["id"]))
    assert hint["fillable"] is False
    assert "挂单后一直封死到收盘" in hint["note"]
    assert "作废" in hint["note"]


def test_pending_hint_reports_post_queue_open(data_dir, monkeypatch):
    _open_day(data_dir)
    _write_minutes(
        data_dir, SYM, DAY, _minutes_full_day(dip_before=False, dip_after=True)
    )
    order = _queue_buy_at(data_dir, monkeypatch, time(10, 30))

    hint = paper.pending_today_hint(data_dir, paper.get_order(data_dir, order["id"]))
    assert hint["fillable"] is True
    assert "挂单后开过板" in hint["note"]
