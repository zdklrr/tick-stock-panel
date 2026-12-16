"""雪球只读客户端：匿名游客 cookie 即可读取组合详情 / 调仓明细 / 净值。

实测结论 (2026-11-19, v0.3.66 探测):
  - `cubes/show.json?symbol=ZHxxxxxxx`           匿名 200, 带 last_rebalancing /
    last_success_rebalancing / holdings(权重) —— 「这组合现在持什么」够用;
  - `cubes/rebalancing/show_origin.json?rb_id=`  匿名 200, 带 rebalancing_histories
    (每只票的 prev_weight / target_weight / price) —— **跟单真正需要的逐笔变动**;
  - `cubes/nav_daily/all.json?cube_symbol=`      匿名 200, 净值曲线;
  - `cubes/list.json?user_id=`                   匿名 200, 某人名下所有组合;
  - `query/v1/search/user.json` / `search/cube.json` 匿名 200, 按用户名/组合名反查 id;
  - `cubes/rebalancing/history.json`              必须登录 (400/10022), 不用它。

因此本模块默认走匿名, 不要求用户提供账号密码; 若用户额外贴了登录 cookie,
就带上它 (登录态能读到更多, 也更不容易被限流)。

设计约束:
  - **只 GET, 绝不 POST 到雪球** —— 跟单只需要读, 任何写操作都可能触发风控;
  - 每次请求都复用同一个 session cookie, 首次自动从首页拿 xq_a_token;
  - 所有异常收敛成 `XueqiuError(可读中文)`, 不把堆栈/URL 细节抛给界面;
  - 结果做 5 秒内存缓存, 界面上狂点刷新不会把雪球打爆。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_BASE = "https://xueqiu.com"
_HOME = f"{_BASE}/"
_TIMEOUT = 20.0
_CACHE_TTL = 5.0
#: 相邻两次真实请求之间的最小间隔 (秒)。
#:
#: v0.3.83 (用户 m46478 / m46516): 轮询下限从 60 秒降到 10 秒之后, 一轮 tick 里
#: 要打好几次雪球 (每个目标 cube_detail + cube_rebalance + pending 链)。原来没有
#: 任何节流, 降到 10 秒就会变成「十几毫秒连发一串」—— 那正是雪球 WAF 最容易
#: 判成爬虫的形态。把节流放在最底层的 `_get()`: 不管上层怎么循环、开几个目标,
#: 相邻请求一定隔开 1.2 秒, 这是实测能长期稳定拿到数据的节奏 (见 0.3.66 探测)。
#: 命中缓存不请求, 自然也不消耗这个间隔。
_MIN_REQ_GAP = 1.2
_gap_lock = threading.Lock()
_last_req_at = 0.0


class XueqiuError(RuntimeError):
    """可读的雪球访问错误 (界面直接展示 message)。"""


# 错误码 → 人话。命中不了的走兜底文案。
_ERR_HINTS = {
    "10022": "雪球要求登录后才能读取调仓历史, 请在设置里贴一次登录 cookie",
    "400016": "雪球判定需要重新登录 (cookie 已失效)",
    "20809": "该组合不存在, 请检查组合代码或组合名",
    "10026": "雪球返回异常, 稍后重试",
    "10020": "该用户不存在, 请检查用户名",
}


class XueqiuClient:
    """一个实例持有一份 cookie jar，可在多次请求间复用。"""

    def __init__(self, cookie: str = "") -> None:
        self._cookie = (cookie or "").strip()
        self._jar: dict[str, str] = {}
        if self._cookie:
            # 用户贴的 cookie 直接进 jar，后面自己补游客 cookie 时不覆盖已有键
            for part in self._cookie.split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    self._jar[k.strip()] = v.strip()
        self._booted = False
        self._cache: dict[str, tuple[float, Any]] = {}

    # ---------- 底层 ----------

    def _headers(self, referer: str) -> dict[str, str]:
        h = {
            "User-Agent": _UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": referer,
        }
        if self._jar:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self._jar.items())
        return h

    def _absorb(self, setcookies) -> None:
        for line in setcookies or []:
            head = line.split(";", 1)[0]
            if "=" in head:
                k, v = head.split("=", 1)
                k = k.strip()
                # 已有登录态就不让游客 cookie 覆盖
                if k in self._jar and self._jar[k]:
                    continue
                self._jar[k] = v.strip()

    def _get(self, path: str, *, referer: str = _HOME) -> Any:
        global _last_req_at
        url = path if path.startswith("http") else f"{_BASE}{path}"
        # 全局节流 (v0.3.83): 进程内所有请求排队, 相邻两次至少隔 _MIN_REQ_GAP 秒。
        # 用模块级锁 + 时间戳而不是实例属性, 因为一轮 tick 里服务会新建 client,
        # 也可能同时有手动「跟一次」的 client —— 节流必须跨实例生效。
        with _gap_lock:
            wait = _MIN_REQ_GAP - (time.monotonic() - _last_req_at)
            if wait > 0:
                time.sleep(wait)
            _last_req_at = time.monotonic()
        req = urllib.request.Request(url, headers=self._headers(referer))
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
                raw = resp.read()
                self._absorb(resp.headers.get_all("Set-Cookie"))
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            self._absorb(exc.headers.get_all("Set-Cookie") if exc.headers else [])
            status = exc.code
        except Exception as exc:  # noqa: BLE001
            raise XueqiuError(f"连不上雪球: {type(exc).__name__}") from exc

        text = raw.decode("utf-8", "replace")
        try:
            payload = json.loads(text)
        except Exception:  # noqa: BLE001
            # WAF 挑战页 / HTML 错误页都落到这里
            if "_waf_" in text or "<html" in text[:400].lower():
                raise XueqiuError("雪球返回了验证页 (风控), 稍后重试或贴登录 cookie")
            raise XueqiuError(f"雪球返回非 JSON (HTTP {status})")

        if isinstance(payload, dict):
            code = str(payload.get("error_code") or "")
            if code:
                hint = _ERR_HINTS.get(code) or payload.get("error_description") or f"雪球返回错误 {code}"
                raise XueqiuError(str(hint))
        return payload

    def _cached(self, key: str, loader):
        hit = self._cache.get(key)
        now = time.time()
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1]
        value = loader()
        self._cache[key] = (now, value)
        return value

    def _boot(self) -> None:
        """首次访问首页拿游客 cookie (xq_a_token)。失败不抛 —— 有些接口不需要。"""
        if self._booted:
            return
        self._booted = True
        try:
            self._get("/")
        except XueqiuError as exc:
            logger.info("雪球首页预热失败 (继续尝试接口): %s", exc)

    # ---------- 业务 ----------

    def resolve_user_id(self, name: str) -> dict:
        """按昵称反查用户, 返回 {id, name, followers}。找不到抛 XueqiuError。"""
        name = (name or "").strip()
        if not name:
            raise XueqiuError("用户名不能为空")
        self._boot()
        q = urllib.parse.quote(name)
        payload = self._cached(f"user:{name}", lambda: self._get(f"/query/v1/search/user.json?q={q}&count=10&page=1"))
        for row in (payload or {}).get("list") or []:
            if str(row.get("screen_name") or "").strip() == name:
                return {
                    "id": row.get("id"),
                    "name": row.get("screen_name"),
                    "followers": row.get("followers_count"),
                }
        raise XueqiuError(f"雪球上没找到用户「{name}」")

    def list_user_cubes(self, user_id: int | str) -> list[dict]:
        """列某用户名下的组合: [{symbol, name, description, last_rb_id}]。"""
        self._boot()
        payload = self._cached(
            f"cubes:{user_id}",
            lambda: self._get(f"/cubes/list.json?user_id={user_id}"),
        )
        out = []
        for row in (payload or {}).get("list") or []:
            sym = str(row.get("symbol") or "").upper()
            if not sym.startswith("ZH"):
                continue
            out.append({
                "symbol": sym,
                "name": row.get("name"),
                "description": row.get("description"),
                "last_rb_id": row.get("last_rb_id"),
            })
        return out

    def find_cube_by_name(self, name: str) -> dict:
        """按组合名搜组合, 返回 {symbol, name, owner_id}。"""
        name = (name or "").strip()
        if not name:
            raise XueqiuError("组合名不能为空")
        self._boot()
        q = urllib.parse.quote(name)
        payload = self._cached(f"cubesearch:{name}", lambda: self._get(f"/query/v1/search/cube.json?q={q}&count=10&page=1"))
        rows = (payload or {}).get("list") or []
        for row in rows:
            if str(row.get("name") or "").strip() == name:
                return {
                    "symbol": str(row.get("symbol") or "").upper(),
                    "name": row.get("name"),
                    "owner_id": row.get("owner_id"),
                }
        if rows:
            row = rows[0]
            return {
                "symbol": str(row.get("symbol") or "").upper(),
                "name": row.get("name"),
                "owner_id": row.get("owner_id"),
            }
        raise XueqiuError(f"雪球上没找到组合「{name}」")

    def cube_detail(self, symbol: str) -> dict:
        """组合详情: 名称/净值/最近一次成功的调仓 id 与持仓权重。"""
        symbol = (symbol or "").strip().upper()
        if not symbol:
            raise XueqiuError("组合代码不能为空")
        self._boot()
        payload = self._cached(f"detail:{symbol}", lambda: self._get(f"/cubes/show.json?symbol={symbol}"))
        if not isinstance(payload, dict):
            raise XueqiuError("组合详情格式异常")
        # 注意: 雪球对「没有该数据」的字段返回的是 null 而不是缺键, 所以
        # `payload.get("last_rebalancing", {})` 拿到的是 None 而不是 {} —— 必须
        # 再套一层 `or {}`, 否则 .get() 直接 AttributeError (实测踩过)。
        success = payload.get("last_success_rebalancing") or {}
        latest = payload.get("last_rebalancing") or {}
        holdings = success.get("holdings") or latest.get("holdings") or []
        parsed = _parse_holdings(holdings)
        source = "show"

        # v0.3.69 (用户 m40929 第一条): 雪球对一部分组合把 last_success_rebalancing /
        # last_rebalancing 整个返回 null (实测 ZH3259672 果上随缘20cm、ZH3498358
        # 无问西东 就是这样), 于是 holdings 恒为空 → 跟单算出「0 笔」, 界面上连
        # 股票名都看不到。
        #
        # v0.3.77 (用户 m43490 实测纠正): **绝不能用单笔 rebalancing_histories 反推**。
        # 实测 show_origin 的 `holdings` 恒为 null, 而 `rebalancing_histories` 只列出
        # **本次变动的股票**: ZH3498358 真实持有 3 只 (华胜天成 0.96% / 银华日利ETF
        # 0.85% / 真视通 1.03%), 而它最近一笔调仓只写了「真视通 None→1.0」——
        # 拿这个当持仓, 另外两只会被 `plan_orders` 判成清仓**全部卖掉**。
        # 正确的做法是沿 `prev_bebalancing_id` 回溯整条链, 用每一笔的
        # `target_weight` (= 调仓后权重) 从根往前滚出完整持仓。
        if not parsed:
            # v0.3.79 (用户 m44475): 先试登录态下的 `current.json` —— 它带着
            # **完整持仓** (实测 4/5 个目标只有这条路拿得到)。拿不到再退回
            # 增量跟单 (`source="none"`)。
            try:
                cur = self.cube_current(symbol)
            except XueqiuError as exc:
                logger.info("雪球组合 %s 读当前持仓失败: %s", symbol, exc)
                cur = {}
            if cur.get("holdings"):
                # 用当前持仓。锚点也换成 current.json 那笔 —— 持仓与调仓号必须
                # 同源, 否则 `pending_rebalances` 会从一个「比持仓更旧」的点开始
                # 往回走, 把已经体现在 holdings 里的变动再跟一遍。
                return {
                    "symbol": payload.get("symbol"),
                    "name": payload.get("name"),
                    "owner_id": payload.get("owner_id"),
                    "net_value": payload.get("net_value"),
                    "total_gain": payload.get("total_gain"),
                    "last_rb_id": cur.get("rb_id") or payload.get("last_rb_id"),
                    "last_success_rb_id": success.get("id"),
                    "last_success_at": _ms_to_iso(success.get("created_at")),
                    "holdings": cur["holdings"],
                    "holdings_source": cur.get("holdings_source") or "current",
                    "current_rb_id": cur.get("rb_id"),
                    "current_cash": cur.get("cash"),
                }
            # v0.3.77 (用户 m43490 实测): 这里**不再回溯长链**。实测 ZH3498358 /
            # ZH3259672 的调仓链深 200 步以上仍未到根 (逐步 sleep 1.4s 要 362 秒),
            # 放在同步路径里必然超时、还会被雪球限流。正确做法是让上层
            # (`routes.sync_target`) 走 `pending_rebalances` **增量跟单**: 只按本次
            # 变动的票下差量单, 没提到的票一律不动, 从根上消灭误清仓。
            source = "none"
            logger.info("雪球组合 %s 详情里没有持仓, 本次按调仓明细增量跟随", symbol)

        return {
            "symbol": payload.get("symbol"),
            "name": payload.get("name"),
            "owner_id": payload.get("owner_id"),
            "net_value": payload.get("net_value"),
            "total_gain": payload.get("total_gain"),
            "last_rb_id": payload.get("last_rb_id"),
            "last_success_rb_id": success.get("id"),
            "last_success_at": _ms_to_iso(success.get("created_at")),
            "holdings": parsed,
            # 持仓来源: "show" = 组合详情直接给的; "current:last_rb" /
            # "current:last_success_rb" = 登录态下 current.json 给的完整持仓;
            # "none" = 都拿不到, 只能按调仓明细增量跟随。
            # 前端与日志用它判断「这个组合的持仓是否可信」, 不参与买卖计算。
            "holdings_source": source,
        }

    def cube_current(self, symbol: str) -> dict:
        """组合**当前完整持仓** (走需登录的 `/cubes/rebalancing/current.json`)。

        v0.3.79 (用户 m44475 现场): `show.json` 对一部分组合把
        `last_rebalancing` / `last_success_rebalancing` / `view_rebalancing`
        整段返回 null (实测 ZH3259672 / ZH3498358 / ZH3649385 / ZH3656719 全是
        这样, 5 个目标里 4 个拿不到持仓), 于是只能走「增量跟单」—— 永远无法
        整体对齐, 模拟盘会一直留着组合里早就清掉的票。

        实测发现: 用户扫码登录之后 (`cookie` 里有 `xq_is_login`),
        `current.json` 从「恒 400 error_code 10022」变成 200, 而且
        **`last_rb.holdings` 就是完整的当日持仓**, 还带 `stock_name` /
        `weight` / `segment_name`(行业) —— 这正是「组合当天完整持仓」的数据源。

        `status` 为 `failed` / `canceled` 的调仓同样带完整 holdings (实测
        ZH3636516 最新一笔 status=failed 但有 3 条 holdings), 所以不按状态过滤。

        匿名访问时这个接口会 400, 上层必须能容忍 (`holdings` 返回空 + 
        `source="none"`), 保持 v0.3.77 的增量跟单不动。
        """
        symbol = (symbol or "").strip().upper()
        if not symbol:
            raise XueqiuError("组合代码不能为空")
        self._boot()
        payload = self._cached(
            f"current:{symbol}",
            lambda: self._get(f"/cubes/rebalancing/current.json?cube_symbol={symbol}"),
        )
        if not isinstance(payload, dict):
            raise XueqiuError("组合当前调仓格式异常")
        # 优先用最后一笔「成功」的, 没有再退回最后一笔 (可能与 show.json 的
        # last_rb_id 不同: current.json 的 last_rb 含 failed/canceled)。
        for key in ("last_success_rb", "last_rb"):
            rb = payload.get(key) or {}
            rows = rb.get("holdings") or []
            if rows:
                return {
                    "rb_id": rb.get("id"),
                    "status": rb.get("status"),
                    "created_at": _ms_to_iso(rb.get("created_at")),
                    "cash": rb.get("cash"),
                    "holdings": _parse_holdings(rows),
                    "holdings_source": f"current:{key}",
                }
        return {"rb_id": None, "status": None, "created_at": None,
                "cash": None, "holdings": [], "holdings_source": "none"}

    def cube_rebalance(self, rb_id: int | str) -> dict:
        """某一次调仓的逐笔变动 —— 跟单执行只要这个。"""
        rb_id = str(rb_id or "").strip()
        if not rb_id:
            raise XueqiuError("调仓 id 不能为空")
        self._boot()
        payload = self._cached(f"rb:{rb_id}", lambda: self._get(f"/cubes/rebalancing/show_origin.json?rb_id={rb_id}"))
        rb = (payload or {}).get("rebalancing") or {}
        if not rb:
            raise XueqiuError("这次调仓的明细读不到")
        return {
            "rb_id": rb.get("id"),
            "status": rb.get("status"),
            "created_at": _ms_to_iso(rb.get("created_at")),
            "error_status": rb.get("error_status"),
            # v0.3.77 (用户 m43462): 链路回溯要顺着 prev_bebalancing_id 往回走。
            "prev_rb_id": rb.get("prev_bebalancing_id"),
            "cash": rb.get("cash"),
            "trades": [_parse_history(h) for h in (rb.get("rebalancing_histories") or [])],
        }

    def pending_rebalances(
        self,
        anchor_rb_id: int | str,
        applied_ids: set[str] | list[str] | tuple[str, ...] = (),
        *,
        max_depth: int = 20,
    ) -> list[dict]:
        """从最新一笔调仓往回走, 收集**还没跟过**的那些调仓 (按时间从早到晚)。

        这是用户 m43462「每次更新的时候可以查一下当天的调仓历史」的正解, 也是
        m43490 那个「反推持仓会误清仓」问题的安全绕法:

          * 只往回走到 `applied_ids` 里已经跟过的那一笔就停, 所以一次同步通常
            只有 1~3 个请求 (实测链深可达 200+ 步、全量回溯要 6 分钟, 不可行);
          * 返回的是「增量明细」而不是「推测出来的持仓」—— 拿不到的持仓就不猜,
            由调用方降级成「只跟变动、不动没提到的票」, 从根上消灭误清仓。

        参数:
          anchor_rb_id: 最新一笔调仓号 (`cube_detail` 的 last_success_rb_id / last_rb_id)
          applied_ids:  已经跟过的调仓号 (`store.load_applied` 里的 rb_ids)
        返回: [cube_rebalance 的返回, ...], 最早的一笔在前。
        """
        anchor = str(anchor_rb_id or "").strip()
        if not anchor:
            return []
        done = {str(x) for x in (applied_ids or ()) if str(x).strip()}
        out: list[dict] = []
        cur: str | None = anchor
        depth = 0
        while cur and depth < max_depth:
            if cur in done:
                break
            try:
                reb = self.cube_rebalance(cur)
            except XueqiuError as exc:
                logger.info("雪球调仓链在 %s 处读不到 (%s), 本次只跟已读到的部分", cur, exc)
                break
            out.append(reb)
            depth += 1
            nxt = str(reb.get("prev_rb_id") or "").strip()
            cur = nxt if nxt and nxt != cur else None
        out.reverse()
        return out

    def holdings_from_chain(
        self,
        anchor_rb_id: int | str,
        *,
        max_depth: int = 200,
    ) -> dict:
        """沿 prev_bebalancing_id 往回走, 重建出 anchor 这一笔之后的**完整持仓**。

        为什么必须这样做 (v0.3.77, 用户 m43462 / m43490 实测):
          雪球对一部分组合 (实测 ZH3259672 果上随缘20cm、ZH3498358 无问西东)
          把 show.json 里 last_success_rebalancing / last_rebalancing /
          view_rebalancing **三个键整个返回 null**, 而 show_origin 的
          `holdings` 也恒为 null、`rebalancing_histories` **只列出本次变动的股票**。
          于是 0.3.69 那套「用单笔调仓明细 target_weight>0 反推持仓」拿到的是极不
          完整的持仓 —— 实测 ZH3498358 真实持有 3 只 (华胜天成/银华日利ETF/真视通),
          反推只有「真视通 1.0%」, 剩下两只会被当清仓**全部卖掉**。
          唯一正确的重建方式: 每一笔 histories 里的 `weight` 就是**调仓后的权重**
          (实测 243229233 华胜天成 prev_weight=5.0 / weight=1.0), 沿
          `prev_bebalancing_id` 从根往前滚到 anchor, state[symbol]=weight;
          weight<=0 即该票已清仓。用户 m43462 要的「查当天完整调仓历史」,
          本质就是这个 —— 一次回溯把当天 (乃至建仓以来) 所有调仓都吃掉, 天然
          不会漏跟一天内的多次调仓: 滚完的持仓与账户现仓取差, 差额就是要下的单。

        返回:
          {"holdings": [{"symbol","name","weight"}], "complete": bool,
           "depth": int, "root_rb_id": str|None}
        `complete=False` 表示回溯到 max_depth 仍未到根, 持仓**不完整** ——
        这时绝不能据此清仓, 调用方必须降级成「只跟变动明细」。
        """
        anchor = str(anchor_rb_id or "").strip()
        if not anchor:
            raise XueqiuError("调仓 id 不能为空")
        chain: list[dict] = []
        cur: str | None = anchor
        depth = 0
        root_hit = False
        while cur and depth < max_depth:
            reb = self.cube_rebalance(cur)
            chain.append(reb)
            nxt = str(reb.get("prev_rb_id") or "").strip()
            depth += 1
            if not nxt or nxt == cur:
                # 走到根: 这一笔是组合的第一笔调仓, 它的 histories 列出了当时
                # 建仓的全部标的, 所以从根往前滚是完整的。
                root_hit = True
                break
            cur = nxt

        state: dict[str, dict] = {}
        for reb in reversed(chain):
            for t in reb.get("trades") or []:
                sym = str(t.get("symbol") or "").upper()
                if not sym:
                    continue
                weight = _weight_of(t.get("target_weight"))
                if weight <= 0:
                    state.pop(sym, None)
                    continue
                prev = state.get(sym) or {}
                state[sym] = {
                    "symbol": sym,
                    "name": t.get("name") or prev.get("name"),
                    "weight": weight,
                }
        holdings = [row for row in state.values() if _weight_of(row.get("weight")) > 0]
        holdings.sort(key=lambda r: -_weight_of(r.get("weight")))
        return {
            "holdings": holdings,
            "complete": root_hit,
            "depth": depth,
            "root_rb_id": str(chain[-1].get("rb_id")) if root_hit and chain else None,
        }

    def nav_daily(self, symbol: str) -> list[dict]:
        """净值曲线 (给界面画个小图用), 失败返回空列表。"""
        try:
            payload = self._cached(f"nav:{symbol}", lambda: self._get(f"/cubes/nav_daily/all.json?cube_symbol={symbol}"))
        except XueqiuError:
            return []
        rows = []
        for block in payload or []:
            for point in block.get("list") or []:
                rows.append({"date": point.get("date"), "value": point.get("value"), "percent": point.get("percent")})
        return rows


def _ms_to_iso(value) -> str | None:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _weight_of(value) -> float:
    """雪球的权重有时是字符串、有时是 null, 统一成 float (拿不到就是 0)。

    下游 `engine.plan_orders` 会直接做算术, 留字符串会在乘法处炸掉,
    所以在这一层就归一 —— 这是唯一从外部 JSON 进来的入口。
    """
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    if out != out or out in (float("inf"), float("-inf")):  # NaN / inf
        return 0.0
    return out


def _parse_holdings(rows) -> list[dict]:
    out = []
    for row in rows or []:
        sym = str(row.get("stock_symbol") or "").upper()
        if not sym:
            continue
        out.append({
            "symbol": _to_std_symbol(sym),
            "name": row.get("stock_name"),
            "weight": _weight_of(row.get("weight")),
            # v0.3.79 (用户 m44475 第二条「显示的还不够详细」): 雪球 holdings
            # 里带 segment_name (行业板块), 顺手带上给界面展示, 不参与计算。
            "industry": (str(row.get("segment_name") or "").strip() or None),
        })
    return out


def _parse_history(row) -> dict:
    sym = _to_std_symbol(str(row.get("stock_symbol") or "").upper())
    prev_w = row.get("prev_weight")
    target_w = row.get("target_weight")
    return {
        "symbol": sym,
        "name": row.get("stock_name"),
        "prev_weight": _weight_of(prev_w),
        "target_weight": _weight_of(target_w),
        "price": row.get("price"),
        "proactive": bool(row.get("proactive")),
        # 方向由权重变化推导: 新进/加仓 → buy, 清仓/减仓 → sell
        "action": _action_of(prev_w, target_w),
    }


def _action_of(prev_w, target_w) -> str:
    before = float(prev_w or 0.0)
    after = float(target_w or 0.0)
    if after > before + 1e-9:
        return "buy"
    if after < before - 1e-9:
        return "sell"
    return "hold"


def _to_std_symbol(xq_symbol: str) -> str:
    """雪球用 SH600519 / SZ000001，TSP 用 600519.SH / 000001.SZ。"""
    text = (xq_symbol or "").strip().upper()
    if len(text) > 2 and text[:2] in ("SH", "SZ", "BJ"):
        return f"{text[2:]}.{text[:2]}"
    return text
