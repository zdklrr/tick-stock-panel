"""主源失败自动切备用源 (用户 m14169 第 1 项)。

只验证「候选链迭代 + 调用顺序」关键逻辑; repo/capset/外部客户端全部用
monkeypatch 隔离, 不跑端到端落盘。
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl

from app.data_providers import custom
from app.services import kline_sync, preferences, quote_service

STOCK = "600519.SH"
DAY = datetime(2026, 12, 16)


# ---------------------------------------------------------------- quote_service


class _RealtimeProvider:
    def __init__(self, records=None, error=None):
        self._records = records or []
        self._error = error

    def get_realtime(self):
        if self._error is not None:
            raise self._error
        return list(self._records)


def _quote_env(monkeypatch, providers, chain):
    monkeypatch.setattr(preferences, "load", lambda: {})
    monkeypatch.setattr(preferences, "data_source_stamp", lambda: ("stamp",))
    monkeypatch.setattr(
        preferences, "resolve_provider_chain",
        lambda field: list(chain) if field == "realtime_data_provider" else ["tickflow"],
    )
    monkeypatch.setattr(custom, "provider_has_dataset", lambda name, dataset: True)
    calls: list[str] = []

    def get_provider(name):
        calls.append(name)
        return providers[name]

    monkeypatch.setattr(custom, "get_provider", get_provider)
    service = quote_service.QuoteService()
    monkeypatch.setattr(
        service, "_wanted_quotes",
        lambda: {"stock": {STOCK}, "etf": set(), "index": set()},
    )
    captured: list[list[dict]] = []

    def process(records, **kwargs):
        captured.append(records)
        return "processed"

    monkeypatch.setattr(service, "_process_full_market_records", process)
    paid = Mock(side_effect=AssertionError("自定义源失败不得自动回落付费 tickflow"))
    monkeypatch.setattr("app.tickflow.client.get_paid_realtime_client", paid)
    return service, calls, captured, paid


def test_quote_switches_to_backup_when_primary_raises(monkeypatch, caplog):
    providers = {
        "primary": _RealtimeProvider(error=RuntimeError("primary down")),
        "backup": _RealtimeProvider(records=[{"symbol": STOCK, "last_price": 10.0}]),
    }
    service, calls, captured, paid = _quote_env(
        monkeypatch, providers, ["primary", "backup", "tickflow"])

    with caplog.at_level(logging.INFO):
        result = service._fetch_full_market_quotes()

    assert result == "processed"
    assert calls == ["primary", "backup"]
    assert len(captured) == 1 and captured[0][0]["symbol"] == STOCK
    assert any("备用源 backup" in r.getMessage() for r in caplog.records)
    paid.assert_not_called()


def test_quote_index_only_source_is_not_treated_as_success(monkeypatch):
    providers = {
        "primary": _RealtimeProvider(records=[{"symbol": "000001.SH", "last_price": 3000.0}]),
        "backup": _RealtimeProvider(records=[{"symbol": STOCK, "last_price": 10.0}]),
    }
    service, calls, captured, _ = _quote_env(
        monkeypatch, providers, ["primary", "backup", "tickflow"])

    assert service._fetch_full_market_quotes() == "processed"
    assert calls == ["primary", "backup"]
    assert len(captured) == 1 and captured[0][0]["symbol"] == STOCK


def test_quote_all_custom_sources_failed_keeps_existing_quotes(monkeypatch, caplog):
    providers = {
        "primary": _RealtimeProvider(error=RuntimeError("primary down")),
        "backup": _RealtimeProvider(records=[]),
    }
    service, calls, captured, paid = _quote_env(
        monkeypatch, providers, ["primary", "backup", "tickflow"])

    with caplog.at_level(logging.WARNING):
        result = service._fetch_full_market_quotes()

    assert result is None
    assert calls == ["primary", "backup"]
    assert captured == []
    paid.assert_not_called()
    assert any("均不可用，保留已有行情" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------- sync_and_persist_daily_batch


class _DailyProvider:
    def __init__(self, df=None, error=None):
        self._df = df
        self._error = error

    def get_daily(self, symbols, **kwargs):
        if self._error is not None:
            raise self._error
        return self._df


def _daily_frame():
    return pl.DataFrame({
        "symbol": [STOCK], "date": [DAY.date()],
        "open": [10.0], "high": [11.0], "low": [9.5], "close": [10.5],
        "volume": [100.0], "amount": [1050.0],
    })


def _sync_env(monkeypatch, tmp_path, providers, chain):
    monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: chain[0])
    monkeypatch.setattr(
        preferences, "resolve_provider_chain",
        lambda field: list(chain) if field == "daily_data_provider" else ["tickflow"],
    )
    monkeypatch.setattr(custom, "provider_has_dataset", lambda name, dataset: True)
    calls: list[str] = []

    def get_provider(name):
        calls.append(name)
        return providers[name]

    monkeypatch.setattr(custom, "get_provider", get_provider)
    monkeypatch.setattr(
        kline_sync, "_normalize_bare_symbols",
        lambda syms, data_dir: (list(syms), {}, []),
    )
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=Path(tmp_path)),
        append_daily=Mock(),
        refresh_view=Mock(),
    )
    return repo, calls


def test_daily_sync_switches_to_backup_when_primary_fails(monkeypatch, tmp_path, caplog):
    providers = {
        "primary": _DailyProvider(error=RuntimeError("primary down")),
        "backup": _DailyProvider(df=_daily_frame()),
    }
    repo, calls = _sync_env(monkeypatch, tmp_path, providers, ["primary", "backup", "tickflow"])

    with caplog.at_level(logging.INFO):
        written = kline_sync.sync_and_persist_daily_batch([STOCK], repo, Mock())

    assert written == 1
    assert calls == ["primary", "backup"]
    repo.append_daily.assert_called_once()
    assert any("备用源 backup" in r.getMessage() for r in caplog.records)


def test_daily_sync_all_custom_failed_falls_back_to_tickflow(monkeypatch, tmp_path):
    providers = {
        "primary": _DailyProvider(error=RuntimeError("primary down")),
        "backup": _DailyProvider(df=pl.DataFrame()),  # 软失败: 200 空结果
    }
    repo, calls = _sync_env(monkeypatch, tmp_path, providers, ["primary", "backup", "tickflow"])
    sync_daily = Mock(return_value=pl.DataFrame())
    monkeypatch.setattr(kline_sync, "sync_daily_batch", sync_daily)
    monkeypatch.setattr(
        kline_sync, "resolve_limit",
        lambda *args, **kwargs: SimpleNamespace(batch=100, rpm=1000),
    )
    capset = SimpleNamespace(has=lambda cap: True)

    written = kline_sync.sync_and_persist_daily_batch([STOCK], repo, capset)

    assert written == 0
    assert calls == ["primary", "backup"]
    sync_daily.assert_called_once()
    repo.append_daily.assert_not_called()


# --------------------------------------------------------------- iter_daily_frames


def test_iter_daily_frames_skips_source_that_yields_no_rows(monkeypatch):
    chain = ["primary", "backup", "tickflow"]
    monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: chain[0])
    monkeypatch.setattr(
        preferences, "resolve_provider_chain",
        lambda field: list(chain) if field == "daily_data_provider" else ["tickflow"],
    )
    monkeypatch.setattr(custom, "provider_has_dataset", lambda name, dataset: True)
    calls: list[str] = []

    def get_provider(name):
        calls.append(name)
        return SimpleNamespace(name=name)

    monkeypatch.setattr(custom, "get_provider", get_provider)

    def fake_iter(provider, symbols, **kwargs):
        if provider.name == "backup":
            yield _daily_frame()

    monkeypatch.setattr(kline_sync, "iter_custom_daily_frames", fake_iter)

    frames = list(kline_sync.iter_daily_frames(
        [STOCK], Mock(), start_time=datetime(2026, 1, 1), end_time=DAY))

    assert calls == ["primary", "backup"]
    assert len(frames) == 1 and frames[0]["symbol"][0] == STOCK
