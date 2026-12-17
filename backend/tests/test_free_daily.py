"""免费日K兜底 (v0.3.90, 用户 m52225)。

盘后管道曾因 ETF/指数日K没有任何可用来源而整条死掉:
自定义日K插件(fuyao)只服务 a-share, TickFlow 不可达时
`repair_known_data` 抛「数据源未返回 ... 的修补日K (510300)」。

这里锁住三件事:
1. 腾讯符号映射与裸码解析;
2. frame 的 symbol **原样**沿用调用方写法 (repair 的 required 是裸码 510300,
   取数侧擅自补后缀会让 missing 恒非空);
3. iter_daily_frames 在 TickFlow 失败后对 etf/index 走免费源, stock 仍抛原错。
"""
from __future__ import annotations

from datetime import date, datetime, time

import polars as pl
import pytest

from app.services import free_daily, kline_sync


class _NoCapCapset:
    """一个能力全无的 capset —— 模拟 TickFlow 完全不可用。"""

    def has(self, cap) -> bool:  # noqa: ARG002 — 契约要求
        return False


def _rows(*days: str) -> list[list]:
    """按腾讯 kline 的 6 列格式造行: [date, open, close, high, low, volume]。"""
    return [[d, "1.000", "1.100", "1.200", "0.900", "1000.0"] for d in days]


def test_to_tencent_symbol_handles_bare_and_suffixed():
    assert free_daily.to_tencent_symbol("510300.SH") == "sh510300"
    assert free_daily.to_tencent_symbol("159915.SZ") == "sz159915"
    # 裸码按首位猜交易所 (无索引时的兜底路径)
    assert free_daily.to_tencent_symbol("510300") == "sh510300"
    assert free_daily.to_tencent_symbol("000300") == "sz000300"
    assert free_daily.to_tencent_symbol("600000") == "sh600000"
    assert free_daily.to_tencent_symbol("301316") == "sz301316"
    # 已带交易所前缀的原样返回
    assert free_daily.to_tencent_symbol("sh000300") == "sh000300"


def test_resolve_symbol_uses_instrument_index():
    index = {"510300": "510300.SH", "000300": "000300.SH"}
    assert free_daily.resolve_symbol("510300", index) == "510300.SH"
    assert free_daily.resolve_symbol("000300", index) == "000300.SH"
    # 索引里没有 → 原样返回, 交给 to_tencent_symbol 猜
    assert free_daily.resolve_symbol("159915", index) == "159915"


def test_iter_free_daily_frames_keeps_caller_symbol_spelling(monkeypatch):
    """裸码进 → 裸码出; 带后缀进 → 带后缀出。

    这是修复「required(裸码) - frame(带后缀) 恒非空」的关键契约。
    """
    monkeypatch.setattr(free_daily, "fetch_symbol_daily", lambda ts, bars: _rows("2026-12-01", "2026-12-02"))

    bare = list(free_daily.iter_free_daily_frames(["510300"], data_dir=None))
    assert len(bare) == 1
    assert bare[0]["symbol"].unique().to_list() == ["510300"]
    assert bare[0]["date"].to_list() == [date(2026, 12, 1), date(2026, 12, 2)]

    suffixed = list(free_daily.iter_free_daily_frames(["510300.SH"], data_dir=None))
    assert suffixed[0]["symbol"].unique().to_list() == ["510300.SH"]


def test_iter_free_daily_frames_filters_by_window(monkeypatch):
    monkeypatch.setattr(
        free_daily, "fetch_symbol_daily",
        lambda ts, bars: _rows("2026-11-28", "2026-11-30", "2026-12-01"),
    )
    frames = list(free_daily.iter_free_daily_frames(
        ["510300"], start_time=datetime(2026, 11, 30, 0, 0), end_time=datetime(2026, 12, 1, 23, 59),
        data_dir=None,
    ))
    assert frames[0]["date"].to_list() == [date(2026, 11, 30), date(2026, 12, 1)]


def test_iter_free_daily_frames_skips_failing_symbol(monkeypatch):
    """单只失败只告警, 不影响其它标的 —— 管道不能因为一只票取不到就整条死。"""
    calls: list[str] = []

    def _fetch(ts_symbol, bars):
        calls.append(ts_symbol)
        if ts_symbol == "sh510300":
            raise RuntimeError("network down")
        return _rows("2026-12-01")

    monkeypatch.setattr(free_daily, "fetch_symbol_daily", _fetch)
    frames = list(free_daily.iter_free_daily_frames(["510300", "159915"], data_dir=None))
    assert calls == ["sh510300", "sz159915"]
    assert len(frames) == 1
    assert frames[0]["symbol"].unique().to_list() == ["159915"]


def test_iter_daily_frames_falls_back_for_etf_and_index(monkeypatch):
    """TickFlow 不可用时, etf/index 由免费源兜底。"""
    monkeypatch.setattr(free_daily, "fetch_symbol_daily", lambda ts, bars: _rows("2026-12-01"))

    for asset, symbol in (("etf", "510300"), ("index", "000300.SH")):
        frames = list(kline_sync.iter_daily_frames(
            [symbol], _NoCapCapset(),
            start_time=datetime.combine(date(2026, 12, 1), time.min),
            end_time=datetime.combine(date(2026, 12, 1), time.max),
            asset_type=asset,
        ))
        assert frames, f"{asset} 应由免费源兜底"
        assert pl.concat(frames).height == 1


