"""雪球跟单的后台轮询与路由。

设计（与 live_trader 保持同一套骨架）:
  - 后台线程 `loop()` 每 `interval_seconds` 跑一次 `tick()`, 只读雪球 + 写模拟盘;
  - **只在 A 股连续竞价时段轮询** (v0.3.67): 收盘后/周末/法定节假日完全不请求
    雪球接口, 免得被限流。判定见 `session_gate()` —— 周几 → 连续竞价时段 →
    交易日探针 (`trading_day.is_trading_day`, 未知按交易日放行);
  - `tick()` 对每个 enabled 目标: 取组合详情 → 若有新调仓 id 且未执行过 →
    按目标权重建单 → 记指纹; 异常只写 last_message, 不中断其它目标;
  - 手动 `POST /run` 与 `POST /targets/{id}/run` **不受时段闸门限制** —— 那是
    用户主动点的「现在就跟一次」, 收盘后用来补单是合理需求;
  - 使用 sqlite EXCLUSIVE 租约, 保证只有一个进程在跟单 (NAS + 本机会同时跑,
    但两台的数据目录是独立的, 所以各自加锁即可)。

铁律: 只写模拟盘, 卖出不打折。
"""
from __future__ import annotations

import logging
import threading
import time
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app import market_time
from app.market_time import CN_TZ, cn_now
from app.services import trading_day
from app.strategy import paper

from . import engine, store
from .client import XueqiuClient, XueqiuError
from .login_browser import LoginError, LoginSession

logger = logging.getLogger(__name__)

_STATE: dict[str, Any] = {"service": None}

#: 连续竞价的开始时刻 (北京时间) —— 用来算「下次什么时候再开始轮询」。
_SESSION_STARTS = (dt_time(9, 30), dt_time(13, 0))

#: 非交易时段单次最长空转 (秒)。门控本身会算出「距下次开盘还有多久」, 但仍夹这个上限:
#: `trading_day.is_trading_day()` 可能返回 None (未知), 且节假日不会体现在
#: 周几判断里 —— 长睡一次错过开盘比多醒几次糟得多, 30 分钟复检一次最稳。
_IDLE_MAX_SLEEP = 1800

#: 启动后先等多久再开始第一轮 (秒) —— 让行情/维表初始化完, 避免刚起容器就抢资源。
_STARTUP_WAIT = 20

#: 连续失败退避: 最多翻几倍、翻倍后上限多少秒 (v0.3.83, 见 `loop()`)。
#: 10 秒间隔 × 2^5 = 320 秒, 用 `_MAX_BACKOFF_INTERVAL` 夹到 300 秒。
_MAX_BACKOFF_STREAK = 5
_MAX_BACKOFF_INTERVAL = 300

#: 判断「配置里已存的 cookie 是不是登录态」时看这几个键 (v0.3.74, 用户 m42323)。
#: 只用来给界面显示, 不参与任何请求 —— cookie 真伪由雪球接口说了算。
_COOKIE_HINT_KEYS = ("xq_a_token", "xqat", "xq_is_login", "u", "xq_r_token")

#: 当天跟单记录最多保留多少条 (v0.3.80, 用户 m44862)。间隔 60 秒时一天理论最多
#: 240 轮, 每轮可能几十笔 —— 不封顶会把 target JSON 撑到没法读。200 条足够
#: 覆盖任何真实组合的一天调仓量。
_MAX_DAY_ORDERS = 200


def _next_session_start(now: datetime) -> datetime:
    """严格晚于 now 的最近一个连续竞价开始时刻 (工作日 09:30 / 13:00)。

    周末直接跳过 (零成本); 法定节假日这里看不出来, 由调用方的睡眠上限兜底。
    """
    tz = now.tzinfo or CN_TZ
    for offset in range(0, 8):
        day = now.date() + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        for start in _SESSION_STARTS:
            cand = datetime.combine(day, start, tzinfo=tz)
            if cand > now:
                return cand
    return now + timedelta(days=1)



