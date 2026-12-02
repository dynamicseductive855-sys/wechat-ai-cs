"""R4（Codex 后端终审复检）回归测试。

覆盖：#1 webhook 三处回环检查、#2 登录失败限流与默认密码保护、
#3 共用严格 rules 校验、#4 后台任务托管与关闭顺序、#5 联系人锁回收、
#6 webhook 非法字段 422，以及三条顺手项（importer 预解析、回调日志脱敏、LLM 日志 status_code）。
"""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.base import InboundMessage
from app.api import routes as routes_module
from app.core.engine import CustomerServiceEngine
from app.core.learner import SelfLearner
from app.core.llm_client import LLMCallError, OpenAICompatibleClient, classify_llm_error
from app.db.database import DEFAULT_RULES, Database
from app.knowledge.provider import SQLiteKnowledgeProvider
from app.main import create_app

ADMIN_PASSWORD = "admin123"
ACCOUNT = "default_bot"


def _login(client: TestClient) -> None:
    resp = client.post("/api/auth/login", json={"password": ADMIN_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.headers.update({"Authorization": f"Bearer {resp.json()['token']}"})


@pytest.fixture(autouse=True)
def _reset_login_failures() -> Iterator[None]:
    """登录失败计数是模块级的（按来源 IP），用例之间必须清空，否则互相污染。"""
    routes_module._login_failures.clear()
    yield
    routes_module._login_failures.clear()


@pytest.fixture()
def client() -> Iterator[TestClient]:
    app = create_app(db_path=":memory:")
    with TestClient(app) as test_client:
        _login(test_client)
        yield test_client


# ---------------------------------------------------------------- #1 三处回环检查


def test_webhook_403_when_peer_is_public() -> None:
    """TCP 来源是公网地址且没配密钥 → 403（不能只看绑定地址）。"""
    app = create_app(db_path=":memory:")
    with TestClient(app, client=("8.8.8.8", 51234)) as probe:
        resp = probe.post("/api/webhook/inbound", json={"contact_id": "c_peer", "content": "hi"})
    assert resp.status_code == 403, resp.text
    assert "对外可访问" in resp.json()["detail"]


def test_webhook_403_when_host_header_is_public() -> None:
    """来源是本机、但 Host 头是公网域名（反代场景）→ 同样 403。"""
    app = create_app(db_path=":memory:")
    with TestClient(app) as probe:
        resp = probe.post(
            "/api/webhook/inbound",
            json={"contact_id": "c_host", "content": "hi"},
            headers={"Host": "bot.example.com:8000"},
        )
    assert resp.status_code == 403, resp.text
    assert "Host 头" in resp.json()["detail"]


def test_webhook_allows_loopback_request(client: TestClient) -> None:
    resp = client.post("/api/webhook/inbound", json={"contact_id": "c_local", "content": "请问有货吗"})
    assert resp.status_code == 200, resp.text


def test_webhook_secret_bypasses_exposure_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """配了密钥后，即使来源看起来是公网也放行（由密钥把关）。"""
    monkeypatch.setenv("WECHAT_AI_ADMIN_PASSWORD", "r4-pass")
    app = create_app(db_path=":memory:")
    with TestClient(app, client=("8.8.8.8", 51234)) as probe:
        token = probe.post("/api/auth/login", json={"password": "r4-pass"}).json()["token"]
        probe.headers.update({"Authorization": f"Bearer {token}"})
        rules = dict(probe.get("/api/settings").json()["rules"])
        rules["webhook_secret"] = "sec_r4"
        assert probe.put("/api/settings", json={"rules": {"webhook_secret": "sec_r4"}}).status_code == 200
        resp = probe.post(
            "/api/webhook/inbound",
            json={"contact_id": "c_sec", "content": "请问怎么退换"},
            headers={"X-Webhook-Secret": "sec_r4"},
        )
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------- #2 登录加固


def test_login_rate_limited_after_repeated_failures() -> None:
    app = create_app(db_path=":memory:")
    with TestClient(app) as probe:
        for _ in range(routes_module.LOGIN_MAX_FAILURES):
            assert probe.post("/api/auth/login", json={"password": "nope"}).status_code == 401
        blocked = probe.post("/api/auth/login", json={"password": "nope"})
        assert blocked.status_code == 429, blocked.text
        assert "次数过多" in blocked.json()["detail"]
        # 正确密码在封禁窗口内同样被拒（防爆破优先）
        assert probe.post("/api/auth/login", json={"password": ADMIN_PASSWORD}).status_code == 429


def test_login_rejects_default_password_when_exposed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WECHAT_AI_HOST", "0.0.0.0")
    monkeypatch.delenv("WECHAT_AI_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    app = create_app(db_path=":memory:")
    with TestClient(app, client=("203.0.113.7", 40000)) as probe:
        resp = probe.post("/api/auth/login", json={"password": ADMIN_PASSWORD})
    assert resp.status_code == 403, resp.text
    assert "默认管理员密码" in resp.json()["detail"]


def test_login_allows_custom_password_when_exposed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WECHAT_AI_HOST", "0.0.0.0")
    monkeypatch.setenv("WECHAT_AI_ADMIN_PASSWORD", "s3cret-pass")
    app = create_app(db_path=":memory:")
    with TestClient(app, client=("203.0.113.7", 40000)) as probe:
        resp = probe.post("/api/auth/login", json={"password": "s3cret-pass"})
    assert resp.status_code == 200, resp.text


def test_startup_warns_when_exposed_with_default_password(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("WECHAT_AI_HOST", "0.0.0.0")
    monkeypatch.delenv("WECHAT_AI_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    with caplog.at_level("WARNING"):
        create_app(db_path=":memory:")
    assert "安全告警" in caplog.text
    assert "admin123" in caplog.text


# ---------------------------------------------------------------- #3 共用 rules 校验


def test_database_rejects_invalid_rules_like_api(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "r4.db"))
    db.init_schema()
    db.ensure_account(ACCOUNT)
    with pytest.raises(ValueError):
        db.update_account_settings(ACCOUNT, rules={"global_rate_limit_per_min": True})
    with pytest.raises(ValueError):
        db.update_account_settings(ACCOUNT, rules={"history_turns": 1.5})
    with pytest.raises(ValueError):
        db.update_account_settings(ACCOUNT, rules={"not_a_rule": 1})
    # 合法值生效：0 = 不限制
    db.update_account_settings(ACCOUNT, rules={"global_rate_limit_per_min": 0})
    assert db.get_account(ACCOUNT)["rules"]["global_rate_limit_per_min"] == 0


def test_rules_validator_rejects_bool_even_though_bool_is_int() -> None:
    from app.core.rules import validate_and_merge_rules

    with pytest.raises(ValueError):
        validate_and_merge_rules({}, {"history_turns": True}, DEFAULT_RULES)
    merged = validate_and_merge_rules({}, {"history_turns": 20.0}, DEFAULT_RULES)
    assert merged["history_turns"] == 20
    assert isinstance(merged["history_turns"], int)


# ---------------------------------------------------------------- #4 后台任务与关闭顺序


def test_outbound_task_is_tracked_in_app_state() -> None:
    app = create_app(db_path=":memory:")
    with TestClient(app) as probe:
        _login(probe)
        settings = probe.get("/api/settings").json()["rules"]
        assert probe.put(
            "/api/settings", json={"rules": {"webhook_secret": "s", "outbound_webhook_url": "http://127.0.0.1:9/cb"}}
        ).status_code == 200
        resp = probe.post(
            "/api/webhook/inbound",
            json={"contact_id": "c_bg", "content": "请问这款多少钱"},
            headers={"X-Webhook-Secret": "s"},
        )
        assert resp.status_code == 200, resp.text
        assert getattr(app.state, "bg_tasks", None) is not None, "回调任务必须挂到 app.state.bg_tasks"
    # 退出 with 会触发 shutdown：任务集合被清空、引擎 flush 任务被取消
    assert not getattr(app.state, "bg_tasks", set())


def test_engine_aclose_clears_pending_and_tasks(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "close.db"))
    db.init_schema()
    db.ensure_account(ACCOUNT)
    provider = SQLiteKnowledgeProvider(db)
    engine = CustomerServiceEngine(db, provider, learner=SelfLearner(db, provider))

    async def scenario() -> None:
        rules = dict(db.get_account(ACCOUNT)["rules"])
        rules["debounce_seconds"] = 0.4
        db.update_account_settings(ACCOUNT, rules=rules)
        msg = InboundMessage(account_id=ACCOUNT, channel="mock", contact_id="c_close", content="请问有货吗")
        task = asyncio.create_task(engine.handle(msg))
        await asyncio.sleep(0.05)
        assert engine._flush_tasks, "应该有一个正在等待去抖窗口的 flush 任务"
        await engine.aclose()
        assert not engine._flush_tasks
        assert not engine._pending
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_shutdown_order_calls_engine_before_db_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """shutdown 里必须先 aclose 引擎、再关数据库（否则回调会打到已关闭连接上）。"""
    calls: list[str] = []
    original_aclose = CustomerServiceEngine.aclose
    original_close = Database.close

    async def fake_aclose(self: CustomerServiceEngine) -> None:
        calls.append("engine")
        await original_aclose(self)

    def fake_close(self: Database) -> None:
        calls.append("db")
        original_close(self)

    monkeypatch.setattr(CustomerServiceEngine, "aclose", fake_aclose)
    monkeypatch.setattr(Database, "close", fake_close)
    app = create_app(db_path=":memory:")
    with TestClient(app):
        handlers = list(app.router.on_shutdown)
        assert handlers, "create_app 必须注册 shutdown 处理"
        asyncio.run(handlers[0]())
        assert calls[:2] == ["engine", "db"], calls


# ---------------------------------------------------------------- #5 锁回收


def test_contact_locks_are_reclaimed_after_use(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "lock.db"))
    db.init_schema()
    db.ensure_account(ACCOUNT)
    provider = SQLiteKnowledgeProvider(db)
    engine = CustomerServiceEngine(db, provider, learner=SelfLearner(db, provider))

    async def scenario() -> None:
        rules = dict(db.get_account(ACCOUNT)["rules"])
        rules.update({"debounce_seconds": 0.0, "contact_cooldown_seconds": 0.0, "reply_delay_min_ms": 0, "reply_delay_max_ms": 0})
        db.update_account_settings(ACCOUNT, rules=rules)
        await engine.handle(
            InboundMessage(account_id=ACCOUNT, channel="mock", contact_id="c_lock", content="请问有 M 码吗")
        )
        assert engine._contact_locks == {}, "处理完必须回收锁"
        assert engine._contact_lock_refs == {}

    asyncio.run(scenario())

    source = inspect.getsource(CustomerServiceEngine._process)
    assert 'getattr(lock, "_waiters"' not in source, "不能依赖 asyncio.Lock 的私有 _waiters"
    assert "lock._waiters" not in source


# ---------------------------------------------------------------- #6 webhook 422


def test_webhook_invalid_payload_returns_422(client: TestClient) -> None:
    resp = client.post("/api/webhook/inbound", json={"contact_id": "", "content": "hi"})
    assert resp.status_code == 422, resp.text
    assert "格式不合法" in resp.json()["detail"]


# ---------------------------------------------------------------- 顺手项


def test_importer_parses_before_transaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """解析失败不应该开事务（纯内存错误不该进 DB 层）。"""
    from app.core.importer import ChatHistoryImporter

    db = Database(str(tmp_path / "imp.db"))
    db.init_schema()
    db.ensure_account(ACCOUNT)
    importer = ChatHistoryImporter(db, SQLiteKnowledgeProvider(db))

    entered: list[int] = []
    original_transaction = db.transaction

    def spy_transaction():  # type: ignore[no-untyped-def]
        entered.append(1)
        return original_transaction()

    monkeypatch.setattr(db, "transaction", spy_transaction)
    with pytest.raises(ValueError):
        importer.import_history(ACCOUNT, "c_bad", "\x00\x01\x02 完全不是聊天记录", fmt="auto")
    assert entered == [], "解析失败时不应开启事务"


def test_callback_failure_reason_masks_url(tmp_path: Path) -> None:
    from app.api.routes import _push_outbound

    db = Database(str(tmp_path / "mask.db"))
    db.init_schema()
    db.ensure_account(ACCOUNT)
    provider = SQLiteKnowledgeProvider(db)
    ctx = routes_module.ApiContext(
        db=db,
        provider=provider,
        learner=SelfLearner(db, provider),
        engine=CustomerServiceEngine(db, provider, learner=SelfLearner(db, provider)),
        mock_adapter=object(),  # type: ignore[arg-type]
        webhook_adapter=object(),  # type: ignore[arg-type]
        account_id=ACCOUNT,
    )
    asyncio.run(
        _push_outbound(
            "http://127.0.0.1:9/cb?token=super-secret",
            {"schema_version": "1", "content": "hi"},
            ctx=ctx,
            account_id=ACCOUNT,
            contact_id="c_mask",
        )
    )
    logs = db.get_usage_stats(ACCOUNT)["recent_logs"]
    reasons = json.dumps([log.get("reason", "") for log in logs], ensure_ascii=False)
    failed = [log for log in logs if log.get("status") == "callback_failed"]
    assert failed, "回调失败必须落一条 callback_failed 记录"
    assert all(str(log.get("reason") or "").strip() for log in failed), "失败原因不能为空"
    assert "super-secret" not in reasons, reasons


def test_llm_failure_log_includes_status_code(caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "bad key"})

    client = OpenAICompatibleClient(
        base_url="https://example.invalid/v1",
        api_key="sk-test",
        model="deepseek-chat",
        transport=httpx.MockTransport(handler),
    )

    async def scenario() -> None:
        await client.generate_reply(
            system_prompt="你是客服",
            history=[],
            user_text="请问有货吗",
            kb_hits=[],
            style_hits=[],
            contact_summary="",
        )

    with caplog.at_level("WARNING"):
        asyncio.run(scenario())
    assert "status=401" in caplog.text
    assert "sk-test" not in caplog.text
