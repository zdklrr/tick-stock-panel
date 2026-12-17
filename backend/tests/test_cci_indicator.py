"""CCI 指标 (cci_5/cci_14/cci_20) 全链路契约。

覆盖：
1. 历史 compute_indicators 与手算一致, 前 n-1 根为 null。
2. needed 子集只算请求列, 临时列 _tp 被清理。
3. 实时 compute_enriched_today (live_agg 递推) 与盘后全量逐位一致。
4. cci 字段进入 ALLOWED_FIELDS / ENRICHED_COLUMNS (前端字段下拉自动出现)。
5. 「5日CCI > -100」条件可由 MonitorRuleEngine 正确评估。
"""
from __future__ import annotations

import math
from datetime import date, timedelta

import polars as pl
import pytest

from app.indicators.pipeline import (
    ENRICHED_COLUMNS,
    INDICATOR_COLUMNS,
    compute_enriched_today,
    compute_indicators,
)
from app.strategy.custom_signals import ALLOWED_FIELDS
from app.tickflow.repository import DataStore, KlineRepository

TODAY = date(2026, 8, 3)


def _bars(n_days: int = 120) -> pl.DataFrame:
    days: list[date] = []
    d = TODAY - timedelta(days=n_days * 2)
    while d <= TODAY:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    rows = []
    for sym, base in (("600001.SH", 10.0), ("000002.SZ", 20.0)):
        for i, day in enumerate(days):
            trend = 0.03 * min(i, 60) if sym.startswith("600") else -0.02 * min(i, 60)
            close = round(base + trend + 0.5 * math.sin(i * 0.45), 2)
            rows.append((sym, day, close, close + 0.3, close - 0.3, close))
    return pl.DataFrame(
        rows, schema=["symbol", "date", "open", "high", "low", "close"], orient="row",
    ).with_columns(
        pl.lit(1000.0).alias("volume"),
        (pl.col("close") * 1000.0).alias("amount"),
    ).sort(["symbol", "date"])


def _manual_cci(tps: list[float], n: int, idx: int) -> float:
    win = tps[idx - n + 1: idx + 1]
    ma = sum(win) / n
    mad = sum(abs(x - ma) for x in win) / n
    return (tps[idx] - ma) / (0.015 * mad) if mad else 0.0


def test_hist_cci_matches_manual_and_null_head():
    bars = _bars()
    out = compute_indicators(bars, assume_sorted=True)
    sub = out.filter(pl.col("symbol") == "600001.SH")
    tps = ((sub["high"] + sub["low"] + sub["close"]) / 3.0).to_list()
    for n in (5, 14, 20):
        col = sub[f"cci_{n}"].to_list()
        assert all(v is None for v in col[: n - 1]), f"cci_{n} 前 {n-1} 根应为 null"
        assert col[n - 1] == pytest.approx(_manual_cci(tps, n, n - 1), rel=1e-9)
        assert col[-1] == pytest.approx(_manual_cci(tps, n, len(tps) - 1), rel=1e-9)


def test_needed_subset_and_temp_cleanup():
    bars = _bars()
    out = compute_indicators(bars, needed={"cci_5"}, assume_sorted=True)
    assert "cci_5" in out.columns
    assert "cci_14" not in out.columns
    assert "_tp" not in out.columns


def test_cci_fields_registered_for_rule_dropdown():
    for n in (5, 14, 20):
        key = f"cci_{n}"
        assert key in ALLOWED_FIELDS
        assert key in INDICATOR_COLUMNS
        assert key in ENRICHED_COLUMNS
        assert ENRICHED_COLUMNS[key]  # 前端下拉标签非空


@pytest.mark.parametrize("column", ["cci_5", "cci_14", "cci_20"])
def test_intraday_cci_matches_full(column):
    """实时递推与盘后全量对拍 (与 test_live_agg_ewm_warmup 同范式)。"""
    bars = _bars()
    history = bars.filter(pl.col("date") < TODAY)
    history_indicators = compute_indicators(history)
    latest = history["date"].max()

    repo = KlineRepository(DataStore(_tmpdir()))
    repo._enriched_history_cache = history_indicators
    repo._build_live_agg(latest)

    incremental = compute_enriched_today(
        repo.get_live_agg(),
        history_indicators.filter(pl.col("date") == latest),
        bars.filter(pl.col("date") == TODAY),
        None,
    ).sort("symbol")
    full = compute_indicators(bars).filter(pl.col("date") == TODAY).sort("symbol")

    assert incremental["symbol"].to_list() == full["symbol"].to_list()
    assert incremental[column].to_list() == pytest.approx(
        full[column].to_list(), rel=1e-9, abs=1e-9
    )


def _tmpdir():
    import tempfile
    return tempfile.mkdtemp(prefix="cci_test_")


def test_rule_condition_cci_5_gt_minus_100():
    """「5日CCI > -100」条件可由监控条件构造器正确评估。"""
    from app.strategy.monitor import _build_condition_mask

    df = pl.DataFrame({
        "symbol": ["A", "B", "C"],
        "date": [TODAY] * 3,
        "cci_5": [-150.0, -50.0, 200.0],
    })
    hit = _build_condition_mask(
        df, [{"field": "cci_5", "op": ">", "value": -100}], "and"
    )
    assert hit["symbol"].to_list() == ["B", "C"]


def test_index_cci_rule_with_pushplus_channel_validates():
    """「指数 + 5日CCI > -100 + 微信推送」规则可被完整校验并归一化。"""
    from app.strategy import monitor_rules

    rule = {
        "id": "r_cci_index", "name": "指数CCI超卖", "type": "signal",
        "asset_type": "index", "scope": "symbols", "symbols": ["000001.SH"],
        "logic": "and",
        "conditions": [{"field": "cci_5", "op": ">", "value": -100}],
        "cooldown_seconds": 0, "enabled": True,
        "webhook_channels": ["pushplus"],
    }
    monitor_rules.validate(rule)
    normalized = monitor_rules.normalize(dict(rule))
    assert normalized["asset_type"] == "index"
    assert normalized["conditions"][0]["field"] == "cci_5"
    assert "pushplus" in normalized["webhook_channels"]
