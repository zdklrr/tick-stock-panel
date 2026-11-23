"""虚拟账户(模拟盘)域模块 — 虚拟资金 + 真实行情价格的模拟撮合, 不接券商不做实盘。

设计文档: docs/paper-trading-plan.md。与回测互补: 回测重放历史, 模拟盘实时向前。

账务正确性原则: fills.jsonl 成交台账是唯一事实源 (append-only), 持仓/现金/净值
全部可由台账重放推导; 修复一律以追加记录表达 (除权 corp_action / 冲正), 不改历史行。

价格口径: 全程不复权 raw 价 (与真实交易一致)。费用参数与回测引擎
(app/backtest/engine.py) 同名同默认值: commission_pct 双边佣金 / stamp_tax_pct
卖出印花税 / slippage_bps 滑点。

多账户 (V2): 数据目录 data/paper/accounts/{account_id}/, 账户间完全隔离
(订单/台账/持仓/净值/自动规则均按账户存放)。所有域函数带 account_id 参数
(默认 "default", 即迁移前的单账户)。旧版 data/paper/ 单账户布局首次访问时
自动迁移到 accounts/default/, 一次性且幂等。

撮合规则:
  - 即时单: 盘中由行情轮询钩子按最新快照价成交 (evaluate_intraday);
  - next_open / close 单: 盘后管道 settle_day 按当日 raw_open / raw_close 成交;
  - T+1: 当日买入次一交易日方可卖 (lots 按 buy_date 记账, available = date < today);
  - 涨跌停 (v0.3.66 起「当天有效, 隔日作废」): 触及涨停的买单 / 跌停的卖单不再跨日
    顺延。若当日开过板 (买单看当日最低价 < 涨停价, 卖单看当日最高价 > 跌停价), 就按
    涨跌停价成交 (等价于「排涨停板 / 排队跌停出货」); 全天封死没开过板, 当日结算时
    直接作废, 由下一轮选股重新产生计划 —— 因为隔日再追昨天的板就失去意义了。
    用户可显式 queue_limit_orders=False 退回「直接拒单」(expired 留痕);
  - 停牌/缺行情: 顺延, 连续顺延超过 max_postpone 日自动过期 (停牌没法选股换票,
    与涨跌停的「隔日作废」是两回事, 仍按顺延处理);
  - 除权: 按 ex_factor 调整持仓数量(乘 factor)与成本(除以 factor), 台账记 corp_action;
    现金分红金额不在因子数据中, 不处理。
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
import uuid
from datetime import date as _date
from datetime import datetime
from datetime import time as _time
from pathlib import Path

import polars as pl

from app.market_time import CN_TZ, cn_now, cn_today
from app.parquet import scan_daily_parquet
from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

# 单进程内全部写操作互斥 (API 下单 / 行情钩子撮合 / 盘后结算共用一把锁)
PAPER_LOCK = threading.RLock()

# 费用默认值 — 与回测 engine.py 一致
DEFAULT_COMMISSION_PCT = 0.00025   # 双边佣金 万2.5
MIN_COMMISSION = 5.0               # 佣金最低 5 元
DEFAULT_STAMP_TAX_PCT = 0.001      # 印花税, 仅卖出
DEFAULT_SLIPPAGE_BPS = 5.0         # 滑点 (bps, 万分之5)

MAX_POSTPONE_DAYS = 3             # 顺延上限: 连续 N 个交易日无法成交自动过期
# 结算价格的打印时刻 (北京墙钟): 开盘价 09:30 / 收盘价 15:00。下单晚于该时刻的单
# 不能按当日这个价成交 (下单时价格已知), 留到下一交易日结算
_SESSION_OPEN = _time(9, 30)
_SESSION_CLOSE = _time(15, 0)
LOT_SIZE = 100                     # 一手 100 股 (股票/ETF 同)
#: 持仓标的数上限的兜底默认值 —— **默认不启用**, 只有调用方显式传
#: create_order(max_position_symbols=...) 时才生效。仓位改由策略与风险自然收敛,
#: 不再靠一个人为设定的只数闸门。常量本身保留: paper_execution 插件把它当作
#: 「最大持仓数」参数的合法上界。
MAX_POSITION_SYMBOLS = 50
DEFAULT_ACCOUNT_ID = "default"
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# 存量账户 queue_limit_orders 默认开启的一次性迁移标记 (data_dir 下)
QUEUE_LIMIT_MIGRATION_FLAG = ".queue_limit_migrated_v1"

_MIGRATION_DONE = False


# ── 路径与账户目录 ──────────────────────────────────────
def validate_account_id(account_id: str) -> str:
    """账户 ID 只允许字母/数字/下划线/短横线 (防路径穿越), 非法抛 ValueError。"""
    if not isinstance(account_id, str) or not _ACCOUNT_ID_RE.match(account_id or ""):
        raise ValueError(f"账户 ID 非法 (仅限字母数字下划线短横线, ≤32 字符): {account_id!r}")
    return account_id


def accounts_base(data_dir: Path) -> Path:
    return Path(data_dir) / "paper" / "accounts"


def _migrate_legacy(data_dir: Path) -> None:
    """旧单账户布局 data/paper/* → data/paper/accounts/default/* (一次性, 幂等)。

    仅当旧 account.json 存在且 accounts/ 尚不存在时迁移; 移动失败只留痕不阻断
    (下次访问重试), 避免迁移异常导致模拟盘整体不可用。
    """
    legacy = Path(data_dir) / "paper"
    base = accounts_base(data_dir)
    if not (legacy / "account.json").exists() or base.exists():
        return
    dest = base / DEFAULT_ACCOUNT_ID
    try:
        dest.mkdir(parents=True, exist_ok=True)
        for name in ("account.json", "orders", "fills.jsonl", "positions.json", "nav", "auto_rules"):
            src = legacy / name
            if src.exists():
                shutil.move(str(src), str(dest / name))
        logger.info("paper: 旧单账户数据已迁移到 %s", dest)
    except Exception as e:
        logger.warning("paper 旧数据迁移失败 (下次重试): %s", e)
        # 迁移半途而废时目标目录已建立, 会跳过后续重试 — 清掉半成品目录保证可重试
        try:
            if dest.exists() and not (dest / "account.json").exists():
                shutil.rmtree(dest, ignore_errors=True)
                if not any(base.iterdir()):
                    base.rmdir()
        except Exception:
            pass


def _root(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> Path:
    global _MIGRATION_DONE
    if not _MIGRATION_DONE:
        _migrate_legacy(data_dir)
        _MIGRATION_DONE = True
    d = accounts_base(data_dir) / validate_account_id(account_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _orders_dir(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> Path:
    d = _root(data_dir, account_id) / "orders"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _nav_dir(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> Path:
    d = _root(data_dir, account_id) / "nav"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _now_iso() -> str:
    return cn_now().isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"


def _order_sort_key(order: dict) -> tuple:
    """撮合顺序: created_at 先到先得; 同刻则按 id (内含毫秒戳+随机后缀, 稳定)。"""
    return (order.get("created_at", ""), order.get("id", ""))


# ── 账户 ────────────────────────────────────────────────
def get_account(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> dict | None:
    p = _root(data_dir, account_id) / "account.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("paper account load failed: %s", e)
        return None


def create_account(
    data_dir: Path,
    initial_cash: float,
    *,
    account_id: str = DEFAULT_ACCOUNT_ID,
    name: str | None = None,
    commission_pct: float = DEFAULT_COMMISSION_PCT,
    stamp_tax_pct: float = DEFAULT_STAMP_TAX_PCT,
    slippage_bps: float = DEFAULT_SLIPPAGE_BPS,
    queue_limit_orders: bool = True,
) -> dict:
    """创建账户 (同 id 已存在则原样返回, 不覆盖 — 幂等)。"""
    validate_account_id(account_id)
    with PAPER_LOCK:
        existing = get_account(data_dir, account_id)
        if existing is not None:
            return existing
        if isinstance(initial_cash, bool) or not isinstance(initial_cash, (int, float)) or initial_cash <= 0:
            raise ValueError("初始资金必须是正数")
        acc = {
            "id": account_id,
            "name": (name or "").strip() or account_id,
            "initial_cash": float(initial_cash),
            "cash": float(initial_cash),
            "commission_pct": float(commission_pct),
            "stamp_tax_pct": float(stamp_tax_pct),
            "slippage_bps": float(slippage_bps),
            "queue_limit_orders": bool(queue_limit_orders),
            "status": "active",  # active / frozen
            "created_at": _now_iso(),
        }
        atomic_write_text(_root(data_dir, account_id) / "account.json", json.dumps(acc, ensure_ascii=False, indent=2))
        return acc


def save_account(data_dir: Path, acc: dict, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    atomic_write_text(
        _root(data_dir, account_id) / "account.json",
        json.dumps(acc, ensure_ascii=False, indent=2),
    )


def list_account_ids(data_dir: Path) -> list[str]:
    """全部账户 id (按创建时间; 供钩子/结算遍历)。"""
    base = accounts_base(data_dir)
    if not base.exists():
        return []
    out: list[tuple[str, str]] = []
    for p in base.glob("*/account.json"):
        try:
            acc = json.loads(p.read_text(encoding="utf-8"))
            out.append((acc.get("created_at", ""), acc.get("id", p.parent.name)))
        except Exception:
            continue
    return [aid for _, aid in sorted(out)]


def list_accounts(data_dir: Path) -> list[dict]:
    """账户列表 (带最新净值摘要, 供切换器展示)。"""
    out: list[dict] = []
    for aid in list_account_ids(data_dir):
        acc = get_account(data_dir, aid)
        if acc is None:
            continue
        nav = load_nav(data_dir, aid)
        out.append({
            "id": acc["id"],
            "name": acc.get("name", acc["id"]),
            "status": acc.get("status", "active"),
            "initial_cash": acc.get("initial_cash"),
            "cash": acc.get("cash"),
            "latest_nav": nav[-1]["nav"] if nav else acc.get("cash"),
            "created_at": acc.get("created_at"),
        })
    return out


def update_settings(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID, **fields) -> dict:
    """更新账户设置 (涨跌停排队 / 费用三参数); 未知字段忽略。返回更新后账户。

    费用只影响之后的新成交 (与回测费用模型同口径), 已有台账不重算。
    """
    with PAPER_LOCK:
        acc = get_account(data_dir, account_id)
        if acc is None:
            raise ValueError("尚未创建模拟账户")
        if "queue_limit_orders" in fields and fields["queue_limit_orders"] is not None:
            acc["queue_limit_orders"] = bool(fields["queue_limit_orders"])
        for key, lo, hi in (
            ("commission_pct", 0.0, 0.01),    # 佣金率 ≤1% (100‱)
            ("stamp_tax_pct", 0.0, 0.05),     # 印花税 ≤5% (仅卖出)
            ("slippage_bps", 0.0, 200.0),     # 滑点 ≤200bps
        ):
            v = fields.get(key)
            if v is None:
                continue
            v = float(v)
            if not (lo <= v <= hi):
                raise ValueError(f"{key} 超出合理范围 ({lo}~{hi})")
            acc[key] = v
        save_account(data_dir, acc, account_id)
        return acc


