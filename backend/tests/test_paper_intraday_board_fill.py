"""排队中的板单在盘中被打穿 (炸板 / 撬板) 时的成交留痕 (v0.3.101, 用户 m07641)。

用户原话: 「我看 000592 这个, 盘中是炸板过的啊, 挂单涨停板没买到的话, 排队过程中不应该
也是有实时价格的吗, 应该能判断出来成交的啊。要仔细找一下原因, 然后修复, 不要敷衍了事。」

真机取证 (000592.SZ, 2026-12-09, 涨停 6.59):
  - `arena_5553191dac / order_20261209102958_eb43f2` 10:29:58 挂涨停买单,
    14:17:29 成交 **6.4832** (炸板价), 但 `board_filled` 缺失、台账不带 `queued_at`,
    `reason` 停在挂单瞬间的「当前全天封死…当日作废」;
  - 界面 `queue.label` 却写成「10:29:58 挂单排队 → 14:17:29 按涨停板 6.59 成交」——
    板价 6.59 与成交价 6.4832 自相矛盾。

根因: 炸板那一刻快照价已低于涨停价, `_fill_order` 的 `price >= up` 分支不再成立,
走的是**普通即时成交**, 于是永远拿不到 `board_filled`, 而展示层只看「有
board_queued_at 且已成交」就渲染成按板价成交。

这组用例锁定:
  1. 排队单盘中被打穿 → 订单置 `board_filled` / `board_basis="intraday"`,
     reason 写「盘中开板, 按 X 成交」, 成交价保持真实价;
  2. 台账行带 `queued_at` / `board_filled` / `board_limit`;
  3. 展示层用真实成交价, 不再冒充板价;
  4. 按板价成交的老口径文案保持不变;
  5. 跨日顺延的历史 `board_queued_at` 不会被拿来解释今天的普通成交;
  6. 盘中只读提示 (`pending_today_hint`) 用已写出的半截分钟判, 不再一律退回日线。

v0.3.103 (用户 m08613 复核): 分钟判据改成**非对称** —— 半截分区里看到「挂单后开过板」
就是证据 (直接 True), 只有在看不到开板时才因分区不完整返回 None。原先把「必须跑到
14:55」当硬门槛, 结果是 14:37 断掉的分区把 5 张真实成交单订正成了作废。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.strategy import paper
from app.tickflow.repository import DataStore, KlineRepository

SYM = "600410.SH"
PREV = date(2026, 12, 3)
DAY = date(2026, 12, 4)
# 前一日收 10.0 → 当日涨停 11.0
LIMIT = 11.0
# 炸板价: 盘中快照打穿涨停后的真实成交参考价
BREAK = 10.60


def _daily(symbol: str, rows: list[tuple[date, float, float, float, float]]) -> pl.DataFrame:
    """rows: (date, open, high, low, close)"""
    return pl.DataFrame(
        {
            "symbol": [symbol] * len(rows),
            "date": [r[0] for r in rows],
            "open": [r[1] for r in rows],
            "high": [r[2] for r in rows],
            "low": [r[3] for r in rows],
            "close": [r[4] for r in rows],
            "volume": [10000.0] * len(rows),
            "amount": [r[4] * 10000.0 for r in rows],
        }
    )


def _write_minutes(
    data_dir: Path,
    symbol: str,
    day: date,
    bars: list[tuple[str, float, float, float]],
) -> None:
    """bars: (HH:MM, high, low, close) —— 写 kline_minute/date=…/part.parquet。"""
    rows = [
        {
            "symbol": symbol,
            "datetime": datetime.combine(day, time.fromisoformat(hhmm)),
            "open": close,
            "high": high,
            "low": low,
            "close": close,
            "volume": 1000.0,
            "amount": close * 1000.0,
        }
        for hhmm, high, low, close in bars
    ]
    part = data_dir / "kline_minute" / f"date={day.isoformat()}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).with_columns(pl.col("datetime").cast(pl.Datetime("us"))).write_parquet(part)


def _sealed_minutes(end: str = "10:05") -> list[tuple[str, float, float, float]]:
    """09:31 到 end 一字封死 (high=low=close=11.0) —— 盘中分区还没写完的样子。"""
    out: list[tuple[str, float, float, float]] = []
    t = datetime.combine(DAY, time(9, 31))
    stop = time.fromisoformat(end)
    while t.time() <= stop:
        out.append((t.strftime("%H:%M"), LIMIT, LIMIT, LIMIT))
        t += timedelta(minutes=1)
    return out


def _partial_with_dip(
    start: str, end: str, dip_from: str, dip_to: str
) -> list[tuple[str, float, float, float]]:
    """盘中分区 (只写到 end), dip_from–dip_to 之间 low 探到 10.90 (开板)。"""
    out: list[tuple[str, float, float, float]] = []
    t = datetime.combine(DAY, time.fromisoformat(start))
    stop = time.fromisoformat(end)
    lo, hi = time.fromisoformat(dip_from), time.fromisoformat(dip_to)
    while t.time() <= stop:
        if lo <= t.time() <= hi:
            out.append((t.strftime("%H:%M"), LIMIT, 10.90, 10.95))
        else:
            out.append((t.strftime("%H:%M"), LIMIT, LIMIT, LIMIT))
        t += timedelta(minutes=1)
    return out


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_daily(_daily(SYM, [(PREV, 10.0, 10.0, 10.0, 10.0)]))
    return tmp_path


def _queue_buy_at(data_dir: Path, monkeypatch, hhmm: time) -> dict:
    """在 hhmm 挂一张涨停买单 (触及 11.0 → 挂起排队), 返回订单。"""
    monkeypatch.setattr(paper, "cn_now", lambda: datetime.combine(DAY, hhmm, tzinfo=CN_TZ))
    monkeypatch.setattr(paper, "cn_today", lambda: DAY)
    if paper.get_account(data_dir) is None:
        paper.create_account(data_dir, 1_000_000, queue_limit_orders=True)
    order, err = paper.create_order(data_dir, SYM, "buy", qty=100, ref_price=10.5)
    assert err is None
    assert paper.evaluate_intraday(data_dir, {SYM: LIMIT}) == [], "涨停 → 应当挂起"
    got = paper.get_order(data_dir, order["id"])
    assert got["status"] == "pending"
    assert got.get("board_queued_at")
    return order


# ── ① 盘中炸板成交必须留痕 ─────────────────────────────
def test_intraday_break_marks_order_as_board_filled(data_dir, monkeypatch):
    """排队单被炸板打穿 → board_filled=True / board_basis="intraday" / reason 更新。"""
    order = _queue_buy_at(data_dir, monkeypatch, time(10, 30))

    # 14:17 快照打到 10.60 (低于涨停 11.0) —— 这一刻真的排到队了
    monkeypatch.setattr(paper, "cn_now", lambda: datetime.combine(DAY, time(14, 17), tzinfo=CN_TZ))
    fills = paper.evaluate_intraday(data_dir, {SYM: BREAK})
    assert len(fills) == 1

    got = paper.get_order(data_dir, order["id"])
    assert got["status"] == "filled"
    assert got["fill_price"] == pytest.approx(paper.apply_slippage(BREAK, "buy", 5.0))
    assert got["fill_price"] != pytest.approx(LIMIT), "炸板成交不能记成板价"
    assert got["board_filled"] is True
    assert got["board_basis"] == "intraday"
    assert got["board_limit"] == pytest.approx(LIMIT)
    assert "盘中开板" in got["reason"]
    assert f"{got['fill_price']:.2f}" in got["reason"]
    assert "当日作废" not in got["reason"], "已经成交了, 不能再留作废文案"


def test_intraday_break_ledger_row_carries_queue_clock(data_dir, monkeypatch):
    """台账行必须带 queued_at / board_filled / board_limit, 否则持仓无法回溯排队时刻。"""
    order = _queue_buy_at(data_dir, monkeypatch, time(10, 30))
    monkeypatch.setattr(paper, "cn_now", lambda: datetime.combine(DAY, time(14, 17), tzinfo=CN_TZ))
    paper.evaluate_intraday(data_dir, {SYM: BREAK})

    fills = [f for f in paper.load_fills(data_dir) if f.get("order_id") == order["id"]]
    assert len(fills) == 1
    fill = fills[0]
    assert fill["queued_at"] == "2026-12-04T10:30:00+08:00"
    assert fill["board_filled"] is True
    assert fill["board_limit"] == pytest.approx(LIMIT)
    assert fill["price"] == pytest.approx(BREAK * 1.0005, rel=1e-6)

    view = paper.fill_queue_view(fill)
    assert view is not None
    assert view["queued_time"] == "10:30:00"
    assert view["fill_price"] == pytest.approx(BREAK * 1.0005, rel=1e-6)
    assert view["off_board"] is True
    assert "按 10.61 成交" in view["label"], view["label"]
    assert "板价" not in view["label"]


def test_intraday_break_label_does_not_claim_board_price(data_dir, monkeypatch):
    """用户看到的界面文案: 必须写真实成交价, 不能写「按涨停板 11.00 成交」。"""
    order = _queue_buy_at(data_dir, monkeypatch, time(10, 30))
    monkeypatch.setattr(paper, "cn_now", lambda: datetime.combine(DAY, time(14, 17), tzinfo=CN_TZ))
    paper.evaluate_intraday(data_dir, {SYM: BREAK})

    view = paper.queue_view(paper.get_order(data_dir, order["id"]))
    assert view is not None
    assert view["state"] == "filled"
    assert view["basis"] == "intraday"
    assert view["off_board"] is True, "前端靠这个字段把「开板成交」和「按板价成交」分开"
    assert "按 10.61 成交" in view["label"], view["label"]
    assert "按涨停板 11.00" not in view["label"]
    assert "开板" in view["label"]


def test_intraday_break_skips_rejected_order(data_dir, monkeypatch):
    """资金不足被拒的单不该带「排板成交」痕迹 (留痕在契约校验之后)。"""
    _queue_buy_at(data_dir, monkeypatch, time(10, 30))
    monkeypatch.setattr(paper, "cn_now", lambda: datetime.combine(DAY, time(14, 17), tzinfo=CN_TZ))
    acc = paper.get_account(data_dir)["id"]
    paper.save_account(data_dir, {**paper.get_account(data_dir), "cash": 1.0}, acc)

    assert paper.evaluate_intraday(data_dir, {SYM: BREAK}) == []
    orders = paper.load_orders(data_dir, acc)
    assert len(orders) == 1
    assert orders[0]["status"] == "expired"
    assert orders[0].get("board_filled") is not True
    assert orders[0].get("board_basis", True)
    assert "资金不足" in orders[0]["reason"]


def test_cross_day_queue_clock_is_not_used_for_today_fill(data_dir, monkeypatch):
    """隔日顺延单的旧 board_queued_at 不能解释今天的普通成交。"""
    monkeypatch.setattr(paper, "cn_now", lambda: datetime.combine(DAY, time(9, 31), tzinfo=CN_TZ))
    monkeypatch.setattr(paper, "cn_today", lambda: DAY)
    paper.create_account(data_dir, 1_000_000, queue_limit_orders=True)
    order, err = paper.create_order(data_dir, SYM, "buy", qty=100, ref_price=10.5)
    assert err is None
    # 手工造一个昨日排队的痕迹 (历史遗留: v0.3.66 之前允许隔日顺延)
    stale = paper.get_order(data_dir, order["id"])
    stale["board_queued_at"] = "2026-12-03T13:42:00+08:00"
    stale["board_limit"] = 9.9
    paper.save_order(data_dir, stale)

    monkeypatch.setattr(paper, "cn_now", lambda: datetime.combine(DAY, time(10, 0), tzinfo=CN_TZ))
    fills = paper.evaluate_intraday(data_dir, {SYM: BREAK})
    assert len(fills) == 1
    assert "board_filled" not in fills[0], "跨日旧排队痕迹不能进台账"

    got = paper.get_order(data_dir, order["id"])
    assert got.get("board_filled") is not True
    assert got.get("board_basis") is None


# ── ② 老口径 (真按板价成交) 文案不变 ───────────────────
def test_queue_view_keeps_board_price_label_when_filled_at_board():
    view = paper.queue_view({
        "status": "filled",
        "side": "buy",
        "board_queued_at": "2026-12-08T09:34:13+08:00",
        "filled_at": "2026-12-08T15:52:42+08:00",
        "board_limit": 6.07,
        "fill_price": 6.07,
        "board_basis": "minute",
    })
    assert view["label"] == "09:34:13 挂单排队 → 15:52:42 按涨停板 6.07 成交"
    assert view["fill_price"] == pytest.approx(6.07)


def test_queue_view_without_fill_price_keeps_old_label():
    """缺 fill_price 的老订单: 行为与 v0.3.98 完全一致。"""
    view = paper.queue_view({
        "status": "filled",
        "side": "buy",
        "board_queued_at": "2026-12-03T11:04:36+08:00",
        "filled_at": "2026-12-04T02:47:59+08:00",
        "board_limit": 30.64,
    })
    assert view["label"] == "11:04:36 挂单排队 → 收盘按涨停板 30.64 成交"
    assert view["fill_price"] is None


# ── ③ 盘中只读提示可以用半截分钟 ───────────────────────
def test_partial_minutes_seen_dip_counts_as_evidence(data_dir):
    """v0.3.103: 判据非对称 —— 半截分区里看到的开板就是证据, 严格口径也返 True。

    v0.3.102 曾要求「分区必须跑到 14:55」才认, 于是 14:37 就断掉的分区把 5 张
    真实成交的单订正成了作废 (用户 m08613 复核发现)。
    """
    _write_minutes(data_dir, SYM, DAY, _partial_with_dip("09:31", "10:05", "09:50", "09:55"))
    strict = paper._minute_board_opened(
        data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT, "2026-12-04T09:35:00+08:00"
    )
    assert strict is True, "09:50 那一根 low 跌到 10.90, 就是排到队的直接证据"
    loose = paper._minute_board_opened(
        data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT, "2026-12-04T09:35:00+08:00",
        allow_partial=True,
    )
    assert loose is True


def test_partial_minutes_without_dip_stays_undecided(data_dir):
    """半截分区且挂单后一路封死 → None (证明不了「一直封死」, 交给调用方按无法确认处理)。"""
    _write_minutes(data_dir, SYM, DAY, _sealed_minutes("10:05"))
    got = paper._minute_board_opened(
        data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT, "2026-12-04T09:35:00+08:00"
    )
    assert got is None
    loose = paper._minute_board_opened(
        data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT, "2026-12-04T09:35:00+08:00",
        allow_partial=True,
    )
    assert loose is False, "只读提示可以按已写出的分钟说「截至现在没开板」"


def test_minute_board_opened_partial_still_respects_since(data_dir):
    """半截分区也要守住「挂单之后」: 开板发生在挂单之前 → 不算。"""
    _write_minutes(data_dir, SYM, DAY, _partial_with_dip("09:31", "10:05", "09:50", "09:55"))
    assert paper._minute_board_opened(
        data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT, "2026-12-04T09:47:00+08:00"
    ) is True, "09:47 挂单, 09:50 还有开板 → 排到队了"
    assert paper._minute_board_opened(
        data_dir, SYM, "stock", DAY.isoformat(), "buy", LIMIT, "2026-12-04T10:00:00+08:00",
        allow_partial=True,
    ) is False, "10:00 才挂单, 开板都在 09:50-09:55 → 不算"


def test_settle_fills_when_partial_minutes_show_post_queue_dip(data_dir, monkeypatch):
    """结算路径同样认「半截分区里挂单后的开板」—— 否则真实成交会被误作废。"""
    repo = KlineRepository(DataStore(data_dir))
    repo.append_daily(_daily(SYM, [(DAY, LIMIT, LIMIT, LIMIT, LIMIT)]))
    _write_minutes(data_dir, SYM, DAY, _partial_with_dip("09:31", "10:05", "09:50", "09:55"))
    order = _queue_buy_at(data_dir, monkeypatch, time(9, 35))

    summary = paper.settle_day(data_dir, DAY.isoformat())
    assert summary["filled"] == 1, "09:50 的开板发生在 09:35 挂单之后, 应当成交"
    assert summary["expired"] == 0
    got = paper.get_order(data_dir, order["id"])
    assert got["status"] == "filled"
    assert got["fill_price"] == pytest.approx(LIMIT)
    assert got["board_filled"] is True
    assert got["board_basis"] == "minute"
    assert "挂单后开过板" in got["reason"], got["reason"]


def test_settle_expires_when_partial_minutes_show_no_post_queue_dip(data_dir, monkeypatch):
    """半截分区 + 挂单后一路封死 + 日线一字 → 无法确认, 当日作废 (不给假收益)。"""
    repo = KlineRepository(DataStore(data_dir))
    repo.append_daily(_daily(SYM, [(DAY, LIMIT, LIMIT, LIMIT, LIMIT)]))
    _write_minutes(data_dir, SYM, DAY, _sealed_minutes("10:05"))
    order = _queue_buy_at(data_dir, monkeypatch, time(9, 35))

    summary = paper.settle_day(data_dir, DAY.isoformat())
    assert summary["filled"] == 0
    assert summary["expired"] == 1
    got = paper.get_order(data_dir, order["id"])
    assert got["status"] == "expired"
    assert "当日作废" in got["reason"]


def test_pending_hint_reports_intraday_open_with_partial_minutes(data_dir, monkeypatch):
    """盘中排队提示: 用已写出的分钟说「挂单后开过板」, 不再一律退日线说「作废」。

    未成交的挂起单即便分钟线记下开板, 盘中快照也可能没轮询到那一刻 (否则早已由
    `evaluate_intraday` 按实时价成交), 所以提示仍写明「盘后按涨停价成交」。
    """
    # 日线一字封死 → 日线口径看不出开板
    repo = KlineRepository(DataStore(data_dir))
    repo.append_daily(_daily(SYM, [(DAY, LIMIT, LIMIT, LIMIT, LIMIT)]))
    _write_minutes(data_dir, SYM, DAY, _partial_with_dip("09:31", "10:05", "09:50", "09:55"))
    order = _queue_buy_at(data_dir, monkeypatch, time(9, 35))

    hint = paper.pending_today_hint(data_dir, paper.get_order(data_dir, order["id"]))
    assert hint is not None
    assert hint["fillable"] is True, "盘中炸板了, 提示不该再说买不进"
    assert "挂单后开过板" in hint["note"], hint["note"]
    assert "今日全天封死" not in hint["note"], "不该退回日线口径"
    assert "作废" not in hint["note"]


def test_pending_hint_still_says_sealed_when_no_dip(data_dir, monkeypatch):
    """盘中一直封死 → 提示仍是「一直封死到收盘」, 不能凭半截分区瞎判成交。"""
    repo = KlineRepository(DataStore(data_dir))
    repo.append_daily(_daily(SYM, [(DAY, LIMIT, LIMIT, LIMIT, LIMIT)]))
    _write_minutes(data_dir, SYM, DAY, _sealed_minutes("10:05"))
    order = _queue_buy_at(data_dir, monkeypatch, time(9, 35))

    hint = paper.pending_today_hint(data_dir, paper.get_order(data_dir, order["id"]))
    assert hint is not None
    assert hint["fillable"] is False
    assert "作废" in hint["note"]
