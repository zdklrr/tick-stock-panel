"""雪球跟单: 用户 m40929 两个 bug 的回归用例 (v0.3.69)。

用户原文:
  「2问题，1，我点了跟一次，exe，nas上都不显示股票名称，需要检查一下。
   2，我删除了一个跟随之后，重新建一个同样的，提示无新调仓，然而跟单记录里
   已经什么都没有了，也需要修复。」

bug 1 (无股票名称) 的根因有两层:
  a. `client.cube_detail()` 只读 `last_success_rebalancing.holdings` /
     `last_rebalancing.holdings`, 而雪球对一部分组合把这两个字段整个返回
     **null** (实测 ZH3259672 果上随缘20cm / ZH3498358 无问西东), 于是持仓恒空
     → 算出 0 笔 → 界面连名称都没有;
  b. `routes.sync_target()` 在持仓为空时仍然 `mark_applied(rb_id)`, 于是这次
     「什么都没做」的调仓被记成「已跟随」, 之后就永远返回「无新调仓」。

bug 2 (删了重建仍提示无新调仓) 的根因:
  `applied.json` 的指纹 key 就是 target id, 而 target id 就是组合代码 —— 删掉
  目标时指纹没清, 重新建同一个组合时首次「跟一次」直接被指纹挡住, 新目标又
  没有 last_orders, 界面就成了「跟单记录空白 + 无新调仓」。

这里不联网: `_get` 被替换成返回固定 JSON 的假函数。
"""

from __future__ import annotations

import pytest

from app.custom.xueqiu_follow import routes, store
from app.custom.xueqiu_follow.client import XueqiuClient


# ---------------- 假雪球客户端 ----------------


def _fake_client(show_payload, origin_payload=None):
    """造一个不联网的 XueqiuClient: 按 path 返回固定 JSON。"""
    client = XueqiuClient()
    client._booted = True  # 跳过首页预热
    seen: list[str] = []

    def fake_get(path: str, **_kw):
        seen.append(path)
        if "show.json" in path:
            return show_payload
        if "show_origin.json" in path:
            if origin_payload is None:
                raise AssertionError(f"不该请求调仓明细: {path}")
            return origin_payload
        return {}

    client._get = fake_get  # type: ignore[assignment]
    client.seen = seen  # type: ignore[attr-defined]

    def fake_pending(anchor_rb_id, applied_ids=(), *, max_depth: int = 20):
        """v0.3.77: 同步路径改成「先查未跟随的调仓链」, 假客户端也要提供这个入口。"""
        done = {str(x) for x in (applied_ids or ()) if str(x).strip()}
        out: list[dict] = []
        cur = str(anchor_rb_id or "")
        depth = 0
        while cur and depth < max_depth and cur not in done:
            reb = client.cube_rebalance(cur)
            out.append(reb)
            nxt = str(reb.get("prev_rb_id") or "")
            cur = nxt if nxt and nxt != cur else None
            depth += 1
        out.reverse()
        return out

    client.pending_rebalances = fake_pending  # type: ignore[attr-defined]
    return client


def _show_without_holdings(rb_id: int = 243103774, name: str = "果上随缘20cm") -> dict:
    """雪球真实形状: 两个 rebalancing 字段都是 null, 只有 last_rb_id。"""
    return {
        "symbol": "ZH3259672",
        "name": name,
        "last_rb_id": rb_id,
        "last_success_rebalancing": None,
        "last_rebalancing": None,
        "view_rebalancing": None,
    }


def _rebalance(rb_id: int, trades: list[dict]) -> dict:
    return {"rebalancing": {"id": rb_id, "status": "success", "rebalancing_histories": trades}}


# ---------------- bug 1a: cube_detail 从调仓明细反推 holdings ----------------


def test_cube_detail_does_not_crawl_chain_when_holdings_missing():
    """v0.3.77 (用户 m43490): 详情没给持仓时**不再回溯调仓链**。

    实测 ZH3259672 / ZH3498358 的链深 200+ 步仍未到根 (逐步 sleep 1.4s 要 362 秒),
    放在同步路径里必然超时。改成让上层 `sync_target` 走 `pending_rebalances`
    增量跟单: 只按本次变动的票下差量单, 没提到的票一律不动。
    """
    client = _fake_client(
        _show_without_holdings(),
        _rebalance(243103774, [
            # 单笔 histories 只列「本次变动」的票, 拿它当持仓会误清仓
            {"stock_symbol": "SZ002771", "stock_name": "真视通",
             "prev_weight": None, "target_weight": 1.0},
        ]),
    )
    detail = client.cube_detail("ZH3259672")

    assert detail["holdings"] == []
    assert detail["holdings_source"] == "none"
    # 关键: 一次 show_origin 都不该请求 (长链回溯已被移除)
    assert not any("show_origin" in p for p in client.seen)


