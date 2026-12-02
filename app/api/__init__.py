"""API 包：对外暴露 ``router`` 与装配用的 ``ApiContext``。"""

from __future__ import annotations

from .routes import ApiContext, get_ctx, require_auth, router

__all__ = ["ApiContext", "get_ctx", "require_auth", "router"]
