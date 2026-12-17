"""盘后缺口驱动补拉的目标推导 (services/minute_gaps.recent_gap_targets)。

背景 (v0.3.100, 用户 m05435「为啥会都缺少分钟线, 需要能及时更新」):
盘后同步原先从本地最新分钟K追尾增量, 收盘后最新时间就是 15:00 —— 追尾区间为空,
于是当日更早的缺口永远补不上 (2026-12-09 实测 09:30-13:00 全缺)。
这里锁死新的目标口径: 只补「该有而没有」的 (symbol, 交易日)。
"""
from __future__ import annotations

import datetime as _dt
from pathlib import Path

import polars as pl

from app.services.minute_gaps import recent_gap_targets

_TODAY = _dt.date(2026, 10, 23)
# 工作日, 且都早于 _TODAY, 保证按「历史日 = 240 根」判定
_D1 = "2026-10-20"
_D2 = "2026-10-21"
_D3 = "2026-10-22"


def _bump(clock: str, minutes: int = 1) -> str:
    t = _dt.datetime.combine(_dt.date(2000, 1, 1), _dt.time(int(clock[:2]), int(clock[3:])))
    return (t + _dt.timedelta(minutes=minutes)).strftime("%H:%M")


def _session_clocks() -> list[str]:
    """09:31~11:30 + 13:01~15:00, 共 240 根。"""
    out: list[str] = []
    clock = "09:31"
    while clock <= "11:30":
        out.append(clock)
        clock = _bump(clock)
    clock = "13:01"
    while clock <= "15:00":
        out.append(clock)
        clock = _bump(clock)
    return out


def _frame(symbol: str, day: str, clocks: list[str], volume: float = 100.0) -> pl.DataFrame:
    base = _dt.date.fromisoformat(day)
    return pl.DataFrame({
        "symbol": [symbol] * len(clocks),
        "datetime": [
            _dt.datetime.combine(base, _dt.time(int(c[:2]), int(c[3:]))) for c in clocks
        ],
        "volume": [volume] * len(clocks),
        "amount": [volume * 10.0] * len(clocks),
    }).with_columns(pl.col("datetime").cast(pl.Datetime("us")))


def _write_minute(minute_dir: Path, day: str, frames: list[pl.DataFrame]) -> None:
    folder = minute_dir / f"date={day}"
    folder.mkdir(parents=True, exist_ok=True)
    if frames:
        pl.concat(frames).write_parquet(folder / "part.parquet")
    else:
        pl.DataFrame(schema={
            "symbol": pl.String, "datetime": pl.Datetime("us"),
            "volume": pl.Float64, "amount": pl.Float64,
        }).write_parquet(folder / "part.parquet")


def _write_daily(daily_dir: Path, day: str, symbols: list[str]) -> None:
    folder = daily_dir / f"date={day}"
    folder.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": symbols,
        "volume": [1000.0] * len(symbols),
        "amount": [10000.0] * len(symbols),
    }).write_parquet(folder / "part.parquet")


def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    minute_dir = tmp_path / "kline_minute"
    daily_dir = tmp_path / "kline_daily"
    minute_dir.mkdir(parents=True, exist_ok=True)
    daily_dir.mkdir(parents=True, exist_ok=True)
    return minute_dir, daily_dir


def _full(symbol: str, day: str) -> pl.DataFrame:
    return _frame(symbol, day, _session_clocks())


def _tail_cut(symbol: str, day: str, end: str = "11:30") -> pl.DataFrame:
    return _frame(symbol, day, [c for c in _session_clocks() if c <= end])


def _targets(minute_dir: Path, daily_dir: Path, *, days: int = 5, universe: list[str] | None = None):
    return recent_gap_targets(
        minute_dir,
        today=_TODAY,
        now_hm=(16, 0),
        days=days,
        universe=universe if universe is not None else ["600000.SH"],
        daily_dir=daily_dir,
    )


# ---------------------------------------------------------------- 基本口径


