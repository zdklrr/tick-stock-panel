"""免费日K兜底取数 (腾讯)。

用途: 自定义日K源只服务个股 (fuyao/tdxquant 对 `asset_type != "stock"` 一律空手
而归), 而 TickFlow 在免费档/被墙/证书失效时整站不可达 —— 于是 ETF 与指数的日K
**没有任何可用来源**, 盘后管道在 `repair_known_data` 阶段抛
「数据源未返回 … 的修补日K (510300)」直接死掉, ETF 全量 / enriched 定版 /
情绪周期 / 模拟盘结算一次都不执行 (用户 m52225 的根因)。

本模块只做「一只标的一次请求」的薄封装, 复用 `index_daily_free` 已有的
`fetch_tencent_daily` / `to_kline_frame` (那套链已经在择时自愈上跑了几个版本,
历史日 quote_ts 口径也在 v0.3.90 修过), 供 `kline_sync.iter_daily_frames` 与
`index_sync` 在 TickFlow 不可达时回退。

设计约束:
- **只给 ETF / 指数用**。个股 5000+ 只逐个打腾讯等于自杀, 个股仍走 fuyao。
- 逐只失败只告警不抛, 由调用方按「取到几只算几只」处理。
- 输出 frame 的 `symbol` **原样使用调用方传入的写法** (裸码进 → 裸码出)。
  这不是偷懒: `repair_integrity_issues` 用当日分区里实际存在的符号当
  `required`(本机 ETF 分区里是裸码 `510300`), 再拿 frame 的 symbol 去比 ——
  取数侧擅自补成 `510300.SH` 会让 `missing` 恒非空, 修好取数也照样抛
  「缺少修补股票」。带后缀的调用方(全量同步走 `instruments_etf`)照样拿到
  带后缀的结果, 两边各守自己的口径。
"""
from __future__ import annotations

import logging
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

#: 免费源单只标的默认要多少根日K (与 index_daily_free._BARS 保持一致)。
#: v0.3.95: 320 → 800。腾讯 newfqkline 给 2000 根只要 0.29s/198KB, 320 根
#: 只够看一年出头; 800 根能覆盖 MA250 并且把「用免费源长历史回补」的成本压到
#: 一次请求 —— 之前 320 根的上限是历史回补只能到一年的直接原因。
DEFAULT_BARS = 800

#: 并发取数线程数。
#: v0.3.90 首版是**串行**逐只请求 —— 1722 只 ETF 每次都把盘后管道卡在
#: `sync_index` 半小时以上 (实测 25 分钟还没跑完), 而管道有 1200s 超时上限,
#: 等于把刚修好的「管道必死」换成「管道必超时」。8 路并发下同一批约 3 分钟。
DEFAULT_WORKERS = 8

_SH_PREFIX = ("5", "6", "7")
_SZ_PREFIX = ("0", "1", "2", "3")



def to_tencent_symbol(symbol: str) -> str:
    """`510300.SH` → `sh510300`; `sz159915` 之类原样; 裸码按首位猜交易所。"""
    s = str(symbol or "").strip().lower()
    if not s:
        return ""
    if s.startswith("sh") or s.startswith("sz"):
        return s
    head, _, suffix = s.partition(".")
    suffix = suffix.upper()
    if suffix == "SH":
        return "sh" + head
    if suffix == "SZ":
        return "sz" + head
    if suffix == "BJ":
        return "bj" + head
    if head[:1] in _SH_PREFIX:
        return "sh" + head
    if head[:1] in _SZ_PREFIX:
        return "sz" + head
    return ""


def _suffix_index(data_dir: Path | None) -> dict[str, str]:
    """裸码 → 带后缀符号 (只读 ETF / 指数 / 扩展维表; 个股维表由调用方另行处理)。"""
    if data_dir is None:
        return {}
    index: dict[str, str] = {}
    for folder, filename in (
        ("instruments_etf", "instruments_etf.parquet"),
        ("instruments_index", "instruments_index.parquet"),
        ("instruments_ext", "instruments_ext.parquet"),
    ):
        path = Path(data_dir) / folder / filename
        if not path.exists():
            continue
        try:
            symbols = pl.read_parquet(path, columns=["symbol"])["symbol"].drop_nulls().to_list()
        except Exception as e:  # noqa: BLE001
            logger.warning("free_daily: 维表读取失败 (%s): %s", folder, e)
            continue
        for s in symbols:
            code = str(s).partition(".")[0]
            if code and code not in index:
                index[code] = str(s)
    return index


def resolve_symbol(symbol: str, index: dict[str, str]) -> str:
    """补成带后缀形式, 只用于**发请求**, 不回写给 frame。"""
    s = str(symbol or "").strip()
    if not s or "." in s:
        return s
    return index.get(s, s)


def fetch_symbol_daily(ts_symbol: str, bars: int = DEFAULT_BARS) -> list[list]:
    """腾讯日K原始行 (date, open, close, high, low, volume); 失败返 []。"""
    from app.services.index_daily_free import fetch_tencent_daily

    return fetch_tencent_daily(ts_symbol, bars=bars)


