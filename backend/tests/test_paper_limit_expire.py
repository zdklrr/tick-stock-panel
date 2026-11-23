"""限价犹豫 (涨跌停) 当日作废的冷却语义 (v0.3.66)。

用户 m39506 的诉求: 「昨天选出来的反包板昨天没买到, 就该作废, 今天重新选出来继续买;
隔天再追已经失去意义」。

`paper_auto._in_cooldown` 原本只要同标的「下过单」就算在冷却期, 于是:
  - 昨天被涨停挡掉的废单 → 今天策略又选中同一只 → 冷却 5 天挡住 → 永远追不进强势票。
本文件锁定「涨跌停当日作废的单不算下过单」这条规则, 并确保成交/撤单仍然计入冷却。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from app.market_time import CN_TZ
from app.strategy import paper, paper_auto

SYM = "600519.SH"
DAY = date(2026, 9, 24)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    paper.create_account(tmp_path, 1_000_000)
    return tmp_path


def _freeze(monkeypatch, day: date, hhmm: time = time(10, 0)) -> None:
    """钉住两个模块的北京时钟。

    注意 `paper_auto` 是 `from app.market_time import cn_now` **直接绑名**,
    只 patch `paper.cn_now` 对它无效 (冷却判断用的仍是真实当天) —— 这里一并钉住。
    """
    now = datetime.combine(day, hhmm, tzinfo=CN_TZ)
    monkeypatch.setattr(paper, "cn_now", lambda: now)
    monkeypatch.setattr(paper, "cn_today", lambda: now.date())
    monkeypatch.setattr(paper_auto, "cn_now", lambda: now)


@pytest.fixture(autouse=True)
def _session(monkeypatch):
    _freeze(monkeypatch, DAY)
    monkeypatch.setattr(
        "app.strategy.trade_plan.state_freshness",
        lambda *a, **k: {"ready": True, "date": None, "today": None, "reason": None},
    )


def _rule(**over) -> dict:
    base = {
        "name": "跟策略", "match_kind": "strategy", "match_id": "strat_1",
        "side": "buy", "size_mode": "fixed_amount", "size_value": 10000,
        "order_type": "market", "cooldown_days": 5,
    }
    base.update(over)
    return base


def _ev(symbol: str = SYM, price: float = 10.0) -> dict:
    return {"source": "strategy", "strategy_id": "strat_1", "symbol": symbol, "price": price}


def _place(data_dir: Path, rule: dict, *, reason: str | None, status: str) -> dict:
    """手搓一张属于该自动跟单规则的历史订单, 直接落盘 (不走撮合)。

    注意 `source` 必须是 `auto:{rule_id}` —— `_in_cooldown` 只认这个前缀的订单,
    默认的 `manual` 永远不会进冷却判断 (这是当初设计, 手工单不受自动跟单冷却限制)。
    """
    order, err = paper.create_order(
        data_dir, SYM, "buy", qty=100, ref_price=10.0, source=f"auto:{rule['id']}"
    )
    assert err is None and order is not None
    order["status"] = status
    order["reason"] = reason
    paper.save_order(data_dir, order)
    return order


def test_limit_expired_order_does_not_block_today(data_dir: Path):
    """涨跌停当日作废的废单 → 不算下过单, 今天重新选中还能买。"""
    rule = paper_auto.create_auto_rule(data_dir, _rule())
    _place(
        data_dir, rule,
        reason=(
            f"触及涨停 11.0 买不进 (模拟); 全天封死未开板, {paper.LIMIT_EXPIRE_NOTE} "
            "(隔日不再顺延, 由下一轮选股重新判断)"
        ),
        status="expired",
    )
    assert paper_auto._in_cooldown(data_dir, rule, SYM, 5, paper.DEFAULT_ACCOUNT_ID) is False


def test_normal_expired_order_still_cools_down(data_dir: Path):
    """普通过期 (资金不足 / 未成交等) 仍然算下过单, 冷却照旧。"""
    rule = paper_auto.create_auto_rule(data_dir, _rule())
    _place(data_dir, rule, reason="资金不足 (需 1005.00, 可用 0.00)", status="expired")
    assert paper_auto._in_cooldown(data_dir, rule, SYM, 5, paper.DEFAULT_ACCOUNT_ID) is True


def test_filled_order_still_cools_down(data_dir: Path):
    """成交过的当然算下过单 (这是冷却的本来用途: 别同一只票反复加仓)。"""
    rule = paper_auto.create_auto_rule(data_dir, _rule())
    _place(data_dir, rule, reason=None, status="filled")
    assert paper_auto._in_cooldown(data_dir, rule, SYM, 5, paper.DEFAULT_ACCOUNT_ID) is True


def test_pending_order_still_cools_down(data_dir: Path):
    """挂着的单也算, 防重复下单。"""
    rule = paper_auto.create_auto_rule(data_dir, _rule())
    _place(
        data_dir, rule,
        reason="触及涨停 11.0 买不进 (模拟); 当前全天封死, 收盘仍未开板则当日作废 (隔日不再顺延)",
        status="pending",
    )
    assert paper_auto._in_cooldown(data_dir, rule, SYM, 5, paper.DEFAULT_ACCOUNT_ID) is True


def test_zero_cooldown_never_blocks(data_dir: Path):
    rule = paper_auto.create_auto_rule(data_dir, _rule(cooldown_days=0))
    _place(data_dir, rule, reason=None, status="filled")
    assert paper_auto._in_cooldown(data_dir, rule, SYM, 0, paper.DEFAULT_ACCOUNT_ID) is False


def test_cooldown_expires_after_window(data_dir: Path, monkeypatch):
    """冷却按自然日算: 5 天前的成交单不再挡。"""
    rule = paper_auto.create_auto_rule(data_dir, _rule())
    _place(data_dir, rule, reason=None, status="filled")
    assert paper_auto._in_cooldown(data_dir, rule, SYM, 5, paper.DEFAULT_ACCOUNT_ID) is True
    _freeze(monkeypatch, DAY + timedelta(days=6))
    assert paper_auto._in_cooldown(data_dir, rule, SYM, 5, paper.DEFAULT_ACCOUNT_ID) is False
