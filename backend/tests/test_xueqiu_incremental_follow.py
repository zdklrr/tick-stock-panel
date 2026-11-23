# -*- coding: utf-8 -*-
"""v0.3.77 增量跟单: 一天多次调仓要全部跟上, 且**绝不动没提到的票**。

用户 m43462: 「我看他那个组合今天操作了不少, 是不是每次去更新的时候,
可以查一下当天的调仓历史」
用户 m43659: 「有之前的持仓的就根据持仓比例卖, 没有变动就不卖」

背景 (m43490 探针实测):
  * 雪球 `/cubes/show.json` 对 ZH3259672 / ZH3498358 稳定返回
    `last_rebalancing = last_success_rebalancing = view_rebalancing = null`,
    拿不到完整持仓;
  * `/cubes/rebalancing/show_origin.json?rb_id=` 的 `rebalancing_histories`
    只列**本次变动**的票, 拿它当持仓会把还在组合里的票误清仓
    (实测会误卖华胜天成 + 银华日利ETF);
  * 调仓链深 200+ 步仍未到根 (逐步 sleep 1.4s 要 362 秒), 全量回溯不可行。

所以正解是 `client.pending_rebalances()`: 从最新一笔往回走, 遇已跟过的就停,
把这一窗口内所有未跟随的调仓按顺序拿出来, 逐笔下**差量单**。
"""
from __future__ import annotations

import polars as pl  # noqa: F401  (部分辅助函数通过 engine 用到)

from app.custom.xueqiu_follow import routes, store
from app.custom.xueqiu_follow.client import XueqiuClient
from app.custom.xueqiu_follow.routes import XueqiuFollowService


CUBE = "ZH3498358"


# ---------------------------------------------------------------- 辅助
def _show_no_holdings(rb_id: int = 300) -> dict:
    """雪球真实形状: 三个 rebalancing 键全 null, 只有 last_rb_id。"""
    return {
        "symbol": CUBE,
        "name": "无问西东",
        "last_rb_id": rb_id,
        "last_success_rebalancing": None,
        "last_rebalancing": None,
        "view_rebalancing": None,
    }


def _origin(rb_id: int, trades: list[dict], prev_rb_id: int | None) -> dict:
    """show_origin.json 的真实形状 (rb 里带 prev_bebalancing_id)。"""
    return {
        "rebalancing": {
            "id": rb_id,
            "status": "success",
            "prev_bebalancing_id": prev_rb_id,
            "rebalancing_histories": trades,
        }
    }


def _trade(sym: str, name: str, prev: float | None, target: float, price: float) -> dict:
    return {
        "stock_symbol": sym,
        "stock_name": name,
        "prev_weight": prev,
        "target_weight": target,
        "price": price,
    }


def _fake_client(show_payload: dict, origins: dict[int, dict]):
    """按 rb_id 返回不同 show_origin 载荷的假客户端。"""
    client = XueqiuClient()
    client._booted = True
    client.seen = []  # type: ignore[attr-defined]

    def fake_get(path: str, **_kw):
        client.seen.append(path)  # type: ignore[attr-defined]
        if "show.json" in path:
            return show_payload
        if "show_origin.json" in path:
            rb = int(str(path).split("rb_id=")[1].split("&")[0])
            if rb not in origins:
                raise AssertionError(f"没准备这个调仓的明细: {rb}")
            return origins[rb]
        return {}

    client._get = fake_get  # type: ignore[assignment]
    return client


def _target(**kw) -> dict:
    base = {
        "id": CUBE,
        "cube_symbol": CUBE,
        "cube_name": "无问西东",
        "user_name": "炼气期四层",
        "account": "acc_test",
        "order_type": "market",
        "min_order_value": 2000.0,
        "cash_reserve_pct": 2.0,
    }
    base.update(kw)
    return base


def _patch_prices(monkeypatch, table: dict[str, float]):
    monkeypatch.setattr(
        XueqiuFollowService, "_fallback_price",
        lambda self, sym: float(table.get(str(sym or "").upper(), 0.0)),
    )


def _patch_account(monkeypatch, *, cash: float, positions: dict):
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": cash, "initial_cash": 1_000_000.0,
        "cash_reserve_pct": 2.0, "min_order_value": 2000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: positions)


