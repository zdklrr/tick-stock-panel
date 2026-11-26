"""雪球跟单: 组合「当天完整持仓」的取数与展示 (v0.3.79, 用户 m44475)。

用户原文:
  「1，我看雪球上的持仓历史中的变更，以及目前他的持仓跟我们项目中的雪球
   跟随的不一样，，模拟盘中用雪球跟随的持仓跟雪球上跟随的人的组合有的不一样。
   2，我觉得项目总的雪球持仓显示的还不够详细，应该还要有当天的持仓股，我看
   木反玄的龙归一组合有好几个股，但是雪球跟随总只显示一个，完善一下」

根因: `show.json` 对 5 个目标里的 4 个把 `last_rebalancing` /
`last_success_rebalancing` / `view_rebalancing` 整段返回 null, 于是持仓恒空
(`holdings_source="none"`), 只能走增量跟单 —— 永远无法整体对齐, 模拟盘会一直
留着组合里早就清掉的票。

实测发现: 用户扫码登录后 (`cookie` 含 `xq_is_login`),
`/cubes/rebalancing/current.json` 从「恒 400 error_code 10022」变成 200, 且
**`last_rb.holdings` 就是完整当日持仓**, 还带 `stock_name` / `weight` /
`segment_name`(行业)。

这里不联网: `_get` 被替换成按 path 返回固定 JSON 的假函数。
"""

from __future__ import annotations

from app.custom.xueqiu_follow import routes, store
from app.custom.xueqiu_follow.client import XueqiuClient


def _client(show, current=None, origin=None):
    """假客户端: show.json / current.json / show_origin.json 各自返回固定 JSON。"""
    client = XueqiuClient()
    client._booted = True
    seen: list[str] = []

    def fake_get(path: str, **_kw):
        seen.append(path)
        if "current.json" in path:
            return current if current is not None else {}
        if "show_origin.json" in path:
            return origin if origin is not None else {}
        if "show.json" in path:
            return show
        return {}

    client._get = fake_get  # type: ignore[assignment]
    client.seen = seen  # type: ignore[attr-defined]
    client.pending_rebalances = lambda *a, **k: []  # type: ignore[attr-defined]
    return client


def _show_null_holdings(symbol="ZH3498358", rb_id=243316930):
    """雪球真实形状: 三个 rebalancing 字段全 null, 只有 last_rb_id。"""
    return {
        "symbol": symbol,
        "name": "无问西东",
        "last_rb_id": rb_id,
        "last_success_rebalancing": None,
        "last_rebalancing": None,
        "view_rebalancing": None,
    }


def _current(rb_id, rows, *, key="last_success_rb", status="success"):
    return {
        key: {
            "id": rb_id,
            "status": status,
            "created_at": 1795497126361,
            "cash": 1.19,
            "holdings": rows,
            "rebalancing_histories": [],
        }
    }


def _row(symbol, name, weight, segment=None):
    return {
        "stock_symbol": symbol,
        "stock_name": name,
        "weight": weight,
        "segment_name": segment,
    }


# ---------------- cube_current ----------------

def test_cube_current_returns_full_holdings_with_industry():
    """current.json 的 holdings 是完整持仓, 并且带行业名。"""
    c = _client(
        _show_null_holdings(),
        _current(243316930, [
            _row("SH600410", "华胜天成", 0.96, "计算机"),
            _row("SH511880", "银华日利ETF", 0.85, "ETF"),
            _row("SZ002771", "真视通", 1.03, "计算机"),
        ]),
    )
    out = c.cube_current("ZH3498358")
    assert out["rb_id"] == 243316930
    assert [h["symbol"] for h in out["holdings"]] == ["600410.SH", "511880.SH", "002771.SZ"]
    assert out["holdings"][0]["name"] == "华胜天成"
    assert out["holdings"][0]["industry"] == "计算机"
    assert out["holdings_source"] == "current:last_success_rb"


def test_cube_current_falls_back_to_last_rb_when_no_success():
    """`last_success_rb` 没持仓时退回 `last_rb` (实测 ZH3636516 最新一笔 status=failed 但有 3 条)。"""
    payload = {
        "last_rb": {
            "id": 243334642,
            "status": "failed",
            "holdings": [
                _row("SZ001219", "青岛食品", 28.52, "食品饮料"),
                _row("SH603030", "全筑股份", 53.11, "建筑装饰"),
                _row("SH603324", "盛剑科技", 15.0, "环保"),
            ],
        },
        "last_success_rb": {"id": 243334641, "status": "success", "holdings": []},
    }
    c = _client(_show_null_holdings("ZH3636516", 243334641), payload)
    out = c.cube_current("ZH3636516")
    assert out["rb_id"] == 243334642
    assert len(out["holdings"]) == 3
    assert out["holdings_source"] == "current:last_rb"


def test_cube_current_empty_when_no_holdings_anywhere():
    c = _client(_show_null_holdings(), {"last_rb": {"id": 1, "holdings": []}})
    out = c.cube_current("ZH3498358")
    assert out["holdings"] == []
    assert out["holdings_source"] == "none"


# ---------------- cube_detail 接线 ----------------

