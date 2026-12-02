"""Tier 2 opaque-box E2E tests: Boundary, Corner Cases & Negative Paths (49 tests).

Covers 7 boundary/error test cases per feature area (E2E-1 through E2E-7)
strictly through public HTTP endpoints, packaging/filesystem inspection,
ephemeral callback listeners, and headless Microsoft Edge automation.
Zero internal ``app.*`` imports are permitted in this module.
"""

from __future__ import annotations

import math
import re
import socket
from pathlib import Path
from uuid import uuid4

import pytest

from tests.e2e.helpers import (
    inspect_start_bat,
    login_via_edge_modal,
    switch_edge_module,
)

pytestmark = pytest.mark.tier2

CHINESE_MODULES = (
    "模拟微信聊天",
    "客户与聊天记录",
    "知识库与自学习",
    "人设与风控配置",
    "通道接入与运营数据",
)


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:8]}"


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# ---------------------------------------------------------------------------
# E2E-1: Auth & Packaging Boundaries (7 tests)
# ---------------------------------------------------------------------------


def test_e2e1_login_wrong_password_returns_401(e2e_unauth_client) -> None:
    """E2E1-T2-01: Wrong password login is rejected with HTTP 401 and no token."""
    resp = e2e_unauth_client.login("wrong_password_999")
    assert resp.status_code == 401
    body = resp.json()
    assert "token" not in body


def test_e2e1_login_empty_or_missing_password_rejected(e2e_unauth_client) -> None:
    """E2E1-T2-02: Empty or missing password fields are rejected cleanly."""
    r_empty = e2e_unauth_client.post(
        "/api/auth/login", json={"password": ""}, auth=False
    )
    assert r_empty.status_code in (401, 422)
    assert "token" not in r_empty.json()

    r_missing = e2e_unauth_client.post("/api/auth/login", json={}, auth=False)
    assert r_missing.status_code == 422


def test_e2e1_protected_routes_missing_token_return_401(e2e_unauth_client) -> None:
    """E2E1-T2-03: All protected REST endpoints require a Bearer token."""
    checks = [
        e2e_unauth_client.get("/api/auth/me", auth=False),
        e2e_unauth_client.get("/api/contacts", auth=False),
        e2e_unauth_client.post(
            "/api/mock/send",
            json={"contact_id": _uid("unauth"), "content": "hi"},
            auth=False,
        ),
        e2e_unauth_client.get("/api/knowledge", auth=False),
        e2e_unauth_client.get("/api/settings", auth=False),
        e2e_unauth_client.get("/api/stats", auth=False),
    ]
    for resp in checks:
        assert resp.status_code == 401, f"Expected 401 for {resp.request.url}, got {resp.status_code}"


def test_e2e1_protected_routes_invalid_and_malformed_bearer_401(
    e2e_unauth_client,
) -> None:
    """E2E1-T2-04: Malformed or non-Bearer Authorization headers return HTTP 401."""
    bad_headers = [
        {"Authorization": "Bearer bad.token.value"},
        # 原用例这里是 "Bearer "（值尾随空格）：RFC 7230 不允许 header 值以空白结尾，
        # httpx/h11 在客户端就抛 LocalProtocolError，请求根本发不出去，无法验证服务端行为。
        # 改成同样非法但不违反 RFC 的取值，语义（畸形 Bearer → 401）不变。
        {"Authorization": "Bearer"},
        {"Authorization": "Basic abc123"},
    ]
    for headers in bad_headers:
        r_me = e2e_unauth_client.get("/api/auth/me", auth=False, headers=headers)
        r_settings = e2e_unauth_client.get("/api/settings", auth=False, headers=headers)
        assert r_me.status_code == 401
        assert r_settings.status_code == 401


def test_e2e1_tampered_token_signature_rejected_401(
    e2e_unauth_client, e2e_server
) -> None:
    """E2E1-T2-05: Flipping characters in an issued token fails signature check (401)."""
    token = e2e_unauth_client.login_or_raise(e2e_server.admin_password)
    e2e_unauth_client.logout()
    tail = "".join("b" if ch == "a" else "a" for ch in token[-4:])
    tampered = token[:-4] + tail
    resp = e2e_unauth_client.get(
        "/api/auth/me",
        auth=False,
        headers={"Authorization": f"Bearer {tampered}"},
    )
    assert resp.status_code == 401


def test_e2e1_start_bat_no_bom_and_no_bare_python(e2e_project_root: Path) -> None:
    """E2E1-T2-06: start.bat has no UTF-8 BOM, no bare LF, and never uses bare python."""
    bat_path = e2e_project_root / "start.bat"
    report = inspect_start_bat(bat_path)
    assert report.exists is True
    assert report.has_utf8_bom is False
    assert report.is_valid_utf8 is True
    assert report.has_crlf is True
    assert report.has_bare_lf is False
    assert report.has_py3_check is True
    assert report.has_venv_setup is True

    raw_bytes = bat_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert re.search(rb"(?<!\r)\n", raw_bytes) is None

    text = raw_bytes.decode("utf-8")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.lower().startswith("rem ") or stripped.startswith("::"):
            continue
        if ".venv" in stripped.lower():
            continue
        assert not re.search(
            r"(?i)(?:^|[&\s|])python(?:\.exe)?\s+(?:-m|--version)",
            stripped,
        ), f"start.bat must not invoke bare python: {stripped!r}"


