"""审计/订正「挂单后一路封死却按板价成交」的历史排板单 (v0.3.99, 用户 m04935)。

背景
----
v0.3.98 及以前, 涨停/跌停排队单的开板判据是 `_board_opened(bar, side, limit_price)`
—— 只看**当日日线** `low < 涨停价`（买单）。这等于「全天任何时点开过板都算我们排到
了」: 14:27 才挂的涨停买单, 只要当天早盘探过一次板下, 收盘就按板价成交, 而挂单之后
其实一路一字封死。用户看到的正是这个:「怎么每次涨停板排队买的, 收盘了还能成交」。

v0.3.99 起判据带上挂单时刻, 用分钟线只看 `board_queued_at` 之后有没有开过板; 分钟线
不足以判定(分区没跑到 14:55)时退回日线口径, 不误杀。

本脚本只做**历史盘点**, 默认 dry-run:
    python scripts/audit_board_queue_fills.py --data-dir <DATA_DIR>
    python scripts/audit_board_queue_fills.py --data-dir <DATA_DIR> --apply

`--apply` 会把被误成交的排板单改回 expired 并删掉对应台账行、重放持仓缓存。这会改变
账户的历史收益与净值, 所以默认只报数; 真要用必须自己加 --apply 并确认备份。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import date, datetime, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

MINUTE_FULL_UNTIL = time(14, 55)


def _accounts(data_dir: Path) -> list[Path]:
    root = data_dir / "paper" / "accounts"
    if not root.exists():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir())


def _load_orders(acc: Path) -> list[tuple[Path, dict]]:
    out: list[tuple[Path, dict]] = []
    folder = acc / "orders"
    if not folder.exists():
        return out
    for path in sorted(folder.glob("*.json")):
        try:
            order = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(order, dict):
            out.append((path, order))
    return out


def _load_fills(acc: Path) -> list[dict]:
    path = acc / "fills.jsonl"
    if not path.exists():
        return []
    rows: list[dict] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


_FRAME_CACHE: dict[tuple[str, str], object] = {}


def _minute_frame(data_dir: Path, asset_type: str, day: str):
    """按 (表, 日期) 缓存分钟分区。

    一个分区 100 万+ 行, 逐单重复读会在几百单上把内存打爆 (实测 OutOfMemory);
    这里只读一次, 并在读入时就窄化到 symbol/datetime/high/low 四列。
    """
    key = (asset_type, day)
    if key in _FRAME_CACHE:
        return _FRAME_CACHE[key]
    import polars as pl

    sub = "kline_etf_minute" if asset_type == "etf" else "kline_minute"
    path = data_dir / sub / f"date={day}" / "part.parquet"
    frame = None
    if path.exists():
        try:
            frame = pl.read_parquet(path, columns=["symbol", "datetime", "high", "low"])
        except Exception as e:  # noqa: BLE001 - 分钟表 schema 变体多
            print(f"  ! 读分钟分区失败 {path}: {e}")
    _FRAME_CACHE[key] = frame
    return frame


def _sealed_after(
    data_dir: Path, symbol: str, asset_type: str, day: str, side: str, limit_price: float,
    queued_at: str, daily: tuple[float, float] | None = None,
) -> tuple[bool, str] | None:
    """挂单之后是否**从未**开过板 → (是否应作废, 判据说明)。None = 完全无法判定。

    v0.3.102 (用户 m08613) 起与 `paper._board_opened` 同口径: 分钟线只能证明
    「挂单之后确实开过板」这一件事。分钟分区缺失/没跑满时, 日线 `low < 涨停价`
    只说明**当天**开过板, 说不出是什么时刻 —— 拿它给成交背书就是 2026-12-10
    那批「收盘后 15:51 成交」（挂单前 09:3x 的下跌被当成挂单后开板）。
    这类一律按「无法确认 → 应作废」处理 (v0.3.102 的 `daily_unconfirmed`)。

    v0.3.103 (用户 m08613 复核): 判据非对称。半截分区里已经看到开板 = 排到队的直接
    证据, 必须认 (返回 False 表示不该作废); 只有「分区没跑满且看不到开板」才算无法
    确认。v0.3.102 把「没跑满 14:55」一律当 None, 于是把 5 张真实成交的单误作废了。
    """
    clock = str(queued_at or "")[11:19]
    if len(clock) != 8:
        return None
    df = _minute_frame(data_dir, asset_type, day)
    minutes_missing = True
    if df is not None and not df.is_empty():
        sub = df.filter(df["symbol"] == symbol).drop_nulls(subset=["datetime"])
        last = sub["datetime"].max() if not sub.is_empty() else None
        hh, mm, ss = (int(x) for x in clock.split(":"))
        since = datetime.combine(date.fromisoformat(day), time(hh, mm, ss))
        after = sub.filter(sub["datetime"] >= since)
        if not after.is_empty():
            if side == "buy":
                low = after["low"].min()
                opened = low is not None and float(low) < float(limit_price) - 1e-6
            else:
                high = after["high"].max()
                opened = high is not None and float(high) > float(limit_price) + 1e-6
            if opened:
                return False, ""  # 已写出的分钟里就有开板 → 成交合理
            if last is not None and last.time() >= MINUTE_FULL_UNTIL:
                minutes_missing = False
                return True, "分钟线: 挂单后一路封死到收盘"
    if daily is None:
        return None
    low, high = daily
    pierced = (low < float(limit_price) - 1e-3) if side == "buy" else (high > float(limit_price) + 1e-3)
    if minutes_missing and pierced:
        return True, "分钟线缺失, 日线只说当天开过板, 无法确认挂单后开板"
    if not pierced:
        return True, "日线显示全天封死"
    return True, "分钟线缺失且日线开过板, 无法确认挂单后开板"


_DAILY_CACHE: dict[str, object] = {}


def _daily_frame(data_dir: Path, day: str):
    """当日日线 (symbol/open/high/low/close), 按日期缓存。"""
    if day in _DAILY_CACHE:
        return _DAILY_CACHE[day]
    from app.parquet import scan_daily_parquet

    part = data_dir / "kline_daily" / f"date={day}"
    frame = None
    if part.exists() and any(part.glob("*.parquet")):
        try:
            frame = scan_daily_parquet(str(part / "*.parquet")).select(
                ["symbol", "open", "high", "low", "close"]
            ).collect()
        except Exception as e:  # noqa: BLE001 - 日线 schema 变体多
            print(f"  ! 读日线分区失败 {part}: {e}")
    _DAILY_CACHE[day] = frame
    return frame


def _daily_range(data_dir: Path, symbol: str, day: str) -> tuple[float, float] | None:
    df = _daily_frame(data_dir, day)
    if df is None or df.is_empty():
        return None
    row = df.filter(df["symbol"] == symbol)
    if row.is_empty():
        return None
    return float(row["low"][0]), float(row["high"][0])


def _audit(data_dir: Path) -> dict:
    bad: list[dict] = []
    unknown = 0
    ok = 0
    total = 0
    for acc in _accounts(data_dir):
        fills = {str(f.get("order_id") or ""): f for f in _load_fills(acc)}
        for path, order in _load_orders(acc):
            if order.get("board_filled") is not True:
                continue
            total += 1
            queued = str(order.get("board_queued_at") or order.get("created_at") or "")
            day = str(order.get("filled_at") or "")[:10] or queued[:10]
            limit = order.get("board_limit")
            if limit is None:
                limit = order.get("fill_price")
            if not queued or limit is None or not day:
                unknown += 1
                continue
            side = str(order.get("side") or "buy")
            # 成交价已离开板价 = 盘中炸板按实时价成交, 这本身就是「挂单后开过板」
            # 的直接证据 (v0.3.101 的 basis=intraday 单就是这类)。不能因为当日
            # 日线一字封死 (尾盘又封回去) 就把真实成交判成误判。
            fill_price = order.get("fill_price")
            if fill_price is not None:
                px = float(fill_price)
                lim = float(limit)
                off_board = px < lim - 1e-6 if side == "buy" else px > lim + 1e-6
                if off_board:
                    ok += 1
                    continue
            sealed = _sealed_after(
                data_dir, str(order.get("symbol") or ""),
                str(order.get("asset_type") or "stock"), day,
                side, float(limit), queued,
                daily=_daily_range(data_dir, str(order.get("symbol") or ""), day),
            )
            if sealed is None:
                unknown += 1
                continue
            sealed, why = sealed
            if not sealed:
                ok += 1
                continue
            fill = fills.get(str(order.get("id") or "")) or {}
            bad.append(
                {
                    "account": acc.name,
                    "order_path": str(path),
                    "order_id": str(order.get("id") or ""),
                    "symbol": str(order.get("symbol") or ""),
                    "side": str(order.get("side") or ""),
                    "queued_at": queued,
                    "filled_at": str(order.get("filled_at") or ""),
                    "limit": float(limit),
                    "fill_qty": fill.get("qty"),
                    "fill_price": fill.get("price"),
                    "fill_date": fill.get("date"),
                    "has_fill_row": bool(fill),
                    "why": why,
                }
            )
    return {"total": total, "bad": bad, "ok": ok, "unknown": unknown}


def _apply(data_dir: Path, bad: list[dict], stamp: str) -> None:
    by_acc: dict[str, list[dict]] = {}
    for row in bad:
        by_acc.setdefault(row["account"], []).append(row)
    for acc_name, rows in by_acc.items():
        acc = data_dir / "paper" / "accounts" / acc_name
        order_ids = {r["order_id"] for r in rows}
        for path in (acc / "orders").glob("*.json"):
            try:
                order = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(order, dict) or str(order.get("id") or "") not in order_ids:
                continue
            shutil.copy2(path, path.with_suffix(f".json.bak-{stamp}"))
            order["status"] = "expired"
            order["reason"] = (
                str(order.get("reason") or "")
                + "; v0.3.102 复核: 挂单后一直封死到收盘 (或分钟线缺失无法确认开板), "
                "原按板价成交属误判, 已作废"
            )
            order["board_filled"] = False
            # 作废单不能留着成交痕迹: 前端「成交价」列读 fill_price, 详情读 filled_at,
            # 留着会让界面同时显示「已作废」和「15:51 成交 @12.03」。
            order["filled_at"] = None
            order["fill_price"] = None
            order["fees"] = None
            order["board_basis"] = None
            path.write_text(
                json.dumps(order, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        fills_path = acc / "fills.jsonl"
        if fills_path.exists():
            shutil.copy2(fills_path, fills_path.with_suffix(f".jsonl.bak-{stamp}"))
            kept, dropped = [], 0
            with fills_path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        row = json.loads(s)
                    except ValueError:
                        kept.append(s)
                        continue
                    if str(row.get("order_id") or "") in order_ids and row.get("kind") == "fill":
                        dropped += 1
                        continue
                    kept.append(s)
            fills_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
            print(f"  {acc_name}: 删除台账行 {dropped}")
        _replay(data_dir, acc_name, rows, stamp)
    print(f"  已处理 {len(by_acc)} 个账户")


def _replay(data_dir: Path, acc_name: str, rows: list[dict], stamp: str) -> None:
    """删台账行之后重放持仓/现金, 并按 as-of 台账重算受影响日期的净值行。

    不重放的话 positions.json 里还留着这些「买进来又从没卖完」的持仓,
    净值会继续虚高 —— 订正必须一路走到净值。
    """
    from app.strategy import paper

    acc = data_dir / "paper" / "accounts" / acc_name
    for name in ("positions.json",):
        p = acc / name
        if p.exists():
            shutil.copy2(p, p.with_suffix(f".json.bak-{stamp}"))
    nav_p = acc / "nav" / "daily.jsonl"
    if nav_p.exists():
        shutil.copy2(nav_p, nav_p.with_suffix(f".jsonl.bak-{stamp}"))
    try:
        positions = paper.rebuild_positions(data_dir, acc_name)
        account = paper.get_account(data_dir, acc_name) or {}
        cash = float(account.get("cash") or 0.0)
    except Exception as e:  # noqa: BLE001 - 单账户失败不阻断其它账户
        print(f"  ! {acc_name} 持仓重放失败: {e}")
        return
    days = sorted({str(r["filled_at"])[:10] for r in rows if r.get("filled_at")})
    nav_out = {"changed": 0}
    if days:
        try:
            nav_out = paper.recompute_nav_days(data_dir, days, acc_name)
        except Exception as e:  # noqa: BLE001 - 净值重算失败不影响持仓正确性
            print(f"  ! {acc_name} 净值重算失败: {e}")
    print(
        f"  {acc_name}: 重放后 现金 {cash:.2f} / 持仓 {len(positions)} 只; "
        f"净值重算 {nav_out['changed']} 天"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="审计挂单后未开板却成交的排板单")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    data_dir = Path(args.data_dir)
    if not data_dir.exists():
        print(f"data dir 不存在: {data_dir}")
        return 2
    res = _audit(data_dir)
    print(
        f"排板成交 {res['total']} 笔: 挂单后确实开过板(合理) {res['ok']}, "
        f"应作废 {len(res['bad'])}, 完全无法判定 {res['unknown']}"
    )
    for row in res["bad"][:40]:
        print(
            f"  {row['account']:<22} {row['symbol']:<10} {row['side']} "
            f"queued={row['queued_at'][:19]} filled={row['filled_at'][:19]} "
            f"limit={row['limit']:.2f} qty={row['fill_qty']} px={row['fill_price']}"
            f"  | {row['why']}"
        )
    if len(res["bad"]) > 40:
        print(f"  … 其余 {len(res['bad']) - 40} 笔省略")
    if args.apply and res["bad"]:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        _apply(data_dir, res["bad"], stamp)
    elif res["bad"]:
        print("dry-run: 未改动任何文件 (加 --apply 才会订正历史)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
