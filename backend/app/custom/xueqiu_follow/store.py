"""雪球跟单的配置与状态落盘。

目录: `<data_dir>/user_data/extensions/xueqiu_follow/`
  - `config.json`            全局配置 (是否启用/轮询间隔/默认目标账户/cookie)
  - `targets/<tid>.json`     每个跟随目标 (一条 = 一个雪球组合 → 一个模拟盘账户)
  - `applied.json`           已执行的调仓指纹, 防重复下单

为什么不用数据库: 目标数量是个位数, JSON 便于用户直接看/改/备份; 与实盘扩展
(`live_trader`) 保持同一套习惯。所有写入走 `.tmp` + `os.replace` 原子替换。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

_DIR_NAME = "xueqiu_follow"
_ID_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")

#: 轮询间隔的硬边界 (秒)。v0.3.83 把下限从 60 降到 10 —— 详见 `_clamp_interval`。
MIN_INTERVAL_SECONDS = 10
MAX_INTERVAL_SECONDS = 86400

DEFAULT_CONFIG: dict = {
    "enabled": False,           # 总开关: 关掉后完全不轮询
    "dry_run": True,            # 演练: 只算不下单 (默认开, 与实盘扩展一致)
    "interval_seconds": 600,    # 轮询间隔, 最小 10 (默认 10 分钟: 雪球调仓是小时级事件;
                                # 想贴紧实时价就调到 10~30 秒, 见 v0.3.83 说明)
    "cookie": "",               # 可选: 用户贴的雪球登录 cookie (匿名也能用)
    "max_targets": 10,
}

_TARGET_DEFAULT: dict = {
    "enabled": True,            # 单目标开关
    "dry_run": True,
    "user_name": "",            # 雪球昵称 (仅展示/反查)
    "cube_symbol": "",          # ZH 开头的组合代码
    "cube_name": "",
    "account": "",              # 下单到哪个模拟盘账户
    "order_type": "market",     # market / next_open
    "min_order_value": 2000.0,  # 小于这个金额的调整忽略 (避免零碎单)
    "cash_reserve_pct": 2.0,    # 留 2% 现金, 防手续费/滑点导致资金不足
    "created_at": None,         # 这一世跟随的出生时刻 (v0.3.72, 见 is_applied)
    "last_rb_id": None,         # 已处理到的调仓 id
    "last_check_at": None,
    "last_status": None,        # ok / error / skipped
    "last_message": None,
    # v0.3.80 (用户 m44862「当天的跟单记录都会显示在界面里吧」): 这里原来是
    # 「最近一次执行」的订单, 一天跑多次时后一次会把前一次整批覆盖 —— 实测
    # 龙归一 2026-11-24 当天有 5 笔雪球委托, 界面只剩最后 1 笔。现在改成
    # **按自然日累积**, `last_orders_day` 记这是哪一天的那一批, 跨日自动清空。
    "last_orders": [],
    "last_orders_day": None,    # last_orders 属于哪个自然日 (YYYY-MM-DD)
    # v0.3.79 (用户 m44475 第二条): 组合**当天完整持仓快照**, 给界面直接展示,
    # 不用每次刷新都去打雪球接口。每一项 {symbol, name, weight, industry}。
    "last_holdings": [],
    # 持仓来源: show / current:last_rb / current:last_success_rb / none
    "last_holdings_source": None,
    "last_holdings_at": None,   # 快照时间 (ISO 字符串)
}


def _new_born() -> str:
    """生成一个跟随目标的出生标记 (世代指纹)。

    只用 `strftime("%Y-%m-%dT%H:%M:%S")` 不够: 用户可能在同一秒里删了再重建
    (实测脚本就会这么干), 两世拿到同一个时间戳 → 世代比对失效 → 又回到
    「删了重建仍无新调仓」。所以末尾带 6 位随机串, 保证每次都不同。
    """
    return f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')}-{uuid.uuid4().hex[:6]}"


def root_dir(data_dir: Path | str) -> Path:
    root = Path(data_dir) / "user_data" / "extensions" / _DIR_NAME
    root.mkdir(parents=True, exist_ok=True)
    return root


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("xueqiu_follow 配置读取失败 %s: %s", path.name, exc)
        return None


def sanitize_id(text: str) -> str:
    """把外部输入压成安全的文件名片段。

    除了替换非法字符, 还要去掉开头的点 —— 否则 `..` 这类值会拼出
    `..json` 这种藏在父目录语义里的文件名 (Linux 下只是怪名字, 但没必要留)。
    """
    raw = (text or "").strip()
    cleaned = _ID_SAFE.sub("_", raw)
    cleaned = cleaned.lstrip(".")[:64]
    return cleaned or f"t{int(time.time())}"


# ---------- 全局配置 ----------


def _clamp_interval(value) -> int:
    """轮询间隔夹到 [10, 86400] 秒。

    v0.3.83 (用户 m46478 / m46516): 用户要求「本机与 NAS 各自独立跑, 但两边
    跟出来的收益不能差这么多」, 并明确**成交价必须用实时价、不给改用雪球调仓价**,
    方向是「把读取频率加快一点」。原来的下限 60 秒是 0.3.67 为躲雪球 WAF 设的,
    现在降到 10 秒 —— 防风控的责任下移到两处更精确的位置:

      1. `client._get()` 的全局最小请求间隔 (`_MIN_REQ_GAP`), 保证任何一轮
         刷了多少目标, 相邻请求之间都不会挤在一起;
      2. `routes.XueqiuFollowService.loop()` 的连续失败自适应退避 —— 真被
         风控/连不上时自动把间隔翻倍拉开, 恢复后自动回到配置值。

    上限 1 天是因为跟单要「当天及时」, 再长就失去意义了。非法值退回默认 600。
    """
    try:
        return max(MIN_INTERVAL_SECONDS, min(MAX_INTERVAL_SECONDS, int(value)))
    except (TypeError, ValueError):
        return int(DEFAULT_CONFIG["interval_seconds"])


def load_config(data_dir: Path | str) -> dict:
    raw = _read_json(root_dir(data_dir) / "config.json") or {}
    cfg = dict(DEFAULT_CONFIG)
    cfg.update({k: raw[k] for k in DEFAULT_CONFIG if k in raw})
    cfg["interval_seconds"] = _clamp_interval(cfg.get("interval_seconds"))
    return cfg


def save_config(data_dir: Path | str, updates: dict) -> dict:
    cfg = load_config(data_dir)
    for key in DEFAULT_CONFIG:
        if key in updates:
            cfg[key] = updates[key]
    cfg["interval_seconds"] = _clamp_interval(cfg.get("interval_seconds"))
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["dry_run"] = bool(cfg.get("dry_run"))
    cfg["cookie"] = str(cfg.get("cookie") or "")
    _atomic_write(root_dir(data_dir) / "config.json", cfg)
    return cfg


# ---------- 跟随目标 ----------


def _targets_dir(data_dir: Path | str) -> Path:
    path = root_dir(data_dir) / "targets"
    path.mkdir(parents=True, exist_ok=True)
    return path


def list_targets(data_dir: Path | str) -> list[dict]:
    out: list[dict] = []
    for path in sorted(_targets_dir(data_dir).glob("*.json")):
        raw = _read_json(path)
        if not isinstance(raw, dict):
            continue
        item = dict(_TARGET_DEFAULT)
        item.update(raw)
        item["id"] = path.stem
        out.append(item)
    out.sort(key=lambda t: str(t.get("cube_symbol") or ""))
    return out


def get_target(data_dir: Path | str, target_id: str) -> dict | None:
    raw = _read_json(_targets_dir(data_dir) / f"{sanitize_id(target_id)}.json")
    if not isinstance(raw, dict):
        return None
    item = dict(_TARGET_DEFAULT)
    item.update(raw)
    item["id"] = sanitize_id(target_id)
    return item


def save_target(data_dir: Path | str, target_id: str, payload: dict) -> dict:
    tid = sanitize_id(target_id)
    existing = get_target(data_dir, tid)
    current = existing or dict(_TARGET_DEFAULT)
    for key in _TARGET_DEFAULT:
        if key in payload:
            current[key] = payload[key]
    current.pop("id", None)
    # v0.3.72 (用户 m41668 第一条): 每一世跟随都要有出生时刻。它是「世代指纹」的
    # 一半 —— applied.json 里的指纹会记住当时那世的 created_at, 两者对不上就说明
    # 目标是删了重建的, 必须重新跟 (见 is_applied)。只在真正新建时写, 改配置不动。
    if not existing or not current.get("created_at"):
        current["created_at"] = _new_born()
    try:
        current["min_order_value"] = max(0.0, float(current.get("min_order_value") or 0))
    except (TypeError, ValueError):
        current["min_order_value"] = 2000.0
    try:
        current["cash_reserve_pct"] = min(50.0, max(0.0, float(current.get("cash_reserve_pct") or 0)))
    except (TypeError, ValueError):
        current["cash_reserve_pct"] = 2.0
    current["enabled"] = bool(current.get("enabled"))
    current["dry_run"] = bool(current.get("dry_run"))
    if str(current.get("order_type")) not in ("market", "next_open"):
        current["order_type"] = "market"
    _atomic_write(_targets_dir(data_dir) / f"{tid}.json", current)
    item = dict(current)
    item["id"] = tid
    return item


def ensure_created_at(data_dir: Path | str, target_id: str) -> str:
    """拿到这一世目标的出生时刻, 没有就现在补一个 (v0.3.72)。

    老版本建的 target 文件里没有 `created_at` (410 字节那种)。这类目标在升级后
    第一次被跟时会在这里领到一个新的出生时刻 —— 于是 applied.json 里那条没有
    `born` 的旧指纹被判定为「不是这一世」, 强制重新评估一次, 用户就能看到跟单
    记录, 而不是永远一句「无新调仓」。重评是安全的: 建单按「目标权重 vs 当前
    市值」反推, 已经买到的票自然算出 0 笔。
    """
    item = get_target(data_dir, target_id)
    if item is None:
        return ""
    stamp = str(item.get("created_at") or "").strip()
    if stamp:
        return stamp
    stamp = _new_born()
    try:
        save_target(data_dir, target_id, {"created_at": stamp})
    except Exception as exc:  # noqa: BLE001 — 拿不到出生时刻不该打断跟单
        logger.warning("xueqiu_follow 补 created_at 失败 %s: %s", target_id, exc)
    return stamp


def delete_target(data_dir: Path | str, target_id: str) -> bool:
    """删掉一个跟随目标, 同时清掉它的「已执行调仓」指纹。

    v0.3.69 (用户 m40929 第二条): 指纹原来按 target id 记在 applied.json 里,
    而 target id 就是组合代码 —— 删掉再重新建同一个组合时, 指纹还在, 于是
    第一次「跟一次」直接返回「无新调仓」, 而新的 target 又没有 last_orders,
    界面就变成「跟单记录空空如也」。删目标必须连带把指纹一起删掉,
    重新建过才算一次全新的跟随。
    """
    tid = sanitize_id(target_id)
    path = _targets_dir(data_dir) / f"{tid}.json"
    try:
        path.unlink()
        removed = True
    except FileNotFoundError:
        removed = False
    clear_applied(data_dir, target_id)
    return removed


# ---------- 已执行调仓指纹 ----------


def load_applied(data_dir: Path | str) -> dict:
    raw = _read_json(root_dir(data_dir) / "applied.json")
    return raw if isinstance(raw, dict) else {}


def clear_applied(data_dir: Path | str, target_id: str) -> bool:
    """删掉某个目标的指纹记录 (返回是否真的删掉了东西)。"""
    data = load_applied(data_dir)
    tid = sanitize_id(target_id)
    if tid not in data:
        return False
    data.pop(tid, None)
    _atomic_write(root_dir(data_dir) / "applied.json", data)
    return True


def mark_applied(
    data_dir: Path | str,
    target_id: str,
    rb_id,
    *,
    summary: dict | None = None,
    born: str | None = None,
) -> None:
    """记录「这个目标的这次调仓已处理」, 重启后不会重复下单。

    key 用 target id, 值保留最近若干条 rb_id, 这样即使上游把 last_rb_id 回退
    (雪球偶尔会这样) 也不会重放已经执行过的调仓。

    `born` 是这一世跟随目标的 `created_at` (v0.3.72): 指纹带上它, 目标被删掉重建
    之后 (新的一世, born 变了) 旧指纹自动作废 —— 不再只靠 `delete_target` 去清,
    因为删可能是旧版本进程做的、也可能是直接改文件, 清不干净就会一直卡在
    「无新调仓」(用户 m41668 第一条在 NAS 上就是这样卡住的)。
    """
    data = load_applied(data_dir)
    tid = sanitize_id(target_id)
    entry = data.get(tid) if isinstance(data.get(tid), dict) else {}
    history = list(entry.get("rb_ids") or [])
    marker = str(rb_id)
    if marker and marker not in history:
        history.append(marker)
    entry["rb_ids"] = history[-50:]
    entry["at"] = int(time.time())
    entry["last_rb_id"] = marker
    if born:
        entry["born"] = str(born)
    if summary:
        entry["last_summary"] = summary
    data[tid] = entry
    _atomic_write(root_dir(data_dir) / "applied.json", data)


def is_applied(
    data_dir: Path | str,
    target_id: str,
    rb_id,
    *,
    born: str | None = None,
) -> bool:
    """这次调仓是否已经由**当前这一世**的跟随目标执行过。

    v0.3.72 (用户 m41668 第一条): 原来只比 rb_id, 完全不管这次命中是不是同一个
    目标的指纹 —— 而指纹的 key 就是组合代码, 删了重建同一个组合后, 老指纹还在,
    第一次「跟一次」直接被挡成「无新调仓」, 界面上又没有跟单记录。

    现在多比一层「世代」(`born` = 目标的 created_at):
      - 两边都有且不一致 → 明确不是这一世, 返回 False;
      - 指纹里没有 born (0.3.71 及以前留下的) → 无法证明属于这一世, 也返回 False,
        让它重新评估一次。重跑是安全的: 建单是按「目标权重 vs 当前市值」反推股数,
        已经买到的票自然算出 0 笔, 不会重复买入。
    """
    entry = load_applied(data_dir).get(sanitize_id(target_id)) or {}
    if str(rb_id) not in {str(x) for x in (entry.get("rb_ids") or [])}:
        return False
    stamp = str(born or "").strip()
    if not stamp:
        return True
    recorded = str(entry.get("born") or "").strip()
    if not recorded:
        return False
    return recorded == stamp


# ---------- 一次性数据迁移 ----------

_MIGRATION_MARKER = "migrated_0369.json"


def migrate_zero_order_applied(data_dir: Path | str) -> int:
    """v0.3.69 一次性迁移: 清掉旧版本「算出 0 笔却记成已跟随」的指纹。

    用户 m40929 第二条的现场就是这样来的: 0.3.68 及以前, `sync_target` 拿不到
    持仓时照样算 0 笔、照样 `mark_applied(rb_id)`, 于是 applied.json 里留下一条
    `orders: 0` 的「已跟随」记录 —— 之后无论怎么点「跟一次」都被指纹挡住, 返回
    「无新调仓」, 而界面上又什么都没有。清掉这些记录, 下次点击才会真的重新评估。

    只清 `last_summary.orders == 0` 的条目: 那些是真的「一笔都没算出来」的
    空跑; 重跑一次仍然会算出 0 笔并重新记上, 所以不会有重复下单的风险。
    用独立标记文件保证只迁移一次 (否则每次重启都清, 有效的空跑记录永远留不住)。

    返回被清掉的条目数。
    """
    root = root_dir(data_dir)
    marker = root / _MIGRATION_MARKER
    if marker.exists():
        return 0
    data = load_applied(data_dir)
    cleared: list[str] = []
    for tid, entry in list(data.items()):
        if not isinstance(entry, dict):
            continue
        summary = entry.get("last_summary")
        if not isinstance(summary, dict):
            continue
        try:
            orders = int(summary.get("orders") or 0)
        except (TypeError, ValueError):
            orders = 0
        if orders == 0:
            data.pop(tid, None)
            cleared.append(tid)
    if cleared:
        _atomic_write(root / "applied.json", data)
    _atomic_write(marker, {"at": int(time.time()), "cleared": cleared})
    return len(cleared)
