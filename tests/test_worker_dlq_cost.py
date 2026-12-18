"""Sprint 1 tests: async 202 intake, lease-based worker, backoff + DLQ, stale leases, migration, and cost telemetry."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, calculate_cost_usd
from app.db import SQLiteEventRepository
from app.main import create_app
from app.models import IntakeEventRequest, to_utc_iso, utc_now
from app.triage import (
    AnthropicLLMProvider,
    DeterministicFallbackProvider,
    GeminiLLMProvider,
    LLMCompletion,
    LLMProvider,
    LLMProviderError,
    OpenAICompatibleLLMProvider,
    TriageOversizedError,
    Triager,
)
from app.worker import TriageWorker


def _project_json(summary: str = "Automated FastAPI portal project") -> str:
    return json.dumps(
        {
            "intent": "client_project",
            "priority": "high",
            "confidence": 0.94,
            "summary": summary,
            "extracted_budget": "$20,000",
            "extracted_timeline": "6 weeks",
            "next_action": "Schedule discovery call",
            "draft_reply": "Hi! Thanks for reaching out about your project.",
            "requires_human_approval": True,
        }
    )


class ScriptedUsageLLMProvider(LLMProvider):
    """Programmable LLM provider yielding responses, errors, and token usage."""

    def __init__(
        self,
        steps: list[LLMCompletion | Exception],
        model_label: str = "gpt-4o-mini",
    ) -> None:
        self._steps = list(steps)
        self._model_label = model_label
        self.call_count = 0

    @property
    def provider_name(self) -> str:
        return f"scripted:{self._model_label}"

    def complete_json(self, system_prompt: str, user_prompt: str) -> str:
        return self.complete_with_usage(system_prompt, user_prompt).text

    def complete_with_usage(self, system_prompt: str, user_prompt: str) -> LLMCompletion:
        del system_prompt, user_prompt
        self.call_count += 1
        step = self._steps.pop(0) if len(self._steps) > 1 else self._steps[0]
        if isinstance(step, Exception):
            raise step
        return step


def test_async_intake_202_and_duplicate_200_and_sync_override(tmp_path: Path) -> None:
    llm = ScriptedUsageLLMProvider([LLMCompletion(text=_project_json(), prompt_tokens=100, completion_tokens=50, total_tokens=150, model_used="gpt-4o-mini")])
    app = create_app(
        settings=Settings(database_path=str(tmp_path / "intake202.db"), async_intake_enabled=True),
        triager=Triager(llm),
        start_worker=False,
    )

    payload = {
        "source": "website_form",
        "external_id": "async_001",
        "sender_name": "Elena",
        "body": "Need FastAPI pipeline with $20,000 budget.",
    }

    with TestClient(app) as client:
        first = client.post("/webhooks/intake", json=payload)
        assert first.status_code == 202
        first_data = first.json()
        assert first_data["outcome"] == "queued"
        assert first_data["status"] == "queued"
        assert first_data["duplicate"] is False
        assert llm.call_count == 0

        # Duplicate immediately returns 200 duplicate_skipped without calling LLM
        dup = client.post("/webhooks/intake", json=payload)
        assert dup.status_code == 200
        dup_data = dup.json()
        assert dup_data["outcome"] == "duplicate_skipped"
        assert dup_data["duplicate"] is True
        assert dup_data["event"]["duplicate_count"] == 1
        assert llm.call_count == 0

        # ?sync=true overrides async intake and returns 200 OK inline
        sync_res = client.post(
            "/webhooks/intake?sync=true",
            json={**payload, "external_id": "sync_002"},
        )
        assert sync_res.status_code == 200
        sync_data = sync_res.json()
        assert sync_data["outcome"] == "triaged"
        assert sync_data["status"] == "needs_approval"
        assert llm.call_count == 1

        metrics = client.get("/metrics").json()
        assert metrics["queue_depth"] == 1
        assert metrics["worker_status"]["status"] == "stopped"


def test_background_worker_claims_queued_jobs_to_completion(tmp_path: Path) -> None:
    app = create_app(
        settings=Settings(
            database_path=str(tmp_path / "bg_worker.db"),
            async_intake_enabled=True,
            worker_concurrency=2,
            worker_poll_interval_ms=30,
        ),
        triager=Triager(DeterministicFallbackProvider()),
        start_worker=True,
    )

    with TestClient(app) as client:
        r1 = client.post(
            "/webhooks/intake",
            json={
                "source": "website_form",
                "external_id": "bg_proj_1",
                "body": "Build a SaaS MVP with $25,000 budget in 6 weeks.",
            },
        )
        r2 = client.post(
            "/webhooks/intake",
            json={
                "source": "website_form",
                "external_id": "bg_spam_2",
                "body": "Buy 50,000 guaranteed backlinks and crypto signals!",
            },
        )
        assert r1.status_code == 202
        assert r2.status_code == 202
        id1 = r1.json()["event_id"]
        id2 = r2.json()["event_id"]

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            m = client.get("/metrics").json()
            if m["queue_depth"] == 0 and m["processing_count"] == 0:
                break
            time.sleep(0.05)

        m_final = client.get("/metrics").json()
        assert m_final["queue_depth"] == 0
        assert m_final["processing_count"] == 0
        assert m_final["worker_status"]["status"] == "running"
        assert m_final["worker_status"]["concurrency"] == 2

        ev1 = client.get(f"/events/{id1}").json()["event"]
        ev2 = client.get(f"/events/{id2}").json()["event"]
        assert ev1["status"] == "needs_approval"
        assert ev1["intent"] == "client_project"
        assert ev2["status"] == "processed"
        assert ev2["intent"] == "spam"


def test_exponential_backoff_and_retry_recovery_deterministic(tmp_path: Path) -> None:
    db_path = str(tmp_path / "backoff.db")
    repo = SQLiteEventRepository(db_path)
    llm = ScriptedUsageLLMProvider(
        [
            LLMProviderError("429 Too Many Requests", retryable=True),
            LLMCompletion(
                text=_project_json("Recovered after backoff"),
                prompt_tokens=200,
                completion_tokens=100,
                total_tokens=300,
                model_used="gpt-4o-mini",
            ),
        ]
    )
    triager = Triager(llm)
    worker = TriageWorker(
        repo=repo,
        triager=triager,
        concurrency=1,
        poll_interval_ms=50,
        lease_seconds=30.0,
        backoff_base_seconds=5.0,
        jitter_fn=lambda base: 0.5 if base > 0 else 0.0,
    )

    try:
        intake = IntakeEventRequest(
            source="email",
            external_id="retry_backoff_1",
            body="Need a custom SaaS MVP, budget $15k.",
        )
        ev, claimed = repo.claim_or_get_event(intake, initial_status="queued", max_attempts=3)
        assert claimed is True

        # Attempt 1 fails -> scheduled for backoff retry in ~5.5s
        after_fail = worker.process_one_job("worker-1")
        assert after_fail is not None
        assert after_fail.status == "queued"
        assert after_fail.attempt_count == 1
        assert after_fail.next_retry_at is not None
        assert "429 Too Many Requests" in (after_fail.error_msg or "")

        # Not eligible yet before next_retry_at
        assert worker.process_one_job("worker-1") is None

        # Fast-forward next_retry_at into the past cleanly
        past_iso = to_utc_iso(utc_now() - timedelta(seconds=1))
        with repo._lock:
            with repo._conn:
                repo._conn.execute(
                    "UPDATE events SET next_retry_at = ? WHERE event_id = ?",
                    (past_iso, ev.event_id),
                )

        # Attempt 2 succeeds
        after_ok = worker.process_one_job("worker-1")
        assert after_ok is not None
        assert after_ok.status == "needs_approval"
        assert after_ok.attempt_count == 1
        assert after_ok.next_retry_at is None
        assert after_ok.total_tokens == 300

        actions = [a.action for a in repo.get_audit_log(ev.event_id)]
        assert "retry_scheduled" in actions
        assert "triage_completed" in actions
    finally:
        repo.close()


def test_max_attempts_exhausted_dlq_and_requeue_and_poison_pill(tmp_path: Path) -> None:
    llm = ScriptedUsageLLMProvider(
        [
            LLMProviderError("503 Service Unavailable", retryable=True),
            LLMProviderError("503 Service Unavailable", retryable=True),
            LLMProviderError("503 Service Unavailable", retryable=True),
            LLMCompletion(
                text=_project_json("Recovered from DLQ"),
                prompt_tokens=150,
                completion_tokens=75,
                total_tokens=225,
                model_used="gpt-4o-mini",
            ),
        ]
    )
    settings = Settings(
        database_path=str(tmp_path / "dlq.db"),
        async_intake_enabled=True,
        max_retry_attempts=3,
        backoff_base_seconds=0.0,
    )
    app = create_app(settings=settings, triager=Triager(llm), start_worker=False)

    with TestClient(app) as client:
        res = client.post(
            "/webhooks/intake",
            json={"source": "email", "external_id": "dlq_1", "body": "Quote for AI system"},
        )
        assert res.status_code == 202
        event_id = res.json()["event_id"]
        worker: TriageWorker = app.state.worker

        # Attempts 1 and 2 stay queued; attempt 3 exhausts max_attempts -> dead_letter
        assert worker.process_one_job("w1").status == "queued"  # type: ignore[union-attr]
        assert worker.process_one_job("w1").status == "queued"  # type: ignore[union-attr]
        dead = worker.process_one_job("w1")
        assert dead is not None
        assert dead.status == "dead_letter"
        assert dead.attempt_count == 3
        assert "Exhausted max_attempts (3)" in (dead.dlq_reason or "")

        dlq_list = client.get("/dlq").json()
        assert dlq_list["total"] == 1
        assert dlq_list["items"][0]["event_id"] == event_id
        assert dlq_list["items"][0]["attempt_count"] == 3

        assert client.get("/metrics").json()["dlq_count"] == 1

        # Requeue single DLQ event -> resets attempt_count=0 & status=queued
        requeue_res = client.post(f"/dlq/{event_id}/requeue")
        assert requeue_res.status_code == 200
        requeued_ev = requeue_res.json()["event"]
        assert requeued_ev["status"] == "queued"
        assert requeued_ev["attempt_count"] == 0
        assert requeued_ev["dlq_reason"] is None

        # Next worker pass succeeds
        recovered = worker.process_one_job("w1")
        assert recovered is not None
        assert recovered.status == "needs_approval"
        assert client.get("/metrics").json()["dlq_count"] == 0

        # Non-retryable poison-pill error skips retries and lands straight in dead_letter
        poison_res = client.post(
            "/webhooks/intake",
            json={"source": "email", "external_id": "poison_1", "body": "Trigger poison pill"},
        )
        poison_id = poison_res.json()["event_id"]
        llm._steps = [TriageOversizedError("Poison oversized payload")]
        poison_done = worker.process_one_job("w1")
        assert poison_done is not None
        assert poison_done.status == "dead_letter"
        assert poison_done.attempt_count == 1
        assert "Non-retryable error" in (poison_done.dlq_reason or "")

        # Batch requeue all DLQ
        batch_res = client.post("/dlq/requeue-all").json()
        assert batch_res["requeued_count"] == 1
        assert batch_res["event_ids"] == [poison_id]


def test_stale_lease_recovery(tmp_path: Path) -> None:
    db_path = str(tmp_path / "lease.db")
    repo = SQLiteEventRepository(db_path)
    worker = TriageWorker(
        repo=repo,
        triager=Triager(DeterministicFallbackProvider()),
        concurrency=1,
        lease_seconds=30.0,
    )

    try:
        intake = IntakeEventRequest(
            source="support_portal",
            external_id="lease_1",
            body="URGENT: Production outage HTTP 500 across all regions.",
        )
        ev, _ = repo.claim_or_get_event(intake, initial_status="queued")

        # Simulate a crashed worker leaving status='processing' with an expired lease
        expired_iso = to_utc_iso(utc_now() - timedelta(seconds=45))
        with repo._lock:
            with repo._conn:
                repo._conn.execute(
                    """
                    UPDATE events
                    SET status = 'processing',
                        worker_id = 'crashed-worker-99',
                        lease_expires_at = ?
                    WHERE event_id = ?
                    """,
                    (expired_iso, ev.event_id),
                )

        recovered = worker.process_one_job("worker-recovery-2")
        assert recovered is not None
        assert recovered.status == "needs_approval"
        assert recovered.intent == "support_bug"
        assert recovered.priority == "high"
        assert recovered.lease_expires_at is None
        assert recovered.worker_id is None

        audit = repo.get_audit_log(ev.event_id)
        lease_recovered_entries = [a for a in audit if a.action == "lease_recovered"]
        assert len(lease_recovered_entries) == 1
        assert lease_recovered_entries[0].details["previous_worker_id"] == "crashed-worker-99"
    finally:
        repo.close()


def test_token_and_usd_cost_telemetry_and_provider_parsing(tmp_path: Path) -> None:
    # 1. Verify OpenAI, Anthropic, and Gemini usage extractors & pricing math
    def _openai_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": _project_json()}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
            },
        )

    def _anthropic_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={
                "model": "claude-3-5-haiku-latest",
                "content": [{"type": "text", "text": _project_json()}],
                "usage": {"input_tokens": 2000, "output_tokens": 400},
            },
        )

    def _gemini_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={
                "modelVersion": "gemini-2.5-flash",
                "candidates": [{"content": {"parts": [{"text": _project_json()}]}}],
                "usageMetadata": {
                    "promptTokenCount": 1200,
                    "candidatesTokenCount": 300,
                    "totalTokenCount": 1500,
                },
            },
        )

    oa = OpenAICompatibleLLMProvider(
        api_key="k",
        http_client=httpx.Client(transport=httpx.MockTransport(_openai_handler)),
    ).triage(IntakeEventRequest(source="email", body="Build app"))
    assert oa.usage.total_tokens == 1500
    assert oa.usage.estimated_cost_usd == pytest.approx(
        calculate_cost_usd("gpt-4o-mini", 1000, 500)
    )

    ant = AnthropicLLMProvider(
        api_key="k",
        http_client=httpx.Client(transport=httpx.MockTransport(_anthropic_handler)),
    ).triage(IntakeEventRequest(source="email", body="Build app"))
    assert ant.usage.prompt_tokens == 2000
    assert ant.usage.completion_tokens == 400
    assert ant.usage.total_tokens == 2400
    assert ant.usage.estimated_cost_usd == pytest.approx(
        calculate_cost_usd("claude-3-5-haiku-latest", 2000, 400)
    )

    gem = GeminiLLMProvider(
        api_key="k",
        http_client=httpx.Client(transport=httpx.MockTransport(_gemini_handler)),
    ).triage(IntakeEventRequest(source="email", body="Build app"))
    assert gem.usage.total_tokens == 1500
    assert gem.usage.estimated_cost_usd == pytest.approx(
        calculate_cost_usd("gemini-2.5-flash", 1200, 300)
    )

    # Unknown model & deterministic fallback default safely to $0.0
    assert calculate_cost_usd("some-local-llama-3", 5000, 2000) == 0.0
    fb = DeterministicFallbackProvider().triage(
        IntakeEventRequest(source="email", body="Build MVP with $15,000 budget")
    )
    assert fb.usage.total_tokens == 0
    assert fb.usage.estimated_cost_usd == 0.0

    # 2. Aggregate token & USD cost telemetry via GET /metrics
    llm = ScriptedUsageLLMProvider(
        [
            LLMCompletion(
                text=_project_json("Lead 1"),
                prompt_tokens=1_000_000,
                completion_tokens=0,
                total_tokens=1_000_000,
                model_used="gpt-4o-mini",  # $0.15
            ),
            LLMCompletion(
                text=_project_json("Lead 2"),
                prompt_tokens=0,
                completion_tokens=500_000,
                total_tokens=500_000,
                model_used="gpt-4o-mini",  # $0.30
            ),
        ]
    )
    app = create_app(
        settings=Settings(database_path=str(tmp_path / "cost_metrics.db"), async_intake_enabled=False),
        triager=Triager(llm),
        start_worker=False,
    )
    with TestClient(app) as client:
        client.post("/webhooks/intake", json={"source": "email", "external_id": "c1", "body": "Lead 1"})
        client.post("/webhooks/intake", json={"source": "email", "external_id": "c2", "body": "Lead 2"})

        metrics = client.get("/metrics").json()
        assert metrics["total_tokens"] == 1_500_000
        assert metrics["total_cost_usd"] == pytest.approx(0.45)
        assert metrics["avg_cost_per_event_usd"] == pytest.approx(0.225)


def test_legacy_sqlite_migration_preserves_existing_data(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(legacy_db)
    try:
        conn.executescript(
            """
            CREATE TABLE events (
                event_id TEXT PRIMARY KEY,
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
            INSERT INTO events (
                event_id, source, body, normalized_body, status, created_at, updated_at
            ) VALUES (
                'legacy_event_001', 'email', 'Hello legacy', 'Hello legacy', 'needs_approval',
                '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    # Opening SQLiteEventRepository must migrate cleanly without dropping legacy rows
    repo = SQLiteEventRepository(str(legacy_db))
    try:
        migrated = repo.get_event("legacy_event_001")
        assert migrated is not None
        assert migrated.body == "Hello legacy"
        assert migrated.status == "needs_approval"
        assert migrated.attempt_count == 0
        assert migrated.max_attempts == 3
        assert migrated.total_tokens == 0
        assert migrated.estimated_cost_usd == 0.0
    finally:
        repo.close()
