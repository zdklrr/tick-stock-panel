"""盘后管道「只算不拉」模式回归测试 (v0.3.64)。

背景 (2026-11-18 用户要求 923/1923 运行态相互独立):
  两个 NAS 实例共用同一把 fuyao_api_key -> 配额互相挤占。1923 的盘后管道
  每次都被 `FuyaoError: HTTP 429: /api/a-share/prices/historical` 打死,
  `paper_settle` 在 1923 日志里出现 0 次 —— 建账以来一次都没结算成功。

修法: 新增上位开关 pipeline_pull_only_local, 打开后 run_now 跳过全部外部
  拉取 (维表 / 已知异常修补 / A股日K / 除权因子 / 指数 / ETF), 只保留本地
  计算 (enriched / regime / mainline / 模拟盘结算)。行情由 923 单向 rsync。

这里只测纯函数 `resolve_pull_plan` 与 preferences 落盘语义 —— run_now 是
1400 行大函数, 直接打桩会真的打到网络 (首版就踩了这个坑), 而「到底拉什么」
正是这个开关的全部语义。
"""
from __future__ import annotations

import types

import pytest

from app.jobs import daily_pipeline as dp
from app.jobs.daily_pipeline import resolve_pull_plan
from app.services import preferences


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    path = tmp_path / "preferences.json"
    monkeypatch.setattr(preferences, "_path", lambda: path)
    preferences._invalidate_cache()
    yield path
    preferences._invalidate_cache()


# ---------- preferences 层 ----------

def test_only_local_defaults_to_false():
    """默认不开: 不能让现网实例凭空停掉自己的拉数。"""
    assert preferences.get_pipeline_pull_only_local() is False


def test_set_only_local_true_persists():
    result = preferences.set_pipeline_pull_only_local(True)
    assert result["pipeline_pull_only_local"] is True
    preferences._invalidate_cache()
    assert preferences.get_pipeline_pull_only_local() is True


def test_set_only_local_true_forces_three_toggles_false():
    """打开上位开关必须把三个单类型开关一并落成 False。

    否则界面显示「A股已勾选」却完全不拉, 用户会误判成管道坏了。
    """
    preferences.set_pipeline_pull_types(
        {
            "pipeline_pull_a_share": True,
            "pipeline_pull_etf": True,
            "pipeline_pull_index": True,
        }
    )
    result = preferences.set_pipeline_pull_only_local(True)
    assert result["pipeline_pull_a_share"] is False
    assert result["pipeline_pull_etf"] is False
    assert result["pipeline_pull_index"] is False


def test_set_only_local_false_does_not_touch_toggles():
    """关闭上位开关不该擅自把三个开关打开 (用户可能就想要只算本地)。"""
    preferences.set_pipeline_pull_types(
        {"pipeline_pull_a_share": False, "pipeline_pull_index": False}
    )
    result = preferences.set_pipeline_pull_only_local(False)
    assert result["pipeline_pull_only_local"] is False
    assert result["pipeline_pull_a_share"] is False
    assert result["pipeline_pull_index"] is False


# ---------- resolve_pull_plan 纯函数 ----------

def test_plan_normal_mode_pulls_everything_toggled_on():
    plan = resolve_pull_plan(False, True, True, True, True)
    assert plan["only_local"] is False
    assert plan["sync_instruments"] is True
    assert plan["repair_known_data"] is True
    assert plan["a_share"] is True
    assert plan["adj_factor"] is True
    assert plan["index"] is True
    assert plan["etf"] is True
    assert plan["override"] is False


def test_plan_normal_mode_respects_toggles():
    """正常模式下三个开关各自生效 (ETF 默认关就是关)。"""
    plan = resolve_pull_plan(False, True, False, False, True)
    assert plan["a_share"] is True
    assert plan["index"] is False
    assert plan["etf"] is False


def test_plan_only_local_turns_everything_off():
    """只算不拉: 即使三个开关全是 True, 一个拉取动作都不许发生。

    这正是 1923 需要的: 不碰 fuyao 配额, 只做本地结算。
    """
    plan = resolve_pull_plan(True, True, True, True, True)
    assert plan["only_local"] is True
    assert plan["sync_instruments"] is False
    assert plan["repair_known_data"] is False
    assert plan["a_share"] is False
    assert plan["adj_factor"] is False
    assert plan["index"] is False
    assert plan["etf"] is False


def test_plan_only_local_without_adj_capability_stays_off():
    """没有除权能力时也不该因为 only_local 关掉而误开。"""
    plan = resolve_pull_plan(True, False, False, False, False)
    assert plan["adj_factor"] is False


def test_plan_override_start_date_beats_only_local():
    """数据修正 (override_start_date) 与只算不拉冲突时以修正为准。

    修正的目的就是补数据, 若被开关静默阉割, 用户点「数据修正」会毫无反应。
    """
    plan = resolve_pull_plan(True, False, False, False, True, override_start_date=object())
    assert plan["only_local"] is False
    assert plan["sync_instruments"] is True
    assert plan["repair_known_data"] is True
    assert plan["a_share"] is True
    assert plan["override"] is True


def test_plan_override_forces_a_share_even_when_toggle_off():
    """修正模式下即使 A 股开关关着也要拉 (否则修正无从下手)。"""
    plan = resolve_pull_plan(False, False, False, False, True, override_start_date=object())
    assert plan["a_share"] is True
    assert plan["index"] is False
    assert plan["etf"] is False


# ---------- 盘前维表同步也必须受开关约束 ----------

class _FakeRepo:
    """够 run_instruments_sync 用即可: store.data_dir + clear_cache/refresh_cache 计数。"""

    def __init__(self, data_dir):
        self.store = types.SimpleNamespace(data_dir=data_dir)
        self.cleared = 0
        self.refreshed = 0

    def clear_cache(self):
        self.cleared += 1

    def refresh_cache(self):
        self.refreshed += 1


def test_run_instruments_sync_skips_network_when_pull_disabled(tmp_path, monkeypatch):
    """pull=False 时绝不能联网 —— 这是唯一不走 run_now 的拉取入口。

    漏掉它, 「本实例不碰外部数据源」就不成立: 1923 每天 09:10 仍会去拉维表,
    照样打同一份配额。
    """
    calls = []
    monkeypatch.setattr(dp.instrument_sync, "sync_instruments",
                        lambda d: calls.append(d) or 123)
    monkeypatch.setattr(dp, "_refresh_instruments_view", lambda repo: None)
    monkeypatch.setattr(dp, "_invalidate", lambda key: None)
    repo = _FakeRepo(tmp_path)

    out = dp.run_instruments_sync(repo, pull=False)

    assert calls == [], "pull=False 时不该调用 sync_instruments"
    assert out["instruments_rows"] == 0
    assert out["pulled"] is False
    # 但内存视图必须重建: rsync 可能刚换过维表, 否则当天涨跌停判定还用旧价
    assert repo.cleared == 1 and repo.refreshed == 1


def test_run_instruments_sync_pulls_when_enabled(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(dp.instrument_sync, "sync_instruments",
                        lambda d: calls.append(d) or 123)
    monkeypatch.setattr(dp, "_refresh_instruments_view", lambda repo: None)
    monkeypatch.setattr(dp, "_invalidate", lambda key: None)
    repo = _FakeRepo(tmp_path)

    out = dp.run_instruments_sync(repo, pull=True)

    assert calls == [tmp_path]
    assert out["instruments_rows"] == 123
    assert out["pulled"] is True
    assert repo.cleared == 1 and repo.refreshed == 1
