"""R5（签字前定点修复）回归测试。

覆盖：R5 #1 `login-soft` 共用登录防护、R5 #2 回调日志/DB 脱敏（含 userinfo 与 query）、
R5 #3 检索清空竞态、R5 #4 启动安全告警精准化。
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Iterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import routes as routes_module
from app.core.engine import CustomerServiceEngine
from app.core.learner import SelfLearner
from app.db.database import Database
from app.knowledge.provider import SQLiteKnowledgeProvider
from app.main import _warn_insecure_startup, create_app

ADMIN_PASSWORD = "admin123"
ACCOUNT = "default_bot"
PUBLIC_PEER = ("8.8.8.8", 51234)


@pytest.fixture(autouse=True)
def _reset_login_failures() -> Iterator[None]:
    routes_module._login_failures.clear()
    yield
    routes_module._login_failures.clear()


# ---------------------------------------------------------------- #1 login-soft 共用防护


def test_login_soft_blocks_default_password_when_exposed() -> None:
    """公网来源 + 默认密码走 soft 接口也必须 403（不能绕过 R4 防护）。"""
    app = create_app(db_path=":memory:")
    with TestClient(app, client=PUBLIC_PEER) as probe:
        resp = probe.post("/api/auth/login-soft", json={"password": ADMIN_PASSWORD})
    assert resp.status_code == 403, resp.text
    assert "默认管理员密码" in resp.json()["detail"]


def test_login_soft_rate_limited_after_repeated_failures() -> None:
    """soft 接口的失败同样计数，超限后返回 429 而不是继续 200。"""
    app = create_app(db_path=":memory:")
    with TestClient(app) as probe:
        for _ in range(routes_module.LOGIN_MAX_FAILURES):
            resp = probe.post("/api/auth/login-soft", json={"password": "wrong"})
            assert resp.status_code == 200, resp.text
            assert resp.json()["ok"] is False
        blocked = probe.post("/api/auth/login-soft", json={"password": ADMIN_PASSWORD})
    assert blocked.status_code == 429, blocked.text
    assert "次数过多" in blocked.json()["detail"]


def test_login_soft_success_still_returns_token() -> None:
    app = create_app(db_path=":memory:")
    with TestClient(app) as probe:
        resp = probe.post("/api/auth/login-soft", json={"password": ADMIN_PASSWORD})
    body = resp.json()
    assert resp.status_code == 200 and body["ok"] is True
    assert len(body["token"]) > 20


def test_hard_login_still_401_for_wrong_password() -> None:
    """soft 改造不能把标准接口的 401 语义带坏。"""
    app = create_app(db_path=":memory:")
    with TestClient(app) as probe:
        resp = probe.post("/api/auth/login", json={"password": "wrong"})
    assert resp.status_code == 401, resp.text


# ---------------------------------------------------------------- #2 回调脱敏


def _make_ctx(tmp_path: Path) -> tuple[Database, Any]:
    db = Database(str(tmp_path / "r5.db"))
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
    return db, ctx


def _failed_reason(db: Database) -> str:
    logs = db.get_usage_stats(ACCOUNT)["recent_logs"]
    failed = [log for log in logs if log.get("status") == "callback_failed"]
    assert failed, "必须落一条 callback_failed"
    return str(failed[0].get("reason") or "")


@pytest.mark.parametrize(
    "url, secrets",
    [
        ("http://user:pass@127.0.0.1:9/cb?token=secret", ("pass", "secret", "token")),
        ("http://127.0.0.1:9/?token=secret", ("secret", "token")),
    ],
)
def test_callback_failure_reason_masks_userinfo_and_query(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, url: str, secrets: tuple[str, ...]
) -> None:
    db, ctx = _make_ctx(tmp_path)
    with caplog.at_level(logging.WARNING):
        asyncio.run(
            _push_outbound_short(url, ctx)
        )
    reason = _failed_reason(db)
    logged = "\n".join(record.getMessage() for record in caplog.records)
    for needle in secrets:
        assert needle not in reason, f"DB reason 泄露了 {needle}: {reason}"
        assert needle not in logged, f"日志泄露了 {needle}: {logged}"
    assert "127.0.0.1" in reason, f"应保留脱敏 host: {reason}"


def test_callback_failure_reason_records_http_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非 2xx 时只记 http_<status>，不拼响应体/URL。"""
    db, ctx = _make_ctx(tmp_path)

    class _FakeResponse:
        status_code = 503

    class _FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None: ...

        async def __aenter__(self) -> "_FakeClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, *args: Any, **kwargs: Any) -> _FakeResponse:
            return _FakeResponse()

    monkeypatch.setattr(routes_module.httpx, "AsyncClient", _FakeClient)
    asyncio.run(_push_outbound_short("https://cb.example.com/hook?token=secret", ctx, attempts=1))
    reason = _failed_reason(db)
    assert "http_503" in reason, reason
    assert "secret" not in reason and "token" not in reason, reason
    assert "cb.example.com" in reason, reason


def _push_outbound_short(url: str, ctx: Any, attempts: int = 1) -> Any:
    return routes_module._push_outbound(
        url,
        {"schema_version": "1", "content": "hi"},
        ctx=ctx,
        account_id=ACCOUNT,
        contact_id="c_r5",
        attempts=attempts,
    )


# ---------------------------------------------------------------- #3 检索清空竞态


def test_search_knowledge_bumps_seq_before_empty_check() -> None:
    """先领号再判空查询，否则清空检索框后旧响应会回填。"""
    source = (Path(__file__).resolve().parent.parent / "web" / "app.js").read_text(
        encoding="utf-8"
    )
    start = source.index("function searchKnowledge()")
    body = source[start : start + 900]
    seq_at = body.index("var seq = ++state.searchSeq;")
    empty_at = body.index("if (!query)")
    assert seq_at < empty_at, "searchKnowledge 必须先把序号 +1，再处理空查询"


# ---------------------------------------------------------------- #4 启动告警精准化


def test_startup_warns_both_when_default_password_and_empty_secret(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("WECHAT_AI_HOST", "0.0.0.0")
    monkeypatch.delenv("WECHAT_AI_ADMIN_PASSWORD", raising=False)
    with caplog.at_level(logging.WARNING):
        _warn_insecure_startup(db, ACCOUNT)
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "默认管理员密码" in text
    assert "没有配置 Webhook 密钥" in text


def test_startup_skips_secret_warning_when_secret_configured(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db.update_account_settings(ACCOUNT, rules={"webhook_secret": "s3cret-value"})
    monkeypatch.setenv("WECHAT_AI_HOST", "0.0.0.0")
    monkeypatch.setenv("WECHAT_AI_ADMIN_PASSWORD", "custom-pass")
    with caplog.at_level(logging.WARNING):
        _warn_insecure_startup(db, ACCOUNT)
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "没有配置 Webhook 密钥" not in text
    assert "默认管理员密码" not in text


def test_startup_warns_only_secret_when_password_changed(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("WECHAT_AI_HOST", "0.0.0.0")
    monkeypatch.setenv("WECHAT_AI_ADMIN_PASSWORD", "custom-pass")
    with caplog.at_level(logging.WARNING):
        _warn_insecure_startup(db, ACCOUNT)
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "没有配置 Webhook 密钥" in text
    assert "默认管理员密码" not in text


def test_startup_silent_on_loopback(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        _warn_insecure_startup(db, ACCOUNT)
    assert not [r for r in caplog.records if "安全告警" in r.getMessage()]


@pytest.fixture()
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(str(tmp_path / "warn.db"))
    database.init_schema()
    database.ensure_account(ACCOUNT)
    yield database
    database.close()
