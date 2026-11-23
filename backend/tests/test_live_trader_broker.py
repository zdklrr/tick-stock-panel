"""实盘驱动层测试: 用假 easytrader 模块验证字段映射与错误包装, 不碰真实 GUI。

LiveBroker 把一切调用钉在专用线程上, 这里直接用它的 `_do_*` 私有方法
(同步执行, 不经过队列), 既避开 COM 依赖, 又能验证映射逻辑。
"""

from __future__ import annotations

import sys
import types

import pytest

from app.custom.live_trader.broker import BrokerError, LiveBroker, _num


@pytest.fixture(autouse=True)
def _unlocked_desktop(monkeypatch):
    """测试机可能正锁屏, 把锁屏探测钉成「已解锁」, 否则 _gui_call 会先抛错。

    真实锁屏判定由 test_session_locked_blocks_gui_call 单独覆盖。
    """
    from app.custom.live_trader import broker as B

    monkeypatch.setattr(B, "session_locked", lambda: False)
    return None


def test_num_handles_messy_values():
    assert _num(None) == 0.0
    assert _num("") == 0.0
    assert _num("--") == 0.0
    assert _num("-") == 0.0
    assert _num("None") == 0.0
    assert _num("1,234.5") == 1234.5
    assert _num("12.30") == 12.3
    assert _num(7) == 7.0
    assert _num("abc", 9.0) == 9.0


def test_balance_mapping(monkeypatch):
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        balance={
            "资金余额": "285.91",
            "可用金额": "11,619.16",
            "可取金额": 285.91,
            "股票市值": "97532.00",
            "总资产": "109151.85",
        }
    )
    out = broker._do_balance()
    assert out["cash_available"] == 11619.16
    assert out["cash_balance"] == 285.91
    assert out["cash_withdrawable"] == 285.91
    assert out["market_value"] == 97532.0
    assert out["total_asset"] == 109151.85


def test_balance_accepts_list_payload():
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(balance=[{"可用金额": "100"}])
    assert broker._do_balance()["cash_available"] == 100.0


def test_positions_mapping():
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        position=[
            {
                "证券代码": "000547",
                "证券名称": "航天发展",
                "股票余额": 7400,
                "可用余额": 6600,
                "成本价": 22.289,
                "市价": 13.18,
                "市值": 97532.0,
                "盈亏": -67409.27,
                "盈亏比例(%)": -40.869,
                "当日盈亏": 296.0,
                "仓位占比(%)": 89.35,
            }
        ]
    )
    rows = broker._do_positions()
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "000547.SZ"
    assert row["code"] == "000547"
    assert row["name"] == "航天发展"
    assert row["qty"] == 7400
    assert row["available"] == 6600
    assert row["frozen"] == 7400 - 6600
    assert row["avg_cost"] == pytest.approx(22.289)
    assert row["pnl_pct"] == pytest.approx(-40.869)


def test_positions_skips_rows_without_code():
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        position=[{"证券名称": "无名"}, {"证券代码": "600000", "股票余额": 100}]
    )
    rows = broker._do_positions()
    assert len(rows) == 1
    assert rows[0]["symbol"] == "600000.SH"


def test_positions_ignores_client_frozen_column():
    """实测客户端「冻结数量」列恒为 0, 冻结必须靠余额差推导。"""
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        position=[
            {
                "证券代码": "000547",
                "股票余额": 7400,
                "可用余额": 6600,
                "冻结数量": 0,  # 客户端报 0, 不可信
            }
        ]
    )
    row = broker._do_positions()[0]
    assert row["frozen"] == 800


def test_positions_uses_client_market_column():
    """含「交易市场」列时以客户端为准 (转债/科创板代码段规则有例外)。"""
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        position=[
            {
                "证券代码": "118050",
                "证券名称": "航宇转债",
                "股票余额": 0,
                "可用余额": 0,
                "交易市场": "上海Ａ股",
            },
            {
                "证券代码": "000547",
                "证券名称": "航天发展",
                "股票余额": 100,
                "可用余额": 100,
                "交易市场": "深圳Ａ股",
            },
        ]
    )
    rows = broker._do_positions()
    assert rows[0]["symbol"] == "118050.SH"
    assert rows[1]["symbol"] == "000547.SZ"


def test_require_user_raises_when_not_connected():
    broker = LiveBroker()
    with pytest.raises(BrokerError, match="尚未连接"):
        broker._do_balance()


def test_trade_rejects_bad_inputs():
    broker = LiveBroker()
    broker._user = types.SimpleNamespace()
    with pytest.raises(BrokerError, match="委托数量"):
        broker._do_trade("buy", "600000.SH", 10.0, 0)
    with pytest.raises(BrokerError, match="委托价格"):
        broker._do_trade("buy", "600000.SH", 0.0, 100)
    with pytest.raises(BrokerError, match="证券代码"):
        broker._do_trade("buy", "", 10.0, 100)
    with pytest.raises(BrokerError, match="买卖方向"):
        broker._do_trade("hold", "600000.SH", 10.0, 100)


