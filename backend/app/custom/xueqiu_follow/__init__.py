"""雪球组合跟单扩展 (官方): 抄作业 —— 跟踪雪球某个组合的调仓, 自动在模拟盘下单。

设计要点:
  - **零侵入**: 不改 paper.py / api/paper.py, 只作为 backend/app/custom 下的扩展自动装载。
  - **只读雪球**: 匿名游客 cookie 即可读组合持仓与调仓明细 (实测 2026-11-19);
    `/cubes/rebalancing/history.json` 必须登录, 所以不用它, 走 `show_origin.json`。
  - **只动模拟盘**: 绝不写实盘, 实盘要镜像请用 live_trader 的 /mirror。
  - **默认关闭**: enabled=False + dry_run=True 双默认, 必须显式开启才会真下单。
  - **铁律**: 卖出永不受择时/风险系数影响 —— 组合减仓就照做。
  - **单实例**: 与 paper_execution / live_trader 一致, 用 sqlite EXCLUSIVE 租约。
  - **权重口径是「按目标仓位重建」**, 不是「按上一笔差额」: 每只票都用
    *账户总资产 × 目标权重* 反推目标股数再与现有持仓取差, 漏几笔调仓也能自愈。
"""

from __future__ import annotations

from app.extensions import BACKEND_EXTENSION_API_VERSION

EXTENSION_ID = "official.xueqiu-follow"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION


def setup(registrar) -> None:
    from .routes import build_router

    registrar.include_router(build_router())