class XueqiuFollowService:
    def __init__(self, data_dir: Path, quote_service=None, repo=None) -> None:
        self.data_dir = Path(data_dir)
        self.quote_service = quote_service
        self.repo = repo
        self.stopping = threading.Event()
        self._last_tick_at: float | None = None
        self._last_error: str | None = None
        #: v0.3.83: 上一轮 tick 实际耗时 (秒), 以及下一次 tick 的 epoch 时刻 —— 给界面
        #: 显示「跑一轮花多久 / 下次几秒后」。间隔压到 10 秒后这两个数字很关键:
        #: 若单轮耗时接近间隔, 实际频率就被拖慢, 靠它才看得出来。
        self._last_tick_elapsed: float | None = None
        self._next_tick_at: float | None = None
        #: 连续出错轮数, 驱动 `poll_interval(backoff=True)` 的自适应退避。
        self._fail_streak: int = 0
        # v0.3.72 (用户 m41668 第二条): 浏览器登录窗口。只有本机 (Windows 有桌面)
        # 能起; NAS 上 start() 会直接给出可读降级提示, 不影响其它功能。
        self._login: LoginSession | None = None
        #: 远程兜底价缓存 (按实例持有 —— 类级共享会让测试之间互相污染)。
        self._remote_px_cache: dict[str, tuple[float, float]] = {}

    # ---------- 登录 ----------

    def login_session(self) -> LoginSession:
        if self._login is None:
            self._login = LoginSession(self.data_dir, on_cookie=self._save_cookie)
        return self._login

    def _save_cookie(self, cookie: str) -> None:
        """登录成功后把 cookie 写进全局配置 (失败只记日志, 不影响返回)。"""
        store.save_config(self.data_dir, {"cookie": cookie})

    def login_state(self) -> dict:
        try:
            state = self.login_session().status()
        except Exception as exc:  # noqa: BLE001 — 状态接口永不抛
            return {"state": "failed", "message": f"登录模块不可用: {exc}", "cookie_len": 0}
        # v0.3.74 (用户 m42323): 「登录成功 / 取回 cookie 的提示不够明确」。
        # 除了本次登录窗口的状态, 再带上配置里「当前是否已有登录 cookie」,
        # 这样用户关掉弹窗再打开、或换了浏览器, 也能一眼看到登录态还在不在。
        try:
            cfg = store.load_config(self.data_dir) or {}
            saved = str(cfg.get("cookie") or "")
        except Exception:  # noqa: BLE001
            saved = ""
        state["saved"] = bool(saved)
        state["saved_len"] = len(saved)
        state["saved_keys"] = [k for k in _COOKIE_HINT_KEYS if f"{k}=" in saved]
        return state

    # ---------- 名称 ----------

    def name_map(self, symbols: list[str]) -> dict[str, str]:
        """本地维表里的 {symbol: name} (只读缓存, 失败返回空)。

        v0.3.69 (用户 m40929 第一条): 雪球有些调仓明细的 `stock_name` 是 null,
        光靠它补名称仍会漏。这里用项目自己的维表兜一层, 保证订单/成交流水里
        一定带得出中文名; 拿不到就保持 None, 不影响下单。
        """
        wanted = [s for s in {(s or "").upper() for s in symbols} if s]
        if not wanted or self.repo is None:
            return {}
        try:
            return dict(self.repo.get_name_map(wanted) or {})
        except Exception as exc:  # noqa: BLE001 — 名称只是展示增强
            logger.info("xueqiu_follow 取名称映射失败: %s", exc)
            return {}

    # ---------- 行情 ----------

    def _snapshot(self) -> dict[str, float]:
        """当前价快照。拿不到就退回日线收盘, 再不行让调用方按持仓价兜底。

        v0.3.72 修的真 bug (用户 m41668 第一条排查发现): 原来这里调
        `svc.snapshot()`, 而 `QuoteService` **根本没有这个方法** —— 于是每次
        「跟一次」都抛 `'QuoteService' object has no attribute 'snapshot'`,
        被 except 吞成一条 WARNING, prices 恒空, 每只票都得走 `_fallback_price`
        去翻 12 天日线。功能上靠兜底还能work, 但既慢又多打了一圈磁盘。

        正确入口是 `get_quotes_compat()` (返回 DataFrame, `close` 已别名为
        `last_price`), 拿 `symbol → close` 即可。
        """
        prices: dict[str, float] = {}
        svc = self.quote_service
        if svc is None:
            return prices
        try:
            df = svc.get_quotes_compat()
        except Exception as exc:  # noqa: BLE001
            logger.warning("xueqiu_follow 取实时快照失败: %s", exc)
            return prices
        try:
            if df is None or df.is_empty():
                return prices
            cols = set(df.columns)
            if "symbol" not in cols:
                return prices
            px_col = "last_price" if "last_price" in cols else ("close" if "close" in cols else None)
            if px_col is None:
                return prices
            for sym, px in zip(df["symbol"].to_list(), df[px_col].to_list()):
                try:
                    value = float(px)
                except (TypeError, ValueError):
                    continue
                if value > 0:
                    prices[str(sym).upper()] = value
        except Exception as exc:  # noqa: BLE001
            logger.warning("xueqiu_follow 解析实时快照失败: %s", exc)
        return prices

    #: 兜底找收盘价时最多往前翻几个自然日 (覆盖周末 + 长假前半段)。
    _FALLBACK_LOOKBACK_DAYS = 12

    #: 本地日线按 asset_type 分表取样, 按顺序尝试。
    #:
    #: v0.3.76 (用户 m42898 现场): 原来只查 "stock" 一种。雪球组合里常带货币
    #: ETF (实测 ZH3259672 持有 1% 的 511880 银华日利), 它只可能在 kline_etf_daily
    #: 里; 只查 stock 表必然拿不到价 → plan_orders 记一句「511880.SH 无最新价」
    #: → 整次跟单被判定成 error, 卡片永远挂红。
    _FALLBACK_KINDS = ("stock", "etf")

    #: 远程兜底价缓存: symbol → (取回时刻, 价格)。60 秒内不重复打接口。
    _REMOTE_PX_TTL = 60.0

    @staticmethod
    def _tencent_symbol(symbol: str) -> str:
        """511880.SH → sh511880; 000300.SH → sh000300; 已带 sh/sz 前缀的原样返回。"""
        s = str(symbol or "").strip().upper()
        if not s:
            return ""
        if s.startswith(("SH", "SZ")):
            return s.lower()
        if "." in s:
            code, _, market = s.partition(".")
            return ("sh" if market.startswith("SH") else "sz") + code
        return s.lower()

    def _remote_price(self, symbol: str) -> float:
        """本地日线查不到时, 用腾讯免费日K的最后一根收盘价兜底。

        v0.3.76 (用户 m42898): ETF/指数在本地日线库里经常整段缺失 (实测
        kline_etf_daily 全表都搜不到 511880), 而腾讯这个公开接口对股票/ETF/
        指数都能返回日K —— 同一套兜底链 `index_daily_free` 已经在生产上用着,
        这里只是**取价**, 不写库, 不动任何行情表。
        """
        now = time.time()
        cached = self._remote_px_cache.get(symbol)
        if cached and now - cached[0] < self._REMOTE_PX_TTL:
            return cached[1]
        price = 0.0
        try:
            from app.services.index_daily_free import fetch_tencent_daily, to_kline_frame

            ts = self._tencent_symbol(symbol)
            if ts:
                rows = fetch_tencent_daily(ts, bars=3)
                if rows:
                    frame = to_kline_frame(rows, symbol)
                    if not frame.is_empty():
                        last = frame.sort("date").tail(1).to_dicts()[0]
                        price = float(last.get("close") or 0.0)
        except Exception as exc:  # noqa: BLE001 — 兜底链永不抛
            logger.info("xueqiu_follow 远程兜底价失败 %s: %s", symbol, exc)
            price = 0.0
        self._remote_px_cache[symbol] = (now, price)
        return price

    def _fallback_price(self, symbol: str) -> float:
        """本地日线收盘价兜底 —— 今天没有就往前翻最近一个交易日。

        v0.3.70 补充 (用户 m40929 第一条回归的同一现场): 原来只读「今天」这一根,
        收盘后/夜里/周末/节假日「今天」根本没有 K 线 → 返回 0 → 这笔标的不下单,
        界面留一句「XXX 无最新价」。可雪球那边早就成交了, 用户点「跟一次」看到的
        就是「明明有调仓却没跟成」。改成往前翻最多 12 个自然日, 拿到最近收盘价
        就足以给 `plan_orders` 定价 (跟单本来就是按权重反推股数, 差一两个点不影响)。

        v0.3.76 (用户 m42898): 按 `_FALLBACK_KINDS` 依次查 stock / etf 两张表
        (ETF 只可能在 kline_etf_daily 里), 两张都没有再用腾讯免费日K兜底
        (`_remote_price`)。这样货币 ETF、指数这类本地日线库整段缺失的标的
        也能拿到价, 不再把整次跟单判成 error。
        """
        try:
            from datetime import date, timedelta

            from app.market_time import cn_today
            from app.strategy import paper as _paper

            today = cn_today()
            for kind in self._FALLBACK_KINDS:
                for back in range(self._FALLBACK_LOOKBACK_DAYS):
                    day = today - timedelta(days=back)
                    try:
                        bar = _paper.read_daily_bar(
                            self.data_dir, symbol, kind, day.isoformat())
                    except Exception:  # noqa: BLE001
                        continue
                    if bar:
                        px = float(bar.get("close") or 0.0)
                        if px > 0:
                            return px
            remote = self._remote_price(symbol)
            if remote > 0:
                return remote
        except Exception:  # noqa: BLE001
            pass
        return 0.0

    # ---------- 单目标 ----------

    def sync_target(self, target: dict, *, client: XueqiuClient, prices: dict[str, float]) -> dict:
        tid = str(target.get("id"))
        cube = str(target.get("cube_symbol") or "").upper()
        account = str(target.get("account") or "")
        cube_name = str(target.get("cube_name") or "").strip() or cube
        user_name = str(target.get("user_name") or "").strip()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S%z")

        def record(status: str, message: str, orders: list | None = None) -> dict:
            patch = {
                "last_check_at": now_iso,
                "last_status": status,
                "last_message": message,
            }
            if orders is not None:
                patch["last_orders"], patch["last_orders_day"] = self._merge_day_orders(
                    tid, orders
                )
            saved = store.save_target(self.data_dir, tid, patch)
            # v0.3.68 (用户 m40611 第三条): 结果里带上「哪个组合 / 谁来的人」,
            # 前端「跟一次」的返回与跟单记录就不用再自己去反查 target。
            return {"id": tid, "cube": cube, "cube_name": cube_name,
                    "user_name": user_name, "account": account, "status": status,
                    "message": message, "orders": orders or [], "target": saved}

        if not cube:
            return record("skipped", "没有配置组合代码")
        if not account:
            return record("skipped", "没有选择模拟盘账户")
        acc = paper.get_account(self.data_dir, account)
        if acc is None:
            return record("error", f"模拟盘账户 {account} 不存在")

        try:
            detail = client.cube_detail(cube)
        except XueqiuError as exc:
            return record("error", f"读取组合失败: {exc}")

        # v0.3.79 (用户 m44475 第二条): 把「组合当天完整持仓」快照落到 target 上,
        # 界面直接展示, 不必每次刷新都去打雪球接口 (限流很紧)。
        # 放在这里而不是下单之后: 哪怕这次「无新调仓」「现金不足」也照样能看到
        # 组合现在到底持了什么 —— 那正是用户抱怨的地方。
        holdings_snapshot = detail.get("holdings") or []
        if holdings_snapshot:
            try:
                store.save_target(self.data_dir, tid, {
                    "last_holdings": [
                        {
                            "symbol": str(h.get("symbol") or "").upper(),
                            "name": h.get("name"),
                            "weight": float(h.get("weight") or 0.0),
                            "industry": h.get("industry"),
                        }
                        for h in holdings_snapshot
                    ],
                    "last_holdings_source": detail.get("holdings_source"),
                    "last_holdings_at": now_iso,
                })
            except Exception as exc:  # noqa: BLE001 — 快照只是展示增强
                logger.info("雪球目标 %s 保存持仓快照失败: %s", tid, exc)

        rb_id = detail.get("last_success_rb_id") or detail.get("last_rb_id")
        # v0.3.72 (用户 m41668 第一条): 指纹要比「世代」—— 目标是删了重建的,
        # created_at 就变了, 老指纹自动作废, 必须重新跟一次。老目标（没有
        # created_at 的）在这里补一个, 顺带让它在升级后强制重新评估一次。
        born = store.ensure_created_at(self.data_dir, tid)
        if rb_id and store.is_applied(self.data_dir, tid, rb_id, born=born):
            return record("ok", f"无新调仓 (已跟随到 {rb_id})")
        if not rb_id:
            return record("skipped", "组合还没有调仓记录")

        try:
            rebalance = client.cube_rebalance(rb_id)
        except XueqiuError as exc:
            rebalance = {}
            logger.info("雪球目标 %s 读调仓明细失败 (继续按组合详情): %s", tid, exc)

        holdings = detail.get("holdings") or []
        holdings_full = bool(holdings)
        positions = paper.load_positions(self.data_dir, account)
        # v0.3.77 (用户 m43195 现场): `pos` 里**没有 `symbol` 字段** (持仓是按
        # symbol 做 key 的 dict, 值里只有 asset_type/qty/avg_cost/available_qty/
        # lots/name), 原来传给 `_px` 时 `pos.get("symbol")` 恒为空串 →
        # `prices` 查不到 → 一路退回 `avg_cost`。用成本价当总资产, 会把「账户
        # 已经涨了不少」的仓位算小, 于是目标市值偏低、清仓/减仓判断跟着偏。
        total_asset = float(acc.get("cash") or 0.0) + sum(
            int(p.get("qty") or 0) * _px(p, prices, self._fallback_price, symbol=sym)
            for sym, p in positions.items()
        )
        cash = float(acc.get("cash") or 0.0)

        # v0.3.77 (用户 m43462「每次去更新的时候, 可以查一下当天的调仓历史」):
        # 从最新一笔往回走, 把**还没跟过**的调仓全部拿出来。链在遇到已跟过的那笔
        # 就停, 所以一次同步只有 1~3 个请求。
        #
        # 注意「已跟过」必须按**世代**过滤 (v0.3.72 的老坑): 目标是删了重建的,
        # 旧世代的 rb_ids 不能算数, 否则重建后第一次「跟一次」会被旧指纹挡住,
        # 直接返回「无新调仓」—— 那正是用户 m41668 第一条报的现象。
        applied = store.load_applied(self.data_dir).get(tid) or {}
        if str(applied.get("born") or "") == str(born or ""):
            applied_ids = [str(x) for x in (applied.get("rb_ids") or [])]
        else:
            applied_ids = []
        try:
            pending = client.pending_rebalances(rb_id, applied_ids)
        except XueqiuError as exc:
            logger.info("雪球目标 %s 读调仓链失败, 退回单笔跟随: %s", tid, exc)
            pending = [rebalance] if rebalance else []
        if not pending and not holdings_full:
            return record("ok", f"无新调仓 (已跟随到 {rb_id})")

        # 把 pending 窗口里所有调仓的逐笔变动合起来 —— 同一只票被改过多次时,
        # **最后一次的目标权重**就是它现在的目标 ("从历史持仓里找到今天的变动")。
        # 没在这个窗口里出现过的票: 权重不变, 一律不动 (用户 m43659 第一条:
        # 「有之前的持仓的就根据持仓比例卖, 没有变动就不卖」)。
        touched: dict[str, float] = {}
        trade_names: dict[str, str] = {}
        for reb in pending:
            for t in (reb.get("trades") or []):
                sym = str(t.get("symbol") or "").upper()
                if not sym:
                    continue
                try:
                    w = float(t.get("target_weight") or 0.0)
                except (TypeError, ValueError):
                    w = 0.0
                touched[sym] = w
                nm = str(t.get("name") or "").strip()
                if nm:
                    trade_names[sym] = nm

        if holdings_full:
            # 有完整持仓 → 按最新状态整体重建一次, 多笔 pending 直接收敛到最后
            # 一笔的目标, 不会来回买卖。
            only_symbols = None
            mark_ids = [str(pending[-1].get("rb_id"))] if pending else [str(rb_id)]
        else:
            if not touched:
                return record(
                    "error",
                    f"读不到组合持仓 (调仓 {rb_id}); 雪球这次没给出持仓明细, 稍后会自动重试, 不会记成已跟随",
                )
            # 增量模式: 只对这次窗口里提到过的票下差量单; 权重归 0 的票 = 组合
            # 已经清掉它 (用户看到的「没有名字了」), 由卖出循环全部卖掉。
            holdings = [
                {"symbol": s, "name": trade_names.get(s), "weight": w}
                for s, w in touched.items() if w > 0
            ]
            only_symbols = set(touched)
            mark_ids = [str(p.get("rb_id")) for p in pending if p.get("rb_id")] or [str(rb_id)]

        resolved: dict[str, float] = {}
        for row in holdings:
            sym = str(row.get("symbol") or "").upper()
            if not sym:
                continue
            px = float(prices.get(sym) or 0.0) or self._fallback_price(sym)
            if px > 0:
                resolved[sym] = px

        # v0.3.69 补充 (用户 m40929 第一条回归): 夜里/收盘后本地日线没有当天 K 线,
        # `_fallback_price` 返回 0 → `plan_orders` 算 0 笔 → 界面又是一句
        # 「无需要调整的持仓」, 用户以为没跟成。雪球调仓明细里带着这笔的实际
        # 成交价 (`trades[*].price`), 拿它兜底, 不能因为本地缺价就不下单。
        for reb in pending:
            for trade in (reb.get("trades") or []):
                sym = str(trade.get("symbol") or "").upper()
                if not sym or resolved.get(sym):
                    continue
                try:
                    trade_px = float(trade.get("price") or 0.0)
                except (TypeError, ValueError):
                    trade_px = 0.0
                if trade_px > 0:
                    resolved[sym] = trade_px

        # v0.3.76 (用户 m42898 同源问题): 账户手里有、但这次 holdings / trades 里
        # 都没出现的标的 (典型: 组合已经把这只 ETF 清掉了, 我们这边还拿着),
        # 卖出方向也得有价 —— 否则 `engine.plan_orders` 里
        # `qty * price < min_order_value` 恒成立, 这笔清仓单会被静默跳过。
        for sym in (positions or {}):
            key = str(sym or "").upper()
            if not key or resolved.get(key):
                continue
            px = float(prices.get(key) or 0.0) or self._fallback_price(key)
            if px > 0:
                resolved[key] = px

        # v0.3.69 (用户 m40929 第一条): 雪球有时不给 stock_name, 用本地维表补齐,
        # 这样「只有号码没名字」在 exe 和 NAS 上都不会再出现。
        missing = [str(r.get("symbol") or "").upper() for r in holdings if not r.get("name")]
        if missing:
            fallback_names = self.name_map(missing)
            if fallback_names:
                for row in holdings:
                    sym = str(row.get("symbol") or "").upper()
                    if not row.get("name") and fallback_names.get(sym):
                        row["name"] = fallback_names[sym]

        # v0.3.80 (用户 m44929 第一条): 组合在卖、我们却在买 —— 根因是
        # `plan_orders` 只看「目标权重 vs 当前持仓」, 看不出组合的**动作方向**。
        # 实测 2026-11-24 龙归一当天: 组合把 000819 从 50.34% 清到 0、把 002086
        # 从 48.05% 减到 1%, 而我们模拟盘当时还是空仓 (前一批单子收盘后才撮合),
        # 于是算出「目标 1% - 持仓 0 = 买 1%」, 4 笔全是买入、一笔卖出都没有。
        # 这里按 pending 窗口里每只票的 prev_weight -> target_weight 判断方向:
        # 组合在降权(prev > target)而我们手上没有这只票时, 本次不许买。
        no_buy: set[str] = set()
        for reb in pending:
            for trade in (reb.get("trades") or []):
                sym = str(trade.get("symbol") or "").upper()
                if not sym:
                    continue
                try:
                    prev_w = float(trade.get("prev_weight") or 0.0)
                    tgt_w = float(trade.get("target_weight") or 0.0)
                except (TypeError, ValueError):
                    continue
                if prev_w > tgt_w:
                    no_buy.add(sym)
                elif tgt_w > prev_w:
                    no_buy.discard(sym)

        # v0.3.81 (用户 m45323): 把**本账户已挂出、还没成交**的单量交给 planner。
        # 雪球跟单用的是市价单, 下单当天不撮合, 所以下一轮读到的 `positions`
        # 里这只票还是 0 股 —— 不带在途量的话每轮都会把同一只票再买一遍。
        # 实测 2026-11-25 龙归一 603030 连挂 5 轮 (230900/229600/225900/…),
        # 现金被自己挤空, 组合真正要的 301391 / 600576 反而永远「资金不足」。
        # 排在最前面的一步: **组合已经不要的票, 挂着的买单先撤掉** —— 否则
        # 那张单迟早会成交, 我们等于继续往组合已经清掉的票里加仓。
        stale_buys = self._cancel_stale_buys(
            account=account,
            holdings=holdings,
            no_buy=no_buy,
            holdings_full=holdings_full,
            tid=tid,
        )
        pending_buys: dict[str, int] = {}
        pending_sells: dict[str, int] = {}
        try:
            for o in paper.load_orders(self.data_dir, account):
                if str(o.get("status") or "") != "pending":
                    continue
                sym_o = str(o.get("symbol") or "").upper()
                qty_o = int(o.get("qty") or 0)
                if not sym_o or qty_o <= 0:
                    continue
                if str(o.get("side") or "") == "buy":
                    pending_buys[sym_o] = pending_buys.get(sym_o, 0) + qty_o
                else:
                    pending_sells[sym_o] = pending_sells.get(sym_o, 0) + qty_o
        except Exception as exc:  # noqa: BLE001 — 读不到在途单就退回老行为
            logger.info("雪球目标 %s 读在途委托失败 (按无在途处理): %s", tid, exc)

        orders, warn = engine.plan_orders(
            self.data_dir,
            account_id=account,
            holdings=holdings,
            positions=positions,
            total_asset=total_asset,
            cash=cash,
            cash_reserve_pct=float(target.get("cash_reserve_pct") or 0.0),
            min_order_value=float(target.get("min_order_value") or 0.0),
            prices=resolved,
            only_symbols=only_symbols,
            no_buy_symbols=no_buy,
            pending_buys=pending_buys,
            pending_sells=pending_sells,
        )

        # 卖出方向的名字来自「当前持仓」, 持仓里也可能没有名称 —— 再补一次。
        miss2 = [str(o.get("symbol") or "").upper() for o in orders if not o.get("name")]
        if miss2:
            fallback_names = self.name_map(miss2)
            for o in orders:
                sym = str(o.get("symbol") or "").upper()
                if not o.get("name") and fallback_names.get(sym):
                    o["name"] = fallback_names[sym]

        # v0.3.80 (用户 m44929 第三条): 跟单记录要能一眼看出「组合这次是买还是卖」。
        # 把雪球调仓里这只票的 prev_weight -> target_weight 挂到每一单上, 界面
        # 直接显示「组合 50.34% → 0%」, 就不会再出现「组合明明在卖、单子写着买」
        # 却看不出谁对谁错的情况。
        combo_from_to: dict[str, tuple[float, float]] = {}
        for reb in pending:
            for trade in (reb.get("trades") or []):
                sym = str(trade.get("symbol") or "").upper()
                if not sym:
                    continue
                try:
                    combo_from_to[sym] = (
                        float(trade.get("prev_weight") or 0.0),
                        float(trade.get("target_weight") or 0.0),
                    )
                except (TypeError, ValueError):
                    continue
        for o in orders:
            sym = str(o.get("symbol") or "").upper()
            pair = combo_from_to.get(sym)
            if pair:
                o["combo_from"] = round(pair[0], 2)
                o["combo_to"] = round(pair[1], 2)

        dry = bool(target.get("dry_run")) or bool(store.load_config(self.data_dir).get("dry_run"))
        results = engine.apply_orders(
            self.data_dir,
            account_id=account,
            orders=orders,
            target=target,
            dry_run=dry,
            rb_id=mark_ids[-1] if mark_ids else rb_id,
            cube_name=str(detail.get("name") or cube_name or cube),
        )
        summary = engine.summarize(results)
        if warn:
            summary = f"{summary}; {warn}"

        # v0.3.69 补充 (用户 m40929 第二条回归): 「一笔都没下」有两种情况必须分开 ——
        #   a) 本来就不用调 (orders 空且 warn 空): 记指纹, 下次直接说「无新调仓」, 对;
        #   b) 有标的因为缺价/缺钱没下成 (orders 空但 warn 不空): 这是数据问题,
        #      绝不能记指纹 —— 记了之后这次调仓就永远补不上了, 用户看到的就是
        #      「跟一次没反应, 再跟就说无新调仓, 记录里啥也没有」。
        if not orders and warn:
            return record("error", summary)

        store.mark_applied(
            self.data_dir,
            tid,
            mark_ids[-1] if mark_ids else rb_id,
            summary={"rb_id": str(mark_ids[-1] if mark_ids else rb_id), "at": now_iso,
                     "orders": len(results), "dry_run": dry},
            born=born,
        )
        # v0.3.77 (用户 m43462): 一天里跟过多笔时, 前几笔也要记进指纹, 否则下次
        # 同步又会在链上把它们当成「没跟过」重放一遍。
        for mid in (mark_ids[:-1] if mark_ids else []):
            store.mark_applied(self.data_dir, tid, mid, born=born)
        # v0.3.72: 0 笔时不要把 last_orders 覆盖成空数组 —— 界面上「跟单记录」会
        # 瞬间变空, 用户以为记录丢了。record() 只在 orders 非 None 时写, 传 None
        # 就保留上一次的记录。
        return record("ok", summary, results or None)

    # ---------- 全量 ----------

    def tick(self, *, force: bool = False) -> dict:
        cfg = store.load_config(self.data_dir)
        if not cfg.get("enabled"):
            return {"enabled": False, "results": [], "message": "跟单总开关未开启"}
        targets = [t for t in store.list_targets(self.data_dir) if t.get("enabled")]
        if not targets:
            return {"enabled": True, "results": [], "message": "没有启用的跟随目标"}
        client = XueqiuClient(str(cfg.get("cookie") or ""))
        prices = self._snapshot()
        results = []
        for target in targets:
            try:
                results.append(self.sync_target(target, client=client, prices=prices))
            except Exception as exc:  # noqa: BLE001
                logger.exception("xueqiu_follow 目标 %s 失败", target.get("id"))
                results.append({
                    "id": target.get("id"),
                    "status": "error",
                    "message": f"{type(exc).__name__}: {exc}",
                    "orders": [],
                })
        self._last_tick_at = time.time()
        errors = [r for r in results if r.get("status") == "error"]
        self._last_error = errors[0]["message"] if errors else None
        return {"enabled": True, "results": results, "message": engine.summarize(
            [o for r in results for o in (r.get("orders") or [])]
        )}

    def loop(self) -> None:
        # 启动后先等 20 秒, 让行情/维表初始化完, 避免刚起容器就抢资源
        if self.stopping.wait(_STARTUP_WAIT):
            return
        while not self.stopping.is_set():
            gate = self.session_gate()
            if not gate["active"]:
                # 非交易时段完全不请求雪球 (用户 2026-11-19: 收盘后别再请求, 免得被限流)
                self._fail_streak = 0
                self.stopping.wait(float(gate["sleep_seconds"]))
                continue
            started = time.monotonic()
            try:
                result = self.tick()
            except Exception:  # noqa: BLE001
                logger.exception("xueqiu_follow tick failed")
                result = {"results": [{"status": "error", "message": "tick 异常"}]}
            self._last_tick_elapsed = round(time.monotonic() - started, 2)
            errors = [r for r in (result.get("results") or []) if r.get("status") == "error"]
            # v0.3.83 (用户 m46478 / m46516): 间隔降到 10 秒之后必须自己会「松手」。
            # 连续有目标报错 (多半是雪球风控/连不上) 就把间隔翻倍, 最多拉到 10 倍且
            # 不超过 5 分钟; 一轮全成功立刻归零回到配置值。这样既满足「跑得快」,
            # 又不会在真被限流时把雪球打成仇人。
            if errors:
                self._fail_streak = min(self._fail_streak + 1, _MAX_BACKOFF_STREAK)
            else:
                self._fail_streak = 0
            interval = self.poll_interval(backoff=True)
            self._next_tick_at = time.time() + interval
            self.stopping.wait(self._tick_delay(interval))

    def poll_interval(self, *, backoff: bool = False) -> int:
        """当前轮询间隔 (秒), 走 store 的夹紧规则 (10 ~ 86400)。

        `backoff=True` 时按连续失败次数翻倍 (人工「跟一次」与状态展示用不到)。
        """
        try:
            base = store._clamp_interval(store.load_config(self.data_dir).get("interval_seconds"))
        except Exception:  # noqa: BLE001
            base = int(store.DEFAULT_CONFIG["interval_seconds"])
        if not backoff or not self._fail_streak:
            return base
        grown = base * (2 ** min(self._fail_streak, _MAX_BACKOFF_STREAK))
        return int(min(_MAX_BACKOFF_INTERVAL, max(base, grown)))

    def _tick_delay(self, interval: int) -> float:
        """把下一次 tick 对齐到整 interval 边界 (相对 epoch)。

        v0.3.83: 用户要「本机与 NAS 独立各跑一份, 但两边跟出来不能差太多」。
        两端钟表都由 NTP 同步, 只要 tick 发生在同一条 wall-clock 网格上
        (例如每 10 秒的 :00), 两边拿到的实时价就是同一时刻的价 —— 这比「各自
        从进程启动那刻起每隔 10 秒」少一层系统性错位。已在等待里扣掉本轮耗时,
        本轮跑得慢时也不会把等待叠加成双倍间隔。
        """
        if interval <= 0:
            return 0.0
        now = time.time()
        delay = interval - (now % interval)
        return float(min(delay, interval))

    def session_gate(self, now: datetime | None = None) -> dict:
        """现在该不该请求雪球。

        只在 A 股连续竞价时段 (工作日 09:30-11:30 / 13:00-15:00) 轮询:
          1. 周末零成本直接判休市 (`in_continuous_session` 已含周几判断);
          2. 工作日盘中还要过一道交易日探针 `trading_day.is_trading_day()` ——
             法定节假日同样是「工作日」, 不加这道闸门会在假期里空跑一整天;
             探针返回 `None` (未知) 时按交易日处理, 宁可多请求也不漏跟;
          3. 非交易时段返回「离下次开盘还有多久」, 但夹 30 分钟上限,
             让探针的未知结论有机会被复检。
        """
        now = now or cn_now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=CN_TZ)
        if now.weekday() >= 5:
            return {
                "active": False,
                "reason": "周末休市",
                "sleep_seconds": self._idle_sleep(now),
            }
        if not market_time.in_continuous_session(now):
            return {
                "active": False,
                "reason": "非交易时段",
                "sleep_seconds": self._idle_sleep(now),
            }
        verdict = trading_day.is_trading_day(now)
        if verdict is False:
            return {
                "active": False,
                "reason": "今天休市 (交易日历判定)",
                "sleep_seconds": self._idle_sleep(now),
            }
        return {"active": True, "reason": "交易时段", "sleep_seconds": 0}

    @staticmethod
    def _idle_sleep(now: datetime) -> int:
        gap = int((_next_session_start(now) - now).total_seconds())
        return max(60, min(_IDLE_MAX_SLEEP, gap))

    def status(self) -> dict:
        cfg = store.load_config(self.data_dir)
        targets = store.list_targets(self.data_dir)
        # v0.3.69 (用户 m40929 第一条): 0.3.68 及以前写进 last_orders 的记录没有
        # name / amount 字段, 界面因此一直只有代码。这里在返回前用本地维表补齐
        # 名称、用 qty × price 补出金额 —— 只改返回值, 不重写磁盘上的历史记录。
        self._enrich_last_orders(targets)
        # v0.3.72 (用户 m42054): 「目标已改成真实下单, 但模拟盘没买、记录还写着
        # 演练未下单」—— 根因是判定式 `target.dry_run or config.dry_run`, 全局
        # 演练开着时单目标切成真实也照样演练, 而界面上没有任何地方说这件事。
        # 这里把「实际会怎么走」算出来给界面, 让用户一眼看到是谁在挡。
        global_dry = bool(cfg.get("dry_run"))
        for t in targets:
            target_dry = bool(t.get("dry_run"))
            t["effective_dry_run"] = target_dry or global_dry
            if target_dry:
                t["dry_reason"] = "这个目标勾了「只演练」"
            elif global_dry:
                t["dry_reason"] = "全局「演练模式」还开着, 这个目标虽然设成真实下单, 实际仍只演练"
            else:
                t["dry_reason"] = None
        try:
            gate = self.session_gate()
        except Exception:  # noqa: BLE001
            gate = {"active": True, "reason": "时段判定失败, 按交易时段处理", "sleep_seconds": 0}
        return {
            "config": cfg,
            "targets": targets,
            "applied": store.load_applied(self.data_dir),
            "last_tick_at": self._last_tick_at,
            "last_error": self._last_error,
            "gate": gate,
            # v0.3.83 (用户 m46478 / m46516): 间隔压到 10 秒后, 界面必须能看出
            # 「实际按什么节奏在跑」—— 配置值、退避后的真实间隔、上一轮耗时、
            # 下次还剩几秒, 四项一起给, 免得用户以为设了 10 秒就真是 10 秒。
            "cadence": {
                "configured_seconds": store._clamp_interval(cfg.get("interval_seconds")),
                "effective_seconds": self.poll_interval(backoff=True),
                "min_seconds": store.MIN_INTERVAL_SECONDS,
                "last_tick_elapsed": self._last_tick_elapsed,
                "next_in_seconds": (
                    round(max(0.0, self._next_tick_at - time.time()), 1)
                    if self._next_tick_at else None
                ),
                "fail_streak": self._fail_streak,
            },
            # v0.3.72: 浏览器登录窗口的实时状态 (idle/waiting/success/failed…)
            "login": self.login_state(),
        }

    def _cancel_stale_buys(
        self,
        *,
        account: str,
        holdings: list[dict],
        no_buy: set[str],
        holdings_full: bool,
        tid: str,
    ) -> list[str]:
        """撤掉「组合已经不要了」的挂单买入 (v0.3.81, 用户 m45323)。

        现场 (2026-11-25 龙归一 ZH3636516):
          09:33 组合把 603030 从 55.09% 清到 0%, 但那一轮我们已经挂了
          「买 603030 230900 股」的市价单; 市价单当天不撮合, 下一轮又挂一张……
          到收盘 5 张买入单全成交, 账户反而持有 231400 股一个组合已经清掉的票。

        `plan_orders` 只负责「这一轮该下什么单」, 管不了**上一轮已经挂出去的单**。
        所以在这里补一刀: 组合当前目标里没有它 (或明确在降权) → 撤掉未成交的买单。

        保守条件 (任一不满足就一律不动, 宁可留着让人看见):
          1. 有完整持仓快照 (`holdings_full`) —— 只有这时才敢断言「组合不要它」;
          2. 该票不在目标权重里, 或者在 `no_buy` 里 (组合这次在减/清);
          3. 撤单失败只记日志, 不打断本次跟单。
        """
        if not holdings_full:
            return []
        wanted = {
            str(h.get("symbol") or "").upper()
            for h in holdings or []
            if float(h.get("weight") or 0.0) > 0
        }
        try:
            cand = paper.load_orders(self.data_dir, account)
        except Exception as exc:  # noqa: BLE001
            logger.info("雪球目标 %s 读取委托失败 (不撤单): %s", tid, exc)
            return []
        stale: list[str] = []
        for o in cand:
            if str(o.get("status") or "") != "pending":
                continue
            if str(o.get("side") or "") != "buy":
                continue
            if str(o.get("source") or "") != "xueqiu":
                # 只撤我们自己下的跟单, 手动单/策略单不碰
                continue
            sym = str(o.get("symbol") or "").upper()
            if not sym:
                continue
            if sym in wanted and sym not in no_buy:
                continue
            oid = str(o.get("id") or "")
            if not oid:
                continue
            try:
                cancelled, err = paper.cancel_order(self.data_dir, oid, account)
            except Exception as exc:  # noqa: BLE001
                logger.info("雪球目标 %s 撤单 %s 异常: %s", tid, oid, exc)
                continue
            if err:
                logger.info("雪球目标 %s 撤单 %s 失败: %s", tid, oid, err)
                continue
            if cancelled:
                stale.append(sym)
                logger.info(
                    "雪球目标 %s 撤销组合已不要的买单 %s %s (状态改为 cancelled)",
                    tid, oid, sym,
                )
        return stale

    def _merge_day_orders(self, tid: str, orders: list) -> tuple[list, str]:
        """把这一轮的订单**累加**到当天的记录上, 返回 (合并后的列表, 日期)。

        v0.3.80 (用户 m44862「当天的跟单记录都会显示在界面里吧」):
        原来 `record()` 写的是 `orders[:20]`, 也就是**整批覆盖** —— 一天跑多次
        时前一次的单子会被后一次顶掉。实测 2026-11-24 龙归一账户 `acc_mwnbhtyrt`
        当天有 5 笔雪球委托 (09:35 / 09:44 / 09:59 / 11:16 / 13:20), 而界面
        「跟单记录」只剩最后 1 笔, 用户只能去模拟盘委托台账里翻。

        现在的口径:
          * 同一天内的多次执行**累加** (新的一批追加在末尾), 界面能看到当天全部;
          * 跨自然日自动清空 (`last_orders_day` 与今天不同就只留今天这批);
          * 最多保留 `_MAX_DAY_ORDERS` 条, 超出丢最旧的 —— 防止一天跑上百轮
            (间隔 60 秒时理论最多 240 轮) 把 target JSON 撑爆;
          * 同一批里重复的 symbol+side+qty+price 不重复追加 (防御性去重)。
        """
        today = market_time.cn_today().isoformat()
        current = store.get_target(self.data_dir, tid) or {}
        kept: list = []
        day_mark = str(current.get("last_orders_day") or "")
        # 老记录 (0.3.79 及以前) 没有 last_orders_day, 但 last_check_at 带日期 ——
        # 用它判断那批是不是今天的, 免得升级后第一次跑就把今天的记录清空。
        if not day_mark:
            day_mark = str(current.get("last_check_at") or "")[:10]
        if day_mark == today:
            kept = [o for o in (current.get("last_orders") or []) if isinstance(o, dict)]

        def key(row: dict) -> tuple:
            return (
                str(row.get("symbol") or "").upper(),
                str(row.get("side") or ""),
                row.get("qty"),
                round(float(row.get("price") or 0.0), 4),
            )

        seen = {key(o) for o in kept}
        for row in orders or []:
            if not isinstance(row, dict):
                continue
            k = key(row)
            if k in seen:
                continue
            seen.add(k)
            kept.append(row)

        if len(kept) > _MAX_DAY_ORDERS:
            kept = kept[-_MAX_DAY_ORDERS:]
        return kept, today

    def _enrich_last_orders(self, targets: list[dict]) -> None:
        """就地给 last_orders 补 name / amount (缺失才补, 已有值不动)。"""
        rows = [
            row
            for t in targets
            for row in (t.get("last_orders") or [])
            if isinstance(row, dict)
        ]
        if not rows:
            return
        # v0.3.80 (用户 m44929 第二条): 下单那一刻写进 last_orders 的 status 只是
        # `pending`, 之后成交/撤单/过期都不会回写 —— 界面永远显示「pending」,
        # 用户分不清是待成交、已成交还是已经取消。这里在读取时按订单号去模拟盘
        # 台账取**当前**状态, 只改返回值, 不动磁盘。
        # 账户在 target 上 (last_orders 的行里没有 account 字段)。
        # v0.3.107 (用户 m12573): 已成交的卖出单补上这笔的已实现盈亏 (FIFO,
        # 含买卖费用), 界面「跟单记录」才能看出每笔跟卖赚了/亏了多少。
        pnl_cache: dict[str, dict[str, dict]] = {}
        for t in targets:
            acc = str(t.get("account") or "").strip()
            for row in (t.get("last_orders") or []):
                if not isinstance(row, dict):
                    continue
                oid = str(row.get("order_id") or "").strip()
                if not oid or not acc:
                    continue
                try:
                    live = paper.get_order(self.data_dir, oid, acc)
                except Exception:  # noqa: BLE001
                    live = None
                if not isinstance(live, dict):
                    continue
                row["status"] = live.get("status") or row.get("status")
                if live.get("filled_at"):
                    row["filled_at"] = live.get("filled_at")
                if live.get("fill_price") is not None:
                    row["fill_price"] = live.get("fill_price")
                if live.get("reason"):
                    row["status_reason"] = live.get("reason")
                if row.get("status") == "filled" and row.get("side") == "sell":
                    if acc not in pnl_cache:
                        try:
                            pnl_cache[acc] = paper.fill_realized_pnl(self.data_dir, acc)
                        except Exception:  # noqa: BLE001
                            pnl_cache[acc] = {}
                    hit = pnl_cache[acc].get(oid)
                    if hit:
                        row["realized_pnl"] = hit["pnl"]
                        row["pnl_pct"] = hit["pnl_pct"]
                        row["pnl_cost"] = hit["cost"]
        missing = [
            str(r.get("symbol") or "").upper()
            for r in rows
            if not r.get("name") and r.get("symbol")
        ]
        names = self.name_map(missing) if missing else {}
        for row in rows:
            sym = str(row.get("symbol") or "").upper()
            if not row.get("name") and names.get(sym):
                row["name"] = names[sym]
            if row.get("amount") is None:
                try:
                    qty = float(row.get("qty") or 0)
                    px = float(row.get("price") or 0)
                except (TypeError, ValueError):
                    qty = px = 0.0
                if qty > 0 and px > 0:
                    row["amount"] = round(qty * px, 2)


