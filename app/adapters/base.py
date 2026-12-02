"""渠道适配器：统一消息模型 + 抽象基类。

设计约定（见 docs/PROJECT.md 锁定契约）：
- 所有渠道都把外部消息归一成 :class:`InboundMessage`，引擎只认这个模型；
- 回复统一用 :class:`OutboundMessage` 交给适配器发送；
- 适配器本身**不做业务判断**（不判黑白名单、不判冷却），只负责"翻译"。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from app.db.database import DEFAULT_RULES

#: 允许的消息类型白名单（其余类型由 API 层直接 400/422）
MSG_TYPES: tuple[str, ...] = ("text", "image", "voice", "file", "video")

#: 非文字类型：走 rules.non_text_fallback_reply 兜底
NON_TEXT_MSG_TYPES: frozenset[str] = frozenset({"image", "voice", "file", "video"})

#: 默认渠道名（没有真实微信通道时，网页模拟器就是 mock 渠道）
DEFAULT_CHANNEL = "mock"

DEFAULT_ACCOUNT_ID = "default_bot"

_MAX_CONTENT_LEN = 8000


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _clean_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    text = _clean_str(value).lower()
    return text in {"1", "true", "yes", "y", "on", "是"}


@dataclass
class InboundMessage:
    """一条入站消息（已归一，跨渠道通用）。"""

    account_id: str = DEFAULT_ACCOUNT_ID
    channel: str = DEFAULT_CHANNEL
    contact_id: str = ""
    #: 审查 #6：envelope 里的显示名（可选，缺省为空串）
    contact_name: str = ""
    schema_version: str = "1"
    sender_id: str = ""
    sender_name: str = ""
    is_group: bool = False
    is_mentioned: bool = False
    msg_type: str = "text"
    content: str = ""
    media_url: str = ""
    external_message_id: str = ""
    timestamp: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def normalized(self) -> "InboundMessage":
        """就地归一所有字段，并在明显非法时抛 ValueError。"""
        self.account_id = _clean_str(self.account_id) or DEFAULT_ACCOUNT_ID
        self.channel = _clean_str(self.channel) or DEFAULT_CHANNEL
        self.contact_id = _clean_str(self.contact_id)
        self.sender_id = _clean_str(self.sender_id) or self.contact_id
        self.sender_name = _clean_str(self.sender_name)
        self.is_group = _clean_bool(self.is_group)
        self.is_mentioned = _clean_bool(self.is_mentioned)
        self.msg_type = _clean_str(self.msg_type).lower() or "text"
        self.media_url = _clean_str(self.media_url)
        self.external_message_id = _clean_str(self.external_message_id)
        self.timestamp = _clean_str(self.timestamp)
        if not isinstance(self.metadata, dict):
            self.metadata = {}

        if not self.contact_id:
            raise ValueError("contact_id 不能为空")
        if self.msg_type not in MSG_TYPES:
            raise ValueError(f"不支持的 msg_type：{self.msg_type}")
        if self.msg_type == "text":
            if not _clean_str(self.content):
                raise ValueError("文字消息的 content 不能为空")
            self.content = str(self.content)
        else:
            # 图片/语音/文件允许 content 为空
            self.content = str(self.content or "")
        if len(self.content) > _MAX_CONTENT_LEN:
            self.content = self.content[:_MAX_CONTENT_LEN]
        return self

    @property
    def is_text(self) -> bool:
        return self.msg_type == "text"

    @property
    def text(self) -> str:
        return (self.content or "").strip()

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "channel": self.channel,
            "contact_id": self.contact_id,
            "sender_id": self.sender_id,
            "sender_name": self.sender_name,
            "is_group": self.is_group,
            "is_mentioned": self.is_mentioned,
            "msg_type": self.msg_type,
            "content": self.content,
            "media_url": self.media_url,
            "external_message_id": self.external_message_id,
            "timestamp": self.timestamp,
            "metadata": dict(self.metadata),
        }


@dataclass
class OutboundMessage:
    """一条待发送的回复（已归一，跨渠道通用）。"""

    account_id: str = DEFAULT_ACCOUNT_ID
    channel: str = DEFAULT_CHANNEL
    contact_id: str = ""
    reply_to_sender_id: str = ""
    reply_to_sender_name: str = ""
    is_group: bool = False
    msg_type: str = "text"
    content: str = ""
    media_url: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def normalized(self) -> "OutboundMessage":
        self.account_id = _clean_str(self.account_id) or DEFAULT_ACCOUNT_ID
        self.channel = _clean_str(self.channel) or DEFAULT_CHANNEL
        self.contact_id = _clean_str(self.contact_id)
        self.reply_to_sender_id = _clean_str(self.reply_to_sender_id)
        self.reply_to_sender_name = _clean_str(self.reply_to_sender_name)
        self.is_group = _clean_bool(self.is_group)
        self.msg_type = _clean_str(self.msg_type).lower() or "text"
        self.media_url = _clean_str(self.media_url)
        if not isinstance(self.metadata, dict):
            self.metadata = {}
        self.content = str(self.content or "")
        if not self.contact_id:
            raise ValueError("contact_id 不能为空")
        if self.msg_type not in MSG_TYPES:
            raise ValueError(f"不支持的 msg_type：{self.msg_type}")
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "channel": self.channel,
            "contact_id": self.contact_id,
            "reply_to_sender_id": self.reply_to_sender_id,
            "reply_to_sender_name": self.reply_to_sender_name,
            "is_group": self.is_group,
            "msg_type": self.msg_type,
            "content": self.content,
            "media_url": self.media_url,
            "metadata": dict(self.metadata),
        }


class ChannelAdapter(ABC):
    """渠道适配器抽象基类。"""

    #: 渠道标识，写入 messages.source / usage_logs.channel
    channel_name: str = DEFAULT_CHANNEL

    @abstractmethod
    def parse_inbound(self, payload: dict[str, Any]) -> InboundMessage:
        """把渠道原始载荷翻译成 :class:`InboundMessage`。"""

    @abstractmethod
    async def send_message(self, outbound: OutboundMessage) -> dict[str, Any]:
        """发送一条回复，返回渠道回执（至少含 ok 字段）。"""

    # -- 便捷方法 ---------------------------------------------------------
    def default_rules(self) -> dict[str, Any]:
        """返回默认规则（仅用于自检与文档，引擎用的是账号级配置）。"""
        return dict(DEFAULT_RULES)
