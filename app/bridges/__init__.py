"""微信 4.2 群聊桥接层（把真实微信消息接进 wechat-ai-cs）。

当前只有一个实现：:mod:`app.bridges.wechatauto_bridge`（基于
`wechatauto-replica`，只读消息库 + 极简 UI 自动化发送）。
"""

from __future__ import annotations

__all__ = ["wechatauto_bridge"]
