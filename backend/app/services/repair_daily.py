"""日K修补入口。

自检异常按资产、日期和股票精确修补, 复用数据源取数、仓库与正式指标计算。
旧的手动日期范围回补保持调用盘后管道, 不改变其同步范围和行为。
"""
from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from app.market_time import CN_TZ, cn_today
from app.tickflow.capabilities import CapabilitySet
from app.tickflow.repository import KlineRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DailyRepairTarget:
    asset_type: str
    day: date
    # None 表示无法定位股票, 仅回补这一日的整类日K。
    symbols: tuple[str, ...] | None


def plan_daily_repair(issues) -> list[DailyRepairTarget]:
    from app.services.data_integrity import TABLE_FAMILY

    grouped = {}
    for issue in issues:
        # sparse = 标的覆盖不全, 要整体回拉, 不能按「接管当日全部符号」改写
        # (replace_daily_rows 要求 symbols == received | removals, 补齐天然不满足)。
        if issue.kind in {"unconfirmed", "recompute", "sparse"}:
            continue
        key = TABLE_FAMILY[issue.table], issue.day
        symbols = set(issue.symbols) if issue.symbols else None
        previous = grouped.get(key, set())
        grouped[key] = previous | symbols if previous is not None and symbols is not None else None
    return [DailyRepairTarget(asset, day, tuple(sorted(symbols)) if symbols is not None else None)
            for (asset, day), symbols in sorted(grouped.items())]


def plan_sparse_backfill(issues) -> dict[str, set[date]]:
    """sparse 异常 → 每类资产要整体回拉的日期集合 (按族聚合, 取最早日为起点)。"""
    from app.services.data_integrity import TABLE_FAMILY

    grouped: dict[str, set[date]] = {}
    for issue in issues:
        if issue.kind != "sparse":
            continue
        grouped.setdefault(TABLE_FAMILY[issue.table], set()).add(issue.day)
    return grouped


def _canonical_symbol_map(data_dir, symbols, required) -> dict[str, str]:
    """裸代码 → 带后缀写法 (只在该代码有唯一带后缀写法时映射)。

    与 `kline_sync._normalize_bare_symbols` 同口径: 唯一匹配才补, 多义时保持原样。
    维表不可用时退回「本次修补涉及的符号集合」, 仍拿不到唯一写法就不映射。
    """
    from app.services import kline_sync

    index = kline_sync._instruments_symbol_index(data_dir) or {}
    candidates: dict[str, set[str]] = {}
    for symbol in list(symbols) + sorted(required):
        if not symbol or "." in symbol:
            continue
        forms = {m for m in index.get(symbol, []) if "." in m}
        if forms:
            candidates.setdefault(symbol, set()).update(forms)
    universe = {s for s in list(symbols) + sorted(required) if s and "." in s}
    for symbol in {s for s in list(symbols) + sorted(required) if s and "." not in s}:
        forms = {u for u in universe if u.partition(".")[0] == symbol}
        if len(forms) == 1:
            candidates.setdefault(symbol, set()).update(forms)
    return {code: next(iter(forms)) for code, forms in candidates.items() if len(forms) == 1}