def test_complete_window_needs_no_target(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    _write_minute(minute_dir, _D3, [_full("600000.SH", _D3)])
    _write_daily(daily_dir, _D3, ["600000.SH"])
    assert _targets(minute_dir, daily_dir) == {}


def test_partial_partition_targets_only_the_broken_symbol(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    _write_minute(minute_dir, _D3, [
        _full("600000.SH", _D3),
        _tail_cut("600519.SH", _D3),
    ])
    _write_daily(daily_dir, _D3, ["600000.SH", "600519.SH"])
    got = _targets(minute_dir, daily_dir, universe=["600000.SH", "600519.SH"])
    assert got == {_D3: ["600519.SH"]}


def test_missing_partition_falls_back_to_whole_universe(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    _write_minute(minute_dir, _D3, [_full("600000.SH", _D3)])
    # 日K有 10-21, 分钟分区整片缺失 (停机/冷启动)
    _write_daily(daily_dir, _D2, ["600000.SH"])
    _write_daily(daily_dir, _D3, ["600000.SH"])
    got = _targets(minute_dir, daily_dir, universe=["600000.SH", "600519.SH"])
    assert got == {_D2: ["600000.SH", "600519.SH"]}


def test_empty_partition_is_treated_as_gap_not_complete(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    _write_minute(minute_dir, _D3, [])          # 分区存在但一行都没有
    _write_daily(daily_dir, _D3, ["600000.SH"])
    got = _targets(minute_dir, daily_dir, universe=["600000.SH", "600519.SH"])
    assert got == {_D3: ["600000.SH", "600519.SH"]}


def test_daily_calendar_recovers_days_absent_from_minute_dir(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    _write_minute(minute_dir, _D3, [_full("600000.SH", _D3)])
    for day in (_D1, _D2, _D3):
        _write_daily(daily_dir, day, ["600000.SH"])
    got = _targets(minute_dir, daily_dir)
    assert set(got) == {_D1, _D2}


def test_window_is_clamped_to_requested_days(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    for day in (_D1, _D2, _D3):
        _write_daily(daily_dir, day, ["600000.SH"])
    got = _targets(minute_dir, daily_dir, days=2)
    assert set(got) == {_D2, _D3}


def test_without_calendar_still_covers_today(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    got = _targets(minute_dir, daily_dir, universe=["600000.SH"])
    assert got == {_TODAY.isoformat(): ["600000.SH"]}


def test_source_depth_clamps_the_window(tmp_path: Path) -> None:
    """源深度外的日期物理上补不出来 (sina 只返回「从现在往回数 N 根」), 不做目标。"""
    minute_dir, daily_dir = _dirs(tmp_path)
    for day in (_D1, _D2, _D3):
        _write_daily(daily_dir, day, ["600000.SH"])

    deep = recent_gap_targets(
        minute_dir, today=_TODAY, now_hm=(16, 0), days=5,
        universe=["600000.SH"], daily_dir=daily_dir,
    )
    assert set(deep) == {_D1, _D2, _D3}

    shallow = recent_gap_targets(
        minute_dir, today=_TODAY, now_hm=(16, 0), days=5,
        universe=["600000.SH"], daily_dir=daily_dir, source_depth_days=2,
    )
    assert set(shallow) == {_D2, _D3}

    # 深度 >= 窗口: 不裁剪
    wide = recent_gap_targets(
        minute_dir, today=_TODAY, now_hm=(16, 0), days=5,
        universe=["600000.SH"], daily_dir=daily_dir, source_depth_days=99,
    )
    assert set(wide) == {_D1, _D2, _D3}


# ---------------------------------------------------------------- 跨度判据


def test_sparse_but_full_span_is_not_a_target(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    # 北交所式标的: 只有 61 根, 但跨度是完整的 09:31~15:00 → 上游本来就没有
    clocks = _session_clocks()
    sparse = sorted(set(clocks[::4]) | {"09:31", "15:00"})
    assert sparse[0] == "09:31" and sparse[-1] == "15:00"
    assert len(sparse) < 240 * 0.9
    _write_minute(minute_dir, _D3, [_frame("830799.BJ", _D3, sparse)])
    _write_daily(daily_dir, _D3, ["830799.BJ"])
    assert _targets(minute_dir, daily_dir, universe=["830799.BJ"]) == {}


def test_truncated_tail_is_a_target(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    _write_minute(minute_dir, _D3, [_tail_cut("600000.SH", _D3, "14:00")])
    _write_daily(daily_dir, _D3, ["600000.SH"])
    got = _targets(minute_dir, daily_dir)
    assert got == {_D3: ["600000.SH"]}


def test_truncated_head_is_a_target(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    late = [c for c in _session_clocks() if c >= "10:00"]
    _write_minute(minute_dir, _D3, [_frame("600000.SH", _D3, late)])
    _write_daily(daily_dir, _D3, ["600000.SH"])
    got = _targets(minute_dir, daily_dir)
    assert got == {_D3: ["600000.SH"]}


# ---------------------------------------------------------------- 边界


def test_degenerate_inputs_return_empty(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    _write_minute(minute_dir, _D3, [_full("600000.SH", _D3)])
    _write_daily(daily_dir, _D3, ["600000.SH"])
    assert _targets(minute_dir, daily_dir, days=0) == {}
    assert _targets(minute_dir, daily_dir, universe=[]) == {}


def test_intraday_day_is_not_judged_before_open(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    today = _TODAY.isoformat()
    _write_minute(minute_dir, today, [_frame("600000.SH", today, ["09:31"])])
    _write_daily(daily_dir, today, ["600000.SH"])
    got = recent_gap_targets(
        minute_dir, today=_TODAY, now_hm=(9, 0),
        days=5, universe=["600000.SH"], daily_dir=daily_dir,
    )
    assert got == {}


def test_intraday_partial_day_targets_missing_symbols(tmp_path: Path) -> None:
    minute_dir, daily_dir = _dirs(tmp_path)
    today = _TODAY.isoformat()
    # 10:30 收盘那一刻应落 09:31~10:30 共 60 根
    clocks = [c for c in _session_clocks() if c <= "10:30"]
    _write_minute(minute_dir, today, [
        _frame("600000.SH", today, clocks),
        _frame("600519.SH", today, clocks),
    ])
    _write_daily(daily_dir, today, ["600000.SH", "600519.SH"])
    got = recent_gap_targets(
        minute_dir, today=_TODAY, now_hm=(10, 30),
        days=5, universe=["600000.SH", "600519.SH"], daily_dir=daily_dir,
    )
    # 当日 10:30 应有 60 根, 两只都有 → 不算缺口
    assert got == {}

    got = recent_gap_targets(
        minute_dir, today=_TODAY, now_hm=(11, 30),
        days=5, universe=["600000.SH"], daily_dir=daily_dir,
    )
    assert got == {today: ["600000.SH"]}