def test_cube_detail_empty_when_show_gives_no_holdings():
    """详情三键全 null → 持仓为空, source 标成 none (上层据此走增量跟单)。"""
    client = _fake_client(
        _show_without_holdings(),
        _rebalance(1, [
            {"stock_symbol": "SZ000001", "stock_name": "平安银行",
             "prev_weight": 5.0, "target_weight": 0.0},
        ]),
    )
    detail = client.cube_detail("ZH3259672")
    assert detail["holdings"] == []
    assert detail["holdings_source"] == "none"


def test_cube_detail_prefers_show_holdings_and_never_calls_rebalance():
    """组合详情自己给了持仓就用它, 不额外请求 (省一次雪球调用)。"""
    client = _fake_client({
        "symbol": "ZH3636516",
        "name": "龙归一",
        "last_rb_id": 243107227,
        "last_success_rebalancing": {
            "id": 243107227,
            "holdings": [
                {"stock_symbol": "SZ002242", "stock_name": "九阳股份", "weight": 55.51},
                {"stock_symbol": "SZ002685", "stock_name": "华东重机", "weight": 44.49},
            ],
        },
        "last_rebalancing": None,
    })
    detail = client.cube_detail("ZH3636516")

    assert detail["holdings_source"] == "show"
    assert [h["name"] for h in detail["holdings"]] == ["九阳股份", "华东重机"]
    assert not any("show_origin" in p for p in client.seen)


def test_cube_detail_empty_when_show_gives_no_holdings_2():
    """保留一例锁住「三键全 null 时 holdings 为空」这个契约。"""
    client = _fake_client(_show_without_holdings())
    detail = client.cube_detail("ZH3259672")
    assert detail["holdings"] == []
    assert detail["holdings_source"] == "none"


# ---------------- bug 1b: 持仓为空不许记成「已跟随」 ----------------


def _target(**kw) -> dict:
    base = {
        "id": "ZH3259672",
        "cube_symbol": "ZH3259672",
        "cube_name": "果上随缘20cm",
        "user_name": "炼气期四层",
        "account": "acc_test",
        "order_type": "market",
        "min_order_value": 2000.0,
        "cash_reserve_pct": 2.0,
    }
    base.update(kw)
    return base


def test_sync_target_without_holdings_does_not_mark_applied(tmp_path, monkeypatch):
    """读不到持仓时只报错, 绝不能把 rb_id 记成已跟随 (否则永远无新调仓)。"""
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": 1_000_000.0, "initial_cash": 1_000_000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: {})

    svc = routes.XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, "ZH3259672", _target())

    # show 的 holdings 为 null, 且调仓明细里也没有可用持仓
    client = _fake_client(_show_without_holdings(), _rebalance(243103774, []))
    out = svc.sync_target(_target(), client=client, prices={})

    assert out["status"] == "error"
    assert "读不到组合持仓" in out["message"]
    assert out["orders"] == []
    # 关键断言: 指纹没写
    assert store.is_applied(tmp_path, "ZH3259672", 243103774) is False
    assert store.load_applied(tmp_path) == {}


# ---------------- bug 1 端到端: 反推出来的持仓要带名称下单 ----------------

def test_sync_target_treats_full_liquidation_as_empty_holding(tmp_path, monkeypatch):
    """v0.3.75 (用户 m42673 现场): 组合把唯一持仓清掉 (target_weight 全 0)
    是「主动清仓」, 不是「读不到持仓」—— 必须照常走完并记指纹, 而不是永远报错。

    实测样本: ZH3259672 调仓 243207234 只有一笔
    300324.SZ 旋极信息 prev_weight=99.0 -> target_weight=0.0。
    """
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": 1_000_000.0, "initial_cash": 1_000_000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: {})

    svc = routes.XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, "ZH3259672", _target())
    client = _fake_client(
        _show_without_holdings(243207234),
        _rebalance(243207234, [
            {"stock_symbol": "SZ300324", "stock_name": "旋极信息",
             "prev_weight": 99.0, "target_weight": 0.0, "price": 4.16},
        ]),
    )
    out = svc.sync_target(_target(), client=client, prices={})

    assert out["status"] == "ok", out["message"]
    assert "读不到组合持仓" not in out["message"]
    # 空仓账户没什么可卖, 就是 0 笔, 但这一次调仓要记成已跟过
    assert out["orders"] == []
    assert store.is_applied(tmp_path, "ZH3259672", 243207234) is True


