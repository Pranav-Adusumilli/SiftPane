"""Single guarded provider path for API, retry and worker jobs."""

import logging
import threading

from app.triage import TriageError


def triage_claim(service, job, intake, lease_seconds):
    active_triager, owns_triager = service.triager, False
    stop = threading.Event()
    heartbeat = None

    def renew():
        while not stop.wait(max(0.2, lease_seconds / 3)):
            try:
                if not service.repo.renew_claim(job.event_id, job.worker_id, lease_seconds):
                    return
            except Exception:
                logging.warning("Lease renewal failed for %s", job.event_id)

    try:
        if service.triager_resolver:
            try:
                active_triager, owns_triager = service.triager_resolver(
                    job.workspace_id, service.triager
                )
            except ValueError as exc:
                raise TriageError(
                    "Invalid provider configuration or encryption key", retryable=False
                ) from exc
        if active_triager.provider_name != "deterministic_fallback":
            heartbeat = threading.Thread(target=renew, daemon=True)
            heartbeat.start()
        context = (
            service.context_enricher.enrich(
                intake,
                current_event_id=job.event_id,
                workspace_id=job.workspace_id,
            )
            if service.context_enricher is not None
            else None
        )
        result = active_triager.triage(intake, context=context)
        updated = service.repo.mark_triaged(
            event_id=job.event_id,
            claim_token=job.worker_id,
            decision=result.decision,
            status=result.target_status,
            latency_ms=result.latency_ms,
            provider=result.provider,
            usage=result.usage,
            context_used=context.to_trace_summary()
            if context is not None and result.used_context
            else None,
        )
        if result.fallback_reason:
            service.repo.append_audit_entry(
                job.event_id,
                action="llm_fallback",
                actor=f"triager:{result.provider}",
                details={"reason": result.fallback_reason},
            )
        return updated, result
    except TriageError as exc:
        # The host provider can differ from the provider that failed for this tenant.
        exc.provider_name = active_triager.provider_name
        raise
    finally:
        stop.set()
        if heartbeat:
            heartbeat.join(timeout=1)
        if owns_triager:
            active_triager.close()
