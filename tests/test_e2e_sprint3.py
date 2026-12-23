"""Sprint 3 comprehensive end-to-end multi-channel lifecycle tests."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import socket
import time
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import MagicMock

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import SQLiteEventRepository
from app.events_bus import EventBroadcaster
from app.executors import ActionDispatcher, EmailReplyExecutor, GitHubEscalationExecutor
from app.gmail_poller import GmailImapPoller
from app.main import create_app
from app.models import GmailSyncSummary
from app.notifier import ActionNotifier
from app.pipeline import TriagePipeline
from app.triage import DeterministicFallbackProvider, Triager
from app.worker import TriageWorker


def test_widget_intake_sse_kb_edit_approve_dispatch_and_feedback_loop(tmp_path: Path) -> None:
    db_file = tmp_path / "e2e_widget.db"
    kb_dir = tmp_path / "kb"
    kb_dir.mkdir(parents=True, exist_ok=True)

    dispatched_emails: list[dict[str, object]] = []

    def email_transport(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://api.resend.com/emails"
        body = json.loads(request.content.decode("utf-8"))
        dispatched_emails.append(body)
        return httpx.Response(200, json={"id": f"email_e2e_{len(dispatched_emails)}"})

    repo = SQLiteEventRepository(str(db_file))
    mock_http = httpx.Client(transport=httpx.MockTransport(email_transport))
    dispatcher = ActionDispatcher(
        repo=repo,
        executors=[
            EmailReplyExecutor(
                resend_api_key="re_e2e_test",
                from_address="SiftPane <ops@siftpane.dev>",
                http_client=mock_http,
            )
        ],
    )
    broadcaster = EventBroadcaster(heartbeat_seconds=0.1)
    settings = Settings(
        database_path=str(db_file),
        knowledge_base_dir=str(kb_dir),
        async_intake_enabled=True,
        llm_provider="fallback",
    )
    app = create_app(
        settings=settings,
        repo=repo,
        action_dispatcher=dispatcher,
        broadcaster=broadcaster,
        start_worker=False,
    )

    with closing(repo), mock_http, TestClient(app) as client:
        # Provision isolated workspace
        ws_res = client.post("/workspaces", json={"name": "Widget Tenant"})
        assert ws_res.status_code == 201
        ws = ws_res.json()
        ws_id = ws["workspace_id"]
        headers = {"X-API-Key": ws["api_key"]}

        # Upload workspace KB doc
        kb_res = client.post(
            "/knowledge-base/docs",
            headers=headers,
            json={
                "filename": "growth_packages.md",
                "content": (
                    "# FastAPI Concierge Sprint\n"
                    "Our FastAPI Concierge Onboarding Sprint ranges from $15,000 to $30,000 "
                    "and ships to production in 4-6 weeks."
                ),
            },
        )
        assert kb_res.status_code == 201

        # CORS preflight for widget embed endpoint
        preflight = client.options(ws["intake_path"])
        assert preflight.status_code == 204
        assert preflight.headers.get("access-control-allow-origin") == "*"
        assert "POST" in preflight.headers.get("access-control-allow-methods", "")

        # 1. Submit inquiry via /w/{workspace_id}/intake -> 202 queued + SSE event_queued
        intake_res = client.post(
            ws["intake_path"],
            json={
                "source": "embed_widget",
                "external_id": "widget_lead_100",
                "sender_name": "Nadia Kim",
                "sender_email": "nadia@fintechcore.io",
                "subject": "FastAPI Concierge Onboarding Sprint quote",
                "body": "We want to launch a FastAPI onboarding portal with $22,000 budget within 5 weeks.",
            },
        )
        assert intake_res.status_code == 202
        queued_data = intake_res.json()
        event_id = queued_data["event_id"]
        assert queued_data["status"] == "queued"
        assert any(
            e["type"] == "event_queued"
            and e["event_id"] == event_id
            and e["workspace_id"] == ws_id
            for e in broadcaster.recent_events
        )

        # 2. Drive worker -> needs_approval + KB citation + SSE event_triaged
        processed = app.state.worker.process_one_job("w-e2e-1")
        assert processed is not None
        assert processed.event_id == event_id
        assert processed.status == "needs_approval"
        assert processed.priority == "high"
        assert processed.context_used is not None
        assert any("growth_packages.md" in c for c in processed.context_used.kb_citations)
        assert any(
            e["type"] == "event_triaged"
            and e["event_id"] == event_id
            and e["workspace_id"] == ws_id
            for e in broadcaster.recent_events
        )

        # 3. Human edits draft reply + adds Internal Note -> approves -> outbound dispatches
        edited_reply = (
            "Hi Nadia, thanks for sharing your $22,000 scope! We can start our FastAPI Concierge "
            "Sprint this Monday with concierge onboarding included."
        )
        reviewer_note = "VIP fintech lead — confirm calendar invite directly."
        app_res = client.post(
            f"/events/{event_id}/approve",
            headers=headers,
            json={
                "draft_reply": edited_reply,
                "reviewer": "ops-lead",
                "notes": reviewer_note,
            },
        )
        assert app_res.status_code == 200
        detail = app_res.json()
        assert detail["event"]["status"] == "approved"
        assert detail["event"]["final_reply"] == edited_reply
        assert detail["event"]["review_notes"] == reviewer_note
        assert len(detail["action_executions"]) == 1
        assert detail["action_executions"][0]["action_type"] == "send_email_reply"
        assert detail["action_executions"][0]["status"] == "executed"
        assert detail["action_executions"][0]["external_ref"] == "resend:email_e2e_1"
        assert len(dispatched_emails) == 1
        assert dispatched_emails[0]["to"] == ["nadia@fintechcore.io"]
        assert "concierge onboarding included" in str(dispatched_emails[0]["text"])

        # 4. Feedback example saved & injected on subsequent similar inquiry
        fb_list = client.get("/feedback-examples", headers=headers).json()
        assert fb_list["total"] == 1
        assert fb_list["items"][0]["review_notes"] == reviewer_note

        followup_res = client.post(
            f"{ws['intake_path']}?sync=true", headers=headers,
            json={
                "source": "embed_widget",
                "external_id": "widget_lead_101",
                "sender_name": "Devon Brooks",
                "sender_email": "devon@fintechcore.io",
                "subject": "Concierge FastAPI Onboarding Sprint",
                "body": "Asking about your FastAPI Concierge Onboarding Sprint and timeline options.",
            },
        )
        assert followup_res.status_code == 200
        followup_ev = followup_res.json()["event"]
        assert followup_ev["context_used"]["feedback_example_ids"] == [fb_list["items"][0]["id"]]
        assert followup_ev["context_used"]["sender_history"]["prior_event_count"] == 1
        assert "feedback" in followup_ev["decision"]["next_action"].lower()


def test_reject_flow_blocks_outbound_and_preserves_audit_integrity(tmp_path: Path) -> None:
    app = create_app(
        settings=Settings(
            database_path=str(tmp_path / "reject_e2e.db"),
            async_intake_enabled=False,
        ),
        start_worker=False,
    )

    with TestClient(app) as client:
        res = client.post(
            "/webhooks/intake",
            json={
                "source": "website_form",
                "external_id": "rej_flow_1",
                "sender_email": "buyer@example.com",
                "subject": "Custom mobile app quote",
                "body": "Looking for someone to build a native crypto hardware wallet from scratch.",
            },
        )
        assert res.status_code == 200
        event_id = res.json()["event_id"]

        rej = client.post(
            f"/events/{event_id}/reject",
            json={"reviewer": "security-lead", "reason": "Outside supported service scope"},
        )
        assert rej.status_code == 200
        data = rej.json()
        assert data["event"]["status"] == "rejected"
        assert data["event"]["rejected_by"] == "security-lead"
        assert data["event"]["rejected_at"] is not None
        assert data["event"]["review_notes"] == "Outside supported service scope"
        assert data["event"]["notification_status"] == "not_sent"
        assert data["action_executions"] == []
        actions = [a["action"] for a in data["audit_logs"]]
        assert "rejected" in actions
        assert "approved" not in actions

        # Rejected event cannot later be approved
        approve_after = client.post(f"/events/{event_id}/approve", json={})
        assert approve_after.status_code == 409


def test_github_issue_intake_high_priority_escalation_and_replay_idempotency(tmp_path: Path) -> None:
    gh_calls: list[dict[str, object]] = []

    def gh_transport(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            payload = json.loads(request.content.decode("utf-8"))
            gh_calls.append(payload)
            return httpx.Response(
                201,
                json={"number": 404, "html_url": "https://github.com/acme/ops/issues/404"},
            )
        raise AssertionError(f"Unexpected HTTP call to {request.url}")

    db_file = tmp_path / "gh_e2e.db"
    repo = SQLiteEventRepository(str(db_file))
    mock_http = httpx.Client(transport=httpx.MockTransport(gh_transport))
    dispatcher = ActionDispatcher(
        repo=repo,
        executors=[
            EmailReplyExecutor(http_client=mock_http),
            GitHubEscalationExecutor(
                github_token="ghp_test_secret_token",
                target_repo="acme/ops",
                http_client=mock_http,
            ),
        ],
    )
    gh_secret = "gh_whsec_e2e_test"
    app = create_app(
        settings=Settings(
            database_path=str(db_file),
            github_webhook_secret=gh_secret,
            async_intake_enabled=False,
        ),
        repo=repo,
        action_dispatcher=dispatcher,
        start_worker=False,
    )

    gh_payload = {
        "action": "opened",
        "repository": {"full_name": "acme/customer-portal"},
        "issue": {
            "number": 912,
            "title": "Production HTTP 500 outage crashing EU checkout",
            "body": "Checkout requests return 500 internal error for all EU users since deploy v3.1.",
            "html_url": "https://github.com/acme/customer-portal/issues/912",
            "user": {"login": "oncall-dev"},
            "labels": [{"name": "bug"}, {"name": "production"}],
        },
    }
    raw_bytes = json.dumps(gh_payload).encode("utf-8")
    sig = "sha256=" + hmac.new(gh_secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()

    with closing(repo), mock_http, TestClient(app) as client:
        r1 = client.post(
            "/webhooks/github?sync=true",
            content=raw_bytes,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "issues",
                "X-Hub-Signature-256": sig,
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["outcome"] == "triaged"
        assert d1["event"]["intent"] == "support_bug"
        assert d1["event"]["priority"] == "high"
        event_id = d1["event_id"]

        # Duplicate GitHub redelivery must skip cleanly
        r_dup = client.post(
            "/webhooks/github?sync=true",
            content=raw_bytes,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "issues",
                "X-Hub-Signature-256": sig,
            },
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["outcome"] == "duplicate_skipped"

        # Approve triggers GitHub escalation once
        app_res = client.post(
            f"/events/{event_id}/approve",
            json={"reviewer": "eng-manager"},
        )
        assert app_res.status_code == 200
        execs = app_res.json()["action_executions"]
        gh_exec = [ex for ex in execs if ex["action_type"] == "create_github_issue"]
        assert len(gh_exec) == 1
        assert gh_exec[0]["status"] == "executed"
        assert gh_exec[0]["external_ref"] == "https://github.com/acme/ops/issues/404"
        assert len(gh_calls) == 1

        # Calling dispatcher again cannot create duplicate GitHub issue
        approved_event = repo.get_event(event_id)
        assert approved_event is not None
        dispatcher.run_for_approved_event(approved_event)
        assert len(gh_calls) == 1


def _build_mime_bytes(
    *,
    subject: str | None = None,
    sender: str | None = None,
    message_id: str | None = None,
    plain_text: str | None = None,
    html_text: str | None = None,
) -> bytes:
    msg = EmailMessage()
    if sender is not None:
        msg["From"] = sender
    if subject is not None:
        msg["Subject"] = subject
    if message_id is not None:
        msg["Message-ID"] = message_id
    msg["Date"] = "Fri, 18 Dec 2026 09:00:00 +0000"
    if plain_text is not None and html_text is not None:
        msg.set_content(plain_text)
        msg.add_alternative(html_text, subtype="html")
    elif html_text is not None:
        msg.set_content(html_text, subtype="html")
    elif plain_text is not None:
        msg.set_content(plain_text)
    else:
        msg.set_content("")
    return msg.as_bytes()


def test_gmail_imap_connector_edge_cases_and_socket_resilience(tmp_path: Path) -> None:
    repo = SQLiteEventRepository(str(tmp_path / "gmail_e2e.db"))
    pipeline = TriagePipeline(
        repo=repo,
        triager=Triager(DeterministicFallbackProvider()),
        notifier=ActionNotifier(),
    )

    html_only_bytes = _build_mime_bytes(
        sender="HTML Sender <html@client.io>",
        subject="Project Scope",
        message_id="<msg-html@client.io>",
        html_text="<html><body><p>Hello <b>team</b>, need a $15k web portal.</p></body></html>",
    )
    missing_headers_bytes = _build_mime_bytes(
        plain_text="Minimal inquiry without Subject or From headers.",
    )
    utf8_long_subject = "Café 🚀 Urgent FastAPI MVP Quote " + ("x" * 340)
    utf8_bytes = _build_mime_bytes(
        sender="José Núñez <jose@madridlabs.es>",
        subject=utf8_long_subject,
        message_id="<msg-utf8@madridlabs.es>",
        plain_text="Necesitamos portal FastAPI en 4 semanas, presupuesto $20,000.",
    )

    raw_by_uid = {
        b"1": html_only_bytes,
        b"2": missing_headers_bytes,
        b"3": utf8_bytes,
        b"4": html_only_bytes,  # Duplicate Message-ID inside same batch
        b"5": "SOCKET_ERR",
    }

    class FakeImapClient:
        def login(self, user: str, pwd: str):
            assert user == "owner@gmail.com"
            return ("OK", [b"Logged in"])

        def select(self, mailbox: str, readonly: bool = False):
            assert readonly is True
            return ("OK", [b"5"])

        def search(self, _charset, criteria: str):
            return ("OK", [b"1 2 3 4 5"])

        def fetch(self, msg_num: bytes, _parts: str):
            val = raw_by_uid[msg_num]
            if val == "SOCKET_ERR":
                raise socket.timeout("IMAP socket read timed out with supersecret-app-pw")
            return ("OK", [(b"1 (BODY[] {100})", val)])

        def logout(self):
            return ("BYE", [b"Logged out"])

    poller = GmailImapPoller(
        pipeline=pipeline,
        user="owner@gmail.com",
        app_password="supersecret-app-pw",
        async_mode=False,
        imap_factory=lambda _h, _p: FakeImapClient(),
    )

    try:
        summary = poller.sync_once(limit=10)
        assert summary.fetched == 5
        assert summary.queued_or_triaged == 3
        assert summary.duplicate_skipped == 1
        assert summary.failed == 1

        events, total = repo.list_events(limit=20)
        assert total == 3
        subjects = {e.subject for e in events}
        assert "(no subject)" in subjects
        utf_ev = [e for e in events if e.external_id == "<msg-utf8@madridlabs.es>"][0]
        assert utf_ev.subject is not None
        assert utf_ev.subject.startswith("Café 🚀 Urgent FastAPI MVP Quote")
        assert len(utf_ev.subject) <= 300
        html_ev = [e for e in events if e.external_id == "<msg-html@client.io>"][0]
        assert "Hello team, need a $15k web portal." in html_ev.body
    finally:
        pipeline.close()
        repo.close()


def test_gmail_auto_sync_worker_loop_survives_transient_socket_errors(tmp_path: Path) -> None:
    repo = SQLiteEventRepository(str(tmp_path / "gmail_worker_loop.db"))
    failing_poller = MagicMock()
    calls = 0

    def flaky_sync() -> GmailSyncSummary:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise socket.timeout("transient network blip")
        return GmailSyncSummary(fetched=1, queued_or_triaged=1, duplicate_skipped=0, failed=0)

    failing_poller.sync_once.side_effect = flaky_sync
    worker = TriageWorker(
        repo=repo,
        triager=Triager(DeterministicFallbackProvider()),
        gmail_poller=failing_poller,
        gmail_auto_sync_interval_seconds=1,
    )

    async def _exercise() -> None:
        await worker.start()
        try:
            deadline = time.monotonic() + 4.0
            while calls < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert calls >= 2
            assert worker.status_snapshot().status == "running"
        finally:
            await worker.stop()

    try:
        asyncio.run(_exercise())
    finally:
        repo.close()
