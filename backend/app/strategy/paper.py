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


def _clock_of(ts: str | None) -> str:
    """从 ISO 时间戳取 HH:MM:SS (v0.3.97, 用户 m03448)。

    台账 `ts` 形如 `2026-12-08T09:41:38.384092+08:00`。取不到合法时刻时返回空串,
    调用方据此回退成只显示日期 —— 绝不编造时间。
    """
    s = str(ts or "")
    if len(s) < 19 or s[10] not in " T":
        return ""
    clock = s[11:19]
    if not (clock[0:2].isdigit() and clock[3:5].isdigit() and clock[6:8].isdigit()
            and clock[2] == ":" and clock[5] == ":"):
        return ""
    return clock


def _first_ts(rows: list[dict], key: str, *, earliest: bool) -> str:
    """在若干行里挑出最早/最晚的时间戳 (空串跳过), 全空时返回空串。

    v0.3.97 (用户 m03448): 「今日已清仓」一行可能由多批买入/多笔卖出合成,
    要显示的是「最早那批买在几点」与「最后一笔卖在几点」。
    """
    stamps = [str(r.get(key) or "") for r in rows]
    stamps = [s for s in stamps if _clock_of(s)]
    if not stamps:
        return ""
    return min(stamps) if earliest else max(stamps)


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
                        lots: [{date: 'YYYY-MM-DD', ts: ISO 时间戳, qty}]}}
    corp_action 行: 数量乘 factor、成本除以 factor、日期归属保持原 buy_date。

    v0.3.97 (用户 m03448): lots 增加 ts —— 台账 fills.jsonl 一直有精确到
    微秒的 `ts`, 但重放只取了 `date`, 于是「持仓明细」的买入时间只能显示到日。
    ts 缺失/为空时保留空串, 读取方回退到 date。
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
            lot = {
                "date": f.get("date", ""),
                # 台账里的成交时间戳 (精确到秒/微秒); 老台账可能没有 ts
                "ts": str(f.get("ts") or ""),
                "qty": qty,
            }
            # v0.3.98 (用户 m04234): 排队成交的批次记住「什么时候开始排队」。
            # 涨停封死时买入不是当场成交, 入账发生在收盘结算, `ts` 自然是 15:xx/16:xx。
            # 展示层靠 queued_at 把「16:37 买入」改写为「09:34 排队 → 16:37 成交」,
            # 否则用户以为买入时间记错了。普通成交不带这个键 (老结构与新结构一致)。
            queued = str(f.get("queued_at") or "")
            if queued:
                lot["queued_at"] = queued
            pos["lots"].append(lot)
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


def lot_view(lots: list[dict] | None) -> list[dict]:
    """持仓批次的展示口径 (v0.3.97, 用户 m03448)。

    台账 `fills.jsonl` 一直记录精确到微秒的成交时间 (`ts`), 但持仓明细原先把
    批次压成只有 `date`, 界面上看不出「几点几分买的」。这里把每一批的
    日期 + 时间一起给前端: `date` 保留 YYYY-MM-DD (T+1 判定与老前端都靠它),
    `ts` 是原样时间戳, `time` 是 HH:MM:SS (老台账无 ts 时为空串)。

    不改动 `pos["lots"]` 的结构 (T+1 / FIFO / 除权全按 date 走), 只是多带字段。
    """
    out: list[dict] = []
    for lot in lots or ():
        ts = str(lot.get("ts") or "")
        queued = str(lot.get("queued_at") or "")
        out.append({
            "date": str(lot.get("date") or ""),
            "ts": ts,
            "time": _clock_of(ts),
            "qty": lot.get("qty"),
            # v0.3.98 (用户 m04234): 排队成交批次 —— 「几点挂单」与「几点入账」分开给,
            # 前端才能写出「09:34 排队 → 16:37 成交」。普通成交为空串。
            "queued_at": queued,
            "queued_time": _clock_of(queued),
        })
    return out


def queue_view(order: dict) -> dict | None:
    """订单的「排队板」展示口径 (v0.3.98, 用户 m04234)。

    用户原话: 「涨停板买不进去, 就时间显示出来, 只不过是排队中」—— 涨跌停封死时
    单子不会当场成交, 而是挂到收盘结算才按板价入账。订单列表原来只显示 `reason`
    里那句「买不进」, 没有任何时间信息, 用户不知道自己是几点挂上去的。

    返回:
      - `state`: `queued`(还在排) / `filled`(排队后成交) / `expired`(排到收盘没开板作废)
      - `queued_at` / `queued_time`: 挂单时刻 (ISO / HH:MM:SS)
      - `filled_at` / `filled_time`: 排队成交时刻 (未成交为空串)
      - `limit`: 封住的板价
      - `label`: 一句话说明, 前端可直接放 title

    非排队单返回 None —— 前端据此完全不渲染这块, 普通订单的界面与老版本一致。
    """
    queued = str(order.get("board_queued_at") or "")
    if not queued:
        return None
    status = str(order.get("status") or "")
    filled_at = str(order.get("filled_at") or "")
    if status == "filled" and filled_at:
        state = "filled"
    elif status == "expired":
        state = "expired"
    else:
        state = "queued"
    limit = order.get("board_limit")
    limit_txt = f"{float(limit):.2f}" if limit is not None else "--"
    side_txt = "涨停" if order.get("side") == "buy" else "跌停"
    queued_clock = _clock_of(queued)
    if queued_clock == "09:30:00" and bool(order.get("postponed")):
        # 顺延单: 原下单日是更早的交易日, 开盘 09:30:00 是「次日重试」的复位时刻。
        # 只写 09:30:00 会让人以为今天早上才挂的单, 所以把复位那一天一起写出来。
        queued_clock = f"顺延至 {queued[5:10]} {queued_clock}"
    filled_time = _clock_of(filled_at) if state == "filled" else ""
    # v0.3.101 (用户 m07641): 排队中炸板成交的真实价。老文案一律写「按涨停板 X 成交」,
    # 于是 000592 那张单界面写 6.59、账上却是 6.4832 —— 用户看到的就是「判断不出来」。
    # 有真实成交价且与板价不同时, 用真实价说人话; 缺字段的老单保持原文案不变。
    try:
        fill_price = float(order["fill_price"]) if order.get("fill_price") is not None else None
    except (TypeError, ValueError):
        fill_price = None
    board_basis = str(order.get("board_basis") or "")
    off_board = (
        state == "filled"
        and fill_price is not None
        and fill_price > 0
        and (limit is None or abs(fill_price - float(limit)) > 1e-6)
    )
    if state == "filled":
        if off_board:
            when = f"{filled_time} " if filled_time and filled_time >= "09:30:00" else "收盘结算 "
            lead = "开板" if board_basis == "intraday" else ""
            label = f"{queued_clock} 挂单排队 → {when}{lead}按 {fill_price:.2f} 成交"
        elif filled_time and filled_time >= "09:30:00":
            label = f"{queued_clock} 挂单排队 → {filled_time} 按{side_txt}板 {limit_txt} 成交"
        else:
            # 老台账里有 ts 落在凌晨(如 02:47)的结算行 —— 那是落盘时刻不是成交时刻,
            # 摆出来反而误导, 直接说「收盘按板价成交」。
            filled_time = ""
            label = f"{queued_clock} 挂单排队 → 收盘按{side_txt}板 {limit_txt} 成交"
    elif state == "expired":
        label = f"{queued_clock} 挂单排队, 全天封死到收盘未开板, 当日作废"
    else:
        label = f"{queued_clock} 起挂单排队中, 封在{side_txt}板 {limit_txt}"
    return {
        "state": state,
        "queued_at": queued,
        "queued_time": _clock_of(queued),
        "filled_at": filled_at if state == "filled" else "",
        "filled_time": filled_time,
        "limit": float(limit) if limit is not None else None,
        # 真实成交价与判据来源: 前端据此区分「按板价成交」与「盘中炸板按实时价成交」。
        "fill_price": fill_price,
        "basis": board_basis or None,
        "off_board": off_board,
        "label": label,
    }


