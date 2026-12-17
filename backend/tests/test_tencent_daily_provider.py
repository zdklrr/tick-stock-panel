"""腾讯插件日K备用源测试: monkeypatch free_daily 底层, 验证 frame 契约与软返回。"""
from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from app.plugins.tencent.provider import TencentProvider, _TencentConfig

_DAILY_SCHEMA = {
    "symbol": pl.String,
    "date": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
    "quote_ts": pl.Int64,
}


def _frame(symbol="600000.SH") -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [symbol, symbol],
        "date": [date(2026, 12, 15), date(2026, 12, 16)],
        "open": [10.0, 10.1],
        "high": [10.5, 10.6],
        "low": [9.9, 10.0],
        "close": [10.4, 10.3],
        "volume": [1000.0, 1100.0],
        "amount": [10400000.0, 11330000.0],
        "quote_ts": [1765756800000, 1765843200000],
    }, schema=_DAILY_SCHEMA)


def test_daily_dataset_declared():
    provider = TencentProvider()
    assert "daily" in provider.config.datasets
    assert "daily" in _TencentConfig().datasets


def test_get_daily_aggregates_frames_and_fields(monkeypatch):
    import app.services.free_daily as free_daily

    seen = {}

    def _fake(symbols, *, start_time=None, end_time=None, data_dir=None,
              on_chunk_done=None, workers=8):
        seen.update(symbols=symbols, data_dir=data_dir, workers=workers,
                    start_time=start_time, end_time=end_time)
        yield _frame("600000.SH")
        yield _frame("000001.SZ")

    monkeypatch.setattr(free_daily, "iter_free_daily_frames", _fake)
    provider = TencentProvider()

    frame = provider.get_daily(["600000.SH", "000001.SZ"])

    assert frame.height == 4
    assert set(frame.columns) == {
        "symbol", "date", "open", "high", "low", "close", "volume", "amount", "quote_ts",
    }
    assert frame["symbol"].to_list() == [
        "600000.SH", "600000.SH", "000001.SZ", "000001.SZ",
    ]
    assert seen["symbols"] == ["600000.SH", "000001.SZ"]
    assert seen["data_dir"] is None
    assert seen["workers"] == 8


def test_iter_daily_forwards_args(monkeypatch):
    import app.services.free_daily as free_daily

    seen = {}

    def _fake(symbols, **kwargs):
        seen.update(symbols=symbols, **kwargs)
        yield _frame()

    monkeypatch.setattr(free_daily, "iter_free_daily_frames", _fake)
    provider = TencentProvider()
    cb = lambda done, total: None
    frames = list(provider.iter_daily(["600000.SH"], start_time=None, end_time=None,
                                      asset_type="stock", on_chunk_done=cb))
    assert len(frames) == 1
    assert seen["on_chunk_done"] is cb


def test_get_daily_soft_return_empty_frame_on_failure(monkeypatch):
    import app.services.free_daily as free_daily

    def _boom(symbols, **kwargs):
        raise RuntimeError("network down")
        yield  # pragma: no cover

    monkeypatch.setattr(free_daily, "iter_free_daily_frames", _boom)
    frame = TencentProvider().get_daily(["600000.SH"])
    assert frame.is_empty()
    assert set(frame.columns) == set(_DAILY_SCHEMA)


def test_test_dataset_daily_returns_probe(monkeypatch):
    import app.services.free_daily as free_daily

    monkeypatch.setattr(
        free_daily, "iter_free_daily_frames",
        lambda symbols, **kwargs: iter([_frame(symbols[0])]),
    )
    result = TencentProvider().test_dataset("daily")
    assert result["provider"] == "tencent"
    assert result["dataset"] == "daily"
    assert result["rows"] == 2
    assert "date" in result["columns"]
