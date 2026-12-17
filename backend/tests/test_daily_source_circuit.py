"""v0.3.91 熔断行为测试: 数据源整站不可用时不许逐块空耗。

背景 (用户 m52225): TickFlow 证书失效后每个分块要耗「30s 超时 × 3 重试」
(实测 ~126s)。指数 6 块 + ETF 18 块累计 ~3000s, 远超盘后管道 1200s 上限
→ 管道被 cancelled。而且 `sync_daily_batch` 对分块失败**不抛异常**,
只把失败标的塞进 `failed_out`, 所以上层"except 就 break"根本不会触发。

这里锁住两件事:
1. `kline_sync._abort_on_consecutive_fail` 连续失败即熔断并把剩余标的计入 failed;
2. `index_sync` 的指数/ETF 循环在连续两块全败后立刻转免费源 (不再逐块耗)。
"""
from __future__ import annotations

import polars as pl
import pytest

from app.services import index_sync, kline_sync


@pytest.fixture(autouse=True)
def _clear_tickflow_cooldown():
    """熔断会留下进程级冷却标记, 用例之间必须清掉, 否则后一个用例直接跳 TickFlow。"""
    kline_sync.reset_tickflow_daily_down()
    yield
    kline_sync.reset_tickflow_daily_down()


# ── 1. 纯函数熔断判定 ────────────────────────────────────────────────────


def test_abort_below_threshold_does_nothing():
    failed: list[str] = []
    assert kline_sync._abort_on_consecutive_fail(
        2, 1, [["a"], ["b"], ["c"]], failed, asset_type="daily",
    ) is False
    assert failed == []


def test_abort_at_threshold_marks_all_remaining():
    failed: list[str] = []
    chunks = [["a"], ["b"], ["c"], ["d"]]
    assert kline_sync._abort_on_consecutive_fail(
        3, 1, chunks, failed, asset_type="daily",
    ) is True
    # i=1 之后的分块全部计入 failed (含紧随其后的 c/d), 已处理的不重复计
    assert failed == ["c", "d"]


def test_abort_on_last_chunk_is_harmless():
    failed: list[str] = []
    assert kline_sync._abort_on_consecutive_fail(
        3, 0, [["a"]], failed, asset_type="daily",
    ) is True
    assert failed == []


# ── 2. ETF 循环: 连续两块全败 → 立刻转免费源 ─────────────────────────────


class _CapAll:
    def has(self, cap) -> bool:  # noqa: ARG002
        return True


class _Limit:
    batch = 2
    rpm = 0


class _Repo:
    """最小 repo 桩: 循环尾部会调 refresh_index_views()。"""

    def refresh_index_views(self) -> None:
        pass


def _patch_common(monkeypatch):
    monkeypatch.setattr(index_sync, "resolve_limit", lambda *a, **k: _Limit())
    monkeypatch.setattr(index_sync, "min_batch", lambda *a, **k: 2)
    monkeypatch.setattr(index_sync, "chunked", lambda seq, n: [list(seq[i:i + n]) for i in range(0, len(seq), n)])
    monkeypatch.setattr(index_sync, "sleep_between_batches", lambda *a, **k: None)
    monkeypatch.setattr(index_sync, "_sync_custom_daily", lambda *a, **k: -1)
    monkeypatch.setattr(index_sync, "_persist_etf_frame", lambda raw: raw.height, raising=False)
    monkeypatch.setattr(index_sync, "_load_etf_factors", lambda repo: pl.DataFrame())


def test_etf_loop_circuit_breaks_and_falls_back_to_free_source(monkeypatch, tmp_path):
    """两块全败即熔断, 剩余分块不再请求, 并转免费源兜底。"""
    _patch_common(monkeypatch)

    calls: list[list[str]] = []

    def _fake_batch(symbols, **kwargs):
        calls.append(list(symbols))
        failed = kwargs.get("failed_out")
        if failed is not None:
            failed.extend(symbols)  # 全部失败, 但不抛异常 (真实行为)
        return pl.DataFrame()

    monkeypatch.setattr(kline_sync, "sync_daily_batch", _fake_batch)

    free_calls: list[list[str]] = []

    def _fake_free(repo, symbols, **kwargs):
        free_calls.append(list(symbols))
        return 100

    monkeypatch.setattr(index_sync, "_sync_free_daily", _fake_free)

    symbols = [f"51{i:04d}" for i in range(10)]  # 10 只 / batch 2 → 5 块
    rows = index_sync.sync_and_persist_etf_daily(
        repo=_Repo(), capset=_CapAll(), symbols_override=symbols,
    )

    assert len(calls) == 2, f"应该在连续 2 块失败后熔断, 实际请求 {len(calls)} 块"
    assert free_calls == [symbols], "熔断后应把全部标的一次性交给免费源"
    assert rows == 100


def test_etf_loop_partial_failure_does_not_break(monkeypatch):
    """单块部分失败(不是全灭)不该熔断 —— 避免网络抖动误判成数据源失效。"""
    _patch_common(monkeypatch)

    calls: list[list[str]] = []

    def _fake_batch(symbols, **kwargs):
        calls.append(list(symbols))
        failed = kwargs.get("failed_out")
        if failed is not None and len(calls) == 1:
            failed.append(symbols[0])  # 只失败 1 只
        return pl.DataFrame({"symbol": ["x"], "date": [None]}).head(0)

    monkeypatch.setattr(kline_sync, "sync_daily_batch", _fake_batch)

    free_calls: list[list[str]] = []
    monkeypatch.setattr(index_sync, "_sync_free_daily", lambda repo, symbols, **k: free_calls.append(symbols) or 0)

    symbols = [f"51{i:04d}" for i in range(6)]  # 3 块
    index_sync.sync_and_persist_etf_daily(repo=_Repo(), capset=_CapAll(), symbols_override=symbols)

    assert len(calls) == 3, "部分失败不该熔断, 应继续处理所有分块"
    assert free_calls == [], "没有全灭就不该转免费源"


# ── 3. 冷却标记: 一个阶段探到不可用, 后续阶段不再重探 ─────────────────────


def test_marked_down_skips_tickflow_entirely(monkeypatch):
    """指数阶段熔断后, ETF 阶段必须直接走免费源 (不再白等 2 个分块)。"""
    _patch_common(monkeypatch)

    calls: list[list[str]] = []
    monkeypatch.setattr(
        kline_sync, "sync_daily_batch",
        lambda symbols, **k: calls.append(list(symbols)) or pl.DataFrame(),
    )

    free_calls: list[list[str]] = []

    def _fake_free(repo, symbols, **kwargs):
        free_calls.append(list(symbols))
        return 7

    monkeypatch.setattr(index_sync, "_sync_free_daily", _fake_free)

    kline_sync.mark_tickflow_daily_down()
    assert kline_sync.tickflow_daily_is_down() is True

    symbols = [f"51{i:04d}" for i in range(4)]
    rows = index_sync.sync_and_persist_etf_daily(
        repo=_Repo(), capset=_CapAll(), symbols_override=symbols,
    )

    assert calls == [], "冷却期内一次都不该请求 TickFlow"
    assert free_calls == [symbols]
    assert rows == 7


def test_mark_down_expires():
    """冷却到期后允许重新探测 (不能一次失败就永久禁用 TickFlow)。"""
    kline_sync.mark_tickflow_daily_down(seconds=0)
    assert kline_sync.tickflow_daily_is_down() is False

