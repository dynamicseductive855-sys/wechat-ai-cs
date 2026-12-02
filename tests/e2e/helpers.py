"""Opaque-box helpers for wechat-ai-cs E2E tests.

Strictly interacts with the application via HTTP, subprocesses, filesystem
checks, and browser automation — never importing any ``app.*`` modules.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterator, TypeVar

import httpx

E2E_DIR: Path = Path(__file__).resolve().parent
TESTS_DIR: Path = E2E_DIR.parent
PROJECT_ROOT: Path = TESTS_DIR.parent
WORKSPACE_ROOT: Path = PROJECT_ROOT.parent

DEFAULT_ADMIN_PASSWORD: str = "admin123"
DEFAULT_ACCOUNT_ID: str = "default_bot"

ALLOWED_WORKSPACE_ROOT_FILES: frozenset[str] = frozenset(
    {"AGENTS.md", "TEAM_MISSION_AND_BOUNDARIES.md"}
)
FORBIDDEN_WORKSPACE_ROOT_DIRS: frozenset[str] = frozenset(
    {"app", "web", "tests", "data", ".venv", "__pycache__", "tmp", "_debug_scripts"}
)

_PROXY_ENV_KEYS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)

T = TypeVar("T")


def find_free_port() -> int:
    """Bind an ephemeral TCP port on 127.0.0.1 and return its port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return int(sock.getsockname()[1])


def find_msedge_path() -> Path | None:
    """Locate Microsoft Edge executable on Windows, or return None if absent."""
    candidates: list[Path] = []
    for env_key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env_key)
        if base:
            candidates.append(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe")

    candidates.extend(
        [
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        ]
    )

    for exe_name in ("msedge.exe", "msedge"):
        which_path = shutil.which(exe_name)
        if which_path:
            candidates.append(Path(which_path))

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def playwright_available() -> bool:
    """Return True if the playwright package is importable in the current interpreter."""
    return importlib.util.find_spec("playwright") is not None


def node_available() -> Path | None:
    """Return the Path to node executable if available on PATH, else None."""
    found = shutil.which("node") or shutil.which("node.exe")
    return Path(found) if found else None


@dataclass(frozen=True)
class LiveServerInfo:
    """Connection and environment metadata for a running isolated uvicorn server."""

    base_url: str
    port: int
    db_path: Path
    data_dir: Path
    admin_password: str
    token_secret: str
    default_account_id: str
    log_path: Path


@contextmanager
def run_live_server(
    *,
    admin_password: str | None = "admin123",
    token_secret: str = "e2e_token_secret_2026",
    default_account_id: str = "default_bot",
    extra_env: dict[str, str] | None = None,
    startup_timeout: float = 15.0,
) -> Iterator[LiveServerInfo]:
    """Launch ``uvicorn app.main:app`` on a free localhost port with isolated temp DB."""
    tmp_ctx = tempfile.TemporaryDirectory(
        prefix="wechat_ai_cs_e2e_", ignore_cleanup_errors=True
    )
    with tmp_ctx as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        port = find_free_port()
        db_path = tmp_dir / "wechat_ai_cs_e2e.db"
        log_path = tmp_dir / "uvicorn.log"
        base_url = f"http://127.0.0.1:{port}"

        env = os.environ.copy()
        for key in _PROXY_ENV_KEYS:
            env.pop(key, None)
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["no_proxy"] = "127.0.0.1,localhost"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["DB_PATH"] = str(db_path)
        env["WECHAT_AI_DB_PATH"] = str(db_path)
        env["DATA_DIR"] = str(tmp_dir)
        env["WECHAT_AI_DATA_DIR"] = str(tmp_dir)
        env["TOKEN_SECRET"] = token_secret
        env["WECHAT_AI_TOKEN_SECRET"] = token_secret
        env["DEFAULT_ACCOUNT_ID"] = default_account_id
        env["WECHAT_AI_DEFAULT_ACCOUNT_ID"] = default_account_id

        if admin_password is None:
            env.pop("WECHAT_AI_ADMIN_PASSWORD", None)
            env.pop("ADMIN_PASSWORD", None)
            effective_password = DEFAULT_ADMIN_PASSWORD
        else:
            env["WECHAT_AI_ADMIN_PASSWORD"] = admin_password
            env["ADMIN_PASSWORD"] = admin_password
            effective_password = admin_password

        if extra_env:
            env.update(extra_env)

        cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ]

        log_file = open(log_path, "w", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )

        try:
            deadline = time.monotonic() + startup_timeout
            last_error = ""
            with httpx.Client(timeout=1.5, trust_env=False) as health_client:
                while time.monotonic() < deadline:
                    rc = proc.poll()
                    if rc is not None:
                        log_file.flush()
                        logs = log_path.read_text(encoding="utf-8", errors="replace")
                        raise RuntimeError(
                            f"uvicorn exited prematurely with code {rc}.\nLogs:\n{logs}"
                        )
                    try:
                        resp = health_client.get(f"{base_url}/api/health")
                        if resp.status_code == 200 and resp.json().get("status") == "ok":
                            break
                        last_error = f"HTTP {resp.status_code}: {resp.text}"
                    except Exception as exc:  # noqa: BLE001
                        last_error = repr(exc)
                    time.sleep(0.1)
                else:
                    log_file.flush()
                    logs = log_path.read_text(encoding="utf-8", errors="replace")
                    raise TimeoutError(
                        f"Live server failed health check within {startup_timeout}s "
                        f"at {base_url}/api/health (last_error={last_error}).\nLogs:\n{logs}"
                    )

            yield LiveServerInfo(
                base_url=base_url,
                port=port,
                db_path=db_path,
                data_dir=tmp_dir,
                admin_password=effective_password,
                token_secret=token_secret,
                default_account_id=default_account_id,
                log_path=log_path,
            )
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
            log_file.close()


