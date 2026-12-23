"""Lease-based background outbox worker with exponential backoff, jitter, and DLQ routing."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
import random
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from app.context import ContextEnricher
from app.processing import triage_claim
from app.operations import ClaimLost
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
from app.triage import ModelBudgetExceeded, Triager, redact_provider_secrets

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
        workspace_limit: int = 0,
    ) -> None:
        self.repo = repo
        self.workspace_limit = workspace_limit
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
        self._gmail_retry_at: dict[str, float] = {}
        self._gmail_backoff_lock = threading.Lock()
        self._gmail_max_consecutive_failures = 3
        self._has_enabled_gmail_hint: bool | None = None
        self._stop_event: asyncio.Event | None = None
        self._wakes: list[asyncio.Event] = []
        self._rescan: asyncio.Event | None = None
        self._gmail_changed: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._running = False

    def _notify(self, callback: Callable[[], None]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(callback)
        except RuntimeError:
            # A request may finish concurrently with event loop shutdown.
            pass

    def _wake_workers(self) -> None:
        for wake in self._wakes:
            wake.set()

    def notify_new_work(self) -> None:
        """Wake each consumer independently. One worker cannot clear another's signal."""
        self._notify(self._wake_workers)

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
        try:
            return self._process_claim(worker_id)
        except ClaimLost:
            logger.info("Discarding late result from %s", worker_id)
            return None

    def _process_claim(self, worker_id):
        job, recovered = self.repo.claim_next_queued_job(
            workspace_limit=self.workspace_limit,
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
        try:
            updated, _ = triage_claim(self, job, intake, self.lease_seconds)
            self._emit("event_triaged", updated)
            return updated
        except ClaimLost:
            raise
        except Exception as exc:  # noqa: BLE001
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            raw_exc_str = redact_provider_secrets(str(exc))
            error_msg = redact_provider_secrets(f"{type(exc).__name__}: {raw_exc_str}")
            is_rate_limit = bool(
                getattr(exc, "is_rate_limit", False) or getattr(exc, "status_code", None) == 429
            )
            is_retryable = bool(getattr(exc, "retryable", True)) or is_rate_limit
            new_attempt = job.attempt_count + (0 if isinstance(exc, ModelBudgetExceeded) else 1)

            if is_rate_limit:
                hint = getattr(exc, "retry_after_seconds", None)
                if hint is not None:
                    total_delay = min(86400.0, max(1.0, float(hint))) + max(
                        0.0, self._jitter_fn(1.0)
                    )
                else:
                    total_delay = (15.0, 30.0, 60.0)[min(max(0, new_attempt - 1), 2)]
                next_retry_at = to_utc_iso(utc_now() + timedelta(seconds=total_delay))
                self.repo.pause_provider(job.workspace_id, next_retry_at)

            if is_retryable and new_attempt < job.max_attempts:
                if not is_rate_limit:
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
                    type(exc).__name__,
                )
                updated = self.repo.schedule_retry(
                    event_id=job.event_id,
                    attempt_count=new_attempt,
                    next_retry_at=next_retry_at,
                    error_msg=error_msg,
                    latency_ms=latency_ms,
                    provider=getattr(exc, "provider_name", self.triager.provider_name),
                    claim_token=job.worker_id,
                )
                self._emit("event_queued", updated)
                return updated

            if not is_retryable:
                dlq_reason = f"Non-retryable error ({type(exc).__name__}): {raw_exc_str}"
            else:
                dlq_reason = f"Exhausted max_attempts ({job.max_attempts}) after {type(exc).__name__}: {raw_exc_str}"
            logger.error(
                "Worker %s moving event %s to DLQ: %s",
                worker_id,
                job.event_id,
                type(exc).__name__,
            )
            updated = self.repo.move_to_dlq(
                event_id=job.event_id,
                attempt_count=new_attempt,
                dlq_reason=dlq_reason,
                error_msg=error_msg,
                latency_ms=latency_ms,
                provider=getattr(exc, "provider_name", self.triager.provider_name),
                claim_token=job.worker_id,
            )
            self._emit("event_dlq", updated)
            return updated

    def reset_gmail_backoff(self, workspace_id: str) -> None:
        """Reset consecutive background Gmail failure backoff after manual test/sync or update."""
        with self._gmail_backoff_lock:
            self._gmail_failures.pop(workspace_id, None)
            self._gmail_retry_at.pop(workspace_id, None)

    def notify_gmail_config_changed(self, has_enabled: bool | None = None) -> None:
        """Update idle hint when a workspace configures, enables, disables, or deletes Gmail."""
        self._has_enabled_gmail_hint = has_enabled
        if self._gmail_changed:
            self._notify(self._gmail_changed.set)

    def run_all_workspace_gmail_syncs(self, enabled_rows=None) -> int:
        """Poll every enabled workspace Gmail connector independently with per-workspace backoff."""
        if self.workspace_gmail_poller_builder is None:
            return 0
        if enabled_rows is None:
            enabled_rows = self.repo.list_enabled_connectors("gmail")
        if not enabled_rows:
            self._has_enabled_gmail_hint = False
            return 0

        self._has_enabled_gmail_hint = True
        with ThreadPoolExecutor(max_workers=min(3, len(enabled_rows))) as pool:
            return sum(pool.map(self._sync_connector, enabled_rows))

    def _sync_connector(self, rec):
        with self._gmail_backoff_lock:
            if time.monotonic() < self._gmail_retry_at.get(rec.workspace_id, 0):
                return 0
        secret_to_redact = ""
        try:
            poller, _ = self.workspace_gmail_poller_builder(rec.workspace_id)
            secret_to_redact = poller.app_password
            summary = poller.sync_once(async_mode=True)
            self.reset_gmail_backoff(rec.workspace_id)
            self.repo.update_connector_sync_state(
                rec.workspace_id,
                "gmail",
                last_status="error" if summary.failed else "connected",
                last_error=f"{summary.failed} messages failed. Retry scheduled."
                if summary.failed
                else "",
                last_sync_at=utc_now_iso(),
            )
            return summary.queued_or_triaged
        except Exception as exc:
            safe_err = redact_secret(getattr(exc, "detail", None) or str(exc), secret_to_redact)
            with self._gmail_backoff_lock:
                count = self._gmail_failures.get(rec.workspace_id, 0) + 1
                self._gmail_failures[rec.workspace_id] = count
                if count >= self._gmail_max_consecutive_failures:
                    self._gmail_retry_at[rec.workspace_id] = time.monotonic() + min(
                        900, 60 * 2 ** min(count - 3, 4)
                    )
            self.repo.update_connector_sync_state(
                rec.workspace_id,
                "gmail",
                last_status="error",
                last_error=safe_err,
                last_sync_at=None,
            )
            return 0

    def run_gmail_sync_once(self) -> int:
        """Run one synchronous Gmail IMAP poll cycle; returns count of new items queued/triaged."""
        total = 0
        default_synced_via_db = False
        if self.workspace_gmail_poller_builder is not None:
            enabled = self.repo.list_enabled_connectors("gmail")
            default_synced_via_db = any(r.workspace_id == "default" for r in enabled)
            if enabled:
                total += self.run_all_workspace_gmail_syncs(enabled)
            else:
                self._has_enabled_gmail_hint = False
        if self.gmail_poller is not None and not default_synced_via_db:
            summary = self.gmail_poller.sync_once()
            total += int(summary.queued_or_triaged)
        return total

    async def _gmail_sync_loop(self) -> None:
        assert self._stop_event is not None
        interval = max(1.0, float(self.gmail_auto_sync_interval_seconds))
        assert self._gmail_changed is not None
        while not self._stop_event.is_set():
            self._gmail_changed.clear()
            idle = self.gmail_poller is None and self._has_enabled_gmail_hint is False
            try:
                await asyncio.wait_for(
                    self._gmail_changed.wait(), timeout=max(interval, 300) if idle else interval
                )
                # Restart the regular interval after a settings change.
                continue
            except asyncio.TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            # Re-read enabled connectors. Another instance may have changed the database.
            try:
                await asyncio.to_thread(self.run_gmail_sync_once)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Background Gmail auto-sync failed (%s)", type(exc).__name__)

    async def _monitor_queues(self, delivery_wake: asyncio.Event | None) -> None:
        """Recover missed signals and expired leases with one read per idle interval."""
        assert self._rescan is not None
        cap = self.idle_poll_seconds or self.poll_interval_ms / 1000
        initial = min(1.0, cap)
        delay = initial
        while self._running:
            self._rescan.clear()
            wait = delay
            try:
                triage, delivery = await asyncio.to_thread(self.repo.queue_deadlines)
                now = utc_now()
                for due, signal in (
                    (triage, self._wake_workers),
                    (delivery, delivery_wake.set if delivery_wake else None),
                ):
                    if due is None or signal is None:
                        continue
                    # Older databases may contain UTC timestamps without a timezone.
                    deadline = datetime.fromisoformat(due) if due else now
                    if deadline.tzinfo is None:
                        deadline = deadline.replace(tzinfo=timezone.utc)
                    seconds = (deadline - now).total_seconds()
                    if seconds <= 0:
                        signal()
                        # Another process may hold the workspace lease. Avoid a tight loop.
                        wait = min(wait, initial)
                    else:
                        wait = min(wait, seconds)
            except Exception as exc:
                logger.warning("Queue check failed (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(self._rescan.wait(), timeout=max(0.02, wait))
                delay = initial
            except asyncio.TimeoutError:
                delay = min(cap, delay * 2)

    async def _worker_loop(self, worker_idx: int) -> None:
        worker_id = f"worker-{worker_idx}"
        wake = self._wakes[worker_idx - 1]
        assert self._rescan is not None
        while self._running:
            await wake.wait()
            processed_batch = False
            while self._running:
                wake.clear()
                try:
                    processed = await asyncio.to_thread(self.process_one_job, worker_id)
                except Exception as exc:
                    logger.warning("Unexpected error in %s (%s)", worker_id, type(exc).__name__)
                    break
                if processed is None:
                    break
                processed_batch = True
                if processed.status in ("queued", "dead_letter"):
                    self._rescan.set()
            if processed_batch:
                # The job just drained may have hidden the next scheduled retry.
                self._rescan.set()

    async def start(self, delivery=None) -> None:
        """Start background worker tasks."""
        if self._running:
            return
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._wakes = [asyncio.Event() for _ in range(self.concurrency)]
        self._rescan = asyncio.Event()
        self._gmail_changed = asyncio.Event()
        if delivery is not None:
            delivery.start(self._rescan)
        self._running = True
        self._tasks = [
            asyncio.create_task(self._worker_loop(i + 1), name=f"siftpane-worker-{i + 1}")
            for i in range(self.concurrency)
        ]
        self._tasks.append(
            asyncio.create_task(
                self._monitor_queues(delivery.wake if delivery else None), name="siftpane-queues"
            )
        )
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
        self._wake_workers()
        if self._rescan:
            self._rescan.set()
        if self._gmail_changed:
            self._gmail_changed.set()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()
        self._loop = None
        logger.info("Stopped TriageWorker pool cleanly")