def fill_queue_view(fill: dict) -> dict | None:
    """成交台账行的「排队成交」口径 (v0.3.98, 用户 m04234)。

    台账 `ts` 是入账时刻 —— 涨停排队的单子入账在收盘结算 (15:xx/16:xx),
    直接展示会让人以为「16:37 才买入」。这里把挂单时刻摆到前面。

    非排队成交返回 None。
    """
    queued = str(fill.get("queued_at") or "")
    if not queued:
        return None
    ts = str(fill.get("ts") or "")
    filled_time = _clock_of(ts)
    # v0.3.101 (用户 m07641): 同一张单可能「排队中炸板, 按实时价成交」—— 台账价与
    # 板价不同时如实写成交价, 不再一律说「收盘按板价成交」(两者会自相矛盾)。
    try:
        fill_price = float(fill["price"]) if fill.get("price") is not None else None
    except (TypeError, ValueError):
        fill_price = None
    limit = fill.get("board_limit")
    off_board = (
        fill_price is not None
        and fill_price > 0
        and (limit is None or abs(fill_price - float(limit)) > 1e-6)
    )
    if off_board:
        when = f"{filled_time} " if filled_time and filled_time >= "09:30:00" else "收盘结算 "
        label = f"{_clock_of(queued)} 挂单排队 → {when}按 {fill_price:.2f} 成交"
    elif filled_time and filled_time >= "09:30:00":
        label = f"{_clock_of(queued)} 挂单排队 → {filled_time} 成交"
    else:
        # 老台账里有 ts 落在凌晨(如 02:47)的结算行 —— 那是落盘时刻不是成交时刻,
        # 摆出来反而误导, 直接说「收盘成交」。
        filled_time = ""
        label = f"{_clock_of(queued)} 挂单排队 → 收盘按板价成交"
    return {
        "queued_at": queued,
        "queued_time": _clock_of(queued),
        "filled_at": ts,
        "filled_time": filled_time,
        "limit": float(limit) if limit is not None else None,
        "fill_price": fill_price,
        "off_board": off_board,
        "label": label,
    }


def _append_fill(data_dir: Path, fill: dict, account_id: str = DEFAULT_ACCOUNT_ID) -> None:
    p = _fills_path(data_dir, account_id)
    with PAPER_LOCK, p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(fill, ensure_ascii=False) + "\n")


def _materialize(data_dir: Path, account_id: str = DEFAULT_ACCOUNT_ID) -> dict[str, dict]:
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
    return positions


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
    up = down = None
    # v0.3.101 (用户 m07641): 排队中的板单被打穿时 (炸板 / 撬板), 这一刻就是真的
    # 排到队了 —— 记下来, 成交后要把「排板成交」的痕迹写回订单/台账/文案。
    board_intraday = False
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
        elif order.get("board_queued_at"):
            # 已排队的板单在盘中被打穿 (炸板 / 撬板) —— 这一刻真的排到队了。
            # v0.3.101 (用户 m07641): 老代码在这里什么都不做, 于是订单永远没有
            # `board_filled`, 台账不带 `queued_at`, 而展示层又因为存在
            # `board_queued_at` 把它渲染成「按涨停板 6.59 成交」——实际成交 6.4832。
            # 用户看到的正是「明明炸过板、明明成交了, 界面却写买不进 + 板价」。
            board_intraday = True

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

    if board_intraday:
        # 契约校验都过了才标: 资金不足被拒的单不该带「排板成交」痕迹。
        _mark_intraday_board_fill(order, side, price, day=day, up=up, down=down)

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
    # v0.3.98 (用户 m04234): 排队成交的留痕。涨停/跌停排队的单子只在收盘结算时
    # 才按板价入账, `ts` 因此是 15:xx/16:xx, 用户看到「16:37 买入」以为时间错了。
    # 把挂单时刻与板价一起写进台账, 展示层就能写「13:42 挂单排队 → 16:35 成交」。
    #
    # 判据用 board_filled (只有真按板价成交才置真) 而不是 board_queued_at ——
    # 排队中途被判「当日作废」的单也会留 board_queued_at, 但它不会再成交;
    # 停牌顺延的 pending 单可能跨日, 那样 queued_at 就是上一日, 不能拿来解释今天这笔。
    # 普通即时成交不加任何键, 台账结构与老版本逐字节一致。
    queued_at = str(order.get("board_queued_at") or "")
    if order.get("board_filled") and queued_at[:10] == day:
        fill["queued_at"] = queued_at
        fill["board_filled"] = True
        fill["board_limit"] = (
            float(order["board_limit"]) if order.get("board_limit") is not None else None
        )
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