class E2EClient:
    """Opaque-box HTTP client wrapping ``httpx.Client(trust_env=False)``."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 20.0,
        token: str | None = None,
    ) -> None:
        self.base_url: str = base_url.rstrip("/")
        self.token: str | None = token
        self._client: httpx.Client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            trust_env=False,
        )

    def __enter__(self) -> E2EClient:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------
    # Auth & token helpers
    # ------------------------------------------------------------------
    def login(self, password: str) -> httpx.Response:
        resp = self._client.post("/api/auth/login", json={"password": password})
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                data = None
            if isinstance(data, dict) and data.get("token"):
                self.token = str(data["token"])
        return resp

    def login_or_raise(self, password: str) -> str:
        resp = self.login(password)
        if resp.status_code != 200 or not self.token:
            raise AssertionError(
                f"Expected successful login, got {resp.status_code}: {resp.text}"
            )
        return self.token

    def set_token(self, token: str | None) -> None:
        self.token = token

    def logout(self) -> None:
        self.token = None

    def auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if extra:
            headers.update(extra)
        return headers

    # ------------------------------------------------------------------
    # Raw HTTP helpers
    # ------------------------------------------------------------------
    def request(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        req_headers = self.auth_headers(headers) if auth else dict(headers or {})
        return self._client.request(method, path, headers=req_headers, **kwargs)

    def get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        auth: bool = True,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return self.request("GET", path, params=params, auth=auth, headers=headers)

    def post(
        self,
        path: str,
        *,
        json: Any = None,
        data: Any = None,
        files: Any = None,
        params: dict[str, Any] | None = None,
        auth: bool = True,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return self.request(
            "POST",
            path,
            json=json,
            data=data,
            files=files,
            params=params,
            auth=auth,
            headers=headers,
        )

    def put(
        self,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
        auth: bool = True,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return self.request("PUT", path, json=json, params=params, auth=auth, headers=headers)

    def patch(
        self,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
        auth: bool = True,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return self.request(
            "PATCH", path, json=json, params=params, auth=auth, headers=headers
        )

    def delete(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        auth: bool = True,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return self.request("DELETE", path, params=params, auth=auth, headers=headers)

    # ------------------------------------------------------------------
    # Multipart & webhook helpers
    # ------------------------------------------------------------------
    def upload_file(
        self,
        path: str,
        *,
        filename: str,
        content: bytes | str,
        field_name: str = "file",
        content_type: str = "text/plain; charset=utf-8",
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        auth: bool = True,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        payload_bytes = content.encode("utf-8") if isinstance(content, str) else content
        files = {field_name: (filename, payload_bytes, content_type)}
        return self.post(
            path,
            data=data,
            files=files,
            params=params,
            auth=auth,
            headers=headers,
        )

    def webhook_headers(self, secret: str | None = None) -> dict[str, str]:
        return {"X-Webhook-Secret": secret} if secret is not None else {}

    def send_webhook(
        self,
        payload: dict[str, Any],
        *,
        secret: str | None = None,
        path: str = "/api/webhook/inbound",
    ) -> httpx.Response:
        return self.post(
            path,
            json=payload,
            auth=False,
            headers=self.webhook_headers(secret),
        )

    # ------------------------------------------------------------------
    # Domain REST wrappers
    # ------------------------------------------------------------------
    @staticmethod
    def _json_or_raise(resp: httpx.Response, action: str) -> dict[str, Any]:
        if resp.status_code >= 400:
            raise AssertionError(f"{action} failed ({resp.status_code}): {resp.text}")
        data = resp.json()
        if not isinstance(data, dict):
            raise AssertionError(f"{action} expected JSON object, got: {type(data)!r}")
        return data

    def create_contact(
        self,
        contact_id: str,
        *,
        nickname: str = "",
        is_group: bool = False,
        list_type: str = "normal",
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> dict[str, Any]:
        resp = self.post(
            "/api/contacts",
            json={
                "account_id": account_id,
                "contact_id": contact_id,
                "nickname": nickname,
                "is_group": is_group,
                "list_type": list_type,
            },
        )
        return self._json_or_raise(resp, f"create_contact({contact_id})")

    def update_contact_settings(
        self,
        contact_id: str,
        *,
        list_type: str | None = None,
        ai_paused: bool | None = None,
        nickname: str | None = None,
        summary: str | None = None,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"account_id": account_id}
        if list_type is not None:
            body["list_type"] = list_type
        if ai_paused is not None:
            body["ai_paused"] = ai_paused
        if nickname is not None:
            body["nickname"] = nickname
        if summary is not None:
            body["summary"] = summary
        resp = self.patch(
            f"/api/contacts/{contact_id}/settings",
            params={"account_id": account_id},
            json=body,
        )
        return self._json_or_raise(resp, f"update_contact_settings({contact_id})")

    def get_contact_messages(
        self,
        contact_id: str,
        *,
        account_id: str = DEFAULT_ACCOUNT_ID,
        limit: int = 100,
    ) -> dict[str, Any]:
        resp = self.get(
            f"/api/contacts/{contact_id}/messages",
            params={"account_id": account_id, "limit": limit},
        )
        return self._json_or_raise(resp, f"get_contact_messages({contact_id})")

    def mock_send(
        self,
        contact_id: str,
        content: str = "",
        *,
        is_group: bool = False,
        is_mentioned: bool = False,
        msg_type: str = "text",
        sender_id: str = "",
        sender_name: str = "",
        media_url: str = "",
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> dict[str, Any]:
        resp = self.post(
            "/api/mock/send",
            json={
                "account_id": account_id,
                "contact_id": contact_id,
                "content": content,
                "is_group": is_group,
                "is_mentioned": is_mentioned,
                "msg_type": msg_type,
                "sender_id": sender_id,
                "sender_name": sender_name,
                "media_url": media_url,
            },
        )
        return self._json_or_raise(resp, f"mock_send({contact_id})")

    def get_settings(self, account_id: str = DEFAULT_ACCOUNT_ID) -> dict[str, Any]:
        resp = self.get("/api/settings", params={"account_id": account_id})
        return self._json_or_raise(resp, f"get_settings({account_id})")

    def update_settings(
        self,
        payload: dict[str, Any],
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> dict[str, Any]:
        resp = self.put(
            "/api/settings",
            params={"account_id": account_id},
            json=payload,
        )
        return self._json_or_raise(resp, f"update_settings({account_id})")

    def configure_fast_mock(
        self,
        *,
        account_id: str = DEFAULT_ACCOUNT_ID,
        **rule_overrides: Any,
    ) -> dict[str, Any]:
        current = self.get_settings(account_id=account_id)
        rules = dict(current.get("rules") or {})
        rules.update(
            {
                "debounce_seconds": 0.0,
                "reply_delay_min_ms": 0,
                "reply_delay_max_ms": 0,
                "contact_cooldown_seconds": 0.0,
            }
        )
        rules.update(rule_overrides)

        payload: dict[str, Any] = {
            "name": current.get("name", "默认客服小号"),
            "bot_aliases": current.get("bot_aliases", ["小助手", "AI客服", "小号"]),
            "system_prompt": current.get("system_prompt", ""),
            "llm_mode": "mock",
            "llm_base_url": current.get("llm_base_url", "https://api.deepseek.com/v1"),
            "llm_model": current.get("llm_model", "deepseek-chat"),
            "llm_api_key": "",
            "llm_temperature": current.get("llm_temperature", 0.6),
            "rules": rules,
        }
        return self.update_settings(payload, account_id=account_id)

    def get_stats(self, account_id: str = DEFAULT_ACCOUNT_ID) -> dict[str, Any]:
        resp = self.get("/api/stats", params={"account_id": account_id})
        return self._json_or_raise(resp, f"get_stats({account_id})")


def wait_until(
    predicate: Callable[[], T],
    *,
    timeout: float = 5.0,
    interval: float = 0.05,
    description: str = "condition",
) -> T:
    """Poll ``predicate`` until it returns a truthy value or ``timeout`` expires."""
    deadline = time.monotonic() + timeout
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            result = predicate()
            if result:
                return result
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
        time.sleep(interval)

    detail = f" (last error: {last_exc!r})" if last_exc is not None else ""
    raise TimeoutError(f"Timed out after {timeout:.2f}s waiting for {description}{detail}")


def send_rapid_messages_concurrently(
    base_url: str,
    token: str,
    contact_id: str,
    contents: list[str],
    *,
    delay_between: float = 0.06,
    is_group: bool = False,
    is_mentioned: bool = False,
    sender_id: str = "",
    sender_name: str = "",
    account_id: str = DEFAULT_ACCOUNT_ID,
) -> list[dict[str, Any]]:
    """Send multiple ``/api/mock/send`` requests concurrently within a debounce window."""
    if not contents:
        return []

    def _worker(msg_text: str) -> dict[str, Any]:
        with E2EClient(base_url, token=token) as client:
            return client.mock_send(
                contact_id,
                msg_text,
                is_group=is_group,
                is_mentioned=is_mentioned,
                sender_id=sender_id,
                sender_name=sender_name,
                account_id=account_id,
            )

    futures = []
    with ThreadPoolExecutor(max_workers=len(contents)) as executor:
        for idx, text in enumerate(contents):
            if idx > 0 and delay_between > 0:
                time.sleep(delay_between)
            futures.append(executor.submit(_worker, text))
    return [future.result() for future in futures]


@dataclass(frozen=True)
class CapturedWebhookRequest:
    """Single HTTP request received by ``WebhookCallbackReceiver``."""

    method: str
    path: str
    headers: dict[str, str]
    raw_body: bytes
    json_body: Any
    received_at: float


class WebhookCallbackReceiver:
    """Ephemeral localhost HTTP server capturing async outbound webhook callbacks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: list[CapturedWebhookRequest] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw_body = self.rfile.read(length) if length > 0 else b""
                try:
                    parsed_json = json.loads(raw_body.decode("utf-8")) if raw_body else None
                except (UnicodeDecodeError, ValueError):
                    parsed_json = None

                record = CapturedWebhookRequest(
                    method="POST",
                    path=self.path,
                    headers={k: v for k, v in self.headers.items()},
                    raw_body=raw_body,
                    json_body=parsed_json,
                    received_at=time.time(),
                )
                with parent._lock:
                    parent._requests.append(record)

                body = b'{"received": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port: int = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/callback"

    @property
    def requests(self) -> list[CapturedWebhookRequest]:
        with self._lock:
            return list(self._requests)

    def clear(self) -> None:
        with self._lock:
            self._requests.clear()

    def wait_for_requests(
        self, min_count: int = 1, timeout: float = 5.0
    ) -> list[CapturedWebhookRequest]:
        return wait_until(
            lambda: self.requests if len(self.requests) >= min_count else None,
            timeout=timeout,
            interval=0.05,
            description=f"{min_count} outbound webhook callback(s)",
        )

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3.0)

    def __enter__(self) -> WebhookCallbackReceiver:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


