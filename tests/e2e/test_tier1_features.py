"""Tier 1 (Feature Coverage) opaque-box E2E tests for wechat-ai-cs.

Covers 49 isolated happy-path feature tests (7 per feature area across
E2E-1 through E2E-7) strictly via public HTTP APIs, filesystem/packaging
inspection, ephemeral webhook callbacks, and headless Microsoft Edge.
Zero imports from ``app.*``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.e2e.helpers import (
    assert_start_bat_valid,
    assert_workspace_clean,
    inspect_start_bat,
    login_via_edge_modal,
    send_rapid_messages_concurrently,
    switch_edge_module,
)

pytestmark = pytest.mark.tier1


def _uid(prefix: str = "e2e_t1") -> str:
    return f"{prefix}_{uuid4().hex[:8]}"


# ===========================================================================
# Area E2E-1: Startup, Packaging & Auth (7 Tests)
# ===========================================================================


def test_e2e1_workspace_root_hygiene(
    e2e_workspace_root: Path,
    e2e_project_root: Path,
) -> None:
    """E2E1-T1-01: Workspace root stays clean and project root has core artifacts."""
    assert_workspace_clean()

    allowed_root_files = {"AGENTS.md", "TEAM_MISSION_AND_BOUNDARIES.md"}
    root_files = {
        entry.name
        for entry in e2e_workspace_root.iterdir()
        if entry.is_file()
    }
    assert root_files.issubset(allowed_root_files)

    expected_project_entries = {"requirements.txt", "start.bat", "README.md", "app", "web"}
    project_entries = {entry.name for entry in e2e_project_root.iterdir()}
    assert expected_project_entries.issubset(project_entries)


def test_e2e1_start_bat_structure(e2e_project_root: Path) -> None:
    """E2E1-T1-02: start.bat uses UTF-8 no-BOM, CRLF, py -3, .venv, uvicorn, and pause."""
    bat_path = e2e_project_root / "start.bat"
    assert bat_path.is_file()

    report = inspect_start_bat(bat_path)
    assert report.exists is True
    assert_start_bat_valid(bat_path)

    raw = bat_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in raw
    text = raw.decode("utf-8")
    lower = text.lower()
    for token in (
        "@echo off",
        "chcp 65001",
        "pythonutf8=1",
        "cd /d",
        "py -3",
        ".venv",
        "requirements.txt",
        "uvicorn",
        "127.0.0.1",
        "8000",
        "pause",
    ):
        assert token in lower, f"Missing expected token {token!r} in start.bat"


def test_e2e1_readme_beginner_sections(e2e_project_root: Path) -> None:
    """E2E1-T1-03: README.md provides beginner Chinese setup, LLM, import, webhook, and pytest docs."""
    readme_path = e2e_project_root / "README.md"
    assert readme_path.is_file()
    text = readme_path.read_text(encoding="utf-8")
    assert len(text.strip()) > 200

    lower = text.lower()
    assert "start.bat" in text
    assert "127.0.0.1:8000" in text
    assert (
        "wechat_ai_admin_password" in lower
        or "admin123" in lower
        or "管理员密码" in text
    )
    assert "mock" in lower
    assert "deepseek" in lower
    assert "webhook" in lower
    assert "/api/webhook/inbound" in text
    assert "聊天记录" in text or "导入" in text
    assert "pytest" in lower


def test_e2e1_health_endpoint_public(e2e_unauth_client: Any) -> None:
    """E2E1-T1-04: GET /api/health is publicly accessible and matches exact contract."""
    resp = e2e_unauth_client.get("/api/health", auth=False)
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "version": "1.0.0"}


def test_e2e1_auth_login_valid_password(e2e_unauth_client: Any) -> None:
    """E2E1-T1-05: POST /api/auth/login with default password issues a Bearer token."""
    resp = e2e_unauth_client.post(
        "/api/auth/login",
        json={"password": "admin123"},
        auth=False,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data.get("token"), str) and len(data["token"]) > 0
    assert data.get("token_type") == "bearer"
    assert isinstance(data.get("expires_in"), int) and data["expires_in"] > 0


def test_e2e1_auth_me_with_bearer_token(e2e_client: Any) -> None:
    """E2E1-T1-06: GET /api/auth/me returns authenticated=True with valid Bearer token."""
    resp = e2e_client.get("/api/auth/me")
    assert resp.status_code == 200
    assert resp.json() == {"authenticated": True}


def test_e2e1_protected_routes_accept_valid_token(e2e_client: Any) -> None:
    """E2E1-T1-07: Core Bearer-protected routes accept authenticated client."""
    checks = [
        ("/api/settings", "rules"),
        ("/api/contacts", "contacts"),
        ("/api/knowledge/presets", "presets"),
        ("/api/stats", "total_messages"),
    ]
    for route, expected_key in checks:
        resp = e2e_client.get(route)
        assert resp.status_code == 200, f"{route} returned {resp.status_code}: {resp.text}"
        payload = resp.json()
        assert isinstance(payload, dict)
        assert expected_key in payload, f"{expected_key!r} missing in {route} response"


# ===========================================================================
# Area E2E-2: Knowledge Presets, CRUD, File Upload & Chinese FTS5 Search (7 Tests)
# ===========================================================================


def test_e2e2_list_three_preset_packs(e2e_client: Any) -> None:
    """E2E2-T1-01: GET /api/knowledge/presets returns all 3 built-in Chinese packs."""
    resp = e2e_client.get("/api/knowledge/presets")
    assert resp.status_code == 200
    presets = resp.json()["presets"]
    assert isinstance(presets, list) and len(presets) >= 3

    by_id = {pack["id"]: pack for pack in presets}
    assert {"ecommerce_cs", "high_eq_group", "business_lead"}.issubset(by_id.keys())
    for pack_id in ("ecommerce_cs", "high_eq_group", "business_lead"):
        pack = by_id[pack_id]
        assert isinstance(pack.get("name"), str) and pack["name"].strip()
        assert isinstance(pack.get("description"), str) and pack["description"].strip()
        assert isinstance(pack.get("count"), int) and pack["count"] > 0


def test_e2e2_import_preset_packs_both_endpoints(e2e_fresh_client: Any) -> None:
    """E2E2-T1-02: Both POST preset endpoints import FAQ and style_pair entries cleanly."""
    r1 = e2e_fresh_client.post("/api/knowledge/presets", json={"pack_id": "ecommerce_cs"})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["pack_id"] == "ecommerce_cs"
    assert d1["inserted"] > 0
    assert d1["skipped"] >= 0

    r2 = e2e_fresh_client.post("/api/knowledge/presets/high_eq_group/import")
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["pack_id"] == "high_eq_group"
    assert d2["inserted"] > 0
    assert d2["skipped"] >= 0

    r3 = e2e_fresh_client.post("/api/knowledge/presets", json={"pack_id": "business_lead"})
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["pack_id"] == "business_lead"
    assert d3["inserted"] > 0
    assert d3["skipped"] >= 0

    kb_resp = e2e_fresh_client.get("/api/knowledge", params={"limit": 200})
    assert kb_resp.status_code == 200
    item_types = {item["item_type"] for item in kb_resp.json()["items"]}
    assert "faq" in item_types
    assert "style_pair" in item_types


def test_e2e2_faq_and_doc_crud_lifecycle(e2e_client: Any) -> None:
    """E2E2-T1-03: Create, list, and delete FAQ and doc knowledge items."""
    tag = _uid("kb")

    for item_type, title, content, tags in (
        ("faq", f"电子发票如何申请_{tag}", "下单后在订单详情点击申请开票即可", "发票"),
        ("doc", f"售后服务说明_{tag}", "收到商品后如有问题请联系在线客服登记处理", "售后"),
    ):
        create_resp = e2e_client.post(
            "/api/knowledge",
            json={
                "item_type": item_type,
                "title": title,
                "content": content,
                "tags": tags,
            },
        )
        assert create_resp.status_code == 200
        created = create_resp.json()["item"]
        item_id = created["id"]
        assert created["item_type"] == item_type
        assert created["title"] == title

        list_resp = e2e_client.get(
            "/api/knowledge",
            params={"item_type": item_type, "limit": 500},
        )
        assert list_resp.status_code == 200
        assert any(it["id"] == item_id for it in list_resp.json()["items"])

        del_resp = e2e_client.delete(f"/api/knowledge/{item_id}")
        assert del_resp.status_code == 200
        assert del_resp.json() == {"deleted": True}

        list_after = e2e_client.get(
            "/api/knowledge",
            params={"item_type": item_type, "limit": 500},
        )
        assert list_after.status_code == 200
        assert all(it["id"] != item_id for it in list_after.json()["items"])


def test_e2e2_style_pair_crud(e2e_client: Any) -> None:
    """E2E2-T1-04: Create, list, and delete a style_pair knowledge item."""
    tag = _uid("sp")
    create_resp = e2e_client.post(
        "/api/knowledge",
        json={
            "item_type": "style_pair",
            "title": f"能便宜点吗_{tag}",
            "content": "亲亲这已经是活动最低价啦，现在下单送运费险哦~",
        },
    )
    assert create_resp.status_code == 200
    item = create_resp.json()["item"]
    item_id = item["id"]
    assert item["item_type"] == "style_pair"

    list_resp = e2e_client.get(
        "/api/knowledge",
        params={"item_type": "style_pair", "limit": 500},
    )
    assert list_resp.status_code == 200
    assert any(it["id"] == item_id for it in list_resp.json()["items"])

    del_resp = e2e_client.delete(f"/api/knowledge/{item_id}")
    assert del_resp.status_code == 200
    assert del_resp.json() == {"deleted": True}


def test_e2e2_upload_markdown_document_chunking(e2e_client: Any) -> None:
    """E2E2-T1-05: Multipart upload of a multi-section Markdown file chunks into doc items."""
    tag = _uid("md")
    sec1_body = (f"物流发货规则说明（批次{tag}）：当天16点前付款订单当日由杭州仓发出，"
                 "默认中通或顺丰快递配送，偏远地区时效顺延一天。") * 6
    sec2_body = (f"售后退换细则说明（批次{tag}）：支持7天无理由退换货服务，"
                 "商品保持吊牌完整不影响二次销售即可极速退款。") * 6
    md_text = f"# 物流发货规则\n\n{sec1_body}\n\n# 售后退换细则\n\n{sec2_body}\n"
    assert len(md_text.encode("utf-8")) >= 1000

    resp = e2e_client.upload_file(
        "/api/knowledge",
        filename=f"guide_{tag}.md",
        content=md_text,
        data={"item_type": "doc"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["inserted"] >= 2

    list_resp = e2e_client.get(
        "/api/knowledge",
        params={"item_type": "doc", "limit": 500},
    )
    assert list_resp.status_code == 200
    matching_text = " ".join(
        f"{it.get('title', '')} {it.get('content', '')}"
        for it in list_resp.json()["items"]
        if tag in it.get("content", "") or tag in it.get("title", "")
    )
    assert "物流" in matching_text
    assert "退换" in matching_text


def test_e2e2_upload_csv_and_json_knowledge_docs(e2e_client: Any) -> None:
    """E2E2-T1-06: Multipart upload of CSV and JSON knowledge files ingests structured items."""
    tag = _uid("kbfile")
    csv_text = (
        "question,answer\n"
        f"会员日活动规则_{tag},每月8号会员日全场满200减30元\n"
        f"礼品盒包装说明_{tag},下单备注礼盒即可免费附赠手提袋\n"
    )
    r_csv = e2e_client.upload_file(
        "/api/knowledge",
        filename=f"faq_{tag}.csv",
        content=csv_text,
        content_type="text/csv; charset=utf-8",
    )
    assert r_csv.status_code == 200
    assert r_csv.json()["inserted"] >= 2

    json_text = json.dumps(
        [{"title": f"保修期_{tag}", "content": f"整机质保两年_{tag}"}],
        ensure_ascii=False,
    )
    r_json = e2e_client.upload_file(
        "/api/knowledge",
        filename=f"kb_{tag}.json",
        content=json_text,
        content_type="application/json; charset=utf-8",
    )
    assert r_json.status_code == 200
    assert r_json.json()["inserted"] >= 1

    list_resp = e2e_client.get("/api/knowledge", params={"limit": 500})
    assert list_resp.status_code == 200
    all_text = " ".join(
        f"{it.get('title', '')} {it.get('content', '')}"
        for it in list_resp.json()["items"]
    )
    assert f"会员日活动规则_{tag}" in all_text
    assert f"保修期_{tag}" in all_text


def test_e2e2_chinese_fts5_search_short_and_long_terms(e2e_fresh_client: Any) -> None:
    """E2E2-T1-07: FTS5 search matches 2-char and 3-char Chinese queries across faq and style_pair."""
    r_faq = e2e_fresh_client.post(
        "/api/knowledge",
        json={
            "item_type": "faq",
            "title": "退换货政策",
            "content": "支持7天无理由退换货，极速退款",
        },
    )
    assert r_faq.status_code == 200

    r_style = e2e_fresh_client.post(
        "/api/knowledge",
        json={
            "item_type": "style_pair",
            "title": "什么时候发货",
            "content": "当天16点前下单当天发出",
        },
    )
    assert r_style.status_code == 200

    s_2char = e2e_fresh_client.get("/api/knowledge/search", params={"q": "退换", "top_k": 5})
    assert s_2char.status_code == 200
    d_2char = s_2char.json()
    assert "faq_hits" in d_2char and "style_hits" in d_2char
    assert any("退换货" in (h.get("title", "") + h.get("content", "")) for h in d_2char["faq_hits"])

    s_3char = e2e_fresh_client.get("/api/knowledge/search", params={"q": "退换货", "top_k": 5})
    assert s_3char.status_code == 200
    d_3char = s_3char.json()
    assert any("退换货" in (h.get("title", "") + h.get("content", "")) for h in d_3char["faq_hits"])

    s_ship = e2e_fresh_client.get("/api/knowledge/search", params={"q": "发货", "top_k": 5})
    assert s_ship.status_code == 200
    d_ship = s_ship.json()
    assert any("发货" in (h.get("title", "") + h.get("content", "")) for h in d_ship["style_hits"])


# ===========================================================================
# Area E2E-3: Contacts, List/Pause Settings, History Import & Memory Summary (7 Tests)
# ===========================================================================


def test_e2e3_create_and_list_contacts(e2e_client: Any) -> None:
    """E2E3-T1-01: POST /api/contacts creates DM & Group contacts reflected in GET /api/contacts."""
    dm_id = _uid("dm")
    grp_id = _uid("grp")

    dm = e2e_client.create_contact(dm_id, nickname="客户小王", is_group=False, list_type="normal")
    grp = e2e_client.create_contact(grp_id, nickname="产品交流群", is_group=True, list_type="normal")

    assert dm["contact_id"] == dm_id
    assert grp["contact_id"] == grp_id

    resp = e2e_client.get("/api/contacts")
    assert resp.status_code == 200
    by_id = {c["contact_id"]: c for c in resp.json()["contacts"]}

    assert dm_id in by_id
    assert bool(by_id[dm_id]["is_group"]) is False
    assert by_id[dm_id]["nickname"] == "客户小王"

    assert grp_id in by_id
    assert bool(by_id[grp_id]["is_group"]) is True
    assert by_id[grp_id]["nickname"] == "产品交流群"


def test_e2e3_get_contact_messages_history(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E3-T1-02: GET /api/contacts/{id}/messages returns persisted user and assistant turns."""
    e2e_client.configure_fast_mock(debounce_seconds=0.0, contact_cooldown_seconds=0.0)
    dm_id = _uid("dm_hist")
    e2e_client.create_contact(dm_id, nickname="现货咨询客户")

    send_res = e2e_client.mock_send(dm_id, "请问有现货吗")
    assert send_res["replied"] is True

    hist = e2e_client.get_contact_messages(dm_id, limit=100)
    assert hist["contact"]["contact_id"] == dm_id
    messages = hist["messages"]
    assert len(messages) >= 2
    assert messages[0]["role"] == "user"
    assert "请问有现货吗" in messages[0]["content"]
    assert messages[1]["role"] == "assistant"
    assert messages[1]["content"].strip()


