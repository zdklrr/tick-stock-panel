"""ETF 日K修补回归 (v0.3.90, 用户 m52225)。

修复前的真实事故链:
1. ETF 分区里 symbol 是**裸码** `510300` (index_daily_free 写的), 而
   `_normalize_bare_symbols` 只查个股维表 → 裸码被 skip → 请求列表里没有它;
2. fuyao 只服务 a-share, ETF 取不到; TickFlow 不可达 → 回退链全程无解;
3. `repair_integrity_issues` 抛「数据源未返回 … 的修补日K (510300)」;
4. `repair_known_data` 在管道 Step 1 **之前**执行 → 整条盘后管道死掉
   (ETF 全量 / enriched 定版 / 情绪周期 / 模拟盘结算一次都不跑)。

这里锁住「裸码 required 能被免费源补齐」这一条, 防止再次回归。
"""
from __future__ import annotations

from datetime import date, datetime

import polars as pl

from app.services import kline_sync, repair_daily


class _NoCapCapset:
    def has(self, cap) -> bool:  # noqa: ARG002
        return False


def _bar(symbol: str, day: date, close: float = 4.1) -> pl.DataFrame:
    from app.market_time import CN_TZ
    from app.services.index_daily_free import _post_close_ms

    return pl.DataFrame(
        {
            "symbol": [symbol],
            "date": [day],
            "open": [close],
            "high": [close + 0.01],
            "low": [close - 0.01],
            "close": [close],
            "volume": [1_000_000.0],
            "amount": [4_100_000.0],
            "quote_ts": [_post_close_ms(day)],
        }
    )


def test_bare_etf_symbol_is_not_skipped(monkeypatch, tmp_path):
    """裸码 `510300` 必须能补成带后缀去发请求 (修复前整条被 skip)。"""
    (tmp_path / "instruments_etf").mkdir()
    pl.DataFrame({"symbol": ["510300.SH", "159915.SZ"], "name": ["沪深300ETF", "创业板ETF"]}).write_parquet(
        tmp_path / "instruments_etf" / "instruments_etf.parquet"
    )
    index = kline_sync._instruments_symbol_index(tmp_path)
    assert index is not None
    assert index["510300"] == ["510300.SH"]

    resolved, mapping, skipped = kline_sync._normalize_bare_symbols(["510300"], tmp_path)
    assert resolved == ["510300.SH"], f"裸码没被补全: resolved={resolved} skipped={skipped}"
    assert mapping == {"510300": "510300.SH"}
    assert skipped == []


def test_repair_etf_uses_free_source_and_normalizes_to_suffixed_symbol(monkeypatch, tmp_path):
    """修补 ETF 时: 取数由免费源兜底, 裸码与带后缀并存时统一写成维表写法 (v0.3.93)。"""
    from app.services import data_integrity, free_daily

    day = date(2026, 12, 1)

    # 维表: 裸码 510300 的唯一带后缀写法是 510300.SH (归一的依据)
    (tmp_path / "instruments_etf").mkdir()
    pl.DataFrame({"symbol": ["510300.SH"], "name": ["沪深300ETF"]}).write_parquet(
        tmp_path / "instruments_etf" / "instruments_etf.parquet"
    )

    # 当日分区: 一条 14:58 的盘中快照 (quote_ts 早于 15:30) → 会被判 snapshot
    from app.market_time import CN_TZ

    intraday_ms = int(datetime(2026, 12, 1, 14, 58, tzinfo=CN_TZ).timestamp() * 1000)
    part_dir = tmp_path / "kline_etf_daily" / f"date={day.isoformat()}"
    part_dir.mkdir(parents=True)
    pl.DataFrame(
        {
            "symbol": ["510300"],
            "date": [day],
            "open": [4.157],
            "high": [4.16],
            "low": [4.15],
            "close": [4.157],
            "volume": [1_000_000.0],
            "amount": [4_157_000.0],
            "quote_ts": [intraday_ms],
        }
    ).write_parquet(part_dir / "part.parquet")

    issue = data_integrity.inspect_daily_partition(tmp_path, "kline_etf_daily", day, deep=True)
    assert issue is not None and issue.kind == "snapshot", f"预期判 snapshot, 实得 {issue}"

    # 免费源返回当日正确收盘 (4.159) 且 quote_ts 落在收盘定型线之后
    monkeypatch.setattr(
        free_daily, "fetch_symbol_daily",
        lambda ts_symbol, bars: [["2026-12-01", "4.140", "4.159", "4.170", "4.130", "5000000.0"]],
    )
    # 让 iter_daily_frames 走免费源: capset 无 KLINE_DAILY_BATCH
    monkeypatch.setattr(kline_sync, "_data_dir_for_free", lambda: tmp_path)

    result = repair_daily.repair_integrity_issues(
        _repo(tmp_path), _NoCapCapset(), [issue], backup_dir=tmp_path / "backup",
    )
    assert result["repaired_partitions"] == 1, f"修补没成功: {result}"

    fixed = pl.read_parquet(part_dir / "part.parquet")
    assert fixed["symbol"].to_list() == ["510300.SH"], f"裸码没归一: {fixed['symbol'].to_list()}"
    assert fixed["close"].to_list() == [4.159]
    # quote_ts 必须更新到收盘定型线之后, 否则下次扫描仍判 snapshot
    assert data_integrity.inspect_daily_partition(tmp_path, "kline_etf_daily", day, deep=True) is None


