"""做T扩展的运行时测试：`IntradayTService` 与 HTTP 路由。

分两类：
1. **隔离性**（用户 m49925 第 1 条）：只动 `config["accounts"]` 里的账户；
   未绑定的账户、其它策略的订单都不受影响。
2. **安全默认 + 幂等**：`enabled=False` / `dry_run=True` 时绝不下单；
   同一天同一动作只提交一次。

行情用假 repo（`_StubRepo`）喂，不碰真实数据目录 —— 真实数据只在 `_verify/`
的冒烟脚本里读，测试必须能在没有数据的新机器上跑。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.custom.intraday_t import engine, store
from app.custom.intraday_t.service import IntradayTService
from app.strategy import paper

DAY_ISO = None  # 由 service 用 cn_today() 决定，测试里只断言「今天」

# ── 假 repo ─────────────────────────────────────────────


class _StubRepo:
    """只实现 service 用到的三个读接口。"""

    def __init__(self, enriched: pl.DataFrame, minute: pl.DataFrame | None = None,
                 instruments: pl.DataFrame | None = None) -> None:
        self._enriched = enriched
        self._minute = minute
        self._instruments = instruments
        self.data_dir = None

    def get_enriched_latest(self, *args, **kwargs):
        return self._enriched, date(2026, 12, 2)

    def get_minute_batch(self, symbols, trade_date, asset_type="stock"):
        if self._minute is None:
            return pl.DataFrame()
        if symbols:
            return self._minute.filter(pl.col("symbol").is_in(list(symbols)))
        return self._minute

    def get_instruments(self):
        if self._instruments is None:
            raise RuntimeError("no instruments")
        return self._instruments


def _pool_state(data_dir: Path) -> None:
    """写入当日池。`day` 必须写成「今天」—— 否则 `roll_state` 会按跨日把池清空
    （第一次跑就是这么失败的：只写了 pool、没写 day）。这里直接对齐 service
    用的固定时钟，不读真实日期。"""
    from app.custom.intraday_t import service as svc_mod

    state = store.load_state(data_dir)
    state["day"] = svc_mod.cn_today().isoformat()
    state["pool"] = [{"symbol": "600000.SH", "name": "测试", "prev_close": 10.0,
                      "prev_chg": -3.0, "amount_10m": 1e8}]
    store.save_state(data_dir, state)


def _quote(symbol: str, price: float, *, vwap: float = 10.0) -> pl.DataFrame:
    """构造一只票的快照：`amount/(volume*100)` 就是 VWAP，故 volume=1e5 时
    amount=vwap*1e7 即得指定均价。"""
    return _enriched([(symbol, price, vwap * 1e7, 1e5)])


def _enriched(rows: list[tuple[str, float, float, float]]) -> pl.DataFrame:
    """(symbol, raw_close, amount, volume) → 快照帧。"""
    return pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "close": [r[1] for r in rows],
            "raw_close": [r[1] for r in rows],
            "amount": [r[2] for r in rows],
            "volume": [r[3] for r in rows],
        }
    )


def _instruments(pairs: list[tuple[str, str]]) -> pl.DataFrame:
    return pl.DataFrame({"symbol": [p[0] for p in pairs], "name": [p[1] for p in pairs]})


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / "user_data").mkdir(parents=True, exist_ok=True)
    return tmp_path


@pytest.fixture()
def in_session(monkeypatch):
    """把「现在」固定到交易日 10:30 —— 否则 `engine.decide` 会因为真实时钟在
    收盘后直接返回 []（`in_session` 是纯时间判断，不看 force）。"""
    from datetime import datetime as _dt

    from app.custom.intraday_t import service as svc_mod

    fixed = _dt(2026, 12, 2, 10, 30)
    monkeypatch.setattr(svc_mod, "cn_now", lambda: fixed)
    monkeypatch.setattr(svc_mod, "cn_today", lambda: fixed.date())
    return fixed


# ── 隔离性 ──────────────────────────────────────────────


def test_unbound_account_is_never_touched(data_dir: Path, in_session):
    """没有绑定任何账户 → 一轮跑完什么都不做，其它账户的订单一笔都不新增。"""
    other = paper.create_account(data_dir, 1_000_000.0, account_id="other", name="别的策略")
    assert other["id"] == "other"

    repo = _StubRepo(_enriched([("600000.SH", 9.5, 2e8, 2e6)]))
    svc = IntradayTService(data_dir, repo)
    store.save_config(data_dir, {"enabled": True, "dry_run": False, "accounts": []})
    state = svc.tick(force=True)

    assert state["last_status"] == "no_account"
    assert paper.load_orders(data_dir, "other") == []


def test_other_accounts_keep_their_orders(data_dir: Path, in_session):
    """绑了一个账户时，另一个账户的既有订单不受影响。"""
    paper.create_account(data_dir, 1_000_000.0, account_id="bound", name="做T专用")
    paper.create_account(data_dir, 1_000_000.0, account_id="other", name="别的策略")
    before = paper.load_orders(data_dir, "other")

    repo = _StubRepo(_enriched([("600000.SH", 9.5, 2e8, 2e6)]))
    svc = IntradayTService(data_dir, repo)
    store.save_config(data_dir, {"enabled": True, "dry_run": True, "accounts": ["bound"]})
    svc.tick(force=True)

    assert paper.load_orders(data_dir, "other") == before


# ── 安全默认 ────────────────────────────────────────────


def test_dry_run_never_creates_orders(data_dir: Path, in_session):
    """演练模式：照样算出动作、写进 last_actions，但订单表一条都不多。"""
    paper.create_account(data_dir, 1_000_000.0, account_id="t1", name="做T专用")
    repo = _StubRepo(_quote("600000.SH", 9.5))
    svc = IntradayTService(data_dir, repo)
    store.save_config(data_dir, {"enabled": True, "dry_run": True, "accounts": ["t1"]})
    _pool_state(data_dir)

    out = svc.tick(force=True)

    assert paper.load_orders(data_dir, "t1") == []
    assert all(a.get("dry_run") for a in (out.get("last_actions") or []))
    assert out["last_actions"], "演练也应该算出动作"


def test_disabled_config_does_nothing(data_dir: Path, in_session):
    paper.create_account(data_dir, 1_000_000.0, account_id="t1", name="做T专用")
    repo = _StubRepo(_quote("600000.SH", 9.5))
    svc = IntradayTService(data_dir, repo)
    store.save_config(data_dir, {"enabled": False, "dry_run": False, "accounts": ["t1"]})

    state = svc.tick(force=False)

    assert state["last_status"] == "disabled"
    assert paper.load_orders(data_dir, "t1") == []


def test_empty_snapshot_reports_error_without_crashing(data_dir: Path, in_session):
    paper.create_account(data_dir, 1_000_000.0, account_id="t1", name="做T专用")
    svc = IntradayTService(data_dir, _StubRepo(pl.DataFrame()))
    store.save_config(data_dir, {"enabled": True, "dry_run": False, "accounts": ["t1"]})

    state = svc.tick(force=True)

    assert state["last_status"] == "error"
    assert "快照为空" in state["last_message"]


# ── 幂等 ────────────────────────────────────────────────


def test_same_action_is_submitted_once_per_day(data_dir: Path, in_session):
    """连续跑两轮，同一动作的 `source` token 相同 → 第二轮不再下单。"""
    paper.create_account(data_dir, 1_000_000.0, account_id="t1", name="做T专用")
    repo = _StubRepo(_quote("600000.SH", 9.5))
    svc = IntradayTService(data_dir, repo)
    store.save_config(data_dir, {"enabled": True, "dry_run": False, "accounts": ["t1"]})
    _pool_state(data_dir)

    first = svc.tick(force=True)
    n_first = len(paper.load_orders(data_dir, "t1"))
    second = svc.tick(force=True)
    n_second = len(paper.load_orders(data_dir, "t1"))

    assert n_first >= 1, first.get("last_message")
    assert n_second == n_first, "第二轮不应重复下单"


# ── 回转结算 ────────────────────────────────────────────


def test_settle_rounds_pairs_sell_and_buyback():
    svc = IntradayTService(Path("/nonexistent"), None)
    state = {"joins": {"600000.SH": {
        "date": "2026-12-02", "sell_px": 10.30, "buy_px": 10.10, "qty": 3000,
    }}, "rounds": []}
    out = svc._settle_rounds(state, date(2026, 12, 2), {"600000.SH": 10.10})

    assert len(out["rounds"]) == 1
    r = out["rounds"][0]
    assert r["symbol"] == "600000.SH"
    assert r["pnl_pct"] == pytest.approx((10.30 / 10.10 - 1) * 100, rel=1e-6)
    assert r["pnl_amount"] > 0
    assert "600000.SH" not in out["joins"], "配对后应清掉，避免跨日重复结算"


def test_settle_rounds_skips_unfinished_join():
    svc = IntradayTService(Path("/nonexistent"), None)
    state = {"joins": {"600000.SH": {"date": "2026-12-02", "sell_px": 10.30, "qty": 3000}},
             "rounds": []}
    out = svc._settle_rounds(state, date(2026, 12, 2), {"600000.SH": 10.0})

    assert out["rounds"] == []
    assert "600000.SH" in out["joins"], "还没买回就不算一次回转"


# ── 名称映射（ST 排除依赖它，不能静默失败）─────────────


def test_name_map_falls_back_to_instruments(data_dir: Path):
    """`repo.get_name_map` 依赖核心类的私有缓存，冷启动会 AttributeError。
    这里确认 service 自己从维表建映射，ST 排除不会因为取不到名字而失效。"""
    svc = IntradayTService(data_dir, _StubRepo(pl.DataFrame(), instruments=_instruments([
        ("600000.SH", "浦发银行"), ("600001.SH", "ST某某"),
    ])))
    names = svc._name_map(["600000.SH"])

    assert names == {"600000.SH": "浦发银行"}


def test_name_map_returns_empty_when_repo_fails(data_dir: Path):
    svc = IntradayTService(data_dir, _StubRepo(pl.DataFrame()))
    assert svc._name_map(None) == {}


# ── 时段闸门 ────────────────────────────────────────────


def test_force_run_after_close_only_picks_pool(data_dir: Path):
    """收盘后 force 手动跑：池子照选（给用户看），但绝不按收盘价挂单。

    这里刻意不用 in_session fixture —— 要的就是「真实时间不在盘中」的路径。
    `engine.decide` 的 `in_session(now)` 会返回 []，tick 必须把这件事写进提示，
    否则界面上「池 8 只, 本轮提交 0 笔」看起来像坏了。
    """
    from datetime import datetime as _dt

    from app.custom.intraday_t import service as svc_mod

    paper.create_account(data_dir, 1_000_000.0, account_id="t1", name="做T专用")
    repo = _StubRepo(_quote("600000.SH", 9.5))
    svc = IntradayTService(data_dir, repo)
    store.save_config(data_dir, {"enabled": True, "dry_run": False, "accounts": ["t1"]})

    closed = _dt(2026, 12, 2, 20, 0)
    import pytest as _pytest
    mp = _pytest.MonkeyPatch()
    mp.setattr(svc_mod, "cn_now", lambda: closed)
    mp.setattr(svc_mod, "cn_today", lambda: closed.date())
    try:
        state = store.load_state(data_dir)
        state["day"] = closed.date().isoformat()
        state["pool"] = [{"symbol": "600000.SH", "name": "测试", "prev_close": 10.0,
                          "prev_chg": -3.0, "amount_10m": 1e8}]
        store.save_state(data_dir, state)
        out = svc.tick(force=True)
    finally:
        mp.undo()

    assert paper.load_orders(data_dir, "t1") == [], "收盘后 force 不能挂单"
    assert "非交易时段" in str(out.get("last_message") or "")
    assert out.get("pool"), "收盘后仍应展示选股池"


def test_gate_closed_on_weekend(data_dir: Path):
    svc = IntradayTService(data_dir, None)
    from datetime import datetime as _dt
    gate = svc.gate(_dt(2026, 12, 5, 10, 0))   # 2026-12-05 是周六
    assert gate["active"] is False
    assert "周末" in gate["reason"]


def test_gate_closed_outside_session(data_dir: Path):
    svc = IntradayTService(data_dir, None)
    from datetime import datetime as _dt
    gate = svc.gate(_dt(2026, 12, 2, 8, 0))
    assert gate["active"] is False
    assert gate["sleep_seconds"] > 0


# ── 账户创建（路由的核心保障）──────────────────────────


def test_ensure_account_is_idempotent_and_does_not_overwrite(data_dir: Path):
    """同 id 再建一次，现金与名字都不变 —— 绝不会改掉正在跑的账户。"""
    svc = IntradayTService(data_dir, None)
    acc = svc.ensure_account("t1", "做T-测试", 500_000.0)
    assert acc["cash"] == 500_000.0

    svc.ensure_account("t1", "做T-改名", 9_999_999.0)
    again = paper.get_account(data_dir, "t1")

    assert again["cash"] == 500_000.0
    assert again["name"] == "做T-测试"


def test_engine_reason_text_is_human_readable():
    """界面上每条动作都要能直接读，不能是英文 code。"""
    svc_params = dict(store.DEFAULT_PARAMS)
    acts = engine.decide(
        now=_at_helper(10, 30), day=date(2026, 12, 2), params=svc_params,
        pool=["600000.SH"],
        prices={"600000.SH": 9.85}, vwaps={"600000.SH": 10.0},
        positions={}, available={}, equity=1_000_000.0, cash=1_000_000.0, state={},
    )
    assert acts
    for a in acts:
        assert any("\u4e00" <= ch <= "\u9fff" for ch in a.reason), a.reason


def _at_helper(hh: int, mm: int):
    from datetime import datetime as _dt
    return _dt(2026, 12, 2, hh, mm)


# ── 做T 范围由持仓决定（v0.3.89, 用户 m51759/m51898）────


def test_pool_size_defaults_to_two(data_dir: Path):
    """用户 m51873 逐字：「做t的这个策略和模式, 一次只能操作1-2只票」。

    `pool_size` 同时是「当日候选池大小」与「底仓最多几只」，默认必须是 2。
    """
    assert store.DEFAULT_PARAMS["pool_size"] == 2
    # 2 只票时单票要能到 45%，否则合计只占 24%、现金闲置
    assert store.DEFAULT_PARAMS["single_position_pct"] == 45.0


def test_amp_params_exist(data_dir: Path):
    """振幅是「优中选优」的主指标（用户 m51898），两个参数必须可配。"""
    assert store.DEFAULT_PARAMS["amp_min_pct"] == 3.0
    assert store.DEFAULT_PARAMS["amp_lookback_days"] == 20


def test_t_ok_is_holdings_intersect_prev_drop(data_dir: Path, in_session, monkeypatch):
    """做T范围 = 已持仓 ∩ 该票昨日跌幅达阈值，与今日选股池无关。

    v0.3.89 回归：原实现拿「今日选股池」当可做T范围，而池内票次日留存率只有
    2.4% → 底仓永远等不到能做T那天（三周零一笔回转）。
    """
    paper.create_account(data_dir, 1_000_000.0, account_id="t1", name="做T专用")
    # 底仓：昨日跌 3% 的票，已持有且可卖
    paper.create_order(
        data_dir, "600000.SH", "buy", account_id="t1", qty=10000,
        order_type="market", asset_type="stock", ref_price=10.0, source="test_seed",
    )
    paper.evaluate_intraday(data_dir, {"600000.SH": 10.0}, "t1")
    _write_prev_partitions(data_dir, "600000.SH", close_now=10.0, prev_close=10.31)
    _make_lots_sellable(monkeypatch)

    svc = IntradayTService(data_dir, _StubRepo(_quote("600000.SH", 10.10)))
    store.save_config(data_dir, {"enabled": True, "dry_run": False, "accounts": ["t1"]})
    # 今日池里**没有**这只票（模拟池内票次日不保留）
    state = store.load_state(data_dir)
    state["day"] = _today_iso()
    state["pool"] = []
    store.save_state(data_dir, state)

    out = svc.tick(force=True)

    kinds = [a.get("kind") for a in (out.get("last_actions") or [])]
    assert "intraday_t_sell" in kinds, f"底仓不在池里也应能高抛, 实际 {kinds}"


def test_no_t_when_prev_drop_not_enough(data_dir: Path, in_session, monkeypatch):
    """持仓昨日没跌到阈值 → 今日不做T（只持有）。"""
    paper.create_account(data_dir, 1_000_000.0, account_id="t1", name="做T专用")
    paper.create_order(
        data_dir, "600000.SH", "buy", account_id="t1", qty=10000,
        order_type="market", asset_type="stock", ref_price=10.0, source="test_seed",
    )
    paper.evaluate_intraday(data_dir, {"600000.SH": 10.0}, "t1")
    # 昨日只跌 0.5% → 不达 −2% 阈值
    _write_prev_partitions(data_dir, "600000.SH", close_now=10.0, prev_close=10.05)
    _make_lots_sellable(monkeypatch)

    svc = IntradayTService(data_dir, _StubRepo(_quote("600000.SH", 10.10)))
    store.save_config(data_dir, {"enabled": True, "dry_run": False, "accounts": ["t1"]})
    state = store.load_state(data_dir)
    state["day"] = _today_iso()
    state["pool"] = []
    store.save_state(data_dir, state)

    out = svc.tick(force=True)

    kinds = [a.get("kind") for a in (out.get("last_actions") or [])]
    assert "intraday_t_sell" not in kinds, f"昨日没跌够不该做T, 实际 {kinds}"


def _make_lots_sellable(monkeypatch) -> None:
    """让「今天刚买的底仓」在 `paper.sell_capacity` 眼里变成可卖（模拟次日）。

    `_available_of` 只认 `lot.date < today`（T+1 铁律），而测试里底仓的批次日期
    是**真实今天**（`create_order` 走 `paper.cn_today()`，不受 `in_session` 影响）。
    所以基准必须取 `paper.cn_today()` 的真实值再加一天，而不是 `svc_mod` 那个被
    固定到 2026-12-02 的假时钟 —— 首版取错基准，`(0, 0)` 依然不可卖。
    """
    from datetime import timedelta

    real_today = paper.cn_today()
    monkeypatch.setattr(paper, "cn_today", lambda: real_today + timedelta(days=1))


def _write_prev_partitions(data_dir: Path, symbol: str, *, close_now: float,
                           prev_close: float) -> None:
    """写两个 `kline_daily_enriched` 日分区，让 `_prev_change_map` 能算出昨涨跌幅。

    `_prev_change_map` 要求至少 2 个分区（`if len(parts) < 2: return {}`），且
    只取 `exclude_today=True` 的（即今天之前）。这里用很久以前的日期，避免和
    真实「今天」冲突。
    """
    import polars as pl

    base = data_dir / "kline_daily_enriched"
    for day, close in (("2020-01-02", prev_close), ("2020-01-03", close_now)):
        part = base / f"date={day}"
        part.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": [symbol],
            "close": [close],
            "high": [close * 1.02],
            "low": [close * 0.98],
            "amount": [1e8],
            "volume": [1e5],
        }).write_parquet(part / "part.parquet")


def _today_iso() -> str:
    from app.custom.intraday_t import service as svc_mod
    return svc_mod.cn_today().isoformat()
