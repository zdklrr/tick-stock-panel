"""做T（日内回转）决策引擎 —— 纯计算 + 只调用 `paper` 的公开下单接口。

## 为什么是「正T + 短底仓 + 主动换股」三件套

实证（`_verify/做T策略实证报告.md`，263 天日线 + 9 天分钟）：

- 昨跌 ≥ 2% 的票，次日「开→最高」+5.671%，其余 +2.171%（高 3.5 个百分点），
  但「开→收」几乎无差（+0.244% vs +0.238%）→ **edge 全是波动性，不是方向性**。
  所以只能做「先卖后买」的正T，不能赌方向；反T 实测月化 −34%、胜率 34%。
- 同一批样本持 5/10/20 日分别 −1.1% / −2.2% / −3.3%（整体偏熊），
  做T 增强只有 +5.72%(20日) → **底仓不能长期躺平**，必须到期换股 + 止损。
- 20bp 单边滑点下月化 +19.5%（T 仓 30% 时账户增强 +5.8%），
  **放弃兜底回补策略就退化成减仓**，所以 14:55 强制买回是铁律。

## 隔离契约（用户 m49925 第 1 条）

本模块只读 `paper` 的公开函数（`load_positions` / `sell_capacity` /
`create_order`），只写 `config["accounts"]` 里登记的账户。不 import
`paper_plans` / `paper_auto` / `monitor`，不改任何既有策略行为。
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time
from pathlib import Path

import polars as pl

from app.market_time import cn_now, cn_today
from app.price_limits import is_risk_warning_name, price_limit_pct
from app.strategy import paper

logger = logging.getLogger(__name__)

#: 交易时段（连续竞价）。做T 只在两段里动作。
_SESSIONS = ((dt_time(9, 30), dt_time(11, 30)), (dt_time(13, 0), dt_time(15, 0)))

#: 北交所代码前缀（含 2026 年新号段 920）。
_BJ_PREFIXES = ("8", "4", "92")


# ── 纯函数：时间 ────────────────────────────────────────


def in_session(now: datetime) -> bool:
    clock = now.time()
    return any(start <= clock <= end for start, end in _SESSIONS)


def parse_hm(text: str, default: dt_time) -> dt_time:
    try:
        hh, mm = str(text).split(":")
        return dt_time(int(hh), int(mm))
    except (ValueError, AttributeError):
        return default


# ── 纯函数：选股 ────────────────────────────────────────


def is_bj_symbol(symbol: str) -> bool:
    code = (symbol or "").split(".")[0]
    return code.startswith(_BJ_PREFIXES)


def filter_candidates(
    frame: pl.DataFrame,
    params: dict,
    name_map: dict[str, str] | None = None,
    amp_map: dict[str, float] | None = None,
) -> pl.DataFrame:
    """隔夜粗筛：昨跌幅度 + 价格带 + 排除 ST / 北交所 + 振幅达标。

    `frame` 需含 `symbol / close / change_pct / amount`（前一交易日的 enriched 行）。
    `change_pct` 缺列时用 `close` 与 `prev_chg` 兜底（调用方另算）。
    `amp_map`: `symbol → 近 N 日平均振幅(%)`，来自 `service._amp_map()`。
    返回按「振幅 × 成交额」排序的候选，列固定为
    `symbol / prev_close / prev_chg / prev_amount / amp`。
    """
    if frame is None or frame.is_empty():
        return pl.DataFrame(
            schema={
                "symbol": pl.Utf8,
                "prev_close": pl.Float64,
                "prev_chg": pl.Float64,
                "prev_amount": pl.Float64,
                "amp": pl.Float64,
            }
        )
    name_map = name_map or {}
    drop_limit = float(params.get("prev_drop_pct", -2.0))
    min_price = float(params.get("min_price", 2.0))
    max_price = float(params.get("max_price", 200.0))

    work = frame.select([
        pl.col("symbol").cast(pl.Utf8),
        pl.col("close").cast(pl.Float64).alias("prev_close"),
        (
            pl.col("change_pct").cast(pl.Float64)
            if "change_pct" in frame.columns
            else pl.lit(None, dtype=pl.Float64)
        ).alias("prev_chg"),
        (
            pl.col("amount").cast(pl.Float64)
            if "amount" in frame.columns
            else pl.lit(0.0, dtype=pl.Float64)
        ).alias("prev_amount"),
    ]).drop_nulls(["prev_close"])

    work = work.filter(
        (pl.col("prev_chg").is_not_null())
        & (pl.col("prev_chg") <= drop_limit)
        & (pl.col("prev_close") >= min_price)
        & (pl.col("prev_close") <= max_price)
    )
    if params.get("exclude_bj", True):
        # 用正则而不是 `str.starts_with(tuple)` —— 后者在 polars 里会生成 List 类型
        # 表达式，collect 时报 `cannot cast List type to String`。
        work = work.filter(
            ~pl.col("symbol").str.replace(r"\..*$", "").str.contains(r"^(?:8|4|92)")
        )
    if params.get("exclude_st", True):
        st_symbols = [s for s, n in name_map.items() if is_risk_warning_name(n)]
        if st_symbols:
            work = work.filter(~pl.col("symbol").is_in(st_symbols))

    # 振幅: 做T 赚的是日内震荡, 振幅太小的票扣掉 0.53% 成本后几乎不剩。
    # v0.3.89 (用户 m51898): 振幅既是门槛也是排序主力 —— 见 _amp_map 的实证注释。
    amps = amp_map or {}
    if amps:
        work = work.with_columns(
            pl.col("symbol").replace_strict(amps, default=None, return_dtype=pl.Float64).alias("amp")
        )
    else:
        work = work.with_columns(pl.lit(None, dtype=pl.Float64).alias("amp"))
    amp_min = float(params.get("amp_min_pct", 3.0))
    if amp_min > 0:
        # 振幅缺失的票不直接丢弃（数据可能还没到），但要排在后面 —— 排序时 None 视为 0
        work = work.filter(pl.col("amp").is_null() | (pl.col("amp") >= amp_min))

    # 排序口径：**振幅 × 成交额**（秩积，避免量纲差异）。
    # 实证（19 天分钟、12006 票日、每日 top1）：振幅×额 +1.046%/日、胜率 78.9%、
    # 15/19 天为正；纯「跌幅最深」+0.716%/68.4%/13-19；纯「振幅最大」为负。
    # 注意 rank 是升序编号，跌幅用 (-prev_chg) 才是「跌得越深越靠前」。
    if work.is_empty():
        return work
    work = work.with_columns([
        pl.col("amp").fill_null(0.0).rank("ordinal").alias("_r_amp"),
        pl.col("prev_amount").fill_null(0.0).rank("ordinal").alias("_r_amt"),
    ]).with_columns(
        (pl.col("_r_amp").cast(pl.Float64) * pl.col("_r_amt").cast(pl.Float64)).alias("_score")
    ).sort("_score", descending=True)
    return work.select(["symbol", "prev_close", "prev_chg", "prev_amount", "amp"])


# ── 纯函数：盘中量价 ────────────────────────────────────


def amount_before(minute_df: pl.DataFrame, hhmm: str, day: date) -> dict[str, float]:
    """统计某时刻之前（不含）的累计成交额（元），用于「10:00 前成交额」闸门。"""
    if minute_df is None or minute_df.is_empty():
        return {}
    cutoff = datetime.combine(day, parse_hm(hhmm, dt_time(10, 0)))
    try:
        agg = (
            minute_df.filter(pl.col("datetime") < cutoff)
            .group_by("symbol")
            .agg(pl.col("amount").sum().alias("amt"))
        )
    except Exception as exc:  # noqa: BLE001 — 分钟数据缺失不阻断主流程
        logger.info("intraday_t 统计分时成交额失败: %s", exc)
        return {}
    return {str(s): float(a or 0.0) for s, a in zip(agg["symbol"], agg["amt"], strict=False)}


def vwap_from_daily(frame: pl.DataFrame) -> dict[str, float]:
    """由日线累计 `amount / volume` 得当日均价（VWAP）。

    单位契约（实测确认）：`volume` 是**手**（100 股）、`amount` 是**元**，
    故 `amount / (volume * 100)` 才是元/股。实测 2026-12-01 全市场
    `median(amount/volume/100/close) = 1.0050`，口径正确。
    """
    if frame is None or frame.is_empty():
        return {}
    if "amount" not in frame.columns or "volume" not in frame.columns:
        return {}
    out: dict[str, float] = {}
    try:
        rows = frame.select([
            pl.col("symbol").cast(pl.Utf8),
            pl.col("amount").cast(pl.Float64),
            pl.col("volume").cast(pl.Float64),
        ]).to_dicts()
    except Exception as exc:  # noqa: BLE001
        logger.info("intraday_t VWAP 计算失败: %s", exc)
        return {}
    for row in rows:
        amount, volume = row.get("amount") or 0.0, row.get("volume") or 0.0
        if amount > 0 and volume > 0:
            out[str(row["symbol"])] = float(amount) / (float(volume) * 100.0)
    return out


# ── 决策 ────────────────────────────────────────────────


@dataclass(frozen=True)
class Action:
    """一笔待提交的委托（由 service 转成 `paper.create_order`）。"""

    symbol: str
    side: str          # buy / sell
    qty: int
    reason: str        # 人能看懂的一句话（进 detail.reason）
    kind: str          # intraday_t_seed / _sell / _buyback / _rotate / _stop

    def token(self, day: str) -> str:
        raw = f"{day}|{self.symbol}|{self.side}|{self.kind}|{self.qty}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


def base_position_qty(
    equity: float, price: float, params: dict, *, slots_left: int
) -> int:
    """底仓股数：总权益 × 单票占比，且不超过剩余仓位额度。

    `slots_left` 只用于「现金/仓位还够不够开这一只」，按剩余额度均分避免
    第一只就吃掉全部额度。
    """
    if price <= 0 or equity <= 0 or slots_left <= 0:
        return 0
    single = equity * float(params.get("single_position_pct", 12.0)) / 100.0
    room = equity * float(params.get("max_total_exposure_pct", 95.0)) / 100.0
    budget = min(single, max(0.0, room / max(1, slots_left)))
    return paper.normalize_qty(int(budget / price))


def decide(
    *,
    now: datetime,
    day: date,
    params: dict,
    pool: list[str],
    prices: dict[str, float],
    vwaps: dict[str, float],
    positions: dict[str, dict],
    available: dict[str, int],
    equity: float,
    cash: float,
    state: dict,
    t_ok: set[str] | None = None,
) -> list[Action]:
    """一个账户在一个 tick 上的全部动作（纯函数，便于离线回放与测试）。

    优先级（同一 tick 内按此顺序生成，service 会先卖后买）：
      1. 止损 / 止盈 / 到期换股（清底仓）
      2. 正T 高抛（现价 ≥ VWAP×(1+sell_above)，仅 `t_ok` 里的票）
      3. 正T 低吸回补（现价 ≤ VWAP×(1-buy_below)，只看今日 joins）
      4. 14:55 强制回补（铁律：不回补就等于减仓）
      5. 建底仓（池内未持有 + 有仓位额度 + 现价低于 VWAP）

    `t_ok`: 今日**可做T**的持仓集合（底仓 + 该票昨日跌幅达阈值）。为 None 时退化为
    `pool`（兼容老调用与单测）。**底仓不因为「不在今日选股池」而被卖掉** —— 选股池
    只决定「今天可以新建哪些底仓」，不决定「必须持有哪些」。见下方 _NOTE_POOL。
    """
    if not in_session(now):
        return []
    first_action = parse_hm(params.get("first_action_hm", "10:00"), dt_time(10, 0))
    force_buyback = parse_hm(params.get("force_buyback_hm", "14:55"), dt_time(14, 55))
    clock = now.time()
    sell_above = float(params.get("sell_above_vwap_pct", 0.5)) / 100.0
    buy_below = float(params.get("buy_below_vwap_pct", 1.0)) / 100.0
    t_ratio = float(params.get("t_ratio_pct", 30.0)) / 100.0
    stop_loss = float(params.get("stop_loss_pct", -7.0)) / 100.0
    take_profit = float(params.get("take_profit_pct", 15.0)) / 100.0
    hold_max = int(params.get("hold_days_max", 5))
    min_value = float(params.get("min_order_value", 5000.0))

    joins = state.setdefault("joins", {})   # symbol -> {date, sell_px, qty}
    actions: list[Action] = []
    # _NOTE_POOL: v0.3.89 (用户 m51759) —— 原实现「底仓不在今日选股池就卖掉」是
    # 致命设计错误。实测 40 个交易日：池内票次日仍在池的比例只有 **2.4%**
    # （`_verify/diag_pool_overlap.py`），意味着 97.6% 的底仓会在次日 10:00 被
    # 换股卖掉；而 T+1 当天刚建的底仓又卖不掉（sellable=0）→ 底仓永远活不到能
    # 做T的那天 → `rounds` 恒为 0，三周零一笔回转。选股池只用于「今天可以新建
    # 哪些底仓」，退出只看止损/止盈/到期。
    t_set = set(t_ok) if t_ok is not None else set(pool)

    # ── 1. 退出（止损 / 止盈 / 到期换股）──────────────────
    for symbol, pos in positions.items():
        qty, cost = int(pos["qty"]), float(pos["avg_cost"])
        if qty <= 0:
            continue
        price = prices.get(symbol)
        if price is None or price <= 0:
            continue
        held_days = _held_days(pos, day)
        pnl = (price / cost - 1.0) if cost > 0 else 0.0
        reason = None
        kind = "intraday_t_rotate"
        if pnl <= stop_loss:
            reason, kind = f"底仓止损 ({pnl * 100:.2f}% ≤ {stop_loss * 100:.1f}%)", "intraday_t_stop"
        elif pnl >= take_profit:
            reason, kind = f"底仓止盈 ({pnl * 100:.2f}% ≥ {take_profit * 100:.1f}%)", "intraday_t_rotate"
        elif held_days >= hold_max:
            reason = f"持有 {held_days} 个交易日到期换股 (上限 {hold_max})"
        if reason is None:
            continue
        sellable = int(available.get(symbol, 0))
        if sellable < qty:
            # T+1：今天刚建的底仓不能卖，留到明天再换
            continue
        if sellable * price < min_value:
            continue
        actions.append(Action(symbol, "sell", sellable, reason, kind))
        joins.pop(symbol, None)

    exiting = {a.symbol for a in actions}

    # ── 1.5 底仓超限减仓 (v0.3.92, 用户 m53723 第二问) ─────────────
    # 现场: NAS 做T账户 12-02 建了 **7 只**底仓, 而 pool_size 当天还是 8
    # (config.json 是 12-01 就落盘的, 早于 0.3.89 把默认值收紧到 2);
    # 之后 pool_size 变成 2, 但**已有持仓不受影响** —— 退出只看止损/止盈/到期,
    # 于是这 7 只要一直躺到 12-09 才分批到期, 期间「池 2 只」形同虚设,
    # 而且 7 只各只摊薄, 做T的 T 仓(30%)小到赚不到钱。
    # 这里补上「持仓数 > pool_size 就减到刚好不超」, 与模拟盘超额减仓同思路。
    cap_positions = int(params.get("pool_size", 2))
    if cap_positions > 0:
        still_held = [
            (s, p) for s, p in positions.items()
            if int(p["qty"]) > 0 and s not in exiting
        ]
        excess = len(still_held) - cap_positions
        if excess > 0:
            def _trim_order(item):
                """先卖「最该走的」: 亏损大的优先, 其次持有久的。"""
                s, p = item
                px = prices.get(s) or 0.0
                cost = float(p.get("avg_cost") or 0.0)
                pnl = (px / cost - 1.0) if cost > 0 and px > 0 else 0.0
                return (pnl, -_held_days(p, day))

            for symbol, pos in sorted(still_held, key=_trim_order)[:excess]:
                qty = int(pos["qty"])
                price = prices.get(symbol)
                if price is None or price <= 0:
                    continue
                sellable = int(available.get(symbol, 0))
                if sellable <= 0:
                    # T+1: 今天刚建的这个不能卖, 换下一个候选
                    continue
                if sellable * price < min_value:
                    continue
                pnl = (price / float(pos["avg_cost"]) - 1.0) if float(pos.get("avg_cost") or 0) > 0 else 0.0
                actions.append(Action(
                    symbol, "sell", sellable,
                    f"底仓超限减仓 (持仓 {len(still_held)} 只 > 上限 {cap_positions} 只, "
                    f"本笔浮盈亏 {pnl * 100:+.2f}%)",
                    "intraday_t_trim",
                ))
                exiting.add(symbol)
                joins.pop(symbol, None)

    # ── 2~4. 正T ──────────────────────────────────────────
    # 遍历范围必须是「今日可做T的持仓」∪「今日已高抛待回补的票」，不能只看选股池：
    # 底仓是跨日持有的，今天的池里通常没有它（实测保留率 2.4%），只看 pool 会导致
    # 昨天的底仓今天永远没有高抛机会 —— 这正是零回转的第二半原因。
    if clock >= first_action:
        t_symbols = list(t_set | {s for s, j in joins.items() if j.get("date") == day.isoformat()})
        for symbol in t_symbols:
            pos = positions.get(symbol)
            price = prices.get(symbol)
            vwap = vwaps.get(symbol)
            if price is None or price <= 0 or not vwap or vwap <= 0:
                continue
            join = joins.get(symbol)
            if join and join.get("date") == day.isoformat():
                # 已高抛、等回补
                target = float(join["sell_px"])
                qty_back = int(join["qty"])
                hit = price <= vwap * (1.0 - buy_below)
                forced = clock >= force_buyback
                if not (hit or forced):
                    continue
                if qty_back <= 0:
                    continue
                if qty_back * price < min_value and not forced:
                    continue
                why = (
                    f"14:55 强制回补 (现价 {price:.2f} / 均价 {vwap:.2f}, 卖在 {target:.2f})"
                    if forced and not hit
                    else f"低吸回补 (现价 {price:.2f} ≤ 均价 {vwap:.2f}×{1 - buy_below:.3f})"
                )
                actions.append(Action(symbol, "buy", qty_back, why, "intraday_t_buyback"))
                continue
            if pos is None or int(pos["qty"]) <= 0 or symbol in exiting:
                continue
            if symbol not in t_set:
                # 有底仓但今天不做T（该票昨日没跌到阈值）→ 只持有，不高抛
                continue
            sellable = int(available.get(symbol, 0))
            if sellable <= 0 or price < vwap * (1.0 + sell_above):
                continue
            qty_t = paper.normalize_qty(int(int(pos["qty"]) * t_ratio))
            qty_t = min(qty_t, sellable)
            if qty_t <= 0 or qty_t * price < min_value:
                continue
            actions.append(
                Action(
                    symbol, "sell", qty_t,
                    f"正T高抛 (现价 {price:.2f} ≥ 均价 {vwap:.2f}×{1 + sell_above:.3f}, T仓 {t_ratio * 100:.0f}%)",
                    "intraday_t_sell",
                )
            )

    # ── 5. 建底仓 ─────────────────────────────────────────
    if clock >= first_action:
        held = {s for s, p in positions.items() if int(p["qty"]) > 0}
        pending_join = {s for s, j in joins.items() if j.get("date") == day.isoformat()}
        used = len(held | exiting)
        cap = int(params.get("pool_size", 2))
        slots_left = max(0, cap - used)
        reserve = float(params.get("cash_reserve_pct", 5.0)) / 100.0
        spendable = max(0.0, cash - equity * reserve)
        for symbol in pool:
            if slots_left <= 0 or spendable <= 0:
                break
            if symbol in held or symbol in pending_join:
                continue
            price = prices.get(symbol)
            vwap = vwaps.get(symbol)
            if price is None or price <= 0 or not vwap or vwap <= 0:
                continue
            # 建仓也要挑时点：只在低于当日均价时买，不追高
            if price > vwap * (1.0 - buy_below):
                continue
            qty = base_position_qty(equity, price, params, slots_left=slots_left)
            if qty <= 0 or qty * price < min_value:
                continue
            if qty * price > spendable:
                qty = paper.normalize_qty(int(spendable / price))
                if qty <= 0:
                    continue
            actions.append(
                Action(
                    symbol, "buy", qty,
                    f"建底仓 (现价 {price:.2f} ≤ 均价 {vwap:.2f}×{1 - buy_below:.3f}, 为明日做T备券)",
                    "intraday_t_seed",
                )
            )
            held.add(symbol)
            slots_left -= 1
            spendable -= qty * price

    # 先卖后买：卖出先执行，回款可用于买入（service 用 cash_extra 放开预检）
    actions.sort(key=lambda a: 0 if a.side == "sell" else 1)
    return actions


def _held_days(pos: dict, day: date) -> int:
    """持仓已在手几个交易日（按最早批次日期算到期）。"""
    lots = [lot for lot in (pos.get("lots") or []) if float(lot.get("qty") or 0) > 0]
    if not lots:
        return 0
    first = min(str(lot.get("date") or "") for lot in lots)
    try:
        start = date.fromisoformat(first)
    except ValueError:
        return 0
    return max(0, (day - start).days)


# ── 现货价格 ────────────────────────────────────────────


def price_map(frame: pl.DataFrame) -> dict[str, float]:
    """`symbol → 最新价`（优先 raw_close，退回 close）。"""
    if frame is None or frame.is_empty():
        return {}
    col = "raw_close" if "raw_close" in frame.columns else ("close" if "close" in frame.columns else None)
    if col is None:
        return {}
    out: dict[str, float] = {}
    for sym, px in zip(frame["symbol"].to_list(), frame[col].to_list(), strict=False):
        try:
            value = float(px)
        except (TypeError, ValueError):
            continue
        if value > 0:
            out[str(sym).upper()] = value
    return out


def limit_up_price(prev_close: float, symbol: str, trade_date: date, name: str | None) -> float:
    """当日涨停价（用仓库权威口径，避免 10% 硬编码踩创业板/北交所）。

    `board_limit_pct` 只给板块档位，ST 的历史档位变化要靠
    `price_limit_pct`；两者同源，这里统一走后者。
    """
    pct = price_limit_pct(symbol, trade_date, is_risk_warning=is_risk_warning_name(name))
    return round(prev_close * (1.0 + pct), 2)
