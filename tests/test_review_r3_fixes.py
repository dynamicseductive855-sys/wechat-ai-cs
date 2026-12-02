"""R3（Codex M4 前端/打包审查）回归测试。

覆盖：预设包字段契约、清理试跑记录路由、知识文档上传、前端 401 统一处理、
检索竞态保护、导入选择器、出站回调文案、start.bat 与临时脚本摆放位置。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

ADMIN_PASSWORD = "admin123"
ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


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


# ---------------------------------------------------------------- #1 预设包字段


def test_presets_payload_uses_id_and_count(client: TestClient) -> None:
    """预设包接口必须返回 id / count（前端已按这两个字段渲染）。"""
    data = client.get("/api/knowledge/presets").json()
    presets = data["presets"]
    assert presets, "至少应有一个内置预设包"
    for pack in presets:
        assert pack["id"], pack
        assert isinstance(pack["count"], int) and pack["count"] > 0, pack
        assert "name" in pack and "description" in pack


def test_frontend_renders_preset_with_contract_fields() -> None:
    js = _read(WEB / "app.js")
    assert "pack.id" in js, "预设卡片必须读 pack.id"
    assert "pack.count" in js, "预设卡片必须读 pack.count"
    assert "pack.pack_id" not in js.replace("pack.pack_id || ", ""), "不应再依赖 pack_id 字段"
    assert "item_count" in js  # 仅作为兜底保留


def test_preset_import_button_does_not_wrap() -> None:
    css = _read(WEB / "styles.css")
    block = css.split(".preset-item .icon-btn", 1)
    assert len(block) == 2, "缺少 .preset-item .icon-btn 规则"
    tail = block[1][:200]
    assert "white-space: nowrap" in tail
    assert "flex-shrink: 0" in tail


# ---------------------------------------------------------------- #2 清理试跑记录


def test_clear_dry_run_requires_auth(anon: TestClient) -> None:
    resp = anon.delete("/api/history/dry-run")
    assert resp.status_code == 401, resp.text


def test_clear_dry_run_deletes_only_mock_logs(client: TestClient) -> None:
    # 造两条 mock 试跑记录 + 一条 webhook 真实记录
    webhook_payload = {
        "channel": "webhook",
        "contact_id": "c_clear_1",
        "content": "请问怎么退换货？",
        "msg_type": "text",
        "external_message_id": "ext-clear-1",
    }
    assert client.post("/api/webhook/inbound", json=webhook_payload).status_code == 200
    for i in range(2):
        resp = client.post(
            "/api/mock/send",
            json={"contact_id": f"c_mock_{i}", "content": f"请问有货吗？{i}", "msg_type": "text"},
        )
        assert resp.status_code == 200, resp.text

    before = client.get("/api/stats").json()
    assert before["total_messages"] >= 3

    resp = client.delete("/api/history/dry-run")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["channel"] == "mock"
    assert body["deleted"] >= 2, body

    after = client.get("/api/stats").json()
    # 真实 webhook 记录必须保留
    assert after["total_messages"] == before["total_messages"] - body["deleted"]
    assert all(log.get("channel") != "mock" for log in after["recent_logs"])


def test_clear_dry_run_is_scoped_by_account(client: TestClient) -> None:
    assert client.post(
        "/api/mock/send",
        json={"contact_id": "c_scope_default", "content": "默认账号试跑", "msg_type": "text"},
    ).status_code == 200
    other = "acct_other"
    assert client.post(
        "/api/mock/send",
        json={
            "account_id": other,
            "contact_id": "c_scope_other",
            "content": "另一个账号试跑",
            "msg_type": "text",
        },
    ).status_code == 200

    resp = client.delete("/api/history/dry-run")
    assert resp.status_code == 200
    assert resp.json()["deleted"] >= 1

    other_stats = client.get("/api/stats", params={"account_id": other}).json()
    assert other_stats["total_messages"] == 1, "清理必须限定在当前账号内"


# ---------------------------------------------------------------- #3 文档上传


def test_knowledge_upload_ui_exists_and_uses_formdata() -> None:
    html = _read(WEB / "index.html")
    assert 'id="kb-doc-file"' in html
    assert 'id="kb-doc-tags"' in html
    assert 'id="btn-kb-upload"' in html
    assert 'id="kb-upload-hint"' in html
    assert 'accept=".md,.txt,.csv,.json"' in html

    js = _read(WEB / "app.js")
    assert "function uploadKnowledgeDoc" in js
    assert 'apiForm("/api/knowledge", form)' in js
    assert 'form.append("file", file)' in js


def test_knowledge_upload_endpoint_accepts_document(client: TestClient) -> None:
    resp = client.post(
        "/api/knowledge",
        files={"file": ("faq.md", "# 售后\n7 天无理由退换货，需保持吊牌完好。".encode("utf-8"), "text/markdown")},
        data={"item_type": "doc", "tags": "售后,政策"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body.get("inserted", 0) >= 1, body
    assert body.get("filename") == "faq.md"


# ---------------------------------------------------------------- #4 401 / 竞态


def test_api_form_handles_401_with_shared_handler() -> None:
    js = _read(WEB / "app.js")
    assert "function handleAuthFailure" in js
    # api() 与 apiForm() 都必须调用统一处理，不能在任一处漏掉
    assert js.count("handleAuthFailure(response.status);") == 2
    form_body = js.split("function apiForm(", 1)[1].split("/* ---------------- 登录", 1)[0]
    assert "handleAuthFailure" in form_body


def test_knowledge_search_guards_against_stale_response() -> None:
    js = _read(WEB / "app.js")
    assert "searchSeq" in js
    assert "if (seq !== state.searchSeq) return;" in js


# ---------------------------------------------------------------- #5 / #7 文案与选择器


def test_import_file_accept_excludes_markdown() -> None:
    html = _read(WEB / "index.html")
    match = re.search(r'id="import-file"[^>]*accept="([^"]+)"', html)
    assert match, "找不到导入文件输入框"
    accept = match.group(1)
    assert ".md" not in accept, "聊天记录导入不支持 .md"
    for suffix in (".txt", ".csv", ".json"):
        assert suffix in accept


def test_outbound_callback_copy_says_async() -> None:
    html = _read(WEB / "index.html")
    assert "后台异步推送" in html
    assert "回复同步推送" not in html
    readme = _read(ROOT / "README.md")
    assert "后台异步推送" in readme or "异步" in readme
    assert "127.0.0.1" in readme, "README 必须说明默认只监听本机回环"


# ---------------------------------------------------------------- #8 / #9 打包与脚本位置


def test_start_bat_keeps_pip_error_output() -> None:
    raw = (ROOT / "start.bat").read_bytes()
    text = raw.decode("utf-8")
    pip_lines = [line for line in text.splitlines() if "pip install" in line]
    assert pip_lines, "start.bat 必须安装依赖"
    for line in pip_lines:
        assert " -q " not in line, "pip 安装不应静默，便于看到失败原因"
        assert " -q" not in line.rstrip()
    assert b"\r\n" in raw, "start.bat 必须使用 CRLF"
    assert not raw.startswith(b"\xef\xbb\xbf"), "start.bat 不能带 BOM"


def test_capture_script_lives_in_debug_scripts() -> None:
    assert (ROOT / "_debug_scripts" / "capture_ui.py").is_file(), "截图脚本应放在 _debug_scripts/"
    assert not (ROOT / "docs" / "capture_ui.py").exists(), "docs/ 只放交付文档"


# ---------------------------------------------------------------- #10 login-soft 一致性


def test_login_soft_matches_login_semantics(client: TestClient) -> None:
    ok = client.post("/api/auth/login-soft", json={"password": ADMIN_PASSWORD})
    assert ok.status_code == 200
    body = ok.json()
    assert body["ok"] is True and body["token"]

    bad = client.post("/api/auth/login-soft", json={"password": "wrong-password"})
    assert bad.status_code == 200, "浏览器登录页用 login-soft，密码错误不返回 401"
    assert bad.json()["ok"] is False

    strict = client.post("/api/auth/login", json={"password": "wrong-password"})
    assert strict.status_code == 401

    source = _read(ROOT / "app" / "api" / "routes.py")
    assert "仅供" in source or "网页控制台专用" in source, "login-soft 需注明用途"