def test_repair_without_instrument_table_keeps_bare_symbol(monkeypatch, tmp_path):
    """维表缺失时无从归一, 裸码必须原样写回, 不能把已有行清空。"""
    from app.services import data_integrity, free_daily

    day = date(2026, 12, 2)
    from app.market_time import CN_TZ

    intraday_ms = int(datetime(2026, 12, 2, 14, 58, tzinfo=CN_TZ).timestamp() * 1000)
    part_dir = tmp_path / "kline_etf_daily" / f"date={day.isoformat()}"
    part_dir.mkdir(parents=True)
    pl.DataFrame(
        {
            "symbol": ["510300"],
            "date": [day],
            "open": [4.157], "high": [4.16], "low": [4.15], "close": [4.157],
            "volume": [1_000_000.0], "amount": [4_157_000.0], "quote_ts": [intraday_ms],
        }
    ).write_parquet(part_dir / "part.parquet")

    issue = data_integrity.inspect_daily_partition(tmp_path, "kline_etf_daily", day, deep=True)
    assert issue is not None and issue.kind == "snapshot"
    monkeypatch.setattr(
        free_daily, "fetch_symbol_daily",
        lambda ts_symbol, bars: [["2026-12-02", "4.140", "4.159", "4.170", "4.130", "5000000.0"]],
    )
    monkeypatch.setattr(kline_sync, "_data_dir_for_free", lambda: tmp_path)

    result = repair_daily.repair_integrity_issues(
        _repo(tmp_path), _NoCapCapset(), [issue], backup_dir=tmp_path / "backup",
    )
    assert result["repaired_partitions"] == 1, f"修补没成功: {result}"
    fixed = pl.read_parquet(part_dir / "part.parquet")
    assert fixed["symbol"].to_list() == ["510300"], "没有维表时不该改写符号"
    assert fixed["close"].to_list() == [4.159]


def _repo(root):
    """用真实 KlineRepository —— repair 依赖它的 universe / replace / refresh 三个语义,
    自己造 stub 会把「裸码 required」这条正是要锁的行为造丢。"""
    from app.tickflow.repository import DataStore, KlineRepository

    return KlineRepository(DataStore(root))


class _MinimalRepo:
    """只提供 repair_integrity_issues 真正用到的那几个方法。"""

    def __init__(self, root):
        self.store = type("S", (), {"data_dir": root})()

    def validate_daily_repair_target(self, asset_type, day):  # noqa: ARG002
        return None

    def daily_repair_universe(self, asset_type, day):  # noqa: ARG002
        # required 是裸码 —— 这正是修复前与 frame(带后缀) 口径打架的地方
        return ["510300"], {"510300"}

    def daily_repair_nontrading_symbols(self, asset_type, day, symbols):  # noqa: ARG002
        return set()

    def replace_daily_rows(self, asset_type, day, frame, *, symbols, backup_dir, remove_symbols=None, symbol_codes=None):  # noqa: ARG002
        from app.tickflow.repository import daily_dirname

        out = self.store.data_dir / daily_dirname(asset_type) / f"date={day.isoformat()}" / "part.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        frame.write_parquet(out)

    def refresh_view(self, table):  # noqa: ARG002
        return None

    def daily_repair_files(self, asset_type):  # noqa: ARG002
        return []

    def remember_prepared_daily(self, asset_type, frame):  # noqa: ARG002
        return None