def repair_integrity_issues(repo, capset, issues, *, backup_dir: Path, on_progress=None) -> dict:
    """精准修补编排: 所有源数据先暂存校验, 再写原始日K, 最后重算并发布依赖。

    普通同步/旧的手动范围回补仍调用原有管道。本入口只处理已经确认的异常,
    直接组合正式取数、仓库和指标函数, 不启动无关维表/分钟/除权/模拟盘流程。
    """
    import polars as pl

    from app.indicators.pipeline import recompute_daily_symbols
    from app.services import daily_health, data_integrity, kline_sync
    from app.tickflow.repository import daily_dirname

    root = Path(repo.store.data_dir)
    targets = plan_daily_repair(issues)
    staging = root / ".daily_repair_staging" / backup_dir.name
    removals = {}
    #: target → (本次接管的规范符号, 这些符号的裸代码)。写回阶段用。
    plans: dict[DailyRepairTarget, tuple[list[str], list[str]]] = {}

    def emit(stage, pct, message, *, stage_pct=0):
        if on_progress:
            on_progress(stage, pct, message, stage_pct=stage_pct)

    try:
        # 未完成全部取数和校验前, 正式日K/enriched 均保持原样。
        for i, target in enumerate(targets):
            label = daily_health.ASSET_LABELS[target.asset_type]
            repo.validate_daily_repair_target(target.asset_type, target.day)
            if target.symbols is None:
                symbols, required = repo.daily_repair_universe(target.asset_type, target.day)
            else:
                symbols, required = list(target.symbols), set(target.symbols)
            # 裸码/带后缀在分区里可能并存 (index_daily_free 写裸码, TickFlow 写带后缀),
            # 取数请求与写回统一成维表写法, 否则 required 与 frame 口径打架 (v0.3.93)。
            canonical = _canonical_symbol_map(root, symbols, required)
            request_symbols: list[str] = []
            requested = set()
            for symbol in symbols:
                full = canonical.get(symbol, symbol)
                if full not in requested:
                    requested.add(full)
                    request_symbols.append(full)
            required_forms = {canonical.get(symbol, symbol) for symbol in required}
            # required 为空 = 分区不可读/无法定位股票 (整日损坏), 这时不能按 required
            # 过滤, 否则所有返回帧都被滤掉, 又退化成「数据源未返回」。
            accept_forms = sorted(required_forms) or sorted(requested)
            emit("sync_daily", int(45 * i / max(len(targets), 1)),
                 f"获取 {target.day} {label}日K ({len(request_symbols)} 只)")

            def progress(cur, total, *args, target_day=target.day, target_index=i):
                emit("sync_daily", int(45 * target_index / max(len(targets), 1)),
                     f"获取 {target_day} 日K批次 {cur}/{total}", stage_pct=int(100 * cur / total) if total else 0)

            frames = []
            for incoming in kline_sync.iter_daily_frames(
                request_symbols, capset, start_time=datetime.combine(target.day, datetime.min.time(), tzinfo=CN_TZ),
                end_time=datetime.combine(target.day, datetime.max.time(), tzinfo=CN_TZ), asset_type=target.asset_type,
                on_chunk_done=progress,
            ):
                if incoming.is_empty():
                    continue
                if not {"symbol", "date"}.issubset(incoming.columns):
                    raise ValueError("数据源返回的日K缺少股票或日期字段")
                incoming = incoming.with_columns(pl.col("date").cast(pl.Date, strict=False), pl.col("symbol").cast(pl.String))
                if canonical:
                    incoming = incoming.with_columns(
                        pl.col("symbol").replace_strict(canonical, default=pl.col("symbol")).alias("symbol"))
                incoming = incoming.filter(
                    (pl.col("date") == target.day) & pl.col("symbol").is_in(accept_forms))
                if not incoming.is_empty():
                    if not data_integrity.invalid_daily_rows(incoming, target.day).is_empty():
                        raise ValueError(f"数据源返回的 {target.day} 日K仍异常, 未写入正式数据")
                    frames.append(incoming)
            frame = (pl.concat(frames, how="diagonal_relaxed").unique(subset=["symbol", "date"], keep="last")
                     if frames else pl.DataFrame(schema={"symbol": pl.String, "date": pl.Date}))
            missing = required_forms - set(frame["symbol"].to_list())
            confirmed = repo.daily_repair_nontrading_symbols(target.asset_type, target.day, sorted(missing))
            unresolved = missing - confirmed
            if unresolved or (frame.is_empty() and not confirmed):
                codes = ", ".join(sorted(unresolved)[:10])
                if not frames:
                    raise ValueError(f"数据源未返回 {target.day} 的修补日K ({codes}), "
                                     "且无法确认原记录为非交易记录。请核对日K数据源的历史覆盖和权限, 原数据保持不变")
                raise ValueError(f"{target.day} 缺少修补股票: {codes}, 原数据保持不变")
            removals[target] = sorted(confirmed)
            # 写回时按**裸代码**接管: 同一只 ETF 可能同时存在 `510300` 与
            # `510300.SH` 两行, 只按符号精确过滤会留下另一种写法的旧行。
            codes = sorted({form.partition(".")[0] for form in required if form})
            plans[target] = (sorted(required_forms), codes)
            part = staging / daily_dirname(target.asset_type) / f"date={target.day}"
            part.mkdir(parents=True, exist_ok=True)
            frame.write_parquet(part / "part.parquet")
            if not frame.is_empty() and data_integrity.inspect_daily_partition(staging, daily_dirname(target.asset_type), target.day):
                raise ValueError(f"数据源返回的 {target.day} 日K未通过复检, 未写入正式数据")

        for i, target in enumerate(targets):
            emit("sync_daily", 45 + int(10 * i / max(len(targets), 1)), f"写入已校验的 {target.day} 修补日K")
            table = daily_dirname(target.asset_type)
            frame = pl.read_parquet(staging / table / f"date={target.day}/part.parquet")
            # symbols 也必须是写回后的口径: received | removals == required_forms,
            # 传原始的裸码会让仓库判成「修补日K超出目标股票范围」。
            write_symbols = plans[target][0] if target.symbols is not None else None
            repo.replace_daily_rows(target.asset_type, target.day, frame,
                                    symbols=write_symbols,
                                    backup_dir=backup_dir / table / f"date={target.day}",
                                    remove_symbols=removals[target],
                                    symbol_codes=plans.get(target, (None, None))[1])
            if removals[target]:
                emit("sync_daily", 55, f"已备份并清理 {target.day} 的非交易遗留记录 ({len(removals[target])} 只)")
            remaining = data_integrity.inspect_daily_partition(root, table, target.day)
            if remaining is not None:
                raise ValueError(f"{target.day} 日K仍未通过校验, 未进入指标计算")
            daily_health.record_scan(root, [], assets=[target.asset_type], start=target.day, end=target.day)
            repo.refresh_view(table, str(root / table / "**/*.parquet"))

        # 每只股票各自的最早异常日起点; 只有无法定位的整日异常才扩大到整类资产。
        handled = {(data_integrity.TABLE_FAMILY[i.table], i.day.isoformat()) for i in issues}
        entries = [e for e in daily_health.snapshot(root)["entries"]
                   if (e["asset_type"], e["day"]) in handled]
        assets = {asset for asset, _ in handled}
        handled_days = {asset: {date.fromisoformat(day) for a, day in handled if a == asset}
                        for asset in assets}
        scopes = {}
        for entry in entries:
            if entry["asset_type"] not in assets or not entry.get("needs_enriched", True):
                continue
            key = entry["asset_type"], entry["symbol"]
            day = date.fromisoformat(entry["day"])
            scopes[key] = min(scopes.get(key, day), day)
        grouped = {}
        for (asset, symbol), start in scopes.items():
            full_start = scopes.get((asset, None))
            if symbol is not None and full_start is not None and start >= full_start:
                continue
            grouped.setdefault((asset, start), []).append(symbol)
        for (asset, start), symbols in sorted(grouped.items()):
            selected = None if None in symbols else sorted(symbols)
            emit("compute_enriched", 60, f"重算{daily_health.ASSET_LABELS[asset]} {start} 起的受影响指标")
            recompute_daily_symbols(repo, asset, start=start, symbols=selected,
                                    on_batch_done=lambda cur, total: emit("compute_enriched", 60 + int(30 * cur / total),
                                        f"受影响股票指标 {cur}/{total}", stage_pct=int(100 * cur / total)))
            daily_health.mark_enriched_ready(root, asset, start=start, symbols=selected,
                                             days=handled_days[asset])

        _refresh_repair_dependents(repo, entries, assets, emit)
        for asset in assets:
            # v0.3.90 (用户 m52225): 原来这里直接 min(entries...)，当 daily_health 里
            # 没有该类资产的待算条目时（健康状态被清空/刚重建）会
            # `ValueError: min() iterable argument is empty`，修好的日K反而写不进完成标记。
            # 用本次实际处理的最早日期兜底。
            days_of_asset = [date.fromisoformat(e["day"]) for e in entries if e["asset_type"] == asset]
            day = min(days_of_asset) if days_of_asset else min(handled_days[asset])
            daily_health.complete(root, asset, start=day, symbols=None, days=handled_days[asset])
        return {"repaired_partitions": len(targets)}
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def backfill_sparse_partitions(repo, capset, issues, *, on_progress=None) -> dict:
    """稀疏分区整体回拉: 从最早稀疏日起按全量标的重拉该类日K。

    `sparse` 的病因是「这一天只写到了个别标的」(典型: 免费择时源只写 1 只),
    修复语义是补齐其余标的。因此必须走全量同步 (`sync_and_persist_*_daily`),
    不能按当日实际出现的符号做精准替换 —— `replace_daily_rows` 要求
    `symbols == received | removals`, 补齐场景天然不满足。
    """
    from app.services import daily_health, data_integrity, index_sync
    from app.tickflow.repository import daily_dirname

    root = Path(repo.store.data_dir)
    grouped = plan_sparse_backfill(issues)
    if not grouped:
        return {"sparse_assets": 0, "sparse_days": 0}

    def emit(stage, pct, message, *, stage_pct=0):
        if on_progress:
            on_progress(stage, pct, message, stage_pct=stage_pct)

    today = cn_today()
    handled_days: dict[str, set[date]] = {}
    for i, (asset, days) in enumerate(sorted(grouped.items())):
        start = min(days)
        label = daily_health.ASSET_LABELS[asset]
        emit("sync_daily", int(45 * i / max(len(grouped), 1)),
             f"补齐{label} {start} 起的标的覆盖 ({len(days)} 个稀疏日)")
        start_dt = datetime.combine(start, datetime.min.time(), tzinfo=CN_TZ)
        end_dt = datetime.combine(today, datetime.max.time(), tzinfo=CN_TZ)
        if asset == "etf":
            index_sync.sync_and_persist_etf_daily(repo, capset, start_date=start_dt, end_date=end_dt)
        elif asset == "index":
            index_sync.sync_and_persist_index_daily(repo, capset, start_date=start_dt, end_date=end_dt)
        else:
            logger.warning("sparse backfill: 未支持的资产族 %s, 跳过 %s", asset, sorted(days))
            continue
        table = daily_dirname(asset)
        remaining = [d for d in sorted(days)
                     if data_integrity.inspect_daily_partition(root, table, d) is not None]
        handled_days[asset] = set(days) - set(remaining)
        # 只清掉本资产、本批稀疏日的待修状态。不用 record_scan: 它按日期区间把
        # 每条目的 needs_raw 置 False, 会把同一区间里其它还没修好的异常一起「确认」掉。
        if handled_days[asset]:
            daily_health.complete(root, asset, start=start, symbols=None, days=handled_days[asset])
        repo.refresh_view(table, str(root / table / "**/*.parquet"))
        if remaining:
            logger.warning(
                "sparse backfill: %s 仍有 %d 个稀疏日未补齐 (%s), 数据源可能未覆盖这些标的",
                label, len(remaining), "、".join(d.isoformat() for d in remaining[:10]),
            )
    return {"sparse_assets": len(handled_days),
            "sparse_days": sum(len(d) for d in handled_days.values())}


