"""雪球跟单扩展的单元测试 (v0.3.66)。

覆盖三层:
  1. `store`: 配置/目标/指纹的落盘读写与边界（interval 夹紧、rb_id 只留最近 N 个）;
  2. `engine.plan_orders`: 权重 → 股数、先卖后买、T+1、最小金额、现金预留、权重归一;
  3. `client` 的纯解析函数: `_to_std_symbol` / `_action_of` / `_ms_to_iso` / `_parse_holdings`。

不联网、不碰模拟盘真实数据 —— 全部在 tmp_path 上跑。
"""

from __future__ import annotations

import pytest

from app.custom.xueqiu_follow import engine, store
from app.custom.xueqiu_follow.client import (
    _action_of,
    _ms_to_iso,
    _parse_holdings,
    _to_std_symbol,
)


# ---------------- store ----------------


def test_config_defaults_are_safe(tmp_path):
    cfg = store.load_config(tmp_path)
    assert cfg["enabled"] is False
    assert cfg["dry_run"] is True
    assert cfg["interval_seconds"] == store.DEFAULT_CONFIG["interval_seconds"]


def test_default_interval_is_10_minutes():
    """用户 2026-11-19 要求默认改成 10 分钟 (600 秒)。"""
    assert store.DEFAULT_CONFIG["interval_seconds"] == 600
    assert store._clamp_interval("bad") == 600


def test_interval_floor_lowered_to_10s_v0383():
    """v0.3.83 (用户 m46478 / m46516): 下限 60 → 10 秒, 防风控改由 client 节流负责。"""
    assert store.MIN_INTERVAL_SECONDS == 10
    assert store.MAX_INTERVAL_SECONDS == 86400
    assert store._clamp_interval(5) == 10
    assert store._clamp_interval(30) == 30


def test_save_config_clamps_interval(tmp_path):
    cfg = store.save_config(tmp_path, {"interval_seconds": 5})
    assert cfg["interval_seconds"] == store.MIN_INTERVAL_SECONDS
    cfg = store.save_config(tmp_path, {"interval_seconds": 999999})
    assert cfg["interval_seconds"] == 86400


def test_target_roundtrip(tmp_path):
    saved = store.save_target(tmp_path, "ZH3636516", {
        "user_name": "木反玄",
        "cube_symbol": "ZH3636516",
        "cube_name": "龙归一",
        "account": "arena_test",
    })
    assert saved["cube_symbol"] == "ZH3636516"
    assert saved["min_order_value"] == pytest.approx(2000.0)
    assert store.get_target(tmp_path, "ZH3636516")["cube_name"] == "龙归一"
    assert [t["id"] for t in store.list_targets(tmp_path)] == ["ZH3636516"]


def test_delete_target(tmp_path):
    store.save_target(tmp_path, "ZH1", {"cube_symbol": "ZH1"})
    assert store.delete_target(tmp_path, "ZH1") is True
    assert store.delete_target(tmp_path, "ZH1") is False
    assert store.list_targets(tmp_path) == []


def test_applied_fingerprint(tmp_path):
    assert store.is_applied(tmp_path, "ZH1", 111) is False
    store.mark_applied(tmp_path, "ZH1", 111, summary={"orders": 2})
    assert store.is_applied(tmp_path, "ZH1", 111) is True
    assert store.is_applied(tmp_path, "ZH1", 222) is False
    # 换一个目标互不影响
    assert store.is_applied(tmp_path, "ZH2", 111) is False


def test_applied_keeps_recent_50(tmp_path):
    for i in range(60):
        store.mark_applied(tmp_path, "ZH1", i)
    data = store.load_applied(tmp_path)["ZH1"]["rb_ids"]
    assert len(data) == 50
    assert str(59) in data
    assert "0" not in data


def test_sanitize_id_strips_path_chars():
    # 关键是不留路径分隔符、不以点开头（否则能拼出越界的文件名）
    for raw in ("../../etc/passwd", "..", "./x", "/abs/path"):
        out = store.sanitize_id(raw)
        assert "/" not in out and "\\" not in out
        assert not out.startswith(".")
        assert out
    assert store.sanitize_id("ZH3636516") == "ZH3636516"


# ---------------- engine.plan_orders ----------------


def _plan(holdings, positions=None, **kw):
    args = dict(
        account_id="acc",
        holdings=holdings,
        positions=positions or {},
        total_asset=kw.pop("total_asset", 100000.0),
        cash=kw.pop("cash", 100000.0),
        cash_reserve_pct=kw.pop("cash_reserve_pct", 0.0),
        min_order_value=kw.pop("min_order_value", 0.0),
        prices=kw.pop("prices", {}),
    )
    return engine.plan_orders(None, **args)


def test_plan_buy_full_weight():
    orders, err = _plan([{"symbol": "600519.SH", "weight": 100.0}], prices={"600519.SH": 10.0})
    assert err is None
    assert len(orders) == 1
    assert orders[0]["side"] == "buy"
    assert orders[0]["qty"] == 10000


