"""指数 / ETF 数据同步服务。

标的列表优先用免费的 exchanges.get_instruments(type=index/etf) 拉取
(None/Free 档均可用,无需 quote.pool 权限);付费档可额外用
quotes.get_by_universes 作为补充来源。日K统一走 klines.batch。
"""
from __future__ import annotations

import logging
import gc
from collections.abc import Callable
from datetime import datetime, timedelta

import polars as pl

from app.indicators.pipeline import compute_enriched
from app.services import kline_sync, preferences
from app.tickflow.capabilities import Cap, CapabilitySet
from app.tickflow.client import get_client
from app.tickflow.rate_limits import chunked, min_batch, resolve_limit, sleep_between_batches
from app.tickflow.repository import KlineRepository

logger = logging.getLogger(__name__)

# exchanges.get_instruments 查询的交易所(沪深京)
_EXCHANGES = ["SH", "SZ", "BJ"]


def _quotes_to_index_instruments(resp) -> pl.DataFrame:
    """将 TickFlow quotes 响应(get_by_universes)规范为指数 instruments。

    付费档(Starter+)的补充来源,免费档用不到。
    """
    if resp is None:
        return pl.DataFrame()

    if isinstance(resp, pl.DataFrame):
        df = resp
    elif hasattr(resp, "columns"):
        df = pl.from_pandas(resp.reset_index() if hasattr(resp, "reset_index") else resp)
    else:
        rows: list[dict] = []
        for q in resp or []:
            item = q if isinstance(q, dict) else {}
            ext = item.get("ext") or {}
            symbol = item.get("symbol")
            if not symbol:
                continue
            rows.append({
                "symbol": str(symbol),
                "name": ext.get("name") or item.get("name") or str(symbol),
            })
        df = pl.DataFrame(rows)

    if df.is_empty() or "symbol" not in df.columns:
        return pl.DataFrame()

    rename = {"ts_code": "symbol"}
    df = df.rename({k: v for k, v in rename.items() if k in df.columns})

    if "name" not in df.columns:
        if "ext" in df.columns:
            df = df.with_columns(pl.col("symbol").cast(pl.Utf8).alias("name"))
        else:
            df = df.with_columns(pl.col("symbol").cast(pl.Utf8).alias("name"))

    result = df.select([
        pl.col("symbol").cast(pl.Utf8),
        pl.col("name").cast(pl.Utf8),
    ]).with_columns([
        pl.col("symbol").str.split(".").list.first().alias("code"),
        pl.lit("index").alias("asset_type"),
    ])
    return result.unique(subset=["symbol"], keep="last").sort("symbol")


def _fetch_instruments_by_type(instrument_type: str, asset_type_label: str) -> pl.DataFrame:
    """用免费的 exchanges.get_instruments 拉取指定类型的标的列表。

    None/Free 档均可使用(标的信息查询免费开放)。
    instrument_type: 'index' / 'etf'
    asset_type_label: 写入 instruments 表的 asset_type 标记('index' / 'etf')
    """
    tf = get_client()
    rows: list[dict] = []
    for ex in _EXCHANGES:
        try:
            items = tf.exchanges.get_instruments(ex, instrument_type=instrument_type)
            for it in items or []:
                item = it if isinstance(it, dict) else {}
                symbol = item.get("symbol")
                if not symbol:
                    continue
                rows.append({
                    "symbol": str(symbol),
                    "name": item.get("name") or str(symbol),
                })
        except Exception as e:  # noqa: BLE001
            logger.warning("get_instruments(%s, type=%s) failed: %s", ex, instrument_type, e)

    if not rows:
        return pl.DataFrame()

    return (
        pl.DataFrame(rows)
        .with_columns([
            pl.col("symbol").str.split(".").list.first().alias("code"),
            pl.lit(asset_type_label).alias("asset_type"),
        ])
        .unique(subset=["symbol"], keep="last")
        .sort("symbol")
    )