def test_trade_maps_entrust_no_and_prefix():
    calls = []

    broker = LiveBroker()

    def _trade(sec, *, price, amount):
        calls.append((sec, price, amount))
        return {"entrust_no": "E001" if sec.startswith("sh") else "E002"}

    broker._user = types.SimpleNamespace(trade=_trade)
    assert broker._do_trade("buy", "600000.SH", 10.0, 100)["entrust_no"] == "E001"
    assert broker._do_trade("sell", "000001.SZ", 9.5, 200)["entrust_no"] == "E002"
    assert calls == [
        ("sh600000", 10.0, 100),
        ("sz000001", 9.5, 200),
    ]


def test_trade_wraps_client_rejection():
    def boom(*_a, **_kw):
        raise RuntimeError("资金不足")

    broker = LiveBroker()
    broker._user = types.SimpleNamespace(trade=boom)
    with pytest.raises(BrokerError, match="客户端拒绝委托: 资金不足"):
        broker._do_trade("buy", "600000.SH", 10.0, 100)
    # 具体原因要留在 status 里, 前端能看见
    assert broker.status()["last_error"] == "资金不足"


def test_connect_reports_missing_dependency(monkeypatch):
    """easytrader 不可用时给出可读错误, 而不是 ModuleNotFoundError。"""
    broker = LiveBroker()
    real_import = __import__

    def fake_import(name, *args, **kwargs):
        if name == "easytrader":
            raise ImportError("no module")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)
    with pytest.raises(BrokerError, match="实盘依赖未安装"):
        broker._do_connect()


def test_connect_reports_gui_failure(monkeypatch):
    def bad_connect(_path):
        raise RuntimeError("Process not found")

    fake = types.SimpleNamespace(use=lambda _b: types.SimpleNamespace(connect=bad_connect))
    monkeypatch.setitem(sys.modules, "easytrader", fake)
    broker = LiveBroker()
    with pytest.raises(BrokerError, match="连接同花顺失败"):
        broker._do_connect()


def test_status_reflects_connection_state():
    broker = LiveBroker()
    st = broker.status()
    assert st["connected"] is False
    assert st["exe_path"].endswith("xiadan.exe")
    broker._user = types.SimpleNamespace()
    broker._main_title = "网上股票交易系统5.0"
    st = broker.status()
    assert st["connected"] is True
    assert st["window_title"] == "网上股票交易系统5.0"


# ── 前台焦点修复 (0.3.50) ───────────────────────────────
# 背景: TSP 自己是 WebView2 桌面壳, 运行时占着前台。Windows 只允许前台进程
# 抢焦点, 于是 easytrader 切页面时的 SetForegroundWindow 必失败, 实盘页读
# 资金 100% 报错。修法是 AttachThreadInput 附加到前台线程再抢。

def test_install_foreground_shim_is_idempotent(monkeypatch):
    """重复安装不应层层包裹, 否则每次调用都多一层。"""
    from app.custom.live_trader import broker as mod

    monkeypatch.setattr(mod, "_SHIM_INSTALLED", False)
    try:
        import pywinauto.win32functions as wf
        from pywinauto.controls.hwndwrapper import HwndWrapper
    except Exception:  # pragma: no cover - 非 Windows
        pytest.skip("pywinauto 不可用")
    original_sf = wf.SetForegroundWindow
    original_focus = HwndWrapper.set_focus
    try:
        assert mod.install_foreground_shim() is True
        patched_sf = wf.SetForegroundWindow
        patched_focus = HwndWrapper.set_focus
        # 第二次调用直接返回, 不重复包装
        assert mod.install_foreground_shim() is True
        assert wf.SetForegroundWindow is patched_sf
        assert HwndWrapper.set_focus is patched_focus
        assert patched_sf is not original_sf
        assert patched_focus is not original_focus
    finally:
        wf.SetForegroundWindow = original_sf
        HwndWrapper.set_focus = original_focus
        mod._SHIM_INSTALLED = False


def test_shimmed_set_foreground_prefers_force_foreground(monkeypatch):
    """有句柄时走 force_foreground; 抢不到才回退原实现。"""
    from app.custom.live_trader import broker as mod

    monkeypatch.setattr(mod, "_SHIM_INSTALLED", False)
    calls = {"force": [], "orig": []}

    def fake_force(hwnd):
        calls["force"].append(hwnd)
        return True

    monkeypatch.setattr(mod, "force_foreground", fake_force)
    try:
        import pywinauto.win32functions as wf
        from pywinauto.controls.hwndwrapper import HwndWrapper
    except Exception:  # pragma: no cover
        pytest.skip("pywinauto 不可用")
    original_sf = wf.SetForegroundWindow
    original_focus = HwndWrapper.set_focus
    try:
        mod.install_foreground_shim()
        patched = wf.SetForegroundWindow

        class Win:
            handle = 4242

        assert patched(Win()) is True
        assert calls["force"] == [4242]
    finally:
        import pywinauto.win32functions as wf2

        wf2.SetForegroundWindow = original_sf
        HwndWrapper.set_focus = original_focus
        mod._SHIM_INSTALLED = False


