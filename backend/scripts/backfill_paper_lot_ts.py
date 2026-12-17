"""给存量模拟盘持仓补上成交时刻 (v0.3.97, 用户 m03448)。

为什么需要一次性迁移:
  成交台账 `paper/accounts/<id>/fills.jsonl` 一直记录精确到微秒的 `ts`, 但
  物化缓存 `positions.json` 的批次长期只存 `date`。v0.3.97 已让重放保留 `ts`,
  可是存量文件不会自己变 —— 不跑这个脚本, 界面上这些仓位还是只能显示到日。

安全边界:
  - 只处理「lots 里确实存在无 ts 批次」的账户, 已完整的原样跳过 (幂等);
  - 台账为空 / 台账读不出来 的账户一律跳过, 绝不拿空台账去覆盖持仓
    (否则一次误跑就把仓位清空了);
  - 重放前后对比 (qty, avg_cost, 批次数), 不一致就放弃该账户并报告差异;
  - `--apply` 才写盘, 默认 dry-run; 写盘前把原文件备份成 `positions.json.bak-<时间戳>`。

用法:
  python scripts/backfill_paper_lot_ts.py --data-dir <DATA_DIR>            # 体检
  python scripts/backfill_paper_lot_ts.py --data-dir <DATA_DIR> --apply     # 落盘
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path


def _accounts(data_dir: Path) -> list[Path]:
    base = data_dir / "paper" / "accounts"
    if not base.is_dir():
        return []
    return sorted(p for p in base.iterdir() if p.is_dir())


def _missing_ts(positions: dict) -> list[str]:
    out: list[str] = []
    for symbol, pos in (positions or {}).items():
        for lot in pos.get("lots") or ():
            if float(lot.get("qty") or 0) > 0 and not str(lot.get("ts") or "").strip():
                out.append(symbol)
                break
    return out


def _shape(positions: dict) -> tuple[int, float, int]:
    qty = sum(int(p.get("qty") or 0) for p in (positions or {}).values())
    cost = round(sum(float(p.get("avg_cost") or 0.0) for p in (positions or {}).values()), 6)
    lots = sum(len(p.get("lots") or ()) for p in (positions or {}).values())
    return qty, cost, lots


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", required=True, help="TSP 的 DATA_DIR (含 paper/accounts)")
    ap.add_argument("--apply", action="store_true", help="真写盘, 默认只体检")
    args = ap.parse_args()

    data_dir = Path(args.data_dir)
    if not data_dir.is_dir():
        print(f"数据目录不存在: {data_dir}")
        return 2

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.strategy import paper  # 需要 sys.path 先就位才能 import app

    stamp = time.strftime("%Y%m%d-%H%M%S")
    fixed = skipped = failed = 0

    for acc_dir in _accounts(data_dir):
        account_id = acc_dir.name
        pos_path = acc_dir / "positions.json"
        fills_path = acc_dir / "fills.jsonl"
        if not pos_path.is_file():
            continue
        try:
            positions = json.loads(pos_path.read_text(encoding="utf-8")).get("positions") or {}
        except Exception as exc:  # noqa: BLE001 — 单个账户坏了不阻断其余账户
            print(f"SKIP {account_id}: positions.json 读不出来 ({exc})")
            skipped += 1
            continue

        gaps = _missing_ts(positions)
        if not gaps:
            skipped += 1
            continue
        if not fills_path.is_file() or fills_path.stat().st_size == 0:
            print(f"SKIP {account_id}: 有 {len(gaps)} 只缺 ts, 但台账为空 — 不敢覆盖")
            skipped += 1
            continue

        before = _shape(positions)
        try:
            rebuilt, _cash = paper.replay_positions(data_dir, account_id=account_id)
        except Exception as exc:  # noqa: BLE001
            print(f"FAIL {account_id}: 重放台账失败 ({exc})")
            failed += 1
            continue
        after = _shape(rebuilt)
        if before != after:
            print(f"FAIL {account_id}: 重放前后不一致 持仓(qty,cost,lots) {before} -> {after}, 未写入")
            failed += 1
            continue

        print(f"{'FIX ' if args.apply else 'DRY '}{account_id}: {len(gaps)} 只缺 ts, "
              f"批次 {after[2]} 个, 总股数 {after[0]}")
        if not args.apply:
            fixed += 1
            continue

        today = paper.cn_today().isoformat()
        for pos in rebuilt.values():
            # 与 _materialize 同口径: available_qty 按今天重算 T+1 可卖数
            pos["available_qty"] = paper._available_of(pos, today)
        shutil.copy2(pos_path, pos_path.with_name(f"positions.json.bak-{stamp}"))
        paper.atomic_write_text(
            pos_path,
            json.dumps({"updated_at": paper._now_iso(), "positions": rebuilt},
                       ensure_ascii=False, indent=2),
        )
        fixed += 1

    print(f"\n合计: {'已修' if args.apply else '待修'} {fixed} 个账户, 跳过 {skipped}, 失败 {failed}")
    if not args.apply and fixed:
        print("(dry-run, 加 --apply 才写盘)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
