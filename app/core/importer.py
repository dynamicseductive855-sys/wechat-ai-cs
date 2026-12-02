"""Chat history importer supporting TXT, CSV, and JSON with deduplication and style_pair extraction."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from app.config import get_default_account_id
from app.db.database import Database, utc_now_iso
from app.knowledge.provider import KnowledgeProvider, SQLiteKnowledgeProvider

DEFAULT_BOT_ALIASES: set[str] = {
    "我",
    "客服",
    "ai",
    "ai客服",
    "小助手",
    "小号",
    "机器人",
    "bot",
    "assistant",
    "me",
    "self",
    "客服小号",
    "店家",
    "商家",
    "售后",
    "官方客服",
}

USER_ROLE_ALIASES: set[str] = {
    "user",
    "customer",
    "client",
    "客户",
    "用户",
    "买家",
    "顾客",
    "群友",
    "0",
}

ASSISTANT_ROLE_ALIASES: set[str] = {
    "assistant",
    "bot",
    "ai",
    "客服",
    "我",
    "商家",
    "self",
    "1",
    "reply",
}

SYSTEM_ROLE_ALIASES: set[str] = {"system", "系统"}

_TS_SPEAKER_RE = re.compile(
    r"^(?:\[)?(?P<ts>\d{4}[-/]\d{1,2}[-/]\d{1,2}[T\s]\d{1,2}:\d{1,2}(?::\d{1,2})?Z?)(?:\])?\s+"
    r"(?P<sender>[^:\：\n]{1,40})[:：]\s*(?P<content>.*)$"
)
_TS_HEADER_RE = re.compile(
    r"^(?:\[)?(?P<ts>\d{4}[-/]\d{1,2}[-/]\d{1,2}[T\s]\d{1,2}:\d{1,2}(?::\d{1,2})?Z?)(?:\])?\s+"
    r"(?P<sender>[^:\：\n]{1,40})\s*$"
)
_PLAIN_SPEAKER_RE = re.compile(
    r"^(?P<sender>[^\s:\：][^:\：\n]{0,24})[:：]\s*(?P<content>.*)$"
)

_NON_SPEAKER_PREFIXES: set[str] = {
    "http",
    "https",
    "ftp",
    "mailto",
    "tel",
    "备注",
    "订单号",
    "note",
}

_PLACEHOLDER_MESSAGES: frozenset[str] = frozenset({
    "[图片]",
    "[语音]",
    "[视频]",
    "[文件]",
    "[表情]",
    "[动画表情]",
    "[位置]",
    "[名片]",
    "[链接]",
    "[小程序]",
    "[转账]",
    "[红包]",
    "[撤回了一条消息]",
    "[image]",
    "[voice]",
    "[video]",
    "[file]",
    "[sticker]",
    "[emoji]",
})
_PLACEHOLDER_ONLY_RE = re.compile(
    r"^(?:\[(?:图片|语音|视频|文件|表情|动画表情|位置|名片|链接|小程序|转账|红包|撤回了一条消息|image|voice|video|file|sticker|emoji)\]\s*)+$",
    re.IGNORECASE,
)

_CSV_SENDER_NAME_KEYS = {
    "sender_name",
    "sender",
    "name",
    "nickname",
    "发送人",
    "发送者",
    "发言人",
    "昵称",
    "姓名",
}
_CSV_SENDER_ID_KEYS = {"sender_id", "发送人id"}
_CSV_CONTENT_KEYS = {
    "content",
    "message",
    "text",
    "msg",
    "body",
    "内容",
    "消息内容",
    "文本",
    "聊天内容",
}
_CSV_CREATED_AT_KEYS = {
    "created_at",
    "timestamp",
    "time",
    "date",
    "datetime",
    "时间",
    "发送时间",
    "日期",
}
_CSV_ROLE_KEYS = {"role", "角色", "身份", "类型"}
_CSV_CONTACT_ID_KEYS = {
    "contact_id",
    "chat_id",
    "session_id",
    "联系人id",
    "会话id",
    "客户id",
}
_CSV_IS_GROUP_KEYS = {"is_group", "group", "是否群聊", "群聊"}
_CSV_MSG_TYPE_KEYS = {"msg_type", "消息类型"}

_KNOWN_CSV_HEADERS: set[str] = (
    _CSV_SENDER_NAME_KEYS
    | _CSV_SENDER_ID_KEYS
    | _CSV_CONTENT_KEYS
    | _CSV_CREATED_AT_KEYS
    | _CSV_ROLE_KEYS
    | _CSV_CONTACT_ID_KEYS
    | _CSV_IS_GROUP_KEYS
    | _CSV_MSG_TYPE_KEYS
)

_TS_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%SZ",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%dT%H:%M",
)


@dataclass
class ParsedMessage:
    contact_id: str
    sender_id: str
    sender_name: str
    role: Literal["user", "assistant", "system"]
    content: str
    created_at: str = ""
    is_group: bool = False
    msg_type: str = "text"


def _normalize_timestamp(ts_str: str) -> str:
    raw = (ts_str or "").strip()
    if not raw:
        return ""
    candidate = raw.replace("/", "-")
    for fmt in _TS_FORMATS:
        try:
            dt = datetime.strptime(candidate, fmt)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return raw


def _infer_role(
    sender_name: str,
    raw_role: str,
    bot_set: set[str],
) -> Literal["user", "assistant", "system"]:
    if raw_role:
        r = raw_role.strip().lower()
        if r in ASSISTANT_ROLE_ALIASES:
            return "assistant"
        if r in SYSTEM_ROLE_ALIASES:
            return "system"
        if r in USER_ROLE_ALIASES:
            return "user"

    s = (sender_name or "").strip().lower()
    if s in bot_set:
        return "assistant"
    if s in USER_ROLE_ALIASES:
        return "user"
    if s in SYSTEM_ROLE_ALIASES:
        return "system"
    return "user"


class ChatHistoryImporter:
    """Parses, deduplicates, persists, and extracts style_pairs from chat histories."""

    def __init__(
        self,
        db: Database,
        knowledge_provider: KnowledgeProvider | None = None,
    ) -> None:
        self.db = db
        self.knowledge_provider = knowledge_provider or SQLiteKnowledgeProvider(db)

    def detect_format(self, raw_text: str) -> Literal["txt", "csv", "json"]:
        text = (raw_text or "").lstrip("\ufeff").strip()
        if not text:
            raise ValueError("聊天记录内容不能为空")

        if text[0] in ("{", "["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, (list, dict)):
                    return "json"
            except json.JSONDecodeError as exc:
                if text[0] == "{" or re.match(r"^\[\s*\{", text):
                    raise ValueError(f"JSON 格式解析失败，请检查语法: {exc}") from exc

        first_line = next((ln for ln in text.splitlines() if ln.strip()), "")
        if first_line:
            try:
                cols = next(csv.reader([first_line]))
                cols_norm = [c.strip().lower() for c in cols]
                matched_known = sum(1 for c in cols_norm if c in _KNOWN_CSV_HEADERS)
                has_content_col = any(c in _CSV_CONTENT_KEYS for c in cols_norm)
                if len(cols_norm) >= 2 and (has_content_col or matched_known >= 2):
                    return "csv"
            except csv.Error:
                pass

        return "txt"

    def parse(
        self,
        raw_text: str,
        fmt: str = "auto",
        default_contact_id: str = "imported_contact",
        bot_names: list[str] | None = None,
        default_is_group: bool = False,
    ) -> list[ParsedMessage]:
        fmt_norm = (fmt or "auto").strip().lower()
        if fmt_norm not in {"auto", "txt", "csv", "json"}:
            raise ValueError(f"不支持的导入格式: {fmt}")

        text = (raw_text or "").lstrip("\ufeff")
        if not text.strip():
            raise ValueError("聊天记录内容不能为空")

        resolved_fmt = self.detect_format(text) if fmt_norm == "auto" else fmt_norm
        bot_set = {n.strip().lower() for n in DEFAULT_BOT_ALIASES} | {
            n.strip().lower() for n in (bot_names or []) if n and n.strip()
        }

        if resolved_fmt == "json":
            messages = self._parse_json(
                text, default_contact_id, bot_set, default_is_group
            )
        elif resolved_fmt == "csv":
            messages = self._parse_csv(
                text, default_contact_id, bot_set, default_is_group
            )
        else:
            messages = self._parse_txt(
                text, default_contact_id, bot_set, default_is_group
            )

        if not messages:
            raise ValueError("未解析到有效的聊天消息，请检查格式或内容")
        return messages

    def _parse_txt(
        self,
        text: str,
        default_contact_id: str,
        bot_set: set[str],
        default_is_group: bool,
    ) -> list[ParsedMessage]:
        results: list[ParsedMessage] = []
        current: ParsedMessage | None = None
        awaiting_header_body = False
        has_timestamped_header = False
        seen_senders: set[str] = set()

        def _flush() -> None:
            nonlocal current
            if current is not None and current.content.strip():
                current.content = current.content.strip()
                results.append(current)
            current = None

        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue

            m_ts_spk = _TS_SPEAKER_RE.match(stripped)
            if m_ts_spk:
                _flush()
                sender = m_ts_spk.group("sender").strip()
                content = m_ts_spk.group("content").strip()
                ts = _normalize_timestamp(m_ts_spk.group("ts"))
                has_timestamped_header = True
                seen_senders.add(sender)
                current = ParsedMessage(
                    contact_id=default_contact_id,
                    sender_id=sender,
                    sender_name=sender,
                    role=_infer_role(sender, "", bot_set),
                    content=content,
                    created_at=ts,
                    is_group=default_is_group,
                )
                awaiting_header_body = content == ""
                continue

            m_ts_hdr = _TS_HEADER_RE.match(stripped)
            if m_ts_hdr:
                _flush()
                sender = m_ts_hdr.group("sender").strip()
                ts = _normalize_timestamp(m_ts_hdr.group("ts"))
                has_timestamped_header = True
                seen_senders.add(sender)
                current = ParsedMessage(
                    contact_id=default_contact_id,
                    sender_id=sender,
                    sender_name=sender,
                    role=_infer_role(sender, "", bot_set),
                    content="",
                    created_at=ts,
                    is_group=default_is_group,
                )
                awaiting_header_body = True
                continue

            m_plain = _PLAIN_SPEAKER_RE.match(raw_line.rstrip())
            if m_plain and not awaiting_header_body:
                sender = m_plain.group("sender").strip()
                content = m_plain.group("content").strip()
                sender_lower = sender.lower()
                is_host_port = (
                    ("." in sender or sender_lower == "localhost")
                    and bool(content)
                    and content[0].isdigit()
                )
                is_known_ts_speaker = (
                    sender in seen_senders
                    or sender_lower in bot_set
                    or sender_lower in USER_ROLE_ALIASES
                    or sender_lower in SYSTEM_ROLE_ALIASES
                )
                if (
                    sender_lower not in _NON_SPEAKER_PREFIXES
                    and not content.startswith("//")
                    and not sender[0].isdigit()
                    and not is_host_port
                    and content != ""
                    and (not has_timestamped_header or is_known_ts_speaker)
                ):
                    _flush()
                    seen_senders.add(sender)
                    current = ParsedMessage(
                        contact_id=default_contact_id,
                        sender_id=sender,
                        sender_name=sender,
                        role=_infer_role(sender, "", bot_set),
                        content=content,
                        created_at="",
                        is_group=default_is_group,
                    )
                    awaiting_header_body = False
                    continue

            if current is not None:
                current.content = (
                    f"{current.content}\n{stripped}".strip()
                    if current.content
                    else stripped
                )
                awaiting_header_body = False

        _flush()
        return results

    def _parse_csv(
        self,
        text: str,
        default_contact_id: str,
        bot_set: set[str],
        default_is_group: bool,
    ) -> list[ParsedMessage]:
        reader = csv.DictReader(io.StringIO(text.strip()))
        if not reader.fieldnames:
            raise ValueError("CSV 表头为空")

        norm_fields = {f.strip().lower() for f in reader.fieldnames if f}
        if not (norm_fields & _CSV_CONTENT_KEYS):
            raise ValueError("CSV 缺少内容列（需包含 content 或 内容）")

        def _pick(row_map: dict[str, str], keys: set[str]) -> str:
            for k in keys:
                if k in row_map and row_map[k].strip():
                    return row_map[k].strip()
            return ""

        results: list[ParsedMessage] = []
        for raw_row in reader:
            row_map = {
                str(k).strip().lower(): (str(v) if v is not None else "")
                for k, v in raw_row.items()
                if k is not None
            }
            content = _pick(row_map, _CSV_CONTENT_KEYS)
            if not content:
                continue

            sender_name = _pick(row_map, _CSV_SENDER_NAME_KEYS)
            sender_id = _pick(row_map, _CSV_SENDER_ID_KEYS) or sender_name
            raw_role = _pick(row_map, _CSV_ROLE_KEYS)
            cid = _pick(row_map, _CSV_CONTACT_ID_KEYS) or default_contact_id
            raw_ts = _pick(row_map, _CSV_CREATED_AT_KEYS)
            raw_group = _pick(row_map, _CSV_IS_GROUP_KEYS)
            msg_type = _pick(row_map, _CSV_MSG_TYPE_KEYS) or "text"

            is_group = (
                raw_group.lower() in {"1", "true", "yes", "是", "群", "群聊"}
                if raw_group
                else default_is_group
            )
            role = _infer_role(sender_name, raw_role, bot_set)
            results.append(
                ParsedMessage(
                    contact_id=cid,
                    sender_id=sender_id or (sender_name or cid),
                    sender_name=sender_name,
                    role=role,
                    content=content,
                    created_at=_normalize_timestamp(raw_ts) if raw_ts else "",
                    is_group=is_group,
                    msg_type=msg_type,
                )
            )
        return results

    def _parse_json(
        self,
        text: str,
        default_contact_id: str,
        bot_set: set[str],
        default_is_group: bool,
    ) -> list[ParsedMessage]:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON 格式解析失败: {exc}") from exc

        wrapper_cid = default_contact_id
        wrapper_is_group = default_is_group
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict) and isinstance(data.get("messages"), list):
            items = data["messages"]
            if data.get("contact_id"):
                wrapper_cid = str(data["contact_id"]).strip()
            if "is_group" in data:
                wrapper_is_group = bool(data["is_group"])
        else:
            raise ValueError("JSON 必须是消息数组或包含 messages 列表的对象")

        results: list[ParsedMessage] = []
        for obj in items:
            if not isinstance(obj, dict):
                raise ValueError("JSON 消息列表中的每一项必须是对象")

            content = str(
                obj.get("content")
                or obj.get("text")
                or obj.get("message")
                or obj.get("内容")
                or ""
            ).strip()
            if not content:
                continue

            sender_name = str(
                obj.get("sender_name")
                or obj.get("sender")
                or obj.get("name")
                or obj.get("nickname")
                or obj.get("发送人")
                or ""
            ).strip()

            raw_role = str(obj.get("role") or obj.get("角色") or "").strip()
            if not raw_role:
                if obj.get("from_me") is True or obj.get("is_self") is True:
                    raw_role = "assistant"
                elif obj.get("from_me") is False or obj.get("is_self") is False:
                    raw_role = "user"

            role = _infer_role(sender_name, raw_role, bot_set)
            cid = str(obj.get("contact_id") or wrapper_cid).strip() or wrapper_cid
            sender_id = (
                str(obj.get("sender_id") or "").strip() or sender_name or cid
            )
            raw_ts = str(
                obj.get("created_at")
                or obj.get("timestamp")
                or obj.get("time")
                or obj.get("时间")
                or ""
            ).strip()
            is_group = (
                bool(obj["is_group"]) if "is_group" in obj else wrapper_is_group
            )
            msg_type = str(obj.get("msg_type") or "text").strip() or "text"

            results.append(
                ParsedMessage(
                    contact_id=cid,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    role=role,
                    content=content,
                    created_at=_normalize_timestamp(raw_ts) if raw_ts else "",
                    is_group=is_group,
                    msg_type=msg_type,
                )
            )
        return results

    def import_history(
        self,
        account_id: str,
        contact_id: str,
        raw_text: str,
        fmt: str = "auto",
        extract_style_pairs: bool = True,
        is_group: bool = False,
        nickname: str = "",
    ) -> dict[str, Any]:
        """导入聊天记录（审查 #4：整体事务——失败则联系人/消息/话术全部回滚）。

        R4 顺手项：先把文本解析成消息列表（纯内存、可能抛「无法识别的格式」），
        再进事务写库——避免解析失败时白开一个事务、也避免空事务污染 WAL。
        """
        # 预解析要用到账号的机器人名（否则「客服: …」不会被识别成机器人，style_pair 会漏）
        eff_account_id = (account_id or "").strip() or get_default_account_id()
        account = self.db.get_account(eff_account_id)
        bot_names: list[str] = []
        if account is not None:
            bot_names = [account["name"], *account.get("bot_aliases", [])]

        parsed = self.parse(
            raw_text,
            fmt=fmt,
            default_contact_id=contact_id,
            bot_names=bot_names,
            default_is_group=is_group,
        )
        with self.db.transaction():
            return self._import_history_in_tx(
                account_id=account_id,
                contact_id=contact_id,
                raw_text=raw_text,
                fmt=fmt,
                parsed=parsed,
                extract_style_pairs=extract_style_pairs,
                is_group=is_group,
                nickname=nickname,
            )

    def _import_history_in_tx(
        self,
        account_id: str,
        contact_id: str,
        raw_text: str,
        fmt: str = "auto",
        parsed: list[ParsedMessage] | None = None,
        extract_style_pairs: bool = True,
        is_group: bool = False,
        nickname: str = "",
    ) -> dict[str, Any]:
        eff_account_id = (account_id or "").strip() or get_default_account_id()
        acct = self.db.get_account(eff_account_id)
        bot_names: list[str] = []
        if acct is not None:
            bot_names = [acct["name"], *acct.get("bot_aliases", [])]

        if parsed is None:
            parsed = self.parse(
                raw_text,
                fmt=fmt,
                default_contact_id=contact_id or "imported_contact",
                bot_names=bot_names,
                default_is_group=is_group,
            )
        if not parsed:
            raise ValueError("没有解析到任何聊天记录")
        primary_contact_id = contact_id or parsed[0].contact_id

        seen_contacts: dict[str, bool] = {}
        for m in parsed:
            if m.contact_id not in seen_contacts:
                seen_contacts[m.contact_id] = m.is_group

        for cid, cid_is_group in seen_contacts.items():
            existing_contact = self.db.get_contact(eff_account_id, cid)
            if cid == primary_contact_id and nickname.strip():
                eff_nickname: str | None = nickname.strip()
            elif existing_contact is None:
                eff_nickname = cid
            else:
                eff_nickname = None
            self.db.upsert_contact(
                account_id=eff_account_id,
                contact_id=cid,
                nickname=eff_nickname,
                is_group=cid_is_group,
            )

        inserted_messages = 0
        skipped_duplicates = 0
        untimestamped_counts: dict[tuple[str, str, str, str], int] = {}

        for m in parsed:
            if m.created_at:
                ts_key = m.created_at
                store_created_at = m.created_at
            else:
                occ_key = (m.contact_id, m.role, m.sender_name, m.content)
                occ = untimestamped_counts.get(occ_key, 0)
                untimestamped_counts[occ_key] = occ + 1
                ts_key = f"untimestamped#{occ}"
                store_created_at = utc_now_iso()

            dedup_payload = json.dumps(
                [
                    eff_account_id,
                    m.contact_id,
                    m.role,
                    m.sender_name,
                    m.msg_type,
                    m.content,
                    ts_key,
                ],
                ensure_ascii=False,
            )
            dedup_hash = hashlib.sha256(dedup_payload.encode("utf-8")).hexdigest()

            _, inserted = self.db.add_message(
                account_id=eff_account_id,
                contact_id=m.contact_id,
                role=m.role,
                content=m.content,
                sender_id=m.sender_id,
                sender_name=m.sender_name,
                msg_type=m.msg_type,
                source="imported",
                dedup_hash=dedup_hash,
                created_at=store_created_at,
            )
            if inserted:
                inserted_messages += 1
            else:
                skipped_duplicates += 1

        extracted_style_pairs = 0
        if extract_style_pairs:
            grouped: dict[str, list[ParsedMessage]] = {}
            for m in parsed:
                grouped.setdefault(m.contact_id, []).append(m)

            def _is_placeholder(text: str) -> bool:
                s = text.strip()
                return (
                    not s
                    or s.lower() in _PLACEHOLDER_MESSAGES
                    or bool(_PLACEHOLDER_ONLY_RE.match(s))
                )

            for cid, stream in grouped.items():
                user_buf: list[str] = []
                assistant_buf: list[str] = []

                def _flush_pair() -> None:
                    nonlocal extracted_style_pairs
                    q = "\n".join(user_buf).strip()
                    a = "\n".join(assistant_buf).strip()
                    user_buf.clear()
                    assistant_buf.clear()
                    if (
                        len(q) <= 1
                        or len(a) <= 1
                        or _is_placeholder(q)
                        or _is_placeholder(a)
                        or re.sub(r"[\s\W_]+", "", q) == ""
                        or re.sub(r"[\s\W_]+", "", a) == ""
                    ):
                        return
                    res = self.knowledge_provider.add_item(
                        account_id=eff_account_id,
                        item_type="style_pair",
                        title=q,
                        content=a,
                        tags=f"history_import,{cid}",
                        source="history_import",
                    )
                    if res.get("inserted"):
                        extracted_style_pairs += 1

                for m in stream:
                    if m.msg_type != "text" or m.role == "system" or _is_placeholder(m.content):
                        if user_buf and assistant_buf:
                            _flush_pair()
                        else:
                            user_buf.clear()
                            assistant_buf.clear()
                    elif m.role == "user":
                        if assistant_buf:
                            _flush_pair()
                        user_buf.append(m.content.strip())
                    elif m.role == "assistant":
                        if user_buf:
                            assistant_buf.append(m.content.strip())

                if user_buf and assistant_buf:
                    _flush_pair()

        return {
            "inserted_messages": inserted_messages,
            "skipped_duplicates": skipped_duplicates,
            "extracted_style_pairs": extracted_style_pairs,
            "contact_id": primary_contact_id,
        }
