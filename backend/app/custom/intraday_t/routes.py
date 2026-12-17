"""做T扩展的 HTTP 入口 —— 只注册一组路由 + 一个 lifespan 后台线程。

与 `paper_execution` / `xueqiu_follow` 同一套接入方式：不修改主应用、不改核心
API、不改任何既有策略。所有写操作都作用在本扩展自己的目录与自己的模拟账户上。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.strategy import paper

from . import store
from .service import IntradayTService

logger = logging.getLogger(__name__)

#: 本扩展创建的模拟账户名统一前缀，便于在账户列表里一眼认出。
ACCOUNT_NAME_PREFIX = "做T-"


class ConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    dry_run: bool | None = None
    interval_seconds: int | None = Field(
        default=None, ge=store.MIN_INTERVAL_SECONDS, le=store.MAX_INTERVAL_SECONDS
    )
    accounts: list[str] | None = Field(default=None, max_length=20)
    params: dict | None = None


class AccountRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, max_length=60)
    initial_cash: float = Field(default=1_000_000.0, ge=10_000.0, le=100_000_000.0)
    account_id: str | None = Field(default=None, max_length=60)
    bind: bool = True


class ResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    what: str = Field(default="state", pattern="^(state|config)$")


def build_router() -> APIRouter:
    service: IntradayTService | None = None

    @asynccontextmanager
    async def lifespan(app):
        nonlocal service
        thread = None
        lease = None
        try:
            repo = getattr(app.state, "repo", None)
            if repo is None:
                raise ValueError("数据仓库未就绪")
            data_dir = Path(repo.store.data_dir)
            root = store.root_dir(data_dir)
            # SQLite 排他锁：跨平台、进程退出即释放，禁止多个后端同时做T。
            lease = sqlite3.connect(root / "runner.sqlite", timeout=0)
            lease.execute("BEGIN EXCLUSIVE")
            active = IntradayTService(
                data_dir, repo, getattr(app.state, "quote_service", None)
            )
            service = active
            thread = threading.Thread(target=active.loop, name="intraday-t", daemon=True)
            thread.start()
            logger.info("intraday_t 扩展已启动 (data_dir=%s)", data_dir)
        except Exception:
            logger.exception("intraday_t 扩展不可用")
            service = None
        try:
            yield
        finally:
            if service is not None:
                service.stopping.set()
            if thread is not None:
                thread.join(timeout=3)
            if lease is not None:
                lease.close()
            service = None

    router = APIRouter(
        prefix="/api/custom/intraday-t", tags=["custom-intraday-t"], lifespan=lifespan
    )

    def require() -> IntradayTService:
        if service is None:
            raise HTTPException(503, "做T扩展未就绪或已有其他进程在运行，请检查后端日志")
        return service

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (ValueError, KeyError) as exc:
            raise HTTPException(409, str(exc)) from exc
        except (OSError, TypeError) as exc:
            logger.warning("intraday_t 接口失败: %s", exc)
            raise HTTPException(409, "做T扩展读写数据失败，请检查数据目录与配置") from exc

    @router.get("/status")
    def get_status():
        return call(require().status)

    @router.put("/config")
    def put_config(body: ConfigRequest):
        svc = require()
        updates = body.model_dump(exclude_none=True)
        if body.accounts is not None:
            # 只接受真实存在的账户，避免拼错 id 后静默不交易。
            known = set(paper.list_account_ids(svc.data_dir))
            missing = [a for a in body.accounts if a not in known]
            if missing:
                raise HTTPException(409, f"这些模拟账户不存在: {', '.join(missing[:5])}")
        if body.params:
            unknown = [k for k in body.params if k not in store.DEFAULT_PARAMS]
            if unknown:
                raise HTTPException(409, f"未知参数: {', '.join(unknown[:5])}")
        store.save_config(svc.data_dir, updates)
        return call(svc.status)

    @router.post("/run")
    def run_once(force: bool = True):
        """手动跑一轮。`force=true` 时忽略交易时段闸门（收盘后用于验证）。"""
        return call(require().tick, force=force)

    @router.post("/reset")
    def reset(body: ResetRequest | None = None):
        svc = require()
        what = (body.what if body else "state")
        if what == "config":
            store.save_config(svc.data_dir, {
                "enabled": False, "dry_run": True,
                "interval_seconds": 30, "accounts": [], "params": dict(store.DEFAULT_PARAMS),
            })
            return call(svc.status)
        return store.reset_state(svc.data_dir)

    @router.get("/rounds")
    def get_rounds(limit: int = 50):
        svc = require()
        state = store.load_state(svc.data_dir)
        rounds = list(state.get("rounds") or [])[-max(1, min(200, limit)):]
        return {
            "day": state.get("day"),
            "rounds": rounds,
            "count": len(rounds),
            "pnl_amount": round(sum(float(r.get("pnl_amount") or 0.0) for r in rounds), 2),
        }

    @router.post("/accounts")
    def create_account(body: AccountRequest):
        """新建（或复用）一个本扩展**专用**的模拟账户，并可自动绑定。

        绝不改动任何既有账户的现金/持仓/参数 —— `paper.create_account` 对已存在
        id 是幂等的，只返回原账户（用户 m49925 第 1 条）。
        """
        svc = require()
        name = (body.name or "").strip() or "做T专用"
        if not name.startswith(ACCOUNT_NAME_PREFIX):
            name = ACCOUNT_NAME_PREFIX + name
        account_id = (body.account_id or "").strip() or f"intraday_t_{uuid.uuid4().hex[:10]}"
        account = call(
            paper.create_account,
            svc.data_dir,
            float(body.initial_cash),
            account_id=paper.validate_account_id(account_id),
            name=name,
        )
        if body.bind:
            config = store.load_config(svc.data_dir)
            accounts = list(config.get("accounts") or [])
            if account["id"] not in accounts:
                accounts.append(account["id"])
            store.save_config(svc.data_dir, {"accounts": accounts})
        return {"account": account, "status": call(svc.status)}

    @router.delete("/accounts/{account_id}")
    def unbind_account(account_id: str):
        """只解除绑定，**不删除**账户（删账户是 paper 域的事，交给界面）。"""
        svc = require()
        config = store.load_config(svc.data_dir)
        accounts = [a for a in (config.get("accounts") or []) if a != account_id]
        store.save_config(svc.data_dir, {"accounts": accounts})
        return call(svc.status)

    return router
