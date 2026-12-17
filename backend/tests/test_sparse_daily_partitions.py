"""稀疏残分区 (sparse) 判据与整体回补。

背景: 免费择时源按「只写本地缺的日期」回补, 对全新交易日只写 1 只标的,
于是造出 1 行的分区。这类分区行数/字段/quote_ts 全正常, 旧判据判「完整」,
管道只从「最后分区日」起步, 永远绕开它们 (实测 343 个 ETF 日分区里 320 个只剩 1 行)。
"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import daily_health, data_integrity, integrity_check, repair_daily
from app.tickflow.repository import DataStore, KlineRepository

TODAY = date(2026, 10, 30)
HISTORY = [date(2026, 10, d) for d in (19, 20, 21, 22, 23)]
NORMAL_DAY = date(2026, 10, 27)
SPARSE_DAY = date(2026, 10, 28)
NEXT_DAY = date(2026, 10, 29)
WEEK = [*HISTORY, date(2026, 10, 26), NORMAL_DAY, SPARSE_DAY, NEXT_DAY]


def write_part(root, table, day, n, *, quote_ts=None):
    part = root / table / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [f"{600000 + i:06d}.SH" for i in range(n)],
        "date": [day] * n,
        "open": [10.0] * n, "high": [10.5] * n, "low": [9.5] * n, "close": [10.2] * n,
        "volume": [1000.0] * n, "amount": [1020000.0] * n,
        "quote_ts": pl.Series([quote_ts] * n, dtype=pl.Int64),
    }).write_parquet(part / "part.parquet")
    return part


@pytest.fixture(autouse=True)
def calendar(monkeypatch):
    monkeypatch.setattr(data_integrity, "_trading_calendar", lambda: set(WEEK))


@pytest.fixture
def etf_root(tmp_path):
    for day in [*HISTORY, date(2026, 10, 26), NORMAL_DAY, NEXT_DAY]:
        write_part(tmp_path, "kline_etf_daily", day, 120)
    write_part(tmp_path, "kline_etf_daily", SPARSE_DAY, 2)
    return tmp_path


# ── 判据 ────────────────────────────────────────────────────────────


def test_partition_with_only_a_few_symbols_is_flagged_sparse(etf_root):
    issue = data_integrity.inspect_daily_partition(etf_root, "kline_etf_daily", SPARSE_DAY)
    assert issue is not None and issue.kind == "sparse"
    assert "2 行" in issue.reason and "120" in issue.reason


def test_full_partition_is_not_flagged(etf_root):
    assert data_integrity.inspect_daily_partition(etf_root, "kline_etf_daily", NORMAL_DAY) is None


def test_sparse_is_seen_by_the_default_shallow_scan(etf_root):
    """daily_pipeline 用默认参数扫描, 判据必须对 deep=False 也生效。"""
    issues = data_integrity.scan_recent_integrity(etf_root, today=TODAY)
    assert (SPARSE_DAY, "sparse") in {(i.day, i.kind) for i in issues}


def test_sparse_day_becomes_the_pipeline_start(etf_root):
    """earliest_issue_day 是 daily_pipeline 唯一取 etf_stale_day 的来源。"""
    issues = data_integrity.scan_recent_integrity(etf_root, today=TODAY)
    assert data_integrity.earliest_issue_day(issues, ("kline_etf_daily",)) == SPARSE_DAY


def test_today_is_never_judged_sparse(etf_root, monkeypatch):
    monkeypatch.setattr(data_integrity, "cn_today", lambda: SPARSE_DAY)
    assert data_integrity.inspect_daily_partition(etf_root, "kline_etf_daily", SPARSE_DAY) is None


def test_no_baseline_means_no_judgement(tmp_path):
    """新库/分区太少时不判稀疏, 避免首日误报。"""
    write_part(tmp_path, "kline_etf_daily", SPARSE_DAY, 2)
    assert data_integrity.inspect_daily_partition(tmp_path, "kline_etf_daily", SPARSE_DAY) is None


def test_sparse_reason_is_described_in_chinese(etf_root):
    issues = data_integrity.scan_recent_integrity(etf_root, today=TODAY)
    text = data_integrity.describe_issues(issues)
    assert "标的覆盖不全" in text


# ── 状态与修补编排 ──────────────────────────────────────────────────


def test_daily_health_accepts_sparse_state(etf_root):
    """白名单缺 sparse 会让整个状态文件读不出来。"""
    issue = data_integrity.IntegrityIssue(SPARSE_DAY, "kline_etf_daily", "sparse", reason="标的覆盖不全")
    daily_health.record_issues(etf_root, [issue])
    entries = daily_health.snapshot(etf_root)["entries"]
    assert [e["kind"] for e in entries] == ["sparse"]


def test_plan_sparse_backfill_groups_by_asset_and_skips_other_kinds():
    issues = [
        data_integrity.IntegrityIssue(SPARSE_DAY, "kline_etf_daily", "sparse"),
        data_integrity.IntegrityIssue(HISTORY[0], "kline_etf_daily", "sparse"),
        data_integrity.IntegrityIssue(NORMAL_DAY, "kline_index_daily", "sparse"),
        data_integrity.IntegrityIssue(NEXT_DAY, "kline_etf_daily", "snapshot", ("600001.SH",)),
    ]
    assert repair_daily.plan_sparse_backfill(issues) == {
        "etf": {HISTORY[0], SPARSE_DAY}, "index": {NORMAL_DAY},
    }
    # sparse 不走逐日精准替换: replace_daily_rows 要求 symbols == received | removals
    assert [t.day for t in repair_daily.plan_daily_repair(issues)] == [NEXT_DAY]


def test_run_repair_backfills_the_whole_universe_from_the_earliest_sparse_day(etf_root, monkeypatch):
    from app.services import index_sync

    monkeypatch.setattr(integrity_check, "cn_today", lambda: TODAY)
    repo = KlineRepository(DataStore(etf_root))
    calls = []

    def sync(repo_, capset, *, start_date, end_date, **kwargs):
        calls.append((start_date.date(), end_date.date()))
        for day in WEEK:
            write_part(etf_root, "kline_etf_daily", day, 120)
        return 120

    monkeypatch.setattr(index_sync, "sync_and_persist_etf_daily", sync)
    report = integrity_check.run_check(etf_root, lookback_days=3, asset_types=["etf"])
    assert report["issues"][0]["kind"] == "sparse"

    repaired = integrity_check.run_repair(repo, SimpleNamespace(has=lambda _: True), report["id"])
    assert calls and calls[0][0] == SPARSE_DAY
    assert repaired["sparse_backfill"] == {"sparse_assets": 1, "sparse_days": 1}
    assert repaired["issues"] == [] and repaired["status"] == "clean"
    assert pl.read_parquet(etf_root / f"kline_etf_daily/date={SPARSE_DAY}/part.parquet").height == 120
