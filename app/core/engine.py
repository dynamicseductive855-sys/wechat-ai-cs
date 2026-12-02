"""客服引擎：所有"要不要回、回什么"的判断都在这里。

处理顺序（与 E2E 契约一致，改动前请先看 tests/e2e/test_tier1_features.py）：

1. 账号/联系人准备（未知联系人自动建档，默认 normal）；
2. **黑名单 → AI 暂停 → 白名单**（最硬的三道门，命中即静默，但消息仍落库）；
3. 消息去抖合并（``debounce_seconds`` 内多条合并成一次回复，跟随请求记 suppressed）；
4. 群聊判定（是否 @ 我 → 群裁判 → 群冷却）；
5. 单联系人冷却 → 每分钟全局上限；
6. 敏感词入站拦截 → 非文字消息兜底；
7. 知识库检索 → 组装 Prompt → 调模型 → 出站敏感词复核；
8. 落库（assistant）、更新客户摘要、自学习、写用量日志。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from app.adapters.base import InboundMessage, NON_TEXT_MSG_TYPES
from app.core.guardrails import (
    SUPPRESS_AI_PAUSED,
    SUPPRESS_BLACKLIST,
    SUPPRESS_CONTACT_COOLDOWN,
    SUPPRESS_DEBOUNCED_MERGED,
    SUPPRESS_DUPLICATE,
    SUPPRESS_GLOBAL_RATE_LIMIT,
    SUPPRESS_GROUP_COOLDOWN,
    SUPPRESS_GROUP_UNMENTIONED_DISABLED,
    SUPPRESS_NOT_IN_WHITELIST,
    SUPPRESS_P2_JUDGE_SKIP,
    CooldownTracker,
    RateLimiter,
    cooldown_active,
    find_sensitive_words,
    mentions_bot,
    now_seconds,
    pick_reply_delay_ms,
)
from app.core.learner import SelfLearner
from app.core.llm_client import BaseLLMClient, build_llm_client
from app.db.database import DEFAULT_RULES, Database, utc_now_iso

logger = logging.getLogger(__name__)


@dataclass
class EngineDebug:
    """一次处理的完整决策依据（网页右栏"思考依据"就展示这些）。"""

    kb_hits: list[dict[str, Any]] = field(default_factory=list)
    style_hits: list[dict[str, Any]] = field(default_factory=list)
    judge_score: float | None = None
    judge_reason: str = ""
    merged_count: int = 1
    blocked_by_guardrail: bool = False
    model: str = ""
    latency_ms: int = 0
    total_tokens: int = 0
    contact_summary: str = ""
    llm_mode: str = ""
    fallback_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kb_hits": list(self.kb_hits),
            "style_hits": list(self.style_hits),
            "judge_score": self.judge_score,
            "judge_reason": self.judge_reason,
            "merged_count": self.merged_count,
            "blocked_by_guardrail": self.blocked_by_guardrail,
            "model": self.model,
            "latency_ms": self.latency_ms,
            "total_tokens": self.total_tokens,
            "contact_summary": self.contact_summary,
            "llm_mode": self.llm_mode,
            "fallback_reason": self.fallback_reason,
        }


@dataclass
class EngineResult:
    replied: bool
    reply: str = ""
    suppressed_reason: str | None = None
    debug: EngineDebug = field(default_factory=EngineDebug)

    def to_dict(self) -> dict[str, Any]:
        return {
            "replied": self.replied,
            "reply": self.reply,
            "suppressed_reason": self.suppressed_reason,
            "debug": self.debug.to_dict(),
        }


@dataclass
class _PendingBuffer:
    """去抖缓冲：同一联系人在窗口内的多条消息合并成一次回复。"""

    messages: list[InboundMessage] = field(default_factory=list)
    task: "asyncio.Task[EngineResult] | None" = None


class CustomerServiceEngine:
    """单账号客服引擎（可同时服务多个账号，状态按账号隔离）。"""

    def __init__(
        self,
        db: Database,
        knowledge_provider: Any,
        *,
        learner: SelfLearner | None = None,
        llm_client: BaseLLMClient | None = None,
        llm_client_factory: Callable[[dict[str, Any]], BaseLLMClient] = build_llm_client,
        rate_limiter: RateLimiter | None = None,
        group_cooldowns: CooldownTracker | None = None,
    ) -> None:
        self.db = db
        self.provider = knowledge_provider
        self.learner = learner or SelfLearner(db, knowledge_provider)
        self._fixed_client = llm_client
        self._client_factory = llm_client_factory
        self._rate = rate_limiter or RateLimiter(window_seconds=60.0)
        self._groups = group_cooldowns or CooldownTracker()
        self._pending: dict[tuple[str, str], _PendingBuffer] = {}
        #: 每个联系人的单飞锁：从去抖窗口结束一直持有到 assistant 落库
        self._contact_locks: dict[tuple[str, str], asyncio.Lock] = {}
        #: 每个锁的引用计数：进入 +1、退出 -1，归零才从字典里删（不依赖私有 _waiters）
        self._contact_lock_refs: dict[tuple[str, str], int] = {}
        #: 正在运行的 flush 任务（持有引用，避免被 GC；shutdown 时可统一取消）
        self._flush_tasks: set[asyncio.Task[EngineResult]] = set()
        self._clients: dict[tuple[str, str, str], BaseLLMClient] = {}

    # ------------------------------------------------------------------
    # 对外主入口
    # ------------------------------------------------------------------
    async def handle(self, inbound: InboundMessage) -> EngineResult:
        msg = inbound.normalized()
        account = self.db.get_or_create_account(msg.account_id)
        account_id = str(account["account_id"])
        msg.account_id = account_id
        rules = dict(DEFAULT_RULES)
        rules.update(account.get("rules") or {})

        contact = self.db.upsert_contact(
            account_id,
            msg.contact_id,
            nickname=msg.sender_name or None,
            is_group=msg.is_group,
            last_active_at=utc_now_iso(),
        )

        # 用户消息永远先落库：即便被静默，也要能在聊天记录里看到
        _row, inserted = self._store_user_message(account_id, msg)

        # 幂等（审查 #1）：带外部消息 ID 的重投——直接短路，
        # 不回复、不写 usage_log、也不进入任何风控判定。
        if msg.external_message_id and not inserted:
            return EngineResult(
                replied=False,
                reply="",
                suppressed_reason=SUPPRESS_DUPLICATE,
                debug=EngineDebug(model="", latency_ms=0),
            )

        gate = self._hard_gate(account, rules, contact)
        if gate is not None:
            return self._suppress(account_id, msg, gate)

        if msg.is_text and float(rules.get("debounce_seconds") or 0) > 0:
            return await self._handle_with_debounce(account, rules, contact, msg)

        return await self._process(
            account, rules, contact, [msg], merged_count=1, lead=msg
        )

    # ------------------------------------------------------------------
    # 落库与静默
    # ------------------------------------------------------------------
    def _store_user_message(self, account_id: str, msg: InboundMessage) -> tuple[dict[str, Any], bool]:
        return self.db.add_message(
            account_id,
            msg.contact_id,
            "user",
            msg.content,
            sender_id=msg.sender_id,
            sender_name=msg.sender_name,
            msg_type=msg.msg_type,
            media_url=msg.media_url,
            is_mentioned=msg.is_mentioned,
            source=msg.channel,
            channel=msg.channel,
            external_message_id=msg.external_message_id,
        )

    def _hard_gate(
        self,
        account: dict[str, Any],
        rules: dict[str, Any],
        contact: dict[str, Any],
    ) -> str | None:
        list_type = str(contact.get("list_type") or "normal")
        if list_type == "blacklist":
            return SUPPRESS_BLACKLIST
        if bool(contact.get("ai_paused")):
            return SUPPRESS_AI_PAUSED
        mode = str(rules.get("dm_list_mode") or "all")
        if mode == "whitelist" and list_type != "whitelist":
            return SUPPRESS_NOT_IN_WHITELIST
        return None

    def _suppress(
        self,
        account_id: str,
        msg: InboundMessage,
        reason: str,
        *,
        debug: EngineDebug | None = None,
    ) -> EngineResult:
        payload = debug or EngineDebug()
        self._log_usage(
            account_id,
            msg,
            status="suppressed",
            reason=reason,
            model="",
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            latency_ms=0,
            blocked=False,
        )
        logger.info("静默（%s）：%s / %s", reason, msg.contact_id, msg.content[:30])
        return EngineResult(replied=False, reply="", suppressed_reason=reason, debug=payload)

    def _log_usage(
        self,
        account_id: str,
        msg: InboundMessage,
        *,
        status: str,
        reason: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        latency_ms: int,
        blocked: bool,
        llm_mode: str = "",
        fallback_reason: str = "",
    ) -> None:
        self.db.add_usage_log(
            account_id,
            contact_id=msg.contact_id,
            channel=msg.channel,
            model=model,
            prompt_tokens=int(prompt_tokens),
            completion_tokens=int(completion_tokens),
            total_tokens=int(total_tokens),
            latency_ms=int(latency_ms),
            status=status,
            reason=reason,
            blocked_by_guardrail=bool(blocked),
            llm_mode=llm_mode,
            fallback_reason=fallback_reason,
        )

    # ------------------------------------------------------------------
    # 去抖合并
    # ------------------------------------------------------------------
    async def _handle_with_debounce(
        self,
        account: dict[str, Any],
        rules: dict[str, Any],
        contact: dict[str, Any],
        msg: InboundMessage,
    ) -> EngineResult:
        key = (msg.account_id, msg.contact_id)
        buffer = self._pending.get(key)
        if buffer is None:
            buffer = _PendingBuffer()
            buffer.messages.append(msg)
            self._pending[key] = buffer
            task: asyncio.Task[EngineResult] = asyncio.create_task(
                self._flush_debounced(account, rules, contact, key, buffer),
                name=f"debounce-flush:{msg.account_id}:{msg.contact_id}",
            )
            buffer.task = task
            self._flush_tasks.add(task)
            task.add_done_callback(self._flush_tasks.discard)
            # 关键：leader 请求被取消时不能连带取消 flush，否则 pending 残留、
            # 该联系人从此再也不回复。shield 让 flush 独立跑完。
            return await asyncio.shield(task)

        buffer.messages.append(msg)
        merged = len(buffer.messages)
        logger.info("去抖合并：%s 已有 %d 条待回复", msg.contact_id, merged)
        return self._suppress(
            msg.account_id,
            msg,
            SUPPRESS_DEBOUNCED_MERGED,
            debug=EngineDebug(merged_count=merged),
        )

    async def _flush_debounced(
        self,
        account: dict[str, Any],
        rules: dict[str, Any],
        contact: dict[str, Any],
        key: tuple[str, str],
        buffer: _PendingBuffer,
    ) -> EngineResult:
        window = max(0.0, float(rules.get("debounce_seconds") or 0))
        try:
            if window > 0:
                await asyncio.sleep(window)
            messages = list(buffer.messages)
            lead = messages[0]
            return await self._process(
                account, rules, contact, messages, merged_count=len(messages), lead=lead
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - flush 失败不能悬挂等待者
            logger.exception("去抖 flush 失败（联系人 %s）：%s", key[1], exc)
            return EngineResult(
                replied=False,
                reply="",
                suppressed_reason="error",
                debug=EngineDebug(model="error"),
            )
        finally:
            # 只清理「自己仍是当前 buffer」的键，避免误删下一轮新建的 buffer
            if self._pending.get(key) is buffer:
                self._pending.pop(key, None)

    async def aclose(self) -> None:
        """收尾：取消还在跑的 flush 任务并清空去抖缓冲（shutdown 时调用）。

        放在 ``db.close()`` **之前**，否则回调/落库会打到已关闭的连接上。
        """
        pending_tasks = [task for task in self._flush_tasks if not task.done()]
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        self._flush_tasks.clear()
        self._pending.clear()
        self._contact_locks.clear()
        self._contact_lock_refs.clear()

    # ------------------------------------------------------------------
    # 主处理流程
    # ------------------------------------------------------------------
    async def _process(
        self,
        account: dict[str, Any],
        rules: dict[str, Any],
        contact: dict[str, Any],
        messages: Sequence[InboundMessage],
        *,
        merged_count: int,
        lead: InboundMessage,
    ) -> EngineResult:
        """同一联系人的一轮处理单飞：拿到锁后才允许生成与落库。"""
        key = (str(account["account_id"]), lead.contact_id)
        lock = self._contact_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._contact_locks[key] = lock
            self._contact_lock_refs[key] = 0
        self._contact_lock_refs[key] = self._contact_lock_refs.get(key, 0) + 1
        try:
            async with lock:
                result = await self._process_locked(
                    account,
                    rules,
                    contact,
                    messages,
                    merged_count=merged_count,
                    lead=lead,
                )
        finally:
            # R4 #5：用引用计数回收，不再窥探 asyncio.Lock 的私有 _waiters
            refs = self._contact_lock_refs.get(key, 1) - 1
            if refs <= 0:
                self._contact_lock_refs.pop(key, None)
                if not lock.locked():
                    self._contact_locks.pop(key, None)
            else:
                self._contact_lock_refs[key] = refs
        return result

    async def _process_locked(
        self,
        account: dict[str, Any],
        rules: dict[str, Any],
        contact: dict[str, Any],
        messages: Sequence[InboundMessage],
        *,
        merged_count: int,
        lead: InboundMessage,
    ) -> EngineResult:
        account_id = str(account["account_id"])
        debug = EngineDebug(merged_count=merged_count)
        contact_id = lead.contact_id
        merged_text = "\n".join(m.text for m in messages if m.text)
        is_group = bool(lead.is_group)
        aliases = list(account.get("bot_aliases") or [])
        mentioned = any(m.is_mentioned for m in messages) or mentions_bot(merged_text, aliases)

        # ---- 群聊：@ 我 → 必答（可越过群冷却）；未 @ → 群冷却 → 群裁判 ----
        if is_group and not mentioned:
            if not bool(rules.get("p2_group_judge_enabled", True)):
                return self._suppress(account_id, lead, SUPPRESS_GROUP_UNMENTIONED_DISABLED, debug=debug)
            group_key = (account_id, contact_id)
            group_window = float(rules.get("p2_group_cooldown_seconds") or 0)
            if self._groups.remaining(group_key, group_window) > 0:
                return self._suppress(account_id, lead, SUPPRESS_GROUP_COOLDOWN, debug=debug)
            client = self._get_client(account)
            score, reason = client.judge_group_relevance(merged_text)
            debug.judge_score = float(score)
            debug.judge_reason = reason
            threshold = float(rules.get("p2_judge_threshold") or 0.65)
            if score < threshold:
                return self._suppress(account_id, lead, SUPPRESS_P2_JUDGE_SKIP, debug=debug)

        # ---- 单联系人冷却 ----
        last_reply = self.db.get_last_assistant_message_time(account_id, contact_id)
        if cooldown_active(last_reply, float(rules.get("contact_cooldown_seconds") or 0)):
            return self._suppress(account_id, lead, SUPPRESS_CONTACT_COOLDOWN, debug=debug)

        # ---- 每分钟全局上限：原子预占（0 或负数 = 不限制） ----
        limit = int(rules.get("global_rate_limit_per_min") or 0)
        reserved = self._rate.try_reserve(account_id, limit)
        if not reserved:
            return self._suppress(account_id, lead, SUPPRESS_GLOBAL_RATE_LIMIT, debug=debug)
        try:
            return await self._continue_after_rate(
                account, rules, contact, messages, debug=debug, merged_count=merged_count, lead=lead
            )
        except asyncio.CancelledError:
            self._rate.release(account_id)
            raise
        except Exception:
            self._rate.release(account_id)
            raise

    async def _continue_after_rate(
        self,
        account: dict[str, Any],
        rules: dict[str, Any],
        contact: dict[str, Any],
        messages: Sequence[InboundMessage],
        *,
        debug: EngineDebug,
        merged_count: int,
        lead: InboundMessage,
    ) -> EngineResult:
        account_id = str(account["account_id"])
        contact_id = lead.contact_id
        merged_text = "\n".join(m.text for m in messages if m.text)
        sensitive_words = list(rules.get("sensitive_words") or [])

        # ---- 敏感词入站 ----
        sensitive_words = list(rules.get("sensitive_words") or [])
        hits = find_sensitive_words(merged_text, sensitive_words)
        if hits:
            reply = str(rules.get("sensitive_fallback_reply") or "")
            debug.blocked_by_guardrail = True
            debug.model = "guardrail"
            return await self._finish_reply(
                account, rules, lead, messages, reply, debug,
                status="fallback", reason=f"入站敏感词：{'、'.join(hits)}", blocked=True,
                teach=False,
            )

        # ---- 非文字消息 ----
        non_text = [m for m in messages if m.msg_type in NON_TEXT_MSG_TYPES]
        if non_text and not merged_text:
            reply = str(rules.get("non_text_fallback_reply") or "")
            debug.model = "fallback"
            return await self._finish_reply(
                account, rules, lead, messages, reply, debug,
                status="fallback", reason="非文字消息兜底", blocked=False, teach=False,
            )

        # ---- 知识库检索 + 生成 ----
        kb_hits: list[dict[str, Any]] = []
        style_hits: list[dict[str, Any]] = []
        try:
            kb_hits, style_hits = self.provider.search_dual(
                account_id, merged_text, kb_top_k=3, style_top_k=3
            )
        except Exception as exc:  # noqa: BLE001 - 检索失败不应阻断回复
            logger.warning("知识库检索失败：%s", exc)
        debug.kb_hits = list(kb_hits)
        debug.style_hits = list(style_hits)

        history = self.db.get_recent_messages(account_id, contact_id, limit=12)
        summary = str(contact.get("summary") or "")
        debug.contact_summary = summary

        client = self._get_client(account)
        try:
            result = await client.generate_reply(
                system_prompt=str(account.get("system_prompt") or ""),
                history=history,
                user_text=merged_text or "（对方发送了非文字消息）",
                kb_hits=kb_hits,
                style_hits=style_hits,
                contact_summary=summary,
                persona_name=str(account.get("name") or ""),
                temperature=float(account.get("llm_temperature") or 0.6),
            )
            reply = (result.text or "").strip() or str(rules.get("non_text_fallback_reply") or "")
            debug.model = result.model
            debug.latency_ms = result.latency_ms
            debug.total_tokens = result.total_tokens
            debug.llm_mode = str(getattr(result, "mode", "") or "")
            debug.fallback_reason = str(getattr(result, "fallback_reason", "") or "")
        except Exception as exc:  # noqa: BLE001 - 模型异常必须降级，不能让客服失联
            logger.warning("生成回复失败，使用兜底话术：%s", exc)
            reply = "您好，已经收到您的消息，我确认一下后马上回复您～"
            debug.model = "fallback_error"
            debug.llm_mode = "fallback"
            debug.fallback_reason = type(exc).__name__

        out_hits = find_sensitive_words(reply, sensitive_words)
        if out_hits:
            reply = str(rules.get("sensitive_fallback_reply") or "")
            debug.blocked_by_guardrail = True

        return await self._finish_reply(
            account, rules, lead, messages, reply, debug,
            status="replied", reason="", blocked=bool(out_hits), teach=True,
        )

    # ------------------------------------------------------------------
    async def _finish_reply(
        self,
        account: dict[str, Any],
        rules: dict[str, Any],
        lead: InboundMessage,
        messages: Sequence[InboundMessage],
        reply: str,
        debug: EngineDebug,
        *,
        status: str,
        reason: str,
        blocked: bool,
        teach: bool,
    ) -> EngineResult:
        account_id = str(account["account_id"])
        contact_id = lead.contact_id

        # 拟人延迟（可配置为 0，测试里就是 0）
        delay_ms = pick_reply_delay_ms(
            rules.get("reply_delay_min_ms") or 0,
            rules.get("reply_delay_max_ms") or 0,
        )
        if delay_ms > 0:
            await asyncio.sleep(min(delay_ms, 3000) / 1000.0)

        self.db.add_message(
            account_id,
            contact_id,
            "assistant",
            reply,
            msg_type="text",
            source="engine",
            is_mentioned=bool(lead.is_group),
        )
        # 配额在进入处理前已 try_reserve 预占；合规兜底（敏感词拦截）
        # 不算"一次真实回复"，把预占归还，避免一条违规消息挤掉正常额度。
        if debug.blocked_by_guardrail:
            self._rate.release(account_id)
        if lead.is_group:
            self._groups.mark((account_id, contact_id))

        # 客户画像累积
        try:
            texts = [m.text for m in messages if m.text]
            debug.contact_summary = self.learner.update_memory(
                account_id,
                contact_id,
                texts,
                summarizer=self._get_client(account).summarize_contact,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("更新客户摘要失败：%s", exc)

        # 自学习（自动学习 / 候补池）
        if teach:
            try:
                question = "\n".join(m.text for m in messages if m.text).strip()
                self.learner.maybe_learn(
                    account_id,
                    contact_id=contact_id,
                    question=question,
                    answer=reply,
                    auto_learn=bool(rules.get("auto_learn")),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("自学习失败：%s", exc)

        self._log_usage(
            account_id,
            lead,
            status=status,
            reason=reason,
            model=debug.model,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=debug.total_tokens,
            latency_ms=debug.latency_ms,
            blocked=blocked,
            llm_mode=debug.llm_mode,
            fallback_reason=debug.fallback_reason,
        )
        return EngineResult(replied=True, reply=reply, suppressed_reason=None, debug=debug)

    # ------------------------------------------------------------------
    def _get_client(self, account: dict[str, Any]) -> BaseLLMClient:
        if self._fixed_client is not None:
            return self._fixed_client
        key = (
            str(account.get("llm_mode") or "mock"),
            str(account.get("llm_model") or ""),
            str(account.get("llm_api_key") or ""),
        )
        client = self._clients.get(key)
        if client is None:
            client = self._client_factory(account)
            self._clients[key] = client
        return client


__all__ = ["CustomerServiceEngine", "EngineDebug", "EngineResult"]
