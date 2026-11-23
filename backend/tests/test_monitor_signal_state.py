"""v0.3.63: 排队单「今天能否成交」判读 + 监控信号状态持久化 的单元测试。"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import polars as pl
import pytest

from app.strategy import monitor_signal_state as store
from app.strategy import paper


DAY = "2026-11-18"
PREV = "2026-11-17"


def _write_daily(data_dir: Path, rows: list[tuple[str, str, float, float]]) -> None:
    """写 kline_daily 分区: rows = [(symbol, day, open, close), ...]"""
    for day in sorted({r[1] for r in rows}):
        part = data_dir / "kline_daily" / f"date={day}"
        part.mkdir(parents=True, exist_ok=True)
        df = pl.DataFrame(
            [
                {
                    "symbol": sym,
                    "date": dt.date.fromisoformat(d),
                    "open": o,
                    "close": c,
                }
                for sym, d, o, c in rows
                if d == day
            ]
        )
        df.write_parquet(part / "part.parquet")


@pytest.fixture()
def env(tmp_path: Path):
    account = paper.create_account(tmp_path, 1_000_000, name="t")
    acc_id = account["id"]
    return tmp_path, acc_id


def _pending_sell(env, symbol="603381.SH", qty=100, price=18.28):
    """直接造一张 pending 的 next_open 单 —— 判读函数只看字段, 不需要真持仓。"""
    data_dir, acc_id = env
    order = {
        "id": f"order_test_{symbol.replace('.', '_')}",
        "symbol": symbol,
        "asset_type": "stock",
        "side": "sell",
        "qty": qty,
        "ref_price": price,
        "order_type": "next_open",
        "status": "pending",
        "source": "plan:test",
        "created_at": "2026-11-17T09:33:00+08:00",
        "postponed": 1,
    }
    paper.save_order(data_dir, order, acc_id)
    return order


def test_pending_today_hint_reports_fillable_when_open_above_down(env):
    """昨天一字跌停排队, 今天开盘在跌停之上 → 提示今日可成交。"""
    data_dir, acc_id = env
    _write_daily(
        data_dir,
        [
            ("603381.SH", PREV, 16.45, 16.45),
            ("603381.SH", DAY, 15.91, 15.03),
        ],
    )
    # 持仓: 必须先有票才谈得上卖; 这里直接写 fill 建仓
    paper._append_fill(
        data_dir,
        {
            "kind": "fill",
            "date": PREV,
            "symbol": "603381.SH",
            "asset_type": "stock",
            "side": "buy",
            "qty": 100,
            "price": 16.0,
            "fee": 5.0,
        },
        acc_id,
    )
    paper.rebuild_positions(data_dir, acc_id)
    order = _pending_sell(env)
    hint = paper.pending_today_hint(data_dir, order, DAY, acc_id)
    assert hint is not None
    assert hint["day"] == DAY
    assert hint["open"] == pytest.approx(15.91)
    assert hint["down"] == pytest.approx(14.80)   # 昨收 16.45 * 0.9
    assert hint["fillable"] is True
    assert "可成交" in hint["note"]


def test_pending_today_hint_reports_blocked_on_limit_down(env):
    """今天开盘仍等于跌停 → 提示仍卖不出, 并给出今日跌停价。"""
    data_dir, acc_id = env
    _write_daily(
        data_dir,
        [
            ("600715.SH", PREV, 3.37, 3.37),
            ("600715.SH", DAY, 3.03, 3.03),
        ],
    )
    paper._append_fill(
        data_dir,
        {
            "kind": "fill",
            "date": PREV,
            "symbol": "600715.SH",
            "asset_type": "stock",
            "side": "buy",
            "qty": 100,
            "price": 3.3,
            "fee": 5.0,
        },
        acc_id,
    )
    paper.rebuild_positions(data_dir, acc_id)
    order = _pending_sell(env, symbol="600715.SH", price=3.03)
    hint = paper.pending_today_hint(data_dir, order, DAY, acc_id)
    assert hint["fillable"] is False
    assert hint["down"] == pytest.approx(3.03)
    assert "跌停" in hint["blocked"]


def test_pending_today_hint_without_bar_says_unknown(env):
    """今天没日K (未开盘/停牌) → 不判断成交与否, 给出说明而不是瞎猜。"""
    data_dir, acc_id = env
    _write_daily(data_dir, [("603381.SH", PREV, 16.45, 16.45)])
    order = _pending_sell(env)
    hint = paper.pending_today_hint(data_dir, order, DAY, acc_id)
    assert hint["fillable"] is None
    assert "暂无日K" in hint["note"]


def test_pending_today_hint_ignores_non_pending(env):
    """非 pending 单不返回判读 (已成交/已作废的没什么可判)。"""
    data_dir, acc_id = env
    order = _pending_sell(env)
    order["status"] = "filled"
    assert paper.pending_today_hint(data_dir, order, DAY, acc_id) is None


def test_pending_today_hint_marks_placed_after_open(env):
    """今天下的 next_open 单已过开盘价打印时刻 → 今日不成交, 顺延。"""
    data_dir, acc_id = env
    _write_daily(
        data_dir,
        [
            ("603381.SH", PREV, 16.45, 16.45),
            ("603381.SH", DAY, 15.91, 15.03),
        ],
    )
    paper._append_fill(
        data_dir,
        {
            "kind": "fill",
            "date": PREV,
            "symbol": "603381.SH",
            "asset_type": "stock",
            "side": "buy",
            "qty": 100,
            "price": 16.0,
            "fee": 5.0,
        },
        acc_id,
    )
    paper.rebuild_positions(data_dir, acc_id)
    order = _pending_sell(env)
    order["created_at"] = f"{DAY}T15:35:00+08:00"
    order["queued_at"] = f"{DAY}T15:35:00+08:00"
    paper.save_order(data_dir, order, acc_id)
    hint = paper.pending_today_hint(data_dir, order, DAY, acc_id)
    assert hint["fillable"] is False
    assert "顺延" in hint["note"]


# ── 监控信号状态持久化 ──────────────────────────────────
def _pool_key(rule_id="rule_a", strategy_id="zdk_x", asset_type="stock"):
    return (rule_id, strategy_id, asset_type)


def test_signal_state_roundtrip(tmp_path: Path):
    """落盘 → 读回, dict 内容完全一致 (含 set 与 tuple 键)。"""
    state = {
        ("rule_a", "zdk_x", "stock", "pool_enter"): ("2026-11-18", {"600177.SH", "002966.SZ"}),
    }
    seen = {
        ("rule_a", "zdk_x", "stock", "pool_enter", "600177.SH"): "2026-11-18",
        ("rule_a", "zdk_x", "stock", "pool_enter", "002966.SZ"): "2026-11-18",
    }
    assert store.save(tmp_path, state, seen) is True
    got_state, got_seen = store.load(tmp_path)
    assert got_state == state
    assert got_seen == seen


def test_signal_state_drops_stale_seen(tmp_path: Path):
    """日期与所属池不一致的 seen 条目读回时被丢掉 (它永远不会被命中)。"""
    state = {("rule_a", "zdk_x", "stock", "pool_enter"): ("2026-11-18", {"A.SH"})}
    seen = {
        ("rule_a", "zdk_x", "stock", "pool_enter", "A.SH"): "2026-11-18",
        ("rule_a", "zdk_x", "stock", "pool_enter", "B.SH"): "2026-11-17",  # 旧日期
    }
    store.save(tmp_path, state, seen)
    _, got_seen = store.load(tmp_path)
    assert ("rule_a", "zdk_x", "stock", "pool_enter", "A.SH") in got_seen
    assert ("rule_a", "zdk_x", "stock", "pool_enter", "B.SH") not in got_seen


def test_signal_state_missing_file_is_empty(tmp_path: Path):
    """没有状态文件 → 空 dict, 不抛 (全新安装的第一次启动)。"""
    assert store.load(tmp_path) == ({}, {})


def test_signal_state_corrupt_file_is_empty(tmp_path: Path):
    """文件损坏 → 空 dict + warning, 不影响监控启动。"""
    (tmp_path / store.STATE_FILENAME).write_text("{not json", "utf-8")
    assert store.load(tmp_path) == ({}, {})


def test_signal_state_unknown_version_is_ignored(tmp_path: Path):
    """版本号不认识 → 丢弃 (结构变了就不能按旧格式读)。"""
    (tmp_path / store.STATE_FILENAME).write_text(
        json.dumps({"version": 999, "state": {}, "seen": {}}), "utf-8"
    )
    assert store.load(tmp_path) == ({}, {})


def test_signal_state_save_is_atomic_no_tmp_left(tmp_path: Path):
    """写完后不留 .tmp 残文件。"""
    store.save(tmp_path, {}, {})
    leftovers = [p.name for p in tmp_path.glob("*.tmp")]
    assert leftovers == []


def test_signal_state_none_data_dir_is_noop():
    """data_dir 为 None (未注入) 时不写盘、不抛。"""
    assert store.save(None, {}, {}) is False
    assert store.load(None) == ({}, {})


# ── set_rules 不能清掉模拟盘合成规则的判重状态 ─────────────
def _engine(tmp_path: Path):
    from app.strategy.monitor import MonitorRuleEngine

    eng = MonitorRuleEngine()
    eng.set_data_dir(tmp_path)
    return eng


def test_set_rules_keeps_paper_watch_signal_state(tmp_path: Path):
    """set_rules 只装载落盘规则, 但合成规则的判重状态必须留着。

    2026-11-18 实测缺陷: 启动顺序是 set_data_dir(恢复状态) → set_rules(按 active_ids
    过滤), 而合成规则不在 rules 里 → 恢复出来的状态被一次性全清,
    monitor_signal_state.json 恒为空, 落盘等于没做。
    """
    from app.strategy.paper_watch import synthetic_rule_id

    rid = synthetic_rule_id("zdk_x")
    key = (rid, "zdk_x", "stock", "buy_signal")
    eng = _engine(tmp_path)
    eng._strategy_signal_state[key] = ("2026-11-18", {"600177.SH"})
    eng._strategy_signal_seen[(*key, "600177.SH")] = "2026-11-18"

    eng.set_rules([])  # 落盘规则为空 —— 合成规则本来就不在磁盘上

    assert key in eng._strategy_signal_state, "合成规则的状态被 set_rules 清掉了"
    assert (*key, "600177.SH") in eng._strategy_signal_seen


def test_set_rules_still_drops_removed_real_rules(tmp_path: Path):
    """真规则被删掉时, 它的状态仍然要清 (否则内存无限增长)。"""
    eng = _engine(tmp_path)
    key = ("rule_gone", "zdk_y", "stock", "buy_signal")
    eng._strategy_signal_state[key] = ("2026-11-18", {"A.SH"})
    eng._strategy_signal_seen[(*key, "A.SH")] = "2026-11-18"

    eng.set_rules([])

    assert key not in eng._strategy_signal_state
    assert (*key, "A.SH") not in eng._strategy_signal_seen


def test_set_rules_keeps_state_of_surviving_rule(tmp_path: Path):
    """仍是启用状态的真规则, 状态照旧保留。"""
    rule = {"id": "rule_ok", "type": "strategy", "strategy_id": "zdk_y", "enabled": True}
    eng = _engine(tmp_path)
    eng.set_rules([rule])
    key = ("rule_ok", "zdk_y", "stock", "buy_signal")
    eng._strategy_signal_state[key] = ("2026-11-18", {"A.SH"})

    eng.set_rules([rule])

    assert key in eng._strategy_signal_state
