"""模拟盘排队推送偏好 + 事件生成 (sandbox feature)。

覆盖: 偏好默认值/清洗/账户匹配、board_queue_events 幂等、_fill_event 事件分类。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services import preferences
from app.strategy import paper

DAY = "2026-12-04"
ACC_ID = "arena_5553191dac"
ACC_NAME = "游资·低位补涨"
SYM = "600410.SH"


@pytest.fixture(autouse=True)
def _isolated_preferences(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: path)
    preferences._invalidate_cache()
    yield path
    preferences._invalidate_cache()


@pytest.fixture
def acc(tmp_path: Path) -> str:
    paper.create_account(
        tmp_path, 1_000_000, account_id=ACC_ID, name=ACC_NAME,
        queue_limit_orders=True,
    )
    return ACC_ID


def _queue_order(
    tmp_path: Path, account_id: str, *, status: str = "pending",
    queued_at: str | None = f"{DAY}T10:31:00+08:00",
) -> dict:
    order, err = paper.create_order(
        tmp_path, SYM, "buy", qty=100, ref_price=10.5,
        account_id=account_id, name="国电南瑞",
    )
    assert err is None
    if queued_at is not None:
        order["board_queued_at"] = queued_at
    if status != "pending":
        order["status"] = status
    if queued_at is not None or status != "pending":
        paper.save_order(tmp_path, order, account_id)
    return order


def test_get_paper_queue_push_defaults(_isolated_preferences):
    assert preferences.get_paper_queue_push_config() == {
        "enabled": True,
        "accounts": [ACC_ID],
        "events": ["fill", "queued", "queue_filled", "expired"],
        "channels": ["pushplus"],
    }


def test_set_paper_queue_push_filters_dedups_and_caps(_isolated_preferences):
    cfg = preferences.set_paper_queue_push_config({
        "enabled": 1,
        "accounts": ["  ", ACC_NAME, ACC_ID, ACC_NAME, "", "later_account"],
        "events": ["queued", "queued", "bogus", "expired", "fill"],
        "channels": ["pushplus", "pushplus", "bogus", "feishu"],
        "ignored": "drop me",
    })
    assert cfg == {
        "enabled": True,
        "accounts": [ACC_NAME, ACC_ID, "later_account"],
        "events": ["queued", "expired", "fill"],
        "channels": ["pushplus", "feishu"],
    }
    assert preferences.get_paper_queue_push_config() == cfg
    stored = json.loads(_isolated_preferences.read_text(encoding="utf-8"))
    assert set(stored) == {
        "paper_queue_push_enabled",
        "paper_queue_push_accounts",
        "paper_queue_push_events",
        "paper_queue_push_channels",
    }


def test_set_paper_queue_push_partial_update_keeps_other_keys(_isolated_preferences):
    defaults = preferences.get_paper_queue_push_config()
    cfg = preferences.set_paper_queue_push_config({"enabled": False})
    assert cfg == {**defaults, "enabled": False}


def test_account_matches_paper_queue_push_by_id_and_name():
    cfg = preferences.get_paper_queue_push_config()  # 默认存的是账户 id
    assert preferences.account_matches_paper_queue_push(ACC_ID, "别的名字", cfg) is True
    assert preferences.account_matches_paper_queue_push("other_id", ACC_NAME, cfg) is False

    # 偏好也允许存 display name (账户可能后建, 不在偏好层校验存在)
    named_cfg = {"accounts": [ACC_NAME]}
    assert preferences.account_matches_paper_queue_push("other_id", f" {ACC_NAME} ", named_cfg) is True
    assert preferences.account_matches_paper_queue_push("other_id", "游资·打板", named_cfg) is False
    assert preferences.account_matches_paper_queue_push(ACC_ID, ACC_NAME, {"accounts": []}) is False


def test_board_queue_events_queued_is_idempotent(tmp_path: Path, acc: str):
    order = _queue_order(tmp_path, acc)
    first = paper.board_queue_events(tmp_path, acc, DAY)
    assert len(first) == 1
    event = first[0]
    assert event["paper_event_type"] == "queued"
    assert event["type"] == "queued"
    assert event["symbol"] == SYM
    assert event["name"] == "国电南瑞"
    assert event["side"] == "buy"
    assert event["qty"] == 100
    assert event["price"] is None
    assert event["account_id"] == acc
    assert event["account_name"] == ACC_NAME
    assert "涨停排队买入中" in event["message"]
    assert "10:31 起" in event["message"]
    assert isinstance(event["ts"], int)

    saved = paper.get_order(tmp_path, order["id"], acc)
    assert saved["queue_push_queued"] is True
    assert paper.board_queue_events(tmp_path, acc, DAY) == []


def test_board_queue_events_expired_is_idempotent(tmp_path: Path, acc: str):
    order = _queue_order(tmp_path, acc, status="expired", queued_at=f"{DAY}T09:41:00+08:00")
    # 同一张单排队与过期各推一次; 第二次扫描都不再产出
    first = paper.board_queue_events(tmp_path, acc, DAY)
    assert {e["paper_event_type"] for e in first} == {"queued", "expired"}
    expired = [e for e in first if e["paper_event_type"] == "expired"][0]
    assert expired["type"] == "expired"
    assert "全天封死未开板" in expired["message"]
    saved = paper.get_order(tmp_path, order["id"], acc)
    assert saved["queue_push_queued"] is True
    assert saved["queue_push_expired"] is True
    assert paper.board_queue_events(tmp_path, acc, DAY) == []


def test_board_queue_events_skips_non_queue_and_other_day(tmp_path: Path, acc: str):
    _queue_order(tmp_path, acc, queued_at=None)  # 普通 pending 单, 无 board_queued_at
    paper.create_order(
        tmp_path, "000001.SZ", "buy", qty=100, ref_price=10.0,
        account_id=acc, name="平安银行",
    )
    assert paper.board_queue_events(tmp_path, acc, DAY) == []

    order = _queue_order(tmp_path, acc, queued_at="2026-12-05T10:31:00+08:00")
    assert paper.board_queue_events(tmp_path, acc, DAY) == []
    # 次日扫得到, 证明只是日期过滤, 不是别的条件挡住
    assert paper.board_queue_events(tmp_path, acc, "2026-12-05")[0]["symbol"] == order["symbol"]


def test_board_queue_events_missing_or_frozen_account(tmp_path: Path, acc: str):
    assert paper.board_queue_events(tmp_path, "no_such_account", DAY) == []
    paper.update_settings(tmp_path, acc, status="frozen")
    _queue_order(tmp_path, acc, queued_at=None)
    assert paper.board_queue_events(tmp_path, acc, DAY) == []


def test_fill_event_marks_queue_filled_and_plain_fill():
    base = {
        "seq": 1, "symbol": SYM, "side": "buy", "qty": 100,
        "price": 11.0, "account_name": ACC_NAME,
    }
    queued = paper._fill_event({**base, "board_filled": True, "queued_at": f"{DAY}T10:31:00+08:00"}, ACC_ID, ACC_NAME)
    assert queued["paper_event_type"] == "queue_filled"
    assert queued["type"] == "fill"  # 原有 type 不动

    normal = paper._fill_event(base, ACC_ID, ACC_NAME)
    assert normal["paper_event_type"] == "fill"