def test_force_foreground_handles_zero_handle():
    from app.custom.live_trader.broker import force_foreground

    assert force_foreground(0) is False


def test_handle_of_accepts_various_shapes():
    from app.custom.live_trader.broker import _handle_of

    assert _handle_of(None) == 0
    assert _handle_of(1234) == 1234

    class WithHandle:
        handle = 77

    assert _handle_of(WithHandle()) == 77

    class Raising:
        @property
        def handle(self):
            raise RuntimeError("window gone")

    assert _handle_of(Raising()) == 0


def test_gui_error_translates_foreground_failure():
    """`(0, 'SetForegroundWindow', ...)` 必须翻译成能照着做的中文。"""
    from app.custom.live_trader.broker import BrokerError, _gui_error

    exc = _gui_error(
        "读取资金", OSError(0, "SetForegroundWindow", "No error message is available")
    )
    assert isinstance(exc, BrokerError)
    assert "同花顺窗口" in str(exc)
    assert "登录" in str(exc)


def test_gui_error_translates_not_logged_in():
    """客户端半登录时 Static 读到空串, easytrader 抛 float(None) TypeError。"""
    from app.custom.live_trader.broker import _gui_error

    exc = _gui_error(
        "读取资金", TypeError("float() argument must be a string or a real number, not 'NoneType'")
    )
    assert "没有登录" in str(exc)


def test_gui_error_translates_busy_window():
    from app.custom.live_trader.broker import _gui_error

    exc = _gui_error("读取持仓", RuntimeError("Window is not responding!"))
    assert "正忙" in str(exc)


def test_gui_error_keeps_unknown_text():
    from app.custom.live_trader.broker import _gui_error

    exc = _gui_error("读取资金", ValueError("something odd"))
    assert "something odd" in str(exc)


def test_gui_error_translates_captcha_popup():
    """默认 Copy 策略会触发验证码弹窗, easytrader 去调 tesseract 然后报缺依赖。"""
    from app.custom.live_trader.broker import _gui_error

    exc = _gui_error(
        "读取持仓",
        RuntimeError("tesseract is not installed or it's not in your PATH."),
    )
    assert "验证码" in str(exc)
    assert "关掉" in str(exc)


def test_connect_uses_captcha_aware_grid_strategy():
    """必须换成自建的 CaptchaAwareCopy。

    默认 `Copy` 用 type_keys 复制、遇到验证码靠 pytesseract (要外部 exe);
    `WMCopy` 不发按键但仍然会被拷贝保护弹验证码。自建策略是唯一能过的:
    发复制消息 → 用 Windows OCR 过验证码 → 再读剪贴板。
    """
    import sys as _sys
    import types as _types

    from easytrader import grid_strategies as gs

    class FakeUser:
        grid_strategy = gs.Copy

        def connect(self, _path):
            pass

        @property
        def main(self):
            class M:
                @staticmethod
                def window_text():
                    return "网上股票交易系统5.0"

            return M()

    fake = _types.SimpleNamespace(use=lambda _b: FakeUser(), grid_strategies=gs)
    orig = _sys.modules.get("easytrader")
    _sys.modules["easytrader"] = fake
    try:
        broker = LiveBroker()
        broker._do_connect()
        # 若没换策略, grid_strategy 会停在 gs.Copy
        assert isinstance(broker._user.grid_strategy, gs.WMCopy)
        assert broker._user.grid_strategy.__class__.__name__ == "CaptchaAwareCopy"
    finally:
        if orig is not None:
            _sys.modules["easytrader"] = orig
        else:
            _sys.modules.pop("easytrader", None)


def test_gui_error_translates_no_active_desktop():
    """锁屏 / 远程桌面断开时 pywinauto 会报 no active desktop, 要翻成人话。"""
    from app.custom.live_trader.broker import _gui_error

    exc = _gui_error(
        "读取资金",
        RuntimeError("There is no active desktop required for moving mouse cursor!"),
    )
    text = str(exc)
    assert "桌面会话" in text
    assert "解锁" in text


def test_balance_uses_translated_error(monkeypatch):
    """_do_balance 抛出的必须是可读中文, 不是原始 pywinauto 文本。"""
    broker = LiveBroker()

    class Boom:
        @property
        def balance(self):
            raise OSError(0, "SetForegroundWindow", "No error message is available")

    broker._user = Boom()
    with pytest.raises(BrokerError, match="同花顺窗口"):
        broker._do_balance()


