"""把存量「涨停/跌停排队」订单补上挂单时刻与板价 (v0.3.98, 用户 m04234)。

用户原话: 「涨停板买不进去, 就时间显示出来, 只不过是排队中,」

v0.3.98 起 `_queue_or_expire` 会在订单上写 `board_queued_at` / `board_limit`,
成交台账也会带 `queued_at` / `board_filled`。但**改版之前**落盘的订单没有这些字段,
前端 `queue_view` 拿到 `board_queued_at` 为空就返回 None —— 历史单子在界面上仍然
只显示 reason 里那句「买不进」, 时间依旧看不出来。

这个脚本按**已落盘的证据**回填, 不猜:

  * 排队证据: `board_filled is True`, 或者 `reason` 命中
    「触及涨停 <价> 买不进」「触及跌停 <价> 卖不出」;
  * 板价: 从 reason 里那串价格取 (`触及涨停 27.5 买不进` → 27.5); 取不到时用
    `fill_price`(排板成交价就是板价) 兜底; 都没有就留空, 展示成 `--`;
  * 挂单时刻: `created_at` 与排队日同日就用 `created_at`(真实挂单时刻);
    隔日顺延的单子无从得知原挂单时刻, 用排队日的 09:30:00(开盘即挂);
    两种都来自已落盘的时间戳, 不是编的。

只改需要的字段, 其余键原样保留; 默认 dry-run, `--apply` 才写盘, 写前备份
`orders.bak-<时间戳>` 与 `fills.jsonl.bak-<时间戳>`。

用法:
    python scripts/backfill_paper_queue.py --data-dir <DATA_DIR>            # 体检
    python scripts/backfill_paper_queue.py --data-dir <DATA_DIR> --apply    # 落盘
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

# 「触及涨停 27.5 买不进 (模拟); …」 / 「触及跌停 25.53 卖不出 (模拟); …」
_LIMIT_RE = re.compile(r"触及(涨停|跌停)\s*([0-9]+(?:\.[0-9]+)?)\s*(?:买不进|卖不出)")


def _accounts(data_dir: Path) -> list[Path]:
    root = data_dir / "paper" / "accounts"
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and (p / "orders").is_dir())


def _load_ok(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _board_evidence(order: dict) -> tuple[float | None, str] | None:
    """这张单是否有排队证据; 有则返回 (板价或 None, 排队日 YYYY-MM-DD)。"""
    reason = str(order.get("reason") or "")
    m = _LIMIT_RE.search(reason)
    flagged = order.get("board_filled") is True
    if not flagged and not m:
        return None
    limit: float | None = None
    if m:
        try:
            limit = float(m.group(2))
        except ValueError:
            limit = None
    if limit is None:
        try:
            limit = float(order["fill_price"]) if order.get("fill_price") is not None else None
        except (TypeError, ValueError):
            limit = None
    # 排队日: 正常是成交日。但桌面端有时在凌晨才把结算结果落盘 —— 例如
    # created 12-03 11:04 / filled_at 12-04T02:47 的单子, 02:47 明显不是成交时刻
    # (那时没有盘), 真正的交易日是 12-03。开盘前的时刻一律退回下单日。
    filled = str(order.get("filled_at") or "")
    created = str(order.get("created_at") or "")
    day = filled[:10]
    if not day or (len(filled) >= 16 and filled[11:16] < "09:30"):
        day = created[:10] or day
    if not day:
        return None
    return limit, day


def _queue_clock(order: dict, day: str) -> str:
    """排队起点: 同日用真实下单时刻, 隔日用开盘 09:30:00。"""
    created = str(order.get("created_at") or "")
    if created[:10] == day:
        return created
    return f"{day}T09:30:00+08:00"


def _plan_account(acc: Path) -> tuple[int, dict[int, dict], list[dict]]:
    """返回 (待补订单数, {行号: 成交补丁}, 订单改动清单)。"""
    order_changes: list[dict] = []
    by_id: dict[str, dict] = {}
    for path in sorted((acc / "orders").glob("*.json")):
        order = _load_ok(path)
        if order is None:
            continue
        if str(order.get("status") or "") not in ("filled", "pending", "expired"):
            continue
        found = _board_evidence(order)
        if found is None:
            continue
        limit, day = found
        queued_at = _queue_clock(order, day)
        # 排队信息先登记 —— 订单可能上一轮已经补过 (没有新 patch), 但成交台账仍缺
        # queued_at。若只登记「这次有 patch」的订单, 复跑时成交永远补不上。
        by_id[str(order.get("id") or "")] = {
            "queued_at": order.get("board_queued_at") or queued_at,
            "board_limit": order.get("board_limit") if order.get("board_limit") is not None else limit,
        }
        patch: dict = {}
        if not order.get("board_queued_at"):
            patch["board_queued_at"] = queued_at
        if limit is not None and order.get("board_limit") is None:
            patch["board_limit"] = limit
        if not patch:
            continue
        order_changes.append({"path": path, "id": order.get("id"), "patch": patch})

    fill_patches: dict[int, dict] = {}
    fills_path = acc / "fills.jsonl"
    if fills_path.exists():
        for lineno, line in enumerate(fills_path.read_text(encoding="utf-8").splitlines()):
            raw = line.strip()
            if not raw:
                continue
            try:
                fill = json.loads(raw)
            except ValueError:
                continue
            if fill.get("queued_at"):
                continue
            oid = str(fill.get("order_id") or "")
            src = by_id.get(oid)
            if src is None or not src.get("queued_at"):
                continue
            ts = str(fill.get("ts") or "")
            # 用 order_id 已经锁定了同一张单, 这里只排除「同一张单在别的交易日又成交
            # 一笔」的情况。两种日期都要认:
            #   * 台账 `date` —— 正常口径, 也是 T+1 用的交易日;
            #   * `ts` 的日期 —— 顺延单在 11-30 12:37 成交却把 date 写成原下单日
            #     11-27 的老数据, 只有 ts 是对的;
            #   * 反过来, 凌晨落盘的结算行 ts 跨到次日而 date 才是交易日。
            trade_day = str(fill.get("date") or "")
            queued_day = str(src["queued_at"])[:10]
            if trade_day != queued_day and ts[:10] != queued_day:
                continue  # 排队日与成交日都对不上 → 不是这笔排板成交
            patch = {"queued_at": src["queued_at"], "board_filled": True}
            if src.get("board_limit") is not None:
                patch["board_limit"] = src["board_limit"]
            fill_patches[lineno] = patch
    return len(order_changes), fill_patches, order_changes


def _atomic_write(path: Path, text: str) -> None:
    """写临时文件再 replace —— 桌面端可能正在读这些 JSON, 不能留半截。"""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _shape(positions: dict) -> tuple[int, float, int]:
    """(总股数, 成本合计, 批次数) —— 重放前后必须完全一致, 否则不敢落盘。"""
    qty = sum(int(p.get("qty") or 0) for p in (positions or {}).values())
    cost = round(sum(float(p.get("avg_cost") or 0.0) for p in (positions or {}).values()), 6)
    lots = sum(len(p.get("lots") or ()) for p in (positions or {}).values())
    return qty, cost, lots


def _rematerialize(acc: Path, data_dir: Path, stamp: str) -> str:
    """台账补了 queued_at 之后, positions.json 的 lots 也得跟着带上排队时刻。

    持仓明细读的是物化缓存, 只改台账不改缓存, 界面上「买入时间」列仍然不显示排队。
    这里走一遍重放, 但**只在重放结果与存量在 (股数/成本/批次数) 上完全一致时才写**
    —— 不一致说明重放口径和存量不是同一套, 宁可不改。
    """
    pos_path = acc / "positions.json"
    if not pos_path.is_file():
        return "no-positions"
    try:
        payload = json.loads(pos_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unreadable"

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.strategy import paper  # 依赖 sys.path 先就位

    before = payload.get("positions") or {}
    if not before:
        return "empty"
    # 直接看缓存里有没有该带而未带的排队批次
    try:
        fills = paper.load_fills(data_dir, acc.name)
    except Exception:  # noqa: BLE001 - 单账户读不出来就跳过
        return "fills-unreadable"
    queued_pairs = {
        (str(f.get("symbol") or ""), str(f.get("date") or ""))
        for f in fills
        if f.get("queued_at")
    }
    need = any(
        (symbol, str(lot.get("date") or "")) in queued_pairs
        and not str(lot.get("queued_at") or "")
        for symbol, pos in before.items()
        for lot in (pos.get("lots") or ())
    )
    if not need:
        return "ok"

    try:
        rebuilt, _cash = paper.replay_positions(data_dir, account_id=acc.name)
    except Exception as exc:  # noqa: BLE001
        return f"replay-failed ({exc})"
    if _shape(rebuilt) != _shape(before):
        return f"shape-mismatch {_shape(rebuilt)} != {_shape(before)}"

    shutil.copy2(pos_path, pos_path.with_suffix(f".json.bak-{stamp}"))
    payload["positions"] = rebuilt
    _atomic_write(pos_path, json.dumps(payload, ensure_ascii=False, indent=2))
    return "rewritten"


def _apply_account(acc: Path, order_changes: list[dict], fill_patches: dict[int, dict], stamp: str) -> tuple[int, int]:
    written = 0
    for ch in order_changes:
        order = _load_ok(ch["path"])
        if order is None:
            continue
        order.update(ch["patch"])
        shutil.copy2(ch["path"], ch["path"].with_suffix(f".json.bak-{stamp}"))
        _atomic_write(ch["path"], json.dumps(order, ensure_ascii=False, indent=2))
        written += 1

    fills_path = acc / "fills.jsonl"
    touched = 0
    if fills_path.exists() and fill_patches:
        out: list[str] = []
        for lineno, line in enumerate(fills_path.read_text(encoding="utf-8").splitlines()):
            raw = line.strip()
            if not raw:
                continue
            patch = fill_patches.get(lineno)
            if not patch:
                out.append(raw)
                continue
            try:
                fill = json.loads(raw)
            except ValueError:
                out.append(raw)
                continue
            fill.update(patch)
            out.append(json.dumps(fill, ensure_ascii=False))
            touched += 1
        if touched:
            shutil.copy2(fills_path, fills_path.with_suffix(f".jsonl.bak-{stamp}"))
            _atomic_write(fills_path, "\n".join(out) + "\n")
    return written, touched


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="回填模拟盘排队单的挂单时刻")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--apply", action="store_true", help="真正写盘(默认只体检)")
    args = ap.parse_args(argv)

    data_dir = Path(args.data_dir).expanduser()
    if not data_dir.is_dir():
        print(f"data dir 不存在: {data_dir}")
        return 2

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    total_orders = total_fills = done_orders = done_fills = done_pos = 0
    for acc in _accounts(data_dir):
        n_orders, fill_patches, changes = _plan_account(acc)
        n_fills = len(fill_patches)
        if args.apply:
            # 台账可能前几轮已经补过 (本轮 n_orders/n_fills 都是 0), 但持仓缓存还没跟上,
            # 所以 _rematerialize 必须在这道 continue 之前跑。
            state = _rematerialize(acc, data_dir, stamp)
            if state == "rewritten":
                print(f"{acc.name}: 持仓缓存已刷新")
                done_pos += 1
            elif state not in ("ok", "no-positions"):
                print(f"{acc.name}: 持仓缓存 {state}  (未改)")
            if not n_orders and not n_fills:
                continue
            w_o, w_f = _apply_account(acc, changes, fill_patches, stamp)
            done_orders += w_o
            done_fills += w_f
            print(f"{acc.name}: 订单 +{w_o}, 成交 +{w_f}")
        else:
            if not n_orders and not n_fills:
                continue
            print(f"{acc.name}: 待补订单 {n_orders}, 待补成交 {n_fills}")
        total_orders += n_orders
        total_fills += n_fills

    if args.apply:
        print(f"已补订单 {done_orders}, 已补成交 {done_fills}, 持仓缓存刷新 {done_pos}"
              f" (备份后缀 .bak-{stamp})")
    else:
        print(f"待补订单 {total_orders}, 待补成交 {total_fills} (dry-run, 加 --apply 落盘)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
