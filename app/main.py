"""FastAPI application entrypoint, HTTP endpoints, worker lifecycle, and security hardening."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from fastapi import (
    Body,
    Depends,
    FastAPI,
    HTTPException,
    Path as FastAPIPath,
    Query,
    Request,
    Response,
    status,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import ValidationError

from app.adapters import (
    parse_email_webhook,
    parse_github_webhook,
    verify_github_signature,
)
from app.config import Settings
from app.context import ContextEnricher
from app.evals import EvalReport, EvalRunner
from app.db import (
    EventNotFoundError,
    EventRepository,
    InvalidStateTransitionError,
    create_repository,
)
from app.events_bus import EventBroadcaster
from app.executors import ActionDispatcher
from app.gmail_poller import (
    GmailAuthError,
    GmailImapPoller,
    GmailNotConfiguredError,
    GmailSyncError,
    GmailUnsafeHostError,
)
from app.models import (
    AdapterIgnoredResponse,
    ApproveRequest,
    DLQRequeueAllResponse,
    DLQRequeueResponse,
    EventDetailResponse,
    EventListResponse,
    EventStatus,
    FeedbackListResponse,
    GmailSyncSummary,
    IntakeEventRequest,
    IntakeResponse,
    IntentType,
    KBDocCreateRequest,
    KBDocDeleteResponse,
    KBDocDetail,
    KBDocListResponse,
    KBDocMutationResponse,
    KBDocWriteRequest,
    KnowledgeBaseStatusResponse,
    MetricsResponse,
    ReindexResponse,
    RejectRequest,
    ReplayRequest,
    RetryFailedRequest,
    RetryFailedResponse,
    RuntimeSettingsResponse,
    RuntimeSettingsUpdateRequest,
    RuntimeTestRequest,
    RuntimeTestResponse,
    WorkspaceCreateRequest,
    WorkspaceCreateResponse,
    WorkspaceRecord,
)
from app.notifier import ActionNotifier
from app.pipeline import TriagePipeline
from app.rag import KnowledgeBaseIndex
from app.ratelimit import RateLimitRule, SlidingWindowRateLimiter, extract_client_ip
from app.sandbox import seed_sandbox_if_empty
from app.security import SecretCipher, hash_api_key, mask_secret
from app.triage import Triager, build_llm_provider
from app.worker import TriageWorker

UI_DIR = Path(__file__).resolve().parent / "ui"
UI_PATH = UI_DIR / "index.html"
LANDING_PATH = UI_DIR / "landing.html"
LANDING_JS_PATH = UI_DIR / "landing.js"
FAVICON_PATH = UI_DIR / "favicon.svg"
UI_CSS_PATH = UI_DIR / "styles.css"
UI_JS_PATH = UI_DIR / "app.js"
WIDGET_JS_PATH = UI_DIR / "widget.js"
EventIdParam = Annotated[
    str,
    FastAPIPath(
        ...,
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="Deterministic SHA-256 event identifier.",
    ),
]
WorkspaceIdParam = Annotated[
    str,
    FastAPIPath(
        ...,
        min_length=3,
        max_length=64,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="Workspace tenant identifier.",
    ),
]

_BLOCKED_LLM_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
    }
)


def _configure_logging(level: str) -> None:
    root_logger = logging.getLogger("triagepulse")
    if not root_logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        handler.setFormatter(formatter)
        root_logger.addHandler(handler)
    root_logger.setLevel(getattr(logging, level.upper(), logging.INFO))


def _mask_secret(secret: str) -> str:
    return mask_secret(secret)


def _validate_runtime_base_url(url: str, *, allow_private_webhooks: bool = False) -> str:
    cleaned = url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="LLM base URL must not contain credentials")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if parsed.scheme not in {"http", "https"} or not host:
        raise HTTPException(status_code=400, detail="LLM base URL must use http:// or https://")

    if not allow_private_webhooks:
        # Allow local Ollama explicitly on localhost:11434 while blocking general localhost ports & metadata hosts
        is_local_ollama = host == "localhost" and parsed.port == 11434 and parsed.scheme == "http"
        if not is_local_ollama:
            if host in _BLOCKED_LLM_HOSTNAMES or host.endswith((".local", ".internal")):
                raise HTTPException(
                    status_code=400,
                    detail="Blocked internal/metadata hostname in LLM base URL",
                )
            try:
                ip_obj = ipaddress.ip_address(host)
            except ValueError:
                ip_obj = None
            if ip_obj is not None and (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Blocked private/loopback/metadata IP in LLM base URL",
                )
    return cleaned


def _runtime_settings_snapshot(settings: Settings, triager: Triager) -> RuntimeSettingsResponse:
    return RuntimeSettingsResponse(
        llm_provider=settings.llm_provider,
        active_triage_provider=triager.provider_name,
        llm_base_url=settings.llm_base_url,
        llm_model=settings.llm_model,
        llm_timeout_seconds=settings.llm_timeout_seconds,
        llm_reasoning_effort=settings.llm_reasoning_effort,
        api_key_configured=bool(settings.llm_api_key),
        api_key_masked=_mask_secret(settings.llm_api_key),
        anthropic_key_configured=bool(settings.anthropic_api_key),
        anthropic_key_masked=_mask_secret(settings.anthropic_api_key),
        gemini_key_configured=bool(settings.gemini_api_key),
        gemini_key_masked=_mask_secret(settings.gemini_api_key),
        gmail_configured=bool(settings.gmail_imap_user and settings.gmail_imap_app_password),
        github_configured=bool(
            settings.github_webhook_secret or (settings.github_token and settings.github_target_repo)
        ),
        email_configured=bool(
            settings.resend_api_key
            or settings.smtp_host
            or (
                settings.gmail_auto_send_smtp
                and settings.gmail_imap_user
                and settings.gmail_imap_app_password
            )
        ),
    )


def _extract_bearer_or_api_key(request: Request) -> str:
    api_key = request.headers.get("X-API-Key", "").strip()
    auth_header = request.headers.get("Authorization", "").strip()
    bearer_token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    return api_key or bearer_token


async def _require_webhook_auth(request: Request) -> None:
    """Verify optional HMAC-SHA256 signature or shared secret on webhook intake."""
    secret: str = request.app.state.settings.webhook_secret
    if not secret:
        return

    signature_header = request.headers.get("X-Webhook-Signature", "").strip()
    secret_header = request.headers.get("X-Webhook-Secret", "").strip()

    if signature_header:
        raw_body = await request.body()
        expected_sig = "sha256=" + hmac.new(
            secret.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()
        if hmac.compare_digest(signature_header.lower(), expected_sig.lower()):
            return
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    if secret_header and hmac.compare_digest(secret_header, secret):
        return

    raise HTTPException(status_code=401, detail="Missing or invalid webhook authentication")


def _require_admin_auth(request: Request) -> None:
    """Verify optional admin API key on operational/HITL/DLQ endpoints."""
    expected_key: str = request.app.state.settings.admin_api_key
    if not expected_key:
        return

    candidate = _extract_bearer_or_api_key(request)
    if candidate and hmac.compare_digest(candidate, expected_key):
        return

    raise HTTPException(status_code=401, detail="Unauthorized: valid admin API key required")


def _require_workspace_creation_auth(request: Request) -> None:
    """Protect POST /workspaces behind ADMIN_API_KEY unless PUBLIC_WORKSPACE_SIGNUP=true."""
    if request.app.state.settings.public_workspace_signup:
        return
    _require_admin_auth(request)


def _resolve_workspace_auth(request: Request) -> str:
    """
    Authenticate caller and return strict workspace_id for tenant isolation.

    - Matching ADMIN_API_KEY: defaults to 'default', or honors X-Workspace-Id if present.
    - Matching workspace API key: binds caller strictly to that workspace_id (403 on mismatch).
    - Invalid API key: 401 Unauthorized (even when ADMIN_API_KEY is unset).
    - Unauthenticated caller on non-default workspace: always 401 Unauthorized.
    - Unauthenticated caller on 'default' when ADMIN_API_KEY is set:
      - If PUBLIC_SANDBOX_READONLY=true: permits GET/HEAD/OPTIONS on 'default',
        and rejects mutating methods with 403 inviting Private Workspace signup.
      - Otherwise: 401 Unauthorized.
    """
    cur_settings: Settings = request.app.state.settings
    repo: EventRepository = request.app.state.repo
    expected_admin = cur_settings.admin_api_key
    candidate = _extract_bearer_or_api_key(request)
    requested_ws_hdr = request.headers.get("X-Workspace-Id", "").strip()

    if expected_admin and candidate and hmac.compare_digest(candidate, expected_admin):
        target_ws = requested_ws_hdr or "default"
        if target_ws != "default" and repo.get_workspace(target_ws) is None:
            raise HTTPException(status_code=404, detail=f"Workspace '{target_ws}' not found")
        request.state.workspace_id = target_ws
        return target_ws

    if candidate:
        ws = repo.get_workspace_by_api_key_hash(hash_api_key(candidate))
        if ws is None:
            raise HTTPException(status_code=401, detail="Unauthorized: valid API key required")
        if requested_ws_hdr and requested_ws_hdr != ws.workspace_id:
            raise HTTPException(
                status_code=403,
                detail="Forbidden: workspace API key cannot access another workspace",
            )
        request.state.workspace_id = ws.workspace_id
        return ws.workspace_id

    if requested_ws_hdr and requested_ws_hdr != "default":
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: workspace API key required for tenant workspace",
        )

    if expected_admin:
        if cur_settings.public_sandbox_readonly:
            if request.method.upper() in {"GET", "HEAD", "OPTIONS"}:
                request.state.workspace_id = "default"
                return "default"
            raise HTTPException(
                status_code=403,
                detail=(
                    "Public sandbox is read-only. Create a free Private Workspace "
                    "to test approvals, KB edits, and BYOK."
                ),
            )
        raise HTTPException(status_code=401, detail="Unauthorized: valid admin API key required")

    request.state.workspace_id = "default"
    return "default"


def _ws(request: Request) -> str:
    return str(getattr(request.state, "workspace_id", None) or "default")


def _rate_limit_intake(request: Request) -> None:
    cur: Settings = request.app.state.settings
    if not cur.rate_limit_enabled:
        return
    limiter: SlidingWindowRateLimiter = request.app.state.rate_limiter
    client_ip = extract_client_ip(request)
    allowed, retry_after = limiter.check_and_record(
        bucket="intake",
        client_id=client_ip,
        rule=RateLimitRule(max_requests=cur.rate_limit_intake_per_min, window_seconds=60),
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded for intake endpoint. Retry after {retry_after}s.",
            headers={"Retry-After": str(retry_after)},
        )


def _rate_limit_workspaces(request: Request) -> None:
    cur: Settings = request.app.state.settings
    if not cur.rate_limit_enabled:
        return
    limiter: SlidingWindowRateLimiter = request.app.state.rate_limiter
    client_ip = extract_client_ip(request)
    allowed, retry_after = limiter.check_and_record(
        bucket="workspace_create",
        client_id=client_ip,
        rule=RateLimitRule(max_requests=cur.rate_limit_workspaces_per_hour, window_seconds=3600),
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded for workspace creation. Retry after {retry_after}s.",
            headers={"Retry-After": str(retry_after)},
        )


def create_app(
    settings: Settings | None = None,
    repo: EventRepository | None = None,
    triager: Triager | None = None,
    notifier: ActionNotifier | None = None,
    worker: TriageWorker | None = None,
    start_worker: bool = True,
    kb_index: KnowledgeBaseIndex | None = None,
    context_enricher: ContextEnricher | None = None,
    action_dispatcher: ActionDispatcher | None = None,
    gmail_poller: GmailImapPoller | None = None,
    broadcaster: EventBroadcaster | None = None,
) -> FastAPI:
    """Application factory supporting clean dependency injection and worker lifecycle."""
    resolved_settings = settings or Settings.from_env()
    _configure_logging(resolved_settings.log_level)

    owns_repo = repo is None
    resolved_repo = repo or create_repository(resolved_settings)
    resolved_triager = triager or Triager(build_llm_provider(resolved_settings))
    resolved_notifier = notifier or ActionNotifier.from_settings(resolved_settings)
    resolved_dispatcher = action_dispatcher or ActionDispatcher.from_settings(
        resolved_repo,
        resolved_settings,
    )

    resolved_kb: KnowledgeBaseIndex | None = kb_index
    if resolved_kb is None:
        resolved_kb = KnowledgeBaseIndex(
            kb_dir=resolved_settings.knowledge_base_dir,
            repo=resolved_repo,
        )

    resolved_enricher = context_enricher or ContextEnricher(
        repo=resolved_repo,
        kb_index=resolved_kb,
        rag_top_k=resolved_settings.rag_top_k,
        feedback_top_k=resolved_settings.feedback_top_k,
    )

    resolved_broadcaster = broadcaster or EventBroadcaster()
    resolved_cipher = SecretCipher(resolved_settings.encryption_key)
    resolved_rate_limiter = SlidingWindowRateLimiter()
    resolved_gmail_poller = gmail_poller

    def _tenant_settings_from_workspace(ws: WorkspaceRecord) -> Settings:
        base_tenant = replace(
            resolved_settings,
            llm_provider="fallback",
            llm_api_key="",
            llm_base_url="https://api.openai.com/v1",
            llm_model="gpt-4o-mini",
            anthropic_api_key="",
            gemini_api_key="",
            gmail_imap_user="",
            gmail_imap_app_password="",
            github_webhook_secret="",
            github_token="",
            github_target_repo="",
            resend_api_key="",
            smtp_host="",
            smtp_username="",
            smtp_password="",
        )
        if not ws.encrypted_llm_config:
            return base_tenant
        cfg = resolved_cipher.decrypt_json(ws.encrypted_llm_config)
        return replace(
            base_tenant,
            llm_provider=str(cfg.get("llm_provider") or "fallback"),
            llm_base_url=str(cfg.get("llm_base_url") or "https://api.openai.com/v1"),
            llm_model=str(cfg.get("llm_model") or "gpt-4o-mini"),
            llm_timeout_seconds=float(cfg.get("llm_timeout_seconds") or base_tenant.llm_timeout_seconds),
            llm_reasoning_effort=str(cfg.get("llm_reasoning_effort") or ""),
            llm_api_key=str(cfg.get("llm_api_key") or ""),
            anthropic_api_key=str(cfg.get("anthropic_api_key") or ""),
            gemini_api_key=str(cfg.get("gemini_api_key") or ""),
        )

    def _resolve_triager_for_workspace(
        workspace_id: str,
        default_triager: Triager,
    ) -> tuple[Triager, bool]:
        if workspace_id == "default":
            return default_triager, False
        ws = resolved_repo.get_workspace(workspace_id)
        if ws is None or not ws.encrypted_llm_config:
            return default_triager, False
        ws_settings = _tenant_settings_from_workspace(ws)
        return Triager(build_llm_provider(ws_settings)), True

    pipeline = TriagePipeline(
        repo=resolved_repo,
        triager=resolved_triager,
        notifier=resolved_notifier,
        max_attempts=resolved_settings.max_retry_attempts,
        context_enricher=resolved_enricher,
        action_dispatcher=resolved_dispatcher,
        broadcaster=resolved_broadcaster,
        triager_resolver=_resolve_triager_for_workspace,
    )
    if (
        resolved_gmail_poller is None
        and resolved_settings.gmail_auto_sync_interval_seconds > 0
        and resolved_settings.gmail_imap_user
        and resolved_settings.gmail_imap_app_password
    ):
        resolved_gmail_poller = GmailImapPoller.from_settings(
            pipeline=pipeline,
            settings=resolved_settings,
        )

    resolved_worker = worker or TriageWorker(
        repo=resolved_repo,
        triager=resolved_triager,
        concurrency=resolved_settings.worker_concurrency,
        poll_interval_ms=resolved_settings.worker_poll_interval_ms,
        idle_poll_seconds=resolved_settings.worker_idle_poll_seconds,
        lease_seconds=resolved_settings.job_lease_seconds,
        backoff_base_seconds=resolved_settings.backoff_base_seconds,
        context_enricher=resolved_enricher,
        broadcaster=resolved_broadcaster,
        triager_resolver=_resolve_triager_for_workspace,
        gmail_poller=resolved_gmail_poller,
        gmail_auto_sync_interval_seconds=resolved_settings.gmail_auto_sync_interval_seconds,
    )
    pipeline.on_work_queued = resolved_worker.notify_new_work

    ui_cache: dict[str, object] = {"mtime_ns": None, "html": None}
    landing_cache: dict[str, object] = {"mtime_ns": None, "html": None}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if resolved_kb is not None:
            resolved_kb.ensure_indexed()
        if resolved_settings.sandbox_autoseed:
            seed_sandbox_if_empty(pipeline, resolved_repo)
        if start_worker:
            await resolved_worker.start()
        try:
            yield
        finally:
            resolved_broadcaster.shutdown()
            await resolved_worker.stop()
            pipeline.close()
            if owns_repo:
                resolved_repo.close()

    fastapi_app = FastAPI(
        title="SiftPane",
        description=(
            "Event-Driven Lead & Inquiry Triage + Outbox Worker + Local RAG + "
            "Sender Memory + Closed-Loop HITL Action Pipeline"
        ),
        version="1.2.0",
        lifespan=lifespan,
    )

    fastapi_app.state.settings = resolved_settings
    fastapi_app.state.repo = resolved_repo
    fastapi_app.state.triager = resolved_triager
    fastapi_app.state.notifier = resolved_notifier
    fastapi_app.state.pipeline = pipeline
    fastapi_app.state.worker = resolved_worker
    fastapi_app.state.kb_index = resolved_kb
    fastapi_app.state.context_enricher = resolved_enricher
    fastapi_app.state.action_dispatcher = resolved_dispatcher
    fastapi_app.state.gmail_poller = resolved_gmail_poller
    fastapi_app.state.broadcaster = resolved_broadcaster
    fastapi_app.state.secret_cipher = resolved_cipher
    fastapi_app.state.rate_limiter = resolved_rate_limiter
    fastapi_app.state.runtime_lock = threading.Lock()

    @fastapi_app.exception_handler(RequestValidationError)
    async def safe_validation_exception_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        """Encode RequestValidationError safely even when raw payload contains invalid UTF-8 bytes."""
        del request
        safe_errors = jsonable_encoder(
            exc.errors(),
            custom_encoder={bytes: lambda raw: raw.decode("utf-8", errors="replace")},
        )
        return JSONResponse(status_code=422, content={"detail": safe_errors})

    @fastapi_app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request.url.path == "/widget/demo":
            response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        else:
            response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if request.url.path in {"/", "/app"}:
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; "
                "style-src 'self'; img-src 'self' data:; "
                "object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            )
            response.headers.setdefault("Cache-Control", "no-store")
        if (
            request.url.path in {"/webhooks/intake", "/widget.js"}
            or (request.url.path.startswith("/w/") and request.url.path.endswith("/intake"))
        ):
            response.headers.setdefault("Access-Control-Allow-Origin", "*")
        return response

    def _pipeline(request: Request) -> TriagePipeline:
        return request.app.state.pipeline

    @fastapi_app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def serve_landing() -> HTMLResponse:
        if not LANDING_PATH.is_file():
            raise HTTPException(status_code=404, detail="Landing page file not found")
        stat_mtime = LANDING_PATH.stat().st_mtime_ns
        if landing_cache["mtime_ns"] != stat_mtime or landing_cache["html"] is None:
            landing_cache["html"] = LANDING_PATH.read_text(encoding="utf-8")
            landing_cache["mtime_ns"] = stat_mtime
        return HTMLResponse(content=str(landing_cache["html"]))

    @fastapi_app.get("/app", response_class=HTMLResponse, include_in_schema=False)
    def serve_dashboard() -> HTMLResponse:
        if not UI_PATH.is_file():
            raise HTTPException(status_code=404, detail="Dashboard UI file not found")
        stat_mtime = UI_PATH.stat().st_mtime_ns
        if ui_cache["mtime_ns"] != stat_mtime or ui_cache["html"] is None:
            ui_cache["html"] = UI_PATH.read_text(encoding="utf-8")
            ui_cache["mtime_ns"] = stat_mtime
        return HTMLResponse(content=str(ui_cache["html"]))

    @fastapi_app.get("/ui/landing.js", include_in_schema=False)
    def serve_landing_js() -> Response:
        if not LANDING_JS_PATH.is_file():
            raise HTTPException(status_code=404, detail="Landing script not found")
        return Response(
            content=LANDING_JS_PATH.read_text(encoding="utf-8"),
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @fastapi_app.get("/ui/favicon.svg", include_in_schema=False)
    def serve_favicon() -> Response:
        if not FAVICON_PATH.is_file():
            raise HTTPException(status_code=404, detail="Favicon not found")
        return Response(
            content=FAVICON_PATH.read_text(encoding="utf-8"),
            media_type="image/svg+xml; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @fastapi_app.get("/ui/styles.css", include_in_schema=False)
    def serve_styles() -> Response:
        if not UI_CSS_PATH.is_file():
            raise HTTPException(status_code=404, detail="UI stylesheet not found")
        return Response(
            content=UI_CSS_PATH.read_text(encoding="utf-8"),
            media_type="text/css; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @fastapi_app.get("/ui/app.js", include_in_schema=False)
    def serve_app_js() -> Response:
        if not UI_JS_PATH.is_file():
            raise HTTPException(status_code=404, detail="UI script not found")
        return Response(
            content=UI_JS_PATH.read_text(encoding="utf-8"),
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @fastapi_app.get("/widget.js", include_in_schema=False)
    def serve_widget_js() -> Response:
        if not WIDGET_JS_PATH.is_file():
            raise HTTPException(status_code=404, detail="Widget script not found")
        return Response(
            content=WIDGET_JS_PATH.read_text(encoding="utf-8"),
            media_type="application/javascript; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "Access-Control-Allow-Origin": "*",
            },
        )

    @fastapi_app.get("/widget/demo", response_class=HTMLResponse, include_in_schema=False)
    def serve_widget_demo(
        workspace_id: str | None = Query(
            default=None,
            min_length=3,
            max_length=64,
            pattern=r"^[A-Za-z0-9_-]+$",
        ),
    ) -> HTMLResponse:
        endpoint = (
            f"/w/{workspace_id}/intake"
            if workspace_id and workspace_id != "default"
            else "/webhooks/intake"
        )
        demo_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>SiftPane Widget Preview</title>
  <link rel="stylesheet" href="/ui/styles.css" />
</head>
<body class="widget-demo-body">
  <div class="widget-demo-card">
    <h2>Live Embedded Widget Preview</h2>
    <p>This sandbox page embeds <code>&lt;script src="/widget.js" data-endpoint="{endpoint}"&gt;&lt;/script&gt;</code> inside an isolated Shadow DOM container. Click the Contact button in the bottom-right corner to submit a test inquiry.</p>
  </div>
  <script src="/widget.js" data-endpoint="{endpoint}"></script>
</body>
</html>"""
        return HTMLResponse(content=demo_html)

    @fastapi_app.get("/livez")
    def livez(request: Request) -> dict[str, str]:
        """Shallow liveness probe without database queries (keeps Render warm without waking Neon)."""
        return {"status": "ok", "app": request.app.state.settings.app_name}

    @fastapi_app.get("/health")
    def health(request: Request) -> dict[str, object]:
        cur: Settings = request.app.state.settings
        overall_status = "ok"
        try:
            db_health = request.app.state.repo.health_check()
        except Exception as exc:  # noqa: BLE001
            overall_status = "degraded"
            db_health = {"status": "error", "detail": type(exc).__name__}
        return {
            "status": overall_status,
            "app": cur.app_name,
            "provider": request.app.state.triager.provider_name,
            "worker": request.app.state.worker.status_snapshot().model_dump(),
            "database": db_health,
            "connectors": {
                "gmail": bool(cur.gmail_imap_user and cur.gmail_imap_app_password),
                "github": bool(
                    cur.github_webhook_secret or (cur.github_token and cur.github_target_repo)
                ),
                "email": bool(
                    cur.resend_api_key
                    or cur.smtp_host
                    or (
                        cur.gmail_auto_send_smtp
                        and cur.gmail_imap_user
                        and cur.gmail_imap_app_password
                    )
                ),
            },
        }

    @fastapi_app.post(
        "/workspaces",
        response_model=WorkspaceCreateResponse,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(_rate_limit_workspaces), Depends(_require_workspace_creation_auth)],
    )
    def create_workspace(
        payload: WorkspaceCreateRequest,
        request: Request,
    ) -> WorkspaceCreateResponse:
        cur: Settings = request.app.state.settings
        workspace_id = f"ws_{secrets.token_hex(8)}"
        raw_api_key = f"sp_live_{secrets.token_urlsafe(24)}"
        encrypted_cfg: str | None = None

        if any(
            v is not None and (not isinstance(v, str) or v.strip())
            for v in (
                payload.llm_provider,
                payload.llm_base_url,
                payload.llm_model,
                payload.llm_api_key,
            )
        ):
            cfg_dict: dict[str, Any] = {
                "llm_provider": payload.llm_provider or "fallback",
                "llm_base_url": (
                    _validate_runtime_base_url(
                        payload.llm_base_url,
                        allow_private_webhooks=cur.allow_private_webhooks,
                    )
                    if payload.llm_base_url and payload.llm_base_url.strip()
                    else "https://api.openai.com/v1"
                ),
                "llm_model": (payload.llm_model or "").strip() or "gpt-4o-mini",
                "llm_timeout_seconds": cur.llm_timeout_seconds,
                "llm_reasoning_effort": "",
                "llm_api_key": (payload.llm_api_key or "").strip(),
                "anthropic_api_key": (
                    (payload.llm_api_key or "").strip()
                    if payload.llm_provider == "anthropic"
                    else ""
                ),
                "gemini_api_key": (
                    (payload.llm_api_key or "").strip()
                    if payload.llm_provider == "gemini"
                    else ""
                ),
            }
            encrypted_cfg = request.app.state.secret_cipher.encrypt_json(cfg_dict)

        record = request.app.state.repo.create_workspace(
            workspace_id=workspace_id,
            name=payload.name,
            api_key_hash=hash_api_key(raw_api_key),
            encrypted_llm_config=encrypted_cfg,
        )
        return WorkspaceCreateResponse(
            workspace_id=record.workspace_id,
            name=record.name,
            api_key=raw_api_key,
            intake_path=f"/w/{record.workspace_id}/intake",
            created_at=record.created_at,
        )

    @fastapi_app.options("/w/{workspace_id}/intake", include_in_schema=False)
    def workspace_intake_preflight(workspace_id: WorkspaceIdParam) -> Response:
        del workspace_id
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, X-Webhook-Signature, X-Webhook-Secret",
                "Access-Control-Max-Age": "600",
            },
        )

    @fastapi_app.post(
        "/w/{workspace_id}/intake",
        response_model=IntakeResponse,
        dependencies=[Depends(_rate_limit_intake)],
    )
    def workspace_intake(
        workspace_id: WorkspaceIdParam,
        payload: IntakeEventRequest,
        request: Request,
        response: Response,
        force_reprocess: bool = Query(default=False),
        sync: bool = Query(default=False),
    ) -> IntakeResponse:
        if request.app.state.repo.get_workspace(workspace_id) is None:
            raise HTTPException(status_code=404, detail=f"Workspace '{workspace_id}' not found")
        use_async = request.app.state.settings.async_intake_enabled and not sync
        result = _pipeline(request).ingest_event(
            payload,
            force_reprocess=force_reprocess,
            async_mode=use_async,
            workspace_id=workspace_id,
        )
        if result.outcome == "queued":
            response.status_code = status.HTTP_202_ACCEPTED
        return result

    @fastapi_app.options("/webhooks/intake", include_in_schema=False)
    def webhook_intake_preflight() -> Response:
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, X-Webhook-Signature, X-Webhook-Secret",
                "Access-Control-Max-Age": "600",
            },
        )

    @fastapi_app.post(
        "/webhooks/intake",
        response_model=IntakeResponse,
        dependencies=[Depends(_rate_limit_intake), Depends(_require_webhook_auth)],
    )
    def webhook_intake(
        payload: IntakeEventRequest,
        request: Request,
        response: Response,
        force_reprocess: bool = Query(
            default=False,
            description="Bypass deduplication and re-run triage on an existing event.",
        ),
        sync: bool = Query(
            default=False,
            description="Execute triage synchronously inline and return 200 OK.",
        ),
    ) -> IntakeResponse:
        use_async = request.app.state.settings.async_intake_enabled and not sync
        result = _pipeline(request).ingest_event(
            payload,
            force_reprocess=force_reprocess,
            async_mode=use_async,
            workspace_id="default",
        )
        if result.outcome == "queued":
            response.status_code = status.HTTP_202_ACCEPTED
        return result

    @fastapi_app.post(
        "/webhooks/github",
        response_model=IntakeResponse | AdapterIgnoredResponse,
        dependencies=[Depends(_rate_limit_intake)],
    )
    async def webhook_github(
        request: Request,
        response: Response,
        force_reprocess: bool = Query(
            default=False,
            description="Bypass deduplication and re-run triage on an existing event.",
        ),
        sync: bool = Query(
            default=False,
            description="Execute triage synchronously inline and return 200 OK.",
        ),
    ) -> IntakeResponse | AdapterIgnoredResponse:
        raw_body = await request.body()
        verify_github_signature(
            secret=request.app.state.settings.github_webhook_secret,
            raw_body=raw_body,
            signature_header=request.headers.get("X-Hub-Signature-256", ""),
        )
        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=422,
                detail="GitHub webhook payload must be a JSON object",
            )

        event_type = request.headers.get("X-GitHub-Event", "").strip()
        try:
            normalized = parse_github_webhook(event_type, payload)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=json.loads(exc.json())) from exc

        if isinstance(normalized, AdapterIgnoredResponse):
            return normalized

        use_async = request.app.state.settings.async_intake_enabled and not sync
        result = _pipeline(request).ingest_event(
            normalized,
            force_reprocess=force_reprocess,
            async_mode=use_async,
            workspace_id="default",
        )
        if result.outcome == "queued":
            response.status_code = status.HTTP_202_ACCEPTED
        return result

    @fastapi_app.post(
        "/webhooks/email",
        response_model=IntakeResponse,
        dependencies=[Depends(_rate_limit_intake), Depends(_require_webhook_auth)],
    )
    def webhook_email(
        payload: dict[str, Any],
        request: Request,
        response: Response,
        force_reprocess: bool = Query(
            default=False,
            description="Bypass deduplication and re-run triage on an existing event.",
        ),
        sync: bool = Query(
            default=False,
            description="Execute triage synchronously inline and return 200 OK.",
        ),
    ) -> IntakeResponse:
        try:
            normalized = parse_email_webhook(payload)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=json.loads(exc.json())) from exc

        use_async = request.app.state.settings.async_intake_enabled and not sync
        result = _pipeline(request).ingest_event(
            normalized,
            force_reprocess=force_reprocess,
            async_mode=use_async,
            workspace_id="default",
        )
        if result.outcome == "queued":
            response.status_code = status.HTTP_202_ACCEPTED
        return result

    @fastapi_app.get(
        "/events",
        response_model=EventListResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def list_events(
        request: Request,
        event_status: EventStatus | None = Query(default=None, alias="status"),
        intent: IntentType | None = Query(default=None),
        search: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> EventListResponse:
        items, total = request.app.state.repo.list_events(
            status=event_status,
            intent=intent,
            search=search,
            limit=limit,
            offset=offset,
            workspace_id=_ws(request),
        )
        return EventListResponse(items=items, total=total, limit=limit, offset=offset)

    @fastapi_app.get(
        "/events/stream",
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    async def stream_events(request: Request) -> StreamingResponse:
        broadcaster_obj: EventBroadcaster = request.app.state.broadcaster
        return StreamingResponse(
            broadcaster_obj.sse_stream(
                is_disconnected=request.is_disconnected,
                workspace_id=_ws(request),
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @fastapi_app.get(
        "/events/{event_id}",
        response_model=EventDetailResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def get_event(event_id: EventIdParam, request: Request) -> EventDetailResponse:
        try:
            return _pipeline(request).get_event_detail(event_id, workspace_id=_ws(request))
        except EventNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @fastapi_app.post(
        "/events/{event_id}/approve",
        response_model=EventDetailResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def approve_event(
        event_id: EventIdParam,
        request: Request,
        payload: ApproveRequest | None = Body(default=None),
    ) -> EventDetailResponse:
        try:
            return _pipeline(request).approve_event(
                event_id,
                payload or ApproveRequest(),
                workspace_id=_ws(request),
            )
        except EventNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except InvalidStateTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @fastapi_app.post(
        "/events/{event_id}/reject",
        response_model=EventDetailResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def reject_event(
        event_id: EventIdParam,
        request: Request,
        payload: RejectRequest | None = Body(default=None),
    ) -> EventDetailResponse:
        try:
            return _pipeline(request).reject_event(
                event_id,
                payload or RejectRequest(),
                workspace_id=_ws(request),
            )
        except EventNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except InvalidStateTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @fastapi_app.post(
        "/events/{event_id}/replay",
        response_model=IntakeResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def replay_event(
        event_id: EventIdParam,
        request: Request,
        force_reprocess: bool = Query(default=False),
        payload: ReplayRequest | None = Body(default=None),
    ) -> IntakeResponse:
        effective_force = force_reprocess or (payload.force_reprocess if payload else False)
        try:
            return _pipeline(request).replay_event(
                event_id,
                force_reprocess=effective_force,
                workspace_id=_ws(request),
            )
        except EventNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @fastapi_app.post(
        "/retry-failed",
        response_model=RetryFailedResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def retry_failed(
        request: Request,
        force_reprocess: bool = Query(default=False),
        include_reviewed: bool = Query(default=False),
        payload: RetryFailedRequest | None = Body(default=None),
    ) -> RetryFailedResponse:
        effective_request = payload or RetryFailedRequest()
        if force_reprocess:
            effective_request = effective_request.model_copy(update={"force_reprocess": True})
        if include_reviewed:
            effective_request = effective_request.model_copy(update={"include_reviewed": True})
        try:
            return _pipeline(request).retry_failed(
                effective_request,
                workspace_id=_ws(request),
            )
        except EventNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @fastapi_app.get(
        "/dlq",
        response_model=EventListResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def list_dlq(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> EventListResponse:
        return _pipeline(request).list_dlq(
            limit=limit,
            offset=offset,
            workspace_id=_ws(request),
        )

    @fastapi_app.post(
        "/dlq/requeue-all",
        response_model=DLQRequeueAllResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def requeue_all_dlq(
        request: Request,
        limit: int = Query(default=500, ge=1, le=500),
    ) -> DLQRequeueAllResponse:
        return _pipeline(request).requeue_all_dlq(
            actor="api",
            limit=limit,
            workspace_id=_ws(request),
        )

    @fastapi_app.post(
        "/dlq/{event_id}/requeue",
        response_model=DLQRequeueResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def requeue_dlq_event(event_id: EventIdParam, request: Request) -> DLQRequeueResponse:
        try:
            return _pipeline(request).requeue_dlq_event(
                event_id,
                actor="api",
                workspace_id=_ws(request),
            )
        except EventNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except InvalidStateTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @fastapi_app.get(
        "/knowledge-base",
        response_model=KnowledgeBaseStatusResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def get_knowledge_base(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> KnowledgeBaseStatusResponse:
        kb: KnowledgeBaseIndex | None = request.app.state.kb_index
        if kb is None:
            raise HTTPException(status_code=501, detail="Knowledge base index is not configured")
        return kb.get_status(preview_limit=limit, workspace_id=_ws(request))

    @fastapi_app.post(
        "/knowledge-base/reindex",
        response_model=ReindexResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def reindex_knowledge_base(request: Request) -> ReindexResponse:
        kb: KnowledgeBaseIndex | None = request.app.state.kb_index
        if kb is None:
            raise HTTPException(status_code=501, detail="Knowledge base index is not configured")
        return kb.reindex(workspace_id=_ws(request), sync_from_disk=False)

    @fastapi_app.get(
        "/knowledge-base/docs",
        response_model=KBDocListResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def list_knowledge_base_docs(request: Request) -> KBDocListResponse:
        kb: KnowledgeBaseIndex | None = request.app.state.kb_index
        if kb is None:
            raise HTTPException(status_code=501, detail="Knowledge base index is not configured")
        return kb.list_docs(workspace_id=_ws(request))

    @fastapi_app.post(
        "/knowledge-base/docs",
        response_model=KBDocMutationResponse,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def create_knowledge_base_doc(
        payload: KBDocCreateRequest,
        request: Request,
    ) -> KBDocMutationResponse:
        kb: KnowledgeBaseIndex | None = request.app.state.kb_index
        if kb is None:
            raise HTTPException(status_code=501, detail="Knowledge base index is not configured")
        try:
            return kb.create_doc(payload.filename, payload.content, workspace_id=_ws(request))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @fastapi_app.get(
        "/knowledge-base/docs/{filename:path}",
        response_model=KBDocDetail,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def get_knowledge_base_doc(filename: str, request: Request) -> KBDocDetail:
        kb: KnowledgeBaseIndex | None = request.app.state.kb_index
        if kb is None:
            raise HTTPException(status_code=501, detail="Knowledge base index is not configured")
        try:
            return kb.get_doc(filename, workspace_id=_ws(request))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @fastapi_app.put(
        "/knowledge-base/docs/{filename:path}",
        response_model=KBDocMutationResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def upsert_knowledge_base_doc(
        filename: str,
        payload: KBDocWriteRequest,
        request: Request,
    ) -> KBDocMutationResponse:
        kb: KnowledgeBaseIndex | None = request.app.state.kb_index
        if kb is None:
            raise HTTPException(status_code=501, detail="Knowledge base index is not configured")
        try:
            return kb.upsert_doc(filename, payload.content, workspace_id=_ws(request))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @fastapi_app.delete(
        "/knowledge-base/docs/{filename:path}",
        response_model=KBDocDeleteResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def delete_knowledge_base_doc(filename: str, request: Request) -> KBDocDeleteResponse:
        kb: KnowledgeBaseIndex | None = request.app.state.kb_index
        if kb is None:
            raise HTTPException(status_code=501, detail="Knowledge base index is not configured")
        try:
            return kb.delete_doc(filename, workspace_id=_ws(request))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @fastapi_app.get(
        "/settings/runtime",
        response_model=RuntimeSettingsResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def get_runtime_settings(request: Request) -> RuntimeSettingsResponse:
        ws_id = _ws(request)
        with request.app.state.runtime_lock:
            if ws_id == "default":
                return _runtime_settings_snapshot(
                    request.app.state.settings,
                    request.app.state.triager,
                )
            ws = request.app.state.repo.get_workspace(ws_id)
            if ws is None:
                raise HTTPException(status_code=404, detail=f"Workspace '{ws_id}' not found")
            ws_settings = _tenant_settings_from_workspace(ws)
            temp_triager = Triager(build_llm_provider(ws_settings))
            try:
                return _runtime_settings_snapshot(ws_settings, temp_triager)
            finally:
                temp_triager.close()

    @fastapi_app.put(
        "/settings/runtime",
        response_model=RuntimeSettingsResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def update_runtime_settings(
        payload: RuntimeSettingsUpdateRequest,
        request: Request,
    ) -> RuntimeSettingsResponse:
        ws_id = _ws(request)
        with request.app.state.runtime_lock:
            host_settings: Settings = request.app.state.settings
            if ws_id == "default":
                cur = host_settings
            else:
                ws = request.app.state.repo.get_workspace(ws_id)
                if ws is None:
                    raise HTTPException(status_code=404, detail=f"Workspace '{ws_id}' not found")
                cur = _tenant_settings_from_workspace(ws)

            next_provider = payload.llm_provider if payload.llm_provider is not None else cur.llm_provider
            next_base_url = (
                _validate_runtime_base_url(
                    payload.llm_base_url,
                    allow_private_webhooks=host_settings.allow_private_webhooks,
                )
                if payload.llm_base_url is not None and payload.llm_base_url.strip()
                else cur.llm_base_url
            )
            next_model = (
                payload.llm_model.strip()
                if payload.llm_model is not None and payload.llm_model.strip()
                else cur.llm_model
            )
            next_timeout = (
                payload.llm_timeout_seconds
                if payload.llm_timeout_seconds is not None
                else cur.llm_timeout_seconds
            )
            next_effort = (
                payload.llm_reasoning_effort
                if payload.llm_reasoning_effort is not None
                else cur.llm_reasoning_effort
            )

            next_api_key = cur.llm_api_key
            next_anth_key = cur.anthropic_api_key
            next_gem_key = cur.gemini_api_key

            if payload.clear_api_key:
                next_api_key = ""
                if next_provider == "anthropic":
                    next_anth_key = ""
                elif next_provider == "gemini":
                    next_gem_key = ""
            elif payload.llm_api_key is not None and payload.llm_api_key.strip():
                entered = payload.llm_api_key.strip()
                next_api_key = entered
                if next_provider == "anthropic":
                    next_anth_key = entered
                elif next_provider == "gemini":
                    next_gem_key = entered

            updated_settings = replace(
                cur,
                llm_provider=next_provider,
                llm_base_url=next_base_url,
                llm_model=next_model,
                llm_timeout_seconds=next_timeout,
                llm_reasoning_effort=next_effort,
                llm_api_key=next_api_key,
                anthropic_api_key=next_anth_key,
                gemini_api_key=next_gem_key,
            )

            try:
                new_triager = Triager(build_llm_provider(updated_settings))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            encrypted_cfg = request.app.state.secret_cipher.encrypt_json(
                {
                    "llm_provider": updated_settings.llm_provider,
                    "llm_base_url": updated_settings.llm_base_url,
                    "llm_model": updated_settings.llm_model,
                    "llm_timeout_seconds": updated_settings.llm_timeout_seconds,
                    "llm_reasoning_effort": updated_settings.llm_reasoning_effort,
                    "llm_api_key": updated_settings.llm_api_key,
                    "anthropic_api_key": updated_settings.anthropic_api_key,
                    "gemini_api_key": updated_settings.gemini_api_key,
                }
            )
            request.app.state.repo.update_workspace_llm_config(ws_id, encrypted_cfg)

            if ws_id == "default":
                old_triager: Triager = request.app.state.triager
                request.app.state.settings = updated_settings
                request.app.state.triager = new_triager
                request.app.state.pipeline.triager = new_triager
                request.app.state.worker.triager = new_triager
                if old_triager is not new_triager:
                    try:
                        old_triager.close()
                    except Exception:  # noqa: BLE001
                        pass
                return _runtime_settings_snapshot(updated_settings, new_triager)

            try:
                return _runtime_settings_snapshot(updated_settings, new_triager)
            finally:
                new_triager.close()

    @fastapi_app.post(
        "/settings/runtime/test",
        response_model=RuntimeTestResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def test_runtime_settings(
        request: Request,
        payload: RuntimeTestRequest | None = Body(default=None),
    ) -> RuntimeTestResponse:
        ws_id = _ws(request)
        with request.app.state.runtime_lock:
            host_settings: Settings = request.app.state.settings
            if ws_id == "default":
                cur = host_settings
            else:
                ws = request.app.state.repo.get_workspace(ws_id)
                if ws is None:
                    raise HTTPException(status_code=404, detail=f"Workspace '{ws_id}' not found")
                cur = _tenant_settings_from_workspace(ws)
            draft = payload or RuntimeTestRequest()
            test_provider_mode = draft.llm_provider or cur.llm_provider
            test_base_url = (
                _validate_runtime_base_url(
                    draft.llm_base_url,
                    allow_private_webhooks=host_settings.allow_private_webhooks,
                )
                if draft.llm_base_url and draft.llm_base_url.strip()
                else cur.llm_base_url
            )
            test_model = (
                draft.llm_model.strip()
                if draft.llm_model and draft.llm_model.strip()
                else cur.llm_model
            )
            test_timeout = (
                draft.llm_timeout_seconds
                if draft.llm_timeout_seconds is not None
                else cur.llm_timeout_seconds
            )
            test_effort = (
                draft.llm_reasoning_effort
                if draft.llm_reasoning_effort is not None
                else cur.llm_reasoning_effort
            )
            raw_key = draft.llm_api_key.strip() if draft.llm_api_key else ""
            test_settings = replace(
                cur,
                llm_provider=test_provider_mode,
                llm_base_url=test_base_url,
                llm_model=test_model,
                llm_timeout_seconds=test_timeout,
                llm_reasoning_effort=test_effort,
                llm_api_key=raw_key or cur.llm_api_key,
                anthropic_api_key=(
                    raw_key if raw_key and test_provider_mode == "anthropic" else cur.anthropic_api_key
                ),
                gemini_api_key=(
                    raw_key if raw_key and test_provider_mode == "gemini" else cur.gemini_api_key
                ),
            )

        probe_triager: Triager | None = None
        try:
            probe_triager = Triager(build_llm_provider(test_settings))
            probe_req = IntakeEventRequest(
                source="byok_healthcheck",
                external_id="runtime_connection_test",
                sender_name="Healthcheck",
                sender_email="health@siftpane.local",
                subject="Connection Test",
                body="Checking connection health for custom FastAPI project inquiry ($15k, 4 weeks).",
            )
            result = probe_triager.triage(probe_req)
            return RuntimeTestResponse(
                ok=True,
                provider=result.provider,
                model_used=result.usage.model_used or result.provider,
                latency_ms=result.latency_ms,
                total_tokens=result.usage.total_tokens,
                message=f"Connected cleanly ({result.decision.intent}, {result.latency_ms:.1f} ms).",
            )
        except Exception as exc:  # noqa: BLE001
            err_text = str(exc)
            for secret in (test_settings.llm_api_key, test_settings.anthropic_api_key, test_settings.gemini_api_key):
                if secret:
                    err_text = err_text.replace(secret, "[REDACTED]")
            return RuntimeTestResponse(
                ok=False,
                provider=test_settings.llm_provider,
                model_used=test_settings.llm_model,
                latency_ms=0.0,
                total_tokens=0,
                message=err_text[:400],
            )
        finally:
            if probe_triager is not None:
                probe_triager.close()

    @fastapi_app.get(
        "/feedback-examples",
        response_model=FeedbackListResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def list_feedback_examples(
        request: Request,
        feedback_type: Literal["edited_approval", "rejection"] | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> FeedbackListResponse:
        return _pipeline(request).list_feedback_examples(
            feedback_type=feedback_type,
            limit=limit,
            offset=offset,
            workspace_id=_ws(request),
        )

    @fastapi_app.post(
        "/connectors/gmail/sync",
        response_model=GmailSyncSummary,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def sync_gmail_inbox(
        request: Request,
        limit: int | None = Query(default=None, ge=1, le=100),
        sync: bool = Query(
            default=False,
            description="Run inline triage instead of queueing asynchronously.",
        ),
    ) -> GmailSyncSummary:
        if _ws(request) != "default":
            raise HTTPException(
                status_code=403,
                detail="Forbidden: host Gmail connector is restricted to the default workspace",
            )
        poller: GmailImapPoller | None = request.app.state.gmail_poller
        if poller is None:
            poller = GmailImapPoller.from_settings(
                pipeline=_pipeline(request),
                settings=request.app.state.settings,
            )
        try:
            async_override = False if sync else None
            return poller.sync_once(limit=limit, async_mode=async_override)
        except (GmailNotConfiguredError, GmailUnsafeHostError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except GmailAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except GmailSyncError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @fastapi_app.get(
        "/metrics",
        response_model=MetricsResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def get_metrics(request: Request) -> MetricsResponse:
        return _pipeline(request).get_metrics(
            worker_status=request.app.state.worker.status_snapshot(),
            workspace_id=_ws(request),
        )

    @fastapi_app.post(
        "/evals/run",
        response_model=EvalReport,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def run_eval_benchmark(
        request: Request,
        use_active_provider: bool = Query(default=False),
    ) -> EvalReport:
        cur: Settings = request.app.state.settings
        eval_settings = cur if use_active_provider else replace(cur, llm_provider="fallback")
        runner = EvalRunner(
            provider=(
                request.app.state.triager.provider
                if use_active_provider
                else build_llm_provider(eval_settings)
            ),
            settings=eval_settings,
        )
        return runner.run()

    return fastapi_app


app = create_app()
