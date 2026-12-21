"""SQLite persistence layer (WAL mode, outbox leases, FTS5 RAG/feedback, migrations)."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
from abc import ABC, abstractmethod
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from app.models import (
    ALL_INTENTS,
    ALL_STATUSES,
    ActionExecutionRecord,
    ActionExecutionStatus,
    AuditEntry,
    ConnectorType,
    ContextUsedSummary,
    EventResponse,
    EventStatus,
    FeedbackExample,
    IntakeEventRequest,
    KBDocDetail,
    KnowledgeBaseStatusResponse,
    MetricsResponse,
    NotificationStatus,
    PriorInteractionSummary,
    ReindexResponse,
    RetrievedChunk,
    SenderHistorySummary,
    TokenUsage,
    TriageDecision,
    WorkerStatusInfo,
    WorkspaceConnectorRecord,
    WorkspaceRecord,
    compute_event_id,
    to_utc_iso,
    utc_now,
    utc_now_iso,
)

if TYPE_CHECKING:
    from app.config import Settings


class EventNotFoundError(Exception):
    """Raised when an event_id does not exist in storage."""


class InvalidStateTransitionError(Exception):
    """Raised when an HITL or lifecycle transition is invalid for current status."""


_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("attempt_count", "INTEGER NOT NULL DEFAULT 0"),
    ("max_attempts", "INTEGER NOT NULL DEFAULT 3"),
    ("next_retry_at", "TEXT"),
    ("lease_expires_at", "TEXT"),
    ("worker_id", "TEXT"),
    ("dlq_reason", "TEXT"),
    ("prompt_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("completion_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("total_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("estimated_cost_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("model_used", "TEXT"),
    ("context_used_json", "TEXT"),
    ("workspace_id", "TEXT NOT NULL DEFAULT 'default'"),
)

GENERIC_PUBLIC_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "yahoo.co.uk",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "proton.me",
        "protonmail.com",
        "aol.com",
        "mail.com",
        "gmx.com",
        "zoho.com",
        "yandex.com",
    }
)

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_FTS_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "for",
        "from",
        "have",
        "hi",
        "hello",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "near",
        "not",
        "of",
        "on",
        "or",
        "our",
        "please",
        "so",
        "that",
        "the",
        "their",
        "there",
        "they",
        "this",
        "to",
        "us",
        "was",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "you",
        "your",
    }
)


def sanitize_fts5_tokens(query: str, max_tokens: int = 20) -> list[str]:
    """Extract safe alphanumeric FTS5 query tokens, excluding operators and stopwords."""
    seen: set[str] = set()
    tokens: list[str] = []
    for raw in _FTS_TOKEN_RE.findall(query.lower()):
        if len(raw) < 2 or raw in _FTS_STOPWORDS or raw in seen:
            continue
        seen.add(raw)
        tokens.append(raw)
        if len(tokens) >= max_tokens:
            break
    return tokens


def build_safe_fts5_match_expr(tokens: list[str]) -> str:
    """Wrap sanitized tokens in double quotes joined by OR so FTS5 syntax errors cannot happen."""
    if not tokens:
        return ""
    return " OR ".join(f'"{tok}"' for tok in tokens)


class EventRepository(ABC):
    """
    Storage-agnostic repository interface.

    Swap SQLiteEventRepository with a PostgresEventRepository (psycopg/asyncpg)
    without changing FastAPI routes, worker orchestration, RAG, triage logic, or notifiers.
    """

    @abstractmethod
    def init_schema(self) -> None:
        """Create tables, run idempotent migrations, and ensure indexes exist."""

    @abstractmethod
    def health_check(self) -> dict[str, str]:
        """Verify database connectivity and journal mode."""

    @abstractmethod
    def create_workspace(
        self,
        workspace_id: str,
        name: str,
        api_key_hash: str,
        encrypted_llm_config: str | None = None,
    ) -> WorkspaceRecord:
        """Create and persist a tenant workspace record."""

    @abstractmethod
    def get_workspace(self, workspace_id: str) -> WorkspaceRecord | None:
        """Look up a workspace by its workspace_id."""

    @abstractmethod
    def get_workspace_by_api_key_hash(self, api_key_hash: str) -> WorkspaceRecord | None:
        """Look up a workspace by SHA-256 hash of its API key."""

    @abstractmethod
    def update_workspace_llm_config(
        self,
        workspace_id: str,
        encrypted_llm_config: str | None,
    ) -> None:
        """Persist Fernet-encrypted BYOK LLM config for a workspace."""

    @abstractmethod
    def get_workspace_connector(
        self,
        workspace_id: str,
        connector_type: str,
    ) -> WorkspaceConnectorRecord | None:
        """Fetch persisted connector configuration for a workspace."""

    @abstractmethod
    def list_workspace_connectors(
        self,
        workspace_id: str,
    ) -> list[WorkspaceConnectorRecord]:
        """List all persisted connector configurations for a workspace."""

    @abstractmethod
    def upsert_workspace_connector(
        self,
        workspace_id: str,
        connector_type: str,
        enabled: bool,
        config_json: str,
        encrypted_secrets: str,
        last_status: str | None = None,
        last_error: str | None = None,
    ) -> WorkspaceConnectorRecord:
        """Create or update a workspace connector configuration cleanly."""

    @abstractmethod
    def update_connector_sync_state(
        self,
        workspace_id: str,
        connector_type: str,
        last_status: str,
        last_error: str = "",
        last_sync_at: str | None = None,
    ) -> None:
        """Update connector runtime sync status/timestamp without altering config or secrets."""

    @abstractmethod
    def delete_workspace_connector(
        self,
        workspace_id: str,
        connector_type: str,
    ) -> bool:
        """Delete a workspace connector record. Returns True if a row was deleted."""

    @abstractmethod
    def list_enabled_connectors(
        self,
        connector_type: str,
    ) -> list[WorkspaceConnectorRecord]:
        """List all enabled connectors of a given type across workspaces."""

    @abstractmethod
    def claim_or_get_event(
        self,
        intake: IntakeEventRequest,
        force_reprocess: bool = False,
        initial_status: Literal["queued", "processing"] = "processing",
        max_attempts: int = 3,
        workspace_id: str = "default",
    ) -> tuple[EventResponse, bool]:
        """Atomically claim a new event for intake or return the existing row."""

    @abstractmethod
    def claim_next_queued_job(
        self,
        worker_id: str,
        lease_seconds: float,
    ) -> tuple[EventResponse | None, bool]:
        """Atomically acquire a lease on the next eligible queued or stale-leased event."""

    @abstractmethod
    def claim_existing_for_replay(
        self,
        event_id: str,
        force_reprocess: bool = False,
        workspace_id: str = "default",
    ) -> tuple[EventResponse | None, bool]:
        """Claim an existing event for retry/replay. Returns (event_or_none, claimed)."""

    @abstractmethod
    def get_event(
        self,
        event_id: str,
        workspace_id: str = "default",
    ) -> EventResponse | None:
        """Fetch a single event by deterministic event_id within a workspace."""

    @abstractmethod
    def list_events(
        self,
        status: str | None = None,
        intent: str | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
        workspace_id: str = "default",
        include_processing: bool = False,
    ) -> tuple[list[EventResponse], int]:
        """Query events with optional filtering and pagination."""

    @abstractmethod
    def get_events_by_statuses(
        self,
        statuses: list[str],
        limit: int = 100,
        workspace_id: str = "default",
    ) -> list[EventResponse]:
        """Fetch events matching any of the given statuses ordered oldest first."""

    @abstractmethod
    def mark_triaged(
        self,
        event_id: str,
        decision: TriageDecision,
        status: EventStatus,
        latency_ms: float,
        provider: str,
        usage: TokenUsage | None = None,
        context_used: ContextUsedSummary | None = None,
    ) -> EventResponse:
        """Persist validated TriageDecision, telemetry, context traceability, and status."""

    @abstractmethod
    def mark_failed(
        self,
        event_id: str,
        error_msg: str,
        latency_ms: float,
        provider: str,
    ) -> EventResponse:
        """Record synchronous triage failure with error message and latency."""

    @abstractmethod
    def schedule_retry(
        self,
        event_id: str,
        attempt_count: int,
        next_retry_at: str,
        error_msg: str,
        latency_ms: float,
        provider: str,
    ) -> EventResponse:
        """Return a leased event to queued with exponential backoff timestamp."""

    @abstractmethod
    def move_to_dlq(
        self,
        event_id: str,
        attempt_count: int,
        dlq_reason: str,
        error_msg: str,
        latency_ms: float,
        provider: str,
    ) -> EventResponse:
        """Move an exhausted or poison-pill event to dead_letter."""

    @abstractmethod
    def requeue_dlq_event(
        self,
        event_id: str,
        actor: str = "api",
        workspace_id: str = "default",
    ) -> EventResponse:
        """Reset a dead_letter event back to queued with attempt_count=0."""

    @abstractmethod
    def requeue_all_dlq(
        self,
        actor: str = "api",
        limit: int = 500,
        workspace_id: str = "default",
    ) -> list[str]:
        """Batch requeue all dead_letter events back to queued."""

    @abstractmethod
    def mark_approved(
        self,
        event_id: str,
        approved_by: str,
        final_reply: str | None,
        notes: str | None,
        workspace_id: str = "default",
    ) -> EventResponse:
        """Transition needs_approval -> approved atomically."""

    @abstractmethod
    def record_notification_result(
        self,
        event_id: str,
        status: NotificationStatus,
        detail: str,
    ) -> EventResponse:
        """Store side-effect notification delivery result after approval."""

    @abstractmethod
    def mark_rejected(
        self,
        event_id: str,
        rejected_by: str,
        reason: str | None,
        workspace_id: str = "default",
    ) -> EventResponse:
        """Transition needs_approval/failed/dead_letter -> rejected atomically."""

    @abstractmethod
    def get_sender_history(
        self,
        sender_email: str | None,
        exclude_event_id: str | None = None,
        limit: int = 3,
        workspace_id: str = "default",
    ) -> SenderHistorySummary:
        """Retrieve prior inquiry history for exact sender email or corporate domain."""

    @abstractmethod
    def record_feedback_example(
        self,
        event_id: str,
        intent: str | None,
        priority: str | None,
        inquiry_excerpt: str,
        ai_draft_reply: str,
        human_final_reply: str,
        feedback_type: Literal["edited_approval", "rejection"],
        reviewer: str,
        review_notes: str | None,
        workspace_id: str = "default",
    ) -> FeedbackExample:
        """Persist a closed-loop learning example from an edited approval or rejection."""

    @abstractmethod
    def list_feedback_examples(
        self,
        feedback_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
        workspace_id: str = "default",
    ) -> tuple[list[FeedbackExample], int]:
        """Return paginated human feedback examples."""

    @abstractmethod
    def search_feedback_examples(
        self,
        query: str,
        top_k: int = 2,
        workspace_id: str = "default",
    ) -> list[FeedbackExample]:
        """Retrieve top-K relevant past human corrections matching query text."""

    @abstractmethod
    def claim_or_get_action_execution(
        self,
        execution_key: str,
        event_id: str,
        action_type: str,
        force: bool = False,
        workspace_id: str = "default",
    ) -> tuple[ActionExecutionRecord | None, bool]:
        """Atomically check or reserve an idempotent outbound action execution key."""

    @abstractmethod
    def complete_action_execution(
        self,
        execution_key: str,
        event_id: str,
        action_type: str,
        status: ActionExecutionStatus,
        external_ref: str | None = None,
        error_msg: str | None = None,
    ) -> ActionExecutionRecord:
        """Persist final outbound action execution outcome and append audit log."""

    @abstractmethod
    def list_action_executions(
        self,
        event_id: str,
        workspace_id: str = "default",
    ) -> list[ActionExecutionRecord]:
        """Return executed/dry_run/failed outbound actions for an event."""

    @abstractmethod
    def get_audit_log(
        self,
        event_id: str,
        workspace_id: str = "default",
    ) -> list[AuditEntry]:
        """Return chronological audit log entries for an event."""

    @abstractmethod
    def get_metrics(
        self,
        active_triage_provider: str,
        worker_status: WorkerStatusInfo | None = None,
        workspace_id: str = "default",
    ) -> MetricsResponse:
        """Aggregate pipeline observability, queue, DLQ, RAG, and cost telemetry metrics."""

    @property
    @abstractmethod
    def fts_enabled(self) -> bool:
        """Whether full-text search index is enabled in the active backend."""

    @abstractmethod
    def count_kb_chunks(self, workspace_id: str = "default") -> int:
        """Count indexed knowledge-base chunks for workspace_id."""

    @abstractmethod
    def sync_kb_chunks(
        self,
        workspace_id: str,
        desired_rows: list[tuple[str, str, str, str]],
        source_files: list[str],
    ) -> ReindexResponse:
        """Idempotently sync knowledge-base chunks for workspace_id."""

    @abstractmethod
    def retrieve_kb_chunks(
        self,
        query: str,
        top_k: int = 3,
        workspace_id: str = "default",
        candidate_multiplier: int = 1,
    ) -> list[RetrievedChunk]:
        """Search and rank top-K knowledge-base chunks for workspace_id."""

    @abstractmethod
    def get_kb_status(
        self,
        preview_limit: int = 50,
        workspace_id: str = "default",
    ) -> KnowledgeBaseStatusResponse:
        """Return knowledge-base chunk count, source filenames, and preview chunks."""

    @abstractmethod
    def is_kb_db_managed(self, workspace_id: str = "default") -> bool:
        """Return True once workspace KB docs have been modified via DB-backed CRUD."""

    @abstractmethod
    def list_kb_docs(self, workspace_id: str = "default") -> list[KBDocDetail]:
        """List persisted Markdown KB documents for workspace_id."""

    @abstractmethod
    def get_kb_doc(self, filename: str, workspace_id: str = "default") -> KBDocDetail | None:
        """Return a single persisted Markdown KB document for workspace_id."""

    @abstractmethod
    def upsert_kb_doc(
        self,
        filename: str,
        content: str,
        workspace_id: str = "default",
        updated_at: str | None = None,
        mark_db_managed: bool = True,
    ) -> KBDocDetail:
        """Create or update a persisted Markdown KB document for workspace_id."""

    @abstractmethod
    def delete_kb_doc(
        self,
        filename: str,
        workspace_id: str = "default",
        mark_db_managed: bool = True,
    ) -> bool:
        """Delete a persisted Markdown KB document for workspace_id."""

    @abstractmethod
    def close(self) -> None:
        """Close underlying database connections cleanly."""


class SQLiteEventRepository(EventRepository):
    """Thread-safe SQLite repository configured with WAL mode, FTS5, and safe migrations."""

    def __init__(self, db_path: str = "data/triagepulse.db") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self.fts5_enabled = False
        self._configure_pragmas()
        self.init_schema()

    def _configure_pragmas(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA temp_store=MEMORY;")
            self._conn.execute("PRAGMA cache_size=-16000;")

    def _migrate_schema_locked(self) -> None:
        """Idempotently add Sprint 1 & Sprint 2 columns to legacy SQLite databases."""
        cols_info = self._conn.execute("PRAGMA table_info(events);").fetchall()
        existing_cols = {str(row["name"]) for row in cols_info}
        for col_name, col_def in _MIGRATION_COLUMNS:
            if col_name not in existing_cols:
                self._conn.execute(f"ALTER TABLE events ADD COLUMN {col_name} {col_def};")

        for tbl in ("kb_chunks", "feedback_examples", "action_executions"):
            tbl_exists = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (tbl,),
            ).fetchone()
            if tbl_exists:
                t_cols = {
                    str(r["name"])
                    for r in self._conn.execute(f"PRAGMA table_info({tbl});").fetchall()
                }
                if "workspace_id" not in t_cols:
                    self._conn.execute(
                        f"ALTER TABLE {tbl} ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default';"
                    )
        # Drop legacy non-tenant KB unique index if upgrading from single-tenant DB.
        self._conn.execute("DROP INDEX IF EXISTS idx_kb_file_section_hash;")

        ws_tbl = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspaces';"
        ).fetchone()
        if ws_tbl:
            ws_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(workspaces);").fetchall()
            }
            if "kb_db_managed" not in ws_cols:
                self._conn.execute(
                    "ALTER TABLE workspaces ADD COLUMN kb_db_managed INTEGER NOT NULL DEFAULT 0;"
                )

    def init_schema(self) -> None:
        now = utc_now_iso()
        with self._lock:
            with self._conn:
                self._conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS workspaces (
                        workspace_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        api_key_hash TEXT NOT NULL,
                        encrypted_llm_config TEXT,
                        kb_db_managed INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_workspaces_api_key_hash
                        ON workspaces(api_key_hash)
                        WHERE api_key_hash != '';

                    CREATE TABLE IF NOT EXISTS events (
                        event_id TEXT PRIMARY KEY,
                        workspace_id TEXT NOT NULL DEFAULT 'default',
                        source TEXT NOT NULL,
                        external_id TEXT,
                        sender_name TEXT,
                        sender_email TEXT,
                        subject TEXT,
                        body TEXT NOT NULL,
                        normalized_body TEXT NOT NULL,
                        raw_metadata_json TEXT NOT NULL DEFAULT '{}',

                        status TEXT NOT NULL,
                        intent TEXT,
                        priority TEXT,
                        confidence REAL,
                        triage_decision_json TEXT,
                        final_reply TEXT,
                        triage_provider TEXT,

                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        max_attempts INTEGER NOT NULL DEFAULT 3,
                        next_retry_at TEXT,
                        lease_expires_at TEXT,
                        worker_id TEXT,
                        dlq_reason TEXT,

                        prompt_tokens INTEGER NOT NULL DEFAULT 0,
                        completion_tokens INTEGER NOT NULL DEFAULT 0,
                        total_tokens INTEGER NOT NULL DEFAULT 0,
                        estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                        model_used TEXT,
                        context_used_json TEXT,

                        latency_ms REAL,
                        error_msg TEXT,
                        duplicate_count INTEGER NOT NULL DEFAULT 0,
                        reprocess_count INTEGER NOT NULL DEFAULT 0,

                        approved_by TEXT,
                        approved_at TEXT,
                        rejected_by TEXT,
                        rejected_at TEXT,
                        review_notes TEXT,

                        notification_status TEXT NOT NULL DEFAULT 'not_sent',
                        notification_detail TEXT,

                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                self._migrate_schema_locked()
                self._conn.executescript(
                    """
                    CREATE INDEX IF NOT EXISTS idx_events_status ON events(status);
                    CREATE INDEX IF NOT EXISTS idx_events_ws_status
                        ON events(workspace_id, status, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_events_intent ON events(intent);
                    CREATE INDEX IF NOT EXISTS idx_events_created_at ON events(created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_events_sender_email
                        ON events(LOWER(sender_email)) WHERE sender_email IS NOT NULL;
                    CREATE INDEX IF NOT EXISTS idx_events_latency
                        ON events(latency_ms) WHERE latency_ms IS NOT NULL;
                    CREATE INDEX IF NOT EXISTS idx_events_queued_retry
                        ON events(next_retry_at, created_at ASC)
                        WHERE status = 'queued';
                    CREATE INDEX IF NOT EXISTS idx_events_processing_lease
                        ON events(lease_expires_at)
                        WHERE status = 'processing';
                    CREATE INDEX IF NOT EXISTS idx_events_dead_letter
                        ON events(updated_at DESC)
                        WHERE status = 'dead_letter';

                    CREATE TABLE IF NOT EXISTS event_audit_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_id TEXT NOT NULL,
                        action TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        details_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (event_id) REFERENCES events(event_id) ON DELETE CASCADE
                    );

                    CREATE INDEX IF NOT EXISTS idx_audit_event_created
                        ON event_audit_log(event_id, created_at ASC, id ASC);

                    CREATE TABLE IF NOT EXISTS kb_chunks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        workspace_id TEXT NOT NULL DEFAULT 'default',
                        source_file TEXT NOT NULL,
                        section_title TEXT NOT NULL,
                        content TEXT NOT NULL,
                        content_hash TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_kb_source ON kb_chunks(source_file);
                    CREATE INDEX IF NOT EXISTS idx_kb_ws_source ON kb_chunks(workspace_id, source_file);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_kb_ws_file_section_hash
                        ON kb_chunks(workspace_id, source_file, section_title, content_hash);

                    CREATE TABLE IF NOT EXISTS kb_docs (
                        workspace_id TEXT NOT NULL DEFAULT 'default',
                        filename TEXT NOT NULL,
                        content TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (workspace_id, filename)
                    );
                    CREATE INDEX IF NOT EXISTS idx_kb_docs_ws_file
                        ON kb_docs(workspace_id, filename);

                    CREATE TABLE IF NOT EXISTS feedback_examples (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        workspace_id TEXT NOT NULL DEFAULT 'default',
                        event_id TEXT NOT NULL,
                        intent TEXT,
                        priority TEXT,
                        inquiry_excerpt TEXT NOT NULL,
                        ai_draft_reply TEXT NOT NULL,
                        human_final_reply TEXT NOT NULL,
                        feedback_type TEXT NOT NULL,
                        reviewer TEXT NOT NULL,
                        review_notes TEXT,
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (event_id) REFERENCES events(event_id) ON DELETE CASCADE
                    );

                    CREATE INDEX IF NOT EXISTS idx_feedback_created
                        ON feedback_examples(created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_feedback_ws_created
                        ON feedback_examples(workspace_id, created_at DESC);

                    CREATE TABLE IF NOT EXISTS action_executions (
                        execution_key TEXT PRIMARY KEY,
                        workspace_id TEXT NOT NULL DEFAULT 'default',
                        event_id TEXT NOT NULL,
                        action_type TEXT NOT NULL,
                        status TEXT NOT NULL,
                        external_ref TEXT,
                        error_msg TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        FOREIGN KEY (event_id) REFERENCES events(event_id) ON DELETE CASCADE
                    );

                    CREATE INDEX IF NOT EXISTS idx_action_exec_event
                        ON action_executions(event_id, created_at ASC);
                    CREATE INDEX IF NOT EXISTS idx_action_exec_ws_event
                        ON action_executions(workspace_id, event_id, created_at ASC);

                    CREATE TABLE IF NOT EXISTS workspace_connectors (
                        workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
                        connector_type TEXT NOT NULL,
                        enabled INTEGER NOT NULL DEFAULT 0,
                        config_json TEXT NOT NULL DEFAULT '{}',
                        encrypted_secrets TEXT NOT NULL DEFAULT '',
                        last_sync_at TEXT,
                        last_status TEXT NOT NULL DEFAULT 'unconfigured',
                        last_error TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (workspace_id, connector_type)
                    );
                    CREATE INDEX IF NOT EXISTS idx_workspace_connectors_type_enabled
                        ON workspace_connectors(connector_type, enabled);
                    """
                )
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO workspaces (
                        workspace_id, name, api_key_hash, encrypted_llm_config, created_at
                    )
                    VALUES ('default', 'Default Workspace', '', NULL, ?)
                    """,
                    (now,),
                )

                try:
                    self._conn.executescript(
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS kb_chunks_fts USING fts5(
                            source_file,
                            section_title,
                            content
                        );
                        CREATE VIRTUAL TABLE IF NOT EXISTS feedback_examples_fts USING fts5(
                            intent,
                            inquiry_excerpt,
                            human_final_reply,
                            review_notes
                        );
                        """
                    )
                    self.fts5_enabled = True
                except sqlite3.OperationalError:
                    self.fts5_enabled = False

    def health_check(self) -> dict[str, str]:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            journal_mode = str(row[0]) if row else "unknown"
            self._conn.execute("SELECT 1;").fetchone()
        return {
            "status": "ok",
            "backend": "sqlite",
            "journal_mode": journal_mode,
            "fts5": "enabled" if self.fts5_enabled else "fallback",
        }

    def _append_audit_locked(
        self,
        event_id: str,
        action: str,
        actor: str,
        details: dict[str, Any] | None = None,
        timestamp: str | None = None,
    ) -> None:
        ts = timestamp or utc_now_iso()
        self._conn.execute(
            """
            INSERT INTO event_audit_log (event_id, action, actor, details_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                event_id,
                action,
                actor,
                json.dumps(details or {}, ensure_ascii=False),
                ts,
            ),
        )

    @staticmethod
    def _row_to_workspace(row: sqlite3.Row) -> WorkspaceRecord:
        return WorkspaceRecord(
            workspace_id=str(row["workspace_id"]),
            name=str(row["name"]),
            api_key_hash=str(row["api_key_hash"]),
            encrypted_llm_config=row["encrypted_llm_config"],
            created_at=str(row["created_at"]),
        )

    def create_workspace(
        self,
        workspace_id: str,
        name: str,
        api_key_hash: str,
        encrypted_llm_config: str | None = None,
    ) -> WorkspaceRecord:
        now = utc_now_iso()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO workspaces (
                        workspace_id, name, api_key_hash, encrypted_llm_config, created_at
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (workspace_id, name, api_key_hash, encrypted_llm_config, now),
                )
                row = self._conn.execute(
                    "SELECT * FROM workspaces WHERE workspace_id = ?",
                    (workspace_id,),
                ).fetchone()
                assert row is not None
                return self._row_to_workspace(row)

    def get_workspace(self, workspace_id: str) -> WorkspaceRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM workspaces WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            return self._row_to_workspace(row) if row else None

    def get_workspace_by_api_key_hash(self, api_key_hash: str) -> WorkspaceRecord | None:
        if not api_key_hash:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM workspaces WHERE api_key_hash = ?",
                (api_key_hash,),
            ).fetchone()
            return self._row_to_workspace(row) if row else None

    def update_workspace_llm_config(
        self,
        workspace_id: str,
        encrypted_llm_config: str | None,
    ) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE workspaces
                    SET encrypted_llm_config = ?
                    WHERE workspace_id = ?
                    """,
                    (encrypted_llm_config, workspace_id),
                )

    @staticmethod
    def _row_to_workspace_connector(row: sqlite3.Row) -> WorkspaceConnectorRecord:
        raw_type = str(row["connector_type"])
        connector_type: ConnectorType = (
            raw_type if raw_type in {"github", "gmail", "forms"} else "forms"  # type: ignore[assignment]
        )
        return WorkspaceConnectorRecord(
            workspace_id=str(row["workspace_id"]),
            connector_type=connector_type,
            enabled=bool(row["enabled"]),
            config_json=str(row["config_json"] or "{}"),
            encrypted_secrets=str(row["encrypted_secrets"] or ""),
            last_sync_at=row["last_sync_at"],
            last_status=str(row["last_status"] or "unconfigured"),
            last_error=str(row["last_error"] or ""),
            updated_at=str(row["updated_at"]),
        )

    def get_workspace_connector(
        self,
        workspace_id: str,
        connector_type: str,
    ) -> WorkspaceConnectorRecord | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM workspace_connectors
                WHERE workspace_id = ? AND connector_type = ?
                """,
                (workspace_id, connector_type),
            ).fetchone()
            return self._row_to_workspace_connector(row) if row else None

    def list_workspace_connectors(
        self,
        workspace_id: str,
    ) -> list[WorkspaceConnectorRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM workspace_connectors
                WHERE workspace_id = ?
                ORDER BY connector_type ASC
                """,
                (workspace_id,),
            ).fetchall()
            return [self._row_to_workspace_connector(r) for r in rows]

    def upsert_workspace_connector(
        self,
        workspace_id: str,
        connector_type: str,
        enabled: bool,
        config_json: str,
        encrypted_secrets: str,
        last_status: str | None = None,
        last_error: str | None = None,
    ) -> WorkspaceConnectorRecord:
        now = utc_now_iso()
        insert_status = last_status if last_status is not None else "unconfigured"
        insert_error = last_error if last_error is not None else ""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO workspace_connectors (
                        workspace_id, connector_type, enabled, config_json,
                        encrypted_secrets, last_sync_at, last_status, last_error, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)
                    ON CONFLICT(workspace_id, connector_type) DO UPDATE SET
                        enabled = excluded.enabled,
                        config_json = excluded.config_json,
                        encrypted_secrets = excluded.encrypted_secrets,
                        last_status = COALESCE(?, workspace_connectors.last_status),
                        last_error = COALESCE(?, workspace_connectors.last_error),
                        updated_at = excluded.updated_at
                    """,
                    (
                        workspace_id,
                        connector_type,
                        1 if enabled else 0,
                        config_json,
                        encrypted_secrets,
                        insert_status,
                        insert_error,
                        now,
                        last_status,
                        last_error,
                    ),
                )
                row = self._conn.execute(
                    """
                    SELECT * FROM workspace_connectors
                    WHERE workspace_id = ? AND connector_type = ?
                    """,
                    (workspace_id, connector_type),
                ).fetchone()
                assert row is not None
                return self._row_to_workspace_connector(row)

    def update_connector_sync_state(
        self,
        workspace_id: str,
        connector_type: str,
        last_status: str,
        last_error: str = "",
        last_sync_at: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE workspace_connectors
                    SET last_status = ?,
                        last_error = ?,
                        last_sync_at = COALESCE(?, last_sync_at),
                        updated_at = ?
                    WHERE workspace_id = ? AND connector_type = ?
                    """,
                    (last_status, last_error, last_sync_at, now, workspace_id, connector_type),
                )

    def delete_workspace_connector(
        self,
        workspace_id: str,
        connector_type: str,
    ) -> bool:
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    DELETE FROM workspace_connectors
                    WHERE workspace_id = ? AND connector_type = ?
                    """,
                    (workspace_id, connector_type),
                )
                return cur.rowcount > 0

    def list_enabled_connectors(
        self,
        connector_type: str,
    ) -> list[WorkspaceConnectorRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM workspace_connectors
                WHERE connector_type = ? AND enabled = 1
                ORDER BY updated_at DESC, workspace_id ASC
                """,
                (connector_type,),
            ).fetchall()
            return [self._row_to_workspace_connector(r) for r in rows]

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> EventResponse:
        decision: TriageDecision | None = None
        if row["triage_decision_json"]:
            decision = TriageDecision.model_validate_json(row["triage_decision_json"])
        context_used: ContextUsedSummary | None = None
        if row["context_used_json"]:
            context_used = ContextUsedSummary.model_validate_json(row["context_used_json"])
        metadata = json.loads(row["raw_metadata_json"]) if row["raw_metadata_json"] else {}
        return EventResponse(
            event_id=row["event_id"],
            workspace_id=str(row["workspace_id"] or "default"),
            source=row["source"],
            external_id=row["external_id"],
            sender_name=row["sender_name"],
            sender_email=row["sender_email"],
            subject=row["subject"],
            body=row["body"],
            normalized_body=row["normalized_body"],
            metadata=metadata,
            status=row["status"],
            intent=row["intent"],
            priority=row["priority"],
            confidence=row["confidence"],
            decision=decision,
            final_reply=row["final_reply"],
            triage_provider=row["triage_provider"],
            attempt_count=int(row["attempt_count"] or 0),
            max_attempts=int(row["max_attempts"] or 3),
            next_retry_at=row["next_retry_at"],
            lease_expires_at=row["lease_expires_at"],
            worker_id=row["worker_id"],
            dlq_reason=row["dlq_reason"],
            prompt_tokens=int(row["prompt_tokens"] or 0),
            completion_tokens=int(row["completion_tokens"] or 0),
            total_tokens=int(row["total_tokens"] or 0),
            estimated_cost_usd=float(row["estimated_cost_usd"] or 0.0),
            model_used=row["model_used"],
            latency_ms=row["latency_ms"],
            error_msg=row["error_msg"],
            duplicate_count=int(row["duplicate_count"] or 0),
            reprocess_count=int(row["reprocess_count"] or 0),
            approved_by=row["approved_by"],
            approved_at=row["approved_at"],
            rejected_by=row["rejected_by"],
            rejected_at=row["rejected_at"],
            review_notes=row["review_notes"],
            notification_status=row["notification_status"],
            notification_detail=row["notification_detail"],
            context_used=context_used,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_feedback(row: sqlite3.Row) -> FeedbackExample:
        return FeedbackExample(
            id=int(row["id"]),
            workspace_id=str(row["workspace_id"] or "default"),
            event_id=row["event_id"],
            intent=row["intent"],
            priority=row["priority"],
            inquiry_excerpt=row["inquiry_excerpt"],
            ai_draft_reply=row["ai_draft_reply"],
            human_final_reply=row["human_final_reply"],
            feedback_type=row["feedback_type"],
            reviewer=row["reviewer"],
            review_notes=row["review_notes"],
            created_at=row["created_at"],
        )

    def _get_event_locked(
        self,
        event_id: str,
        workspace_id: str | None = "default",
    ) -> EventResponse | None:
        if workspace_id is None:
            row = self._conn.execute(
                "SELECT * FROM events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM events WHERE event_id = ? AND workspace_id = ?",
                (event_id, workspace_id),
            ).fetchone()
        return self._row_to_event(row) if row else None

    def claim_or_get_event(
        self,
        intake: IntakeEventRequest,
        force_reprocess: bool = False,
        initial_status: Literal["queued", "processing"] = "processing",
        max_attempts: int = 3,
        workspace_id: str = "default",
    ) -> tuple[EventResponse, bool]:
        base_id, normalized_body = compute_event_id(
            intake.source,
            intake.external_id,
            intake.body,
        )
        event_id = (
            base_id
            if workspace_id == "default"
            else hashlib.sha256(f"{workspace_id}\x1f{base_id}".encode("utf-8")).hexdigest()
        )
        now = utc_now_iso()
        metadata_json = json.dumps(intake.metadata or {}, ensure_ascii=False)

        with self._lock:
            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO events (
                        event_id, workspace_id, source, external_id, sender_name, sender_email,
                        subject, body, normalized_body, raw_metadata_json,
                        status, attempt_count, max_attempts,
                        notification_status, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'not_sent', ?, ?)
                    """,
                    (
                        event_id,
                        workspace_id,
                        intake.source.strip(),
                        intake.external_id,
                        intake.sender_name,
                        intake.sender_email,
                        intake.subject,
                        intake.body,
                        normalized_body,
                        metadata_json,
                        initial_status,
                        max_attempts,
                        now,
                        now,
                    ),
                )

                if cursor.rowcount == 1:
                    self._append_audit_locked(
                        event_id,
                        action="event_received",
                        actor=f"webhook:{intake.source.strip().lower()}",
                        details={
                            "external_id": intake.external_id,
                            "initial_status": initial_status,
                            "workspace_id": workspace_id,
                        },
                        timestamp=now,
                    )
                    created = self._get_event_locked(event_id, workspace_id=workspace_id)
                    assert created is not None
                    return created, True

                if not force_reprocess:
                    self._conn.execute(
                        """
                        UPDATE events
                        SET duplicate_count = duplicate_count + 1
                        WHERE event_id = ? AND workspace_id = ?
                        """,
                        (event_id, workspace_id),
                    )
                    self._append_audit_locked(
                        event_id,
                        action="duplicate_skipped",
                        actor=f"webhook:{intake.source.strip().lower()}",
                        details={"external_id": intake.external_id, "workspace_id": workspace_id},
                        timestamp=now,
                    )
                    existing = self._get_event_locked(event_id, workspace_id=workspace_id)
                    assert existing is not None
                    return existing, False

                self._conn.execute(
                    """
                    UPDATE events
                    SET status = ?,
                        attempt_count = 0,
                        max_attempts = ?,
                        next_retry_at = NULL,
                        lease_expires_at = NULL,
                        worker_id = NULL,
                        dlq_reason = NULL,
                        error_msg = NULL,
                        prompt_tokens = 0,
                        completion_tokens = 0,
                        total_tokens = 0,
                        estimated_cost_usd = 0.0,
                        model_used = NULL,
                        context_used_json = NULL,
                        approved_by = NULL,
                        approved_at = NULL,
                        rejected_by = NULL,
                        rejected_at = NULL,
                        review_notes = NULL,
                        final_reply = NULL,
                        notification_status = 'not_sent',
                        notification_detail = NULL,
                        reprocess_count = reprocess_count + 1,
                        updated_at = ?
                    WHERE event_id = ? AND workspace_id = ?
                    """,
                    (initial_status, max_attempts, now, event_id, workspace_id),
                )
                self._append_audit_locked(
                    event_id,
                    action="force_reprocess_started",
                    actor="api",
                    details={"reason": "force_reprocess=true on intake", "initial_status": initial_status},
                    timestamp=now,
                )
                reclaimed = self._get_event_locked(event_id, workspace_id=workspace_id)
                assert reclaimed is not None
                return reclaimed, True

    def claim_next_queued_job(
        self,
        worker_id: str,
        lease_seconds: float,
    ) -> tuple[EventResponse | None, bool]:
        now_dt = utc_now()
        now_iso = to_utc_iso(now_dt)
        lease_expires_iso = to_utc_iso(now_dt + timedelta(seconds=lease_seconds))

        with self._lock:
            with self._conn:
                row = self._conn.execute(
                    """
                    SELECT event_id, status, worker_id, lease_expires_at
                    FROM events
                    WHERE
                        (status = 'queued' AND (next_retry_at IS NULL OR next_retry_at <= ?))
                        OR
                        (status = 'processing' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?)
                    ORDER BY
                        CASE WHEN status = 'processing' THEN 0 ELSE 1 END ASC,
                        COALESCE(next_retry_at, created_at) ASC,
                        created_at ASC,
                        rowid ASC
                    LIMIT 1
                    """,
                    (now_iso, now_iso),
                ).fetchone()

                if row is None:
                    return None, False

                event_id = str(row["event_id"])
                recovered = str(row["status"]) == "processing"

                cursor = self._conn.execute(
                    """
                    UPDATE events
                    SET status = 'processing',
                        worker_id = ?,
                        lease_expires_at = ?,
                        next_retry_at = NULL,
                        updated_at = ?
                    WHERE event_id = ?
                      AND (
                          (status = 'queued' AND (next_retry_at IS NULL OR next_retry_at <= ?))
                          OR
                          (status = 'processing' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?)
                      )
                    """,
                    (worker_id, lease_expires_iso, now_iso, event_id, now_iso, now_iso),
                )
                if cursor.rowcount == 0:
                    return None, False

                if recovered:
                    self._append_audit_locked(
                        event_id,
                        action="lease_recovered",
                        actor=f"worker:{worker_id}",
                        details={
                            "previous_worker_id": row["worker_id"],
                            "expired_lease_at": row["lease_expires_at"],
                            "new_lease_expires_at": lease_expires_iso,
                        },
                        timestamp=now_iso,
                    )
                else:
                    self._append_audit_locked(
                        event_id,
                        action="lease_acquired",
                        actor=f"worker:{worker_id}",
                        details={"lease_expires_at": lease_expires_iso},
                        timestamp=now_iso,
                    )

                claimed = self._get_event_locked(event_id, workspace_id=None)
                return claimed, recovered

    def claim_existing_for_replay(
        self,
        event_id: str,
        force_reprocess: bool = False,
        workspace_id: str = "default",
    ) -> tuple[EventResponse | None, bool]:
        now = utc_now_iso()
        with self._lock:
            existing = self._get_event_locked(event_id, workspace_id=workspace_id)
            if existing is None:
                return None, False

            if existing.status != "failed" and not force_reprocess:
                return existing, False

            with self._conn:
                self._conn.execute(
                    """
                    UPDATE events
                    SET status = 'processing',
                        next_retry_at = NULL,
                        lease_expires_at = NULL,
                        worker_id = NULL,
                        dlq_reason = NULL,
                        error_msg = NULL,
                        approved_by = NULL,
                        approved_at = NULL,
                        rejected_by = NULL,
                        rejected_at = NULL,
                        review_notes = NULL,
                        final_reply = NULL,
                        notification_status = 'not_sent',
                        notification_detail = NULL,
                        reprocess_count = reprocess_count + 1,
                        updated_at = ?
                    WHERE event_id = ? AND workspace_id = ?
                    """,
                    (now, event_id, workspace_id),
                )
                self._append_audit_locked(
                    event_id,
                    action="replay_started",
                    actor="api",
                    details={
                        "previous_status": existing.status,
                        "force_reprocess": force_reprocess,
                    },
                    timestamp=now,
                )
                updated = self._get_event_locked(event_id, workspace_id=workspace_id)
                return updated, True

    def get_event(self, event_id: str, workspace_id: str = "default") -> EventResponse | None:
        with self._lock:
            return self._get_event_locked(event_id, workspace_id=workspace_id)

    def list_events(
        self,
        status: str | None = None,
        intent: str | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
        workspace_id: str = "default",
        include_processing: bool = False,
    ) -> tuple[list[EventResponse], int]:
        clauses: list[str] = ["workspace_id = ?"]
        params: list[Any] = [workspace_id]

        if status:
            if status == "queued" and include_processing:
                clauses.append("status IN ('queued', 'processing')")
            else:
                clauses.append("status = ?")
                params.append(status)
        if intent:
            clauses.append("intent = ?")
            params.append(intent)
        if search:
            cleaned_search = search.strip()
            if cleaned_search:
                escaped = (
                    cleaned_search.replace("\\", "\\\\")
                    .replace("%", "\\%")
                    .replace("_", "\\_")
                )
                like = f"%{escaped}%"
                clauses.append(
                    "(event_id LIKE ? ESCAPE '\\' OR source LIKE ? ESCAPE '\\' "
                    "OR COALESCE(external_id, '') LIKE ? ESCAPE '\\' "
                    "OR COALESCE(sender_name, '') LIKE ? ESCAPE '\\' "
                    "OR COALESCE(sender_email, '') LIKE ? ESCAPE '\\' "
                    "OR COALESCE(subject, '') LIKE ? ESCAPE '\\' "
                    "OR body LIKE ? ESCAPE '\\')"
                )
                params.extend([like] * 7)

        where_sql = f"WHERE {' AND '.join(clauses)}"

        with self._lock:
            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM events {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["cnt"]) if total_row else 0

            rows = self._conn.execute(
                f"""
                SELECT * FROM events
                {where_sql}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

            return [self._row_to_event(r) for r in rows], total

    def get_events_by_statuses(
        self,
        statuses: list[str],
        limit: int = 100,
        workspace_id: str = "default",
    ) -> list[EventResponse]:
        if not statuses:
            return []
        placeholders = ", ".join("?" for _ in statuses)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM events
                WHERE workspace_id = ? AND status IN ({placeholders})
                ORDER BY created_at ASC, rowid ASC
                LIMIT ?
                """,
                [workspace_id, *statuses, limit],
            ).fetchall()
            return [self._row_to_event(r) for r in rows]

    def mark_triaged(
        self,
        event_id: str,
        decision: TriageDecision,
        status: EventStatus,
        latency_ms: float,
        provider: str,
        usage: TokenUsage | None = None,
        context_used: ContextUsedSummary | None = None,
    ) -> EventResponse:
        now = utc_now_iso()
        rounded_latency = round(latency_ms, 2)
        resolved_usage = usage or TokenUsage(model_used=provider)
        context_json = context_used.model_dump_json() if context_used else None
        with self._lock:
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE events
                    SET status = ?,
                        intent = ?,
                        priority = ?,
                        confidence = ?,
                        triage_decision_json = ?,
                        triage_provider = ?,
                        prompt_tokens = ?,
                        completion_tokens = ?,
                        total_tokens = ?,
                        estimated_cost_usd = ?,
                        model_used = ?,
                        context_used_json = ?,
                        latency_ms = ?,
                        error_msg = NULL,
                        dlq_reason = NULL,
                        next_retry_at = NULL,
                        lease_expires_at = NULL,
                        worker_id = NULL,
                        updated_at = ?
                    WHERE event_id = ?
                    """,
                    (
                        status,
                        decision.intent,
                        decision.priority,
                        decision.confidence,
                        decision.model_dump_json(),
                        provider,
                        resolved_usage.prompt_tokens,
                        resolved_usage.completion_tokens,
                        resolved_usage.total_tokens,
                        resolved_usage.estimated_cost_usd,
                        resolved_usage.model_used or provider,
                        context_json,
                        rounded_latency,
                        now,
                        event_id,
                    ),
                )
                if cursor.rowcount == 0:
                    raise EventNotFoundError(f"Event '{event_id}' not found")

                self._append_audit_locked(
                    event_id,
                    action="triage_completed",
                    actor=f"triager:{provider}",
                    details={
                        "status": status,
                        "intent": decision.intent,
                        "priority": decision.priority,
                        "confidence": decision.confidence,
                        "latency_ms": rounded_latency,
                        "requires_human_approval": decision.requires_human_approval,
                        "total_tokens": resolved_usage.total_tokens,
                        "estimated_cost_usd": resolved_usage.estimated_cost_usd,
                        "model_used": resolved_usage.model_used or provider,
                        "kb_citations": context_used.kb_citations if context_used else [],
                        "feedback_example_ids": (
                            context_used.feedback_example_ids if context_used else []
                        ),
                    },
                    timestamp=now,
                )
                updated = self._get_event_locked(event_id, workspace_id=None)
                assert updated is not None
                return updated

    def mark_failed(
        self,
        event_id: str,
        error_msg: str,
        latency_ms: float,
        provider: str,
    ) -> EventResponse:
        now = utc_now_iso()
        rounded_latency = round(latency_ms, 2)
        safe_error = error_msg[:2000]
        with self._lock:
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE events
                    SET status = 'failed',
                        error_msg = ?,
                        triage_provider = ?,
                        latency_ms = ?,
                        lease_expires_at = NULL,
                        worker_id = NULL,
                        updated_at = ?
                    WHERE event_id = ?
                    """,
                    (safe_error, provider, rounded_latency, now, event_id),
                )
                if cursor.rowcount == 0:
                    raise EventNotFoundError(f"Event '{event_id}' not found")

                self._append_audit_locked(
                    event_id,
                    action="triage_failed",
                    actor=f"triager:{provider}",
                    details={"error_msg": safe_error, "latency_ms": rounded_latency},
                    timestamp=now,
                )
                updated = self._get_event_locked(event_id, workspace_id=None)
                assert updated is not None
                return updated

    def schedule_retry(
        self,
        event_id: str,
        attempt_count: int,
        next_retry_at: str,
        error_msg: str,
        latency_ms: float,
        provider: str,
    ) -> EventResponse:
        now = utc_now_iso()
        rounded_latency = round(latency_ms, 2)
        safe_error = error_msg[:2000]
        with self._lock:
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE events
                    SET status = 'queued',
                        attempt_count = ?,
                        next_retry_at = ?,
                        lease_expires_at = NULL,
                        worker_id = NULL,
                        error_msg = ?,
                        triage_provider = ?,
                        latency_ms = ?,
                        updated_at = ?
                    WHERE event_id = ?
                    """,
                    (attempt_count, next_retry_at, safe_error, provider, rounded_latency, now, event_id),
                )
                if cursor.rowcount == 0:
                    raise EventNotFoundError(f"Event '{event_id}' not found")

                self._append_audit_locked(
                    event_id,
                    action="retry_scheduled",
                    actor=f"triager:{provider}",
                    details={
                        "attempt_count": attempt_count,
                        "next_retry_at": next_retry_at,
                        "error_msg": safe_error,
                    },
                    timestamp=now,
                )
                updated = self._get_event_locked(event_id, workspace_id=None)
                assert updated is not None
                return updated

    def move_to_dlq(
        self,
        event_id: str,
        attempt_count: int,
        dlq_reason: str,
        error_msg: str,
        latency_ms: float,
        provider: str,
    ) -> EventResponse:
        now = utc_now_iso()
        rounded_latency = round(latency_ms, 2)
        safe_error = error_msg[:2000]
        safe_reason = dlq_reason[:500]
        with self._lock:
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE events
                    SET status = 'dead_letter',
                        attempt_count = ?,
                        dlq_reason = ?,
                        error_msg = ?,
                        next_retry_at = NULL,
                        lease_expires_at = NULL,
                        worker_id = NULL,
                        triage_provider = ?,
                        latency_ms = ?,
                        updated_at = ?
                    WHERE event_id = ?
                    """,
                    (
                        attempt_count,
                        safe_reason,
                        safe_error,
                        provider,
                        rounded_latency,
                        now,
                        event_id,
                    ),
                )
                if cursor.rowcount == 0:
                    raise EventNotFoundError(f"Event '{event_id}' not found")

                self._append_audit_locked(
                    event_id,
                    action="moved_to_dlq",
                    actor=f"triager:{provider}",
                    details={
                        "attempt_count": attempt_count,
                        "dlq_reason": safe_reason,
                        "error_msg": safe_error,
                    },
                    timestamp=now,
                )
                updated = self._get_event_locked(event_id, workspace_id=None)
                assert updated is not None
                return updated

    def requeue_dlq_event(
        self,
        event_id: str,
        actor: str = "api",
        workspace_id: str = "default",
    ) -> EventResponse:
        now = utc_now_iso()
        with self._lock:
            existing = self._get_event_locked(event_id, workspace_id=workspace_id)
            if existing is None:
                raise EventNotFoundError(f"Event '{event_id}' not found")
            if existing.status != "dead_letter":
                raise InvalidStateTransitionError(
                    f"Cannot requeue event in status '{existing.status}'; expected 'dead_letter'"
                )

            with self._conn:
                self._conn.execute(
                    """
                    UPDATE events
                    SET status = 'queued',
                        attempt_count = 0,
                        dlq_reason = NULL,
                        error_msg = NULL,
                        next_retry_at = NULL,
                        lease_expires_at = NULL,
                        worker_id = NULL,
                        updated_at = ?
                    WHERE event_id = ? AND workspace_id = ? AND status = 'dead_letter'
                    """,
                    (now, event_id, workspace_id),
                )
                self._append_audit_locked(
                    event_id,
                    action="dlq_requeued",
                    actor=actor,
                    details={"previous_attempt_count": existing.attempt_count},
                    timestamp=now,
                )
                updated = self._get_event_locked(event_id, workspace_id=workspace_id)
                assert updated is not None
                return updated

    def requeue_all_dlq(
        self,
        actor: str = "api",
        limit: int = 500,
        workspace_id: str = "default",
    ) -> list[str]:
        now = utc_now_iso()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT event_id, attempt_count
                FROM events
                WHERE workspace_id = ? AND status = 'dead_letter'
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (workspace_id, limit),
            ).fetchall()
            if not rows:
                return []

            event_ids = [str(r["event_id"]) for r in rows]
            placeholders = ", ".join("?" for _ in event_ids)
            with self._conn:
                self._conn.execute(
                    f"""
                    UPDATE events
                    SET status = 'queued',
                        attempt_count = 0,
                        dlq_reason = NULL,
                        error_msg = NULL,
                        next_retry_at = NULL,
                        lease_expires_at = NULL,
                        worker_id = NULL,
                        updated_at = ?
                    WHERE event_id IN ({placeholders})
                      AND workspace_id = ?
                      AND status = 'dead_letter'
                    """,
                    [now, *event_ids, workspace_id],
                )
                for r in rows:
                    self._append_audit_locked(
                        str(r["event_id"]),
                        action="dlq_requeued",
                        actor=actor,
                        details={
                            "previous_attempt_count": int(r["attempt_count"] or 0),
                            "batch": True,
                        },
                        timestamp=now,
                    )
            return event_ids

    def mark_approved(
        self,
        event_id: str,
        approved_by: str,
        final_reply: str | None,
        notes: str | None,
        workspace_id: str = "default",
    ) -> EventResponse:
        now = utc_now_iso()
        with self._lock:
            existing = self._get_event_locked(event_id, workspace_id=workspace_id)
            if existing is None:
                raise EventNotFoundError(f"Event '{event_id}' not found")
            if existing.status != "needs_approval":
                raise InvalidStateTransitionError(
                    f"Cannot approve event in status '{existing.status}'; expected 'needs_approval'"
                )

            original_reply = existing.decision.draft_reply if existing.decision else ""
            resolved_reply = final_reply if final_reply is not None else original_reply
            edited = final_reply is not None and final_reply.strip() != original_reply.strip()

            with self._conn:
                self._conn.execute(
                    """
                    UPDATE events
                    SET status = 'approved',
                        final_reply = ?,
                        approved_by = ?,
                        approved_at = ?,
                        review_notes = ?,
                        updated_at = ?
                    WHERE event_id = ? AND workspace_id = ? AND status = 'needs_approval'
                    """,
                    (resolved_reply, approved_by, now, notes, now, event_id, workspace_id),
                )
                self._append_audit_locked(
                    event_id,
                    action="approved",
                    actor=approved_by,
                    details={"reply_edited": edited, "notes": notes},
                    timestamp=now,
                )
                updated = self._get_event_locked(event_id, workspace_id=workspace_id)
                assert updated is not None
                return updated

    def record_notification_result(
        self,
        event_id: str,
        status: NotificationStatus,
        detail: str,
    ) -> EventResponse:
        now = utc_now_iso()
        with self._lock:
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE events
                    SET notification_status = ?,
                        notification_detail = ?,
                        updated_at = ?
                    WHERE event_id = ?
                    """,
                    (status, detail[:1000], now, event_id),
                )
                if cursor.rowcount == 0:
                    raise EventNotFoundError(f"Event '{event_id}' not found")
                self._append_audit_locked(
                    event_id,
                    action=f"notification_{status}",
                    actor="notifier",
                    details={"detail": detail[:1000]},
                    timestamp=now,
                )
                updated = self._get_event_locked(event_id, workspace_id=None)
                assert updated is not None
                return updated

    def mark_rejected(
        self,
        event_id: str,
        rejected_by: str,
        reason: str | None,
        workspace_id: str = "default",
    ) -> EventResponse:
        now = utc_now_iso()
        with self._lock:
            existing = self._get_event_locked(event_id, workspace_id=workspace_id)
            if existing is None:
                raise EventNotFoundError(f"Event '{event_id}' not found")
            if existing.status not in {"needs_approval", "failed", "dead_letter"}:
                raise InvalidStateTransitionError(
                    f"Cannot reject event in status '{existing.status}'; "
                    "only 'needs_approval', 'failed', or 'dead_letter' events can be rejected"
                )

            with self._conn:
                self._conn.execute(
                    """
                    UPDATE events
                    SET status = 'rejected',
                        rejected_by = ?,
                        rejected_at = ?,
                        review_notes = ?,
                        updated_at = ?
                    WHERE event_id = ? AND workspace_id = ?
                    """,
                    (rejected_by, now, reason, now, event_id, workspace_id),
                )
                self._append_audit_locked(
                    event_id,
                    action="rejected",
                    actor=rejected_by,
                    details={"reason": reason},
                    timestamp=now,
                )
                updated = self._get_event_locked(event_id, workspace_id=workspace_id)
                assert updated is not None
                return updated

    def get_sender_history(
        self,
        sender_email: str | None,
        exclude_event_id: str | None = None,
        limit: int = 3,
        workspace_id: str = "default",
    ) -> SenderHistorySummary:
        if not sender_email or "@" not in sender_email:
            return SenderHistorySummary()

        norm_email = sender_email.strip().lower()
        _, _, raw_domain = norm_email.partition("@")
        domain = raw_domain.strip().lower()
        is_corporate = bool(domain) and domain not in GENERIC_PUBLIC_DOMAINS
        excluded = exclude_event_id or ""

        with self._lock:
            if is_corporate:
                rows = self._conn.execute(
                    """
                    SELECT event_id, status, intent, priority, subject, body,
                           triage_decision_json, sender_email, created_at
                    FROM events
                    WHERE workspace_id = ?
                      AND event_id != ?
                      AND sender_email IS NOT NULL
                      AND (
                          LOWER(sender_email) = ?
                          OR (
                              INSTR(sender_email, '@') > 0
                              AND LOWER(SUBSTR(sender_email, INSTR(sender_email, '@') + 1)) = ?
                          )
                      )
                    ORDER BY created_at DESC, rowid DESC
                    """,
                    (workspace_id, excluded, norm_email, domain),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT event_id, status, intent, priority, subject, body,
                           triage_decision_json, sender_email, created_at
                    FROM events
                    WHERE workspace_id = ?
                      AND event_id != ?
                      AND sender_email IS NOT NULL
                      AND LOWER(sender_email) = ?
                    ORDER BY created_at DESC, rowid DESC
                    """,
                    (workspace_id, excluded, norm_email),
                ).fetchall()

        if not rows:
            return SenderHistorySummary(corporate_domain=domain if is_corporate else None)

        matched_email = any(str(r["sender_email"]).strip().lower() == norm_email for r in rows)
        matched_domain = is_corporate and any(
            str(r["sender_email"]).strip().lower() != norm_email for r in rows
        )
        matched_by: Literal["email", "corporate_domain", "email_and_domain"]
        if matched_email and matched_domain:
            matched_by = "email_and_domain"
        elif matched_domain:
            matched_by = "corporate_domain"
        else:
            matched_by = "email"

        previous_intents: list[str] = []
        seen_intents: set[str] = set()
        recent_interactions: list[PriorInteractionSummary] = []

        for idx, r in enumerate(rows):
            intent_val = r["intent"]
            if intent_val and intent_val not in seen_intents:
                seen_intents.add(str(intent_val))
                previous_intents.append(str(intent_val))

            if idx < limit:
                summary_text = ""
                if r["triage_decision_json"]:
                    try:
                        summary_text = str(json.loads(r["triage_decision_json"]).get("summary") or "")
                    except (ValueError, TypeError):
                        summary_text = ""
                if not summary_text:
                    summary_text = (r["subject"] or r["body"] or "")[:160]
                recent_interactions.append(
                    PriorInteractionSummary(
                        event_id=str(r["event_id"]),
                        status=r["status"],
                        intent=intent_val,
                        priority=r["priority"],
                        summary=summary_text[:240],
                        created_at=str(r["created_at"]),
                    )
                )

        return SenderHistorySummary(
            prior_event_count=len(rows),
            is_repeat_sender=True,
            matched_by=matched_by,
            corporate_domain=domain if is_corporate else None,
            previous_intents=previous_intents,
            last_seen_at=str(rows[0]["created_at"]),
            recent_interactions=recent_interactions,
        )

    def record_feedback_example(
        self,
        event_id: str,
        intent: str | None,
        priority: str | None,
        inquiry_excerpt: str,
        ai_draft_reply: str,
        human_final_reply: str,
        feedback_type: Literal["edited_approval", "rejection"],
        reviewer: str,
        review_notes: str | None,
        workspace_id: str = "default",
    ) -> FeedbackExample:
        now = utc_now_iso()
        excerpt = inquiry_excerpt.strip()[:500]
        with self._lock:
            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT INTO feedback_examples (
                        workspace_id, event_id, intent, priority, inquiry_excerpt,
                        ai_draft_reply, human_final_reply, feedback_type,
                        reviewer, review_notes, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        workspace_id,
                        event_id,
                        intent,
                        priority,
                        excerpt,
                        ai_draft_reply[:4000],
                        human_final_reply[:4000],
                        feedback_type,
                        reviewer[:120],
                        review_notes[:1000] if review_notes else None,
                        now,
                    ),
                )
                row_id = int(cursor.lastrowid)
                if self.fts5_enabled:
                    self._conn.execute(
                        """
                        INSERT INTO feedback_examples_fts (
                            rowid, intent, inquiry_excerpt, human_final_reply, review_notes
                        )
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            row_id,
                            intent or "",
                            excerpt,
                            human_final_reply[:4000],
                            review_notes or "",
                        ),
                    )
                self._append_audit_locked(
                    event_id,
                    action="feedback_captured",
                    actor=reviewer,
                    details={"feedback_id": row_id, "feedback_type": feedback_type},
                    timestamp=now,
                )
                row = self._conn.execute(
                    "SELECT * FROM feedback_examples WHERE id = ?",
                    (row_id,),
                ).fetchone()
                assert row is not None
                return self._row_to_feedback(row)

    def list_feedback_examples(
        self,
        feedback_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
        workspace_id: str = "default",
    ) -> tuple[list[FeedbackExample], int]:
        clauses = ["workspace_id = ?"]
        params: list[Any] = [workspace_id]
        if feedback_type:
            clauses.append("feedback_type = ?")
            params.append(feedback_type)
        where_sql = f"WHERE {' AND '.join(clauses)}"
        with self._lock:
            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM feedback_examples {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["cnt"]) if total_row else 0
            rows = self._conn.execute(
                f"""
                SELECT * FROM feedback_examples
                {where_sql}
                ORDER BY created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            return [self._row_to_feedback(r) for r in rows], total

    def search_feedback_examples(
        self,
        query: str,
        top_k: int = 2,
        workspace_id: str = "default",
    ) -> list[FeedbackExample]:
        if top_k <= 0:
            return []
        tokens = sanitize_fts5_tokens(query)
        if not tokens:
            return []

        with self._lock:
            if self.fts5_enabled:
                match_expr = build_safe_fts5_match_expr(tokens)
                rows = self._conn.execute(
                    """
                    SELECT f.*
                    FROM feedback_examples_fts fts
                    JOIN feedback_examples f ON f.id = fts.rowid
                    WHERE feedback_examples_fts MATCH ? AND f.workspace_id = ?
                    ORDER BY bm25(feedback_examples_fts) ASC, f.created_at DESC
                    LIMIT ?
                    """,
                    (match_expr, workspace_id, top_k),
                ).fetchall()
                return [self._row_to_feedback(r) for r in rows]

            # Fallback token-overlap ranking if FTS5 is unavailable
            all_rows = self._conn.execute(
                """
                SELECT * FROM feedback_examples
                WHERE workspace_id = ?
                ORDER BY created_at DESC
                LIMIT 200
                """,
                (workspace_id,),
            ).fetchall()
            scored: list[tuple[int, sqlite3.Row]] = []
            for r in all_rows:
                haystack = (
                    f"{r['inquiry_excerpt']} {r['human_final_reply']} {r['review_notes'] or ''}"
                ).lower()
                hits = sum(1 for tok in tokens if tok in haystack)
                if hits > 0:
                    scored.append((hits, r))
            scored.sort(key=lambda item: item[0], reverse=True)
            return [self._row_to_feedback(r) for _, r in scored[:top_k]]

    @staticmethod
    def _row_to_action_execution(row: sqlite3.Row) -> ActionExecutionRecord:
        return ActionExecutionRecord(
            execution_key=str(row["execution_key"]),
            workspace_id=str(row["workspace_id"] or "default"),
            event_id=str(row["event_id"]),
            action_type=str(row["action_type"]),
            status=row["status"],
            external_ref=row["external_ref"],
            error_msg=row["error_msg"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def claim_or_get_action_execution(
        self,
        execution_key: str,
        event_id: str,
        action_type: str,
        force: bool = False,
        workspace_id: str = "default",
    ) -> tuple[ActionExecutionRecord | None, bool]:
        now = utc_now_iso()
        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    "SELECT * FROM action_executions WHERE execution_key = ?",
                    (execution_key,),
                ).fetchone()
                if existing is not None:
                    cur_status = str(existing["status"])
                    if cur_status in {"executed", "dry_run"} and not force:
                        self._append_audit_locked(
                            event_id,
                            action="action_skipped_idempotent",
                            actor="executor",
                            details={
                                "execution_key": execution_key,
                                "action_type": action_type,
                                "existing_status": cur_status,
                                "external_ref": existing["external_ref"],
                            },
                            timestamp=now,
                        )
                        return self._row_to_action_execution(existing), False
                    if cur_status == "in_progress" and not force:
                        return None, False
                    self._conn.execute(
                        """
                        UPDATE action_executions
                        SET status = 'in_progress', error_msg = NULL, updated_at = ?
                        WHERE execution_key = ?
                        """,
                        (now, execution_key),
                    )
                    return None, True

                self._conn.execute(
                    """
                    INSERT INTO action_executions (
                        execution_key, workspace_id, event_id, action_type, status,
                        external_ref, error_msg, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, 'in_progress', NULL, NULL, ?, ?)
                    """,
                    (execution_key, workspace_id, event_id, action_type, now, now),
                )
                return None, True

    def complete_action_execution(
        self,
        execution_key: str,
        event_id: str,
        action_type: str,
        status: ActionExecutionStatus,
        external_ref: str | None = None,
        error_msg: str | None = None,
    ) -> ActionExecutionRecord:
        now = utc_now_iso()
        safe_err = error_msg[:1500] if error_msg else None
        safe_ref = external_ref[:500] if external_ref else None
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE action_executions
                    SET status = ?, external_ref = ?, error_msg = ?, updated_at = ?
                    WHERE execution_key = ?
                    """,
                    (status, safe_ref, safe_err, now, execution_key),
                )
                self._append_audit_locked(
                    event_id,
                    action=f"action_{status}",
                    actor=f"executor:{action_type}",
                    details={
                        "execution_key": execution_key,
                        "external_ref": safe_ref,
                        "error_msg": safe_err,
                    },
                    timestamp=now,
                )
                row = self._conn.execute(
                    "SELECT * FROM action_executions WHERE execution_key = ?",
                    (execution_key,),
                ).fetchone()
                assert row is not None
                return self._row_to_action_execution(row)

    def list_action_executions(
        self,
        event_id: str,
        workspace_id: str = "default",
    ) -> list[ActionExecutionRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM action_executions
                WHERE event_id = ?
                  AND workspace_id = ?
                  AND status IN ('executed', 'dry_run', 'failed')
                ORDER BY created_at ASC, rowid ASC
                """,
                (event_id, workspace_id),
            ).fetchall()
            return [self._row_to_action_execution(r) for r in rows]

    def get_audit_log(
        self,
        event_id: str,
        workspace_id: str = "default",
    ) -> list[AuditEntry]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT a.id, a.event_id, a.action, a.actor, a.details_json, a.created_at
                FROM event_audit_log a
                JOIN events e ON e.event_id = a.event_id
                WHERE a.event_id = ? AND e.workspace_id = ?
                ORDER BY a.created_at ASC, a.id ASC
                """,
                (event_id, workspace_id),
            ).fetchall()
            return [
                AuditEntry(
                    id=int(r["id"]),
                    event_id=r["event_id"],
                    action=r["action"],
                    actor=r["actor"],
                    details=json.loads(r["details_json"]) if r["details_json"] else {},
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def get_metrics(
        self,
        active_triage_provider: str,
        worker_status: WorkerStatusInfo | None = None,
        workspace_id: str = "default",
    ) -> MetricsResponse:
        with self._lock:
            agg = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total_events,
                    COALESCE(SUM(duplicate_count), 0) AS duplicate_skip_count,
                    COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                    COUNT(latency_ms) AS latency_count,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost_usd,
                    SUM(
                        CASE
                            WHEN context_used_json IS NOT NULL
                             AND json_extract(context_used_json, '$.sender_history.is_repeat_sender') = 1
                            THEN 1
                            ELSE 0
                        END
                    ) AS repeat_sender_events_count
                FROM events
                WHERE workspace_id = ?
                """,
                (workspace_id,),
            ).fetchone()

            total_events = int(agg["total_events"]) if agg else 0
            duplicate_skip_count = int(agg["duplicate_skip_count"]) if agg else 0
            avg_latency_ms = round(float(agg["avg_latency_ms"] or 0.0), 2) if agg else 0.0
            latency_count = int(agg["latency_count"]) if agg else 0
            total_tokens = int(agg["total_tokens"]) if agg else 0
            total_cost_usd = round(float(agg["total_cost_usd"] or 0.0), 8) if agg else 0.0
            repeat_sender_events_count = (
                int(agg["repeat_sender_events_count"] or 0) if agg else 0
            )

            kb_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM kb_chunks WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            kb_chunk_count = int(kb_row["cnt"]) if kb_row else 0

            fb_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM feedback_examples WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            feedback_examples_count = int(fb_row["cnt"]) if fb_row else 0

            by_status: dict[str, int] = {status: 0 for status in ALL_STATUSES}
            for row in self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM events WHERE workspace_id = ? GROUP BY status",
                (workspace_id,),
            ).fetchall():
                by_status[str(row["status"])] = int(row["cnt"])

            by_intent: dict[str, int] = {intent: 0 for intent in ALL_INTENTS}
            for row in self._conn.execute(
                "SELECT COALESCE(intent, 'unclassified') AS intent_key, COUNT(*) AS cnt "
                "FROM events WHERE workspace_id = ? GROUP BY intent_key",
                (workspace_id,),
            ).fetchall():
                key = str(row["intent_key"])
                by_intent[key] = int(row["cnt"])

            p95_latency_ms = 0.0
            if latency_count > 0:
                p95_offset = max(0, math.ceil(0.95 * latency_count) - 1)
                p95_row = self._conn.execute(
                    """
                    SELECT latency_ms
                    FROM events
                    WHERE workspace_id = ? AND latency_ms IS NOT NULL
                    ORDER BY latency_ms ASC
                    LIMIT 1 OFFSET ?
                    """,
                    (workspace_id, p95_offset),
                ).fetchone()
                if p95_row is not None:
                    p95_latency_ms = round(float(p95_row["latency_ms"]), 2)

            failure_count = by_status.get("failed", 0)
            failure_rate = round(failure_count / total_events, 4) if total_events > 0 else 0.0
            avg_cost_per_event_usd = (
                round(total_cost_usd / total_events, 8) if total_events > 0 else 0.0
            )
            resolved_worker = worker_status or WorkerStatusInfo(
                status="stopped",
                concurrency=0,
                poll_interval_ms=250,
            )

            return MetricsResponse(
                total_events=total_events,
                total_deliveries_received=total_events + duplicate_skip_count,
                duplicate_skip_count=duplicate_skip_count,
                failure_count=failure_count,
                failure_rate=failure_rate,
                avg_latency_ms=avg_latency_ms,
                p95_latency_ms=p95_latency_ms,
                approval_queue_count=by_status.get("needs_approval", 0),
                queue_depth=by_status.get("queued", 0),
                processing_count=by_status.get("processing", 0),
                queued_or_processing=by_status.get("queued", 0) + by_status.get("processing", 0),
                dlq_count=by_status.get("dead_letter", 0),
                total_tokens=total_tokens,
                total_cost_usd=total_cost_usd,
                avg_cost_per_event_usd=avg_cost_per_event_usd,
                kb_chunk_count=kb_chunk_count,
                feedback_examples_count=feedback_examples_count,
                repeat_sender_events_count=repeat_sender_events_count,
                worker_status=resolved_worker,
                by_status=by_status,
                by_intent=by_intent,
                active_triage_provider=active_triage_provider,
            )

    @property
    def fts_enabled(self) -> bool:
        return self.fts5_enabled

    def count_kb_chunks(self, workspace_id: str = "default") -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM kb_chunks WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def _delete_kb_chunk_locked(self, row_id: int) -> None:
        self._conn.execute("DELETE FROM kb_chunks WHERE id = ?", (row_id,))
        if self.fts5_enabled:
            self._conn.execute("DELETE FROM kb_chunks_fts WHERE rowid = ?", (row_id,))

    def sync_kb_chunks(
        self,
        workspace_id: str,
        desired_rows: list[tuple[str, str, str, str]],
        source_files: list[str],
    ) -> ReindexResponse:
        now = utc_now_iso()
        added = 0
        updated = 0
        removed = 0
        unchanged = 0

        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    """
                    SELECT id, source_file, section_title, content_hash
                    FROM kb_chunks
                    WHERE workspace_id = ?
                    """,
                    (workspace_id,),
                ).fetchall()
                existing_by_key: dict[tuple[str, str], tuple[int, str]] = {}
                duplicates_to_delete: list[int] = []

                for r in existing:
                    key = (str(r["source_file"]), str(r["section_title"]))
                    row_id = int(r["id"])
                    if key in existing_by_key:
                        duplicates_to_delete.append(row_id)
                    else:
                        existing_by_key[key] = (row_id, str(r["content_hash"]))

                for dup_id in duplicates_to_delete:
                    self._delete_kb_chunk_locked(dup_id)
                    removed += 1

                desired_keys: set[tuple[str, str]] = set()
                for src, sec, content, content_hash in desired_rows:
                    key = (src, sec)
                    desired_keys.add(key)
                    if key in existing_by_key:
                        row_id, old_hash = existing_by_key[key]
                        if old_hash == content_hash:
                            unchanged += 1
                            continue
                        self._conn.execute(
                            """
                            UPDATE kb_chunks
                            SET content = ?, content_hash = ?, updated_at = ?
                            WHERE id = ? AND workspace_id = ?
                            """,
                            (content, content_hash, now, row_id, workspace_id),
                        )
                        if self.fts5_enabled:
                            self._conn.execute(
                                "DELETE FROM kb_chunks_fts WHERE rowid = ?",
                                (row_id,),
                            )
                            self._conn.execute(
                                """
                                INSERT INTO kb_chunks_fts (rowid, source_file, section_title, content)
                                VALUES (?, ?, ?, ?)
                                """,
                                (row_id, src, sec, content),
                            )
                        updated += 1
                    else:
                        cursor = self._conn.execute(
                            """
                            INSERT INTO kb_chunks (
                                workspace_id, source_file, section_title, content,
                                content_hash, created_at, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (workspace_id, src, sec, content, content_hash, now, now),
                        )
                        new_id = int(cursor.lastrowid)
                        if self.fts5_enabled:
                            self._conn.execute(
                                """
                                INSERT INTO kb_chunks_fts (rowid, source_file, section_title, content)
                                VALUES (?, ?, ?, ?)
                                """,
                                (new_id, src, sec, content),
                            )
                        added += 1

                for key, (row_id, _) in existing_by_key.items():
                    if key not in desired_keys:
                        self._delete_kb_chunk_locked(row_id)
                        removed += 1

                total_row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM kb_chunks WHERE workspace_id = ?",
                    (workspace_id,),
                ).fetchone()
                total_chunks = int(total_row["cnt"]) if total_row else 0

        return ReindexResponse(
            added=added,
            updated=updated,
            removed=removed,
            unchanged=unchanged,
            total_chunks=total_chunks,
            source_files=source_files,
        )

    def retrieve_kb_chunks(
        self,
        query: str,
        top_k: int = 3,
        workspace_id: str = "default",
        candidate_multiplier: int = 1,
    ) -> list[RetrievedChunk]:
        if top_k <= 0:
            return []
        tokens = sanitize_fts5_tokens(query)
        if not tokens:
            return []
        fetch_limit = max(top_k, top_k * max(1, candidate_multiplier))
        chunks: list[RetrievedChunk] = []

        with self._lock:
            if self.fts5_enabled:
                match_expr = build_safe_fts5_match_expr(tokens)
                rows = self._conn.execute(
                    """
                    SELECT k.*, bm25(kb_chunks_fts, 1.0, 2.0, 1.0) AS rank_score
                    FROM kb_chunks_fts fts
                    JOIN kb_chunks k ON k.id = fts.rowid
                    WHERE kb_chunks_fts MATCH ? AND k.workspace_id = ?
                    ORDER BY rank_score ASC, k.id ASC
                    LIMIT ?
                    """,
                    (match_expr, workspace_id, fetch_limit),
                ).fetchall()
                for r in rows:
                    score = round(max(0.0001, -float(r["rank_score"])), 4)
                    src = str(r["source_file"])
                    sec = str(r["section_title"])
                    chunks.append(
                        RetrievedChunk(
                            chunk_id=int(r["id"]),
                            workspace_id=str(r["workspace_id"] or "default"),
                            source_file=src,
                            section_title=sec,
                            content=str(r["content"]),
                            content_hash=str(r["content_hash"]),
                            score=score,
                            citation=f"{src}#{sec}",
                        )
                    )
            else:
                all_rows = self._conn.execute(
                    "SELECT * FROM kb_chunks WHERE workspace_id = ? ORDER BY id ASC",
                    (workspace_id,),
                ).fetchall()
                scored: list[tuple[float, RetrievedChunk]] = []
                for r in all_rows:
                    src = str(r["source_file"])
                    sec = str(r["section_title"])
                    content = str(r["content"])
                    sec_low = sec.lower()
                    body_low = content.lower()
                    score_val = sum(
                        (2.0 if tok in sec_low else 0.0) + (1.0 if tok in body_low else 0.0)
                        for tok in tokens
                    )
                    if score_val > 0.0:
                        scored.append(
                            (
                                score_val,
                                RetrievedChunk(
                                    chunk_id=int(r["id"]),
                                    workspace_id=str(r["workspace_id"] or "default"),
                                    source_file=src,
                                    section_title=sec,
                                    content=content,
                                    content_hash=str(r["content_hash"]),
                                    score=round(score_val, 4),
                                    citation=f"{src}#{sec}",
                                ),
                            )
                        )
                scored.sort(key=lambda item: item[0], reverse=True)
                chunks = [item[1] for item in scored[:fetch_limit]]
        return chunks

    def get_kb_status(
        self,
        preview_limit: int = 50,
        workspace_id: str = "default",
    ) -> KnowledgeBaseStatusResponse:
        with self._lock:
            total_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM kb_chunks WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            chunk_count = int(total_row["cnt"]) if total_row else 0
            files = [
                str(r["source_file"])
                for r in self._conn.execute(
                    """
                    SELECT DISTINCT source_file
                    FROM kb_chunks
                    WHERE workspace_id = ?
                    ORDER BY source_file ASC
                    """,
                    (workspace_id,),
                ).fetchall()
            ]
            rows = self._conn.execute(
                """
                SELECT * FROM kb_chunks
                WHERE workspace_id = ?
                ORDER BY source_file ASC, id ASC
                LIMIT ?
                """,
                (workspace_id, preview_limit),
            ).fetchall()

        chunks = [
            RetrievedChunk(
                chunk_id=int(r["id"]),
                workspace_id=str(r["workspace_id"] or "default"),
                source_file=str(r["source_file"]),
                section_title=str(r["section_title"]),
                content=str(r["content"]),
                content_hash=str(r["content_hash"]),
                score=1.0,
                citation=f"{r['source_file']}#{r['section_title']}",
            )
            for r in rows
        ]
        return KnowledgeBaseStatusResponse(
            chunk_count=chunk_count,
            source_files=files,
            fts5_enabled=self.fts5_enabled,
            chunks=chunks,
        )

    def is_kb_db_managed(self, workspace_id: str = "default") -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT kb_db_managed FROM workspaces WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
        return bool(row["kb_db_managed"]) if row else False

    def list_kb_docs(self, workspace_id: str = "default") -> list[KBDocDetail]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT filename, content, updated_at
                FROM kb_docs
                WHERE workspace_id = ?
                ORDER BY LOWER(filename) ASC
                """,
                (workspace_id,),
            ).fetchall()
        return [
            KBDocDetail(
                filename=str(r["filename"]),
                content=str(r["content"]),
                size_bytes=len(str(r["content"]).encode("utf-8")),
                updated_at=str(r["updated_at"]),
            )
            for r in rows
        ]

    def get_kb_doc(self, filename: str, workspace_id: str = "default") -> KBDocDetail | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT filename, content, updated_at
                FROM kb_docs
                WHERE workspace_id = ? AND filename = ?
                """,
                (workspace_id, filename),
            ).fetchone()
        if row is None:
            return None
        content = str(row["content"])
        return KBDocDetail(
            filename=str(row["filename"]),
            content=content,
            size_bytes=len(content.encode("utf-8")),
            updated_at=str(row["updated_at"]),
        )

    def upsert_kb_doc(
        self,
        filename: str,
        content: str,
        workspace_id: str = "default",
        updated_at: str | None = None,
        mark_db_managed: bool = True,
    ) -> KBDocDetail:
        ts = updated_at or utc_now_iso()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO kb_docs (workspace_id, filename, content, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(workspace_id, filename) DO UPDATE SET
                        content = excluded.content,
                        updated_at = excluded.updated_at
                    """,
                    (workspace_id, filename, content, ts),
                )
                if mark_db_managed:
                    self._conn.execute(
                        "UPDATE workspaces SET kb_db_managed = 1 WHERE workspace_id = ?",
                        (workspace_id,),
                    )
        return KBDocDetail(
            filename=filename,
            content=content,
            size_bytes=len(content.encode("utf-8")),
            updated_at=ts,
        )

    def delete_kb_doc(
        self,
        filename: str,
        workspace_id: str = "default",
        mark_db_managed: bool = True,
    ) -> bool:
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM kb_docs WHERE workspace_id = ? AND filename = ?",
                    (workspace_id, filename),
                )
                if mark_db_managed:
                    self._conn.execute(
                        "UPDATE workspaces SET kb_db_managed = 1 WHERE workspace_id = ?",
                        (workspace_id,),
                    )
                return cur.rowcount > 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def create_repository(
    database_target: str | Settings = "data/triagepulse.db",
    unpooled_url: str = "",
) -> EventRepository:
    """
    Repository factory routing postgresql:// / postgres:// URLs to Neon Postgres
    (PostgresEventRepository) and local paths to SQLiteEventRepository.
    """
    if isinstance(database_target, str):
        dsn = database_target.strip() or "data/triagepulse.db"
        unpooled = unpooled_url.strip()
    else:
        dsn = (database_target.database_url or "").strip() or database_target.database_path
        unpooled = (database_target.database_url_unpooled or "").strip() or unpooled_url.strip()

    if dsn.startswith(("postgres://", "postgresql://")):
        from app.db_postgres import PostgresEventRepository

        return PostgresEventRepository(dsn=dsn, unpooled_dsn=unpooled or None)
    return SQLiteEventRepository(dsn)
