"""Webhook 渠道适配器：对接真实微信/第三方中转（入站回调 + 出站转发）。

安全约定：
- 入站必须带 ``X-Webhook-Secret``，且与账号 ``rules.webhook_secret`` 完全一致；
  账号未配置 secret 时视为"本机自用模式"，不校验。
- 出站只在 ``rules.outbound_webhook_url`` 非空时发生，失败不抛给调用方（记日志即可），
  避免"微信已经收到消息、回复没发出去还把请求打挂"。
"""

from __future__ import annotations

import hmac
import logging
from typing import Any

import httpx

from app.adapters.base import (
    ChannelAdapter,
    InboundMessage,
    OutboundMessage,
)

logger = logging.getLogger(__name__)

WEBHOOK_CHANNEL = "webhook"
SECRET_HEADER = "X-Webhook-Secret"
_DEFAULT_TIMEOUT = 5.0


def secrets_match(expected: str, provided: str | None) -> bool:
    """恒定时间比较，避免计时侧信道；任一侧为空都返回 False。"""
    exp = (expected or "").strip()
    got = (provided or "").strip()
    if not exp or not got:
        return False
    return hmac.compare_digest(exp.encode("utf-8"), got.encode("utf-8"))


class WebhookAdapter(ChannelAdapter):
    """入站 webhook 解析 + 出站 HTTP 回调。"""

    channel_name = WEBHOOK_CHANNEL

    def __init__(
        self,
        *,
        account_id: str = "default_bot",
        outbound_url: str = "",
        timeout: float = _DEFAULT_TIMEOUT,
        secret: str = "",
    ) -> None:
        self.account_id = account_id
        self.outbound_url = (outbound_url or "").strip()
        self.timeout = float(timeout)
        self.secret = (secret or "").strip()
        self.sent: list[dict[str, Any]] = []

    # -- 入站 -------------------------------------------------------------
    def verify_secret(self, provided: str | None, expected: str | None) -> bool:
        """账号配置了 secret 才校验；未配置时放行（本机自用）。"""
        expected_text = (expected or "").strip()
        if not expected_text:
            return True
        return secrets_match(expected_text, provided)

    def parse_inbound(self, payload: dict[str, Any]) -> InboundMessage:
        data = dict(payload or {})
        sender = data.get("sender") if isinstance(data.get("sender"), dict) else {}
        msg = InboundMessage(
            account_id=data.get("account_id") or self.account_id,
            channel=self.channel_name,
            contact_id=data.get("contact_id")
            or data.get("chat_id")
            or data.get("room_id")
            or data.get("from")
            or "",
            sender_id=data.get("sender_id")
            or sender.get("id")
            or data.get("from")
            or "",
            sender_name=data.get("sender_name")
            or sender.get("name")
            or data.get("nickname")
            or "",
            is_group=data.get("is_group", bool(data.get("room_id"))),
            is_mentioned=data.get("is_mentioned", data.get("mentioned", False)),
            msg_type=data.get("msg_type", data.get("type", "text")),
            content=data.get("content", data.get("text", "")),
            media_url=data.get("media_url", data.get("url", "")),
            external_message_id=(
                data.get("external_message_id")
                or data.get("message_id")
                or data.get("msg_id")
                or ""
            ),
            timestamp=data.get("timestamp", ""),
            metadata=data.get("metadata") or {},
            contact_name=data.get("contact_name", "") or data.get("nickname", "") or "",
        )
        return msg.normalized()

    # -- 出站 -------------------------------------------------------------
    async def send_message(self, outbound: OutboundMessage) -> dict[str, Any]:
        msg = outbound.normalized()
        record: dict[str, Any] = {
            "ok": True,
            "channel": self.channel_name,
            "delivered": False,
            "contact_id": msg.contact_id,
            "content": msg.content,
        }
        if not self.outbound_url:
            # 没配出站地址：消息只在本地留存（网页端仍能看到）
            record["detail"] = "未配置出站 Webhook 地址，回复仅保存在本地"
            self.sent.append(record)
            return record

        try:
            headers = {}
            if self.secret:
                headers[SECRET_HEADER] = self.secret
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                resp = await client.post(self.outbound_url, json=msg.to_dict(), headers=headers)
            record["delivered"] = resp.status_code < 400
            record["status_code"] = resp.status_code
            if resp.status_code >= 400:
                record["detail"] = f"出站回调返回 HTTP {resp.status_code}"
        except Exception as exc:  # noqa: BLE001 - 出站失败不应影响主流程
            record["ok"] = False
            record["delivered"] = False
            record["detail"] = f"出站回调失败：{exc.__class__.__name__}: {exc}"
            logger.warning("出站 webhook 回调失败：%s", exc)
        self.sent.append(record)
        return record
