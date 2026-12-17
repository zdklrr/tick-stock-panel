"""日K分区写入时, 同目录残留分片必须并入 part.parquet 并删除。

背景 (用户 m02874): 2026-12-04 的 `kline_daily` 分区里有 111 个
`part-stream-*.parquet` (流式直提在分区不存在时直接落盘) 加一个
`part.parquet` (收盘定版)。`_optimistic_upsert_partition` 只读 `part.parquet`,
两套文件长期并存, 同一 (symbol, date) 出现两行, 下游
`MarketDataMatrix` 抛 `requires unique date/symbol rows`。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.tickflow.repository import DataStore, KlineRepository

DAY = date(2026, 12, 4)


def _rows(symbols: list[str], close: float, *, day: date = DAY) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": symbols,
        "date": [day] * len(symbols),
        "open": [close] * len(symbols),
        "high": [close + 0.1] * len(symbols),
        "low": [close - 0.1] * len(symbols),
        "close": [close] * len(symbols),
        "volume": [1000.0] * len(symbols),
        "amount": [close * 1000.0] * len(symbols),
    })


@pytest.fixture()
def repo(tmp_path):
    return KlineRepository(DataStore(tmp_path / "data"))


def _day_dir(repo: KlineRepository) -> Path:
    return repo.store.data_dir / "kline_daily" / f"date={DAY.isoformat()}"


def test_stale_stream_shards_are_merged_and_removed(repo):
    day_dir = _day_dir(repo)
    day_dir.mkdir(parents=True)
    # 盘中流式残留: 只有 8 列, 且有 part.parquet 里不存在的标的
    _rows(["600001.SH"], 9.0).write_parquet(day_dir / "part-stream-0.parquet")
    _rows(["600002.SH"], 9.5).write_parquet(day_dir / "part-stream-1.parquet")
    _rows(["600001.SH", "600003.SH"], 10.0).write_parquet(day_dir / "part.parquet")

    repo.append_daily(_rows(["600004.SH"], 11.0))

    files = sorted(p.name for p in day_dir.glob("*.parquet"))
    assert files == ["part.parquet"]
    stored = pl.read_parquet(day_dir / "part.parquet")
    assert stored.unique(subset=["symbol", "date"]).height == stored.height
    assert sorted(stored["symbol"].to_list()) == ["600001.SH", "600002.SH", "600003.SH", "600004.SH"]


def test_settled_part_wins_over_stale_shard(repo):
    day_dir = _day_dir(repo)
    day_dir.mkdir(parents=True)
    _rows(["600001.SH"], 9.0).write_parquet(day_dir / "part-stream-0.parquet")  # 盘中价
    _rows(["600001.SH"], 10.0).write_parquet(day_dir / "part.parquet")  # 收盘定版

    repo.append_daily(_rows(["600002.SH"], 12.0))

    stored = pl.read_parquet(day_dir / "part.parquet")
    row = stored.filter(pl.col("symbol") == "600001.SH")
    assert row.height == 1
    assert row["close"].to_list() == [10.0]


def test_new_incoming_value_wins_over_both(repo):
    day_dir = _day_dir(repo)
    day_dir.mkdir(parents=True)
    _rows(["600001.SH"], 9.0).write_parquet(day_dir / "part-stream-0.parquet")
    _rows(["600001.SH"], 10.0).write_parquet(day_dir / "part.parquet")

    repo.append_daily(_rows(["600001.SH"], 13.0))

    stored = pl.read_parquet(day_dir / "part.parquet")
    assert stored.height == 1
    assert stored["close"].to_list() == [13.0]


def test_other_dates_are_untouched(repo):
    today = date(2026, 12, 7)
    other = repo.store.data_dir / "kline_daily" / f"date={today.isoformat()}"
    other.mkdir(parents=True)
    _rows(["600001.SH"], 8.0, day=today).write_parquet(other / "part-stream-0.parquet")

    repo.append_daily(_rows(["600002.SH"], 11.0))

    assert (other / "part-stream-0.parquet").exists()
    assert not (other / "part.parquet").exists()


def test_append_twice_is_idempotent(repo):
    repo.append_daily(_rows(["600001.SH"], 10.0))
    repo.append_daily(_rows(["600001.SH"], 10.0))

    day_dir = _day_dir(repo)
    assert sorted(p.name for p in day_dir.glob("*.parquet")) == ["part.parquet"]
    stored = pl.read_parquet(day_dir / "part.parquet")
    assert stored.height == 1