def test_plan_respects_lot_size():
    orders, _ = _plan(
        [{"symbol": "600519.SH", "weight": 33.0}],
        prices={"600519.SH": 7.77},
    )
    assert orders[0]["qty"] % 100 == 0


def test_plan_sells_before_buys():
    orders, _ = _plan(
        [{"symbol": "000001.SZ", "weight": 50.0}],
        positions={"600519.SH": {"symbol": "600519.SH", "qty": 5000, "available_qty": 5000, "avg_cost": 10.0}},
        cash=0.0,
        prices={"600519.SH": 10.0, "000001.SZ": 10.0},
    )
    assert orders[0]["side"] == "sell"
    assert orders[0]["symbol"] == "600519.SH"
    assert orders[0]["qty"] == 5000
    assert orders[-1]["side"] == "buy"


def test_plan_respects_t1_available():
    orders, _ = _plan(
        [{"symbol": "000001.SZ", "weight": 0.0}],
        positions={"600519.SH": {"symbol": "600519.SH", "qty": 5000, "available_qty": 1200, "avg_cost": 10.0}},
        cash=0.0,
        prices={"600519.SH": 10.0},
    )
    assert orders and orders[0]["side"] == "sell"
    assert orders[0]["qty"] == 1200


def test_plan_skips_tiny_orders():
    orders, _ = _plan(
        [{"symbol": "600519.SH", "weight": 1.0}],
        prices={"600519.SH": 10.0},
        total_asset=10000.0,
        cash=10000.0,
        min_order_value=5000.0,
    )
    assert orders == []


def test_plan_honours_cash_reserve():
    orders, _ = _plan(
        [{"symbol": "600519.SH", "weight": 100.0}],
        prices={"600519.SH": 10.0},
        total_asset=100000.0,
        cash=100000.0,
        cash_reserve_pct=30.0,
    )
    spent = orders[0]["qty"] * 10.0
    assert spent <= 70000.0 + 1e-6


def test_plan_normalizes_weight_over_100():
    orders, _ = _plan(
        [{"symbol": "600519.SH", "weight": 60.0}, {"symbol": "000001.SZ", "weight": 60.0}],
        prices={"600519.SH": 10.0, "000001.SZ": 10.0},
    )
    spent = sum(o["qty"] * 10.0 for o in orders)
    assert spent <= 100000.0 + 1e-6


def test_plan_reports_short_cash():
    orders, err = _plan(
        [{"symbol": "A.SH", "weight": 50.0}, {"symbol": "B.SH", "weight": 50.0}],
        prices={"A.SH": 10.0, "B.SH": 10.0},
        total_asset=100000.0,
        cash=10000.0,
    )
    assert err and "现金不足" in err
    spent = sum(o["qty"] * 10.0 for o in orders)
    assert spent <= 10000.0 + 1e-6


def test_plan_zero_asset_returns_error():
    orders, err = _plan([{"symbol": "A.SH", "weight": 50.0}], total_asset=0.0)
    assert orders == []
    assert err and "总资产为 0" in err


def test_plan_unknown_price_is_reported():
    orders, err = _plan([{"symbol": "A.SH", "weight": 50.0}], prices={})
    assert orders == []
    assert err and "无最新价" in err


def test_plan_keeps_held_when_weight_unchanged():
    orders, _ = _plan(
        [{"symbol": "600519.SH", "weight": 50.0}],
        positions={"600519.SH": {"symbol": "600519.SH", "qty": 5000, "available_qty": 5000, "avg_cost": 10.0}},
        prices={"600519.SH": 10.0},
    )
    assert orders == []


# ---------- v0.3.68: 计划单要带股票名称与成交金额 (用户 m40611 第二条) ----------


def test_plan_buy_carries_name_and_amount():
    orders, err = _plan(
        [{"symbol": "600519.SH", "name": "贵州茅台", "weight": 100.0}],
        prices={"600519.SH": 10.0},
    )
    assert err is None
    row = orders[0]
    assert row["name"] == "贵州茅台"
    assert row["amount"] == 100000.0
    assert row["price"] == 10.0


def test_plan_sell_carries_name_from_holding():
    """组合里没给 name 时退回持仓自带的 name, 保证卖出单也有名字。"""
    orders, _ = _plan(
        [],
        positions={
            "600519.SH": {
                "symbol": "600519.SH",
                "name": "贵州茅台",
                "qty": 5000,
                "available_qty": 5000,
                "avg_cost": 10.0,
            },
        },
        cash=0.0,
        prices={"600519.SH": 10.0},
    )
    assert orders[0]["side"] == "sell"
    assert orders[0]["name"] == "贵州茅台"
    assert orders[0]["amount"] == 50000.0


def test_plan_name_is_none_when_unknown():
    """两边都没有名称 → None (界面只显示代码, 不能渲染出 'None' 字符串)。"""
    orders, _ = _plan([{"symbol": "000001.SZ", "weight": 50.0}], prices={"000001.SZ": 10.0})
    assert orders[0]["name"] is None
    assert orders[0]["amount"] is not None