@dataclass
class StartBatReport:
    """Structural and encoding inspection report for ``start.bat``."""

    exists: bool = False
    has_utf8_bom: bool = False
    is_valid_utf8: bool = False
    has_crlf: bool = False
    has_bare_lf: bool = False
    has_echo_off: bool = False
    has_chcp_65001: bool = False
    has_pythonutf8: bool = False
    has_cd_dp0: bool = False
    has_py3_check: bool = False
    has_venv_setup: bool = False
    has_pip_install: bool = False
    has_uvicorn: bool = False
    has_localhost_8000: bool = False
    has_browser_launch_before_uvicorn: bool = False
    has_pause: bool = False
    errors: list[str] = field(default_factory=list)


def inspect_start_bat(path: Path | None = None) -> StartBatReport:
    """Inspect ``start.bat`` for Windows encoding, packaging, and startup invariants."""
    target = path or (PROJECT_ROOT / "start.bat")
    report = StartBatReport()
    if not target.is_file():
        report.errors.append(f"start.bat not found at {target}")
        return report

    report.exists = True
    raw = target.read_bytes()
    report.has_utf8_bom = raw.startswith(b"\xef\xbb\xbf")
    if report.has_utf8_bom:
        report.errors.append("start.bat must be UTF-8 without BOM")

    try:
        text = raw.decode("utf-8")
        report.is_valid_utf8 = True
    except UnicodeDecodeError as exc:
        report.errors.append(f"start.bat is not valid UTF-8: {exc}")
        return report

    report.has_crlf = b"\r\n" in raw
    report.has_bare_lf = b"\n" in raw.replace(b"\r\n", b"")
    if not report.has_crlf:
        report.errors.append("start.bat must use CRLF line endings")
    if report.has_bare_lf:
        report.errors.append("start.bat contains bare LF line endings")

    lower = text.lower()
    report.has_echo_off = "@echo off" in lower

    # Strip comment lines (rem / ::) and echo lines so comments or printed messages
    # cannot spoof executable commands like `py -3` or browser launch before uvicorn.
    active_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("::"):
            continue
        if re.match(r"^rem(?:\s|$)", stripped, re.IGNORECASE):
            continue
        if re.match(r"^@?echo(?:\s|[./:]|$)", stripped, re.IGNORECASE):
            continue
        active_lines.append(line)

    active_text = "\n".join(active_lines)
    active_lower = active_text.lower()

    report.has_chcp_65001 = (
        re.search(r"\bchcp\s+65001\b", active_text, re.IGNORECASE) is not None
    )
    report.has_pythonutf8 = (
        re.search(r"\bset\s+pythonutf8\s*=\s*1\b", active_text, re.IGNORECASE)
        is not None
    )
    report.has_cd_dp0 = (
        re.search(r'\bcd\s+/d\s+"?%~dp0"?', active_text, re.IGNORECASE) is not None
    )
    report.has_py3_check = (
        re.search(r"\bpy\s+-3\b", active_text, re.IGNORECASE) is not None
    )
    report.has_venv_setup = ".venv" in active_lower and "venv" in active_lower
    report.has_pip_install = (
        re.search(r"\bpip\s+install\b", active_text, re.IGNORECASE) is not None
    )
    report.has_uvicorn = (
        re.search(r"\buvicorn\s+app\.main:app\b", active_text, re.IGNORECASE)
        is not None
    )
    report.has_localhost_8000 = (
        "127.0.0.1:8000" in active_text or "localhost:8000" in active_lower
    )
    report.has_pause = (
        re.search(r"\bpause\b", active_text, re.IGNORECASE) is not None
    )

    browser_match = re.search(
        r"[^\r\n]*\b(?:start|explorer(?:\.exe)?|start-process)\b[^\r\n]*(?:127\.0\.0\.1:8000|localhost:8000)",
        active_text,
        re.IGNORECASE,
    )
    uvicorn_match = re.search(r"\buvicorn\s+app\.main:app\b", active_text, re.IGNORECASE)
    if browser_match and uvicorn_match:
        report.has_browser_launch_before_uvicorn = (
            browser_match.start() < uvicorn_match.start()
        )

    checks = (
        (report.has_echo_off, "missing '@echo off'"),
        (report.has_chcp_65001, "missing 'chcp 65001'"),
        (report.has_pythonutf8, "missing 'set PYTHONUTF8=1'"),
        (report.has_cd_dp0, "missing 'cd /d \"%~dp0\"'"),
        (report.has_py3_check, "missing 'py -3' invocation"),
        (report.has_venv_setup, "missing '.venv' setup"),
        (report.has_pip_install, "missing 'pip install'"),
        (report.has_uvicorn, "missing 'uvicorn app.main:app'"),
        (report.has_localhost_8000, "missing '127.0.0.1:8000' URL"),
        (
            report.has_browser_launch_before_uvicorn,
            "browser launch to 127.0.0.1:8000 must appear before uvicorn",
        ),
        (report.has_pause, "missing 'pause' on error/exit"),
    )
    for ok, err_msg in checks:
        if not ok:
            report.errors.append(err_msg)

    return report


