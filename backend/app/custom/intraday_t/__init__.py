"""做T（日内回转）扩展。

## 这是什么

把 `_verify/做T策略实证报告.md` 验证过的规则实现成一个**独立的**模拟盘策略：

1. 每个交易日 10:00 选出「昨跌 ≥ 2% + 早盘活跃」的标的池；
2. 为池内标的建底仓（备券），只买在当日均价下方；
3. 盘中现价 ≥ 当日 VWAP×(1+0.5%) 时高抛 T 仓（30%）；
4. 现价 ≤ VWAP×(1−1.0%) 时低吸回补，**14:55 未回补则强制买回**；
5. 底仓到期（5 个交易日）或触发止损（−7%）/ 止盈（+15%）时换股。

## 隔离契约（用户 m49925 第 1 条：不能影响其他策略、不能影响现有模拟账户）

- 只操作 `config.json` 里 `accounts` 列表登记的模拟账户；默认空列表 = 一个都不碰。
- 只 import `app.strategy.paper` 的公开函数（`create_order` / `load_positions` /
  `sell_capacity` / `overview` / `create_account` / `list_account_ids`），
  **不 import** `paper_plans` / `paper_auto` / `monitor`，不修改任何既有策略代码。
- 下单 `source` 一律带 `intraday_t:` 前缀，与其它来源完全隔离，便于审计。
- 所有状态落在 `<data_dir>/user_data/extensions/intraday_t/`，不进 paper 域。

## 参数可调（用户 m49905 第 3 条：后续 AI 优化）

`config.json` 的 `params` 是唯一调参面：改 JSON 就改行为，不需要动代码。
`store.DEFAULT_PARAMS` 里每个值都标注了实证来历。
"""
from app.extensions import BACKEND_EXTENSION_API_VERSION, BackendExtensionRegistrar

EXTENSION_ID = "official.intraday-t"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION


def setup(registrar: BackendExtensionRegistrar) -> None:
    from .routes import build_router

    registrar.include_router(build_router())
