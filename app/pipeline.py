"""Core orchestration service connecting idempotent outbox, triage, HITL, DLQ, and notifications."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from app.context import ContextEnricher
from app.db import EventNotFoundError, EventRepository
from app.events_bus import EventBroadcaster
from app.executors import ActionDispatcher
from app.models import (
    ALL_STATUSES,
    ApproveRequest,
    DLQRequeueAllResponse,
    DLQRequeueResponse,
    EventDetailResponse,
    EventListResponse,
    EventResponse,
    FeedbackListResponse,
    IntakeEventRequest,
    IntakeResponse,
    MetricsResponse,
    RejectRequest,
    RetryFailedRequest,
    RetryFailedResponse,
    RetryItemResult,
    WorkerStatusInfo,
    normalize_body,
)
from app.notifier import ActionNotifier
from app.triage import Triager

logger = logging.getLogger("triagepulse.pipeline")


class TriagePipeline:
    """Coordinates event intake, outbox queueing, context enrichment, HITL review, DLQ, and retries."""

    def __init__(
        self,
        repo: EventRepository,
        triager: Triager,
        notifier: ActionNotifier,
        max_attempts: int = 3,
        context_enricher: ContextEnricher | None = None,
        action_dispatcher: ActionDispatcher | None = None,
        broadcaster: EventBroadcaster | None = None,
        triager_resolver: Callable[[str, Triager], tuple[Triager, bool]] | None = None,
        on_work_queued: Callable[[], None] | None = None,
    ) -> None:
        self.repo = repo
        self.triager = triager
        self.notifier = notifier
        self.max_attempts = max(1, max_attempts)
        self.context_enricher = context_enricher
        self.action_dispatcher = action_dispatcher or ActionDispatcher(repo)
        self.broadcaster = broadcaster
        self.triager_resolver = triager_resolver
        self.on_work_queued = on_work_queued

    def _emit(self, event_type: str, event: EventResponse) -> None:
        if self.broadcaster is not None:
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

    def _execute_triage(
        self,
        event_id: str,
        intake: IntakeEventRequest,
        workspace_id: str = "default",
    ) -> IntakeResponse:
        started = time.perf_counter()
        active_triager = self.triager
        owns_triager = False
        if self.triager_resolver is not None:
            active_triager, owns_triager = self.triager_resolver(workspace_id, self.triager)
        try:
            context = (
                self.context_enricher.enrich(
                    intake,
                    current_event_id=event_id,
                    workspace_id=workspace_id,
                )
                if self.context_enricher is not None
                else None
            )
            result = active_triager.triage(intake, context=context)
            updated = self.repo.mark_triaged(
                event_id=event_id,
                decision=result.decision,
                status=result.target_status,
                latency_ms=result.latency_ms,
                provider=result.provider,
                usage=result.usage,
                context_used=context.to_trace_summary() if context is not None else None,
            )
            self._emit("event_triaged", updated)
            return IntakeResponse(
                event_id=updated.event_id,
                outcome="triaged",
                duplicate=False,
                status=updated.status,
                message=f"Triaged to '{updated.status}' via {result.provider}.",
                event=updated,
            )
        except Exception as exc:  # noqa: BLE001
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            error_msg = f"{type(exc).__name__}: {exc}"
            logger.warning("Triage failed for event %s: %s", event_id, error_msg)
            updated = self.repo.mark_failed(
                event_id=event_id,
                error_msg=error_msg,
                latency_ms=latency_ms,
                provider=active_triager.provider_name,
            )
            self._emit("event_triaged", updated)
            return IntakeResponse(
                event_id=updated.event_id,
                outcome="failed",
                duplicate=False,
                status="failed",
                message=f"Triage failed safely: {error_msg}",
                event=updated,
            )
        finally:
            if owns_triager:
                active_triager.close()

    def ingest_event(
        self,
        intake: IntakeEventRequest,
        force_reprocess: bool = False,
        async_mode: bool = True,
        workspace_id: str = "default",
    ) -> IntakeResponse:
        """
        Process an incoming webhook payload idempotently within a workspace.

        In async_mode=True (default), new deliveries are persisted as 'queued' and
        returned immediately for background worker processing.
        """
        initial_status = "queued" if async_mode else "processing"
        event, claimed = self.repo.claim_or_get_event(
            intake,
            force_reprocess=force_reprocess,
            initial_status=initial_status,
            max_attempts=self.max_attempts,
            workspace_id=workspace_id,
        )
        if not claimed:
            return IntakeResponse(
                event_id=event.event_id,
                outcome="duplicate_skipped",
                duplicate=True,
                status=event.status,
                message=(
                    f"Duplicate delivery skipped (seen {event.duplicate_count + 1} times); "
                    "existing state preserved."
                ),
                event=event,
            )

        if async_mode:
            self._emit("event_queued", event)
            if self.on_work_queued is not None:
                self.on_work_queued()
            return IntakeResponse(
                event_id=event.event_id,
                outcome="queued",
                duplicate=False,
                status="queued",
                message="Event accepted and queued for asynchronous triage.",
                event=event,
            )

        return self._execute_triage(event.event_id, intake, workspace_id=workspace_id)

    def get_event_detail(
        self,
        event_id: str,
        workspace_id: str = "default",
    ) -> EventDetailResponse:
        """Fetch an event, its audit trail, and outbound action executions."""
        event = self.repo.get_event(event_id, workspace_id=workspace_id)
        if event is None:
            raise EventNotFoundError(f"Event '{event_id}' not found")
        audit_logs = self.repo.get_audit_log(event_id, workspace_id=workspace_id)
        executions = self.repo.list_action_executions(event_id, workspace_id=workspace_id)
        return EventDetailResponse(
            event=event,
            audit_logs=audit_logs,
            action_executions=executions,
        )

    def approve_event(
        self,
        event_id: str,
        payload: ApproveRequest,
        workspace_id: str = "default",
    ) -> EventDetailResponse:
        """Approve event, dispatch notifications, run idempotent executors, and capture feedback."""
        approved = self.repo.mark_approved(
            event_id=event_id,
            approved_by=payload.reviewer,
            final_reply=payload.draft_reply,
            notes=payload.notes,
            workspace_id=workspace_id,
        )
        notification_outcome = self.notifier.dispatch_approved(approved)
        final_event = self.repo.record_notification_result(
            event_id=event_id,
            status=notification_outcome.status,
            detail=notification_outcome.detail,
        )

        executions = self.action_dispatcher.run_for_approved_event(final_event)

        original_reply = approved.decision.draft_reply if approved.decision else ""
        final_reply = approved.final_reply or ""
        if (
            payload.draft_reply is not None
            and normalize_body(final_reply) != normalize_body(original_reply)
        ):
            excerpt = f"{approved.subject or ''}\n{approved.body}".strip()
            self.repo.record_feedback_example(
                event_id=approved.event_id,
                intent=approved.intent,
                priority=approved.priority,
                inquiry_excerpt=excerpt,
                ai_draft_reply=original_reply,
                human_final_reply=final_reply,
                feedback_type="edited_approval",
                reviewer=payload.reviewer,
                review_notes=payload.notes,
                workspace_id=workspace_id,
            )

        audit_logs = self.repo.get_audit_log(event_id, workspace_id=workspace_id)
        self._emit("event_approved", final_event)
        return EventDetailResponse(
            event=final_event,
            audit_logs=audit_logs,
            action_executions=executions,
        )

    def reject_event(
        self,
        event_id: str,
        payload: RejectRequest,
        workspace_id: str = "default",
    ) -> EventDetailResponse:
        """Reject an event without external dispatch, capturing rejection feedback if reasoned."""
        rejected = self.repo.mark_rejected(
            event_id=event_id,
            rejected_by=payload.reviewer,
            reason=payload.reason,
            workspace_id=workspace_id,
        )
        if payload.reason and payload.reason.strip():
            original_reply = rejected.decision.draft_reply if rejected.decision else ""
            excerpt = f"{rejected.subject or ''}\n{rejected.body}".strip()
            self.repo.record_feedback_example(
                event_id=rejected.event_id,
                intent=rejected.intent,
                priority=rejected.priority,
                inquiry_excerpt=excerpt,
                ai_draft_reply=original_reply,
                human_final_reply="",
                feedback_type="rejection",
                reviewer=payload.reviewer,
                review_notes=payload.reason,
                workspace_id=workspace_id,
            )
        audit_logs = self.repo.get_audit_log(event_id, workspace_id=workspace_id)
        executions = self.repo.list_action_executions(event_id, workspace_id=workspace_id)
        self._emit("event_rejected", rejected)
        return EventDetailResponse(
            event=rejected,
            audit_logs=audit_logs,
            action_executions=executions,
        )

    def replay_event(
        self,
        event_id: str,
        force_reprocess: bool = False,
        workspace_id: str = "default",
    ) -> IntakeResponse:
        """Replay a failed event or explicitly force-reprocess an existing event."""
        event, claimed = self.repo.claim_existing_for_replay(
            event_id=event_id,
            force_reprocess=force_reprocess,
            workspace_id=workspace_id,
        )
        if event is None:
            raise EventNotFoundError(f"Event '{event_id}' not found")
        if not claimed:
            return IntakeResponse(
                event_id=event.event_id,
                outcome="duplicate_skipped",
                duplicate=True,
                status=event.status,
                message=(
                    f"Event is in status '{event.status}'; pass force_reprocess=true to replay."
                ),
                event=event,
            )
        return self._execute_triage(
            event.event_id,
            self._event_to_intake(event),
            workspace_id=workspace_id,
        )

    def retry_failed(
        self,
        request: RetryFailedRequest,
        workspace_id: str = "default",
    ) -> RetryFailedResponse:
        """Batch re-run failed events (or explicitly targeted events when force_reprocess=true)."""
        if request.event_ids:
            target_ids = list(dict.fromkeys(request.event_ids))[: request.limit]
            for eid in target_ids:
                if self.repo.get_event(eid, workspace_id=workspace_id) is None:
                    raise EventNotFoundError(f"Event '{eid}' not found")
            force_flag = request.force_reprocess
        else:
            if request.include_reviewed and request.force_reprocess:
                statuses = list(ALL_STATUSES)
            elif request.force_reprocess:
                statuses = ["failed", "processing"]
            else:
                statuses = ["failed"]
            candidates = self.repo.get_events_by_statuses(
                statuses,
                limit=request.limit,
                workspace_id=workspace_id,
            )
            target_ids = [c.event_id for c in candidates]
            force_flag = request.force_reprocess

        results: list[RetryItemResult] = []
        succeeded = 0
        failed = 0
        skipped = 0

        for eid in target_ids:
            outcome_resp = self.replay_event(
                eid,
                force_reprocess=force_flag,
                workspace_id=workspace_id,
            )
            if outcome_resp.outcome == "triaged":
                succeeded += 1
            elif outcome_resp.outcome == "failed":
                failed += 1
            else:
                skipped += 1
            results.append(
                RetryItemResult(
                    event_id=outcome_resp.event_id,
                    outcome=outcome_resp.outcome,
                    status=outcome_resp.status,
                    error_msg=outcome_resp.event.error_msg,
                    latency_ms=outcome_resp.event.latency_ms,
                )
            )

        return RetryFailedResponse(
            retried_count=succeeded + failed,
            succeeded_count=succeeded,
            failed_count=failed,
            skipped_count=skipped,
            results=results,
        )

    def list_dlq(
        self,
        limit: int = 50,
        offset: int = 0,
        workspace_id: str = "default",
    ) -> EventListResponse:
        """Return paginated dead_letter events."""
        items, total = self.repo.list_events(
            status="dead_letter",
            limit=limit,
            offset=offset,
            workspace_id=workspace_id,
        )
        return EventListResponse(items=items, total=total, limit=limit, offset=offset)

    def requeue_dlq_event(
        self,
        event_id: str,
        actor: str = "api",
        workspace_id: str = "default",
    ) -> DLQRequeueResponse:
        """Reset a dead_letter event back to queued."""
        updated = self.repo.requeue_dlq_event(
            event_id,
            actor=actor,
            workspace_id=workspace_id,
        )
        self._emit("event_queued", updated)
        if self.on_work_queued is not None:
            self.on_work_queued()
        return DLQRequeueResponse(
            event_id=updated.event_id,
            status=updated.status,
            message="Dead-letter event requeued for background processing.",
            event=updated,
        )

    def requeue_all_dlq(
        self,
        actor: str = "api",
        limit: int = 500,
        workspace_id: str = "default",
    ) -> DLQRequeueAllResponse:
        """Batch requeue all dead_letter events."""
        event_ids = self.repo.requeue_all_dlq(
            actor=actor,
            limit=limit,
            workspace_id=workspace_id,
        )
        if self.broadcaster is not None:
            for eid in event_ids:
                self.broadcaster.publish(
                    "event_queued",
                    event_id=eid,
                    status="queued",
                    workspace_id=workspace_id,
                )
        if event_ids and self.on_work_queued is not None:
            self.on_work_queued()
        return DLQRequeueAllResponse(requeued_count=len(event_ids), event_ids=event_ids)

    def list_feedback_examples(
        self,
        feedback_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
        workspace_id: str = "default",
    ) -> FeedbackListResponse:
        """Return paginated captured human edits and rejections."""
        items, total = self.repo.list_feedback_examples(
            feedback_type=feedback_type,
            limit=limit,
            offset=offset,
            workspace_id=workspace_id,
        )
        return FeedbackListResponse(items=items, total=total, limit=limit, offset=offset)

    def get_metrics(
        self,
        worker_status: WorkerStatusInfo | None = None,
        workspace_id: str = "default",
    ) -> MetricsResponse:
        """Return pipeline observability, queue, DLQ, and cost telemetry summary."""
        return self.repo.get_metrics(
            active_triage_provider=self.triager.provider_name,
            worker_status=worker_status,
            workspace_id=workspace_id,
        )

    def close(self) -> None:
        """Close underlying provider, notifier, and outbound executor network pools."""
        self.triager.close()
        self.notifier.close()
        self.action_dispatcher.close()
