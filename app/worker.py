"""Lease-based background outbox worker with exponential backoff, jitter, and DLQ routing."""

from __future__ import annotations

import asyncio
import logging
import random
import threading
import time
from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from app.context import ContextEnricher
from app.db import EventRepository
from app.events_bus import EventBroadcaster
from app.gmail_poller import redact_secret
from app.models import (
    EventResponse,
    IntakeEventRequest,
    WorkerStatusInfo,
    to_utc_iso,
    utc_now,
    utc_now_iso,
)
from app.triage import Triager

if TYPE_CHECKING:
    from app.gmail_poller import GmailImapPoller

logger = logging.getLogger("triagepulse.worker")


def _default_jitter(base_delay_seconds: float) -> float:
    if base_delay_seconds <= 0.0:
        return 0.0
    return random.uniform(0.0, 0.25 * base_delay_seconds)


class TriageWorker:
    """
    Async-managed lease-based worker pool polling queued & expired-lease events.

    Each worker iteration claims at most one job atomically from the repository,
    releases the DB lock during LLM execution, and transitions results to
    needs_approval/processed, scheduled backoff retry, or dead_letter (DLQ).
    """

    def __init__(
        self,
        repo: EventRepository,
        triager: Triager,
        concurrency: int = 2,
        poll_interval_ms: int = 250,
        idle_poll_seconds: float = 0.0,
        lease_seconds: float = 30.0,
        backoff_base_seconds: float = 1.0,
        jitter_fn: Callable[[float], float] | None = None,
        context_enricher: ContextEnricher | None = None,
        broadcaster: EventBroadcaster | None = None,
        triager_resolver: Callable[[str, Triager], tuple[Triager, bool]] | None = None,
        gmail_poller: GmailImapPoller | None = None,
        gmail_auto_sync_interval_seconds: int = 0,
        workspace_gmail_poller_builder: Callable[[str], tuple[Any, bool]] | None = None,
        gmail_sync_capable: bool = False,
    ) -> None:
        self.repo = repo
        self.triager = triager
        self.concurrency = max(1, concurrency)
        self.poll_interval_ms = max(20, poll_interval_ms)
        self.idle_poll_seconds = max(0.0, float(idle_poll_seconds))
        self.lease_seconds = max(1.0, lease_seconds)
        self.backoff_base_seconds = max(0.0, backoff_base_seconds)
        self._jitter_fn = jitter_fn or _default_jitter
        self.context_enricher = context_enricher
        self.broadcaster = broadcaster
        self.triager_resolver = triager_resolver
        self.gmail_poller = gmail_poller
        self.gmail_auto_sync_interval_seconds = max(0, int(gmail_auto_sync_interval_seconds))
        self.workspace_gmail_poller_builder = workspace_gmail_poller_builder
        self._gmail_sync_capable = bool(
            gmail_sync_capable or workspace_gmail_poller_builder is not None
        )
        self._gmail_failures: dict[str, int] = {}
        self._gmail_backoff_lock = threading.Lock()
        self._gmail_max_consecutive_failures = 3
        self._has_enabled_gmail_hint: bool | None = None
        self._stop_event: asyncio.Event | None = None
        self._wake_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._running = False

    def notify_new_work(self) -> None:
        """Wake sleeping worker tasks immediately when work is queued or requeued."""
        loop = self._loop
        wake = self._wake_event
        if loop is None or wake is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass

    def _schedule_retry_wake(self, delay_seconds: float) -> None:
        loop = self._loop
        wake = self._wake_event
        if loop is None or wake is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(loop.call_later, max(0.05, delay_seconds + 0.05), wake.set)
        except RuntimeError:
            pass

    def _emit(self, event_type: str, event: EventResponse | None) -> None:
        if self.broadcaster is not None and event is not None:
            self.broadcaster.publish(
                event_type,
                event_id=event.event_id,
                status=event.status,
                intent=event.intent,
                priority=event.priority,
                workspace_id=event.workspace_id,
            )

    @staticmethod
    def _event_to_intake(event: EventResponse) -> IntakeEventRequest:
        return IntakeEventRequest(
            source=event.source,
            external_id=event.external_id,
            sender_name=event.sender_name,
            sender_email=event.sender_email,
            subject=event.subject,
            body=event.body,
            metadata=event.metadata,
        )

    def status_snapshot(self) -> WorkerStatusInfo:
        """Return live worker pool status for /metrics."""
        return WorkerStatusInfo(
            status="running" if self._running else "stopped",
            concurrency=self.concurrency,
            poll_interval_ms=self.poll_interval_ms,
        )

    def process_one_job(self, worker_id: str = "worker-manual") -> EventResponse | None:
        """
        Deterministically claim and process at most one eligible job.

        Returns the updated EventResponse if a job was claimed, or None if the queue
        has no ready jobs. Safe to call directly in tests without sleeping.
        """
        job, recovered = self.repo.claim_next_queued_job(
            worker_id=worker_id,
            lease_seconds=self.lease_seconds,
        )
        if job is None:
            return None

        if recovered:
            logger.info("Worker %s recovered expired lease for event %s", worker_id, job.event_id)

        self._emit("event_updated", job)

        intake = self._event_to_intake(job)
        started = time.perf_counter()
        active_triager = self.triager
        owns_triager = False
        if self.triager_resolver is not None:
            active_triager, owns_triager = self.triager_resolver(job.workspace_id, self.triager)
        try:
            context = (
                self.context_enricher.enrich(
                    intake,
                    current_event_id=job.event_id,
                    workspace_id=job.workspace_id,
                )
                if self.context_enricher is not None
                else None
            )
            result = active_triager.triage(intake, context=context)
            updated = self.repo.mark_triaged(
                event_id=job.event_id,
                decision=result.decision,
                status=result.target_status,
                latency_ms=result.latency_ms,
                provider=result.provider,
                usage=result.usage,
                context_used=context.to_trace_summary() if context is not None else None,
            )
            self._emit("event_triaged", updated)
            return updated
        except Exception as exc:  # noqa: BLE001
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            error_msg = f"{type(exc).__name__}: {exc}"
            is_retryable = bool(getattr(exc, "retryable", True))
            new_attempt = job.attempt_count + 1

            if is_retryable and new_attempt < job.max_attempts:
                base_delay = self.backoff_base_seconds * (2 ** (new_attempt - 1))
                jitter = max(0.0, float(self._jitter_fn(base_delay)))
                total_delay = base_delay + jitter
                next_retry_at = to_utc_iso(utc_now() + timedelta(seconds=total_delay))
                logger.warning(
                    "Worker %s scheduling retry %d/%d for %s in %.2fs: %s",
                    worker_id,
                    new_attempt,
                    job.max_attempts,
                    job.event_id,
                    total_delay,
                    error_msg,
                )
                updated = self.repo.schedule_retry(
                    event_id=job.event_id,
                    attempt_count=new_attempt,
                    next_retry_at=next_retry_at,
                    error_msg=error_msg,
                    latency_ms=latency_ms,
                    provider=active_triager.provider_name,
                )
                self._emit("event_queued", updated)
                self._schedule_retry_wake(total_delay)
                return updated

            if not is_retryable:
                dlq_reason = f"Non-retryable error ({type(exc).__name__}): {exc}"
            else:
                dlq_reason = (
                    f"Exhausted max_attempts ({job.max_attempts}) after {type(exc).__name__}: {exc}"
                )
            logger.error(
                "Worker %s moving event %s to DLQ: %s",
                worker_id,
                job.event_id,
                dlq_reason,
            )
            updated = self.repo.move_to_dlq(
                event_id=job.event_id,
                attempt_count=new_attempt,
                dlq_reason=dlq_reason,
                error_msg=error_msg,
                latency_ms=latency_ms,
                provider=active_triager.provider_name,
            )
            self._emit("event_dlq", updated)
            return updated
        finally:
            if owns_triager:
                active_triager.close()

    def reset_gmail_backoff(self, workspace_id: str) -> None:
        """Reset consecutive background Gmail failure backoff after manual test/sync or update."""
        with self._gmail_backoff_lock:
            self._gmail_failures.pop(workspace_id, None)

    def notify_gmail_config_changed(self, has_enabled: bool | None = None) -> None:
        """Update idle hint when a workspace configures, enables, disables, or deletes Gmail."""
        self._has_enabled_gmail_hint = has_enabled

    def run_all_workspace_gmail_syncs(self) -> int:
        """Poll every enabled workspace Gmail connector independently with per-workspace backoff."""
        if self.workspace_gmail_poller_builder is None:
            return 0
        enabled_rows = self.repo.list_enabled_connectors("gmail")
        if not enabled_rows:
            self._has_enabled_gmail_hint = False
            return 0

        self._has_enabled_gmail_hint = True
        total_synced = 0
        for rec in enabled_rows:
            with self._gmail_backoff_lock:
                failures = self._gmail_failures.get(rec.workspace_id, 0)
            if failures >= self._gmail_max_consecutive_failures:
                continue

            secret_to_redact = ""
            try:
                poller, _ = self.workspace_gmail_poller_builder(rec.workspace_id)
                secret_to_redact = getattr(poller, "app_password", "") or ""
                summary = poller.sync_once(async_mode=True)
                total_synced += int(summary.queued_or_triaged)
                with self._gmail_backoff_lock:
                    self._gmail_failures.pop(rec.workspace_id, None)
                self.repo.update_connector_sync_state(
                    rec.workspace_id,
                    "gmail",
                    last_status="connected",
                    last_error="",
                    last_sync_at=utc_now_iso(),
                )
            except Exception as exc:  # noqa: BLE001
                safe_err = redact_secret(
                    getattr(exc, "detail", None) or str(exc),
                    secret_to_redact,
                )
                with self._gmail_backoff_lock:
                    fail_count = self._gmail_failures.get(rec.workspace_id, 0) + 1
                    self._gmail_failures[rec.workspace_id] = fail_count
                logger.warning(
                    "Background Gmail sync failed for workspace %s (%d/%d): %s",
                    rec.workspace_id,
                    fail_count,
                    self._gmail_max_consecutive_failures,
                    safe_err,
                )
                self.repo.update_connector_sync_state(
                    rec.workspace_id,
                    "gmail",
                    last_status="error",
                    last_error=safe_err,
                    last_sync_at=None,
                )
        return total_synced

    def run_gmail_sync_once(self) -> int:
        """Run one synchronous Gmail IMAP poll cycle; returns count of new items queued/triaged."""
        total = 0
        default_synced_via_db = False
        if self.workspace_gmail_poller_builder is not None:
            enabled = self.repo.list_enabled_connectors("gmail")
            default_synced_via_db = any(r.workspace_id == "default" for r in enabled)
            if enabled:
                total += self.run_all_workspace_gmail_syncs()
            else:
                self._has_enabled_gmail_hint = False
        if self.gmail_poller is not None and not default_synced_via_db:
            summary = self.gmail_poller.sync_once()
            total += int(summary.queued_or_triaged)
        return total

    async def _gmail_sync_loop(self) -> None:
        assert self._stop_event is not None
        interval = max(1.0, float(self.gmail_auto_sync_interval_seconds))
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            if self.gmail_poller is None and self._has_enabled_gmail_hint is False:
                continue
            try:
                await asyncio.to_thread(self.run_gmail_sync_once)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Background Gmail auto-sync failed: %s", exc)

    async def _wait_for_stop_or_wake(self, timeout_seconds: float) -> None:
        assert self._stop_event is not None
        if self._wake_event is None:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=timeout_seconds)
            except asyncio.TimeoutError:
                pass
            return

        stop_task = asyncio.create_task(self._stop_event.wait())
        wake_task = asyncio.create_task(self._wake_event.wait())
        try:
            _, pending = await asyncio.wait(
                {stop_task, wake_task},
                timeout=timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except asyncio.CancelledError:
            stop_task.cancel()
            wake_task.cancel()
            raise

    async def _worker_loop(self, worker_idx: int) -> None:
        worker_id = f"worker-{worker_idx}"
        poll_seconds = self.poll_interval_ms / 1000.0
        idle_wait = self.idle_poll_seconds if self.idle_poll_seconds > 0.0 else poll_seconds
        assert self._stop_event is not None

        while not self._stop_event.is_set():
            if self._wake_event is not None:
                self._wake_event.clear()
            try:
                processed = await asyncio.to_thread(self.process_one_job, worker_id)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Unexpected error in %s loop: %s", worker_id, exc)
                processed = None

            if processed is not None and not self._stop_event.is_set():
                # Drain queued backlog immediately before sleeping
                await asyncio.sleep(0)
                continue

            if self._wake_event is not None and self._wake_event.is_set():
                continue

            await self._wait_for_stop_or_wake(idle_wait)

    async def start(self) -> None:
        """Start background worker tasks."""
        if self._running:
            return
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._running = True
        self._tasks = [
            asyncio.create_task(self._worker_loop(i + 1), name=f"siftpane-worker-{i + 1}")
            for i in range(self.concurrency)
        ]
        if self.gmail_auto_sync_interval_seconds > 0 and (
            self.gmail_poller is not None or self._gmail_sync_capable
        ):
            self._tasks.append(
                asyncio.create_task(self._gmail_sync_loop(), name="siftpane-gmail-sync")
            )
            logger.info(
                "Enabled background Gmail auto-sync every %ds",
                self.gmail_auto_sync_interval_seconds,
            )
        logger.info(
            "Started TriageWorker pool (concurrency=%d, poll=%dms, lease=%.1fs)",
            self.concurrency,
            self.poll_interval_ms,
            self.lease_seconds,
        )

    async def stop(self) -> None:
        """Signal workers to stop and wait for any in-flight jobs to finish cleanly."""
        if not self._running:
            return
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()
        self._loop = None
        logger.info("Stopped TriageWorker pool cleanly")
