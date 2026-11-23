"""A股市场时间工具 — 固定北京时间 (UTC+8, 无夏令时)。

服务器/容器本地时区不可靠 (python:slim 镜像默认 UTC), 交易时段判断、
实时行情落盘日期等必须显式使用北京时间, 否则 Docker 部署时轮询窗口
与真实交易时段完全错开 (北京 9:15-15:05 = UTC 1:15-7:05)。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time

CN_TZ = timezone(timedelta(hours=8))

# A 股交易时段 (北京时间): 上午 9:30-11:30 (120 分钟) + 下午 13:00-15:00 (120 分钟) = 240 分钟
_TRADING_TOTAL_MINUTES = 240
_MORNING_START = dt_time(9, 30)
_MORNING_END = dt_time(11, 30)
_AFTERNOON_START = dt_time(13, 0)
_AFTERNOON_END = dt_time(15, 0)


def cn_now() -> datetime:
    """当前北京时间 (带时区)。"""
    return datetime.now(CN_TZ)


def cn_today() -> date:
    """当前北京日期。"""
    return datetime.now(CN_TZ).date()


def in_continuous_session(now: datetime | None = None) -> bool:
    """A股连续竞价时段 (北京时间): 9:30-11:30 / 13:00-15:00, 仅工作日。"""
    now = now or cn_now()
    return now.weekday() < 5 and (
        _MORNING_START <= now.time() <= _MORNING_END
        or _AFTERNOON_START <= now.time() <= _AFTERNOON_END
    )


#: 「当日数据还会在变」的窗口 (北京时间): 集合竞价 9:15 开始 → 收盘定型 15:05。
#: 这个窗口里日K/情绪周期都还没定型, 需要高频复查; 窗口外按天级节奏就够了。
_AUCTION_START = dt_time(9, 15)
_CLOSE_SETTLED = dt_time(15, 5)


def in_data_refresh_window(now: datetime | None = None) -> bool:
    """当日行情/日K 还在变的时段 (工作日 9:15-15:05), 用于决定刷新频率。

    背景 (v0.3.45): 用户在竞价结束 (09:25) 就打开页面, 情绪周期与大盘择时
    还停在昨天 —— 后台补算原本 30 分钟才跑一次, 盘中更是要等半小时。
    窗口内按分钟级复查, 窗口外回到 30 分钟一次。
    """
    now = now or cn_now()
    return now.weekday() < 5 and _AUCTION_START <= now.time() <= _CLOSE_SETTLED


#: 窗口内/外的复查间隔 (秒) —— 见 `data_refresh_interval_seconds`。
_REFRESH_INTERVAL_ACTIVE = 180
_REFRESH_INTERVAL_IDLE = 1800

#: 开盘初期加密复查 (v0.3.54)。情绪周期依赖全市场 `kline_daily_enriched` 的当天
#: 分区, 而该分区要等开盘第一笔行情落盘后由日K管道写出 (实测 09:34 左右)。
#: 09:30-09:50 这段是「等它出现」的关键窗口: 用 3 分钟节奏最坏要晚 3 分钟才
#: 算出来, 用户 09:35 打开页面就还是昨天的。改成 1 分钟一次, 数据一落盘立刻补算。
_REFRESH_INTERVAL_OPENING = 60
_OPENING_BURST_END = dt_time(9, 50)


def data_refresh_interval_seconds(now: datetime | None = None) -> int:
    """后台「择时/情绪周期」补算的复查间隔 (秒)。

    当日数据还在变 (竞价 09:15 - 收盘定型 15:05) → 3 分钟一次;
    **其中开盘初期 (09:30-09:50) → 1 分钟一次**, 因为情绪周期要等当天的
    `kline_daily_enriched` 分区落盘才能算, 这段是「等数据」而非「数据在变」,
    节奏越密越能早点把卡片刷成今天 (v0.3.54, 用户: 「把情绪周期尽可能早点更新」);
    其余时段 → 30 分钟一次 (日K 一天才定型一次, 不用更勤)。
    """
    now = now or cn_now()
    if not in_data_refresh_window(now):
        return _REFRESH_INTERVAL_IDLE
    if now.time() <= _OPENING_BURST_END:
        return _REFRESH_INTERVAL_OPENING
    return _REFRESH_INTERVAL_ACTIVE


#: 收盘后到次日竞价前, 允许的最大空转间隔 (秒)。用 `seconds_until_next_refresh`
#: 取「间隔」与「距窗口开始」的较小值, 保证不会睡过竞价开始那一刻。
_NEXT_WINDOW_PROBE_MIN = 60


def _next_window_start(now: datetime) -> datetime:
    """返回严格晚于 now 的最近一个「数据刷新窗口」开始时刻 (工作日 09:15)。"""
    day = now.date()
    for offset in range(0, 8):
        cand_day = day + timedelta(days=offset)
        if cand_day.weekday() >= 5:  # 周末不交易
            continue
        cand = datetime.combine(cand_day, _AUCTION_START, tzinfo=now.tzinfo or CN_TZ)
        if cand > now:
            return cand
    # 理论上不可达 (8 天内必有一个工作日); 兜底给 24 小时
    return now + timedelta(days=1)


def seconds_until_next_refresh(now: datetime | None = None) -> int:
    """后台补算**本轮之后该睡多久** (秒), 保证睡醒时窗口已经开始。

    真 bug (v0.3.54): 旧实现只在 `data_refresh_interval_seconds()` 里按「当前
    时刻」判断窗口, 于是 09:09 跑完的那一轮判定「窗口外」→ 睡 1800 秒 →
    下次醒来是 09:39。用户 09:25 打开页面时, 情绪周期还停在前一天
    (用户: 「9:25 竞价已经结束了, 情绪周期还是昨天的」), 而大盘择时因为
    API 侧有惰性自愈所以看着是新的 —— 两张卡并不同步。

    修法: 空转间隔再被「距下一个窗口开始」压一次, 最多睡到 09:15 就醒,
    窗口内的 3 分钟节奏照旧。窗口外但当天窗口已过 → 睡到次日 09:15 之前。
    """
    now = now or cn_now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=CN_TZ)
    base = data_refresh_interval_seconds(now)
    if in_data_refresh_window(now):
        return base
    until = _next_window_start(now)
    gap = int((until - now).total_seconds())
    # 留 1 秒余量, 避免恰好卡在 09:15:00 之前判成窗口外又睡一整个周期
    return max(_NEXT_WINDOW_PROBE_MIN, min(base, gap + 1))


def trading_minutes_elapsed_from_dt(dt: datetime) -> float:
    """根据北京时间 datetime 计算当日已交易分钟数。

    交易时段: 9:30-11:30 (0~120) + 13:00-15:00 (120~240)。
    - 开盘前 = 0; 午休(11:30-13:00) = 120(保持上午累计); 收盘后 = 240。
    - 非交易日(周末) = 240 (视作全天, 避免量比被折算成 0)。
    """
    if dt.weekday() >= 5:
        return float(_TRADING_TOTAL_MINUTES)
    t = dt.time()
    if t < _MORNING_START:
        return 0.0
    if t < _MORNING_END:
        return (dt.hour * 60 + dt.minute - 9 * 60 - 30) + dt.second / 60.0
    if t < _AFTERNOON_START:
        return 120.0  # 午休, 保持上午累计
    if t < _AFTERNOON_END:
        return 120.0 + (dt.hour * 60 + dt.minute - 13 * 60) + dt.second / 60.0
    return float(_TRADING_TOTAL_MINUTES)


def trading_minutes_elapsed() -> float:
    """当前已交易分钟数 (基于服务端北京时间)。

    量比折算的兜底: 当行情 timestamp 缺失时用服务端时间。
    优先使用 trading_minutes_elapsed_from_ts (行情真实时间, 更准)。
    """
    return trading_minutes_elapsed_from_dt(cn_now())


def trading_minutes_elapsed_from_ts(ts_ms: int | float | None) -> float:
    """从行情时间戳(毫秒)计算当日已交易分钟数。

    优先使用此函数: 行情 timestamp 是真实成交时间, 比服务端时间更准
    (服务端时间含网络/限流延迟)。

    Args:
        ts_ms: 毫秒级 Unix 时间戳 (TickFlow SDK quote.timestamp / kline.timestamp)

    Returns:
        已交易分钟数 (0~240)。timestamp 为 None/无效时返回 240 (视作全天,
        避免量比被折算成 0)。
    """
    if not ts_ms:
        return float(_TRADING_TOTAL_MINUTES)
    try:
        dt = datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=CN_TZ)
    except (ValueError, TypeError, OSError):
        return float(_TRADING_TOTAL_MINUTES)
    return trading_minutes_elapsed_from_dt(dt)