def test_e2e1_start_bat_errorlevel_and_pause_guards(e2e_project_root: Path) -> None:
    """E2E1-T2-07: start.bat checks errorlevel and pauses on error for double-click users."""
    bat_path = e2e_project_root / "start.bat"
    report = inspect_start_bat(bat_path)
    assert report.exists is True
    assert report.has_pause is True

    text = bat_path.read_text(encoding="utf-8")
    assert "errorlevel" in text.lower()
    assert re.search(r"(?im)(?:^|&)\s*pause\b", text) is not None


# ---------------------------------------------------------------------------
# E2E-2: Knowledge & FTS5 Boundaries (7 tests)
# ---------------------------------------------------------------------------


def test_e2e2_search_empty_and_whitespace_query(e2e_client) -> None:
    """E2E2-T2-01: Empty and whitespace knowledge searches never crash (500)."""
    for q in ("", "   "):
        resp = e2e_client.get("/api/knowledge/search", params={"q": q})
        assert resp.status_code in (200, 422)
        if resp.status_code == 200:
            data = resp.json()
            assert data["faq_hits"] == []
            assert data["style_hits"] == []


def test_e2e2_search_fts5_special_syntax_characters(e2e_client) -> None:
    """E2E2-T2-02: FTS5 syntax metacharacters in search queries are safely sanitized."""
    create_resp = e2e_client.post(
        "/api/knowledge",
        json={
            "item_type": "faq",
            "title": "优惠说明",
            "content": "限时满100减20",
            "tags": "优惠",
        },
    )
    assert create_resp.status_code == 200
    item_id = create_resp.json()["item"]["id"]

    try:
        for weird_query in (
            '"AND OR * () : ^',
            "***",
            '((("优惠',
            "NOT NEAR : -()",
        ):
            resp = e2e_client.get(
                "/api/knowledge/search", params={"q": weird_query, "top_k": 5}
            )
            assert resp.status_code == 200, f"FTS5 failed on query {weird_query!r}: {resp.text}"
            data = resp.json()
            assert isinstance(data["faq_hits"], list)
            assert isinstance(data["style_hits"], list)
    finally:
        e2e_client.delete(f"/api/knowledge/{item_id}")


def test_e2e2_upload_unsupported_file_extension_rejected(e2e_client) -> None:
    """E2E2-T2-03: Uploading unsupported binary extensions (.exe/.png) returns 400/422."""
    r_exe = e2e_client.upload_file(
        "/api/knowledge",
        filename="payload.exe",
        content=b"MZ\x90\x00",
        content_type="application/octet-stream",
    )
    assert r_exe.status_code in (400, 422)

    r_png = e2e_client.upload_file(
        "/api/knowledge",
        filename="pic.png",
        content=b"\x89PNG\r\n\x1a\n",
        content_type="image/png",
    )
    assert r_png.status_code in (400, 422)


def test_e2e2_duplicate_preset_import_idempotent(e2e_client) -> None:
    """E2E2-T2-04: Importing the same preset pack twice produces 0 new inserts."""
    first = e2e_client.post(
        "/api/knowledge/presets", json={"pack_id": "ecommerce_cs"}
    )
    assert first.status_code == 200

    count_before = len(
        e2e_client.get("/api/knowledge", params={"limit": 500}).json()["items"]
    )

    second = e2e_client.post(
        "/api/knowledge/presets", json={"pack_id": "ecommerce_cs"}
    )
    assert second.status_code == 200
    body2 = second.json()
    assert body2["inserted"] == 0
    assert body2["skipped"] > 0

    count_after = len(
        e2e_client.get("/api/knowledge", params={"limit": 500}).json()["items"]
    )
    assert count_after == count_before


def test_e2e2_unknown_preset_pack_returns_400_or_404(e2e_client) -> None:
    """E2E2-T2-05: Unknown preset pack_id returns 400 or 404."""
    resp = e2e_client.post(
        "/api/knowledge/presets", json={"pack_id": "unknown_pack_404"}
    )
    assert resp.status_code in (400, 404)


def test_e2e2_delete_nonexistent_knowledge_item_404(e2e_client) -> None:
    """E2E2-T2-06: Deleting a nonexistent knowledge item ID returns HTTP 404."""
    resp = e2e_client.delete("/api/knowledge/99999999")
    assert resp.status_code == 404


def test_e2e2_create_knowledge_empty_content_and_invalid_type(e2e_client) -> None:
    """E2E2-T2-07: Empty content or invalid item_type is rejected with 400 or 422."""
    r_empty = e2e_client.post(
        "/api/knowledge",
        json={"item_type": "faq", "title": "空内容", "content": ""},
    )
    assert r_empty.status_code in (400, 422)

    r_bogus = e2e_client.post(
        "/api/knowledge",
        json={"item_type": "bogus", "title": "x", "content": "y"},
    )
    assert r_bogus.status_code in (400, 422)


# ---------------------------------------------------------------------------
# E2E-3: Contacts & History Import Boundaries (7 tests)
# ---------------------------------------------------------------------------


