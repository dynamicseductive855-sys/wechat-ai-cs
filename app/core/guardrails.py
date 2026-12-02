"""风控与节流组件：敏感词、频率限制、冷却、随机延迟。

这些逻辑刻意与"回复内容生成"分开：
- 判定失败时**不产生任何副作用**，方便单测；
- 时间相关的状态（每分钟计数、群冷却）保存在内存里，进程重启即清零——
  对"本机单用户客服台"来说这是可接受的，文档里也写明了。
"""

from __future__ import annotations

import random
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from app.adapters.base import NON_TEXT_MSG_TYPES

#: 判定结果里的 suppression 原因（与前端、E2E 契约一致）
SUPPRESS_AI_PAUSED = "ai_paused"
SUPPRESS_BLACKLIST = "blacklist"
SUPPRESS_NOT_IN_WHITELIST = "not_in_whitelist"
SUPPRESS_CONTACT_COOLDOWN = "contact_cooldown"
SUPPRESS_GLOBAL_RATE_LIMIT = "global_rate_limit"
SUPPRESS_GROUP_COOLDOWN = "group_cooldown"
SUPPRESS_P2_JUDGE_SKIP = "p2_judge_skip"
SUPPRESS_GROUP_UNMENTIONED_DISABLED = "group_unmentioned_disabled"
SUPPRESS_DEBOUNCED_MERGED = "debounced_merged"
# 幂等命中：带 external_message_id 的重复投递，既不回复也不计 usage
SUPPRESS_DUPLICATE = "duplicate"


SUPPRESS_LABELS: dict[str, str] = {
    SUPPRESS_AI_PAUSED: "该联系人已暂停 AI 回复",
    SUPPRESS_BLACKLIST: "该联系人在黑名单中",
    SUPPRESS_NOT_IN_WHITELIST: "白名单模式下，该联系人不在白名单",
    SUPPRESS_CONTACT_COOLDOWN: "触发单联系人冷却",
    SUPPRESS_GLOBAL_RATE_LIMIT: "触发每分钟全局回复上限",
    SUPPRESS_GROUP_COOLDOWN: "群聊冷却中（未被 @）",
    SUPPRESS_P2_JUDGE_SKIP: "群聊内容与业务无关，已跳过",
    SUPPRESS_GROUP_UNMENTIONED_DISABLED: "群聊未 @ 且群裁判已关闭",
    SUPPRESS_DEBOUNCED_MERGED: "已合并到上一条消息，不单独回复",
    SUPPRESS_DUPLICATE: "重复投递（外部消息 ID 已处理过），不再回复",
}


def parse_iso_seconds(value: str | None) -> float | None:
    """把 ``2026-01-01T00:00:00Z`` 解析成 epoch 秒；失败返回 None。"""
    text = (value or "").strip()
    if not text:
        return None
    try:
        normalized = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def now_seconds() -> float:
    return datetime.now(timezone.utc).timestamp()


def find_sensitive_words(text: str, words: Iterable[str]) -> list[str]:
    """返回命中的敏感词（去重、保持配置顺序）。"""
    lowered = (text or "").lower()
    if not lowered:
        return []
    hits: list[str] = []
    for raw in words or []:
        word = str(raw or "").strip()
        if not word:
            continue
        if word.lower() in lowered and word not in hits:
            hits.append(word)
    return hits


def is_non_text(msg_type: str) -> bool:
    return (msg_type or "text").strip().lower() in NON_TEXT_MSG_TYPES


def mentions_bot(text: str, aliases: Iterable[str]) -> bool:
    """文本里是否 @ 了机器人（支持 ``@别名`` 与 ``@别名 内容``）。"""
    content = text or ""
    if "@" not in content:
        return False
    for raw in aliases or []:
        alias = str(raw or "").strip()
        if not alias:
            continue
        if f"@{alias}" in content:
            return True
    return False