def test_sync_target_liquidation_sells_existing_position(tmp_path, monkeypatch):
    """反过来的那一半: 账户里真的有这只票时, 清仓调仓要产生卖出单。"""
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": 100_000.0, "initial_cash": 1_000_000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: {
        "300324.SZ": {"symbol": "300324.SZ", "name": "旋极信息", "qty": 100000,
                      "available_qty": 100000, "avg_cost": 4.5},
    })

    svc = routes.XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, "ZH3259672", _target())
    client = _fake_client(
        _show_without_holdings(243207234),
        _rebalance(243207234, [
            {"stock_symbol": "SZ300324", "stock_name": "旋极信息",
             "prev_weight": 99.0, "target_weight": 0.0, "price": 4.16},
        ]),
    )
    out = svc.sync_target(_target(), client=client, prices={"300324.SZ": 4.16})

    assert out["status"] == "ok", out["message"]
    sells = [o for o in out["orders"] if o.get("side") == "sell"]
    assert sells, out["orders"]
    assert sells[0]["symbol"] == "300324.SZ"
    assert sells[0]["qty"] == 100000
    assert store.is_applied(tmp_path, "ZH3259672", 243207234) is True



def test_sync_target_uses_rebalance_holdings_and_keeps_names(tmp_path, monkeypatch):
    """持仓从调仓明细反推时, 计划里的股票名称与金额照样要有。"""
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": 1_000_000.0, "initial_cash": 1_000_000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: {})

    svc = routes.XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, "ZH3259672", _target(cube_name="果上随缘20cm"))
    client = _fake_client(
        _show_without_holdings(),
        _rebalance(243103774, [
            {"stock_symbol": "SZ300324", "stock_name": "旋极信息",
             "prev_weight": None, "target_weight": 100.0},
        ]),
    )
    out = svc.sync_target(_target(), client=client, prices={"300324.SZ": 4.43})

    assert out["status"] == "ok", out["message"]
    assert len(out["orders"]) == 1
    order = out["orders"][0]
    assert order["symbol"] == "300324.SZ"
    assert order["name"] == "旋极信息"
    assert order["side"] == "buy"
    assert order["amount"] == pytest.approx(order["qty"] * 4.43, rel=1e-6)
    # 这次真下了单, 指纹该记
    assert store.is_applied(tmp_path, "ZH3259672", 243103774) is True


# ---------------- bug 2: 删目标必须连带清指纹 ----------------


def test_delete_target_clears_applied_fingerprint(tmp_path):
    store.save_target(tmp_path, "ZH3259672", _target())
    store.mark_applied(tmp_path, "ZH3259672", 243103774, summary={"orders": 1})
    assert store.is_applied(tmp_path, "ZH3259672", 243103774) is True

    assert store.delete_target(tmp_path, "ZH3259672") is True

    # 目标没了, 指纹也必须一起没 —— 否则重建同一组合会一直「无新调仓」
    assert store.load_applied(tmp_path) == {}
    assert store.is_applied(tmp_path, "ZH3259672", 243103774) is False


def test_recreate_same_target_after_delete_syncs_again(tmp_path, monkeypatch):
    """用户实际操作: 删掉 → 重建同一个组合 → 再跟一次, 必须真的执行。"""
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": 1_000_000.0, "initial_cash": 1_000_000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: {})

    svc = routes.XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, "ZH3259672", _target())
    first = _fake_client(
        _show_without_holdings(),
        _rebalance(243103774, [
            {"stock_symbol": "SZ300324", "stock_name": "旋极信息", "target_weight": 100.0},
        ]),
    )
    out1 = svc.sync_target(_target(), client=first, prices={"300324.SZ": 4.43})
    assert out1["status"] == "ok"
    assert store.is_applied(tmp_path, "ZH3259672", 243103774) is True

    # 用户删了它, 又建了一个一模一样的
    store.delete_target(tmp_path, "ZH3259672")
    store.save_target(tmp_path, "ZH3259672", _target())

    second = _fake_client(
        _show_without_holdings(),
        _rebalance(243103774, [
            {"stock_symbol": "SZ300324", "stock_name": "旋极信息", "target_weight": 100.0},
        ]),
    )
    out2 = svc.sync_target(_target(), client=second, prices={"300324.SZ": 4.43})

    assert out2["status"] == "ok", out2["message"]
    assert "无新调仓" not in out2["message"]
    assert out2["orders"], "重建后第一次跟随必须真的算出订单"


def test_clear_applied_is_idempotent(tmp_path):
    store.mark_applied(tmp_path, "ZH1", 111)
    assert store.clear_applied(tmp_path, "ZH1") is True
    assert store.clear_applied(tmp_path, "ZH1") is False
    # 清一个不影响别的目标
    store.mark_applied(tmp_path, "ZH2", 222)
    assert store.clear_applied(tmp_path, "ZH1") is False
    assert store.is_applied(tmp_path, "ZH2", 222) is True


