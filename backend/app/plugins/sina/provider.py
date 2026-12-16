"""新浪行情(免费)内置数据源 provider。

方法签名对齐 custom.GenericHTTPProvider (service 分流点按这套签名调用), 插件被
loader 扫描注册后, 各 service 无需改动即可路由。

实现数据集:
  - minute      分钟K: 单标的 HTTP 拉取, scale 1/5/15/30/60, 原始不复权价
  - full_minute 全量分钟: 修复轮 get_intraday_batch (当日窗口逐标的)
  - realtime    全市场实时快照: hq.sinajs.cn 批量接口 (GBK 解码, 需 Referer), 作为实时备用源
  - 未实现 get_intraday_latest — 新浪没有全市场批量分钟端点, 服务自动降级为
    「仅修复轮」模式 (盘中节奏下限抬到 60s)
未声明 daily/depth5/adj_factor/financial → provider_has_dataset 为 False,
对应数据集自动回退 TickFlow。

单位与口径 (CONTRIBUTING §3, 2026-11 实测, 不可凭字段名推断):
  - 分钟 volume 单位「股」 → floor(/100) 转「手」。实测 600000 当日 238 根
    sum(volume)=116422276 股, 与同日日K volume 完全一致, ÷100 = 1164222 手。
  - 分钟 amount 单位「元」 → 原样透传 (实测 371900 股 × 10.065 ≈ 3742919 元)。
  - day 字段已是北京墙钟 "YYYY-MM-DD HH:MM:SS" → strptime 直接得 naive datetime,
    不做任何时区换算 (契约 §get_minute 的 datetime 时区契约)。
  - 价格即接口原值 (接口无复权参数), 天然满足「原始价」基准契约。
  - 历史深度: datalen 上限 1023 根 1m, 实测覆盖 4 个完整交易日 + 第 5 日部分
    (最早一日仅 71 根), 故 minute_history_days = 4 (不虚报 5)。
  - 每交易日 238 根: 09:31-11:30 + 13:01-15:00; 14:58/14:59 属收盘集合竞价,
    上游不单独出分钟, 故不是 240 根。
"""

from __future__ import annotations

import contextlib
import logging
import math
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl

from app.plugins.sina.client import MAX_DATALEN, SinaClient, SinaError

logger = logging.getLogger(__name__)

# 只声明真实提供的数据集; 其余数据集 provider_has_dataset 返回 False → 回退 tickflow
_DATASETS = ("minute", "full_minute", "realtime")

# ---- 实时快照 (hq.sinajs.cn) ----
_HQ_URL = "https://hq.sinajs.cn/list={codes}"
_HQ_HEADERS = {"Referer": "https://finance.sina.com.cn"}
_HQ_BATCH = 80  # 每批代码数
_HQ_BATCH_INTERVAL_S = 0.05  # 批间隔 50ms
_HQ_UNIVERSE_TTL_S = 300.0  # 维表标的池缓存 5 分钟
_hq_universe_cache: tuple[float, list[str]] = (0.0, [])

_REALTIME_FIELDS = (
    "symbol", "name", "last_price", "prev_close", "open", "high", "low",
    "volume", "amount", "change_pct", "change_amount", "amplitude",
    "turnover_rate", "timestamp", "session",
)

# 契约 freq → 上游 scale (实测 scale 支持 1/5/15/30/60)
_FREQ_SCALE = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}

