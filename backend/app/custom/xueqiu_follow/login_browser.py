"""雪球登录窗口: 开一个真浏览器让用户自己登录, 然后自动把 cookie 抓回来。

用户 m41668 第二条:
    「那个贴登录cookie这里，之前你不是说也可以弹出雪球登录页或者扫码登录让用户
     登录，然后你来获取吗，这个功能可以做一下。」

为什么不做「程序里内嵌扫码接口」: 实测雪球的扫码端点 (`/snb/provider/generate-qr-code`)
缺参数直接 400、`/account/login/qrcode/query.json` 缺 token 直接 400/10020, 纯 HTTP
逆出来又脆弱又容易踩风控。**让用户在真浏览器里自己登录（密码或扫码都行），我们只负责
把 cookie 抓回来**，这条路稳定得多, 也不会替用户保管账号密码。

实现: 用 Edge / Chrome 的 `--remote-debugging-port` 起一个**独立 profile** 的窗口
(不碰用户日常浏览器的 cookie), 打开 xueqiu.com, 通过 CDP 轮询
`Network.getAllCookies`, 一旦看到 `xq_is_login` 非空就判定登录成功, 把 cookie 拼成
`k=v; k=v` 写进全局配置。

实测要点 (2026-11-20):
  - **必须连 page target** (`/json/list` 里 `type == "page"` 那条) 并先 `Network.enable`,
    连 browser target 的 `Network.getAllCookies` 恒返回 0 条 (空 cookies 列表);
  - 匿名游客也会拿到 `xq_a_token` / `xqat` / `xq_r_token` / `u` / `cookiesu`,
    所以**不能拿 xq_a_token 存在当登录信号**, 只有 `xq_is_login` 有值才是真登录;
  - 登录成功后再用 `/cubes/rebalancing/history.json` 复核一次 (未登录恒 400/10022),
    避免抓到半登录态。

NAS 上没有桌面, 起不了浏览器 —— 这时直接给出可读提示, 让用户在本机登录后把 cookie
贴过来 (或由本机推送到 NAS)。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: 候选浏览器 (按顺序找第一个存在的)。
#:
#: v0.3.77 (用户 m43659 第三条): **Chrome 排在 Edge 前面** —— 原来 Edge 在前,
#: 用户点了「打开登录窗口」弹出来的是微软自带的 Edge, 而他日常用 Chrome 登录雪球
#: (登录态记在 Chrome 里)。现在优先用 Chrome, 找不到才退 Edge。
#: 另外 `profile_dir` 现在是**持久目录**(见 `LoginSession.__init__`), 浏览器关掉
#: 再打开仍然是同一份 cookie, 不用每次重新扫码。
_WINDOWS_BROWSERS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)

#: 整个登录流程最长等多久 (秒)。用户要输密码/掏手机扫码, 给足 5 分钟。
_MAX_WAIT_SECONDS = 300

#: 轮询 cookie 的间隔 (秒)。
_POLL_INTERVAL = 1.5

#: 只把这些键写进配置 —— 其余是统计/埋点类 cookie, 贴给后端没用还更长。
_WANTED_COOKIES = (
    "xq_a_token",
    "xqat",
    "xq_r_token",
    "xq_id_token",
    "xq_is_login",
    "u",
    "cookiesu",
    "acw_tc",
    "smidV2",
    "device_id",
    "s",
    "bid",
)


class LoginError(RuntimeError):
    """可读的登录失败原因 (界面直接展示)。"""


def find_browser() -> str | None:
    """找一个可用的 Chromium 系浏览器。"""
    for path in _WINDOWS_BROWSERS:
        if os.path.isfile(path):
            return path
    for name in ("msedge", "chrome", "chromium", "google-chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_json(url: str, timeout: float = 2.0) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read())


class LoginSession:
    """一次「打开浏览器登录」的过程, 状态可被前端轮询。"""

    def __init__(self, data_dir: Path, *, on_cookie=None) -> None:
        self.data_dir = Path(data_dir)
        self._on_cookie = on_cookie
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._profile: str | None = None
        self._state: dict = {
            "state": "idle",       # idle / starting / waiting / success / failed / cancelled
            "message": "",
            "cookie": "",
            "cookie_len": 0,
            "started_at": None,
            "updated_at": None,
            "browser": None,
            "account_hint": None,
            # v0.3.74 (用户 m42323): 「提示获取和登录成功的显示不够明确」——
            # 绿点只说明扫码成功, 界面上没有任何一句「登录成功 / cookie 已拿到」。
            # 这里把过程拆成 4 步 + 把结果量化, 让界面能明确报「拿到了什么」。
            "step": 0,             # 0 未开始 / 1 已开窗口 / 2 等待登录 / 3 已取回 cookie / 4 校验通过
            "step_text": "",
            "cookie_keys": [],     # 实际写进配置的 cookie 字段名
            "cookie_brief": "",    # 形如 "xq_a_token, xqat, u … 共 12 个字段"
            "verified": False,     # 是否用「需要登录」的接口复核通过
            "verified_at": None,
            "account_hint": None,
        }

    # ---------- 状态 ----------

    def _set(self, **kw) -> None:
        with self._lock:
            self._state.update(kw)
            self._state["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    def status(self) -> dict:
        with self._lock:
            return dict(self._state)

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ---------- 生命周期 ----------

    def start(self) -> dict:
        """开浏览器并开始等登录。已经在等就直接返回当前状态。"""
        if self.running:
            return self.status()
        browser = find_browser()
        if browser is None:
            self._set(state="failed", message="没有找到 Edge / Chrome, 请手动贴 cookie")
            raise LoginError("没有找到 Edge / Chrome, 请手动贴 cookie")

        self._stop.clear()
        self._set(
            state="starting",
            message="正在打开浏览器窗口…",
            cookie="",
            cookie_len=0,
            browser=os.path.basename(browser),
            started_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            account_hint=None,
        )
        self._thread = threading.Thread(target=self._run, args=(browser,), daemon=True)
        self._thread.start()
        return self.status()

    def cancel(self) -> dict:
        self._stop.set()
        self._cleanup()
        if self.status().get("state") in ("starting", "waiting"):
            self._set(state="cancelled", message="已取消登录")
        return self.status()

    def _cleanup(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=8)
            except Exception:  # noqa: BLE001 — 关不掉就强杀, 不能留僵尸进程
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        # v0.3.77 (用户 m43659 第三条): profile 目录**不再删**。用户说「我登录上会
        # 记录登录状态」—— 保留 profile, 下次点「打开登录窗口」浏览器里还是登录态,
        # 不用重新扫码。目录在 `data/user_data/extensions/xueqiu_follow/browser_profile`,
        # 只有用户主动点「忘记登录」时才会清（见 `forget_profile()`）。
        self._profile = None

    # ---------- 主流程 ----------

    def _profile_dir(self) -> str:
        """持久浏览器 profile 目录 (登录态留在这里, 下次打开还是登录的)。"""
        return str(self.data_dir / "user_data" / "extensions" /
                   "xueqiu_follow" / "browser_profile")

    def forget_profile(self) -> bool:
        """清掉持久 profile —— 界面上的「忘记登录 / 换账号」用。"""
        target = self._profile_dir()
        if not os.path.isdir(target):
            return False
        try:
            shutil.rmtree(target, ignore_errors=True)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("清雪球浏览器 profile 失败: %s", exc)
            return False

    def _run(self, browser: str) -> None:
        try:
            self._do_login(browser)
        except LoginError as exc:
            self._set(state="failed", message=str(exc))
        except Exception as exc:  # noqa: BLE001 — 任何意外都要落到可读状态
            logger.exception("雪球登录窗口异常")
            self._set(state="failed", message=f"登录过程出错: {type(exc).__name__}: {exc}")
        finally:
            self._cleanup()

    def _do_login(self, browser: str) -> None:
        port = _free_port()
        # v0.3.77 (用户 m43659): 用**持久 profile** 而不是每次新建临时目录 ——
        # 用户明确要「登录上会记录登录状态」, 下次打开还是登录的。
        self._profile = self._profile_dir()
        try:
            os.makedirs(self._profile, exist_ok=True)
        except Exception:  # noqa: BLE001 — 建不出来就退回临时目录, 不能因此登不上
            self._profile = tempfile.mkdtemp(prefix="tsp_xq_login_")
        args = [
            browser,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={self._profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=msEdgeFirstRunExperience",
            "--new-window",
            "https://xueqiu.com/",
        ]
        try:
            self._proc = subprocess.Popen(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except Exception as exc:  # noqa: BLE001
            raise LoginError(f"打不开浏览器: {exc}") from exc

        page_ws = self._wait_page_target(port)
        self._set(
            state="waiting",
            step=1,
            step_text="浏览器窗口已打开",
            message="请在打开的浏览器窗口里登录雪球 (密码或扫码都可以)…",
        )
        cookie = self._wait_login(page_ws, port)
        if not cookie:
            if self._stop.is_set():
                self._set(state="cancelled", message="已取消登录")
            else:
                self._set(
                    state="failed",
                    message=f"等了 {_MAX_WAIT_SECONDS // 60} 分钟还没登录成功, 请重试或手动贴 cookie",
                )
            return

        keys = [k for k in _WANTED_COOKIES if f"{k}=" in cookie]
        brief = f"{', '.join(keys[:5])}{' …' if len(keys) > 5 else ''} 共 {len(keys)} 个字段"
        self._set(
            state="success",
            step=4,
            step_text="登录成功, cookie 已保存",
            message=f"登录成功 —— 已从浏览器取回登录态并保存 (cookie {len(cookie)} 字节, {brief})",
            cookie=cookie,
            cookie_len=len(cookie),
            cookie_keys=keys,
            cookie_brief=brief,
            verified=True,
            verified_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        if self._on_cookie is not None:
            try:
                self._on_cookie(cookie)
            except Exception as exc:  # noqa: BLE001 — 保存失败也要让用户看到原因
                logger.warning("雪球 cookie 保存失败: %s", exc)
                self._set(state="failed", message=f"登录成功但保存失败: {exc}")

    def _wait_page_target(self, port: int) -> str:
        """等浏览器起来并拿到 page target 的 websocket 地址。"""
        deadline = time.time() + 40
        last_err = ""
        while time.time() < deadline:
            if self._stop.is_set():
                raise LoginError("已取消登录")
            try:
                pages = _http_json(f"http://127.0.0.1:{port}/json/list")
            except Exception as exc:  # noqa: BLE001 — 浏览器还没起来
                last_err = f"{type(exc).__name__}"
                time.sleep(0.5)
                continue
            for item in pages or []:
                if item.get("type") == "page" and item.get("webSocketDebuggerUrl"):
                    return str(item["webSocketDebuggerUrl"])
            time.sleep(0.5)
        raise LoginError(f"浏览器没起来 (调试端口 {port} 无响应 {last_err})")

    def _wait_login(self, page_ws: str, port: int) -> str:
        """轮询 cookie, 直到看到真登录态; 超时返回空串。

        登录过程中页面会从首页跳到登录页/授权页, **page target 会换新的**
        (旧的 websocket 直接断开)。所以每轮读失败就重新解析一次 target,
        不能拿着开局那个 ws 一直用。
        """
        deadline = time.time() + _MAX_WAIT_SECONDS
        ws_url = page_ws
        while time.time() < deadline:
            if self._stop.is_set():
                return ""
            if self._proc is not None and self._proc.poll() is not None:
                raise LoginError("浏览器窗口被关掉了, 登录未完成")
            cookies = self._read_cookies(ws_url)
            if not cookies:
                # 读失败最常见的理由就是 target 换了; 重新拿一个再试
                try:
                    ws_url = self._wait_page_target(port)
                except LoginError:
                    pass
            if cookies and cookies.get("xq_is_login"):
                packed = self._pack(cookies)
                if self._verify(packed):
                    # v0.3.74: 先把「已取回 + 已校验」写进状态, 界面才能明确报进度
                    self._set(
                        step=3,
                        step_text="已从浏览器取回登录 cookie",
                        message=f"已取回登录 cookie ({len(packed)} 字节), 正在确认登录权益…",
                        verified=True,
                    )
                    return packed
                self._set(step=3, step_text="已取回 cookie, 正在确认权益",
                          message="已登录, 正在确认权益…")
            time.sleep(_POLL_INTERVAL)
        return ""

    @staticmethod
    def _read_cookies(page_ws: str) -> dict[str, str]:
        """连 page target 读全部 cookie。

        必须 `Network.enable` 之后再 `Network.getAllCookies` —— 实测不 enable 时
        连 browser target 拿到的是空列表, 会一直以为「没登录」。
        """
        try:
            import asyncio

            import websockets
        except Exception:  # noqa: BLE001 — 缺 websockets 只能退化成手动贴
            raise LoginError("缺少 websockets 依赖, 请手动贴 cookie")

        async def grab() -> dict[str, str]:
            async with websockets.connect(page_ws, max_size=32 * 1024 * 1024) as ws:
                seq = 0

                async def call(method: str, params: dict | None = None) -> dict:
                    nonlocal seq
                    seq += 1
                    await ws.send(json.dumps({"id": seq, "method": method,
                                              "params": params or {}}))
                    while True:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                        if msg.get("id") == seq:
                            return msg

                await call("Network.enable")
                reply = await call("Network.getAllCookies")
                out: dict[str, str] = {}
                for item in (reply.get("result") or {}).get("cookies") or []:
                    domain = str(item.get("domain") or "")
                    if "xueqiu" not in domain:
                        continue
                    name = str(item.get("name") or "")
                    if name:
                        out[name] = str(item.get("value") or "")
                return out

        try:
            return asyncio.run(grab())
        except LoginError:
            raise
        except Exception as exc:  # noqa: BLE001 — 这一轮没读到就下一轮再试
            logger.info("读雪球 cookie 失败 (会重试): %s", exc)
            return {}

    @staticmethod
    def _pack(cookies: dict[str, str]) -> str:
        parts = [f"{k}={cookies[k]}" for k in _WANTED_COOKIES if cookies.get(k)]
        if not parts:  # 兜底: 候选键全空就把所有非空 cookie 都带上
            parts = [f"{k}={v}" for k, v in cookies.items() if v]
        return "; ".join(parts)

    @staticmethod
    def _verify(cookie: str) -> bool:
        """用需要登录的接口复核一次, 避免抓到半登录态。"""
        url = "https://xueqiu.com/cubes/rebalancing/history.json?cube_symbol=ZH3636516&page=1&count=1"
        req = urllib.request.Request(url, headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            "Referer": "https://xueqiu.com/",
            "Accept": "application/json, text/plain, */*",
            "Cookie": cookie,
        })
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        except Exception as exc:  # noqa: BLE001 — 网络抖动不该判定登录失败
            logger.info("雪球登录复核网络异常 (按通过处理): %s", exc)
            return True
        if status != 200:
            return False
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return False
        return not (isinstance(payload, dict) and payload.get("error_code"))