def _px(pos: dict, prices: dict[str, float], fallback, *, symbol: str | None = None) -> float:
    """按市价取一只票的价格, 拿不到才退回成本价。

    v0.3.77 (用户 m43195 现场): 加 `symbol` 形参 —— `load_positions` 的值里
    没有 `symbol` 字段 (symbol 是外层 dict 的 key), 传 `pos` 进来取不到,
    会一路退回 `avg_cost`。用成本价算账户总资产会让目标市值偏低。
    """
    sym = str(symbol or pos.get("symbol") or "").upper()
    px = float(prices.get(sym) or 0.0)
    if px > 0:
        return px
    for key in ("last_price", "price", "avg_cost"):
        try:
            value = float(pos.get(key) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value
    return fallback(sym)


# ---------- HTTP ----------


class ConfigIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    dry_run: bool | None = None
    # v0.3.83: 边界跟着 store 的夹紧规则走, 不再写死 60 —— 否则 `_clamp_interval`
    # 已经把下限放到 10 秒了, 界面却仍会被 422 挡在门外 (实测: 设 15 秒 → 422
    # 「Input should be greater than or equal to 60」, 配置根本落不了盘)。
    interval_seconds: int | None = Field(
        default=None, ge=store.MIN_INTERVAL_SECONDS, le=store.MAX_INTERVAL_SECONDS)
    cookie: str | None = Field(default=None, max_length=4096)


class TargetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_name: str | None = Field(default=None, max_length=80)
    cube_symbol: str | None = Field(default=None, max_length=20)
    cube_name: str | None = Field(default=None, max_length=120)
    account: str | None = Field(default=None, max_length=80)
    order_type: str | None = Field(default=None, max_length=20)
    min_order_value: float | None = None
    cash_reserve_pct: float | None = None
    enabled: bool | None = None
    dry_run: bool | None = None


class ProbeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_name: str | None = Field(default=None, max_length=80)
    cube_name: str | None = Field(default=None, max_length=120)
    cube_symbol: str | None = Field(default=None, max_length=20)


def build_router() -> APIRouter:
    @asynccontextmanager
    async def lifespan(app):
        service = None
        thread = None
        lease = None
        try:
            repo = getattr(app.state, "repo", None)
            if repo is None:
                raise ValueError("数据仓库未就绪")
            data_dir = Path(repo.store.data_dir)
            root = store.root_dir(data_dir)
            import sqlite3

            lease = sqlite3.connect(root / "runner.sqlite", timeout=0)
            lease.execute("BEGIN EXCLUSIVE")
            # v0.3.69 (用户 m40929 第二条): 清掉旧版本「0 笔也算已跟随」的指纹,
            # 否则升级后点「跟一次」仍旧被旧指纹挡住。
            try:
                n = store.migrate_zero_order_applied(data_dir)
                if n:
                    logger.info("xueqiu_follow 迁移: 清掉 %d 条无效的已跟跟随指纹", n)
            except Exception:
                logger.exception("xueqiu_follow 迁移指纹失败 (忽略)")
            service = XueqiuFollowService(
                data_dir, getattr(app.state, "quote_service", None), repo=repo,
            )
            _STATE["service"] = service
            thread = threading.Thread(target=service.loop, name="xueqiu-follow", daemon=True)
            thread.start()
            logger.info("xueqiu_follow 服务已启动")
        except Exception:
            logger.exception("xueqiu_follow 扩展不可用")
            service = None
            _STATE["service"] = None
        try:
            yield
        finally:
            if service:
                service.stopping.set()
            if thread:
                thread.join(timeout=3)
            if lease:
                lease.close()
            _STATE["service"] = None

    router = APIRouter(prefix="/api/custom/xueqiu-follow", tags=["custom-xueqiu-follow"], lifespan=lifespan)

    def need() -> XueqiuFollowService:
        svc = _STATE.get("service")
        if svc is None:
            raise HTTPException(503, "雪球跟单扩展未就绪, 请检查后端日志")
        return svc

    def guard(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except XueqiuError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, OSError, TypeError, KeyError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else "雪球跟单数据读写失败, 请检查数据目录"
            raise HTTPException(409, message) from exc

    @router.get("/status")
    def status():
        return need().status()

    @router.put("/config")
    def update_config(body: ConfigIn):
        svc = need()
        updates = {k: v for k, v in body.model_dump().items() if v is not None}
        return {"config": store.save_config(svc.data_dir, updates)}

    @router.get("/targets")
    def list_targets():
        return {"targets": store.list_targets(need().data_dir)}

    @router.post("/targets")
    def create_target(body: TargetIn):
        svc = need()
        payload = {k: v for k, v in body.model_dump().items() if v is not None}
        cube = str(payload.get("cube_symbol") or "").upper()
        if not cube:
            raise HTTPException(400, "组合代码不能为空")
        tid = store.sanitize_id(cube)
        return {"target": store.save_target(svc.data_dir, tid, payload)}

    @router.put("/targets/{target_id}")
    def update_target(target_id: str, body: TargetIn):
        svc = need()
        if store.get_target(svc.data_dir, target_id) is None:
            raise HTTPException(404, "跟随目标不存在")
        payload = {k: v for k, v in body.model_dump().items() if v is not None}
        return {"target": store.save_target(svc.data_dir, target_id, payload)}

    @router.delete("/targets/{target_id}")
    def delete_target(target_id: str):
        svc = need()
        return {"deleted": store.delete_target(svc.data_dir, target_id)}

    @router.post("/probe")
    def probe(body: ProbeIn):
        """探测雪球: 按用户名列组合, 或按组合名/代码查详情。只读。"""
        svc = need()
        cfg = store.load_config(svc.data_dir)
        client = XueqiuClient(str(cfg.get("cookie") or ""))

        def run() -> dict:
            out: dict = {"cubes": [], "detail": None, "rebalance": None}
            if body.user_name:
                user = client.resolve_user_id(body.user_name)
                out["user"] = user
                out["cubes"] = client.list_user_cubes(user["id"])
            if body.cube_symbol:
                sym = body.cube_symbol.strip().upper()
            elif body.cube_name:
                found = client.find_cube_by_name(body.cube_name)
                out["found"] = found
                if not out["cubes"]:
                    out["cubes"] = [found]
                sym = found.get("symbol")
            else:
                sym = None
            if sym:
                detail = client.cube_detail(sym)
                out["detail"] = detail
                rb = detail.get("last_success_rb_id") or detail.get("last_rb_id")
                if rb:
                    try:
                        out["rebalance"] = client.cube_rebalance(rb)
                    except XueqiuError as exc:
                        out["rebalance_error"] = str(exc)
            return out

        return guard(run)

    @router.post("/run")
    def run_now():
        svc = need()
        return guard(svc.tick, force=True)

    @router.post("/targets/{target_id}/run")
    def run_target(target_id: str):
        svc = need()
        target = store.get_target(svc.data_dir, target_id)
        if target is None:
            raise HTTPException(404, "跟随目标不存在")
        cfg = store.load_config(svc.data_dir)

        def run() -> dict:
            client = XueqiuClient(str(cfg.get("cookie") or ""))
            return svc.sync_target(target, client=client, prices=svc._snapshot())

        return guard(run)

    # ---------- 浏览器登录 (v0.3.72, 用户 m41668 第二条) ----------

    @router.post("/login/open")
    def login_open():
        """开一个浏览器窗口让用户登录雪球, 后台轮询抓到 cookie 后自动保存。

        返回登录过程状态; 前端轮询 `/login/status` 看进度即可。
        """
        svc = need()
        try:
            return {"login": svc.login_session().start()}
        except LoginError as exc:
            raise HTTPException(409, str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(409, f"打开登录窗口失败: {exc}") from exc

    @router.get("/login/status")
    def login_status():
        return {"login": need().login_state()}

    @router.post("/login/cancel")
    def login_cancel():
        svc = need()
        try:
            return {"login": svc.login_session().cancel()}
        except Exception as exc:  # noqa: BLE001 — 取消失败不该 500
            raise HTTPException(409, f"取消失败: {exc}") from exc

    @router.post("/login/forget")
    def login_forget():
        """清掉持久浏览器 profile + 配置里的 cookie (换账号 / 忘记登录时用)。

        v0.3.77 (用户 m43659 第三条): profile 现在是持久目录, 浏览器会记住登录态,
        所以必须给一个明确「退出/换号」的入口, 否则用户换不了账号。
        """
        svc = need()
        cleared_profile = False
        try:
            cleared_profile = svc.login_session().forget_profile()
        except Exception as exc:  # noqa: BLE001
            logger.info("清雪球浏览器 profile 失败: %s", exc)
        try:
            store.save_config(svc.data_dir, {"cookie": ""})
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(409, f"清 cookie 失败: {exc}") from exc
        return {"cleared_profile": cleared_profile, "login": svc.login_state()}

    return router