def test_cube_detail_uses_current_holdings_when_show_is_null():
    """show.json 不给持仓时, cube_detail 必须用 current.json 的完整持仓。"""
    c = _client(
        _show_null_holdings(),
        _current(243316930, [
            _row("SH600410", "华胜天成", 0.96),
            _row("SZ002771", "真视通", 1.03),
        ]),
    )
    d = c.cube_detail("ZH3498358")
    assert len(d["holdings"]) == 2
    assert d["holdings_source"].startswith("current")
    # 锚点必须与持仓同源, 否则 pending_rebalances 会把已体现在持仓里的变动再跟一遍
    assert d["last_rb_id"] == 243316930
    assert any("current.json" in p for p in c.seen)


def test_cube_detail_prefers_show_holdings_and_skips_current():
    """show.json 有持仓时不该再去打 current.json (省一次限流很紧的请求)。"""
    show = {
        "symbol": "ZH3636516",
        "name": "龙归一",
        "last_rb_id": 243334641,
        "last_success_rebalancing": {
            "id": 243334641,
            "created_at": 1795497126361,
            "holdings": [_row("SZ001219", "青岛食品", 28.52)],
        },
        "last_rebalancing": None,
    }
    c = _client(show, _current(243334641, [_row("SZ001219", "青岛食品", 28.52)]))
    d = c.cube_detail("ZH3636516")
    assert d["holdings_source"] == "show"
    assert not any("current.json" in p for p in c.seen)


def test_cube_detail_degrades_to_none_when_current_also_empty():
    """两条路都拿不到 → 保持 v0.3.77 的增量跟单 (source=none), 不能崩。"""
    c = _client(_show_null_holdings(), {})
    d = c.cube_detail("ZH3498358")
    assert d["holdings"] == []
    assert d["holdings_source"] == "none"


def test_cube_detail_never_crawls_long_chain():
    """v0.3.77 的铁律: 绝不沿调仓链回溯 (实测 200 步 362 秒)。"""
    c = _client(_show_null_holdings(), {})
    c.cube_detail("ZH3498358")
    assert not any("show_origin.json" in p for p in c.seen)


# ---------------- sync_target 落盘持仓快照 ----------------

def _target(account="acc_x", **kw):
    base = {
        "id": "ZH3498358",
        "cube_symbol": "ZH3498358",
        "cube_name": "无问西东",
        "user_name": "炼气期四层",
        "account": account,
        "enabled": True,
        "dry_run": True,
        "order_type": "market",
        "min_order_value": 2000.0,
        "cash_reserve_pct": 2.0,
    }
    base.update(kw)
    return base


def test_sync_target_saves_holdings_snapshot(tmp_path, monkeypatch):
    """「跟一次」之后, target 上必须留下组合当天完整持仓, 界面才有东西可显示。"""
    from app.strategy import paper

    acc_id = paper.create_account(tmp_path, 1_000_000.0, name="snap")["id"]
    target = _target(account=acc_id)
    store.save_target(tmp_path, "ZH3498358", target)

    c = _client(
        _show_null_holdings(),
        _current(243316930, [
            _row("SH600410", "华胜天成", 0.96, "计算机"),
            _row("SZ002771", "真视通", 1.03, "计算机"),
        ]),
    )
    svc = routes.XueqiuFollowService(tmp_path)
    monkeypatch.setattr(svc, "_snapshot", lambda: {})
    monkeypatch.setattr(svc, "_fallback_price", lambda sym: 0.0)

    svc.sync_target(store.get_target(tmp_path, "ZH3498358"), client=c, prices={})

    saved = store.get_target(tmp_path, "ZH3498358")
    snap = saved.get("last_holdings") or []
    assert [h["symbol"] for h in snap] == ["600410.SH", "002771.SZ"]
    assert snap[0]["name"] == "华胜天成"
    assert snap[0]["industry"] == "计算机"
    assert saved.get("last_holdings_source", "").startswith("current")
    assert saved.get("last_holdings_at")


def test_sync_target_keeps_snapshot_when_no_orders(tmp_path, monkeypatch):
    """「无需要调整的持仓」也要留下持仓快照 —— 用户抱怨的正是「跟单记录空的、
    也不知道组合到底持了什么」。"""
    from app.strategy import paper

    acc_id = paper.create_account(tmp_path, 1_000_000.0, name="snap2")["id"]
    store.save_target(tmp_path, "ZH3498358", _target(account=acc_id))

    c = _client(_show_null_holdings(), _current(243316930, []))
    svc = routes.XueqiuFollowService(tmp_path)
    monkeypatch.setattr(svc, "_snapshot", lambda: {})
    monkeypatch.setattr(svc, "_fallback_price", lambda sym: 0.0)

    # 第一轮: 有持仓 → 落快照
    c2 = _client(
        _show_null_holdings(),
        _current(243316930, [_row("SH600410", "华胜天成", 0.96)]),
    )
    svc.sync_target(store.get_target(tmp_path, "ZH3498358"), client=c2, prices={})
    first = store.get_target(tmp_path, "ZH3498358").get("last_holdings") or []
    assert len(first) == 1

    # 第二轮: 雪球又不给持仓 → 上一份快照必须原样保留 (不能被清空)
    svc2 = routes.XueqiuFollowService(tmp_path)
    monkeypatch.setattr(svc2, "_snapshot", lambda: {})
    monkeypatch.setattr(svc2, "_fallback_price", lambda sym: 0.0)
    store.clear_applied(tmp_path, "ZH3498358")
    svc2.sync_target(store.get_target(tmp_path, "ZH3498358"), client=c, prices={})
    second = store.get_target(tmp_path, "ZH3498358").get("last_holdings") or []
    assert len(second) == 1, "空持仓不能覆盖上一份快照"