# ── 验证码自动过 ────────────────────────────────────────
def test_find_captcha_dialog_returns_zero_when_none():
    """没有验证码框时必须安全返回 0, 不能抛异常。"""
    from app.custom.live_trader import broker as B

    assert B.find_captcha_dialog() == 0


def test_pass_captcha_returns_false_without_dialog():
    """没有验证码时 pass_captcha 返回 False (表示「没遇到过」), 不算失败。"""
    from app.custom.live_trader import broker as B

    assert B.pass_captcha() is False


def test_fill_with_attach_returns_false_on_zero_handle():
    """无效句柄不能崩, 必须返回 False。"""
    from app.custom.live_trader import broker as B

    assert B.fill_with_attach(0, "1234") is False


def test_dismiss_captcha_returns_false_without_cancel_button():
    from app.custom.live_trader import broker as B

    assert B.dismiss_captcha(0) is False


def test_captcha_ocr_rejects_non_image():
    """OCR 传非图片路径时不能抛未捕获异常以外的错 (返回空串即可)。"""
    from app.custom.live_trader import broker as B

    with pytest.raises(Exception):
        B._captcha_ocr(r"G:\__no_such_file__.png")


def test_side_label_maps_ths_operations():
    """同花顺「操作」列的取值要映射到 buy/sell/other。"""
    from app.custom.live_trader.broker import _side_label

    assert _side_label("买入") == "buy"
    assert _side_label("卖出") == "sell"
    assert _side_label("回购融券") == "other"
    assert _side_label("担保品划入") == "other"
    assert _side_label("") == "other"
    assert _side_label(None) == "other"


def test_entrusts_mapping(monkeypatch):
    """委托表字段映射: 中文列 → 英文字段, 并丢掉末尾空行。"""
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        today_entrusts=[
            {
                "委托时间": "14:58:28",
                "证券代码": "000547",
                "证券名称": "航天发展",
                "操作": "买入",
                "备注": "已申报确认",
                "委托数量": 100,
                "成交数量": 0,
                "委托价格": 12.86,
                "成交均价": 0.0,
                "撤消数量": 0,
                "合同编号": "122326",
                "交易市场": "深圳Ａ股",
            },
            {"证券代码": "", "证券名称": ""},  # 客户端网格末尾的空行
        ]
    )
    rows = broker._do_entrusts()
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "000547.SZ"
    assert row["name"] == "航天发展"
    assert row["side"] == "buy"
    assert row["status"] == "已申报确认"
    assert row["qty"] == 100
    assert row["price"] == 12.86
    assert row["entrust_no"] == "122326"


def test_trades_mapping(monkeypatch):
    """成交表字段映射: 没有「交易市场」列, 按代码段推断交易所。"""
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        today_trades=[
            {
                "成交时间": "14:59:22",
                "证券代码": "204001",
                "证券名称": "GC001",
                "操作": "回购融券",
                "成交数量": 8,
                "成交均价": 1.44,
                "成交金额": 8000.0,
                "合同编号": "122834",
                "成交编号": 1200801007098448,
                "委托时间": "14:59:22",
            },
            {"证券代码": ""},
        ]
    )
    rows = broker._do_trades()
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "204001.SH"  # 204xxx 是上交所国债逆回购
    assert row["side"] == "other"
    assert row["qty"] == 8
    assert row["price"] == 1.44
    assert row["amount"] == 8000.0
    assert row["trade_no"] == "1200801007098448"


def test_positions_drops_rows_from_wrong_page():
    """读持仓时若拿到别的页面的表格 (没有「股票余额」列), 必须丢弃而不是映射成 0。

    实测踩过: 切页没生效时「读持仓」返回了 24 行「当日成交」的表, 全部字段
    缺失被映射成 qty=0/price=0, 界面上就会显示一堆 0 股持仓。
    """
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        position=[
            {"证券代码": "204001", "证券名称": "GC001", "成交数量": 8, "成交金额": 8000.0},
            {
                "证券代码": "000547",
                "证券名称": "航天发展",
                "股票余额": 7500,
                "可用余额": 7500,
            },
        ]
    )
    rows = broker._do_positions()
    assert len(rows) == 1
    assert rows[0]["symbol"] == "000547.SZ"
    assert rows[0]["qty"] == 7500


def test_entrusts_drops_rows_from_wrong_page():
    """读委托时若拿到别的页面的表格 (没有「委托数量」列), 必须丢弃。"""
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        today_entrusts=[
            {"证券代码": "000547", "证券名称": "航天发展", "股票余额": 7500},
            {
                "证券代码": "000547",
                "证券名称": "航天发展",
                "委托数量": 100,
                "委托价格": 12.86,
                "操作": "买入",
            },
        ]
    )
    rows = broker._do_entrusts()
    assert len(rows) == 1
    assert rows[0]["qty"] == 100
    assert rows[0]["side"] == "buy"


