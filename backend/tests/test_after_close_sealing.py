"""v0.3.84 (用户 m47157): 盘后没跑成时, 看板涨停家数与情绪周期不得永远停在盘中快照。

线上实测的三条真实故障链 (923 端口 2026-11-27):
  1. 收盘后 `sync_daily` 阶段被扶摇 free-api 的 `HTTP 429` 打死 →
     `run_now` 中断 → enriched / regime / 结算全部不跑,
     当天的 enriched 分区永远停留在 15:00:29 的盘中快照。
  2. 五档 `depth.batch` 收盘后只覆盖 212 只 (当日涨停 437 只),
     却据此扣掉 6 只「假涨停」→ 看板显示 431/0 而不是 437/1。
  3. `detect_stale_dates` 只比 mtime → regime 在 15:19 写过之后就再也
     不认为 enriched 过期, 盘中算出来的涨停家数被永久固化。

本文件把这三条各自钉成回归用例。
"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.services import kline_sync, regime_builder
from app.services.market_overview_builder import (
    _SEALED_MIN_COVERAGE,
    _sealed_coverage_ok,
    build_market_overview,
)
from app.tickflow.repository import DataStore, KlineRepository

DAY = date(2026, 11, 27)


# ----------------------------------------------------------------------
# 1) 五档覆盖率闸门
# ----------------------------------------------------------------------

def test_coverage_ok_when_all_limit_symbols_are_covered():
    syms = {"600000.SH", "000001.SZ"}
    sealed = {"600000.SH": {"sealed": True}, "000001.SZ": {"sealed": True}}
    assert _sealed_coverage_ok(sealed, syms) is True


def test_coverage_rejects_partial_depth_snapshot():
    """923 实测: 212/437 ≈ 48%, 远低于阈值, 必须判为「不承认」。"""
    syms = {f"{i:06d}.SZ" for i in range(437)}
    sealed = {sym: {"sealed": True} for sym in list(syms)[:212]}
    assert _sealed_coverage_ok(sealed, syms) is False
    assert _SEALED_MIN_COVERAGE > 0.48


def test_coverage_edge_at_threshold():
    syms = {f"{i:04d}.SZ" for i in range(100)}
    covered = list(syms)[:95]
    assert _sealed_coverage_ok({s: {"sealed": True} for s in covered}, syms) is True
    assert _sealed_coverage_ok({s: {"sealed": True} for s in covered[:94]}, syms) is False


def test_coverage_empty_cases():
    assert _sealed_coverage_ok({}, set()) is True       # 无涨跌停 → 无需修正
    assert _sealed_coverage_ok({}, {"600000.SH"}) is False  # 有名单但没快照
    assert _sealed_coverage_ok({"600000.SH": {}}, {"600000.SH"}) is True


# ----------------------------------------------------------------------
# 2) build_market_overview 不再用不完整五档扣减
# ----------------------------------------------------------------------

def _enriched(rows: int = 6) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [f"{i:06d}.SZ" for i in range(rows)],
        "name": ["甲", "乙", "丙", "丁", "戊", "己"][:rows],
        "close": [11.0] * rows,
        "change_pct": [0.1] * rows,
        "amount": [1e8] * rows,
        "turnover_rate": [1.0] * rows,
        "volume": [1e5] * rows,
        "vol_ratio_5d": [1.0] * rows,
        "consecutive_limit_ups": [1] * rows,
        "signal_limit_up": [True] * rows,
        "signal_broken_limit_up": [False] * rows,
        "signal_limit_down": [False] * rows,
        "ma5": [10.0] * rows,
        "ma20": [10.0] * rows,
        "ma60": [10.0] * rows,
        "high_60d": [20.0] * rows,
        "low_60d": [5.0] * rows,
        "signal_n_day_high": [False] * rows,
        "signal_n_day_low": [False] * rows,
    })


def _repo_with(monkeypatch, df: pl.DataFrame, data_dir=None):
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=data_dir, db=None),
        get_enriched_latest=lambda: (df, DAY),
        get_enriched_latest_asset=lambda _t: (df, DAY),
        get_enriched_history=lambda *a, **k: df,
        get_instruments=lambda: pl.DataFrame(),
        get_instruments_asset=lambda _t: pl.DataFrame(),
        get_etf_symbol_set=set,
        get_index_symbol_set=set,
        get_name_map=lambda _syms: {},
    )
    monkeypatch.setattr(
        "app.services.screener.ScreenerService.latest_date", lambda self: DAY, raising=False
    )
    monkeypatch.setattr(
        "app.services.screener.ScreenerService._load_enriched_for_date",
        lambda self, _d: df,
        raising=False,
    )
    monkeypatch.setattr(
        "app.services.screener.ScreenerService.load_prior_consecutive",
        lambda self, _d, _c: pl.DataFrame(),
        raising=False,
    )
    return repo


class _Depth:
    def __init__(self, sealed_map: dict) -> None:
        self._map = sealed_map

    def get_sealed_map(self, _as_of, is_down: bool = False) -> dict:
        return {} if is_down else self._map

    def is_sealed_ready(self, _as_of) -> bool:
        return True

    def get_sealed_age(self, _as_of):
        return None


def test_overview_keeps_limit_up_when_depth_covers_only_one_symbol(monkeypatch, tmp_path):
    """只覆盖 1/6 只时的「假涨停」结论不可信 → 涨停家数不得被扣减。"""
    df = _enriched(6)
    repo = _repo_with(monkeypatch, df, data_dir=tmp_path)
    depth = _Depth({"000000.SZ": {"sealed": False}})
    out = build_market_overview(repo, None, depth, DAY)
    assert out["limit"]["limit_up"] == 6
    assert out["limit"]["sealed_ready"] is False
    assert out["limit"]["fake_up"] == 1  # 仍如实报出观察到的那只


def test_overview_applies_correction_when_depth_covers_everything(monkeypatch, tmp_path):
    df = _enriched(6)
    repo = _repo_with(monkeypatch, df, data_dir=tmp_path)
    depth = _Depth({f"{i:06d}.SZ": {"sealed": False} for i in range(6)})
    out = build_market_overview(repo, None, depth, DAY)
    assert out["limit"]["sealed_ready"] is True
    assert out["limit"]["limit_up"] == 0
    assert out["limit"]["fake_up"] == 6


# ----------------------------------------------------------------------
# 3) regime: 盘中快照判据
# ----------------------------------------------------------------------

def _write_day(root, enriched_close: float, daily_close: float) -> None:
    ed = root / "kline_daily_enriched" / f"date={DAY.isoformat()}"
    dd = root / "kline_daily" / f"date={DAY.isoformat()}"
    ed.mkdir(parents=True, exist_ok=True)
    dd.mkdir(parents=True, exist_ok=True)
    quote_ts = int(datetime(2026, 11, 27, 15, 0, 29, tzinfo=CN_TZ).timestamp() * 1000)
    pl.DataFrame({
        "symbol": ["600519.SH", "000001.SZ"],
        "raw_close": [enriched_close, enriched_close],
        "quote_ts": [quote_ts, quote_ts],
    }).write_parquet(ed / "part.parquet")
    pl.DataFrame({
        "symbol": ["600519.SH", "000001.SZ"],
        "close": [daily_close, daily_close],
    }).write_parquet(dd / "part.parquet")


def _regime_row(d: date = DAY) -> pl.DataFrame:
    return pl.DataFrame({"date": [d], "limit_up": [428]})


def test_intraday_snapshot_with_wrong_price_is_stale(tmp_path):
    _write_day(tmp_path, enriched_close=9.0, daily_close=10.0)
    regime_builder.upsert_regime_history(tmp_path, _regime_row())
    repo = KlineRepository(DataStore(tmp_path))
    assert regime_builder.detect_stale_dates(tmp_path, repo) == [DAY]


def test_intraday_timestamp_with_correct_price_is_not_stale(tmp_path):
    """923 实测形态: quote_ts 停在 15:00:29, 但收盘价与官方日线逐笔相等。

    这种分区不需要重算 —— 否则每 30 分钟补算都会把同样的数字再算一遍。
    """
    _write_day(tmp_path, enriched_close=10.0, daily_close=10.0)
    regime_builder.upsert_regime_history(tmp_path, _regime_row())
    repo = KlineRepository(DataStore(tmp_path))
    assert regime_builder.detect_stale_dates(tmp_path, repo) == []


def test_finalized_partition_is_not_stale(tmp_path):
    """quote_ts 晚于收盘线 (盘后定版) 且价格一致 → 不 stale。"""
    ed = tmp_path / "kline_daily_enriched" / f"date={DAY.isoformat()}"
    dd = tmp_path / "kline_daily" / f"date={DAY.isoformat()}"
    ed.mkdir(parents=True)
    dd.mkdir(parents=True)
    quote_ts = int(datetime(2026, 11, 27, 18, 30, 0, tzinfo=CN_TZ).timestamp() * 1000)
    pl.DataFrame({
        "symbol": ["600519.SH"], "raw_close": [10.0], "quote_ts": [quote_ts],
    }).write_parquet(ed / "part.parquet")
    pl.DataFrame({"symbol": ["600519.SH"], "close": [10.0]}).write_parquet(dd / "part.parquet")
    regime_builder.upsert_regime_history(tmp_path, _regime_row())
    repo = KlineRepository(DataStore(tmp_path))
    assert regime_builder.detect_stale_dates(tmp_path, repo) == []


# ----------------------------------------------------------------------
# 4) kline_sync: 429 不得让整轮作废
# ----------------------------------------------------------------------

class _RateLimitedProvider:
    """模拟扶摇: 前两只成功, 第三只撞 429 (软返回并记名单), 第四只继续成功。"""

    def __init__(self) -> None:
        self._last_failed_symbols: list[str] = []

    def iter_daily(self, symbols, start_time=None, end_time=None, on_chunk_done=None):
        df = pl.DataFrame({
            "symbol": ["000001.SZ", "000002.SZ", "000004.SZ"],
            "date": [DAY, DAY, DAY],
            "open": [10.0] * 3, "high": [11.0] * 3, "low": [9.0] * 3,
            "close": [10.5] * 3, "volume": [100.0] * 3, "amount": [1050.0] * 3,
        })
        self._last_failed_symbols = ["000003.SZ"]
        yield df


def _route(monkeypatch, provider):
    monkeypatch.setattr(kline_sync.preferences, "get_daily_data_provider", lambda: "fuyao")
    from app.data_providers import custom
    monkeypatch.setattr(
        custom, "provider_has_dataset", lambda name, dataset: name == "fuyao" and dataset == "daily"
    )
    monkeypatch.setattr(custom, "get_provider", lambda _name: provider)


def test_rate_limited_symbols_are_reported_and_others_persisted(monkeypatch, tmp_path):
    provider = _RateLimitedProvider()
    _route(monkeypatch, provider)
    repo = KlineRepository(DataStore(tmp_path))
    failed: list[str] = []
    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"], repo, object(),
        start_date=datetime(2026, 11, 27), end_date=datetime(2026, 11, 27),
        failed_out=failed,
    )
    assert written == 3
    assert failed == ["000003.SZ"]
    parts = (tmp_path / "kline_daily" / f"date={DAY.isoformat()}").glob("*.parquet")
    stored = pl.concat([pl.read_parquet(p) for p in parts])
    assert set(stored["symbol"]) == {"000001.SZ", "000002.SZ", "000004.SZ"}


def test_streaming_exception_keeps_already_fetched_chunks(monkeypatch, tmp_path):
    """流到一半抛错: 已取到的批次必须照常落盘, 未取到的当缺口上报。"""
    class _Boom:
        _last_failed_symbols: list[str] = []

        def iter_daily(self, symbols, start_time=None, end_time=None, on_chunk_done=None):
            yield pl.DataFrame({
                "symbol": ["000001.SZ"], "date": [DAY], "open": [10.0], "high": [11.0],
                "low": [9.0], "close": [10.5], "volume": [100.0], "amount": [1050.0],
            })
            raise RuntimeError("network lost")

    _route(monkeypatch, _Boom())
    repo = KlineRepository(DataStore(tmp_path))
    failed: list[str] = []
    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ", "000002.SZ"], repo, object(),
        start_date=datetime(2026, 11, 27), end_date=datetime(2026, 11, 27),
        failed_out=failed,
    )
    assert written == 1
    assert failed == ["000002.SZ"]
    parts = (tmp_path / "kline_daily" / f"date={DAY.isoformat()}").glob("*.parquet")
    stored = pl.concat([pl.read_parquet(p) for p in parts])
    assert set(stored["symbol"]) == {"000001.SZ"}


# ----------------------------------------------------------------------
# 5) seal_after_close: 幂等 + 只删价格不一致的分区
# ----------------------------------------------------------------------

def test_seal_after_close_prunes_mismatched_partition_and_recomputes_regime(
    monkeypatch, tmp_path
):
    from app.jobs import daily_pipeline
    from app.indicators import pipeline as pipeline_mod

    _write_day(tmp_path, enriched_close=9.0, daily_close=10.0)
    regime_builder.upsert_regime_history(tmp_path, _regime_row())
    # 伪造一份「盘中值」regime, 让重算前的 mtime 比 enriched 新
    monkeypatch.setattr(
        "app.config.settings.data_dir", tmp_path, raising=False
    )
    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path, raising=False)
    calls: list[dict] = []

    def fake_run_pipeline(**kwargs):
        calls.append(kwargs)
        # 模拟重算: 把 enriched 修正成官方收盘价
        # 注意 rmtree 已把分区目录删掉, 必须重新建目录再写
        ed = tmp_path / "kline_daily_enriched" / f"date={DAY.isoformat()}"
        ed.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": ["600519.SH", "000001.SZ"],
            "raw_close": [10.0, 10.0],
            "quote_ts": [0, 0],
        }).write_parquet(ed / "part.parquet")
        return 1

    monkeypatch.setattr(daily_pipeline, "run_pipeline", fake_run_pipeline)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *a, **k: None)
    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda *a, **k: None)
    monkeypatch.setattr(daily_pipeline, "warn_if_enriched_too_thin", lambda *a, **k: 0)

    out = daily_pipeline.seal_after_close(reason="test", data_dir=tmp_path)

    assert out["pruned"] == [DAY.isoformat()], out
    assert calls == [{"data_dir": tmp_path, "new_dates_only": True}], out
    assert out["written"] == 1, out["errors"] or out


def test_seal_after_close_is_noop_when_prices_already_match(monkeypatch, tmp_path):
    from app.jobs import daily_pipeline

    _write_day(tmp_path, enriched_close=10.0, daily_close=10.0)
    regime_builder.upsert_regime_history(tmp_path, _regime_row())
    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path, raising=False)

    called: list[dict] = []
    monkeypatch.setattr(
        daily_pipeline, "run_pipeline", lambda **kw: called.append(kw) or 0
    )
    out = daily_pipeline.seal_after_close(reason="test", data_dir=tmp_path)
    assert out["pruned"] == []
    assert out["partial"] == []
    assert called == []          # 没有异常分区就不重算
    assert out["errors"] == []


def test_seal_after_close_never_raises_on_missing_dirs(monkeypatch, tmp_path):
    from app.jobs import daily_pipeline

    out = daily_pipeline.seal_after_close(reason="test", data_dir=tmp_path / "nope")
    assert out["errors"]
    assert out["written"] == 0


def test_seal_job_time_is_pipeline_plus_an_hour():
    """定版守护必须排在盘后管道之后, 且不跨到第二天。"""
    from app.jobs.daily_pipeline import _seal_job_time

    assert _seal_job_time({"hour": 15, "minute": 35}).strftime("%H:%M") == "16:35"
    assert _seal_job_time({"hour": 16, "minute": 45}).strftime("%H:%M") == "17:45"
    # 深夜排程夹到 23:30, 不会滚成次日 00:xx
    assert _seal_job_time({"hour": 23, "minute": 15}).strftime("%H:%M") == "23:30"
    # 配置缺键/脏值退回默认 15:35 → 16:35
    assert _seal_job_time({}).strftime("%H:%M") == "16:35"
    assert _seal_job_time({"hour": "x", "minute": None}).strftime("%H:%M") == "16:35"


def test_seal_after_close_recomputes_regime_when_history_exists(monkeypatch, tmp_path):
    """有 regime 历史时必须无条件增量补算 —— 不受 pipeline_regime_enabled 限制。

    这是「情绪周期显示盘中值、必须手动去市场环境点重算」的直接回归。
    """
    from app.jobs import daily_pipeline
    from app.services import preferences

    _write_day(tmp_path, enriched_close=10.0, daily_close=10.0)
    regime_builder.upsert_regime_history(tmp_path, _regime_row())
    monkeypatch.setattr(preferences, "get_pipeline_regime_enabled", lambda: False)
    called: list[str] = []
    monkeypatch.setattr(
        regime_builder, "compute_regime_incremental",
        lambda repo, root, **_k: called.append(str(root)) or pl.DataFrame(),
    )
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **kw: 0)

    out = daily_pipeline.seal_after_close(reason="t", data_dir=tmp_path)

    assert called, "有历史时应当增量补算情绪周期"
    assert out["regime_skipped"] == ""


def test_seal_after_close_skips_full_backfill_when_no_history_and_disabled(
    monkeypatch, tmp_path
):
    """无历史 + 开关关闭时不做首次全量回填(避免盘后卡死)。"""
    from app.jobs import daily_pipeline
    from app.services import preferences

    _write_day(tmp_path, enriched_close=10.0, daily_close=10.0)
    monkeypatch.setattr(preferences, "get_pipeline_regime_enabled", lambda: False)
    called: list[str] = []
    monkeypatch.setattr(
        regime_builder, "compute_regime_incremental",
        lambda repo, root, **_k: called.append(str(root)) or pl.DataFrame(),
    )
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **kw: 0)

    out = daily_pipeline.seal_after_close(reason="t", data_dir=tmp_path)

    assert called == []
    assert "pipeline_regime_enabled=False" in out["regime_skipped"]


def test_run_tracked_calls_seal_after_close_on_failure(monkeypatch):
    """盘后管道失败路径必须触发兜底定版, 而不是静默结束。"""
    from app.jobs import daily_pipeline
    from app.services import pipeline_jobs

    sealed: list[dict] = []
    monkeypatch.setattr(
        daily_pipeline, "seal_after_close",
        lambda **kw: sealed.append(kw) or {"written": 0},
    )
    monkeypatch.setattr(pipeline_jobs.job_store, "create", lambda **_k: ("job-x", True))
    monkeypatch.setattr(pipeline_jobs, "try_acquire_run_slot", lambda _id: True)
    monkeypatch.setattr(pipeline_jobs, "release_run_slot", lambda _id: None)
    monkeypatch.setattr(pipeline_jobs.job_store, "fail", lambda *_a, **_k: None)
    monkeypatch.setattr(pipeline_jobs.job_store, "succeed", lambda *_a, **_k: None)
    monkeypatch.setattr(
        pipeline_jobs, "run_with_capacity",
        lambda _id, fn: (_ for _ in ()).throw(RuntimeError("FuyaoError: HTTP 429")),
    )

    ok = daily_pipeline._run_tracked(lambda on_progress=None: {}, "daily_pipeline")

    assert ok is False
    assert sealed and sealed[0]["reason"].startswith("daily_pipeline")


def test_seal_after_close_settles_paper_accounts(monkeypatch, tmp_path):
    """定版必须顺带补跑模拟盘结算 (v0.3.85, 用户 m48936/m48941)。

    为什么单独钉一条: `JobCancelledError` 继承 **BaseException**, 所以
    `_pipeline_then_refresh` 里 `except Exception` 的结算兜底在「排队超时被取消」
    这条路径上根本不会执行 —— 923 实测 2026-11-27 就是 26 个账户的 nav 全部停在
    11-26, 11-30 的「今日盈亏」跨了 11-27 + 11-30 两个交易日。
    """
    from app.jobs import daily_pipeline

    _write_day(tmp_path, enriched_close=10.0, daily_close=10.0)
    seen: list[object] = []

    def _fake_settle(repo, today, **_kw):
        seen.append(today)
        return {"days": ["2026-11-27", "2026-11-30"], "filled": 3, "expired": 1,
                "errors": []}

    monkeypatch.setattr(daily_pipeline, "settle_paper", _fake_settle)
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **kw: 0)

    out = daily_pipeline.seal_after_close(reason="t", data_dir=tmp_path)

    assert seen, "定版路径必须补跑模拟盘结算"
    assert out["settle_days"] == ["2026-11-27", "2026-11-30"]
    assert out["settle_filled"] == 3
    assert out["settle_expired"] == 1
    assert out["errors"] == []


def test_seal_after_close_survives_settle_failure(monkeypatch, tmp_path):
    """结算异常不得让定版整体失败(否则 enriched/regime 也白算)。"""
    from app.jobs import daily_pipeline

    _write_day(tmp_path, enriched_close=10.0, daily_close=10.0)

    def _boom(*_a, **_k):
        raise RuntimeError("paper lock timeout")

    monkeypatch.setattr(daily_pipeline, "settle_paper", _boom)
    monkeypatch.setattr(daily_pipeline, "run_pipeline", lambda **kw: 0)

    out = daily_pipeline.seal_after_close(reason="t", data_dir=tmp_path)

    assert out["settle_days"] == []
    assert any("paper_settle" in e for e in out["errors"]), out["errors"]


def _no_signal_frame() -> pl.DataFrame:
    """模拟「内存 enriched 缓存缺涨跌停信号列」的帧(本机 21 天事故形态)。"""
    return pl.DataFrame({
        "symbol": ["600519.SH", "000001.SZ"],
        "date": [DAY, DAY],
        "change_pct": [0.01, -0.02],
        "amount": [1.0, 2.0],
        "close": [10.0, 20.0],
        "ma20": [9.0, 21.0],
    })


def test_run_regime_batch_falls_back_to_scan_when_signals_missing(monkeypatch):
    """快路径缓存缺 signal_limit_up 时必须改走慢路径, 否则 limit_up 会静默记 0。"""
    from app.tickflow.repository import DataStore, KlineRepository

    called: list[tuple] = []

    class _Repo:
        store = type("S", (), {"data_dir": "."})()

        def get_enriched_range(self, start, end, **_kw):
            return _no_signal_frame()

    def _fake_scan(repo, start, end, **_kw):
        called.append((start, end))
        return pl.DataFrame({"date": [DAY], "limit_up": [428]})

    monkeypatch.setattr(regime_builder, "_scan_enriched_fallback", _fake_scan)
    monkeypatch.setattr(regime_builder, "_load_index_pct", lambda *_a, **_k: {})
    monkeypatch.setattr(
        "app.services.preferences.get_sentiment_exclude_st", lambda: False
    )

    out = regime_builder.run_regime_batch(_Repo(), DAY, DAY)

    assert called, "缺信号列时应当降级到 scan 慢路径"
    assert out["limit_up"].to_list() == [428]


def test_run_regime_batch_uses_fast_path_when_signals_present(monkeypatch):
    """信号列齐全时不应降级(避免每次都跑几百天全量 scan)。"""
    called: list[tuple] = []

    class _Repo:
        store = type("S", (), {"data_dir": "."})()

        def get_enriched_range(self, start, end, **_kw):
            return pl.DataFrame({
                "symbol": ["600519.SH", "000001.SZ"],
                "date": [DAY, DAY],
                "change_pct": [0.01, -0.02],
                "amount": [1.0, 2.0],
                "close": [10.0, 20.0],
                "ma20": [9.0, 21.0],
                "signal_limit_up": [True, False],
                "signal_limit_down": [False, False],
                "signal_broken_limit_up": [False, False],
                "consecutive_limit_ups": [1, 0],
            })

    def _fake_scan(*_a, **_k):  # pragma: no cover — 不应被调用
        called.append((1, 2))
        return pl.DataFrame()

    monkeypatch.setattr(regime_builder, "_scan_enriched_fallback", _fake_scan)
    monkeypatch.setattr(regime_builder, "_load_index_pct", lambda *_a, **_k: {})
    monkeypatch.setattr(
        "app.services.preferences.get_sentiment_exclude_st", lambda: False
    )

    out = regime_builder.run_regime_batch(_Repo(), DAY, DAY)

    assert called == [], "信号列齐全时不该降级"
    assert out["limit_up"].to_list() == [1]


def test_aggregate_daily_warns_when_stock_frame_lacks_signals(caplog):
    """个股帧缺信号列时必须告警, 而不是静默把 limit_up 写成 0。"""
    with caplog.at_level("WARNING", logger=regime_builder.__name__):
        out = regime_builder._aggregate_daily(_no_signal_frame())

    assert out["limit_up"].to_list() == [0]
    assert any("缺涨跌停信号列" in r.getMessage() for r in caplog.records), [
        r.getMessage() for r in caplog.records
    ]


def test_aggregate_daily_does_not_warn_for_index_frame(caplog):
    """指数帧(index 分组无 symbol 列)本来就没有涨跌停, 不该刷告警。"""
    frame = pl.DataFrame({
        "date": [DAY],
        "change_pct": [0.01],
        "amount": [1.0],
        "close": [10.0],
        "ma20": [9.0],
    })
    with caplog.at_level("WARNING", logger=regime_builder.__name__):
        regime_builder._aggregate_daily(frame)

    assert not any("缺涨跌停信号列" in r.getMessage() for r in caplog.records)