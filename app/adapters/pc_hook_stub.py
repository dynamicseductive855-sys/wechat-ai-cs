"""PC 端钩子渠道（预留骨架）。

真实需求里存在"接管电脑版微信/企业微信窗口"的做法，但它强依赖窗口句柄、
版本号与登录态，属于高风险且不可跨机器复现的通道。这里只保留骨架：

- 入站解析可以先接上（便于将来某天真做）；
- 出站一律抛 :class:`PCHookNotAvailable`，API 层会把它转成 501 并给出中文提示，
  绝不让用户以为"已经能自动发了"。
"""

from __future__ import annotations

from typing import Any

from app.adapters.base import (
    ChannelAdapter,
    InboundMessage,
    OutboundMessage,
)

PC_HOOK_CHANNEL = "pc_hook"


class PCHookNotAvailable(RuntimeError):
    """PC 端钩子通道未实现。"""


class PCHookStubAdapter(ChannelAdapter):
    """预留适配器：仅做消息翻译，不实现真实发送。"""

    channel_name = PC_HOOK_CHANNEL

    def __init__(self, *, account_id: str = "default_bot") -> None:
        self.account_id = account_id
        self.sent: list[dict[str, Any]] = []

    def parse_inbound(self, payload: dict[str, Any]) -> InboundMessage:
        data = dict(payload or {})
        msg = InboundMessage(
            account_id=data.get("account_id") or self.account_id,
            channel=self.channel_name,
            contact_id=data.get("contact_id") or data.get("wxid") or "",
            sender_id=data.get("sender_id") or data.get("wxid") or "",
            sender_name=data.get("sender_name") or data.get("nickname") or "",
            is_group=data.get("is_group", False),
            is_mentioned=data.get("is_mentioned", False),
            msg_type=data.get("msg_type", "text"),
            content=data.get("content", ""),
            media_url=data.get("media_url", ""),
            external_message_id=data.get("message_id", ""),
            timestamp=data.get("timestamp", ""),
            metadata=data.get("metadata") or {},
        )
        return msg.normalized()

    async def send_message(self, outbound: OutboundMessage) -> dict[str, Any]:
        outbound.normalized()
        raise PCHookNotAvailable(
            "PC 端钩子通道尚未实现：请改用「模拟微信聊天」验证话术，"
            "或配置 Webhook 通道对接真实微信。"
        )
