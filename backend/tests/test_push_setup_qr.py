"""推送配置直达链接与二维码 PNG 接口测试。"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.api.settings import _PUSH_SETUP_LINKS, push_setup_links, push_setup_qr


def test_links_mapping():
    assert _PUSH_SETUP_LINKS == {
        "pushplus": "https://www.pushplus.plus/",
        "telegram": "https://t.me/BotFather",
        "qqbot": "https://napcat-docs.github.io/",
    }
    assert push_setup_links()["links"] == _PUSH_SETUP_LINKS


def test_qr_png_response(monkeypatch):
    class _FakeQr:
        def save(self, buffer, kind, scale):
            assert kind == "png"
            assert scale > 0
            buffer.write(b"\x89PNG\r\n\x1a\n")

    class _FakeSegno:
        @staticmethod
        def make(url):
            assert url == _PUSH_SETUP_LINKS["telegram"]
            return _FakeQr()

    monkeypatch.setitem(__import__("sys").modules, "segno", _FakeSegno)
    response = push_setup_qr("telegram")
    assert response.status_code == 200
    assert response.media_type == "image/png"
    assert response.body.startswith(b"\x89PNG")


def test_qr_channel_strip_and_lower(monkeypatch):
    class _FakeSegno:
        @staticmethod
        def make(url):
            assert url == _PUSH_SETUP_LINKS["pushplus"]

            class _Qr:
                def save(self, buffer, kind, scale):
                    buffer.write(b"png")

            return _Qr()

    monkeypatch.setitem(__import__("sys").modules, "segno", _FakeSegno)
    assert push_setup_qr(" PushPlus ").media_type == "image/png"


def test_qr_invalid_channel_400():
    with pytest.raises(HTTPException) as exc:
        push_setup_qr("wechat")
    assert exc.value.status_code == 400
