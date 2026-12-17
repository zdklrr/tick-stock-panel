"""归一化: 已作废 (expired) 的订单不该留着成交痕迹。

`audit_board_queue_fills.py --apply` 早期版本只把 status 改成 expired, 没有清掉
`filled_at` / `fill_price` / `fees` / `board_basis`。前端「成交价」列读 fill_price,
于是同一行同时显示「已作废」和「15:51 成交 @12.03」。

口径: status == "expired" ⇒ filled_at / fill_price / fees / board_basis 一律 None。
幂等: 没有痕迹的订单不动, 也不写盘。

用法
----
    python scripts/normalize_expired_orders.py --data-dir <DATA_DIR>
    python scripts/normalize_expired_orders.py --data-dir <DATA_DIR> --apply
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TRACE_KEYS = ("filled_at", "fill_price", "fees", "board_basis")


def _orders(data_dir: Path) -> list[Path]:
    root = data_dir / "paper" / "accounts"
    if not root.exists():
        return []
    return sorted(root.glob("*/orders/order_*.json"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="清掉已作废订单上的成交痕迹")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    data_dir = Path(args.data_dir)
    if not data_dir.exists():
        print(f"data dir 不存在: {data_dir}")
        return 2

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    hits: list[tuple[Path, dict]] = []
    for path in _orders(data_dir):
        try:
            order = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(order, dict) or order.get("status") != "expired":
            continue
        dirty = {k: order.get(k) for k in TRACE_KEYS if order.get(k) is not None}
        if dirty:
            hits.append((path, dirty))

    print(f"已作废但仍带成交痕迹的订单 {len(hits)} 张")
    per_acc: dict[str, int] = {}
    for path, _dirty in hits:
        per_acc[path.parents[1].name] = per_acc.get(path.parents[1].name, 0) + 1
    for name, n in sorted(per_acc.items(), key=lambda kv: -kv[1]):
        print(f"  {name:<22} {n:>3}")

    if not args.apply:
        if hits:
            print("dry-run: 未改动任何文件 (加 --apply 才会写盘)")
        return 0
    if not hits:
        return 0

    for path, _dirty in hits:
        order = json.loads(path.read_text(encoding="utf-8"))
        shutil.copy2(path, path.with_suffix(f".json.bak-{stamp}"))
        for key in TRACE_KEYS:
            order[key] = None
        path.write_text(json.dumps(order, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已清理 {len(hits)} 张 (备份后缀 .bak-{stamp})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
