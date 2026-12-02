"""渠道适配器集合：统一出口，方便上层按名字取用。"""

from __future__ import annotations

from app.adapters.base import (
    DEFAULT_CHANNEL,
    MSG_TYPES,
    NON_TEXT_MSG_TYPES,
    ChannelAdapter,
    InboundMessage,
    OutboundMessage,
)
from app.adapters.mock_adapter import MockAdapter
from app.adapters.pc_hook_stub import PCHookNotAvailable, PCHookStubAdapter
from app.adapters.webhook_adapter import WebhookAdapter, secrets_match

#: 渠道名 -> 适配器类（pc_hook 只是骨架，会产生 501）
ADAPTER_REGISTRY: dict[str, type[ChannelAdapter]] = {
    MockAdapter.channel_name: MockAdapter,
    WebhookAdapter.channel_name: WebhookAdapter,
    PCHookStubAdapter.channel_name: PCHookStubAdapter,
}


def build_adapter(channel: str, **kwargs: object) -> ChannelAdapter:
    """按渠道名创建适配器；未知渠道回落到 Mock（本地体验优先）。"""
    key = (channel or DEFAULT_CHANNEL).strip().lower()
    cls = ADAPTER_REGISTRY.get(key, MockAdapter)
    return cls(**kwargs)  # type: ignore[arg-type]


__all__ = [
    "ADAPTER_REGISTRY",
    "ChannelAdapter",
    "DEFAULT_CHANNEL",
    "InboundMessage",
    "MSG_TYPES",
    "NON_TEXT_MSG_TYPES",
    "MockAdapter",
    "OutboundMessage",
    "PCHookNotAvailable",
    "PCHookStubAdapter",
    "WebhookAdapter",
    "build_adapter",
    "secrets_match",
]
