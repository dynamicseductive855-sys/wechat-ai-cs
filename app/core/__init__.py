"""Core business logic package for wechat-ai-cs.

M1: 聊天记录导入（importer）
M2: 风控（guardrails）、模型客户端（llm_client）、自学习（learner）、客服引擎（engine）
"""

from app.core.engine import CustomerServiceEngine, EngineDebug, EngineResult
from app.core.guardrails import (
    SUPPRESS_AI_PAUSED,
    SUPPRESS_BLACKLIST,
    SUPPRESS_CONTACT_COOLDOWN,
    SUPPRESS_DEBOUNCED_MERGED,
    SUPPRESS_GLOBAL_RATE_LIMIT,
    SUPPRESS_GROUP_COOLDOWN,
    SUPPRESS_GROUP_UNMENTIONED_DISABLED,
    SUPPRESS_LABELS,
    SUPPRESS_NOT_IN_WHITELIST,
    SUPPRESS_P2_JUDGE_SKIP,
    CooldownTracker,
    RateLimiter,
)
from app.core.importer import ChatHistoryImporter, ParsedMessage
from app.core.learner import SelfLearner
from app.core.llm_client import (
    BaseLLMClient,
    LLMResult,
    MockLLMClient,
    OpenAICompatibleClient,
    build_llm_client,
)

__all__ = [
    "ChatHistoryImporter",
    "ParsedMessage",
    "CustomerServiceEngine",
    "EngineDebug",
    "EngineResult",
    "SelfLearner",
    "BaseLLMClient",
    "LLMResult",
    "MockLLMClient",
    "OpenAICompatibleClient",
    "build_llm_client",
    "RateLimiter",
    "CooldownTracker",
    "SUPPRESS_LABELS",
    "SUPPRESS_AI_PAUSED",
    "SUPPRESS_BLACKLIST",
    "SUPPRESS_NOT_IN_WHITELIST",
    "SUPPRESS_CONTACT_COOLDOWN",
    "SUPPRESS_GLOBAL_RATE_LIMIT",
    "SUPPRESS_GROUP_COOLDOWN",
    "SUPPRESS_P2_JUDGE_SKIP",
    "SUPPRESS_GROUP_UNMENTIONED_DISABLED",
    "SUPPRESS_DEBOUNCED_MERGED",
]