def _as_datetime(value):
    """date / datetime 都规约成 naive datetime —— 混用时相减或 .date() 会抛异常。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is not None else value
    return datetime.combine(value, datetime.min.time())


def _bars_for(start_time, fallback: int) -> int:
    """要多少根日K才够覆盖 start_time 到今天。

    `start_time` 可能是 date 也可能是 datetime (调用方有的传日期、有的传时间戳),
    统一成 datetime 再算 —— 直接相减会 `TypeError`。
    """
    start_dt = _as_datetime(start_time)
    if start_dt is None:
        return fallback
    span_days = max(0, (datetime.now() - start_dt).days)
    need = int(span_days * 0.72) + 30  # 一年约 244 个交易日
    # v0.3.95: 上限从 1200 提到 2000 —— newfqkline 实测 2000 根仍只要 0.29s/198KB,
    # 而 1200 根只覆盖约 4.8 年, 补 5 年以上历史时会被截断成稀疏尾部。
    return min(2000, max(60, need))


def iter_free_daily_frames(
    symbols: list[str],
    *,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    data_dir=None,
    on_chunk_done=None,
    workers: int = DEFAULT_WORKERS,
):
    """并发从腾讯取日K并 yield 内部契约 frame(按传入顺序); 取不到的标的只告警。

    并发 + 有序回放: 线程池负责取数(网络等待是瓶颈), 结果放进 dict 按原索引
    回放, 这样 `_flush()` 的分批与 on_chunk_done 的进度语义都与串行版一致,
    只是慢了多年那半小时变成几分钟。
    """
    from app.services.index_daily_free import to_kline_frame

    wanted = [s for s in (symbols or []) if s]
    if not wanted:
        return
    # 调用方有的传 date、有的传 datetime, 统一成 datetime 再比较 (混用会 AttributeError)
    start_time = _as_datetime(start_time)
    end_time = _as_datetime(end_time)
    index = _suffix_index(Path(data_dir) if data_dir is not None else None)
    bars = _bars_for(start_time, DEFAULT_BARS)
    start_day = start_time.date() if start_time is not None else None
    end_day = end_time.date() if end_time is not None else None

    def _fetch_one(raw_symbol: str) -> tuple[str, list[list], str | None]:
        """返 (原始符号, 原始行, 错误文本)。绝不抛 —— 单只失败不能拖死整批。"""
        symbol = resolve_symbol(raw_symbol, index)
        ts_symbol = to_tencent_symbol(symbol)
        if not ts_symbol:
            return raw_symbol, [], "无法识别交易所"
        try:
            return raw_symbol, fetch_symbol_daily(ts_symbol, bars=bars), None
        except Exception as e:  # noqa: BLE001
            return raw_symbol, [], str(e)

    def _to_frame(raw_symbol: str, rows: list[list]):
        if not rows:
            return None
        frame = to_kline_frame(rows, raw_symbol)
        if frame.is_empty():
            return None
        # 只用补全后的符号去发请求; 写回 frame 时仍用 raw_symbol, 见模块 docstring。
        if start_day is not None:
            frame = frame.filter(pl.col("date") >= start_day)
        if end_day is not None:
            frame = frame.filter(pl.col("date") <= end_day)
        return None if frame.is_empty() else frame

    total = len(wanted)
    done = 0
    got = 0
    pending: dict[int, list[list]] = {}
    next_emit = 0
    pool_size = max(1, min(int(workers or 1), total))

    def _emit_ready():
        """按原顺序把已就绪的帧依次 yield 出去 (生成器里不能直接调用, 返回列表)。"""
        nonlocal next_emit, got
        out = []
        while next_emit in pending:
            rows = pending.pop(next_emit)
            raw_symbol = wanted[next_emit]
            next_emit += 1
            frame = _to_frame(raw_symbol, rows)
            if frame is not None:
                got += 1
                out.append(frame)
        return out

    with ThreadPoolExecutor(max_workers=pool_size, thread_name_prefix="free_daily") as pool:
        futures = {pool.submit(_fetch_one, s): idx for idx, s in enumerate(wanted)}
        for fut in as_completed(futures):
            idx = futures[fut]
            try:
                raw_symbol, rows, err = fut.result()
            except Exception as e:  # noqa: BLE001
                raw_symbol, rows, err = wanted[idx], [], str(e)
            if err:
                logger.warning("free_daily: %s 取数失败, 跳过: %s", raw_symbol, err)
            pending[idx] = rows
            done += 1
            if on_chunk_done is not None:
                try:
                    on_chunk_done(done, total)
                except TypeError:
                    on_chunk_done(done, total, None)
            for frame in _emit_ready():
                yield frame
    # 剩下的(尾部乱序残留)按序补出
    for frame in _emit_ready():
        yield frame
    logger.info("free_daily: 腾讯取数完成 %d/%d 只 (workers=%d)", got, total, pool_size)



def tencent_url_preview(ts_symbol: str) -> str:
    """调试用: 把请求 URL 拼出来 (不含发请求)。"""
    from app.services.index_daily_free import _TENCENT_KLINE_URL  # noqa: PLC0415

    return _TENCENT_KLINE_URL.format(ts=urllib.parse.quote(ts_symbol, safe=""), bars=DEFAULT_BARS)