# 分钟线要跑到这个时刻之后才足以判「挂单之后一直封死」(v0.3.99, 用户 m04935)。
# 尾盘集合竞价 (14:57 起) 不产生连续分钟成交, 留 2 分钟余量。
_MINUTE_BOARD_FULL_UNTIL = _time(14, 55)


def _minute_board_opened(
    data_dir: Path,
    symbol: str,
    asset_type: str,
    day: str,
    side: str,
    limit_price: float,
    since: str,
    *,
    allow_partial: bool = False,
) -> bool | None:
    """**挂单时刻之后**有没有开过板 (分钟级)。返回 None = 分钟线不足以判定。

    v0.3.99 (用户 m04935): 老口径只看当日日线 low < 涨停价, 等于「全天任何时点开过板
    都算我们排到了」—— 14:27 才挂的涨停买单, 只要当天早盘曾探到板下就照样收盘成交,
    用户看到的结果是「挂单之后一路一字封死, 为什么还能买到」。真实排板只能吃到挂单
    之后的成交机会, 所以判据必须带上 since。

    宁可返回 None 让调用方退回日线口径, 也不在分钟线残缺时给出「未开板」——
    12-04 / 12-08 这类只灌到 09:5x 的分区会把活单误判成作废。

    v0.3.101 (用户 m07641): ``allow_partial=True`` 给**只读提示**用 (pending_today_hint)。
    盘中分区本来就只写到当前分钟, 按「必须跑到 14:55」把守会让盘中永远退回日线口径 ——
    用户原话「排队过程中不应该也是有实时价格的吗, 应该能判断出来成交的啊」。只读路径
    用已写出的分钟判「截至现在开没开过板」是安全的 (它不撮合、不改状态); 撮合/结算
    路径必须保持 ``allow_partial=False``, 否则盘中读到半截分区就会提前成交。

    v0.3.103 (用户 m08613 复核): 判据是**非对称**的 —— 半截分区不能证明「一直封死」,
    却能证明「挂单后开过板」。分区只跑到 14:37 时, 13:30 挂单之后确实有一根 `low` 跌
    破板价, 这就是排到队的直接证据, 不该因为「没跑满 14:55」把活单判死 (v0.3.102 的
    订正脚本就因此把 5 张真实成交的单误作废了)。所以: 看到开板 → 直接 True; 看不到
    开板且分区不全 → None (交给调用方按「无法确认」处理); 只有分区跑满且没开板 → False。
    """
    if side not in ("buy", "sell") or limit_price is None:
        return None
    clock = str(since or "")[11:19]
    if len(clock) != 8:
        return None
    try:
        hh, mm, ss = (int(x) for x in clock.split(":"))
    except ValueError:
        return None
    sub = "kline_etf_minute" if asset_type == "etf" else "kline_minute"
    path = data_dir / sub / f"date={day}" / "part.parquet"
    if not path.exists():
        return None
    try:
        df = (
            pl.read_parquet(path, columns=["symbol", "datetime", "high", "low"])
            .filter(pl.col("symbol") == symbol)
            .drop_nulls(subset=["datetime"])
        )
    except Exception as e:  # noqa: BLE001 — 分钟表 schema 变体多, 判不了就退回日线
        logger.warning("paper minute board check failed %s %s: %s", symbol, day, e)
        return None
    if df.is_empty():
        return None
    last = df["datetime"].max()
    full_day = last is not None and last.time() >= _MINUTE_BOARD_FULL_UNTIL
    try:
        since_dt = datetime.combine(_date.fromisoformat(day), _time(hh, mm, ss))
    except ValueError:
        return None
    after = df.filter(pl.col("datetime") >= since_dt)
    if after.is_empty():
        return None
    if side == "buy":
        low = after["low"].min()
        opened = low is not None and float(low) < float(limit_price) - 1e-6
    else:
        high = after["high"].max()
        opened = high is not None and float(high) > float(limit_price) + 1e-6
    if opened:
        # 已写出的分钟里就有开板 → 排到队了, 与分区是否跑到收盘无关。
        return True
    if not allow_partial and not full_day:
        # 半截分区证明不了「一直封死」, 交给调用方按「无法确认」处理。
        return None
    return False


def _queued_from_open(since: str) -> bool:
    """挂单时刻是否不晚于当日开盘 (09:30)。

    `next_open` 这类隔日单在开盘那一刻就已进场排队, 此时「当日开过板」与「挂单后开过
    板」等价, 分钟线缺失也能用日线判。盘中才挂的单 (10:27、14:19 …) 不行 —— 日线
    说不出开板发生在它之前还是之后。
    """
    clock = str(since or "")[11:19]
    if len(clock) != 8:
        return False
    return clock <= "09:30:00"


