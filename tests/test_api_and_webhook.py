"""API 层与 Webhook 通道的单元测试（不启动真实 uvicorn，用 TestClient 直连 ASGI）。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

ADMIN_PASSWORD = "admin123"
DEBUG_KEYS = {
    "kb_hits",
    "style_hits",
    "judge_score",
    "judge_reason",
    "merged_count",
    "blocked_by_guardrail",
    "model",
    "latency_ms",
    "total_tokens",
    "contact_summary",
}


@pytest.fixture()
def client() -> Iterator[TestClient]:
    app = create_app(db_path=":memory:")
    with TestClient(app) as test_client:
        resp = test_client.post("/api/auth/login", json={"password": ADMIN_PASSWORD})
        assert resp.status_code == 200, resp.text
        test_client.headers.update({"Authorization": f"Bearer {resp.json()['token']}"})
        yield test_client


@pytest.fixture()
def anon() -> Iterator[TestClient]:
    app = create_app(db_path=":memory:")
    with TestClient(app) as test_client:
        yield test_client


def _fast_rules(client: TestClient, **overrides: Any) -> None:
    current = client.get("/api/settings").json()
    rules = dict(current.get("rules") or {})
    rules.update(
        {
            "debounce_seconds": 0.0,
            "reply_delay_min_ms": 0,
            "reply_delay_max_ms": 0,
            "contact_cooldown_seconds": 0.0,
        }
    )
    rules.update(overrides)
    payload = {
        "name": current.get("name") or "小助手",
        "bot_aliases": current.get("bot_aliases"),
        "system_prompt": current.get("system_prompt") or "",
        "llm_mode": "mock",
        "llm_base_url": current.get("llm_base_url") or "https://api.deepseek.com/v1",
        "llm_model": current.get("llm_model") or "deepseek-chat",
        "llm_api_key": "",
        "llm_temperature": current.get("llm_temperature") or 0.6,
        "rules": rules,
    }
    resp = client.put("/api/settings", json=payload)
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# 健康检查与鉴权
# ---------------------------------------------------------------------------


def test_health_is_public(anon: TestClient) -> None:
    resp = anon.get("/api/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "version": "1.0.0"}


def test_login_rejects_wrong_password(anon: TestClient) -> None:
    resp = anon.post("/api/auth/login", json={"password": "nope"})
    assert resp.status_code == 401
    assert "token" not in resp.json()


def test_login_returns_token_and_expiry(anon: TestClient) -> None:
    resp = anon.post("/api/auth/login", json={"password": ADMIN_PASSWORD})
    assert resp.status_code == 200
    body = resp.json()
    assert body["token_type"] == "bearer"
    assert isinstance(body["token"], str) and body["token"]
    assert isinstance(body["expires_in"], int) and body["expires_in"] > 0


@pytest.mark.parametrize(
    "path",
    ["/api/contacts", "/api/settings", "/api/stats", "/api/knowledge", "/api/learning/candidates"],
)
def test_protected_endpoints_require_token(anon: TestClient, path: str) -> None:
    assert anon.get(path).status_code == 401


def test_tampered_token_is_rejected(anon: TestClient) -> None:
    resp = anon.post("/api/auth/login", json={"password": ADMIN_PASSWORD})
    token = resp.json()["token"]
    exp, _sig = token.split(".", 1)
    forged = f"{exp}.AAAA"
    assert anon.get("/api/auth/me", headers={"Authorization": f"Bearer {forged}"}).status_code == 401
    assert anon.get("/api/auth/me", headers={"Authorization": "Bearer not-a-token"}).status_code == 401


def test_me_returns_authenticated(client: TestClient) -> None:
    assert client.get("/api/auth/me").json() == {"authenticated": True}


# ---------------------------------------------------------------------------
# 联系人
# ---------------------------------------------------------------------------


def test_contact_create_list_and_settings(client: TestClient) -> None:
    created = client.post(
        "/api/contacts",
        json={"contact_id": "c-1", "nickname": "小美", "is_group": False, "list_type": "normal"},
    )
    assert created.status_code == 200
    assert created.json()["contact"]["contact_id"] == "c-1"

    listed = client.get("/api/contacts").json()["contacts"]
    assert [row["contact_id"] for row in listed] == ["c-1"]

    patched = client.patch("/api/contacts/c-1/settings", json={"ai_paused": True, "summary": "只问价格"})
    assert patched.status_code == 200
    assert patched.json()["contact"]["ai_paused"] is True
    assert patched.json()["contact"]["summary"] == "只问价格"

    put = client.put("/api/contacts/c-1/settings", json={"list_type": "blacklist"})
    assert put.status_code == 200
    assert put.json()["contact"]["list_type"] == "blacklist"


def test_contact_invalid_list_type_rejected(client: TestClient) -> None:
    resp = client.post("/api/contacts", json={"contact_id": "c-bad", "list_type": "weird"})
    # 参数枚举不合法统一走 Pydantic 校验，返回 422（E2E 契约要求）
    assert resp.status_code == 422


def test_messages_for_unknown_contact_404(client: TestClient) -> None:
    assert client.get("/api/contacts/nobody/messages").status_code == 404


# ---------------------------------------------------------------------------
# 模拟发送
# ---------------------------------------------------------------------------


def test_mock_send_returns_contract_debug(client: TestClient) -> None:
    _fast_rules(client)
    resp = client.post(
        "/api/mock/send",
        json={"contact_id": "c-mock", "content": "请问这款多少钱？", "msg_type": "text"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["replied"] is True
    assert isinstance(body["reply"], str) and body["reply"]
    assert body["suppressed_reason"] is None
    assert set(body["debug"]) >= DEBUG_KEYS

    history = client.get("/api/contacts/c-mock/messages").json()["messages"]
    assert [row["role"] for row in history] == ["user", "assistant"]


def test_mock_send_empty_text_rejected(client: TestClient) -> None:
    _fast_rules(client)
    resp = client.post("/api/mock/send", json={"contact_id": "c-empty", "content": "   ", "msg_type": "text"})
    assert resp.status_code in (400, 422)


def test_mock_send_non_text_uses_fallback(client: TestClient) -> None:
    _fast_rules(client)
    rules = client.get("/api/settings").json()["rules"]
    resp = client.post(
        "/api/mock/send",
        json={"contact_id": "c-img", "content": "", "msg_type": "image"},
    )
    assert resp.status_code == 200
    assert resp.json()["reply"] == rules["non_text_fallback_reply"]


def test_mock_send_unknown_msg_type_rejected(client: TestClient) -> None:
    _fast_rules(client)
    resp = client.post(
        "/api/mock/send",
        json={"contact_id": "c-x", "content": "hi", "msg_type": "executable_blob"},
    )
    assert resp.status_code in (400, 422)


def test_blacklist_suppresses_before_any_reply(client: TestClient) -> None:
    _fast_rules(client)
    client.post("/api/contacts", json={"contact_id": "c-bl", "list_type": "blacklist"})
    resp = client.post("/api/mock/send", json={"contact_id": "c-bl", "content": "在吗"})
    assert resp.status_code == 200
    assert resp.json()["replied"] is False
    assert resp.json()["suppressed_reason"] == "blacklist"


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------


def test_settings_hides_api_key(client: TestClient) -> None:
    resp = client.put("/api/settings", json={"llm_api_key": "sk-secret-123456", "llm_mode": "openai"})
    assert resp.status_code == 200
    body = client.get("/api/settings").json()
    assert body["has_api_key"] is True
    assert "****" in body["llm_api_key_masked"]
    assert "llm_api_key" not in body
    assert "sk-secret-123456" not in json.dumps(body, ensure_ascii=False)


def test_settings_none_keeps_key_and_empty_clears(client: TestClient) -> None:
    client.put("/api/settings", json={"llm_api_key": "sk-keep-123456"})
    client.put("/api/settings", json={"llm_api_key": None})
    assert client.get("/api/settings").json()["has_api_key"] is True
    client.put("/api/settings", json={"llm_api_key": ""})
    assert client.get("/api/settings").json()["has_api_key"] is False


@pytest.mark.parametrize(
    "payload",
    [
        {"llm_temperature": -0.5},
        {"llm_temperature": 2.5},
        {"rules": {"p2_judge_threshold": 1.5}},
        {"rules": {"p2_judge_threshold": -0.1}},
        {"rules": {"debounce_seconds": -1}},
        {"rules": {"global_rate_limit_per_min": -5}},
        {"rules": {"unknown_rule": 1}},
        {"llm_mode": "gpt5"},
    ],
)
def test_settings_validation(client: TestClient, payload: dict[str, Any]) -> None:
    assert client.put("/api/settings", json=payload).status_code in (400, 422)


def test_settings_partial_update_keeps_other_fields(client: TestClient) -> None:
    before = client.get("/api/settings").json()
    client.put("/api/settings", json={"name": "小助手2号"})
    after = client.get("/api/settings").json()
    assert after["name"] == "小助手2号"
    assert after["rules"] == before["rules"]
    assert after["bot_aliases"] == before["bot_aliases"]


# ---------------------------------------------------------------------------
# 知识库
# ---------------------------------------------------------------------------


def test_knowledge_crud_and_search(client: TestClient) -> None:
    created = client.post(
        "/api/knowledge",
        json={"item_type": "faq", "title": "会员折扣", "content": "老客户可以享受 9 折优惠", "tags": "会员,折扣"},
    )
    assert created.status_code == 200
    item_id = created.json()["item"]["id"]

    listed = client.get("/api/knowledge", params={"item_type": "faq"}).json()["items"]
    assert any(row["id"] == item_id for row in listed)

    found = client.get("/api/knowledge/search", params={"q": "会员折扣"}).json()
    assert {"faq_hits", "style_hits"} <= set(found)
    assert any("9 折" in hit["content"] or "9折" in hit["content"] for hit in found["faq_hits"])

    deleted = client.delete(f"/api/knowledge/{item_id}")
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    assert client.delete(f"/api/knowledge/{item_id}").status_code == 404


def test_knowledge_rejects_bad_item_type(client: TestClient) -> None:
    resp = client.post("/api/knowledge", json={"item_type": "blog", "title": "x", "content": "y"})
    assert resp.status_code == 400


def test_presets_list_and_import_idempotent(client: TestClient) -> None:
    presets = client.get("/api/knowledge/presets").json()["presets"]
    assert presets and all({"id", "name", "description", "count"} <= set(pack) for pack in presets)

    first = client.post("/api/knowledge/presets", json={"pack_id": presets[0]["id"]})
    assert first.status_code == 200
    body = first.json()
    assert body["pack_id"] == presets[0]["id"]
    assert body["inserted"] > 0

    again = client.post("/api/knowledge/presets", json={"pack_id": presets[0]["id"]}).json()
    assert again["inserted"] == 0 and again["skipped"] > 0


def test_preset_unknown_pack_404(client: TestClient) -> None:
    assert client.post("/api/knowledge/presets", json={"pack_id": "nope"}).status_code == 404


# ---------------------------------------------------------------------------
# 自学习
# ---------------------------------------------------------------------------


def test_learning_feedback_and_review_flow(client: TestClient) -> None:
    bad = client.post("/api/learning/feedback", json={"action": "meh", "question": "q", "reply": "r"})
    assert bad.status_code == 400

    ok = client.post(
        "/api/learning/feedback",
        json={"action": "like", "question": "会员有折扣吗", "reply": "有的，老客户 9 折优惠"},
    )
    assert ok.status_code == 200 and ok.json()["saved"] is True
    assert ok.json()["item"]["item_type"] == "style_pair"


def test_learning_candidate_approve_and_reject(client: TestClient) -> None:
    _fast_rules(client)
    # 用长问答触发候补（auto_learn 关）
    client.post(
        "/api/mock/send",
        json={"contact_id": "c-learn", "content": "请问你们的发货时间大概是什么时候呢？"},
    )
    candidates = client.get("/api/learning/candidates").json()["candidates"]
    assert candidates, "实质问答应产生候补条目"
    cid = candidates[0]["id"]

    approved = client.post(f"/api/learning/candidates/{cid}/review", json={"decision": "approve"})
    assert approved.status_code == 200
    assert approved.json()["candidate"]["status"] == "approved"
    assert approved.json()["promoted_item"]["item_type"] == "style_pair"

    assert client.post("/api/learning/candidates/999999/review", json={"decision": "approve"}).status_code == 404
    assert client.post(f"/api/learning/candidates/{cid}/review", json={"decision": "maybe"}).status_code == 422


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------


def test_stats_start_zero(client: TestClient) -> None:
    stats = client.get("/api/stats").json()
    assert stats["total_messages"] == 0
    assert stats["total_replies"] == 0
    assert stats["reply_rate"] == 0.0
    assert stats["recent_logs"] == []


def test_stats_counts_replies_and_suppressed(client: TestClient) -> None:
    _fast_rules(client, global_rate_limit_per_min=2)
    client.post("/api/contacts", json={"contact_id": "c-black", "list_type": "blacklist"})
    client.post("/api/mock/send", json={"contact_id": "c-s1", "content": "在吗"})
    client.post("/api/mock/send", json={"contact_id": "c-black", "content": "在吗"})
    stats = client.get("/api/stats").json()
    assert stats["total_messages"] >= 2
    assert stats["total_replies"] >= 1
    assert stats["suppressed_count"] >= 1
    assert 0 < stats["reply_rate"] <= 1


# ---------------------------------------------------------------------------
# 历史记录导入
# ---------------------------------------------------------------------------


CHAT_LOG = "2024-05-01 10:00:00 客户：请问这款有没有 M 码\n2024-05-01 10:01:00 小助手：M 码有货哦\n"


def test_import_chat_history_json(client: TestClient) -> None:
    resp = client.post(
        "/api/import/chat-history",
        json={"contact_id": "c-imp", "content": CHAT_LOG, "fmt": "auto"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["inserted"] >= 2
    assert body["contact_id"] == "c-imp"


def test_import_chat_history_multipart(client: TestClient) -> None:
    resp = client.post(
        "/api/import/chat-history",
        files={"file": ("chat.txt", CHAT_LOG.encode("utf-8"), "text/plain; charset=utf-8")},
        data={"contact_id": "c-imp2"},
    )
    assert resp.status_code == 200
    assert resp.json()["inserted"] >= 2


def test_import_empty_content_rejected(client: TestClient) -> None:
    resp = client.post("/api/import/chat-history", json={"contact_id": "c-empty", "content": "  "})
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Webhook 通道
# ---------------------------------------------------------------------------


class _Capture(BaseHTTPRequestHandler):
    received: list[dict[str, Any]] = []

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            _Capture.received.append(json.loads(raw.decode("utf-8")))
        except ValueError:
            _Capture.received.append({})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


@pytest.fixture()
def callback_server() -> Iterator[str]:
    _Capture.received.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Capture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/callback"
    finally:
        server.shutdown()
        server.server_close()


def test_webhook_without_secret_configured(client: TestClient) -> None:
    _fast_rules(client, webhook_secret="")
    resp = client.post(
        "/api/webhook/inbound",
        json={"contact_id": "wx-1", "content": "请问怎么下单？", "msg_type": "text"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["replied"] is True
    assert body["outbound"]["content"]


def test_webhook_secret_enforced(client: TestClient) -> None:
    _fast_rules(client, webhook_secret="topsecret")
    denied = client.post(
        "/api/webhook/inbound",
        json={"contact_id": "wx-2", "content": "在吗", "msg_type": "text"},
    )
    assert denied.status_code == 401
    allowed = client.post(
        "/api/webhook/inbound",
        json={"contact_id": "wx-2", "content": "在吗", "msg_type": "text"},
        headers={"X-Webhook-Secret": "topsecret"},
    )
    assert allowed.status_code == 200


def test_webhook_pushes_to_outbound_callback(client: TestClient, callback_server: str) -> None:
    _fast_rules(client, outbound_webhook_url=callback_server)
    resp = client.post(
        "/api/webhook/inbound",
        json={"contact_id": "wx-3", "content": "请问支持退换货吗？", "msg_type": "text"},
    )
    assert resp.status_code == 200
    for _ in range(50):
        if _Capture.received:
            break
        threading.Event().wait(0.05)
    assert _Capture.received, "应异步回调出站地址"
    payload = _Capture.received[0]
    assert payload["contact_id"] == "wx-3"
    assert payload["content"]
