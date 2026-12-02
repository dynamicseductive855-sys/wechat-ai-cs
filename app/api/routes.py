"""REST API 层：把数据库、知识库、引擎装成一套给网页控制台用的接口。

设计要点（给后来接手的人）：
1. 所有业务写入都走 ``Database`` / ``KnowledgeProvider`` / ``Engine``，本层只做
   「参数校验 + 组装响应 + 鉴权」，不自己写 SQL。
2. 鉴权用 ``Bearer`` + HMAC 签名 Token（见 ``app/api/security.py``），
   除 ``/api/health``、``/api/auth/login``、``/api/webhook/inbound`` 外全部要求登录。
3. 响应字段名与 ``docs/PROJECT.md`` 里锁定的契约一一对应，E2E 测试直接按契约断言。
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from urllib.parse import urlsplit
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi import File, Form
from pydantic import BaseModel, Field, field_validator

from app.core.rules import validate_and_merge_rules
from app.config import (
    get_admin_password,
    get_bind_host,
    get_default_account_id,
    get_token_secret,
    is_loopback_host,
)
from app.core.guardrails import SUPPRESS_DUPLICATE, find_sensitive_words
from app.core.importer import ChatHistoryImporter
from app.core.llm_client import build_llm_client
from app.db.database import (
    DEFAULT_RULES,
    VALID_DM_LIST_MODES,
    VALID_ITEM_TYPES,
    VALID_LLM_MODES,
    VALID_LIST_TYPES,
    Database,
    mask_api_key,
    utc_now_iso,
)
from app.knowledge.presets import import_preset_pack, list_presets
from app.knowledge.provider import KnowledgeProvider
from app.core.learner import SelfLearner
from app.core.engine import CustomerServiceEngine
from app.adapters.mock_adapter import MockAdapter
from app.adapters.webhook_adapter import SECRET_HEADER, WebhookAdapter
from app.adapters.base import InboundMessage, OutboundMessage

from .security import check_password, issue_token, verify_token

logger = logging.getLogger(__name__)

DEFAULT_ADMIN_PASSWORD = "admin123"
LOGIN_MAX_FAILURES = 15
LOGIN_WINDOW_SECONDS = 60.0
_login_failures: dict[str, list[float]] = {}


def _host_without_port(value: str) -> str:
    """从 ``Host`` 头里取主机名：``127.0.0.1:8000`` → ``127.0.0.1``，``[::1]:80`` → ``[::1]``。"""
    text_value = (value or "").strip()
    if not text_value:
        return ""
    if text_value.startswith("["):
        end = text_value.find("]")
        return text_value[: end + 1] if end > 0 else text_value
    if text_value.count(":") == 1:
        return text_value.split(":", 1)[0]
    return text_value


def _local_host_token(host: str) -> bool:
    """是否属于「本机/测试客户端」。

    ``TestClient`` 的 client host 是 ``testclient``、Host 头是 ``testserver``，
    它们不是真实网络来源，按本机处理，否则所有单测都会被 403。
    """
    value = (host or "").strip().lower()
    if value in {"", "testclient", "testserver"}:
        return True
    return is_loopback_host(value)


def _exposed_hosts(request: Request) -> list[str]:
    """列出这次请求里能暴露「服务对外可访问」的来源（只返回非本机的那些）。"""
    candidates = [
        ("绑定地址", get_bind_host()),
        ("来源地址", getattr(request.client, "host", "") or ""),
        ("Host 头", _host_without_port(request.headers.get("host", ""))),
    ]
    return [f"{label}（{value}）" for label, value in candidates if not _local_host_token(value)]


def _login_key(request: Request) -> str:
    return (getattr(request.client, "host", "") or "unknown").strip().lower() or "unknown"


def _login_failure_count(key: str) -> int:
    now = time.monotonic()
    stamps = [item for item in _login_failures.get(key, []) if now - item < LOGIN_WINDOW_SECONDS]
    if stamps:
        _login_failures[key] = stamps
    else:
        _login_failures.pop(key, None)
    return len(stamps)


def _record_login_failure(key: str) -> None:
    _login_failures.setdefault(key, []).append(time.monotonic())
    now = time.monotonic()
    for stale_key in [k for k, items in _login_failures.items() if not items or now - max(items) >= LOGIN_WINDOW_SECONDS]:
        _login_failures.pop(stale_key, None)

router = APIRouter(prefix="/api")

RULES_KEYS = tuple(DEFAULT_RULES.keys())


# ---------------------------------------------------------------------------
# 请求体模型（用 Pydantic 做参数校验：格式错误统一返回 422，语义错误才返回 400）
# ---------------------------------------------------------------------------


class LoginPayload(BaseModel):
    """登录请求：``password`` 必填，缺字段由 FastAPI 返回 422。"""

    password: str


class ContactCreatePayload(BaseModel):
    account_id: str = ""
    contact_id: str = Field(min_length=1)
    nickname: str = ""
    is_group: bool = False
    list_type: str = "normal"

    @field_validator("list_type")
    @classmethod
    def _validate_list_type(cls, value: str) -> str:
        if value not in VALID_LIST_TYPES:
            raise ValueError(f"list_type 必须是 {sorted(VALID_LIST_TYPES)} 之一")
        return value


class ContactSettingsPayload(BaseModel):
    account_id: str = ""
    nickname: str | None = None
    list_type: str | None = None
    ai_paused: bool | None = None
    summary: str | None = None

    @field_validator("list_type")
    @classmethod
    def _validate_list_type(cls, value: str | None) -> str | None:
        if value is not None and value not in VALID_LIST_TYPES:
            raise ValueError(f"list_type 必须是 {sorted(VALID_LIST_TYPES)} 之一")
        return value


class ReviewPayload(BaseModel):
    decision: str = ""
    action: str = ""
    account_id: str = ""

    @field_validator("decision", "action")
    @classmethod
    def _validate_decision(cls, value: str) -> str:
        text = str(value or "").strip().lower()
        if text and text not in REVIEW_DECISIONS:
            raise ValueError("decision 只能是 approve 或 reject")
        return text



REVIEW_DECISIONS = {
    "approve",
    "approved",
    "accept",
    "reject",
    "rejected",
    "decline",
}


# ---------------------------------------------------------------------------
# 上下文
# ---------------------------------------------------------------------------


@dataclass
class ApiContext:
    """API 层需要的依赖集合（由 ``app.main.create_app`` 注入）。"""

    db: Database
    provider: KnowledgeProvider
    learner: SelfLearner
    engine: CustomerServiceEngine
    mock_adapter: MockAdapter
    webhook_adapter: WebhookAdapter
    account_id: str = ""

    def account(self, account_id: str | None) -> str:
        return (account_id or self.account_id or get_default_account_id()).strip() or "default_bot"


def get_ctx(request: Request) -> ApiContext:
    ctx = getattr(request.app.state, "ctx", None)
    if ctx is None:  # pragma: no cover - create_app 一定会注入
        raise HTTPException(status_code=500, detail="服务未初始化")
    return ctx


# ---------------------------------------------------------------------------
# 鉴权
# ---------------------------------------------------------------------------


def _extract_bearer(authorization: str | None) -> str:
    raw = (authorization or "").strip()
    if not raw:
        return ""
    parts = raw.split(None, 1)
    if len(parts) == 2 and parts[0].lower() in {"bearer", "token"}:
        return parts[1].strip()
    if len(parts) == 1:
        return parts[0].strip()
    return ""


def require_auth(
    request: Request,
    authorization: str | None = Header(default=None),
) -> None:
    token = _extract_bearer(authorization)
    if not token or not verify_token(get_token_secret(), token):
        raise HTTPException(status_code=401, detail="未登录或登录已过期")


# ---------------------------------------------------------------------------
# 健康检查与登录
# ---------------------------------------------------------------------------


@router.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "version": "1.0.0"}


def _login_guard(request: Request) -> str:
    """登录前的共用防护（R4 #2 / R5 #1）。

    ``/api/auth/login`` 与 ``/api/auth/login-soft`` 必须走同一套规则，否则网页
    走 soft 接口就等于绕过了「对外暴露时禁用默认密码」与「失败次数限流」。
    返回来源 IP 的限流键，供密码错误时记账。
    """
    key = _login_key(request)
    if _login_failure_count(key) >= LOGIN_MAX_FAILURES:
        raise HTTPException(
            status_code=429,
            detail=f"密码错误次数过多（{LOGIN_MAX_FAILURES} 次/分钟），请稍后再试",
        )
    exposed = _exposed_hosts(request)
    if exposed and get_admin_password() == DEFAULT_ADMIN_PASSWORD:
        raise HTTPException(
            status_code=403,
            detail=(
                "检测到服务对外可访问（" + "、".join(exposed) + "），但仍在使用默认管理员密码。"
                "请先设置环境变量 WECHAT_AI_ADMIN_PASSWORD，再启动服务。"
            ),
        )
    return key


@router.post("/auth/login")
def login(payload: LoginPayload, request: Request) -> dict[str, Any]:
    password = payload.password or ""
    key = _login_guard(request)
    if not check_password(get_admin_password(), password):
        _record_login_failure(key)
        raise HTTPException(status_code=401, detail="管理员密码错误，请重新输入（错误 401）")
    return issue_token(get_token_secret())


@router.post("/auth/login-soft")
def login_soft(payload: LoginPayload, request: Request) -> dict[str, Any]:
    """网页控制台专用的登录接口（语义与 ``/api/auth/login`` 一致）。

    区别只有一点：密码错误时返回 **200 + ``ok=false``**，而不是 401。
    「对外暴露 + 默认密码」仍返回 403、「失败次数超限」仍返回 429——
    两者与 ``/api/auth/login`` 共用 ``_login_guard``，不允许被 soft 接口绕过。
    浏览器会把 401 响应记成一条 ``Failed to load resource`` 的 console error，
    而控制台的验收标准是「零 console 报错」；把「用户输错密码」这种正常交互
    记成前端异常会掩盖真正的报错。API 客户端（脚本 / 第三方）仍应使用
    返回标准 401 的 ``/api/auth/login``。
    """
    password = payload.password or ""
    key = _login_guard(request)
    if not check_password(get_admin_password(), password):
        _record_login_failure(key)
        return {"ok": False, "message": "密码错误，请重新输入"}
    token = issue_token(get_token_secret())
    return {"ok": True, "message": "登录成功", **token}


@router.get("/auth/me", dependencies=[Depends(require_auth)])
def whoami() -> dict[str, Any]:
    return {"authenticated": True}

# ---------------------------------------------------------------------------
# 联系人
# ---------------------------------------------------------------------------


@router.get("/contacts", dependencies=[Depends(require_auth)])
def list_contacts(
    ctx: ApiContext = Depends(get_ctx),
    account_id: str = Query(default=""),
    is_group: bool | None = Query(default=None),
    list_type: str = Query(default=""),
    ai_paused: bool | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
) -> dict[str, Any]:
    acct = ctx.account(account_id)
    rows = ctx.db.list_contacts(
        acct,
        is_group=is_group,
        list_type=(list_type or None),
        ai_paused=ai_paused,
        limit=limit,
    )
    return {"contacts": rows}


@router.post("/contacts", dependencies=[Depends(require_auth)])
def create_contact(payload: ContactCreatePayload, ctx: ApiContext = Depends(get_ctx)) -> dict[str, Any]:
    acct = ctx.account(payload.account_id)
    contact_id = payload.contact_id.strip()
    if not contact_id:
        raise HTTPException(status_code=400, detail="contact_id 不能为空")
    before = ctx.db.get_contact(acct, contact_id)
    row = ctx.db.upsert_contact(
        acct,
        contact_id,
        nickname=payload.nickname,
        is_group=payload.is_group,
        list_type=payload.list_type,
    )
    return {**row, "contact": row, "created": before is None}


@router.get("/contacts/{contact_id}/messages", dependencies=[Depends(require_auth)])
def contact_messages(
    contact_id: str,
    ctx: ApiContext = Depends(get_ctx),
    account_id: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    acct = ctx.account(account_id)
    contact = ctx.db.get_contact(acct, contact_id)
    if contact is None:
        raise HTTPException(status_code=404, detail="联系人不存在")
    messages = ctx.db.get_messages(acct, contact_id, limit=limit)
    return {"contact": contact, "messages": messages}


@router.patch("/contacts/{contact_id}/settings", dependencies=[Depends(require_auth)])
@router.put("/contacts/{contact_id}/settings", dependencies=[Depends(require_auth)])
def update_contact_settings(
    contact_id: str,
    payload: ContactSettingsPayload,
    ctx: ApiContext = Depends(get_ctx),
    account_id: str = Query(default=""),
) -> dict[str, Any]:
    acct = ctx.account(account_id or payload.account_id)
    if ctx.db.get_contact(acct, contact_id) is None:
        raise HTTPException(status_code=404, detail="联系人不存在")
    row = ctx.db.update_contact_settings(
        acct,
        contact_id,
        nickname=payload.nickname,
        list_type=payload.list_type,
        ai_paused=payload.ai_paused,
        summary=payload.summary,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="联系人不存在")
    return {"contact": row}


# ---------------------------------------------------------------------------
# 模拟发送（网页端「模拟微信聊天」用）
# ---------------------------------------------------------------------------


@router.post("/mock/send", dependencies=[Depends(require_auth)])
async def mock_send(payload: dict[str, Any], ctx: ApiContext = Depends(get_ctx)) -> dict[str, Any]:
    acct = ctx.account(payload.get("account_id"))
    data = dict(payload)
    data["account_id"] = acct
    inbound = ctx.mock_adapter.parse_inbound(data)
    result = await ctx.engine.handle(inbound)
    return {
        "replied": result.replied,
        "reply": result.reply if result.replied else None,
        "suppressed_reason": result.suppressed_reason,
        "debug": result.debug.to_dict(),
    }


# ---------------------------------------------------------------------------
# 历史记录导入
# ---------------------------------------------------------------------------


def _import_result_payload(result: dict[str, Any]) -> dict[str, Any]:
    inserted = int(result.get("inserted_messages") or 0)
    skipped = int(result.get("skipped_duplicates") or 0)
    return {
        "inserted": inserted,
        "skipped": skipped,
        "inserted_messages": inserted,
        "skipped_duplicates": skipped,
        "extracted_style_pairs": int(result.get("extracted_style_pairs") or 0),
        "contact_id": result.get("contact_id") or "",
    }


@router.post("/import/chat-history", dependencies=[Depends(require_auth)])
async def import_chat_history(
    request: Request,
    ctx: ApiContext = Depends(get_ctx),
    account_id: str = Query(default=""),
    contact_id: str = Form(default=""),
    fmt: str = Form(default="auto"),
    is_group: bool = Form(default=False),
    extract_style_pairs: bool = Form(default=True),
    nickname: str = Form(default=""),
    file: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    acct = ctx.account(account_id)
    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type:
        if file is None:
            raise HTTPException(status_code=400, detail="请上传聊天记录文件（字段名 file）")
        raw = (await file.read()).decode("utf-8", errors="replace")
    else:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="请求体必须是 JSON 或 multipart 文件")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
        acct = ctx.account(body.get("account_id") or account_id)
        contact_id = str(body.get("contact_id") or contact_id or "")
        fmt = str(body.get("fmt") or fmt or "auto")
        is_group = bool(body.get("is_group", is_group))
        extract_style_pairs = bool(body.get("extract_style_pairs", extract_style_pairs))
        nickname = str(body.get("nickname") or nickname or "")
        raw = str(body.get("content") or body.get("text") or body.get("raw_text") or "")

    if not raw.strip():
        raise HTTPException(status_code=400, detail="聊天记录内容为空")

    importer = ChatHistoryImporter(ctx.db, ctx.provider)
    result = importer.import_history(
        account_id=acct,
        contact_id=(contact_id or "imported_contact").strip() or "imported_contact",
        raw_text=raw,
        fmt=fmt or "auto",
        extract_style_pairs=extract_style_pairs,
        is_group=is_group,
        nickname=nickname,
    )
    return _import_result_payload(result)


# ---------------------------------------------------------------------------
# 知识库
# ---------------------------------------------------------------------------


@router.get("/knowledge/presets", dependencies=[Depends(require_auth)])
def knowledge_presets() -> dict[str, Any]:
    return {"presets": list_presets()}


@router.post("/knowledge/presets/{pack_id}/import", dependencies=[Depends(require_auth)])
@router.post("/knowledge/presets", dependencies=[Depends(require_auth)])
def install_preset(
    payload: dict[str, Any] | None = None,
    pack_id: str = "",
    ctx: ApiContext = Depends(get_ctx),
    account_id: str = Query(default=""),
) -> dict[str, Any]:
    body = payload or {}
    chosen = (pack_id or str(body.get("pack_id") or "")).strip()
    if not chosen:
        raise HTTPException(status_code=400, detail="pack_id 不能为空")
    acct = ctx.account(account_id or body.get("account_id"))
    try:
        result = import_preset_pack(ctx.provider, acct, chosen)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "pack_id": chosen,
        "inserted": int(result.get("inserted") or 0),
        "skipped": int(result.get("skipped") or 0),
    }


@router.get("/knowledge/search", dependencies=[Depends(require_auth)])
def knowledge_search(
    ctx: ApiContext = Depends(get_ctx),
    q: str = Query(default=""),
    top_k: int = Query(default=5, ge=1, le=20),
    account_id: str = Query(default=""),
) -> dict[str, Any]:
    acct = ctx.account(account_id)
    query = (q or "").strip()
    if not query:
        return {"faq_hits": [], "style_hits": [], "query": ""}
    faq_hits = ctx.provider.search(acct, query, item_types=("faq", "doc"), top_k=top_k)
    style_hits = ctx.provider.search(acct, query, item_types=("style_pair",), top_k=top_k)
    return {"faq_hits": faq_hits, "style_hits": style_hits, "query": query}


@router.get("/knowledge", dependencies=[Depends(require_auth)])
def list_knowledge(
    ctx: ApiContext = Depends(get_ctx),
    item_type: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    account_id: str = Query(default=""),
) -> dict[str, Any]:
    if item_type and item_type not in VALID_ITEM_TYPES:
        raise HTTPException(status_code=400, detail=f"item_type 必须是 {sorted(VALID_ITEM_TYPES)} 之一")
    items = ctx.provider.list_items(
        ctx.account(account_id),
        item_type=(item_type or None),
        limit=limit,
        offset=offset,
    )
    return {"items": items}


@router.post("/knowledge", dependencies=[Depends(require_auth)])
async def add_knowledge(
    request: Request,
    ctx: ApiContext = Depends(get_ctx),
    account_id: str = Query(default=""),
) -> dict[str, Any]:
    content_type = (request.headers.get("content-type") or "").lower()
    acct = ctx.account(account_id)

    # 文件上传：支持 .md / .txt / .csv / .json 文档切片入库
    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="请上传知识文档（字段名 file）")
        raw = await upload.read()
        if not raw:
            raise HTTPException(status_code=400, detail="上传的文件是空的")
        item_type = str(form.get("item_type") or "doc")
        if item_type not in VALID_ITEM_TYPES:
            raise HTTPException(status_code=400, detail=f"item_type 必须是 {sorted(VALID_ITEM_TYPES)} 之一")
        result = ctx.provider.ingest_document(
            acct,
            str(getattr(upload, "filename", "") or "upload.txt"),
            raw,
            item_type=item_type,
            tags=str(form.get("tags") or ""),
            source="upload",
        )
        return {
            "inserted": int(result.get("inserted") or 0),
            "skipped": int(result.get("skipped") or 0),
            "filename": str(getattr(upload, "filename", "") or ""),
        }

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 或 multipart 文件")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")

    item_type = str(payload.get("item_type") or "faq")
    if item_type not in VALID_ITEM_TYPES:
        raise HTTPException(status_code=400, detail=f"item_type 必须是 {sorted(VALID_ITEM_TYPES)} 之一")
    title = str(payload.get("title") or "").strip()
    content = str(payload.get("content") or "").strip()
    if not title or not content:
        raise HTTPException(status_code=400, detail="标题和内容都不能为空")
    acct = ctx.account(payload.get("account_id") or account_id)
    result = dict(
        ctx.provider.add_item(
            acct,
            item_type,
            title,
            content,
            tags=str(payload.get("tags") or ""),
            source=str(payload.get("source") or "manual"),
        )
    )
    inserted = bool(result.pop("inserted", True))
    return {"item": result, "inserted": inserted}


@router.delete("/knowledge/{item_id}", dependencies=[Depends(require_auth)])
def delete_knowledge(
    item_id: str,
    ctx: ApiContext = Depends(get_ctx),
    account_id: str = Query(default=""),
) -> dict[str, Any]:
    acct = ctx.account(account_id)
    if ctx.db.get_knowledge_item(acct, item_id) is None:
        raise HTTPException(status_code=404, detail="知识条目不存在")
    ok = ctx.provider.delete_item(acct, item_id)
    if not ok:
        raise HTTPException(status_code=404, detail="知识条目不存在")
    return {"deleted": True}


# ---------------------------------------------------------------------------
# 自学习
# ---------------------------------------------------------------------------


@router.post("/learning/feedback", dependencies=[Depends(require_auth)])
def learning_feedback(payload: dict[str, Any], ctx: ApiContext = Depends(get_ctx)) -> dict[str, Any]:
    action = str(payload.get("action") or "").strip().lower()
    if action not in {"like", "correct"}:
        raise HTTPException(status_code=400, detail="action 只能是 like 或 correct")
    question = str(payload.get("question") or "").strip()
    reply = str(payload.get("reply") or "").strip()
    if not question or not reply:
        raise HTTPException(status_code=400, detail="question 和 reply 都不能为空")
    acct = ctx.account(payload.get("account_id"))
    item = ctx.learner.record_feedback(
        account_id=acct,
        contact_id=str(payload.get("contact_id") or ""),
        question=question,
        reply=reply,
        action=action,
    )
    return {"saved": True, "item": item}


@router.get("/learning/candidates", dependencies=[Depends(require_auth)])
def list_candidates(
    ctx: ApiContext = Depends(get_ctx),
    status: str = Query(default="pending"),
    limit: int = Query(default=100, ge=1, le=500),
    account_id: str = Query(default=""),
) -> dict[str, Any]:
    rows = ctx.db.list_learning_candidates(ctx.account(account_id), status=status or "pending", limit=limit)
    return {"candidates": rows, "status": status}


@router.post("/learning/candidates/{candidate_id}/review", dependencies=[Depends(require_auth)])
def review_candidate(
    candidate_id: str,
    payload: ReviewPayload,
    ctx: ApiContext = Depends(get_ctx),
    account_id: str = Query(default=""),
) -> dict[str, Any]:
    decision = payload.decision or payload.action
    aliases = {"approve": "approved", "approved": "approved", "accept": "approved",
               "reject": "rejected", "rejected": "rejected", "decline": "rejected"}
    status = aliases.get(decision)
    if status is None:
        raise HTTPException(status_code=400, detail="decision 只能是 approve 或 reject")
    acct = ctx.account(account_id or payload.account_id)
    if ctx.db.get_learning_candidate(acct, candidate_id) is None:
        raise HTTPException(status_code=404, detail="候补条目不存在")
    candidate, promoted = ctx.learner.review_candidate(acct, candidate_id, status)
    return {"candidate": candidate, "promoted_item": promoted}


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------

MIN_LLM_TEMPERATURE, MAX_LLM_TEMPERATURE = 0.0, 2.0


def _bad_request(detail: str) -> HTTPException:
    """审查 #5/#7：格式与取值范围错误统一 422（400 只留给语义冲突）。"""
    return HTTPException(status_code=422, detail=detail)