def test_e2e3_toggle_contact_list_type_and_ai_paused_patch_and_put(
    e2e_client: Any,
) -> None:
    """E2E3-T1-03: Both PATCH and PUT /api/contacts/{id}/settings update list_type and ai_paused."""
    cid = _uid("toggle")
    e2e_client.create_contact(cid, nickname="切换测试")

    r_patch = e2e_client.patch(
        f"/api/contacts/{cid}/settings",
        json={"list_type": "whitelist", "ai_paused": True},
    )
    assert r_patch.status_code == 200
    c_patch = r_patch.json()["contact"]
    assert c_patch["list_type"] == "whitelist"
    assert bool(c_patch["ai_paused"]) is True

    r_put = e2e_client.put(
        f"/api/contacts/{cid}/settings",
        json={"list_type": "normal", "ai_paused": False},
    )
    assert r_put.status_code == 200
    c_put = r_put.json()["contact"]
    assert c_put["list_type"] == "normal"
    assert bool(c_put["ai_paused"]) is False


def test_e2e3_import_chat_history_txt_with_style_extraction(e2e_client: Any) -> None:
    """E2E3-T1-04: JSON TXT history import inserts messages and extracts style_pair items."""
    cid = _uid("imp_txt")
    tag = _uid("txttag")
    raw_text = (
        f"客户: 请问发货需要多久？_{tag}\n"
        f"客服: 亲，当天16点前下单当天发出哦~_{tag}\n"
        f"客户: 支持7天无理由退货吗？_{tag}\n"
        f"客服: 支持的，不影响二次销售均可退换呢_{tag}\n"
        f"客户: 运费险怎么算？_{tag}\n"
        f"客服: 本店下单自动赠送运费险，退换无忧~_{tag}\n"
    )

    resp = e2e_client.post(
        "/api/import/chat-history",
        json={
            "contact_id": cid,
            "fmt": "txt",
            "extract_style_pairs": True,
            "raw_text": raw_text,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["inserted_messages"] >= 6
    assert data["skipped_duplicates"] == 0
    assert data["extracted_style_pairs"] >= 2
    assert data["contact_id"] == cid

    kb_resp = e2e_client.get(
        "/api/knowledge",
        params={"item_type": "style_pair", "limit": 500},
    )
    assert kb_resp.status_code == 200
    assert any(
        tag in (it.get("title", "") + it.get("content", ""))
        for it in kb_resp.json()["items"]
    )


def test_e2e3_import_chat_history_csv_and_json_multipart(e2e_client: Any) -> None:
    """E2E3-T1-05: Multipart CSV and JSON chat history uploads import messages and extract styles."""
    tag = _uid("mpimp")
    cid_csv = _uid("imp_csv")
    cid_json = _uid("imp_json")

    csv_content = (
        "sender_name,role,content,created_at\n"
        f"小李,user,请问保修多久？_{tag},2026-01-01 10:00:00\n"
        f"客服,assistant,整机质保一年哦_{tag},2026-01-01 10:01:00\n"
    )
    r_csv = e2e_client.upload_file(
        "/api/import/chat-history",
        filename=f"history_{tag}.csv",
        content=csv_content,
        content_type="text/csv; charset=utf-8",
        data={
            "contact_id": cid_csv,
            "fmt": "csv",
            "extract_style_pairs": "true",
        },
    )
    assert r_csv.status_code == 200
    d_csv = r_csv.json()
    assert d_csv["inserted_messages"] >= 2
    assert d_csv["extracted_style_pairs"] >= 1
    assert len(e2e_client.get_contact_messages(cid_csv)["messages"]) >= 2

    json_content = json.dumps(
        [
            {"role": "user", "sender_name": "小赵", "content": f"可以开发票吗？_{tag}"},
            {
                "role": "assistant",
                "sender_name": "客服",
                "content": f"可以的，支持电子普票和专票_{tag}",
            },
        ],
        ensure_ascii=False,
    )
    r_json = e2e_client.upload_file(
        "/api/import/chat-history",
        filename=f"history_{tag}.json",
        content=json_content,
        content_type="application/json; charset=utf-8",
        data={
            "contact_id": cid_json,
            "fmt": "json",
            "extract_style_pairs": "true",
        },
    )
    assert r_json.status_code == 200
    d_json = r_json.json()
    assert d_json["inserted_messages"] >= 2
    assert d_json["extracted_style_pairs"] >= 1
    assert len(e2e_client.get_contact_messages(cid_json)["messages"]) >= 2


def test_e2e3_contact_memory_summary_auto_updates(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E3-T1-06: Multi-turn informative DM messages populate contact memory summary."""
    e2e_client.configure_fast_mock(debounce_seconds=0.0, contact_cooldown_seconds=0.0)
    cid = _uid("mem")
    e2e_client.create_contact(cid, nickname="陈女士")

    r1 = e2e_client.mock_send(cid, "你好我是陈女士，想了解冬季羊绒大衣")
    assert r1["replied"] is True
    r2 = e2e_client.mock_send(cid, "我平时穿M码，偏好浅驼色")
    assert r2["replied"] is True

    summary_debug = r2["debug"].get("contact_summary", "")
    assert isinstance(summary_debug, str) and len(summary_debug.strip()) > 0

    contact_info = e2e_client.get_contact_messages(cid)["contact"]
    assert isinstance(contact_info.get("summary"), str) and len(contact_info["summary"].strip()) > 0


def test_e2e3_dm_whitelist_and_blacklist_enforcement(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E3-T1-07: Whitelist mode allows whitelist-only and blacklist always suppresses."""
    e2e_client.configure_fast_mock(debounce_seconds=0.0, contact_cooldown_seconds=0.0)

    c_white = _uid("white")
    c_normal = _uid("norm")
    c_black = _uid("black")
    e2e_client.create_contact(c_white, nickname="白名单客户", list_type="whitelist")
    e2e_client.create_contact(c_normal, nickname="普通客户", list_type="normal")
    e2e_client.create_contact(c_black, nickname="黑名单客户", list_type="blacklist")

    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        dm_list_mode="whitelist",
    )
    res_white = e2e_client.mock_send(c_white, "请问营业时间是几点？")
    assert res_white["replied"] is True

    res_normal = e2e_client.mock_send(c_normal, "请问营业时间是几点？")
    assert res_normal["replied"] is False
    assert res_normal["suppressed_reason"] == "not_in_whitelist"

    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        dm_list_mode="all",
    )
    res_black = e2e_client.mock_send(c_black, "请问营业时间是几点？")
    assert res_black["replied"] is False
    assert res_black["suppressed_reason"] == "blacklist"


# ===========================================================================
# Area E2E-4: Mock DM, Debounce, Multi-Turn, Non-Text & Feedback (7 Tests)
# ===========================================================================


def test_e2e4_mock_dm_basic_reply_and_debug_schema(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E4-T1-01: POST /api/mock/send returns full reply and debug schema."""
    e2e_client.configure_fast_mock(debounce_seconds=0.0, contact_cooldown_seconds=0.0)
    e2e_client.post(
        "/api/knowledge",
        json={
            "item_type": "faq",
            "title": f"发货时效_{_uid()}",
            "content": "一般下单后48小时内发货，江浙沪次日达。",
        },
    )

    cid = _uid("dm_basic")
    res = e2e_client.mock_send(cid, "请问发货一般几天到？")
    assert res["replied"] is True
    assert isinstance(res["reply"], str) and len(res["reply"].strip()) > 0
    assert res["suppressed_reason"] is None

    debug = res["debug"]
    expected_keys = {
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
    assert expected_keys.issubset(debug.keys())
    assert debug["merged_count"] == 1
    assert debug["blocked_by_guardrail"] is False
    assert isinstance(debug["model"], str) and len(debug["model"]) > 0
    assert isinstance(debug["latency_ms"], int) and debug["latency_ms"] >= 0
    assert isinstance(debug["total_tokens"], int) and debug["total_tokens"] >= 0


def test_e2e4_mock_dm_multi_turn_history_persistence(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E4-T1-02: Sequential multi-turn DMs persist alternating user and assistant messages."""
    e2e_client.configure_fast_mock(debounce_seconds=0.0, contact_cooldown_seconds=0.0)
    cid = _uid("multiturn")

    turns = ["你好", "有蓝色款吗", "帮我推荐尺码"]
    for text in turns:
        res = e2e_client.mock_send(cid, text)
        assert res["replied"] is True

    messages = e2e_client.get_contact_messages(cid)["messages"]
    assert len(messages) >= 6
    roles = [m["role"] for m in messages[:6]]
    assert roles == ["user", "assistant", "user", "assistant", "user", "assistant"]


def test_e2e4_mock_dm_debounce_merges_consecutive_messages(
    e2e_client: Any,
    e2e_server: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E4-T1-03: Concurrent rapid DM messages within debounce window merge into one reply."""
    e2e_client.configure_fast_mock(debounce_seconds=0.8, contact_cooldown_seconds=0.0)
    cid = _uid("debounce")
    token = e2e_client.token or e2e_client.login_or_raise(e2e_server.admin_password)

    results = send_rapid_messages_concurrently(
        e2e_server.base_url,
        token,
        cid,
        ["你好", "请问支持7天退货吗"],
        delay_between=0.1,
    )
    assert len(results) == 2

    replied_results = [r for r in results if r["replied"] is True]
    suppressed_results = [r for r in results if r["replied"] is False]
    assert len(replied_results) == 1
    assert len(suppressed_results) == 1

    assert replied_results[0]["debug"]["merged_count"] >= 2
    reason = (suppressed_results[0].get("suppressed_reason") or "").lower()
    assert "debounce" in reason

    messages = e2e_client.get_contact_messages(cid)["messages"]
    user_contents = [m["content"] for m in messages if m["role"] == "user"]
    assistant_msgs = [m for m in messages if m["role"] == "assistant"]
    assert any("你好" in c for c in user_contents)
    assert any("请问支持7天退货吗" in c for c in user_contents)
    assert len(assistant_msgs) == 1


def test_e2e4_mock_dm_non_text_fallback_image_voice_file(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E4-T1-04: Image, voice, and file messages trigger configured polite non-text fallback."""
    e2e_client.configure_fast_mock(debounce_seconds=0.0, contact_cooldown_seconds=0.0)
    expected_fallback = e2e_client.get_settings()["rules"]["non_text_fallback_reply"]
    assert isinstance(expected_fallback, str) and len(expected_fallback.strip()) > 0

    cid = _uid("nontext")
    for msg_type in ("image", "voice", "file"):
        res = e2e_client.mock_send(
            cid,
            content="",
            msg_type=msg_type,
            media_url=f"https://example.com/{msg_type}.bin",
        )
        assert res["replied"] is True
        assert res["reply"] == expected_fallback


def test_e2e4_mock_dm_ai_paused_suppresses_then_resume_replies(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E4-T1-05: Pausing contact suppresses replies while logging inbound; resuming restores replies."""
    e2e_client.configure_fast_mock(debounce_seconds=0.0, contact_cooldown_seconds=0.0)
    cid = _uid("pause")
    e2e_client.create_contact(cid, nickname="人工接管测试")

    e2e_client.update_contact_settings(cid, ai_paused=True)
    res_paused = e2e_client.mock_send(cid, "我需要人工客服处理一下")
    assert res_paused["replied"] is False
    assert res_paused["suppressed_reason"] == "ai_paused"

    msgs_while_paused = e2e_client.get_contact_messages(cid)["messages"]
    assert any(
        m["role"] == "user" and "我需要人工客服处理一下" in m["content"]
        for m in msgs_while_paused
    )

    e2e_client.update_contact_settings(cid, ai_paused=False)
    res_resumed = e2e_client.mock_send(cid, "现在恢复自动回复了吗？")
    assert res_resumed["replied"] is True


def test_e2e4_learning_feedback_like_saves_style_pair(e2e_fresh_client: Any) -> None:
    """E2E4-T1-06: Positive like feedback stores a style_pair searchable via FTS5."""
    cid = _uid("like")
    resp = e2e_fresh_client.post(
        "/api/learning/feedback",
        json={
            "account_id": "default_bot",
            "contact_id": cid,
            "action": "like",
            "question": "有会员折扣吗",
            "reply": "老客户下单享9折优惠哦~",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["saved"] is True
    assert data["item"]["item_type"] == "style_pair"

    search_resp = e2e_fresh_client.get(
        "/api/knowledge/search",
        params={"q": "会员折扣", "top_k": 5},
    )
    assert search_resp.status_code == 200
    style_hits = search_resp.json()["style_hits"]
    assert any("9折优惠" in hit.get("content", "") for hit in style_hits)


def test_e2e4_learning_feedback_correct_teaches_new_reply(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E4-T1-07: Correction feedback teaches a new style_pair hit on subsequent DM query."""
    e2e_client.configure_fast_mock(debounce_seconds=0.0, contact_cooldown_seconds=0.0)
    cid = _uid("correct")
    tag = _uid("spring")
    taught_reply = f"春节期间正常接单，初四起按付款顺序发出_{tag}"

    fb_resp = e2e_client.post(
        "/api/learning/feedback",
        json={
            "account_id": "default_bot",
            "contact_id": cid,
            "action": "correct",
            "question": "春节期间发货吗",
            "reply": taught_reply,
        },
    )
    assert fb_resp.status_code == 200
    assert fb_resp.json()["saved"] is True

    send_res = e2e_client.mock_send(cid, "请问春节期间发货吗")
    assert send_res["replied"] is True
    style_hits = send_res["debug"]["style_hits"]
    assert len(style_hits) >= 1
    assert any(taught_reply in hit.get("content", "") for hit in style_hits)


# ===========================================================================
# Area E2E-5: Mock Group @ Mention, P2 Judge, Cooldown & Candidates (7 Tests)
# ===========================================================================


def test_e2e5_group_at_mention_flag_always_replies(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E5-T1-01: Group message with is_mentioned=True always receives an AI reply."""
    e2e_client.configure_fast_mock(debounce_seconds=0.0, contact_cooldown_seconds=0.0)
    gid = _uid("grp_at")
    e2e_client.create_contact(gid, nickname="VIP交流群", is_group=True)

    res = e2e_client.mock_send(
        gid,
        "帮我看看这个套餐",
        is_group=True,
        is_mentioned=True,
        sender_name="群友A",
    )
    assert res["replied"] is True
    assert isinstance(res["reply"], str) and len(res["reply"].strip()) > 0


def test_e2e5_group_at_alias_in_text_triggers_mention_reply(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E5-T1-02: Typing @<alias> in group text triggers mention reply even if flag is False."""
    e2e_client.update_settings(
        {
            "bot_aliases": ["小助手", "AI客服"],
            "rules": {
                "debounce_seconds": 0.0,
                "contact_cooldown_seconds": 0.0,
                "reply_delay_min_ms": 0,
                "reply_delay_max_ms": 0,
            },
        }
    )
    gid = _uid("grp_alias")
    e2e_client.create_contact(gid, nickname="别名测试群", is_group=True)

    res = e2e_client.mock_send(
        gid,
        "@小助手 请问营业时间是几点？",
        is_group=True,
        is_mentioned=False,
        sender_name="群友B",
    )
    assert res["replied"] is True
    assert isinstance(res["reply"], str) and len(res["reply"].strip()) > 0


def test_e2e5_group_p2_unmentioned_business_question_replies(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E5-T1-03: Unmentioned business question in group triggers P2 judge reply."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        p2_group_judge_enabled=True,
        p2_judge_threshold=0.65,
        p2_group_cooldown_seconds=60.0,
    )
    gid = _uid("grp_p2_biz")
    e2e_client.create_contact(gid, nickname="售前群", is_group=True)

    res = e2e_client.mock_send(
        gid,
        "请问这款多少钱，支持退换货吗？",
        is_group=True,
        is_mentioned=False,
        sender_name="群友C",
    )
    assert res["replied"] is True
    assert res["debug"]["judge_score"] is not None
    assert res["debug"]["judge_score"] >= 0.65
    assert isinstance(res["debug"]["judge_reason"], str) and len(res["debug"]["judge_reason"].strip()) > 0


def test_e2e5_group_p2_unmentioned_casual_chat_skips(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E5-T1-04: Unmentioned casual group chatter is skipped by P2 judge."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        p2_group_judge_enabled=True,
        p2_judge_threshold=0.65,
        p2_group_cooldown_seconds=60.0,
    )
    gid = _uid("grp_p2_casual")
    e2e_client.create_contact(gid, nickname="闲聊群", is_group=True)

    res = e2e_client.mock_send(
        gid,
        "哈哈哈今晚吃啥好呢",
        is_group=True,
        is_mentioned=False,
        sender_name="群友D",
    )
    assert res["replied"] is False
    assert res["suppressed_reason"] == "p2_judge_skip"
    assert res["debug"]["judge_score"] is not None
    assert res["debug"]["judge_score"] < 0.65


def test_e2e5_group_p2_cooldown_suppresses_followup_unmentioned(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E5-T1-05: Active P2 group cooldown suppresses immediate second unmentioned question."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        p2_group_judge_enabled=True,
        p2_judge_threshold=0.65,
        p2_group_cooldown_seconds=60.0,
    )
    gid = _uid("grp_p2_cd")
    e2e_client.create_contact(gid, nickname="冷却测试群", is_group=True)

    r1 = e2e_client.mock_send(
        gid,
        "请问怎么下单？",
        is_group=True,
        is_mentioned=False,
        sender_name="群友E",
    )
    assert r1["replied"] is True

    r2 = e2e_client.mock_send(
        gid,
        "支持微信支付吗？",
        is_group=True,
        is_mentioned=False,
        sender_name="群友F",
    )
    assert r2["replied"] is False
    assert r2["suppressed_reason"] == "group_cooldown"


def test_e2e5_learning_candidates_list_and_approve(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E5-T1-06: Substantive DM creates pending candidate that promotes to style_pair on approve."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        auto_learn=False,
    )
    cid = _uid("cand_app")
    tag = _uid("bulk")

    send_res = e2e_client.mock_send(cid, f"请问企业采购有批量折扣和定制服务吗？{tag}")
    assert send_res["replied"] is True

    cand_resp = e2e_client.get("/api/learning/candidates", params={"status": "pending"})
    assert cand_resp.status_code == 200
    candidates = cand_resp.json()["candidates"]
    matching = [
        c
        for c in candidates
        if c.get("contact_id") == cid or tag in str(c)
    ]
    assert len(matching) >= 1
    candidate_id = matching[0]["id"]

    rev_resp = e2e_client.post(
        f"/api/learning/candidates/{candidate_id}/review",
        json={"decision": "approve"},
    )
    assert rev_resp.status_code == 200
    rev_data = rev_resp.json()
    assert rev_data["candidate"]["status"] == "approved"
    assert rev_data["promoted_item"] is not None
    assert rev_data["promoted_item"]["item_type"] == "style_pair"


def test_e2e5_learning_candidates_reject(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E5-T1-07: Rejecting a pending learning candidate marks it rejected without promoting."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        auto_learn=False,
    )
    cid = _uid("cand_rej")
    tag = _uid("oversea")

    send_res = e2e_client.mock_send(cid, f"请问海外地址可以配送快递吗？{tag}")
    assert send_res["replied"] is True

    cand_resp = e2e_client.get("/api/learning/candidates", params={"status": "pending"})
    assert cand_resp.status_code == 200
    matching = [
        c
        for c in cand_resp.json()["candidates"]
        if c.get("contact_id") == cid or tag in str(c)
    ]
    assert len(matching) >= 1
    candidate_id = matching[0]["id"]

    rev_resp = e2e_client.post(
        f"/api/learning/candidates/{candidate_id}/review",
        json={"decision": "reject"},
    )
    assert rev_resp.status_code == 200
    rev_data = rev_resp.json()
    assert rev_data["candidate"]["status"] == "rejected"
    assert rev_data["promoted_item"] is None

    pending_after = e2e_client.get("/api/learning/candidates", params={"status": "pending"})
    assert pending_after.status_code == 200
    assert all(c["id"] != candidate_id for c in pending_after.json()["candidates"])


# ===========================================================================
# Area E2E-6: Settings, Guardrails, Webhook & Stats (7 Tests)
# ===========================================================================


def test_e2e6_get_and_put_settings_masked_key_and_mock_mode(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E6-T1-01: GET /api/settings masks API key and never leaks plaintext secret."""
    secret_key = "sk-secret-e2e-987654"
    e2e_client.update_settings(
        {
            "llm_mode": "openai",
            "llm_base_url": "https://api.deepseek.com/v1",
            "llm_model": "deepseek-chat",
            "llm_api_key": secret_key,
        }
    )

    s1 = e2e_client.get_settings()
    assert s1["has_api_key"] is True
    assert "llm_api_key" not in s1
    assert "****" in s1.get("llm_api_key_masked", "")
    assert secret_key not in json.dumps(s1)

    e2e_client.update_settings({"llm_api_key": "", "llm_mode": "mock"})
    s2 = e2e_client.get_settings()
    assert s2["has_api_key"] is False
    assert s2["llm_mode"] == "mock"


def test_e2e6_sensitive_word_inbound_filtering(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E6-T1-02: Inbound sensitive word triggers guardrail block and fallback reply."""
    fallback = "抱歉，涉及敏感内容无法回复"
    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        sensitive_words=["违禁测试词", "刷单返现"],
        sensitive_fallback_reply=fallback,
    )

    cid = _uid("guard")
    res = e2e_client.mock_send(cid, "请问怎么参与刷单返现活动？")
    assert res["debug"]["blocked_by_guardrail"] is True
    assert res["reply"] == fallback


def test_e2e6_contact_cooldown_rate_limiting(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E6-T1-03: Immediate consecutive messages to same contact trigger contact_cooldown."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=5.0,
    )
    cid = _uid("cd")

    r1 = e2e_client.mock_send(cid, "第一次咨询商品详情")
    assert r1["replied"] is True

    r2 = e2e_client.mock_send(cid, "第二次紧接着发消息")
    assert r2["replied"] is False
    assert r2["suppressed_reason"] == "contact_cooldown"


def test_e2e6_webhook_inbound_valid_secret_and_outbound_callback(
    e2e_client: Any,
    e2e_unauth_client: Any,
    e2e_restore_settings: None,
    e2e_webhook_receiver: Any,
) -> None:
    """E2E6-T1-04: Valid X-Webhook-Secret processes inbound and delivers outbound callback."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        webhook_secret="wh_secret_ok",
        outbound_webhook_url=e2e_webhook_receiver.url,
    )
    cid = _uid("wh_ok")

    resp = e2e_unauth_client.send_webhook(
        {
            "contact_id": cid,
            "sender_name": "微信客户",
            "is_group": False,
            "is_mentioned": False,
            "msg_type": "text",
            "content": "请问今天下单什么时候发货？",
        },
        secret="wh_secret_ok",
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["replied"] is True
    assert data["outbound"] is not None

    captured = e2e_webhook_receiver.wait_for_requests(min_count=1, timeout=5.0)
    assert len(captured) >= 1
    cb_body = captured[-1].json_body
    assert cb_body["contact_id"] == cid
    assert isinstance(cb_body.get("content"), str) and len(cb_body["content"].strip()) > 0


def test_e2e6_webhook_inbound_without_secret_when_unconfigured(
    e2e_client: Any,
    e2e_unauth_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E6-T1-05: Webhook inbound succeeds without secret header when webhook_secret is empty."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        webhook_secret="",
        outbound_webhook_url="",
    )
    cid = _uid("wh_nosec")

    resp = e2e_unauth_client.send_webhook(
        {
            "contact_id": cid,
            "sender_name": "开放客户",
            "is_group": False,
            "is_mentioned": False,
            "msg_type": "text",
            "content": "请问支持什么付款方式？",
        },
        secret=None,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["replied"] is True


def test_e2e6_stats_aggregation_after_activity(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E6-T1-06: GET /api/stats aggregates messages, replies, rate, tokens, latency, and blocks."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        sensitive_words=["敏感词X"],
    )

    c_ok = _uid("stat_ok")
    c_blk = _uid("stat_blk")
    r_ok = e2e_client.mock_send(c_ok, "请问售后怎么联系？")
    assert r_ok["replied"] is True
    r_blk = e2e_client.mock_send(c_blk, "这里包含敏感词X请拦截")
    assert r_blk["debug"]["blocked_by_guardrail"] is True

    stats = e2e_client.get_stats()
    assert stats["total_messages"] >= 2
    assert stats["total_replies"] >= 1
    assert 0.0 <= stats["reply_rate"] <= 100.0
    assert stats["blocked_count"] >= 1
    assert stats["avg_latency_ms"] >= 0.0
    assert stats["total_tokens"] >= 0
    assert isinstance(stats["recent_logs"], list) and len(stats["recent_logs"]) >= 2


def test_e2e6_auto_learn_toggle_persists_and_absorbs(
    e2e_client: Any,
    e2e_restore_settings: None,
) -> None:
    """E2E6-T1-07: Enabling auto_learn persists and auto-absorbs substantive Q&A into style_pair."""
    e2e_client.configure_fast_mock(
        debounce_seconds=0.0,
        contact_cooldown_seconds=0.0,
        auto_learn=True,
    )
    settings = e2e_client.get_settings()
    assert settings["rules"]["auto_learn"] is True

    cid = _uid("autolearn")
    tag = _uid("invoice50")
    res = e2e_client.mock_send(cid, f"请问企业团购满50件可以开专票吗？{tag}")
    assert res["replied"] is True

    pending = e2e_client.get("/api/learning/candidates", params={"status": "pending"}).json()[
        "candidates"
    ]
    assert all(
        c.get("contact_id") != cid and tag not in str(c)
        for c in pending
    )

    kb_items = e2e_client.get(
        "/api/knowledge",
        params={"item_type": "style_pair", "limit": 500},
    ).json()["items"]
    assert any(tag in (it.get("title", "") + it.get("content", "")) for it in kb_items)


# ===========================================================================
# Area E2E-7: Web Console Static Assets, Aesthetics & Edge Verification (7 Tests)
# ===========================================================================


def test_e2e7_static_spa_routes_serve_http_200(e2e_unauth_client: Any) -> None:
    """E2E7-T1-01: Static SPA shell, CSS, and JS routes return HTTP 200 UTF-8 content."""
    r_html = e2e_unauth_client.get("/", auth=False)
    r_css = e2e_unauth_client.get("/styles.css", auth=False)
    r_js = e2e_unauth_client.get("/app.js", auth=False)

    assert r_html.status_code == 200 and len(r_html.text.strip()) > 100
    assert r_css.status_code == 200 and len(r_css.text.strip()) > 100
    assert r_js.status_code == 200 and len(r_js.text.strip()) > 100

    html_lower = r_html.text.lower()
    assert "<html" in html_lower
    assert "styles.css" in r_html.text
    assert "app.js" in r_html.text


def test_e2e7_zero_external_cdn_links(e2e_unauth_client: Any) -> None:
    """E2E7-T1-02: Web assets contain zero external CDN script, font, or stylesheet links."""
    forbidden_refs = (
        "https://cdn.",
        "http://cdn.",
        "fonts.googleapis.com",
        "unpkg.com",
        "jsdelivr.net",
        "cdnjs.cloudflare.com",
        '<script src="http',
        '<link rel="stylesheet" href="http',
    )
    for asset_path in ("/", "/styles.css", "/app.js"):
        resp = e2e_unauth_client.get(asset_path, auth=False)
        assert resp.status_code == 200
        body_lower = resp.text.lower()
        for ref in forbidden_refs:
            assert ref.lower() not in body_lower, (
                f"External CDN reference {ref!r} found in {asset_path}"
            )


def test_e2e7_css_gradients_and_animations_present(e2e_unauth_client: Any) -> None:
    """E2E7-T1-03: styles.css implements cohesive gradients, keyframe animations, and transitions."""
    resp = e2e_unauth_client.get("/styles.css", auth=False)
    assert resp.status_code == 200
    css = resp.text
    assert "linear-gradient(" in css
    assert "radial-gradient(" in css
    assert "@keyframes" in css
    assert "transition" in css


def test_e2e7_chinese_five_module_labels_present(e2e_unauth_client: Any) -> None:
    """E2E7-T1-04: SPA HTML and JS declare all 5 Chinese navigation module labels."""
    html_text = e2e_unauth_client.get("/", auth=False).text
    js_text = e2e_unauth_client.get("/app.js", auth=False).text
    combined = f"{html_text}\n{js_text}"

    for label in (
        "模拟微信聊天",
        "客户与聊天记录",
        "知识库与自学习",
        "人设与风控配置",
        "通道接入与运营数据",
    ):
        assert label in combined, f"Missing Chinese module label {label!r}"


@pytest.mark.browser
def test_e2e7_playwright_edge_loads_login_modal_zero_errors(
    edge_page: Any,
    e2e_server: Any,
) -> None:
    """E2E7-T1-05: Headless Edge renders the Chinese login modal with zero console/page errors."""
    page = edge_page.page
    page.goto(f"{e2e_server.base_url}/", wait_until="domcontentloaded")

    pw_input = page.locator('input[type="password"]').first
    pw_input.wait_for(state="visible", timeout=8000)
    assert pw_input.is_visible()

    body_text = page.locator("body").inner_text()
    assert any(kw in body_text for kw in ("密码", "登录", "管理员"))

    assert edge_page.console_errors == []
    assert edge_page.page_errors == []
    assert edge_page.server_5xx_errors == []


@pytest.mark.browser
def test_e2e7_playwright_edge_login_and_switch_all_5_modules(
    edge_page: Any,
    e2e_server: Any,
) -> None:
    """E2E7-T1-06: Headless Edge logs in via modal and switches smoothly across all 5 modules."""
    page = edge_page.page
    login_via_edge_modal(page, e2e_server.base_url, password=e2e_server.admin_password)

    pw_inputs = page.locator('input[type="password"]')
    if pw_inputs.count() > 0:
        # Ensure the login modal password input is no longer visible after login
        assert not pw_inputs.first.is_visible()

    module_expectations = [
        ("模拟微信聊天", ("发送", "模拟", "调试", "私聊", "群")),
        ("客户与聊天记录", ("客户", "导入", "聊天记录")),
        ("知识库与自学习", ("知识库", "预设", "检索", "自学习")),
        ("人设与风控配置", ("人设", "Mock", "敏感词", "保存")),
        ("通道接入与运营数据", ("Webhook", "消息", "拦截")),
    ]
    for tab_label, expected_keywords in module_expectations:
        switch_edge_module(page, tab_label)
        visible_text = page.locator("body").inner_text()
        assert any(kw in visible_text for kw in expected_keywords), (
            f"Module {tab_label!r} did not render expected Chinese content"
        )

    assert edge_page.console_errors == []
    assert edge_page.page_errors == []
    assert edge_page.server_5xx_errors == []


@pytest.mark.browser
def test_e2e7_playwright_edge_computed_styles_and_desktop_layout(
    edge_page: Any,
    e2e_server: Any,
) -> None:
    """E2E7-T1-07: Desktop Edge computed styles verify live gradients, animations, and zero overflow."""
    page = edge_page.page
    page.set_viewport_size({"width": 1440, "height": 900})
    login_via_edge_modal(page, e2e_server.base_url, password=e2e_server.admin_password)

    metrics = page.evaluate(
        """() => {
            const elements = Array.from(document.querySelectorAll('body, header, nav, aside, main, section, button, [class*="card"], [class*="btn"], [class*="badge"], [class*="pill"]'));
            let hasGradient = false;
            let hasMotion = false;
            for (const el of elements) {
                const cs = window.getComputedStyle(el);
                const bg = cs.backgroundImage || '';
                if (bg.includes('linear-gradient') || bg.includes('radial-gradient')) {
                    hasGradient = true;
                }
                const td = (cs.transitionDuration || '')
                    .split(',')
                    .map(v => parseFloat(v) || 0)
                    .some(v => v > 0);
                const anim = cs.animationName && cs.animationName !== 'none';
                if (td || anim) {
                    hasMotion = true;
                }
            }
            return {
                hasGradient,
                hasMotion,
                scrollWidth: document.documentElement.scrollWidth,
                innerWidth: window.innerWidth,
            };
        }"""
    )

    assert metrics["hasGradient"] is True
    assert metrics["hasMotion"] is True
    assert metrics["scrollWidth"] <= metrics["innerWidth"]

    assert edge_page.console_errors == []
    assert edge_page.page_errors == []
    assert edge_page.server_5xx_errors == []