def test_trades_drops_rows_from_wrong_page():
    """读成交时若拿到别的页面的表格 (没有「成交数量」列), 必须丢弃。"""
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        today_trades=[
            {"证券代码": "000547", "股票余额": 7500},
            {
                "证券代码": "000547",
                "证券名称": "航天发展",
                "成交数量": 100,
                "成交均价": 12.93,
                "成交金额": 1293.0,
            },
        ]
    )
    rows = broker._do_trades()
    assert len(rows) == 1
    assert rows[0]["qty"] == 100
    assert rows[0]["price"] == pytest.approx(12.93)


def test_grid_strategy_expect_switches_target_columns():
    """三张表共用同一个 grid 控件, expect() 必须能切换本次期望列。"""
    from app.custom.live_trader.broker import build_grid_strategy

    gs = build_grid_strategy()
    assert gs._matches([{"证券代码": "x"}])  # 未设期望时一律匹配

    gs.expect(("证券代码", "股票余额"), None)
    assert gs._matches([{"证券代码": "x", "股票余额": 1}])
    assert not gs._matches([{"证券代码": "x", "成交数量": 1}])
    assert not gs._matches([])

    # 切到委托的期望后, 持仓的列就不该再匹配
    gs.expect(("证券代码", "委托数量"), None)
    assert gs._matches([{"证券代码": "x", "委托数量": 1}])
    assert not gs._matches([{"证券代码": "x", "股票余额": 1}])


def test_expect_grid_is_noop_without_captcha_strategy():
    """用户自带的 grid 策略没有 expect() 时不能炸 (向后兼容)。"""
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        grid_strategy=types.SimpleNamespace(),
        position=[{"证券代码": "600000", "股票余额": 100, "可用余额": 100}],
    )
    rows = broker._do_positions()
    assert len(rows) == 1
    assert rows[0]["symbol"] == "600000.SH"


def test_trade_looks_up_entrust_no_when_client_returns_none():
    """实测 easytrader 的 trade() 正常提交时 entrust_no 也是 None。

    委托其实已经挂出去了, 合同号只在当日委托表里, 所以要自己回查补上。
    """
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(
        trade=lambda sec, *, price, amount: {"entrust_no": None},
        today_entrusts=[
            # 上一轮早就撤掉的老单, 不能拿来顶替
            {
                "证券代码": "000547",
                "操作": "买入",
                "委托价格": 11.83,
                "委托数量": 100,
                "备注": "内部撤单",
                "合同编号": "1341",
            },
            {
                "证券代码": "000547",
                "操作": "买入",
                "委托价格": 11.83,
                "委托数量": 100,
                "备注": "待申报",
                "合同编号": "1353",
            },
        ],
    )
    out = broker._do_trade("buy", "000547.SZ", 11.83, 100)
    assert out["ok"] is True
    assert out["entrust_no"] == "1353"


def test_lookup_entrust_no_returns_none_when_absent():
    """查不到就留空, 绝不影响「下单已成功」这个事实。"""
    broker = LiveBroker()
    broker._user = types.SimpleNamespace(today_entrusts=[])
    assert broker._lookup_entrust_no("000547.SZ", "buy", 11.83, 100, tries=1) is None


def test_lookup_entrust_no_swallows_gui_errors():
    """回查本身失败 (GUI 抖动) 时返回 None, 不能把已经成功的下单变成异常。"""

    class Boom:
        @property
        def today_entrusts(self):
            raise RuntimeError("客户端响应超时")

    broker = LiveBroker()
    broker._user = Boom()
    assert broker._lookup_entrust_no("000547.SZ", "buy", 11.83, 100, tries=1) is None


def test_fill_by_message_rejects_invalid_handle():
    """句柄无效时返回 False, 让 _fill 回退到键盘写法。"""
    from app.custom.live_trader.broker import fill_by_message

    assert fill_by_message(0, "11.83") is False


# ── 挡路提示框清理 (2026-11-13 实测: ABOSS 告警框挡住下单) ──────────
def test_noise_dialog_detected_for_plain_alert(monkeypatch):
    """纯公告/升级类提示框 (不含失败字眼) 应被判为无关提示框。"""
    from app.custom.live_trader import broker as B

    monkeypatch.setattr(B, "_win_text", lambda h: "软件有新版本, 建议升级到最新版")
    monkeypatch.setattr(B, "_enum_children", lambda dlg: [101, 102])
    assert B._is_noise_dialog(0) is True


def test_noise_dialog_never_swallows_failure(monkeypatch):
    """「失败」类提示框绝不能被当噪声点掉。

    教训 (2026-11-13 23:20): 「提交失败：重新连接所有ABOSS中间件失败」只含
    「提交失败」, 不含原来的任何放行关键词, 于是被当噪声点掉 —— 错误被静默
    吞掉, 上层以为下单成功, 实际委托一条也没发出去。
    """
    from app.custom.live_trader import broker as B

    monkeypatch.setattr(
        B, "_win_text", lambda h: "提交失败：重新连接所有ABOSS中间件失败，请确认参数配置正确。"
    )
    monkeypatch.setattr(B, "_enum_children", lambda dlg: [111])
    assert B._is_noise_dialog(0) is False