# ---------------- 历史记录也必须有名称 ----------------


class _FakeRepo:
    """只实现 get_name_map 的最小仓库替身。"""

    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = mapping
        self.asked: list[list[str]] = []

    def get_name_map(self, symbols=None):
        self.asked.append(list(symbols or []))
        if symbols is None:
            return dict(self.mapping)
        return {s: n for s, n in self.mapping.items() if s in set(symbols)}


def test_status_backfills_names_and_amount_for_old_records(tmp_path):
    """0.3.68 及以前写下的 last_orders 只有代码, status 返回时要补名称与金额。"""
    repo = _FakeRepo({"300324.SZ": "旋极信息", "002242.SZ": "九阳股份"})
    svc = routes.XueqiuFollowService(tmp_path, repo=repo)
    store.save_target(tmp_path, "ZH3259672", _target())
    # 模拟旧版本落盘的历史记录: 没有 name / amount
    store.save_target(tmp_path, "ZH3259672", {
        "last_orders": [
            {"symbol": "300324.SZ", "side": "buy", "qty": 221200, "price": 4.43, "weight": 99.02},
            {"symbol": "002242.SZ", "side": "buy", "qty": 17700, "price": 31.21, "weight": 55.51},
        ],
    })

    out = svc.status()
    rows = out["targets"][0]["last_orders"]
    assert [r["name"] for r in rows] == ["旋极信息", "九阳股份"]
    assert rows[0]["amount"] == pytest.approx(221200 * 4.43, rel=1e-6)
    # 磁盘上的历史记录保持原样, 补名称只作用于返回值
    raw = store.get_target(tmp_path, "ZH3259672")["last_orders"]
    assert all(r.get("name") is None for r in raw)


def test_status_keeps_existing_name_and_amount(tmp_path):
    """已经带 name/amount 的记录不能被覆盖。"""
    repo = _FakeRepo({"300324.SZ": "维表里的名字"})
    svc = routes.XueqiuFollowService(tmp_path, repo=repo)
    store.save_target(tmp_path, "ZH3259672", _target())
    store.save_target(tmp_path, "ZH3259672", {
        "last_orders": [
            {"symbol": "300324.SZ", "side": "buy", "qty": 100,
             "price": 4.0, "name": "雪球给的名字", "amount": 999.0},
        ],
    })
    rows = svc.status()["targets"][0]["last_orders"]
    assert rows[0]["name"] == "雪球给的名字"
    assert rows[0]["amount"] == pytest.approx(999.0)


def test_sync_target_fills_missing_name_from_repo(tmp_path, monkeypatch):
    """雪球调仓明细的 stock_name 是 null 时, 用本地维表补名称。"""
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": 1_000_000.0, "initial_cash": 1_000_000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: {})
    repo = _FakeRepo({"300324.SZ": "旋极信息"})

    svc = routes.XueqiuFollowService(tmp_path, repo=repo)
    store.save_target(tmp_path, "ZH3259672", _target())
    client = _fake_client(
        _show_without_holdings(),
        _rebalance(243103774, [
            # 关键: stock_name 为 null
            {"stock_symbol": "SZ300324", "stock_name": None, "target_weight": 100.0},
        ]),
    )
    out = svc.sync_target(_target(), client=client, prices={"300324.SZ": 4.43})

    assert out["status"] == "ok", out["message"]
    assert out["orders"][0]["name"] == "旋极信息"
    assert out["orders"][0]["amount"] == pytest.approx(out["orders"][0]["qty"] * 4.43, rel=1e-6)


# ---------------- 升级迁移: 清掉旧版本「0 笔也算已跟随」的指纹 ----------------


def test_migration_clears_zero_order_fingerprints(tmp_path):
    """0.3.68 及以前把「0 笔」也记成已跟随, 升级时必须清掉 (用户 m40929 第二条)。"""
    # 旧版本留下的坏指纹: 这次调仓一笔都没算出来
    store.mark_applied(tmp_path, "ZH3259672", 243103774,
                       summary={"rb_id": "243103774", "orders": 0, "dry_run": True})
    # 真的下过单的指纹: 不能清
    store.mark_applied(tmp_path, "ZH3636516", 243107227,
                       summary={"rb_id": "243107227", "orders": 2, "dry_run": False})

    cleared = store.migrate_zero_order_applied(tmp_path)

    assert cleared == 1
    assert store.is_applied(tmp_path, "ZH3259672", 243103774) is False
    assert store.is_applied(tmp_path, "ZH3636516", 243107227) is True


