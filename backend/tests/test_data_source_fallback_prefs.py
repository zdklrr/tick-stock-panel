"""数据源主备链偏好设置单元测试。

隔离 preferences.json, 用假的 custom_sources 注册信息模拟数据源插件,
验证默认值/白名单/去重/顺序/limit 与主备链 tickflow 末尾约定。
"""
from __future__ import annotations

import json

import pytest

from app.services import preferences


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: path)
    preferences._invalidate_cache()
    yield path
    preferences._invalidate_cache()


def _fake_custom(monkeypatch, names, plugin_datasets, *, pending_remove=()):
    """替换 app.data_providers.custom 为假的注册表。"""
    from app.data_providers import custom

    monkeypatch.setattr(custom, "names", lambda: set(names))
    monkeypatch.setattr(
        custom,
        "list_plugins",
        lambda: [
            {"name": name, "pending_remove": name in pending_remove}
            for name in names
        ],
    )
    monkeypatch.setattr(
        custom,
        "provider_has_dataset",
        lambda name, dataset: dataset in plugin_datasets.get(name, ()),
    )


def test_get_defaults_filters_by_registered_dataset(monkeypatch):
    # tickflow/tencent 支持两类数据集, sina 只支持 realtime, 未注册 fuyao
    _fake_custom(
        monkeypatch,
        {"tickflow", "tencent", "sina"},
        {"tencent": ("realtime", "daily"), "sina": ("realtime",)},
    )
    result = preferences.get_data_source_fallbacks()

    assert result["realtime_data_provider"] == ["tencent", "sina"]
    assert result["daily_data_provider"] == ["tencent"]


def test_get_fallbacks_dedupe_and_drop_illegal_values(monkeypatch, _isolated):
    _fake_custom(
        monkeypatch,
        {"tickflow", "tencent", "sina"},
        {"tencent": ("realtime", "daily"), "sina": ("realtime", "daily")},
    )
    _isolated.write_text(json.dumps({
        "data_source_fallbacks": {
            "realtime_data_provider": [" SINA ", "sina", "tencent", "unknown", 42, None],
            "daily_data_provider": "tencent",  # 非 list → 默认值
        },
    }), encoding="utf-8")
    preferences._invalidate_cache()

    result = preferences.get_data_source_fallbacks()
    assert result["realtime_data_provider"] == ["sina", "tencent"]
    assert result["daily_data_provider"] == ["tencent", "sina"]


def test_set_fallbacks_filters_unknown_fields_and_values(monkeypatch, _isolated):
    _fake_custom(monkeypatch, {"tickflow", "tencent", "sina"}, {})
    result = preferences.set_data_source_fallbacks({
        "realtime_data_provider": ["SINA", "sina", "tencent", "unknown", "fuyao", "tencent"],
        "daily_data_provider": ["tencent", "sina", "tencent", "sina", "tencent"],
        "minute_data_provider": ["tencent"],  # 非法字段, 忽略
    })

    assert result == {
        "realtime_data_provider": ["sina", "tencent"],
        "daily_data_provider": ["tencent", "sina"],
    }
    assert preferences.load()["data_source_fallbacks"] == result


def test_set_fallbacks_cap_four_per_field(monkeypatch):
    _fake_custom(monkeypatch, {"tickflow", "tencent", "sina"}, {})
    result = preferences.set_data_source_fallbacks({
        "realtime_data_provider": ["tencent", "sina", "tickflow", "a", "b", "c"],
    })
    assert len(result["realtime_data_provider"]) <= 4
    assert result["daily_data_provider"] == []


def test_resolve_provider_chain_order_dedupe_and_tickflow_last(monkeypatch, _isolated):
    _fake_custom(
        monkeypatch,
        {"tickflow", "tencent", "sina"},
        {"tencent": ("realtime", "daily"), "sina": ("realtime", "daily")},
    )
    _isolated.write_text(json.dumps({
        "daily_data_provider": "tencent",
        "data_source_fallbacks": {
            "daily_data_provider": ["tencent", "sina", "tickflow", "tencent"],
        },
    }), encoding="utf-8")
    preferences._invalidate_cache()

    chain = preferences.resolve_provider_chain("daily_data_provider")
    assert chain == ["tencent", "sina", "tickflow"]


def test_resolve_provider_chain_primary_tickflow_not_duplicated(monkeypatch, _isolated):
    _fake_custom(
        monkeypatch,
        {"tickflow", "tencent"},
        {"tencent": ("realtime", "daily")},
    )
    _isolated.write_text(json.dumps({
        "daily_data_provider": "tickflow",
        "data_source_fallbacks": {"daily_data_provider": ["tencent", "tickflow"]},
    }), encoding="utf-8")
    preferences._invalidate_cache()

    assert preferences.resolve_provider_chain("daily_data_provider") == [
        "tencent", "tickflow",
    ]
    assert preferences.resolve_provider_chain("unknown_field") == ["tickflow"]


def test_resolve_provider_chain_tickflow_primary_without_explicit_fallbacks(monkeypatch, _isolated):
    """主源为 tickflow 且未显式配置备用源时不得展开默认备用, 否则颠倒用户选择。"""
    _fake_custom(
        monkeypatch,
        {"tickflow", "tencent", "sina"},
        {"tencent": ("realtime", "daily"), "sina": ("realtime", "daily")},
    )
    _isolated.write_text(json.dumps({
        "realtime_data_provider": "tickflow",
        "daily_data_provider": "tickflow",
    }), encoding="utf-8")
    preferences._invalidate_cache()

    assert preferences.resolve_provider_chain("realtime_data_provider") == ["tickflow"]
    assert preferences.resolve_provider_chain("daily_data_provider") == ["tickflow"]