def sync_index_instruments(
    repo: KlineRepository,
    pull_index: bool = True,
    pull_etf: bool = True,
) -> int:
    """同步指数 / ETF 标的维表,返回标的总数。

    新版物理分开保存: 指数写 instruments_index, ETF 写 instruments_etf。
    读取层仍兼容旧版 instruments_index 中 asset_type='etf' 的历史数据。
    """
    index_parts: list[pl.DataFrame] = []
    etf_parts: list[pl.DataFrame] = []

    # 1) 免费通道:按开关分别拉 index / etf
    if pull_index:
        index_df = _fetch_instruments_by_type("index", "index")
        if not index_df.is_empty():
            index_parts.append(index_df)
    if pull_etf:
        etf_df = _fetch_instruments_by_type("etf", "etf")
        if not etf_df.is_empty():
            etf_parts.append(etf_df)

    # 2) 付费补充:Starter+ 用 get_by_universes 补指数(仅当开启指数拉取)
    if pull_index:
        capset = None
        try:
            from app.tickflow import policy
            capset = policy.detect_capabilities(force=False)
        except Exception:  # noqa: BLE001
            pass
        if capset is not None and capset.has(Cap.QUOTE_POOL):
            tf = get_client()
            for kwargs in (
                {"universes": ["CN_Index"]},
                {"universes": ["CN_Index"], "as_dataframe": False},
            ):
                try:
                    resp = tf.quotes.get_by_universes(**kwargs)
                    if resp is not None and len(resp) > 0:
                        sup = _quotes_to_index_instruments(resp)
                        if not sup.is_empty():
                            index_parts.append(sup)
                        break
                except Exception as e:  # noqa: BLE001
                    logger.debug("CN_Index universe supplement failed: %s", e)

    total = 0
    if index_parts:
        index_inst = pl.concat(index_parts, how="diagonal_relaxed").unique(subset=["symbol"], keep="last").sort("symbol")
        if not index_inst.is_empty():
            repo.save_index_instruments(index_inst)
            total += index_inst.height
    if etf_parts:
        etf_inst = pl.concat(etf_parts, how="diagonal_relaxed").unique(subset=["symbol"], keep="last").sort("symbol")
        if not etf_inst.is_empty():
            repo.save_etf_instruments(etf_inst)
            total += etf_inst.height

    if total == 0:
        logger.warning("指数/ETF 标的列表为空(pull_index=%s, pull_etf=%s)", pull_index, pull_etf)
        return 0
    repo.refresh_index_views()
    logger.info("指数/ETF 标的同步完成: %d 只", total)
    return total


def sync_etf_instruments(repo: KlineRepository) -> int:
    """单独同步 ETF 标的维表(返回 ETF 数量)。"""
    etf_df = _fetch_instruments_by_type("etf", "etf")
    if etf_df.is_empty():
        return 0
    repo.save_etf_instruments(etf_df)
    repo.refresh_index_views()
    return etf_df.height


def _iter_custom_daily_frames(provider, symbols, asset_type, start_time, end_time, on_chunk_done):
    """自定义源日K帧迭代器: iter_daily 流式优先, 仅实现 get_daily 的源包装为单帧。

    asset_type 按内部契约传 "index"/"etf"; 只服务股票的源 (fuyao/tdxquant/amber
    对 asset_type≠stock 一律空手而归) 由此自然表达「不支持」, 由调用方回退。"""
    yield from kline_sync.iter_custom_daily_frames(
        provider, symbols, asset_type=asset_type, start_time=start_time,
        end_time=end_time, on_chunk_done=on_chunk_done,
    )