def test_migration_runs_only_once(tmp_path):
    """迁移只跑一次, 否则每次重启都清, 有效的空跑记录永远留不住。"""
    store.mark_applied(tmp_path, "ZH3259672", 111, summary={"orders": 0})
    assert store.migrate_zero_order_applied(tmp_path) == 1
    # 迁移之后再产生的空跑记录属于新版本, 不能再被清
    store.mark_applied(tmp_path, "ZH3259672", 222, summary={"orders": 0})
    assert store.migrate_zero_order_applied(tmp_path) == 0
    assert store.is_applied(tmp_path, "ZH3259672", 222) is True


def test_migration_tolerates_missing_applied_file(tmp_path):
    assert store.migrate_zero_order_applied(tmp_path) == 0


# ---------------- 收盘后本地缺当日K线时, 用雪球调仓价兜底 ----------------
# 用户 m40929 实测复现: 夜里点「跟一次」, 本地日线还没有当天 K 线 →
# `_fallback_price` 返回 0 → plan_orders 算 0 笔 → 界面「无需要调整的持仓」+
# 「部分标的未下单: xxx 无最新价」, 看起来就是「跟了但什么都没发生」。


def test_sync_target_uses_rebalance_trade_price_when_local_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": 1_000_000.0, "initial_cash": 1_000_000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: {})
    monkeypatch.setattr(routes.XueqiuFollowService, "_fallback_price", lambda self, sym: 0.0)

    svc = routes.XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, "ZH3259672", _target())
    client = _fake_client(
        _show_without_holdings(),
        _rebalance(243103774, [
            {"stock_symbol": "SZ300324", "stock_name": "旋极信息",
             "prev_weight": None, "target_weight": 48.97, "price": 7.83},
        ]),
    )
    # 快照为空 (收盘后本地没有当天价), 只能靠调仓明细里的成交价
    out = svc.sync_target(_target(), client=client, prices={})

    assert out["status"] == "ok", out["message"]
    assert out["orders"], "有调仓价兜底就该真的算出订单"
    order = out["orders"][0]
    assert order["symbol"] == "300324.SZ"
    assert order["name"] == "旋极信息"
    assert order["price"] == pytest.approx(7.83)
    assert order["amount"] == pytest.approx(order["qty"] * 7.83, rel=1e-6)


def test_sync_target_zero_orders_with_warning_does_not_mark_applied(tmp_path, monkeypatch):
    """一笔没下成是数据问题, 不能记成已跟随 —— 否则这次调仓永远补不上。"""
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": 1_000_000.0, "initial_cash": 1_000_000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: {})
    monkeypatch.setattr(routes.XueqiuFollowService, "_fallback_price", lambda self, sym: 0.0)

    svc = routes.XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, "ZH3259672", _target())
    client = _fake_client(
        _show_without_holdings(),
        _rebalance(243103774, [
            # 调仓明细里连成交价都没有 → 无论如何算不出价格
            {"stock_symbol": "SZ300324", "stock_name": "旋极信息", "target_weight": 48.97},
        ]),
    )
    out = svc.sync_target(_target(), client=client, prices={})

    assert out["status"] == "error", out["message"]
    assert "无最新价" in out["message"]
    assert out["orders"] == []
    # 关键: 指纹没写, 下次补上数据还能再跟
    assert store.is_applied(tmp_path, "ZH3259672", 243103774) is False
    assert store.load_applied(tmp_path) == {}


# ---------------- 本地日线往前翻最近交易日 (v0.3.70 补充) ----------------
# 夜里/周末/节假日, 「今天」没有 K 线, 但昨天的收盘价完全够用 —— 原来只查今天
# 就放弃, 界面上留一句「XXX 无最新价」, 用户以为跟单坏了。


def test_fallback_price_walks_back_to_last_trading_day(tmp_path, monkeypatch):
    from datetime import date, timedelta

    import app.market_time as market_time
    import app.strategy.paper as paper_mod

    today = date(2026, 11, 20)
    monkeypatch.setattr(market_time, "cn_today", lambda: today)

    seen: list[str] = []
    yesterday = (today - timedelta(days=1)).isoformat()

    def fake_read(_data_dir, symbol, _kind, day):
        seen.append(day)
        # 今天这根没有, 昨天有 —— 现实里收盘后/周末就是这样
        if day == yesterday and symbol == "002242.SZ":
            return {"close": 10.25}
        return None

    monkeypatch.setattr(paper_mod, "read_daily_bar", fake_read)

    svc = routes.XueqiuFollowService(tmp_path)
    assert svc._fallback_price("002242.SZ") == pytest.approx(10.25)
    assert today.isoformat() in seen, "必须先试今天"
    assert yesterday in seen, "今天没有就该往前翻"


