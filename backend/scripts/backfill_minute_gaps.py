"""分钟K缺口回填 (v0.3.100)。

背景 (用户 m05435「为啥会都缺少分钟线, 需要能及时更新」):
盘后 Step 2.5 过去是从本地最新分钟K追尾增量 —— 收盘后最新时间就是 15:00,
追尾窗口为空, 于是当日更早的缺口永远补不上。盘中服务每轮又要十几分钟,
分区里只留下上午/下午零星快照 (2026-12-09 实测 09:30-13:00 整段缺失)。

本脚本复用 `minute_gaps.recent_gap_targets` 的同一套判据, 把「该有而没有」的
(symbol, 交易日) 逐日算出来, 再按连续日期合并成区间一次性补拉 (只写缺失键,
幂等)。默认 dry-run, 只打印计划; `--apply` 才真正拉取写盘。

用法:
    python scripts/backfill_minute_gaps.py --data-dir <DATA_DIR>
    python scripts/backfill_minute_gaps.py --data-dir <DATA_DIR> --days 20 --apply
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

# 合并后的单次区间上限 (自然日)。sina 单次 datalen 上限 1023 根 ≈ 4.3 个交易日,
# 拉太宽会让首日被截断成尾部几根 —— 实测 6 个交易日会要求 1428 根。
MAX_SPAN_DAYS = 3


def _universe(repo) -> list[str]:
    """全市场股票标的 (排除 ETF/指数, 分钟表不同)。"""
    try:
        symbols = repo.get_instruments()["symbol"].to_list()
    except Exception as e:  # noqa: BLE001
        print(f"读取维表失败, 回退到分钟分区内的标的: {e}")
        symbols = []
    etf = repo.get_etf_symbol_set()
    out = [s for s in symbols if s not in etf]
    if out:
        return out
    # 维表不可用时用已有分区并集兜底, 保证仍能补真实有数据的标的。
    import polars as pl

    minute_dir = repo.store.data_dir / "kline_minute"
    seen: set[str] = set()
    for part in minute_dir.glob("date=*/part.parquet"):
        seen.update(pl.read_parquet(part, columns=["symbol"])["symbol"].unique().to_list())
    return sorted(seen)


def _merge_windows(targets: dict[str, list[str]]) -> list[tuple[str, str, list[str]]]:
    """按连续日期 + 同一批标的合并成补拉区间。"""
    windows: list[tuple[str, str, list[str]]] = []
    for day_key in sorted(targets):
        group = targets[day_key]
        if not group:
            continue
        if windows:
            first, _last, prev = windows[-1]
            same_set = len(prev) == len(group) and set(prev) == set(group)
            span = (date.fromisoformat(day_key) - date.fromisoformat(first)).days
            if same_set and span <= MAX_SPAN_DAYS:
                windows[-1] = (first, day_key, prev)
                continue
        windows.append((day_key, day_key, list(group)))
    return windows


def _print_plan(targets: dict[str, list[str]]) -> None:
    total = sum(len(v) for v in targets.values())
    print(f"缺口: {len(targets)} 个交易日, 合计 {total} 个标的日")
    for day_key in sorted(targets):
        print(f"  {day_key}: {len(targets[day_key])} 只")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="分钟K缺口回填")
    ap.add_argument("--data-dir", required=True, help="数据根目录 (含 kline_minute/kline_daily)")
    ap.add_argument("--days", type=int, default=20, help="体检窗口: 最近多少个交易日 (默认 20)")
    ap.add_argument("--apply", action="store_true", help="真正拉取写盘 (默认只打印计划)")
    ap.add_argument("--limit", type=int, default=200_000, help="单日最大缺口标的数")
    ap.add_argument(
        "--depth", type=int, default=None,
        help="源可回溯的交易日数 (默认取 provider 的 minute_history_days); "
             "传 0 表示不裁剪, 指定日期以外都尝试",
    )
    args = ap.parse_args(argv)

    data_dir = Path(args.data_dir).resolve()
    minute_dir = data_dir / "kline_minute"
    if not minute_dir.exists():
        print(f"分钟目录不存在: {minute_dir}")
        return 2

    # 必须在 import app.config 之前固定数据根: preferences.json 落在
    # <data_dir>/user_data 下, 分钟数据源就存在那里。否则脚本会读到源码树里
    # 的开发配置 (minute_data_provider=tickflow), 一路静默回退到 TickFlow 拿到
    # 0 根, 看上去像「缺口补不出来」。
    os.environ["DATA_DIR"] = str(data_dir)

    import polars as pl  # noqa: F401 — 供 _universe 兜底路径使用

    from app.market_time import cn_now, cn_today
    from app.services import kline_sync, minute_gaps, preferences
    from app.tickflow.policy import detect_capabilities
    from app.tickflow.repository import DataStore, KlineRepository

    repo = KlineRepository(DataStore(data_dir))
    universe = _universe(repo)
    provider = preferences.get_minute_data_provider()
    print(f"数据根: {data_dir}")
    print(f"分钟源: {provider}; 标的池: {len(universe)} 只; "
          f"分钟分区: {len(list(minute_dir.glob('date=*')))} 个")
    if provider == "tickflow":
        print("提示: 当前分钟源是 TickFlow (需 API Key); 若没 Key 补拉会拿到 0 根。")

    now = cn_now()
    today = cn_today()
    # 源只能「从现在往回数 N 根」: 深度外的日期物理上拿不到数据。默认按
    # provider 声明的 minute_history_days 裁剪, 避免脚本对着注定失败的日期
    # 空跑几百秒 (实测 sina 深度 4, 11-26/11-27 早已超出)。
    depth = args.depth
    if depth is None:
        prov_obj, fb, _err = kline_sync._resolve_minute_provider(provider)
        depth = None if (fb or prov_obj is None) else getattr(prov_obj, "minute_history_days", None)
    if depth == 0:
        depth = None
    if depth is not None:
        print(f"源深度: {depth} 个交易日 (更早的日期不参与补拉)")
    targets = minute_gaps.recent_gap_targets(
        minute_dir, today=today, now_hm=(now.hour, now.minute),
        days=args.days, universe=universe,
        daily_dir=data_dir / "kline_daily", limit=args.limit,
        source_depth_days=depth,
    )
    _print_plan(targets)
    if not targets:
        print("最近窗口已完整, 无需补拉")
        return 0
    windows = _merge_windows(targets)
    print(f"合并后补拉区间: {len(windows)} 段")
    if not args.apply:
        print("(dry-run) 加 --apply 才会真正拉取写盘")
        return 0

    capset = detect_capabilities()
    written = 0
    failed: list[str] = []
    for i, (first, last, group) in enumerate(windows, 1):
        span = first if first == last else f"{first}~{last}"
        t0 = time.perf_counter()
        try:
            n = kline_sync.sync_and_persist_minute(
                group, repo, capset,
                repair_date=date.fromisoformat(first),
                repair_end=date.fromisoformat(last) if last != first else None,
                asset_type="stock",
            )
        except Exception as e:  # noqa: BLE001 — 单段失败继续下一段
            print(f"[{i}/{len(windows)}] {span} 失败: {e}")
            failed.append(span)
            continue
        written += n
        print(f"[{i}/{len(windows)}] {span} {len(group)} 只 -> 新增 {n} 根, "
              f"{time.perf_counter() - t0:.1f}s")

    print(f"完成: 写入 {written} 根" + (f"; 失败段 {failed}" if failed else ""))

    # 复查: 同一套判据再算一次, 报告还剩多少缺口。
    after = minute_gaps.recent_gap_targets(
        minute_dir, today=today, now_hm=(now.hour, now.minute),
        days=args.days, universe=universe,
        daily_dir=data_dir / "kline_daily", limit=args.limit,
        source_depth_days=depth,
    )
    print(f"复查剩余缺口: {len(after)} 个交易日, "
          f"{sum(len(v) for v in after.values())} 个标的日")
    for day_key in sorted(after):
        print(f"  {day_key}: {len(after[day_key])} 只")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