def test_noise_dialog_protects_captcha(monkeypatch):
    """验证码框绝不能被当无关框点掉, 否则会漏过真需要的验证码流程。"""
    from app.custom.live_trader import broker as B

    monkeypatch.setattr(B, "_win_text", lambda h: "先输入验证码")
    monkeypatch.setattr(B, "_enum_children", lambda dlg: [201, 202])
    assert B._is_noise_dialog(0) is False


def test_noise_dialog_protects_price_warning(monkeypatch):
    """价格小数位警告必须交给 auto_confirm_dialogs 处置 (它会取消并 raise)。"""
    from app.custom.live_trader import broker as B

    monkeypatch.setattr(
        B, "_win_text", lambda h: "委托价格的小数部分应为 2 位，是否继续？"
    )
    monkeypatch.setattr(B, "_enum_children", lambda dlg: [301])
    assert B._is_noise_dialog(0) is False


def test_noise_dialog_protects_trade_confirm(monkeypatch):
    """买入确认框含「买入」关键字, 必须留着给提交逻辑处理。"""
    from app.custom.live_trader import broker as B

    monkeypatch.setattr(B, "_win_text", lambda h: "确认以 11.12 元买入 000547?")
    monkeypatch.setattr(B, "_enum_children", lambda dlg: [401])
    assert B._is_noise_dialog(0) is False


def test_noise_dialog_empty_text_is_skipped(monkeypatch):
    """读不到文本的框不碰 (可能是还没绘制完的验证码框)。"""
    from app.custom.live_trader import broker as B

    monkeypatch.setattr(B, "_win_text", lambda h: "")
    monkeypatch.setattr(B, "_enum_children", lambda dlg: [501])
    assert B._is_noise_dialog(0) is False


def test_dismiss_noise_dialogs_clicks_ok(monkeypatch):
    """真遇到无关提示框时应点掉「确定」, 且用 PostMessage 而非 SendMessage。"""
    from app.custom.live_trader import broker as B

    sent: list[tuple] = []
    posted: list[tuple] = []

    class FakeU32:
        def IsWindowVisible(self, h):
            return True

        def SendMessageW(self, h, msg, w, l):
            sent.append((h, msg))
            return 0

        def PostMessageW(self, h, msg, w, l):
            posted.append((h, msg, w, l))
            return 1

    monkeypatch.setattr(B, "_win32", lambda: FakeU32())
    monkeypatch.setattr(B, "_visible_dialogs", lambda: [900])
    monkeypatch.setattr(B, "_enum_children", lambda dlg: [901])
    monkeypatch.setattr(B, "_win_text", lambda h: "重新连接所有ABOSS中间件失败" if h == 900 else "确定")
    monkeypatch.setattr(B, "_win_class", lambda h: "#32770" if h == 900 else "Button")
    monkeypatch.setattr(B.time, "sleep", lambda s: None)

    assert B.dismiss_noise_dialogs() == 1
    assert posted and posted[0][0] == 901 and posted[0][1] == B._BM_CLICK
    assert not sent, "点「确定」必须用 PostMessage, SendMessage 会被模态循环卡死"


def test_dismiss_noise_dialogs_leaves_captcha_alone(monkeypatch):
    """验证码框在时必须一个都不点。"""
    from app.custom.live_trader import broker as B

    posted: list[tuple] = []

    class FakeU32:
        def IsWindowVisible(self, h):
            return True

        def PostMessageW(self, h, msg, w, l):
            posted.append((h, msg))
            return 1

    monkeypatch.setattr(B, "_win32", lambda: FakeU32())
    monkeypatch.setattr(B, "_visible_dialogs", lambda: [910])
    monkeypatch.setattr(B, "_enum_children", lambda dlg: [911])
    monkeypatch.setattr(B, "_win_text", lambda h: "检测到您正在拷贝数据, 请先输入验证码")
    monkeypatch.setattr(B, "_win_class", lambda h: "#32770")

    assert B.dismiss_noise_dialogs() == 0
    assert not posted


def test_gui_call_dismisses_noise_before_operation(monkeypatch):
    """_gui_call 必须在真正执行前清一次挡路框 (顺序很重要)。"""
    from app.custom.live_trader import broker as B

    order: list[str] = []
    monkeypatch.setattr(B, "dismiss_noise_dialogs", lambda: order.append("dismiss") or 0)

    broker = LiveBroker()
    broker._user = object()
    result = broker._gui_call("测试", lambda: order.append("run") or 42)

    assert result == 42
    assert order == ["dismiss", "run"]


