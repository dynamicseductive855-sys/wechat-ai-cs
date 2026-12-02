"""Thread-safe SQLite WAL database layer with strict account_id isolation."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from app.config import DEFAULT_ACCOUNT_ID, get_db_path, get_default_account_id

DEFAULT_BOT_ALIASES: list[str] = ["小助手", "AI客服", "小号"]

DEFAULT_SYSTEM_PROMPT: str = (
    "你是一个专业、友好、高情商的微信智能客服助手。"
    "请结合已知业务知识与历史对话风格，用自然口语化的中文回复客户问题；"
    "不确定时坦诚说明并引导人工或留资跟进，切勿编造虚假承诺。"
)

DEFAULT_RULES: dict[str, Any] = {
    "dm_list_mode": "all",  # "all" | "whitelist" | "blacklist"
    "history_turns": 12,
    "debounce_seconds": 2.0,
    "reply_delay_min_ms": 200,
    "reply_delay_max_ms": 600,
    "contact_cooldown_seconds": 3.0,
    "global_rate_limit_per_min": 30,
    "sensitive_words": ["暴力", "色情", "赌博", "诈骗", "洗钱", "违禁品", "刷单", "外挂"],
    "sensitive_fallback_reply": "抱歉，您咨询的内容涉及敏感或受限信息，我无法为您提供解答，感谢理解。",
    "non_text_fallback_reply": "我已收到您的图片/语音/文件消息，目前我更擅长处理文字问题，麻烦用文字简单描述一下您的需求哦~",
    "p2_group_judge_enabled": True,
    "p2_judge_threshold": 0.65,
    "p2_group_cooldown_seconds": 60.0,
    "auto_learn": False,
    "webhook_secret": "",
    "outbound_webhook_url": "",
}

VALID_DM_LIST_MODES = frozenset({"all", "whitelist", "blacklist"})
VALID_LLM_MODES = frozenset({"mock", "openai"})
VALID_LIST_TYPES = frozenset({"normal", "whitelist", "blacklist"})
VALID_CANDIDATE_STATUSES = frozenset({"pending", "approved", "rejected"})
VALID_ITEM_TYPES = frozenset({"faq", "doc", "style_pair"})


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_sha256(*parts: Any) -> str:
    joined = "\n".join(str(p) for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def mask_api_key(api_key: str) -> str:
    key = (api_key or "").strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return f"{key[:4]}****{key[-4:]}"


def _safe_json_loads(raw: str, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default


def _normalize_account_id(account_id: str | None) -> str:
    cleaned = (account_id or "").strip()
    return cleaned or get_default_account_id()


class Database:
    """Thread-safe SQLite database wrapper using WAL mode and persistent connection."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        target = db_path if db_path is not None else get_db_path()
        self.db_path: str = str(target)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._tx_depth = 0
        self._closed = False
        self._conn = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            timeout=5.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._apply_pragmas()
        self.init_schema()

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def _apply_pragmas(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("Database connection is closed")
            next_depth = self._tx_depth + 1
            sp_name: str | None = None
            started_outer = False
            try:
                if next_depth == 1:
                    if not self._conn.in_transaction:
                        self._conn.execute("BEGIN")
                        started_outer = True
                else:
                    candidate_sp = f"sp_{next_depth}"
                    self._conn.execute(f"SAVEPOINT {candidate_sp}")
                    sp_name = candidate_sp
                self._tx_depth = next_depth
                yield self._conn
                if sp_name is not None:
                    self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                elif started_outer or self._conn.in_transaction:
                    self._conn.commit()
            except BaseException:
                if sp_name is not None:
                    if self._conn.in_transaction:
                        self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                elif next_depth == 1 and self._conn.in_transaction:
                    self._conn.rollback()
                raise
            finally:
                if self._tx_depth >= next_depth:
                    self._tx_depth = next_depth - 1

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                try:
                    if self._conn.in_transaction:
                        self._conn.commit()
                finally:
                    self._conn.close()
                    self._closed = True

    def get_journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def init_schema(self) -> None:
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("Database connection is closed")
            if self._tx_depth > 0:
                raise RuntimeError("init_schema cannot be called inside an active transaction")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    account_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '默认客服小号',
                    bot_aliases_json TEXT NOT NULL DEFAULT '["小助手", "AI客服", "小号"]',
                    system_prompt TEXT NOT NULL DEFAULT '',
                    llm_mode TEXT NOT NULL DEFAULT 'mock',
                    llm_base_url TEXT NOT NULL DEFAULT 'https://api.deepseek.com/v1',
                    llm_model TEXT NOT NULL DEFAULT 'deepseek-chat',
                    llm_api_key TEXT NOT NULL DEFAULT '',
                    llm_temperature REAL NOT NULL DEFAULT 0.6,
                    rules_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS contacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL DEFAULT 'default_bot',
                    contact_id TEXT NOT NULL,
                    nickname TEXT NOT NULL DEFAULT '',
                    is_group INTEGER NOT NULL DEFAULT 0,
                    list_type TEXT NOT NULL DEFAULT 'normal',
                    ai_paused INTEGER NOT NULL DEFAULT 0,
                    summary TEXT NOT NULL DEFAULT '',
                    last_active_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(account_id, contact_id)
                );
                CREATE INDEX IF NOT EXISTS idx_contacts_acct_active
                    ON contacts(account_id, last_active_at DESC);

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL DEFAULT 'default_bot',
                    contact_id TEXT NOT NULL,
                    sender_id TEXT NOT NULL DEFAULT '',
                    sender_name TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL,
                    msg_type TEXT NOT NULL DEFAULT 'text',
                    content TEXT NOT NULL DEFAULT '',
                    media_url TEXT NOT NULL DEFAULT '',
                    is_mentioned INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'realtime',
                    channel TEXT NOT NULL DEFAULT '',
                    external_message_id TEXT NOT NULL DEFAULT '',
                    dedup_hash TEXT NOT NULL DEFAULT '',
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_acct_contact_time
                    ON messages(account_id, contact_id, id ASC);
                CREATE INDEX IF NOT EXISTS idx_messages_dedup
                    ON messages(account_id, contact_id, dedup_hash);
                -- 注意：idx_messages_external 依赖 channel 列，旧库需要先迁移再加索引，
                -- 因此它放在 _ensure_unique_indexes() 里创建，不在本脚本内。

                CREATE TABLE IF NOT EXISTS knowledge_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL DEFAULT 'default_bot',
                    item_type TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'manual',
                    dedup_hash TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_kb_acct_type
                    ON knowledge_items(account_id, item_type);
                CREATE INDEX IF NOT EXISTS idx_kb_dedup
                    ON knowledge_items(account_id, dedup_hash);


                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
                    item_id UNINDEXED,
                    account_id UNINDEXED,
                    item_type UNINDEXED,
                    title_tokens,
                    content_tokens,
                    tags_tokens,
                    tokenize='unicode61'
                );

                CREATE TABLE IF NOT EXISTS learning_candidates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL DEFAULT 'default_bot',
                    contact_id TEXT NOT NULL DEFAULT '',
                    candidate_type TEXT NOT NULL DEFAULT 'style_pair',
                    question TEXT NOT NULL,
                    suggested_answer TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0.7,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_lc_acct_status
                    ON learning_candidates(account_id, status, id DESC);

                CREATE TABLE IF NOT EXISTS usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL DEFAULT 'default_bot',
                    contact_id TEXT NOT NULL DEFAULT '',
                    channel TEXT NOT NULL DEFAULT 'mock',
                    model TEXT NOT NULL DEFAULT '',
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'replied',
                    reason TEXT NOT NULL DEFAULT '',
                    blocked_by_guardrail INTEGER NOT NULL DEFAULT 0,
                    llm_mode TEXT NOT NULL DEFAULT '',
                    fallback_reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_usage_acct_time
                    ON usage_logs(account_id, created_at DESC);
                """
            )
            # 旧库迁移：补 channel / external_message_id 两列（幂等）
            self._migrate_columns()
            # 唯一索引：把「先查后插」的去重从应用层加固到数据库层
            self._ensure_unique_indexes()
            self.ensure_account(get_default_account_id())

    def _migrate_columns(self) -> None:
        """给早期版本建的 messages 表补上 channel / external_message_id 列。

        旧库没有这两列时 `SELECT *` 仍能工作，但幂等写入需要它们；
        SQLite 的 `ADD COLUMN` 是 O(1) 元数据操作，无需重建表。
        """
        columns = self._table_columns("messages")
        if "channel" not in columns:
            self._conn.execute(
                "ALTER TABLE messages ADD COLUMN channel TEXT NOT NULL DEFAULT ''"
            )
        if "external_message_id" not in columns:
            self._conn.execute(
                "ALTER TABLE messages ADD COLUMN external_message_id TEXT NOT NULL DEFAULT ''"
            )
        usage_columns = self._table_columns("usage_logs")
        if "llm_mode" not in usage_columns:
            self._conn.execute(
                "ALTER TABLE usage_logs ADD COLUMN llm_mode TEXT NOT NULL DEFAULT ''"
            )
        if "fallback_reason" not in usage_columns:
            self._conn.execute(
                "ALTER TABLE usage_logs ADD COLUMN fallback_reason TEXT NOT NULL DEFAULT ''"
            )
        self._conn.commit()

    def _table_columns(self, table: str) -> set[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(row["name"]) for row in rows}

    def _ensure_unique_indexes(self) -> None:
        """建立部分唯一索引；若历史数据已有重复，先按「保留最早一条」清重。

        用 partial index（``WHERE ... <> ''``）是因为 mock/导入消息的
        ``external_message_id`` 与某些知识条目的 ``dedup_hash`` 允许为空，
        空值不应互相冲突。
        """
        specs = (
            (
                "uq_messages_external",
                "messages",
                "account_id, channel, external_message_id",
                "external_message_id <> ''",
                "UPDATE messages SET external_message_id = '' WHERE id NOT IN ("
                "  SELECT MIN(id) FROM messages WHERE external_message_id <> ''"
                "  GROUP BY account_id, channel, external_message_id"
                ") AND external_message_id <> ''",
            ),
            (
                "uq_messages_dedup",
                "messages",
                "account_id, contact_id, dedup_hash",
                "dedup_hash <> ''",
                "DELETE FROM messages WHERE dedup_hash <> '' AND id NOT IN ("
                "  SELECT MIN(id) FROM messages WHERE dedup_hash <> ''"
                "  GROUP BY account_id, contact_id, dedup_hash"
                ")",
            ),
            (
                "uq_kb_dedup",
                "knowledge_items",
                "account_id, dedup_hash",
                "dedup_hash <> ''",
                "DELETE FROM knowledge_items WHERE dedup_hash <> '' AND id NOT IN ("
                "  SELECT MIN(id) FROM knowledge_items WHERE dedup_hash <> ''"
                "  GROUP BY account_id, dedup_hash"
                ")",
            ),
        )
        for name, table, columns, where, dedupe_sql in specs:
            sql = (
                f"CREATE UNIQUE INDEX IF NOT EXISTS {name} "
                f"ON {table}({columns}) WHERE {where}"
            )
            try:
                self._conn.execute(sql)
            except sqlite3.IntegrityError:
                # 历史数据里已有重复：先清重再建索引
                self._conn.execute(dedupe_sql)
                self._conn.execute(sql)
            self._conn.commit()

    init_db = init_schema

    # ------------------------------------------------------------------
    # Row normalizers
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_account(row: sqlite3.Row) -> dict[str, Any]:
        aliases = _safe_json_loads(row["bot_aliases_json"], list(DEFAULT_BOT_ALIASES))
        if not isinstance(aliases, list):
            aliases = list(DEFAULT_BOT_ALIASES)
        raw_rules = _safe_json_loads(row["rules_json"], {})
        if not isinstance(raw_rules, dict):
            raw_rules = {}
        merged_rules = {**DEFAULT_RULES, **raw_rules}
        return {
            "account_id": row["account_id"],
            "name": row["name"],
            "bot_aliases": [str(a) for a in aliases],
            "system_prompt": row["system_prompt"],
            "llm_mode": row["llm_mode"],
            "llm_base_url": row["llm_base_url"],
            "llm_model": row["llm_model"],
            "llm_api_key": row["llm_api_key"],
            "llm_temperature": float(row["llm_temperature"]),
            "rules": merged_rules,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_contact(row: sqlite3.Row) -> dict[str, Any]:
        data = {
            "id": row["id"],
            "account_id": row["account_id"],
            "contact_id": row["contact_id"],
            "nickname": row["nickname"],
            "is_group": bool(row["is_group"]),
            "list_type": row["list_type"],
            "ai_paused": bool(row["ai_paused"]),
            "summary": row["summary"],
            "last_active_at": row["last_active_at"],
            "created_at": row["created_at"],
        }
        keys = row.keys()
        if "last_message" in keys:
            data["last_message"] = row["last_message"] or ""
        if "last_message_at" in keys:
            data["last_message_at"] = row["last_message_at"] or ""
        return data

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
        meta = _safe_json_loads(row["meta_json"], {})
        if not isinstance(meta, dict):
            meta = {}
        return {
            "id": row["id"],
            "account_id": row["account_id"],
            "contact_id": row["contact_id"],
            "sender_id": row["sender_id"],
            "sender_name": row["sender_name"],
            "role": row["role"],
            "msg_type": row["msg_type"],
            "content": row["content"],
            "media_url": row["media_url"],
            "is_mentioned": bool(row["is_mentioned"]),
            "source": row["source"],
            "dedup_hash": row["dedup_hash"],
            "meta": meta,
            "created_at": row["created_at"],
        }

    @staticmethod
    def _row_to_knowledge(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "account_id": row["account_id"],
            "item_type": row["item_type"],
            "title": row["title"],
            "content": row["content"],
            "tags": row["tags"],
            "source": row["source"],
            "dedup_hash": row["dedup_hash"],
            "created_at": row["created_at"],
        }

    @staticmethod
    def _row_to_candidate(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "account_id": row["account_id"],
            "contact_id": row["contact_id"],
            "candidate_type": row["candidate_type"],
            "question": row["question"],
            "suggested_answer": row["suggested_answer"],
            "confidence": float(row["confidence"]),
            "status": row["status"],
            "created_at": row["created_at"],
            "reviewed_at": row["reviewed_at"],
        }

    @staticmethod
    def _row_to_usage_log(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "account_id": row["account_id"],
            "contact_id": row["contact_id"],
            "channel": row["channel"],
            "model": row["model"],
            "prompt_tokens": int(row["prompt_tokens"]),
            "completion_tokens": int(row["completion_tokens"]),
            "total_tokens": int(row["total_tokens"]),
            "latency_ms": int(row["latency_ms"]),
            "status": row["status"],
            "reason": row["reason"],
            "blocked_by_guardrail": bool(row["blocked_by_guardrail"]),
            "llm_mode": str(row["llm_mode"] or ""),
            "fallback_reason": str(row["fallback_reason"] or ""),
            "created_at": row["created_at"],
        }

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------
    def ensure_account(self, account_id: str | None = None) -> dict[str, Any]:
        acct_id = _normalize_account_id(account_id)
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO accounts (
                    account_id, name, bot_aliases_json, system_prompt,
                    llm_mode, llm_base_url, llm_model, llm_api_key,
                    llm_temperature, rules_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    acct_id,
                    "默认客服小号",
                    json.dumps(DEFAULT_BOT_ALIASES, ensure_ascii=False),
                    DEFAULT_SYSTEM_PROMPT,
                    "mock",
                    "https://api.deepseek.com/v1",
                    "deepseek-chat",
                    "",
                    0.6,
                    json.dumps(DEFAULT_RULES, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM accounts WHERE account_id = ?",
                (acct_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_account(row)

    def get_account(self, account_id: str | None = None) -> dict[str, Any] | None:
        acct_id = _normalize_account_id(account_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE account_id = ?",
                (acct_id,),
            ).fetchone()
            return self._row_to_account(row) if row is not None else None

    def get_or_create_account(self, account_id: str | None = None) -> dict[str, Any]:
        return self.ensure_account(account_id)

    def update_account_settings(
        self,
        account_id: str,
        *,
        name: str | None = None,
        bot_aliases: list[str] | None = None,
        system_prompt: str | None = None,
        llm_mode: str | None = None,
        llm_base_url: str | None = None,
        llm_model: str | None = None,
        llm_api_key: str | None = None,
        llm_temperature: float | None = None,
        rules: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        current = self.ensure_account(account_id)
        if llm_mode is not None and llm_mode not in VALID_LLM_MODES:
            raise ValueError(f"无效的 llm_mode: {llm_mode}")

        merged_rules = dict(current["rules"])
        if rules is not None:
            # R4 #3：与 API 共用同一套严格校验，避免「脚本直接写库」绕过范围检查
            # （延迟导入：app.core 包会反向依赖 app.db，模块级导入会形成循环）
            from app.core.rules import validate_and_merge_rules

            merged_rules = validate_and_merge_rules(current["rules"], rules, DEFAULT_RULES)

        new_aliases = (
            [str(a).strip() for a in bot_aliases if str(a).strip()]
            if bot_aliases is not None
            else current["bot_aliases"]
        )
        new_api_key = current["llm_api_key"] if llm_api_key is None else llm_api_key
        now = utc_now_iso()

        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE accounts
                SET name = ?,
                    bot_aliases_json = ?,
                    system_prompt = ?,
                    llm_mode = ?,
                    llm_base_url = ?,
                    llm_model = ?,
                    llm_api_key = ?,
                    llm_temperature = ?,
                    rules_json = ?,
                    updated_at = ?
                WHERE account_id = ?
                """,
                (
                    current["name"] if name is None else name,
                    json.dumps(new_aliases, ensure_ascii=False),
                    current["system_prompt"] if system_prompt is None else system_prompt,
                    current["llm_mode"] if llm_mode is None else llm_mode,
                    current["llm_base_url"] if llm_base_url is None else llm_base_url,
                    current["llm_model"] if llm_model is None else llm_model,
                    new_api_key,
                    current["llm_temperature"] if llm_temperature is None else float(llm_temperature),
                    json.dumps(merged_rules, ensure_ascii=False),
                    now,
                    current["account_id"],
                ),
            )
            row = conn.execute(
                "SELECT * FROM accounts WHERE account_id = ?",
                (current["account_id"],),
            ).fetchone()
            assert row is not None
            return self._row_to_account(row)

    # ------------------------------------------------------------------
    # Contacts
    # ------------------------------------------------------------------
    def upsert_contact(
        self,
        account_id: str,
        contact_id: str,
        *,
        nickname: str | None = None,
        is_group: bool | None = None,
        list_type: str | None = None,
        last_active_at: str | None = None,
    ) -> dict[str, Any]:
        if list_type is not None and list_type not in VALID_LIST_TYPES:
            raise ValueError(f"无效的 list_type: {list_type}")

        acct_id = _normalize_account_id(account_id)
        now = last_active_at or utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ?",
                (acct_id, contact_id),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO contacts (
                        account_id, contact_id, nickname, is_group, list_type,
                        ai_paused, summary, last_active_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, 0, '', ?, ?)
                    """,
                    (
                        acct_id,
                        contact_id,
                        (nickname or "").strip(),
                        1 if is_group else 0,
                        list_type or "normal",
                        now,
                        now,
                    ),
                )
            else:
                new_nickname = existing["nickname"]
                if nickname is not None and nickname.strip():
                    new_nickname = nickname.strip()
                new_is_group = existing["is_group"] if is_group is None else (1 if is_group else 0)
                new_list_type = existing["list_type"] if list_type is None else list_type
                conn.execute(
                    """
                    UPDATE contacts
                    SET nickname = ?,
                        is_group = ?,
                        list_type = ?,
                        last_active_at = ?
                    WHERE account_id = ? AND contact_id = ?
                    """,
                    (
                        new_nickname,
                        new_is_group,
                        new_list_type,
                        now,
                        acct_id,
                        contact_id,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ?",
                (acct_id, contact_id),
            ).fetchone()
            assert row is not None
            return self._row_to_contact(row)

    def get_contact(self, account_id: str, contact_id: str) -> dict[str, Any] | None:
        acct_id = _normalize_account_id(account_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ?",
                (acct_id, contact_id),
            ).fetchone()
            return self._row_to_contact(row) if row is not None else None

    def list_contacts(
        self,
        account_id: str,
        *,
        is_group: bool | None = None,
        list_type: str | None = None,
        ai_paused: bool | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        acct_id = _normalize_account_id(account_id)
        clauses = ["c.account_id = ?"]
        params: list[Any] = [acct_id]
        if is_group is not None:
            clauses.append("c.is_group = ?")
            params.append(1 if is_group else 0)
        if list_type is not None:
            clauses.append("c.list_type = ?")
            params.append(list_type)
        if ai_paused is not None:
            clauses.append("c.ai_paused = ?")
            params.append(1 if ai_paused else 0)
        params.append(int(limit))

        sql = f"""
            SELECT c.*,
                (
                    SELECT m.content FROM messages m
                    WHERE m.account_id = c.account_id AND m.contact_id = c.contact_id
                    ORDER BY m.id DESC LIMIT 1
                ) AS last_message,
                (
                    SELECT m.created_at FROM messages m
                    WHERE m.account_id = c.account_id AND m.contact_id = c.contact_id
                    ORDER BY m.id DESC LIMIT 1
                ) AS last_message_at
            FROM contacts c
            WHERE {' AND '.join(clauses)}
            ORDER BY c.last_active_at DESC, c.id DESC
            LIMIT ?
        """
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_contact(r) for r in rows]

    def update_contact_settings(
        self,
        account_id: str,
        contact_id: str,
        *,
        nickname: str | None = None,
        list_type: str | None = None,
        ai_paused: bool | None = None,
        summary: str | None = None,
    ) -> dict[str, Any] | None:
        if list_type is not None and list_type not in VALID_LIST_TYPES:
            raise ValueError(f"无效的 list_type: {list_type}")

        acct_id = _normalize_account_id(account_id)
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ?",
                (acct_id, contact_id),
            ).fetchone()
            if existing is None:
                return None

            new_nickname = existing["nickname"] if nickname is None else nickname
            new_list_type = existing["list_type"] if list_type is None else list_type
            new_paused = existing["ai_paused"] if ai_paused is None else (1 if ai_paused else 0)
            new_summary = existing["summary"] if summary is None else summary

            conn.execute(
                """
                UPDATE contacts
                SET nickname = ?,
                    list_type = ?,
                    ai_paused = ?,
                    summary = ?
                WHERE account_id = ? AND contact_id = ?
                """,
                (
                    new_nickname,
                    new_list_type,
                    new_paused,
                    new_summary,
                    acct_id,
                    contact_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ?",
                (acct_id, contact_id),
            ).fetchone()
            assert row is not None
            return self._row_to_contact(row)

    def update_contact_summary(self, account_id: str, contact_id: str, summary: str) -> bool:
        acct_id = _normalize_account_id(account_id)
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE contacts SET summary = ? WHERE account_id = ? AND contact_id = ?",
                (summary, acct_id, contact_id),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------
    def add_message(
        self,
        account_id: str,
        contact_id: str,
        role: str,
        content: str,
        *,
        sender_id: str = "",
        sender_name: str = "",
        msg_type: str = "text",
        media_url: str = "",
        is_mentioned: bool = False,
        source: str = "realtime",
        channel: str = "",
        external_message_id: str = "",
        dedup_hash: str = "",
        meta: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """写入一条消息；``(row, inserted)``。

        去重是**数据库级**的（审查 #1 / #3）：
        - ``external_message_id`` 非空时按 ``(account_id, channel, external_message_id)``
          的唯一索引幂等（webhook 重投、平台重试都落在这一条上）；
        - 否则按 ``(account_id, contact_id, dedup_hash)`` 的唯一索引幂等（mock / 导入）。
        两个索引都是 partial index，空值互不冲突。
        写入用 ``INSERT OR IGNORE`` + ``rowcount`` 判定，天然避免「先查后插」的竞态。
        """
        acct_id = _normalize_account_id(account_id)
        ts = created_at or utc_now_iso()
        meta_str = json.dumps(meta or {}, ensure_ascii=False)
        with self.transaction() as conn:
            if dedup_hash and not external_message_id:
                existing = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE account_id = ? AND contact_id = ? AND dedup_hash = ?
                    LIMIT 1
                    """,
                    (acct_id, contact_id, dedup_hash),
                ).fetchone()
                if existing is not None:
                    return self._row_to_message(existing), False

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO messages (
                    account_id, contact_id, sender_id, sender_name, role,
                    msg_type, content, media_url, is_mentioned, source,
                    channel, external_message_id, dedup_hash, meta_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    acct_id,
                    contact_id,
                    sender_id,
                    sender_name,
                    role,
                    msg_type,
                    content,
                    media_url,
                    1 if is_mentioned else 0,
                    source,
                    channel,
                    external_message_id,
                    dedup_hash,
                    meta_str,
                    ts,
                ),
            )
            if cur.rowcount == 0:
                # 撞上唯一索引：把已存在的那条返回，inserted=False
                if external_message_id:
                    row = conn.execute(
                        """
                        SELECT * FROM messages
                        WHERE account_id = ? AND channel = ? AND external_message_id = ?
                        LIMIT 1
                        """,
                        (acct_id, channel, external_message_id),
                    ).fetchone()
                elif dedup_hash:
                    row = conn.execute(
                        """
                        SELECT * FROM messages
                        WHERE account_id = ? AND contact_id = ? AND dedup_hash = ?
                        LIMIT 1
                        """,
                        (acct_id, contact_id, dedup_hash),
                    ).fetchone()
                else:  # pragma: no cover - 只有约束冲突才可能到这里
                    row = None
                if row is not None:
                    return self._row_to_message(row), False
            row = conn.execute(
                "SELECT * FROM messages WHERE id = ? AND account_id = ?",
                (cur.lastrowid, acct_id),
            ).fetchone()
            assert row is not None
            return self._row_to_message(row), True

    def get_messages(
        self,
        account_id: str,
        contact_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        acct_id = _normalize_account_id(account_id)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM messages
                    WHERE account_id = ? AND contact_id = ?
                    ORDER BY id DESC
                    LIMIT ? OFFSET ?
                ) sub
                ORDER BY id ASC
                """,
                (acct_id, contact_id, int(limit), int(offset)),
            ).fetchall()
            return [self._row_to_message(r) for r in rows]

    def get_recent_messages(
        self,
        account_id: str,
        contact_id: str,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        return self.get_messages(account_id, contact_id, limit=limit, offset=0)

    def get_last_assistant_message_time(
        self,
        account_id: str,
        contact_id: str,
    ) -> str | None:
        acct_id = _normalize_account_id(account_id)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT created_at FROM messages
                WHERE account_id = ? AND contact_id = ? AND role = 'assistant'
                ORDER BY id DESC
                LIMIT 1
                """,
                (acct_id, contact_id),
            ).fetchone()
            return str(row["created_at"]) if row is not None else None

    # ------------------------------------------------------------------
    # Knowledge Items & FTS5
    # ------------------------------------------------------------------
    def add_knowledge_item(
        self,
        account_id: str,
        item_type: str,
        title: str,
        content: str,
        *,
        tags: str = "",
        source: str = "manual",
        dedup_hash: str = "",
        title_tokens: str = "",
        content_tokens: str = "",
        tags_tokens: str = "",
        created_at: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if item_type not in VALID_ITEM_TYPES:
            raise ValueError(f"无效的 item_type: {item_type}")

        acct_id = _normalize_account_id(account_id)
        norm_title = (title or "").strip()
        norm_content = (content or "").strip()
        norm_tags = (tags or "").strip()
        if not norm_content:
            raise ValueError("知识条目内容不能为空")

        eff_hash = dedup_hash or compute_sha256(
            acct_id, item_type.strip(), norm_title, norm_content
        )
        ts = created_at or utc_now_iso()

        with self.transaction() as conn:
            existing = conn.execute(
                """
                SELECT * FROM knowledge_items
                WHERE account_id = ? AND dedup_hash = ?
                LIMIT 1
                """,
                (acct_id, eff_hash),
            ).fetchone()
            if existing is not None:
                return self._row_to_knowledge(existing), False

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO knowledge_items (
                    account_id, item_type, title, content, tags,
                    source, dedup_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    acct_id,
                    item_type,
                    norm_title,
                    norm_content,
                    norm_tags,
                    source,
                    eff_hash,
                    ts,
                ),
            )
            if cur.rowcount == 0:
                # 撞上 uq_kb_dedup（并发写入的同一知识条目）：返回已存在那条
                row = conn.execute(
                    """
                    SELECT * FROM knowledge_items
                    WHERE account_id = ? AND dedup_hash = ?
                    LIMIT 1
                    """,
                    (acct_id, eff_hash),
                ).fetchone()
                if row is not None:
                    return self._row_to_knowledge(row), False
            item_id = cur.lastrowid
            assert item_id is not None
            if title_tokens or content_tokens or tags_tokens:
                conn.execute(
                    """
                    INSERT INTO knowledge_fts (
                        item_id, account_id, item_type,
                        title_tokens, content_tokens, tags_tokens
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_id,
                        acct_id,
                        item_type,
                        title_tokens,
                        content_tokens,
                        tags_tokens,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM knowledge_items WHERE id = ? AND account_id = ?",
                (item_id, acct_id),
            ).fetchone()
            assert row is not None
            return self._row_to_knowledge(row), True

    def upsert_knowledge_fts(
        self,
        item_id: int,
        account_id: str,
        item_type: str,
        title_tokens: str,
        content_tokens: str,
        tags_tokens: str,
    ) -> None:
        acct_id = _normalize_account_id(account_id)
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM knowledge_fts WHERE item_id = ? AND account_id = ?",
                (item_id, acct_id),
            )
            conn.execute(
                """
                INSERT INTO knowledge_fts (
                    item_id, account_id, item_type,
                    title_tokens, content_tokens, tags_tokens
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    acct_id,
                    item_type,
                    title_tokens,
                    content_tokens,
                    tags_tokens,
                ),
            )

    def get_knowledge_item(self, account_id: str, item_id: int) -> dict[str, Any] | None:
        acct_id = _normalize_account_id(account_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM knowledge_items WHERE id = ? AND account_id = ?",
                (int(item_id), acct_id),
            ).fetchone()
            return self._row_to_knowledge(row) if row is not None else None

    def list_knowledge_items(
        self,
        account_id: str,
        *,
        item_type: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        acct_id = _normalize_account_id(account_id)
        clauses = ["account_id = ?"]
        params: list[Any] = [acct_id]
        if item_type:
            clauses.append("item_type = ?")
            params.append(item_type)
        params.extend([int(limit), int(offset)])
        sql = f"""
            SELECT * FROM knowledge_items
            WHERE {' AND '.join(clauses)}
            ORDER BY id DESC
            LIMIT ? OFFSET ?
        """
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_knowledge(r) for r in rows]

    def delete_knowledge_item(self, account_id: str, item_id: int) -> bool:
        acct_id = _normalize_account_id(account_id)
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM knowledge_items WHERE id = ? AND account_id = ?",
                (int(item_id), acct_id),
            )
            if cur.rowcount == 0:
                return False
            conn.execute(
                "DELETE FROM knowledge_fts WHERE item_id = ? AND account_id = ?",
                (int(item_id), acct_id),
            )
            return True

    def search_knowledge_fts(
        self,
        account_id: str,
        match_expr: str,
        *,
        item_types: Sequence[str] | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        if not match_expr or limit <= 0:
            return []
        acct_id = _normalize_account_id(account_id)
        clauses = [
            "knowledge_fts MATCH ?",
            "knowledge_fts.account_id = ?",
            "ki.account_id = ?",
        ]
        params: list[Any] = [match_expr, acct_id, acct_id]
        if item_types:
            types_list = [t for t in item_types if t in VALID_ITEM_TYPES]
            if not types_list:
                return []
            placeholders = ", ".join("?" for _ in types_list)
            clauses.append(f"ki.item_type IN ({placeholders})")
            params.extend(types_list)
        params.append(int(limit))

        sql = f"""
            SELECT ki.id, ki.account_id, ki.item_type, ki.title, ki.content,
                   ki.tags, ki.source, ki.dedup_hash, ki.created_at,
                   bm25(knowledge_fts, 0.0, 0.0, 0.0, 2.0, 1.0, 1.5) AS raw_bm25
            FROM knowledge_fts
            JOIN knowledge_items ki ON ki.id = knowledge_fts.item_id
            WHERE {' AND '.join(clauses)}
            ORDER BY raw_bm25 ASC, ki.id DESC
            LIMIT ?
        """
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = self._row_to_knowledge(row)
                item["score"] = round(max(0.0, -float(row["raw_bm25"])), 4)
                item["match_type"] = "fts5"
                results.append(item)
            return results

    def search_knowledge_like(
        self,
        account_id: str,
        terms: Sequence[str],
        *,
        item_types: Sequence[str] | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        clean_terms = [t.replace("\x00", "").strip() for t in terms if t]
        clean_terms = [t for t in clean_terms if t]
        if not clean_terms or limit <= 0:
            return []

        acct_id = _normalize_account_id(account_id)
        clauses = ["account_id = ?"]
        params: list[Any] = [acct_id]
        if item_types:
            types_list = [t for t in item_types if t in VALID_ITEM_TYPES]
            if not types_list:
                return []
            placeholders = ", ".join("?" for _ in types_list)
            clauses.append(f"item_type IN ({placeholders})")
            params.extend(types_list)

        term_clauses: list[str] = []
        for term in clean_terms:
            escaped = (
                term.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )
            pat = f"%{escaped}%"
            term_clauses.append(
                "(title LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')"
            )
            params.extend([pat, pat, pat])

        clauses.append(f"({' OR '.join(term_clauses)})")
        params.append(int(limit))

        sql = f"""
            SELECT * FROM knowledge_items
            WHERE {' AND '.join(clauses)}
            ORDER BY id DESC
            LIMIT ?
        """
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                item = self._row_to_knowledge(row)
                item["score"] = 0.1
                item["match_type"] = "like"
                results.append(item)
            return results

    # ------------------------------------------------------------------
    # Learning Candidates
    # ------------------------------------------------------------------
    def add_learning_candidate(
        self,
        account_id: str,
        contact_id: str,
        question: str,
        suggested_answer: str,
        *,
        candidate_type: str = "style_pair",
        confidence: float = 0.7,
        status: str = "pending",
    ) -> dict[str, Any]:
        if status not in VALID_CANDIDATE_STATUSES:
            raise ValueError(f"无效的 candidate status: {status}")
        acct_id = _normalize_account_id(account_id)
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO learning_candidates (
                    account_id, contact_id, candidate_type, question,
                    suggested_answer, confidence, status, created_at, reviewed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '')
                """,
                (
                    acct_id,
                    contact_id,
                    candidate_type,
                    question,
                    suggested_answer,
                    float(confidence),
                    status,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM learning_candidates WHERE id = ? AND account_id = ?",
                (cur.lastrowid, acct_id),
            ).fetchone()
            assert row is not None
            return self._row_to_candidate(row)

    def get_learning_candidate(
        self,
        account_id: str,
        candidate_id: int,
    ) -> dict[str, Any] | None:
        acct_id = _normalize_account_id(account_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM learning_candidates WHERE id = ? AND account_id = ?",
                (int(candidate_id), acct_id),
            ).fetchone()
            return self._row_to_candidate(row) if row is not None else None

    def list_learning_candidates(
        self,
        account_id: str,
        *,
        status: str | None = "pending",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        acct_id = _normalize_account_id(account_id)
        clauses = ["account_id = ?"]
        params: list[Any] = [acct_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        params.append(int(limit))
        sql = f"""
            SELECT * FROM learning_candidates
            WHERE {' AND '.join(clauses)}
            ORDER BY id DESC
            LIMIT ?
        """
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_candidate(r) for r in rows]

    def update_learning_candidate_status(
        self,
        account_id: str,
        candidate_id: int,
        status: str,
    ) -> dict[str, Any] | None:
        if status not in VALID_CANDIDATE_STATUSES:
            raise ValueError(f"无效的 candidate status: {status}")
        acct_id = _normalize_account_id(account_id)
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE learning_candidates
                SET status = ?, reviewed_at = ?
                WHERE id = ? AND account_id = ?
                """,
                (status, now, int(candidate_id), acct_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM learning_candidates WHERE id = ? AND account_id = ?",
                (int(candidate_id), acct_id),
            ).fetchone()
            assert row is not None
            return self._row_to_candidate(row)

    # ------------------------------------------------------------------
    # Usage Logs & Stats
    # ------------------------------------------------------------------
    def add_usage_log(
        self,
        account_id: str,
        *,
        contact_id: str = "",
        channel: str = "mock",
        model: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_ms: int = 0,
        status: str = "replied",
        reason: str = "",
        blocked_by_guardrail: bool = False,
        llm_mode: str = "",
        fallback_reason: str = "",
    ) -> dict[str, Any]:
        acct_id = _normalize_account_id(account_id)
        now = utc_now_iso()
        eff_total = total_tokens or (int(prompt_tokens) + int(completion_tokens))
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO usage_logs (
                    account_id, contact_id, channel, model,
                    prompt_tokens, completion_tokens, total_tokens,
                    latency_ms, status, reason, blocked_by_guardrail,
                    llm_mode, fallback_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    acct_id,
                    contact_id,
                    channel,
                    model,
                    int(prompt_tokens),
                    int(completion_tokens),
                    int(eff_total),
                    int(latency_ms),
                    status,
                    reason,
                    1 if blocked_by_guardrail else 0,
                    str(llm_mode or "")[:20],
                    str(fallback_reason or "")[:120],
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM usage_logs WHERE id = ? AND account_id = ?",
                (cur.lastrowid, acct_id),
            ).fetchone()
            assert row is not None
            return self._row_to_usage_log(row)

    def clear_mock_usage_logs(
        self,
        account_id: str,
        channel: str = "mock",
    ) -> int:
        """清空指定账号在某个通道下的用量日志（默认 ``mock`` 试跑），返回删除行数。

        只删 ``usage_logs``，不动聊天记录与知识库——控制台里说的「试跑数据」
        指的就是这些模拟发送留下的统计行；真实 webhook 通道的记录不受影响。
        """
        acct_id = _normalize_account_id(account_id)
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM usage_logs WHERE account_id = ? AND channel = ?",
                (acct_id, str(channel or "mock")),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def get_usage_stats(
        self,
        account_id: str,
        *,
        recent_limit: int = 50,
    ) -> dict[str, Any]:
        acct_id = _normalize_account_id(account_id)
        with self._lock:
            agg = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total_messages,
                    COALESCE(SUM(CASE WHEN status IN ('replied', 'fallback') THEN 1 ELSE 0 END), 0) AS total_replies,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                    COALESCE(SUM(blocked_by_guardrail), 0) AS blocked_count,
                    COALESCE(SUM(CASE WHEN status = 'suppressed' THEN 1 ELSE 0 END), 0) AS suppressed_count
                FROM usage_logs
                WHERE account_id = ?
                """,
                (acct_id,),
            ).fetchone()
            assert agg is not None
            total_messages = int(agg["total_messages"] or 0)
            total_replies = int(agg["total_replies"] or 0)
            reply_rate = (
                round(total_replies / total_messages, 4)
                if total_messages > 0
                else 0.0
            )
            recent_rows = self._conn.execute(
                """
                SELECT * FROM usage_logs
                WHERE account_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (acct_id, int(recent_limit)),
            ).fetchall()
            return {
                "total_messages": total_messages,
                "total_replies": total_replies,
                "reply_rate": reply_rate,
                "total_tokens": int(agg["total_tokens"] or 0),
                "avg_latency_ms": round(float(agg["avg_latency_ms"] or 0.0), 2),
                "blocked_count": int(agg["blocked_count"] or 0),
                "suppressed_count": int(agg["suppressed_count"] or 0),
                "recent_logs": [self._row_to_usage_log(r) for r in recent_rows],
            }