def _sync_custom_daily(
    repo: KlineRepository,
    symbols: list[str],
    *,
    asset_type: str,
    asset_label: str,
    start_time: datetime,
    end_time: datetime,
    on_chunk_done: Callable[[int, int], None] | None,
    persist_frame: Callable[[pl.DataFrame], int],
) -> int:
    """日K源为自定义 provider 时接管指数/ETF 日K同步 (#502)。

    与个股 sync_and_persist_daily_batch 同一路由语义, 路由判定在 TickFlow 能力
    检查之前 —— 纯自定义源部署 (未配置 TickFlow) 也能同步指数/ETF。

    返回 -1 表示「本次不由自定义源接管」, 调用方继续 TickFlow 原路径:
    - 日K源是 tickflow, 或该源未声明 daily 数据集;
    - 声明了但对该资产类型空手而归 —— 插件契约本就如此 (tdxquant 注释:
      "asset_type 仅接受 stock, 其余空手而归(上层回退)"), 告警后回退,
      与修复前行为一致, 不静默吞掉。

    persist_frame 接收一帧原始日K并完成 append_*_daily + enriched 落盘,
    返回行数 —— 指数/ETF 各自复用与 TickFlow 路径相同的落盘逻辑, 不另起一套。
    """
    provider_name = preferences.get_daily_data_provider()
    if provider_name == "tickflow":
        return -1
    from app.data_providers import custom as custom_sources
    if not custom_sources.provider_has_dataset(provider_name, "daily"):
        return -1

    provider = custom_sources.get_provider(provider_name)
    total_rows = 0
    for raw in _iter_custom_daily_frames(
        provider, symbols, asset_type, start_time, end_time, on_chunk_done,
    ):
        if raw is None or raw.is_empty():
            continue
        total_rows += persist_frame(raw)
        logger.info("%s daily synced (custom %s): +%d rows", asset_label, provider_name, raw.height)
        del raw
        gc.collect()
    if total_rows > 0:
        repo.refresh_index_views()
        return total_rows
    logger.warning(
        "自定义源 %s 未返回%s日K数据 (源仅服务股票时属预期), 本轮回退 TickFlow",
        provider_name, asset_label,
    )
    return -1