# ---------------------------------------------------------------- 1. pending 窗口
def test_pending_rebalances_stops_at_applied_and_returns_oldest_first():
    """从最新往回走, 遇到已跟过的那笔就停; 返回顺序是**最早在前**。"""
    origins = {
        300: _origin(300, [_trade("SZ000819", "岳阳兴长", 0.0, 50.0, 14.08)], 200),
        200: _origin(200, [_trade("SZ002771", "真视通", None, 1.0, 16.36)], 100),
        100: _origin(100, [_trade("SZ002086", "东方海洋", None, 48.0, 4.13)], None),
    }
    client = _fake_client(_show_no_holdings(300), origins)

    pending = client.pending_rebalances(300, ["100"])

    assert [str(p["rb_id"]) for p in pending] == ["200", "300"], pending
    assert str(pending[0]["trades"][0]["symbol"]).upper() == "002771.SZ"
    assert str(pending[1]["trades"][0]["symbol"]).upper() == "000819.SZ"


def test_pending_rebalances_returns_empty_when_anchor_already_applied():
    """最新那笔已经跟过 → 没有待跟窗口 (正常的「无新调仓」)。"""
    client = _fake_client(_show_no_holdings(300), {})
    assert client.pending_rebalances(300, ["300", "200"]) == []


def test_pending_rebalances_tolerates_cycle_in_prev_links():
    """数据异常时 prev 指回自己不能死循环。"""
    origins = {300: _origin(300, [], 300)}
    client = _fake_client(_show_no_holdings(300), origins)
    pending = client.pending_rebalances(300, [])
    assert len(pending) == 1


# ---------------------------------------------------------------- 2. 增量不误清仓
def test_sync_target_incremental_does_not_sell_untouched_positions(tmp_path, monkeypatch):
    """核心回归: 组合没提到的持仓**一分不动**。

    现场形状 (m43490): 账户里还拿着 华胜天成 5000 股 + 银华日利ETF 100 份,
    组合这次只把 真视通 买到 1.03%, 另外两只一个字都没提。
    """
    _patch_account(monkeypatch, cash=200_000.0, positions={
        "600410.SH": {"qty": 5000, "avg_cost": 17.0, "available_qty": 5000,
                      "lots": [{"date": "2026-11-20", "qty": 5000}], "name": "华胜天成"},
        "511880.SH": {"qty": 100, "avg_cost": 100.0, "available_qty": 100,
                      "lots": [{"date": "2026-11-18", "qty": 100}], "name": "银华日利ETF"},
    })
    _patch_prices(monkeypatch, {"600410.SH": 17.3, "511880.SH": 100.9, "002771.SZ": 16.36})

    svc = XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, CUBE, _target())
    client = _fake_client(
        _show_no_holdings(300),
        {300: _origin(300, [_trade("SZ002771", "真视通", None, 30.0, 16.36)], None)},
    )

    out = svc.sync_target(_target(), client=client, prices={})

    assert out["status"] == "ok", out["message"]
    sold = {str(o["symbol"]).upper() for o in out["orders"] if o.get("side") == "sell"}
    assert "600410.SH" not in sold, "增量模式误卖了没提到的华胜天成"
    assert "511880.SH" not in sold, "增量模式误卖了没提到的银华日利ETF"
    assert sold == set(), f"这次只买真视通, 不该有卖单: {sold}"
    bought = {str(o["symbol"]).upper() for o in out["orders"] if o.get("side") == "buy"}
    assert "002771.SZ" in bought, out["orders"]
    assert store.is_applied(tmp_path, CUBE, 300) is True


def test_sync_target_incremental_still_sells_when_target_weight_is_zero(tmp_path, monkeypatch):
    """本次调仓明确把某只打到 0 → 增量模式下照样要清掉。"""
    _patch_account(monkeypatch, cash=50_000.0, positions={
        "300324.SZ": {"qty": 100000, "avg_cost": 4.0, "available_qty": 100000,
                      "lots": [{"date": "2026-11-19", "qty": 100000}], "name": "旋极信息"},
        "600410.SH": {"qty": 5000, "avg_cost": 17.0, "available_qty": 5000,
                      "lots": [{"date": "2026-11-20", "qty": 5000}], "name": "华胜天成"},
    })
    _patch_prices(monkeypatch, {"300324.SZ": 4.16, "600410.SH": 17.3})

    svc = XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, CUBE, _target())
    client = _fake_client(
        _show_no_holdings(300),
        {300: _origin(300, [
            _trade("SZ300324", "旋极信息", 99.0, 0.0, 4.16),
            _trade("SH600410", "华胜天成", 1.0, 5.0, 17.3),
        ], None)},
    )

    out = svc.sync_target(_target(), client=client, prices={})

    assert out["status"] == "ok", out["message"]
    sells = {str(o["symbol"]).upper(): o for o in out["orders"] if o.get("side") == "sell"}
    # 被打到 0 的必须清光
    assert "300324.SZ" in sells, out["orders"]
    assert sells["300324.SZ"]["qty"] == 100000
    # 被提到并调低到 5% 的按增量减仓 (不是清仓)
    assert "600410.SH" in sells, out["orders"]
    assert 0 < sells["600410.SH"]["qty"] < 5000