def _board_opened(
    bar: dict | None,
    side: str,
    limit_price: float,
    *,
    data_dir: Path | None = None,
    symbol: str = "",
    asset_type: str = "stock",
    day: str = "",
    since: str = "",
    basis: dict | None = None,
    allow_partial: bool = False,
) -> bool:
    """有没有开过板 (决定「挂在板上能不能成交」)。

    买单被涨停挡住时, 只有盘中有人以低于涨停价成交过 (最低价 < 涨停价) 才可能轮到
    我们; 一字板全天封死则买不进, 反之跌停一字板卖不出。

    v0.3.99 (用户 m04935): 给了 `since`(挂单时刻) 且有分钟线时, 只认**挂单之后**的
    开板 —— 早盘开过板、之后一路封死到收盘的单不该成交。分钟线缺失/不完整时退回
    日线口径 (老行为), 不因数据缺陷误杀订单。传入 `basis` 字典可取得本次判据来源
    (`{"kind": "minute"|"daily"}`), 供 reason 文案区分。

    v0.3.101 (用户 m07641): ``allow_partial`` 透传给 `_minute_board_opened`, 只给
    只读提示路径用 (盘中分区不全也能按已写出的分钟判)。

    v0.3.102 (用户 m08613): 日线兜底必须带上 `since` 的约束。日线 ``low`` 是**全天**
    最低价, 它只能证明「全天都没离开过板价」(→ 一定作废), 不能证明「离开板价发生在
    挂单之后」。老实现把日线 `low < 涨停价` 直接当「排到队了」, 于是分钟分区一旦缺失
    (sina 整轮取数失败那种), 10:27 挂的涨停买单到收盘 15:51 照样按板价成交 ——
    用户看到的正是「收盘过后肯定不能成交」。现在: 日线证明全封死 → False; 日线看到
    开过板但缺分钟证据 → 也算 False, 并把 ``basis["kind"]`` 标成 ``daily_unconfirmed``,
    让调用方写清「分钟线缺失, 无法确认挂单后开板, 按当日作废」。

    唯一例外是 ``_queued_from_open``: 09:30 就在队里的隔日单, 全天开过板等价于挂单后
    开过板, 日线口径可以直接给成交 (否则分钟分区缺失会把所有 `next_open` 单误杀)。

    v0.3.103 (用户 m08613 复核): `_minute_board_opened` 改成非对称判据后, 半截分区里
    已经看到的开板直接返回 True(不再 None), 所以上面这条「分钟线缺失就作废」的兜底
    只在**真的没有证据**时生效。
    """
    if basis is not None:
        basis["kind"] = "daily"
    minute_unknown = False
    if limit_price is not None and since and data_dir is not None and symbol and day:
        minute = _minute_board_opened(
            data_dir, symbol, asset_type, day, side, float(limit_price), since,
            allow_partial=allow_partial,
        )
        if minute is not None:
            if basis is not None:
                basis["kind"] = "minute"
            return minute
        minute_unknown = True
    if not bar or limit_price is None:
        return False
    if side == "buy":
        ref = bar.get("low")
        if ref is None:
            ref = bar.get("close")
        opened = ref is not None and float(ref) < float(limit_price) - 1e-6
    else:
        ref = bar.get("high")
        if ref is None:
            ref = bar.get("close")
        opened = ref is not None and float(ref) > float(limit_price) + 1e-6
    if opened and minute_unknown:
        # 日线只说明「当天开过板」, 说不出是什么时刻。只有挂单时刻不晚于开盘时, 「全天
        # 开过板」才等价于「挂单后开过板」(next_open 这类隔日单从 09:30 起就在队里);
        # 盘中才挂的单缺分钟证据就不给成交 (宁可当日作废, 也不给假收益)。
        if _queued_from_open(since):
            if basis is not None:
                basis["kind"] = "daily"
            return True
        if basis is not None:
            basis["kind"] = "daily_unconfirmed"
        return False
    return opened


# 涨跌停「当日作废」写进 reason 的固定片段 —— paper_auto 的冷却判断靠它识别
# 「这只票当天根本没买到, 明天重新选到应该还能买」。
LIMIT_EXPIRE_NOTE = "当日作废"


def _queue_start_of(order: dict, day: str | None) -> str:
    """排队单「排上队」的时刻 (v0.3.98, 用户 m04234)。

    涨停排队单在结算路径才成交, 台账 `ts` 是 15:xx/16:xx, 用户会误以为
    「16:37 才买入」。真正的挂单时刻是下单那一刻: 当日单直接用 `created_at`;
    `next_open` 这类隔日单用当日开盘 (09:30) —— 隔日作废规则下不会再有更早的情形。
    """
    created = str(order.get("created_at") or "")
    if day and created[:10] == day:
        return created
    if day:
        return f"{day}T09:30:00+08:00"
    return created or _now_iso()


def _mark_intraday_board_fill(
    order: dict,
    side: str,
    price: float,
    *,
    day: str,
    up: float | None,
    down: float | None,
) -> None:
    """盘中排队单被打穿 (炸板 / 撬板) 时的成交留痕 (v0.3.101, 用户 m07641)。

    用户原话: 「盘中是炸板过的啊, 挂单涨停板没买到的话, 排队过程中不应该也是有实时
    价格的吗, 应该能判断出来成交的啊。」

    真实缺陷: 排队单在盘中被打穿那一刻, 快照价已经低于涨停价, `_fill_order` 的
    `price >= up` 分支不再成立, 于是走的是**普通即时成交** —— 订单永远拿不到
    `board_filled`, 台账不带 `queued_at`, 而 `queue_view` 只看「有 board_queued_at
    且已成交」就渲染成「按涨停板 6.59 成交」, 实际成交 6.4832。界面上写着「买不进」,
    账上却已经买了 —— 这就是用户看到的「判断不出来」。

    这里把「确实排到队了」这件事写回订单 (board_filled / board_basis="intraday" /
    reason), 成交价保持**当时的真实成交价**, 不再冒充板价。

    只认当天排的队: 跨日的 `board_queued_at` 属于历史遗留 (v0.3.66 起当日作废),
    不能拿来解释今天的普通成交, 否则台账又会多出一段假排队。
    """
    if str(order.get("board_queued_at") or "")[:10] != day:
        return
    board = up if side == "buy" else down
    order["board_filled"] = True
    order["board_basis"] = "intraday"
    if board is not None:
        order["board_limit"] = float(board)
    word, tail = ("涨停", "买不进") if side == "buy" else ("跌停", "卖不出")
    limit_txt = f"{float(board):.2f}" if board is not None else "--"
    order["reason"] = (
        f"触及{word} {limit_txt} {tail} (模拟); 盘中开板, 按 {price:.2f} 成交 (模拟排板)"
    )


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
    # v0.3.98 (用户 m04234): 记住「什么时候排上队」与「封在哪个板价」。
    # 涨停排队单不会当场成交, 真正入账发生在盘后结算, 台账 ts 会是 15:xx/16:xx ——
    # 用户看到「16:37 买入」以为时间记错了; 实际是「上午挂单 → 全天封死排队 → 收盘按板价成交」。
    # 这里把排队起始时刻钉住, 让展示层能写「09:34 排队 → 15:52 成交」。
    #
    # 起始时刻取「排上队那一刻」而不是 _now_iso(): 结算路径也会走本函数, 用 now 的话
    # 一张盘中从未被撮合过的单会把「排队时间」记成 16:37 的结算时刻, 正好是要解释的那个假象。
    # 已有的值不覆盖 —— 第一次排上队的时间才是真的。
    if not order.get("board_queued_at"):
        order["board_queued_at"] = _queue_start_of(order, day)
    order["board_limit"] = float(limit_price)

    basis: dict = {}
    # 分钟级判据只能用在收盘结算 (settle=True): 盘中整日分钟分区还没写完, 拿它判「开没开过板」
    # 就是读未来 —— 一张上午 10:30 挂的涨停单会因为下午 13:00 开过板而当场成交。
    if _board_opened(
        bar, side, limit_price,
        data_dir=data_dir, symbol=str(order.get("symbol") or ""),
        asset_type=str(order.get("asset_type") or "stock"), day=str(day or ""),
        since=str(order.get("board_queued_at") or "") if settle else "",
        basis=basis,
    ):
        # 开过板 → 等价于「排涨停板 / 排队跌停出货」, 按板价成交 (不再叠加滑点)
        window = "挂单后" if basis.get("kind") == "minute" else "当日"
        order["reason"] = f"{reason}; {window}开过板, 按 {limit_price:.2f} 成交 (模拟排板)"
        order["board_filled"] = True
        order["board_basis"] = basis.get("kind") or "daily"
        return float(limit_price)

    if not settle:
        # 盘中还不知道今天会不会开板, 先挂着 (不改 order_type, 收盘结算时再判)
        order["reason"] = (
            f"{reason}; 当前全天封死, 收盘仍未开板则当日作废 (隔日不再顺延)"
        )
        save_order(data_dir, order, account_id)
        return None

    if basis.get("kind") == "minute":
        window = "挂单后一直封死到收盘"
    elif basis.get("kind") == "daily_unconfirmed":
        # v0.3.102 (用户 m08613): 分钟线缺失, 日线只看到「当天开过板」而说不出时刻。
        # 挂单时刻在板上、之后一路封死是常态, 没有分钟证据就不给成交。
        window = "当日分钟线缺失, 无法确认挂单后开过板"
    else:
        window = "全天封死未开板"
    _expire(
        data_dir,
        order,
        f"{reason}; {window}, {LIMIT_EXPIRE_NOTE} (隔日不再顺延, 由下一轮选股重新判断)",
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
        "paper_event_type": "queue_filled" if fill.get("board_filled") and fill.get("queued_at") else "fill",
    }