# ── 交易主窗口隐藏时的自动还原 ──────────────────────────
# 2026-11-16 客户端升级到 hexin 9.60.90 后, xiadan 主窗口变成 vis=False,
# easytrader 的 top_window() 会退回到一个 265x29 的空 #32770 → 读表全失败。
# 下面几例锁住「枚举全部顶层窗口(含隐藏) + 还原 + 钉回 handle」这条逻辑。


def test_enum_tops_all_includes_hidden(monkeypatch):
    """_enum_tops_all 不能用 IsWindowVisible 过滤 (隐藏主窗口必须能看到)。"""
    from app.custom.live_trader import broker as B

    seen: list[int] = []

    class FakeU32:
        def EnumWindows(self, cb, lparam):
            for h in (11, 22, 33):
                cb(h, lparam)
            return 1

        def IsWindowVisible(self, h):
            return h == 11  # 只让 11 可见

    monkeypatch.setattr(B, "_win32", lambda: FakeU32())

    assert B._enum_tops_all() == [11, 22, 33]
    seen.clear()

    # 对照: _enum_tops 只收可见的
    assert B._enum_tops() == [11]


def test_find_main_windows_matches_hidden_afx_window(monkeypatch):
    """标题匹配 + Afx 类名 → 命中, 且不要求可见。"""
    from app.custom.live_trader import broker as B

    titles = {501: "网上股票交易系统5.0", 502: "", 503: "网上股票交易系统5.0"}
    classes = {501: "Afx:00580000:b:00010003:00000006", 503: "#32770"}

    monkeypatch.setattr(B, "_enum_tops_all", lambda: [501, 502, 503])
    monkeypatch.setattr(B, "_top_text", lambda h: titles.get(h, ""))
    monkeypatch.setattr(B, "_win_class", lambda h: classes.get(h, ""))

    assert B.find_main_windows() == [501]


def test_top_text_never_sends_message(monkeypatch):
    """读**顶层**窗口标题只能用 GetWindowTextW。

    SendMessageW 对卡住的无响应窗口会无限阻塞 —— EnumWindows 遍历全桌面时
    随便一个别的程序的窗口就能把 broker 线程挂死 (2026-11-16 实测卡了 15 分钟)。
    """
    from app.custom.live_trader import broker as B

    calls: list[str] = []

    class FakeU32:
        def GetWindowTextLengthW(self, h):
            calls.append("len")
            return 4

        def GetWindowTextW(self, h, buf, n):
            calls.append("text")
            buf.value = "标题ix"
            return 5

        def SendMessageW(self, *a):
            calls.append("send")
            return 0

    monkeypatch.setattr(B, "_win32", lambda: FakeU32())

    assert B._top_text(7) == "标题ix"
    assert "send" not in calls


def test_ensure_main_window_visible_restores_hidden(monkeypatch):
    """主窗口 vis=False 时必须 SW_RESTORE + 提到前台。"""
    from app.custom.live_trader import broker as B

    calls: list[tuple] = []

    class FakeU32:
        def IsWindowVisible(self, h):
            return False  # 隐藏中

        def IsIconic(self, h):
            return False

        def ShowWindow(self, h, cmd):
            calls.append(("show", h, cmd))
            return 1

        def BringWindowToTop(self, h):
            calls.append(("top", h))
            return 1

        def SetForegroundWindow(self, h):
            calls.append(("fg", h))
            return 1

    monkeypatch.setattr(B, "_win32", lambda: FakeU32())
    monkeypatch.setattr(B, "find_main_windows", lambda title=B._MAIN_TITLE: [777])
    monkeypatch.setattr(B.time, "sleep", lambda s: None)

    assert B.ensure_main_window_visible() == 777
    assert ("show", 777, 9) in calls  # SW_RESTORE
    assert ("top", 777) in calls
    assert ("fg", 777) in calls


def test_ensure_main_window_visible_noop_when_already_visible(monkeypatch):
    """已可见时不该乱动窗口 (避免每次都抢前台)。"""
    from app.custom.live_trader import broker as B

    calls: list[tuple] = []

    class FakeU32:
        def IsWindowVisible(self, h):
            return True

        def IsIconic(self, h):
            return False

        def ShowWindow(self, h, cmd):
            calls.append(("show", h, cmd))
            return 1

        def BringWindowToTop(self, h):
            calls.append(("top", h))
            return 1

        def SetForegroundWindow(self, h):
            calls.append(("fg", h))
            return 1

    monkeypatch.setattr(B, "_win32", lambda: FakeU32())
    monkeypatch.setattr(B, "find_main_windows", lambda title=B._MAIN_TITLE: [888])

    assert B.ensure_main_window_visible() == 888
    assert not calls


def test_ensure_main_window_visible_returns_zero_when_missing(monkeypatch):
    from app.custom.live_trader import broker as B

    monkeypatch.setattr(B, "find_main_windows", lambda title=B._MAIN_TITLE: [])
    assert B.ensure_main_window_visible() == 0