def assert_start_bat_valid(path: Path | None = None) -> StartBatReport:
    """Assert ``start.bat`` passes all structural and encoding checks."""
    report = inspect_start_bat(path)
    if report.errors:
        raise AssertionError(
            "Invalid start.bat:\n- " + "\n- ".join(report.errors)
        )
    return report


def check_workspace_cleanliness(
    workspace_root: Path | None = None,
    project_root: Path | None = None,
) -> dict[str, Any]:
    """Verify workspace root has no stray files/dirs and project root has expected layout."""
    ws_root = workspace_root or WORKSPACE_ROOT
    proj_root = project_root or PROJECT_ROOT

    stray_files: list[str] = []
    forbidden_dirs: list[str] = []

    if ws_root.is_dir():
        for entry in ws_root.iterdir():
            if entry.is_file() and entry.name not in ALLOWED_WORKSPACE_ROOT_FILES:
                stray_files.append(entry.name)
            elif entry.is_dir() and entry.name in FORBIDDEN_WORKSPACE_ROOT_DIRS:
                forbidden_dirs.append(entry.name)

    required_entries = (
        "app",
        "web",
        "tests",
        "requirements.txt",
        "start.bat",
        "README.md",
    )
    missing_project_entries = [
        name for name in required_entries if not (proj_root / name).exists()
    ]

    clean = not stray_files and not forbidden_dirs and not missing_project_entries
    return {
        "clean": clean,
        "workspace_root": str(ws_root),
        "project_root": str(proj_root),
        "stray_files": stray_files,
        "forbidden_dirs": forbidden_dirs,
        "missing_project_entries": missing_project_entries,
    }