def migrate_queue_limit_defaults(data_dir: Path) -> int:
    """一次性迁移: 把存量账户的 queue_limit_orders 从 false 改成 true。

    用户反馈「涨停板也能买进去不符合逻辑」—— 新账户默认已开启, 但存量账户
    (用户已有多个比赛账户) 需要同样修正, 否则口径不一致。用
    data_dir/.queue_limit_migrated_v1 标记保证只跑一次 (幂等); 标记文件写入失败
    不影响迁移本身 (下次启动重跑也是幂等的)。返回实际改动的账户数。
    """
    root = Path(data_dir)
    flag = root / QUEUE_LIMIT_MIGRATION_FLAG
    with PAPER_LOCK:
        if flag.exists():
            return 0
        try:
            account_ids = list_account_ids(root)
        except Exception as e:  # noqa: BLE001 — 数据目录不可读时不影响主流程
            logger.warning("queue_limit_orders 迁移读取账户列表失败: %s", e)
            return 0
        changed = 0
        for aid in account_ids:
            try:
                acc = get_account(root, aid)
                if acc is None or acc.get("queue_limit_orders") is True:
                    continue
                acc["queue_limit_orders"] = True
                save_account(root, acc, aid)
                changed += 1
            except Exception as e:  # noqa: BLE001 — 单账户迁移失败不阻断其它账户
                logger.warning("queue_limit_orders 迁移失败 account=%s: %s", aid, e)
        try:
            atomic_write_text(flag, _now_iso())
        except Exception as e:  # noqa: BLE001 — 标记失败只是下次重跑 (仍幂等)
            logger.warning("queue_limit_orders 迁移标记写入失败 (下次重跑): %s", e)
        if changed:
            logger.info("queue_limit_orders 默认开启迁移: 修正 %d 个账户", changed)
        return changed


def delete_account(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID, *, force: bool = False) -> tuple[dict | None, str | None]:
    """删除账户及其全部数据 (台账/持仓/净值/规则, 不可恢复)。

    fail-closed: 账户仍有持仓标的或待成交订单时拒绝删除, 调用方显式 force=True
    才强删。目录删除限定在 accounts/{account_id} (id 校验只允许字母数字下划线
    短横线, 无路径穿越面)。返回 (统计, None) 或 (None, 拒绝原因)。
    """
    with PAPER_LOCK:
        acc = get_account(data_dir, account_id)
        if acc is None:
            return None, "账户不存在"
        positions = load_positions(data_dir, account_id)
        holdings = sum(1 for p in positions.values() if p["qty"] > 0)
        pending = sum(1 for o in load_orders(data_dir, account_id) if o["status"] == "pending")
        if (holdings or pending) and not force:
            detail = " 与 ".join(
                s for s in (
                    f"{holdings} 个持仓标的" if holdings else "",
                    f"{pending} 张待成交订单" if pending else "",
                ) if s
            )
            return None, f"账户仍有 {detail}, 确认删除需 force=true"
        root = accounts_base(data_dir) / validate_account_id(account_id)
        if root.exists():
            shutil.rmtree(root)
        return {"holdings": holdings, "pending_orders": pending}, None


def _count_orders(root: Path) -> int:
    d = root / "orders"
    return len(list(d.glob("*.json"))) if d.exists() else 0


def _drop_alerts_of(data_dir: Path, account_id: str) -> int:
    """清掉 alerts.jsonl 里属于该账户的记录 (按 account_id 过滤, 其余账户保留)。

    老成交事件没写 account_id 字段 (多账户之前只可能有 default), 重置 default 时
    一并算作本账户 —— 否则默认账户重置后旧成交告警还挂在监控中心里。
    """
    p = data_dir / "user_data" / "alerts.jsonl"
    if not p.exists():
        return 0
    kept: list[str] = []
    removed = 0
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except Exception:  # noqa: BLE001 — 坏行原样保留, 不因一行损坏丢掉整个台账
                kept.append(s)
                continue
            owner = ev.get("account_id") if isinstance(ev, dict) else None
            legacy_default = owner is None and account_id == DEFAULT_ACCOUNT_ID
            if owner == account_id or legacy_default:
                removed += 1
            else:
                kept.append(s)
    except Exception as e:  # noqa: BLE001 — 告警清理失败不影响账户重置
        logger.warning("paper 重置清理告警失败 (忽略): %s", e)
        return 0
    if not removed:
        return 0
    try:
        atomic_write_text(p, "\n".join(kept) + ("\n" if kept else ""))
    except Exception as e:  # noqa: BLE001 — 同上
        logger.warning("paper 重置写回告警失败 (忽略): %s", e)
        return 0
    return removed


def reset_account(
    data_dir: Path,
    account_id: str = DEFAULT_ACCOUNT_ID,
    *,
    keep_rules: bool = True,
) -> tuple[dict | None, str | None]:
    """重置账户: 清空订单/成交/持仓/净值/计划(/告警), 现金回初始资金, 状态回 active。

    keep_rules=True (默认) 保留 auto_rules 与 plan_config — 用户重置的是「账」而不是
    「策略配置」; keep_rules=False 连规则配置一起清。返回 (统计, None) 或 (None, 原因)。
    """
    with PAPER_LOCK:
        acc = get_account(data_dir, account_id)
        if acc is None:
            return None, "账户不存在"
        root = accounts_base(data_dir) / validate_account_id(account_id)
        cleared = {
            "orders": _count_orders(root),
            "fills": len(load_fills(data_dir, account_id)),
            "positions": sum(1 for p in load_positions(data_dir, account_id).values() if p.get("qty")),
            "nav": len(load_nav(data_dir, account_id)),
            "plans": 0,
            "alerts": 0,
            "auto_rules": 0,
        }
        plans_dir = root / "plans"
        if plans_dir.exists():
            cleared["plans"] = len(list(plans_dir.glob("*.json")))
            shutil.rmtree(plans_dir, ignore_errors=True)
        for sub in ("orders", "nav"):
            d = root / sub
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
        for name in ("fills.jsonl", "positions.json"):
            f = root / name
            if f.exists():
                f.unlink(missing_ok=True)
        if not keep_rules:
            rules_dir = root / "auto_rules"
            if rules_dir.exists():
                cleared["auto_rules"] = len(list(rules_dir.glob("*.json")))
                shutil.rmtree(rules_dir, ignore_errors=True)
            cfg = root / "plan_config.json"
            if cfg.exists():
                cfg.unlink(missing_ok=True)
        cleared["alerts"] = _drop_alerts_of(data_dir, account_id)

        acc["cash"] = float(acc.get("initial_cash") or 0.0)
        acc["status"] = "active"
        acc["reset_at"] = _now_iso()
        save_account(data_dir, acc, account_id)
        _materialize(data_dir, account_id)
        logger.info("paper 账户已重置: %s 清空 %s", account_id, cleared)
        return {"account": acc, "cleared": cleared}, None


# ── 费用 (纯函数) ───────────────────────────────────────
def apply_slippage(price: float, side: str, slippage_bps: float) -> float:
    """买入向上滑、卖出向下滑 (对成交价不利方向)。"""
    adj = price * (1 + slippage_bps / 10000.0) if side == "buy" else price * (1 - slippage_bps / 10000.0)
    return round(max(adj, 0.01), 4)


def buy_fee(qty: int, price: float, commission_pct: float) -> float:
    return round(max(qty * price * commission_pct, MIN_COMMISSION), 2)


def sell_fee(qty: int, price: float, commission_pct: float, stamp_tax_pct: float) -> float:
    return round(max(qty * price * commission_pct, MIN_COMMISSION) + qty * price * stamp_tax_pct, 2)


# ── 涨跌停 (纯函数, 金融口径须测试) ─────────────────────
def limit_pct(symbol: str, asset_type: str) -> float:
    """涨跌停幅度。V1 简化: ST 未识别 (无名称数据), 基金统一 10%。

    股票: 创业板 300/301/302 与科创板 688/689 → 20%; 北交所 43/83/87/92 开头 → 30%; 其余 10%。
    """
    if asset_type == "etf":
        return 0.10
    code = symbol.split(".")[0]
    if code.startswith(("300", "301", "302", "688", "689")):
        return 0.20
    if code.startswith(("43", "83", "87", "92")):
        return 0.30
    return 0.10


def limit_prices(prev_close: float, symbol: str, asset_type: str) -> tuple[float, float]:
    """(涨停价, 跌停价)。股票 2 位小数, 基金 3 位小数。"""
    pct = limit_pct(symbol, asset_type)
    digits = 3 if asset_type == "etf" else 2
    return round(prev_close * (1 + pct), digits), round(prev_close * (1 - pct), digits)


