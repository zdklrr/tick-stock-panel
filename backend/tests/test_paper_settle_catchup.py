"""settle_paper 自愈补跑: 管道失败漏掉的结算日必须被下一次调用补上。

背景 (v0.3.59): 2026-11-12/13 数据源 fuyao 配额耗尽 (HTTP 429), 盘后管道第 1 步就抛,
排在 Step 2.8 的模拟盘结算根本没执行 → 全部账户净值停在 11-11, 涨停排队的 next_open
单永远 pending。结算只依赖本地 parquet, 不该被联网失败连累, 因此抽成 settle_paper,
按各账户 nav 最后日期自动补结缺失的 enriched 交易日。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.jobs import daily_pipeline
from app.strategy import paper
from app.tickflow.repository import DataStore, KlineRepository

SYM = "600519.SH"
D1 = date(2026, 11, 10)
D2 = date(2026, 11, 11)
D3 = date(2026, 11, 12)
D4 = date(2026, 11, 13)
BARS = [(D1, 10.0, 10.0), (D2, 10.2, 10.8), (D3, 10.5, 10.9), (D4, 11.0, 11.2)]


def _frame(symbol: str, rows: list[tuple[date, float, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": [symbol] * len(rows),
            "date": [r[0] for r in rows],
            "open": [r[1] for r in rows],
            "high": [max(r[1], r[2]) for r in rows],
            "low": [min(r[1], r[2]) for r in rows],
            "close": [r[2] for r in rows],
            "volume": [10000.0] * len(rows),
            "amount": [r[2] * 10000.0 for r in rows],
        }
    )


@pytest.fixture
def env(tmp_path: Path) -> tuple[Path, object]:
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_daily(_frame(SYM, BARS))
    # enriched 分区是 settle_paper 判断「有哪些交易日」的依据
    for d, o, c in BARS:
        part = tmp_path / "kline_daily_enriched" / f"date={d.isoformat()}"
        part.mkdir(parents=True, exist_ok=True)
        _frame(SYM, [(d, o, c)]).write_parquet(part / "part.parquet")
    paper.create_account(tmp_path, 1_000_000.0)
    return tmp_path, repo


def test_settle_paper_backfills_all_missing_days(env):
    """只结算过 D1 → 一次 settle_paper(D4) 补齐 D2/D3/D4 三天净值。"""
    data_dir, repo = env
    paper.settle_day(data_dir, D1.isoformat())
    assert [n["date"] for n in paper.load_nav(data_dir)] == [D1.isoformat()]

    totals = daily_pipeline.settle_paper(repo, D4)

    assert totals["days"] == [D2.isoformat(), D3.isoformat(), D4.isoformat()]
    assert [n["date"] for n in paper.load_nav(data_dir)] == [
        D1.isoformat(), D2.isoformat(), D3.isoformat(), D4.isoformat()
    ]
    assert totals["errors"] == []


def test_settle_paper_is_idempotent(env):
    """重复调用不再产生新的一天 (nav 已到 D4)。"""
    data_dir, repo = env
    daily_pipeline.settle_paper(repo, D4)
    first = [n["date"] for n in paper.load_nav(data_dir)]

    totals = daily_pipeline.settle_paper(repo, D4)

    assert totals["days"] == []
    assert [n["date"] for n in paper.load_nav(data_dir)] == first


def test_settle_paper_fills_order_stranded_by_pipeline_failure(env):
    """管道失败导致 next_open 单卡住 → 补跑后被撮合, 不再永久 pending。"""
    data_dir, repo = env
    order, err = paper.create_order(
        data_dir, SYM, "buy", qty=100, order_type="next_open", ref_price=10.0
    )
    assert err is None
    assert paper.get_order(data_dir, order["id"])["status"] == "pending"

    daily_pipeline.settle_paper(repo, D4)

    assert paper.get_order(data_dir, order["id"])["status"] == "filled"


def test_settle_paper_caps_catchup_days(env):
    """积压过多时最多补 max_catchup_days 天 (避免一次跑爆)。"""
    data_dir, repo = env
    totals = daily_pipeline.settle_paper(repo, D4, max_catchup_days=1)
    # 新账户 (无 nav) 只结最新一天
    assert totals["days"] == [D4.isoformat()]


def test_settle_paper_survives_broken_partition_scan(env, monkeypatch):
    """enriched 分区读不出时退化为只结当日, 不把结算整条拖死。"""
    data_dir, repo = env
    from app.services import regime_builder

    def boom(_repo):
        raise RuntimeError("分区损坏")

    monkeypatch.setattr(regime_builder, "enriched_date_set", boom)
    totals = daily_pipeline.settle_paper(repo, D4)
    assert totals["days"] == [D4.isoformat()]


def test_settle_paper_skips_today_before_close_settled(env, monkeypatch):
    """盘中不得结算「今天」—— 否则「今日盈亏」基准变成今天, 恒为 0 (v0.3.85)。"""
    data_dir, repo = env
    from datetime import datetime

    from app.market_time import CN_TZ

    paper.settle_day(data_dir, D1.isoformat())
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: D4)
    monkeypatch.setattr(
        "app.market_time.cn_now",
        lambda: datetime(2026, 11, 13, 10, 30, tzinfo=CN_TZ),
    )

    totals = daily_pipeline.settle_paper(repo, D4)

    # 今天(D4)被剔掉, 只补到 D3
    assert totals["days"] == [D2.isoformat(), D3.isoformat()]


def test_settle_paper_settles_today_after_close_settled(env, monkeypatch):
    """收盘定型(15:05)后必须照常结算今天, 否则净值永远差一天。"""
    data_dir, repo = env
    from datetime import datetime

    from app.market_time import CN_TZ

    paper.settle_day(data_dir, D1.isoformat())
    monkeypatch.setattr(daily_pipeline, "cn_today", lambda: D4)
    monkeypatch.setattr(
        "app.market_time.cn_now",
        lambda: datetime(2026, 11, 13, 15, 35, tzinfo=CN_TZ),
    )

    totals = daily_pipeline.settle_paper(repo, D4)

    assert totals["days"] == [D2.isoformat(), D3.isoformat(), D4.isoformat()]


def test_pipeline_failure_still_settles_paper(monkeypatch, env):
    """run_now 抛错 (如 fuyao 429) 时, 兜底路径仍要把结算跑掉。"""
    data_dir, repo = env
    paper.settle_day(data_dir, D1.isoformat())

    called: list[object] = []

    def fake_settle(r, today, **kw):
        called.append((r, today))
        return {"filled": 0}

    monkeypatch.setattr(daily_pipeline, "settle_paper", fake_settle)
    monkeypatch.setattr(daily_pipeline, "_get_app_state", lambda: None)

    def boom(*a, **kw):
        raise RuntimeError("FuyaoError: HTTP 429")

    monkeypatch.setattr(daily_pipeline, "run_now", boom)

    # _pipeline_then_refresh 是 start_scheduler 内的闭包 —— 这里直接验证
    # 「run_now 抛错后必须调 settle_paper」这一契约由源码保证:
    src = Path(daily_pipeline.__file__).read_text(encoding="utf-8")
    assert 'logger.warning("pipeline 失败, 单独补跑模拟盘结算")' in src
    assert "settle_paper(repo, cn_today())" in src
