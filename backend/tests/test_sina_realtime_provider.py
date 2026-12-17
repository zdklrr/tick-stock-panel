"""新浪插件实时快照测试: monkeypatch 底层 HTTP/维表, 验证标准字段与单位换算。"""
from __future__ import annotations

import httpx
import pytest

from app.plugins.sina import provider as sina_provider


def _hq_line(code: str, *, name="浦发银行", last="10.06", prev="10.02",
             volume="116422300", amount="116974400.0", change="0.04",
             change_pct="0.40", turnover="1.23", amplitude="1.50") -> str:
    fields = [""] * 45
    fields[0] = name
    fields[1] = "9.98"
    fields[2] = prev
    fields[3] = last
    fields[4] = "10.10"
    fields[5] = "9.95"
    fields[8] = volume
    fields[9] = amount
    fields[30] = "20261216"
    fields[31] = "150003"
    fields[32] = change
    fields[33] = change_pct
    fields[37] = turnover
    fields[43] = amplitude
    return f'var hq_str_{code}="{",".join(fields)}";\n'


@pytest.fixture(autouse=True)
def _reset_universe_cache():
    sina_provider._hq_universe_cache = (0.0, [])
    yield
    sina_provider._hq_universe_cache = (0.0, [])


def test_realtime_dataset_declared():
    assert "realtime" in sina_provider._DATASETS


def test_get_realtime_fields_and_units(monkeypatch):
    provider = sina_provider.SinaProvider()
    monkeypatch.setattr(provider, "_get_hq_universe", lambda: ["600000.SH"])
    calls = []

    def _fake_get(self, url, *, headers, timeout=None):
        calls.append((url, headers))
        return httpx.Response(
            200,
            content=_hq_line("sh600000").encode("gbk"),
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx.Client, "get", _fake_get)
    records = provider.get_realtime()

    assert len(records) == 1
    record = records[0]
    assert set(record) == set(sina_provider._REALTIME_FIELDS)
    assert record["symbol"] == "600000.SH"
    assert record["name"] == "浦发银行"
    assert record["last_price"] == 10.06
    assert record["prev_close"] == 10.02
    # 116422300 股 / 100 = 1164223 手; amount 元原样; 百分数 ÷100
    assert record["volume"] == 1164223
    assert record["amount"] == 116974400.0
    assert record["change_pct"] == pytest.approx(0.004)
    assert record["change_amount"] == 0.04
    assert record["turnover_rate"] == pytest.approx(0.0123)
    assert record["amplitude"] == pytest.approx(0.015)
    assert calls[0][1]["Referer"] == "https://finance.sina.com.cn"


def test_get_realtime_batches_and_index_symbols(monkeypatch):
    provider = sina_provider.SinaProvider()
    universe = [f"{i:06d}.SZ" for i in range(85)]
    monkeypatch.setattr(provider, "_get_hq_universe", lambda: universe)
    urls = []
    sleeps = []

    def _fake_get(self, url, *, headers, timeout=None):
        urls.append(url)
        codes = url.rsplit("=", 1)[-1].split(",")
        content = "\n".join(_hq_line(code, name=code) for code in codes)
        return httpx.Response(
            200, content=content.encode("gbk"),
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx.Client, "get", _fake_get)
    monkeypatch.setattr(sina_provider.time, "sleep", lambda s: sleeps.append(s))

    records = provider.get_realtime()
    assert len(records) == 85  # 85 只 → 80 + 5 两批
    assert len(urls) == 2
    assert sleeps == [0.05]  # 批间隔 50ms, 末批后不 sleep
    assert records[0]["symbol"] == "000000.SZ"


def test_get_realtime_soft_return_empty_on_failure(monkeypatch):
    provider = sina_provider.SinaProvider()
    monkeypatch.setattr(provider, "_get_hq_universe", lambda: ["600000.SH"])

    def _boom(self, url, *, headers, timeout=None):
        raise RuntimeError("network down")

    monkeypatch.setattr(httpx.Client, "get", _boom)
    assert provider.get_realtime() == []
    assert provider.get_realtime_indices(["600000.SH"]) is None


def test_get_realtime_indices_maps_symbols(monkeypatch):
    provider = sina_provider.SinaProvider()
    seen = {}

    def _fake_get(self, url, *, headers, timeout=None):
        seen["url"] = url
        return httpx.Response(
            200, content=_hq_line("sh600000").encode("gbk"),
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx.Client, "get", _fake_get)
    rows = provider.get_realtime_indices(["600000.SH", "600000.SH"])
    assert "sh600000" in seen["url"]
    assert seen["url"].count("sh600000") == 1  # 去重
    assert rows[0]["symbol"] == "600000.SH"


def test_snapshot_symbol_conversion_and_suspended_skip():
    assert sina_provider._to_sina_code("600000.SH") == "sh600000"
    assert sina_provider._to_sina_code("000001.SZ") == "sz000001"
    assert sina_provider._to_sina_code("430047.BJ") == "bj430047"
    assert sina_provider._to_sina_code("159915") == "sz159915"
    assert sina_provider._from_sina_code("sh600000") == "600000.SH"

    text = "\n".join([
        _hq_line("sh600000"),
        _hq_line("sz000001", last="0.00"),
        _hq_line("bj430047"),
    ])
    rows = sina_provider._map_hq_snapshot(text, 1700000000000)
    assert [r["symbol"] for r in rows] == ["600000.SH", "430047.BJ"]


def test_test_dataset_realtime_returns_probe(monkeypatch):
    provider = sina_provider.SinaProvider()
    monkeypatch.setattr(
        provider, "get_realtime_indices",
        lambda symbols: [{key: None for key in sina_provider._REALTIME_FIELDS}
                         | {"symbol": symbols[0]}],
    )
    result = provider.test_dataset("realtime")
    assert result["provider"] == "sina"
    assert result["dataset"] == "realtime"
    assert result["rows"] == 1
    assert set(result["columns"]) == set(sina_provider._REALTIME_FIELDS)