def board_queue_events(data_dir: Path, account_id: str, day: str) -> list[dict]:
    """扫描账户当日订单, 产出尚未推送过的涨跌停排队状态事件 (幂等)。

    事件 A: 有当日 board_queued_at 且未标记 -> queued; 写 queue_push_queued。
    事件 B: 当日排队单 status=expired 且未标记 -> expired; 写 queue_push_expired。
    排队成交 (queue_filled) 不在本函数产出, 由 _fill_event 覆盖。
    去重标记写在订单上并 save_order 落盘, 所以重复扫描不会重复推送。
    """
    events: list[dict] = []
    with PAPER_LOCK:
        acc = get_account(data_dir, account_id)
        if acc is None or acc.get("status") != "active":
            return events
        acc_name = str(acc.get("name") or "").strip() or account_id
        now_ms = int(datetime.now().timestamp() * 1000)
        for order in load_orders(data_dir, account_id):
            queued_at = str(order.get("board_queued_at") or "").strip()
            if not queued_at or queued_at[:10] != day:
                continue
            symbol = str(order.get("symbol") or "")
            order_name = str(order.get("name") or "").strip()

            if not order.get("queue_push_queued"):
                order["queue_push_queued"] = True
                save_order(data_dir, order, account_id)
                events.append({
                    "source": "paper",
                    "type": "queued",
                    "severity": "info",
                    "ts": now_ms,
                    "symbol": symbol,
                    "name": order_name,
                    "side": str(order.get("side") or "buy"),
                    "qty": int(order.get("qty") or 0),
                    "price": float(order["fill_price"]) if order.get("fill_price") is not None else None,
                    "account_id": account_id,
                    "account_name": acc_name,
                    "message": f"[{acc_name}] {symbol} 涨停排队买入中（{queued_at[11:16]} 起）",
                    "paper_event_type": "queued",
                })

            if order.get("status") == "expired" and not order.get("queue_push_expired"):
                order["queue_push_expired"] = True
                save_order(data_dir, order, account_id)
                events.append({
                    "source": "paper",
                    "type": "expired",
                    "severity": "info",
                    "ts": now_ms,
                    "symbol": symbol,
                    "name": order_name,
                    "side": str(order.get("side") or "buy"),
                    "qty": int(order.get("qty") or 0),
                    "price": float(order["fill_price"]) if order.get("fill_price") is not None else None,
                    "account_id": account_id,
                    "account_name": acc_name,
                    "message": f"[{acc_name}] {symbol} 全天封死未开板，排队作废",
                    "paper_event_type": "expired",
                })
    return events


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


def _latest_partition_date(data_dir: Path, asset_type: str) -> str | None:
    """该表里最近一个日期分区的日期 (v0.3.87) —— 「最近一个交易日」的参照物。

    不能直接用 `cn_today()` 判「今天有没有成交」: 收盘后过了零点、或者周末,
    `cn_today()` 是一个根本不存在的交易日, 所有持仓都会被判成停牌/未定型。
    用「分区里最大的日期」既能覆盖盘中 (当天分区已生成), 也能覆盖盘前/隔夜
    (最大分区 = 上一个交易日)。
    """
    base = _daily_path(data_dir, asset_type)
    try:
        names = [p.name for p in base.iterdir() if p.is_dir() and p.name.startswith("date=")]
    except Exception:  # noqa: BLE001 — 目录不可读就当没有分区
        return None
    if not names:
        return None
    return max(n[len("date="):] for n in names)


def _has_daily_partition(data_dir: Path, asset_type: str, day: str) -> bool:
    """day 这一天的日线分区是否存在 (v0.3.87)。

    用来区分两种「这只票今天没有 bar」:
      - 今天的分区根本还没生成 (盘前/未同步) → 全体都没 bar, 属于正常估值时机问题;
      - 今天的分区已经在了, 但这只票不在里面 → 停牌。
    只有后者才算停牌, 否则盘前也会把所有持仓误判成停牌。
    """
    try:
        return (_daily_path(data_dir, asset_type) / f"date={day}" / "part.parquet").exists()
    except Exception:  # noqa: BLE001 — 判不了就当不存在, 走旧的估值口径
        return False