def sync_and_persist_index_daily(
    repo: KlineRepository,
    capset: CapabilitySet,
    count: int | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    symbols_override: list[str] | None = None,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> int:
    """同步指数/ETF 日K到独立 parquet,并计算 enriched。

    symbols_override 非空时,只拉这些代码(跳过 instruments 表),用于自定义范围。
    否则取 index_instruments 表全量(指数+ETF 合并存储)。
    on_chunk_done(current, total) 每个批次完成后回调。
    """
    if symbols_override:
        symbols = sorted(set(s for s in symbols_override if s))
        if not symbols:
            return 0
    else:
        instruments = repo.get_index_instruments()
        if instruments.is_empty():
            sync_index_instruments(repo, pull_index=True, pull_etf=False)
            instruments = repo.get_index_instruments()
        if not instruments.is_empty() and "asset_type" in instruments.columns:
            instruments = instruments.filter(pl.col("asset_type") != "etf")
        if instruments.is_empty() or "symbol" not in instruments.columns:
            return 0
        symbols = sorted(set(instruments["symbol"].to_list()))

    end_time = end_date or datetime.now()
    start_time = start_date or (end_time - timedelta(days=365))

    def _persist_index_frame(raw: pl.DataFrame) -> int:
        repo.append_index_daily(raw)
        enriched = compute_enriched(raw, factors=None, instruments=None)
        repo.append_index_enriched(enriched)
        del enriched
        return raw.height

    # 自定义日K源优先接管指数日K (#502): 路由判定在 TickFlow 能力检查之前,
    # 纯自定义源部署 (未配置 TickFlow) 也能同步; 空手而归时回退下方 TickFlow 路径。
    custom_rows = _sync_custom_daily(
        repo, symbols,
        asset_type="index", asset_label="指数",
        start_time=start_time, end_time=end_time,
        on_chunk_done=on_chunk_done,
        persist_frame=_persist_index_frame,
    )
    if custom_rows >= 0:
        return custom_rows

    if not capset.has(Cap.KLINE_DAILY_BATCH) or kline_sync.tickflow_daily_is_down():
        # v0.3.90 (用户 m52225): 同 ETF 分支, TickFlow 无日K能力时走免费源兜底。
        rows = _sync_free_daily(
            repo, symbols, asset_type="index", asset_label="指数",
            start_time=start_time, end_time=end_time,
            on_chunk_done=on_chunk_done, persist_frame=_persist_index_frame,
        )
        kline_sync._log_cap_unavailable("daily", "指数/ETF 日K同步 (已由免费源兜底)")
        return rows
    limit = resolve_limit(capset, Cap.KLINE_DAILY_BATCH)
    batch_size = min_batch(preferences.get_index_daily_batch_size(), limit)

    total_rows = 0
    chunks = chunked(symbols, batch_size)
    tickflow_failed = False
    consec_fail = 0
    for i, chunk in enumerate(chunks):
        sleep_between_batches(i, limit.rpm)
        chunk_failed: list[str] = []
        try:
            raw = kline_sync.sync_daily_batch(
                chunk,
                count=count,
                batch_size=None,
                start_time=start_time,
                end_time=end_time,
                failed_out=chunk_failed,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("指数/ETF 日K同步 TickFlow 失败 (%s), 改走免费源", e)
            tickflow_failed = True
            break
        # v0.3.91 (用户 m52225): sync_daily_batch 对分块失败**不抛异常**(只把失败
        # 标的塞进 failed_out), 原来这里不看 failed_out → 每个分块都各耗一次
        # 「30s×3 重试」(实测 ~126s), 指数 6 块 + ETF 18 块累计 ~3000s, 远超
        # 盘后管道 1200s 上限 → 管道被 cancelled, 比原 bug 更糟。
        # 连续 2 块全军覆没即判数据源不可用, 立刻转免费源。
        if chunk_failed and len(chunk_failed) >= len(chunk):
            consec_fail += 1
            if consec_fail >= 2:
                logger.warning(
                    "指数/ETF 日K: 连续 %d 个分块全部失败, 数据源不可用, "
                    "提前中止剩余 %d 个分块并转免费源",
                    consec_fail, len(chunks) - i - 1,
                )
                kline_sync.mark_tickflow_daily_down()
                tickflow_failed = True
                break
            continue
        consec_fail = 0
        if raw.is_empty():
            continue

        total_rows += _persist_index_frame(raw)
        logger.info("index/etf daily synced: %d/%d chunks, +%d rows", i + 1, len(chunks), raw.height)
        if on_chunk_done:
            on_chunk_done(i + 1, len(chunks))
        del raw
        gc.collect()
    if tickflow_failed:
        total_rows += _sync_free_daily(
            repo, symbols, asset_type="index", asset_label="指数",
            start_time=start_time, end_time=end_time,
            on_chunk_done=on_chunk_done, persist_frame=_persist_index_frame,
        )
    repo.refresh_index_views()
    return total_rows


def _load_etf_factors(repo: KlineRepository) -> pl.DataFrame:
    factor_path = repo.store.data_dir / "adj_factor_etf" / "all.parquet"
    if not factor_path.exists():
        return pl.DataFrame()
    try:
        return pl.read_parquet(factor_path)
    except Exception as e:  # noqa: BLE001
        logger.warning("ETF 复权因子读取失败: %s", e)
        return pl.DataFrame()


def etf_adj_factor_window_start(adj_path, history_start: datetime) -> datetime:
    """ETF 除权拉取窗口起点。

    本地还没有因子文件时与日K历史对齐 (调用方传入 today-365 或最早分区日),
    不要只拉最近 30 天: 拆分落在窗口外则全年日K都不复权。已有文件则从最新
    事件日续拉。
    """
    if not adj_path.exists():
        return history_start
    try:
        max_date = pl.scan_parquet(adj_path).select(pl.col("trade_date").max()).collect().item()
    except Exception as e:
        logger.warning("读取 ETF 除权因子最新日期失败, 回退日K历史起点: %s", e)
        return history_start
    if max_date is None:
        return history_start
    if isinstance(max_date, str):
        stored = datetime.combine(datetime.fromisoformat(max_date).date(), datetime.min.time())
    elif isinstance(max_date, datetime):
        stored = datetime.combine(max_date.date(), datetime.min.time())
    else:
        stored = datetime.combine(max_date, datetime.min.time())
    return stored


def _load_local_etf_daily(repo: KlineRepository, symbols: list[str]) -> pl.DataFrame:
    """读本批 symbol 的完整本地 ETF 日K, 供前复权改写历史价。"""
    daily_dir = repo.store.data_dir / "kline_etf_daily"
    if not daily_dir.exists() or not any(daily_dir.glob("date=*")):
        return pl.DataFrame()
    from app.parquet import scan_daily_parquet
    try:
        return (
            scan_daily_parquet((daily_dir / "**" / "*.parquet").as_posix())
            .filter(pl.col("symbol").is_in(symbols))
            .collect()
        )
    except Exception as e:
        logger.warning("读取本地 ETF 日K失败: %s", e)
        return pl.DataFrame()


def sync_etf_adj_factor(
    symbols: list[str],
    repo: KlineRepository,
    capset: CapabilitySet,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    on_chunk_done=None,
) -> tuple[int, list[str]]:
    """同步 ETF 复权因子；失败由调用方降级为 warning。"""
    return kline_sync.sync_adj_factor(
        symbols,
        repo,
        capset,
        start_time=start_time,
        end_time=end_time,
        on_chunk_done=on_chunk_done,
        asset_type="etf",
    )


def sync_and_persist_etf_daily(
    repo: KlineRepository,
    capset: CapabilitySet,
    count: int | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    symbols_override: list[str] | None = None,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> int:
    """同步 ETF 日K到独立 kline_etf_* parquet,并计算 ETF enriched。
    on_chunk_done(current, total) 每个批次完成后回调。
    """
    if symbols_override:
        symbols = sorted(set(s for s in symbols_override if s))
    else:
        instruments = repo.get_etf_instruments()
        if instruments.is_empty():
            sync_etf_instruments(repo)
            instruments = repo.get_etf_instruments()
        if instruments.is_empty() or "symbol" not in instruments.columns:
            return 0
        symbols = sorted(set(instruments["symbol"].to_list()))
    if not symbols:
        return 0

    end_time = end_date or datetime.now()
    start_time = start_date or (end_time - timedelta(days=365))

    factors = _load_etf_factors(repo)

    def _persist_etf_frame(raw: pl.DataFrame) -> int:
        frame_symbols = raw["symbol"].unique().to_list()
        repo.append_etf_daily(raw)
        batch_factors = (
            factors.filter(pl.col("symbol").is_in(frame_symbols))
            if not factors.is_empty() else factors
        )
        # 前复权 ratio = cum/total, 新除权事件会改写全部历史价。只用本次拉取
        # 窗口算 enriched 时, 拆分日前的分区停在未复权价, 日K 留下跳空。
        local = _load_local_etf_daily(repo, frame_symbols)
        hist = local if not local.is_empty() else raw
        # ETF 使用复权和通用技术指标; 不传 instruments, 避免套用 A股涨跌停/连板逻辑。
        enriched = compute_enriched(hist, factors=batch_factors, instruments=None)
        repo.append_etf_enriched(enriched)
        del enriched, local, hist
        return raw.height

    # 自定义日K源优先接管 ETF 日K (#502), 语义与上方指数分支一致
    custom_rows = _sync_custom_daily(
        repo, symbols,
        asset_type="etf", asset_label="ETF",
        start_time=start_time, end_time=end_time,
        on_chunk_done=on_chunk_done,
        persist_frame=_persist_etf_frame,
    )
    if custom_rows >= 0:
        return custom_rows

    if not capset.has(Cap.KLINE_DAILY_BATCH) or kline_sync.tickflow_daily_is_down():
        # v0.3.90 (用户 m52225): TickFlow 无日K能力时, ETF 全量走免费源兜底。
        # 修复前这里直接 return 0 —— 本机 ETF 表就永远只有 index_daily_free
        # 写的那一只 510300, `etf_enriched` 目录干脆不存在。
        # v0.3.91: `tickflow_daily_is_down()` 让「指数阶段刚探测到不可用」时
        # ETF 阶段不必再白等 2 个分块 (~254s)。
        rows = _sync_free_daily(
            repo, symbols, asset_type="etf", asset_label="ETF",
            start_time=start_time, end_time=end_time,
            on_chunk_done=on_chunk_done, persist_frame=_persist_etf_frame,
        )
        kline_sync._log_cap_unavailable("daily", "ETF 日K同步 (已由免费源兜底)")
        return rows
    limit = resolve_limit(capset, Cap.KLINE_DAILY_BATCH)
    batch_size = min_batch(preferences.get_index_daily_batch_size(), limit)

    total_rows = 0
    chunks = chunked(symbols, batch_size)
    tickflow_failed = False
    consec_fail = 0
    for i, chunk in enumerate(chunks):
        sleep_between_batches(i, limit.rpm)
        chunk_failed: list[str] = []
        try:
            raw = kline_sync.sync_daily_batch(
                chunk,
                count=count,
                batch_size=None,
                start_time=start_time,
                end_time=end_time,
                failed_out=chunk_failed,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("ETF 日K同步 TickFlow 失败 (%s), 改走免费源", e)
            tickflow_failed = True
            break
        # v0.3.91 (用户 m52225): 同指数分支 —— 分块失败不会抛异常, 必须看 failed_out
        # 才能熔断, 否则 18 个 ETF 分块各耗 ~126s 重试, 管道必被 1200s 上限取消。
        if chunk_failed and len(chunk_failed) >= len(chunk):
            consec_fail += 1
            if consec_fail >= 2:
                logger.warning(
                    "ETF 日K: 连续 %d 个分块全部失败, 数据源不可用, "
                    "提前中止剩余 %d 个分块并转免费源",
                    consec_fail, len(chunks) - i - 1,
                )
                kline_sync.mark_tickflow_daily_down()
                tickflow_failed = True
                break
            continue
        consec_fail = 0
        if raw.is_empty():
            continue

        total_rows += _persist_etf_frame(raw)
        logger.info("etf daily synced: %d/%d chunks, +%d rows", i + 1, len(chunks), raw.height)
        if on_chunk_done:
            on_chunk_done(i + 1, len(chunks))
        del raw
        gc.collect()
    if tickflow_failed:
        total_rows += _sync_free_daily(
            repo, symbols, asset_type="etf", asset_label="ETF",
            start_time=start_time, end_time=end_time,
            on_chunk_done=on_chunk_done, persist_frame=_persist_etf_frame,
        )
    repo.refresh_index_views()
    return total_rows


def _sync_free_daily(
    repo: KlineRepository,
    symbols: list[str],
    *,
    asset_type: str,
    asset_label: str,
    start_time: datetime,
    end_time: datetime,
    on_chunk_done: Callable[[int, int], None] | None,
    persist_frame: Callable[[pl.DataFrame], int],
) -> int:
    """免费源(腾讯)兜底批量日K同步; 逐只取数, 只落成功的那几只。"""
    from app.services import free_daily

    if not symbols:
        return 0
    logger.warning("%s 日K同步回退免费源(腾讯), 共 %d 只", asset_label, len(symbols))
    total = 0
    batch: list[pl.DataFrame] = []

    def _flush() -> int:
        if not batch:
            return 0
        try:
            frame = pl.concat(batch, how="diagonal_relaxed")
        except Exception as e:  # noqa: BLE001
            logger.warning("%s 免费源批次合并失败: %s", asset_label, e)
            batch.clear()
            return 0
        batch.clear()
        return persist_frame(frame)

    for frame in free_daily.iter_free_daily_frames(
        symbols, start_time=start_time, end_time=end_time,
        data_dir=repo.store.data_dir, on_chunk_done=on_chunk_done,
    ):
        if frame.is_empty():
            continue
        batch.append(frame)
        if len(batch) >= 200:
            total += _flush()
            gc.collect()
    total += _flush()
    repo.refresh_index_views()
    logger.info("%s 免费源兜底同步完成: +%d 行", asset_label, total)
    return total