# ── 数量 (纯函数) ───────────────────────────────────────
def normalize_qty(qty: int) -> int:
    """下取整到百股整数倍。"""
    return int(qty // LOT_SIZE) * LOT_SIZE


def qty_from_amount(amount: float, ref_price: float) -> int:
    """按金额估算数量: 金额 / 参考价 向下取整到百股 (未计费用, 手续费从现金扣)。"""
    if ref_price <= 0:
        return 0
    return normalize_qty(int(amount / ref_price))


# ── 订单 ────────────────────────────────────────────────
def load_orders(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict]:
    out: list[dict] = []
    for f in sorted(_orders_dir(data_dir, account_id).glob("order_*.json")):
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception as e:
            logger.warning("paper order load failed %s: %s", f.name, e)
    return out


def save_order(data_dir: Path, order: dict, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    p = _orders_dir(data_dir, account_id) / f"{order['id']}.json"
    atomic_write_text(p, json.dumps(order, ensure_ascii=False, indent=2))


def get_order(data_dir: Path, order_id: str, account_id: str = DEFAULT_ACCOUNT_ID) -> dict | None:
    p = _orders_dir(data_dir, account_id) / f"{order_id}.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def create_order(
    data_dir: Path,
    symbol: str,
    side: str,
    *,
    account_id: str = DEFAULT_ACCOUNT_ID,
    qty: int | None = None,
    amount: float | None = None,
    order_type: str = "market",
    asset_type: str | None = None,
    ref_price: float | None = None,
    source: str = "manual",
    max_position_symbols: int | None = None,
    name: str | None = None,
    detail: dict | None = None,
    cash_extra: float = 0.0,
) -> tuple[dict | None, str | None]:
    """创建订单并校验。qty 与 amount 二选一 (amount 按参考价折算百股)。

    order_type: market(即时, 盘中钩子撮合) / next_open / close。
    ETF 即时单自动转 next_open (盘中钩子只喂股票快照)。
    max_position_symbols: 新开仓的持仓标的数上限; None(默认) 表示不限制, 只有
    调用方显式要求时才生效 (人工单与交易计划都不设限, 仓位交给策略与风险决定)。
    name: 股票名称快照。下单时若已知就随订单落盘, 成交后再进持仓 —— 维表
    残缺 (曾被降级源冲成只剩沪市) 时持仓仍能显示中文名, 不依赖实时维表查询。
    detail: 这笔单的「决策依据」快照 (v0.3.60), 原样落盘并随成交进台账 ——
    用户要求「买入的理由、卖出达到什么条件触发」能回看。调用方传结构化 dict,
    常见键: kind(plan_buy/plan_sell/auto_buy/auto_sell/manual)、plan_id、
    reason(一句话理由)、trigger(卖出触发条件)、以及 coefficient / zone /
    stop / target1 / target2 / rule_name / event_type 等口径字段。
    只做透传与落盘, 本函数不解释内容 (账务层不该懂策略语义)。
    cash_extra: 与本批买入同源的「卖出回款预估」(v0.3.77)。默认 0 表示不放开,
    与历史行为完全一致; 只有「先卖后买、同一批调仓」的调用方 (雪球跟单) 才传
    卖单金额 —— 否则卖单只是 pending、现金还没回笼, 买入预检会把整批买单拒掉。
    真实撮合时的资金校验 (`_fill_order`) 不受此参数影响, 仍逐张按当日现金严判。
    返回 (order, None) 或 (None, 错误信息)。
    """
    with PAPER_LOCK:
        acc = get_account(data_dir, account_id)
        if acc is None:
            raise ValueError("尚未创建模拟账户")
        if acc.get("status") != "active":
            return None, "账户已冻结, 拒绝新订单"
        if side not in ("buy", "sell"):
            return None, f"side 非法: {side!r}"
        if order_type not in ("market", "next_open", "close"):
            return None, f"order_type 非法: {order_type!r}"
        symbol = (symbol or "").strip()
        if not symbol:
            return None, "symbol 不能为空"
        if asset_type is None:
            asset_type = "etf" if symbol.endswith((".SH", ".SZ")) and symbol.split(".")[0].startswith(("51", "56", "58", "15")) else "stock"

        # ETF 即时单 → 次日开盘 (盘中钩子只喂股票快照)
        if order_type == "market" and asset_type == "etf":
            order_type = "next_open"

        if qty is None and amount is None:
            return None, "qty 与 amount 必须提供一个"
        if qty is None:
            if ref_price is None or ref_price <= 0:
                return None, "amount 模式需要参考价 ref_price"
            qty = qty_from_amount(float(amount), ref_price)
            if qty <= 0:
                return None, f"金额不足以买一手 (参考价 {ref_price})"
        qty = int(qty)
        if qty <= 0 or qty % LOT_SIZE != 0:
            return None, f"数量必须是 {LOT_SIZE} 的整数倍"

        acc_cash = float(acc["cash"])
        if side == "buy":
            # 买入资金预检 (按参考价上界估算, 撮合时二次校验)
            # v0.3.77: cash_extra 是同一批调仓里「先卖后买」的卖出回款预估 ——
            # 卖单此刻还是 pending, 现金没回笼, 不放开就会把整批买单全拒掉。
            budget = acc_cash + max(0.0, float(cash_extra or 0.0))
            est_price = float(ref_price) if ref_price else 0.0
            if est_price > 0 and qty * est_price * (1 + acc["slippage_bps"] / 10000) + buy_fee(qty, est_price, acc["commission_pct"]) > budget:
                return None, f"可用资金不足 (需约 {qty * est_price:.0f}, 可用 {budget:.0f})"
        else:
            held = sell_capacity(data_dir, symbol, account_id)
            if held is None:
                return None, f"无 {symbol} 持仓, 不能卖出"
            available, pending_sell = held
            if qty > available:
                return None, f"可卖数量不足 (T+1): 可卖 {available}, 请求数量 {qty}"
            if pending_sell + qty > available:
                return None, (
                    f"可卖数量不足 (T+1): 可卖 {available}, "
                    f"已有待成交卖出 {pending_sell}, 请求数量 {qty}"
                )

        # 持仓标的数上限: 仅当调用方显式要求时生效 (None=不限制, 加仓已有持仓不受限)
        cap = max_position_symbols
        if cap is not None:
            try:
                cap = int(cap)
            except (TypeError, ValueError):
                cap = None
        if cap is not None and cap > 0 and side == "buy":
            positions = load_positions(data_dir, account_id)
            if (
                symbol not in positions
                and len([p for p in positions.values() if p["qty"] > 0]) >= cap
            ):
                return None, f"持仓标的数已达上限 {cap}, 不能再开新仓"

        order = {
            "id": _new_id("order"),
            "symbol": symbol,
            "name": (name or "").strip() or None,
            "asset_type": asset_type,
            "side": side,
            "qty": qty,
            "order_type": order_type,
            "status": "pending",   # pending / filled / cancelled / expired
            "ref_price": float(ref_price) if ref_price else None,
            # 顺延交易日计数 (仅停牌/缺行情顺延; v0.3.66 起涨跌停不再跨日顺延)
            "postponed": 0,
            "source": source,      # manual / auto:{rule_id}
            "created_at": _now_iso(),
            "filled_at": None,
            "fill_price": None,
            "fees": None,
            "reason": None,
            # v0.3.60: 决策依据快照 (为什么买 / 什么条件触发卖), 随订单与成交留痕。
            # 老订单没有这个键, 读取方一律用 .get("detail") 判空。
            "detail": dict(detail) if isinstance(detail, dict) else None,
        }
        save_order(data_dir, order, account_id)
        return order, None


def cancel_order(data_dir: Path, order_id: str, account_id: str = DEFAULT_ACCOUNT_ID) -> tuple[dict | None, str | None]:
    """撤销 pending 订单; 已成交/已过期不可撤。"""
    with PAPER_LOCK:
        order = get_order(data_dir, order_id, account_id)
        if order is None:
            return None, f"订单不存在: {order_id}"
        if order["status"] != "pending":
            return None, f"订单状态为 {order['status']}, 不可撤销"
        order["status"] = "cancelled"
        order["reason"] = "manual cancel"
        save_order(data_dir, order, account_id)
        return order, None


# ── 成交台账与持仓 ──────────────────────────────────────
def _fills_path(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> Path:
    return _root(data_dir, account_id) / "fills.jsonl"


def load_fills(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict]:
    p = _fills_path(data_dir, account_id)
    if not p.exists():
        return []
    out: list[dict] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception as e:
            logger.warning("paper fill line skipped: %s", e)
    return out


def load_positions(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> dict[str, dict]:
    """读物化持仓 (无文件时从台账重建)。"""
    p = _root(data_dir, account_id) / "positions.json"
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data.get("positions", {})
        except Exception as e:
            logger.warning("paper positions load failed, rebuilding: %s", e)
    return replay_positions(data_dir, account_id=account_id)[0]


def replay_positions(
    data_dir: Path,
    fills: list[dict] | None = None,
    account_id: str = DEFAULT_ACCOUNT_ID,
) -> tuple[dict[str, dict], float]:
    """由台账重放推导 (持仓, 现金)。纯函数 — 重建与校验的唯一权威实现。

    持仓结构: {symbol: {asset_type, qty, avg_cost, available_qty,
                        lots: [{date: 'YYYY-MM-DD', qty}]}}
    corp_action 行: 数量乘 factor、成本除以 factor、日期归属保持原 buy_date。
    """
    acc = get_account(data_dir, account_id)
    cash = float(acc["initial_cash"]) if acc else 0.0
    positions: dict[str, dict] = {}
    for f in fills if fills is not None else load_fills(data_dir, account_id):
        kind = f.get("kind", "fill")
        symbol = f["symbol"]
        if kind == "corp_action":
            pos = positions.get(symbol)
            if pos is None:
                continue
            factor = float(f["factor"])
            for lot in pos["lots"]:
                lot["qty"] = round(lot["qty"] * factor, 6)
            pos["qty"] = round(pos["qty"] * factor, 6)
            pos["avg_cost"] = round(pos["avg_cost"] / factor, 6) if factor else 0.0
            pos["available_qty"] = round(sum(lot["qty"] for lot in pos["lots"]), 6)
            continue
        side, qty, price, fee = f["side"], int(f["qty"]), float(f["price"]), float(f.get("fee", 0))
        if side == "buy":
            cash -= qty * price + fee
            pos = positions.setdefault(symbol, {
                "asset_type": f.get("asset_type", "stock"),
                "qty": 0, "avg_cost": 0.0, "available_qty": 0, "lots": [],
            })
            # 名称快照随成交落进持仓: 老台账没有 name 字段 → 保持原值不变
            name = (f.get("name") or "").strip()
            if name and not pos.get("name"):
                pos["name"] = name
            total_cost = pos["avg_cost"] * pos["qty"] + qty * price + fee
            pos["qty"] += qty
            pos["avg_cost"] = round(total_cost / pos["qty"], 6) if pos["qty"] else 0.0
            pos["lots"].append({"date": f.get("date", ""), "qty": qty})
        else:
            cash += qty * price - fee
            pos = positions.get(symbol)
            if pos is None:
                logger.warning("replay: sell without position %s (台账异常)", symbol)
                pos = positions.setdefault(symbol, {
                    "asset_type": f.get("asset_type", "stock"),
                    "qty": 0, "avg_cost": 0.0, "available_qty": 0, "lots": [],
                })
            remain = qty
            # FIFO 消耗批次; 台账正常时不会透支, 防御性 clamp
            for lot in pos["lots"]:
                if remain <= 0:
                    break
                take = min(lot["qty"], remain)
                lot["qty"] -= take
                remain -= take
            pos["lots"] = [lot for lot in pos["lots"] if lot["qty"] > 1e-9]
            pos["qty"] = max(0, pos["qty"] - qty)
            if pos["qty"] == 0:
                pos["avg_cost"] = 0.0
        pos["available_qty"] = _available_of(pos)
    return positions, round(cash, 2)


def sell_capacity(
    data_dir: Path, symbol: str, account_id: str = DEFAULT_ACCOUNT_ID,
) -> tuple[int, int] | None:
    """(T+1 可卖数量, 同 symbol 已挂 pending 卖出合计); 无持仓返回 None。

    可卖数量按当前交易日现算 (与 _fill_order / overview 同口径): 物化文件里的
    available_qty 是上次重建时的 T+1 口径, 跨日后不会更新, 次日仍会是 0。
    pending 卖出单占用可卖额度, 否则多张单各自通过校验、成交时逐张扣减会超额。
    """
    pos = load_positions(data_dir, account_id).get(symbol)
    if pos is None or pos["qty"] <= 0:
        return None
    available = _available_of(pos, cn_today().isoformat())
    pending_sell = sum(
        int(o["qty"]) for o in load_orders(data_dir, account_id)
        if o["status"] == "pending" and o["side"] == "sell" and o["symbol"] == symbol
    )
    return available, pending_sell


def _available_of(pos: dict, today: str | None = None) -> int:
    """T+1 可卖数量: buy_date < today 的批次之和。today 为空则全部可卖 (重建口径)。"""
    if today is None:
        return int(sum(lot["qty"] for lot in pos["lots"]))
    return int(sum(lot["qty"] for lot in pos["lots"] if lot["date"] < today))


def _append_fill(data_dir: Path, fill: dict, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    p = _fills_path(data_dir, account_id)
    with PAPER_LOCK, p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(fill, ensure_ascii=False) + "\n")


def _materialize(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    """由台账重建 positions.json (每次成交后调用, 保持物化缓存与台账一致)。"""
    positions, _cash = replay_positions(data_dir, account_id=account_id)
    acc = get_account(data_dir, account_id)
    if acc is not None:
        today = cn_today().isoformat()
        for pos in positions.values():
            pos["available_qty"] = _available_of(pos, today)
    atomic_write_text(
        _root(data_dir, account_id) / "positions.json",
        json.dumps({"updated_at": _now_iso(), "positions": positions}, ensure_ascii=False, indent=2),
    )


def rebuild_positions(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> dict[str, dict]:
    """修复兜底: 强制由台账重建物化持仓。"""
    with PAPER_LOCK:
        positions, cash = replay_positions(data_dir, account_id=account_id)
        acc = get_account(data_dir, account_id)
        if acc is not None:
            acc["cash"] = cash
            save_account(data_dir, acc, account_id)
        today = cn_today().isoformat()
        for pos in positions.values():
            pos["available_qty"] = _available_of(pos, today)
        atomic_write_text(
            _root(data_dir, account_id) / "positions.json",
            json.dumps({"updated_at": _now_iso(), "positions": positions}, ensure_ascii=False, indent=2),
        )
        return positions


# ── 撮合 ────────────────────────────────────────────────
def _fill_order(
    data_dir: Path,
    order: dict,
    raw_price: float,
    day: str,
    account_id: str = DEFAULT_ACCOUNT_ID,
    *,
    settle: bool = False,
    bar: dict | None = None,
) -> dict | None:
    """按指定 raw 价成交一笔订单 (费用/滑点/资金与持仓校验), 返回 fill 或 None。

    调用方持锁。涨跌停按账户 queue_limit_orders 开关 (v0.3.66 起「当天有效, 隔日作废」):
    关 → expired 留痕; 开 → 当日开过板则按板价成交, 全天封死则盘中先挂、收盘结算
    (``settle=True``) 当日作废。资金/可卖不足直接过期。
    """
    acc = get_account(data_dir, account_id)
    symbol, side, qty = order["symbol"], order["side"], int(order["qty"])
    asset_type = order.get("asset_type", "stock")
    price = apply_slippage(raw_price, side, float(acc["slippage_bps"]))

    # 涨跌停检查 (基于上一交易日 raw close; 无上日收盘则跳过检查 — 新股/数据缺失)
    prev = _prev_close(data_dir, symbol, asset_type, day)
    if prev is not None:
        up, down = limit_prices(prev, symbol, asset_type)
        if side == "buy" and price >= up:
            board_price = _queue_or_expire(
                data_dir, order, acc, f"触及涨停 {up} 买不进 (模拟)", account_id,
                day=day, limit_price=up, side=side, bar=bar, settle=settle,
            )
            if board_price is None:
                return None
            price = float(board_price)  # 当日开过板: 按涨停价成交
        elif side == "sell" and price <= down:
            board_price = _queue_or_expire(
                data_dir, order, acc, f"触及跌停 {down} 卖不出 (模拟)", account_id,
                day=day, limit_price=down, side=side, bar=bar, settle=settle,
            )
            if board_price is None:
                return None
            price = float(board_price)  # 当日开过板: 按跌停价成交

    fee = buy_fee(qty, price, acc["commission_pct"]) if side == "buy" else sell_fee(qty, price, acc["commission_pct"], acc["stamp_tax_pct"])
    gross = qty * price
    if side == "buy":
        if gross + fee > float(acc["cash"]) + 1e-6:
            _expire(data_dir, order, f"资金不足 (需 {gross + fee:.2f}, 可用 {acc['cash']:.2f})", account_id)
            return None
        # 资金占用兜底: 只计入 created_at 早于本单的其他 pending 买入 (先到先得,
        # 早单优先成交, 晚单不占早单的额度) — 防止多张 pending 买入各自通过预检、
        # 成交时逐张扣现金而穿透。
        earlier_cash = sum(
            int(o["qty"]) * float(o["ref_price"] or 0)
            for o in load_orders(data_dir, account_id)
            if o["status"] == "pending" and o["side"] == "buy"
            and o["id"] != order["id"]
            and _order_sort_key(o) < _order_sort_key(order)
        )
        if earlier_cash and gross + fee + earlier_cash > float(acc["cash"]) + 1e-6:
            _expire(data_dir, order, f"资金被更早的待成交买入单占用 (约 {earlier_cash:.0f}, 可用 {acc['cash']:.0f})", account_id)
            return None
    if side == "sell":
        pos = load_positions(data_dir, account_id).get(symbol)
        avail = _available_of(pos, day) if pos else 0
        if pos is None or pos["qty"] < qty or avail < qty:
            _expire(data_dir, order, f"可卖数量不足 (T+1): 可卖 {avail}", account_id)
            return None
        # 超卖防护 (撮合侧兜底): 只计入 created_at 早于本单的其他 pending 卖出 —
        # 先到先得, 早单优先成交; 剩余额度不足则本单拒 (而非成交出负持仓)。
        pending_sell = sum(
            int(o["qty"]) for o in load_orders(data_dir, account_id)
            if o["status"] == "pending" and o["side"] == "sell" and o["symbol"] == symbol
            and o["id"] != order["id"]
            and _order_sort_key(o) < _order_sort_key(order)
        )
        if pending_sell + qty > avail:
            _expire(data_dir, order, f"可卖数量被更早的待成交卖出单占用: 可卖 {avail}, 先到 {pending_sell}", account_id)
            return None

    fill = {
        "seq": int(datetime.now().timestamp() * 1000),
        "ts": _now_iso(),
        "date": day,
        "order_id": order["id"],
        "symbol": symbol,
        "name": (order.get("name") or "").strip() or None,
        "asset_type": asset_type,
        "side": side,
        "qty": qty,
        "price": price,
        "fee": fee,
        "kind": "fill",
        # v0.3.60: 把下单时的决策依据带进成交台账 —— 用户要求「成交后也能回看
        # 当时为什么买 / 什么条件触发卖」, 否则只能翻订单文件再对照 source id。
        # 老台账没有这个键, 读取方一律 .get("detail") 判空。
        "detail": dict(order["detail"]) if isinstance(order.get("detail"), dict) else None,
    }
    _append_fill(data_dir, fill, account_id)

    order["status"] = "filled"
    order["filled_at"] = fill["ts"]
    order["fill_price"] = price
    order["fees"] = fee
    save_order(data_dir, order, account_id)

    # 现金按台账重放结果定版 (重放是权威, 避免双写不一致)
    _cash = replay_positions(data_dir, account_id=account_id)[1]
    acc["cash"] = _cash
    save_account(data_dir, acc, account_id)
    _materialize(data_dir, account_id)

    # 成交落告警记录 (监控中心触发历史可见; source=paper 走前端通用渲染)
    try:
        label = "模拟盘" if account_id == DEFAULT_ACCOUNT_ID else f"模拟盘[{acc.get('name') or account_id}]"
        from app.services import alert_store
        alert_store.append_many(data_dir, [{
            "ts": int(datetime.now().timestamp() * 1000),
            "source": "paper",
            "type": "paper_fill",
            "rule_id": None,
            "rule_name": "",
            "strategy_id": None,
            "symbol": symbol,
            "name": "",
            "message": f"{label}{'买入' if side == 'buy' else '卖出'} {symbol} {qty}股 @ {price:.3f} (费 {fee:.2f})",
            "price": price,
            "change_pct": 0,
            "signals": [],
            "severity": "info",
            "conditions": [],
            "logic": "and",
        }])
    except Exception as e:
        logger.warning("paper 成交告警落盘失败 (不影响账务): %s", e)

    # 0.3.35: 自动跟单买入成交后, 若账户没有该标的的活跃计划则补建一份
    # (持仓表止损/目标列的数据来源; source="auto")。软失败, 不影响成交。
    if side == "buy" and str(order.get("source") or "").startswith("auto"):
        from app.strategy import paper_plans as _pp
        _pp.ensure_plan_for_fill(
            data_dir, account_id, symbol, price, qty,
            # 0.3.47: 订单自带 name 就随计划落盘, 否则计划表「代码/名称」只剩代码
            name=(str(order.get("name") or "").strip() or None),
            note=f"自动跟单买入成交后补建 (order {order['id']})",
        )

    logger.info("paper filled: %s %s %d x %.3f fee %.2f", side, symbol, qty, price, fee)
    return fill


def _expire(data_dir: Path, order: dict, reason: str, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    """拒单置 expired 并立即落盘 (撮合拒绝必须留痕, 不允许静默丢弃)。"""
    order["status"] = "expired"
    order["reason"] = reason
    save_order(data_dir, order, account_id)


def _board_opened(bar: dict | None, side: str, limit_price: float) -> bool:
    """当日有没有开过板 (决定「挂在板上能不能成交」)。

    买单被涨停挡住时, 只有盘中有人以低于涨停价成交过 (当日最低价 < 涨停价) 才可能
    轮到我们; 一字板全天封死则买不进, 反之跌停一字板卖不出。high/low 缺失时退回用
    收盘价比较 (老数据/精简分区)。
    """
    if not bar or limit_price is None:
        return False
    if side == "buy":
        ref = bar.get("low")
        if ref is None:
            ref = bar.get("close")
        return ref is not None and float(ref) < float(limit_price) - 1e-6
    ref = bar.get("high")
    if ref is None:
        ref = bar.get("close")
    return ref is not None and float(ref) > float(limit_price) + 1e-6


# 涨跌停「当日作废」写进 reason 的固定片段 —— paper_auto 的冷却判断靠它识别
# 「这只票当天根本没买到, 明天重新选到应该还能买」。
LIMIT_EXPIRE_NOTE = "当日作废"


def _queue_or_expire(
    data_dir: Path,
    order: dict,
    acc: dict,
    reason: str,
    account_id: str = DEFAULT_ACCOUNT_ID,
    *,
    day: str | None = None,
    limit_price: float | None = None,
    side: str | None = None,
    bar: dict | None = None,
    settle: bool = False,
) -> float | None:
    """涨跌停拒单处理 (v0.3.66「当天有效, 隔日作废」)。

    返回非空价格 = 当日开过板, 可以按涨跌停价成交, 调用方用这个价继续走成交流程;
    返回 None = 本单已过期或继续挂着, 调用方直接 return。

    规则:
      - ``queue_limit_orders`` 关 → 直接过期 (原 V1 口径, 留痕不排队);
      - 开 → 只有「当天开过板」才排板成交 (买单看当日最低价 < 涨停价, 卖单看当日最高价
        > 跌停价)。全天封死时: 盘中 (``settle=False``) 先挂着等今天后面的行情, 收盘结算
        (``settle=True``) 时**当日作废** —— 隔日再追昨天选出来的板已经失去意义, 由下一轮
        选股重新判断。停牌无行情不走这里 (见 settle_day 的 postponed 顺延分支)。
    """
    if not acc.get("queue_limit_orders"):
        _expire(data_dir, order, reason, account_id)
        return None
    if limit_price is None or side not in ("buy", "sell"):
        _expire(data_dir, order, reason, account_id)
        return None

    # 注意: 盘中 (settle=False) 绝不能去读当日日K 判断开没开板 —— 那个时候当日
    # 的 low/high 还没定型, 读了就是用「未来的最低价」回填当下, 属于前视偏差。
    # 盘中一律先挂着, 收盘结算 (settle=True) 时调用方把当日 bar 传进来再判。
    if _board_opened(bar, side, limit_price):
        # 开过板 → 等价于「排涨停板 / 排队跌停出货」, 按板价成交 (不再叠加滑点)
        order["reason"] = f"{reason}; 当日开过板, 按 {limit_price:.2f} 成交 (模拟排板)"
        order["board_filled"] = True
        return float(limit_price)

    if not settle:
        # 盘中还不知道今天会不会开板, 先挂着 (不改 order_type, 收盘结算时再判)
        order["reason"] = (
            f"{reason}; 当前全天封死, 收盘仍未开板则当日作废 (隔日不再顺延)"
        )
        save_order(data_dir, order, account_id)
        return None

    _expire(
        data_dir,
        order,
        f"{reason}; 全天封死未开板, {LIMIT_EXPIRE_NOTE} (隔日不再顺延, 由下一轮选股重新判断)",
        account_id,
    )
    return None


def day_fill_events(data_dir: Path, day: str, account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict]:
    """指定交易日的全部成交 → 推送事件。

    盘后结算路径 (daily_pipeline paper_settle) 用它把结算成交留痕到告警中心;
    盘中即时成交走 evaluate_intraday 返回值, 不经过本函数。
    """
    acc = get_account(data_dir, account_id)
    acc_name = str((acc or {}).get("name") or account_id) if acc is not None else ""
    return [
        _fill_event(f, account_id, account_name=acc_name)
        for f in load_fills(data_dir, account_id)
        if f.get("date") == day and f.get("kind") == "fill"
    ]


def _fill_event(fill: dict, account_id: str, account_name: str = "") -> dict:
    """成交台账行 → 推送事件。字段对齐监控告警 (AlertEvent), 供 SSE toast /
    语音播报 / 系统通知 / alert_store 留痕 / Webhook 复用, 前端无需新管道。
    ts 用 fill.seq (毫秒), 与 alert_store 的 ts 口径一致; 文案用中文可读措辞。
    """
    side_label = "买入" if fill["side"] == "buy" else "卖出"
    acc_label = str(account_name or "").strip()
    message = (
        f"[{acc_label}] 模拟盘{side_label}成交 {fill['qty']}股 @ {fill['price']:.2f}"
        if acc_label
        else f"模拟盘{side_label}成交 {fill['qty']}股 @ {fill['price']:.2f}"
    )
    return {
        "source": "paper",
        "type": "fill",
        "severity": "info",
        "ts": int(fill["seq"]),
        "symbol": fill["symbol"],
        "side": fill["side"],
        "qty": fill["qty"],
        "price": fill["price"],
        "account_id": account_id,
        "account_name": acc_label or account_id,
        "message": message,
    }


def evaluate_intraday(data_dir: Path, snapshot: dict[str, float], account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict]:
    """盘中钩子: 用最新快照价撮合 pending 即时单。返回本次成交事件列表。

    snapshot: {symbol: raw 最新价} (来自 enriched raw_close)。仅处理 market 单;
    调用方 (quote_service) 已保证交易时段。ETF 不在快照内自然顺延。
    事件由调用方广播 (SSE/语音/系统通知/留痕/Webhook), 域模块只产出不投递。

    冻结 (status != "active") 账户直接跳过: 「停止」语义必须连已挂出的 pending
    单一起暂停撮合, 否则停止按钮只挡住新订单而不挡存量单。
    """
    events: list[dict] = []
    with PAPER_LOCK:
        acc = get_account(data_dir, account_id)
        if acc is None or acc.get("status") != "active":
            return events
        today = cn_today().isoformat()
        pending_orders = sorted(
            (o for o in load_orders(data_dir, account_id) if o["status"] == "pending" and o["order_type"] == "market"),
            key=_order_sort_key,
        )
        for order in pending_orders:
            price = snapshot.get(order["symbol"])
            if price is None or price <= 0:
                continue  # 无快照顺延
            fill = _fill_order(data_dir, order, float(price), today, account_id)
            if fill is not None:
                events.append(_fill_event(
                    fill, account_id,
                    account_name=str(acc.get("name") or account_id),
                ))
    return events


# ── 行情读取 (结算用, 与账户无关) ───────────────────────
def _daily_path(data_dir: Path, asset_type: str) -> Path:
    sub = "kline_etf_daily" if asset_type == "etf" else "kline_daily"
    return data_dir / sub


def read_daily_bar(data_dir: Path, symbol: str, asset_type: str, day: str) -> dict | None:
    """读某标的某日 raw OHLC (不复权); 无数据返回 None。

    v0.3.66 起额外返回 high / low —— 「涨停价挂单当天能不能成交」只能靠当日最低价
    判断有没有开过板 (low < 涨停价), 只拿 open/close 是不够的。
    """
    base = _daily_path(data_dir, asset_type)
    if not base.exists():
        return None
    try:
        df = (
            scan_daily_parquet((base / "**" / "*.parquet").as_posix())
            .filter((pl.col("symbol") == symbol) & (pl.col("date") == _date.fromisoformat(day)))
            .collect()
        )
    except Exception as e:
        logger.warning("paper read_daily_bar failed %s %s: %s", symbol, day, e)
        return None
    if df.is_empty():
        return None
    row = df.to_dicts()[0]
    return {
        "open": float(row["open"]),
        "close": float(row["close"]),
        # 老数据/精简分区可能没有 high/low, 缺了按 None 处理 (调用方自行降级)
        "high": float(row["high"]) if row.get("high") is not None else None,
        "low": float(row["low"]) if row.get("low") is not None else None,
    }


def _prev_close(data_dir: Path, symbol: str, asset_type: str, day: str) -> float | None:
    """day 之前最近一个有数据的交易日 raw close (严格 < day, 按日期排序取最后)。"""
    base = _daily_path(data_dir, asset_type)
    if not base.exists():
        return None
    try:
        df = (
            scan_daily_parquet((base / "**" / "*.parquet").as_posix())
            .filter((pl.col("symbol") == symbol) & (pl.col("date") < _date.fromisoformat(day)))
            .sort("date")
            .select(pl.col("close").last())
            .collect()
        )
    except Exception as e:
        logger.warning("paper prev_close failed %s: %s", symbol, e)
        return None
    if df.is_empty() or df["close"][0] is None:
        return None
    return float(df["close"][0])


# ── 展示估值价 (最近日线收盘 + 昨收) ─────────────────────
#: 最近收盘价缓存: (表名, 最近分区名元组) → (写入时刻, {symbol: {date,last,prev}})
_HIST_CACHE: dict[tuple[str, str, tuple[str, ...]], tuple[float, dict[str, dict]]] = {}
_HIST_CACHE_TTL = 30.0
_HIST_CACHE_LOCK = threading.Lock()


def _recent_daily_files(base: Path, lookback: int) -> tuple[list[str], tuple[str, ...]]:
    """最近 lookback 个日期分区的 part.parquet (按分区名排序取尾部)。"""
    if not base.exists():
        return [], ()
    try:
        parts = sorted(p for p in base.iterdir() if p.is_dir() and p.name.startswith("date="))
    except Exception as e:  # noqa: BLE001 — 目录不可读按无数据处理
        logger.warning("paper 日线分区列举失败 %s: %s", base, e)
        return [], ()
    tail = parts[-lookback:]
    files = [str(p / "part.parquet") for p in tail if (p / "part.parquet").exists()]
    return files, tuple(p.name for p in tail)


def _table_close_history(data_dir: Path, table: str, lookback: int) -> dict[str, dict]:
    """单表最近若干交易日的 raw close: {symbol: {date, last, prev}}。

    只扫尾部 lookback 个日期分区 (不扫全表), 结果按 (表, 数据目录, 分区名) 缓存 ——
    21 个模拟账户 /compare 共用一份, 不会把全表扫描放大 21 次。

    缓存键必须带 data_dir: 生产只有一个库, 但测试/多库场景下两个不同目录的分区名
    完全相同 (都叫 `date=2026-09-24`), 只用 (表, 分区名) 会互相串数据 ——
    实测表现为「另一个测试的收盘价泄漏进来」, 排查成本极高。
    """
    base = data_dir / table
    files, sig = _recent_daily_files(base, lookback)
    if not files:
        return {}
    key = (table, str(base), sig)
    now = time.monotonic()
    with _HIST_CACHE_LOCK:
        hit = _HIST_CACHE.get(key)
        if hit is not None and now - hit[0] < _HIST_CACHE_TTL:
            return hit[1]
    try:
        df = (
            scan_daily_parquet(files)
            .select(["symbol", "date", "close"])
            .filter(pl.col("close").is_not_null())
            .sort(["symbol", "date"])
            .group_by("symbol", maintain_order=True)
            .agg(
                pl.col("date").last().alias("date"),
                pl.col("close").tail(2).alias("closes"),
            )
            .collect()
        )
    except Exception as e:  # noqa: BLE001 — 估值属展示口径, 读失败降级成本价
        logger.warning("paper 最近收盘价读取失败 %s: %s", table, e)
        return {}
    out: dict[str, dict] = {}
    for row in df.iter_rows(named=True):
        closes = row["closes"] or []
        if not closes:
            continue
        last = closes[-1]
        prev = closes[-2] if len(closes) >= 2 else None
        if last is None:
            continue
        out[str(row["symbol"])] = {
            "date": str(row["date"]) if row["date"] is not None else None,
            "last": float(last),
            "prev": float(prev) if prev is not None else None,
        }
    with _HIST_CACHE_LOCK:
        _HIST_CACHE[key] = (now, out)
    return out


def recent_close_history(
    data_dir: Path,
    symbols: list[str] | None = None,
    asset_types: dict[str, str] | None = None,
    *,
    lookback: int = 6,
) -> dict[str, dict]:
    """最近收盘价 + 昨收 (展示估值口径): {symbol: {date, last, prev}}。

    etf 标的取 kline_etf_daily, 其余取 kline_daily; 两表都有的标的按 asset_type
    定权威表, 避免把 510300 这类同码 ETF 与股票口径混用。
    """
    asset_types = asset_types or {}
    stock_hist = _table_close_history(data_dir, "kline_daily", lookback)
    etf_hist = _table_close_history(data_dir, "kline_etf_daily", lookback)
    out: dict[str, dict] = {}
    for sym, row in stock_hist.items():
        out[sym] = row
    for sym, row in etf_hist.items():
        if asset_types.get(sym) == "etf" or sym not in out:
            out[sym] = row
    if symbols is not None:
        want = set(symbols)
        out = {s: v for s, v in out.items() if s in want}
    return out


def _index_close(data_dir: Path, day: str) -> float | None:
    """沪深300 当日 raw close (基准对比); 指数日K缺失返回 None。"""
    base = data_dir / "kline_index_daily"
    if not base.exists():
        return None
    try:
        df = (
            scan_daily_parquet((base / "**" / "*.parquet").as_posix())
            .filter((pl.col("symbol") == "000300.SH") & (pl.col("date") == _date.fromisoformat(day)))
            .select("close")
            .collect()
        )
    except Exception as e:
        logger.warning("paper index close read failed: %s", e)
        return None
    if df.is_empty() or df["close"][0] is None:
        return None
    return float(df["close"][0])


def _factor_on(data_dir: Path, symbol: str, asset_type: str, day: str) -> float | None:
    """symbol 在 day 的除权因子 (无因子文件/无当日事件返回 None)。"""
    sub = "adj_factor_etf" if asset_type == "etf" else "adj_factor"
    p = data_dir / sub / "all.parquet"
    if not p.exists():
        return None
    try:
        df = (
            pl.scan_parquet(p.as_posix())
            .filter((pl.col("symbol") == symbol) & (pl.col("trade_date") == _date.fromisoformat(day)))
            .select("ex_factor")
            .collect()
        )
    except Exception as e:
        logger.warning("paper factor read failed %s: %s", symbol, e)
        return None
    if df.is_empty() or df["ex_factor"][0] is None:
        return None
    f = float(df["ex_factor"][0])
    return f if f > 0 else None


# ── 盘后结算 ────────────────────────────────────────────
def _placed_after_price_time(order: dict, day: str) -> bool:
    """订单 (盘中排队的按排队时刻) 是否晚于 day 结算价格的打印时刻。

    next_open 用当日 09:30 开盘价, close / market 兜底用当日 15:00 收盘价。下单或
    排队发生在同一交易日该时刻之后, 说明这个价格在下单时已经打印过, 按它成交等于
    拿已知价格回填 (次日开盘单的口径是次一交易日 raw_open), 应留到下一交易日结算。
    更早日期的订单不受影响; 时间戳缺失或无法解析时不拦截 (沿用原行为)。
    """
    stamp = order.get("queued_at") or order.get("created_at")
    try:
        ts = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return False
    if ts.tzinfo is not None:
        ts = ts.astimezone(CN_TZ)
    if ts.date().isoformat() != day:
        return False
    price_time = _SESSION_OPEN if order.get("order_type") == "next_open" else _SESSION_CLOSE
    return ts.time() >= price_time


def pending_today_hint(
    data_dir: Path, order: dict, day: str | None = None, account_id: str = DEFAULT_ACCOUNT_ID
) -> dict | None:
    """pending 单「今天到底能不能成交」的实时判定 (只读, 不撮合, 不改任何状态)。

    为什么需要 (v0.3.63): 涨跌停排队的单子在 ``reason`` 里留的是**被拒那天**的
    文案 (「触及跌停 16.45 卖不出」), 之后每天重试都在 `_fill_order` 内部重算,
    但除非又失败否则不会再写 reason。于是界面上一张昨天排队的单, 到今天仍显示
    昨天的跌停价, 看着像「一直挂昨天的价格」, 用户无法判断今天到底能不能卖出。

    这里按今天的日线重新算一遍: 今日开盘/收盘、今日涨跌停价、是否仍被封住、
    以及「今天下的单已过开盘价打印时刻, 要顺延」的情况。仅供展示。
    """
    if order.get("status") != "pending":
        return None
    day = day or cn_today().isoformat()
    symbol = str(order.get("symbol") or "")
    asset_type = str(order.get("asset_type") or "stock")
    side = str(order.get("side") or "")
    if not symbol or side not in ("buy", "sell"):
        return None

    bar = read_daily_bar(data_dir, symbol, asset_type, day)
    prev = _prev_close(data_dir, symbol, asset_type, day)
    out: dict = {
        "day": day,
        "open": bar["open"] if bar else None,
        "close": bar["close"] if bar else None,
        "prev_close": prev,
        "up": None,
        "down": None,
        "fillable": None,
        "blocked": "",
        "note": "",
    }
    if prev is not None and prev > 0:
        up, down = limit_prices(prev, symbol, asset_type)
        out["up"], out["down"] = up, down
    if bar is None:
        out["note"] = "今日暂无日K (未开盘或停牌), 收盘结算后再判"
        return out

    raw = bar["open"] if order.get("order_type") == "next_open" else bar["close"]
    # 成交价还带滑点 (与 _fill_order 一致), 所以「能不能成交」要按含滑点的价判。
    slippage = 0.0
    acc = get_account(data_dir, account_id)
    if acc is not None:
        try:
            slippage = float(acc.get("slippage_bps") or 0.0)
        except (TypeError, ValueError):
            slippage = 0.0
    price = apply_slippage(raw, side, slippage)

    if out["up"] is not None:
        if side == "buy" and price >= out["up"]:
            out["fillable"] = False
            out["blocked"] = f"今日涨停 {out['up']}"
        elif side == "sell" and price <= out["down"]:
            out["fillable"] = False
            out["blocked"] = f"今日跌停 {out['down']}"
        else:
            out["fillable"] = True
    else:
        out["fillable"] = True  # 无昨收 (新股/缺数据) 时不拦, 与 _fill_order 一致

    if _placed_after_price_time(order, day):
        out["fillable"] = False
        out["note"] = "今天下的单已过开盘价打印时刻, 本日不成交, 顺延到下一交易日"
    elif not out["fillable"]:
        # v0.3.66: 不再是「继续排队」—— 当天没开板就作废
        opened = _board_opened(bar, side, out["up"] if side == "buy" else out["down"])
        if opened:
            out["fillable"] = True
            board = out["up"] if side == "buy" else out["down"]
            out["note"] = f"今日开过板, 盘后按 {'涨停' if side == 'buy' else '跌停'}价 {board} 成交"
        else:
            out["note"] = "今日全天封死, 收盘结算时当日作废 (隔日不再顺延, 明天重新选股)"
    elif out["fillable"]:
        out["note"] = f"今日按 {raw:.2f} 可成交, 盘后结算时入账"
    return out


def settle_day(data_dir: Path, day: str, account_id: str = DEFAULT_ACCOUNT_ID) -> dict:
    """盘后管道阶段: 撮合顺延单 → 除权调整 → 定版净值。幂等 (重跑同日安全)。

    撮合顺序: close 单用 raw_close; next_open 单用 raw_open; 仍 pending 的
    market 单 (当日无快照) 也按 raw_close 兜底成交 — 避免停牌外无限顺延。
    当日开盘后才下 / 排队的 next_open 单, 以及收盘后才下的 close / market 单,
    当日不成交也不计顺延, 留到下一交易日 (见 _placed_after_price_time)。

    冻结 (status != "active") 账户整体跳过: 停止的账户不撮合顺延单、不做除权、
    不写净值, 保持停牌前状态直到用户重新启动。
    """
    summary = {"filled": 0, "expired": 0, "corp_actions": 0, "nav": None, "account": account_id}
    with PAPER_LOCK:
        acc = get_account(data_dir, account_id)
        if acc is None or acc.get("status") != "active":
            return summary
        pending_orders = sorted(
            (o for o in load_orders(data_dir, account_id) if o["status"] == "pending"),
            key=_order_sort_key,
        )
        for order in pending_orders:
            bar = read_daily_bar(data_dir, order["symbol"], order.get("asset_type", "stock"), day)
            if bar is None:
                order["postponed"] = int(order.get("postponed", 0)) + 1
                if order["postponed"] > MAX_POSTPONE_DAYS:
                    order["status"] = "expired"
                    order["reason"] = f"连续 {MAX_POSTPONE_DAYS} 个交易日无行情, 自动过期"
                    save_order(data_dir, order, account_id)
                    summary["expired"] += 1
                else:
                    save_order(data_dir, order, account_id)
                continue
            if _placed_after_price_time(order, day):
                continue  # 下单/排队时该价已打印, 留到下一交易日 (不计顺延)
            # next_open 用开盘价; close 与 market 兜底用收盘价
            raw = bar["open"] if order["order_type"] == "next_open" else bar["close"]
            before = order["status"]
            if _fill_order(data_dir, order, raw, day, account_id, settle=True, bar=bar) is not None:
                summary["filled"] += 1
            elif before == "pending" and order["status"] == "expired":
                summary["expired"] += 1

        # 除权调整 (仅持仓标的; 幂等: 同一 symbol 同日只应用一次 — 重跑结算不二次乘因子)
        positions = load_positions(data_dir, account_id)
        applied = {
            (f["symbol"], f["date"])
            for f in load_fills(data_dir, account_id)
            if f.get("kind") == "corp_action"
        }
        for symbol, pos in positions.items():
            if pos["qty"] <= 0:
                continue
            factor = _factor_on(data_dir, symbol, pos.get("asset_type", "stock"), day)
            if factor is None or factor == 1.0 or (symbol, day) in applied:
                continue
            before_qty, before_cost = pos["qty"], pos["avg_cost"]
            _append_fill(data_dir, {
                "seq": int(datetime.now().timestamp() * 1000),
                "ts": _now_iso(),
                "date": day,
                "order_id": None,
                "symbol": symbol,
                "asset_type": pos.get("asset_type", "stock"),
                "side": "corp_action",
                "kind": "corp_action",
                "factor": factor,
                "qty_before": before_qty,
                "cost_before": before_cost,
            }, account_id)
            summary["corp_actions"] += 1
        if summary["corp_actions"]:
            _materialize(data_dir, account_id)

        # 定版净值 (幂等: 重写当日行); 顺带记录沪深300 收盘作基准对比
        # v0.3.61: 必须用该日的 as-of 持仓与现金, 不能用当前物化状态 —— 补历史
        # 日期时以当前状态算出的净值是错的 (2026-11-17 实测 923 上 21 个账户
        # 有 13 个的 11-16 行偏差 120~9648 元, 连带「今日盈亏」也错)。
        nav = None
        try:
            positions_asof, cash_asof = as_of_state(data_dir, day, account_id)
            prices_asof: dict[str, float] = {}
            for symbol, pos in positions_asof.items():
                if pos["qty"] <= 0:
                    continue
                bar = read_daily_bar(data_dir, symbol, pos.get("asset_type", "stock"), day)
                if bar is not None:
                    prices_asof[symbol] = bar["close"]
            nav = daily_nav(
                data_dir, day, price_map=prices_asof, account_id=account_id,
                positions=positions_asof, cash=cash_asof,
            )
        except Exception as e:  # noqa: BLE001 — as-of 重放失败退回旧口径, 至少不中断结算
            logger.warning("paper settle %s as-of 定版失败, 退回当前状态: %s", day, e)
            nav = daily_nav(data_dir, day, account_id=account_id)
        if nav is not None:
            benchmark = _index_close(data_dir, day)
            if benchmark is not None:
                nav["benchmark_close"] = benchmark
            _write_nav_line(data_dir, day, nav, account_id)
            summary["nav"] = nav
    return summary


# ── 净值与总览 ──────────────────────────────────────────
def latest_prices_from_daily(data_dir: Path, day: str, account_id: str = DEFAULT_ACCOUNT_ID) -> dict[str, float]:
    """day 收盘后各持仓标的 raw_close (定版用)。"""
    out: dict[str, float] = {}
    for symbol, pos in load_positions(data_dir, account_id).items():
        if pos["qty"] <= 0:
            continue
        bar = read_daily_bar(data_dir, symbol, pos.get("asset_type", "stock"), day)
        if bar is not None:
            out[symbol] = bar["close"]
    return out


def as_of_state(
    data_dir: Path, day: str, account_id: str = DEFAULT_ACCOUNT_ID,
) -> tuple[dict[str, dict], float]:
    """day 收盘时点的 (持仓, 现金) —— 由台账 as-of 重放得到 (v0.3.61)。

    为什么需要它: 补历史日期时不能用「当前」持仓与现金。物化持仓文件
    (positions.json) 和 account.cash 永远是最新值, 拿它们算过去的某一天,
    只要那天之后账户又发生过买卖, 写出来的净值就是错的 (2026-11-17 实测:
    923 上 21 个账户有 13 个的 11-16 行偏差 120~9648 元, 导致「今日盈亏」
    连带算错)。
    """
    try:
        all_fills = load_fills(data_dir, account_id)
    except Exception:  # noqa: BLE001 — 台账读不到就退回当前状态, 至少不炸
        return load_positions(data_dir, account_id), float(
            (get_account(data_dir, account_id) or {}).get("cash") or 0.0)
    sub = [f for f in all_fills if str(f.get("date") or "") <= day]
    return replay_positions(data_dir, fills=sub, account_id=account_id)


def daily_nav(
    data_dir: Path,
    day: str,
    price_map: dict[str, float] | None = None,
    account_id: str = DEFAULT_ACCOUNT_ID,
    *,
    positions: dict[str, dict] | None = None,
    cash: float | None = None,
) -> dict | None:
    """某日定版净值 {date, cash, mv, nav}; 缺行情的持仓按成本计 (保守, 留痕调用方)。

    v0.3.61: 新增 positions / cash 两个可选入参, 用于按「该日 as-of 状态」定版
    (见 as_of_state)。不传则仍读当前物化持仓与账户现金 —— 那只对「结算当天」
    正确, 补历史日期必须传入 as-of 值。
    """
    acc = get_account(data_dir, account_id)
    if acc is None:
        return None
    if positions is None:
        positions = load_positions(data_dir, account_id)
    if cash is None:
        cash = float(acc["cash"])
    prices = price_map if price_map is not None else latest_prices_from_daily(data_dir, day, account_id)
    missing = [s for s, p in positions.items() if p["qty"] > 0 and s not in prices]
    if missing:
        logger.warning("paper nav %s: 缺行情按成本计: %s", day, missing)
    mv = 0.0
    for symbol, pos in positions.items():
        if pos["qty"] <= 0:
            continue
        price = prices.get(symbol, pos["avg_cost"])
        mv += pos["qty"] * price
    return {"date": day, "cash": round(float(cash), 2), "mv": round(mv, 2), "nav": round(float(cash) + mv, 2)}


def recompute_nav_days(
    data_dir: Path,
    days: list[str],
    account_id: str = DEFAULT_ACCOUNT_ID,
) -> dict:
    """按 as-of 台账重算指定日期的净值行并覆盖写回 (v0.3.61, 幂等)。

    用于纠正历史上用「当前持仓/现金」写错的净值行 —— 只重写 nav/daily.jsonl
    里已有的日期, 不撮合订单、不改持仓、不动现金, 因此不会引入任何副作用。
    返回 {"days": [...], "changed": n, "before": {...}, "after": {...}}。
    """
    out: dict = {"days": [], "changed": 0, "before": {}, "after": {}, "account": account_id}
    if not days:
        return out
    existing = {str(r.get("date") or ""): r for r in load_nav(data_dir, account_id)}
    with PAPER_LOCK:
        for day in days:
            old = existing.get(day)
            if old is None:
                continue  # 只纠正已有行, 不凭空造历史
            try:
                positions_asof, cash_asof = as_of_state(data_dir, day, account_id)
                prices: dict[str, float] = {}
                for symbol, pos in positions_asof.items():
                    if pos["qty"] <= 0:
                        continue
                    bar = read_daily_bar(data_dir, symbol, pos.get("asset_type", "stock"), day)
                    if bar is not None:
                        prices[symbol] = bar["close"]
                nav = daily_nav(
                    data_dir, day, price_map=prices, account_id=account_id,
                    positions=positions_asof, cash=cash_asof,
                )
            except Exception as e:  # noqa: BLE001 — 单日失败不影响其它日
                logger.warning("recompute_nav %s %s 失败: %s", account_id, day, e)
                continue
            if nav is None:
                continue
            benchmark = old.get("benchmark_close")
            if benchmark is not None:
                nav["benchmark_close"] = benchmark
            old_nav = old.get("nav")
            if old_nav is not None and abs(float(old_nav) - float(nav["nav"])) < 0.005:
                continue  # 已正确, 不重写
            _write_nav_line(data_dir, day, nav, account_id)
            out["days"].append(day)
            out["changed"] += 1
            out["before"][day] = old_nav
            out["after"][day] = nav["nav"]
    if out["changed"]:
        logger.info("recompute_nav %s: %s", account_id, {
            k: out[k] for k in ("days", "changed")})
    return out


def _write_nav_line(data_dir: Path, day: str, nav: dict, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    p = _nav_dir(data_dir, account_id) / "daily.jsonl"
    lines: list[str] = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(line).get("date") != day:
                    lines.append(line)
            except Exception:
                continue
    lines.append(json.dumps(nav, ensure_ascii=False))
    lines.sort(key=lambda s: json.loads(s)["date"])
    atomic_write_text(p, "\n".join(lines) + "\n")


def load_nav(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict]:
    p = _nav_dir(data_dir, account_id) / "daily.jsonl"
    if not p.exists():
        return []
    out: list[dict] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def overview(
    data_dir: Path,
    price_map: dict[str, float] | None = None,
    account_id: str = DEFAULT_ACCOUNT_ID,
    *,
    valuation: str = "cost",
) -> dict:
    """总览: 现金 + 持仓市值 + 估算净值。

    估值口径由 valuation 决定 (三者优先级: price_map > valuation='daily' > 成本价):
      - 传 price_map: 盘中实时快照价 (estimating=True) —— 优先级最高, 保持旧契约;
      - valuation='daily': 用最近一根日线 raw close 估值, 同时给出「今日盈亏」
        (昨收 → 最新价)。展示层 (API) 用这个口径, 非交易时段不会再退回成本价;
      - valuation='cost' (默认): 成本价兜底 —— 内部调用方 (计划/结算) 沿用旧口径,
        避免本改动影响建计划的股数计算。
    """
    acc = get_account(data_dir, account_id)
    if acc is None:
        return {"initialized": False}
    positions = load_positions(data_dir, account_id)

    # 盘中实时口径同样要读日线: 实时快照只给「现价」, 没有「昨收」就算不出
    # 每只持仓的今日盈亏 —— 那正是持仓表「今日盈亏」列恒为 `--` 的原因。
    hist: dict[str, dict] = {}
    if positions and (valuation == "daily" or price_map is not None):
        asset_types = {s: p.get("asset_type", "stock") for s, p in positions.items() if p["qty"] > 0}
        try:
            hist = recent_close_history(data_dir, list(asset_types), asset_types)
        except Exception as e:  # noqa: BLE001 — 估值属展示口径, 读取失败降级成本价
            logger.warning("paper overview 最近收盘价不可用, 降级成本价: %s", e)
            hist = {}

    today = cn_today().isoformat()
    # 今日买入的含费成本 (每标的): 今天才建的仓, 今日盈亏的基准是**买入价**而不是
    # 昨收 —— 昨收到买入价这一段发生在建仓之前, 算进今天会凭空造出几万块的假亏损。
    # 2026-11-17 实测 (用户 m37565): 923「游资·龙头首阴低吸」当天 5.6728 买入
    # 600892.SH 10500 股, 现价 5.49, 真实 -1,925.36 (-3.23%), 旧逻辑拿昨收 6.10
    # 当基准报出 -6,405.00 (-10.00%), 用户当场发现「今天买的怎么可能亏十个点」。
    today_buy_unit: dict[str, float] = {}
    today_buy_qty: dict[str, int] = {}
    if positions:
        try:
            for f in load_fills(data_dir, account_id):
                if f.get("kind", "fill") != "fill" or f.get("side") != "buy":
                    continue
                if str(f.get("date") or "") != today:
                    continue
                sym = f["symbol"]
                q = int(f["qty"])
                if q <= 0:
                    continue
                px = float(f["price"])
                fee = float(f.get("fee", 0) or 0)
                done = today_buy_qty.get(sym, 0)
                cost_before = today_buy_unit.get(sym, 0.0) * done
                today_buy_qty[sym] = done + q
                today_buy_unit[sym] = (cost_before + px * q + fee) / today_buy_qty[sym]
        except Exception as e:  # noqa: BLE001 — 读不到台账时退回纯昨收口径
            logger.warning("paper overview 今日买入成本不可用, 按昨收计: %s", e)

    holdings = []
    mv = 0.0
    day_pnl = 0.0
    day_pnl_known = False
    for symbol, pos in sorted(positions.items()):
        if pos["qty"] <= 0:
            continue
        price = (price_map or {}).get(symbol)
        info = hist.get(symbol) or {}
        if price is None:
            price = info.get("last")
        last = price if price is not None else pos["avg_cost"]
        priced = price is not None
        # 昨收: 实时价对应「上一个交易日的收盘」; 日线口径则取倒数第二根。
        # 日线最新一根若就是今天(盘中未定型 bar), 昨收要退到再前一根。
        if price_map is not None:
            prev = info.get("prev") if str(info.get("date")) >= today else info.get("last")
        else:
            prev = info.get("prev")
        # 按批次日期把持仓切成「今天买的」和「之前就有的」两部分, 分别用不同基准:
        # 今天买的 → 买入含费均价 (建仓前的涨跌不算今天的); 老仓 → 昨收。
        cost_unit = today_buy_unit.get(symbol) or float(pos["avg_cost"])
        lots = pos.get("lots") or []
        if lots:
            old_qty = sum(int(float(l.get("qty") or 0)) for l in lots
                          if str(l.get("date") or "") < today)
            new_qty = sum(int(float(l.get("qty") or 0)) for l in lots
                          if str(l.get("date") or "") == today)
            # 批次信息与实际加仓记录对不齐时以台账为准, 剩下的一律当老仓
            new_qty = min(new_qty, int(today_buy_qty.get(symbol, new_qty)))
            rest = int(pos["qty"]) - old_qty - new_qty
            if rest > 0:
                old_qty += rest
        else:  # 老物化文件没有 lots: 全部按老仓处理, 保持旧行为
            old_qty, new_qty = int(pos["qty"]), 0
        mv += pos["qty"] * last
        row_day_pnl = None
        basis_value = 0.0
        if old_qty > 0 and prev and prev > 0:
            row_day_pnl = (row_day_pnl or 0.0) + old_qty * (last - prev)
            basis_value += old_qty * float(prev)
        if new_qty > 0:
            row_day_pnl = (row_day_pnl or 0.0) + new_qty * (last - cost_unit)
            basis_value += new_qty * cost_unit
        if row_day_pnl is not None:
            day_pnl += row_day_pnl
            day_pnl_known = True
            row_day_pnl = round(row_day_pnl, 2)
        holdings.append({
            "symbol": symbol,
            "name": pos.get("name") or None,
            "asset_type": pos.get("asset_type", "stock"),
            "qty": pos["qty"],
            "avg_cost": pos["avg_cost"],
            "last_price": round(last, 4),
            "price_date": info.get("date") if price_map is None else None,
            "priced": priced,
            "market_value": round(pos["qty"] * last, 2),
            "pnl": round(pos["qty"] * (last - pos["avg_cost"]), 2),
            "pnl_pct": round((last / pos["avg_cost"] - 1) * 100, 2) if pos["avg_cost"] else 0.0,
            "prev_close": round(prev, 4) if prev else None,
            "day_pnl": row_day_pnl,
            # 百分比基准跟着上面混合基准走: 全是今天买的 → 对买入价;
            # 全是老仓 → 对昨收; 混合时 → 对加权基准。用 last/prev 会把
            # 今天才建仓的票算成「昨收到现在的涨跌幅」。
            "day_pnl_pct": (round(row_day_pnl / basis_value * 100, 2)
                            if row_day_pnl is not None and basis_value > 0 else None),
            "available_qty": _available_of(pos, today),
        })
    # 仓位占比: 分母 = 现金 + 持仓市值 (循环结束后 mv 已是终值, 这里统一补)
    total = float(acc["cash"]) + mv
    if total > 0:
        for h in holdings:
            h["position_pct"] = round(h["market_value"] / total * 100, 2)
    else:
        for h in holdings:
            h["position_pct"] = 0.0

    # 账户级今日盈亏: 优先用「当前总资产 − 上一交易日定版净值」(含当日已实现),
    # 定版净值缺失时退回「持仓浮动日盈亏之和」; 都没有则 null (前端不显示)
    today_day_pnl: float | None = None
    today_day_pnl_pct: float | None = None
    if valuation == "daily" or price_map is not None:
        prev_total = None
        try:
            nav_rows = [r for r in load_nav(data_dir, account_id) if r.get("date") and r["date"] < today]
            if nav_rows:
                prev_total = float(nav_rows[-1].get("nav") or 0) or None
        except Exception as e:  # noqa: BLE001 — 净值序列异常不影响展示
            logger.warning("paper overview 读净值用于今日盈亏失败: %s", e)
        if prev_total:
            today_day_pnl = round(total - prev_total, 2)
            today_day_pnl_pct = round((total / prev_total - 1) * 100, 2)
        elif day_pnl_known:
            today_day_pnl = round(day_pnl, 2)

    source = "live" if price_map is not None else ("daily" if hist else "cost")
    return {
        "initialized": True,
        "account_id": account_id,
        "account_name": acc.get("name", account_id),
        "status": acc["status"],
        "queue_limit_orders": bool(acc.get("queue_limit_orders")),
        "cash": round(float(acc["cash"]), 2),
        "market_value": round(mv, 2),
        "total": round(float(acc["cash"]) + mv, 2),
        "total_pnl": round(float(acc["cash"]) + mv - float(acc["initial_cash"]), 2),
        "initial_cash": float(acc["initial_cash"]),
        "day_pnl": today_day_pnl,
        "day_pnl_pct": today_day_pnl_pct,
        "estimating": price_map is not None,
        "price_source": source,
        "holdings": holdings,
    }


# ── 回合统计 (FIFO) ─────────────────────────────────────
def round_trips(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> list[dict]:
    """FIFO 配对的开→平回合: 入场价含买入费, 出场净额扣卖出费。

    v0.3.60 (用户 m36301): 回合同时带上开仓/平仓两端的「决策依据」快照,
    这样「汇合明细」里也能看到当时为什么买、什么条件触发卖。
    依据来自 `fill["detail"]` (由 `create_order(detail=...)` 透传),
    老台账没有该键时为 None, 不影响其余字段。
    """
    fills = [f for f in load_fills(data_dir, account_id) if f.get("kind", "fill") == "fill"]
    lots: dict[str, list[dict]] = {}
    rounds: list[dict] = []
    for f in fills:
        symbol = f["symbol"]
        if f["side"] == "buy":
            lots.setdefault(symbol, []).append({
                "date": f["date"], "qty": int(f["qty"]),
                "cost": float(f["price"]) * int(f["qty"]) + float(f.get("fee", 0)),
                "detail": f.get("detail"),
            })
            continue
        remain = int(f["qty"])
        proceeds_unit = float(f["price"]) - float(f.get("fee", 0)) / max(int(f["qty"]), 1)
        pool = lots.get(symbol, [])
        close_detail = f.get("detail")
        while remain > 0 and pool:
            lot = pool[0]
            take = min(lot["qty"], remain)
            cost_part = lot["cost"] * take / lot["qty"]
            pnl = proceeds_unit * take - cost_part
            open_detail = lot.get("detail")
            rounds.append({
                "symbol": symbol,
                "open_date": lot["date"],
                "close_date": f["date"],
                "qty": take,
                "pnl": round(pnl, 2),
                "pnl_pct": round(pnl / cost_part * 100, 2) if cost_part else 0.0,
                "holding_days": _days_between(lot["date"], f["date"]),
                "open_detail": dict(open_detail) if isinstance(open_detail, dict) else None,
                "close_detail": dict(close_detail) if isinstance(close_detail, dict) else None,
            })
            lot["qty"] -= take
            lot["cost"] -= cost_part
            if lot["qty"] <= 0:
                pool.pop(0)
            remain -= take
    return rounds


def closed_today(
    data_dir: Path,
    price_map: dict[str, float] | None = None,
    account_id: str = DEFAULT_ACCOUNT_ID,
) -> list[dict]:
    """今日全部卖光的标的 (v0.3.61, 用户 m37052: 仿同花顺手机版「今日已清仓」)。

    为什么需要: 持仓表只显示「当前还有」的票, 当天刚卖完的票一卖掉就从界面上
    消失, 用户看不到它**今天赚了多少、这趟总共赚了多少**。

    每个元素返回:
      symbol/name/asset_type、qty(今日卖出股数)、open_date(本轮建仓日)、
      close_date(清仓日=今天)、avg_cost(卖出部分的买入成本均价)、
      sell_price(今日卖出均价)、pnl(这趟总盈亏, 含费用)、pnl_pct、
      day_pnl(今日盈亏: 卖出净额 − 昨收×股数, 当日买入再卖出的部分用买入价)、
      day_pnl_pct、reasons(触发卖出的原因列表, 来自 fill.detail.trigger/reason)

    口径说明: 「今日盈亏」的基准是**昨收**, 不是成本价 —— 因为昨收之前的涨跌
    不属于今天的盈亏; 当天买入当天卖出的部分没有昨收, 基准用买入价。
    """
    acc = get_account(data_dir, account_id)
    if acc is None:
        return []
    today = cn_today().isoformat()
    try:
        all_fills = [f for f in load_fills(data_dir, account_id)
                     if f.get("kind", "fill") == "fill"]
    except Exception:  # noqa: BLE001
        return []
    today_fills = [f for f in all_fills if str(f.get("date") or "") == today]
    if not today_fills:
        return []

    # 逐标的 FIFO 复算: lots 记 (date, qty, unit_cost 含买入费); 卖出按 FIFO 消耗
    lots: dict[str, list[dict]] = {}
    meta: dict[str, dict] = {}
    closed: dict[str, list[dict]] = {}
    for f in all_fills:
        symbol = f["symbol"]
        qty = int(f["qty"])
        price = float(f["price"])
        fee = float(f.get("fee", 0) or 0)
        m = meta.setdefault(symbol, {
            "name": (f.get("name") or "").strip() or None,
            "asset_type": f.get("asset_type", "stock"),
        })
        if not m["name"] and (f.get("name") or "").strip():
            m["name"] = f["name"].strip()
        if f["side"] == "buy":
            lots.setdefault(symbol, []).append({
                "date": str(f.get("date") or ""),
                "qty": qty,
                "unit_cost": (price * qty + fee) / qty if qty else price,
                "detail": f.get("detail"),
            })
            continue
        remain = qty
        proceeds_unit = price - (fee / qty if qty else 0.0)
        pool = lots.get(symbol, [])
        while remain > 0 and pool:
            lot = pool[0]
            take = min(lot["qty"], remain)
            cost_part = lot["unit_cost"] * take
            proceeds_part = proceeds_unit * take
            if str(f.get("date") or "") == today:
                detail = f.get("detail") if isinstance(f.get("detail"), dict) else None
                reason = ""
                if detail:
                    reason = str(detail.get("trigger") or detail.get("reason") or "").strip()
                closed.setdefault(symbol, []).append({
                    "date": today,
                    "open_date": lot["date"],
                    "qty": take,
                    "cost_part": cost_part,
                    "proceeds_part": proceeds_part,
                    "pnl": proceeds_part - cost_part,
                    "from_today_buy": lot["date"] == today,
                    "reason": reason,
                })
            lot["qty"] -= take
            remain -= take
            if lot["qty"] <= 0:
                pool.pop(0)

    # 当前还有持仓的票不算「已清仓」(部分卖出留在持仓表里)
    open_symbols = {
        s for s, p in load_positions(data_dir, account_id).items() if p["qty"] > 0
    }
    symbols = [s for s in closed if s not in open_symbols]
    if not symbols:
        return []

    # 昨收: 有实时价用实时价对应的昨收, 否则用最近两根日线
    hist: dict[str, dict] = {}
    asset_types = {s: meta.get(s, {}).get("asset_type", "stock") for s in symbols}
    try:
        hist = recent_close_history(data_dir, symbols, asset_types)
    except Exception as e:  # noqa: BLE001 — 只是展示口径, 取不到就用成本
        logger.warning("closed_today 昨收不可用: %s", e)

    out: list[dict] = []
    for symbol in symbols:
        rows = closed[symbol]
        qty = sum(r["qty"] for r in rows)
        if qty <= 0:
            continue
        cost_total = sum(r["cost_part"] for r in rows)
        proceeds_total = sum(r["proceeds_part"] for r in rows)
        pnl = proceeds_total - cost_total
        info = hist.get(symbol) or {}
        live = (price_map or {}).get(symbol)
        if live is not None:
            prev = info.get("prev") if str(info.get("date") or "") >= today else info.get("last")
        else:
            prev = info.get("prev")
        day_pnl = 0.0
        for r in rows:
            if r["from_today_buy"]:
                basis = r["cost_part"] / r["qty"] if r["qty"] else 0.0
            elif prev and prev > 0:
                basis = float(prev)
            else:
                basis = r["cost_part"] / r["qty"] if r["qty"] else 0.0
            day_pnl += r["proceeds_part"] - basis * r["qty"]
        out.append({
            "symbol": symbol,
            "name": meta.get(symbol, {}).get("name"),
            "asset_type": meta.get(symbol, {}).get("asset_type", "stock"),
            "qty": qty,
            "open_date": min(r["open_date"] for r in rows),
            "close_date": today,
            "avg_cost": round(cost_total / qty, 4) if qty else 0.0,
            "sell_price": round(proceeds_total / qty, 4) if qty else 0.0,
            "pnl": round(pnl, 2),
            "pnl_pct": round(pnl / cost_total * 100, 2) if cost_total else 0.0,
            "day_pnl": round(day_pnl, 2),
            "day_pnl_pct": round(day_pnl / (cost_total or 1) * 100, 2) if cost_total else 0.0,
            "prev_close": round(float(prev), 4) if prev else None,
            "hold_days": _days_between(min(r["open_date"] for r in rows), today),
            "reasons": [r["reason"] for r in rows if r["reason"]],
        })
    out.sort(key=lambda r: abs(r["day_pnl"]), reverse=True)
    return out


def max_drawdown(nav_values: list[float]) -> float | None:
    """定版净值序列的最大回撤 (0~1 小数; 空序列返回 None, 单点为 0)。"""
    peak: float | None = None
    mdd: float | None = None
    for v in nav_values:
        if v <= 0:
            continue
        peak = v if peak is None else max(peak, v)
        dd = (peak - v) / peak
        mdd = dd if mdd is None else max(mdd, dd)
    return mdd


def stats(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> dict:
    """回合汇总: 胜率/盈亏比/平均持有天数/已实现盈亏/最大回撤(定版净值)。"""
    rounds = round_trips(data_dir, account_id)
    wins = [r for r in rounds if r["pnl"] > 0]
    losses = [r for r in rounds if r["pnl"] <= 0]
    avg_win = sum(r["pnl"] for r in wins) / len(wins) if wins else 0.0
    avg_loss = abs(sum(r["pnl"] for r in losses) / len(losses)) if losses else 0.0
    mdd = max_drawdown([n["nav"] for n in load_nav(data_dir, account_id)])
    return {
        "rounds": len(rounds),
        "win_rate": round(len(wins) / len(rounds) * 100, 2) if rounds else 0.0,
        "profit_loss_ratio": round(avg_win / avg_loss, 2) if avg_loss else None,
        "avg_holding_days": round(sum(r["holding_days"] for r in rounds) / len(rounds), 1) if rounds else 0.0,
        "realized_pnl": round(sum(r["pnl"] for r in rounds), 2),
        "max_drawdown": round(mdd * 100, 2) if mdd is not None else None,
    }


def _days_between(d1: str, d2: str) -> int:
    try:
        return (_date.fromisoformat(d2) - _date.fromisoformat(d1)).days
    except Exception:
        return 0