def _stale_close(
    data_dir: Path, symbol: str, asset_type: str, day: str, *, lookback: int = 60,
) -> float | None:
    """day 当天没有 bar 时, 取 day 之前最近一根 raw close (停牌估值用, v0.3.87)。

    为什么需要它: 停牌股当天没有日线, `read_daily_bar` 返回 None, 老逻辑直接
    回落到「成本价」—— 于是定版净值里它的市值等于成本, 而界面持仓表用的是
    「最近一根收盘价」, 两个口径的差额会被整块算进「今日盈亏」。
    2026-12-02 实测 (用户 m51095): 603030.SH 全筑股份自 12-01 停牌, 成本
    2.6096 / 11-30 收盘 3.48, 23.14 万股的差额 201,419.35 全部计入当日
    盈利, 「木反玄」账户当日收益被虚报成 +19.37%。

    先只看尾部 lookback 个分区 (绝大多数停牌几天就复牌, 不必扫全表);
    尾部找不到再退回全表扫描 —— 长期停牌也要给出正确估值。
    """
    base = _daily_path(data_dir, asset_type)
    if not base.exists():
        return None
    try:
        files, _ = _recent_daily_files(base, lookback)
        if files:
            df = (
                scan_daily_parquet(files)
                .filter((pl.col("symbol") == symbol) & (pl.col("date") < _date.fromisoformat(day)))
                .filter(pl.col("close").is_not_null())
                .sort("date")
                .select(pl.col("close").last())
                .collect()
            )
            if not df.is_empty() and df["close"][0] is not None:
                return float(df["close"][0])
    except Exception as e:  # noqa: BLE001 — 估值降级, 不阻断结算
        logger.warning("paper stale_close 尾部读取失败 %s %s: %s", symbol, day, e)
    return _prev_close(data_dir, symbol, asset_type, day)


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
        # v0.3.99: 有分钟线时只认「挂单之后」的开板, 早盘开过、之后封死不算
        # v0.3.101 (用户 m07641): 只读提示走 allow_partial —— 盘中分区本来就只写到
        # 当前分钟, 也照样按已写出的分钟判「截至现在开没开过板」, 用户在排队过程中就能
        # 看到「刚炸过板, 已经按实时价成交」。撮合/结算路径不受影响 (仍要求全天分区)。
        since = str(order.get("board_queued_at") or _queue_start_of(order, day))
        basis: dict = {}
        opened = _board_opened(
            bar, side, out["up"] if side == "buy" else out["down"],
            data_dir=data_dir, symbol=symbol, asset_type=asset_type, day=day,
            since=since, basis=basis, allow_partial=True,
        )
        if opened:
            out["fillable"] = True
            board = out["up"] if side == "buy" else out["down"]
            window = "挂单后开过板" if basis.get("kind") == "minute" else "今日开过板"
            # 注意: 这里仍是**未成交**的挂起单 —— 分钟线记下了开板, 但盘中快照没在
            # 那一刻轮询到 (否则早已由 evaluate_intraday 按实时价成交)。结算路径
            # 据此按板价入账, 所以文案只说「盘后成交」, 不说「已成交」。
            out["note"] = (
                f"{window}, 盘后按 {'涨停' if side == 'buy' else '跌停'}价 {board} 成交"
            )
        else:
            if basis.get("kind") == "minute":
                window = "挂单后一直封死到收盘"
            elif basis.get("kind") == "daily_unconfirmed":
                # v0.3.102 (用户 m08613): 分钟线缺失时不再拿日线 low 冒充「排到队了」。
                window = "当日分钟线缺失, 无法确认挂单后开过板"
            else:
                window = "今日全天封死"
            out["note"] = f"{window}, 收盘结算时当日作废 (隔日不再顺延, 明天重新选股)"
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
    """某日定版净值 {date, cash, mv, nav, suspended?}; 当日无行情的持仓按「最近一根收盘价」计。

    v0.3.61: 新增 positions / cash 两个可选入参, 用于按「该日 as-of 状态」定版
    (见 as_of_state)。不传则仍读当前物化持仓与账户现金 —— 那只对「结算当天」
    正确, 补历史日期必须传入 as-of 值。

    v0.3.87 (用户 m51095): 当日无 bar 的持仓**不再按成本价估值**, 改成取 day
    之前最近一根 raw close (停牌日市值不变), 只有连历史收盘价都取不到时才
    退回成本价。定版行额外带 `suspended: [symbol, ...]` 与 `suspended_mv`,
    让「今日盈亏」能被解释成「停牌不动」而不是凭空多出来的盈利。
    """
    acc = get_account(data_dir, account_id)
    if acc is None:
        return None
    if positions is None:
        positions = load_positions(data_dir, account_id)
    if cash is None:
        cash = float(acc["cash"])
    prices = price_map if price_map is not None else latest_prices_from_daily(data_dir, day, account_id)
    mv = 0.0
    suspended: list[str] = []
    suspended_mv = 0.0
    for symbol, pos in positions.items():
        if pos["qty"] <= 0:
            continue
        price = prices.get(symbol)
        if price is None:
            price = _stale_close(data_dir, symbol, pos.get("asset_type", "stock"), day)
            if price is not None:
                suspended.append(symbol)
                suspended_mv += pos["qty"] * price
            else:
                price = pos["avg_cost"]
                logger.warning("paper nav %s: %s 无当日行情且无历史收盘, 按成本计", day, symbol)
        mv += pos["qty"] * price
    out = {"date": day, "cash": round(float(cash), 2), "mv": round(mv, 2), "nav": round(float(cash) + mv, 2)}
    if suspended:
        out["suspended"] = sorted(suspended)
        out["suspended_mv"] = round(suspended_mv, 2)
    return out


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

    # 「最新交易日」的分区日期 (按资产类型分别取): 用来判定每只持仓今天有没有
    # 成交。盘中当天分区已生成 → 等于今天; 盘前/收盘后跨零点/周末 → 上一个交易日。
    latest_day: dict[str, str | None] = {}
    for at in {p.get("asset_type", "stock") for p in positions.values() if p["qty"] > 0}:
        latest_day[at] = _latest_partition_date(data_dir, at)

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
        # 停牌判定 (v0.3.87, 用户 m51095): 这只票的最后一根日线早于「最新交易日」
        # → 最新那个交易日里它没有成交, 价格不可能变化。老逻辑仍按「昨收 → 最新价」
        # 算它的今日盈亏, 停牌股会把自己停牌前最后一根与倒数第二根的差额重复算进
        # 「今天」, 而且市值口径与定版净值 (曾按成本价) 打架。
        # 参照物必须是「分区里最大日期」而不是 `cn_today()`: 收盘后过了零点、周末,
        # `cn_today()` 根本不是交易日, 用它判会让所有票都不算停牌。
        # 判定只看日线分区, **不看有没有实时快照** (v0.3.87 第二版): 盘中路径
        # `price_map` 一定不为空, 而停牌股在实时快照里往往还给着停牌前的旧价
        # (看起来「有价」), 早先写成 `if price_map is None` 会让盘中完全识别不出
        # 停牌, 同一只票盘中不标、盘后标 —— 两端表现还不一致 (2026-12-03 实测
        # 本机盘中 603030.SH `suspended=False`、NAS 盘后 `True`)。
        at = pos.get("asset_type", "stock")
        ref_day = latest_day.get(at) or today
        last_bar_date = str(info.get("date") or "")
        stale = bool(last_bar_date) and last_bar_date < ref_day
        if stale and info.get("last") is not None:
            # 停牌期间市值必须冻结在停牌前最后一根收盘 —— 实时快照里给的旧价
            # 有时是停牌前那一天的开盘/中间价, 用它估值会和定版净值 (daily_nav
            # 走 _stale_close) 又不一致, 那正是 v0.3.87 要消掉的裂缝。
            price = float(info["last"])
            last = price
            priced = True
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
            if stale:
                # 停牌 (当天无成交): 价格不可能变, 今日盈亏恒 0。
                # 老逻辑会拿「停牌前最后一根」与「再前一根」的差额当今天的涨跌,
                # 等于把停牌前的行情重算一遍 (v0.3.87)。
                row_day_pnl = 0.0
            else:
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
            # 停牌行必须给 price_date: 前端徽标的悬浮说明要显示「现价取停牌前
            # 最后一根收盘 (哪一天)」。盘中路径 price_map 非空, 原先一律给 None,
            # 导致最需要解释的停牌行反而看不到日期 (v0.3.88)。
            "price_date": info.get("date") if (price_map is None or stale) else None,
            "priced": priced,
            # 停牌 (今天没有日线, 用停牌前最后一根收盘估值): 前端可以据此打标,
            # 「今日盈亏」对这些行恒为 0 (v0.3.87, 用户 m51095)。
            "suspended": stale,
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
            # v0.3.97 (用户 m03448): 持仓明细要看到「几时几分买的」, 把批次原样
            # 连同时间戳一起给前端 (老台账无 ts 时 time 为空串, 前端只显示日期)。
            "lots": lot_view(pos.get("lots")),
            "open_date": (pos.get("lots") or [{}])[0].get("date") if pos.get("lots") else None,
            "open_ts": (pos.get("lots") or [{}])[0].get("ts") if pos.get("lots") else None,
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

    v0.3.97 (用户 m03448): 开仓/平仓两端补精确时间 —— `open_ts`/`close_ts`
    取成交台账成交那一刻的 `ts` (精确到秒/微秒), `open_time`/`close_time` 是
    HH:MM:SS。老台账没有 ts 时为空串, 前端只显示日期 (与改动前一致)。
    """
    fills = [f for f in load_fills(data_dir, account_id) if f.get("kind", "fill") == "fill"]
    lots: dict[str, list[dict]] = {}
    rounds: list[dict] = []
    for f in fills:
        symbol = f["symbol"]
        if f["side"] == "buy":
            lots.setdefault(symbol, []).append({
                "date": f["date"],
                "ts": str(f.get("ts") or ""),
                "queued_at": str(f.get("queued_at") or ""),
                "qty": int(f["qty"]),
                "cost": float(f["price"]) * int(f["qty"]) + float(f.get("fee", 0)),
                "detail": f.get("detail"),
            })
            continue
        remain = int(f["qty"])
        proceeds_unit = float(f["price"]) - float(f.get("fee", 0)) / max(int(f["qty"]), 1)
        pool = lots.get(symbol, [])
        close_detail = f.get("detail")
        close_ts = str(f.get("ts") or "")
        close_queued = str(f.get("queued_at") or "")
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
                # v0.3.97: 精确到时分秒的成交时刻 (老台账无 ts → 空串)
                "open_ts": lot.get("ts") or "",
                "close_ts": close_ts,
                "open_time": _clock_of(lot.get("ts")),
                "close_time": _clock_of(close_ts),
                # v0.3.98 (用户 m04234): 排队成交的回合把挂单时刻也带出去,
                # 否则涨跌停那笔看着像「收盘后才买 / 卖了」。
                "open_queued_ts": lot.get("queued_at") or "",
                "close_queued_ts": close_queued,
                "open_queued_time": _clock_of(lot.get("queued_at")),
                "close_queued_time": _clock_of(close_queued),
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


def fill_realized_pnl(
    data_dir: Path,
    account_id: str = DEFAULT_ACCOUNT_ID,
) -> dict[str, dict]:
    """按卖出成交的订单号汇总已实现盈亏 (FIFO, 含买卖费用) — v0.3.107 (用户 m12573)。

    雪球跟单的「跟单记录」要显示每一笔卖单赚了/亏了多少。口径与 `round_trips`
    一致: 买入成本 = price*qty + fee, 卖出净额 = price*qty - fee, 按 FIFO 消耗
    买入批次; 同一订单有多笔成交时累加。买入单没有已实现盈亏, 不出现在结果里。

    返回 {order_id: {"pnl", "pnl_pct", "cost", "proceeds", "qty"}};
    pnl_pct 为百分比 (pnl / cost * 100), cost 为 0 时记 0.0。
    """
    try:
        fills = [f for f in load_fills(data_dir, account_id) if f.get("kind", "fill") == "fill"]
    except Exception as e:  # noqa: BLE001 — 展示口径, 读失败返回空
        logger.warning("fill_realized_pnl 读台账失败: %s", e)
        return {}
    lots: dict[str, list[dict]] = {}
    agg: dict[str, dict] = {}
    for f in fills:
        symbol = f.get("symbol")
        qty = int(f.get("qty") or 0)
        if not symbol or qty <= 0:
            continue
        price = float(f.get("price") or 0.0)
        fee = float(f.get("fee", 0) or 0)
        if f.get("side") == "buy":
            lots.setdefault(symbol, []).append({"qty": qty, "cost": price * qty + fee})
            continue
        oid = str(f.get("order_id") or "").strip()
        if not oid:
            continue
        proceeds_unit = price - fee / qty
        remain = qty
        pool = lots.get(symbol, [])
        cost_part = 0.0
        proceeds_part = 0.0
        while remain > 0 and pool:
            lot = pool[0]
            take = min(lot["qty"], remain)
            part = lot["cost"] * take / lot["qty"]
            cost_part += part
            proceeds_part += proceeds_unit * take
            lot["qty"] -= take
            lot["cost"] -= part
            remain -= take
            if lot["qty"] <= 0:
                pool.pop(0)
        acc = agg.setdefault(oid, {"pnl": 0.0, "cost": 0.0, "proceeds": 0.0, "qty": 0})
        acc["pnl"] += proceeds_part - cost_part
        acc["cost"] += cost_part
        acc["proceeds"] += proceeds_part
        acc["qty"] += qty - remain
    out: dict[str, dict] = {}
    for oid, acc in agg.items():
        cost = acc["cost"]
        out[oid] = {
            "pnl": round(acc["pnl"], 2),
            "pnl_pct": round(acc["pnl"] / cost * 100, 2) if cost > 0 else 0.0,
            "cost": round(cost, 2),
            "proceeds": round(acc["proceeds"], 2),
            "qty": acc["qty"],
        }
    return out


def closed_today(
    data_dir: Path,
    price_map: dict[str, float] | None = None,
    account_id: str = DEFAULT_ACCOUNT_ID,
) -> list[dict]:
    """今日已卖出标的的已实现盈亏 (v0.3.61, 用户 m37052; v0.3.105 用户 m12552:
    部分卖出的标的也纳入, 已实现部分按卖出股数计价)。

    为什么需要: 持仓表只显示「当前还有」的票, 当天卖出的部分不落在持仓表里,
    用户看不到它**今天赚了多少、这趟总共赚了多少**。

    v0.3.105: 原逻辑把「还有剩余持仓」的票整只排除, 导致部分卖出的已实现盈亏
    在「今日已清仓」卡里完全看不到, 卡片合计与账户级 day_pnl 对不上。现在
    只要当天有卖出就列进来, `still_held`/`remaining_qty` 标明剩余持仓 (剩余
    部分的浮动盈亏在持仓表里)。

    每个元素返回:
      symbol/name/asset_type、qty(今日卖出股数)、open_date(本轮建仓日)、
      close_date(清仓日=今天)、avg_cost(卖出部分的买入成本均价)、
      sell_price(今日卖出均价)、pnl(这趟总盈亏, 含费用)、pnl_pct、
      day_pnl(今日盈亏: 卖出净额 − 昨收×股数, 当日买入再卖出的部分用买入价)、
      day_pnl_pct、still_held/remaining_qty(是否还有剩余持仓/剩余股数)、
      reasons(触发卖出的原因列表, 来自 fill.detail.trigger/reason)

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
                "ts": str(f.get("ts") or ""),
                "queued_at": str(f.get("queued_at") or ""),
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
                    # v0.3.97 (用户 m03448): 卖出/买入两端的精确时刻
                    "open_ts": lot.get("ts") or "",
                    "close_ts": str(f.get("ts") or ""),
                    # v0.3.98 (用户 m04234): 排队成交那端的挂单时刻
                    "open_queued_ts": lot.get("queued_at") or "",
                    "close_queued_ts": str(f.get("queued_at") or ""),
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

    # 今天有卖出的票全部纳入; 仍有剩余持仓的票标记 remaining_qty/still_held
    # (v0.3.105 用户 m12552: 部分卖出的已实现盈亏也要进卡片, 否则对不上 day_pnl)
    open_qty = {
        s: int(p["qty"]) for s, p in load_positions(data_dir, account_id).items() if p["qty"] > 0
    }
    symbols = list(closed)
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
            # v0.3.97 (用户 m03448): 最早那批买在几点 + 最后一笔卖在几点
            "open_ts": _first_ts(rows, "open_ts", earliest=True),
            "close_ts": _first_ts(rows, "close_ts", earliest=False),
            "open_time": _clock_of(_first_ts(rows, "open_ts", earliest=True)),
            "close_time": _clock_of(_first_ts(rows, "close_ts", earliest=False)),
            # v0.3.98 (用户 m04234): 这两端若是涨停排队成交, 挂单时刻在这里;
            # 没有排队时为空串, 前端仍按原来的「买入/卖出时间」显示。
            "open_queued_ts": _first_ts(rows, "open_queued_ts", earliest=True),
            "close_queued_ts": _first_ts(rows, "close_queued_ts", earliest=False),
            "open_queued_time": _clock_of(_first_ts(rows, "open_queued_ts", earliest=True)),
            "close_queued_time": _clock_of(_first_ts(rows, "close_queued_ts", earliest=False)),
            "avg_cost": round(cost_total / qty, 4) if qty else 0.0,
            "sell_price": round(proceeds_total / qty, 4) if qty else 0.0,
            "pnl": round(pnl, 2),
            "pnl_pct": round(pnl / cost_total * 100, 2) if cost_total else 0.0,
            "day_pnl": round(day_pnl, 2),
            "day_pnl_pct": round(day_pnl / (cost_total or 1) * 100, 2) if cost_total else 0.0,
            "prev_close": round(float(prev), 4) if prev else None,
            "still_held": bool(open_qty.get(symbol, 0) > 0),
            "remaining_qty": int(open_qty.get(symbol, 0)),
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
