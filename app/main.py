"""FastAPI application entrypoint, HTTP endpoints, worker lifecycle, and security hardening."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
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
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from app.adapters import (
    decode_email_payload,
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
from app.http_limits import IntakeSizeLimit
from app.executors import ActionDispatcher
from app.gmail_poller import (
    _EMAIL_LIKE_RE,
    _validate_imap_host,
    GmailAuthError,
    GmailImapPoller,
    GmailNotConfiguredError,
    GmailSyncError,
    GmailUnsafeHostError,
    redact_secret,
)
from app.models import (
    AdapterIgnoredResponse,
    ApproveRequest,
    ConnectorDeleteResponse,
    ConnectorStatusItem,
    ConnectorType,
    ConnectorsListResponse,
    ResendSettings,
    DLQRequeueAllResponse,
    DLQRequeueResponse,
    EventDetailResponse,
    EventListResponse,
    EventStatus,
    FeedbackListResponse,
    GitHubConnectorUpdateRequest,
    GitHubTestResponse,
    GmailConnectorUpdateRequest,
    GmailSyncSummary,
    GmailTestResponse,
    IntakeEventRequest,
    IntakeResponse,
    IntakeReceipt,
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
    WorkspaceConnectorRecord,
    WorkspaceRecord,
    to_utc_iso,
    utc_now,
    utc_now_iso,
)
from app.notifier import ActionNotifier
from app.pipeline import TriagePipeline
from app.rag import KnowledgeBaseIndex
from app.ratelimit import DatabaseRateLimiter, RateLimitRule, extract_client_ip, log_denial, proxy_networks
from app.operations import ClaimLost
from app.sandbox import PublicDemo, reset_default_sandbox, seed_sandbox_if_empty
from app.team import team_router, authenticate_reviewer, reviewer_is_active
from app.security import SecretCipher, hash_api_key, mask_secret
from app.triage import (
    ModelBudgetExceeded,
    Triager,
    build_llm_provider,
    tenant_http_client,
    normalize_openai_base_url,
    redact_provider_secrets,
)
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


def _safe_json_dict(raw: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _try_decrypt_secrets(cipher: SecretCipher, token: str) -> tuple[dict[str, Any], str]:
    if not token:
        return {}, ""
    try:
        return cipher.decrypt_json(token), ""
    except ValueError:
        return {}, "Stored credentials could not be decrypted with the active ENCRYPTION_KEY."


def _resolve_connector_secret(
    *,
    entered_secret: str,
    clear_secret: bool,
    existing: WorkspaceConnectorRecord | None,
    cipher: SecretCipher,
    secret_key: str,
) -> str:
    if clear_secret:
        return ""
    if entered_secret:
        return entered_secret
    if existing is not None and existing.encrypted_secrets:
        try:
            existing_secrets = cipher.decrypt_json(existing.encrypted_secrets)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Stored {secret_key} could not be decrypted; re-enter or clear it.",
            ) from exc
        return str(existing_secrets.get(secret_key) or "")
    return ""


def _connector_webhook_url(workspace_id: str, connector_type: ConnectorType) -> str | None:
    if connector_type == "forms":
        return f"/w/{workspace_id}/intake" if workspace_id != "default" else "/webhooks/intake"
    if connector_type == "github":
        return (
            f"/w/{workspace_id}/webhooks/github"
            if workspace_id != "default"
            else "/webhooks/github"
        )
    return None


def _build_connector_status_item(
    ws_id: str,
    connector_type: ConnectorType,
    rec: WorkspaceConnectorRecord | None,
    host_settings: Settings,
    cipher: SecretCipher,
) -> ConnectorStatusItem:
    webhook_url = _connector_webhook_url(ws_id, connector_type)
    is_default = ws_id == "default"

    if connector_type == "forms":
        if rec is not None:
            cfg = _safe_json_dict(rec.config_json)
            secrets_map, dec_err = _try_decrypt_secrets(cipher, rec.encrypted_secrets)
            wh_sec = str(secrets_map.get("webhook_secret") or "")
            return ConnectorStatusItem(
                connector_type="forms",
                enabled=rec.enabled,
                configured=True,
                webhook_url=webhook_url,
                config=cfg,
                has_webhook_secret=bool(wh_sec),
                webhook_secret_masked=_mask_secret(wh_sec) if wh_sec else "",
                last_sync_at=rec.last_sync_at,
                last_status=rec.last_status,
                last_error=rec.last_error or dec_err,
                updated_at=rec.updated_at,
            )
        wh_sec = host_settings.webhook_secret if is_default else ""
        return ConnectorStatusItem(
            connector_type="forms",
            enabled=True,
            configured=True,
            webhook_url=webhook_url,
            config={},
            has_webhook_secret=bool(wh_sec),
            webhook_secret_masked=_mask_secret(wh_sec) if wh_sec else "",
            last_status="configured",
            last_error="",
        )

    if connector_type == "github":
        if rec is not None:
            raw_cfg = _safe_json_dict(rec.config_json)
            cfg = {"repo_filter": str(raw_cfg.get("repo_filter") or "")}
            secrets_map, dec_err = _try_decrypt_secrets(cipher, rec.encrypted_secrets)
            wh_sec = str(secrets_map.get("webhook_secret") or "")
            has_sec = bool(wh_sec)
            return ConnectorStatusItem(
                connector_type="github",
                enabled=rec.enabled,
                configured=has_sec,
                webhook_url=webhook_url,
                config=cfg,
                has_webhook_secret=has_sec,
                webhook_secret_masked=_mask_secret(wh_sec) if has_sec else "",
                last_sync_at=rec.last_sync_at,
                last_status=rec.last_status,
                last_error=rec.last_error or dec_err,
                updated_at=rec.updated_at,
            )
        if is_default:
            wh_sec = host_settings.github_webhook_secret
            has_sec = bool(wh_sec)
            has_escalation = bool(host_settings.github_token and host_settings.github_target_repo)
            configured = has_sec or has_escalation
            last_status = (
                "configured"
                if has_sec
                else ("dry_run" if has_escalation else "unconfigured")
            )
            return ConnectorStatusItem(
                connector_type="github",
                enabled=configured,
                configured=configured,
                webhook_url=webhook_url,
                config={"repo_filter": host_settings.github_target_repo},
                has_webhook_secret=has_sec,
                webhook_secret_masked=_mask_secret(wh_sec) if has_sec else "",
                last_status=last_status,
                last_error="",
            )
        return ConnectorStatusItem(
            connector_type="github",
            enabled=False,
            configured=False,
            webhook_url=webhook_url,
            config={"repo_filter": ""},
            last_status="unconfigured",
            last_error="",
        )

    # Gmail IMAP connector
    if rec is not None:
        raw_cfg = _safe_json_dict(rec.config_json)
        cfg = {
            "user": str(raw_cfg.get("user") or ""),
            "imap_host": str(raw_cfg.get("imap_host") or "imap.gmail.com"),
            "imap_port": int(raw_cfg.get("imap_port") or 993),
            "folder": str(raw_cfg.get("folder") or "INBOX"),
            "unread_only": bool(raw_cfg.get("unread_only", True)),
            "default_limit": int(raw_cfg.get("default_limit") or 10),
        }
        secrets_map, dec_err = _try_decrypt_secrets(cipher, rec.encrypted_secrets)
        app_pw = str(secrets_map.get("app_password") or "")
        has_pw = bool(app_pw)
        return ConnectorStatusItem(
            connector_type="gmail",
            enabled=rec.enabled,
            configured=bool(cfg["user"] and has_pw),
            webhook_url=None,
            config=cfg,
            has_app_password=has_pw,
            app_password_masked=_mask_secret(app_pw) if has_pw else "",
            last_sync_at=rec.last_sync_at,
            last_status=rec.last_status,
            last_error=rec.last_error or dec_err,
            updated_at=rec.updated_at,
        )

    if is_default:
        app_pw = host_settings.gmail_imap_app_password
        has_pw = bool(app_pw)
        configured = bool(host_settings.gmail_imap_user and has_pw)
        return ConnectorStatusItem(
            connector_type="gmail",
            enabled=configured,
            configured=configured,
            webhook_url=None,
            config={
                "user": host_settings.gmail_imap_user,
                "imap_host": host_settings.gmail_imap_host,
                "imap_port": host_settings.gmail_imap_port,
                "folder": host_settings.gmail_imap_folder,
                "unread_only": host_settings.gmail_poll_unread_only,
                "default_limit": host_settings.gmail_poll_limit,
            },
            has_app_password=has_pw,
            app_password_masked=_mask_secret(app_pw) if has_pw else "",
            last_status="configured" if configured else "unconfigured",
            last_error="",
        )

    return ConnectorStatusItem(
        connector_type="gmail",
        enabled=False,
        configured=False,
        webhook_url=None,
        config={
            "user": "",
            "imap_host": "imap.gmail.com",
            "imap_port": 993,
            "folder": "INBOX",
            "unread_only": True,
            "default_limit": 10,
        },
        last_status="unconfigured",
        last_error="",
    )


def _validate_runtime_base_url(url: str, *, allow_private_webhooks: bool = False) -> str:
    cleaned = normalize_openai_base_url(url)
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


def _has_host_outbound_email(settings: Settings) -> bool:
    return bool(
        settings.resend_api_key
        or settings.smtp_host
        or (
            settings.gmail_auto_send_smtp
            and settings.gmail_imap_user
            and settings.gmail_imap_app_password
        )
    )


def _outbound_email_live(settings: Settings, workspace_id: str) -> bool:
    if settings.actions_dry_run:
        return False
    if workspace_id != "default":
        return False
    return _has_host_outbound_email(settings)


def _record_gmail_error(
    repo_store: EventRepository,
    ws_id: str,
    from_db: bool,
    exc: Exception,
    app_password: str,
    *,
    auth_status_code: int,
) -> HTTPException:
    safe_msg = redact_secret(str(exc), app_password)
    if from_db:
        repo_store.update_connector_sync_state(
            ws_id,
            "gmail",
            last_status="error",
            last_error=safe_msg,
            last_sync_at=None,
        )
    if isinstance(exc, (GmailNotConfiguredError, GmailUnsafeHostError)):
        return HTTPException(status_code=400, detail=safe_msg)
    if isinstance(exc, GmailAuthError):
        return HTTPException(status_code=auth_status_code, detail=safe_msg)
    return HTTPException(status_code=502, detail=safe_msg)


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
        email_configured=_outbound_email_live(settings, "default"),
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
        if request.app.state.settings.app_env == "production":
            raise HTTPException(503, "Host webhook disabled until WEBHOOK_SECRET is set")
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


def _require_strict_admin_403(request: Request) -> None:
    """Require configured ADMIN_API_KEY on admin-only endpoints (returns 403 otherwise)."""
    expected_key: str = request.app.state.settings.admin_api_key
    candidate = _extract_bearer_or_api_key(request)
    if expected_key and candidate and hmac.compare_digest(candidate, expected_key):
        return
    raise HTTPException(status_code=403, detail="Forbidden: valid ADMIN_API_KEY required")


def _enforce_public_sandbox_intake_guard(request: Request, workspace_id: str = "default") -> None:
    """Lock 'default' intake/webhooks when PUBLIC_SANDBOX_READONLY=true unless ADMIN_API_KEY is supplied."""
    if workspace_id != "default":
        return
    cur: Settings = request.app.state.settings
    if not cur.public_sandbox_readonly:
        return
    expected_admin = cur.admin_api_key
    candidate = _extract_bearer_or_api_key(request)
    if expected_admin and candidate and hmac.compare_digest(candidate, expected_admin):
        return
    raise HTTPException(
        status_code=403,
        detail="Public Sandbox is read-only. Create a free Private Workspace to submit or test live inquiries.",
    )


def _require_public_sandbox_intake_write(request: Request) -> None:
    """FastAPI dependency guarding 'default' intake/webhook routes in read-only sandbox mode."""
    _enforce_public_sandbox_intake_guard(request, "default")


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
        if target_ws != "default":
            workspace = repo.get_workspace(target_ws)
            if workspace is None:
                raise HTTPException(status_code=404, detail=f"Workspace '{target_ws}' not found")
            request.state.workspace = workspace
        request.state.workspace_id = target_ws
        request.state.actor = "administrator"
        request.state.sandbox_readonly = False
        return target_ws

    if candidate:
        ws = (authenticate_reviewer(request, candidate) if candidate.startswith("sp_review_")
              else repo.get_workspace_by_api_key_hash(hash_api_key(candidate)))
        if ws is None:
            raise HTTPException(status_code=401, detail="Unauthorized: valid API key required")
        if requested_ws_hdr and requested_ws_hdr != ws.workspace_id:
            raise HTTPException(
                status_code=403,
                detail="Forbidden: workspace API key cannot access another workspace",
            )
        request.state.workspace_id = ws.workspace_id
        request.state.workspace = ws
        request.state.actor = getattr(request.state, "actor", "workspace owner")
        request.state.sandbox_readonly = False
        return ws.workspace_id

    if requested_ws_hdr and requested_ws_hdr != "default":
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: workspace API key required for tenant workspace",
        )

    if expected_admin or cur_settings.public_sandbox_readonly:
        if cur_settings.public_sandbox_readonly:
            if request.method.upper() in {"GET", "HEAD", "OPTIONS"}:
                request.state.workspace_id = "default"
                request.state.sandbox_readonly = True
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
    request.state.sandbox_readonly = False
    return "default"


def _ws(request: Request) -> str:
    return str(getattr(request.state, "workspace_id", None) or "default")


def _budget(request: Request, scope: str, key: str, limit: int, seconds: int = 60):
    if not request.app.state.settings.rate_limit_enabled:
        return
    allowed, retry = request.app.state.rate_limiter.check_and_record(
        scope, key, RateLimitRule(limit, seconds)
    )
    if not allowed:
        # Preserve stored bucket names across deployments.
        public_scope = {"intake": "ip", "workspace_create": "workspace_create"}.get(scope, "workspace")
        log_denial(request, public_scope)
        raise HTTPException(429, detail=f"Rate limit exceeded for {public_scope}. Retry in {retry}s.",
                            headers={"Retry-After": str(retry), "X-RateLimit-Scope": public_scope})


def _rate_limit_intake(request: Request):
    settings = request.app.state.settings
    _budget(request, "intake", extract_client_ip(request), settings.rate_limit_intake_per_min)
    _budget(request, "workspace-intake", request.path_params.get("workspace_id", "default"),
            settings.workspace_intake_per_min)


def _rate_limit_workspaces(request: Request):
    _budget(request, "workspace_create", extract_client_ip(request),
            request.app.state.settings.rate_limit_workspaces_per_hour, 3600)


def _limit_operations(request: Request, ws: str = Depends(_resolve_workspace_auth)):
    _budget(request, "workspace-operations", ws, request.app.state.settings.workspace_operations_per_min)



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
    proxy_networks(resolved_settings.trusted_proxy_cidrs)  # Validate once at startup.
    _configure_logging(resolved_settings.log_level)
    if resolved_settings.app_env == "production":
        if not (resolved_settings.admin_api_key.strip() and resolved_settings.encryption_key.strip()
                and resolved_settings.database_url.strip().startswith(("postgres://","postgresql://"))):
            raise ValueError("Production requires ADMIN_API_KEY, ENCRYPTION_KEY and DATABASE_URL")
        if resolved_settings.public_sandbox_readonly and resolved_settings.gmail_imap_user:
            raise ValueError("A public sandbox cannot import a host mailbox")

    owns_repo = repo is None
    resolved_repo = repo or create_repository(resolved_settings)
    resolved_rate_limiter = DatabaseRateLimiter(resolved_repo)

    # Private workspaces get fresh provider objects and credentials for every job.
    # Share only a bounded HTTP pool, and keep fallback-only installs network-free.
    tenant_client = None
    client_lock = threading.Lock()

    def metered_provider(config, workspace_id):
        nonlocal tenant_client
        if workspace_id == "default" or config.llm_provider == "fallback":
            provider = build_llm_provider(config)
        else:
            with client_lock:
                if tenant_client is None:
                    tenant_client = tenant_http_client()
            provider = build_llm_provider(config, http_client=tenant_client)

        def charge():
            allowed, retry = resolved_rate_limiter.check_and_record(
                "workspace-model", workspace_id, RateLimitRule(resolved_settings.workspace_model_per_min, 60)
            )
            if not allowed:
                raise ModelBudgetExceeded(retry)

        def pause(delay):
            resume_at = to_utc_iso(utc_now() + timedelta(seconds=min(86400, max(1, delay))))
            resolved_repo.pause_provider(workspace_id, resume_at)

        if resolved_settings.rate_limit_enabled:
            provider.before_request = charge
            provider.on_rate_limit = pause
        return provider

    resolved_triager = triager or Triager(
        metered_provider(resolved_settings, "default"),
        max_body_chars=resolved_settings.llm_max_body_chars,
    )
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
        if ws is None:
            raise ValueError("Workspace no longer exists")
        ws_settings = _tenant_settings_from_workspace(ws)
        return Triager(
            metered_provider(ws_settings, workspace_id),
            max_body_chars=ws_settings.llm_max_body_chars,
        ), True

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
        workspace_limit=resolved_settings.workspace_concurrency,
        poll_interval_ms=resolved_settings.worker_poll_interval_ms,
        idle_poll_seconds=resolved_settings.worker_idle_poll_seconds,
        lease_seconds=resolved_settings.job_lease_seconds,
        backoff_base_seconds=resolved_settings.backoff_base_seconds,
        context_enricher=resolved_enricher,
        broadcaster=resolved_broadcaster,
        triager_resolver=_resolve_triager_for_workspace,
        gmail_poller=resolved_gmail_poller,
        gmail_auto_sync_interval_seconds=resolved_settings.gmail_auto_sync_interval_seconds,
        gmail_sync_capable=resolved_settings.gmail_auto_sync_interval_seconds > 0,
    )
    pipeline.on_work_queued = resolved_worker.notify_new_work
    pipeline.delivery.cipher = resolved_cipher
    if resolved_settings.rate_limit_enabled:
        pipeline.delivery.limiter = resolved_rate_limiter
        pipeline.delivery.per_minute = resolved_settings.workspace_delivery_per_min
    pipeline.delivery.allow_tenant_mail = not resolved_settings.actions_dry_run
    pipeline.delivery.strict_review = resolved_settings.app_env == "production"

    ui_cache: dict[str, object] = {"mtime_ns": None, "html": None}
    landing_cache: dict[str, object] = {"mtime_ns": None, "html": None}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if resolved_kb is not None:
            resolved_kb.ensure_indexed()
        if resolved_settings.public_sandbox_readonly:
            _app.state.demo = PublicDemo(resolved_settings.sandbox_autoseed)
        elif resolved_settings.sandbox_autoseed:
            seed_sandbox_if_empty(pipeline, resolved_repo)
        if start_worker:
            pipeline.delivery.on_update = lambda job: resolved_broadcaster.publish(
                "event_updated", event_id=job["event_id"], workspace_id=job["workspace_id"], status="approved",
            )
            await resolved_worker.start(pipeline.delivery)
        try:
            yield
        finally:
            if resolved_settings.public_sandbox_readonly:
                _app.state.demo.close()
            resolved_broadcaster.shutdown()
            await pipeline.delivery.stop()
            await resolved_worker.stop()
            pipeline.close()
            if tenant_client is not None:
                tenant_client.close()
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

    fastapi_app.include_router(team_router(_resolve_workspace_auth, _limit_operations))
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
    fastapi_app.state.gmail_imap_factory = None
    fastapi_app.state.broadcaster = resolved_broadcaster
    fastapi_app.state.secret_cipher = resolved_cipher
    fastapi_app.state.rate_limiter = resolved_rate_limiter
    fastapi_app.state.runtime_lock = threading.Lock()

    def _build_workspace_gmail_poller(
        ws_id: str,
        imap_factory: Any = None,
    ) -> tuple[GmailImapPoller, bool]:
        cur_settings: Settings = fastapi_app.state.settings
        effective_factory = (
            imap_factory
            if imap_factory is not None
            else getattr(fastapi_app.state, "gmail_imap_factory", None)
        )
        if ws_id == "default" and cur_settings.app_env == "production" and cur_settings.public_sandbox_readonly:
            raise HTTPException(403, "The public sandbox cannot import email")
        conn = resolved_repo.get_workspace_connector(ws_id, "gmail")
        if conn is not None:
            if not conn.encrypted_secrets:
                raise HTTPException(
                    status_code=400,
                    detail="Save your Gmail address and app password under Connections → Gmail first.",
                )
            try:
                secrets_map = resolved_cipher.decrypt_json(conn.encrypted_secrets)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400,
                    detail="Stored Gmail App Password could not be decrypted; please re-save it.",
                ) from exc
            cfg = _safe_json_dict(conn.config_json)
            user = str(cfg.get("user") or "").strip()
            app_pw = re.sub(r"\s+", "", str(secrets_map.get("app_password") or ""))
            if not user or not app_pw:
                raise HTTPException(
                    status_code=400,
                    detail="Save your Gmail address and app password under Connections → Gmail first.",
                )
            poller = GmailImapPoller(
                pipeline=pipeline,
                imap_host=str(cfg.get("imap_host") or "imap.gmail.com"),
                imap_port=int(cfg.get("imap_port") or 993),
                user=user,
                app_password=app_pw,
                folder=str(cfg.get("folder") or "INBOX"),
                default_limit=int(cfg.get("default_limit") or 10),
                unread_only=bool(cfg.get("unread_only", True)),
                async_mode=cur_settings.async_intake_enabled,
                allow_private_hosts=cur_settings.allow_private_webhooks,
                imap_factory=effective_factory,
                workspace_id=ws_id,
            )
            return poller, True

        if ws_id == "default":
            legacy_poller: GmailImapPoller | None = getattr(
                fastapi_app.state, "gmail_poller", None
            )
            if legacy_poller is not None and effective_factory is None:
                return legacy_poller, False
            return (
                GmailImapPoller.from_settings(
                    pipeline=pipeline,
                    settings=cur_settings,
                    imap_factory=effective_factory,
                    workspace_id="default",
                ),
                False,
            )

        raise HTTPException(
            status_code=400,
            detail="Save your Gmail address and app password under Connections → Gmail first.",
        )

    if worker is None:
        resolved_worker.workspace_gmail_poller_builder = _build_workspace_gmail_poller

    @fastapi_app.exception_handler(ClaimLost)
    async def stale_claim(request: Request, exc: ClaimLost):
        return JSONResponse(status_code=409, content={"detail": "This attempt expired. Reload the inquiry."})

    @fastapi_app.exception_handler(RequestValidationError)
    async def safe_validation_exception_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        """Encode RequestValidationError safely even when raw payload contains invalid UTF-8 bytes."""
        del request
        errors = [{"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
                  for error in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": errors})

    fastapi_app.add_middleware(IntakeSizeLimit)

    @fastapi_app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Request-ID",secrets.token_hex(12))
        if (request.headers.get("X-API-Key") or request.headers.get("Authorization")
                or request.url.path == "/workspaces" or request.url.path.startswith("/team")
                or getattr(request.state, "sandbox_readonly", False)):
            response.headers["Cache-Control"] = "no-store"
        if request.url.path == "/widget/demo":
            response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        else:
            response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if request.url.path in {"/", "/app", "/widget/demo"}:
            ancestors = "'self'" if request.url.path == "/widget/demo" else "'none'"
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; "
                "style-src 'self'; img-src 'self' data:; "
                f"object-src 'none'; base-uri 'none'; frame-ancestors {ancestors}",
            )
            response.headers.setdefault("Cache-Control", "no-store")
        if (
            request.url.path == "/webhooks/intake"
            or (request.url.path.startswith("/w/") and request.url.path.endswith("/intake"))
        ):
            response.headers.setdefault("Access-Control-Allow-Origin", "*")
            response.headers["Access-Control-Expose-Headers"] = "Retry-After, X-RateLimit-Scope"
        return response

    def _pipeline(request: Request) -> TriagePipeline:
        if getattr(request.state, "sandbox_readonly", False):
            return request.app.state.demo.pipeline
        return request.app.state.pipeline

    def _knowledge(request: Request) -> KnowledgeBaseIndex | None:
        if getattr(request.state, "sandbox_readonly", False):
            return request.app.state.demo.kb
        return request.app.state.kb_index

    def _ingest_for_workspace(
        request: Request,
        response: Response | None,
        intake: IntakeEventRequest,
        *,
        workspace_id: str,
        force_reprocess: bool = False,
        sync: bool = False,
    ) -> IntakeResponse:
        settings = request.app.state.settings
        if settings.app_env == "production" and (sync or force_reprocess) and not getattr(request.state, "actor", None):
            raise HTTPException(403, "Use authenticated workspace intake for diagnostics")
        use_async = (settings.app_env == "production" or settings.async_intake_enabled) and not sync
        result = _pipeline(request).ingest_event(
            intake,
            force_reprocess=force_reprocess,
            async_mode=use_async,
            workspace_id=workspace_id,
        )
        if response is not None and result.outcome == "queued":
            response.status_code = status.HTTP_202_ACCEPTED
        return result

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
        html = str(ui_cache["html"])
        if resolved_settings.public_sandbox_readonly:
            html = html.replace('data-demo="false"', 'data-demo="true"', 1)
        return HTMLResponse(content=html)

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

    @fastapi_app.get("/ui/review.js", include_in_schema=False)
    def serve_review_js() -> Response:
        return Response(content=(UI_DIR/"review.js").read_text(encoding="utf-8"),
                        media_type="application/javascript", headers={"Cache-Control":"no-store"})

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

    @fastapi_app.get("/widget.css", include_in_schema=False)
    def serve_widget_css() -> Response:
        return Response(
            content=(UI_DIR / "widget.css").read_text(encoding="utf-8"),
            media_type="text/css",
            headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=300"},
        )

    @fastapi_app.get("/widget/demo", response_class=HTMLResponse, include_in_schema=False)
    def serve_widget_demo(
        embedded: bool = False,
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
        preview_only = resolved_settings.public_sandbox_readonly and workspace_id in (None, "default")
        demo_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>SiftPane Widget Preview</title>
  <link rel="icon" type="image/svg+xml" sizes="any" href="/ui/favicon.svg?v=panes-1" />
  <link rel="stylesheet" href="/ui/styles.css" />
</head>
<body class="widget-demo-body{' widget-embedded' if embedded else ''}">
  <div class="widget-demo-card">
    <h2>Contact us</h2>
    <p>Choose Contact to see how visitors can send an inquiry from your website.</p>
    <p>{'Preview only. Nothing will be sent.' if preview_only else 'Submitting this form adds a test inquiry to your inbox.'}</p>
  </div>
  <script src="/widget.js" data-endpoint="{endpoint}" data-preview="{str(preview_only).lower()}" data-embedded="{str(embedded).lower()}"></script>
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
            "actions_dry_run": cur.actions_dry_run,
            "worker": request.app.state.worker.status_snapshot().model_dump(),
            "database": db_health,
            "connectors": {
                "gmail": bool(cur.gmail_imap_user and cur.gmail_imap_app_password),
                "github": bool(
                    cur.github_webhook_secret or (cur.github_token and cur.github_target_repo)
                ),
                "email": _outbound_email_live(cur, "default"),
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
        response_model=IntakeReceipt | IntakeResponse,
        dependencies=[Depends(_rate_limit_intake)],
    )
    def workspace_intake(
        workspace_id: WorkspaceIdParam,
        payload: IntakeEventRequest,
        request: Request,
        response: Response,
        force_reprocess: bool = Query(default=False),
        sync: bool = Query(default=False),
    ) -> IntakeReceipt | IntakeResponse:
        _enforce_public_sandbox_intake_guard(request, workspace_id)
        if request.app.state.repo.get_workspace(workspace_id) is None:
            raise HTTPException(status_code=404, detail="Workspace not found")
        if _extract_bearer_or_api_key(request):
            if _resolve_workspace_auth(request) != workspace_id:
                raise HTTPException(403, "Wrong workspace for this key")
            if payload.source in {"website_form","embed_widget","google_forms"} and payload.external_id:
                payload = payload.model_copy(update={"metadata": {**payload.metadata,"adapter":"workspace_form"}})
            if sync or force_reprocess:
                _limit_operations(request, workspace_id)
            return _ingest_for_workspace(
                request, response, payload, workspace_id=workspace_id,
                force_reprocess=force_reprocess, sync=sync,
            )
        if sync or force_reprocess:
            raise HTTPException(401, "A workspace key is required for inline processing or replay")
        if payload.source not in {"website_form", "embed_widget", "google_forms"}:
            raise HTTPException(422, "Public intake accepts form submissions only")
        if not payload.external_id:
            payload = payload.model_copy(update={"external_id": "form_" + secrets.token_hex(16)})
        # Drop browser-provided metadata. A setup preview can only opt out of live actions.
        metadata = {"adapter": "workspace_form"}
        if payload.source == "embed_widget" and payload.metadata.get("submitted_from") == "ui_test_cta":
            metadata["submitted_from"] = "ui_test_cta"
        payload = payload.model_copy(update={"metadata": metadata})
        result = _pipeline(request).ingest_event(payload, async_mode=True, workspace_id=workspace_id)
        response.status_code = 202
        return IntakeReceipt(event_id=result.event_id, status="queued" if not result.duplicate else "accepted")

    @fastapi_app.post(
        "/w/{workspace_id}/webhooks/github",
        response_model=IntakeResponse | AdapterIgnoredResponse,
        dependencies=[Depends(_rate_limit_intake)],
    )
    async def workspace_github_webhook(
        workspace_id: WorkspaceIdParam,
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
        return await asyncio.to_thread(
            handle_workspace_github, workspace_id, request, response, force_reprocess, sync, await request.body()
        )

    def handle_workspace_github(workspace_id, request, response, force_reprocess, sync, raw_body):
        _enforce_public_sandbox_intake_guard(request, workspace_id)
        repo_store: EventRepository = request.app.state.repo
        if repo_store.get_workspace(workspace_id) is None:
            raise HTTPException(status_code=404, detail="Workspace not found")

        conn = repo_store.get_workspace_connector(workspace_id, "github")
        if conn is None or not conn.enabled:
            raise HTTPException(
                status_code=400,
                detail="GitHub webhook connector is not enabled or configured for this workspace.",
            )

        if not conn.encrypted_secrets:
            raise HTTPException(
                status_code=400,
                detail="GitHub webhook secret is not configured for this workspace.",
            )
        try:
            secrets_map = request.app.state.secret_cipher.decrypt_json(conn.encrypted_secrets)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="Stored GitHub webhook secret could not be decrypted; please reconfigure it.",
            ) from exc

        secret = str(secrets_map.get("webhook_secret") or "").strip()
        if not secret:
            raise HTTPException(
                status_code=400,
                detail="GitHub webhook secret is not configured for this workspace.",
            )

        verify_github_signature(
            secret=secret,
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
        if event_type.lower() == "ping":
            repo_store.update_connector_sync_state(
                workspace_id,
                "github",
                last_status="connected",
                last_error="",
                last_sync_at=utc_now_iso(),
            )
            return AdapterIgnoredResponse(
                ignored=True,
                source="github_issue",
                event_type="ping",
                reason="GitHub webhook ping verified",
            )

        cfg = _safe_json_dict(conn.config_json)
        repo_filter = str(cfg.get("repo_filter") or "").strip()
        if repo_filter:
            repo_obj = payload.get("repository")
            payload_repo = (
                str(repo_obj.get("full_name") or "").strip() if isinstance(repo_obj, dict) else ""
            )
            if payload_repo.lower() != repo_filter.lower():
                return AdapterIgnoredResponse(
                    ignored=True,
                    source="github_issue",
                    event_type=event_type.lower() or "unknown",
                    reason="Repository did not match workspace filter",
                )

        try:
            normalized = parse_github_webhook(event_type, payload, request.headers.get("X-GitHub-Delivery"))
        except (ValueError, TypeError, AttributeError) as exc:
            raise HTTPException(status_code=422, detail="Invalid inbound payload") from exc

        if isinstance(normalized, AdapterIgnoredResponse):
            repo_store.update_connector_sync_state(
                workspace_id,
                "github",
                last_status="connected",
                last_error="",
                last_sync_at=utc_now_iso(),
            )
            return normalized

        result = _ingest_for_workspace(
            request,
            response,
            normalized,
            workspace_id=workspace_id,
            force_reprocess=force_reprocess,
            sync=sync,
        )
        repo_store.update_connector_sync_state(
            workspace_id,
            "github",
            last_status="connected",
            last_error="",
            last_sync_at=utc_now_iso(),
        )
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
        dependencies=[
            Depends(_require_public_sandbox_intake_write),
            Depends(_rate_limit_intake),
            Depends(_require_webhook_auth),
        ],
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
        return _ingest_for_workspace(
            request,
            response,
            payload,
            workspace_id="default",
            force_reprocess=force_reprocess,
            sync=sync,
        )

    @fastapi_app.post(
        "/webhooks/github",
        response_model=IntakeResponse | AdapterIgnoredResponse,
        dependencies=[
            Depends(_require_public_sandbox_intake_write),
            Depends(_rate_limit_intake),
        ],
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
        return await asyncio.to_thread(
            handle_github, request, response, force_reprocess, sync, await request.body()
        )

    def handle_github(request, response, force_reprocess, sync, raw_body):
        settings = request.app.state.settings
        if settings.app_env == "production" and not settings.github_webhook_secret:
            raise HTTPException(503, "Host GitHub webhook disabled until configured")
        verify_github_signature(
            secret=settings.github_webhook_secret,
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
            normalized = parse_github_webhook(event_type, payload, request.headers.get("X-GitHub-Delivery"))
        except (ValueError, TypeError, AttributeError) as exc:
            raise HTTPException(status_code=422, detail="Invalid inbound payload") from exc

        if isinstance(normalized, AdapterIgnoredResponse):
            return normalized

        return _ingest_for_workspace(
            request,
            response,
            normalized,
            workspace_id="default",
            force_reprocess=force_reprocess,
            sync=sync,
        )

    @fastapi_app.post(
        "/webhooks/email",
        response_model=IntakeResponse,
        dependencies=[
            Depends(_require_public_sandbox_intake_write),
            Depends(_rate_limit_intake),
            Depends(_require_webhook_auth),
        ],
    )
    async def webhook_email(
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
        return await asyncio.to_thread(handle_email,request,response,force_reprocess,sync,await request.body())

    def handle_email(request, response, force_reprocess, sync, raw):
        payload = decode_email_payload(request.headers.get("content-type",""),raw)
        try:
            normalized = parse_email_webhook(payload)
        except (ValueError, TypeError, AttributeError) as exc:
            raise HTTPException(status_code=422, detail="Invalid inbound payload") from exc

        return _ingest_for_workspace(
            request,
            response,
            normalized,
            workspace_id="default",
            force_reprocess=force_reprocess,
            sync=sync,
        )

    @fastapi_app.exception_handler(InvalidStateTransitionError)
    async def review_conflict(request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @fastapi_app.get("/inbox", dependencies=[Depends(_resolve_workspace_auth)])
    def inbox_page(request: Request, status: EventStatus | None = None,
                   intent: IntentType | None = None, search: str = Query("", max_length=200),
                   before: str | None = Query(None, max_length=64), limit: int = Query(50, ge=1, le=100)):
        return _pipeline(request).repo.inbox_page(_ws(request),status,intent,search,before,limit)

    def provider_label(request):
        ws_id = _ws(request)
        if ws_id == "default":
            return _pipeline(request).triager.provider_name
        ws = getattr(request.state, "workspace", None) or resolved_repo.get_workspace(ws_id)
        try:
            settings = _tenant_settings_from_workspace(ws)
        except ValueError:
            return "Configuration unavailable"
        if settings.llm_provider == "fallback":
            return "deterministic_fallback"
        return f"{settings.llm_provider}:{settings.llm_model}"

    @fastapi_app.get("/inbox/counts", dependencies=[Depends(_resolve_workspace_auth)])
    def inbox_counts(request: Request):
        ws_id = _ws(request)
        workspace = getattr(request.state, "workspace", None)
        return dict(_pipeline(request).repo.inbox_counts(ws_id), active_triage_provider=provider_label(request),
                    workspace_name=workspace.name if workspace else None,
                    actor=getattr(request.state,"actor",None),
                    reviewer=getattr(request.state,"reviewer",False))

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
        include_processing: bool = Query(default=False),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> EventListResponse:
        items, total = _pipeline(request).repo.list_events(
            status=event_status,
            intent=intent,
            search=search,
            limit=limit,
            offset=offset,
            workspace_id=_ws(request),
            include_processing=include_processing,
        )
        return EventListResponse(items=items, total=total, limit=limit, offset=offset)

    @fastapi_app.get(
        "/events/stream",
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    async def stream_events(request: Request) -> StreamingResponse:
        broadcaster_obj = (request.app.state.demo.stream if getattr(request.state, "sandbox_readonly", False)
                           else request.app.state.broadcaster)
        reviewer = getattr(request.state, "reviewer_key_hash", None)
        workspace = _ws(request)

        def can_read():
            return reviewer_is_active(resolved_repo, workspace, reviewer)

        return StreamingResponse(
            broadcaster_obj.sse_stream(
                is_disconnected=request.is_disconnected,
                workspace_id=workspace,
                can_read=can_read if reviewer else None,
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
        payload = payload or ApproveRequest()
        if request.app.state.settings.app_env == "production" and not payload.review_version:
            raise HTTPException(428, "Reload the draft before approving")
        if getattr(request.state, "actor", None):
            payload = payload.model_copy(update={"reviewer": request.state.actor})
        try:
            return _pipeline(request).approve_event(
                event_id,
                payload,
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
        payload = payload or RejectRequest()
        if request.app.state.settings.app_env == "production" and not payload.review_version:
            raise HTTPException(428, "Reload the draft before rejecting")
        if getattr(request.state, "actor", None):
            payload = payload.model_copy(update={"reviewer": request.state.actor})
        try:
            return _pipeline(request).reject_event(
                event_id,
                payload,
                workspace_id=_ws(request),
            )
        except EventNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except InvalidStateTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @fastapi_app.post(
        "/events/{event_id}/replay",
        response_model=IntakeResponse,
        dependencies=[Depends(_limit_operations)],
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
        dependencies=[Depends(_limit_operations)],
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
        dependencies=[Depends(_limit_operations)],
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
        kb: KnowledgeBaseIndex | None = _knowledge(request)
        if kb is None:
            raise HTTPException(status_code=501, detail="Knowledge base index is not configured")
        return kb.get_status(preview_limit=limit, workspace_id=_ws(request))

    @fastapi_app.post(
        "/knowledge-base/reindex",
        response_model=ReindexResponse,
        dependencies=[Depends(_limit_operations)],
    )
    def reindex_knowledge_base(request: Request) -> ReindexResponse:
        kb: KnowledgeBaseIndex | None = _knowledge(request)
        if kb is None:
            raise HTTPException(status_code=501, detail="Knowledge base index is not configured")
        return kb.reindex(workspace_id=_ws(request), sync_from_disk=False)

    @fastapi_app.get(
        "/knowledge-base/docs",
        response_model=KBDocListResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def list_knowledge_base_docs(request: Request) -> KBDocListResponse:
        kb: KnowledgeBaseIndex | None = _knowledge(request)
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
        kb: KnowledgeBaseIndex | None = _knowledge(request)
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
        kb: KnowledgeBaseIndex | None = _knowledge(request)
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
        kb: KnowledgeBaseIndex | None = _knowledge(request)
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
        kb: KnowledgeBaseIndex | None = _knowledge(request)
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
                settings = request.app.state.settings
                if getattr(request.state, "sandbox_readonly", False):
                    settings = Settings(llm_provider="fallback", llm_base_url="", llm_model="")
                return _runtime_settings_snapshot(settings, _pipeline(request).triager)
            ws = request.app.state.repo.get_workspace(ws_id)
            if ws is None:
                raise HTTPException(status_code=404, detail=f"Workspace '{ws_id}' not found")
            ws_settings = _tenant_settings_from_workspace(ws)
            temp_triager = Triager(metered_provider(ws_settings, ws_id))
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
            if (next_base_url != cur.llm_base_url or next_provider != cur.llm_provider) and not payload.llm_api_key:
                next_api_key = ""
            next_anth_key = cur.anthropic_api_key
            next_gem_key = cur.gemini_api_key

            if payload.clear_api_key:
                next_api_key = next_anth_key = next_gem_key = ""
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
                new_triager = Triager(
                    metered_provider(updated_settings, _ws(request)),
                    max_body_chars=updated_settings.llm_max_body_chars,
                )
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
        dependencies=[Depends(_limit_operations)],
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
                else normalize_openai_base_url(cur.llm_base_url)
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
            if not raw_key and (test_base_url != cur.llm_base_url or test_provider_mode != cur.llm_provider):
                cur = replace(cur, llm_api_key="", anthropic_api_key="", gemini_api_key="")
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
            probe_triager = Triager(
                metered_provider(test_settings, _ws(request)),
                max_body_chars=test_settings.llm_max_body_chars,
            )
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
                ok=not bool(result.fallback_reason),
                provider=result.provider,
                model_used=result.usage.model_used or result.provider,
                latency_ms=result.latency_ms,
                total_tokens=result.usage.total_tokens,
                message=result.fallback_reason or f"Connected cleanly ({result.decision.intent}, {result.latency_ms:.1f} ms).",
            )
        except Exception as exc:  # noqa: BLE001
            err_text = redact_provider_secrets(
                str(exc),
                extra_secrets=(
                    test_settings.llm_api_key,
                    test_settings.anthropic_api_key,
                    test_settings.gemini_api_key,
                ),
            )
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

    @fastapi_app.post(
        "/admin/sandbox/reset",
        dependencies=[Depends(_require_strict_admin_403)],
    )
    def admin_reset_sandbox(request: Request) -> dict[str, Any]:
        """Prune non-curated events from 'default' and restore any missing demo seed events."""
        summary = reset_default_sandbox(request.app.state.pipeline, request.app.state.repo)
        return {
            "reset": True,
            "pruned": summary["pruned"],
            "total_events": summary["total_events"],
        }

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
        "/connectors/gmail/test",
        response_model=GmailTestResponse,
        dependencies=[Depends(_limit_operations)],
    )
    def test_gmail_connector(request: Request) -> GmailTestResponse:
        ws_id = _ws(request)
        poller, from_db = _build_workspace_gmail_poller(ws_id)
        request.app.state.worker.reset_gmail_backoff(ws_id)
        repo_store: EventRepository = request.app.state.repo
        try:
            result = poller.test_connection()
            if from_db:
                repo_store.update_connector_sync_state(
                    ws_id,
                    "gmail",
                    last_status="connected",
                    last_error="",
                    last_sync_at=utc_now_iso(),
                )
            return result
        except (
            GmailNotConfiguredError,
            GmailUnsafeHostError,
            GmailAuthError,
            GmailSyncError,
        ) as exc:
            raise _record_gmail_error(
                repo_store,
                ws_id,
                from_db,
                exc,
                poller.app_password,
                auth_status_code=400,
            ) from exc

    @fastapi_app.post(
        "/connectors/gmail/sync",
        response_model=GmailSyncSummary,
        dependencies=[Depends(_limit_operations)],
    )
    def sync_gmail_inbox(
        request: Request,
        limit: int | None = Query(default=None, ge=1, le=100),
        sync: bool = Query(
            default=False,
            description="Run inline triage instead of queueing asynchronously.",
        ),
    ) -> GmailSyncSummary:
        ws_id = _ws(request)
        poller, from_db = _build_workspace_gmail_poller(ws_id)
        request.app.state.worker.reset_gmail_backoff(ws_id)
        repo_store: EventRepository = request.app.state.repo
        try:
            async_override = False if sync else None
            summary = poller.sync_once(
                limit=limit,
                async_mode=async_override,
            )
            if from_db:
                repo_store.update_connector_sync_state(
                    ws_id,
                    "gmail",
                    last_status="error" if summary.failed else "connected",
                    last_error=f"{summary.failed} messages failed. Retry sync." if summary.failed else "",
                    last_sync_at=utc_now_iso(),
                )
            return summary
        except (
            GmailNotConfiguredError,
            GmailUnsafeHostError,
            GmailAuthError,
            GmailSyncError,
        ) as exc:
            raise _record_gmail_error(
                repo_store,
                ws_id,
                from_db,
                exc,
                poller.app_password,
                auth_status_code=401,
            ) from exc

    @fastapi_app.get(
        "/connectors",
        response_model=ConnectorsListResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def list_workspace_connectors(request: Request) -> ConnectorsListResponse:
        ws_id = _ws(request)
        rows = {
            rec.connector_type: rec
            for rec in _pipeline(request).repo.list_workspace_connectors(ws_id)
        }
        host_settings: Settings = request.app.state.settings
        cipher: SecretCipher = request.app.state.secret_cipher
        ordered_types: tuple[ConnectorType, ...] = ("forms", "github", "gmail")
        if getattr(request.state, "sandbox_readonly", False):
            # Do not decrypt host secrets or publish addresses and error history to visitors.
            return ConnectorsListResponse(
                workspace_id=ws_id, sandbox_readonly=True, actions_dry_run=True,
                outbound_email_live=False,
                items=[ConnectorStatusItem(
                    connector_type=kind, enabled=False, configured=False,
                    webhook_url=_connector_webhook_url(ws_id, kind),
                ) for kind in ordered_types],
            )
        items = [
            _build_connector_status_item(
                ws_id=ws_id,
                connector_type=ctype,
                rec=rows.get(ctype),
                host_settings=host_settings,
                cipher=cipher,
            )
            for ctype in ordered_types
        ]
        sender = rows.get("resend")
        enabled = bool(sender and sender.enabled and sender.encrypted_secrets)
        return ConnectorsListResponse(
            resend_sender=_safe_json_dict(sender.config_json).get("from_address") if sender else None,
            resend_enabled=enabled,
            workspace_id=ws_id,
            sandbox_readonly=bool(getattr(request.state, "sandbox_readonly", False)),
            actions_dry_run=host_settings.actions_dry_run,
            outbound_email_live=_outbound_email_live(host_settings, ws_id) or (enabled and not host_settings.actions_dry_run),
            items=items,
        )

    @fastapi_app.put("/connectors/resend", dependencies=[Depends(_limit_operations)])
    def configure_sender(request: Request, payload: ResendSettings):
        ws = _ws(request)
        if ws == "default":
            raise HTTPException(400, "Use host settings for the default workspace")
        if resolved_cipher.uses_ephemeral_key:
            raise HTTPException(409, "Set ENCRYPTION_KEY before configuring a sender")
        resolved_repo.upsert_workspace_connector(ws,"resend",payload.enabled,
            json.dumps({"from_address":payload.from_address}),resolved_cipher.encrypt_str(payload.api_key),
            last_status="configured",last_error="")
        return {"from_address":payload.from_address,"live":payload.enabled and pipeline.delivery.allow_tenant_mail}

    @fastapi_app.put(
        "/connectors/github",
        response_model=ConnectorStatusItem,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def update_github_connector(
        payload: GitHubConnectorUpdateRequest,
        request: Request,
    ) -> ConnectorStatusItem:
        ws_id = _ws(request)
        repo: EventRepository = request.app.state.repo
        cipher: SecretCipher = request.app.state.secret_cipher
        host_settings: Settings = request.app.state.settings

        existing = repo.get_workspace_connector(ws_id, "github")
        existing_cfg = _safe_json_dict(existing.config_json) if existing else {}
        next_repo_filter = (
            payload.repo_filter
            if "repo_filter" in payload.model_fields_set
            else str(existing_cfg.get("repo_filter") or "")
        )

        entered_secret = (payload.webhook_secret or "").strip()
        final_secret = _resolve_connector_secret(
            entered_secret=entered_secret,
            clear_secret=payload.clear_webhook_secret,
            existing=existing,
            cipher=cipher,
            secret_key="webhook_secret",
        )

        encrypted_secrets = (
            cipher.encrypt_json({"webhook_secret": final_secret}) if final_secret else ""
        )
        config_json = json.dumps(
            {"repo_filter": next_repo_filter},
            separators=(",", ":"),
            sort_keys=True,
        )

        if payload.enabled and final_secret:
            next_status = "configured"
        elif not payload.enabled:
            next_status = "disabled"
        else:
            next_status = "unconfigured"

        saved = repo.upsert_workspace_connector(
            workspace_id=ws_id,
            connector_type="github",
            enabled=payload.enabled,
            config_json=config_json,
            encrypted_secrets=encrypted_secrets,
            last_status=next_status,
            last_error="",
        )
        return _build_connector_status_item(ws_id, "github", saved, host_settings, cipher)

    @fastapi_app.post(
        "/connectors/github/test",
        response_model=GitHubTestResponse,
        dependencies=[Depends(_limit_operations)],
    )
    def send_signed_github_test(request: Request) -> GitHubTestResponse:
        ws_id = _ws(request)
        repo_store: EventRepository = request.app.state.repo
        conn = repo_store.get_workspace_connector(ws_id, "github")
        if conn is None or not conn.encrypted_secrets:
            raise HTTPException(
                status_code=400,
                detail="Save a GitHub webhook secret first before sending a test issue.",
            )

        try:
            secrets_map = request.app.state.secret_cipher.decrypt_json(conn.encrypted_secrets)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="Stored GitHub webhook secret could not be decrypted; save a new secret first.",
            ) from exc

        webhook_secret = str(secrets_map.get("webhook_secret") or "").strip()
        if not webhook_secret:
            raise HTTPException(
                status_code=400,
                detail="Save a GitHub webhook secret first before sending a test issue.",
            )

        cfg = _safe_json_dict(conn.config_json)
        target_repo = str(cfg.get("repo_filter") or "").strip() or "acme/siftpane-demo"
        issue_number = int(f"{int(time.time()) % 100000}{secrets.randbelow(900) + 100}")
        sample_payload: dict[str, Any] = {
            "action": "opened",
            "repository": {"full_name": target_repo},
            "issue": {
                "number": issue_number,
                "title": f"[Test #{issue_number}] Checkout webhook returning HTTP 502 timeouts",
                "body": (
                    "Automated SiftPane signed GitHub test issue: customers are reporting intermittent "
                    "HTTP 502 errors and latency spikes in production webhook deliveries."
                ),
                "user": {"login": "siftpane-bot"},
                "labels": [{"name": "bug"}, {"name": "urgent"}],
                "html_url": f"https://github.com/{target_repo}/issues/{issue_number}",
            },
        }
        raw_bytes = json.dumps(sample_payload, separators=(",", ":")).encode("utf-8")
        signature = "sha256=" + hmac.new(
            webhook_secret.encode("utf-8"),
            raw_bytes,
            hashlib.sha256,
        ).hexdigest()

        verify_github_signature(webhook_secret, raw_bytes, signature)
        parsed_payload = json.loads(raw_bytes.decode("utf-8"))
        normalized = parse_github_webhook("issues", parsed_payload)
        if isinstance(normalized, AdapterIgnoredResponse):
            raise HTTPException(status_code=500, detail="Unexpected ignored sample test issue")

        normalized.metadata["submitted_from"] = "github_test"
        result = _ingest_for_workspace(
            request,
            None,
            normalized,
            workspace_id=ws_id,
            sync=True,
        )
        # A synthetic signature test cannot establish live webhook connectivity.
        return GitHubTestResponse(
            ok=result.outcome == "triaged",
            signature_verified=True,
            event_id=result.event_id,
            status=result.status,
            repo=target_repo,
        )

    @fastapi_app.put(
        "/connectors/gmail",
        response_model=ConnectorStatusItem,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def update_gmail_connector(
        payload: GmailConnectorUpdateRequest,
        request: Request,
    ) -> ConnectorStatusItem:
        ws_id = _ws(request)
        repo: EventRepository = request.app.state.repo
        cipher: SecretCipher = request.app.state.secret_cipher
        host_settings: Settings = request.app.state.settings

        existing = repo.get_workspace_connector(ws_id, "gmail")
        existing_cfg = _safe_json_dict(existing.config_json) if existing else {}

        next_user = (
            payload.user
            if "user" in payload.model_fields_set
            else str(existing_cfg.get("user") or "")
        )
        next_host = (
            payload.imap_host
            if "imap_host" in payload.model_fields_set
            else str(existing_cfg.get("imap_host") or "imap.gmail.com")
        )
        next_port = (
            payload.imap_port
            if "imap_port" in payload.model_fields_set
            else int(existing_cfg.get("imap_port") or 993)
        )
        next_folder = (
            payload.folder
            if "folder" in payload.model_fields_set
            else str(existing_cfg.get("folder") or "INBOX")
        )
        next_unread = (
            payload.unread_only
            if "unread_only" in payload.model_fields_set
            else bool(existing_cfg.get("unread_only", True))
        )
        next_limit = (
            payload.default_limit
            if "default_limit" in payload.model_fields_set
            else int(existing_cfg.get("default_limit") or 10)
        )

        # Validate IMAP host against SSRF / loopback / metadata addresses
        normalized_host_check = next_host.strip().strip("[]")
        try:
            clean_host, clean_port = _validate_imap_host(
                normalized_host_check,
                next_port,
                allow_private=host_settings.allow_private_webhooks,
            )
        except GmailUnsafeHostError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if (
            not host_settings.allow_private_webhooks
            and clean_host.lower().rstrip(".") in _BLOCKED_LLM_HOSTNAMES
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Blocked private/local IMAP host: {clean_host!r}",
            )

        if payload.enabled and not _EMAIL_LIKE_RE.match(next_user):
            raise HTTPException(
                status_code=400,
                detail="Valid Gmail address is required when the Gmail connector is enabled.",
            )

        entered_pw = re.sub(r"\s+", "", payload.app_password) if payload.app_password else ""
        final_pw = _resolve_connector_secret(
            entered_secret=entered_pw,
            clear_secret=payload.clear_app_password,
            existing=existing,
            cipher=cipher,
            secret_key="app_password",
        )

        encrypted_secrets = (
            cipher.encrypt_json({"app_password": final_pw}) if final_pw else ""
        )
        config_json = json.dumps(
            {
                "user": next_user,
                "imap_host": clean_host,
                "imap_port": clean_port,
                "folder": next_folder,
                "unread_only": next_unread,
                "default_limit": next_limit,
            },
            separators=(",", ":"),
            sort_keys=True,
        )

        if payload.enabled and next_user and final_pw:
            next_status = "configured"
        elif not payload.enabled:
            next_status = "disabled"
        else:
            next_status = "unconfigured"

        saved = repo.upsert_workspace_connector(
            workspace_id=ws_id,
            connector_type="gmail",
            enabled=payload.enabled,
            config_json=config_json,
            encrypted_secrets=encrypted_secrets,
            last_status=next_status,
            last_error="",
        )
        request.app.state.worker.reset_gmail_backoff(ws_id)
        request.app.state.worker.notify_gmail_config_changed(True if payload.enabled else None)
        return _build_connector_status_item(ws_id, "gmail", saved, host_settings, cipher)

    @fastapi_app.delete(
        "/connectors/{connector_type}",
        response_model=ConnectorDeleteResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def delete_workspace_connector(
        connector_type: str,
        request: Request,
    ) -> ConnectorDeleteResponse:
        cleaned = connector_type.strip().lower()
        if cleaned not in {"github", "gmail", "resend"}:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported connector type '{connector_type}'; expected 'github', 'gmail' or 'resend'.",
            )
        ws_id = _ws(request)
        deleted = request.app.state.repo.delete_workspace_connector(ws_id, cleaned)
        if cleaned == "gmail":
            request.app.state.worker.reset_gmail_backoff(ws_id)
            request.app.state.worker.notify_gmail_config_changed(None)
        return ConnectorDeleteResponse(
            deleted=deleted,
            connector_type=cleaned,  # type: ignore[arg-type]
        )

    @fastapi_app.get(
        "/metrics",
        response_model=MetricsResponse,
        dependencies=[Depends(_resolve_workspace_auth)],
    )
    def get_metrics(request: Request) -> MetricsResponse:
        ws = _ws(request)
        store = _pipeline(request).repo
        metrics = store.get_metrics(
            active_triage_provider=provider_label(request),
            worker_status=request.app.state.worker.status_snapshot(),
            workspace_id=ws,
        )
        return metrics.model_copy(update=store.review_metrics(ws))

    @fastapi_app.post(
        "/evals/run",
        response_model=EvalReport,
        dependencies=[Depends(_limit_operations)],
    )
    def run_eval_benchmark(
        request: Request,
        use_active_provider: bool = Query(default=False),
    ) -> EvalReport:
        settings = request.app.state.settings
        if use_active_provider and _ws(request) != "default":
            settings = _tenant_settings_from_workspace(resolved_repo.get_workspace(_ws(request)))
        if not use_active_provider:
            settings = replace(settings, llm_provider="fallback")
        provider = metered_provider(settings, _ws(request))
        try:
            # All workspaces run the same examples. Never supply host documents to a tenant provider.
            return EvalRunner(provider=provider, settings=settings, kb_dir="evals/reference").run()
        finally:
            provider.close()

    return fastapi_app


app = create_app()
