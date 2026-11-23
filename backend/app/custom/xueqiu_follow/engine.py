"""把雪球一次调仓翻译成模拟盘订单。

三条硬约束（写在这里是为了以后改的人不要越界）:
  1. **只动模拟盘**, 绝不碰实盘; 实盘要镜像请走 live_trader 自己的 /mirror;
  2. **卖出永不受择时/风险系数影响** —— 组合减仓/清仓就照做, 不做任何缩量;
  3. 权重 → 股数 是「按目标仓位重建」, 不是「按上一笔差额」: 每只票都基于
     *账户当前总资产 × 目标权重* 反推目标股数, 再与现有持仓取差,
     这样即使中间漏掉几笔调仓, 下一次也能自动对齐（自愈）。
"""
from __future__ import annotations

import logging
import math
from pathlib import Path

from app.strategy import paper

logger = logging.getLogger(__name__)

LOT = 100


def plan_orders(
    data_dir: Path,
    *,
    account_id: str,
    holdings: list[dict],
    positions: dict[str, dict],
    total_asset: float,
    cash: float,
    cash_reserve_pct: float,
    min_order_value: float,
    prices: dict[str, float],
    only_symbols: set[str] | None = None,
) -> tuple[list[dict], str | None]:
    """按目标权重算出要下的单。返回 (orders, error)。

    orders 每项:
      {symbol, name, side, qty, price, amount, weight, target_value, current_value,
       qty_held, qty_after}

    v0.3.78 (用户 m43967): 加 `qty_held`(下单前持仓) 与 `qty_after`(这笔成交后剩余)。
    用户原话「有卖出股数，剩余股数，这样好知道是清仓了，还是减仓或者加仓」——
    卖出 qty_after==0 是清仓、>0 是减仓; 买入 qty_held>0 是加仓、==0 是建仓。

    v0.3.68 (用户 m40611): 补 `name` 与 `amount` —— 之前界面只能显示代码,
    用户反馈「要买的票只有号码, 没有具体股票名字, 买入的价格之类的希望也能显示详细一点」。
    `name` 来自雪球 holdings 里的 stock_name, 拿不到就留 None 让前端只显示代码。

    only_symbols (v0.3.77, 用户 m43462/m43490): **只动这些标的**, 其它一律不碰。
    雪球对一部分组合 (实测 ZH3259672 / ZH3498358) 的 `show.json` 稳定不给持仓,
    这时只能按调仓明细做「增量跟随」: 目标权重是「这次调仓之后」的权重, 但
    **没在这次调仓里出现的票, 我们根本不知道它现在该占多少** —— 如果照常走
    完整重建, 那些票 `target_w` 会被当成 0, 于是被全部当清仓卖掉 (实测会误卖
    华胜天成 + 银华日利ETF)。传了 only_symbols 就只对提到的票算差量, 没提到的
    持仓原样留着, 等雪球下次给全量持仓时再自愈对齐。
    """
    if total_asset <= 0:
        return [], "账户总资产为 0, 无法按权重分配"

    reserve = total_asset * max(0.0, min(50.0, cash_reserve_pct)) / 100.0
    targets: dict[str, float] = {}
    names: dict[str, str] = {}
    for row in holdings or []:
        sym = str(row.get("symbol") or "").upper()
        try:
            weight = float(row.get("weight") or 0.0)
        except (TypeError, ValueError):
            continue
        if sym and weight > 0:
            targets[sym] = targets.get(sym, 0.0) + weight
            nm = str(row.get("name") or "").strip()
            if nm and sym not in names:
                names[sym] = nm

    only = {str(s or "").upper() for s in (only_symbols or ()) if str(s or "").strip()} or None
    if only:
        targets = {k: v for k, v in targets.items() if k in only}
        names = {k: v for k, v in names.items() if k in only}

    total_weight = sum(targets.values())
    # v0.3.77: 增量模式下**不能归一化** —— 我们只知道这几只票的目标权重, 没提到的
    # 票还占着其余仓位; 把已知的几只归一到 100% 会直接算成超额买入。
    if only is None and total_weight > 100.0 + 1e-6:
        # 雪球权重偶尔因四舍五入超过 100, 归一化避免超买
        targets = {k: v * 100.0 / total_weight for k, v in targets.items()}

    sells: list[dict] = []
    buys: list[dict] = []

    # ---- 卖出: 目标里没有的 (清仓) 或权重下降的 (减仓) ----
    for sym, pos in (positions or {}).items():
        if only is not None and sym not in only:
            # 增量模式: 这次调仓没提到它, 一律不动 (否则会把还在组合里的票误清仓)
            continue
        qty_held = int(pos.get("qty") or 0)
        if qty_held <= 0:
            continue
        price = _price_of(sym, prices, pos)
        current_value = qty_held * price if price > 0 else float(pos.get("market_value") or 0.0)
        target_w = targets.get(sym, 0.0)
        target_value = total_asset * target_w / 100.0
        if current_value - target_value <= min_order_value:
            continue
        if target_w <= 0:
            qty = _available(pos, qty_held)
        else:
            if price <= 0:
                continue
            want_qty = int(target_value // price // LOT * LOT)
            qty = _available(pos, qty_held - want_qty)
        qty = int(qty // LOT * LOT)
        if qty <= 0:
            continue
        if qty * price < min_order_value:
            continue
        sells.append({
            "symbol": sym,
            "name": names.get(sym) or str(pos.get("name") or "").strip() or None,
            "side": "sell",
            "qty": qty,
            # v0.3.78 (用户 m43967): 界面上光看「股数」分不出清仓 / 减仓 / 加仓。
            # qty_held = 下单前手里有多少, qty_after = 这笔成交后还剩多少。
            # 卖出时 qty_after == 0 就是清仓, > 0 是减仓; 买入时 qty_held > 0 是加仓。
            "qty_held": qty_held,
            "qty_after": max(0, qty_held - qty),
            "price": round(price, 3) if price > 0 else None,
            "amount": round(qty * price, 2) if price > 0 else None,
            "weight": target_w,
            "target_value": round(target_value, 2),
            "current_value": round(current_value, 2),
        })

    # ---- 买入: 按目标权重从大到小, 用「现金 - 预留」与卖出预估回款 ----
    available_cash = max(0.0, cash - reserve) + sum(
        (o["qty"] * (o["price"] or 0)) for o in sells
    )
    short: list[str] = []
    for sym, weight in sorted(targets.items(), key=lambda kv: -kv[1]):
        price = float(prices.get(sym) or 0.0)
        if price <= 0:
            short.append(f"{sym} 无最新价")
            continue
        pos = (positions or {}).get(sym) or {}
        held = int(pos.get("qty") or 0)
        target_value = total_asset * weight / 100.0
        current_value = held * price
        target_qty = int(target_value // price // LOT * LOT)
        qty = target_qty - held
        if qty <= 0:
            continue
        if qty * price < min_order_value:
            continue
        afford = int(available_cash // price // LOT * LOT)
        if qty > afford:
            if afford < LOT:
                short.append(f"{sym} 现金不足")
                continue
            qty = afford
        cost = qty * price
        available_cash -= cost
        buys.append({
            "symbol": sym,
            "name": names.get(sym) or str(pos.get("name") or "").strip() or None,
            "side": "buy",
            "qty": int(qty),
            # v0.3.78 (用户 m43967): 买入同样带上下文 —— held > 0 是加仓, 0 是新建仓。
            "qty_held": held,
            "qty_after": held + int(qty),
            "price": round(price, 3),
            "amount": round(qty * price, 2),
            "weight": round(weight, 2),
            "target_value": round(target_value, 2),
            "current_value": round(current_value, 2),
        })

    error = None
    if short:
        error = "部分标的未下单: " + "; ".join(short[:5])
    return sells + buys, error


def _price_of(symbol: str, prices: dict[str, float], pos: dict | None = None) -> float:
    price = float(prices.get(symbol) or 0.0)
    if price > 0:
        return price
    if pos:
        for key in ("last_price", "price", "avg_cost"):
            try:
                value = float(pos.get(key) or 0.0)
            except (TypeError, ValueError):
                value = 0.0
            if value > 0:
                return value
    return 0.0


def _available(pos: dict, want: int, today: str | None = None) -> int:
    """T+1 可卖数量上限。

    v0.3.77 (用户 m43195 现场): **必须按「今天」现算, 不能信物化文件里的
    `available_qty`**。那个字段是上次 `_materialize` 时的口径 —— 当天买入的
    批次当天算出来是 0, 跨日之后不会自动刷新, 于是第二天、第三天仍然是 0。

    实测事故 (2026-11-23, 账户 `acc_mwnbhtyrt`):
      * 11-20 跟单买入 `300467.SZ` 17200 股、`000530.SZ` 40300 股;
      * 11-23 雪球组合已换成 岳阳兴长/东方海洋/龙江交通 三只;
      * `load_positions` 里两只老票 `available_qty=0` (11-20 那天的口径);
      * 卖出循环 `qty = _available(pos, qty_held)` → 0 → 一张卖单都不生成;
      * 没有卖出回款 → 现金只有 19189 → 三只新票全部「现金不足」;
      * 结果: 组合换股了, 模拟盘一只都没跟上, 卡片挂着 error。

    批次 (`lots`) 里的 `date` 是买入日, `date < today` 的批次就是可卖的,
    这也是 `paper.sell_capacity` / `_materialize` 同一套口径。
    """
    want = int(want)
    lots = pos.get("lots") or []
    if lots:
        if not today:
            try:
                from app.market_time import cn_today

                today = cn_today().isoformat()
            except Exception:  # noqa: BLE001 — 取不到日期就退回物化值
                today = ""
        if today:
            try:
                avail = int(sum(float(lot.get("qty") or 0)
                                for lot in lots
                                if str(lot.get("date") or "") < today))
            except (TypeError, ValueError):
                avail = 0
            return max(0, min(want, avail))
    try:
        avail = int(pos.get("available_qty") or 0)
    except (TypeError, ValueError):
        avail = 0
    return max(0, min(want, avail))


def apply_orders(
    data_dir: Path,
    *,
    account_id: str,
    orders: list[dict],
    target: dict,
    dry_run: bool,
    rb_id,
    cube_name: str,
) -> list[dict]:
    """把计划单真正写进模拟盘。返回每单的执行结果 (给界面看)。

    `detail` 里带上「哪个组合、哪个用户、哪次调仓」, 这样模拟盘的订单/成交台账
    点开「依据」就能看出是跟谁的单 (用户 m40611 第三条)。
    """
    user_name = str(target.get("user_name") or "").strip()
    cube_symbol = str(target.get("cube_symbol") or "").strip().upper()
    # v0.3.77 (用户 m43195 现场): 同一批调仓是「先卖后买」, 卖单下完只是 pending,
    # 现金还没回笼 —— 买入预检只认账户现有现金, 会把整批买单全判「资金不足」。
    # 实测: 卖 100 万、买 3 只, 结果 3 笔全失败, 组合换股完全没跟上。
    # 因此把本批卖单的预估回款作为 cash_extra 传给每一笔买入的预检。
    # 真实撮合 (_fill_order) 仍按当日现金严判, 不做任何放宽。
    sell_proceeds = 0.0
    for item in orders:
        if str(item.get("side")) == "sell":
            try:
                sell_proceeds += float(item.get("amount") or 0.0)
            except (TypeError, ValueError):
                pass
    results: list[dict] = []
    for item in orders:
        detail = {
            "kind": f"xueqiu_{item['side']}",
            "reason": f"跟随雪球组合 {cube_name} 调仓 (调仓号 {rb_id})",
            "cube": cube_name,
            "cube_symbol": cube_symbol,
            "user_name": user_name,
            "rb_id": str(rb_id),
            "symbol_name": item.get("name"),
            "weight": item.get("weight"),
            "target_value": item.get("target_value"),
            "current_value": item.get("current_value"),
        }
        if dry_run:
            results.append({**item, "ok": True, "dry_run": True, "order_id": None})
            continue
        try:
            order, error = paper.create_order(
                data_dir,
                item["symbol"],
                item["side"],
                account_id=account_id,
                qty=int(item["qty"]),
                order_type=str(target.get("order_type") or "market"),
                ref_price=float(item["price"]) if item.get("price") else None,
                source="xueqiu",
                name=item.get("name"),
                detail=detail,
                cash_extra=sell_proceeds if str(item.get("side")) == "buy" else 0.0,
            )
        except Exception as exc:  # noqa: BLE001
            results.append({**item, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if order is None:
            results.append({**item, "ok": False, "error": error or "下单被拒"})
        else:
            results.append({**item, "ok": True, "order_id": order.get("id"), "status": order.get("status")})
    return results


def summarize(results: list[dict]) -> str:
    ok = sum(1 for r in results if r.get("ok"))
    bad = len(results) - ok
    if not results:
        return "无需要调整的持仓"
    parts = [f"成功 {ok} 笔"]
    if bad:
        parts.append(f"失败 {bad} 笔")
    if any(r.get("dry_run") for r in results):
        parts.append("演练模式未真实下单")
    return ", ".join(parts)


def weights_to_pct(holdings: list[dict]) -> list[dict]:
    """给界面用: 权重排序 + 保留两位。"""
    rows = []
    for row in holdings or []:
        try:
            weight = float(row.get("weight") or 0.0)
        except (TypeError, ValueError):
            weight = 0.0
        rows.append({**row, "weight": round(weight, 2)})
    rows.sort(key=lambda r: -r["weight"])
    return rows


def pct_diff(current_value: float, target_value: float) -> float:
    if current_value <= 0:
        return 100.0 if target_value > 0 else 0.0
    return (target_value - current_value) / current_value * 100.0


def safe_round(value, digits: int = 2):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(out) or math.isinf(out):
        return None
    return round(out, digits)
