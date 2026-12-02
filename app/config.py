"""Application configuration and dynamic environment getters for wechat-ai-cs.

Note: This module is strictly side-effect-free at import time (never creates directories).
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

BASE_DIR: Path = Path(__file__).resolve().parent.parent

DEFAULT_ACCOUNT_ID: str = (
    os.environ.get("WECHAT_AI_DEFAULT_ACCOUNT_ID", "").strip() or "default_bot"
)

DATA_DIR: Path = Path(
    os.environ.get("WECHAT_AI_DATA_DIR", "").strip() or (BASE_DIR / "data")
)

_RAW_DB_PATH: str = (
    os.environ.get("WECHAT_AI_DB_PATH", "").strip()
    or os.environ.get("DB_PATH", "").strip()
)
DB_PATH: Path | str = (
    ":memory:"
    if _RAW_DB_PATH == ":memory:"
    else Path(_RAW_DB_PATH or (DATA_DIR / "wechat_ai_cs.db"))
)

WECHAT_AI_ADMIN_PASSWORD: str = (
    os.environ.get("WECHAT_AI_ADMIN_PASSWORD")
    or os.environ.get("ADMIN_PASSWORD")
    or "admin123"
)

_DEFAULT_TOKEN_SECRET: str = secrets.token_hex(32)
TOKEN_SECRET: str = (
    os.environ.get("WECHAT_AI_TOKEN_SECRET")
    or os.environ.get("TOKEN_SECRET")
    or _DEFAULT_TOKEN_SECRET
)

TOKEN_EXPIRE_SECONDS: int = int(
    os.environ.get("WECHAT_AI_TOKEN_EXPIRE_SECONDS", "86400")
)


def get_default_account_id() -> str:
    return (
        os.environ.get("WECHAT_AI_DEFAULT_ACCOUNT_ID", "").strip()
        or "default_bot"
    )


def get_data_dir() -> Path:
    env_dir = os.environ.get("WECHAT_AI_DATA_DIR", "").strip()
    return Path(env_dir) if env_dir else (BASE_DIR / "data")


def get_db_path() -> Path | str:
    env_path = (
        os.environ.get("WECHAT_AI_DB_PATH", "").strip()
        or os.environ.get("DB_PATH", "").strip()
    )
    if env_path == ":memory:":
        return ":memory:"
    if env_path:
        candidate = Path(env_path)
        # 审查 #9：相对路径统一相对 BASE_DIR 解析，避免受当前工作目录影响
        if not candidate.is_absolute():
            candidate = BASE_DIR / candidate
        return candidate
    return get_data_dir() / "wechat_ai_cs.db"


def get_bind_host() -> str:
    """服务实际绑定的主机（审查 #2 用它判断是否只监听本机）。"""
    return (os.environ.get("WECHAT_AI_HOST", "").strip() or "127.0.0.1")


def is_loopback_host(host: str) -> bool:
    """判断 host 是否只对本机可见（127.0.0.0/8、::1、localhost）。"""
    text = (host or "").strip().lower()
    if text in {"localhost", "::1", "[::1]", "0:0:0:0:0:0:0:1"}:
        return True
    if text.startswith("127."):
        return True
    return False


def get_admin_password() -> str:
    return (
        os.environ.get("WECHAT_AI_ADMIN_PASSWORD")
        or os.environ.get("ADMIN_PASSWORD")
        or "admin123"
    )


def get_token_secret() -> str:
    return (
        os.environ.get("WECHAT_AI_TOKEN_SECRET")
        or os.environ.get("TOKEN_SECRET")
        or TOKEN_SECRET
    )
