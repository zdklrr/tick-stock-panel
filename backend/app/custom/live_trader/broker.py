"""同花顺客户端驱动器: 把 easytrader 的所有调用钉在一条专用线程上。

为什么必须单线程:
  pywinauto / comtypes 走 Windows COM, COM 对象有公寓(apartment)亲和性 —— 在 A 线程
  创建的对象不能在 B 线程用。easytrader 的 ClientTrader 缓存了 `_main` / `_toolbar`
  等窗口句柄, 跨线程调用会随机失败。同时 GUI 自动化本身也不能并发 (会互相抢焦点)。

因此本模块把「连接 / 读资金 / 读持仓 / 下单 / 撤单」全部序列化到 `live-trader-broker`
这一条守护线程上执行, 调用方通过 Future 拿结果。

安全约束:
  - 只有 `place_order` 类方法会真正发单, 且是否真发由上层 LiveService 的开关决定;
  - 任何异常都被包装成 BrokerError 且带可读中文, 绝不静默吞掉;
  - 断开连接后 `_user` 置 None, 不会残留半死对象。
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeout

logger = logging.getLogger(__name__)

# 默认同花顺下单客户端路径 (用户机器实测路径, 可在配置里覆盖)
DEFAULT_EXE_PATH = r"F:\软件安装\同花顺\同花顺\xiadan.exe"

# 交易客户端主窗口标题 (easytrader 的 _config.TITLE 同值)
_MAIN_TITLE = "网上股票交易系统5.0"

# 单次 GUI 操作的超时 (秒)。easytrader 单笔下单 3~5 秒, 读持仓 1~2 秒。
DEFAULT_TIMEOUT = 30.0
TRADE_TIMEOUT = 60.0


class BrokerError(RuntimeError):
    """实盘驱动层错误, message 面向用户可读。"""


def to_ths_symbol(symbol: str) -> str:
    """`600000.SH` / `600000` / `sh600000` → `sh600000`。

    同花顺客户端需要带市场前缀 (easytrader `_set_trade_params` 只在 security 以
    sh/sz 开头时才切换「上海Ａ股 / 深圳Ａ股」下拉框, 纯 6 位代码不会切换)。
    """
    raw = str(symbol or "").strip().upper()
    if not raw:
        return ""
    if raw.startswith("SH") or raw.startswith("SZ"):
        return raw.lower()
    code = raw.split(".")[0]
    if "." in raw:
        suffix = raw.split(".")[-1]
        if suffix in ("SH", "SZ"):
            return f"{suffix.lower()}{code}"
    # 无后缀时按代码段推断交易所
    if code.startswith(("6", "5", "9")):
        return f"sh{code}"
    return f"sz{code}"


def from_ths_symbol(symbol: str, market: str | None = None) -> str:
    """`sh600000` → `600000.SH`; 已带后缀的原样返回。

    `market` 是同花顺持仓/委托表的「交易市场」列 (如 `上海Ａ股` / `深圳Ａ股`),
    比按代码段推断可靠 —— 可转债、科创板、北交所的代码段规则各有例外
    (实测 `118050` 航宇转债是上海, 按 `1` 开头会误判成深圳)。
    """
    raw = str(symbol or "").strip()
    low = raw.lower()
    code = low[2:] if low.startswith(("sh", "sz")) else raw.split(".")[0]
    if "." in raw and raw.split(".")[-1].upper() in ("SH", "SZ"):
        return raw.upper()
    if low.startswith("sh"):
        return f"{code}.SH"
    if low.startswith("sz"):
        return f"{code}.SZ"
    mkt = str(market or "")
    if "上海" in mkt:
        return f"{code}.SH"
    if "深圳" in mkt:
        return f"{code}.SZ"
    if "北京" in mkt:
        return f"{code}.BJ"
    # 成交表没有「交易市场」列, 只能按代码段推断。国债逆回购两个市场都用
    # 别的段: 上交所 204xxx (GC001 等), 深交所 1318xx。不单独处理的话
    # 204001 会被首位 2 判成深市, 和券商实际归属不符。
    if code.startswith("204"):
        return f"{code}.SH"
    if code.startswith("1318"):
        return f"{code}.SZ"
    return f"{code}.SH" if code.startswith(("6", "5", "9")) else f"{code}.SZ"


def _num(value, default: float = 0.0) -> float:
    """同花顺表格里的数字可能是 str / None / '--', 统一转 float。"""
    try:
        if value is None:
            return default
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value).strip().replace(",", "")
        if not text or text in ("--", "-", "None"):
            return default
        return float(text)
    except (TypeError, ValueError):
        return default


_SHIM_INSTALLED = False


def _side_label(value) -> str:
    """把同花顺「操作」列翻成 buy/sell/other。

    实测取值: 买入 / 卖出 / 回购融券 / 担保品划入 ... 只有前两个能映射到
    我们模拟盘的 side, 其余归 other (展示用, 不参与下单判断)。
    """
    text = str(value or "").strip()
    if "买" in text:
        return "buy"
    if "卖" in text:
        return "sell"
    return "other"


def force_foreground(hwnd: int) -> bool:
    """把窗口真正提到前台 (AttachThreadInput 手法), 成功返回 True。

    为什么要这么绕:
      Windows 只允许「当前前台进程」调用 `SetForegroundWindow`。本程序是
      pywebview/WebView2 桌面壳, 跑起来就占着前台, 于是 broker 线程(非前台)
      调 `SetForegroundWindow` 必然抛
      `(0, 'SetForegroundWindow', 'No error message is available')` ——
      easytrader 读资金/持仓前的 `type_keys` 会走到这里, 导致实盘页一直 409。
      先 `AttachThreadInput` 把自己挂到当前前台线程的输入队列上, 这个限制就
      失效了, 之后再 `BringWindowToTop` + `SetForegroundWindow` + `SetFocus`。
    """
    if not hwnd:
        return False
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        if user32.GetForegroundWindow() == hwnd:
            return True
        fg = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetFocus(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(fg_tid, cur_tid, False)
        return bool(user32.GetForegroundWindow() == hwnd)
    except Exception as exc:  # noqa: BLE001 - 抢不到焦点不该让业务崩
        logger.warning("force_foreground(hwnd=%s) failed: %s", hwnd, exc)
        return False


def _handle_of(window) -> int:
    """从 pywinauto 的 WindowSpecification / HwndWrapper / 裸 hwnd 里取句柄。"""
    if not window:
        return 0
    if isinstance(window, int):
        return window
    try:
        handle = getattr(window, "handle", None)
    except Exception:  # noqa: BLE001 - WindowSpecification 的属性会真的去查找
        handle = None
    if handle:
        return int(handle)
    try:
        return int(window.wrapper_object().handle)
    except Exception:  # noqa: BLE001
        return 0


_CAPTCHA_SHIM_INSTALLED = False

# 验证码放大倍数: 原图 72x32, Windows OCR 直接认不出, 放大 4~8 倍后稳定正确。
_CAPTCHA_SCALES = (4, 8)
# OCR 出的一定是 4 位数字/字母, 多认出来的噪声字符按这个长度截断。
_CAPTCHA_LEN = 4


def _win_ocr_file(path: str) -> str:
    """用 Windows 自带 OCR (WinRT / winsdk) 识别一张图, 返回原始文本。

    不依赖 tesseract: 那玩意要单独装 exe, 打包进 exe 也不现实。
    """
    import asyncio

    from winsdk.windows.graphics.imaging import BitmapDecoder
    from winsdk.windows.media.ocr import OcrEngine
    from winsdk.windows.storage import FileAccessMode, StorageFile

    async def run() -> str:
        f = await StorageFile.get_file_from_path_async(path)
        stream = await f.open_async(FileAccessMode.READ)
        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            return ""
        result = await engine.recognize_async(bitmap)
        return result.text or ""

    return asyncio.run(run())


def _captcha_ocr(image_path) -> str:
    """识别同花顺验证码 (4 位数字), 替代 easytrader 里依赖 tesseract 的实现。

    为什么需要: 同花顺把「表格被程序拷贝」视为风险, 弹 `#32770` 验证码框并把
    剪贴板塞成诱饵串 `atls_LISH_drive_current`。easytrader 本来就会自动填验证码
    (`grid_strategies.Copy._get_clipboard_data` 里读 `control_id=0x965` 的 Static
    图片 → OCR → 填 `0x964` Edit → 回车), 但它的 OCR 只走 pytesseract, 而
    tesseract 需要外部 exe。这里换成 Windows 自带 OCR, 同一个填框流程就能走通。
    """
    import tempfile

    from PIL import Image

    src = Image.open(image_path).convert("RGB")
    # 直接认原图会返回空串; 放大 + 灰度后稳定出「1 2 5 1」这种带空格的串。
    best = ""
    tmp_path = None
    try:
        for scale in _CAPTCHA_SCALES:
            big = src.resize(
                (src.width * scale, src.height * scale), Image.LANCZOS
            ).convert("L")
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as fh:
                tmp_path = fh.name
            big.save(tmp_path)
            text = _win_ocr_file(tmp_path)
            digits = "".join(ch for ch in text if ch.isalnum())
            if len(digits) == _CAPTCHA_LEN:
                return digits
            if len(digits) > len(best):
                best = digits
        return best[: _CAPTCHA_LEN + 1]
    finally:
        if tmp_path:
            try:
                import os

                os.unlink(tmp_path)
            except OSError:
                pass


def install_captcha_shim() -> bool:
    """把 easytrader 的 `captcha_recognize` 换成 Windows OCR 版本。

    必须同时改两处: `easytrader.utils.captcha` 的定义, 以及
    `easytrader.grid_strategies` 里 import 时绑定好的那个名字。
    """
    global _CAPTCHA_SHIM_INSTALLED
    if _CAPTCHA_SHIM_INSTALLED:
        return True
    try:
        import winsdk.windows.media.ocr  # noqa: F401 - 探测 OCR 是否可用
    except Exception as exc:  # pragma: no cover - 非 Windows / 未装 winsdk
        logger.info("captcha shim skipped (winsdk unavailable): %s", exc)
        return False
    try:
        import easytrader.grid_strategies as gs
        import easytrader.utils.captcha as cap
    except Exception as exc:  # pragma: no cover - easytrader 未装
        logger.info("captcha shim skipped (easytrader unavailable): %s", exc)
        return False

    cap.captcha_recognize = _captcha_ocr
    gs.captcha_recognize = _captcha_ocr
    _CAPTCHA_SHIM_INSTALLED = True
    logger.info("captcha shim installed (Windows OCR)")
    return True


# ── 验证码对话框直捣 ────────────────────────────────────
# 为什么不用 easytrader 自带的过验证码流程:
#   它用 `self._trader.app.top_window()` 定位对话框, 实测拿到的并不是那个
#   `#32770` 验证码框 (top_window 会返回别的窗口), 于是既截不到验证码图、
#   也填不进 Edit、点不中「确定」。改为自己 EnumWindows 找到真正的对话框,
#   对它的子控件截图/填框/点按钮, 一次就过 (实测 8917 等全部正确通过)。
_CAPTCHA_TEXT_HINT = "验证码"
_CAPTCHA_INPUT_HINT = "先输入验证码"
# 对话框里的固定控件 ID (同花顺 xiadan.exe 实测值)
_CID_CAPTCHA_IMAGE = 0x965  # Static, 4 位验证码图
_CID_CAPTCHA_EDIT = 0x964  # Edit, 输入框
_CID_CAPTCHA_ERROR = 0x966  # Static, 「验证码错误!!」
_CID_BTN_OK = 0x1  # Button, 确定
_CID_BTN_CANCEL = 0x2  # Button, 取消
_CID_BTN_YES = 1764  # Button, 「是(Y)」—— 撤单确认框
_CID_CANCEL_ALL = 30001  # Button, 「全撤(Z /)」—— 撤单页快速撤单
# 撤单确认框的真实文案因入口而异, 实测两种:
#   全撤 → 「您确认要撤销已选中的委托吗？」
#   双击某笔 → 「您是否确定以上撤销买入委托？」+ 标题「撤单确认」
_CANCEL_CONFIRM_HINTS = ("您确认要撤销", "您是否确定以上撤销", "撤单确认")
# 这个确认框里还有「改单」按钮, 绝不能点错 —— 只认以「是」开头的
_CANCEL_YES_PREFIX = "是"
_BM_CLICK = 0x00F5
# 点「全撤」这种会弹模态框的按钮必须用 PostMessage!
# SendMessage 是同步的: 目标窗口过程里跑了模态 DoModal 循环就一直不返回,
# 我们的调用方(含 TSP 后端线程)会被卡住整整 TRADE_TIMEOUT 秒 —— 实测 60s
# 超时, 而确认框其实早就弹出来了没人点。
_BM_CLICK_ASYNC = True
# 提交时客户端对价格小数位的警告文案(实测 2026-11-13: 价格写成 12.871183 必弹)
_PRICE_DECIMAL_HINT = "小数部分"
# 提交时客户端对「价格超出涨跌停」的警告文案(实测 2026-11-16 10:30:
# 「您输入的价格已超出涨跌停限制: [11.12 - 13.60] 是否继续该笔委托？」)
# 这种框点「是」= 让客户端把非法价格发出去, 必须点「否」并报错。
_LIMIT_RANGE_HINT = "涨跌停限制"


def _win32():
    import ctypes

    return ctypes.windll.user32


def _process_exe_of_window(hwnd: int) -> str:
    """返回某个窗口所属进程的 exe 文件名(小写); 拿不到返回空串。"""
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = _win32()
        kernel32 = ctypes.windll.kernel32
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(0x1000, False, pid.value)
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wt.DWORD(1024)
            ok = kernel32.QueryFullProcessImageNameW(
                handle, 0, buf, ctypes.byref(size)
            )
            if not ok:
                return ""
            return buf.value.rsplit("\\", 1)[-1].lower()
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 - 非 Windows
        return ""


def _wts_session_flags() -> int | None:
    """读 WTSINFOEXW.SessionFlags: 0=锁屏, 1=已解锁, None=查不到。

    结构布局(实测 2026-11-14, 232 字节):
        [0:4]   Level
        [4:8]   padding(对齐)
        [8:12]  SessionId
        [12:16] SessionState  ← 不是 flags!
        [16:20] SessionFlags
        [20:]   WinStationName / UserName / DomainName ...

    踩过的坑: 早先按「12:16」读, 读到的是 SessionState(WTSActive=0),
    于是**解锁后也恒判成锁屏**。正确偏移是 16。
    """
    try:
        import ctypes
        import ctypes.wintypes as wt

        wts = ctypes.WinDLL("wtsapi32")
        wts.WTSQuerySessionInformationW.restype = wt.BOOL
        buf = ctypes.c_void_p()
        size = wt.DWORD(0)
        ok = wts.WTSQuerySessionInformationW(
            None, 0xFFFFFFFF, 25, ctypes.byref(buf), ctypes.byref(size)
        )
        if not ok or not buf:
            return None
        try:
            raw = ctypes.string_at(buf, size.value)
        finally:
            wts.WTSFreeMemory(buf)
        if len(raw) < 20:
            return None
        return int.from_bytes(raw[16:20], "little", signed=True)
    except Exception as exc:  # noqa: BLE001
        logger.info("_wts_session_flags 探测失败: %s", exc)
        return None


def session_locked() -> bool | None:
    """当前 Windows 会话是否锁屏。True=锁屏, False=已解锁, None=查不到。

    为什么需要判断: 锁屏时前台窗口是 `LockApp.exe`, 任何程序都抢不到前台
    (实测 `AttachThreadInput` 直接返回 0, SetForegroundWindow 也失败), 于是
    easytrader 的 `set_focus` 全线失败 —— 报出来是 `SetForegroundWindow` 或
    「找不到控件」, 用户完全看不出真实原因 (2026-11-14 实测: 锁屏时
    balance/positions/entrusts 三项全失败)。

    判据(按可靠性排序):
      1. 前台窗口属于 `LockApp.exe` / `LogonUI.exe` → 锁屏(最可靠);
      2. 有正常前台窗口 → 没锁屏;
      3. 拿不到前台时才看 `WTSINFOEXW.SessionFlags`(0=锁屏)。
    失败返回 None, 调用方不要据此拦截。
    """
    try:
        import ctypes

        user32 = _win32()
        fg = user32.GetForegroundWindow()
        if fg:
            exe = _process_exe_of_window(fg)
            if exe in ("lockapp.exe", "logonui.exe"):
                return True
            if exe:
                return False
        flags = _wts_session_flags()
        if flags is None:
            return None
        return flags == 0
    except Exception as exc:  # noqa: BLE001 - 非 Windows / 老系统
        logger.info("session_locked 探测失败: %s", exc)
        return None


def _enum_tops() -> list[int]:
    import ctypes
    import ctypes.wintypes as wt

    user32 = _win32()
    out: list[int] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            out.append(hwnd)
        return True

    user32.EnumWindows(cb, 0)
    return out


def _enum_tops_all() -> list[int]:
    """枚举**全部**顶层窗口, 含隐藏/最小化的。

    `_enum_tops()` 只收可见窗口, 但同花顺被重启后, 交易主窗口
    「网上股票交易系统5.0」可能是隐藏状态 (vis=False)。这种情况下
    `_enum_tops()` 看不到它, 而 `_app.top_window()` 会退回到那个
    265x29 的空 `#32770` 提示条 → 之后所有读表全部失败
    (2026-11-16 客户端升级到 hexin 9.60.90 后实测)。
    """
    import ctypes
    import ctypes.wintypes as wt

    user32 = _win32()
    out: list[int] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _lparam):
        out.append(hwnd)
        return True

    user32.EnumWindows(cb, 0)
    return out


def _enum_children(hwnd: int) -> list[int]:
    import ctypes
    import ctypes.wintypes as wt

    user32 = _win32()
    out: list[int] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(h, _lparam):
        out.append(h)
        return True

    user32.EnumChildWindows(hwnd, cb, 0)
    return out


def _win_class(hwnd: int) -> str:
    import ctypes

    buf = ctypes.create_unicode_buffer(128)
    _win32().GetClassNameW(hwnd, buf, 128)
    return buf.value


def _top_text(hwnd: int) -> str:
    """读**顶层窗口**标题。

    只用 `GetWindowTextW`, 刻意不发 `WM_GETTEXT`: 顶层窗口的 GetWindowTextW
    对跨进程是有效的, 而 `SendMessageW` 对**卡住/无响应**的窗口会**无限阻塞**
    (EnumWindows 遍历全桌面时, 随便一个别的程序的窗口就足以把 broker 线程挂死,
    2026-11-16 实测)。
    """
    import ctypes

    user32 = _win32()
    n = int(user32.GetWindowTextLengthW(hwnd) or 0)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 2)
    user32.GetWindowTextW(hwnd, buf, n + 2)
    return buf.value


def find_main_windows(title: str = _MAIN_TITLE) -> list[int]:
    """找出所有标题匹配的交易主窗口 (**含隐藏/最小化**)。

    同花顺偶尔会把主窗口藏起来 (vis=False): 2026-11-16 客户端升级到
    hexin 9.60.90 后就是这种状态。此时 easytrader 的
    `pywinauto.Application().top_window()` 会退回到那个 265x29 的空
    `#32770` 提示条, 后面 `_switch_left_menus` / grid 读取全部失败,
    报错还是「同花顺界面数据读不到 (通常是没有登录)」, 极易误导。
    """
    out: list[int] = []
    for hwnd in _enum_tops_all():
        try:
            # 先比类名 (纯 GetClassNameW, 不阻塞), 再读标题, 尽量少跨进程调用
            if "Afx" not in _win_class(hwnd):
                continue
            if _top_text(hwnd) != title:
                continue
        except Exception:  # noqa: BLE001 - 窗口随时可能消失
            continue
        out.append(hwnd)
    return out


def ensure_main_window_visible(title: str = _MAIN_TITLE) -> int:
    """主窗口若被隐藏/最小化就还原并提到前台; 返回 window handle (找不到返回 0)。

    为什么要自己做: GUI 自动化必须有一个**可见**的主窗口, 否则
    pywinauto 找不到菜单树和表格控件。用户不该被要求「手动把窗口点出来」
    —— 代码能自己还原就自己还原 (实测 SW_RESTORE + BringWindowToTop 有效)。
    """
    hwnds = find_main_windows(title)
    if not hwnds:
        return 0
    user32 = _win32()
    hwnd = hwnds[0]
    try:
        iconic = bool(user32.IsIconic(hwnd))
        visible = bool(user32.IsWindowVisible(hwnd))
        if iconic or not visible:
            logger.info(
                "live trader: 交易主窗口隐藏中 (hwnd=%s visible=%s iconic=%s), 自动还原",
                hwnd,
                visible,
                iconic,
            )
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.35)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.25)
    except Exception as exc:  # noqa: BLE001
        logger.warning("live trader: 还原交易主窗口失败 (%s)", exc)
    return hwnd


def _win_text(hwnd: int) -> str:
    """读窗口文本。

    顶层窗口: `GetWindowTextW` 正常。
    跨进程子控件: `GetWindowTextW` **永远返回空串** —— 必须往对方线程发
    `WM_GETTEXT` 才拿得到。之前用前者判断「验证码框是否存在」, 结果
    `find_captcha_dialog()` 恒返回 0: 验证码框从来没被识别、从来没被关掉,
    读表就一直失败。这里先走 SendMessageW(WM_GETTEXT), 失败再回落 GetWindowTextW。
    """
    import ctypes

    user32 = _win32()
    # SendMessageW(WM_GETTEXTLENGTH/WM_GETTEXT) 会被投递到所属线程, 跨进程有效
    try:
        n = int(user32.SendMessageW(hwnd, 0x000E, 0, 0))  # WM_GETTEXTLENGTH
        if n > 0:
            buf = ctypes.create_unicode_buffer(n + 2)
            user32.SendMessageW(hwnd, 0x000D, n + 1, buf)  # WM_GETTEXT
            if buf.value:
                return buf.value
    except Exception:  # noqa: BLE001
        pass
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 2)
    user32.GetWindowTextW(hwnd, buf, n + 2)
    return buf.value


def find_captcha_dialog() -> int:
    """返回当前可见的同花顺验证码对话框 hwnd, 没有则 0。"""
    for top in _enum_tops():
        if _win_class(top) != "#32770":
            continue
        has_hint = False
        has_edit = False
        for kid in _enum_children(top):
            cls = _win_class(kid)
            if cls == "Edit":
                has_edit = True
            elif cls == "Static" and _CAPTCHA_INPUT_HINT in _win_text(kid):
                has_hint = True
        if has_hint and has_edit:
            return top
    return 0


def _child_by_cid(hwnd: int, cid: int) -> int:
    user32 = _win32()
    for kid in _enum_children(hwnd):
        if user32.GetDlgCtrlID(kid) == cid:
            return kid
    return 0


def _child_by_cid_visible(hwnd: int, cid: int, cls: str = "") -> int:
    """在 `hwnd` 的**直接子级**里找 control_id 匹配且可见的控件。

    同花顺把多个页面都塞在主窗口下, 同一个 control_id 会命中好几个控件
    (例如 1006 Button 有「确定」×2 隐藏 + 「买入」可见)。pywinauto 的
    `child_window(control_id=...)` 匹配到多个就抛 ElementAmbiguousError,
    匹配到隐藏的就在用的时候失败 —— 所以这里只认「可见」的那个。
    """
    user32 = _win32()
    for kid in _enum_children(hwnd):
        if user32.GetDlgCtrlID(kid) != cid:
            continue
        if cls and _win_class(kid) != cls:
            continue
        if not user32.IsWindowVisible(kid):
            continue
        return kid
    return 0


def _find_visible_child_deep(hwnd: int, cid: int, cls: str = "", depth: int = 3) -> int:
    """递归找可见控件 (下单表单嵌在子容器里, 不止一层)。"""
    hit = _child_by_cid_visible(hwnd, cid, cls)
    if hit or depth <= 1:
        return hit
    user32 = _win32()
    for kid in _enum_children(hwnd):
        if not user32.IsWindowVisible(kid):
            continue
        hit = _find_visible_child_deep(kid, cid, cls, depth - 1)
        if hit:
            return hit
    return 0


def _grab_control(hwnd: int):
    """截取某个控件区域的图像 (跨进程可用)。

    优先 `PrintWindow` 语义的 capture_as_image: 它由目标进程自己绘制, 即使
    对话框被别的窗口遮住也能抓到正确内容。`ImageGrab` 抓的是屏幕像素, 一旦
    同花顺被 TSP / 浏览器挡住就抓到糊图, OCR 结果变成乱码 —— 这是连续读取时
    「验证码突然识别不出来」的真正原因。
    """
    try:
        from pywinauto.controls.hwndwrapper import HwndWrapper

        return HwndWrapper(hwnd).capture_as_image()
    except Exception as exc:  # noqa: BLE001 - 回落到屏幕截图
        logger.warning("capture_as_image 失败, 改用屏幕截图: %s", exc)
        import ctypes
        import ctypes.wintypes as wt

        from PIL import ImageGrab

        rect = wt.RECT()
        _win32().GetWindowRect(hwnd, ctypes.byref(rect))
        bbox = (rect.left, rect.top, rect.right, rect.bottom)
        return ImageGrab.grab(bbox=bbox, all_screens=True)


def dismiss_captcha(dlg: int) -> bool:
    """点「取消」关掉验证码框。"""
    btn = _child_by_cid(dlg, _CID_BTN_CANCEL)
    if not btn:
        return False
    _win32().SendMessageW(btn, _BM_CLICK, 0, 0)
    return True


def _visible_dialogs() -> list[int]:
    """枚举当前所有可见的 `#32770` 对话框 hwnd。

    只用 EnumWindows + IsWindowVisible, 不碰 pywinauto 的 descendants()
    (在本机会挂死)。
    """
    import win32gui

    out: list[int] = []

    def cb(hwnd, _param):
        try:
            if win32gui.IsWindowVisible(hwnd) and _win_class(hwnd) == "#32770":
                out.append(hwnd)
        except Exception:  # noqa: BLE001
            pass

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:  # noqa: BLE001
        pass
    return out


# 提交后可能弹出的「确认类」按钮文本白名单。只点这些, 绝不点「否/取消」。
_CONFIRM_TEXTS = ("是(&Y)", "是", "确定", "确认", "继续", "OK")
_CONFIRM_CIDS = (6, 1)  # 6 = 是(&Y), 1 = 确定

# 「与本次操作无关的提示框」——启动期告警(如「重新连接所有ABOSS中间件失败」)、
# 公告、软件更新之类。这类框会**一直挂在最前面**挡住后续所有 GUI 操作, 表现为
# 读表 60 秒超时、下单报「找不到提交按钮」, 但客户端本身完全正常。实测踩过:
# 一个 ABOSS 错误框在客户端上挂了十几分钟, 期间 /account 报 409、
# 真实下单报「下单页找不到可用的提交按钮」, 点掉「确定」后立刻一切正常。
# 判定为「无关」的依据是**不含**下面这些关键词 (验证码/价格/撤单/委托都要放行,
# 因为它们必须由各自的处理逻辑处置, 不能被这里盲点掉)。
_NOISE_PASS_KEYWORDS = (
    "验证码", "小数部分", "撤", "委托", "买入", "卖出", "确认下单", "成交",
    "资金不足", "不足", "风险", "警示",
    # 失败/错误类必须先放行, 交给 find_fatal_dialog 判死。
    # 教训(2026-11-13 23:20): 「提交失败：重新连接所有ABOSS中间件失败」这个框
    # 只含「提交失败」不含上面任何词, 于是被当噪声点掉 —— 错误被静默吞掉,
    # 上层以为下单成功, 实际委托根本没发出去。失败框必须能被看到。
    "失败", "错误",
)
_NOISE_BUTTON_TEXTS = ("确定", "OK", "关闭", "知道了")

# 提交失败类的提示框: 一旦出现就说明这笔委托**没有被受理**, 必须报错给用户,
# 绝不能当成「已下单」继续往下走。
#
# 判据收窄到「失败 / 错误」两词, **刻意不含「异常」**。
# 教训(2026-11-14 08:06): 客户端启动时会挂一个旧告警框
# 「确定 | 立即重启 | 查询当前委托 | 通讯异常，请稍候重试! | 前往普通下单」,
# 它既不是本笔委托的失败, 也不阻断后续操作。原先把「异常」算进失败关键词,
# 于是点完「买入」先撞上这个旧框就抛错退出 —— **根本没有去点委托确认的
# 「是」**, 委托自然一条也不产生, 报错文案还是那个旧框的乱码, 极易误导。
_FATAL_HINTS = ("失败", "错误")
# 报警框里除了「失败」还常常带这些词, 用来二次确认(避免把「撤单失败」以外的
# 正常提示误判)。
_FATAL_ACK_TEXTS = ("确定", "OK", "关闭", "知道了")


def _is_noise_dialog(dlg: int) -> bool:
    """判断这个对话框是否「与操作无关的提示框」(可以安全点掉)。"""
    texts = " ".join(_win_text(k) for k in _enum_children(dlg))
    if not texts.strip():
        # 读不到文本的框不碰 (可能是还没绘制完的验证码框)
        return False
    return not any(kw in texts for kw in _NOISE_PASS_KEYWORDS)


def _decode_garbled(text: str) -> str:
    """尽量把同花顺「UTF-8 字节被按 GBK 渲染」的乱码还原成中文。

    这个客户端的提示框会把 UTF-8 文本当 GBK 显示, 于是「重新连接所有ABOSS
    中间件失败」显示成「閲嶆柊杩炴帴鎵€鏈堿BOSS涓棿浠跺け璐ワ紝...」。
    还原方式: 按 gb18030 编回字节, 再按 utf-8 解。前面的中文前缀(如
    「提交失败：」)本身是可读的, 只还原冒号后面那一段。

    注意: 客户端渲染时会把个别多字节序列截断(实测「所」的 e6 89 80 变成
    e6 89 a2 e3), 所以严格解码必失败 —— 先试严格, 再退 `errors="ignore"`
    丢掉坏字节。丢掉的只有个别字, 主体信息仍可读, 足以判断原因。
    """

    def _one(seg: str) -> str | None:
        try:
            raw = seg.encode("gb18030", errors="strict")
        except Exception:  # noqa: BLE001
            return None
        for enc in ("utf-8", "gb18030"):
            for errors in ("strict", "ignore"):
                try:
                    out = raw.decode(enc, errors=errors)
                except Exception:  # noqa: BLE001
                    continue
                if out and out != seg:
                    return out
        return None

    for sep in ("：", ":"):
        if sep in text:
            head, _, tail = text.partition(sep)
            got = _one(tail.strip())
            if got:
                return f"{head}{sep}{got}"
    got = _one(text)
    return got or text


def find_fatal_dialog() -> tuple[int, str]:
    """找「操作失败」类提示框, 返回 (hwnd, 原文); 没有则 (0, '')。

    同花顺在柜台/中间件不可用时会弹 `#32770`, 正文形如
    「提交失败：重新连接所有ABOSS中间件失败，请确认参数配置正确。」
    (该客户端把 UTF-8 字节按 GBK 渲染, 抓到的是乱码, 但「失败」两字仍是明文可判)。

    这类框出现 = 委托没有被受理。**绝不能点掉就当没事**, 必须让调用方抛错。
    """
    for dlg in _visible_dialogs():
        kids = _enum_children(dlg)
        texts = " ".join(_win_text(k) for k in kids)
        if not texts.strip():
            continue
        if not any(hint in texts for hint in _FATAL_HINTS):
            continue
        # 撤单确认/验证码/价格警告有各自的处理路径, 不算失败
        if any(kw in texts for kw in ("验证码", "小数部分", "确认要撤销", "是否确定以上")):
            continue
        return dlg, texts.strip()
    return 0, ""


def dismiss_fatal_dialog(dlg: int) -> None:
    """点掉失败提示框的「确定」, 让客户端回到可用状态(错误已由调用方抛出)。"""
    user32 = _win32()
    for kid in _enum_children(dlg):
        if _win_class(kid) != "Button" or not user32.IsWindowVisible(kid):
            continue
        if _win_text(kid).strip() in _FATAL_ACK_TEXTS:
            user32.PostMessageW(kid, _BM_CLICK, 0, 0)
            time.sleep(0.3)
            return


def dismiss_noise_dialogs() -> int:
    """点掉挡路的无关提示框, 返回处理数量。绝不碰验证码/价格/委托类对话框。

    为什么需要它: 同花顺启动时若有个中间件连不上, 会弹一个只有「确定」的
    模态框。这个框不会自己消失, 也不影响客户端内部状态, 但它抢着前台且覆盖
    在页面上 —— pywinauto 随后去找控件就会找到错误的东西/超时。用户看到的是
    「点连接没反应」「下单失败」, 实际只是这个告警没关。
    """
    handled = 0
    for dlg in _visible_dialogs():
        if not _is_noise_dialog(dlg):
            continue
        btn = 0
        for kid in _enum_children(dlg):
            if _win_class(kid) != "Button" or not _win32().IsWindowVisible(kid):
                continue
            text = _win_text(kid).strip()
            if text in _NOISE_BUTTON_TEXTS:
                btn = kid
                break
        if not btn:
            continue
        # 用 PostMessage: 点「确定」的窗口过程里可能跑模态循环,
        # SendMessage 会永远不返回 (撤单「全撤」时踩过同一个坑)。
        _win32().PostMessageW(btn, _BM_CLICK, 0, 0)
        handled += 1
        time.sleep(0.3)
    if handled:
        logger.info("live trader: 已关闭 %d 个挡路的提示框", handled)
    return handled


def _confirm_button_of(dlg: int) -> int:
    """在对话框里找「确认」类按钮, 返回 hwnd (0 = 不该点/没找到)。

    优先按 cid 找 (6=是, 1=确定), 逐个校验文本落在白名单里才认;
    cid 匹配不到再按可见按钮文本扫一遍。**「否(&N)」cid=7 永远不在白名单。**
    """
    user32 = _win32()
    kids = _enum_children(dlg)
    # 1) 按 cid 精确找, 再校验文本
    for cid in _CONFIRM_CIDS:
        for kid in kids:
            if user32.GetDlgCtrlID(kid) != cid:
                continue
            if not user32.IsWindowVisible(kid):
                continue
            text = _win_text(kid).strip()
            if any(t in text for t in _CONFIRM_TEXTS):
                return kid
    # 2) 按文本兜底扫可见 Button
    for kid in kids:
        if _win_class(kid) != "Button" or not user32.IsWindowVisible(kid):
            continue
        text = _win_text(kid).strip()
        if text and any(text.startswith(t) or text == t for t in _CONFIRM_TEXTS):
            return kid
    return 0


def auto_confirm_dialogs(rounds: int = 3, wait: float = 1.2) -> int:
    """处置客户端弹出的模态提示框, 返回处理掉的数量。

    分三类:

    * **价格格式警告**(含「小数部分」): 点「否(&N)」取消本次提交并
      抛 `BrokerError`。因为点「是」等于让客户端用非标准价格发单,
      宁可失败也不能错发。
    * **超出涨跌停**(含「涨跌停限制」): 同上, 点「否」并抛错。实测
      2026-11-16 10:30: 把试探价压到限价下方 15%(10.06, 区间
      [11.12-13.60]) 后, 客户端弹的正是这个框。
    * 其它确认框(如撤单页的「是(Y)/否(N)」、提交后的小提示): 点「是(&Y)」
      /「确定」放行。

    **所有点击一律用 `PostMessageW`**, 不用 `SendMessageW` —— 点了「是」的
    窗口过程里会再跑一次模态 `DoModal`(发起真正的委托提交), 同步 SendMessage
    因此永不返回, 整个 broker 线程会卡满 `TRADE_TIMEOUT` 60 秒, 而确认框
    其实早就弹出来没人管。撤单页「全撤」踩过同一个坑。

    只点白名单里的确认按钮, 绝不点其它破坏性按钮。
    """
    handled = 0
    for _ in range(rounds):
        hit = 0
        for dlg in _visible_dialogs():
            texts = " ".join(_win_text(k) for k in _enum_children(dlg))
            if _PRICE_DECIMAL_HINT in texts:
                cancel = _child_by_cid(dlg, _CID_BTN_CANCEL)
                if cancel:
                    _win32().PostMessageW(cancel, _BM_CLICK, 0, 0)
                raise BrokerError(
                    "同花顺提示「委托价格的小数部分应为 2 位」, 本次已取消提交。"
                    "请检查传入的价格是否超过了该证券允许的小数位"
                    " (股票 2 位、场内基金 3 位)。"
                )
            if _LIMIT_RANGE_HINT in texts:
                cancel = _child_by_cid(dlg, _CID_BTN_CANCEL)
                if cancel:
                    _win32().PostMessageW(cancel, _BM_CLICK, 0, 0)
                # 只取真正那句提示(含关键词的那个 Static), 不要把按钮文本一起拼进去
                detail = ""
                for kid in _enum_children(dlg):
                    t = _win_text(kid)
                    if _LIMIT_RANGE_HINT in t:
                        detail = t
                        break
                raise BrokerError(
                    "同花顺提示「%s」, 本次已取消提交。请把价格改到涨跌停区间内再试。"
                    % " ".join(detail.split())[:160]
                )
            btn = _confirm_button_of(dlg)
            if btn:
                _win32().PostMessageW(btn, _BM_CLICK, 0, 0)
                handled += 1
                hit += 1
                time.sleep(0.4)
        if not hit:
            break
        time.sleep(wait)
    if handled:
        logger.info("live trader: 已自动处置 %d 个提示框", handled)
    return handled


def fill_with_attach(hwnd: int, text: str) -> bool:
    """把文字打进别的进程里的输入框。

    为什么不能直接 `SetFocus` + `SendKeys`: `SetFocus` 是线程局部的 —— 一个
    线程只能把焦点设给自己输入队列里的窗口。同花顺对话框属于 xiadan.exe 的
    线程, 直接 SetFocus 会静默失败, 于是 SendKeys 打到了别的地方, Edit 里
    什么也没有, 点「确定」自然过不了。必须先 `AttachThreadInput` 把自己的线程
    挂到目标线程的输入队列上, 这期间的 SetFocus / 键盘输入才作用到它。
    实测: 不 attach 时连续 5 次全失败, attach 后 6/6 一次通过。
    """
    import ctypes

    import pywinauto.keyboard

    user32 = _win32()
    kernel32 = ctypes.windll.kernel32
    cur_tid = kernel32.GetCurrentThreadId()
    tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
    if not tgt_tid:
        return False
    attached = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
    try:
        parent = user32.GetParent(hwnd) or hwnd
        user32.SetForegroundWindow(parent)
        user32.SetFocus(hwnd)
        import time

        time.sleep(0.15)
        pywinauto.keyboard.send_keys("^a{DEL}", pause=0.05)
        time.sleep(0.1)
        pywinauto.keyboard.send_keys(text, pause=0.08, with_spaces=False)
        time.sleep(0.25)
        return True
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, tgt_tid, False)


_EM_SETSEL = 0x00B1
_WM_CLEAR = 0x0303
_WM_CHAR = 0x0102


def fill_by_message(hwnd: int, text: str) -> bool:
    """用 Win32 消息「清空 + 重写」另一个进程的输入框。

    为什么不能用 `^a{DEL}`: 同花顺的下单输入框是 MFC 自绘 Edit, `^a{DEL}` 在它
    上面完全不生效, 于是新值只是**追加**在旧值后面 —— 实测连输两次得
    `12.871183`, 客户端随即弹「委托价格的小数部分应为 2 位」的模态框, 提交
    卡在那儿, 结果就是 `trade()` 返回 ok 但一条委托都没有。

    可行做法(逐轮截图 OCR 校验过):
      `EM_SETSEL(0, -1)` 全选 → `WM_CLEAR` 删掉 → 逐字符 `WM_CHAR` 写入。
    实测 `11118  --M1--> 1183 --M2(9.87)--> 987 --M3--> 1183`, 能覆盖也能清空。

    跨进程 `WM_GETTEXT` 对本客户端读不到文本(返回空串), 所以这里不回读校验,
    校验放在调用方(价格/数量填完后由客户端自己的「金额」框体现)。
    """
    import ctypes

    user32 = _win32()
    kernel32 = ctypes.windll.kernel32
    if not hwnd or not user32.IsWindow(hwnd):
        return False
    cur_tid = kernel32.GetCurrentThreadId()
    tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
    attached = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True)) if tgt_tid else False
    try:
        if attached:
            parent = user32.GetParent(hwnd) or hwnd
            user32.SetForegroundWindow(parent)
            user32.SetFocus(hwnd)
            time.sleep(0.12)
        user32.SendMessageW(hwnd, _EM_SETSEL, 0, -1)
        time.sleep(0.04)
        user32.SendMessageW(hwnd, _WM_CLEAR, 0, 0)
        time.sleep(0.12)
        for ch in text:
            user32.SendMessageW(hwnd, _WM_CHAR, ord(ch), 0)
            time.sleep(0.03)
        time.sleep(0.18)
        return True
    except Exception as exc:  # noqa: BLE001 - 尽力而为, 失败由调用方兜底
        logger.info("fill_by_message 失败 (%s): %s", hwnd, exc)
        return False
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, tgt_tid, False)


def pass_captcha(max_tries: int = 5) -> bool:
    """如果存在验证码对话框, 用 Windows OCR 自动填好并提交。

    返回 True 表示「确实出现过验证码, 且已过关」; False 表示当前没有验证码框。
    连续失败则点「取消」并抛 BrokerError, 绝不留下挂着的对话框把后续操作全堵死。
    """
    dlg = find_captcha_dialog()
    if not dlg:
        return False

    import pathlib
    import tempfile
    import time

    # 抢到前台: 填框 + 点按钮都要求对话框是活动窗口
    force_foreground(dlg)
    time.sleep(0.3)

    for attempt in range(1, max_tries + 1):
        edit = _child_by_cid(dlg, _CID_CAPTCHA_EDIT)
        pic = _child_by_cid(dlg, _CID_CAPTCHA_IMAGE)
        ok_btn = _child_by_cid(dlg, _CID_BTN_OK)
        if not (edit and pic and ok_btn):
            logger.warning("captcha dialog 子控件不全, 放弃 (attempt=%d)", attempt)
            break

        tmp_path = None
        try:
            img = _grab_control(pic)
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as fh:
                tmp_path = fh.name
            img.save(tmp_path)
            code = _captcha_ocr(tmp_path)
        finally:
            if tmp_path:
                try:
                    pathlib.Path(tmp_path).unlink()
                except OSError:
                    pass

        if len(code) != _CAPTCHA_LEN:
            logger.warning("captcha OCR 结果不可用 (%r), 换一张重试", code)
            # 点验证码图换一张
            _win32().SendMessageW(pic, _BM_CLICK, 0, 0)
            time.sleep(0.6)
            continue

        logger.info("captcha try %d: %s", attempt, code)
        # 填框必须「先清空再写」: 同花顺这个 Edit 也是 MFC 自绘控件,
        # `set_text` / `WM_SETTEXT` / `^a{DEL}` 实测全部无效或只追加,
        # 于是第二次尝试会把新验证码拼在旧的后面 → 永远验证码错误。
        # fill_by_message 的 EM_SETSEL+WM_CLEAR+WM_CHAR 是逐轮截图 OCR
        # 校验过的唯一可靠写法 (价格框就是这么修好的)。
        if not fill_by_message(edit, code):
            fill_with_attach(edit, code)
        # 提交
        _win32().SendMessageW(ok_btn, _BM_CLICK, 0, 0)
        time.sleep(1.2)

        if not find_captcha_dialog():
            logger.info("captcha passed on attempt %d", attempt)
            return True

        # 还在: 点验证码图换一张再试
        pic = _child_by_cid(dlg, _CID_CAPTCHA_IMAGE)
        if pic:
            _win32().SendMessageW(pic, _BM_CLICK, 0, 0)
        time.sleep(0.6)

    dismiss_captcha(dlg)
    time.sleep(0.4)
    raise BrokerError(
        "同花顺弹出了拷贝验证码, 自动识别连续失败。请把同花顺窗口点出来, "
        "手动关掉验证码弹窗后再试一次"
    )


def _read_clipboard(retries: int = 5) -> str:

    """读剪贴板文本, 带重试 (另一个程序可能临时占着剪贴板)。"""
    import time

    import pywinauto.clipboard

    for _ in range(max(1, retries)):
        try:
            return pywinauto.clipboard.GetData() or ""
        except Exception as exc:  # noqa: BLE001
            logger.warning("clipboard read failed: %s", exc)
            time.sleep(0.3)
    return ""


def _clear_clipboard() -> None:
    """清空剪贴板。

    不清的话, 这一次读表的失败会读到「上一次读表成功时留下的表格」, 于是
    明明当前页没数据也会被判成有数据 (或者反过来把上一页的列当本页的列)。
    """
    try:
        import win32clipboard

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
        finally:
            win32clipboard.CloseClipboard()
    except Exception as exc:  # noqa: BLE001 - 剪贴板被别人占着时忽略
        logger.info("clear clipboard failed: %s", exc)


def _wait_clipboard(min_len: int = 8, timeout: float = 6.0) -> str:
    """轮询等剪贴板出现**有内容**的文本。

    同花顺收到复制消息后是异步往剪贴板写数据的: 立刻读往往是空串, easytrader
    原版只读一次就判失败, 于是把正常的表当成「没有数据」。这里等到有内容为止。
    """
    import time

    deadline = time.time() + max(0.5, timeout)
    last = ""
    while time.time() < deadline:
        last = _read_clipboard(retries=1)
        if len(last) >= min_len:
            return last
        time.sleep(0.25)
    return last


def build_grid_strategy(
    wait_after_copy: float = 0.8,
    expect_columns: tuple[str, ...] = (),
    renavigate=None,
):
    """构造「会自己过验证码」的 grid 读取策略。

    同花顺对「程序拷贝表格」有保护: 一复制就弹 `#32770` 验证码框, 并把剪贴板
    塞成诱饵串 `atls_LISH_drive_current`。验证码过了之后同花顺才会把真正的
    表格数据放进剪贴板 —— 所以顺序必须是「发复制 → 过验证码 → 再读剪贴板」。

    另一个坑 (v0.3.51 实测): 持仓 / 委托 / 成交三张表**共用同一个 grid 控件**,
    表格内容取决于客户端当前停在哪一页。切页慢一点就会读到上一页的数据 ——
    实测「读持仓」返回了 24 行「当日成交」的表格 (没有股票余额列, 全被映射成 0)。
    因此每张表传 `expect_columns` 做页面校验, 列不匹配就重新切页再读。

    实现上 `expect_columns` / `renavigate` 是**可变的**: 返回的实例带
    `expect(columns, renavigate)` 方法, 调用方在每次读表前设置本次期望,
    避免为三张表各建一个实例 (它们共用同一个 grid 控件)。
    """
    import time

    from easytrader import grid_strategies
    from pywinauto import win32defines

    class CaptchaAwareCopy(grid_strategies.WMCopy):
        """先发复制消息, 遇到验证码就自动过, 再读剪贴板。"""

        def __init__(self) -> None:
            super().__init__()
            self._expect: tuple[str, ...] = tuple(expect_columns)
            self._renavigate = renavigate

        def expect(self, columns: tuple[str, ...], renavigate=None) -> None:
            """设置本次读表的期望列与切页回调 (三张表共用同一实例)。"""
            self._expect = tuple(columns)
            self._renavigate = renavigate

        def _matches(self, rows: list[dict]) -> bool:
            """列名必须包含期望列, 否则说明还停在上一个页面。"""
            if not self._expect:
                return True
            if not rows:
                return False
            cols = set(rows[0].keys())
            return all(c in cols for c in self._expect)

        def get(self, control_id: int):  # noqa: D102 - 覆写父类
            grid = self._get_grid(control_id)
            last_error: Exception | None = None
            for attempt in range(1, 5):
                # 清空剪贴板: 否则会读到上一次（别的页面）的残留数据
                _clear_clipboard()
                grid.post_message(win32defines.WM_COMMAND, 0xE122, 0)
                time.sleep(wait_after_copy)
                try:
                    if pass_captcha():
                        # 过了验证码, 同花顺会把数据补进剪贴板
                        time.sleep(0.6)
                except BrokerError as exc:
                    last_error = exc
                    break
                # 同花顺是「异步」填剪贴板的: 刚发完复制消息时剪贴板往往是空的,
                # 原版只读一次就判失败。这里轮询等它真正有内容 (总预算 6 秒)。
                content = _wait_clipboard(min_len=8, timeout=6.0)
                rows = self._format_grid_data(content)
                if not rows:
                    logger.warning(
                        "grid copy attempt %d: 剪贴板无有效表格 (len=%s)",
                        attempt,
                        len(content),
                    )
                    time.sleep(0.5)
                    continue
                if self._matches(rows):
                    return rows
                # 读到了别的页面: 该页可能真的没有数据, 也可能切页还没生效。
                # 让上层重新切一次页 (renavigate), 再复制。
                logger.info(
                    "grid copy attempt %d: 列不匹配 (expect=%s got=%s), 重新切页",
                    attempt,
                    list(self._expect),
                    sorted(rows[0].keys())[:6],
                )
                if self._renavigate is not None:
                    try:
                        self._renavigate()
                    except Exception as exc:  # noqa: BLE001 - 切页失败不该盖住原错误
                        logger.warning("renavigate failed: %s", exc)
                time.sleep(0.8)
            if last_error is not None:
                raise last_error
            return []

    return CaptchaAwareCopy()



def install_foreground_shim() -> bool:
    """把 SetForegroundWindow 换成「附加输入队列再抢焦点」的版本。

    需要覆盖三处, 少一处就会在某些路径上漏掉:
      1. `pywinauto.win32functions.SetForegroundWindow` —— easytrader 的
         `utils.win_gui` 是从这里 import 的;
      2. `easytrader.utils.win_gui.SetForegroundWindow` —— 它在 import 时就把
         名字绑定了, 光改 1 不会影响已绑定的引用;
      3. `pywinauto.controls.hwndwrapper.HwndWrapper.set_focus` —— 它自己
         `import win32gui` 直接调, 不走上面两处, `type_keys` 用的就是它。

    只处理「抢焦点」失败, 其它异常照旧抛出。非 Windows 环境静默跳过。
    """
    global _SHIM_INSTALLED
    if _SHIM_INSTALLED:
        return True
    try:
        from pywinauto import win32functions
        from pywinauto.controls.hwndwrapper import HwndWrapper
    except Exception as exc:  # pragma: no cover - 非 Windows / 未装依赖
        logger.info("foreground shim skipped (pywinauto unavailable): %s", exc)
        return False

    original = win32functions.SetForegroundWindow

    def patched(window, *args, **kwargs):
        hwnd = _handle_of(window)
        if hwnd and force_foreground(hwnd):
            return True
        return original(window, *args, **kwargs)

    win32functions.SetForegroundWindow = patched
    try:
        import easytrader.utils.win_gui as win_gui

        win_gui.SetForegroundWindow = patched
    except Exception as exc:  # pragma: no cover - easytrader 未装
        logger.info("foreground shim: easytrader.win_gui not patched (%s)", exc)

    original_set_focus = HwndWrapper.set_focus

    def set_focus(self, *args, **kwargs):
        hwnd = int(getattr(self, "handle", 0) or 0)
        if hwnd and force_foreground(hwnd):
            # 自己抢到了前台, 就不必再走 pywinauto 会抛异常的那条路径。
            # 但仍要等一小会儿再返回: 紧接着的 type_keys 依赖焦点已生效,
            # pywinauto 原本在 set_focus 末尾也有这个等待。
            try:
                import time

                from pywinauto.timings import Timings

                time.sleep(Timings.after_setfocus_wait)
            except Exception:  # pragma: no cover
                pass
            return self
        return original_set_focus(self, *args, **kwargs)

    HwndWrapper.set_focus = set_focus
    _SHIM_INSTALLED = True
    logger.info("foreground shim installed (AttachThreadInput)")
    return True


def _gui_error(action: str, exc: Exception) -> "BrokerError":
    """把 easytrader/pywinauto 的原始异常翻译成用户能看懂的中文。

    实测常见的三种:
      - `(0, 'SetForegroundWindow', ...)` —— 抢不到前台焦点 (窗口被别的程序占着);
      - `float() argument ... not 'NoneType'` —— 客户端没登录 / 不在资金页面,
        Static 控件读到空串, easytrader 直接 float('') 崩掉, 完全看不出原因;
      - `Window ... is not responding` —— 客户端正忙 (切页/弹窗), 重试即可。
    """
    text = str(exc)
    if "SetForegroundWindow" in text:
        return BrokerError(
            f"{action}失败: 无法把同花顺窗口切到前台 (可能被其它程序占着)。"
            "请把同花顺客户端窗口点出来、确认已登录后重试"
        )
    if "float() argument" in text or "could not convert string to float" in text:
        return BrokerError(
            f"{action}失败: 同花顺界面数据读不到 (通常是没有登录, 或停在非「资金股票」页面)。"
            "请在客户端里完成登录并能看到资金/持仓后再点「连接」"
        )
    if "no active desktop" in text.lower():
        return BrokerError(
            f"{action}失败: 当前没有可用的桌面会话 (锁屏 / 远程桌面断开 / 切换过用户)。"
            "GUI 自动化必须有活动桌面, 请解锁屏幕后重试"
        )
    if "not responding" in text or "is not responding" in text:
        return BrokerError(f"{action}失败: 同花顺客户端正忙 (可能弹了对话框), 请稍后重试")
    if "tesseract" in text.lower():
        return BrokerError(
            f"{action}失败: 同花顺弹出了验证码窗口, 但本机缺少 OCR 组件。"
            "请把同花顺窗口点出来、手动关掉验证码弹窗后重试"
        )
    if "not a vaild window handle" in text or "InvalidWindowHandle" in text:
        return BrokerError(
            f"{action}失败: 同花顺界面正在重建 (切页/弹框), 控件句柄已失效。请稍后重试"
        )
    if "1003" in text and "ComboBox" in text:
        return BrokerError(
            f"{action}失败: 没有找到同花顺的「买入/卖出」下单页面。"
            "请确认客户端停在可交易状态 (已登录、非查询页), 稍后重试"
        )
    return BrokerError(f"{action}失败: {text}")


class LiveBroker:
    """把 easytrader 调用序列化到专用线程。"""

    def __init__(self, exe_path: str | None = None) -> None:
        self.exe_path = exe_path or DEFAULT_EXE_PATH
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._user = None  # easytrader ClientTrader, 只能在 broker 线程里碰
        self._main_title: str | None = None
        self._connected_at: str | None = None
        self._last_error: str | None = None

    # ── 线程基础设施 ────────────────────────────────────
    def _ensure_started(self) -> None:
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._loop, name="live-trader-broker", daemon=True
            )
            self._thread.start()

    def _loop(self) -> None:
        try:  # COM 必须在使用它的线程里初始化
            import pythoncom

            pythoncom.CoInitialize()
        except Exception as exc:  # pragma: no cover - 非 Windows 才会走到
            logger.warning("live broker CoInitialize skipped: %s", exc)
        while True:
            item = self._queue.get()
            if item is None:
                break
            fn, args, kwargs, future = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(fn(*args, **kwargs))
            except BaseException as exc:  # noqa: BLE001 - 原样交给调用方
                future.set_exception(exc)

    def call(self, fn, *args, timeout: float = DEFAULT_TIMEOUT, **kwargs):
        """在 broker 线程上执行 fn 并等待结果。"""
        self._ensure_started()
        future: Future = Future()
        self._queue.put((fn, args, kwargs, future))
        try:
            return future.result(timeout=timeout)
        except FutureTimeout as exc:
            raise BrokerError(f"客户端响应超时 ({timeout:.0f} 秒), 请确认同花顺未卡住") from exc

    def stop(self) -> None:
        self._queue.put(None)

    # ── 连接 ────────────────────────────────────────────
    def _expect_grid(self, user, columns: tuple[str, ...], path: list[str]) -> None:
        """在读取某张表之前, 告诉 grid 策略「这次要读哪一页」。

        持仓 / 委托 / 成交 三张表共用同一个 grid 控件: 切页没生效就会读到上一页
        的表格 (实测读持仓拿到 24 行当日成交, 全部字段缺失映射成 0)。所以每次
        读表前先登记期望列, 列不匹配时由策略回调 `path` 重新切页。
        """
        gs = getattr(user, "grid_strategy", None)
        if gs is None or not hasattr(gs, "expect"):
            return

        def _renav() -> None:
            import time

            user._switch_left_menus(path)
            time.sleep(0.4)

        gs.expect(columns, _renav)

    def _patch_trade_ops(self, user) -> None:
        """替换 easytrader 里两处按老版同花顺写死的下单逻辑。

        实测(2026-11-13, 同花顺 5.0 新版):

        1. `_set_stock_exchange_type` 找 `control_id=1003` 的 ComboBox —— 那个
           控件挂在**查询页**的容器下(父 hwnd 329000)且 `IsWindowVisible=False`,
           买入页根本不用它; 新版客户端在「证券代码」框输入代码后会自动切市场。
           于是 easytrader 每笔下单都抛
           `ElementNotFoundError {'control_id': 1003, 'class_name': 'ComboBox'}`。
           实测把这一步换成 no-op 后 `_set_trade_params` 0.31 秒通过。

        2. `_submit_trade` 找 `control_id=1006` 的 Button —— 全局有 3 个:
           两个隐藏的「确定」+ 一个可见的「买入」, pywinauto 抛
           `ElementAmbiguousError`。这里只认可见的那个。

        两处都做成实例级方法替换, 不动 site-packages。
        """

        def _main_hwnd() -> int:
            title = getattr(self, "_main_title", None)
            main = user._app.window(title=title) if title else user._app.top_window()
            return main.wrapper_object().handle

        def _wait_visible(cid: int, cls: str, timeout: float = 4.0) -> int:
            """轮询等某个**可见**控件出现, 返回 hwnd (0 = 超时)。"""
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    hwnd = _find_visible_child_deep(_main_hwnd(), cid, cls)
                except Exception:  # noqa: BLE001
                    hwnd = 0
                if hwnd:
                    return hwnd
                time.sleep(0.1)
            return 0

        def _set_exchange_smart(ttype: str) -> None:
            """有可见的交易所下拉框就选, 没有就交给客户端自动识别。"""
            try:
                hwnd = _find_visible_child_deep(_main_hwnd(), 1003, "ComboBox")
            except Exception as exc:  # noqa: BLE001
                logger.warning("live trader: 取主窗口失败, 跳过市场切换 (%s)", exc)
                return
            if not hwnd:
                # 新版布局: 输了代码就自动切市场, 这一步不需要做
                logger.info("live trader: 下单页无交易所下拉框(新版布局), 交给客户端自动识别市场")
                return
            try:
                from pywinauto.controls.hwndwrapper import HwndWrapper

                combo = HwndWrapper(hwnd)
                texts = combo.texts()
                for i, text in enumerate(texts):
                    if i == 0 and str(ttype).strip() == str(text).strip():
                        return
                    if str(ttype).strip() == str(text).strip():
                        combo.select(i - 1)
                        return
                logger.warning("live trader: 交易所下拉框没有 %r (候选 %s)", ttype, texts)
            except Exception as exc:  # noqa: BLE001
                logger.warning("live trader: 切换市场失败, 交给客户端自动识别 (%s)", exc)

        def _set_trade_params_smart(security, price, amount) -> None:
            """自己填下单表单。

            比 easytrader 原版多两件事:
            1. 只认**可见**控件 (同 ID 的隐藏控件会害死 child_window);
            2. 输入证券代码后客户端会**异步重建**价格/数量输入框, 原版只 wait(0.1)
               立刻就找 → `ElementNotFoundError {'control_id': 1033}`。这里轮询等。
            """
            from pywinauto.controls.hwndwrapper import HwndWrapper

            code = security[-6:]

            hwnd_code = _wait_visible(1032, "Edit", 4.0)
            if not hwnd_code:
                raise BrokerError("下单页找不到「证券代码」输入框, 请确认客户端停在买入/卖出页面")
            _fill(HwndWrapper(hwnd_code), code)

            # 输入代码后表单重建: 等价格/数量框真正可用再填
            deadline = time.time() + 5.0
            hwnd_price = hwnd_qty = 0
            while time.time() < deadline:
                hwnd_price = _find_visible_child_deep(_main_hwnd(), 1033, "Edit")
                hwnd_qty = _find_visible_child_deep(_main_hwnd(), 1034, "Edit")
                if hwnd_price and hwnd_qty:
                    break
                time.sleep(0.1)
            if not hwnd_price or not hwnd_qty:
                raise BrokerError("下单页的「价格/数量」输入框没有出现, 请稍后重试")

            import easyutils

            _fill(HwndWrapper(hwnd_price), str(easyutils.round_price_by_code(price, code)))
            _fill(HwndWrapper(hwnd_qty), str(int(amount)))

        def _fill(ctrl, text: str) -> None:
            """原子地「清空 + 重写」输入框。

            实测(2026-11-13, 逐轮截图 OCR 校验): 同花顺新版下单页的价格框会
            **预填**上一个值(如 12.87 / 11.83), 而 `^a{DEL}` 在这个 MFC 自绘
            Edit 上**完全不生效**, `set_edit_text` 更是毫无作用, `type_keys` 只会
            **追加** —— 于是价格变成 `12.871183`、`11.11831183`, 提交时客户端弹
            「委托价格的小数部分应为 2 位，是否继续？」的模态框, 脚本卡死, 委托
            一条也不产生。

            唯一可靠写法是 Win32 消息(见 `fill_by_message`):
            `EM_SETSEL(0,-1)` 全选 → `WM_CLEAR` → 逐字符 `WM_CHAR`。
            实测 `11118 → 1183 → 987 → 1183`, 既能清空也能覆盖。
            """
            hwnd = _handle_of(ctrl)
            if fill_by_message(hwnd, text):
                return
            # 兜底: 消息发送失败(极罕见)时才退回键盘写法, 且先尝试清空
            logger.info("live trader: fill_by_message 回退到键盘输入 (%s)", text)
            if fill_with_attach(hwnd, text):
                time.sleep(0.05)
                return
            if getattr(user, "_editor_need_type_keys", False):
                ctrl.select()
                ctrl.type_keys("^a{DEL}")
                ctrl.type_keys(text)
            else:
                ctrl.select()
                ctrl.set_edit_text(text)
            time.sleep(0.05)

        def _submit_click() -> None:
            """点当前表单里**可见**的提交按钮, 并顺手确认客户端弹出的提示框。

            实测(2026-11-13): 价格被畸形写入(如 `12.871183`)时, 客户端会弹
            `#32770` 模态框「委托价格的小数部分应为 2 位，是否继续？」(是/否)。
            easytrader 自带的 TradePopDialogHandler 只认特定文案, 这个框它不认,
            于是点完提交就**卡在模态框上** —— 外层线程等它消失、委托一条也没产生,
            表现成「trade() 返回 ok 但 entrust_no=None」。
            这里点完提交后主动扫一遍可见 `#32770`, 只点「是(&Y)」和「确定」这类
            确认按钮, 绝不点「否」「取消」以外的破坏性动作。
            """
            hwnd = _find_visible_child_deep(_main_hwnd(), 1006, "Button")
            if not hwnd:
                raise BrokerError("下单页找不到可用的提交按钮, 请确认客户端停在买入/卖出页面")
            from pywinauto.controls.hwndwrapper import HwndWrapper

            HwndWrapper(hwnd).click()
            time.sleep(0.6)
            # 先看有没有「提交失败」框 —— 有就说明这笔委托根本没被受理,
            # 必须报错。实测(2026-11-13 23:20): 柜台/中间件不可用时客户端弹
            # 「提交失败：重新连接所有ABOSS中间件失败，请确认参数配置正确。」,
            # 如果把它当噪声点掉, 上层会以为下单成功(委托表里一条也没有)。
            dlg, text = find_fatal_dialog()
            if dlg:
                readable = _decode_garbled(text)
                dismiss_fatal_dialog(dlg)
                raise BrokerError(f"客户端提交被拒: {readable}")
            auto_confirm_dialogs()
            # 委托确认框是「是/否」两段式: 上面已点「是」, 这里再查一次失败框
            dlg, text = find_fatal_dialog()
            if dlg:
                readable = _decode_garbled(text)
                dismiss_fatal_dialog(dlg)
                raise BrokerError(f"客户端提交被拒: {readable}")

        def _auto_confirm_dialogs(rounds: int = 3, wait: float = 1.2) -> int:
            return auto_confirm_dialogs(rounds=rounds, wait=wait)

        try:
            user._set_stock_exchange_type = _set_exchange_smart
            user._set_trade_params = _set_trade_params_smart
            user._submit_trade = _submit_click
        except Exception as exc:  # pragma: no cover - 实例不可写时放弃
            logger.warning("live trader: 下单补丁未能安装 (%s)", exc)

    def _do_connect(self):
        try:
            import easytrader
        except Exception as exc:  # pragma: no cover - 仅打包缺失时
            raise BrokerError(f"实盘依赖未安装 (easytrader): {exc}") from exc
        user = easytrader.use("ths")
        # 必须在 connect 之前装好: connect 本身就要抢焦点
        install_foreground_shim()
        # 客户端启动时若某个中间件连不上, 会弹一个只有「确定」的告警框并一直挂着。
        # 它不影响客户端内部状态, 但会挡在最前面让 pywinauto 找错控件/超时 ——
        # 先点掉再连, 否则后续读账户会误报「数据读不到」(2026-11-13 实测)。
        dismiss_noise_dialogs()
        # 同花顺把「程序拷贝表格」当成风险操作, 每次读持仓/委托都会弹验证码框,
        # 并把剪贴板塞成诱饵串。easytrader 自带「截图 → OCR → 填框 → 回车」的
        # 自动过验证码流程, 但它的 OCR 只走 pytesseract (需要外部 tesseract.exe)。
        # 这里换成 Windows 自带 OCR, 那条流程就能真正跑通。
        install_captcha_shim()
        # 用自建的 CaptchaAwareCopy: 发复制消息 → 自动过验证码 → 再读剪贴板。
        # easytrader 自带的 Copy/WMCopy 只读剪贴板, 遇到验证码就把诱饵串当表格。
        try:
            user.grid_strategy = build_grid_strategy()
        except Exception as exc:  # pragma: no cover - 版本差异时退回默认
            logger.warning("live trader: 自建 grid 策略不可用, 用默认 (%s)", exc)
        # 客户端被重启/升级后, 交易主窗口可能是隐藏的; 必须先还原,
        # 否则 connect 会把那个 265x29 的空 #32770 当成主窗口 (2026-11-16 实测)。
        if not ensure_main_window_visible():
            logger.warning("live trader: 没找到可见的交易主窗口, 继续尝试连接")
        try:
            user.connect(self.exe_path)
        except Exception as exc:
            raise BrokerError(
                f"连接同花顺失败: {exc}。请确认 xiadan.exe 已启动并已登录"
            ) from exc
        self._user = user
        # connect 之后 easytrader 的 _main / _main_title 可能指向那个空 #32770,
        # 这里按真实主窗口 handle 重新钉一次, 并确保标题正确。
        try:
            hwnd = ensure_main_window_visible()
            if hwnd:
                user._main = user._app.window(handle=hwnd)
                user._main_title = _top_text(hwnd) or "网上股票交易系统5.0"
        except Exception as exc:  # noqa: BLE001
            logger.warning("live trader: connect 后重新钉主窗口失败 (%s)", exc)
        try:
            self._main_title = user.main.window_text()
        except Exception:
            self._main_title = None
        if not self._main_title:
            self._main_title = "网上股票交易系统5.0"
        # 新版同花顺改了「买入/卖出」页布局, 把 easytrader 写死的两处老逻辑替换掉
        self._patch_trade_ops(user)
        from app.market_time import cn_now

        self._connected_at = cn_now().strftime("%Y-%m-%d %H:%M:%S")
        self._last_error = None
        return {"title": self._main_title, "connected_at": self._connected_at}

    def connect(self) -> dict:
        return self.call(self._do_connect, timeout=TRADE_TIMEOUT)

    def _do_disconnect(self):
        self._user = None
        self._main_title = None
        self._connected_at = None
        return True

    def disconnect(self) -> bool:
        return self.call(self._do_disconnect, timeout=10)

    @property
    def connected(self) -> bool:
        return self._user is not None

    def status(self) -> dict:
        return {
            "connected": self._user is not None,
            "exe_path": self.exe_path,
            "window_title": self._main_title,
            "connected_at": self._connected_at,
            "last_error": self._last_error,
            "thread_alive": bool(self._thread and self._thread.is_alive()),
        }

    # ── 查询 ────────────────────────────────────────────
    def _require_user(self):
        if self._user is None:
            raise BrokerError("尚未连接同花顺客户端, 请先点「连接」")
        return self._user

    # GUI 抖动类异常: 重试一次通常就过 (页面正在重建 / 句柄失效 / 控件还没画出来)
    _RETRYABLE = (
        "not a vaild window handle",
        "InvalidWindowHandle",
        "ElementNotFoundError",
        "ElementAmbiguousError",
        "not responding",
        "timed out",
        "TimeoutError",
    )

    def _reset_gui_state(self, user) -> None:
        """清掉 easytrader 内部缓存的控件句柄, 让它下次重新查找。

        真因: `clienttrader._get_left_menus_handle` 挂了 `@lru_cache()`, 缓存的是
        左侧菜单树的控件句柄。同花顺在切页/过验证码/弹框后会重建界面, 旧句柄
        变成野指针 → 抛 `InvalidWindowHandle: Handle 3412398 is not a vaild window
        handle`, 之后所有 _switch_left_menus 都失败。清缓存即可自愈。
        """
        try:
            user._get_left_menus_handle.cache_clear()
        except Exception:  # pragma: no cover - 版本差异
            pass
        # _main 是「当前最上层窗口」的延迟规格, 弹框后可能漂到别处, 重新钉回主窗口。
        # 优先按 handle 钉死: 客户端重启/窗口重现后 handle 会变, 但 title 可能
        # 同时存在多个同名窗口 (主窗口 + 隐藏的副本), 按 title 取可能取错。
        try:
            hwnd = ensure_main_window_visible()
            if hwnd:
                user._main = user._app.window(handle=hwnd)
            else:
                title = getattr(user, "_main_title", None) or self._main_title
                if title:
                    user._main = user._app.window(title=title)
                else:
                    user._main = user._app.top_window()
        except Exception:  # pragma: no cover
            pass

    def _gui_call(self, action: str, fn, *args, **kwargs):
        """执行一次 GUI 操作; 命中抖动类异常时复位界面状态并重试一次。

        每次调用前先清一次挡路的无关提示框 (见 dismiss_noise_dialogs 的说明):
        同花顺会在最前面挂一个「中间件连接失败」之类的告警, 不关掉它,
        后面所有 pywinauto 调用都可能超时或找错控件。
        """
        user = self._user
        # 锁屏时前台是 LockApp.exe, 谁都抢不到前台 → pywinauto 全线失败并报成
        # 一堆看不懂的错。这里先判一次, 直接给用户能懂的提示 (实测 2026-11-14)。
        if session_locked():
            raise BrokerError(
                f"{action}失败: 电脑屏幕处于锁定状态, 远程桌面/锁屏时无法操作同花顺窗口。"
                "请解锁屏幕(输入 Windows 密码回到桌面)后重试"
            )
        dismiss_noise_dialogs()
        try:
            return fn(*args, **kwargs)
        except BrokerError:
            raise
        except Exception as exc:
            text = str(exc)
            if not any(key in text for key in self._RETRYABLE):
                raise _gui_error(action, exc) from exc
            logger.warning("live trader: %s 抖动, 复位界面后重试 (%s)", action, text[:120])
            self._reset_gui_state(user)
            dismiss_noise_dialogs()
            time.sleep(0.6)
            try:
                return fn(*args, **kwargs)
            except BrokerError:
                raise
            except Exception as exc2:
                self._last_error = str(exc2)
                raise _gui_error(action, exc2) from exc2

    def _do_balance(self) -> dict:
        user = self._require_user()
        raw = self._gui_call("读取资金", lambda: user.balance)
        if isinstance(raw, list):
            raw = raw[0] if raw else {}
        raw = raw or {}
        return {
            "cash_available": _num(raw.get("可用金额")),
            "cash_balance": _num(raw.get("资金余额")),
            "cash_withdrawable": _num(raw.get("可取金额")),
            "market_value": _num(raw.get("股票市值")),
            "total_asset": _num(raw.get("总资产")),
            "raw": raw,
        }

    def balance(self) -> dict:
        return self.call(self._do_balance, timeout=TRADE_TIMEOUT)

    def _do_positions(self) -> list[dict]:
        user = self._require_user()
        self._expect_grid(
            user, ("证券代码", "股票余额", "可用余额"), ["查询[F4]", "资金股票"]
        )
        raw = self._gui_call("读取持仓", lambda: user.position)
        if isinstance(raw, dict):
            raw = [raw]
        rows: list[dict] = []
        for row in raw or []:
            code = str(row.get("证券代码") or "").strip()
            if not code:
                continue
            # 页面校验已在上层做; 这里再兜一层: 没有「股票余额」列说明读错了表
            if "股票余额" not in row:
                logger.warning("positions: 行缺「股票余额」列, 疑似读错页面, 丢弃")
                continue
            qty = int(_num(row.get("股票余额")))
            available = int(_num(row.get("可用余额")))
            # 冻结一律由「股票余额 − 可用余额」推导: 实测客户端 row 里即便有
            # 冻结数量列也是 0 (000547 余额 7400 / 可用 6600, 冻结列仍报 0),
            # 而可用余额才是真正可卖的权威值 (T+1 当日买入不可卖)。
            frozen = max(0, qty - available)
            market = str(row.get("交易市场") or "").strip()
            rows.append(
                {
                    "symbol": from_ths_symbol(code, market),
                    "code": code,
                    "name": str(row.get("证券名称") or "").strip(),
                    "qty": qty,
                    "available": available,
                    "frozen": frozen,
                    "avg_cost": _num(row.get("成本价")),
                    "price": _num(row.get("市价")),
                    "market_value": _num(row.get("市值")),
                    "pnl": _num(row.get("盈亏")),
                    "pnl_pct": _num(row.get("盈亏比例(%)")),
                    "day_pnl": _num(row.get("当日盈亏")),
                    "position_pct": _num(row.get("仓位占比(%)")),
                    "market": market,
                }
            )
        return rows

    def positions(self) -> list[dict]:
        return self.call(self._do_positions, timeout=TRADE_TIMEOUT)

    def _do_entrusts(self) -> list[dict]:
        user = self._require_user()
        self._expect_grid(
            user, ("证券代码", "委托数量", "委托价格"), ["查询[F4]", "当日委托"]
        )
        raw = self._gui_call("读取委托", lambda: user.today_entrusts)
        if isinstance(raw, dict):
            raw = [raw]
        # 客户端网格末尾常带一整行空行 (证券代码为空), 过滤掉
        rows: list[dict] = []
        for row in raw or []:
            if not isinstance(row, dict):
                continue
            code = str(row.get("证券代码") or "").strip()
            if not code:
                continue
            # 没有「委托数量」列说明读到的是持仓/成交页, 丢弃该行
            if "委托数量" not in row:
                logger.warning("entrusts: 行缺「委托数量」列, 疑似读错页面, 丢弃")
                continue
            market = str(row.get("交易市场") or "").strip()
            rows.append(
                {
                    "time": str(row.get("委托时间") or "").strip(),
                    "symbol": from_ths_symbol(code, market),
                    "code": code,
                    "name": str(row.get("证券名称") or "").strip(),
                    "side": _side_label(row.get("操作")),
                    "status": str(row.get("备注") or "").strip(),
                    "qty": int(_num(row.get("委托数量"))),
                    "filled_qty": int(_num(row.get("成交数量"))),
                    "price": _num(row.get("委托价格")),
                    "avg_fill_price": _num(row.get("成交均价")),
                    "cancelled_qty": int(_num(row.get("撤消数量"))),
                    "entrust_no": str(row.get("合同编号") or "").strip(),
                    "market": market,
                }
            )
        return rows

    def entrusts(self) -> list[dict]:
        return self.call(self._do_entrusts, timeout=TRADE_TIMEOUT)

    def _do_trades(self) -> list[dict]:
        user = self._require_user()
        self._expect_grid(
            user, ("证券代码", "成交数量", "成交金额"), ["查询[F4]", "当日成交"]
        )
        raw = self._gui_call("读取成交", lambda: user.today_trades)
        if isinstance(raw, dict):
            raw = [raw]
        rows: list[dict] = []
        for row in raw or []:
            if not isinstance(row, dict):
                continue
            code = str(row.get("证券代码") or "").strip()
            if not code:
                continue
            # 没有「成交数量」列说明读到的是持仓/委托页, 丢弃该行
            if "成交数量" not in row:
                logger.warning("trades: 行缺「成交数量」列, 疑似读错页面, 丢弃")
                continue
            # 成交表不带「交易市场」列, 只能按代码段推断
            rows.append(
                {
                    "time": str(row.get("成交时间") or "").strip(),
                    "symbol": from_ths_symbol(code),
                    "code": code,
                    "name": str(row.get("证券名称") or "").strip(),
                    "side": _side_label(row.get("操作")),
                    "qty": int(_num(row.get("成交数量"))),
                    "price": _num(row.get("成交均价")),
                    "amount": _num(row.get("成交金额")),
                    "entrust_no": str(row.get("合同编号") or "").strip(),
                    "trade_no": str(row.get("成交编号") or "").strip(),
                    "entrust_time": str(row.get("委托时间") or "").strip(),
                }
            )
        return rows

    def trades(self) -> list[dict]:
        return self.call(self._do_trades, timeout=TRADE_TIMEOUT)

    def _do_cancel_all(self) -> dict:
        """全撤当日委托 —— 自己实现, 不用 easytrader 的 cancel_all_entrusts。

        easytrader 的实现有三处对不上这版客户端 (逐项实测):

        1. `top_window()` 在某次提示后会返回 **`TopWndTips`**(一个 0 子控件的
           提示窗), 而确认框是另一个 `#32770` → 在错的窗口里找按钮必失败,
           抛 `ElementNotFoundError {'best_match': '是(Y)'}`。
        2. 按钮文本实际是 **`是(Y)`**(无 `&`), 但代码里写的是 `是(Y)`,
           且它用的是 `w["是(Y)"]` 这种按标题取控件的写法, 匹配不到隐藏项时
           直接抛异常。
        3. 撤单页有 **两个** `cid=30001` 的「全撤」按钮(`全撤(Z /)` 可见、
           `全撤1(Z /)` 隐藏), `title_re="全撤.*"` 会歧义。

        这里改成: 枚举整棵子树找**可见**的 `cid=30001 Button` → 点它 → 再枚举
        所有可见 `#32770`/`TopWndTips`, 找到含「您确认要撤销」的那个, 点里面
        可见的 `cid=1764`(是) 或文本以「是」开头的 Button。
        """
        user = self._require_user()

        def _run() -> dict:
            # 1) 切到撤单页
            if hasattr(user, "_get_left_menus_handle"):
                try:
                    user._get_left_menus_handle.cache_clear()
                except Exception:  # noqa: BLE001
                    pass
            user._switch_left_menus(["撤单[F3]"])
            time.sleep(0.6)

            main_hwnd = _handle_of(user._app.top_window())
            if not main_hwnd:
                raise BrokerError("撤单失败: 找不到同花顺主窗口")

            # 2) 点可见的「全撤」
            btn = _find_visible_child_deep(main_hwnd, _CID_CANCEL_ALL, "Button", 6)
            if not btn:
                # 没有挂单时客户端可能不渲染这个按钮 —— 不算错误
                logger.info("live trader: 撤单页没有可见的「全撤」按钮, 视为无单可撤")
                return {"ok": True, "cancelled": 0}
            if _BM_CLICK_ASYNC:
                # PostMessage: 立刻返回, 模态确认框交给下面 _confirm_cancel 处置
                _win32().PostMessageW(btn, _BM_CLICK, 0, 0)
            else:
                _win32().SendMessageW(btn, _BM_CLICK, 0, 0)
            time.sleep(1.0)

            # 3) 处置确认框 (点「是」)
            confirmed = self._confirm_cancel()
            if not confirmed:
                logger.info("live trader: 点全撤后没有出现确认框 (可能本来就没有挂单)")

            # 4) 兜掉后续提示框 (如「已全部撤单」)
            auto_confirm_dialogs(rounds=2, wait=0.6)
            return {"ok": True, "confirmed": bool(confirmed)}

        try:
            return self._gui_call("撤单", _run)
        finally:
            auto_confirm_dialogs(rounds=1, wait=0.3)

    def _confirm_cancel(self, tries: int = 8) -> bool:
        """等撤单确认框出现并点「是」。

        确认框文案实测有两种 (全撤 / 双击单笔), 见 `_CANCEL_CONFIRM_HINTS`。
        框里还有个「改单」按钮, 所以只点以「是」开头的 Button, 避免误操作。
        """
        user32 = _win32()
        for _ in range(tries):
            for dlg in _visible_dialogs():
                texts = " ".join(_win_text(k) for k in _enum_children(dlg))
                if not any(h in texts for h in _CANCEL_CONFIRM_HINTS):
                    continue
                yes = 0
                # 先按已知 cid 找, 再按文本前缀兜底
                cand = _child_by_cid_visible(dlg, _CID_BTN_YES, "Button")
                if cand and _win_text(cand).startswith(_CANCEL_YES_PREFIX):
                    yes = cand
                if not yes:
                    for k in _enum_children(dlg):
                        if _win_class(k) != "Button":
                            continue
                        if not user32.IsWindowVisible(k):
                            continue
                        if _win_text(k).startswith(_CANCEL_YES_PREFIX):
                            yes = k
                            break
                if not yes:
                    continue
                force_foreground(dlg)
                time.sleep(0.25)
                # 同「全撤」: 用 PostMessage, 免得弹窗处理再嵌套模态时卡住线程
                user32.PostMessageW(yes, _BM_CLICK, 0, 0)
                time.sleep(1.2)
                logger.info("live trader: 撤单确认框已点「是」")
                return True
            time.sleep(0.5)
        return False

    def cancel_all(self) -> dict:
        return self.call(self._do_cancel_all, timeout=TRADE_TIMEOUT)

    # ── 下单 ────────────────────────────────────────────
    def _prepare_trade_page(self, user, side: str) -> None:
        """切到买入/卖出页, 并等下单控件真正就绪。

        easytrader 的 `buy()` 内部只做 `_switch_left_menus(["买入[F1]"])` 然后
        立刻 child_window(1003)，实测这一步偶发找不到控件 —— 从「查询」页切到
        「买入」页时页面要重建，且 `_get_left_menus_handle` 的 lru_cache 可能还
        拿着上一轮的野句柄。这里先清缓存、切页、轮询等 1003 出现，再交给
        easytrader 自己走完整流程。
        """
        path = ["买入[F1]"] if side == "buy" else ["卖出[F2]"]
        if not hasattr(user, "_switch_left_menus"):
            # 替身 / 非 GUI 客户端: 没有页面可切, 直接交给 easytrader
            return
        last: Exception | None = None
        for attempt in (1, 2):
            try:
                user._get_left_menus_handle.cache_clear()
            except Exception:  # pragma: no cover - 版本差异
                pass
            try:
                user._switch_left_menus(path)
            except Exception as exc:  # noqa: BLE001
                last = exc
                logger.warning("live trader: 切到%s页失败 (%s), 复位重试", side, str(exc)[:80])
                self._reset_gui_state(user)
                time.sleep(0.5)
                continue
            # 等下单页控件就绪: 交易所下拉框 + 代码/价格/数量输入框
            deadline = time.time() + 6.0
            while time.time() < deadline:
                try:
                    ok = user._main.child_window(
                        control_id=1003, class_name="ComboBox"
                    ).exists(timeout=0.2)
                    if ok:
                        return
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.2)
            last = BrokerError("下单页控件未就绪")
            self._reset_gui_state(user)
            time.sleep(0.5)
        if last is not None:
            raise _gui_error("打开下单页", last)

    def _do_trade(self, side: str, symbol: str, price: float, qty: int) -> dict:
        user = self._require_user()
        ths = to_ths_symbol(symbol)
        if not ths:
            raise BrokerError(f"无法识别的证券代码: {symbol}")
        if qty <= 0:
            raise BrokerError("委托数量必须大于 0")
        if price <= 0:
            raise BrokerError("委托价格必须大于 0")
        if side not in ("buy", "sell"):
            raise BrokerError(f"不支持的买卖方向: {side}")
        # 下单前先清掉挡路的无关提示框: 实测一个「中间件连接失败」告警框
        # 一直挂在最前面时, 切页能成功、填表能成功, 但点提交会被它挡住,
        # 报「下单页找不到可用的提交按钮」(2026-11-13 22:52 实测)。
        dismiss_noise_dialogs()
        self._prepare_trade_page(user, side)
        try:
            # 直接调 trade(): buy()/sell() 的第一句会再 _switch_left_menus 一次,
            # 重复切到同一页会重建界面, 紧接着 child_window(1003) 正好撞上重建窗口
            # → ElementNotFoundError。页面已由 _prepare_trade_page 切好并等到就绪。
            result = user.trade(ths, price=price, amount=qty)
        except BrokerError:
            raise
        except Exception as exc:
            text = str(exc)
            # 抖动类 (页面重建中 / 句柄失效 / 控件没画出来): 复位后整笔重试一次
            if any(key in text for key in self._RETRYABLE):
                logger.warning(
                    "live trader: 下单页面抖动, 复位界面后重试 (%s)", text[:120]
                )
                self._reset_gui_state(user)
                dismiss_noise_dialogs()
                time.sleep(0.6)
                self._prepare_trade_page(user, side)
                try:
                    result = user.trade(ths, price=price, amount=qty)
                except Exception as exc2:
                    message = str(exc2) or exc2.__class__.__name__
                    self._last_error = message
                    raise BrokerError(f"客户端拒绝委托: {message}") from exc2
            else:
                # easytrader 的 TradeError 里就是客户端弹窗原文, 直接给用户看
                message = text or exc.__class__.__name__
                self._last_error = message
                raise BrokerError(f"客户端拒绝委托: {message}") from exc
        entrust_no = None
        if isinstance(result, dict):
            entrust_no = result.get("entrust_no")
        # easytrader 的 trade() 返回的是「弹窗处理结果」, 正常提交时里面并没有
        # 合同编号(实测 2026-11-13 一直是 None, 但委托其实已经挂出去了)。
        # 这里自己回查一次当日委托, 把合同号补上 —— 上层要用它做幂等和展示。
        if not entrust_no:
            entrust_no = self._lookup_entrust_no(symbol, side, price, qty)
        # 兜底: 没有合同号可能是「没提交上去」而不是「提交了但客户端没回号」。
        # 再确认一次有没有残留的失败框, 有就报错, 绝不返回 ok=True。
        dlg, text = find_fatal_dialog()
        if dlg:
            readable = _decode_garbled(text)
            dismiss_fatal_dialog(dlg)
            self._last_error = readable
            raise BrokerError(f"客户端提交被拒: {readable}")
        return {"ok": True, "entrust_no": entrust_no, "ths_symbol": ths}

    def _lookup_entrust_no(
        self, symbol: str, side: str, price: float, qty: int, tries: int = 6
    ) -> str | None:
        """在下单后回查当日委托, 找出刚提交那一笔的合同编号。

        只匹配「同代码 + 同方向 + 同价格 + 同数量」且未撤/未废的行, 取最后一条。
        查不到就返回 None(不影响下单本身已经成功这个事实)。
        """
        user = self._require_user()
        for i in range(tries):
            try:
                rows = user.today_entrusts
            except Exception as exc:  # noqa: BLE001 - 回查失败不能影响下单结果
                logger.info("live trader: 回查委托失败 (%s), 合同号留空", exc)
                return None
            for row in reversed(rows or []):
                try:
                    if str(row.get("证券代码") or "").strip() != symbol.split(".")[0]:
                        continue
                    if _side_label(row.get("操作")) != side:
                        continue
                    if abs(_num(row.get("委托价格")) - price) > 1e-6:
                        continue
                    if int(_num(row.get("委托数量"))) != int(qty):
                        continue
                    status = str(row.get("备注") or "")
                    if "撤" in status or "废" in status:
                        continue
                    no = str(row.get("合同编号") or "").strip()
                    if no:
                        return no
                except (TypeError, ValueError):
                    continue
            time.sleep(0.4)
        return None

    def trade(self, side: str, symbol: str, price: float, qty: int) -> dict:
        return self.call(
            self._do_trade, side, symbol, float(price), int(qty), timeout=TRADE_TIMEOUT
        )
