"""把真实微信（4.2.x）的群聊/私聊消息转成 wechat-ai-cs 的 Webhook 入站消息。

设计要点（每条都对应一个真会出事的场景）：

1. **只监听白名单会话**：``listen_chats`` 必须显式填写，空列表直接拒绝启动。
   默认监听全部会话，等于让机器人对着所有群和所有好友说话。
2. **绝不回复自己发的消息**：自己发的消息本来就在消息库里，不挡住就会
   「AI 回复 → 消息入库 → 再次触发 → 再回复」无限自激。
3. **启动前的历史消息一律丢弃**：除依赖 SDK 的水位外，本桥自己再按
   ``create_time`` 与启动时间比较一次；否则刚启动时会把群里几百条旧消息
   全部当成新消息回复一遍。
4. **发送串行化**：``quick_send`` 是往当前激活窗口里打字，多群并发会错发到
   别的群，所以所有发送走同一把锁。
5. **幂等**：``external_message_id`` 由「会话 + 分片 + local_id」组成——``local_id``
   只在单个分片内唯一，漏掉分片会让两条不同的消息撞成一条而直接丢消息。
6. **认不出发送人就跳过**：真实 SDK 的 ``msg`` 没有 ``is_self`` 字段，只要
   ``sender_username`` 为空，**群聊和私聊一律** fail-closed 不回复——私聊里拿
   ``chat_id`` 冒充发送人，遇到「其实是我自己发的那条」就会自激成死循环。
7. **可重试失败要抛给 SDK**：POST 失败或 ``quick_send`` 失败时回调会抛异常，
   触发 SDK 自身的有限重试（``max_retries=3``），而不是让水位越过、消息静默丢失。

安全：默认 ``dry_run=True`` 时只打印 AI 回复、不真的发送，方便先观摩。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

LOGGER = logging.getLogger("wechatauto_bridge")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "bridge_config.json"
EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "bridge_config.example.json"
DEFAULT_STATE_PATH = PROJECT_ROOT / "data" / "bridge_state.json"

#: 微信 local_type（整数）→ wechat-ai-cs 认可的 msg_type。
#: 注意：wechatauto 1.3.0.2 的 ``Listener`` 回调里 ``msg["type"]`` 是**中文名字**
#: （见 ``wechatauto/db.py`` 的 ``_msg_type_name`` / ``MSG_TYPE_NAMES``），
#: 只有它认不出的复合类型才会原样留成整数，所以两张表都要有。
MSG_TYPE_MAP: dict[int, str] = {
    1: "text",
    3: "image",
    34: "voice",
    43: "video",
    49: "file",
}

#: SDK 真实回调里的中文类型名 → msg_type（键与 wechatauto 的 MSG_TYPE_NAMES 对齐）。
MSG_TYPE_NAME_MAP: dict[str, str] = {
    "文本": "text",
    "图片": "image",
    "语音": "voice",
    "视频": "video",
    "文件/链接/卡片": "file",
    "文件": "file",
    "链接": "file",
    "卡片": "file",
}

#: 这些类型是系统/提示/表情，不是"谁说了什么"，一律不转发。
IGNORED_TYPES = frozenset({10000, 10002, 11000, 8594229559345, 50, 47, 48})
IGNORED_TYPE_NAMES = frozenset(
    {"系统消息", "动画表情", "表情", "位置", "音视频通话", "红包", "撤回", "拍一拍"}
)

#: 微信 @ 后面跟的是 U+2005（four-per-em space），不是普通空格。
MENTION_SEPARATORS = ("\u2005", " ", "\u00a0")

MAX_SEEN_IDS = 5000
# 关机时没送出去的可重试消息最多留这么多条（超出按先进先出丢最老的）
MAX_PENDING_RETRIES = 200


class BridgeError(RuntimeError):
    """配置或运行期不可继续的错误（会打印给人看，不抛栈）。"""


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


def _as_float(value: Any, default: float) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if result > 0 else default


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [part for part in value.replace("，", ",").split(",")]
    elif isinstance(value, Iterable):
        items = [str(item) for item in value]
    else:
        return []
    cleaned: list[str] = []
    for item in items:
        text = item.strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


@dataclass
class BridgeConfig:
    """``bridge_config.json`` 的运行时形态（未知字段忽略）。"""

    api_base: str = "http://127.0.0.1:8000"
    webhook_secret: str = ""
    account_id: str = "default_bot"
    listen_chats: list[str] = field(default_factory=list)
    bot_aliases: list[str] = field(default_factory=list)
    poll_interval: float = 1.5
    dry_run: bool = True
    http_timeout: float = 15.0

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "BridgeConfig":
        data = dict(raw or {})
        return cls(
            api_base=str(data.get("api_base") or "http://127.0.0.1:8000").rstrip("/"),
            webhook_secret=str(data.get("webhook_secret") or ""),
            account_id=str(data.get("account_id") or "default_bot"),
            listen_chats=_as_str_list(data.get("listen_chats")),
            bot_aliases=_as_str_list(data.get("bot_aliases")),
            poll_interval=_as_float(data.get("poll_interval"), 1.5),
            dry_run=_as_bool(data.get("dry_run"), True),
            http_timeout=_as_float(data.get("http_timeout"), 15.0),
        )

    @classmethod
    def load(cls, path: str | os.PathLike[str] | None = None) -> "BridgeConfig":
        target = Path(path) if path else DEFAULT_CONFIG_PATH
        if not target.exists():
            # 只生成「示例」文件，绝不把示例内容写到用户指定的路径上：
            # 否则下一次启动会读到一份看着像真配置、实际是模板的文件，
            # 直接拿 ["朋友测试群"] 去连真实微信。
            ensure_example_config()
            raise BridgeError(
                f"找不到配置文件 {target.name}。已生成模板 {EXAMPLE_CONFIG_PATH.name}，"
                "请先复制成 bridge_config.json 并填好 listen_chats（要监听的群名）。"
            )
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BridgeError(f"配置文件 {target.name} 读不了或不是合法 JSON：{exc}") from exc
        if not isinstance(raw, dict):
            raise BridgeError(f"配置文件 {target.name} 的最外层必须是 JSON 对象")
        return cls.from_mapping(raw)

    def to_dict(self) -> dict[str, Any]:
        return {
            "api_base": self.api_base,
            "webhook_secret": self.webhook_secret,
            "account_id": self.account_id,
            "listen_chats": list(self.listen_chats),
            "bot_aliases": list(self.bot_aliases),
            "poll_interval": self.poll_interval,
            "dry_run": self.dry_run,
            "http_timeout": self.http_timeout,
        }


def ensure_example_config(path: str | os.PathLike[str] | None = None) -> Path:
    """生成（或补齐）示例配置；已存在则不覆盖用户填过的内容。"""

    target = Path(path) if path else EXAMPLE_CONFIG_PATH
    if target.exists():
        return target
    example = BridgeConfig().to_dict()
    example["listen_chats"] = ["朋友测试群"]
    example["bot_aliases"] = ["小助手"]
    example["dry_run"] = True
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(example, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def extract_mention_alias(content: str, aliases: Iterable[str]) -> bool:
    """正文里是否 @ 了自己（微信用的是 U+2005 做分隔符）。

    只认 ``@别名`` 紧跟分隔符/结尾的形态，避免 ``@小助手2`` 误判成 ``@小助手``。
    """

    text = content or ""
    for alias in aliases:
        name = (alias or "").strip()
        if not name:
            continue
        needle = "@" + name
        start = 0
        while True:
            index = text.find(needle, start)
            if index < 0:
                break
            tail = text[index + len(needle) : index + len(needle) + 1]
            if tail == "" or tail in MENTION_SEPARATORS:
                return True
            start = index + 1
    return False


def is_group_chat(chat_id: str) -> bool:
    return "@chatroom" in (chat_id or "").lower()


def map_msg_type(local_type: Any) -> str | None:
    """返回 wechat-ai-cs 的 msg_type；返回 None 表示这类消息不转发。

    wechatauto 1.3.0.2 的 ``Listener`` 回调里 ``msg["type"]`` 是**中文名字**
    （``"文本"``/``"图片"``/``"文件/链接/卡片"``…），只有它不认识的复合类型才留
    整数；两种形态都要认，认不出的宁可跳过也不要猜成文本。
    """

    if isinstance(local_type, str):
        text = local_type.strip()
        if not text:
            return None
        if text in IGNORED_TYPE_NAMES:
            return None
        mapped = MSG_TYPE_NAME_MAP.get(text)
        if mapped:
            return mapped
        # 兼容调用方直接传 "text"/"image" 这类已经是目标值的字符串
        lowered = text.lower()
        return lowered if lowered in {"text", "image", "voice", "video", "file"} else None

    try:
        code = int(local_type)
    except (TypeError, ValueError):
        return None
    if code in IGNORED_TYPES:
        return None
    if code in MSG_TYPE_MAP:
        return MSG_TYPE_MAP[code]
    # 微信 4.x 的复合码：低 32 位（必要时再低 8 位）才是真实类型
    if code > 0xFFFF:
        base = code & 0xFFFFFFFF
        if base in IGNORED_TYPES:
            return None
        if base in MSG_TYPE_MAP:
            return MSG_TYPE_MAP[base]
        low = base & 0xFF
        if low in IGNORED_TYPES:
            return None
        return MSG_TYPE_MAP.get(low)
    return None


class WechatautoBridge:
    """轮询微信消息库 → POST 给 wechat-ai-cs → 需要时把回复发回微信。

    所有外部依赖都可注入（``db`` / ``listener`` / ``quick_send`` / ``http_post``），
    因此单元测试完全不碰真实微信。
    """

    def __init__(
        self,
        config: BridgeConfig,
        *,
        db: Any = None,
        listener: Any = None,
        quick_send: Callable[..., Any] | None = None,
        http_post: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
        clock: Callable[[], float] = time.time,
        state_path: str | os.PathLike[str] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self._db = db
        self._listener = listener
        self._quick_send = quick_send
        self._http_post = http_post or self._default_http_post
        self._clock = clock
        self.log = logger or LOGGER

        self.state_path = Path(state_path) if state_path else DEFAULT_STATE_PATH
        self.started_at: float = 0.0
        self.self_wxid: str = ""
        self.self_names: set[str] = set()
        self._send_lock = threading.Lock()
        # Listener 为每个会话开独立工作线程 → _seen / stats / 落盘都必须加锁
        self._state_lock = threading.Lock()
        # 在途回调计数：run() 退出前要等它们全部收尾，否则落盘会和回调抢写
        self._inflight = 0
        self._inflight_cond = threading.Condition()
        # 关机标志：置位后回调不再抛重试异常，避免关机时又触发一轮 SDK 重试
        self._stopping = threading.Event()
        self._stop_event = threading.Event()
        self._seen: dict[str, int] = {}
        # 关机时"可重试但没机会重试"的消息：按 external_message_id 去重，重启后续传
        self._pending: dict[str, dict[str, Any]] = {}
        self._chat_names: dict[str, str] = {}
        self.stats: dict[str, int] = {
            "received": 0,
            "forwarded": 0,
            "replied": 0,
            "skipped_self": 0,
            "skipped_history": 0,
            "skipped_duplicate": 0,
            "skipped_type": 0,
            "skipped_unknown_sender": 0,
            "queued_pending": 0,
            "replayed": 0,
            "errors": 0,
        }

    # -- 基础 ---------------------------------------------------------------

    def load_state(self) -> None:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        seen = raw.get("seen")
        pending = raw.get("pending_retries")
        with self._state_lock:
            if isinstance(seen, dict):
                self._seen = {str(k): int(v) for k, v in seen.items() if str(k)}
            if isinstance(pending, list):
                self._pending = {}
                for item in pending:
                    if not isinstance(item, dict):
                        continue
                    key = str(item.get("external_message_id") or "")
                    if key:
                        self._pending[key] = item
                self._trim_pending_locked()

    def save_state(self) -> None:
        """去重表 + 待重试队列落盘（只留最近的若干条，避免文件无限长）。"""

        with self._state_lock:
            self._save_state_locked()

    def _trim_pending_locked(self) -> None:
        """调用方必须已持有 ``_state_lock``；只保留最近 MAX_PENDING_RETRIES 条。"""

        if len(self._pending) <= MAX_PENDING_RETRIES:
            return
        # dict 保持插入顺序 → 丢掉最老的
        for key in list(self._pending)[: len(self._pending) - MAX_PENDING_RETRIES]:
            self._pending.pop(key, None)

    def _save_state_locked(self) -> None:
        """调用方必须已持有 ``_state_lock``。"""

        if len(self._seen) > MAX_SEEN_IDS:
            ordered = sorted(
                self._seen.items(), key=lambda kv: kv[1], reverse=True
            )[:MAX_SEEN_IDS]
            self._seen = dict(ordered)
        self._trim_pending_locked()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        # 临时文件带线程 id：两个会话同时落盘也不会互相踩同一个 .tmp
        tmp = self.state_path.with_name(
            f"{self.state_path.name}.{threading.get_ident()}.tmp"
        )
        try:
            tmp.write_text(
                json.dumps(
                    {
                        "seen": self._seen,
                        "pending_retries": list(self._pending.values()),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, self.state_path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _bump(self, key: str) -> None:
        with self._state_lock:
            self.stats[key] = self.stats.get(key, 0) + 1

    def bind_self_info(self, self_info: dict[str, Any] | None) -> None:
        """记住"我自己是谁"，用于过滤自己发出的消息与识别 @我。"""

        info = dict(self_info or {})
        self.self_wxid = str(info.get("username") or info.get("wxid") or "").strip()
        names = {str(info.get("nick_name") or "").strip(), str(info.get("remark") or "").strip()}
        names.discard("")
        if self.self_wxid:
            names.add(self.self_wxid)
        self.self_names = names | set(self.config.bot_aliases)

    def self_aliases(self) -> list[str]:
        return [name for name in self.self_names if name and not name.startswith("wxid_")]

    def is_self_message(self, msg: dict[str, Any]) -> bool:
        if _as_bool(msg.get("is_self"), False):
            return True
        sender_username = str(msg.get("sender_username") or "").strip()
        if sender_username and sender_username in {self.self_wxid} | set(self.self_names):
            return True
        # 微信自己发的消息 real_sender_id 常为 0；只有拿不到发送人时才用这条兜底，
        # 否则别人的消息在某些分片里 sender_id 也可能是 0。
        if not sender_username:
            try:
                if int(msg.get("sender_id") or 0) == 0:
                    return True
            except (TypeError, ValueError):
                return False
        return False

    def resolve_sender(self, msg: dict[str, Any], chat_id: str) -> str:
        """拿到发送人 wxid；拿不到就返回空串。

        ``chat_id`` 是**会话**标识，不等于发送人：私聊里它恰好和对方 wxid 相同，
        但真实 SDK 的 msg 不带 ``is_self``，一旦这条私聊消息其实是我自己发的，
        拿 ``chat_id`` 冒充发送人就会让机器人回自己 → 无限自激。
        因此只要 ``sender_username`` 为空，群聊私聊一律返回空串，由调用方 fail-closed。
        """

        return str(msg.get("sender_username") or "").strip()

    # -- 转发 ---------------------------------------------------------------

    def build_envelope(self, msg: dict[str, Any], chat_id: str, chat_name: str) -> dict[str, Any]:
        local_id = msg.get("local_id") or msg.get("svr_id") or msg.get("sort_seq") or 0
        # local_id 只在同一个分片内唯一（见 wechatauto get_messages 的文档）：
        # 不带 shard 会让两个分片里 local_id 相同的两条消息撞成一条，直接丢消息。
        shard = str(msg.get("shard") or "0")
        content = str(msg.get("content") or "")
        is_group = is_group_chat(chat_id)
        sender = self.resolve_sender(msg, chat_id)
        return {
            "schema_version": "1",
            "account_id": self.config.account_id,
            "channel": "wechat",
            "external_message_id": f"wx4:{chat_id}:{shard}:{local_id}",
            "contact_id": chat_id,
            "contact_name": chat_name,
            "sender_id": sender or str(msg.get("sender_id") or chat_id),
            "sender_name": str(msg.get("sender_name") or sender or chat_name),
            "is_group": is_group,
            "is_mentioned": is_group and extract_mention_alias(content, self.self_aliases()),
            "msg_type": map_msg_type(msg.get("type")),
            "content": content,
            "timestamp": _iso_from_epoch(msg.get("create_time")),
            "metadata": {
                "source": "wechatauto",
                "chat_id": chat_id,
                "local_id": local_id,
                "shard": shard,
                "sort_seq": msg.get("sort_seq"),
            },
        }

    def handle(
        self,
        msg: dict[str, Any],
        chat_id: str,
        chat_name: str = "",
        *,
        allow_historical: bool = False,
    ) -> dict[str, Any]:
        """处理一条消息；返回处理结果（测试直接断言这个返回值）。

        ``allow_historical=True`` 用于续传：那些消息的 ``create_time`` 早于本次
        启动时间，但它们是上次关机时没送出去的，必须放行。
        """

        self._bump("received")
        display = chat_name or self._chat_names.get(chat_id) or chat_id

        if self.is_self_message(msg):
            self._bump("skipped_self")
            return {"skipped": "self"}

        # 认不出是谁发的 → fail-closed 跳过（群聊和私聊都一样）。
        # 真实 SDK 的 msg 没有 is_self 字段，只能靠 sender_username 判断；
        # 认不出时若继续回复，最坏情况就是"自己回自己"的无限自激。
        if not str(msg.get("sender_username") or "").strip():
            self._bump("skipped_unknown_sender")
            self.log.warning(
                "消息发送人未知（chat=%s sender_id=%s），已跳过以防自激",
                chat_id,
                msg.get("sender_id"),
            )
            return {"skipped": "unknown_sender"}

        created = _as_epoch(msg.get("create_time"))
        if (
            not allow_historical
            and created is not None
            and self.started_at
            and created < self.started_at
        ):
            self._bump("skipped_history")
            return {"skipped": "history"}

        envelope = self.build_envelope(msg, chat_id, display)
        if envelope["msg_type"] is None:
            self._bump("skipped_type")
            return {"skipped": "type"}

        key = envelope["external_message_id"]
        with self._state_lock:
            if key in self._seen:
                duplicate = True
            else:
                duplicate = False
        if duplicate:
            self._bump("skipped_duplicate")
            return {"skipped": "duplicate"}

        try:
            response = self._http_post(
                f"{self.config.api_base}/api/webhook/inbound",
                envelope,
                self._headers(),
            )
        except Exception as exc:  # noqa: BLE001 - 桥接进程不能因为一次 POST 失败就死
            self._bump("errors")
            self.log.warning("转发失败（%s）：%s", key, exc)
            # retryable=True 会让注册给 Listener 的回调抛异常，触发 SDK 的有限重试，
            # 避免水位越过这条消息之后再也没人管它（静默丢消息）。
            return {
                "ok": False,
                "retryable": True,
                "error": str(exc),
                "external_message_id": key,
                "chat_id": chat_id,
            }

        self._bump("forwarded")

        reply = str((response or {}).get("reply") or "")
        replied = bool((response or {}).get("replied")) and bool(reply)
        if not replied:
            self._mark_seen(key)
            return {"ok": True, "replied": False, "response": response}

        if self.config.dry_run:
            self.log.info("[dry-run] 本该回复 %s：%s", display, reply)
            self._mark_seen(key)
            return {"ok": True, "replied": True, "dry_run": True, "reply": reply}

        try:
            with self._send_lock:  # 串行发送：quick_send 是操作当前窗口，不能并发
                sender = self._quick_send_fn()
                result = sender(reply, display)
            ok, detail = _send_ok(result)
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, str(exc)

        if not ok:
            # 发送失败不记入去重表：宁可下一轮重试，也不能假装已回复
            self._bump("errors")
            self.log.warning("发送失败（%s）：%s", display, detail)
            return {
                "ok": False,
                "retryable": True,
                "replied": True,
                "sent": False,
                "error": detail,
                "reply": reply,
                "external_message_id": key,
                "chat_id": chat_id,
            }

        self._mark_seen(key)
        self._bump("replied")
        return {"ok": True, "replied": True, "sent": True, "reply": reply}

    def _mark_seen(self, key: str) -> None:
        with self._state_lock:
            self._seen[key] = int(self._clock())
            self._save_state_locked()

    # -- 关机续传 -----------------------------------------------------------

    def _queue_pending(
        self,
        key: str,
        chat_id: str,
        chat_name: str,
        msg: dict[str, Any],
    ) -> None:
        """关机时把「可重试但没机会重试」的消息记下来，下次启动补发。"""

        if not key:
            return
        display = chat_name or self._chat_names.get(chat_id) or chat_id
        with self._state_lock:
            self._pending[key] = {
                "external_message_id": key,
                "chat_id": chat_id,
                "display_name": display,
                "msg": dict(msg),
            }
            self._trim_pending_locked()
            self._save_state_locked()
        self._bump("queued_pending")

    def _drop_pending(self, key: str) -> None:
        with self._state_lock:
            if self._pending.pop(key, None) is not None:
                self._save_state_locked()

    @property
    def pending_retries(self) -> list[dict[str, Any]]:
        with self._state_lock:
            return [dict(item) for item in self._pending.values()]

    def replay_pending_retries(self) -> int:
        """重放上次关机时没送出去的消息；返回本次成功处理掉的条数。"""

        with self._state_lock:
            items = [dict(item) for item in self._pending.values()]

        handled = 0
        for item in items:
            key = str(item.get("external_message_id") or "")
            chat_id = str(item.get("chat_id") or "")
            display = str(item.get("display_name") or "")
            msg = item.get("msg")
            if not key or not chat_id or not isinstance(msg, dict):
                self._drop_pending(key)
                continue

            result = self.handle(msg, chat_id, display, allow_historical=True)
            if isinstance(result, dict) and result.get("retryable"):
                # 后端还没恢复：留在队列里等下次启动
                self.log.warning("续传仍未成功（%s），保留到下次启动", key)
                continue

            self._drop_pending(key)
            handled += 1
            self._bump("replayed")

        return handled

    # -- 运行 ---------------------------------------------------------------

    def resolve_chat_id(self, name: str) -> str:
        """把配置里的群名/昵称换成会话 username；查不到就原样返回。"""

        db = self._require_db()
        for method in ("username_by_nickname", "group_name_to_id"):
            resolver = getattr(db, method, None)
            if not callable(resolver):
                continue
            try:
                found = resolver(name)
            except Exception:  # noqa: BLE001 - 解析失败就退回原名
                found = None
            if found:
                return str(found)
        return name

    def run(self) -> int:
        if not self.config.listen_chats:
            raise BridgeError(
                "listen_chats 是空的：为避免对全部群和好友乱发消息，已拒绝启动。"
                "请在 bridge_config.json 里填上要监听的群名（例如 [\"朋友测试群\"]）。"
            )

        db = self._require_db()
        self.bind_self_info(_safe_call(db, "get_self_info") or {})
        self.load_state()
        self.started_at = self._clock()

        # 上次关机时没送出去的消息先补发（它们是历史时间戳，必须放行）
        pending = len(self.pending_retries)
        if pending:
            self.log.info("发现 %s 条待续传消息，先补发", pending)
            replayed = self.replay_pending_retries()
            self.log.info("续传完成：补发 %s 条，剩余 %s 条", replayed, len(self.pending_retries))

        listener = self._require_listener()
        for name in self.config.listen_chats:
            chat_id = self.resolve_chat_id(name)
            self._chat_names[chat_id] = name
            listener.add_listener(chat_id, self._make_callback(chat_id, name))
            self.log.info("监听会话：%s（%s）", name, chat_id)

        self.log.info(
            "桥接器已启动：api=%s account=%s 模式=%s",
            self.config.api_base,
            self.config.account_id,
            "试运行（不发送）" if self.config.dry_run else "实发",
        )
        listener.start()
        try:
            self._wait_until_stopped()
        finally:
            # 关掉重试闸门再停监听：SDK 的重试间隙会 sleep 后重调回调，若这时还在
            # 抛异常，shutdown 要多等最多 3 轮注定失败的重试。
            self._stopping.set()
            listener.stop()
            # 预算 = 单次 HTTP 超时 + 2s：既够一次在途请求收尾，也不会无限等。
            deadline = time.monotonic() + float(self.config.http_timeout) + 2.0
            drained = self.wait_for_inflight(max(0.0, deadline - time.monotonic()))
            workers_drained = self._join_listener_workers(deadline)
            if not (drained and workers_drained):
                self.log.warning(
                    "停止时在途回调未完全排空（inflight=%s, workers_drained=%s），仍将保存当前状态",
                    self._inflight,
                    workers_drained,
                )
            self.save_state()
            self.log.info("已停止：%s", json.dumps(self.stats, ensure_ascii=False))
        return 0

    def request_stop(self, *_args: Any) -> None:
        # 先关重试闸门，再置停止事件：让在途的那次重试失败不再触发新一轮
        self._stopping.set()
        self._stop_event.set()

    def _wait_until_stopped(self) -> None:
        while not self._stop_event.is_set():
            self._stop_event.wait(0.5)

    def wait_for_inflight(self, timeout: float) -> bool:
        """等在途回调全部收尾；返回是否等到了（False 表示超时）。"""

        with self._inflight_cond:
            return self._inflight_cond.wait_for(lambda: self._inflight == 0, timeout=timeout)

    def _join_listener_workers(self, deadline: float) -> bool:
        """把 SDK 的工作线程也等干净（``stop()`` 内部只 join 5 秒，慢回调会漏）。"""

        listener = self._listener
        if listener is None:
            return True

        threads: list[Any] = []
        for attr in ("_worker_threads", "_threads", "_workers"):
            value = getattr(listener, attr, None)
            if isinstance(value, dict):
                threads.extend(value.values())
            elif isinstance(value, (list, tuple)):
                threads.extend(value)
        poller = getattr(listener, "_thread", None)
        if isinstance(poller, threading.Thread):
            threads.append(poller)

        drained = True
        for thread in threads:
            if not isinstance(thread, threading.Thread) or not thread.is_alive():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                drained = False
                break
            thread.join(timeout=remaining)
            if thread.is_alive():
                drained = False
        return drained

    def _make_callback(self, chat_id: str, chat_name: str) -> Callable[..., Any]:
        def _on_message(msg: dict[str, Any], _listener: Any = None) -> None:
            with self._inflight_cond:
                self._inflight += 1
            try:
                result = self.handle(msg, chat_id, chat_name)
            finally:
                with self._inflight_cond:
                    self._inflight -= 1
                    self._inflight_cond.notify_all()

            # retryable 的失败必须抛出去：SDK 的 _run_callbacks 只有捕获到异常才会
            # 按 max_retries 重试（默认 3 次后放弃并写 stderr），不抛就等于水位直接
            # 越过这条消息，彻底静默丢消息。跳过类结果（self/history/duplicate/...）
            # 与发送成功都不抛。
            #
            # 但正在关机时不能抛：SDK 会在重试间隙 sleep 后再调一次回调，关机时再
            # 触发最多 3 轮新重试会把 shutdown 拖长（且这几轮注定不会成功）。
            # 此时把消息写进持久化续传队列，下次启动由 replay_pending_retries() 补发
            # —— 因为闸门一关，SDK 的 worker 会推进水位，重启后不会再吐出这条消息。
            if isinstance(result, dict) and result.get("retryable"):
                if self._stopping.is_set():
                    self._queue_pending(
                        str(result.get("external_message_id") or ""),
                        chat_id,
                        chat_name,
                        msg,
                    )
                else:
                    raise RuntimeError(
                        str(result.get("error") or "bridge delivery failed")
                    )

        return _on_message

    # -- 依赖懒加载 ---------------------------------------------------------

    def _require_db(self) -> Any:
        if self._db is None:
            from wechatauto import db as wxdb  # 延迟导入：单测不加载真实微信依赖

            self._db = wxdb.WeChatDB()
        return self._db

    def _require_listener(self) -> Any:
        if self._listener is None:
            from wechatauto import db as wxdb

            kwargs: dict[str, Any] = {"interval": self.config.poll_interval}
            self._listener = wxdb.Listener(self._require_db(), **kwargs)
        return self._listener

    def _quick_send_fn(self) -> Callable[..., Any]:
        if self._quick_send is None:
            from wechatauto import quick_send as wx_quick_send

            self._quick_send = wx_quick_send
        return self._quick_send

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.config.webhook_secret:
            headers["X-Webhook-Secret"] = self.config.webhook_secret
        return headers

    def _default_http_post(
        self, url: str, payload: dict[str, Any], headers: dict[str, str]
    ) -> dict[str, Any]:
        import httpx

        try:
            with httpx.Client(timeout=float(self.config.http_timeout)) as client:
                response = client.post(url, json=payload, headers=headers)
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as exc:
            body = ""
            try:
                body = exc.response.text[:200]
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError(f"HTTP {exc.response.status_code}: {body}") from exc


def _safe_call(target: Any, name: str) -> Any:
    method = getattr(target, name, None)
    if not callable(method):
        return None
    try:
        return method()
    except Exception:  # noqa: BLE001
        return None


def _as_epoch(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _send_ok(result: Any) -> tuple[bool, str]:
    """判断 ``quick_send`` 的返回值是否真的发出去了。

    wechatauto 1.3.0.2 返回的是 ``WxResponse``（``dict`` 子类，``is_success`` 属性
    等价于 ``status == "成功"``）。测试桩/老版本可能返回 ``None`` / ``True`` /
    普通 dict，都要能认，不能一律当成功——真机上 UI 没找到窗口就会返回失败对象。
    """

    if result is None or result is True:
        return True, ""
    if result is False:
        return False, "quick_send 返回 False"

    is_success = getattr(result, "is_success", None)
    if isinstance(is_success, bool):
        message = ""
        if isinstance(result, dict):
            message = str(result.get("message") or "")
        return (True, "") if is_success else (False, message or "quick_send 返回失败")

    if isinstance(result, dict):
        status = str(result.get("status") or "")
        if status:
            message = str(result.get("message") or status)
            return status == "成功", ("" if status == "成功" else message)
        if "ok" in result:
            return bool(result["ok"]), str(result.get("error") or result.get("message") or "")
        if "success" in result:
            return bool(result["success"]), str(result.get("error") or "")

    return True, ""


def _iso_from_epoch(value: Any) -> str:
    epoch = _as_epoch(value)
    if epoch is None:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wechatauto_bridge",
        description="把真实微信 4.2 的群聊消息接进 wechat-ai-cs（默认试运行，不发送）",
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="配置文件路径")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只把 AI 回复打印到控制台，不真的发到微信（覆盖配置里的 dry_run）",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="真的发送（覆盖配置里的 dry_run=true）",
    )
    parser.add_argument("--api-base", default="", help="覆盖配置里的 api_base")
    parser.add_argument("--list-chats", action="store_true", help="只列出可监听的会话，不启动")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    args = build_arg_parser().parse_args(argv)
    try:
        config = BridgeConfig.load(args.config)
    except BridgeError as exc:
        print(f"[配置错误] {exc}", file=sys.stderr)
        return 2

    if args.api_base:
        config.api_base = args.api_base.rstrip("/")
    if args.dry_run and args.live:
        print("[配置错误] --dry-run 与 --live 不能同时给", file=sys.stderr)
        return 2
    if args.dry_run:
        config.dry_run = True
    if args.live:
        config.dry_run = False

    bridge = WechatautoBridge(config)
    if args.list_chats:
        try:
            db = bridge._require_db()  # noqa: SLF001 - CLI 专用入口
            for session in db.get_sessions(limit=200):
                print(f"{session.get('username')}\t{session.get('nick_name') or ''}")
        except Exception as exc:  # noqa: BLE001
            print(f"[读取失败] 确认微信已登录、未锁定：{exc}", file=sys.stderr)
            return 3
        return 0

    try:
        signal.signal(signal.SIGINT, bridge.request_stop)
    except (ValueError, OSError):  # 非主线程 / 平台不支持时忽略
        pass
    try:
        return bridge.run()
    except BridgeError as exc:
        print(f"[启动被拒] {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        bridge.request_stop()
        return 0


if __name__ == "__main__":  # pragma: no cover - 手动入口
    raise SystemExit(main())
