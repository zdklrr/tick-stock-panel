"""模拟盘成交时间精确到时分秒 (v0.3.97, 用户 m03448)。

需求原话: 「我看模拟盘的持仓里面, 下面的明细啊各种, 只有到日期, 这样我不知道
是什么时间点买的, 最好时间能精确到几时几分秒。帮我把持仓明细里的买入时间和
卖出时间改成精确到时分秒, 顺便看看这些时间字段在数据库里存的是不是完整时间戳,
还是只存了日期」。

结论与口径:
  - 台账 `fills.jsonl` 一直写入精确到微秒的 `ts`(带 +08:00), 从来没丢;
  - 丢的是读取侧: `replay_positions` 只把 `date` 放进 lots, 于是持仓明细
    只能显示到日;
  - 本版把 `ts` 一并保留进 lots, 并在 overview/round_trips/closed_today 三处
    输出 `*_ts`(完整时间戳) 与 `*_time`(HH:MM:SS), 老台账无 ts 时为空串,
    前端据此退回只显示日期 —— 绝不编造时间。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from app.strategy import paper

SYM = "600410.SH"
BUY_TS = "2026-12-04T10:02:11.123456+08:00"
BUY2_TS = "2026-12-07T13:31:05.555000+08:00"
SELL_TS = "2026-12-08T09:41:38.999999+08:00"


def _fill(seq: int, ts: str, day: str, side: str, qty: int, price: float,
          fee: float = 5.0, detail: dict | None = None) -> dict:
    return {
        "seq": seq, "ts": ts, "date": day, "order_id": f"o{seq}",
        "symbol": SYM, "name": "国电南瑞", "asset_type": "stock",
        "side": side, "qty": qty, "price": price, "fee": fee, "kind": "fill",
        "detail": detail,
    }


@pytest.fixture()
def env(tmp_path: Path) -> str:
    acc = paper.create_account(tmp_path, name="测试账户", initial_cash=1_000_000)
    return acc["id"]


# ── ① 存储层: 台账本来就存了完整时间戳 ─────────────────
def test_fill_ledger_keeps_microsecond_timestamp(env, tmp_path):
    """fills.jsonl 里 ts 是精确到微秒的完整时间戳 —— 这是本次改动的数据基础。"""
    paper._append_fill(tmp_path, _fill(1, BUY_TS, "2026-12-04", "buy", 500, 25.0), env)
    raw = (paper._root(tmp_path, env) / "fills.jsonl").read_text(encoding="utf-8")
    assert BUY_TS in raw


# ── ② 持仓批次: lots 现在带 ts ──────────────────────────
def test_materialized_lots_carry_timestamp(env, tmp_path):
    paper._append_fill(tmp_path, _fill(1, BUY_TS, "2026-12-04", "buy", 500, 25.0), env)
    paper._materialize(tmp_path, env)
    pos = paper.load_positions(tmp_path, env)[SYM]
    assert pos["lots"] == [{"date": "2026-12-04", "ts": BUY_TS, "qty": 500}]


def test_lots_keep_date_for_t_plus_one(env, tmp_path):
    """lots 的 date 必须保留 —— T+1 可卖判定全靠它, 不能只留时间戳。"""
    paper._append_fill(tmp_path, _fill(1, BUY_TS, "2026-12-04", "buy", 500, 25.0), env)
    paper._append_fill(tmp_path, _fill(2, SELL_TS, "2026-12-08", "sell", 200, 27.0), env)
    pos = paper.load_positions(tmp_path, env)[SYM]
    assert pos["lots"][0]["date"] == "2026-12-04"
    assert pos["lots"][0]["qty"] == 300
    assert pos["available_qty"] == 300  # 12-04 < 今天, 全部可卖


def test_materialize_repairs_legacy_lots_missing_ts(env, tmp_path):
    """旧物化文件（批次无 ts）在下次成交/重建时被重放补齐 —— 重放幂等。

    v0.3.97 只在 replay 时补 ts，不改 load_positions 的读取路径:
    读路径里重建会改变 overview 的历史口径（有既有测试依赖该语义），
    而每次成交都会 _materialize，所以存量账户下一次有任何买卖就会自愈。
    """
    import json

    paper._append_fill(tmp_path, _fill(1, BUY_TS, "2026-12-04", "buy", 500, 25.0), env)
    paper._materialize(tmp_path, env)
    p = paper._root(tmp_path, env) / "positions.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    for pos in data["positions"].values():
        for lot in pos.get("lots") or []:
            lot.pop("ts", None)
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    paper._materialize(tmp_path, env)
    saved = json.loads(p.read_text(encoding="utf-8"))
    assert saved["positions"][SYM]["lots"][0]["ts"] == BUY_TS
    # date 与 qty 不受影响, T+1 判定照旧
    assert saved["positions"][SYM]["lots"][0]["date"] == "2026-12-04"
    assert saved["positions"][SYM]["lots"][0]["qty"] == 500


# ── ③ lot_view: 展示口径带 HH:MM:SS ────────────────────
def test_lot_view_splits_date_and_clock():
    view = paper.lot_view([
        {"date": "2026-12-04", "ts": BUY_TS, "qty": 500},
        {"date": "2026-12-07", "qty": 100},          # 老批次, 无 ts
    ])
    # v0.3.98 (用户 m04234): 排队成交的批次多带 queued_at/queued_time, 普通批次为空串
    assert view[0] == {
        "date": "2026-12-04", "ts": BUY_TS, "time": "10:02:11", "qty": 500,
        "queued_at": "", "queued_time": "",
    }
    assert view[1] == {
        "date": "2026-12-07", "ts": "", "time": "", "qty": 100,
        "queued_at": "", "queued_time": "",
    }


def test_lot_view_carries_queue_clock_for_board_filled_lot():
    """涨停排队的批次: 成交时刻是收盘结算, queued_at 才是真正挂单的时刻。"""
    view = paper.lot_view([{
        "date": "2026-12-04", "ts": "2026-12-04T16:37:57.830287+08:00",
        "queued_at": "2026-12-04T13:42:40.622015+08:00", "qty": 17100,
    }])
    assert view[0]["time"] == "16:37:57"
    assert view[0]["queued_time"] == "13:42:40"


def test_lot_view_handles_missing_lots():
    assert paper.lot_view(None) == []
    assert paper.lot_view([]) == []


# ── ④ round_trips: 开仓/平仓两端都有精确时间 ────────────
def test_round_trip_carries_open_and_close_timestamps(env, tmp_path):
    paper._append_fill(tmp_path, _fill(1, BUY_TS, "2026-12-04", "buy", 500, 25.0), env)
    paper._append_fill(tmp_path, _fill(2, SELL_TS, "2026-12-08", "sell", 500, 27.0), env)
    r = paper.round_trips(tmp_path, env)[0]
    assert r["open_date"] == "2026-12-04" and r["open_ts"] == BUY_TS
    assert r["open_time"] == "10:02:11"
    assert r["close_date"] == "2026-12-08" and r["close_ts"] == SELL_TS
    assert r["close_time"] == "09:41:38"


def test_round_trip_fifo_matches_each_lot_timestamp(env, tmp_path):
    """两批买入分别配对: 先买的批次先平, 时间戳各自对应。"""
    paper._append_fill(tmp_path, _fill(1, BUY_TS, "2026-12-04", "buy", 100, 25.0), env)
    paper._append_fill(tmp_path, _fill(2, BUY2_TS, "2026-12-07", "buy", 200, 26.0), env)
    paper._append_fill(tmp_path, _fill(3, SELL_TS, "2026-12-08", "sell", 300, 27.0), env)
    rounds = paper.round_trips(tmp_path, env)
    assert [r["open_ts"] for r in rounds] == [BUY_TS, BUY2_TS]
    assert [r["open_time"] for r in rounds] == ["10:02:11", "13:31:05"]
    assert all(r["close_ts"] == SELL_TS for r in rounds)


def test_round_trip_legacy_fill_without_ts_gives_empty_string(env, tmp_path):
    """老台账 ts 为空 → *_ts/*_time 给空串, 前端退回只显示日期。"""
    paper._append_fill(tmp_path, _fill(1, "", "2026-12-04", "buy", 100, 25.0), env)
    paper._append_fill(tmp_path, _fill(2, "", "2026-12-08", "sell", 100, 27.0), env)
    r = paper.round_trips(tmp_path, env)[0]
    assert r["open_date"] == "2026-12-04" and r["open_ts"] == ""
    assert r["close_date"] == "2026-12-08" and r["close_time"] == ""


# ── ⑤ closed_today: 建仓那刻与卖出那刻 ──────────────────
@pytest.fixture()
def today_is(monkeypatch):
    """closed_today 内部用 cn_today() 取当天, 这里钉死成 2026-12-08。"""
    def _pin(day: str):
        monkeypatch.setattr(paper, "cn_today", lambda: date.fromisoformat(day))
    return _pin


def test_closed_today_reports_both_timestamps(env, tmp_path, today_is):
    today_is("2026-12-08")
    paper._append_fill(tmp_path, _fill(1, BUY_TS, "2026-12-04", "buy", 500, 25.0), env)
    paper._append_fill(tmp_path, _fill(2, SELL_TS, "2026-12-08", "sell", 500, 27.0), env)
    rows = paper.closed_today(tmp_path, account_id=env)
    assert len(rows) == 1
    row = rows[0]
    assert row["open_date"] == "2026-12-04" and row["open_ts"] == BUY_TS
    assert row["open_time"] == "10:02:11"
    assert row["close_date"] == "2026-12-08" and row["close_ts"] == SELL_TS
    assert row["close_time"] == "09:41:38"


def test_closed_today_uses_earliest_buy_and_latest_sell(env, tmp_path, today_is):
    """多批买 + 多笔卖: 显示最早买入时刻与最后一笔卖出时刻。"""
    today_is("2026-12-08")
    paper._append_fill(tmp_path, _fill(1, BUY_TS, "2026-12-04", "buy", 300, 25.0), env)
    paper._append_fill(tmp_path, _fill(2, BUY2_TS, "2026-12-07", "buy", 200, 26.0), env)
    paper._append_fill(tmp_path, _fill(3, "2026-12-08T09:35:00.000000+08:00", "2026-12-08", "sell", 200, 27.0), env)
    paper._append_fill(tmp_path, _fill(4, SELL_TS, "2026-12-08", "sell", 300, 27.2), env)
    row = paper.closed_today(tmp_path, account_id=env)[0]
    assert row["open_ts"] == BUY_TS          # 最早那批
    assert row["close_ts"] == SELL_TS        # 最后一笔 (09:41 > 09:35)


# ── ⑥ 时钟解析: 绝不编造时间 ───────────────────────────
@pytest.mark.parametrize("ts,expect", [
    ("2026-12-08T09:41:38.384092+08:00", "09:41:38"),
    ("2026-12-08 14:03:07", "14:03:07"),
    ("2026-12-08", ""),
    ("", ""),
    (None, ""),
    ("2026-12-08T9:41:38", ""),          # 小时没补零, 不是合法 ISO 片段
])
def test_clock_of_only_returns_real_clocks(ts, expect):
    assert paper._clock_of(ts) == expect


def test_first_ts_picks_earliest_or_latest():
    rows = [{"t": BUY_TS}, {"t": BUY2_TS}, {"t": ""}]
    assert paper._first_ts(rows, "t", earliest=True) == BUY_TS
    assert paper._first_ts(rows, "t", earliest=False) == BUY2_TS
    assert paper._first_ts([{"t": ""}], "t", earliest=True) == ""


# ── ⑦ overview.holdings 带 lots / open_date / open_ts ──
def test_overview_holding_exposes_lots_and_open_stamp(env, tmp_path):
    paper._append_fill(tmp_path, _fill(1, BUY_TS, "2026-12-04", "buy", 500, 25.0), env)
    ov = paper.overview(tmp_path, account_id=env)
    h = next(x for x in ov["holdings"] if x["symbol"] == SYM)
    assert h["open_date"] == "2026-12-04"
    assert h["open_ts"] == BUY_TS
    assert h["lots"] == [{
        "date": "2026-12-04", "ts": BUY_TS, "time": "10:02:11", "qty": 500,
        # v0.3.98 (用户 m04234): 排队成交批次才有的挂单时刻, 普通成交为空串
        "queued_at": "", "queued_time": "",
    }]