def test_apply_orders_passes_name_to_paper(tmp_path, monkeypatch):
    """apply_orders 必须把 name 传下去 —— 之前写死 name=None 是「只有号码」的根因。"""
    captured: list[dict] = []

    def _fake_create_order(data_dir, symbol, side, **kw):
        captured.append({"symbol": symbol, "side": side, **kw})
        return {"id": "order_1", "status": "pending"}, None

    monkeypatch.setattr(engine.paper, "create_order", _fake_create_order)
    results = engine.apply_orders(
        tmp_path,
        account_id="acc",
        orders=[{
            "symbol": "600519.SH",
            "name": "贵州茅台",
            "side": "buy",
            "qty": 100,
            "price": 10.0,
            "amount": 1000.0,
            "weight": 50.0,
            "target_value": 50000.0,
            "current_value": 0.0,
        }],
        target={
            "user_name": "木反玄",
            "cube_symbol": "ZH3636516",
            "cube_name": "龙归一",
            "order_type": "market",
        },
        dry_run=False,
        rb_id="243107227",
        cube_name="龙归一",
    )
    assert captured, "应当调用 paper.create_order"
    call = captured[0]
    assert call["name"] == "贵州茅台"
    assert call["detail"]["cube_symbol"] == "ZH3636516"
    assert call["detail"]["user_name"] == "木反玄"
    assert call["detail"]["symbol_name"] == "贵州茅台"
    assert call["detail"]["kind"] == "xueqiu_buy"
    assert results[0]["ok"] is True


# ---------------- 请求节流 (v0.3.83) ----------------


def test_client_global_throttle_gap(monkeypatch):
    """`client._get()` 必须在真实请求前等待, 保证相邻请求 >= `_MIN_REQ_GAP`。

    v0.3.83: 轮询下限降到 10 秒后, 一轮 tick 会连打多次雪球; 不加节流就变成
    「十几毫秒连发一串」—— 正是 WAF 最容易判爬虫的形态。这里不联网, 只验证
    节流逻辑本身: 把 `_last_req_at` 拨到「刚刚」, `_get` 应当先 sleep 再发请求。
    """
    import time as _time

    from app.custom.xueqiu_follow import client as xq

    slept: list[float] = []
    monkeypatch.setattr(xq.time, "sleep", lambda s: slept.append(s))
    # 让真正的网络调用一定失败, 只走节流这一段
    monkeypatch.setattr(
        xq.urllib.request,
        "urlopen",
        lambda *a, **k: (_ for _ in ()).throw(OSError("no network in test")),
    )
    xq._last_req_at = _time.monotonic()  # 假装上一次请求刚刚发生
    c = xq.XueqiuClient("")
    with pytest.raises(xq.XueqiuError):
        c._get("/cubes/show.json?symbol=ZH3636516")
    assert slept, "节流没有生效: 相邻请求之间必须 sleep"
    assert 0 < slept[0] <= xq._MIN_REQ_GAP


def test_client_uses_shared_throttle_across_instances():
    """节流必须是模块级的 —— 一轮 tick 会新建 client, 手动「跟一次」也是新实例。"""
    from app.custom.xueqiu_follow import client as xq

    assert xq._MIN_REQ_GAP >= 1.0
    assert hasattr(xq, "_gap_lock")
    assert hasattr(xq, "_last_req_at")


# ---------------- 纯解析函数 ----------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("SH600519", "600519.SH"),
        ("SZ002685", "002685.SZ"),
        ("600519", "600519"),
        ("", ""),
    ],
)
def test_to_std_symbol(raw, expected):
    assert _to_std_symbol(raw) == expected


@pytest.mark.parametrize(
    "prev,target,action",
    [
        (None, 48.97, "buy"),
        (1.01, 0.0, "sell"),
        (10.0, 10.0, "hold"),
        (10.0, 12.0, "buy"),
        (12.0, 10.0, "sell"),
    ],
)
def test_action_of(prev, target, action):
    assert _action_of(prev, target) == action


def test_ms_to_iso():
    assert _ms_to_iso(1570335862000).startswith("2019-10-06")
    assert _ms_to_iso(None) is None


def test_parse_holdings_skips_bad_rows():
    rows = _parse_holdings([
        {"stock_symbol": "SH600519", "stock_name": "贵州茅台", "weight": "12.5"},
        {"stock_symbol": "", "weight": 10},
        {"stock_symbol": "SZ000001", "stock_name": "平安银行", "weight": None},
    ])
    assert [r["symbol"] for r in rows] == ["600519.SH", "000001.SZ"]
    assert rows[0]["weight"] == pytest.approx(12.5)
    assert rows[1]["weight"] == 0.0


def test_engine_summarize_and_safe_round():
    assert "无需要调整" in engine.summarize([])
    assert "演练" in engine.summarize([{"ok": True, "dry_run": True}])
    assert engine.safe_round(float("nan")) is None
    assert engine.safe_round("x") is None
    assert engine.safe_round(1.234, 2) == 1.23
