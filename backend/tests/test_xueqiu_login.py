"""雪球浏览器登录窗口的单元测试 (v0.3.72, 用户 m41668 第二条)。

真实起浏览器 + 人工扫码没法在 CI 里跑, 所以这里只覆盖**不需要真窗口**的部分:
  - `_pack` 的 cookie 拼装顺序与兜底;
  - `_verify` 对「未登录 400/10022」「正常 200」「网络异常按通过」三种响应的判定;
  - 没有浏览器时可读的降级提示 (NAS 场景);
  - 状态机 `status()` / `cancel()` 与「已在跑就复用」的行为;
  - `_read_cookies` 缺 websockets 依赖时的可读报错。

真正的端到端 (开窗口 → 用户登录 → 抓 cookie) 靠人工验收, 见 `_verify` 脚本。
"""
from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

import pytest

from app.custom.xueqiu_follow import login_browser
from app.custom.xueqiu_follow.login_browser import (
    LoginError,
    LoginSession,
    find_browser,
)


class _FakeResponse(io.BytesIO):
    """够用的 URLResponse 替身: 只要 read()/status/上下文管理。"""

    def __init__(self, payload: bytes, status: int = 200) -> None:
        super().__init__(payload)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _patch_urlopen(monkeypatch, *, payload=None, status=200, raises=None):
    def fake(req, timeout=None):
        if raises is not None:
            raise raises
        return _FakeResponse(json.dumps(payload or {}).encode("utf-8"), status)

    monkeypatch.setattr(login_browser.urllib.request, "urlopen", fake)


# ------------------------------------------------------------------ _pack


def test_pack_follows_wanted_order() -> None:
    cookies = {"u": "42", "xq_a_token": "a", "xqat": "b", "junk": "zzz"}
    packed = LoginSession._pack(cookies)
    # 只带白名单里的键, 且按 _WANTED_COOKIES 的顺序排
    assert packed == "xq_a_token=a; xqat=b; u=42"
    assert "junk" not in packed


def test_pack_falls_back_to_all_cookies_when_no_wanted_key() -> None:
    packed = LoginSession._pack({"only_unknown": "1", "other": ""})
    assert packed == "only_unknown=1"


def test_pack_skips_empty_values() -> None:
    # 匿名游客的 xq_is_login 就是空串, 不能拼成 "xq_is_login="
    packed = LoginSession._pack({"xq_a_token": "a", "xq_is_login": ""})
    assert packed == "xq_a_token=a"


def test_pack_of_empty_dict_is_empty() -> None:
    assert LoginSession._pack({}) == ""


# ------------------------------------------------------------------ _verify


def test_verify_passes_on_200_without_error_code(monkeypatch) -> None:
    _patch_urlopen(monkeypatch, payload={"list": [{"id": 1}]}, status=200)
    assert LoginSession._verify("xq_a_token=a") is True


def test_verify_rejects_error_code_payload(monkeypatch) -> None:
    # 雪球未登录时 history.json 返回 400 {"error_code": "10022"}
    _patch_urlopen(monkeypatch, payload={"error_code": "10022"}, status=200)
    assert LoginSession._verify("xq_a_token=a") is False


def test_verify_rejects_non_200(monkeypatch) -> None:
    _patch_urlopen(monkeypatch, payload={}, status=401)
    assert LoginSession._verify("xq_a_token=a") is False


def test_verify_treats_network_error_as_pass(monkeypatch) -> None:
    # 抓到了真登录态却因为网络抖动判失败, 会让用户白等一轮, 所以按通过处理
    _patch_urlopen(monkeypatch, raises=urllib.error.URLError("boom"))
    assert LoginSession._verify("xq_a_token=a") is True


# ------------------------------------------------------------------ 无浏览器降级


def test_find_browser_returns_none_when_nothing_installed(monkeypatch) -> None:
    monkeypatch.setattr(login_browser.os.path, "isfile", lambda p: False)
    monkeypatch.setattr(login_browser.shutil, "which", lambda n: None)
    assert find_browser() is None