def test_reset_gui_state_pins_main_by_handle(monkeypatch):
    """复位时优先按 handle 钉主窗口 (客户端重启后 title 可能对应多个同名窗口)。"""
    from app.custom.live_trader import broker as B

    pinned: list[dict] = []

    class FakeApp:
        def window(self, **kw):
            pinned.append(kw)
            return "MAIN_SPEC"

        def top_window(self):
            pinned.append({"top": True})
            return "TOP_SPEC"

    user = types.SimpleNamespace(_app=FakeApp(), _main="OLD")

    monkeypatch.setattr(B, "ensure_main_window_visible", lambda title=B._MAIN_TITLE: 199616)
    monkeypatch.setattr(B, "ensure_main_window_visible", lambda *a, **k: 199616)

    broker = LiveBroker()
    broker._reset_gui_state(user)

    assert user._main == "MAIN_SPEC"
    assert {"handle": 199616} in pinned


# ── 超出涨跌停的警告框 + 确认按钮必须 PostMessage ────────────────
# 2026-11-16 10:30 实测: 把试探价压到限价下方 15% 后, 客户端弹
# 「您输入的价格已超出涨跌停限制: [11.12 - 13.60] 是否继续该笔委托？」。
# 这个框原来被 auto_confirm_dialogs 当成普通确认框点「是」放行, 而且用的是
# 同步 SendMessageW —— 点「是」的窗口过程里会再跑一次模态 DoModal(发起真正的
# 委托提交), SendMessage 因此永不返回, 整个 broker 线程卡满 60 秒。


def test_auto_confirm_cancels_limit_range_order(monkeypatch):
    """价格超出涨跌停时必须点「否」并抛可读错误, 不能放行。"""
    from app.custom.live_trader import broker as B

    posted: list[tuple] = []

    class FakeU32:
        def PostMessageW(self, h, msg, w, l):
            posted.append((h, msg))
            return 1

        def SendMessageW(self, h, msg, w, l):  # pragma: no cover - 必须不被调用
            raise AssertionError("禁止用 SendMessage 点模态框")

    msg = "您输入的价格已超出涨跌停限制: [11.12 - 13.60] 是否继续该笔委托？"
    monkeypatch.setattr(B, "_win32", lambda: FakeU32())
    monkeypatch.setattr(B, "_visible_dialogs", lambda: [7000])
    monkeypatch.setattr(B, "_enum_children", lambda dlg: [7001])
    monkeypatch.setattr(B, "_win_text", lambda h: msg)
    monkeypatch.setattr(B, "_child_by_cid", lambda dlg, cid: 7002)
    monkeypatch.setattr(B.time, "sleep", lambda s: None)

    with pytest.raises(B.BrokerError) as ei:
        B.auto_confirm_dialogs(rounds=1, wait=0)

    text = str(ei.value)
    assert "涨跌停" in text
    assert "已取消提交" in text
    # 报错里要带上客户端原话, 否则用户不知道区间是多少
    assert "11.12 - 13.60" in text
    assert posted and posted[0][0] == 7002


def test_auto_confirm_clicks_yes_with_postmessage(monkeypatch):
    """普通确认框点「是」也必须用 PostMessage (同步 SendMessage 会被模态循环卡死)。"""
    from app.custom.live_trader import broker as B

    posted: list[tuple] = []

    class FakeU32:
        def PostMessageW(self, h, msg, w, l):
            posted.append((h, msg))
            return 1

        def SendMessageW(self, h, msg, w, l):  # pragma: no cover - 必须不被调用
            raise AssertionError("禁止用 SendMessage 点模态框")

    monkeypatch.setattr(B, "_win32", lambda: FakeU32())
    monkeypatch.setattr(B, "_visible_dialogs", lambda: [7100])
    monkeypatch.setattr(B, "_enum_children", lambda dlg: [7101])
    monkeypatch.setattr(B, "_win_text", lambda h: "委托确认")
    monkeypatch.setattr(B, "_confirm_button_of", lambda dlg: 7102)
    monkeypatch.setattr(B.time, "sleep", lambda s: None)

    assert B.auto_confirm_dialogs(rounds=1, wait=0) == 1
    assert posted and posted[0][0] == 7102 and posted[0][1] == B._BM_CLICK


def test_noise_dialog_protects_limit_range(monkeypatch):
    """涨跌停警告框含「委托」, 不能被当噪声点掉 —— 必须留给 auto_confirm_dialogs。"""
    from app.custom.live_trader import broker as B

    monkeypatch.setattr(
        B, "_win_text", lambda h: "您输入的价格已超出涨跌停限制: [11.12 - 13.60] 是否继续该笔委托？"
    )
    monkeypatch.setattr(B, "_enum_children", lambda dlg: [7201])
    assert B._is_noise_dialog(0) is False