def _refresh_repair_dependents(repo, entries: list[dict], assets: set[str], emit) -> None:
    from app.services import strategy_cache
    from app.services.screener import ScreenerService

    root = Path(repo.store.data_dir)
    for asset in assets:
        repo.invalidate_enriched_asset(asset)
        ScreenerService.clear_history_cache(asset_type=asset)
    if "stock" in assets or "index" in assets:
        strategy_cache.clear_cache(root)
    if "index" in assets:
        repo.invalidate_enriched_asset("stock")
        repo.invalidate_enriched_asset("etf")
        ScreenerService.clear_history_cache()
    if "stock" in assets:
        _refresh_market_statistics(repo, min(date.fromisoformat(e["day"]) for e in entries if e["asset_type"] == "stock"), emit)


def _refresh_market_statistics(repo, start: date, emit) -> None:
    """已经存在的市场统计须跟随历史修正, 不受自动拉取开关影响。"""
    from app.services import market_mainline, regime_builder

    root = Path(repo.store.data_dir)
    end = repo.latest_enriched_date()
    if end is None:
        return
    if not regime_builder.load_regime_history(root).is_empty():
        emit("compute_regime", 92, "重算受影响日期的市场环境")
        rows = regime_builder.run_regime_batch(repo, start=start, end=end)
        regime_builder.replace_regime_range(root, start, end, rows)
        regime_builder.refresh_phase_labels(root, start=start)
    for kind in ("concept", "industry"):
        if not market_mainline.load_mainline_history(root, kind).is_empty():
            rows = market_mainline.compute_mainline_range(repo, root, start, end, kind=kind)
            market_mainline.replace_mainline_range(root, start, end, kind, rows)