def _merge_rules_patch(current: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """把 rules patch 合进当前值（省略=不改，``null``=恢复默认），失败转 422。

    真正的校验逻辑在 :func:`app.core.rules.validate_and_merge_rules`，
    与 ``Database.update_account_settings`` 共用同一套实现。
    """
    try:
        return validate_and_merge_rules(current or {}, patch, DEFAULT_RULES)
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc


def _validate_settings_payload(
    payload: dict[str, Any], current_rules: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """校验账号字段与 rules；返回合并后的 rules（``rules`` 缺省时返回 ``None``）。"""
    if "llm_mode" in payload and payload["llm_mode"] is not None:
        mode = str(payload["llm_mode"])
        if mode not in VALID_LLM_MODES:
            raise _bad_request(f"llm_mode 必须是 {sorted(VALID_LLM_MODES)} 之一")
    if payload.get("llm_temperature") is not None:
        if isinstance(payload["llm_temperature"], bool):
            raise _bad_request("llm_temperature 必须是数字")
        try:
            temperature = float(payload["llm_temperature"])
        except (TypeError, ValueError) as exc:
            raise _bad_request("llm_temperature 必须是数字") from exc
        if not (MIN_LLM_TEMPERATURE <= temperature <= MAX_LLM_TEMPERATURE):
            raise _bad_request(f"llm_temperature 必须在 {MIN_LLM_TEMPERATURE}~{MAX_LLM_TEMPERATURE} 之间")
    if "name" in payload and payload["name"] is not None and not str(payload["name"]).strip():
        raise _bad_request("客服名称不能为空")

    rules = payload.get("rules")
    if rules is None:
        return None
    if not isinstance(rules, dict):
        raise _bad_request("rules 必须是对象")

    return _merge_rules_patch(current_rules or {}, rules)


def _settings_payload(account: dict[str, Any]) -> dict[str, Any]:
    api_key = str(account.get("llm_api_key") or "")
    payload = {
        "account_id": account.get("account_id", ""),
        "name": account.get("name", ""),
        "bot_aliases": list(account.get("bot_aliases") or []),
        "system_prompt": account.get("system_prompt", ""),
        "llm_mode": account.get("llm_mode", "mock"),
        "llm_base_url": account.get("llm_base_url", ""),
        "llm_model": account.get("llm_model", ""),
        "llm_temperature": account.get("llm_temperature", 0.6),
        "rules": dict(account.get("rules") or {}),
        "has_api_key": bool(api_key),
        "llm_api_key_masked": mask_api_key(api_key),
    }
    return payload


@router.get("/settings", dependencies=[Depends(require_auth)])
def get_settings(ctx: ApiContext = Depends(get_ctx), account_id: str = Query(default="")) -> dict[str, Any]:
    acct = ctx.account(account_id)
    account = ctx.db.get_or_create_account(acct)
    return _settings_payload(account)


@router.put("/settings", dependencies=[Depends(require_auth)])
def update_settings(
    payload: dict[str, Any],
    ctx: ApiContext = Depends(get_ctx),
    account_id: str = Query(default=""),
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise _bad_request("请求体必须是 JSON 对象")
    acct = ctx.account(account_id or payload.get("account_id"))
    current = ctx.db.get_or_create_account(acct)
    merged_rules = _validate_settings_payload(payload, dict(current.get("rules") or {}))

    fields: dict[str, Any] = {}
    for key in ("name", "system_prompt", "llm_mode", "llm_base_url", "llm_model"):
        if payload.get(key) is not None:
            fields[key] = str(payload[key]).strip() if key != "system_prompt" else str(payload[key])
    if payload.get("bot_aliases") is not None:
        aliases = payload["bot_aliases"]
        if not isinstance(aliases, list):
            raise _bad_request("bot_aliases 必须是数组")
        cleaned = [str(alias).strip() for alias in aliases if str(alias).strip()]
        if not cleaned:
            raise _bad_request("bot_aliases 至少保留一个别名")
        fields["bot_aliases"] = cleaned
    if payload.get("llm_temperature") is not None:
        fields["llm_temperature"] = max(MIN_LLM_TEMPERATURE, min(MAX_LLM_TEMPERATURE, float(payload["llm_temperature"])))

    if "llm_api_key" in payload and payload["llm_api_key"] is not None:
        fields["llm_api_key"] = str(payload["llm_api_key"]).strip()

    if merged_rules is not None:
        fields["rules"] = merged_rules

    account = ctx.db.update_account_settings(acct, **fields)
    return _settings_payload(account)


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------


@router.delete("/history/dry-run", dependencies=[Depends(require_auth)])
def clear_dry_run_history(
    ctx: ApiContext = Depends(get_ctx),
    account_id: str = Query(default=""),
) -> dict[str, Any]:
    """清理当前账号的「试跑」用量记录（``channel='mock'``）。

    只影响统计与用量日志，不动真实会话与知识库；用于演示结束后一键清空演示数据。
    """
    acct = ctx.account(account_id)
    deleted = ctx.db.clear_mock_usage_logs(acct)
    return {"ok": True, "deleted": deleted, "channel": "mock", "message": f"已清理 {deleted} 条试跑记录"}


@router.get("/stats", dependencies=[Depends(require_auth)])
def get_stats(
    ctx: ApiContext = Depends(get_ctx),
    account_id: str = Query(default=""),
    recent_limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    return ctx.db.get_usage_stats(ctx.account(account_id), recent_limit=recent_limit)


# ---------------------------------------------------------------------------
# Webhook 通道
# ---------------------------------------------------------------------------


@router.post("/webhook/inbound")
async def webhook_inbound(
    payload: dict[str, Any],
    request: Request,
    ctx: ApiContext = Depends(get_ctx),
    x_webhook_secret: str | None = Header(default=None),
) -> dict[str, Any]:
    acct_hint = str(payload.get("account_id") or payload.get("bot_id") or "").strip()
    acct = ctx.account(acct_hint)
    account = ctx.db.get_or_create_account(acct)
    rules = dict(account.get("rules") or {})
    expected = str(rules.get("webhook_secret") or "")
    provided = x_webhook_secret or request.headers.get("X-Webhook-Secret") or ""

    # R4 #1：只看绑定地址会被 `--host 0.0.0.0` 绕开环境变量，
    # 因此同时检查「绑定地址 / TCP 来源地址 / Host 头」，任一非本机且密钥为空即拒绝。
    exposed = _exposed_hosts(request)
    if exposed and not expected:
        raise HTTPException(
            status_code=403,
            detail=(
                "检测到服务对外可访问（" + "、".join(exposed) + "）且未配置 Webhook 密钥，"
                "为防止公网被刷已拒绝该回调。请先在「通道接入与运营数据」里设置密钥。"
            ),
        )

    # 审查 #7：密钥错误统一 401（未通过身份校验）
    if not ctx.webhook_adapter.verify_secret(provided, expected):
        raise HTTPException(status_code=401, detail="Webhook 密钥不正确")

    data = dict(payload)
    data["account_id"] = acct
    try:
        inbound = ctx.webhook_adapter.parse_inbound(data)
    except ValueError as exc:
        # R4 #6：消息体字段非法属于「格式错误」，统一 422（此前会冒泡成 500）
        raise HTTPException(status_code=422, detail=f"Webhook 消息格式不合法：{exc}") from exc
    result = await ctx.engine.handle(inbound)

    # 审查 #1：同一条外部消息重复投递——200 + duplicate，且不回复、不写用量
    if result.suppressed_reason == SUPPRESS_DUPLICATE:
        return {
            "ok": True,
            "duplicate": True,
            "replied": False,
            "reply": None,
            "suppressed_reason": SUPPRESS_DUPLICATE,
            "outbound": None,
            "debug": result.debug.to_dict(),
        }

    outbound: dict[str, Any] | None = None
    callback_url = str(rules.get("outbound_webhook_url") or "").strip()
    if result.replied and result.reply:
        message = OutboundMessage(
            account_id=acct,
            channel=inbound.channel or "webhook",
            contact_id=inbound.contact_id,
            reply_to_sender_id=inbound.sender_id,
            reply_to_sender_name=inbound.sender_name,
            is_group=inbound.is_group,
            content=result.reply,
        )
        # 审查 #6：对外回调统一 envelope（保留 is_group/sender 等既有字段，向后兼容）
        outbound = {
            "schema_version": "1",
            **message.to_dict(),
            "reply_to_external_id": inbound.external_message_id or None,
            "timestamp": utc_now_iso(),
        }
        if callback_url:
            # R4 #4：任务挂到 app.state.bg_tasks 上，shutdown 时能等到/取消，
            # 不会在 db.close() 之后还去写 usage_logs。
            task = asyncio.create_task(
                _push_outbound(
                    callback_url,
                    outbound,
                    str(rules.get("webhook_secret") or ""),
                    ctx=ctx,
                    account_id=acct,
                    contact_id=inbound.contact_id,
                    channel=message.channel,
                ),
                name="outbound-callback",
            )
            bg_tasks = getattr(request.app.state, "bg_tasks", None)
            if bg_tasks is None:
                bg_tasks = set()
                request.app.state.bg_tasks = bg_tasks
            bg_tasks.add(task)
            task.add_done_callback(bg_tasks.discard)

    return {
        "ok": True,
        "duplicate": False,
        "replied": result.replied,
        "reply": result.reply,
        "suppressed_reason": result.suppressed_reason,
        "outbound": outbound,
        "debug": result.debug.to_dict(),
    }


def _callback_host_label(url: str) -> str:
    """回调地址的脱敏标签：只留 ``hostname[:port]``（R5 #2）。

    绝不用字符串切分——``https://user:pass@host:9000/cb?token=x`` 用切分会把
    ``user:pass@host:9000`` 整段当成 host 写进日志与数据库。
    """
    try:
        parts = urlsplit(url or "")
        host = (parts.hostname or "").strip()
        port = parts.port
    except ValueError:
        return "invalid-host"
    if not host:
        return "invalid-host"
    return f"{host}:{port}" if port else host


async def _push_outbound(
    url: str,
    payload: dict[str, Any],
    secret: str = "",
    *,
    ctx: ApiContext | None = None,
    account_id: str = "",
    contact_id: str = "",
    channel: str = "webhook",
    attempts: int = 3,
) -> None:
    """把回复推给用户的出站回调；失败重试 2 次（指数退避），仍失败记 callback_failed。"""
    adapter = WebhookAdapter(outbound_url=url, secret=secret)
    # 只保留「错误类别 / HTTP 状态码」，绝不拼回原始异常文本（可能含完整 URL）
    last_kind = "push_failed"
    last_status: int | None = None
    headers = {SECRET_HEADER: secret} if secret else {}
    for index in range(max(1, attempts)):
        try:
            async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
                resp = await client.post(url, json=payload, headers=headers)
            if 200 <= resp.status_code < 300:
                return
            last_kind = "http"
            last_status = resp.status_code
        except Exception as exc:  # noqa: BLE001 - 回调失败不能影响主流程
            last_kind = type(exc).__name__
            last_status = None
        if index + 1 < attempts:
            await asyncio.sleep(0.5 * (2**index))

    target = _callback_host_label(url)
    reason = f"http_{last_status}" if last_kind == "http" else str(last_kind)
    logger.warning(
        "Webhook 出站回调失败（已重试 %s 次）：host=%s reason=%s",
        attempts - 1,
        target,
        reason,
    )
    if ctx is not None and account_id:
        try:
            ctx.db.add_usage_log(
                account_id,
                contact_id=contact_id,
                channel=channel,
                status="callback_failed",
                reason=f"{target} {reason}"[:200],
            )
        except Exception:  # noqa: BLE001 - 记账失败也不影响主流程
            pass


__all__ = ["router", "ApiContext", "get_ctx", "require_auth"]
