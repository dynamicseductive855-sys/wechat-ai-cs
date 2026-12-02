"""登录鉴权：管理员口令 + HMAC 签名 Token。

为什么不引 JWT 库：需求只有"本机单管理员登录"，用标准库 hmac 足够，
少一个依赖对技术小白更友好。Token 形如 ``<exp>.<signature>``。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Any

TOKEN_TYPE = "bearer"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def sign_token(secret: str, expires_at: int) -> str:
    payload = f"wechat-ai-cs:{expires_at}".encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest()
    return f"{expires_at}.{_b64(signature)}"


def issue_token(secret: str, expire_seconds: int = 86400) -> dict[str, Any]:
    expires_at = int(time.time()) + max(60, int(expire_seconds))
    return {
        "token": sign_token(secret, expires_at),
        "token_type": TOKEN_TYPE,
        "expires_in": max(60, int(expire_seconds)),
    }


def verify_token(secret: str, token: str) -> bool:
    text = (token or "").strip()
    if "." not in text:
        return False
    exp_raw, sig_raw = text.split(".", 1)
    try:
        expires_at = int(exp_raw)
    except ValueError:
        return False
    if expires_at < int(time.time()):
        return False
    try:
        provided = _unb64(sig_raw)
    except Exception:  # noqa: BLE001 - 非法 base64 一律视为无效 token
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        f"wechat-ai-cs:{expires_at}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return hmac.compare_digest(expected, provided)


def check_password(expected: str, provided: str) -> bool:
    return hmac.compare_digest((expected or "").encode("utf-8"), (provided or "").encode("utf-8"))


__all__ = ["TOKEN_TYPE", "check_password", "issue_token", "sign_token", "verify_token"]
