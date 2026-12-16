"""分钟数据缺口体检: 扫描本地 kline_minute 分区, 找出不完整的 (symbol, 交易日)。

背景 (2026-10 用户反馈): 自选/策略列表的分时列「今天能看、昨天不能看、前天又能看」。
根因是本地分钟分区存在残缺 (全量分钟服务中断导致某段分钟未落盘), 而
/api/kline/minute 把「不完整」等同于「无数据」直接丢弃 → 白屏。
本模块只负责**发现**缺口, 不做补齐 (补齐受上游历史窗口限制, 见 api/kline.py)。

判定口径:
- 完整交易日应为 240 根 (09:30~11:30 + 13:00~15:00, 含 09:30 与 15:00)。
- 实盘落盘常见 241 根 (含 09:30 与 15:00 两个边界) 或 238~241 浮动的少量差异,
  因此与 /api/kline/minute 的 is_complete 同口径: >= expected * 0.9 视为完整。
- 当日 (北京今天) 按已开盘分钟数折算 expected, 避免把盘中正常进度误报为缺口。
- 整日成交量/额均为零且本地日线没有成交的记录单独计数, 不把停牌残留当作缺口。
  日线缺失、读失败或成交字段未知时保留原判定, 避免掩盖真实缺失。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

# 完整交易日标准根数 (与 api/kline.py get_minute 的 expected 基准一致)
FULL_DAY_BARS = 240
# 完整性容差: 与 get_minute 的 0.9 同口径, 避免两处结论互相矛盾
COMPLETE_RATIO = 0.9
# 单次扫描最多返回的缺口行数 (避免全市场缺口清单撑爆响应)
MAX_GAP_ROWS = 2000

# 「时间跨度是否完整」的判定边界 (v0.3.100)。
#
# 只看根数会把「无成交分钟」误当成可补的缺口: 北交所相当一部分标的整日只有
# 40~60 根 (rest 分钟确实没有成交, 上游本来就不返回), 但它们的时间跨度是完整
# 的 09:31~15:00。实测对这类标的补拉后新增 0 根 —— 反复补也补不出来。
# 真正能补的缺口是**跨度被截断**的: 分区只写到 09:52 / 11:30 / 14:34 那种。
SPAN_START_LIMIT = "09:35"   # 首个分钟晚于这个时刻 → 开盘那段丢了
SPAN_END_LIMIT = "14:55"     # 末个分钟早于这个时刻 → 尾盘那段丢了


@dataclass(frozen=True)
class MinuteGap:
    """一条缺口: 某 symbol 在某交易日只有 actual_bars 根 (期望 expected_bars)。"""

    symbol: str
    trade_date: str
    actual_bars: int
    expected_bars: int
    first_time: str | None
    last_time: str | None

    @property
    def missing_bars(self) -> int:
        return max(0, self.expected_bars - self.actual_bars)

    @property
    def span_truncated(self) -> bool:
        """时间跨度是否被截断 —— 只有这类缺口补拉才有东西可拿。

        根数不足但跨度完整 = 该日有无成交分钟 (北交所标的常见 40~60 根),
        上游本来就没有这些数据, 补拉只会白跑。
        """
        if not self.first_time or not self.last_time:
            return True
        return self.first_time > SPAN_START_LIMIT or self.last_time < SPAN_END_LIMIT

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "date": self.trade_date,
            "actual_bars": self.actual_bars,
            "expected_bars": self.expected_bars,
            "missing_bars": self.missing_bars,
            "first_time": self.first_time,
            "last_time": self.last_time,
            "span_truncated": self.span_truncated,
        }


def _expected_bars_for(trade_date: _date, today: _date, now_hm: tuple[int, int]) -> int:
    """某交易日应有的分钟根数。历史日恒为 240; 当日按已交易分钟折算。"""
    if trade_date != today:
        return FULL_DAY_BARS
    h, m = now_hm
    if h < 9 or (h == 9 and m < 30):
        return 0      # 尚未开盘: 不参与判定
    if h < 11 or (h == 11 and m <= 30):
        return (h - 9) * 60 + m - 30
    if h < 13:
        return 120    # 午休
    if h < 15:
        return 120 + (h - 13) * 60 + m
    return FULL_DAY_BARS


def _daily_active_symbols(daily_dir: Path, date_str: str) -> set[str] | None:
    """用同日股票日线核对成交; None 表示无法核对, 不能排除零成交分钟记录。"""
    part = daily_dir / f"date={date_str}" / "part.parquet"
    if not part.exists():
        return None
    try:
        if not {"symbol", "volume", "amount"}.issubset(pl.read_parquet_schema(part)):
            return None
        daily = pl.read_parquet(part, columns=["symbol", "volume", "amount"])
        if daily.is_empty():
            return None
        daily = daily.with_columns(pl.col(c).cast(pl.Float64, strict=False) for c in ("volume", "amount"))
        # 非零或未知字段都不能作为「无成交」依据。零成交分钟在正常交易日也会出现,
        # 因而只在标的整日零成交、且日线没有相反证据时排除该标的日。
        return set(daily.filter(
            (pl.col("volume") != 0).fill_null(True) | (pl.col("amount") != 0).fill_null(True)
        )["symbol"].to_list())
    except Exception as e:  # noqa: BLE001
        logger.warning("分钟体检日线核对失败 %s: %s", part, e)
        return None


def _read_minute_activity(part: Path, symbols: list[str] | None) -> pl.DataFrame:
    frame = pl.scan_parquet(part, hive_partitioning=False)
    columns = frame.collect_schema().names()
    if symbols is not None:
        frame = frame.filter(pl.col("symbol").is_in(symbols))
    return frame.select("symbol", "datetime", *[c for c in ("volume", "amount") if c in columns]).collect()


def incomplete_minute_groups(
    df: pl.DataFrame, daily_dir: Path, date_str: str, expected: int,
) -> tuple[pl.DataFrame, int]:
    """用同一口径判定体检、定日修补复查与详情页中的残缺交易日。"""
    inactive_count = 0
    aggregations = [
        pl.col("datetime").drop_nulls().n_unique().alias("n"),
        pl.col("datetime").min().alias("first"),
        pl.col("datetime").max().alias("last"),
    ]
    if {"volume", "amount"}.issubset(df.columns):
        aggregations.append(
            pl.all_horizontal(
                (pl.col(c).cast(pl.Float64, strict=False) == 0).fill_null(False)
                for c in ("volume", "amount")
            ).all().alias("zero_activity")
        )
    agg = df.group_by("symbol").agg(aggregations)
    if "zero_activity" in agg.columns and agg["zero_activity"].any():
        daily_active = _daily_active_symbols(daily_dir, date_str)
        if daily_active is not None:
            inactive = agg.filter(
                pl.col("zero_activity") & ~pl.col("symbol").is_in(list(daily_active))
            )["symbol"].to_list()
            inactive_count = len(inactive)
            agg = agg.filter(~pl.col("symbol").is_in(inactive))
    return agg.filter(pl.col("n") < expected * COMPLETE_RATIO), inactive_count


def count_remaining_gaps(minute_dir: Path, trade_date: _date, symbols: list[str], now: datetime) -> int:
    """复查刚补拉的分区。源返回空或分区里缺少指定标的时仍算未补齐。"""
    part = minute_dir / f"date={trade_date}" / "part.parquet"
    if not part.exists():
        return len(symbols)
    df = _read_minute_activity(part, symbols)
    expected = _expected_bars_for(trade_date, now.date(), (now.hour, now.minute))
    bad, _ = incomplete_minute_groups(df, minute_dir.parent / "kline_daily", trade_date.isoformat(), expected)
    return len(symbols) - df["symbol"].n_unique() + bad.height


def _partition_row_count(part: Path) -> int:
    """分区行数 (只读 parquet 元数据)。异常返回 -1, 交由调用方按未知处理。"""
    try:
        return int(pl.scan_parquet(part).select(pl.len()).collect().item())
    except Exception as e:  # noqa: BLE001
        logger.warning("分钟分区计数失败 %s: %s", part, e)
        return -1


def recent_gap_targets(
    minute_dir: Path,
    *,
    today: _date,
    now_hm: tuple[int, int],
    days: int,
    universe: list[str],
    daily_dir: Path | None = None,
    limit: int = 60_000,
    source_depth_days: int | None = None,
) -> dict[str, list[str]]:
    """盘后定向补拉目标: {交易日: [需补标的]} —— 只看最近 days 个交易日。

    为什么需要它 (v0.3.100, 用户 m05435「需要能及时更新」): 盘后同步原实现是
    从本地最新分钟 K 追尾增量, 收盘后最新时间就是 15:00, 追尾区间为空 —— 于是
    「盘后同步」永远补不出当日更早的缺口, 而盘中服务只要慢一点, 分区就只剩
    零星快照 (实测 2026-12-09 一整天 09:30-13:00 全缺)。改成缺口驱动后,
    只补「该有而没有」的 (symbol, 交易日), 成本与缺口规模成正比。

    交易日窗口: 优先用日K分区当交易日历 (`daily_dir`), 因为分钟分区本身可能缺
    整整几天 (冷启动/停机) —— 只有分钟分区的话根本发现不了那几天。给不出日历
    时退回「分钟分区日期 ∪ 今天」, 保证仍能补当日。

    source_depth_days: 当前分钟源能回溯的交易日数 (`minute_history_days`)。源
    只会返回「从现在往回数 N 根」, 早于这个深度的日期**物理上补不出来**, 请求
    也只会拿回窗口之后的尾部 —— 白跑一轮还要几百秒。传了就把窗口裁到深度内,
    让盘后任务不去碰注定失败的日期 (实测 sina 深度 4, 而 11-26/11-27 早已超出)。

    返回口径:
    - 完整日期不返回;
    - 分区缺失或整区无数据 → 该日目标为全 universe (冷启动 / 新上市标的);
    - 分区残缺 → 该日目标为体检判定的残缺标的。
    调用方按日逐批 `repair_date` 补拉即可 (只写缺失键, 幂等)。
    """
    if days <= 0 or not universe:
        return {}
    existing: dict[str, Path] = {}
    if minute_dir.exists():
        for part in minute_dir.glob("date=*/part.parquet"):
            existing[part.parent.name.removeprefix("date=")] = part

    calendar: set[str] = set()
    if daily_dir is not None and daily_dir.exists():
        calendar = {
            p.parent.name.removeprefix("date=")
            for p in daily_dir.glob("date=*/part.parquet")
        }

    candidates = sorted(set(existing) | calendar)
    today_str = today.isoformat()
    # 没有任何日历信息 (全新库) 时至少把今天算进来。
    window = [d for d in candidates if d <= today_str][-days:] if candidates else [today_str]
    if source_depth_days is not None:
        # 源只能「从现在往回数 N 根」: 深度外的日期注定拿不到数据, 不做目标。
        window = window[-max(1, source_depth_days):]

    targets: dict[str, list[str]] = {
        day: list(universe) for day in window if day not in existing
    }
    scan_dates = [day for day in window if day in existing]
    if scan_dates:
        scan = scan_minute_gaps(
            minute_dir, today=today, now_hm=now_hm, dates=scan_dates, limit=limit,
        )
        wanted = set(universe)
        for row in scan["gaps"]:
            # 只补「跨度被截断」的: 根数不足但跨度完整属无成交分钟, 补也补不出来。
            if row.get("span_truncated") is False:
                continue
            # 分区里可能有已退市/不在标的池的老记录, 不在池里的不补。
            if row["symbol"] not in wanted:
                continue
            targets.setdefault(row["date"], []).append(row["symbol"])
        # scan_minute_gaps 把「存在但一行都没有」的分区算作完整 (体检查询时的
        # 语义), 这里必须按缺口处理 —— 否则空分区会永远补不上。
        for day in scan_dates:
            if _partition_row_count(existing[day]) == 0 and day not in targets:
                targets[day] = list(universe)
    return targets


def scan_minute_gaps(
    minute_dir: Path,
    *,
    today: _date,
    now_hm: tuple[int, int],
    symbols: list[str] | None = None,
    dates: list[str] | None = None,
    limit: int = MAX_GAP_ROWS,
) -> dict:
    """扫描分钟分区, 返回缺口清单与按日/按股票的汇总。

    symbols / dates 为可选过滤 (前端点某只股票或某一天时收窄); 都不传 = 全量扫描。
    """
    if not minute_dir.exists():
        return {
            "status": "ok", "scanned_dates": 0, "scanned_symbols": 0,
            "complete_dates": [], "gaps": [], "summary_by_date": [], "truncated": False,
            "inactive_symbol_days": 0,
        }

    date_set = set(dates) if dates else None

    gaps: list[MinuteGap] = []
    scanned_dates = 0
    scanned_symbols: set[str] = set()
    complete_dates: list[str] = []
    inactive_symbol_days = 0
    truncated = False

    for part in sorted(minute_dir.glob("date=*/part.parquet")):
        date_str = part.parent.name.removeprefix("date=")
        if date_set and date_str not in date_set:
            continue
        try:
            trade_date = _date.fromisoformat(date_str)
        except ValueError:
            continue
        expected = _expected_bars_for(trade_date, today, now_hm)
        if expected <= 0:
            continue   # 未开盘的当日分区不判定
        try:
            df = _read_minute_activity(part, symbols or None)
        except Exception as e:  # noqa: BLE001
            logger.warning("分钟分区读取失败 %s: %s", part, e)
            continue
        scanned_dates += 1
        if df.is_empty():
            if not symbols:
                complete_dates.append(date_str)
            continue
        scanned_symbols.update(df["symbol"].unique().to_list())

        bad, inactive = incomplete_minute_groups(df, minute_dir.parent / "kline_daily", date_str, expected)
        inactive_symbol_days += inactive
        if inactive == df["symbol"].n_unique():
            continue
        if bad.is_empty():
            complete_dates.append(date_str)
            continue
        for row in bad.sort("n").iter_rows(named=True):
            gaps.append(MinuteGap(
                symbol=row["symbol"],
                trade_date=date_str,
                actual_bars=int(row["n"]),
                expected_bars=expected,
                first_time=row["first"].strftime("%H:%M") if row["first"] else None,
                last_time=row["last"].strftime("%H:%M") if row["last"] else None,
            ))
            if len(gaps) >= limit:
                truncated = True
                break
        if truncated:
            break

    # 按日期汇总: 哪天有几只股票残、合计缺多少根
    by_date: dict[str, dict] = {}
    for gap in gaps:
        cell = by_date.setdefault(gap.trade_date, {
            "date": gap.trade_date, "gap_symbols": 0, "missing_bars": 0, "expected_bars": gap.expected_bars,
        })
        cell["gap_symbols"] += 1
        cell["missing_bars"] += gap.missing_bars

    return {
        "status": "ok",
        "scanned_dates": scanned_dates,
        "scanned_symbols": len(scanned_symbols),
        "inactive_symbol_days": inactive_symbol_days,
        "complete_dates": sorted(complete_dates),
        "gaps": [g.to_dict() for g in gaps],
        "summary_by_date": sorted(by_date.values(), key=lambda c: c["date"]),
        "truncated": truncated,
        "limit": limit,
    }
