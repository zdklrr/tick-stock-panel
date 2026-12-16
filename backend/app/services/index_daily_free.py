"""免费指数日K兜底同步 (v0.3.35)。

背景 (#510): NAS 的 tickflow key 过期后 sync_index 被静默 skip, 指数/ETF 日K停更,
大盘择时 (market_timing) 与情绪周期同源停更 —— 000300.SH 停在旧日期, 而 510300.SH
只有零星几根, 远不够 MA60。风险雷达/盘前简报走实时免费接口不受影响, 于是界面出现
"只有风险雷达是最新日期" 的现象。

本模块提供一条**不依赖 tickflow key** 的兜底链: 腾讯公开日K接口拉沪深300 指数与
510300 ETF 各 320 根, 直接写 kline_index_daily / kline_etf_daily 分区, 让
market_timing.trend_timing 恢复到最新交易日。

设计约束:
- 永不抛异常 (软失败): 兜底链任何一环失败都只打日志, 不影响调用方;
- 幂等: append_*_daily 内部按日分区 merge-upsert, 重复拉取只覆盖同日数据;
- 节流: 同一 symbol 回补成功后 30 分钟内不重复拉 (内存时间戳);
- 只补择时链路需要的两个标的 (000300.SH / 510300.SH), 不做全量指数回补 ——
  全量属 TickFlow/自定义源的正路职责。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from datetime import date, datetime
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

#: 腾讯日K (v0.3.95): 换成 newfqkline —— 免费、无 key、**行内带真实成交额**。
#:
#: 旧 `kline/kline` 接口每行只有 6 个字段 (date, open, close, high, low, volume),
#: 拿不到成交额, 于是 `to_kline_frame` 只能写死 `amount=0.0` —— 这就是本地 ETF /
#: 指数日K「amount 全 0」的根, 只有 TickFlow 写进去的那几天有真实值。
#: 新接口同一行是
#: `[date, open, close, high, low, volume(手), {}, 换手率%, 成交额(万元), ...]`,
#: 第 9 个字段即成交额, 单位万元 (实测 510300 @2026-12-04 = 1589223.58 万元
#: = 1.5892e10 元, 与 TickFlow 权威值 15892235848.0 完全一致)。
#: 同一接口还支持更多根数: bars=2000 → 2000 根 (2018-09-05 起), 旧的同样参数只给 1001 根。
#: `param` 末位留空 = 不复权 (节点键 `day`); `qfq` → `qfqday`; `hfq` → `hfqday`。
#: 不复权口径与 TickFlow `adjust="none"` 一致, 复权价会随除权漂移, 不能混用。
_TENCENT_KLINE_URL = (
    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
    "?param={ts},day,,,{bars},"
)

#: 旧接口: 只在 newfqkline 不可用时兜底 (无成交额, 根数上限 1001)。
_TENCENT_LEGACY_URL = (
    "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"
    "?param={ts},day,,,{bars},"
)
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
_TIMEOUT = 10.0
#: 择时回补要多少根日K。v0.3.95 从 320 提到 800 —— newfqkline 给 2000 根只要
#: 0.29s/198KB, 320 根反而只剩一年出头, MA60 之外看不到中期趋势。
_BARS = 800
#: 同一标的回补成功后的静默期 (秒), 避免频繁读取时反复打腾讯接口
_REFETCH_COOLDOWN = 30 * 60

#: 盘中 (当日那根K还在跳动) 的重取间隔 (秒)。收盘定型前这根 K 一直在变,
#: 只靠「as_of 是否落后」判断会在拿到当天之后就永不再取 → 卡片冻结在上午的价格。
_INTRADAY_COOLDOWN = 5 * 60

#: **落后期望交易日** 时的重取间隔 (秒) —— 与上面两个不同, 必须短。
#:
#: 腾讯在连续竞价开始 (09:30) 前后才陆续发布当天那根日K; 09:25 竞价结束时
#: 源站给不出当天那根, 于是本地永远「落后」。旧实现按 `_REFETCH_COOLDOWN`
#: (30 分钟) 静默, 结果用户 9:25 打开页面看到的还是昨天的数字, 要等半小时。
#: 这里改成短间隔盯着 —— 源站一发布就写进去。
_PENDING_RETRY = 120

#: 单次回补的网络预算 (秒): 超支就不再取下一个标的。
#: 保证「请求路径同步等回补」最多等这么久, 不会像 v0.3.44 那样把
#: `/api/risk/timing` 拖到 120 秒超时。
_FETCH_BUDGET = 6.0

#: 单轮最多写多少个日分区。回补只写本地缺的交易日, 但**全新安装**时本地
#: 一张日K都没有 → 一次补 320 个分区要 4 分钟 (NAS 实测)。限流后每轮补
#: 一批最新的, 几轮就攒够 MA60 需要的 60 根。
_MAX_WRITE_ROWS = 20

#: trend_timing 候选标的: (本地 symbol 带后缀, 腾讯 ts 代码, 写哪张表)。
#: v0.3.93 (用户 m53723 续): ETF 改用**带后缀** `510300.SH`。
#: 在此之前这里写裸码 `510300`, 于是同一只 ETF 在分区里出现两种写法:
#: index_daily_free 写裸码、TickFlow/repair 写带后缀, 12-04 的修补因此
#: `required` 里是裸码而 frame 里全是后缀 → `缺少修补股票: 510300`。
#: `market_timing.SYMBOL_CANDIDATES` 两种写法都列了, 读侧不受影响。
TIMING_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("510300.SH", "sh510300", "etf"),
    ("000300.SH", "sh000300", "index"),
)

#: 目标标的 → 写哪张原始日K表 (回补只碰这两张)
_TARGET_TABLE = {"etf": "kline_etf_daily", "index": "kline_index_daily"}

_last_fetch_at: dict[str, float] = {}

#: 标的 → 当前「落后期望交易日」情形的重取间隔 (秒)。
#:
#: 源站连续几次都还没给出应有的那根日K (比如腾讯 09:30 前不出当天日K), 这时
#: 间隔逐级退避, 避免每 2 分钟就把同一个接口打一遍还打不出东西。
#: 一旦写进去了 (as_of 前进), 退避表清空。
_pending_backoff: dict[str, float] = {}
_PENDING_RETRY_MAX = 15 * 60

#: 同一标的同一时刻只允许一个线程在回补。
#:
#: v0.3.44 用一把全局 `_fetch_lock` 把**网络请求也裹在里面**, 于是:
#: ①并发请求排在锁上, 每个都先打一行「stale → free backfill」造成刷屏;
#: ②拿到锁的请求用的是**进函数时的旧 as_of**, 判定依旧落后 → 又一次全量重写。
#: 现在改成「按标的占位 + 不持锁做网络请求」: 同一标的重复请求直接跳过,
#: 不同标的可以并行, 网络与写盘都不在全局锁内。
_inflight: set[str] = set()
_inflight_lock = threading.Lock()

_KLINE_SCHEMA = {
    "symbol": pl.Utf8,
    "date": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
    "quote_ts": pl.Int64,
}


def _normalize_suffix(symbol: str) -> str:
    """sh000300 → 000300.SH / sz399001 → 399001.SZ (与本地维表口径一致)."""
    s = symbol.strip().lower()
    if s.startswith("sh"):
        return s[2:] + ".SH"
    if s.startswith("sz"):
        return s[2:] + ".SZ"
    return s.upper()


def _fetch_rows(url: str, ts_symbol: str) -> list[list]:
    """打一次腾讯日K接口, 取不复权节点 (`day`, 其次 `qfqday`); 失败返 []。"""
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        payload = json.loads(resp.read())
    node = (payload.get("data") or {}).get(ts_symbol) or {}
    rows = node.get("day") or node.get("qfqday") or []
    return rows if isinstance(rows, list) else []


def fetch_tencent_daily(ts_symbol: str, bars: int = _BARS) -> list[list]:
    """腾讯日K原始行; 失败返 []。

    v0.3.95: 主源换成 `newfqkline`(带成交额), 失败再退回旧 `kline/kline`(无成交额)。
    两条链的列序完全一致 (`[date, open, close, high, low, volume, ...]`), 只是新链
    在第 9 位多给成交额 —— 调用方按长度自适应, 拿不到也不影响价格与成交量。

    永不抛: 免费兜底链任何一环失败都只告警。
    """
    try:
        rows = _fetch_rows(_TENCENT_KLINE_URL.format(ts=ts_symbol, bars=bars), ts_symbol)
        if rows:
            return rows
        logger.warning("tencent newfqkline 空结果 (%s, bars=%d), 退回旧接口", ts_symbol, bars)
    except Exception as e:  # noqa: BLE001 — 兜底链永不抛
        logger.warning("tencent newfqkline fetch failed (%s): %s, 退回旧接口", ts_symbol, e)
    try:
        return _fetch_rows(_TENCENT_LEGACY_URL.format(ts=ts_symbol, bars=bars), ts_symbol)
    except Exception as e:  # noqa: BLE001
        logger.warning("tencent kline fetch failed (%s): %s", ts_symbol, e)
        return []


def _post_close_ms(day: date) -> int:
    """把某一交易日的「收盘定型」时刻转成毫秒时间戳 (北京墙钟)。"""
    from app.market_time import CN_TZ
    from app.services.data_integrity import CLOSE_CUTOFF

    return int(datetime.combine(day, CLOSE_CUTOFF, tzinfo=CN_TZ).timestamp() * 1000)


def to_kline_frame(rows: list[list], symbol: str) -> pl.DataFrame:
    """腾讯 day 行 → 内部日K契约 frame (列序 date,open,close,high,low,volume)。

    v0.3.90 (用户 m52225): **quote_ts 必须逐行给出, 而且历史日要落在收盘线之后**。

    原实现给所有行写同一个 `int(time.time() * 1000)`, 于是每个分区都带上「抓取时刻」
    这一天/这一刻, 造成两种相反的坏结果:

    1. 历史日在收盘线之前抓过 (如 14:58 / 15:03) → `data_integrity._is_snapshot`
       判它是**盘中快照**, 而 `repair_daily` 又修不好 (见 repair_daily 那次符号
       后缀修复), 于是盘后管道每次都在 sync_daily/repair 阶段被打死 —— 整条管道
       (ETF 全量 / enriched 定版 / 情绪周期 / 模拟盘结算) 一次都不执行。
       本机与 NAS 上 2026-11-30 / 12-01 / 12-02 三个 ETF 分区就是这样被判坏的。
    2. 反过来说, 若同一时刻写历史行, 「抓取时刻」也不是它的真实成交时刻, 语义本身
       就不对。

    现在按行判: 早于今天的交易日 → 该日 `CLOSE_CUTOFF` (收盘定型线) 之后;
    当天 → 真实抓取时刻 (盘中抓的就是盘中, 收盘后重取一次才定型, 与
    `_is_settle_refetch_needed` 的定型重取配合)。

    v0.3.95 (用户 m01850): **成交额不再写死 0**。`newfqkline` 的行第 9 位是成交额,
    单位**万元**, 这里 ×1e4 折成元后写入 `amount` —— 与 TickFlow 的权威口径一致
    (510300 @2026-12-04: 1589223.58 万元 → 1.5892e10 元, TickFlow 为 15892235848.0)。
    旧 `kline/kline` 行只有 6 列没有该字段, 那时仍退回 0.0。
    """
    from app.market_time import cn_today

    today = cn_today()
    now_ms = int(time.time() * 1000)
    recs: list[dict] = []
    for r in rows:
        try:
            d = str(r[0])
            o, c, h, low = float(r[1]), float(r[2]), float(r[3]), float(r[4])
            vol = float(r[5]) if len(r) > 5 else 0.0
            # newfqkline 行: [date, open, close, high, low, volume(手), {},
            #                换手率%, 成交额(万元), ...]；旧接口只有前 6 列。
            amount = float(r[8]) * 1e4 if len(r) > 8 else 0.0
            day = datetime.strptime(d, "%Y-%m-%d").date()
        except (ValueError, TypeError, IndexError):
            continue
        if c <= 0:
            continue
        if not amount > 0.0:  # 缺字段 / 0 / NaN → 保持 0.0 旧语义
            amount = 0.0
        # v0.3.84 已改成毫秒口径 (原来是秒, 折算成 1970 年, 既不判快照也不算权威)。
        ts = _post_close_ms(day) if day < today else now_ms
        recs.append(
            {
                "symbol": symbol,
                "date": day,
                "open": o,
                "high": h,
                "low": low,
                "close": c,
                "volume": vol,
                "amount": amount,
                "quote_ts": ts,
            }
        )
    if not recs:
        return pl.DataFrame(schema=_KLINE_SCHEMA)
    return pl.DataFrame(recs, schema=_KLINE_SCHEMA)


def _stale_days_text(as_of: str | None) -> int:
    """as_of 距今天的自然日数; 解析失败返 999 (视为严重滞后)。

    **仅用于日志/展示**。是否回补看 `_behind_expected` —— 盘后 as_of 停在昨日
    时自然日差恒为 1, 用它当新鲜判据会导致整个晚上都不回补 (v0.3.40 修)。
    """
    if not as_of:
        return 999
    try:
        d = datetime.strptime(str(as_of)[:10], "%Y-%m-%d").date()
        return (datetime.now().date() - d).days
    except ValueError:
        return 999


def _parse_day(value: str | None) -> date | None:
    """'2026-11-06' → date(2026,11,6); 解析不了返回 None。"""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _behind_expected(as_of: str | None) -> bool:
    """as_of 是否落后于此刻应有的交易日 (按交易日口径, 不联网)。"""
    from app.services.market_timing import _is_behind_expected

    return _is_behind_expected(as_of)


def _should_refetch(as_of: str | None, symbol: str, *, force: bool) -> bool:
    """该不该重取这个标的。

    - force → 总是取;
    - as_of 落后应有交易日 → 取, 间隔按「源站还没发布当天那根」的情形取短
      (`_pending_backoff`, 默认 `_PENDING_RETRY` 2 分钟, 连续不前进则退避到
      `_PENDING_RETRY_MAX` 15 分钟);
    - as_of 已是当天但**还在盘中** → 按 `_INTRADAY_COOLDOWN` (5 分钟) 重取,
      因为当日那根K 还没定型, 不重取就会冻结在上午的价格上;
    - as_of 是当天、已过收盘, 但收盘后还没定过型 → 取一次拿收盘价
      (盘中最后一次抓的 K 缺尾盘, 不定型指标会一直偏差)。
    冷却用 `_last_fetch_at` 这一个表, 间隔按场景取不同值。

    v0.3.45: 「落后」这一支原来用 30 分钟冷却 —— 09:25 竞价结束时腾讯往往还
    拿不出当天那根日K, 于是用户 9:25 打开页面看到的还是昨天的数字, 要再等
    半小时才更新。改成短间隔盯着, 源站一发布就写进去。
    """
    now = time.time()
    last = _last_fetch_at.get(symbol, 0.0)
    intraday = _is_intraday_bar(as_of)
    if force:
        return True
    if _is_settle_refetch_needed(as_of, symbol, now):
        return True
    behind = _behind_expected(as_of)
    if behind:
        cooldown = _pending_backoff.get(symbol, _PENDING_RETRY)
    elif intraday:
        cooldown = _INTRADAY_COOLDOWN
    else:
        cooldown = _REFETCH_COOLDOWN
    if last and now - last < cooldown:
        return False
    return behind or intraday


def _target_as_of(data_dir, symbol: str, table: str) -> str | None:
    """该标的**自己**在本地的最后一根日K日期。

    v0.3.90 (用户 m52225): 原来内层用 `trend_timing()` 重读来判断「这个标的还落后吗」,
    但 `trend_timing` 只认 `SYMBOL_CANDIDATES` 里第一个够根数的代码 —— 510300 补齐后
    快照就新鲜了, 于是 000300.SH 那一路永远被判「不用取」, 指数日K再也不回补。
    每个标的必须按**自己的表**读自己的最后一根。
    """
    days = _local_dates(data_dir, table, symbol)
    return max(days).isoformat() if days else None


def _clear_snapshot_state(data_dir, symbol: str, kind: str, written: pl.DataFrame) -> None:
    """把这条标的**已经定型**的日期从「待修补」状态里清掉 (v0.3.92, 用户 m53723)。

    现场: NAS 上 `daily_integrity_state.json` 长期挂着一条
    `etf / 2026-12-03 / 510300 / snapshot`, 于是 `/api/overview/market`、
    情绪周期、模拟盘都一直提示「ETF 日K在 2026-12-03 有未完成修补或重算」,
    而实际上那根K 早就被这里用腾讯收盘价写对了 —— 只是**没人来撤销那个标记**,
    要用户手动去「数据→自检/修补」跑一遍才会消失。

    修法: 每次成功写入后, 对写入涉及且 `quote_ts >= 收盘定型线` 的日期调
    `daily_health.complete(...)`, 让状态自己跟上。写入的若是盘中快照
    (今天还没收盘), 则不动状态 —— 那种情况下"未定型"是事实, 必须保留提示。
    """
    if written is None or written.is_empty():
        return
    try:
        from app.services import daily_health

        asset_type = "etf" if kind == "etf" else "index"
        # 逐行判「这条是不是收盘定型行」: quote_ts 缺列就当作定型(老数据),
        # 否则必须 >= 该日收盘定型线。
        settled: set[date] = set()
        has_ts = "quote_ts" in written.columns
        for row in written.select(["date", "quote_ts"] if has_ts else ["date"]).iter_rows(named=True):
            d = row.get("date")
            if not isinstance(d, date):
                continue
            if has_ts:
                ts = row.get("quote_ts")
                if ts is None or int(ts) < _post_close_ms(d):
                    continue
            settled.add(d)
        if not settled:
            return
        daily_health.complete(
            Path(data_dir), asset_type, start=min(settled), symbols=[symbol], days=settled,
        )
        logger.info("cleared integrity state %s/%s for %s",
                    asset_type, sorted(str(d) for d in settled), symbol)
    except Exception as e:  # noqa: BLE001 — 状态清理失败绝不影响回补
        logger.warning("clear integrity state for %s failed: %s", symbol, e)


def _symbol_code(symbol: str) -> str:
    """`510300.SH` / `510300` 都归一成裸代码 `510300` (读侧容忍两种写法)。"""
    return str(symbol).partition(".")[0]


def _local_dates(data_dir, table: str, symbol: str) -> set[date]:
    base = Path(data_dir) / table
    if not base.exists():
        return set()
    try:
        from app.parquet import scan_daily_parquet

        code = _symbol_code(symbol)
        df = (
            scan_daily_parquet((base / "**" / "*.parquet").as_posix())
            .filter(pl.col("symbol").cast(pl.String).str.split(".").list.first() == code)
            .select("date")
            .unique()
            .collect()
        )
    except Exception as e:  # noqa: BLE001 — 读不到就当「全都要写」(保守)
        logger.warning("读取本地 %s/%s 日期失败 (按全量回补处理): %s", table, symbol, e)
        return set()
    out: set[date] = set()
    for d in df["date"].to_list():
        if isinstance(d, date):
            out.add(d)
        else:
            try:
                out.add(date.fromisoformat(str(d)[:10]))
            except ValueError:
                continue
    return out


def _claim_symbol(symbol: str) -> bool:
    """占位: 同一标的已有线程在回补就返回 False (不再打同一个接口)。"""
    with _inflight_lock:
        if symbol in _inflight:
            return False
        _inflight.add(symbol)
        return True


def _release_symbol(symbol: str) -> None:
    with _inflight_lock:
        _inflight.discard(symbol)



def _is_settle_refetch_needed(as_of: str | None, symbol: str, now: float) -> bool:
    """当天数据是盘中抓的、收盘后还没再抓过 → 需要补一次定型。

    盘中抓到的那根 K 缺尾盘 (成交量/收盘价都不是最终的), 不补一次指标会一直偏差。
    判据: as_of 已是今天 + 现在已过 15:05 + 上次抓取发生在今天 15:05 之前。
    """
    from app.market_time import CN_TZ
    from app.services.market_timing import _CLOSE_READY, _cn_now, _expected_as_of

    today = _expected_as_of()
    if as_of != today.isoformat():
        return False
    if _cn_now().time() < _CLOSE_READY:
        return False
    last = _last_fetch_at.get(symbol, 0.0)
    if not last:
        return True
    last_dt = datetime.fromtimestamp(last, tz=CN_TZ)
    if last_dt.date() != today:
        return True
    return last_dt.time() < _CLOSE_READY


def _is_intraday_bar(as_of: str | None) -> bool:
    """as_of 是否就是当前这根**未定型**的盘中K (转调 market_timing 口径)。"""
    from app.services.market_timing import _is_intraday_bar as _impl

    return _impl(as_of)


def ensure_timing_index_fresh(data_dir=None, *, force: bool = False, max_rows: int | None = None) -> dict:
    """大盘择时数据自愈入口: 000300/510300 日K落后于应有交易日时免费回补。

    返回 {"ok": bool, "fetched": {symbol: rows}, "reason": str}。
    - 数据已新鲜 → ok=True, fetched={}, reason="fresh"
    - 回补成功 → ok=True, fetched={symbol: 写入行数}
    - 回补失败 → ok=False, reason=失败说明 (不影响调用方)
    force=True 时跳过新鲜判断与冷却, 直接重拉 (供手动触发/测试)。
    max_rows: 单个标的单轮最多写几个日分区 (None → `_MAX_WRITE_ROWS`)。
      请求路径用小值 (见 market_timing._SYNC_MAX_WRITE_ROWS), 保证同步回补
      不会把 HTTP 请求拖死; 后台补算用默认值, 慢慢把缺失的交易日攒齐。

    v0.3.45 修的三处 (NAS 上「择时停在昨天 + 每秒刷屏 + 接口 120s 超时」):
    1. **只写本地缺的交易日** —— 原来把腾讯返回的 320 根全部 merge-upsert,
       一次要 320 次 parquet 读写 (NAS 上约 4 分钟), 请求全堆在锁上。
    2. **日志与判定都放进占位之后** —— 原来「stale → free backfill」在取锁前打,
       每个并发请求都打一行; 而且拿到锁的请求用的是**进函数时的旧 as_of**,
       判定依旧落后 → 又一次全量重写。
    3. **网络有预算** —— 单轮最多 `_FETCH_BUDGET` 秒, 请求路径不会被拖死。
    """
    fetched: dict[str, int] = {}
    try:
        from app.services.market_timing import trend_timing

        # _heal=False: 只读不触发 market_timing 的自愈 (避免互相递归)
        timing = trend_timing(data_dir, _heal=False)
        as_of = timing.get("as_of") if isinstance(timing, dict) else None
        stale = _stale_days_text(as_of)
        intraday = _is_intraday_bar(as_of)
        behind = _behind_expected(as_of)
        # v0.3.40: 用交易日口径判断是否要回补 (自然日 > 1 在盘后永远不成立)
        # v0.3.41: 盘中那根K 未定型, 到点也要重取 (否则冻结在上午的价格)
        if not force and not behind and not intraday:
            return {"ok": True, "fetched": {}, "reason": "fresh"}

        from app.tickflow.repository import DataStore, KlineRepository

        repo = KlineRepository(DataStore(data_dir))
        skipped: dict[str, float] = {}
        busy: list[str] = []
        attempted: list[str] = []
        fetch_failed = False
        deadline = time.time() + _FETCH_BUDGET
        for symbol, ts_symbol, kind in TIMING_TARGETS:
            # 判定放在占位之后: 并发进来时只有第一个线程会真的去拉。
            if not _claim_symbol(symbol):
                busy.append(symbol)
                continue
            try:
                # v0.3.90: 按**该标的自己的**最后交易日判断, 不能用 trend_timing 的
                # 共享快照 (它只跟主候选 510300, 会把 000300.SH 永久判成"不落后")。
                cur_as_of = _target_as_of(data_dir, symbol, _TARGET_TABLE[kind])
                cur_behind = _behind_expected(cur_as_of)
                cur_intraday = _is_intraday_bar(cur_as_of)
                if not force and not cur_behind and not cur_intraday:
                    skipped[symbol] = 0.0
                    continue
                if not force and not _should_refetch(cur_as_of, symbol, force=force):
                    skipped[symbol] = round(time.time() - _last_fetch_at.get(symbol, 0.0), 1)
                    continue
                if time.time() >= deadline:
                    # 预算用完 → 剩下的标的这一轮不取, 下一轮再说
                    skipped[symbol] = 0.0
                    continue
                now = time.time()
                attempted.append(symbol)
                rows = fetch_tencent_daily(ts_symbol)
                # **记下尝试时刻** (成功与否都记) —— v0.3.44 只在写成功时记,
                # 于是「源站没出当天那根」时冷却表一直是空的 → 每个请求都去打接口,
                # 这正是 NAS 日志里每秒一条的刷屏。
                _last_fetch_at[symbol] = now
                if not rows:
                    fetch_failed = True
                    continue
                frame = to_kline_frame(rows, symbol)
                if frame.is_empty():
                    fetch_failed = True
                    continue
                # **只写本地缺的交易日** —— v0.3.44 是把腾讯返回的 320 根全写一遍,
                # 每个日分区一次读+merge+原子写, NAS 上单次约 4 分钟, 请求路径被拖死。
                local = _local_dates(data_dir, _TARGET_TABLE[kind], symbol)
                to_write = frame.filter(~pl.col("date").is_in(sorted(local))) if local else frame
                if to_write.is_empty():
                    # 没有新交易日 → 只有「当天那根还在跳」才值得重写一遍
                    latest = frame["date"].max()
                    cur_day = _parse_day(cur_as_of)
                    settle = _is_settle_refetch_needed(cur_as_of, symbol, now)
                    if cur_day is not None and latest == cur_day and (cur_intraday or settle):
                        to_write = frame.filter(pl.col("date") == latest)
                    else:
                        # 源站没有本地更新的东西 (腾讯当天那根还没出) → 本轮不写
                        continue
                else:
                    # 只补最近的一批 (有上限), 最新的优先 ——
                    # 全新安装时本地一张日K都没有, 一次写 320 个分区要 4 分钟;
                    # 限流后每轮补一批, 几轮就攒够 MA60 需要的根数。
                    limit = _MAX_WRITE_ROWS if max_rows is None else max(1, int(max_rows))
                    to_write = to_write.sort("date", descending=True).head(limit)
                if to_write.is_empty():
                    continue
                if kind == "etf":
                    repo.append_etf_daily(to_write)
                else:
                    repo.append_index_daily(to_write)
                fetched[symbol] = to_write.height
                # 写进去了 → as_of 前进 → 退避表清空
                _pending_backoff.pop(symbol, None)
                _clear_snapshot_state(data_dir, symbol, kind, to_write)
                logger.info("free backfill %s via tencent: +%d rows", symbol, to_write.height)
            finally:
                _release_symbol(symbol)
        if fetched:
            try:
                repo.refresh_index_views()
            except Exception as e:  # noqa: BLE001
                logger.warning("refresh_index_views after backfill failed: %s", e)
            return {"ok": True, "fetched": fetched, "reason": "backfilled"}
        # 全部因冷却跳过 → 不是故障 (刚拉过, 数据就是它)。别报 ok=False,
        # 否则 `refresh_market_context` 会把它记成一条 error, 日志与 errors 里天天吵架。
        if skipped and len(skipped) == len(TIMING_TARGETS):
            return {"ok": True, "fetched": {}, "reason": "cooling", "cooldown": skipped}
        # 别的线程正在回补 → 也不是故障 (那一轮会把数据写进去)
        if busy:
            return {"ok": True, "fetched": {}, "reason": "busy", "inflight": busy}
        # 落后却没写进去 (源站还没发布当天那根) → 退避重试, 但**不算故障**
        if behind and not fetched and not fetch_failed:
            for symbol in attempted:
                cur = _pending_backoff.get(symbol, _PENDING_RETRY)
                _pending_backoff[symbol] = min(cur * 2, _PENDING_RETRY_MAX)
            logger.info(
                "timing index still behind (as_of=%s, %d days) → 源站尚未发布, 退避重试",
                as_of,
                stale,
            )
            return {
                "ok": True,
                "fetched": {},
                "reason": "source-lagging",
                "cooldown": skipped,
                "backoff": dict(_pending_backoff),
            }
        return {
            "ok": False,
            "fetched": {},
            "reason": "fetch-empty",
            "cooldown": skipped,
        }
    except Exception as e:  # noqa: BLE001 — 兜底链永不抛
        logger.warning("ensure_timing_index_fresh failed: %s", e)
        return {"ok": False, "fetched": fetched, "reason": f"error: {e}"}
