"""新增外部推送渠道适配器测试: 钉钉 / Telegram / PushPlus / QQ(OneBot)。

不触网: monkeypatch httpx.post 捕获请求并返回伪造响应。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from urllib.parse import parse_qs, unquote, urlparse

from app.services import webhook_adapter


class _Resp:
    def __init__(self, status_code: int = 200, data=None, text: str = ""):
        self.status_code = status_code
        self._data = data
        self.text = text

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


def _capture(monkeypatch, response: _Resp):
    calls: list[dict] = []

    def fake_post(url, *, json=None, headers=None, timeout=None, content=None):
        calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return response

    monkeypatch.setattr("httpx.post", fake_post)
    return calls


DINGTALK_URL = "https://oapi.dingtalk.com/robot/send?access_token=abc"


def test_dingtalk_send_text_without_secret(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"errcode": 0, "errmsg": "ok"}))

    assert webhook_adapter.send_dingtalk(DINGTALK_URL, "告警", "600000 涨停")
    assert calls[0]["url"] == DINGTALK_URL
    assert calls[0]["json"] == {
        "msgtype": "text",
        "text": {"content": "告警\n600000 涨停"},
    }


def test_dingtalk_send_signs_with_secret(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"errcode": 0, "errmsg": "ok"}))
    monkeypatch.setattr(webhook_adapter.time, "time", lambda: 1_700_000_000.123)

    assert webhook_adapter.send_dingtalk(DINGTALK_URL, "告警", "正文", "my-secret")
    query = parse_qs(urlparse(calls[0]["url"]).query)
    assert query["access_token"] == ["abc"]
    timestamp = query["timestamp"][0]
    assert timestamp == "1700000000123"
    expected = base64.b64encode(
        hmac.new(b"my-secret", f"{timestamp}\nmy-secret".encode(), hashlib.sha256).digest()
    ).decode()
    assert unquote(query["sign"][0]) == expected


def test_dingtalk_business_failure_is_not_retried(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"errcode": 310000, "errmsg": "sign not match"}))

    assert webhook_adapter.send_dingtalk(DINGTALK_URL, "告警", "正文", "bad") is False
    assert len(calls) == 1


def test_dingtalk_rejects_other_hosts(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"errcode": 0}))
    assert webhook_adapter.send_dingtalk("https://evil.example/robot/send", "t", "b") is False
    assert calls == []


def test_dingtalk_retries_5xx_then_succeeds(monkeypatch):
    responses = [_Resp(502, text="bad gateway"), _Resp(200, {"errcode": 0})]
    calls: list[str] = []

    def fake_post(url, **kwargs):
        calls.append(url)
        return responses[len(calls) - 1]

    monkeypatch.setattr("httpx.post", fake_post)
    monkeypatch.setattr(webhook_adapter.time, "sleep", lambda s: None)

    assert webhook_adapter.send_dingtalk(DINGTALK_URL, "t", "b")
    assert len(calls) == 2


def test_telegram_posts_to_bot_send_message(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"ok": True, "result": {}}))

    assert webhook_adapter.send_telegram("123456:AAxxxx", "-1001234", "告警", "600000 涨停")
    assert calls[0]["url"] == "https://api.telegram.org/bot123456:AAxxxx/sendMessage"
    assert calls[0]["json"]["chat_id"] == "-1001234"
    assert calls[0]["json"]["text"] == "告警\n600000 涨停"
    assert calls[0]["json"]["disable_web_page_preview"] is True


def test_telegram_failure_response(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"ok": False, "description": "chat not found"}))
    assert webhook_adapter.send_telegram("123456:AAxxxx", "1", "t", "b") is False
    assert len(calls) == 1


def test_telegram_rejects_invalid_token_or_missing_chat(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"ok": True}))
    assert webhook_adapter.send_telegram("bad token", "1", "t", "b") is False
    assert webhook_adapter.send_telegram("123456:AAxxxx", "", "t", "b") is False
    assert calls == []


def test_pushplus_posts_token_title_content(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"code": 200, "msg": "请求成功"}))

    assert webhook_adapter.send_pushplus("pp-token", "告警", "**正文**")
    assert calls[0]["url"] == "https://www.pushplus.plus/send"
    assert calls[0]["json"] == {
        "token": "pp-token",
        "title": "告警",
        "content": "**正文**",
        "template": "markdown",
    }


def test_pushplus_business_failure(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"code": 902, "msg": "无效的用户token"}))
    assert webhook_adapter.send_pushplus("bad", "t", "b") is False
    assert len(calls) == 1


def test_pushplus_rejects_empty_token(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"code": 200}))
    assert webhook_adapter.send_pushplus("", "t", "b") is False
    assert calls == []


def test_qqbot_group_message_with_token(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"status": "ok", "retcode": 0}))

    assert webhook_adapter.send_qqbot(
        "http://127.0.0.1:3000/", "secret-token", "group", "123456", "告警", "600000 涨停"
    )
    assert calls[0]["url"] == "http://127.0.0.1:3000/send_group_msg"
    assert calls[0]["json"] == {"group_id": 123456, "message": "告警\n600000 涨停"}
    assert calls[0]["headers"] == {"Authorization": "Bearer secret-token"}


def test_qqbot_private_message_without_token(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"status": "ok", "retcode": 0}))

    assert webhook_adapter.send_qqbot("http://127.0.0.1:3000", "", "private", "10001", "告警", "正文")
    assert calls[0]["url"] == "http://127.0.0.1:3000/send_private_msg"
    assert calls[0]["json"] == {"user_id": 10001, "message": "告警\n正文"}
    assert calls[0]["headers"] is None


def test_qqbot_retcode_nonzero_fails(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"status": "failed", "retcode": 100}))
    assert webhook_adapter.send_qqbot(
        "http://127.0.0.1:3000", "", "group", "123456", "t", "b"
    ) is False
    assert len(calls) == 1


def test_qqbot_rejects_bad_target_or_endpoint(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"status": "ok", "retcode": 0}))
    assert webhook_adapter.send_qqbot("file:///x", "", "group", "1", "t", "b") is False
    assert webhook_adapter.send_qqbot("http://127.0.0.1:3000", "", "channel", "1", "t", "b") is False
    assert webhook_adapter.send_qqbot("http://127.0.0.1:3000", "", "group", "", "t", "b") is False
    assert calls == []


def test_truncation_keeps_payload_short(monkeypatch):
    calls = _capture(monkeypatch, _Resp(200, {"code": 200}))
    long_body = "长" * 20_000
    assert webhook_adapter.send_pushplus("tok", "标题", long_body)
    content = calls[0]["json"]["content"]
    assert len(content.encode("utf-8")) <= 18000