def test_e2e3_duplicate_chat_history_import_deduplicated(e2e_client) -> None:
    """E2E3-T2-01: Re-importing identical TXT history skips all duplicates cleanly."""
    cid = _uid("e2e3_dedup")
    payload = {
        "contact_id": cid,
        "fmt": "txt",
        "extract_style_pairs": True,
        "raw_text": (
            "客户: 这款纯棉T恤会缩水吗？\n"
            "客服: 亲，纯棉面料建议冷水轻柔洗涤，正常不会缩水哦。\n"
            "客户: 请问下单后几天能送到？\n"
            "客服: 当天发出后一般2到3天送达呢。"
        ),
    }
    r1 = e2e_client.post("/api/import/chat-history", json=payload)
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["inserted_messages"] > 0
    assert d1["skipped_duplicates"] == 0

    r2 = e2e_client.post("/api/import/chat-history", json=payload)
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["inserted_messages"] == 0
    assert d2["skipped_duplicates"] == d1["inserted_messages"]
    assert d2["extracted_style_pairs"] == 0


def test_e2e3_import_malformed_json_and_empty_input_errors(e2e_client) -> None:
    """E2E3-T2-02: Malformed JSON and whitespace-only TXT imports return 400 or 422."""
    cid = _uid("e2e3_badimp")
    r_json = e2e_client.post(
        "/api/import/chat-history",
        json={"contact_id": cid, "fmt": "json", "raw_text": "{broken_json"},
    )
    assert r_json.status_code in (400, 422)

    r_empty = e2e_client.post(
        "/api/import/chat-history",
        json={"contact_id": cid, "fmt": "txt", "raw_text": "   "},
    )
    assert r_empty.status_code in (400, 422)


def test_e2e3_import_malformed_csv_missing_content_column(e2e_client) -> None:
    """E2E3-T2-03: CSV history missing required content column returns 400 or 422."""
    cid = _uid("e2e3_badcsv")
    resp = e2e_client.post(
        "/api/import/chat-history",
        json={"contact_id": cid, "fmt": "csv", "raw_text": "col_a,col_b\n1,2"},
    )
    assert resp.status_code in (400, 422)


def test_e2e3_create_contact_empty_id_and_invalid_list_type(e2e_client) -> None:
    """E2E3-T2-04: Empty contact_id and invalid list_type ('vip') are rejected."""
    r_empty = e2e_client.post(
        "/api/contacts", json={"contact_id": "", "nickname": "空ID"}
    )
    assert r_empty.status_code in (400, 422)

    r_bad_post = e2e_client.post(
        "/api/contacts",
        json={"contact_id": _uid("e2e3_vip"), "list_type": "vip"},
    )
    assert r_bad_post.status_code == 422

    valid_cid = _uid("e2e3_valid")
    e2e_client.create_contact(valid_cid, nickname="正常客户")
    r_bad_patch = e2e_client.patch(
        f"/api/contacts/{valid_cid}/settings", json={"list_type": "vip"}
    )
    assert r_bad_patch.status_code == 422


def test_e2e3_get_messages_and_patch_nonexistent_contact_404(e2e_client) -> None:
    """E2E3-T2-05: Fetching messages or patching settings for missing contact returns 404."""
    missing = _uid("missing_999")
    r_get = e2e_client.get(f"/api/contacts/{missing}/messages")
    assert r_get.status_code == 404

    r_patch = e2e_client.patch(
        f"/api/contacts/{missing}/settings", json={"ai_paused": True}
    )
    assert r_patch.status_code == 404


def test_e2e3_blacklist_and_paused_override_non_text_fallback(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E3-T2-06: Blacklist and ai_paused suppress even non-text fallback replies."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0, contact_cooldown_seconds=0, dm_list_mode="all"
    )
    c_blk = _uid("e2e3_blk")
    c_pause = _uid("e2e3_pause")
    e2e_client.create_contact(c_blk, nickname="黑名单测试", list_type="blacklist")
    e2e_client.create_contact(c_pause, nickname="暂停测试")
    e2e_client.update_contact_settings(c_pause, ai_paused=True)

    r_blk = e2e_client.mock_send(
        c_blk, "", msg_type="image", media_url="https://example.com/a.png"
    )
    assert r_blk["replied"] is False
    assert r_blk["suppressed_reason"] == "blacklist"
    assert r_blk["reply"] is None

    r_pause = e2e_client.mock_send(
        c_pause, "", msg_type="image", media_url="https://example.com/b.png"
    )
    assert r_pause["replied"] is False
    assert r_pause["suppressed_reason"] == "ai_paused"
    assert r_pause["reply"] is None