def test_iter_daily_frames_falls_back_when_tickflow_returns_empty(monkeypatch):
    """v0.3.91: TickFlow **不报错但一行没给** 时也要走免费源。

    这是 NAS 上的真实现场: TickFlow 对裸码 510300(ETF) 返回 200 + 0 行,
    不抛异常, 于是旧实现静默 yield 0 帧 → repair_daily 拿到空 frames 直接抛
    「数据源未返回 2026-12-03 的修补日K (510300)」打死整条盘后管道。
    """
    monkeypatch.setattr(free_daily, "fetch_symbol_daily", lambda ts, bars: _rows("2026-12-01"))

    empty_called = []

    def _empty_frames(*args, **kwargs):  # noqa: ARG001
        empty_called.append(1)
        return iter(())

    monkeypatch.setattr(kline_sync, "_iter_tickflow_daily_frames", _empty_frames)

    for asset, symbol in (("etf", "510300"), ("index", "000300.SH")):
        frames = list(kline_sync.iter_daily_frames(
            [symbol], _NoCapCapset(),
            start_time=datetime.combine(date(2026, 12, 1), time.min),
            end_time=datetime.combine(date(2026, 12, 1), time.max),
            asset_type=asset,
        ))
        assert frames, f"{asset}: TickFlow 空帧时也应由免费源兜底"
        assert pl.concat(frames, how="diagonal_relaxed").height == 1
    assert len(empty_called) == 2, "每个资产类型都应先真去问过 TickFlow"


def test_iter_daily_frames_stock_empty_still_silent(monkeypatch):
    """个股保持原语义: TickFlow 空帧就静默返回空, 不转免费源、也不报错。"""
    monkeypatch.setattr(free_daily, "fetch_symbol_daily", lambda ts, bars: _rows("2026-12-01"))
    monkeypatch.setattr(kline_sync, "_iter_tickflow_daily_frames", lambda *a, **k: iter(()))

    frames = list(kline_sync.iter_daily_frames(
        ["600000.SH"], _NoCapCapset(),
        start_time=datetime.combine(date(2026, 12, 1), time.min),
        end_time=datetime.combine(date(2026, 12, 1), time.max),
        asset_type="stock",
    ))
    assert frames == []


def test_iter_daily_frames_stock_still_raises(monkeypatch):
    """个股不走免费源: 免费源只覆盖 ETF/指数, 个股仍由自定义源负责。"""
    monkeypatch.setattr(free_daily, "fetch_symbol_daily", lambda ts, bars: _rows("2026-12-01"))
    with pytest.raises(kline_sync.DailySourceUnavailableError):
        list(kline_sync.iter_daily_frames(
            ["600000.SH"], _NoCapCapset(),
            start_time=datetime.combine(date(2026, 12, 1), time.min),
            end_time=datetime.combine(date(2026, 12, 1), time.max),
            asset_type="stock",
        ))


def test_free_frame_schema_matches_internal_contract(monkeypatch):
    """免费帧必须带上内部契约列, 尤其 quote_ts。

    `quote_ts` 是「这一行是不是盘中快照」的唯一判据 (data_integrity 用它与
    15:30 比), 丢了它 ETF 日K会被判成未定型, 管道又会被挡住。
    """
    monkeypatch.setattr(free_daily, "fetch_symbol_daily", lambda ts, bars: _rows("2026-12-01", "2026-12-02"))
    frames = list(free_daily.iter_free_daily_frames(["510300"], data_dir=None))
    raw = pl.concat(frames, how="diagonal_relaxed")
    assert set(raw.columns) >= {"symbol", "date", "open", "high", "low", "close", "volume", "amount", "quote_ts"}
    assert raw.height == 2
    # 历史日必须落在收盘定型线之后, 否则会被 data_integrity 判成盘中快照
    from app.services.index_daily_free import _post_close_ms

    assert raw["quote_ts"].to_list() == [_post_close_ms(date(2026, 12, 1)), _post_close_ms(date(2026, 12, 2))]


def test_iter_free_daily_frames_is_concurrent(monkeypatch):
    """并发取数: 串行版把 1722 只 ETF 拖成 25 分钟+, 卡死盘后管道 (v0.3.91)。

    用「每只 sleep 0.3s」的假取数器: 串行 10 只要 3s, 8 路并发应显著更快。
    """
    import time as _time

    def _slow(ts_symbol, bars):
        _time.sleep(0.3)
        return _rows("2026-12-01")

    monkeypatch.setattr(free_daily, "fetch_symbol_daily", _slow)
    symbols = [f"{510000 + i}" for i in range(10)]

    t0 = _time.monotonic()
    frames = list(free_daily.iter_free_daily_frames(symbols, data_dir=None, workers=8))
    elapsed = _time.monotonic() - t0

    assert len(frames) == 10
    # 串行至少 3.0s; 并发应明显低于串行下限 (留足 CI 抖动余量, 只要 < 2.0s 即证明并发)
    assert elapsed < 2.0, f"取数没有并发 (耗时 {elapsed:.2f}s, 串行下限 3.0s)"


def test_iter_free_daily_frames_preserves_order_under_concurrency(monkeypatch):
    """并发后输出顺序必须与传入顺序一致 —— 管道按顺序分批 flush。"""
    import time as _time

    def _varying(ts_symbol, bars):
        # 故意让前几只更慢, 制造乱序完成
        delay = {"sh510300": 0.30, "sz159915": 0.20}.get(ts_symbol, 0.05)
        _time.sleep(delay)
        return _rows("2026-12-01")

    monkeypatch.setattr(free_daily, "fetch_symbol_daily", _varying)
    symbols = ["510300", "159915", "512880", "518880"]
    frames = list(free_daily.iter_free_daily_frames(symbols, data_dir=None, workers=4))
    got = [f["symbol"][0] for f in frames]
    assert got == symbols, f"顺序被打乱: {got}"

