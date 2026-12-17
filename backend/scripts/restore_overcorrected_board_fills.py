"""恢复 v0.3.102 订正脚本误作废的 5 张真实成交单 (v0.3.103)。

事实依据: 12-11 下午把 12-10/12-11 分钟分区补齐后, 用 `allow_partial=True` 的
非对称判据复算, 这 5 张单在「挂单时刻之后」的已写出分钟里明确有 low < 板价
(或 high > 板价), 即当时确实排到了队 —— 作废是过度订正。

做法:
  1. 从 `order_*.json.bak-<stamp>` 取回 filled_at / fill_price / fees / board_filled;
  2. 从 `fills.jsonl.bak-<stamp>` 取回对应台账行 (按 order_id + kind=="fill");
  3. 重放持仓 + 重算受影响日期的净值。

默认 dry-run, `--apply` 才写盘。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

TARGETS = [
    ("arena_6e906d5982", "300006.SZ", "2026-11-23"),
    ("arena_95292b44c6", "600467.SH", "2026-11-26"),
    ("arena_9aa8f214bb", "600467.SH", "2026-11-26"),
    ("arena_9aa8f214bb", "000544.SZ", "2026-12-02"),
    ("arena_f8f1297660", "002685.SZ", "2026-11-26"),
]


def _find_order(acc: Path, symbol: str, day: str) -> tuple[Path, dict] | None:
    for path in sorted((acc / "orders").glob("order_*.json")):
        try:
            order = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if order.get("symbol") != symbol:
            continue
        if str(order.get("board_queued_at") or "")[:10] != day:
            continue
        return path, order
    return None


def _ledger_row(acc: Path, order_id: str) -> dict | None:
    for bak in sorted((acc).glob("fills.jsonl.bak-*"), reverse=True):
        for line in bak.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                row = json.loads(s)
            except ValueError:
                continue
            if str(row.get("order_id") or "") == order_id and row.get("kind") == "fill":
                return row
    return None


def _current_has_row(acc: Path, order_id: str) -> bool:
    path = acc / "fills.jsonl"
    if not path.exists():
        return False
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except ValueError:
            continue
        if str(row.get("order_id") or "") == order_id and row.get("kind") == "fill":
            return True
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="恢复 v0.3.102 误作废的真实排板成交")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    data_dir = Path(args.data_dir)
    root = data_dir / "paper" / "accounts"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    plan: list[tuple[str, Path, dict, dict | None, dict | None]] = []
    for acc_name, symbol, day in TARGETS:
        acc = root / acc_name
        hit = _find_order(acc, symbol, day)
        if hit is None:
            print(f"! {acc_name} {symbol} {day}: 找不到订单")
            continue
        path, order = hit
        if not str(order.get("reason") or "").endswith("原按板价成交属误判, 已作废"):
            print(f"! {acc_name} {symbol} {day}: reason 不是 v0.3.102 订正文案, 跳过")
            continue
        baks = sorted(path.parent.glob(path.name + ".bak-*"), reverse=True)
        if not baks:
            print(f"! {acc_name} {symbol} {day}: 没有订单备份")
            continue
        restored = json.loads(baks[0].read_text(encoding="utf-8"))
        if not restored.get("filled_at"):
            print(f"! {acc_name} {symbol} {day}: 备份里也没有 filled_at")
            continue
        row = _ledger_row(acc, str(order.get("id") or ""))
        plan.append((acc_name, path, order, restored, row))

    print(f"待恢复 {len(plan)} 张单")
    for acc_name, path, order, restored, row in plan:
        filled = str(restored.get("filled_at") or "")
        print(f"  {acc_name:<18} {order.get('symbol'):<10} {order.get('side'):<4} "
              f"qty={order.get('qty')} -> filled_at={filled[:19]} px={restored.get('fill_price')} "
              f"ledger_row={'有' if row else '无'} (已在台账={'是' if _current_has_row(path.parents[1], str(order.get('id') or '')) else '否'})")
    if not plan:
        return 0

    if not args.apply:
        print("dry-run: 加 --apply 才会写盘")
        return 0

    from app.strategy import paper

    by_acc: dict[str, list[dict]] = {}
    for acc_name, path, order, restored, row in plan:
        shutil.copy2(path, path.with_suffix(f".json.bak-{stamp}"))
        for key in ("filled_at", "fill_price", "fees", "board_queued_at", "board_limit"):
            if restored.get(key) is not None:
                order[key] = restored[key]
        order["status"] = "filled"
        order["board_filled"] = True
        order["board_basis"] = "daily"
        reason = str(order.get("reason") or "")
        cut = "; v0.3.102 复核:"
        if cut in reason:
            reason = reason.split(cut)[0]
        order["reason"] = (
            reason + "; v0.3.103 复核: 补拉分钟分区后确认挂单后确实开过板, 恢复成交"
        )
        path.write_text(json.dumps(order, ensure_ascii=False, indent=2), encoding="utf-8")

        acc = path.parents[1]
        if row is not None and not _current_has_row(acc, str(order.get("id") or "")):
            fills = acc / "fills.jsonl"
            if fills.exists():
                shutil.copy2(fills, fills.with_suffix(f".jsonl.bak-{stamp}"))
            with fills.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(f"  {acc_name}: 补回台账行 {row.get('ts')} px={row.get('price')}")
        by_acc.setdefault(acc_name, []).append({"filled_at": order.get("filled_at")})

    for acc_name, rows in by_acc.items():
        try:
            positions = paper.rebuild_positions(data_dir, acc_name)
            account = paper.get_account(data_dir, acc_name) or {}
            days = sorted({str(r["filled_at"])[:10] for r in rows if r.get("filled_at")})
            nav_out = paper.recompute_nav_days(data_dir, days, acc_name) if days else {"changed": 0}
            print(f"  {acc_name}: 重放后 持仓 {len(positions)} 只 / 现金 "
                  f"{float(account.get('cash') or 0):.2f} / 净值重算 {nav_out['changed']} 天")
        except Exception as e:  # noqa: BLE001
            print(f"  ! {acc_name} 重放失败: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