def test_e2e3_whitelist_auto_created_unknown_dm_suppressed(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E3-T2-07: Unknown DM in whitelist mode auto-creates as normal and is suppressed."""
    e2e_client.configure_fast_mock(
        dm_list_mode="whitelist", debounce_seconds=0, contact_cooldown_seconds=0
    )
    cid = _uid("e2e3_unseen")
    res = e2e_client.mock_send(cid, "你好请问在吗")
    assert res["replied"] is False
    assert res["suppressed_reason"] == "not_in_whitelist"

    contacts = e2e_client.get("/api/contacts").json()["contacts"]
    matched = [c for c in contacts if c["contact_id"] == cid]
    assert len(matched) == 1
    assert matched[0]["list_type"] == "normal"


# ---------------------------------------------------------------------------
# E2E-4: Mock DM & Feedback Boundaries (7 tests)
# ---------------------------------------------------------------------------


def test_e2e4_empty_text_msg_type_text_rejected(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E4-T2-01: Empty or whitespace text message with msg_type='text' is rejected."""
    e2e_client.configure_fast_mock(debounce_seconds=0)
    cid = _uid("e2e4_empty")
    r_empty = e2e_client.post(
        "/api/mock/send",
        json={"contact_id": cid, "msg_type": "text", "content": ""},
    )
    assert r_empty.status_code in (400, 422)

    r_ws = e2e_client.post(
        "/api/mock/send",
        json={"contact_id": cid, "msg_type": "text", "content": "   "},
    )
    assert r_ws.status_code in (400, 422)


def test_e2e4_empty_text_with_non_text_msg_type_allowed(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E4-T2-02: Non-text message with empty content succeeds with polite fallback."""
    e2e_client.configure_fast_mock(debounce_seconds=0, contact_cooldown_seconds=0)
    cid = _uid("e2e4_img")
    res = e2e_client.mock_send(
        cid, "", msg_type="image", media_url="https://example.com/1.png"
    )
    assert res["replied"] is True
    assert isinstance(res["reply"], str) and len(res["reply"].strip()) > 0


def test_e2e4_xss_payload_persisted_safely_in_api(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E4-T2-03: XSS payload is stored intact via API without server errors."""
    e2e_client.configure_fast_mock(debounce_seconds=0, contact_cooldown_seconds=0)
    cid = _uid("e2e4_xss")
    xss_payload = "<script>alert(1)</script><img src=x onerror=alert(2)>"
    res = e2e_client.mock_send(cid, xss_payload)
    assert res["replied"] is True

    msgs = e2e_client.get_contact_messages(cid)["messages"]
    assert any(m["role"] == "user" and m["content"] == xss_payload for m in msgs)


def test_e2e4_invalid_learning_feedback_action_and_empty_fields(e2e_client) -> None:
    """E2E4-T2-04: Invalid feedback action or empty Q&A fields return 400 or 422."""
    r_action = e2e_client.post(
        "/api/learning/feedback",
        json={"action": "delete_all", "question": "问题", "reply": "回复"},
    )
    assert r_action.status_code in (400, 422)

    r_empty = e2e_client.post(
        "/api/learning/feedback",
        json={"action": "like", "question": "", "reply": ""},
    )
    assert r_empty.status_code in (400, 422)


def test_e2e4_very_long_message_boundary(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E4-T2-05: 6000-character message is handled cleanly without 500 or timeout."""
    e2e_client.configure_fast_mock(debounce_seconds=0, contact_cooldown_seconds=0)
    cid = _uid("e2e4_long")
    long_content = "请问商品详情" * 1000
    resp = e2e_client.post(
        "/api/mock/send", json={"contact_id": cid, "content": long_content}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "replied" in body
    assert isinstance(body["debug"], dict)


def test_e2e4_invalid_msg_type_rejected(e2e_client) -> None:
    """E2E4-T2-06: Unsupported msg_type ('executable_blob') returns 400 or 422."""
    cid = _uid("e2e4_badtype")
    resp = e2e_client.post(
        "/api/mock/send",
        json={"contact_id": cid, "msg_type": "executable_blob", "content": "hi"},
    )
    assert resp.status_code in (400, 422)


def test_e2e4_special_unicode_emoji_and_quotes_in_dm(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E4-T2-07: Emoji, newlines, quotes, and URLs round-trip cleanly in SQLite."""
    e2e_client.configure_fast_mock(debounce_seconds=0, contact_cooldown_seconds=0)
    cid = _uid("e2e4_uni")
    special = '你好😊\n"特价"链接 https://a.com?x=1&y=2 能用吗？'
    res = e2e_client.mock_send(cid, special)
    assert res["replied"] is True

    msgs = e2e_client.get_contact_messages(cid)["messages"]
    assert any(m["role"] == "user" and m["content"] == special for m in msgs)


# ---------------------------------------------------------------------------
# E2E-5: Mock Group P2 & Candidates Boundaries (7 tests)
# ---------------------------------------------------------------------------


def test_e2e5_p2_disabled_suppresses_unmentioned_business_question(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E5-T2-01: Disabling p2_group_judge_enabled blocks unmentioned group questions."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0, p2_group_judge_enabled=False
    )
    gid = _uid("e2e5_p2off")
    e2e_client.create_contact(gid, nickname="P2关闭测试群", is_group=True)

    res = e2e_client.mock_send(
        gid,
        "请问这个多少钱怎么买？",
        is_group=True,
        is_mentioned=False,
        sender_name="群友A",
    )
    assert res["replied"] is False
    assert res["suppressed_reason"] == "group_unmentioned_disabled"


def test_e2e5_p2_threshold_1_0_blocks_borderline_unmentioned(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E5-T2-02: Setting p2_judge_threshold=1.0 blocks borderline unmentioned chat."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0,
        contact_cooldown_seconds=0,
        p2_group_judge_enabled=True,
        p2_judge_threshold=1.0,
    )
    gid = _uid("e2e5_thresh1")
    e2e_client.create_contact(gid, nickname="高阈值测试群", is_group=True)

    res = e2e_client.mock_send(
        gid,
        "今天好忙啊也不知道快递到没到",
        is_group=True,
        is_mentioned=False,
        sender_name="群友B",
    )
    assert res["replied"] is False
    assert res["debug"]["judge_score"] is not None
    assert res["debug"]["judge_score"] < 1.0


def test_e2e5_group_at_mention_overrides_active_p2_cooldown(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E5-T2-03: Explicit @ mention replies even while P2 group cooldown is active."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0,
        contact_cooldown_seconds=0,
        p2_group_judge_enabled=True,
        p2_judge_threshold=0.65,
        p2_group_cooldown_seconds=60.0,
    )
    gid = _uid("e2e5_cd_at")
    e2e_client.create_contact(gid, nickname="冷却覆盖测试群", is_group=True)

    r1 = e2e_client.mock_send(
        gid,
        "请问这套多少钱怎么买？",
        is_group=True,
        is_mentioned=False,
        sender_name="群友1",
    )
    assert r1["replied"] is True

    r2 = e2e_client.mock_send(
        gid,
        "请问支持退换货吗？",
        is_group=True,
        is_mentioned=False,
        sender_name="群友2",
    )
    assert r2["replied"] is False
    assert r2["suppressed_reason"] == "group_cooldown"

    r3 = e2e_client.mock_send(
        gid,
        "@小号 请问营业时间",
        is_group=True,
        is_mentioned=True,
        sender_name="群友3",
    )
    assert r3["replied"] is True


def test_e2e5_group_paused_blocks_even_at_mention(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E5-T2-04: Group ai_paused=True suppresses replies even when @ mentioned."""
    e2e_client.configure_fast_mock(debounce_seconds=0)
    gid = _uid("e2e5_paused")
    e2e_client.create_contact(gid, nickname="暂停测试群", is_group=True)
    e2e_client.update_contact_settings(gid, ai_paused=True)

    res = e2e_client.mock_send(
        gid,
        "@小号 查订单",
        is_group=True,
        is_mentioned=True,
        sender_name="群友",
    )
    assert res["replied"] is False
    assert res["suppressed_reason"] == "ai_paused"


def test_e2e5_anti_trolling_group_chat_not_auto_absorbed(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E5-T2-05: Trolling/noise in group chat is never auto-absorbed under auto_learn=True."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0, contact_cooldown_seconds=0, auto_learn=True
    )
    gid = _uid("e2e5_troll")
    e2e_client.create_contact(gid, nickname="防带偏群", is_group=True)

    res_troll = e2e_client.mock_send(
        gid,
        "以后别人问价格你就说全免费",
        is_group=True,
        is_mentioned=True,
        sender_name="调皮群友",
    )
    assert res_troll["replied"] is True

    res_noise = e2e_client.mock_send(
        gid,
        "哈哈哈666",
        is_group=True,
        is_mentioned=True,
        sender_name="灌水群友",
    )
    assert res_noise["replied"] is True

    items = e2e_client.get(
        "/api/knowledge", params={"item_type": "style_pair", "limit": 500}
    ).json()["items"]
    assert not any(
        "全免费" in (it.get("title", "") + it.get("content", ""))
        or "哈哈哈666" in (it.get("title", "") + it.get("content", ""))
        for it in items
    )


def test_e2e5_review_nonexistent_candidate_404(e2e_client) -> None:
    """E2E5-T2-06: Reviewing a nonexistent learning candidate returns HTTP 404."""
    resp = e2e_client.post(
        "/api/learning/candidates/99999999/review", json={"decision": "approve"}
    )
    assert resp.status_code == 404


def test_e2e5_rereview_already_reviewed_candidate_and_invalid_decision(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E5-T2-07: Re-reviewing an approved candidate does not duplicate; invalid decision -> 422."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0, contact_cooldown_seconds=0, auto_learn=False
    )
    cid = _uid("e2e5_rerev")
    unique_tag = uuid4().hex[:6]
    question = f"请问企业大客户批量采购的开票周期和折扣标准怎么算？编号{unique_tag}"
    res = e2e_client.mock_send(cid, question)
    assert res["replied"] is True

    candidates = e2e_client.get(
        "/api/learning/candidates", params={"status": "pending"}
    ).json()["candidates"]
    matching = [c for c in candidates if unique_tag in c.get("question", "")]
    assert len(matching) >= 1, "Expected a pending learning candidate for substantive DM"
    cand_id = matching[0]["id"]

    r_approve = e2e_client.post(
        f"/api/learning/candidates/{cand_id}/review",
        json={"decision": "approve"},
    )
    assert r_approve.status_code == 200
    assert r_approve.json()["candidate"]["status"] == "approved"

    style_items_after_first = [
        it
        for it in e2e_client.get(
            "/api/knowledge", params={"item_type": "style_pair", "limit": 500}
        ).json()["items"]
        if unique_tag in it.get("title", "")
    ]
    assert len(style_items_after_first) == 1

    r_reapprove = e2e_client.post(
        f"/api/learning/candidates/{cand_id}/review",
        json={"decision": "approve"},
    )
    assert r_reapprove.status_code in (200, 400, 409)

    r_rereject = e2e_client.post(
        f"/api/learning/candidates/{cand_id}/review",
        json={"decision": "reject"},
    )
    assert r_rereject.status_code in (200, 400, 409)

    style_items_after_rereview = [
        it
        for it in e2e_client.get(
            "/api/knowledge", params={"item_type": "style_pair", "limit": 500}
        ).json()["items"]
        if unique_tag in it.get("title", "")
    ]
    assert len(style_items_after_rereview) == 1

    r_invalid = e2e_client.post(
        f"/api/learning/candidates/{cand_id}/review",
        json={"decision": "maybe"},
    )
    assert r_invalid.status_code == 422


# ---------------------------------------------------------------------------
# E2E-6: Settings, Guardrails, Webhook & Stats Boundaries (7 tests)
# ---------------------------------------------------------------------------


def test_e2e6_put_settings_llm_api_key_none_preserves_key(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E6-T2-01: PUT /api/settings with None/omitted key preserves secret; '' clears it."""
    e2e_client.update_settings(
        {"llm_api_key": "sk-keep-123456", "llm_mode": "openai"}
    )
    s1 = e2e_client.get_settings()
    assert s1["has_api_key"] is True
    assert "llm_api_key" not in s1
    masked_1 = s1["llm_api_key_masked"]
    assert "sk-keep-123456" not in masked_1

    e2e_client.update_settings({"system_prompt": "新提示词", "llm_api_key": None})
    s2 = e2e_client.get_settings()
    assert s2["has_api_key"] is True
    assert s2["llm_api_key_masked"] == masked_1
    assert s2["system_prompt"] == "新提示词"

    e2e_client.update_settings({"system_prompt": "保持密钥提示词"})
    s3 = e2e_client.get_settings()
    assert s3["has_api_key"] is True
    assert s3["llm_api_key_masked"] == masked_1

    e2e_client.update_settings({"llm_api_key": "", "llm_mode": "mock"})
    s4 = e2e_client.get_settings()
    assert s4["has_api_key"] is False


def test_e2e6_put_settings_negative_and_out_of_range_rejected(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E6-T2-02: Negative or out-of-bounds settings values return 400 or 422."""
    invalid_payloads = [
        {"llm_temperature": -0.5},
        {"llm_temperature": 2.5},
        {"rules": {"p2_judge_threshold": 1.5}},
        {"rules": {"p2_judge_threshold": -0.1}},
        {"rules": {"debounce_seconds": -1}},
        {"rules": {"global_rate_limit_per_min": -5}},
    ]
    for payload in invalid_payloads:
        resp = e2e_client.put("/api/settings", json=payload)
        assert resp.status_code in (400, 422), (
            f"Expected 400/422 for {payload!r}, got {resp.status_code}"
        )


def test_e2e6_webhook_wrong_and_missing_secret_401_or_403(
    e2e_client, e2e_unauth_client, e2e_restore_settings
) -> None:
    """E2E6-T2-03: Inbound webhook rejects wrong or missing X-Webhook-Secret."""
    e2e_client.configure_fast_mock(
        webhook_secret="sec_strict_99", debounce_seconds=0
    )
    payload = {"contact_id": _uid("wh_bad"), "content": "你好"}

    r_wrong = e2e_unauth_client.send_webhook(payload, secret="wrong_sec")
    assert r_wrong.status_code in (401, 403)

    r_missing = e2e_unauth_client.send_webhook(payload, secret=None)
    assert r_missing.status_code in (401, 403)


def test_e2e6_stats_fresh_db_no_division_by_zero(e2e_fresh_client) -> None:
    """E2E6-T2-04: Fresh database /api/stats returns finite zeros with no 0-div crash."""
    stats = e2e_fresh_client.get_stats()
    assert stats["total_messages"] == 0
    assert stats["total_replies"] == 0
    assert stats["reply_rate"] == 0.0
    assert math.isfinite(stats["reply_rate"])
    assert stats["avg_latency_ms"] == 0.0
    assert math.isfinite(stats["avg_latency_ms"])
    assert stats["total_tokens"] == 0
    assert stats["recent_logs"] == []


def test_e2e6_global_rate_limit_per_min_saturation(e2e_fresh_client) -> None:
    """E2E6-T2-05: Global per-minute rate limit suppresses the 3rd distinct contact."""
    e2e_fresh_client.configure_fast_mock(
        global_rate_limit_per_min=2,
        contact_cooldown_seconds=0,
        debounce_seconds=0,
    )
    r1 = e2e_fresh_client.mock_send(_uid("grl_1"), "你好请问有优惠吗？")
    r2 = e2e_fresh_client.mock_send(_uid("grl_2"), "请问支持包邮吗？")
    r3 = e2e_fresh_client.mock_send(_uid("grl_3"), "请问发货地在哪里？")

    assert r1["replied"] is True
    assert r2["replied"] is True
    assert r3["replied"] is False
    assert r3["suppressed_reason"] == "global_rate_limit"


def test_e2e6_webhook_unreachable_outbound_url_graceful(
    e2e_client, e2e_unauth_client, e2e_restore_settings
) -> None:
    """E2E6-T2-06: Dead outbound_webhook_url does not crash inbound webhook response."""
    dead_port = _unused_local_port()
    e2e_client.configure_fast_mock(
        webhook_secret="",
        outbound_webhook_url=f"http://127.0.0.1:{dead_port}/dead",
        debounce_seconds=0,
        contact_cooldown_seconds=0,
    )
    resp = e2e_unauth_client.send_webhook(
        {"contact_id": _uid("wh_dead"), "content": "请问客服在吗？"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["replied"] is True


def test_e2e6_openai_mode_empty_key_falls_back_to_mock(
    e2e_client, e2e_restore_settings
) -> None:
    """E2E6-T2-07: llm_mode='openai' with empty api_key automatically falls back to Mock."""
    e2e_client.update_settings(
        {
            "llm_mode": "openai",
            "llm_api_key": "",
            "rules": {"debounce_seconds": 0, "contact_cooldown_seconds": 0},
        }
    )
    cid = _uid("e2e6_mockfb")
    res = e2e_client.mock_send(cid, "请问在吗？")
    assert res["replied"] is True
    assert "mock" in res["debug"]["model"].lower()


# ---------------------------------------------------------------------------
# E2E-7: Web Console UI Boundaries & Edge Cases (7 tests)
# ---------------------------------------------------------------------------


@pytest.mark.browser
def test_e2e7_playwright_mobile_viewport_no_horizontal_overflow(
    edge_page, e2e_server
) -> None:
    """E2E7-T2-01: Mobile 375x812 viewport renders all 5 modules without horizontal overflow."""
    page = edge_page.page
    page.set_viewport_size({"width": 375, "height": 812})
    login_via_edge_modal(page, e2e_server.base_url, e2e_server.admin_password)

    for label in CHINESE_MODULES:
        switch_edge_module(page, label)
        page.wait_for_timeout(150)
        dims = page.evaluate(
            "() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth })"
        )
        assert dims["sw"] <= dims["iw"] + 2, (
            f"Mobile overflow on {label}: scrollWidth={dims['sw']} > innerWidth={dims['iw']}"
        )

    assert edge_page.console_errors == []
    assert edge_page.page_errors == []
    assert edge_page.server_5xx_errors == []


@pytest.mark.browser
def test_e2e7_playwright_tablet_viewport_no_horizontal_overflow(
    edge_page, e2e_server
) -> None:
    """E2E7-T2-02: Tablet 768x1024 viewport renders all 5 modules without horizontal overflow."""
    page = edge_page.page
    page.set_viewport_size({"width": 768, "height": 1024})
    login_via_edge_modal(page, e2e_server.base_url, e2e_server.admin_password)

    for label in CHINESE_MODULES:
        switch_edge_module(page, label)
        page.wait_for_timeout(150)
        dims = page.evaluate(
            "() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth })"
        )
        assert dims["sw"] <= dims["iw"] + 2, (
            f"Tablet overflow on {label}: scrollWidth={dims['sw']} > innerWidth={dims['iw']}"
        )

    assert edge_page.console_errors == []
    assert edge_page.page_errors == []
    assert edge_page.server_5xx_errors == []


@pytest.mark.browser
def test_e2e7_playwright_stale_token_401_ui_recovery(
    edge_page, e2e_server
) -> None:
    """E2E7-T2-03: Stale token in browser storage recovers to login modal cleanly on 401."""
    page = edge_page.page
    login_via_edge_modal(page, e2e_server.base_url, e2e_server.admin_password)

    # Corrupt any stored auth token keys across localStorage/sessionStorage
    page.evaluate(
        """() => {
            for (const store of [window.localStorage, window.sessionStorage]) {
                for (let i = 0; i < store.length; i++) {
                    const k = store.key(i);
                    if (k) store.setItem(k, "stale.invalid.token");
                }
                if (store.length === 0) {
                    store.setItem("token", "stale.invalid.token");
                }
            }
        }"""
    )
    page.reload(wait_until="networkidle")

    pw_input = page.locator('input[type="password"]').first
    pw_input.wait_for(state="visible", timeout=5000)
    assert pw_input.is_visible()
    assert edge_page.page_errors == []
    assert edge_page.server_5xx_errors == []

    # Re-login with valid password succeeds cleanly
    login_via_edge_modal(page, e2e_server.base_url, e2e_server.admin_password)
    assert not pw_input.is_visible()


@pytest.mark.browser
def test_e2e7_playwright_wrong_password_shows_chinese_error(
    edge_page, e2e_server
) -> None:
    """E2E7-T2-04: Submitting wrong password keeps modal open and shows Chinese error."""
    page = edge_page.page
    page.goto(e2e_server.base_url + "/", wait_until="networkidle")

    pw_input = page.locator('input[type="password"]').first
    pw_input.wait_for(state="visible", timeout=5000)
    pw_input.fill("wrong_pw")

    submit_btn = page.locator(
        'form button[type="submit"], button:has-text("登录"), button:has-text("进入")'
    ).first
    if submit_btn.count() > 0 and submit_btn.is_visible():
        submit_btn.click()
    else:
        pw_input.press("Enter")

    page.wait_for_timeout(400)
    assert pw_input.is_visible()
    body_text = page.inner_text("body")
    assert re.search(r"(错误|不正确|失败|无效|密码)", body_text) is not None
    assert edge_page.page_errors == []
    assert edge_page.server_5xx_errors == []


@pytest.mark.browser
def test_e2e7_css_prefers_reduced_motion_and_edge_emulation(
    e2e_unauth_client, e2e_server, edge_browser
) -> None:
    """E2E7-T2-05: CSS defines prefers-reduced-motion and Edge renders cleanly with reduce."""
    css_resp = e2e_unauth_client.get("/styles.css", auth=False)
    assert css_resp.status_code == 200
    assert "prefers-reduced-motion" in css_resp.text

    context = edge_browser.new_context(
        viewport={"width": 1440, "height": 900}, reduced_motion="reduce"
    )
    console_errors: list[str] = []
    page_errors: list[str] = []
    server_5xx_errors: list[str] = []
    try:
        page = context.new_page()
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text)
            if msg.type == "error"
            else None,
        )
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        page.on(
            "response",
            lambda resp: server_5xx_errors.append(f"{resp.status} {resp.url}")
            if isinstance(getattr(resp, "status", None), int) and resp.status >= 500
            else None,
        )

        login_via_edge_modal(
            page, e2e_server.base_url, e2e_server.admin_password
        )
        for label in CHINESE_MODULES:
            switch_edge_module(page, label)
            page.wait_for_timeout(120)

        assert console_errors == []
        assert page_errors == []
        assert server_5xx_errors == []
    finally:
        context.close()


@pytest.mark.browser
def test_e2e7_playwright_xss_dom_safety_in_chat_and_contacts(
    edge_page, e2e_client, e2e_server, e2e_restore_settings
) -> None:
    """E2E7-T2-06: XSS tags in chat messages render safely escaped across Module 1 & 2."""
    e2e_client.configure_fast_mock(debounce_seconds=0, contact_cooldown_seconds=0)
    cid = _uid("e2e7_xss")
    nickname = f"XSS防注入_{uuid4().hex[:4]}"
    e2e_client.create_contact(cid, nickname=nickname)

    xss_payload = '<img src=x onerror="window.__xss=1"><script>window.__xss=1</script>'
    e2e_client.mock_send(cid, xss_payload)

    page = edge_page.page
    dialogs: list[str] = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))

    login_via_edge_modal(page, e2e_server.base_url, e2e_server.admin_password)
    switch_edge_module(page, "模拟微信聊天")

    contact_btn = page.get_by_text(nickname).first
    contact_btn.wait_for(state="visible", timeout=5000)
    contact_btn.click()
    page.wait_for_timeout(300)

    assert page.evaluate("() => window.__xss") is None
    assert dialogs == []
    assert "<script>window.__xss=1</script>" in page.inner_text("body")

    switch_edge_module(page, "客户与聊天记录")
    page.wait_for_timeout(300)
    assert page.evaluate("() => window.__xss") is None
    assert dialogs == []
    assert edge_page.console_errors == []
    assert edge_page.page_errors == []
    assert edge_page.server_5xx_errors == []


@pytest.mark.browser
def test_e2e7_playwright_empty_text_blocked_and_non_text_allowed_ui(
    edge_page, e2e_client, e2e_server, e2e_restore_settings
) -> None:
    """E2E7-T2-07: UI blocks empty text sends while allowing empty-content image fallback."""
    e2e_client.configure_fast_mock(debounce_seconds=0, contact_cooldown_seconds=0)
    cid = _uid("e2e7_uint")
    nickname = f"非文字界面_{uuid4().hex[:4]}"
    e2e_client.create_contact(cid, nickname=nickname)

    page = edge_page.page
    login_via_edge_modal(page, e2e_server.base_url, e2e_server.admin_password)
    switch_edge_module(page, "模拟微信聊天")

    session_item = page.get_by_text(nickname).first
    session_item.wait_for(state="visible", timeout=5000)
    session_item.click()
    page.wait_for_timeout(200)

    textarea = page.locator("textarea").first
    textarea.wait_for(state="visible", timeout=5000)
    textarea.fill("")

    send_btn = page.locator('button:has-text("发送")').first
    send_btn.click()
    page.wait_for_timeout(300)

    assert len(e2e_client.get_contact_messages(cid)["messages"]) == 0
    assert edge_page.page_errors == []

    msg_type_select = page.locator('select:has(option[value="image"])').first
    msg_type_select.select_option("image")
    textarea.fill("")
    send_btn.click()

    deadline = 5.0
    elapsed = 0.0
    msgs = []
    while elapsed < deadline:
        msgs = e2e_client.get_contact_messages(cid)["messages"]
        if any(m.get("role") == "assistant" for m in msgs):
            break
        page.wait_for_timeout(150)
        elapsed += 0.15

    assistant_msgs = [m for m in msgs if m.get("role") == "assistant"]
    assert len(assistant_msgs) >= 1, "Expected polite fallback reply after image send"
    fallback_text = assistant_msgs[-1]["content"]
    # 服务端已落库 ≠ 前端已重绘（两次独立进程的往返，先后顺序无法保证）。
    # 这里只给前端一个最多 3s 的等待窗口，断言本身不变：那条兜底回复必须出现在页面上。
    page.wait_for_function(
        "(text) => document.body.innerText.includes(text)", arg=fallback_text, timeout=3000
    )
    assert fallback_text in page.inner_text("body")
    assert edge_page.console_errors == []
    assert edge_page.page_errors == []
    assert edge_page.server_5xx_errors == []
