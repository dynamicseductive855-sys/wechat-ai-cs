"""FastAPI 入口：装配数据库、知识库、引擎与路由，并挂载网页控制台。

启动方式（uvicorn 需要的是模块级 ``app``）::

    .venv\\Scripts\\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.adapters.mock_adapter import MockAdapter
from app.adapters.webhook_adapter import WebhookAdapter
from app.config import (
    BASE_DIR,
    get_admin_password,
    get_bind_host,
    get_db_path,
    get_default_account_id,
    is_loopback_host,
)
from app.core.engine import CustomerServiceEngine
from app.core.learner import SelfLearner
from app.db.database import Database
from app.knowledge.provider import SQLiteKnowledgeProvider

from .api.routes import ApiContext, router

logger = logging.getLogger("wechat_ai_cs")

DEFAULT_ADMIN_PASSWORD = "admin123"


def _warn_insecure_startup(db: Database | None = None, account_id: str = "") -> None:
    """对外可访问却仍用默认密码 / 空 Webhook 密钥时，启动即告警（R4 #2、R5 #4）。

    两条告警互相独立：只有**确实**还在用默认密码才报密码问题；只有数据库里
    该账号**确实**没有 Webhook 密钥才报密钥问题（拿不到账号信息时不猜）。
    """
    try:
        bind_host = get_bind_host()
        if is_loopback_host(bind_host):
            return
        if get_admin_password() == DEFAULT_ADMIN_PASSWORD:
            logger.warning(
                "安全告警：服务监听在 %s（对外可访问），却仍在使用默认管理员密码 admin123。"
                "请设置环境变量 WECHAT_AI_ADMIN_PASSWORD 后重启；在此之前非本机登录会被拒绝。",
                bind_host,
            )
        if db is not None:
            account = db.get_or_create_account(account_id or get_default_account_id())
            rules = dict(account.get("rules") or {})
            if not str(rules.get("webhook_secret") or "").strip():
                logger.warning(
                    "安全告警：服务监听在 %s（对外可访问），但当前账号没有配置 Webhook 密钥："
                    "入站回调会被拒绝（403）。请在「通道接入与运营数据」里设置密钥。",
                    bind_host,
                )
    except Exception:  # noqa: BLE001 - 告警失败不影响启动
        logger.debug("启动安全告警计算失败", exc_info=True)

WEB_DIR = BASE_DIR / "web"


def build_context(db: Database, account_id: str = "") -> ApiContext:
    """按数据库实例装配出整套依赖（测试可直接复用）。"""
    provider = SQLiteKnowledgeProvider(db)
    learner = SelfLearner(db, provider)
    engine = CustomerServiceEngine(db, provider, learner=learner)
    _warn_insecure_startup(db, account_id or get_default_account_id())
    ctx = ApiContext(
        db=db,
        provider=provider,
        learner=learner,
        engine=engine,
        mock_adapter=MockAdapter(),
        webhook_adapter=WebhookAdapter(),
        account_id=(account_id or get_default_account_id()),
    )
    return ctx


def create_app(db_path: str | Path | None = None, account_id: str = "") -> FastAPI:
    """创建应用；``db_path`` 传 ``:memory:`` 可做全内存测试。"""
    app = FastAPI(title="微信 AI 客服系统", version="1.0.0", docs_url="/api/docs", redoc_url=None)
    db = Database(db_path if db_path is not None else get_db_path())
    db.init_schema()
    acct = (account_id or get_default_account_id())
    db.ensure_account(acct)
    app.state.db = db
    app.state.ctx = build_context(db, account_id=acct)

    # 审查 #9：把最终生效的数据库路径打进日志，避免「改了配置却连到旧库」
    resolved = getattr(db, "db_path", db_path)
    logger.info("wechat-ai-cs 使用数据库：%s", resolved)

    app.include_router(router)

    @app.exception_handler(ValueError)
    async def _value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
        """适配器/知识库的参数校验异常统一转 400，避免暴露成 500。"""
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    if WEB_DIR.is_dir():
        app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")

    @app.on_event("shutdown")
    async def _shutdown() -> None:  # pragma: no cover - 进程退出时执行
        """收尾顺序：先停引擎与后台回调，最后关数据库。

        顺序反了会出现「回调任务在 db.close() 之后写 usage_logs」的噪声异常。
        """
        try:
            await app.state.ctx.engine.aclose()
        except Exception:  # noqa: BLE001
            logger.warning("关闭引擎时出错（已忽略）", exc_info=True)

        bg_tasks = getattr(app.state, "bg_tasks", None) or set()
        running = [task for task in bg_tasks if not task.done()]
        if running:
            _done, pending = await asyncio.wait(running, timeout=5.0)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        bg_tasks.clear()

        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass

    return app


def _default_app() -> FastAPI:
    return create_app()


app = _default_app()


__all__: list[str] = ["app", "build_context", "create_app"]
