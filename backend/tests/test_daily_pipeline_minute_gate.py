"""盘后管道分钟K阶段门控: 自定义 minute 源无需 TickFlow KLINE_MINUTE_BATCH 能力。

门控口径与 api/kline._minute_allowed 一致 — minute_data_provider 解析为自定义源
(声明 minute 数据集) 即放行, TickFlow 档位无能力时才跳过。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.jobs import daily_pipeline
from app.services import data_integrity, preferences
from app.tickflow.capabilities import CapabilitySet


def _run_pipeline(tmp_path: Path, monkeypatch, minute_provider: str) -> tuple[dict, list[dict]]:
    """跑 run_now 到分钟阶段, 返回 (result, sync_and_persist_minute 调用记录)。"""
    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path)
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False, "pipeline_pull_etf": False,
        "pipeline_regime_enabled": False, "minute_sync_enabled": True,
        "minute_sync_days": 5, "minute_data_provider": minute_provider,
        "adj_factor_provider": "tickflow",
    })
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_: [])
    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_: None)
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_, **__: [])
    if minute_provider == "tickflow":
        monkeypatch.setattr(
            daily_pipeline.kline_sync, "_resolve_minute_provider",
            lambda name: (None, True, None),
        )
    else:
        # 真 resolver + monkeypatch 自定义源注册表: 该源声明 minute 数据集
        from app.data_providers import custom as custom_sources

        # 绕开 provider 白名单过滤, 让门控拿到的就是被测的源名
        monkeypatch.setattr(
            preferences, "get_minute_data_provider", lambda: minute_provider,
        )

        monkeypatch.setattr(
            custom_sources, "provider_has_dataset",
            lambda name, ds: name == minute_provider and ds == "minute",
        )
        monkeypatch.setattr(custom_sources, "get_provider", lambda name: object())

    calls: list[dict] = []

    def fake_sync_minute(symbols, *args, **kwargs):
        calls.append({"symbols": symbols, **kwargs})
        return 1

    monkeypatch.setattr(
        daily_pipeline.kline_sync, "sync_and_persist_minute", fake_sync_minute,
    )
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: date(2026, 9, 28),
    )
    return daily_pipeline.run_now(repo, CapabilitySet(set())), calls


@pytest.mark.parametrize("provider,expect_called", [
    ("customsrc", True),  # 自定义源声明 minute 数据集 → 放行 (本次修复的行为)
    ("tickflow", False),  # TickFlow 无 KLINE_MINUTE_BATCH → 跳过
])
def test_minute_stage_gate_routes_by_provider(tmp_path, monkeypatch, provider, expect_called):
    result, calls = _run_pipeline(tmp_path, monkeypatch, provider)
    assert bool(calls) is expect_called
    if expect_called:
        assert calls[0]["days"] == 5
        assert "sync_minute" not in result["skipped_stages"]
    else:
        assert "sync_minute" in result["skipped_stages"]


def _run_with_gap_targets(tmp_path: Path, monkeypatch, targets: dict[str, list[str]]):
    """跑 run_now, 让体检返回指定缺口 → 观察补拉调用。"""
    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path)
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False, "pipeline_pull_etf": False,
        "pipeline_regime_enabled": False, "minute_sync_enabled": True,
        "minute_sync_days": 5, "minute_data_provider": "sina",
        "adj_factor_provider": "tickflow",
    })
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_: ["600519.SH"])
    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_: None)
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_, **__: [])
    monkeypatch.setattr(daily_pipeline.kline_sync, "_resolve_minute_provider",
                        lambda name: (object(), False, None))
    monkeypatch.setattr(daily_pipeline.minute_gaps, "recent_gap_targets",
                        lambda *a, **kw: targets)

    calls: list[dict] = []

    def fake_sync_minute(symbols, *args, **kwargs):
        calls.append({"symbols": list(symbols), **kwargs})
        return 1

    monkeypatch.setattr(daily_pipeline.kline_sync, "sync_and_persist_minute", fake_sync_minute)
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: date(2026, 9, 28),
    )
    return daily_pipeline.run_now(repo, CapabilitySet(set())), calls


def test_gap_targets_drive_dated_repair(tmp_path, monkeypatch):
    """体检给出缺口 → 逐日 repair_date 定向补拉, 而不是只跑一次追尾增量。"""
    targets = {"2026-12-08": ["600519.SH"], "2026-12-09": ["600519.SH", "000001.SZ"]}

    _, calls = _run_with_gap_targets(tmp_path, monkeypatch, targets)

    repair_days = [c["repair_date"] for c in calls if c.get("repair_date") is not None]
    assert [d.isoformat() for d in repair_days] == ["2026-12-08", "2026-12-09"]
    assert calls[0]["asset_type"] == "stock"
    assert calls[0]["symbols"] == ["600519.SH"]
    assert calls[1]["symbols"] == ["600519.SH", "000001.SZ"]


def test_consecutive_days_with_same_symbols_merge_into_one_window(tmp_path, monkeypatch):
    """连续几天缺同一批标的时合并成一次区间补拉 (每个标的只发一次请求)。"""
    targets = {
        "2026-12-04": ["600519.SH"],
        "2026-12-07": ["600519.SH"],
    }

    _, calls = _run_with_gap_targets(tmp_path, monkeypatch, targets)

    assert len(calls) == 1
    assert calls[0]["repair_date"].isoformat() == "2026-12-04"
    assert calls[0]["repair_end"].isoformat() == "2026-12-07"


def test_different_symbol_sets_are_not_merged(tmp_path, monkeypatch):
    """标的不同就不能合并 —— 否则会把没缺的标的也重拉一遍。"""
    targets = {
        "2026-12-04": ["600519.SH"],
        "2026-12-07": ["000001.SZ"],
    }

    _, calls = _run_with_gap_targets(tmp_path, monkeypatch, targets)

    assert len(calls) == 2
    assert [c["repair_date"].isoformat() for c in calls] == ["2026-12-04", "2026-12-07"]


def test_merge_does_not_span_more_than_three_days(tmp_path, monkeypatch):
    """跨度超 3 自然日就断开 —— sina 单次 datalen 有限, 拉太宽首日会被截断。"""
    targets = {
        "2026-11-27": ["600519.SH"],
        "2026-12-04": ["600519.SH"],
    }

    _, calls = _run_with_gap_targets(tmp_path, monkeypatch, targets)

    assert len(calls) == 2


def test_no_gap_falls_back_to_tail_sync(tmp_path, monkeypatch):
    """体检说没有缺口 → 仍走一次追尾增量 (新增标的/本地落后时的兜底)。"""
    _, calls = _run_with_gap_targets(tmp_path, monkeypatch, {})

    assert calls and calls[0].get("repair_date") is None
    assert calls[0]["days"] == 5


def test_gap_scan_failure_falls_back_to_tail_sync(tmp_path, monkeypatch):
    """体检自身异常时不能让分钟阶段整体崩掉, 退回追尾增量。"""
    def _boom(*a, **kw):
        raise RuntimeError("scan exploded")

    monkeypatch.setattr(daily_pipeline.settings, "data_dir", tmp_path)
    monkeypatch.setattr(preferences, "load", lambda: {
        "pipeline_pull_a_share": False, "pipeline_pull_etf": False,
        "pipeline_regime_enabled": False, "minute_sync_enabled": True,
        "minute_sync_days": 5, "minute_data_provider": "sina",
        "adj_factor_provider": "tickflow",
    })
    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", lambda *_: 0)
    monkeypatch.setattr(daily_pipeline, "_resolve_universe", lambda *_: ["600519.SH"])
    monkeypatch.setattr(daily_pipeline, "_invalidate", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_views", lambda *_: None)
    monkeypatch.setattr(daily_pipeline, "_refresh_single_view", lambda *_: None)
    monkeypatch.setattr(data_integrity, "scan_recent_integrity", lambda *_, **__: [])
    monkeypatch.setattr(daily_pipeline.kline_sync, "_resolve_minute_provider",
                        lambda name: (object(), False, None))
    monkeypatch.setattr(daily_pipeline.minute_gaps, "recent_gap_targets", _boom)

    calls: list[dict] = []

    def fake_sync_minute(symbols, *args, **kwargs):
        calls.append({"symbols": list(symbols), **kwargs})
        return 1

    monkeypatch.setattr(daily_pipeline.kline_sync, "sync_and_persist_minute", fake_sync_minute)
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_daily_date=lambda: date(2026, 9, 28),
    )

    result = daily_pipeline.run_now(repo, CapabilitySet(set()))

    assert "sync_minute" not in result["skipped_stages"]
    assert calls and calls[0].get("repair_date") is None
