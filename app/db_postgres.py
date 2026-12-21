"""Neon Serverless Postgres repository backed by psycopg3 ConnectionPool & tsvector GIN FTS."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from datetime import timedelta
from typing import Any, Literal
from urllib.parse import urlparse

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.db import (
    GENERIC_PUBLIC_DOMAINS,
    EventNotFoundError,
    EventRepository,
    InvalidStateTransitionError,
    sanitize_fts5_tokens,
)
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

_TOKEN_ALNUM_RE = re.compile(r"[^a-zA-Z0-9]")


def ensure_postgres_sslmode(dsn: str) -> str:
    """Ensure sslmode=require is present for remote/Neon Postgres DSNs unless explicitly configured."""
    cleaned = dsn.strip()
    if "sslmode=" in cleaned:
        return cleaned
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return cleaned
    sep = "&" if "?" in cleaned else "?"
    return f"{cleaned}{sep}sslmode=require"


def build_safe_pg_tsquery_tokens(query: str, max_tokens: int = 20) -> list[str]:
    """Extract strictly alphanumeric search tokens safe for PostgreSQL to_tsquery."""
    raw_tokens = sanitize_fts5_tokens(query, max_tokens=max_tokens)
    clean: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        stripped = _TOKEN_ALNUM_RE.sub("", tok).lower()
        if stripped and stripped not in seen:
            seen.add(stripped)
            clean.append(stripped)
    return clean[:max_tokens]


class PostgresEventRepository(EventRepository):
    """
    Production PostgreSQL / Neon Serverless repository implementing EventRepository.

    Uses psycopg_pool.ConnectionPool with check_connection on checkout (transparently
    recovering idle Neon scale-to-zero connections), prepare_threshold=None (PgBouncer
    transaction-pool safe), FOR UPDATE SKIP LOCKED worker leasing, and tsvector + GIN FTS.
    """

    def __init__(
        self,
        dsn: str,
        unpooled_dsn: str | None = None,
        min_size: int = 1,
        max_size: int = 5,
    ) -> None:
        self._dsn = ensure_postgres_sslmode(dsn)
        self._migration_dsn = (
            ensure_postgres_sslmode(unpooled_dsn)
            if unpooled_dsn and unpooled_dsn.strip()
            else self._dsn
        )
        self._pool = ConnectionPool(
            conninfo=self._dsn,
            min_size=max(1, min_size),
            max_size=max(2, max_size),
            open=True,
            check=ConnectionPool.check_connection,
            max_idle=300.0,
            timeout=25.0,
            kwargs={
                "row_factory": dict_row,
                "prepare_threshold": None,
                "connect_timeout": 25,
            },
        )
        self.init_schema()

    @property
    def fts_enabled(self) -> bool:
        return True

    def _schema_already_ready(self) -> bool:
        """Fast 1-query schema check so container restarts skip 25+ sequential DDL statements."""
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT
                            to_regclass('public.workspaces') IS NOT NULL AS has_ws,
                            to_regclass('public.workspace_connectors') IS NOT NULL AS has_ws_connectors,
                            to_regclass('public.events') IS NOT NULL AS has_events,
                            to_regclass('public.event_audit_log') IS NOT NULL AS has_audit,
                            to_regclass('public.kb_chunks') IS NOT NULL AS has_kb_chunks,
                            to_regclass('public.kb_docs') IS NOT NULL AS has_kb_docs,
                            to_regclass('public.feedback_examples') IS NOT NULL AS has_feedback,
                            to_regclass('public.action_executions') IS NOT NULL AS has_execs,
                            EXISTS (
                                SELECT 1
                                FROM information_schema.columns
                                WHERE table_schema = 'public'
                                  AND table_name = 'workspaces'
                                  AND column_name = 'kb_db_managed'
                            ) AS has_kb_flag
                        """
                    )
                    row = cur.fetchone()
                    if not row or not all(bool(v) for v in row.values()):
                        return False
                    cur.execute(
                        "SELECT EXISTS (SELECT 1 FROM workspaces WHERE workspace_id = 'default') AS has_def"
                    )
                    def_row = cur.fetchone()
                    return bool(def_row and def_row.get("has_def"))
        except psycopg.Error:
            return False

    def init_schema(self) -> None:
        if self._schema_already_ready():
            return
        now = utc_now_iso()
        ddl = """
        CREATE TABLE IF NOT EXISTS workspaces (
            workspace_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            api_key_hash TEXT NOT NULL,
            encrypted_llm_config TEXT,
            created_at TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_workspaces_api_key_hash
            ON workspaces(api_key_hash)
            WHERE api_key_hash <> '';

        CREATE TABLE IF NOT EXISTS workspace_connectors (
            workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
            connector_type TEXT NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT FALSE,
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

        CREATE TABLE IF NOT EXISTS events (
            seq BIGSERIAL,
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
            confidence DOUBLE PRECISION,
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
            estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            model_used TEXT,
            context_used_json TEXT,

            latency_ms DOUBLE PRECISION,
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
            id BIGSERIAL PRIMARY KEY,
            event_id TEXT NOT NULL REFERENCES events(event_id) ON DELETE CASCADE,
            action TEXT NOT NULL,
            actor TEXT NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_audit_event_created
            ON event_audit_log(event_id, created_at ASC, id ASC);

        CREATE TABLE IF NOT EXISTS kb_chunks (
            id BIGSERIAL PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            source_file TEXT NOT NULL,
            section_title TEXT NOT NULL,
            content TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            search_vector tsvector GENERATED ALWAYS AS (
                to_tsvector(
                    'english',
                    coalesce(section_title, '') || ' ' || coalesce(content, '')
                )
            ) STORED
        );
        CREATE INDEX IF NOT EXISTS idx_kb_ws_source ON kb_chunks(workspace_id, source_file);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_kb_ws_file_section_hash
            ON kb_chunks(workspace_id, source_file, section_title, content_hash);
        CREATE INDEX IF NOT EXISTS idx_kb_chunks_tsv ON kb_chunks USING GIN (search_vector);

        CREATE TABLE IF NOT EXISTS kb_docs (
            workspace_id TEXT NOT NULL DEFAULT 'default',
            filename TEXT NOT NULL,
            content TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (workspace_id, filename)
        );
        CREATE INDEX IF NOT EXISTS idx_kb_docs_ws_file ON kb_docs(workspace_id, filename);
        ALTER TABLE workspaces ADD COLUMN IF NOT EXISTS kb_db_managed BOOLEAN NOT NULL DEFAULT FALSE;

        CREATE TABLE IF NOT EXISTS feedback_examples (
            id BIGSERIAL PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            event_id TEXT NOT NULL REFERENCES events(event_id) ON DELETE CASCADE,
            intent TEXT,
            priority TEXT,
            inquiry_excerpt TEXT NOT NULL,
            ai_draft_reply TEXT NOT NULL,
            human_final_reply TEXT NOT NULL,
            feedback_type TEXT NOT NULL,
            reviewer TEXT NOT NULL,
            review_notes TEXT,
            created_at TEXT NOT NULL,
            search_vector tsvector GENERATED ALWAYS AS (
                to_tsvector(
                    'english',
                    coalesce(intent, '')
                    || ' ' || coalesce(inquiry_excerpt, '')
                    || ' ' || coalesce(human_final_reply, '')
                    || ' ' || coalesce(review_notes, '')
                )
            ) STORED
        );
        CREATE INDEX IF NOT EXISTS idx_feedback_ws_created
            ON feedback_examples(workspace_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_feedback_tsv ON feedback_examples USING GIN (search_vector);

        CREATE TABLE IF NOT EXISTS action_executions (
            seq BIGSERIAL,
            execution_key TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL DEFAULT 'default',
            event_id TEXT NOT NULL REFERENCES events(event_id) ON DELETE CASCADE,
            action_type TEXT NOT NULL,
            status TEXT NOT NULL,
            external_ref TEXT,
            error_msg TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_action_exec_ws_event
            ON action_executions(workspace_id, event_id, created_at ASC);
        """
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                with psycopg.connect(
                    self._migration_dsn,
                    row_factory=dict_row,
                    prepare_threshold=None,
                    connect_timeout=25,
                ) as conn:
                    with conn.cursor() as cur:
                        for stmt in ddl.strip().split(";"):
                            s = stmt.strip()
                            if s:
                                cur.execute(s)
                        cur.execute(
                            """
                            INSERT INTO workspaces (
                                workspace_id, name, api_key_hash, encrypted_llm_config, created_at
                            )
                            VALUES ('default', 'Default Workspace', '', NULL, %s)
                            ON CONFLICT (workspace_id) DO NOTHING
                            """,
                            (now,),
                        )
                    conn.commit()
                return
            except psycopg.OperationalError as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    def health_check(self) -> dict[str, str]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_database() AS db_name")
                row = cur.fetchone()
                db_name = str(row["db_name"]) if row else "postgres"
        return {
            "status": "ok",
            "backend": "postgres",
            "database": db_name,
            "fts": "tsvector_gin",
        }

    @staticmethod
    def _row_to_workspace(row: dict[str, Any]) -> WorkspaceRecord:
        return WorkspaceRecord(
            workspace_id=str(row["workspace_id"]),
            name=str(row["name"]),
            api_key_hash=str(row["api_key_hash"]),
            encrypted_llm_config=row["encrypted_llm_config"],
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_event(row: dict[str, Any]) -> EventResponse:
        decision = (
            TriageDecision.model_validate_json(row["triage_decision_json"])
            if row["triage_decision_json"]
            else None
        )
        context_used = (
            ContextUsedSummary.model_validate_json(row["context_used_json"])
            if row["context_used_json"]
            else None
        )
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
            confidence=float(row["confidence"]) if row["confidence"] is not None else None,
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
            latency_ms=float(row["latency_ms"]) if row["latency_ms"] is not None else None,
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
    def _row_to_feedback(row: dict[str, Any]) -> FeedbackExample:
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

    @staticmethod
    def _row_to_action_execution(row: dict[str, Any]) -> ActionExecutionRecord:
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

    @staticmethod
    def _append_audit(
        cur: psycopg.Cursor[Any],
        event_id: str,
        action: str,
        actor: str,
        details: dict[str, Any] | None = None,
        timestamp: str | None = None,
    ) -> None:
        cur.execute(
            """
            INSERT INTO event_audit_log (event_id, action, actor, details_json, created_at)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                event_id,
                action,
                actor,
                json.dumps(details or {}, ensure_ascii=False),
                timestamp or utc_now_iso(),
            ),
        )

    def _get_event_cur(
        self,
        cur: psycopg.Cursor[Any],
        event_id: str,
        workspace_id: str | None = "default",
    ) -> EventResponse | None:
        if workspace_id is None:
            cur.execute("SELECT * FROM events WHERE event_id = %s", (event_id,))
        else:
            cur.execute(
                "SELECT * FROM events WHERE event_id = %s AND workspace_id = %s",
                (event_id, workspace_id),
            )
        row = cur.fetchone()
        return self._row_to_event(row) if row else None

    def create_workspace(
        self,
        workspace_id: str,
        name: str,
        api_key_hash: str,
        encrypted_llm_config: str | None = None,
    ) -> WorkspaceRecord:
        now = utc_now_iso()
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO workspaces (
                            workspace_id, name, api_key_hash, encrypted_llm_config, created_at
                        )
                        VALUES (%s, %s, %s, %s, %s)
                        RETURNING *
                        """,
                        (workspace_id, name, api_key_hash, encrypted_llm_config, now),
                    )
                    row = cur.fetchone()
                    assert row is not None
                    return self._row_to_workspace(row)

    def get_workspace(self, workspace_id: str) -> WorkspaceRecord | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM workspaces WHERE workspace_id = %s", (workspace_id,))
                row = cur.fetchone()
                return self._row_to_workspace(row) if row else None

    def get_workspace_by_api_key_hash(self, api_key_hash: str) -> WorkspaceRecord | None:
        if not api_key_hash:
            return None
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM workspaces WHERE api_key_hash = %s", (api_key_hash,))
                row = cur.fetchone()
                return self._row_to_workspace(row) if row else None

    def update_workspace_llm_config(
        self,
        workspace_id: str,
        encrypted_llm_config: str | None,
    ) -> None:
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE workspaces SET encrypted_llm_config = %s WHERE workspace_id = %s",
                        (encrypted_llm_config, workspace_id),
                    )

    @staticmethod
    def _row_to_workspace_connector(row: dict[str, Any]) -> WorkspaceConnectorRecord:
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
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM workspace_connectors
                    WHERE workspace_id = %s AND connector_type = %s
                    """,
                    (workspace_id, connector_type),
                )
                row = cur.fetchone()
                return self._row_to_workspace_connector(row) if row else None

    def list_workspace_connectors(
        self,
        workspace_id: str,
    ) -> list[WorkspaceConnectorRecord]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM workspace_connectors
                    WHERE workspace_id = %s
                    ORDER BY connector_type ASC
                    """,
                    (workspace_id,),
                )
                rows = cur.fetchall()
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
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO workspace_connectors (
                            workspace_id, connector_type, enabled, config_json,
                            encrypted_secrets, last_sync_at, last_status, last_error, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, NULL, %s, %s, %s)
                        ON CONFLICT (workspace_id, connector_type) DO UPDATE SET
                            enabled = EXCLUDED.enabled,
                            config_json = EXCLUDED.config_json,
                            encrypted_secrets = EXCLUDED.encrypted_secrets,
                            last_status = COALESCE(%s::text, workspace_connectors.last_status),
                            last_error = COALESCE(%s::text, workspace_connectors.last_error),
                            updated_at = EXCLUDED.updated_at
                        RETURNING *
                        """,
                        (
                            workspace_id,
                            connector_type,
                            bool(enabled),
                            config_json,
                            encrypted_secrets,
                            insert_status,
                            insert_error,
                            now,
                            last_status,
                            last_error,
                        ),
                    )
                    row = cur.fetchone()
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
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE workspace_connectors
                        SET last_status = %s,
                            last_error = %s,
                            last_sync_at = COALESCE(%s::text, last_sync_at),
                            updated_at = %s
                        WHERE workspace_id = %s AND connector_type = %s
                        """,
                        (last_status, last_error, last_sync_at, now, workspace_id, connector_type),
                    )

    def delete_workspace_connector(
        self,
        workspace_id: str,
        connector_type: str,
    ) -> bool:
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        DELETE FROM workspace_connectors
                        WHERE workspace_id = %s AND connector_type = %s
                        """,
                        (workspace_id, connector_type),
                    )
                    return cur.rowcount > 0

    def list_enabled_connectors(
        self,
        connector_type: str,
    ) -> list[WorkspaceConnectorRecord]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM workspace_connectors
                    WHERE connector_type = %s AND enabled = TRUE
                    ORDER BY updated_at DESC, workspace_id ASC
                    """,
                    (connector_type,),
                )
                rows = cur.fetchall()
                return [self._row_to_workspace_connector(r) for r in rows]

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

        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO events (
                            event_id, workspace_id, source, external_id, sender_name, sender_email,
                            subject, body, normalized_body, raw_metadata_json,
                            status, attempt_count, max_attempts,
                            notification_status, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, %s, 'not_sent', %s, %s)
                        ON CONFLICT (event_id) DO NOTHING
                        RETURNING *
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
                    inserted = cur.fetchone()
                    if inserted is not None:
                        self._append_audit(
                            cur,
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
                        return self._row_to_event(inserted), True

                    if not force_reprocess:
                        cur.execute(
                            """
                            UPDATE events
                            SET duplicate_count = duplicate_count + 1
                            WHERE event_id = %s AND workspace_id = %s
                            """,
                            (event_id, workspace_id),
                        )
                        self._append_audit(
                            cur,
                            event_id,
                            action="duplicate_skipped",
                            actor=f"webhook:{intake.source.strip().lower()}",
                            details={"external_id": intake.external_id, "workspace_id": workspace_id},
                            timestamp=now,
                        )
                        existing = self._get_event_cur(cur, event_id, workspace_id=workspace_id)
                        assert existing is not None
                        return existing, False

                    cur.execute(
                        """
                        UPDATE events
                        SET status = %s,
                            attempt_count = 0,
                            max_attempts = %s,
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
                            updated_at = %s
                        WHERE event_id = %s AND workspace_id = %s
                        RETURNING *
                        """,
                        (initial_status, max_attempts, now, event_id, workspace_id),
                    )
                    reclaimed = cur.fetchone()
                    assert reclaimed is not None
                    self._append_audit(
                        cur,
                        event_id,
                        action="force_reprocess_started",
                        actor="api",
                        details={"reason": "force_reprocess=true on intake", "initial_status": initial_status},
                        timestamp=now,
                    )
                    return self._row_to_event(reclaimed), True

    def claim_next_queued_job(
        self,
        worker_id: str,
        lease_seconds: float,
    ) -> tuple[EventResponse | None, bool]:
        now_dt = utc_now()
        now_iso = to_utc_iso(now_dt)
        lease_expires_iso = to_utc_iso(now_dt + timedelta(seconds=lease_seconds))

        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        WITH candidate AS (
                            SELECT event_id, status AS prev_status, worker_id AS prev_worker,
                                   lease_expires_at AS prev_lease
                            FROM events
                            WHERE (status = 'queued' AND (next_retry_at IS NULL OR next_retry_at <= %s))
                               OR (status = 'processing' AND lease_expires_at IS NOT NULL AND lease_expires_at < %s)
                            ORDER BY
                                CASE WHEN status = 'processing' THEN 0 ELSE 1 END ASC,
                                created_at ASC,
                                seq ASC
                            LIMIT 1
                            FOR UPDATE SKIP LOCKED
                        )
                        UPDATE events e
                        SET status = 'processing',
                            worker_id = %s,
                            lease_expires_at = %s,
                            next_retry_at = NULL,
                            updated_at = %s
                        FROM candidate c
                        WHERE e.event_id = c.event_id
                        RETURNING e.*, c.prev_status, c.prev_worker, c.prev_lease
                        """,
                        (now_iso, now_iso, worker_id, lease_expires_iso, now_iso),
                    )
                    row = cur.fetchone()
                    if row is None:
                        return None, False

                    event_id = str(row["event_id"])
                    recovered = str(row["prev_status"]) == "processing"
                    if recovered:
                        self._append_audit(
                            cur,
                            event_id,
                            action="lease_recovered",
                            actor=f"worker:{worker_id}",
                            details={
                                "previous_worker_id": row["prev_worker"],
                                "expired_lease_at": row["prev_lease"],
                                "new_lease_expires_at": lease_expires_iso,
                            },
                            timestamp=now_iso,
                        )
                    else:
                        self._append_audit(
                            cur,
                            event_id,
                            action="lease_acquired",
                            actor=f"worker:{worker_id}",
                            details={"lease_expires_at": lease_expires_iso},
                            timestamp=now_iso,
                        )
                    return self._row_to_event(row), recovered

    def claim_existing_for_replay(
        self,
        event_id: str,
        force_reprocess: bool = False,
        workspace_id: str = "default",
    ) -> tuple[EventResponse | None, bool]:
        now = utc_now_iso()
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    existing = self._get_event_cur(cur, event_id, workspace_id=workspace_id)
                    if existing is None:
                        return None, False
                    if existing.status != "failed" and not force_reprocess:
                        return existing, False

                    cur.execute(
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
                            updated_at = %s
                        WHERE event_id = %s AND workspace_id = %s
                        RETURNING *
                        """,
                        (now, event_id, workspace_id),
                    )
                    row = cur.fetchone()
                    self._append_audit(
                        cur,
                        event_id,
                        action="replay_started",
                        actor="api",
                        details={
                            "previous_status": existing.status,
                            "force_reprocess": force_reprocess,
                        },
                        timestamp=now,
                    )
                    return (self._row_to_event(row) if row else None), True

    def get_event(self, event_id: str, workspace_id: str = "default") -> EventResponse | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                return self._get_event_cur(cur, event_id, workspace_id=workspace_id)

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
        clauses: list[str] = ["workspace_id = %s"]
        params: list[Any] = [workspace_id]

        if status:
            if status == "queued" and include_processing:
                clauses.append("status IN ('queued', 'processing')")
            else:
                clauses.append("status = %s")
                params.append(status)
        if intent:
            clauses.append("intent = %s")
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
                    "(event_id ILIKE %s ESCAPE '\\' OR source ILIKE %s ESCAPE '\\' "
                    "OR COALESCE(external_id, '') ILIKE %s ESCAPE '\\' "
                    "OR COALESCE(sender_name, '') ILIKE %s ESCAPE '\\' "
                    "OR COALESCE(sender_email, '') ILIKE %s ESCAPE '\\' "
                    "OR COALESCE(subject, '') ILIKE %s ESCAPE '\\' "
                    "OR body ILIKE %s ESCAPE '\\')"
                )
                params.extend([like] * 7)

        where_sql = f"WHERE {' AND '.join(clauses)}"

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) AS cnt FROM events {where_sql}", params)
                cnt_row = cur.fetchone()
                total = int(cnt_row["cnt"]) if cnt_row else 0

                cur.execute(
                    f"""
                    SELECT * FROM events
                    {where_sql}
                    ORDER BY created_at DESC, seq DESC
                    LIMIT %s OFFSET %s
                    """,
                    [*params, limit, offset],
                )
                rows = cur.fetchall()
                return [self._row_to_event(r) for r in rows], total

    def get_events_by_statuses(
        self,
        statuses: list[str],
        limit: int = 100,
        workspace_id: str = "default",
    ) -> list[EventResponse]:
        if not statuses:
            return []
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM events
                    WHERE workspace_id = %s AND status = ANY(%s)
                    ORDER BY created_at ASC, seq ASC
                    LIMIT %s
                    """,
                    (workspace_id, list(statuses), limit),
                )
                return [self._row_to_event(r) for r in cur.fetchall()]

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

        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE events
                        SET status = %s,
                            intent = %s,
                            priority = %s,
                            confidence = %s,
                            triage_decision_json = %s,
                            triage_provider = %s,
                            prompt_tokens = %s,
                            completion_tokens = %s,
                            total_tokens = %s,
                            estimated_cost_usd = %s,
                            model_used = %s,
                            context_used_json = %s,
                            latency_ms = %s,
                            error_msg = NULL,
                            dlq_reason = NULL,
                            next_retry_at = NULL,
                            lease_expires_at = NULL,
                            worker_id = NULL,
                            updated_at = %s
                        WHERE event_id = %s
                        RETURNING *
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
                    row = cur.fetchone()
                    if row is None:
                        raise EventNotFoundError(f"Event '{event_id}' not found")
                    self._append_audit(
                        cur,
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
                    return self._row_to_event(row)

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
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE events
                        SET status = 'failed',
                            error_msg = %s,
                            triage_provider = %s,
                            latency_ms = %s,
                            lease_expires_at = NULL,
                            worker_id = NULL,
                            updated_at = %s
                        WHERE event_id = %s
                        RETURNING *
                        """,
                        (safe_error, provider, rounded_latency, now, event_id),
                    )
                    row = cur.fetchone()
                    if row is None:
                        raise EventNotFoundError(f"Event '{event_id}' not found")
                    self._append_audit(
                        cur,
                        event_id,
                        action="triage_failed",
                        actor=f"triager:{provider}",
                        details={"error_msg": safe_error, "latency_ms": rounded_latency},
                        timestamp=now,
                    )
                    return self._row_to_event(row)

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
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE events
                        SET status = 'queued',
                            attempt_count = %s,
                            next_retry_at = %s,
                            lease_expires_at = NULL,
                            worker_id = NULL,
                            error_msg = %s,
                            triage_provider = %s,
                            latency_ms = %s,
                            updated_at = %s
                        WHERE event_id = %s
                        RETURNING *
                        """,
                        (attempt_count, next_retry_at, safe_error, provider, rounded_latency, now, event_id),
                    )
                    row = cur.fetchone()
                    if row is None:
                        raise EventNotFoundError(f"Event '{event_id}' not found")
                    self._append_audit(
                        cur,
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
                    return self._row_to_event(row)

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
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE events
                        SET status = 'dead_letter',
                            attempt_count = %s,
                            dlq_reason = %s,
                            error_msg = %s,
                            next_retry_at = NULL,
                            lease_expires_at = NULL,
                            worker_id = NULL,
                            triage_provider = %s,
                            latency_ms = %s,
                            updated_at = %s
                        WHERE event_id = %s
                        RETURNING *
                        """,
                        (attempt_count, safe_reason, safe_error, provider, rounded_latency, now, event_id),
                    )
                    row = cur.fetchone()
                    if row is None:
                        raise EventNotFoundError(f"Event '{event_id}' not found")
                    self._append_audit(
                        cur,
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
                    return self._row_to_event(row)

    def requeue_dlq_event(
        self,
        event_id: str,
        actor: str = "api",
        workspace_id: str = "default",
    ) -> EventResponse:
        now = utc_now_iso()
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    existing = self._get_event_cur(cur, event_id, workspace_id=workspace_id)
                    if existing is None:
                        raise EventNotFoundError(f"Event '{event_id}' not found")
                    if existing.status != "dead_letter":
                        raise InvalidStateTransitionError(
                            f"Cannot requeue event in status '{existing.status}'; expected 'dead_letter'"
                        )
                    cur.execute(
                        """
                        UPDATE events
                        SET status = 'queued',
                            attempt_count = 0,
                            dlq_reason = NULL,
                            error_msg = NULL,
                            next_retry_at = NULL,
                            lease_expires_at = NULL,
                            worker_id = NULL,
                            updated_at = %s
                        WHERE event_id = %s AND workspace_id = %s AND status = 'dead_letter'
                        RETURNING *
                        """,
                        (now, event_id, workspace_id),
                    )
                    row = cur.fetchone()
                    assert row is not None
                    self._append_audit(
                        cur,
                        event_id,
                        action="dlq_requeued",
                        actor=actor,
                        details={"previous_attempt_count": existing.attempt_count},
                        timestamp=now,
                    )
                    return self._row_to_event(row)

    def requeue_all_dlq(
        self,
        actor: str = "api",
        limit: int = 500,
        workspace_id: str = "default",
    ) -> list[str]:
        now = utc_now_iso()
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT event_id, attempt_count
                        FROM events
                        WHERE workspace_id = %s AND status = 'dead_letter'
                        ORDER BY updated_at ASC
                        LIMIT %s
                        FOR UPDATE
                        """,
                        (workspace_id, limit),
                    )
                    rows = cur.fetchall()
                    if not rows:
                        return []
                    event_ids = [str(r["event_id"]) for r in rows]
                    cur.execute(
                        """
                        UPDATE events
                        SET status = 'queued',
                            attempt_count = 0,
                            dlq_reason = NULL,
                            error_msg = NULL,
                            next_retry_at = NULL,
                            lease_expires_at = NULL,
                            worker_id = NULL,
                            updated_at = %s
                        WHERE event_id = ANY(%s)
                          AND workspace_id = %s
                          AND status = 'dead_letter'
                        """,
                        (now, event_ids, workspace_id),
                    )
                    for r in rows:
                        self._append_audit(
                            cur,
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
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT * FROM events WHERE event_id = %s AND workspace_id = %s FOR UPDATE",
                        (event_id, workspace_id),
                    )
                    raw = cur.fetchone()
                    if raw is None:
                        raise EventNotFoundError(f"Event '{event_id}' not found")
                    existing = self._row_to_event(raw)
                    if existing.status != "needs_approval":
                        raise InvalidStateTransitionError(
                            f"Cannot approve event in status '{existing.status}'; expected 'needs_approval'"
                        )

                    original_reply = existing.decision.draft_reply if existing.decision else ""
                    resolved_reply = final_reply if final_reply is not None else original_reply
                    edited = final_reply is not None and final_reply.strip() != original_reply.strip()

                    cur.execute(
                        """
                        UPDATE events
                        SET status = 'approved',
                            final_reply = %s,
                            approved_by = %s,
                            approved_at = %s,
                            review_notes = %s,
                            updated_at = %s
                        WHERE event_id = %s AND workspace_id = %s AND status = 'needs_approval'
                        RETURNING *
                        """,
                        (resolved_reply, approved_by, now, notes, now, event_id, workspace_id),
                    )
                    updated = cur.fetchone()
                    assert updated is not None
                    self._append_audit(
                        cur,
                        event_id,
                        action="approved",
                        actor=approved_by,
                        details={"reply_edited": edited, "notes": notes},
                        timestamp=now,
                    )
                    return self._row_to_event(updated)

    def record_notification_result(
        self,
        event_id: str,
        status: NotificationStatus,
        detail: str,
    ) -> EventResponse:
        now = utc_now_iso()
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE events
                        SET notification_status = %s,
                            notification_detail = %s,
                            updated_at = %s
                        WHERE event_id = %s
                        RETURNING *
                        """,
                        (status, detail[:1000], now, event_id),
                    )
                    row = cur.fetchone()
                    if row is None:
                        raise EventNotFoundError(f"Event '{event_id}' not found")
                    self._append_audit(
                        cur,
                        event_id,
                        action=f"notification_{status}",
                        actor="notifier",
                        details={"detail": detail[:1000]},
                        timestamp=now,
                    )
                    return self._row_to_event(row)

    def mark_rejected(
        self,
        event_id: str,
        rejected_by: str,
        reason: str | None,
        workspace_id: str = "default",
    ) -> EventResponse:
        now = utc_now_iso()
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT * FROM events WHERE event_id = %s AND workspace_id = %s FOR UPDATE",
                        (event_id, workspace_id),
                    )
                    raw = cur.fetchone()
                    if raw is None:
                        raise EventNotFoundError(f"Event '{event_id}' not found")
                    existing = self._row_to_event(raw)
                    if existing.status not in {"needs_approval", "failed", "dead_letter"}:
                        raise InvalidStateTransitionError(
                            f"Cannot reject event in status '{existing.status}'; "
                            "only 'needs_approval', 'failed', or 'dead_letter' events can be rejected"
                        )
                    cur.execute(
                        """
                        UPDATE events
                        SET status = 'rejected',
                            rejected_by = %s,
                            rejected_at = %s,
                            review_notes = %s,
                            updated_at = %s
                        WHERE event_id = %s AND workspace_id = %s
                        RETURNING *
                        """,
                        (rejected_by, now, reason, now, event_id, workspace_id),
                    )
                    updated = cur.fetchone()
                    assert updated is not None
                    self._append_audit(
                        cur,
                        event_id,
                        action="rejected",
                        actor=rejected_by,
                        details={"reason": reason},
                        timestamp=now,
                    )
                    return self._row_to_event(updated)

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

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                if is_corporate:
                    cur.execute(
                        """
                        SELECT event_id, status, intent, priority, subject, body,
                               triage_decision_json, sender_email, created_at
                        FROM events
                        WHERE workspace_id = %s
                          AND event_id <> %s
                          AND sender_email IS NOT NULL
                          AND (
                              LOWER(sender_email) = %s
                              OR SPLIT_PART(LOWER(sender_email), '@', 2) = %s
                          )
                        ORDER BY created_at DESC, seq DESC
                        """,
                        (workspace_id, excluded, norm_email, domain),
                    )
                else:
                    cur.execute(
                        """
                        SELECT event_id, status, intent, priority, subject, body,
                               triage_decision_json, sender_email, created_at
                        FROM events
                        WHERE workspace_id = %s
                          AND event_id <> %s
                          AND sender_email IS NOT NULL
                          AND LOWER(sender_email) = %s
                        ORDER BY created_at DESC, seq DESC
                        """,
                        (workspace_id, excluded, norm_email),
                    )
                rows = cur.fetchall()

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
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO feedback_examples (
                            workspace_id, event_id, intent, priority, inquiry_excerpt,
                            ai_draft_reply, human_final_reply, feedback_type,
                            reviewer, review_notes, created_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING *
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
                    row = cur.fetchone()
                    assert row is not None
                    self._append_audit(
                        cur,
                        event_id,
                        action="feedback_captured",
                        actor=reviewer,
                        details={"feedback_id": int(row["id"]), "feedback_type": feedback_type},
                        timestamp=now,
                    )
                    return self._row_to_feedback(row)

    def list_feedback_examples(
        self,
        feedback_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
        workspace_id: str = "default",
    ) -> tuple[list[FeedbackExample], int]:
        clauses = ["workspace_id = %s"]
        params: list[Any] = [workspace_id]
        if feedback_type:
            clauses.append("feedback_type = %s")
            params.append(feedback_type)
        where_sql = f"WHERE {' AND '.join(clauses)}"

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) AS cnt FROM feedback_examples {where_sql}", params)
                cnt_row = cur.fetchone()
                total = int(cnt_row["cnt"]) if cnt_row else 0
                cur.execute(
                    f"""
                    SELECT * FROM feedback_examples
                    {where_sql}
                    ORDER BY created_at DESC, id DESC
                    LIMIT %s OFFSET %s
                    """,
                    [*params, limit, offset],
                )
                return [self._row_to_feedback(r) for r in cur.fetchall()], total

    def search_feedback_examples(
        self,
        query: str,
        top_k: int = 2,
        workspace_id: str = "default",
    ) -> list[FeedbackExample]:
        if top_k <= 0:
            return []
        tokens = build_safe_pg_tsquery_tokens(query)
        if not tokens:
            return []
        tsquery_str = " | ".join(tokens)

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT f.*, ts_rank_cd(f.search_vector, q) AS rank_score
                    FROM feedback_examples f, to_tsquery('english', %s) q
                    WHERE f.workspace_id = %s AND f.search_vector @@ q
                    ORDER BY rank_score DESC, f.created_at DESC
                    LIMIT %s
                    """,
                    (tsquery_str, workspace_id, top_k),
                )
                rows = cur.fetchall()
                return [self._row_to_feedback(r) for r in rows]

    def claim_or_get_action_execution(
        self,
        execution_key: str,
        event_id: str,
        action_type: str,
        force: bool = False,
        workspace_id: str = "default",
    ) -> tuple[ActionExecutionRecord | None, bool]:
        now = utc_now_iso()
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT * FROM action_executions WHERE execution_key = %s FOR UPDATE",
                        (execution_key,),
                    )
                    existing = cur.fetchone()
                    if existing is not None:
                        cur_status = str(existing["status"])
                        if cur_status in {"executed", "dry_run"} and not force:
                            self._append_audit(
                                cur,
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
                        cur.execute(
                            """
                            UPDATE action_executions
                            SET status = 'in_progress', error_msg = NULL, updated_at = %s
                            WHERE execution_key = %s
                            """,
                            (now, execution_key),
                        )
                        return None, True

                    cur.execute(
                        """
                        INSERT INTO action_executions (
                            execution_key, workspace_id, event_id, action_type, status,
                            external_ref, error_msg, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, 'in_progress', NULL, NULL, %s, %s)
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
        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE action_executions
                        SET status = %s, external_ref = %s, error_msg = %s, updated_at = %s
                        WHERE execution_key = %s
                        RETURNING *
                        """,
                        (status, safe_ref, safe_err, now, execution_key),
                    )
                    row = cur.fetchone()
                    assert row is not None
                    self._append_audit(
                        cur,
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
                    return self._row_to_action_execution(row)

    def list_action_executions(
        self,
        event_id: str,
        workspace_id: str = "default",
    ) -> list[ActionExecutionRecord]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM action_executions
                    WHERE event_id = %s
                      AND workspace_id = %s
                      AND status IN ('executed', 'dry_run', 'failed')
                    ORDER BY created_at ASC, seq ASC
                    """,
                    (event_id, workspace_id),
                )
                return [self._row_to_action_execution(r) for r in cur.fetchall()]

    def get_audit_log(
        self,
        event_id: str,
        workspace_id: str = "default",
    ) -> list[AuditEntry]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT a.id, a.event_id, a.action, a.actor, a.details_json, a.created_at
                    FROM event_audit_log a
                    JOIN events e ON e.event_id = a.event_id
                    WHERE a.event_id = %s AND e.workspace_id = %s
                    ORDER BY a.created_at ASC, a.id ASC
                    """,
                    (event_id, workspace_id),
                )
                rows = cur.fetchall()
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
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        COUNT(*) AS total_events,
                        COALESCE(SUM(duplicate_count), 0) AS duplicate_skip_count,
                        COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                        COUNT(latency_ms) AS latency_count,
                        COALESCE(SUM(total_tokens), 0) AS total_tokens,
                        COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost_usd,
                        COALESCE(SUM(
                            CASE
                                WHEN context_used_json IS NOT NULL
                                 AND COALESCE((context_used_json::jsonb -> 'sender_history' ->> 'is_repeat_sender')::boolean, false)
                                THEN 1
                                ELSE 0
                            END
                        ), 0) AS repeat_sender_events_count
                    FROM events
                    WHERE workspace_id = %s
                    """,
                    (workspace_id,),
                )
                agg = cur.fetchone() or {}
                total_events = int(agg.get("total_events") or 0)
                duplicate_skip_count = int(agg.get("duplicate_skip_count") or 0)
                avg_latency_ms = round(float(agg.get("avg_latency_ms") or 0.0), 2)
                latency_count = int(agg.get("latency_count") or 0)
                total_tokens = int(agg.get("total_tokens") or 0)
                total_cost_usd = round(float(agg.get("total_cost_usd") or 0.0), 8)
                repeat_sender_events_count = int(agg.get("repeat_sender_events_count") or 0)

                cur.execute("SELECT COUNT(*) AS cnt FROM kb_chunks WHERE workspace_id = %s", (workspace_id,))
                kb_chunk_count = int((cur.fetchone() or {}).get("cnt") or 0)

                cur.execute("SELECT COUNT(*) AS cnt FROM feedback_examples WHERE workspace_id = %s", (workspace_id,))
                feedback_examples_count = int((cur.fetchone() or {}).get("cnt") or 0)

                by_status: dict[str, int] = {status: 0 for status in ALL_STATUSES}
                cur.execute(
                    "SELECT status, COUNT(*) AS cnt FROM events WHERE workspace_id = %s GROUP BY status",
                    (workspace_id,),
                )
                for row in cur.fetchall():
                    by_status[str(row["status"])] = int(row["cnt"])

                by_intent: dict[str, int] = {intent: 0 for intent in ALL_INTENTS}
                cur.execute(
                    "SELECT COALESCE(intent, 'unclassified') AS intent_key, COUNT(*) AS cnt "
                    "FROM events WHERE workspace_id = %s GROUP BY intent_key",
                    (workspace_id,),
                )
                for row in cur.fetchall():
                    by_intent[str(row["intent_key"])] = int(row["cnt"])

                p95_latency_ms = 0.0
                if latency_count > 0:
                    p95_offset = max(0, math.ceil(0.95 * latency_count) - 1)
                    cur.execute(
                        """
                        SELECT latency_ms
                        FROM events
                        WHERE workspace_id = %s AND latency_ms IS NOT NULL
                        ORDER BY latency_ms ASC
                        LIMIT 1 OFFSET %s
                        """,
                        (workspace_id, p95_offset),
                    )
                    p95_row = cur.fetchone()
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

    def count_kb_chunks(self, workspace_id: str = "default") -> int:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM kb_chunks WHERE workspace_id = %s", (workspace_id,))
                row = cur.fetchone()
                return int(row["cnt"]) if row else 0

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

        with self._pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id, source_file, section_title, content_hash
                        FROM kb_chunks
                        WHERE workspace_id = %s
                        """,
                        (workspace_id,),
                    )
                    existing = cur.fetchall()
                    existing_by_key: dict[tuple[str, str], tuple[int, str]] = {}
                    duplicates_to_delete: list[int] = []

                    for r in existing:
                        key = (str(r["source_file"]), str(r["section_title"]))
                        row_id = int(r["id"])
                        if key in existing_by_key:
                            duplicates_to_delete.append(row_id)
                        else:
                            existing_by_key[key] = (row_id, str(r["content_hash"]))

                    if duplicates_to_delete:
                        cur.execute("DELETE FROM kb_chunks WHERE id = ANY(%s)", (duplicates_to_delete,))
                        removed += len(duplicates_to_delete)

                    desired_keys: set[tuple[str, str]] = set()
                    for src, sec, content, content_hash in desired_rows:
                        key = (src, sec)
                        desired_keys.add(key)
                        if key in existing_by_key:
                            row_id, old_hash = existing_by_key[key]
                            if old_hash == content_hash:
                                unchanged += 1
                                continue
                            cur.execute(
                                """
                                UPDATE kb_chunks
                                SET content = %s, content_hash = %s, updated_at = %s
                                WHERE id = %s AND workspace_id = %s
                                """,
                                (content, content_hash, now, row_id, workspace_id),
                            )
                            updated += 1
                        else:
                            cur.execute(
                                """
                                INSERT INTO kb_chunks (
                                    workspace_id, source_file, section_title, content,
                                    content_hash, created_at, updated_at
                                )
                                VALUES (%s, %s, %s, %s, %s, %s, %s)
                                """,
                                (workspace_id, src, sec, content, content_hash, now, now),
                            )
                            added += 1

                    to_remove = [
                        row_id for key, (row_id, _) in existing_by_key.items() if key not in desired_keys
                    ]
                    if to_remove:
                        cur.execute("DELETE FROM kb_chunks WHERE id = ANY(%s)", (to_remove,))
                        removed += len(to_remove)

                    cur.execute(
                        "SELECT COUNT(*) AS cnt FROM kb_chunks WHERE workspace_id = %s",
                        (workspace_id,),
                    )
                    total_chunks = int((cur.fetchone() or {}).get("cnt") or 0)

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
        tokens = build_safe_pg_tsquery_tokens(query)
        if not tokens:
            return []
        fetch_limit = max(top_k, top_k * max(1, candidate_multiplier))
        tsquery_str = " | ".join(tokens)

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT k.id, k.workspace_id, k.source_file, k.section_title,
                           k.content, k.content_hash,
                           ts_rank_cd(k.search_vector, q) AS rank_score
                    FROM kb_chunks k, to_tsquery('english', %s) q
                    WHERE k.workspace_id = %s AND k.search_vector @@ q
                    ORDER BY rank_score DESC, k.id ASC
                    LIMIT %s
                    """,
                    (tsquery_str, workspace_id, fetch_limit),
                )
                rows = cur.fetchall()

        return [
            RetrievedChunk(
                chunk_id=int(r["id"]),
                workspace_id=str(r["workspace_id"] or "default"),
                source_file=str(r["source_file"]),
                section_title=str(r["section_title"]),
                content=str(r["content"]),
                content_hash=str(r["content_hash"]),
                score=round(max(0.0001, float(r["rank_score"] or 0.0) * 10.0), 4),
                citation=f"{r['source_file']}#{r['section_title']}",
            )
            for r in rows
        ]

    def get_kb_status(
        self,
        preview_limit: int = 50,
        workspace_id: str = "default",
    ) -> KnowledgeBaseStatusResponse:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM kb_chunks WHERE workspace_id = %s", (workspace_id,))
                chunk_count = int((cur.fetchone() or {}).get("cnt") or 0)
                cur.execute(
                    """
                    SELECT DISTINCT source_file
                    FROM kb_chunks
                    WHERE workspace_id = %s
                    ORDER BY source_file ASC
                    """,
                    (workspace_id,),
                )
                files = [str(r["source_file"]) for r in cur.fetchall()]
                cur.execute(
                    """
                    SELECT id, workspace_id, source_file, section_title, content, content_hash
                    FROM kb_chunks
                    WHERE workspace_id = %s
                    ORDER BY source_file ASC, id ASC
                    LIMIT %s
                    """,
                    (workspace_id, preview_limit),
                )
                rows = cur.fetchall()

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
            fts5_enabled=True,
            chunks=chunks,
        )

    def is_kb_db_managed(self, workspace_id: str = "default") -> bool:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT kb_db_managed FROM workspaces WHERE workspace_id = %s",
                    (workspace_id,),
                )
                row = cur.fetchone()
        return bool(row["kb_db_managed"]) if row else False

    def list_kb_docs(self, workspace_id: str = "default") -> list[KBDocDetail]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT filename, content, updated_at
                    FROM kb_docs
                    WHERE workspace_id = %s
                    ORDER BY lower(filename) ASC
                    """,
                    (workspace_id,),
                )
                rows = cur.fetchall()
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
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT filename, content, updated_at
                    FROM kb_docs
                    WHERE workspace_id = %s AND filename = %s
                    """,
                    (workspace_id, filename),
                )
                row = cur.fetchone()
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
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO kb_docs (workspace_id, filename, content, updated_at)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (workspace_id, filename) DO UPDATE SET
                        content = EXCLUDED.content,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (workspace_id, filename, content, ts),
                )
                if mark_db_managed:
                    cur.execute(
                        "UPDATE workspaces SET kb_db_managed = TRUE WHERE workspace_id = %s",
                        (workspace_id,),
                    )
            conn.commit()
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
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM kb_docs WHERE workspace_id = %s AND filename = %s",
                    (workspace_id, filename),
                )
                deleted = cur.rowcount > 0
                if mark_db_managed:
                    cur.execute(
                        "UPDATE workspaces SET kb_db_managed = TRUE WHERE workspace_id = %s",
                        (workspace_id,),
                    )
            conn.commit()
        return deleted

    def close(self) -> None:
        self._pool.close()