@dataclass
class RateLimiter:
    """按账号滚动窗口的回复配额（内存态，仅单进程有效）。

    ``try_reserve`` 把「检查 + 占用」合成一步，且**全程无 await**，
    在 asyncio 单线程事件循环里天然原子，不会出现「先 allow 后 record」的并发穿透。
    """

    window_seconds: float = 60.0
    _events: dict[Any, deque[float]] = field(default_factory=dict)
    _clock: Callable[[], float] = field(default=time.monotonic)

    def _prune(self, key: Any, now: float) -> None:
        bucket = self._events.get(key)
        if bucket is None:
            return
        while bucket and now - bucket[0] >= self.window_seconds:
            bucket.popleft()
        if not bucket:
            # 空桶及时回收，避免长跑进程字典无限膨胀
            self._events.pop(key, None)

    def count(self, key: Any) -> int:
        self._prune(key, self._clock())
        bucket = self._events.get(key)
        return len(bucket) if bucket else 0

    def try_reserve(self, key: Any, limit: int | None) -> bool:
        """尝试占用一个配额；``limit is None or limit <= 0`` 表示不限制。"""
        if limit is None or limit <= 0:
            return True
        now = self._clock()
        self._prune(key, now)
        bucket = self._events.get(key)
        if bucket is None:
            bucket = deque()
            self._events[key] = bucket
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True

    def release(self, key: Any) -> None:
        """归还最近一次预占（处理抛异常或被取消时调用）。"""
        bucket = self._events.get(key)
        if bucket:
            bucket.pop()
            if not bucket:
                self._events.pop(key, None)

    def allow(self, key: Any, limit: int | None) -> bool:
        if limit is None or limit <= 0:
            return True
        return self.count(key) < limit

    def record(self, key: Any) -> None:
        now = self._clock()
        self._prune(key, now)
        bucket = self._events.get(key)
        if bucket is None:
            bucket = deque()
            self._events[key] = bucket
        bucket.append(now)

    def reset(self, key: Any | None = None) -> None:
        if key is None:
            self._events.clear()
        else:
            self._events.pop(key, None)


@dataclass
class CooldownTracker:
    """单联系人 / 群聊冷却（内存态，键用 ``(account_id, contact_id)`` 元组）。"""

    _last_reply: dict[Any, float] = field(default_factory=dict)
    _clock: Callable[[], float] = field(default=now_seconds)

    def remaining(self, key: Any, window_seconds: float) -> float:
        if window_seconds <= 0:
            return 0.0
        last = self._last_reply.get(key)
        if last is None:
            return 0.0
        left = max(0.0, window_seconds - (self._clock() - last))
        if left <= 0:
            self._last_reply.pop(key, None)
        return left

    def mark(self, key: Any) -> None:
        self._last_reply[key] = self._clock()

    def trim(self, max_age_seconds: float = 3600.0) -> None:
        """删除已经不可能再命中的过期项。"""
        now = self._clock()
        for key in [k for k, ts in self._last_reply.items() if now - ts > max_age_seconds]:
            self._last_reply.pop(key, None)

    def reset(self) -> None:
        self._last_reply.clear()


def pick_reply_delay_ms(
    min_ms: int | float,
    max_ms: int | float,
    rng: random.Random | None = None,
) -> int:
    """在 [min_ms, max_ms] 内取一个整数毫秒延迟；配置非法时按 0 处理。"""
    try:
        lo = int(min_ms)
    except (TypeError, ValueError):
        lo = 0
    try:
        hi = int(max_ms)
    except (TypeError, ValueError):
        hi = lo
    lo = max(0, lo)
    hi = max(lo, hi)
    if hi == 0:
        return 0
    generator = rng or random
    return int(generator.randint(lo, hi))


def cooldown_active(last_reply_iso: str | None, window_seconds: float) -> bool:
    """按"上一条回复时间"判断是否仍在冷却窗口内。"""
    if window_seconds is None or window_seconds <= 0:
        return False
    last_ts = parse_iso_seconds(last_reply_iso)
    if last_ts is None:
        return False
    return (now_seconds() - last_ts) < float(window_seconds)


def compose_debug_summary(payload: dict[str, Any]) -> str:
    """把若干调试字段拼成一行人类可读摘要（日志用）。"""
    parts = [f"{k}={v}" for k, v in payload.items() if v not in (None, "", [], {})]
    return " ".join(parts)
