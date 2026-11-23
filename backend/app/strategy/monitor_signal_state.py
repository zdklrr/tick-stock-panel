"""监控规则引擎的「策略信号状态」持久化。

背景 (v0.3.63):
    ``MonitorRuleEngine._strategy_signal_state`` / ``_strategy_signal_seen`` 原本
    只存在内存里, 进程一重启就全清空。而「策略进入股票池」「策略买入信号」这类
    事件是**边沿触发**的 —— 只在「本期有、上期没有」或「今天还没见过」时发一次。

    内存态带来的后果: 同一条规则在两个实例 (NAS 923 / 1923) 上, 因为容器启动
    时刻不同(重启会把 seen 清空), 同一交易日对同一只票, 一边算「新信号」发出去,
    另一边已登记过就不发 —— 于是「同一个策略, 两边买到的票不一样」。

    本模块把这两个 dict 落到 ``<data_dir>/monitor_signal_state.json``, 重启后原样
    恢复, 使「信号是否已发过」不再取决于进程活着的时长。

不知道: 规则内容、策略计算、下单逻辑。只负责读写这份状态。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STATE_FILENAME = "monitor_signal_state.json"
# 状态文件的版本号, 结构变更时递增, 读不认识的版本直接丢弃(退回内存态)。
STATE_VERSION = 1
# 安全阀: 正常一天的状态只有几千条; 超过这个量说明数据异常, 宁可不落盘。
MAX_SEEN_ENTRIES = 300_000

# 内存里用 tuple 作 dict 键, JSON 只能存字符串 —— 用 "|" 拼。
# rule_id / strategy_id 形如 "rule_ab12" / "zdk_limit_pullback", 股票代码形如
# "600177.SH", 都不含 "|", 拆分安全。
_SEP = "|"
_STATE_PARTS = 4  # (rule_id, strategy_id, asset_type, event_type)
_SEEN_PARTS = 5  # 上面四项 + symbol


def state_path(data_dir: Any) -> Path | None:
    """状态文件路径; data_dir 为空时返回 None (调用方据此跳过持久化)。"""
    if data_dir is None:
        return None
    try:
        return Path(data_dir) / STATE_FILENAME
    except (TypeError, ValueError):
        return None


def _encode_key(key: tuple) -> str:
    return _SEP.join(str(part) for part in key)


def _decode_key(text: str) -> tuple | None:
    parts = text.split(_SEP)
    if len(parts) not in (_STATE_PARTS, _SEEN_PARTS):
        return None
    return tuple(parts)


def load(data_dir: Any) -> tuple[dict[tuple, tuple[str, set[str]]], dict[tuple, str]]:
    """读回 (state, seen)。文件不存在、损坏、版本不认识时返回空 dict, 永不抛。"""
    path = state_path(data_dir)
    if path is None or not path.exists():
        return {}, {}
    try:
        raw = json.loads(path.read_text("utf-8"))
    except Exception as e:  # noqa: BLE001 - 状态文件坏掉不影响监控主流程
        logger.warning("读取 %s 失败, 本次退回内存态: %s", STATE_FILENAME, e)
        return {}, {}
    if not isinstance(raw, dict) or int(raw.get("version") or 0) != STATE_VERSION:
        logger.warning("%s 版本不认识, 已忽略", STATE_FILENAME)
        return {}, {}

    state: dict[tuple, tuple[str, set[str]]] = {}
    for key_text, value in (raw.get("state") or {}).items():
        parts = _decode_key(key_text)
        if parts is None or len(parts) != _STATE_PARTS:
            continue
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            continue
        date_key, symbols = value
        if not isinstance(symbols, (list, tuple, set)):
            continue
        state[parts] = (str(date_key or ""), {str(s) for s in symbols})

    seen: dict[tuple, str] = {}
    for key_text, date_key in (raw.get("seen") or {}).items():
        key = _decode_key(key_text)
        if key is None or len(key) != _SEEN_PARTS:
            continue
        seen[key] = str(date_key or "")

    # 丢弃「所属池不在 state 里」或「日期与池当天不一致」的 seen —— 这类条目只在
    # previous_date == date_key 时才被查询, 日期对不上永远不会命中, 留着只是垃圾。
    state_dates = {pool: value[0] for pool, value in state.items()}
    seen = {
        key: date_key
        for key, date_key in seen.items()
        if state_dates.get(key[:4]) == date_key
    }
    logger.info(
        "已恢复监控信号状态: 池 %d 个, 当日已发信号 %d 条", len(state), len(seen)
    )
    return state, seen


def save(
    data_dir: Any,
    state: dict[tuple, tuple[str, set[str]]],
    seen: dict[tuple, str],
) -> bool:
    """落盘 (原子写)。失败只 warning, 返回 False, 不影响调用方流程。"""
    path = state_path(data_dir)
    if path is None:
        return False
    # 只保留「日期与所属池当天一致」的 seen, 否则文件会随天数无限膨胀。
    state_dates = {pool: value[0] for pool, value in state.items()}
    kept_seen = {
        key: date_key
        for key, date_key in seen.items()
        if state_dates.get(key[:4]) == date_key
    }
    if len(kept_seen) > MAX_SEEN_ENTRIES:
        logger.warning(
            "监控信号状态条目过多 (%d > %d), 本轮不落盘", len(kept_seen), MAX_SEEN_ENTRIES
        )
        return False
    payload = {
        "version": STATE_VERSION,
        "state": {
            _encode_key(pool): [value[0], sorted(value[1])]
            for pool, value in state.items()
        },
        "seen": {_encode_key(key): date_key for key, date_key in kept_seen.items()},
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "utf-8"
        )
        os.replace(tmp, path)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("写入 %s 失败 (不影响监控): %s", STATE_FILENAME, e)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        return False
