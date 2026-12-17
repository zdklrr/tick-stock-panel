"""清理「孤儿卖单」: 订正假成交后, 依赖这些假买入的卖出记录变成无持仓卖出 (v0.3.102)。

背景
----
`audit_board_queue_fills.py --apply` 删掉了误成交的**买入**台账行。原来靠这些买入
建立起来的持仓消失后, 后续按计划卖出的行就成了「卖了个不存在的仓位」——
`paper.replay_positions` 里表现为 `replay: sell without position XXX (台账异常)`,
并且**照样把卖出金额记进现金**, 于是现金被凭空抬高。

处理口径 (与 replay 的 FIFO 语义一致)
----
按 `ts` 顺序重放保留下来的台账:
  * 卖出数量 <= 当时持仓 → 保留;
  * 卖出数量 >  当时持仓 → 超出的部分是幽灵仓位:
      - 当时持仓为 0  → 整行删除;
      - 当时持仓 > 0  → 数量裁到持仓数, 手续费按比例缩放。
只改 `fills.jsonl`, 之后重放持仓 + 重算受影响日期的净值行。

用法
----
    python scripts/fix_orphan_sells.py --data-dir <DATA_DIR>            # dry-run
    python scripts/fix_orphan_sells.py --data-dir <DATA_DIR> --apply
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _accounts(data_dir: Path) -> list[Path]:
    root = data_dir / "paper" / "accounts"
    if not root.exists():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir())


def _load(fills_path: Path) -> list[tuple[str, dict[str, object]]]:
    """读台账, 保留原始行文本以便原样写回未改动行。"""
    rows: list[tuple[str, dict[str, object]]] = []
    for line in fills_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except ValueError:
            # 解析不了的行原样保留, 绝不静默丢数据
            rows.append((s, {}))
            continue
        if isinstance(row, dict):
            rows.append((s, row))
    return rows


def _plan(rows: list[tuple[str, dict]]) -> list[tuple[dict, int, float]]:
    """返回需要裁掉的 (row, 裁后数量, 比例); 裁后数量 0 表示整行删除。"""
    held: dict[str, float] = {}
    out: list[tuple[dict, int, float]] = []
    parsed = [r for _t, r in rows if r]
    for row in sorted(parsed, key=lambda r: str(r.get("ts") or "")):
        kind = row.get("kind", "fill")
        symbol = str(row.get("symbol") or "")
        if kind == "corp_action":
            factor = float(row.get("factor") or 1.0)
            if symbol in held:
                held[symbol] = held[symbol] * factor
            continue
        qty = float(row.get("qty") or 0)
        if row.get("side") == "buy":
            held[symbol] = held.get(symbol, 0.0) + qty
            continue
        have = held.get(symbol, 0.0)
        if qty > have + 1e-9:
            keep = max(0.0, have)
            out.append((row, int(keep), keep / qty if qty else 0.0))
            held[symbol] = 0.0
        else:
            held[symbol] = have - qty
    return out


def _audit(data_dir: Path) -> dict:
    total = 0
    drop = 0
    trim = 0
    amount = 0.0
    per_acc: dict[str, dict] = {}
    for acc in _accounts(data_dir):
        fpath = acc / "fills.jsonl"
        if not fpath.exists():
            continue
        rows = _load(fpath)
        plan = _plan(rows)
        if not plan:
            continue
        d = t = 0
        amt = 0.0
        for row, keep, _ratio in plan:
            qty = float(row.get("qty") or 0)
            price = float(row.get("price") or 0)
            if keep <= 0:
                d += 1
                amt += qty * price
            else:
                t += 1
                amt += (qty - keep) * price
        per_acc[acc.name] = {"drop": d, "trim": t, "amount": amt}
        total += d + t
        drop += d
        trim += t
        amount += amt
    return {"rows": total, "drop": drop, "trim": trim, "amount": amount, "accounts": per_acc}


def _apply(data_dir: Path, stamp: str) -> dict:
    from app.strategy import paper

    changed: dict[str, dict] = {}
    for acc in _accounts(data_dir):
        fpath = acc / "fills.jsonl"
        if not fpath.exists():
            continue
        rows = _load(fpath)
        plan = _plan(rows)
        if not plan:
            continue
        patch = {id(row): (keep, ratio) for row, keep, ratio in plan}
        kept: list[str] = []
        days: set[str] = set()
        d = t = 0
        for raw, row in rows:
            if not row:
                kept.append(raw)
                continue
            hit = patch.get(id(row))
            if hit is None:
                kept.append(raw)
                continue
            keep, ratio = hit
            if keep <= 0:
                d += 1
                days.add(str(row.get("date") or str(row.get("ts") or "")[:10]))
                continue
            t += 1
            row["qty"] = keep
            if row.get("fee") is not None:
                row["fee"] = round(float(row["fee"]) * ratio, 2)
            row["detail"] = {**(row.get("detail") or {}), "trimmed_by": "v0.3.102 orphan sell"}
            days.add(str(row.get("date") or str(row.get("ts") or "")[:10]))
            kept.append(json.dumps(row, ensure_ascii=False))
        shutil.copy2(fpath, fpath.with_suffix(f".jsonl.bak-{stamp}"))
        fpath.write_text("\n".join(kept) + "\n", encoding="utf-8")
        pos_p = acc / "positions.json"
        if pos_p.exists():
            shutil.copy2(pos_p, pos_p.with_suffix(f".json.bak-{stamp}"))
        nav_p = acc / "nav" / "daily.jsonl"
        if nav_p.exists():
            shutil.copy2(nav_p, nav_p.with_suffix(f".jsonl.bak-{stamp}"))
        paper.rebuild_positions(data_dir, acc.name)
        nav_out = paper.recompute_nav_days(data_dir, sorted(x for x in days if x), acc.name)
        changed[acc.name] = {"drop": d, "trim": t, "nav_days": nav_out["changed"]}
        print(f"  {acc.name}: 删除 {d} 行 / 裁量 {t} 行 / 净值重算 {nav_out['changed']} 天")
    return changed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="清理订正后遗留的无持仓卖出台账行")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    data_dir = Path(args.data_dir)
    if not data_dir.exists():
        print(f"data dir 不存在: {data_dir}")
        return 2
    res = _audit(data_dir)
    print(
        f"无持仓卖出行 {res['rows']} 行 (整行删除 {res['drop']} / 裁量 {res['trim']}), "
        f"涉及幽灵卖出金额 {res['amount'] / 1e4:.1f} 万"
    )
    for name, info in sorted(res["accounts"].items()):
        if info["drop"] or info["trim"]:
            print(
                f"  {name:<22} 删 {info['drop']:>3} 裁 {info['trim']:>3} "
                f"{info['amount'] / 1e4:>8.1f} 万"
            )
    if args.apply and res["rows"]:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        print("--- apply ---")
        _apply(data_dir, stamp)
    elif res["rows"]:
        print("dry-run: 未改动任何文件 (加 --apply 才会清理)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