def run_repair_daily(
    repo: KlineRepository,
    capset: CapabilitySet,
    start_date: date,
    end_date: date | None = None,
    on_progress: Callable | None = None,
    symbols: list[str] | None = None,
) -> dict:
    """修正 / 补全数据 — 复用盘后管道,日期范围由用户指定。

    通过 run_now(override_start_date=start_date) 把日K/除权/指数的拉取起点
    统一设为 start_date (到今天),其余流程与盘后管道完全一致。

    Args:
        repo:        数据仓库
        capset:      权限集
        start_date:  用户选定的起始日期
        end_date:    保留参数(目前盘后管道固定拉到今天, 此值未使用, 为接口兼容保留)
        on_progress: 进度回调
        symbols:     完整性自动修复传入的坏标的清单 (issue #514: 定向重拉,
                     不再全市场); 手动修正不传 = 全标的池。

    Returns:
        run_now() 的完整结果 dict。
    """
    today = cn_today()
    if start_date > today:
        return {"error": "起始日期不能晚于今天"}

    logger.info(
        "repair_daily: run pipeline with override_start_date=%s symbols=%s",
        start_date, f"{len(symbols)} targeted" if symbols else "universe",
    )

    from app.jobs.daily_pipeline import run_now
    return run_now(
        repo, capset, on_progress=on_progress,
        override_start_date=start_date, override_symbols=symbols,
    )
