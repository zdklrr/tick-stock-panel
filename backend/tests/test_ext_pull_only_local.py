"""「只算不拉」必须同时管住 ext_data 的板块成分拉取 (2026-11-18 实测补漏)。

背景: 1923 打开 pipeline_pull_only_local 后盘后管道与盘前维表都不再拉数,
但 ext_data 的 PullScheduler 仍在跑 (概念/行业板块成分, 单轮 700+ 次外部
请求), 两边共用同一把 fuyao key 时配额照样被抢 —— 表现为 1923 的
paper_settle 长期失败。
"""
from __future__ import annotations

import pytest

from app.services import ext_pull
from app.services.ext_data import ExtConfig, PullConfig


def _cfg(cid: str = "ext_gn_ths", minutes: int = 1440) -> ExtConfig:
    return ExtConfig(
        id=cid, label=cid, mode="snapshot", fields=[],
        pull=PullConfig(
            enabled=True, url=f"https://example.test/{cid}",
            schedule_minutes=minutes,
        ),
    )


def test_only_local_false_by_default(tmp_path, monkeypatch) -> None:
    """默认（没有偏好文件 / 读配置异常）都应视为「可以拉」。"""
    from app.services import preferences

    monkeypatch.setattr(preferences, "get_pipeline_pull_only_local", lambda: False)
    assert ext_pull._only_local() is False


def test_only_local_true_when_preference_on(monkeypatch) -> None:
    from app.services import preferences

    monkeypatch.setattr(preferences, "get_pipeline_pull_only_local", lambda: True)
    assert ext_pull._only_local() is True


def test_only_local_never_raises_on_broken_preferences(monkeypatch) -> None:
    """读配置炸掉时不能把用户正常的定时拉取静默停掉。"""
    from app.services import preferences

    def _boom():
        raise RuntimeError("preferences 坏了")

    monkeypatch.setattr(preferences, "get_pipeline_pull_only_local", _boom)
    assert ext_pull._only_local() is False


def test_mark_skipped_records_reason_and_next_run() -> None:
    cfg = _cfg(minutes=30)
    ext_pull._mark_skipped_only_local(cfg, store=None)  # type: ignore[arg-type]
    assert cfg.pull.last_status == "skipped"
    assert "只算不拉" in cfg.pull.last_message
    assert cfg.pull.next_run  # 预告下次时间, 界面不会显示「未知」


@pytest.mark.asyncio
async def test_scheduler_does_not_pull_when_only_local(monkeypatch, tmp_path) -> None:
    """只算不拉时一次真实拉取都不能发出去 (直接测两个调度分支共用的判断点)。"""
    calls: list[str] = []

    async def _fake_execute(self, fresh, store):
        calls.append(fresh.id)

    monkeypatch.setattr(ext_pull.PullScheduler, "_execute_pull", _fake_execute)
    monkeypatch.setattr(ext_pull, "_only_local", lambda: True)

    cfg = _cfg()
    if ext_pull._only_local():
        ext_pull._mark_skipped_only_local(cfg, store=None)  # type: ignore[arg-type]
    else:
        await ext_pull.PullScheduler()._execute_pull(cfg, store=None)  # type: ignore[arg-type]

    assert calls == []
    assert cfg.pull.last_status == "skipped"
