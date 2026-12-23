"""Pydantic v2 schemas, domain contracts, and deterministic event hashing."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, computed_field, ConfigDict, Field, field_validator, model_validator

IntentType = Literal["client_project", "support_bug", "partnership", "spam", "other"]
PriorityType = Literal["low", "medium", "high"]
EventStatus = Literal[
    "queued",
    "processing",
    "needs_approval",
    "approved",
    "rejected",
    "processed",
    "failed",
    "dead_letter",
]
NotificationStatus = Literal["not_sent", "dispatched", "skipped", "failed"]
ActionExecutionStatus = Literal["pending", "in_progress", "executed", "dry_run", "failed", "uncertain"]
ConnectorType = Literal["github", "gmail", "forms", "resend"]

ALL_CONNECTOR_TYPES: tuple[ConnectorType, ...] = ("github", "gmail", "forms", "resend")

ALL_INTENTS: tuple[IntentType, ...] = (
    "client_project",
    "support_bug",
    "partnership",
    "spam",
    "other",
)
ALL_STATUSES: tuple[EventStatus, ...] = (
    "queued",
    "processing",
    "needs_approval",
    "approved",
    "rejected",
    "processed",
    "failed",
    "dead_letter",
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\u2060\ufeff]")
_WHITESPACE_RE = re.compile(r"\s+")
_MAX_METADATA_BYTES = 16_384


def utc_now() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(timezone.utc)


def to_utc_iso(dt: datetime) -> str:
    """Format a UTC datetime with fixed microsecond precision for reliable SQLite text ordering."""
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def utc_now_iso() -> str:
    """Return current UTC timestamp as fixed-precision ISO-8601 string."""
    return to_utc_iso(utc_now())


def _reject_nul_bytes(value: str | None) -> str | None:
    if value is not None and "\x00" in value:
        raise ValueError("NUL bytes are not allowed in text fields")
    return value


def normalize_body(body: str) -> str:
    """Normalize inquiry body text for deterministic idempotency hashing."""
    normalized = unicodedata.normalize("NFKC", body)
    normalized = _ZERO_WIDTH_RE.sub("", normalized)
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    normalized = _WHITESPACE_RE.sub(" ", normalized).strip()
    return normalized


def compute_event_id(source: str, external_id: str | None, body: str, *, submission=False) -> tuple[str, str]:
    """
    Stable form submissions and GitHub deliveries use their IDs. Other sources also hash the body.

    Uses canonical JSON array framing so field boundaries cannot collide.
    Returns (event_id, normalized_body).
    """
    norm_source = source.strip().lower()
    norm_external_id = (external_id or "").strip()
    norm_body = normalize_body(body)
    canonical = json.dumps(
        [norm_source, norm_external_id,
         "" if submission or (norm_source == "github_issue" and norm_external_id.startswith("github:delivery:")) else norm_body],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return digest, norm_body


class TokenUsage(BaseModel):
    """Token counts and estimated USD cost for a triage invocation."""

    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)
    model_used: str | None = Field(default=None)


class TriageDecision(BaseModel):
    """Strict validated output schema expected from any triage provider."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    intent: IntentType
    priority: PriorityType
    confidence: float = Field(..., ge=0.0, le=1.0, allow_inf_nan=False)
    summary: str = Field(..., min_length=1, max_length=240)
    extracted_budget: str | None = Field(default=None, max_length=120)
    extracted_timeline: str | None = Field(default=None, max_length=120)
    next_action: str = Field(..., min_length=1, max_length=500)
    draft_reply: str = Field(...)
    requires_human_approval: bool = Field(default=True)

    @field_validator("extracted_budget", "extracted_timeline", mode="before")
    @classmethod
    def _clean_optional_fields(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text or text.lower() in {"none", "null", "n/a", "na", "unknown", "unspecified"}:
            return None
        return text

    @model_validator(mode="before")
    @classmethod
    def _apply_spam_defaults(cls, data: Any) -> Any:
        if isinstance(data, dict):
            copied = dict(data)
            if copied.get("intent") == "spam":
                copied.setdefault("requires_human_approval", False)
                copied.setdefault("draft_reply", "")
            return copied
        return data

    @model_validator(mode="after")
    def _enforce_guardrails(self) -> TriageDecision:
        if self.intent == "spam":
            # Guardrail: spam always gets low priority and never emits an outbound draft reply.
            self.priority = "low"
            self.draft_reply = ""
            self.requires_human_approval = False
            return self

        # Security guardrail: non-spam decisions ALWAYS require human approval so prompt
        # injection inside an inquiry body can never bypass HITL review (even if draft_reply="").
        self.requires_human_approval = True
        if not self.draft_reply.strip():
            raise ValueError(
                "draft_reply must be non-empty for non-spam inquiries requiring human approval"
            )
        return self


class IntakeEventRequest(BaseModel):
    """Inbound webhook payload representing a lead, bug report, or inquiry."""

    model_config = ConfigDict(str_strip_whitespace=True)

    source: str = Field(..., min_length=1, max_length=100, examples=["website_form"])
    external_id: str | None = Field(default=None, max_length=200, examples=["lead_2026_001"])
    sender_name: str | None = Field(default=None, max_length=150)
    sender_email: str | None = Field(default=None, max_length=200)
    subject: str | None = Field(default=None, max_length=300)
    body: str = Field(..., min_length=1, max_length=20000)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("source", "body")
    @classmethod
    def _must_not_be_blank(cls, value: str) -> str:
        _reject_nul_bytes(value)
        if not value.strip():
            raise ValueError("Field cannot be blank")
        return value

    @field_validator("external_id", "sender_name", "sender_email", "subject", mode="before")
    @classmethod
    def _empty_to_none(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        _reject_nul_bytes(text)
        return text or None

    @field_validator("metadata")
    @classmethod
    def _validate_metadata_size(cls, value: dict[str, Any]) -> dict[str, Any]:
        encoded = json.dumps(value, ensure_ascii=False)
        if "\x00" in encoded:
            raise ValueError("NUL bytes are not allowed in metadata")
        if len(encoded.encode("utf-8")) > _MAX_METADATA_BYTES:
            raise ValueError(f"metadata exceeds maximum allowed size of {_MAX_METADATA_BYTES} bytes")
        return value


class ApproveRequest(BaseModel):
    """Human-in-the-loop approval action with optional edited reply."""

    model_config = ConfigDict(str_strip_whitespace=True)

    review_version: str | None = Field(default=None, max_length=64)
    action_version: str | None = Field(default=None, max_length=64)
    actions: list[Literal["send_email_reply", "create_github_issue", "notify_slack_webhook", "notify_discord_webhook"]] | None = None
    draft_reply: str | None = Field(default=None, max_length=10000)
    reviewer: str = Field(default="human_reviewer", min_length=1, max_length=120)
    notes: str | None = Field(default=None, max_length=1000)

    @field_validator("draft_reply", "reviewer", "notes")
    @classmethod
    def _check_nul(cls, value: str | None) -> str | None:
        return _reject_nul_bytes(value)


class RejectRequest(BaseModel):
    """Human-in-the-loop rejection action with audit reason."""

    model_config = ConfigDict(str_strip_whitespace=True)

    review_version: str | None = Field(default=None, max_length=64)
    reason: str | None = Field(default=None, max_length=1000)
    reviewer: str = Field(default="human_reviewer", min_length=1, max_length=120)

    @field_validator("reason", "reviewer")
    @classmethod
    def _check_nul(cls, value: str | None) -> str | None:
        return _reject_nul_bytes(value)


class ReplayRequest(BaseModel):
    """Explicit single-event replay contract."""

    force_reprocess: bool = Field(default=False)


class RetryFailedRequest(BaseModel):
    """Batch retry/replay request contract."""

    force_reprocess: bool = Field(default=False)
    include_reviewed: bool = Field(default=False)
    event_ids: list[str] | None = Field(default=None, max_length=500)
    limit: int = Field(default=100, ge=1, le=500)


class AuditEntry(BaseModel):
    """Immutable audit log entry for an event lifecycle transition."""

    id: int
    event_id: str
    action: str
    actor: str
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class RetrievedChunk(BaseModel):
    """Knowledge-base chunk returned by FTS5 BM25 retrieval or fallback matching."""

    chunk_id: int | None = None
    workspace_id: str = "default"
    source_file: str
    section_title: str
    content: str
    content_hash: str
    score: float = 0.0
    citation: str


class PriorInteractionSummary(BaseModel):
    """Compact summary of a previous inquiry from the same sender or corporate domain."""

    event_id: str
    status: EventStatus
    intent: IntentType | None = None
    priority: PriorityType | None = None
    summary: str
    created_at: str


class SenderHistorySummary(BaseModel):
    """Sender and corporate domain memory summary."""

    prior_event_count: int = 0
    is_repeat_sender: bool = False
    matched_by: Literal["email", "corporate_domain", "email_and_domain"] | None = None
    corporate_domain: str | None = None
    previous_intents: list[str] = Field(default_factory=list)
    last_seen_at: str | None = None
    recent_interactions: list[PriorInteractionSummary] = Field(default_factory=list)


class FeedbackExample(BaseModel):
    """Captured human edit or rejection stored for closed-loop few-shot learning."""

    id: int
    workspace_id: str = "default"
    event_id: str
    intent: IntentType | None = None
    priority: PriorityType | None = None
    inquiry_excerpt: str
    ai_draft_reply: str
    human_final_reply: str
    feedback_type: Literal["edited_approval", "rejection"]
    reviewer: str
    review_notes: str | None = None
    created_at: str


class ContextUsedSummary(BaseModel):
    """Traceable context snapshot persisted on events in context_used_json."""

    kb_citations: list[str] = Field(default_factory=list)
    kb_chunks: list[RetrievedChunk] = Field(default_factory=list)
    sender_history: SenderHistorySummary = Field(default_factory=SenderHistorySummary)
    feedback_example_ids: list[int] = Field(default_factory=list)
    feedback_examples: list[FeedbackExample] = Field(default_factory=list)


class EnrichedContext(BaseModel):
    """Full enrichment bundle built before triage."""

    kb_chunks: list[RetrievedChunk] = Field(default_factory=list)
    sender_history: SenderHistorySummary = Field(default_factory=SenderHistorySummary)
    feedback_examples: list[FeedbackExample] = Field(default_factory=list)

    def to_trace_summary(self) -> ContextUsedSummary:
        """Convert into compact traceable payload stored in context_used_json."""
        return ContextUsedSummary(
            kb_citations=[c.citation for c in self.kb_chunks],
            kb_chunks=self.kb_chunks,
            sender_history=self.sender_history,
            feedback_example_ids=[f.id for f in self.feedback_examples],
            feedback_examples=self.feedback_examples,
        )


class EventResponse(BaseModel):
    """Full persisted event representation returned by API endpoints."""

    event_id: str
    workspace_id: str = "default"
    source: str
    external_id: str | None = None
    sender_name: str | None = None
    sender_email: str | None = None
    subject: str | None = None
    body: str
    normalized_body: str
    metadata: dict[str, Any] = Field(default_factory=dict)

    status: EventStatus
    intent: IntentType | None = None
    priority: PriorityType | None = None
    confidence: float | None = None
    decision: TriageDecision | None = None
    final_reply: str | None = None
    triage_provider: str | None = None

    # Worker queue, lease & backoff fields
    attempt_count: int = 0
    max_attempts: int = 3
    next_retry_at: str | None = None
    lease_expires_at: str | None = None
    worker_id: str | None = None
    dlq_reason: str | None = None

    # Token & USD cost telemetry
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    model_used: str | None = None

    latency_ms: float | None = None
    error_msg: str | None = None
    duplicate_count: int = 0
    reprocess_count: int = 0

    approved_by: str | None = None
    approved_at: str | None = None
    rejected_by: str | None = None
    rejected_at: str | None = None
    review_notes: str | None = None

    notification_status: NotificationStatus = "not_sent"
    notification_detail: str | None = None
    context_used: ContextUsedSummary | None = None

    created_at: str
    updated_at: str


    @computed_field
    @property
    def review_version(self) -> str:
        # Optimistic concurrency token. Authorization is checked separately.
        value = (self.workspace_id, self.event_id, self.reprocess_count, self.status, self.updated_at)
        return hashlib.sha256(json.dumps(value).encode()).hexdigest()


class IntakeReceipt(BaseModel):
    """Public form receipt. Never serialize workspace data into this response."""

    event_id: str
    status: Literal["queued", "accepted"]


class ActionExecutionRecord(BaseModel):
    """Idempotent outbound action execution ledger record."""

    execution_key: str
    workspace_id: str = "default"
    event_id: str
    action_type: str
    status: ActionExecutionStatus
    external_ref: str | None = None
    error_msg: str | None = None
    created_at: str
    updated_at: str


class EventDetailResponse(BaseModel):
    """Single event with complete lifecycle audit trail and action executions."""

    event: EventResponse
    action_version: str | None = None
    action_options: list[dict[str, str]] = Field(default_factory=list)
    queue: dict[str, str | None] = Field(default_factory=dict)
    thread: list[dict[str, Any]] = Field(default_factory=list)
    audit_logs: list[AuditEntry] = Field(default_factory=list)
    action_executions: list[ActionExecutionRecord] = Field(default_factory=list)


class AdapterIgnoredResponse(BaseModel):
    """Response returned when an inbound connector ignores an irrelevant webhook action."""

    ignored: bool = True
    outcome: Literal["ignored"] = "ignored"
    status: Literal["ignored"] = "ignored"
    source: str = "github_issue"
    event_type: str = "unknown"
    reason: str


class IntakeResponse(BaseModel):
    """Response contract for POST /webhooks/intake."""

    event_id: str
    outcome: Literal["queued", "triaged", "duplicate_skipped", "failed", "dead_letter"]
    duplicate: bool
    status: EventStatus
    message: str
    event: EventResponse


class EventListResponse(BaseModel):
    """Paginated event listing response."""

    items: list[EventResponse]
    total: int
    limit: int
    offset: int


class DLQRequeueResponse(BaseModel):
    """Response for POST /dlq/{event_id}/requeue."""

    event_id: str
    status: EventStatus
    message: str
    event: EventResponse


class DLQRequeueAllResponse(BaseModel):
    """Response for POST /dlq/requeue-all."""

    requeued_count: int
    event_ids: list[str]


class RetryItemResult(BaseModel):
    """Outcome for a single retried or replayed event."""

    event_id: str
    outcome: Literal["queued", "triaged", "duplicate_skipped", "failed", "dead_letter"]
    status: EventStatus
    error_msg: str | None = None
    latency_ms: float | None = None


class RetryFailedResponse(BaseModel):
    """Summary response for /retry-failed."""

    retried_count: int
    succeeded_count: int
    failed_count: int
    skipped_count: int
    results: list[RetryItemResult]


class WorkerStatusInfo(BaseModel):
    """Runtime worker pool status exposed via /metrics."""

    status: Literal["running", "stopped"]
    concurrency: int
    poll_interval_ms: int


class KnowledgeBaseStatusResponse(BaseModel):
    """Response for GET /knowledge-base."""

    chunk_count: int
    source_files: list[str]
    fts5_enabled: bool
    chunks: list[RetrievedChunk]


class ReindexResponse(BaseModel):
    """Response for POST /knowledge-base/reindex."""

    added: int
    updated: int
    removed: int
    unchanged: int
    total_chunks: int
    source_files: list[str]


class FeedbackListResponse(BaseModel):
    """Paginated response for GET /feedback-examples."""

    items: list[FeedbackExample]
    total: int
    limit: int
    offset: int


class MetricsResponse(BaseModel):
    """Pipeline observability, queue, DLQ, RAG, and cost telemetry snapshot."""

    total_events: int
    total_deliveries_received: int
    duplicate_skip_count: int
    failure_count: int
    failure_rate: float
    avg_latency_ms: float
    p95_latency_ms: float
    approval_queue_count: int
    queue_depth: int
    processing_count: int
    queued_or_processing: int = 0
    dlq_count: int
    total_tokens: int
    total_cost_usd: float
    avg_cost_per_event_usd: float
    kb_chunk_count: int = 0
    feedback_examples_count: int = 0
    oldest_waiting_at: str | None = None
    avg_approval_seconds: float | None = None
    edited_approvals: int = 0
    delivery_by_status: dict[str,int] = Field(default_factory=dict)
    provider_resume_at: str | None = None
    repeat_sender_events_count: int = 0
    worker_status: WorkerStatusInfo
    by_status: dict[str, int]
    by_intent: dict[str, int]
    active_triage_provider: str


class GmailSyncSummary(BaseModel):
    """Summary returned by GmailImapPoller.sync_once() and POST /connectors/gmail/sync."""

    fetched: int
    queued_or_triaged: int
    duplicate_skipped: int
    failed: int


class GmailTestResponse(BaseModel):
    """Result returned by GmailImapPoller.test_connection() and POST /connectors/gmail/test."""

    ok: bool
    host: str
    folder: str
    unread_count: int = 0
    total_count: int = 0
    message: str


class KBDocSummary(BaseModel):
    """Metadata summary for a Markdown document inside knowledge_base/."""

    filename: str
    size_bytes: int
    updated_at: str
    preview: str


class KBDocDetail(BaseModel):
    """Full Markdown document payload for in-app KB editor."""

    filename: str
    content: str
    size_bytes: int
    updated_at: str


class KBDocListResponse(BaseModel):
    """Response for GET /knowledge-base/docs."""

    items: list[KBDocSummary]
    total: int


class KBDocCreateRequest(BaseModel):
    """Request for POST /knowledge-base/docs."""

    filename: str = Field(..., min_length=4, max_length=120)
    content: str = Field(..., min_length=1, max_length=200_000)

    @field_validator("filename", "content")
    @classmethod
    def _no_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("NUL bytes are not allowed")
        return value


class KBDocWriteRequest(BaseModel):
    """Request for PUT /knowledge-base/docs/{filename}."""

    content: str = Field(..., min_length=1, max_length=200_000)

    @field_validator("content")
    @classmethod
    def _no_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("NUL bytes are not allowed")
        return value


class KBDocMutationResponse(BaseModel):
    """Response after saving a KB document + automatic reindex."""

    doc: KBDocDetail
    reindex: ReindexResponse


class KBDocDeleteResponse(BaseModel):
    """Response after deleting a KB document + automatic reindex."""

    deleted: str
    reindex: ReindexResponse


class RuntimeSettingsResponse(BaseModel):
    """Masked BYOK runtime LLM configuration snapshot."""

    llm_provider: str
    active_triage_provider: str
    llm_base_url: str
    llm_model: str
    llm_timeout_seconds: float
    llm_reasoning_effort: str
    api_key_configured: bool
    api_key_masked: str
    anthropic_key_configured: bool
    anthropic_key_masked: str
    gemini_key_configured: bool
    gemini_key_masked: str
    gmail_configured: bool = False
    github_configured: bool = False
    email_configured: bool = False


class RuntimeSettingsUpdateRequest(BaseModel):
    """Update runtime LLM provider settings cleanly without exposing secrets."""

    llm_provider: Literal["auto", "fallback", "openai_compatible", "anthropic", "gemini"] | None = (
        None
    )
    llm_base_url: str | None = Field(default=None, max_length=500)
    llm_model: str | None = Field(default=None, max_length=160)
    llm_timeout_seconds: float | None = Field(default=None, ge=1.0, le=300.0)
    llm_reasoning_effort: Literal["", "none", "low", "medium", "high"] | None = None
    llm_api_key: str | None = Field(default=None, max_length=500)
    clear_api_key: bool = False

    @field_validator("llm_base_url", "llm_model", "llm_api_key")
    @classmethod
    def _no_nul_or_crlf(cls, value: str | None) -> str | None:
        if value is not None and any(c in value for c in ("\x00", "\r", "\n")):
            raise ValueError("Invalid control characters in settings field")
        return value


class RuntimeTestRequest(BaseModel):
    """Optional override payload for testing a BYOK LLM connection cleanly."""

    llm_provider: Literal["auto", "fallback", "openai_compatible", "anthropic", "gemini"] | None = (
        None
    )
    llm_base_url: str | None = Field(default=None, max_length=500)
    llm_model: str | None = Field(default=None, max_length=160)
    llm_timeout_seconds: float | None = Field(default=None, ge=1.0, le=300.0)
    llm_reasoning_effort: Literal["", "none", "low", "medium", "high"] | None = None
    llm_api_key: str | None = Field(default=None, max_length=500)


class RuntimeTestResponse(BaseModel):
    """Result returned by POST /settings/runtime/test."""

    ok: bool
    provider: str
    model_used: str
    latency_ms: float
    total_tokens: int
    message: str


class WorkspaceCreateRequest(BaseModel):
    """Request payload for POST /workspaces."""

    name: str = Field(..., min_length=1, max_length=120)
    llm_provider: Literal["auto", "fallback", "openai_compatible", "anthropic", "gemini"] | None = (
        None
    )
    llm_base_url: str | None = Field(default=None, max_length=500)
    llm_model: str | None = Field(default=None, max_length=160)
    llm_api_key: str | None = Field(default=None, max_length=500)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        if any(c in value for c in ("\x00", "\r", "\n")):
            raise ValueError("Invalid control characters in workspace name")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Workspace name must not be empty")
        return cleaned

    @field_validator("llm_base_url", "llm_model", "llm_api_key")
    @classmethod
    def _no_ctl_chars(cls, value: str | None) -> str | None:
        if value is not None and any(c in value for c in ("\x00", "\r", "\n")):
            raise ValueError("Invalid control characters in workspace LLM settings")
        return value


class WorkspaceCreateResponse(BaseModel):
    """One-time response from POST /workspaces (api_key is shown once and never stored plaintext)."""

    workspace_id: str
    name: str
    api_key: str
    intake_path: str
    created_at: str


class WorkspaceRecord(BaseModel):
    """Persisted multi-tenant workspace metadata."""

    workspace_id: str
    name: str
    api_key_hash: str
    encrypted_llm_config: str | None = None
    created_at: str


class WorkspaceConnectorRecord(BaseModel):
    """Persisted per-workspace connector configuration and sync state."""

    workspace_id: str
    connector_type: ConnectorType
    enabled: bool = False
    config_json: str = "{}"
    encrypted_secrets: str = ""
    last_sync_at: str | None = None
    last_status: str = "unconfigured"
    last_error: str = ""
    updated_at: str


class GitHubConnectorUpdateRequest(BaseModel):
    """Update workspace GitHub webhook connector settings cleanly."""

    enabled: bool = True
    repo_filter: str = Field(default="", max_length=200)
    webhook_secret: str | None = Field(default=None, max_length=500)
    clear_webhook_secret: bool = False

    @field_validator("repo_filter")
    @classmethod
    def _clean_repo_filter(cls, value: str) -> str:
        if any(c in value for c in ("\x00", "\r", "\n")):
            raise ValueError("Invalid control characters in repo_filter")
        return value.strip()

    @field_validator("webhook_secret")
    @classmethod
    def _check_secret_ctl(cls, value: str | None) -> str | None:
        if value is not None and any(c in value for c in ("\x00", "\r", "\n")):
            raise ValueError("Invalid control characters in webhook_secret")
        return value


class GmailConnectorUpdateRequest(BaseModel):
    """Update workspace Gmail IMAP connector settings cleanly."""

    enabled: bool = True
    user: str = Field(default="", max_length=254)
    app_password: str | None = Field(default=None, max_length=500)
    clear_app_password: bool = False
    imap_host: str = Field(default="imap.gmail.com", max_length=255)
    imap_port: int = Field(default=993, ge=1, le=65535)
    folder: str = Field(default="INBOX", min_length=1, max_length=120)
    unread_only: bool = True
    default_limit: int = Field(default=10, ge=1, le=50)

    @field_validator("user", "imap_host")
    @classmethod
    def _clean_host_or_user(cls, value: str) -> str:
        if any(c in value for c in ("\x00", "\r", "\n")):
            raise ValueError("Invalid control characters in Gmail connector field")
        return value.strip()

    @field_validator("folder")
    @classmethod
    def _clean_folder(cls, value: str) -> str:
        if any(c in value for c in ("\x00", "\r", "\n")):
            raise ValueError("Invalid control characters in folder")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("IMAP folder must not be blank")
        return cleaned

    @field_validator("app_password")
    @classmethod
    def _check_pw_ctl(cls, value: str | None) -> str | None:
        if value is not None and any(c in value for c in ("\x00", "\r", "\n")):
            raise ValueError("Invalid control characters in app_password")
        return value


class ConnectorStatusItem(BaseModel):
    """Safe workspace-scoped connector configuration & sync status (never exposes secrets)."""

    connector_type: ConnectorType
    enabled: bool
    configured: bool
    webhook_url: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    has_webhook_secret: bool = False
    webhook_secret_masked: str = ""
    has_app_password: bool = False
    app_password_masked: str = ""
    last_sync_at: str | None = None
    last_status: str = "unconfigured"
    last_error: str = ""
    updated_at: str | None = None


class ResendSettings(BaseModel):
    from_address: str = Field(max_length=200,pattern=r"^[^\s,;<>@]+@[^\s,;<>@]+\.[^\s,;<>@]+$")
    api_key: str = Field(min_length=1,max_length=512,pattern=r"^\S+$")
    enabled: bool = False


class ConnectorsListResponse(BaseModel):
    """Response for GET /connectors."""

    workspace_id: str
    sandbox_readonly: bool = False
    actions_dry_run: bool = False
    outbound_email_live: bool = False
    resend_sender: str | None = None
    resend_enabled: bool = False
    items: list[ConnectorStatusItem]


class GitHubTestResponse(BaseModel):
    """Response for POST /connectors/github/test."""

    ok: bool
    signature_verified: bool
    event_id: str
    status: str
    repo: str


class ConnectorDeleteResponse(BaseModel):
    """Response for DELETE /connectors/{connector_type}."""

    deleted: bool
    connector_type: Literal["github", "gmail", "resend"]