# ---------------------------------------------------------------- 3. 一天多笔全跟
def test_sync_target_follows_every_pending_rebalance_and_marks_all(tmp_path, monkeypatch):
    """一天里调仓好几笔 (用户 m43462 现场): 全部按顺序跟上, 每笔都记指纹。

    链条: 100 (已跟) <- 200 (买真视通) <- 300 (卖掉迅游科技, 买岳阳兴长)
    """
    _patch_account(monkeypatch, cash=300_000.0, positions={
        "300467.SZ": {"qty": 17200, "avg_cost": 28.86, "available_qty": 17200,
                      "lots": [{"date": "2026-11-20", "qty": 17200}], "name": "迅游科技"},
    })
    _patch_prices(monkeypatch, {
        "300467.SZ": 28.08, "002771.SZ": 16.36, "000819.SZ": 14.08,
    })

    svc = XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, CUBE, _target())
    client = _fake_client(
        _show_no_holdings(300),
        {
            300: _origin(300, [
                _trade("SZ300467", "迅游科技", 47.3, 0.0, 28.08),
                _trade("SZ000819", "岳阳兴长", 0.0, 23.0, 14.08),
            ], 200),
            200: _origin(200, [_trade("SZ002771", "真视通", None, 1.0, 16.36)], 100),
            100: _origin(100, [], None),
        },
    )

    out = svc.sync_target(_target(), client=client, prices={})

    assert out["status"] == "ok", out["message"]
    sides = {(str(o["symbol"]).upper(), o["side"]) for o in out["orders"]}
    assert ("300467.SZ", "sell") in sides, out["orders"]
    assert ("000819.SZ", "buy") in sides, out["orders"]
    assert ("002771.SZ", "buy") in sides, out["orders"]
    # 这一轮三笔都还没跟过 (applied 为空), 全部都要记指纹, 否则下一轮会重复跟
    for rb in (100, 200, 300):
        assert store.is_applied(tmp_path, CUBE, rb) is True, f"调仓 {rb} 没记指纹"


def test_sync_target_with_full_holdings_follows_full_rebuild(tmp_path, monkeypatch):
    """能为到完整持仓时走整体重建 (该卖的照卖), 且只把最新一笔记成已跟随。

    只有 ZH3636516 这类 show.json 给 holdings 的组合会走这条路。
    """
    _patch_account(monkeypatch, cash=100_000.0, positions={
        "300467.SZ": {"qty": 17200, "avg_cost": 28.86, "available_qty": 17200,
                      "lots": [{"date": "2026-11-20", "qty": 17200}], "name": "迅游科技"},
    })
    _patch_prices(monkeypatch, {"300467.SZ": 28.08, "000819.SZ": 14.08, "601188.SH": 4.61})

    show = {
        "symbol": CUBE,
        "name": "龙归一",
        "last_rb_id": 300,
        "last_success_rebalancing": {
            "id": 300,
            "holdings": [
                {"stock_symbol": "SZ000819", "stock_name": "岳阳兴长", "weight": 50.32},
                {"stock_symbol": "SH601188", "stock_name": "龙江交通", "weight": 2.03},
            ],
        },
        "last_rebalancing": None,
        "view_rebalancing": None,
    }
    svc = XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, CUBE, _target())
    client = _fake_client(show, {300: _origin(300, [], 200), 200: _origin(200, [], 100),
                              100: _origin(100, [], None)})

    out = svc.sync_target(_target(), client=client, prices={})

    assert out["status"] == "ok", out["message"]
    sold = {str(o["symbol"]).upper() for o in out["orders"] if o.get("side") == "sell"}
    assert "300467.SZ" in sold, f"有完整持仓时不在组合里的票要卖掉: {out['orders']}"
    assert store.is_applied(tmp_path, CUBE, 300) is True