"""把日K分区里的裸代码改写成唯一带后缀写法 (v0.3.93)。

背景: `index_daily_free` 历史上用裸码 `510300` 写 ETF 日K (为了对齐
`market_timing.SYMBOL_CANDIDATES`), TickFlow / 日K修补写的是 `510300.SH`。
两种写法并存导致:

1. 320 个分区只有一根裸码 `510300` 的行 (择时回补的副产品);
2. 23 个分区里同一只 ETF 有两行 (裸码 + 后缀, 数值常常完全相同);
3. `repair_integrity_issues` 的 required 里是裸码、返回帧里是后缀,
   于是抛 `2026-12-04 缺少修补股票: 510300`。

脚本按维表 (instruments_etf / instruments_index / instruments) 建立
「裸代码 → 唯一带后缀」映射, 逐分区改写并去重。重复行保留带后缀那条。

用法::

    python scripts/normalize_symbol_forms.py --data-dir <DATA_DIR>            # 只报告
    python scripts/normalize_symbol_forms.py --data-dir <DATA_DIR> --apply    # 真写

写前把原分区复制到 `<DATA_DIR>/user_data/symbol_form_backup/<table>/<date>/`,
重复执行是幂等的 (没有裸码就不再动分区)。
"""
from __future__ import annotations

import argparse
import shutil
import sys
from datetime import date
from pathlib import Path

import polars as pl

BACKUP_DIRNAME = "symbol_form_backup"
TABLES = (
    ("kline_etf_daily", "instruments_etf"),
    ("kline_etf_enriched", "instruments_etf"),
    ("kline_index_daily", "instruments_index"),
    ("kline_index_enriched", "instruments_index"),
    ("kline_daily", "instruments"),
    ("kline_daily_enriched", "instruments"),
)


def _instruments(data_dir: Path, name: str) -> pl.DataFrame | None:
    path = data_dir / name / f"{name}.parquet"
    if not path.exists():
        return None
    try:
        return pl.read_parquet(path)
    except Exception:  # noqa: BLE001 - 维表损坏时跳过该表
        return None


def canonical_map(data_dir: Path) -> dict[str, str]:
    """裸代码 → 带后缀写法; 只保留唯一匹配 (多义的不动)。"""
    forms: dict[str, set[str]] = {}
    for name in ("instruments", "instruments_etf", "instruments_index", "instruments_ext"):
        frame = _instruments(data_dir, name)
        if frame is None or "symbol" not in frame.columns:
            continue
        for symbol in frame["symbol"].to_list():
            if not symbol or "." not in symbol:
                continue
            forms.setdefault(symbol.partition(".")[0], set()).add(symbol)
    return {code: next(iter(items)) for code, items in forms.items() if len(items) == 1}


def _normalize_partition(part: Path, mapping: dict[str, str]) -> tuple[pl.DataFrame, int, int] | None:
    """返回 (改写后的帧, 改写行数, 删除的重复行数); 无需改动时返回 None。"""
    paths = sorted(part.glob("*.parquet"))
    if not paths:
        return None
    frame = pl.concat([pl.read_parquet(p) for p in paths], how="diagonal_relaxed")
    if "symbol" not in frame.columns or frame.is_empty():
        return None
    symbols = frame["symbol"].cast(pl.String)
    bare = symbols.filter(~symbols.str.contains(".", literal=True))
    targets = [s for s in bare.unique().to_list() if s in mapping]
    if not targets:
        return None
    rewritten = frame.with_columns(
        pl.col("symbol").cast(pl.String).replace_strict(mapping, default=pl.col("symbol")).alias("symbol")
    )
    # 同一 (symbol, date) 两行时, 原写法带后缀的那条更可信 (它有 TickFlow 的完整字段)。
    rewritten = rewritten.with_columns(
        pl.when(frame["symbol"].cast(pl.String).str.contains(".", literal=True))
          .then(pl.lit(0)).otherwise(pl.lit(1)).alias("__priority")
    )
    dedup_keys = ["symbol", "date"] if "date" in rewritten.columns else ["symbol"]
    deduped = (rewritten.sort("__priority").unique(subset=dedup_keys, keep="first")
               .drop("__priority").sort(["symbol", *dedup_keys[1:]]))
    return deduped, len(targets), frame.height - deduped.height


def migrate(data_dir: Path, *, apply: bool) -> int:
    mapping = canonical_map(data_dir)
    if not mapping:
        print("维表里没有可用的带后缀写法, 无法建立映射")
        return 2
    print(f"映射 {len(mapping)} 条, 例如: "
          + ", ".join(f"{k}->{v}" for k, v in sorted(mapping.items())[:5]))

    total_parts = total_rows = total_dropped = 0
    for table, instrument_table in TABLES:
        table_dir = data_dir / table
        if not table_dir.exists():
            continue
        parts = sorted(p for p in table_dir.glob("date=*") if p.is_dir())
        touched = rows = dropped = 0
        for part in parts:
            result = _normalize_partition(part, mapping)
            if result is None:
                continue
            frame, changed, dups = result
            touched += 1
            rows += changed
            dropped += dups
            if apply:
                backup = data_dir / "user_data" / BACKUP_DIRNAME / table / part.name
                if not backup.exists():
                    backup.mkdir(parents=True, exist_ok=True)
                    for path in part.glob("*.parquet"):
                        shutil.copy2(path, backup / path.name)
                out = part / "part.parquet"
                tmp = out.with_suffix(".parquet.tmp")
                frame.write_parquet(tmp)
                tmp.replace(out)
                for path in part.glob("*.parquet"):
                    if path != out:
                        path.unlink()
        if touched:
            print(f"{table}: {touched}/{len(parts)} 个分区, 改写 {rows} 个代码, 去重 {dropped} 行"
                  + ("" if apply else " (未写入, 加 --apply 执行)"))
        total_parts += touched
        total_rows += rows
        total_dropped += dropped
    print(f"合计: {total_parts} 个分区, 改写 {total_rows} 行, 去重 {total_dropped} 行")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--apply", action="store_true", help="真正写盘 (默认只报告)")
    args = parser.parse_args(argv)
    root = args.data_dir.expanduser().resolve()
    if not root.exists():
        print(f"数据目录不存在: {root}")
        return 2
    return migrate(root, apply=args.apply)


if __name__ == "__main__":
    sys.exit(main())
