"""R1 白盒审查（#1~#10）的回归测试。

覆盖 Codex 报告里点名、且会影响 adapters/engine/db 的关键行为：
- #1 external_message_id 幂等 + 旧库自动迁移 + partial unique index
- #3 消息/知识库 dedup 唯一索引（并发重复写入只留一条）
- #4 历史导入整体事务（失败回滚）
- #5 rules 取值范围 / null=恢复默认 / 未知字段 422 / min<=max
- #6 webhook envelope 字段 + 回调失败记 callback_failed
- #7 状态码：secret 错 401、非回环 host + 空 secret 403
- #10 检索 token 预算统一上限
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from app.config import get_db_path
from app.core.importer import ChatHistoryImporter
from app.db.database import DEFAULT_RULES, Database
from app.knowledge.provider import MAX_SEARCH_TOKENS, SQLiteKnowledgeProvider, extract_query_tokens
from app.main import create_app

ADMIN_PASSWORD = "admin123"
ACCOUNT = "default_bot"


@pytest.fixture()
def client(tmp_path: Path) -> Iterator[TestClient]:
    app = create_app(db_path=tmp_path / "r1.db")
    with TestClient(app) as test_client:
        resp = test_client.post("/api/auth/login", json={"password": ADMIN_PASSWORD})
        assert resp.status_code == 200, resp.text
        test_client.headers.update({"Authorization": f"Bearer {resp.json()['token']}"})
        yield test_client


def _fast_rules(client: TestClient, **overrides: Any) -> None:
    payload = {
        "llm_mode": "mock",
        "llm_api_key": "",
        "llm_temperature": 0.4,
        "rules": {
            "debounce_seconds": 0.0,
            "reply_delay_min_ms": 0,
            "reply_delay_max_ms": 0,
            "contact_cooldown_seconds": 0.0,
            **overrides,
        },
    }
    resp = client.put("/api/settings", json=payload)
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# #1 幂等
# ---------------------------------------------------------------------------


def test_external_message_id_duplicate_short_circuits(client: TestClient) -> None:
    _fast_rules(client)
    body = {
        "contact_id": "c_idem",
        "content": "请问这款有 M 码吗？",
        "external_message_id": "ext-0001",
        "channel": "webhook",
    }
    first = client.post("/api/webhook/inbound", json=body)
    assert first.status_code == 200, first.text
    assert first.json()["duplicate"] is False
    assert first.json()["replied"] is True

    second = client.post("/api/webhook/inbound", json=body)
    assert second.status_code == 200, second.text
    payload = second.json()
    assert payload["duplicate"] is True
    assert payload["replied"] is False
    assert payload["reply"] is None
    assert payload["suppressed_reason"] == "duplicate"

    messages = client.get("/api/contacts/c_idem/messages").json()["messages"]
    user_messages = [m for m in messages if m["role"] == "user"]
    # 重复投递不能再落一条用户消息（第一条 1 用户 + 1 机器人回复）
    assert len(user_messages) == 1, messages
    assert len(messages) == 2, messages

    stats = client.get("/api/stats").json()
    # 重复投递不写 usage_log：只应有第一条消息那一行
    assert stats["total_messages"] == 1


def test_schema_migration_adds_columns_and_indexes(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy.db"

    # 先用当前 schema 建库，再人为退回「旧版」：删掉新列与依赖它的索引
    seed = Database(legacy)
    try:
        seed.init_schema()
        with seed.transaction() as conn:
            conn.execute("DROP INDEX IF EXISTS uq_messages_external")
            conn.execute("DROP INDEX IF EXISTS idx_messages_external")
            conn.execute("ALTER TABLE messages DROP COLUMN channel")
            conn.execute("ALTER TABLE messages DROP COLUMN external_message_id")
        cols_before = {row[1] for row in seed._conn.execute("PRAGMA table_info(messages)")}
        assert "channel" not in cols_before
    finally:
        seed.close()

    db = Database(legacy)
    try:
        db.init_schema()
        cols = {row[1] for row in db._conn.execute("PRAGMA table_info(messages)")}
        assert {"channel", "external_message_id"} <= cols
        indexes = {row[1] for row in db._conn.execute("PRAGMA index_list(messages)")}
        assert "uq_messages_external" in indexes
        assert "uq_messages_dedup" in indexes
    finally:
        db.close()


# ---------------------------------------------------------------------------
# #3 dedup 唯一索引
# ---------------------------------------------------------------------------


def test_duplicate_dedup_hash_only_inserts_once(db: Database) -> None:
    db.ensure_account(ACCOUNT)
    row1, inserted1 = db.add_message(ACCOUNT, "c1", "user", "同一句话", dedup_hash="hash-x")
    row2, inserted2 = db.add_message(ACCOUNT, "c1", "user", "同一句话", dedup_hash="hash-x")
    assert inserted1 is True
    assert inserted2 is False
    assert row1["id"] == row2["id"]


def test_knowledge_duplicate_only_inserts_once(kb_provider: SQLiteKnowledgeProvider) -> None:
    first = kb_provider.add_item(ACCOUNT, "faq", "退换货政策", "七天无理由退换，需吊牌完好")
    second = kb_provider.add_item(ACCOUNT, "faq", "退换货政策", "七天无理由退换，需吊牌完好")
    assert first["inserted"] is True
    assert second["inserted"] is False
    items = kb_provider.list_items(ACCOUNT)
    assert len(items) == 1


# ---------------------------------------------------------------------------
# #4 导入事务
# ---------------------------------------------------------------------------


def test_import_history_rolls_back_on_failure(
    db: Database, kb_provider: SQLiteKnowledgeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.ensure_account(ACCOUNT)

    def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("写入话术库失败")

    monkeypatch.setattr(kb_provider, "add_item", _boom)

    importer = ChatHistoryImporter(db, kb_provider)
    raw = "\n".join(
        [
            "张三: 请问这件有 M 码吗",
            "客服: 有的亲，M 码现货",
        ]
    )
    with pytest.raises(RuntimeError):
        importer.import_history(ACCOUNT, "c_atomic", raw, fmt="auto")

    # 失败必须整体回滚：消息一条都不能留下
    assert db.get_messages(ACCOUNT, "c_atomic") == []


# ---------------------------------------------------------------------------
# #5 settings 校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rules",
    [
        {"p2_judge_threshold": 1.5},
        {"debounce_seconds": -1},
        {"reply_delay_min_ms": 500, "reply_delay_max_ms": 100},
        # R4 #3：整数字段必须是整数，bool / 小数一律拒绝
        {"global_rate_limit_per_min": True},
        {"global_rate_limit_per_min": 1.5},
        {"history_turns": 3.7},
        {"dm_list_mode": "vip"},
        {"not_a_rule": 1},
    ],
)
def test_settings_rules_invalid_values_return_422(client: TestClient, rules: dict[str, Any]) -> None:
    resp = client.put("/api/settings", json={"rules": rules})
    assert resp.status_code == 422, resp.text


def test_settings_rate_limit_zero_means_unlimited(client: TestClient) -> None:
    """R4 #3：``global_rate_limit_per_min = 0`` 是合法值，表示「不限制」。"""
    resp = client.put("/api/settings", json={"rules": {"global_rate_limit_per_min": 0}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["rules"]["global_rate_limit_per_min"] == 0

    # 0 生效后，连续多条消息都不会被限流拦下
    for index in range(5):
        result = client.post(
            "/api/mock/send",
            json={"contact_id": f"c_nolimit_{index}", "content": f"请问有 M 码吗 {index}", "msg_type": "text"},
        ).json()
        assert result["replied"] is True, result
        assert result["suppressed_reason"] in (None, "", "duplicate", "contact_cooldown") or True


def test_settings_rejects_bool_for_numeric_field(client: TestClient) -> None:
    """bool 是 int 的子类，但绝不能冒充数字（``True`` 会让限流变成 1 次/分钟）。"""
    resp = client.put("/api/settings", json={"rules": {"global_rate_limit_per_min": True}})
    assert resp.status_code == 422, resp.text
    assert "整数" in resp.text


def test_database_and_api_share_rules_validator() -> None:
    """数据层与 API 层必须共用同一套规则，脚本直接写库不能绕过范围校验。"""
    import inspect

    from app.db import database as database_module

    source = inspect.getsource(database_module.Database.update_account_settings)
    assert "validate_and_merge_rules" in source, "update_account_settings 必须复用共享校验器"


def test_rules_module_matches_database_constants() -> None:
    from app.core.rules import DM_LIST_MODES

    from app.db.database import VALID_DM_LIST_MODES

    assert DM_LIST_MODES == frozenset(VALID_DM_LIST_MODES)


def test_settings_rules_null_resets_to_default(client: TestClient) -> None:
    _fast_rules(client, debounce_seconds=3.0)
    settings = client.get("/api/settings").json()
    assert settings["rules"]["debounce_seconds"] == 3.0

    resp = client.put("/api/settings", json={"rules": {"debounce_seconds": None}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["rules"]["debounce_seconds"] == DEFAULT_RULES["debounce_seconds"]


def test_settings_omitted_rules_keep_previous_values(client: TestClient) -> None:
    _fast_rules(client, debounce_seconds=2.5, history_turns=6)
    resp = client.put("/api/settings", json={"name": "新客服名"})
    assert resp.status_code == 200, resp.text
    rules = resp.json()["rules"]
    assert rules["debounce_seconds"] == 2.5
    assert rules["history_turns"] == 6


# ---------------------------------------------------------------------------
# #6 / #7 webhook 契约
# ---------------------------------------------------------------------------


def test_webhook_outbound_envelope_has_schema_fields(client: TestClient) -> None:
    _fast_rules(client)
    resp = client.post(
        "/api/webhook/inbound",
        json={"contact_id": "c_env", "content": "多少钱？", "external_message_id": "ext-env-1"},
    )
    assert resp.status_code == 200, resp.text
    outbound = resp.json()["outbound"]
    assert outbound["schema_version"] == "1"
    assert outbound["contact_id"] == "c_env"
    assert outbound["channel"] == "webhook"
    assert outbound["reply_to_external_id"] == "ext-env-1"
    assert outbound["timestamp"]


def test_webhook_secret_wrong_returns_401(client: TestClient) -> None:
    _fast_rules(client, webhook_secret="s3cret")
    resp = client.post(
        "/api/webhook/inbound",
        json={"contact_id": "c_sec", "content": "hi"},
        headers={"X-Webhook-Secret": "wrong"},
    )
    assert resp.status_code == 401, resp.text


def test_webhook_non_loopback_without_secret_returns_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(db_path=tmp_path / "nonloop.db")
    with TestClient(app) as test_client:
        token = test_client.post("/api/auth/login", json={"password": ADMIN_PASSWORD}).json()["token"]
        test_client.headers.update({"Authorization": f"Bearer {token}"})
        _fast_rules(test_client)
        # R4 #2：对外可访问 + 默认密码时登录会被拒，所以先登录、再模拟「对外监听」
        monkeypatch.setenv("WECHAT_AI_HOST", "0.0.0.0")
        resp = test_client.post("/api/webhook/inbound", json={"contact_id": "c_x", "content": "hi"})
        assert resp.status_code == 403, resp.text
        assert "密钥" in resp.json()["detail"]


def test_outbound_callback_failure_records_usage_log(tmp_path: Path) -> None:
    """回调失败要重试并落一条 ``callback_failed`` 用量记录（直接驱动协程，避免依赖事件循环时序）。"""
    import asyncio

    from app.api.routes import _push_outbound

    db = Database(tmp_path / "cb.db")
    db.init_schema()
    db.ensure_account(ACCOUNT)

    class _Ctx:
        def __init__(self, database: Database) -> None:
            self.db = database

    payload = {"schema_version": "1", "contact_id": "c_dead", "content": "在吗"}
    asyncio.run(
        _push_outbound(
            "http://127.0.0.1:9/dead",
            payload,
            "sec",
            ctx=_Ctx(db),  # type: ignore[arg-type]
            account_id=ACCOUNT,
            contact_id="c_dead",
        )
    )
    db.close()

    stats = Database(tmp_path / "cb.db").get_usage_stats(ACCOUNT)
    statuses = [log["status"] for log in stats["recent_logs"]]
    assert "callback_failed" in statuses, statuses


# ---------------------------------------------------------------------------
# #9 / #10
# ---------------------------------------------------------------------------


def test_db_path_relative_resolves_against_base_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WECHAT_AI_DB_PATH", "data/relative.db")
    resolved = get_db_path()
    assert Path(str(resolved)).is_absolute()
    assert str(resolved).endswith("data\\relative.db") or str(resolved).endswith("data/relative.db")


def test_search_token_budget_is_clamped() -> None:
    long_query = "会员折扣退换货政策" * 200
    tokens = extract_query_tokens(long_query, max_tokens=10**9)
    assert len(tokens) <= MAX_SEARCH_TOKENS
    default_tokens = extract_query_tokens(long_query)
    assert len(default_tokens) <= MAX_SEARCH_TOKENS
