"""做T扩展的运行时：一个后台线程按配置间隔调 `engine.decide` 并提交委托。

## 隔离（用户 m49925 第 1 条）
- 只遍历 `config["accounts"]` 里的账户；空列表 = 一个账户都不碰。
- 只调 `paper` 的公开函数：`create_order` / `load_positions` / `sell_capacity` /
  `overview` / `load_fills`。不 import `paper_plans` / `paper_auto` / `monitor`。
- 下单 `source` 一律 `intraday_t:*` 前缀，便于事后审计与本扩展自身去重。

## 幂等
每个动作有 `engine.Action.token(day)`（含日期/标的/方向/类别/股数）；同一天同一
token 只提交一次，且同标的同方向已有 pending 单时不再叠加。进程重启/多实例不会
重复下单。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime
from pathlib import Path

import polars as pl

from app.market_time import cn_now, cn_today
from app.services import trading_day
from app.strategy import paper

from . import engine, store

logger = logging.getLogger(__name__)

SOURCE_PREFIX = "intraday_t:"


class IntradayTService:
    def __init__(self, data_dir: Path, repo=None, quote_service=None) -> None:
        self.data_dir = Path(data_dir)
        self.repo = repo
        self.quote_service = quote_service
        self.stopping = threading.Event()
        self._pool_day: str | None = None
        self._name_cache: dict[str, str] | None = None

    # ── 行情 ────────────────────────────────────────────

    def _enriched(self) -> tuple[pl.DataFrame, date | None]:
        if self.repo is None:
            return pl.DataFrame(), None
        try:
            return self.repo.get_enriched_latest()
        except Exception as exc:  # noqa: BLE001
            logger.warning("intraday_t 取实时快照失败: %s", exc)
            return pl.DataFrame(), None

    def _partitions(self, *, exclude_today: bool = True) -> list[tuple[str, Path]]:
        """`kline_daily_enriched` 的日分区，按日期升序返回 [(date_str, path)]。

        分区布局是 `date=YYYY-MM-DD/part.parquet`（每个日期一个目录），不是按
        symbol 分区 —— `rglob` 后按 symbol 取会只命中一只票。
        """
        base = self.data_dir / "kline_daily_enriched"
        if not base.exists():
            return []
        today = cn_today().isoformat()
        out: list[tuple[str, Path]] = []
        for path in sorted(base.glob("date=*/part.parquet")):
            stamp = path.parent.name.split("=", 1)[-1]
            if exclude_today and stamp >= today:
                continue
            out.append((stamp, path))
        return out

    def _prev_rows(self) -> tuple[pl.DataFrame, str | None]:
        """上一交易日的行 + 该日日期串。

        优先用 `quote_ts` 判「已定版」；没有该列时退化为日期序。
        只要 `symbol / close / amount / high / low` 五列（high/low 用于振幅），
        避免把 5000+ 行的宽表整份读进内存。
        """
        parts = self._partitions()
        if not parts:
            return pl.DataFrame(), None
        stamp, path = parts[-1]
        cols = ["symbol", "close", "amount"]
        try:
            schema = pl.read_parquet_schema(path)
            extra = [c for c in ("high", "low", "raw_high", "raw_low") if c in schema]
            frame = pl.read_parquet(path, columns=cols + extra)
        except Exception as exc:  # noqa: BLE001
            logger.warning("intraday_t 读上一交易日失败: %s", exc)
            return pl.DataFrame(), None
        return frame, stamp

    def _amp_map(self, lookback: int = 20) -> dict[str, float]:
        """近 N 个交易日的**平均日内振幅** {symbol: pct}。

        v0.3.89 (用户 m51898 逐字「优中选优是最符合策略的，比如股票活跃，振幅较大
        适合做t的」): 振幅是选「适合做T的票」的核心指标。19 天分钟实测（12006 个
        票日样本，`_verify/study_t_ranking5.py`）：在「昨跌≥2% + 流动性达标」的同一
        批候选里，按「振幅×成交额」取每日 top1 → 均收益 +1.046%、胜率 78.9%、
        19 天 15 天为正；而按「跌幅最深」只有 +0.716%、68.4%、13/19。留一法最差
        0.359%/日，不依赖单日。

        振幅 = (high − low) / close × 100，用 `raw_*`（未复权）优先，缺则用 `high/low`。
        """
        parts = self._partitions()
        if not parts:
            return {}
        use = parts[-max(1, int(lookback)):]
        frames: list[pl.DataFrame] = []
        for _stamp, path in use:
            try:
                schema = pl.read_parquet_schema(path)
                hi = "raw_high" if "raw_high" in schema else ("high" if "high" in schema else None)
                lo = "raw_low" if "raw_low" in schema else ("low" if "low" in schema else None)
                if hi is None or lo is None or "close" not in schema:
                    continue
                frames.append(
                    pl.read_parquet(path, columns=["symbol", "close", hi, lo]).with_columns([
                        pl.col("symbol").cast(pl.Utf8).str.to_uppercase(),
                        pl.col("close").cast(pl.Float64),
                        pl.col(hi).cast(pl.Float64).alias("_hi"),
                        pl.col(lo).cast(pl.Float64).alias("_lo"),
                    ]).select([
                        "symbol",
                        pl.when(pl.col("close") > 0)
                        .then((pl.col("_hi") - pl.col("_lo")) / pl.col("close") * 100.0)
                        .otherwise(None)
                        .alias("amp"),
                    ])
                )
            except Exception as exc:  # noqa: BLE001
                logger.info("intraday_t 读振幅分区失败 %s: %s", path.parent.name, exc)
                continue
        if not frames:
            return {}
        try:
            agg = pl.concat(frames).drop_nulls("amp").group_by("symbol").agg(
                pl.col("amp").mean().alias("amp")
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("intraday_t 聚合振幅失败: %s", exc)
            return {}
        return {str(s): float(a) for s, a in zip(agg["symbol"], agg["amp"], strict=False)}

    def _prev_change_map(self) -> dict[str, float]:
        """上一交易日相对再前一交易日的涨跌幅 {symbol: pct}（隔夜筛的唯一依据）。"""
        parts = self._partitions()
        if len(parts) < 2:
            return {}
        try:
            cur = pl.read_parquet(parts[-1][1], columns=["symbol", "close"])
            old = pl.read_parquet(parts[-2][1], columns=["symbol", "close"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("intraday_t 计算昨涨跌幅失败: %s", exc)
            return {}
        base: dict[str, float] = {}
        for sym, px in zip(old["symbol"].to_list(), old["close"].to_list(), strict=False):
            try:
                base[str(sym).upper()] = float(px)
            except (TypeError, ValueError):
                continue
        out: dict[str, float] = {}
        for sym, px in zip(cur["symbol"].to_list(), cur["close"].to_list(), strict=False):
            try:
                close = float(px)
            except (TypeError, ValueError):
                continue
            key = str(sym).upper()
            prev = base.get(key)
            if prev and prev > 0:
                out[key] = (close / prev - 1.0) * 100.0
        return out

    def _name_map(self, symbols: list[str] | None = None) -> dict[str, str]:
        """`symbol -> 名称`，用于 ST 排除与界面展示。

        直接用 `get_instruments()` 的股票维表而不是 `get_name_map()`：后者依赖
        `KlineRepository._name_map_cache` 这个只在 `clear_cache()` 里初始化的属性，
        冷启动直接调会 `AttributeError`，被 except 吞掉后 **ST 排除会静默失效**
        （实测踩过：池里混进 ST 票）。这里自建缓存，不依赖核心类的私有状态。
        """
        if self.repo is None:
            return {}
        if self._name_cache is None:
            try:
                frame = self.repo.get_instruments()
                syms = frame["symbol"].to_list()
                names = frame["name"].to_list()
                self._name_cache = {
                    str(s).upper(): str(n)
                    for s, n in zip(syms, names, strict=False)
                    if s and n
                }
            except Exception as exc:  # noqa: BLE001
                logger.info("intraday_t 取名称映射失败: %s", exc)
                return {}
        if symbols is None:
            return dict(self._name_cache)
        wanted = {str(s).upper() for s in symbols}
        return {s: n for s, n in self._name_cache.items() if s in wanted}

    # ── 选股 ────────────────────────────────────────────

    def build_pool(self, params: dict, day: date) -> list[dict]:
        """当日做T池：昨跌 ≥ 阈值 + 10:00 前成交额达标 + 价格带/板块过滤。"""
        prev, prev_stamp = self._prev_rows()
        if prev.is_empty():
            return []
        change = self._prev_change_map()
        if not change:
            logger.info("intraday_t 拿不到昨涨跌幅, 今日不选股 (prev_stamp=%s)", prev_stamp)
            return []
        prev = prev.with_columns([
            pl.col("symbol").cast(pl.Utf8).str.to_uppercase(),
            pl.col("close").cast(pl.Float64),
            pl.col("amount").cast(pl.Float64).alias("amount"),
        ])
        # 用 join 而不是 map_elements：5000+ 行逐行调 Python 太慢，且 map_elements
        # 在 polars 新版需要 return_dtype，容易写成隐式兜底。
        changes = pl.DataFrame({
            "symbol": list(change.keys()),
            "change_pct": [float(v) for v in change.values()],
        }, schema={"symbol": pl.Utf8, "change_pct": pl.Float64})
        prev = prev.join(changes, on="symbol", how="inner")
        # ST 排除必须传全量名称：只传候选里的票等于没排除（曾把 ST 票放进池）。
        names = self._name_map(None) if params.get("exclude_st", True) else {}
        # 振幅是「优中选优」的主指标（用户 m51898），近 20 个交易日平均日内振幅。
        amps = self._amp_map(int(params.get("amp_lookback_days", 20)))
        cand = engine.filter_candidates(prev, params, names, amps)
        if cand.is_empty():
            return []

        # 10:00 前成交额闸门（无前视口径）。只读候选那几十只的分钟线，
        # 而不是整日 97 万行（整日读会让 8GB 机器直接 OOM）。
        cutoff_hm = str(params.get("first_action_hm", "10:00"))
        minute_df = self._minute_today([str(s) for s in cand["symbol"].to_list()])
        amounts = engine.amount_before(minute_df, cutoff_hm, day) if minute_df is not None else {}
        floor = float(params.get("amount_10min_min", 0.0))
        pool: list[dict] = []
        for row in cand.to_dicts():
            sym = str(row["symbol"])
            amt = float(amounts.get(sym) or 0.0)
            if amounts and amt < floor:
                continue
            if not amounts:
                # 分钟数据还没到（或当天没分钟数据）→ 用上一日成交额代理，宁紧勿松
                if float(row.get("prev_amount") or 0.0) < floor:
                    continue
            pool.append({
                "symbol": sym,
                "name": names.get(sym) or "",
                "prev_close": float(row.get("prev_close") or 0.0),
                "prev_chg": float(row.get("prev_chg") or 0.0),
                "amount_10m": amt,
                "amp": float(row.get("amp") or 0.0),
            })
            if len(pool) >= int(params.get("pool_size", 2)):
                break
        return pool

    def _minute_today(self, symbols: list[str] | None = None) -> pl.DataFrame | None:
        """当日分钟线。`symbols` 为空时读整日（~97 万行，慎用）。"""
        if self.repo is None:
            return None
        try:
            return self.repo.get_minute_batch(
                symbols or [], cn_today(), asset_type="stock"
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("intraday_t 读分钟数据失败: %s", exc)
            return None

    def _pool_symbols(self) -> list[str]:
        state = store.load_state(self.data_dir)
        return [str(item.get("symbol")) for item in (state.get("pool") or []) if item.get("symbol")]

    # ── 主循环 ──────────────────────────────────────────

    def gate(self, now: datetime | None = None) -> dict:
        """交易时段闸门：非交易时段完全不读行情、不下单。"""
        now = now or cn_now()
        if now.weekday() >= 5:
            return {"active": False, "reason": "周末休市", "sleep_seconds": 1800}
        if not engine.in_session(now):
            return {"active": False, "reason": "非交易时段", "sleep_seconds": 120}
        try:
            verdict = trading_day.is_trading_day(now)
        except Exception:  # noqa: BLE001
            verdict = None
        if verdict is False:
            return {"active": False, "reason": "今天休市 (交易日历)", "sleep_seconds": 1800}
        return {"active": True, "reason": "交易时段", "sleep_seconds": 0}

    def tick(self, *, force: bool = False) -> dict:
        """跑一轮。返回状态字典（同时落盘 state.json）。"""
        now = cn_now()
        config = store.load_config(self.data_dir)
        state = store.load_state(self.data_dir)
        day = cn_today()
        state, rolled = store.roll_state(state, day.isoformat())
        if rolled:
            self._pool_day = None

        if not config.get("enabled") and not force:
            state["last_status"] = "disabled"
            state["last_message"] = "总开关关闭"
            state["last_tick_at"] = now.isoformat()
            return store.save_state(self.data_dir, state)

        gate = self.gate(now)
        if not gate["active"] and not force:
            state["last_status"] = "idle"
            state["last_message"] = gate["reason"]
            state["last_tick_at"] = now.isoformat()
            return store.save_state(self.data_dir, state)

        params = config["params"]
        accounts = list(config.get("accounts") or [])
        if not accounts:
            state["last_status"] = "no_account"
            state["last_message"] = "还没有绑定模拟账户 (config.accounts 为空)"
            state["last_tick_at"] = now.isoformat()
            return store.save_state(self.data_dir, state)

        frame, as_of = self._enriched()
        if frame is None or frame.is_empty():
            state["last_status"] = "error"
            state["last_message"] = "行情快照为空, 本轮不动作"
            state["last_tick_at"] = now.isoformat()
            return store.save_state(self.data_dir, state)

        prices = engine.price_map(frame)
        vwaps = engine.vwap_from_daily(frame)

        # 选股：当日只做一次（08:00 之后、10:00 前第一次成功即定型）
        first_action = engine.parse_hm(str(params.get("first_action_hm", "10:00")), datetime.min.time())
        if not state.get("pool") and now.time() >= first_action:
            pool = self.build_pool(params, day)
            if pool:
                state["pool"] = pool
                state["pool_at"] = now.isoformat()
                self._pool_day = day.isoformat()
                logger.info("intraday_t 选出 %d 只做T标的", len(pool))
        pool = [str(item["symbol"]) for item in (state.get("pool") or [])]
        # 今日可做T的票 = 账户已持有的底仓 ∩ 该票昨日跌幅达阈值。
        # v0.3.89 (用户 m51759): 原实现把「今日选股池」当成「可做T范围」，
        # 但池内票次日留存率实测只有 2.4% → 底仓永远等不到可做T那天（零回转）。
        # 选股池现在只决定「今天能新建哪些底仓」，做T范围由持仓决定。
        prev_change = self._prev_change_map()
        drop_limit = float(params.get("prev_drop_pct", -2.0))

        submitted: list[dict] = []
        errors: list[str] = []
        for account_id in accounts:
            try:
                submitted.extend(
                    self._run_account(account_id, day, now, params, state, prices, vwaps, pool,
                                      dry_run=bool(config.get("dry_run", True)),
                                      prev_change=prev_change, drop_limit=drop_limit)
                )
            except Exception as exc:  # noqa: BLE001 — 单账户异常不影响其它账户
                logger.exception("intraday_t 账户 %s 执行失败", account_id)
                errors.append(f"{account_id}: {exc}")

        state = self._settle_rounds(state, day, prices)
        state["last_tick_at"] = now.isoformat()
        state["last_status"] = "error" if errors else "ok"
        if errors:
            state["last_message"] = "; ".join(errors)[:300]
        elif not engine.in_session(now):
            # force 手动跑在收盘后：选股照做（池子给用户看），但绝不在收盘价上
            # 挂单 —— 否则第二天开盘价一变就是假成交。
            state["last_message"] = (
                f"池 {len(pool)} 只；当前非交易时段，只选股不下单"
                f" (本轮动作 {len(submitted)} 条)"
            )
        else:
            state["last_message"] = f"池 {len(pool)} 只, 本轮提交 {len(submitted)} 笔"
        state["last_actions"] = submitted[-60:]
        return store.save_state(self.data_dir, state)

    def _run_account(
        self,
        account_id: str,
        day: date,
        now: datetime,
        params: dict,
        state: dict,
        prices: dict[str, float],
        vwaps: dict[str, float],
        pool: list[str],
        *,
        dry_run: bool,
        prev_change: dict[str, float] | None = None,
        drop_limit: float = -2.0,
    ) -> list[dict]:
        acc = paper.get_account(self.data_dir, account_id)
        if acc is None or acc.get("status") != "active":
            return []
        positions = paper.load_positions(self.data_dir, account_id)
        available: dict[str, int] = {}
        for symbol, pos in positions.items():
            if int(pos.get("qty") or 0) <= 0:
                continue
            held = paper.sell_capacity(self.data_dir, symbol, account_id)
            available[symbol] = int(held[0]) if held else 0
        try:
            ov = paper.overview(self.data_dir, price_map=prices, account_id=account_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("intraday_t overview 失败 %s: %s", account_id, exc)
            return []
        equity = float(ov.get("total") or 0.0)
        cash = float(ov.get("cash") or 0.0)
        if equity <= 0:
            return []

        # 今日可做T的票 = 已持有的底仓 ∩ 该票昨日跌幅达阈值。
        # 不能直接用 `pool`：池内票次日留存率实测只有 2.4%，底仓几乎永远不在池里，
        # 那样高抛分支永远走不到（零回转的一半原因）。
        t_ok: set[str] = set()
        for symbol, pos in positions.items():
            if int(pos.get("qty") or 0) <= 0:
                continue
            chg = (prev_change or {}).get(symbol)
            if chg is not None and float(chg) <= drop_limit:
                t_ok.add(symbol)

        actions = engine.decide(
            now=now, day=day, params=params, pool=pool, prices=prices, vwaps=vwaps,
            positions=positions, available=available, equity=equity, cash=cash, state=state,
            t_ok=t_ok,
        )
        if not actions:
            return []

        orders = paper.load_orders(self.data_dir, account_id)
        known_src = {str(o.get("source") or "") for o in orders}
        pending = {(o["symbol"], o["side"]) for o in orders if o.get("status") == "pending"}
        names = self._name_map([a.symbol for a in actions])
        submitted: list[dict] = []
        sell_proceeds = 0.0
        for action in actions:
            src = f"{SOURCE_PREFIX}{action.token(day.isoformat())}"
            if src in known_src or (action.symbol, action.side) in pending:
                continue
            price = prices.get(action.symbol) or 0.0
            record = {
                "symbol": action.symbol,
                "name": names.get(action.symbol),
                "side": action.side,
                "qty": action.qty,
                "price": round(price, 3),
                "kind": action.kind,
                "reason": action.reason,
                "account": account_id,
                "at": now.isoformat(),
                "dry_run": dry_run,
            }
            if dry_run:
                submitted.append(record)
                continue
            detail = {
                "kind": action.kind,
                "reason": action.reason,
                "symbol_name": names.get(action.symbol),
                "account_name": str(acc.get("name") or account_id),
                "t_ratio_pct": params.get("t_ratio_pct"),
                "sell_above_vwap_pct": params.get("sell_above_vwap_pct"),
                "buy_below_vwap_pct": params.get("buy_below_vwap_pct"),
                "vwap": round(float(vwaps.get(action.symbol) or 0.0), 3),
            }
            order, error = paper.create_order(
                self.data_dir,
                action.symbol,
                action.side,
                account_id=account_id,
                qty=action.qty,
                order_type="market",
                asset_type="stock",
                ref_price=price or None,
                source=src,
                name=names.get(action.symbol),
                detail=detail,
                # 同批先卖后买：卖出回款可放开买入预检（真实撮合仍严判）
                cash_extra=sell_proceeds if action.side == "buy" else 0.0,
            )
            if order is None:
                record["error"] = error
                submitted.append(record)
                continue
            record["order_id"] = order["id"]
            if action.side == "sell":
                sell_proceeds += action.qty * price
            if action.kind == "intraday_t_sell":
                state.setdefault("joins", {})[action.symbol] = {
                    "date": day.isoformat(),
                    "sell_px": round(price, 4),
                    "qty": action.qty,
                    "order_id": order["id"],
                }
            if action.kind == "intraday_t_buyback":
                join = state.setdefault("joins", {}).get(action.symbol) or {}
                join["buy_px"] = round(price, 4)
                join["buy_order"] = order["id"]
                state["joins"][action.symbol] = join
            submitted.append(record)
        return submitted

    def _settle_rounds(self, state: dict, day: date, prices: dict[str, float]) -> dict:
        """把已完成的「高抛 → 回补」配对记为一次回转，用于界面展示与复盘。"""
        joins = state.get("joins") or {}
        if not joins:
            return state
        done: list[str] = []
        rounds = state.setdefault("rounds", [])
        for symbol, join in list(joins.items()):
            if join.get("date") != day.isoformat():
                done.append(symbol)
                continue
            buy_px = join.get("buy_px")
            sell_px = join.get("sell_px")
            if not buy_px or not sell_px:
                continue
            pnl = (sell_px / float(buy_px) - 1.0) * 100.0
            rounds.append({
                "symbol": symbol,
                "sell_px": round(float(sell_px), 4),
                "buy_px": round(float(buy_px), 4),
                "qty": int(join.get("qty") or 0),
                "pnl_pct": round(pnl, 4),
                "pnl_amount": round((float(sell_px) - float(buy_px)) * int(join.get("qty") or 0), 2),
                "at": cn_now().isoformat(),
            })
            done.append(symbol)
        for symbol in done:
            joins.pop(symbol, None)
        state["joins"] = joins
        state["rounds"] = rounds[-200:]
        return state

    def loop(self) -> None:
        while not self.stopping.is_set():
            try:
                interval = store.load_config(self.data_dir).get("interval_seconds", 30)
            except Exception:  # noqa: BLE001
                interval = 30
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                logger.exception("intraday_t tick 失败")
            self.stopping.wait(max(5, int(interval)))

    # ── 账户准备 ────────────────────────────────────────

    def ensure_account(self, account_id: str, name: str, initial_cash: float) -> dict:
        """创建（或返回已存在的）本扩展专用模拟账户。

        **只建新账户，绝不改动已有账户的现金/持仓/参数** —— `paper.create_account`
        对已存在 id 是幂等的（原样返回，不覆盖）。
        """
        return paper.create_account(
            self.data_dir, initial_cash, account_id=account_id, name=name,
        )

    def status(self) -> dict:
        config = store.load_config(self.data_dir)
        state = store.load_state(self.data_dir)
        accounts = []
        for account_id in config.get("accounts") or []:
            acc = paper.get_account(self.data_dir, account_id)
            if acc is None:
                accounts.append({"id": account_id, "missing": True})
                continue
            try:
                ov = paper.overview(self.data_dir, account_id=account_id, valuation="daily")
            except Exception:  # noqa: BLE001
                ov = {}
            accounts.append({
                "id": account_id,
                "name": acc.get("name"),
                "status": acc.get("status"),
                "initial_cash": acc.get("initial_cash"),
                "cash": acc.get("cash"),
                "total": ov.get("total"),
                "total_pnl": ov.get("total_pnl"),
                "day_pnl": ov.get("day_pnl"),
                "positions": len([p for p in (ov.get("holdings") or []) if (p.get("qty") or 0) > 0]),
            })
        return {
            "config": config,
            "state": state,
            "accounts": accounts,
            "gate": self.gate(),
            "now": cn_now().isoformat(timespec="seconds"),
        }