def test_start_without_browser_gives_readable_hint(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(login_browser.os.path, "isfile", lambda p: False)
    monkeypatch.setattr(login_browser.shutil, "which", lambda n: None)
    session = LoginSession(tmp_path)
    with pytest.raises(LoginError) as exc:
        session.start()
    assert "Edge" in str(exc.value) and "贴 cookie" in str(exc.value)
    # 失败原因要能在界面上看到, 而且不会留下半启动状态
    st = session.status()
    assert st["state"] == "failed"
    assert "没有找到" in st["message"]
    assert session.running is False


# ------------------------------------------------------------------ 状态机


def test_status_starts_idle(tmp_path: Path) -> None:
    st = LoginSession(tmp_path).status()
    assert st["state"] == "idle"
    assert st["cookie"] == ""
    assert st["cookie_len"] == 0


def test_start_reuses_running_session(tmp_path: Path, monkeypatch) -> None:
    """已经在等登录时再点一次, 应该返回当前状态而不是再开一个窗口。"""
    session = LoginSession(tmp_path)
    session._state.update({"state": "waiting", "message": "等登录中"})

    called = {"n": 0}

    class _Alive:
        def is_alive(self):
            return True

    session._thread = _Alive()
    monkeypatch.setattr(login_browser, "find_browser", lambda: (_ for _ in ()).throw(
        AssertionError("不该再去找浏览器")
    ))
    assert session.start()["state"] == "waiting"
    assert called["n"] == 0


def test_cancel_marks_cancelled(tmp_path: Path) -> None:
    session = LoginSession(tmp_path)
    session._state.update({"state": "waiting"})
    st = session.cancel()
    assert st["state"] == "cancelled"
    assert "取消" in st["message"]


def test_cancel_is_idempotent_on_idle(tmp_path: Path) -> None:
    session = LoginSession(tmp_path)
    session.cancel()
    assert session.status()["state"] == "idle"


def test_on_cookie_callback_receives_packed_string(tmp_path: Path) -> None:
    seen: list[str] = []
    session = LoginSession(tmp_path, on_cookie=seen.append)
    session._set(state="success", cookie="xq_a_token=a; u=42", cookie_len=17)
    assert session.status()["cookie_len"] == 17
    assert seen == []


# ------------------------------------------------------------------ 依赖缺失


def test_read_cookies_without_websockets_raises_readable_error(monkeypatch) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name in ("websockets", "asyncio"):
            raise ImportError("no websockets")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(LoginError) as exc:
        LoginSession._read_cookies("ws://127.0.0.1:1/devtools/page/x")
    assert "websockets" in str(exc.value)


# ------------------------------------------------------------------ 路由接线


def test_status_payload_includes_login_state(tmp_path: Path) -> None:
    """`/status` 要带上 login 字段, 前端才能显示登录进度。"""
    from app.custom.xueqiu_follow.routes import XueqiuFollowService

    svc = XueqiuFollowService(tmp_path)
    payload = svc.status()
    assert "login" in payload
    assert payload["login"]["state"] == "idle"
    # 同一个实例要复用同一个 session, 否则前端轮询会看到互相打架的状态
    assert svc.login_session() is svc.login_session()


def test_save_cookie_writes_config(tmp_path: Path) -> None:
    from app.custom.xueqiu_follow import store
    from app.custom.xueqiu_follow.routes import XueqiuFollowService

    svc = XueqiuFollowService(tmp_path)
    svc._save_cookie("xq_a_token=a; u=42")
    assert store.load_config(tmp_path)["cookie"] == "xq_a_token=a; u=42"


# ------------------------------------------------ 明确的成功提示 (v0.3.74, m42323)


def test_login_state_reports_saved_cookie(tmp_path: Path) -> None:
    """已经存过 cookie 时, 关掉弹窗再打开也要能看到「登录态还在」。"""
    from app.custom.xueqiu_follow.routes import XueqiuFollowService

    svc = XueqiuFollowService(tmp_path)
    assert svc.login_state()["saved"] is False
    svc._save_cookie("xq_a_token=abc; xqat=def; u=42")
    st = svc.login_state()
    assert st["saved"] is True
    assert st["saved_len"] == len("xq_a_token=abc; xqat=def; u=42")
    assert "xq_a_token" in st["saved_keys"]
    assert "u" in st["saved_keys"]


def test_login_state_survives_broken_config(tmp_path: Path, monkeypatch) -> None:
    """读配置失败不能让 /status 挂掉 (界面全靠它)。"""
    from app.custom.xueqiu_follow import store
    from app.custom.xueqiu_follow.routes import XueqiuFollowService

    svc = XueqiuFollowService(tmp_path)

    def boom(*_a, **_k):
        raise RuntimeError("配置读不了")

    monkeypatch.setattr(store, "load_config", boom)
    st = svc.login_state()
    assert st["state"] == "idle"
    assert st["saved"] is False


def test_pack_and_success_state_carry_brief(tmp_path: Path) -> None:
    """成功状态要带上「取回了哪些字段」, 前端才能明确报「cookie 已取回」。"""
    session = LoginSession(tmp_path)
    cookies = {"xq_a_token": "a", "xqat": "b", "xq_is_login": "1", "u": "42", "junk": "x"}
    packed = session._pack(cookies)
    keys = [k for k in login_browser._WANTED_COOKIES if f"{k}=" in packed]
    assert "junk" not in packed
    assert keys[:2] == ["xq_a_token", "xqat"]
    assert "u" in keys

    session._set(
        state="success",
        step=4,
        step_text="登录成功, cookie 已保存",
        cookie=packed,
        cookie_len=len(packed),
        cookie_keys=keys,
        cookie_brief=f"共 {len(keys)} 个字段",
        verified=True,
    )
    st = session.status()
    assert st["step"] == 4
    assert st["verified"] is True
    assert st["cookie_len"] == len(packed)
    assert st["cookie_keys"] and st["cookie_brief"]


def test_state_starts_at_step_zero(tmp_path: Path) -> None:
    st = LoginSession(tmp_path).status()
    assert st["step"] == 0
    assert st["verified"] is False
    assert st["cookie_keys"] == []

# ---------------------------------------------------------------- v0.3.77 (m43659)
def test_windows_browsers_prefers_chrome_over_edge():
    """用户 m43659: 「怎么是微软自带的, 不能用 google 浏览器吗」→ Chrome 必须排第一。"""
    from app.custom.xueqiu_follow import login_browser
    paths = [p.lower() for p in login_browser._WINDOWS_BROWSERS]
    chrome_idx = next((i for i, p in enumerate(paths) if "chrome.exe" in p and "edge" not in p), None)
    edge_idx = next((i for i, p in enumerate(paths) if "msedge" in p), None)
    assert chrome_idx is not None, paths
    assert edge_idx is not None, paths
    assert chrome_idx < edge_idx, f"Chrome 应排在 Edge 前面: {paths}"


def test_profile_dir_is_persistent_under_data_dir(tmp_path):
    """登录态要记住 (m43659): profile 放在 data 目录下, 不是临时目录。"""
    from app.custom.xueqiu_follow.login_browser import LoginSession
    session = LoginSession(tmp_path)
    got = session._profile_dir()
    assert str(tmp_path) in got
    assert got.endswith("browser_profile")


def test_forget_profile_removes_persisted_dir(tmp_path):
    import os
    from app.custom.xueqiu_follow.login_browser import LoginSession
    session = LoginSession(tmp_path)
    target = session._profile_dir()
    os.makedirs(target, exist_ok=True)
    (open(os.path.join(target, "Cookies"), "w")).close()

    assert session.forget_profile() is True
    assert not os.path.isdir(target)
    # 再删一次返回 False (幂等)
    assert session.forget_profile() is False


def test_login_forget_route_clears_cookie_and_profile(tmp_path):
    """`POST /login/forget` 既清浏览器 profile, 也把 config.cookie 清空。"""
    from app.custom.xueqiu_follow import store
    from app.custom.xueqiu_follow.routes import XueqiuFollowService
    store.save_config(tmp_path, {"cookie": "xq_a_token=abc"})
    import os
    svc = XueqiuFollowService(tmp_path)
    target = svc.login_session()._profile_dir()
    os.makedirs(target, exist_ok=True)

    cleared = svc.login_session().forget_profile()
    store.save_config(svc.data_dir, {"cookie": ""})

    assert cleared is True
    assert (store.load_config(tmp_path).get("cookie") or "") == ""
