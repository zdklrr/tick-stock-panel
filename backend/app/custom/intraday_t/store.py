"""做T扩展的配置与状态落盘。

目录: `<data_dir>/user_data/extensions/intraday_t/`
  - `config.json`   全局配置 (开关/演练/参数/账户列表/轮询间隔)
  - `state.json`    运行状态 (当日选出的标的、已完成的回转、换股记录)

为什么不进数据库: 配置是给人看给人改的, 也是后续「用户下指令调参 / 训练本项目
自带 AI」的唯一入口 —— 改 JSON 就改策略行为, 不需要动代码。所有写入走
`.tmp` + `os.replace` 原子替换 (与 `xueqiu_follow` / `live_trader` 同一套习惯)。

**隔离契约 (用户 m49925 第 1 条)**: 本扩展只读写自己 `accounts` 列表里的模拟
账户。`config.json` 里的账户由本扩展创建 (名字前缀 `做T-`), 用户也可以手工
把已有账户 id 填进来 —— 但默认空列表, 不碰任何既有账户。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_DIR_NAME = "intraday_t"

MIN_INTERVAL_SECONDS = 5
MAX_INTERVAL_SECONDS = 3600

#: 参数默认值。这些键全部可从 `config.json` 覆盖, 也是「AI 调参」的作用面。
#: 每个值的来历见 `_verify/做T策略实证报告.md` 与 `engine.py` 的注释。
DEFAULT_PARAMS: dict = {
    # ── 选股 (隔夜筛) ──────────────────────────────
    "prev_drop_pct": -2.0,        # 昨涨跌幅 <= 此值才进池 (实证最优 F1)
    "amount_10min_min": 6.0e7,    # 10:00 前累计成交额下限 (元), 无前视口径
    "exclude_st": True,           # 排除 ST / 退市整理
    "exclude_bj": True,           # 排除北交所 (8/4/92 开头)
    "max_price": 200.0,           # 单价上限, 避免一手过重
    "min_price": 2.0,             # 单价下限, 避免仙股
    # v0.3.89 (用户 m51898 逐字): 「优中选优是最符合策略的, 比如股票活跃, 振幅较大
    # 适合做t的」→ 做T 赚的就是日内震荡, 振幅是第一筛选维度。
    # 19 天分钟实测 (12006 票日, 成本 0.53%): 同批候选按「振幅(20日) × 成交额」
    # 取每日 top1 → 均 +1.046% / 胜率 78.9% / 15-19 天为正; 按「跌幅最深」只有
    # +0.716% / 68.4% / 13-19。留一法最差 0.359%/日, 不依赖单日。
    "amp_min_pct": 3.0,           # 近 N 日平均日内振幅下限(%), 低于此不值得做T
    "amp_lookback_days": 20,      # 振幅统计窗口(交易日)
    # v0.3.89 (用户 m51873 逐字): 「做t的这个策略和模式, 一次只能操作1-2只票, 从优中选优」
    # pool_size 从 8 收紧到 2 —— 它同时是「当日候选池大小」与「底仓最多几只」。
    # 做T 是高频动作, 盯 8 只等于每只都盯不紧; 2 只才能把 T 仓集中、也才看得清。
    "pool_size": 2,               # 当日最多持有/操作几只 (用户要求 1-2 只)
    # 集中度: 单票目标占比。2 只票时每只最多 45% (留 5% 现金 + 10% 机动),
    # 否则沿用 12% 会让两只票合计只占 24%, 剩余现金闲置, 做T 增强无从发挥。
    "single_position_pct": 45.0,
    # ── 做T 阈值 ───────────────────────────────────
    "sell_above_vwap_pct": 0.5,   # 现价 >= VWAP*(1+x%) → 高抛
    "buy_below_vwap_pct": 1.0,    # 现价 <= VWAP*(1-x%) → 低吸 (不对称提高胜率)
    "t_ratio_pct": 30.0,          # T 仓占该票市值比例
    "force_buyback_hm": "14:55",  # 强制回补时刻 (铁律, 破则等于减仓)
    "first_action_hm": "10:00",   # 10:00 之前不动作 (等早盘方向确定)
    # ── 换股 / 止损 ────────────────────────────────
    "hold_days_max": 5,           # 底仓最多持有几个交易日, 到期换股
    "stop_loss_pct": -7.0,        # 底仓浮亏到此值止损离场
    "take_profit_pct": 15.0,      # 底仓浮盈到此值止盈离场 (留给下一只)
    "rotate_on_weak": True,       # 大盘择时 weak 时缩短持有 (加倍换手)
    # ── 资金 ───────────────────────────────────────
    "max_total_exposure_pct": 95.0,  # 总仓位上限
    "cash_reserve_pct": 5.0,         # 留现金防手续费
    "min_order_value": 5000.0,       # 小于此金额的调仓忽略
}

DEFAULT_CONFIG: dict = {
    "enabled": False,        # 总开关: 关掉后完全不轮询
    "dry_run": True,         # 演练: 只算不下单 (默认开, 与其它扩展一致)
    "interval_seconds": 30,  # 盘中轮询间隔 (做T 需要比日线策略密得多)
    "accounts": [],          # 只操作这些模拟账户 id; 空 = 不操作任何账户
    "params": dict(DEFAULT_PARAMS),
    "created_at": None,
}

DEFAULT_STATE: dict = {
    "day": None,             # 状态属于哪个交易日
    "pool": [],              # 当日选出的标的 [{symbol, name, prev_chg, amount_10m, ...}]
    "holds": {},             # symbol -> {entry_date, entry_price, cost, t_stage, ...}
    "rounds": [],            # 当日已完成的回转 [{symbol, sell_px, buy_px, pnl_pct, ts}]
    "rotations": [],         # 换股记录 [{out, in_, reason, ts}]
    # 已高抛、等回补的票: symbol -> {date, sell_px, qty, order_id, buy_px?, buy_order?}
    # (engine.decide 读它判断「这一只今天已经卖过、该等买回」，跨日由 roll_state 保留)
    "joins": {},
    "last_tick_at": None,
    "last_status": None,
    "last_message": None,
    "halt_reason": None,     # 熔断原因 (例如数据不可用)
}


def root_dir(data_dir: Path | str) -> Path:
    root = Path(data_dir) / "user_data" / "extensions" / _DIR_NAME
    root.mkdir(parents=True, exist_ok=True)
    return root


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("intraday_t 配置读取失败 %s: %s", path.name, exc)
        return None


def _clamp_interval(value) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return int(DEFAULT_CONFIG["interval_seconds"])
    return max(MIN_INTERVAL_SECONDS, min(MAX_INTERVAL_SECONDS, seconds))


def _clamp_number(value, key: str):
    """数值参数夹到合法区间; 非法值回退默认值, 绝不抛 (配置文件是用户手改的)。"""
    default = DEFAULT_PARAMS[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if key in ("pool_size",):
        return max(1, min(30, int(value)))
    if key == "amp_lookback_days":
        # v0.3.89: 振幅回看天数。实证 20 日最优；给 1~120 的合法区间，
        # 太短噪声大、太长会把早已变安静的票仍判成活跃。
        return max(1, min(120, int(value)))
    if key.endswith("_pct"):
        if key in ("stop_loss_pct", "prev_drop_pct"):
            return max(-50.0, min(0.0, float(value)))
        return max(0.0, min(100.0, float(value)))
    if key in ("min_order_value", "amount_10min_min"):
        return max(0.0, float(value))
    if key == "hold_days_max":
        return max(1, min(30, int(value)))
    return float(value)


def _clamp_hm(value, default: str) -> str:
    """校验 HH:MM 时刻字符串; 非法回退默认。"""
    text = str(value or "").strip()
    try:
        hh, mm = text.split(":")
        h, m = int(hh), int(mm)
    except (ValueError, AttributeError):
        return default
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return default
    return f"{h:02d}:{m:02d}"


def sanitize_params(raw: dict | None) -> dict:
    """把外部传入的 params 规整成完整合法集合 (缺失键补默认)。"""
    merged = dict(DEFAULT_PARAMS)
    if isinstance(raw, dict):
        for key in DEFAULT_PARAMS:
            if key not in raw:
                continue
            value = raw[key]
            default = DEFAULT_PARAMS[key]
            if isinstance(default, bool):
                merged[key] = bool(value)
            elif isinstance(default, str):
                merged[key] = _clamp_hm(value, default)
            elif isinstance(default, (int, float)):
                merged[key] = _clamp_number(value, key)
    return merged


def load_config(data_dir: Path | str) -> dict:
    """读配置; 缺键全部补默认, 保证调用方永远拿到完整结构。"""
    payload = _read_json(root_dir(data_dir) / "config.json") or {}
    config = dict(DEFAULT_CONFIG)
    config["params"] = dict(DEFAULT_PARAMS)
    if "enabled" in payload:
        config["enabled"] = bool(payload["enabled"])
    if "dry_run" in payload:
        config["dry_run"] = bool(payload["dry_run"])
    if "interval_seconds" in payload:
        config["interval_seconds"] = _clamp_interval(payload["interval_seconds"])
    if isinstance(payload.get("accounts"), list):
        config["accounts"] = [str(a).strip() for a in payload["accounts"] if str(a).strip()][:20]
    config["params"] = sanitize_params(payload.get("params"))
    config["created_at"] = payload.get("created_at")
    return config


def save_config(data_dir: Path | str, updates: dict) -> dict:
    """合并写配置。`params` 支持局部更新 (未提到的参数保持原值)。"""
    current = load_config(data_dir)
    for key in ("enabled", "dry_run"):
        if key in updates and updates[key] is not None:
            current[key] = bool(updates[key])
    if updates.get("interval_seconds") is not None:
        current["interval_seconds"] = _clamp_interval(updates["interval_seconds"])
    if isinstance(updates.get("accounts"), list):
        current["accounts"] = [
            str(a).strip() for a in updates["accounts"] if str(a).strip()
        ][:20]
    if isinstance(updates.get("params"), dict):
        merged = dict(current["params"])
        merged.update({k: v for k, v in updates["params"].items() if k in DEFAULT_PARAMS})
        current["params"] = sanitize_params(merged)
    if not current.get("created_at"):
        current["created_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    _atomic_write(root_dir(data_dir) / "config.json", current)
    return current


def load_state(data_dir: Path | str) -> dict:
    payload = _read_json(root_dir(data_dir) / "state.json") or {}
    state = json.loads(json.dumps(DEFAULT_STATE))
    for key, default in DEFAULT_STATE.items():
        if key in payload:
            value = payload[key]
            if isinstance(default, dict) and not isinstance(value, dict):
                continue
            if isinstance(default, list) and not isinstance(value, list):
                continue
            state[key] = value
    return state


def save_state(data_dir: Path | str, state: dict) -> dict:
    _atomic_write(root_dir(data_dir) / "state.json", state)
    return state


def reset_state(data_dir: Path | str) -> dict:
    """清空当日状态 (不动账户与配置)。"""
    state = json.loads(json.dumps(DEFAULT_STATE))
    return save_state(data_dir, state)


def roll_state(state: dict, day: str) -> tuple[dict, bool]:
    """跨交易日滚动: 清当日池与回转记录, 保留 holds (底仓跨日持有)。

    返回 (state, changed)。
    """
    if state.get("day") == day:
        return state, False
    state["day"] = day
    state["pool"] = []
    state["rounds"] = []
    state["rotations"] = []
    state["halt_reason"] = None
    return state, True
