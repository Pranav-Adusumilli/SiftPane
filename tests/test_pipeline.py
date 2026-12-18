"""End-to-end pytest suite covering idempotency, schema validation, HITL, spam, and retry-failed."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import SQLiteEventRepository
from app.main import create_app
from app.models import EventResponse, TriageDecision
from app.notifier import ActionNotifier, ApprovalRequiredError, NotificationChannel
from app.triage import DeterministicFallbackProvider, LLMProvider, LLMProviderError, Triager


class CountingMockLLMProvider(LLMProvider):
    """Programmable mock LLM provider for testing retries, failures, and call counts."""

    def __init__(self, responses: list[str | Exception]) -> None:
        self._responses = list(responses)
        self.call_count = 0

    @property
    def provider_name(self) -> str:
        return "mock_llm"

    def complete_json(self, system_prompt: str, user_prompt: str) -> str:
        del system_prompt, user_prompt
        self.call_count += 1
        item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(item, Exception):
            raise item
        return item


class SpyNotificationChannel(NotificationChannel):
    """Captures outbound approval-gated notifications in memory for assertions."""

    def __init__(self) -> None:
        self.dispatched: list[tuple[str, str]] = []

    @property
    def channel_name(self) -> str:
        return "spy_channel"

    def dispatch(self, event: EventResponse, reply_text: str) -> str:
        self.dispatched.append((event.event_id, reply_text))
        return "Spy captured dispatch"


def _valid_project_json(**overrides: object) -> str:
    payload: dict[str, object] = {
        "intent": "client_project",
        "priority": "high",
        "confidence": 0.93,
        "summary": "Enterprise automation project inquiry with $25k budget and 6-week timeline.",
        "extracted_budget": "$25,000",
        "extracted_timeline": "6 weeks",
        "next_action": "Review scope and send approved discovery call invite.",
        "draft_reply": "Hi Elena, thanks for reaching out! Let's schedule a discovery call.",
        "requires_human_approval": True,
    }
    payload.update(overrides)
    return json.dumps(payload)


@pytest.fixture()
def test_env(tmp_path: Path) -> Iterator[tuple[TestClient, SpyNotificationChannel, Path]]:
    db_file = tmp_path / "triagepulse_test.db"
    spy = SpyNotificationChannel()
    settings = Settings(
        database_path=str(db_file),
        llm_provider="fallback",
        async_intake_enabled=False,
    )
    app = create_app(
        settings=settings,
        triager=Triager(DeterministicFallbackProvider()),
        notifier=ActionNotifier(channels=[spy]),
        start_worker=False,
    )
    with TestClient(app) as client:
        yield client, spy, db_file


def test_sqlite_uses_wal_mode(tmp_path: Path) -> None:
    db_file = tmp_path / "wal_check.db"
    repo = SQLiteEventRepository(str(db_file))
    try:
        health = repo.health_check()
        assert health["backend"] == "sqlite"
        assert health["journal_mode"].lower() == "wal"
    finally:
        repo.close()


def test_idempotency_and_deduplication_skips_llm_and_notifier(tmp_path: Path) -> None:
    mock_llm = CountingMockLLMProvider([_valid_project_json()])
    spy = SpyNotificationChannel()
    app = create_app(
        settings=Settings(database_path=str(tmp_path / "idem.db"), async_intake_enabled=False),
        triager=Triager(mock_llm),
        notifier=ActionNotifier(channels=[spy]),
        start_worker=False,
    )

    payload = {
        "source": "website_form",
        "external_id": "lead-99",
        "sender_name": "Elena Rostova",
        "sender_email": "elena@northstar.io",
        "subject": "Automation MVP",
        "body": "We need an AI lead triage system. Budget $25,000, timeline 6 weeks.",
    }
    whitespace_variant = {
        **payload,
        "body": "  We need an AI   lead triage system.\r\nBudget $25,000, timeline 6 weeks.  ",
    }

    with TestClient(app) as client:
        first = client.post("/webhooks/intake", json=payload)
        assert first.status_code == 200
        first_data = first.json()
        assert first_data["outcome"] == "triaged"
        assert first_data["duplicate"] is False
        assert first_data["status"] == "needs_approval"
        assert mock_llm.call_count == 1
        assert len(spy.dispatched) == 0

        # Exact duplicate delivery
        second = client.post("/webhooks/intake", json=payload)
        assert second.status_code == 200
        second_data = second.json()
        assert second_data["outcome"] == "duplicate_skipped"
        assert second_data["duplicate"] is True
        assert second_data["event_id"] == first_data["event_id"]
        assert second_data["event"]["duplicate_count"] == 1
        assert mock_llm.call_count == 1  # Never re-ran LLM
        assert len(spy.dispatched) == 0

        # Whitespace-normalized duplicate delivery
        third = client.post("/webhooks/intake", json=whitespace_variant)
        assert third.status_code == 200
        third_data = third.json()
        assert third_data["outcome"] == "duplicate_skipped"
        assert third_data["event"]["duplicate_count"] == 2
        assert mock_llm.call_count == 1

        # Distinct external_id produces distinct event_id
        distinct = client.post("/webhooks/intake", json={**payload, "external_id": "lead-100"})
        assert distinct.status_code == 200
        assert distinct.json()["event_id"] != first_data["event_id"]
        assert mock_llm.call_count == 2

        metrics = client.get("/metrics").json()
        assert metrics["total_events"] == 2
        assert metrics["duplicate_skip_count"] == 2
        assert metrics["total_deliveries_received"] == 4


@pytest.mark.parametrize(
    "bad_output",
    [
        "{not valid json at all",
        "",
        json.dumps(
            {
                "intent": "unknown_bucket",  # invalid enum
                "priority": "high",
                "confidence": 0.9,
                "summary": "Valid summary",
                "next_action": "Reply",
                "draft_reply": "Hello",
                "requires_human_approval": True,
            }
        ),
        json.dumps(
            {
                "intent": "client_project",
                "priority": "high",
                "confidence": 1.75,  # > 1.0 violates constraint
                "summary": "Valid summary",
                "next_action": "Reply",
                "draft_reply": "Hello",
                "requires_human_approval": True,
            }
        ),
        json.dumps(
            {
                "intent": "client_project",
                "priority": "high",
                "confidence": 0.8,
                "summary": "x" * 241,  # exceeds 240 char limit
                "next_action": "Reply",
                "draft_reply": "Hello",
                "requires_human_approval": True,
            }
        ),
        LLMProviderError("Simulated upstream 503"),
    ],
)
def test_schema_validation_and_llm_failures_recorded_safely(
    tmp_path: Path,
    bad_output: str | Exception,
) -> None:
    mock_llm = CountingMockLLMProvider([bad_output])
    spy = SpyNotificationChannel()
    app = create_app(
        settings=Settings(database_path=str(tmp_path / "fail.db"), async_intake_enabled=False),
        triager=Triager(mock_llm),
        notifier=ActionNotifier(channels=[spy]),
        start_worker=False,
    )

    with TestClient(app) as client:
        resp = client.post(
            "/webhooks/intake",
            json={
                "source": "email",
                "external_id": "bad_001",
                "body": "Please quote a FastAPI project.",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["outcome"] == "failed"
        assert body["status"] == "failed"
        assert body["event"]["error_msg"]
        assert body["event"]["latency_ms"] >= 0.0
        assert len(spy.dispatched) == 0


def test_markdown_json_repair_succeeds_for_valid_schema(tmp_path: Path) -> None:
    fenced_with_trailing_comma = (
        "Here is the classification:\n"
        "```json\n"
        "{\n"
        '  "intent": "support_bug",\n'
        '  "priority": "high",\n'
        '  "confidence": 0.89,\n'
        '  "summary": "Production login endpoint returning HTTP 500.",\n'
        '  "extracted_budget": null,\n'
        '  "extracted_timeline": "ASAP",\n'
        '  "next_action": "Inspect auth service logs",\n'
        '  "draft_reply": "Hi, our engineering team is investigating the 500 error now.",\n'
        '  "requires_human_approval": true,\n'
        "}\n"
        "```"
    )
    mock_llm = CountingMockLLMProvider([fenced_with_trailing_comma])
    app = create_app(
        settings=Settings(database_path=str(tmp_path / "repair.db"), async_intake_enabled=False),
        triager=Triager(mock_llm),
        notifier=ActionNotifier(channels=[SpyNotificationChannel()]),
        start_worker=False,
    )

    with TestClient(app) as client:
        resp = client.post(
            "/webhooks/intake",
            json={"source": "support_portal", "external_id": "bug_1", "body": "Login gives 500"},
        )
        data = resp.json()
        assert data["outcome"] == "triaged"
        assert data["status"] == "needs_approval"
        assert data["event"]["intent"] == "support_bug"


def test_hitl_approval_and_rejection_flow_and_notifier_gate(
    test_env: tuple[TestClient, SpyNotificationChannel, Path],
) -> None:
    client, spy, _ = test_env

    # 1. Client inquiry lands in needs_approval (never auto-dispatched)
    intake_res = client.post(
        "/webhooks/intake",
        json={
            "source": "website_form",
            "external_id": "proj_1",
            "sender_name": "Maya Lin",
            "sender_email": "maya@veridian.ai",
            "subject": "AI Portal Build",
            "body": "We want to build an AI customer portal with a $30,000 budget in 8 weeks.",
        },
    )
    assert intake_res.status_code == 200
    ev = intake_res.json()["event"]
    event_id = ev["event_id"]
    assert ev["status"] == "needs_approval"
    assert ev["intent"] == "client_project"
    assert ev["priority"] == "high"
    assert ev["decision"]["extracted_budget"] == "$30,000"
    assert ev["decision"]["extracted_timeline"] == "in 8 weeks"
    assert len(spy.dispatched) == 0

    # Guardrail check: direct dispatch before approval must raise ApprovalRequiredError
    notifier = ActionNotifier(channels=[spy])
    with pytest.raises(ApprovalRequiredError):
        notifier.dispatch_approved(EventResponse.model_validate(ev))

    # 2. Approve with an edited draft_reply
    edited_reply = "Hi Maya, thanks for sharing your $30k scope! Are you free Tuesday at 2pm?"
    approve_res = client.post(
        f"/events/{event_id}/approve",
        json={
            "draft_reply": edited_reply,
            "reviewer": "alice@company.com",
            "notes": "Qualified enterprise lead",
        },
    )
    assert approve_res.status_code == 200
    approved_ev = approve_res.json()["event"]
    assert approved_ev["status"] == "approved"
    assert approved_ev["approved_by"] == "alice@company.com"
    assert approved_ev["approved_at"] is not None
    assert approved_ev["final_reply"] == edited_reply
    assert approved_ev["notification_status"] == "dispatched"
    assert spy.dispatched == [(event_id, edited_reply)]

    # Audit log captures full lifecycle
    actions = [entry["action"] for entry in approve_res.json()["audit_logs"]]
    assert "event_received" in actions
    assert "triage_completed" in actions
    assert "approved" in actions
    assert "notification_dispatched" in actions

    # Duplicate approve must fail cleanly with 409 without re-notifying
    second_approve = client.post(f"/events/{event_id}/approve", json={})
    assert second_approve.status_code == 409
    assert len(spy.dispatched) == 1

    # 3. Rejection flow on second inquiry
    bug_res = client.post(
        "/webhooks/intake",
        json={
            "source": "email",
            "external_id": "bug_reject",
            "sender_name": "Sam",
            "body": "Minor typo on footer page, not urgent.",
        },
    )
    bug_id = bug_res.json()["event_id"]
    reject_res = client.post(
        f"/events/{bug_id}/reject",
        json={"reviewer": "bob@company.com", "reason": "Duplicate internal note"},
    )
    assert reject_res.status_code == 200
    rejected_ev = reject_res.json()["event"]
    assert rejected_ev["status"] == "rejected"
    assert rejected_ev["rejected_by"] == "bob@company.com"
    assert rejected_ev["rejected_at"] is not None
    assert rejected_ev["review_notes"] == "Duplicate internal note"
    assert len(spy.dispatched) == 1  # Still only the approved event


def test_spam_auto_archived_with_empty_draft_reply(
    test_env: tuple[TestClient, SpyNotificationChannel, Path],
) -> None:
    client, spy, _ = test_env

    resp = client.post(
        "/webhooks/intake",
        json={
            "source": "website_form",
            "external_id": "spam_77",
            "subject": "Rank #1 on Google overnight!",
            "body": (
                "I noticed your website is not ranking on Google! Buy 50,000 guaranteed "
                "backlinks and join our crypto trading bot today!"
            ),
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    ev = data["event"]
    assert ev["intent"] == "spam"
    assert ev["status"] == "processed"
    assert ev["decision"]["draft_reply"] == ""
    assert ev["decision"]["requires_human_approval"] is False
    assert len(spy.dispatched) == 0

    # Spam cannot be approved
    approve_spam = client.post(f"/events/{ev['event_id']}/approve", json={})
    assert approve_spam.status_code == 409


def test_retry_failed_and_force_reprocess_and_metrics(tmp_path: Path) -> None:
    # First call fails validation; second call succeeds!
    mock_llm = CountingMockLLMProvider(
        [
            '{"bad": "schema"}',
            _valid_project_json(summary="Recovered project lead after retry"),
        ]
    )
    spy = SpyNotificationChannel()
    app = create_app(
        settings=Settings(database_path=str(tmp_path / "retry.db"), async_intake_enabled=False),
        triager=Triager(mock_llm),
        notifier=ActionNotifier(channels=[spy]),
        start_worker=False,
    )

    with TestClient(app) as client:
        first = client.post(
            "/webhooks/intake",
            json={
                "source": "email",
                "external_id": "retry_1",
                "body": "Need custom FastAPI pipeline.",
            },
        )
        assert first.json()["status"] == "failed"
        event_id = first.json()["event_id"]

        metrics_before = client.get("/metrics").json()
        assert metrics_before["failure_count"] == 1
        assert metrics_before["failure_rate"] == 1.0

        # Retry failed recovers event into needs_approval
        retry_res = client.post("/retry-failed")
        assert retry_res.status_code == 200
        retry_data = retry_res.json()
        assert retry_data["retried_count"] == 1
        assert retry_data["succeeded_count"] == 1
        assert retry_data["failed_count"] == 0
        assert retry_data["results"][0]["status"] == "needs_approval"

        metrics_after = client.get("/metrics").json()
        assert metrics_after["failure_count"] == 0
        assert metrics_after["failure_rate"] == 0.0
        assert metrics_after["by_status"]["needs_approval"] == 1
        assert metrics_after["by_intent"]["client_project"] == 1
        assert metrics_after["avg_latency_ms"] >= 0.0

        # Replay without force_reprocess skips reviewed/triaged event
        calls_before = mock_llm.call_count
        skip_replay = client.post(f"/events/{event_id}/replay")
        assert skip_replay.status_code == 200
        assert skip_replay.json()["outcome"] == "duplicate_skipped"
        assert mock_llm.call_count == calls_before

        # Replay WITH force_reprocess=true intentionally re-runs triage
        forced = client.post(f"/events/{event_id}/replay?force_reprocess=true")
        assert forced.status_code == 200
        assert forced.json()["outcome"] == "triaged"
        assert forced.json()["event"]["reprocess_count"] == 2
        assert mock_llm.call_count == calls_before + 1


def test_dashboard_ui_and_event_filters(
    test_env: tuple[TestClient, SpyNotificationChannel, Path],
) -> None:
    client, _, _ = test_env

    client.post(
        "/webhooks/intake",
        json={
            "source": "website_form",
            "external_id": "f1",
            "body": "Looking to build a SaaS MVP with $15,000 budget.",
        },
    )
    client.post(
        "/webhooks/intake",
        json={
            "source": "website_form",
            "external_id": "f2",
            "body": "Buy 10k guaranteed backlinks for your website SEO!",
        },
    )

    ui = client.get("/")
    assert ui.status_code == 200
    assert "SiftPane" in ui.text

    filtered = client.get("/events", params={"status": "needs_approval", "intent": "client_project"})
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 1
    assert filtered.json()["items"][0]["intent"] == "client_project"

    # Strict TriageDecision enforces non-empty draft_reply on non-spam approval items
    with pytest.raises(ValueError):
        TriageDecision(
            intent="client_project",
            priority="medium",
            confidence=0.8,
            summary="Missing reply",
            next_action="Follow up",
            draft_reply="   ",
            requires_human_approval=True,
        )