def assert_workspace_clean(
    workspace_root: Path | None = None,
    project_root: Path | None = None,
) -> None:
    """Assert workspace cleanliness and required project layout."""
    report = check_workspace_cleanliness(workspace_root, project_root)
    if not report["clean"]:
        raise AssertionError(f"Workspace cleanliness check failed: {report}")


# ----------------------------------------------------------------------
# Playwright Edge UI helpers
# ----------------------------------------------------------------------
def login_via_edge_modal(
    page: Any,
    base_url: str,
    password: str = DEFAULT_ADMIN_PASSWORD,
) -> None:
    """Open the Web console in Playwright Edge and log in via the admin modal."""
    page.goto(base_url, wait_until="domcontentloaded")
    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except Exception:  # noqa: BLE001
        pass

    pw_input = page.locator("input[type='password']").first
    try:
        pw_input.wait_for(state="visible", timeout=5000)
    except Exception:  # noqa: BLE001
        return

    pw_input.fill(password)

    submit_selectors = (
        "button[type='submit']",
        "button:has-text('登录')",
        "button:has-text('进入')",
        "button:has-text('确认')",
        "button:has-text('解锁')",
    )
    clicked = False
    for selector in submit_selectors:
        btn = page.locator(selector).first
        try:
            if btn.count() > 0 and btn.is_visible():
                btn.click()
                clicked = True
                break
        except Exception:  # noqa: BLE001
            continue

    if not clicked:
        pw_input.press("Enter")

    pw_input.wait_for(state="hidden", timeout=8000)


def switch_edge_module(page: Any, tab_label: str) -> None:
    """Switch to a named Chinese module/tab in the Web console."""
    pattern = re.compile(re.escape(tab_label))
    locators = (
        page.get_by_role("tab", name=pattern).first,
        page.get_by_role("button", name=pattern).first,
        page.locator(f"nav >> text={tab_label}").first,
        page.locator(f"aside >> text={tab_label}").first,
        page.get_by_text(tab_label, exact=False).first,
    )
    for locator in locators:
        try:
            if locator.count() > 0 and locator.is_visible():
                locator.click()
                page.wait_for_timeout(150)
                return
        except Exception:  # noqa: BLE001
            continue
    raise AssertionError(f"Could not find visible module tab matching {tab_label!r}")
