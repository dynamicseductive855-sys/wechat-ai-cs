"""Mock 渠道适配器：供网页「模拟微信聊天」使用。

Mock 渠道不连接任何真实微信，只负责把网页载荷翻译成 :class:`InboundMessage`，
以及把引擎产出的回复当作"已送达"回执（真正的落库由引擎统一负责，避免双写）。
"""

from __future__ import annotations

from typing import Any

from app.adapters.base import (
    DEFAULT_CHANNEL,
    ChannelAdapter,
    InboundMessage,
    OutboundMessage,
)


class MockAdapter(ChannelAdapter):
    """网页模拟器渠道。"""

    channel_name = DEFAULT_CHANNEL

    def __init__(self, *, account_id: str = "default_bot") -> None:
        self.account_id = account_id
        self.sent: list[dict[str, Any]] = []

    def parse_inbound(self, payload: dict[str, Any]) -> InboundMessage:
        data = dict(payload or {})
        msg = InboundMessage(
            account_id=data.get("account_id") or self.account_id,
            channel=self.channel_name,
            contact_id=data.get("contact_id") or data.get("contact") or "",
            sender_id=data.get("sender_id") or data.get("contact_id") or "",
            sender_name=data.get("sender_name") or data.get("nickname") or "",
            is_group=data.get("is_group", False),
            is_mentioned=data.get("is_mentioned", data.get("mentioned", False)),
            msg_type=data.get("msg_type", "text"),
            content=data.get("content", ""),
            media_url=data.get("media_url", ""),
            external_message_id=data.get("message_id", ""),
            timestamp=data.get("timestamp", ""),
            metadata=data.get("metadata") or {},
        )
        return msg.normalized()

    async def send_message(self, outbound: OutboundMessage) -> dict[str, Any]:
        msg = outbound.normalized()
        record = {
            "ok": True,
            "channel": self.channel_name,
            "delivered": True,
            "contact_id": msg.contact_id,
            "content": msg.content,
            "msg_type": msg.msg_type,
        }
        self.sent.append(record)
        return record