def test_fallback_price_returns_zero_when_no_recent_bar(tmp_path, monkeypatch):
    import app.strategy.paper as paper_mod

    monkeypatch.setattr(paper_mod, "read_daily_bar", lambda *a, **k: None)
    svc = routes.XueqiuFollowService(tmp_path)
    # v0.3.76: 本地两张表都没有时会去打腾讯免费日K —— 这里要屏蔽掉，
    # 否则测试依赖外网（本机通、CI 不通就会飘）。
    monkeypatch.setattr(svc, "_remote_price", lambda _sym: 0.0)
    assert svc._fallback_price("002242.SZ") == 0.0


def test_fallback_price_lookback_is_bounded(tmp_path, monkeypatch):
    """不能无限往前翻 (新股/退市票会把整个日线目录扫一遍)。"""
    import app.market_time as market_time
    import app.strategy.paper as paper_mod

    monkeypatch.setattr(market_time, "cn_today", lambda: __import__("datetime").date(2026, 11, 20))
    probes: list[str] = []

    def fake_read(_data_dir, _symbol, _kind, day):
        probes.append(day)
        return None

    monkeypatch.setattr(paper_mod, "read_daily_bar", fake_read)
    svc = routes.XueqiuFollowService(tmp_path)
    monkeypatch.setattr(svc, "_remote_price", lambda _sym: 0.0)
    assert svc._fallback_price("002242.SZ") == 0.0
    # stock + etf 两张表各翻 _FALLBACK_LOOKBACK_DAYS 天（v0.3.76 起两种 kind）
    assert len(probes) == routes.XueqiuFollowService._FALLBACK_LOOKBACK_DAYS * len(
        routes.XueqiuFollowService._FALLBACK_KINDS)


# ---------------- v0.3.72: 世代指纹 + 实时快照入口 (用户 m41668) ----------------
# 用户原文:
#   「1，我看本地的是有，但是nas上的我之前删除了跟随，然后重建了一样的，怎么还没
#    显示跟随的股票，只显示无新调仓 (已跟随到 …)” 没有跟单记录 排查一下。」
# 现场: 923 上 applied.json 的指纹还在 (mtime 停在同步时刻, 说明 clear_applied
# 根本没被调用), 而 targets/ZH3636516.json 是全新的 (412B, last_orders=[]) ——
# 老版「删目标清指纹」只堵住了「用本进程删」这一条路。改成世代指纹后, 无论
# 谁删的、指纹有没有清, 只要目标重建过 (created_at 变了) 就必然重新跟。


def test_ensure_created_at_is_unique_across_generations(tmp_path):
    """同一秒内删了再建, 两世也必须拿到不同的出生标记。"""
    store.save_target(tmp_path, "ZH3636516", _target())
    born1 = store.ensure_created_at(tmp_path, "ZH3636516")
    assert born1

    store.delete_target(tmp_path, "ZH3636516")
    store.save_target(tmp_path, "ZH3636516", _target())
    born2 = store.ensure_created_at(tmp_path, "ZH3636516")

    assert born2 != born1, "同一秒重建也必须换一个世代标记"


def test_ensure_created_at_is_stable_within_one_generation(tmp_path):
    store.save_target(tmp_path, "ZH3636516", _target())
    assert store.ensure_created_at(tmp_path, "ZH3636516") == store.ensure_created_at(tmp_path, "ZH3636516")


def test_is_applied_rejects_fingerprint_of_another_generation(tmp_path):
    store.save_target(tmp_path, "ZH3636516", _target())
    born = store.ensure_created_at(tmp_path, "ZH3636516")
    store.mark_applied(tmp_path, "ZH3636516", 243107227, summary={"orders": 2}, born=born)
    assert store.is_applied(tmp_path, "ZH3636516", 243107227, born=born) is True
    # 换成别的一世: 同一串 rb_id 也不算「已跟随」
    assert store.is_applied(tmp_path, "ZH3636516", 243107227, born="2026-11-20T09:00:00+0800-abcdef") is False


def test_is_applied_rejects_legacy_fingerprint_without_born(tmp_path):
    """0.3.71 及以前没记 born 的指纹: 无法证明属于这一世, 强制重新评估一次。"""
    store.save_target(tmp_path, "ZH3636516", _target())
    store.mark_applied(tmp_path, "ZH3636516", 243107227, summary={"orders": 2})  # 无 born
    born = store.ensure_created_at(tmp_path, "ZH3636516")
    assert store.is_applied(tmp_path, "ZH3636516", 243107227, born=born) is False
    # 不传 born 的老调用方式仍向后兼容
    assert store.is_applied(tmp_path, "ZH3636516", 243107227) is True