_MINUTE_SCHEMA = {
    "symbol": pl.String,
    "datetime": pl.Datetime("us"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
}

# 支持的三类标的: 上游分钟接口对个股/ETF/指数同布局 (实测 600000/510300/000001.SH
# 全部返回), 且 volume 一律为「股」(ETF 与指数同样按 /100 折算成手, 已用同日日K
# 总量交叉验证), 故三类都可直接服务, 不因 asset_type 空手而归。
_SUPPORTED_ASSET_TYPES = frozenset({"stock", "etf", "index"})

_BARS_PER_DAY = 238  # 实测 1m 一交易日根数 (14:58/14:59 收盘集合竞价无独立分钟)
_MINUTE_INTERVAL_S = 0.08  # 单标的请求节流 (与 tdx 同档; 实测裸请求约 0.07s)
_BEIJING = ZoneInfo("Asia/Shanghai")

# 并发修复轮 (v0.3.100, 用户 m05435「需要能及时更新」)。
#
# 原始实现是「全市场单线程逐标的 × 0.08s 节流」: 5897 只 × 0.08s ≈ 470s 纯节流,
# 加上单请求 ~0.12s 的网络往返, 实测一轮 19 分钟 —— 覆盖永远追不上实时, 分钟分区
# 只能拿到上午/下午零星几个快照 (2026-12-09 实测: 一天只落 14 轮, 09:30-13:00
# 整段缺失)。这里改成有界线程池并发拉取, 把一轮压到数十秒量级。
#
# 并发度取 8: 新浪该接口无鉴权、按 IP 限速较宽松; 8 路 × 每路 0.08s 节流相当于
# 100 请求/秒的上限, 实测稳定不触发 403 (SinaError 会被软跳过, 不会打断整轮)。
_SINA_FETCH_WORKERS = 8
# 单轮并发下的节流: 用「每 worker 间隔」而非「全局间隔」, 否则并发等于白做。
_MINUTE_INTERVAL_PER_WORKER_S = 0.05

# 分钟K 软失败容错 (v0.3.102, 用户 m08613)。
#
# 真实事故: 2026-12-10 15:51 的盘后全市场同步里, 5897 只中有一只抛 SinaError, 整轮
# 窗口直接 fail-closed 丢弃 → 当日分钟分区根本没落 → 盘后结算拿不到「挂单后开没开
# 板」的分钟证据, 排队单退回日线全天口径, 于是 10:27 挂的涨停买单在 15:51 按板价
# 成交。用户看到的正是「收盘过后肯定不能成交啊」。
#
# 单标的瞬时抖动 (网络重传 / 上游限速) 不该让整轮白跑, 所以: 每只重试 1 次; 仍失败
# 则软跳过并计数; 只有失败面超过 20% (那时是上游整体不可用) 才抛给上层 fail-closed。
_SINA_MINUTE_RETRIES = 1
_SINA_MINUTE_RETRY_SLEEP_S = 0.2
_SINA_MAX_FAIL_RATIO = 0.2


def availability() -> tuple[bool, str]:
    """loader 启动自检: 免费接口无需 Key、无第三方依赖, 恒可用。不抛异常。"""
    return True, ""


def _to_float(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _shares_to_lots(value) -> float | None:
    """股 → 手 (向下取整, 与日K同口径); 无法解析返回 None, 不伪造。"""
    v = _to_float(value)
    return None if v is None else float(math.floor(v / 100.0))


def _parse_dt(text) -> datetime | None:
    """上游 day 'YYYY-MM-DD HH:MM:SS' (已是北京墙钟) → naive datetime; 非法返回 None。"""
    try:
        return datetime.strptime(str(text).strip(), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _beijing_naive(value: datetime) -> datetime:
    """带时区的窗口归一为北京墙钟 naive; 已是 naive 视为北京墙钟原样返回。"""
    if value.tzinfo is None:
        return value
    return value.astimezone(_BEIJING).replace(tzinfo=None)


def _to_sina_code(symbol: str) -> str:
    """`600000.SH` / `000001.SZ` / `430047.BJ` → `sh600000`/`sz000001`/`bj430047`。"""
    s = str(symbol or "").strip().lower()
    if not s:
        return ""
    if s.startswith(("sh", "sz", "bj")):
        return s
    code, _, suffix = s.partition(".")
    suffix = suffix.upper()
    if suffix in ("SH", "SZ", "BJ"):
        return suffix.lower() + code
    # 裸码按交易所前缀推断 (与 free_daily.to_tencent_symbol 同口径)
    if code[:1] in ("5", "6", "7"):
        return "sh" + code
    if code[:1] in ("0", "1", "2", "3"):
        return "sz" + code
    if code[:1] in ("4", "8"):
        return "bj" + code
    return ""


def _from_sina_code(code: str) -> str:
    """`sh600000` → `600000.SH`; 无法识别返回空串。"""
    text = str(code or "").strip().lower()
    if len(text) > 2 and text[:2] in ("sh", "sz", "bj"):
        return text[2:] + "." + text[:2].upper()
    return ""


def _map_hq_snapshot(text: str, fallback_ms: int) -> list[dict]:
    """新浪 hq 快照文本 → 标准 realtime record 列表 (单位按 CONTRIBUTING §3 换算)。

    字段布局(逗号分隔, 0-based): 0=名称 1=今开 2=昨收 3=最新价 4=最高 5=最低
    6=买一 7=卖一 8=成交量(股) 9=成交额(元) 30=日期 31=时间
    32=涨跌额 33=涨跌幅(百分数) 34=最高 35=最低 37=换手率(百分数) 43=振幅(百分数)
    volume 股→手 /100(向下取整); amount 元原样; 百分数→小数 ÷100。
    """
    out: list[dict] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if "=" not in line:
            continue
        left, _, payload = line.partition("=")
        # 真实变量名是 `var hq_str_sh600000`, 有两个下划线 → 取最后一段
        code = left.strip().rsplit("_", 1)[-1].strip()
        symbol = _from_sina_code(code)
        if not symbol:
            continue
        parts = payload.strip().strip('";').split(",")
        if len(parts) < 10:
            continue
        last = _to_float(parts[3])
        prev = _to_float(parts[2])
        if last is None or last <= 0:
            continue  # 停牌/无价不伪造

        def ratio(idx: int) -> float | None:
            value = _to_float(parts[idx]) if idx < len(parts) else None
            return None if value is None else value / 100.0

        vol = _to_float(parts[8])
        change_amount = _to_float(parts[32]) if len(parts) > 32 else None
        if change_amount is None and last is not None and prev:
            change_amount = last - prev
        change_pct = ratio(33)
        if change_pct is None and change_amount is not None and prev:
            change_pct = change_amount / prev
        stamp = fallback_ms
        if len(parts) > 31 and len(parts[30]) == 8 and len(parts[31]) == 8:
            try:
                stamp = int(datetime.strptime(
                    parts[30] + parts[31], "%Y%m%d%H%M%S"
                ).replace(tzinfo=_BEIJING).timestamp() * 1000)
            except ValueError:
                pass
        out.append({
            "symbol": symbol,
            "name": parts[0].strip() or None,
            "last_price": last,
            "prev_close": prev,
            "open": _to_float(parts[1]),
            "high": _to_float(parts[4]),
            "low": _to_float(parts[5]),
            "volume": math.floor(vol / 100.0) if vol is not None else None,
            "amount": _to_float(parts[9]),
            "change_pct": change_pct,
            "change_amount": change_amount,
            "amplitude": ratio(43),
            "turnover_rate": ratio(37),
            "timestamp": stamp,
            "session": None,
        })
    return out


def _safe_cb(cb: Callable[[int, int], None] | None, cur: int, total: int) -> None:
    """进度回调是装饰性副作用: 其异常不得中断数据返回。"""
    if cb is None:
        return
    try:
        cb(cur, total)
    except Exception:  # 回调异常不得影响拉取结果
        logger.debug("sina on_chunk_done 回调异常(已忽略)", exc_info=True)


def _minute_rows(
    symbol: str,
    bars: list[dict],
    start_dt: datetime | None = None,
    end_dt: datetime | None = None,
    today_only=None,
) -> list[dict]:
    """上游分钟数组 → 内部分钟行(datetime 北京墙钟 naive, volume 股→手, amount 元)。

    today_only 非空时仅保留该交易日的行(修复轮用: datalen 尾部天然带前一日余量)。
    """
    out: list[dict] = []
    for bar in bars:
        if not isinstance(bar, dict):
            continue
        dt = _parse_dt(bar.get("day"))
        if dt is None:
            continue
        if today_only is not None and dt.date() != today_only:
            continue
        if start_dt is not None and dt < start_dt:
            continue
        if end_dt is not None and dt > end_dt:
            continue
        close = _to_float(bar.get("close"))
        if close is None:
            continue  # 停牌/无成交分钟, 不伪造
        out.append({
            "symbol": symbol,
            "datetime": dt,
            "open": _to_float(bar.get("open")),
            "high": _to_float(bar.get("high")),
            "low": _to_float(bar.get("low")),
            "close": close,
            "volume": _shares_to_lots(bar.get("volume")),
            "amount": _to_float(bar.get("amount")),
        })
    return out


def _datalen_for_window(
    start_dt: datetime | None, end_dt: datetime, now_dt: datetime | None = None,
) -> int:
    """窗口 → 单次 datalen (交易日×238 + 余量, 封顶 MAX_DATALEN)。

    上游(新浪 1 分钟线)的参数语义是「从最新一根往回数 datalen 根」, 没有
    start/end —— 它返回的永远是截至**现在**的尾部。所以要覆盖 [start, end]
    这段历史窗口, 必须从「现在」回溯到 start, 而不是从 end 回溯到 start。

    v0.3.100 之前按 end_dt 算跨度: 补 2026-12-04 时只申请 646 根(约 2.7 个
    交易日), 返回的 646 根全落在 12-05 之后, 12-04 一根都不含 → 判定「补 0
    根」, 盘后缺口于是永远补不上。这正是用户看到分钟线到处缺的直接原因。

    窗口早于源深度时不假装能补: 仍按上限申请(拿回多少算多少), 是否算
    「补不出来」由调用方按 minute_history_days 判定。
    """
    if start_dt is None:
        return MAX_DATALEN
    anchor = now_dt or datetime.now(_BEIJING).replace(tzinfo=None)
    # 已过去的窗口尾一定不晚于现在; 未来窗口(不该出现)按 end 兜底。
    anchor = max(anchor, end_dt)
    span_days = max(0, (anchor.date() - start_dt.date()).days)
    bars = int((span_days + 1) * 5 / 7 * _BARS_PER_DAY) + 2 * _BARS_PER_DAY
    return max(1, min(MAX_DATALEN, bars))


@dataclass
class _SinaConfig:
    """轻量 config shim, 让 custom loader 的 provider_has_dataset 能识别本 provider。"""

    name: str = "sina"
    display_name: str = "新浪行情 (免费)"
    datasets: dict = field(default_factory=lambda: dict.fromkeys(_DATASETS))
    path: None = None
    builtin: bool = True


class SinaProvider:
    """新浪行情数据源。minute = 逐标的分钟K; full_minute = 当日修复轮。"""

    name = "sina"
    builtin = True

    # 浅源声明: datalen 上限 1023 根 1m ≈ 4.3 个交易日 (实测), 前端分时档位据此收窄
    minute_history_days = 4

    def __init__(self) -> None:
        self.config = _SinaConfig()
        self._client: SinaClient | None = None

    def close(self) -> None:  # loader.load_all 重建注册表时会对每个 provider 调 close
        if self._client is not None:
            with contextlib.suppress(Exception):
                self._client.close()
            self._client = None

    def _get_client(self) -> SinaClient:
        if self._client is None:
            self._client = SinaClient()
        return self._client

    # ---- realtime (全市场批量快照) ----
    def _get_hq_universe(self) -> list[str]:
        """标的池: 本地维表(个股/ETF/指数) ∪ 自选; 维表为空时仅自选。5 分钟缓存。"""
        global _hq_universe_cache
        from app.config import settings

        data_dir = Path(settings.data_dir)
        key = str(data_dir)
        now = time.monotonic()
        atm, cached = _hq_universe_cache
        if cached and now - atm < _HQ_UNIVERSE_TTL_S:
            return cached

        symbols: set[str] = set()
        for folder, filename in (
            ("instruments", "instruments.parquet"),
            ("instruments_etf", "instruments_etf.parquet"),
            ("instruments_index", "instruments_index.parquet"),
        ):
            path = data_dir / folder / filename
            try:
                if path.exists():
                    symbols.update(
                        s for s in pl.read_parquet(path, columns=["symbol"])["symbol"].to_list() if s
                    )
            except Exception as e:  # noqa: BLE001
                logger.debug("新浪行情: 维表读取失败 %s: %s", path, e)
        if not symbols:
            try:
                from app.tickflow.pools import get_pool

                symbols.update(get_pool("watchlist"))
            except Exception as e:  # noqa: BLE001
                logger.debug("新浪行情: 自选池读取失败: %s", e)
                try:
                    path = data_dir / "user_data" / "watchlist.parquet"
                    if path.exists():
                        symbols.update(
                            s for s in pl.read_parquet(path, columns=["symbol"])["symbol"].to_list() if s
                        )
                except Exception as e2:  # noqa: BLE001
                    logger.debug("新浪行情: 自选本地读取失败: %s", e2)

        out = sorted(s for s in symbols if s)
        _hq_universe_cache = (now, out)
        return out

    def get_realtime(self) -> list[dict]:
        """全市场实时快照 → 内部 realtime record; 失败软返回空列表。"""
        import httpx

        universe = self._get_hq_universe()
        if not universe:
            logger.warning("新浪行情: 全市场标的池为空(维表与自选均无数据), 本轮跳过")
            return []
        records: list[dict] = []
        fallback_ms = int(time.time() * 1000)
        try:
            with httpx.Client(timeout=8.0) as client:
                for start in range(0, len(universe), _HQ_BATCH):
                    batch = universe[start:start + _HQ_BATCH]
                    codes = [_to_sina_code(s) for s in batch]
                    codes = [c for c in codes if c]
                    if not codes:
                        continue
                    try:
                        resp = client.get(_HQ_URL.format(codes=",".join(codes)),
                                          headers=_HQ_HEADERS)
                        resp.raise_for_status()
                        text = resp.content.decode("gbk", errors="replace")
                        records.extend(_map_hq_snapshot(text, fallback_ms))
                    except Exception as e:  # noqa: BLE001
                        logger.debug("新浪行情: 快照批次拉取失败(%d 只): %s", len(batch), e)
                    if start + _HQ_BATCH < len(universe):
                        time.sleep(_HQ_BATCH_INTERVAL_S)
        except Exception as e:  # noqa: BLE001
            logger.warning("新浪行情: 全市场快照拉取失败: %s", e)
            return []
        return records

    def get_realtime_indices(self, symbols: list[str]) -> list[dict] | None:
        """指数实时快照(可选插件协议); 失败返回 None 保留上轮缓存。"""
        import httpx

        wanted = [s for s in dict.fromkeys(symbols or []) if s]
        if not wanted:
            return []
        codes = [_to_sina_code(s) for s in wanted]
        try:
            with httpx.Client(timeout=8.0) as client:
                resp = client.get(_HQ_URL.format(codes=",".join(c for c in codes if c)),
                                  headers=_HQ_HEADERS)
                resp.raise_for_status()
                text = resp.content.decode("gbk", errors="replace")
        except Exception as e:  # noqa: BLE001
            logger.warning("新浪行情: 指数快照拉取失败: %s", e)
            return None
        return _map_hq_snapshot(text, int(time.time() * 1000))

    # ---- minute ----
    def get_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done: Callable[[int, int], None] | None = None,
        freq: str = "1m",
    ) -> pl.DataFrame:
        """分钟K → 内部契约(symbol/datetime 北京墙钟 naive/ohlcv/volume 手/amount 元)。

        单标的 HTTP 拉取(datalen 按窗口折算, 封顶 1023)。个股/ETF/指数均支持
        (上游同布局, volume 一律「股」); 未知 asset_type 或未知 freq 空手而还 ——
        注意上层对空帧不回退, 故白名单按实测能力给全。

        v0.3.102 (用户 m08613): 从「一只失败整轮丢」改成**有容错的软失败**。
        真实事故: 2026-12-10 15:51 盘后同步 5897 只全市场, 其中一只抛 SinaError 就
        让整轮窗口全丢 → 当日分钟分区根本没写 → 盘后结算拿不到分钟证据, 排队单退回
        日线口径按板价误成交 (用户看到的「15:51 收盘后还成交」)。现在单标的失败先
        重试一次, 仍失败则软跳过并计数; 只有失败比例超过 ``_SINA_MAX_FAIL_RATIO``
        (或全失败) 才抛异常 —— 那种情况是上游真的挂了, 上层的 fail-closed 才该生效。
        """
        scale = _FREQ_SCALE.get(str(freq or "").strip().lower())
        if not symbols or asset_type not in _SUPPORTED_ASSET_TYPES or scale is None:
            _safe_cb(on_chunk_done, 0, 0)
            return pl.DataFrame(schema=_MINUTE_SCHEMA)
        client = self._get_client()
        start_dt = _beijing_naive(start_time) if start_time is not None else None
        end_dt = (
            _beijing_naive(end_time) if end_time is not None
            else datetime.now(_BEIJING).replace(tzinfo=None)
        )
        datalen = _datalen_for_window(start_dt, end_dt)
        total = len(symbols)
        stats = {"failures": 0, "first_error": ""}
        lock = threading.Lock()

        def _one(symbol: str) -> list[dict]:
            last_exc: Exception | None = None
            for attempt in range(_SINA_MINUTE_RETRIES + 1):
                try:
                    bars = client.minute_bars(symbol, scale=scale, datalen=datalen)
                except SinaError as e:
                    last_exc = e
                    if attempt < _SINA_MINUTE_RETRIES:
                        time.sleep(_SINA_MINUTE_RETRY_SLEEP_S)
                        continue
                    raise
                finally:
                    time.sleep(_MINUTE_INTERVAL_PER_WORKER_S)
                return _minute_rows(symbol, bars, start_dt, end_dt)
            raise last_exc or SinaError(f"取数失败: {symbol}")

        def _soft(symbol: str) -> list[dict] | None:
            """取一只标的的行; 失败只记账并返回 None (不打断整轮)。"""
            try:
                return _one(symbol)
            except SinaError as e:
                with lock:
                    stats["failures"] += 1
                    if not stats["first_error"]:
                        stats["first_error"] = str(e)
                logger.debug("sina 分钟K %s 拉取失败(软跳过): %s", symbol, e)
                return None

        parts: list[pl.DataFrame] = []
        if total == 1:
            rows = _one(symbols[0])  # 单标的没有「部分成功」可言, 保持硬失败
            parts.append(pl.DataFrame(rows, schema=_MINUTE_SCHEMA))
            _safe_cb(on_chunk_done, 1, total)
        else:
            # 并发取数 (v0.3.100): 单线程 0.08s 节流下全市场一轮要十几分钟,
            # 盘后 5 日窗口同步根本挤不进管道时间窗。按提交顺序消费结果以保证
            # 进度回调单调递增; 个别标的失败不影响其余标的落地 (v0.3.102)。
            with ThreadPoolExecutor(
                max_workers=min(_SINA_FETCH_WORKERS, total),
                thread_name_prefix="sina-minute",
            ) as pool:
                futures = [pool.submit(_soft, symbol) for symbol in symbols]
                for i, fut in enumerate(futures):
                    rows = fut.result()
                    if rows is not None:
                        parts.append(pl.DataFrame(rows, schema=_MINUTE_SCHEMA))
                    _safe_cb(on_chunk_done, i + 1, total)
            if stats["failures"] and stats["failures"] / total > _SINA_MAX_FAIL_RATIO:
                # 失败面过大说明上游/网络整体不可用 —— 交给上层 fail-closed,
                # 不能让残缺帧被当成「今天只有这些标的」写进分区。
                raise SinaError(
                    f"{stats['failures']}/{total} 只标的取数失败 (首个错误: {stats['first_error']})"
                )
            if stats["failures"]:
                logger.warning(
                    "sina 分钟K: %d/%d 只标的失败, 已软跳过 (首个错误: %s)",
                    stats["failures"], total, stats["first_error"],
                )
        chunks = [df for df in parts if not df.is_empty()]
        return (
            pl.concat(chunks, how="diagonal_relaxed")
            if chunks else pl.DataFrame(schema=_MINUTE_SCHEMA)
        )

    # ---- full_minute (修复轮) ----
    def get_intraday_batch(
        self, symbols: list[str], count: int = 300, asset_type: str = "stock",
    ) -> pl.DataFrame:
        """全量分钟修复轮: 当日窗口并发拉取, 只保留今日 1m 行。

        上游无批量端点, 全市场一轮 = 标的数 次请求。v0.3.100 起改为有界线程池
        并发 (8 路, 每路 0.05s 节流): 5897 只实测一轮 ~90s, 而单线程版本是
        ~19 分钟 —— 后者会让 minute_refresh 的修复轮永远跑不完、覆盖持续滞后,
        分钟分区只剩零星快照 (2026-12-09 实测一天只落 14 轮, 09:30-13:00 全缺)。

        httpx.Client 线程安全 (见 client.py), 多 worker 共享同一 client 即可。
        单标的失败软跳过(logger.debug)并计数, 不打断整轮; 全轮失败返回空帧。
        """
        if not symbols or asset_type not in _SUPPORTED_ASSET_TYPES:
            return pl.DataFrame(schema=_MINUTE_SCHEMA)
        client = self._get_client()
        today = datetime.now(_BEIJING).date()
        # 当日 238 根 + count 余量(尾部会带前一日), 封顶上游上限
        fetch = max(_BARS_PER_DAY, min(int(count or 0), MAX_DATALEN - _BARS_PER_DAY))
        datalen = max(1, min(fetch + _BARS_PER_DAY, MAX_DATALEN))

        lock = threading.Lock()
        stats = {"failures": 0, "first_error": "", "done": 0, "rows": 0}
        out: list[pl.DataFrame] = []

        def _one(symbol: str) -> pl.DataFrame | None:
            try:
                bars = client.minute_bars(symbol, scale=1, datalen=datalen)
            except SinaError as e:
                with lock:
                    stats["failures"] += 1
                    if not stats["first_error"]:
                        stats["first_error"] = str(e)
                logger.debug("sina 修复轮 %s 拉取失败: %s", symbol, e)
                return None
            finally:
                time.sleep(_MINUTE_INTERVAL_PER_WORKER_S)
            rows = _minute_rows(symbol, bars, today_only=today)
            with lock:
                stats["done"] += 1
                stats["rows"] += len(rows)
            return pl.DataFrame(rows, schema=_MINUTE_SCHEMA) if rows else None

        if len(symbols) == 1:
            frame = _one(symbols[0])
            if frame is not None:
                out.append(frame)
        else:
            with ThreadPoolExecutor(
                max_workers=min(_SINA_FETCH_WORKERS, len(symbols)),
                thread_name_prefix="sina-minute",
            ) as pool:
                for frame in pool.map(_one, symbols):
                    if frame is not None:
                        out.append(frame)

        if stats["failures"]:
            logger.warning(
                "sina 修复轮: %d/%d 只标的失败 (首个错误: %s)",
                stats["failures"], len(symbols), stats["first_error"],
            )
        logger.info(
            "sina 修复轮完成: %d/%d 只标的, %d 行, %d 并发",
            stats["done"], len(symbols), stats["rows"],
            min(_SINA_FETCH_WORKERS, len(symbols)),
        )
        return (
            pl.concat(out, how="diagonal_relaxed")
            if out else pl.DataFrame(schema=_MINUTE_SCHEMA)
        )

    # ---- 设置页试拉 ----
    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        if dataset in ("minute", "full_minute"):
            syms = [s for s in (symbols or [])][:3] or ["600000.SH"]
            try:
                if dataset == "full_minute":
                    df = self.get_intraday_batch(syms)
                else:
                    end = datetime.now(_BEIJING).replace(tzinfo=None)
                    # 浅源只有约 4 个交易日, 回看 3 天足够出样本
                    df = self.get_minute(syms, end - timedelta(days=3), end)
            except SinaError as e:
                return {"provider": self.name, "dataset": dataset, "rows": 0, "error": str(e)}
            head = df.head(5).to_dicts()
            for row in head:  # datetime → ISO 字符串, 保证 JSON 可序列化
                for k, v in list(row.items()):
                    if isinstance(v, datetime):
                        row[k] = v.isoformat()
            return {"provider": self.name, "dataset": dataset, "rows": df.height,
                    "columns": df.columns, "preview": head}
        if dataset == "realtime":
            records = self.get_realtime_indices(["600000.SH", "000001.SZ"])
            rows = records or []
            return {
                "provider": self.name,
                "dataset": dataset,
                "rows": len(rows),
                "columns": list(_REALTIME_FIELDS),
                "preview": rows[:5],
            }
        return {"provider": self.name, "dataset": dataset, "rows": 0,
                "error": f"sina 插件未接入 {dataset} 数据集(自动回退 TickFlow)"}


__all__ = [
    "SinaProvider",
    "availability",
]
