"""Pytest configuration, markers, and opaque-box fixtures for ``tests/e2e``.

All fixtures are prefixed with ``e2e_`` or ``edge_`` so they never collide with
unit/integration fixtures in ``tests/conftest.py``, and this module never
imports any ``app.*`` modules.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from tests.e2e.helpers import (
    DEFAULT_ACCOUNT_ID,
    DEFAULT_ADMIN_PASSWORD,
    E2EClient,
    LiveServerInfo,
    PROJECT_ROOT,
    WORKSPACE_ROOT,
    WebhookCallbackReceiver,
    find_msedge_path,
    run_live_server,
)


def pytest_configure(config: pytest.Config) -> None:
    """Register E2E tier and browser markers."""
    config.addinivalue_line("markers", "tier1: Tier 1 category-partition feature tests")
    config.addinivalue_line("markers", "tier2: Tier 2 boundary and negative tests")
    config.addinivalue_line("markers", "tier3: Tier 3 pairwise combinatorial tests")
    config.addinivalue_line("markers", "tier4: Tier 4 real-world scenario tests")
    config.addinivalue_line("markers", "browser: Headless Microsoft Edge Playwright tests")


@pytest.fixture(scope="session")
def e2e_project_root() -> Path:
    """Return path to ``d:\\Agent协助区\\wechat-ai-cs``."""
    return PROJECT_ROOT


@pytest.fixture(scope="session")
def e2e_workspace_root() -> Path:
    """Return path to ``d:\\Agent协助区``."""
    return WORKSPACE_ROOT


@pytest.fixture(scope="session")
def e2e_server_factory() -> Callable[..., Any]:
    """Return the ``run_live_server`` context manager factory."""
    return run_live_server


@pytest.fixture(scope="module")
def e2e_server() -> Iterator[LiveServerInfo]:
    """Module-scoped isolated live FastAPI server with default password ``admin123``."""
    with run_live_server(admin_password=DEFAULT_ADMIN_PASSWORD) as server:
        yield server


@pytest.fixture
def e2e_client(e2e_server: LiveServerInfo) -> Iterator[E2EClient]:
    """Function-scoped authenticated ``E2EClient`` bound to ``e2e_server``."""
    with E2EClient(e2e_server.base_url) as client:
        client.login_or_raise(e2e_server.admin_password)
        yield client


@pytest.fixture
def e2e_unauth_client(e2e_server: LiveServerInfo) -> Iterator[E2EClient]:
    """Function-scoped unauthenticated ``E2EClient`` bound to ``e2e_server``."""
    with E2EClient(e2e_server.base_url) as client:
        yield client


@pytest.fixture
def e2e_fresh_server() -> Iterator[LiveServerInfo]:
    """Function-scoped server with an empty DB and fresh in-memory state."""
    with run_live_server(admin_password=DEFAULT_ADMIN_PASSWORD) as server:
        yield server


@pytest.fixture
def e2e_fresh_client(e2e_fresh_server: LiveServerInfo) -> Iterator[E2EClient]:
    """Function-scoped authenticated ``E2EClient`` bound to ``e2e_fresh_server``."""
    with E2EClient(e2e_fresh_server.base_url) as client:
        client.login_or_raise(e2e_fresh_server.admin_password)
        yield client


@pytest.fixture
def e2e_restore_settings(e2e_client: E2EClient) -> Iterator[dict[str, Any]]:
    """Snapshot ``GET /api/settings`` before a test and restore it in ``finally``."""
    snapshot = e2e_client.get_settings()
    try:
        yield snapshot
    finally:
        account_id = str(snapshot.get("account_id") or DEFAULT_ACCOUNT_ID)
        restore_payload: dict[str, Any] = {
            "name": snapshot.get("name", "默认客服小号"),
            "bot_aliases": snapshot.get("bot_aliases", ["小助手", "AI客服", "小号"]),
            "system_prompt": snapshot.get("system_prompt", ""),
            "llm_mode": snapshot.get("llm_mode", "mock"),
            "llm_base_url": snapshot.get("llm_base_url", "https://api.deepseek.com/v1"),
            "llm_model": snapshot.get("llm_model", "deepseek-chat"),
            "llm_api_key": None if snapshot.get("has_api_key") else "",
            "llm_temperature": snapshot.get("llm_temperature", 0.6),
            "rules": snapshot.get("rules", {}),
        }
        e2e_client.update_settings(restore_payload, account_id=account_id)


@pytest.fixture
def e2e_webhook_receiver() -> Iterator[WebhookCallbackReceiver]:
    """Function-scoped localhost HTTP server capturing outbound webhook callbacks."""
    with WebhookCallbackReceiver() as receiver:
        yield receiver


@dataclass
class EdgePageSession:
    """Wrapper holding a Playwright Edge page and captured runtime error lists."""

    page: Any
    console_errors: list[str]
    page_errors: list[str]
    server_5xx_errors: list[str]


def _require_browser_flag() -> bool:
    return os.environ.get("E2E_REQUIRE_BROWSER", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


@pytest.fixture(scope="module")
def edge_browser() -> Iterator[Any]:
    """Module-scoped headless Microsoft Edge browser via Playwright."""
    require_browser = _require_browser_flag()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        if require_browser:
            pytest.fail(
                "E2E_REQUIRE_BROWSER=1 is set, but 'playwright' is not installed "
                f"in {os.sys.executable}: {exc}"
            )
        pytest.skip("playwright not installed in current Python environment")
        return

    msedge_path = find_msedge_path()
    with sync_playwright() as pw:
        launch_kwargs: dict[str, Any] = {"headless": True}
        if msedge_path is not None:
            launch_kwargs["executable_path"] = str(msedge_path)
        else:
            launch_kwargs["channel"] = "msedge"

        try:
            browser = pw.chromium.launch(**launch_kwargs)
        except Exception as exc:  # noqa: BLE001
            if require_browser:
                pytest.fail(
                    "E2E_REQUIRE_BROWSER=1 is set, but Microsoft Edge failed to launch: "
                    f"{exc}"
                )
            pytest.skip(f"Microsoft Edge unavailable for Playwright: {exc}")
            return

        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def edge_page(edge_browser: Any) -> Iterator[EdgePageSession]:
    """Function-scoped Edge browser context/page capturing console, page, and 5xx errors."""
    context = edge_browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    console_errors: list[str] = []
    page_errors: list[str] = []
    server_5xx_errors: list[str] = []

    def _on_console(msg: Any) -> None:
        if getattr(msg, "type", None) == "error":
            console_errors.append(str(getattr(msg, "text", "")))

    def _on_pageerror(exc: Any) -> None:
        page_errors.append(str(exc))

    def _on_response(resp: Any) -> None:
        status = getattr(resp, "status", 0)
        if isinstance(status, int) and status >= 500:
            server_5xx_errors.append(f"{status} {getattr(resp, 'url', '')}")

    page.on("console", _on_console)
    page.on("pageerror", _on_pageerror)
    page.on("response", _on_response)

    try:
        yield EdgePageSession(
            page=page,
            console_errors=console_errors,
            page_errors=page_errors,
            server_5xx_errors=server_5xx_errors,
        )
    finally:
        context.close()