def test_recreate_without_clear_applied_still_syncs(tmp_path, monkeypatch):
    """指纹没被清也要能跟 —— NAS 现场就是这个 (清指纹那条路根本没跑到)。"""
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": 1_000_000.0, "initial_cash": 1_000_000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: {})

    svc = routes.XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, "ZH3259672", _target())
    first = _fake_client(
        _show_without_holdings(),
        _rebalance(243103774, [
            {"stock_symbol": "SZ300324", "stock_name": "旋极信息", "target_weight": 100.0},
        ]),
    )
    out1 = svc.sync_target(store.get_target(tmp_path, "ZH3259672"), client=first,
                           prices={"300324.SZ": 4.43})
    assert out1["status"] == "ok"
    assert store.load_applied(tmp_path).get("ZH3259672", {}).get("born")

    # 模拟「旧版本进程/直接改文件」的删除: 只 unlink 目标文件, 指纹留着
    target_file = store.root_dir(tmp_path) / "targets" / "ZH3259672.json"
    target_file.unlink()
    assert store.load_applied(tmp_path).get("ZH3259672"), "指纹故意不清"

    store.save_target(tmp_path, "ZH3259672", _target())
    second = _fake_client(
        _show_without_holdings(),
        _rebalance(243103774, [
            {"stock_symbol": "SZ300324", "stock_name": "旋极信息", "target_weight": 100.0},
        ]),
    )
    out2 = svc.sync_target(store.get_target(tmp_path, "ZH3259672"), client=second,
                           prices={"300324.SZ": 4.43})

    assert "无新调仓" not in out2["message"], out2["message"]
    assert out2["orders"], "重建后必须重新算出订单, 不能靠旧指纹挡住"


def test_zero_orders_keeps_previous_last_orders(tmp_path, monkeypatch):
    """0 笔时不要把跟单记录清空 —— 界面会显示成「记录没了」。"""
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": 1_000_000.0, "initial_cash": 1_000_000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: {})

    svc = routes.XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, "ZH3259672", _target())
    store.save_target(tmp_path, "ZH3259672", {"last_orders": [
        {"symbol": "300324.SZ", "name": "旋极信息", "side": "buy", "qty": 221200, "price": 4.43},
    ]})

    # 组合已经持有全部目标仓位 → 算出 0 笔、无警告 → 记指纹但不该清空记录
    client = _fake_client(
        _show_without_holdings(),
        _rebalance(243103774, [
            {"stock_symbol": "SZ300324", "stock_name": "旋极信息", "target_weight": 100.0},
        ]),
    )
    monkeypatch.setattr(routes.engine, "plan_orders", lambda *a, **k: ([], ""))
    out = svc.sync_target(store.get_target(tmp_path, "ZH3259672"), client=client,
                          prices={"300324.SZ": 4.43})

    assert out["status"] == "ok"
    kept = store.get_target(tmp_path, "ZH3259672")["last_orders"]
    assert kept and kept[0]["name"] == "旋极信息"


# ---------------- v0.3.72: _snapshot 用 get_quotes_compat ----------------
# 原代码调 svc.snapshot(), 但 QuoteService 没有这个方法 —— 每次「跟一次」都抛
# 'QuoteService' object has no attribute 'snapshot', 被吞成一条 WARNING,
# prices 恒空, 每只票都去翻 12 天日线。


class _FakeQuotes:
    def __init__(self, rows):
        self._rows = rows

    def get_quotes_compat(self):
        import polars as pl

        return pl.DataFrame(self._rows)


def test_snapshot_reads_get_quotes_compat(tmp_path):
    svc = routes.XueqiuFollowService(
        tmp_path,
        quote_service=_FakeQuotes([
            {"symbol": "300324.SZ", "close": 4.43, "last_price": 4.43},
            {"symbol": "002242.SZ", "close": 31.21, "last_price": 31.21},
        ]),
    )
    assert svc._snapshot() == {"300324.SZ": 4.43, "002242.SZ": 31.21}


def test_snapshot_falls_back_to_close_when_no_last_price(tmp_path):
    svc = routes.XueqiuFollowService(
        tmp_path,
        quote_service=_FakeQuotes([{"symbol": "600410.SH", "close": 16.7}]),
    )
    assert svc._snapshot() == {"600410.SH": 16.7}


def test_snapshot_ignores_non_positive_and_breaks(tmp_path):
    svc = routes.XueqiuFollowService(
        tmp_path,
        quote_service=_FakeQuotes([
            {"symbol": "300324.SZ", "close": 0.0},
            {"symbol": "002242.SZ", "close": None},
            {"symbol": "002685.SZ", "close": 7.67},
        ]),
    )
    assert svc._snapshot() == {"002685.SZ": 7.67}


def test_snapshot_tolerates_quote_service_without_the_method(tmp_path):
    """没有 get_quotes_compat 也不该抛, 更不该拿旧的名字去撞。"""

    class Boom:
        def get_quotes_compat(self):
            raise RuntimeError("no data")

    svc = routes.XueqiuFollowService(tmp_path, quote_service=Boom())
    assert svc._snapshot() == {}


def test_snapshot_without_quote_service_is_empty(tmp_path):
    svc = routes.XueqiuFollowService(tmp_path)
    assert svc._snapshot() == {}


# ---------------------------------------------------------------- 实际演练判定
# v0.3.72 (用户 m42054): 目标已改成真实下单, 但全局「演练模式」还开着, 实际仍只演练,
# 界面上却没有任何提示 —— 用户以为在真实下单, 结果模拟盘一笔没买。


def _status_target(tmp_path, *, target_dry: bool, global_dry: bool) -> dict:
    svc = routes.XueqiuFollowService(tmp_path)
    store.save_config(tmp_path, {"dry_run": global_dry})
    store.save_target(tmp_path, "ZH3259672", _target(dry_run=target_dry))
    return svc.status()["targets"][0]


def test_effective_dry_run_true_when_global_switch_on(tmp_path):
    """目标设成真实下单, 但全局演练开着 → 实际仍是演练, 且要给出原因。"""
    row = _status_target(tmp_path, target_dry=False, global_dry=True)
    assert row["dry_run"] is False
    assert row["effective_dry_run"] is True
    assert row["dry_reason"] and "全局" in row["dry_reason"]


def test_effective_dry_run_true_when_target_switch_on(tmp_path):
    """目标自己勾了演练 → 实际演练, 原因指向目标本身。"""
    row = _status_target(tmp_path, target_dry=True, global_dry=False)
    assert row["effective_dry_run"] is True
    assert row["dry_reason"] and "目标" in row["dry_reason"]


def test_effective_dry_run_false_when_both_off(tmp_path):
    """两个开关都关才是真的下单, 此时不该有任何演练提示。"""
    row = _status_target(tmp_path, target_dry=False, global_dry=False)
    assert row["effective_dry_run"] is False
    assert row["dry_reason"] is None


def test_sync_target_honours_global_dry_run(tmp_path, monkeypatch):
    """端到端确认判定式仍是「目标 OR 全局」—— 单目标关掉演练不能绕过全局开关。"""
    seen = {}
    monkeypatch.setattr(routes, "cn_now", lambda: __import__("datetime").datetime(2026, 11, 20, 10, 0))
    monkeypatch.setattr(routes.store, "load_config", lambda d: {
        "enabled": True, "dry_run": True, "interval_seconds": 600, "cookie": "", "max_targets": 10,
    })
    monkeypatch.setattr(routes.paper, "get_account", lambda *a, **k: {
        "id": "acc_test", "cash": 1_000_000.0, "initial_cash": 1_000_000.0,
    })
    monkeypatch.setattr(routes.paper, "load_positions", lambda *a, **k: {})

    def _fake_apply(data_dir, **kw):
        seen["dry_run"] = kw.get("dry_run")
        return [{"symbol": "300324.SZ", "side": "buy", "qty": 100, "price": 4.43,
                 "ok": True, "dry_run": kw.get("dry_run"), "order_id": None}]

    monkeypatch.setattr(routes.engine, "apply_orders", _fake_apply)
    monkeypatch.setattr(routes.engine, "plan_orders", lambda *a, **k: (
        [{"symbol": "300324.SZ", "side": "buy", "qty": 100, "price": 4.43, "name": "旋极信息"}], ""
    ))
    monkeypatch.setattr(routes.XueqiuFollowService, "_snapshot", lambda self: {"300324.SZ": 4.43})

    class _Client:
        def cube_detail(self, cube):
            return {
                "name": "果上随缘20cm", "holdings": [{"symbol": "300324.SZ", "name": "旋极信息", "weight": 99.0}],
                "holdings_source": "show", "last_success_rb_id": 243103774,
            }

        def cube_rebalance(self, rb_id):
            return {"trades": [{"symbol": "300324.SZ", "name": "旋极信息", "price": 4.43,
                                "target_weight": 99.0}]}

        def pending_rebalances(self, anchor_rb_id, applied_ids=(), *, max_depth=20):
            # v0.3.77: 同步路径改成「先查未跟随的调仓链」, 假客户端也得跟上
            return [self.cube_rebalance(anchor_rb_id)]

    monkeypatch.setattr(routes, "build_client", lambda cfg: _Client(), raising=False)
    svc = routes.XueqiuFollowService(tmp_path)
    store.save_target(tmp_path, "ZH3259672", _target(dry_run=False))
    svc.sync_target({**_target(dry_run=False)}, client=_Client(), prices={"300324.SZ": 4.43})
    assert seen.get("dry_run") is True
