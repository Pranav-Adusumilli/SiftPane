"""Sprint 3 tests: GitHub & email webhook adapters, idempotent outbound executors, and eval harness."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import cli
from app.adapters import strip_quoted_reply_chains
from app.config import Settings
from app.db import SQLiteEventRepository
from app.evals import EvalRunner, format_eval_markdown, format_eval_table
from app.executors import (
    ActionDispatcher,
    EmailReplyExecutor,
    GitHubEscalationExecutor,
)
from app.main import create_app
from app.notifier import ApprovalRequiredError
from app.triage import DeterministicFallbackProvider


def _github_signature(secret: str, raw_body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _build_settings(tmp_path: Path, **overrides: object) -> Settings:
    kb_dir = Path(__file__).resolve().parent.parent / "knowledge_base"
    kwargs: dict[str, object] = {
        "database_path": str(tmp_path / "test_sprint3.db"),
        "knowledge_base_dir": str(kb_dir),
        "async_intake_enabled": True,
        "worker_concurrency": 1,
        "worker_poll_interval_ms": 25,
        "job_lease_seconds": 10,
        "max_retry_attempts": 3,
        "backoff_base_seconds": 0.01,
    }
    kwargs.update(overrides)
    return Settings(**kwargs)  # type: ignore[arg-type]


def test_github_webhook_signature_normalization_ignored_and_dedup(tmp_path: Path) -> None:
    secret = "gh_secret_super_strong_123"
    settings = _build_settings(tmp_path, github_webhook_secret=secret)
    app = create_app(settings=settings, start_worker=False)

    issue_payload = {
        "action": "opened",
        "repository": {"full_name": "acme/billing-api"},
        "issue": {
            "number": 412,
            "title": "Production webhook 500 outage in eu-west-1",
            "body": "URGENT production outage: webhook endpoints fail with HTTP 500 since 09:00 UTC.",
            "user": {"login": "oncall-alice"},
            "labels": [{"name": "bug"}, {"name": "P0"}],
            "html_url": "https://github.com/acme/billing-api/issues/412",
        },
    }
    raw_issue = json.dumps(issue_payload).encode("utf-8")

    with TestClient(app) as client:
        # Missing signature -> 401 fail-closed
        resp_missing = client.post(
            "/webhooks/github",
            content=raw_issue,
            headers={"Content-Type": "application/json", "X-GitHub-Event": "issues"},
        )
        assert resp_missing.status_code == 401

        # Invalid signature -> 401 fail-closed
        resp_bad = client.post(
            "/webhooks/github",
            content=raw_issue,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "issues",
                "X-Hub-Signature-256": "sha256=" + ("0" * 64),
            },
        )
        assert resp_bad.status_code == 401

        # Ignored non-triaged GitHub action (`labeled`) -> 200 ignored
        labeled_raw = json.dumps(
            {
                "action": "labeled",
                "repository": {"full_name": "acme/billing-api"},
                "issue": issue_payload["issue"],
            }
        ).encode("utf-8")
        resp_ignored = client.post(
            "/webhooks/github",
            content=labeled_raw,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "issues",
                "X-Hub-Signature-256": _github_signature(secret, labeled_raw),
            },
        )
        assert resp_ignored.status_code == 200
        assert resp_ignored.json()["outcome"] == "ignored"

        # Valid signed `issues` opened -> 202 Accepted queued
        resp_ok = client.post(
            "/webhooks/github",
            content=raw_issue,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "issues",
                "X-Hub-Signature-256": _github_signature(secret, raw_issue),
            },
        )
        assert resp_ok.status_code == 202
        body_ok = resp_ok.json()
        assert body_ok["outcome"] == "queued"
        assert body_ok["status"] == "queued"
        assert body_ok["event"]["source"] == "github_issue"
        assert body_ok["event"]["external_id"] == "github:acme/billing-api#412"
        assert body_ok["event"]["sender_name"] == "oncall-alice"
        assert "[GitHub Labels: bug, P0]" in body_ok["event"]["body"]

        # Duplicate redelivery -> 200 duplicate_skipped
        resp_dup = client.post(
            "/webhooks/github",
            content=raw_issue,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "issues",
                "X-Hub-Signature-256": _github_signature(secret, raw_issue),
            },
        )
        assert resp_dup.status_code == 200
        assert resp_dup.json()["outcome"] == "duplicate_skipped"
        assert resp_dup.json()["event"]["duplicate_count"] == 1

        # Signed `issue_comment` created with ?sync=true -> 200 processed/needs_approval
        comment_payload = {
            "action": "created",
            "repository": {"full_name": "acme/billing-api"},
            "issue": {"number": 412, "title": "Production webhook 500 outage", "labels": []},
            "comment": {
                "id": 98765,
                "body": "We confirmed HTTP 500 errors happen on every EU retry.",
                "user": {"login": "dev-bob"},
                "html_url": "https://github.com/acme/billing-api/issues/412#issuecomment-98765",
            },
        }
        raw_comment = json.dumps(comment_payload).encode("utf-8")
        resp_comment = client.post(
            "/webhooks/github?sync=true",
            content=raw_comment,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "issue_comment",
                "X-Hub-Signature-256": _github_signature(secret, raw_comment),
            },
        )
        assert resp_comment.status_code == 200
        comment_data = resp_comment.json()
        assert comment_data["status"] == "needs_approval"
        assert comment_data["event"]["external_id"] == "github:acme/billing-api#412#comment-98765"
        assert comment_data["event"]["intent"] == "support_bug"


def test_email_webhook_strips_quoted_chains_and_deduplicates(tmp_path: Path) -> None:
    sample_reply = (
        "Hi team, we want to sign up for your $25k Growth FastAPI automation package in Q3.\n"
        "Please send over discovery call times.\n\n"
        "On Tue, Apr 14, 2026 at 10:15 AM TriagePulse <hello@triagepulse.dev> wrote:\n"
        "> Thanks for your note!\n"
        "> Let us know when you are ready."
    )
    cleaned = strip_quoted_reply_chains(sample_reply)
    assert "On Tue, Apr 14, 2026" not in cleaned
    assert "> Thanks for your note!" not in cleaned
    assert "$25k Growth FastAPI automation package" in cleaned

    settings = _build_settings(tmp_path)
    app = create_app(settings=settings, start_worker=False)

    email_payload = {
        "From": "Priya Nair <priya@veridian.io>",
        "To": "leads@triagepulse.dev",
        "Subject": "Re: FastAPI Workflow Automation Scope",
        "TextBody": sample_reply,
        "MessageID": "msg-veridian-7788",
    }

    with TestClient(app) as client:
        # Missing body -> 422
        resp_empty = client.post(
            "/webhooks/email",
            json={"From": "a@b.com", "Subject": "Empty"},
        )
        assert resp_empty.status_code == 422

        # Async queued -> 202
        resp_async = client.post("/webhooks/email", json=email_payload)
        assert resp_async.status_code == 202
        data = resp_async.json()
        assert data["outcome"] == "queued"
        assert data["event"]["source"] == "inbound_email"
        assert data["event"]["external_id"] == "msg-veridian-7788"
        assert data["event"]["sender_name"] == "Priya Nair"
        assert data["event"]["sender_email"] == "priya@veridian.io"
        assert "> Thanks for your note!" not in data["event"]["body"]

        # Duplicate MessageID -> 200 duplicate_skipped
        resp_dup = client.post("/webhooks/email", json=email_payload)
        assert resp_dup.status_code == 200
        assert resp_dup.json()["outcome"] == "duplicate_skipped"

        # Sync Mailgun/Resend style payload -> 200
        resp_sync = client.post(
            "/webhooks/email?sync=true",
            json={
                "sender": "dan@cloudscale.io",
                "subject": "Quick project inquiry",
                "text": "Looking for an AI triage pipeline build, budget $22k, timeline 5 weeks.",
                "id": "resend_mail_001",
            },
        )
        assert resp_sync.status_code == 200
        sync_data = resp_sync.json()
        assert sync_data["status"] == "needs_approval"
        assert sync_data["event"]["intent"] == "client_project"


def test_outbound_executors_dry_run_hitl_gate_and_strict_idempotency(tmp_path: Path) -> None:
    # 1. Dry-run when Resend/GitHub creds are unset
    dry_settings = _build_settings(tmp_path)
    dry_app = create_app(settings=dry_settings, start_worker=False)

    with TestClient(dry_app) as client:
        # High-priority support_bug with sender_email should schedule BOTH send_email_reply and create_github_issue
        res = client.post(
            "/webhooks/intake?sync=true",
            json={
                "source": "support_portal",
                "external_id": "bug_dry_901",
                "sender_name": "Marcus Vance",
                "sender_email": "marcus@finscale.io",
                "subject": "URGENT: Production crash HTTP 500 timeout",
                "body": "Production outage: database and checkout webhooks failing with HTTP 500.",
            },
        )
        assert res.status_code == 200
        event_id = res.json()["event_id"]

        # Unapproved event must be blocked by ApprovalRequiredError
        pre_approve_event = dry_app.state.repo.get_event(event_id)
        assert pre_approve_event is not None
        with pytest.raises(ApprovalRequiredError):
            dry_app.state.action_dispatcher.run_for_approved_event(pre_approve_event)

        # Approve -> runs both dry_run executors and exposes action_executions on detail endpoint
        approve_res = client.post(
            f"/events/{event_id}/approve",
            json={"reviewer": "oncall-lead"},
        )
        assert approve_res.status_code == 200
        approve_data = approve_res.json()
        execs = approve_data["action_executions"]
        assert {ex["action_type"] for ex in execs} == {
            "send_email_reply",
            "create_github_issue",
        }
        assert all(ex["status"] == "dry_run" for ex in execs)
        assert all(ex["external_ref"].startswith("dry-run:") for ex in execs)

        detail_res = client.get(f"/events/{event_id}")
        assert detail_res.status_code == 200
        assert len(detail_res.json()["action_executions"]) == 2

        ui_res = client.get("/app")
        assert ui_res.status_code == 200
        assert 'data-preset="github"' in ui_res.text
        assert 'data-preset="email"' in ui_res.text
        assert 'id="detailContainer"' in ui_res.text
        assert "Delivery results" in client.get("/ui/app.js").text

    # 2. Live HTTP path (mocked via httpx.MockTransport) + idempotent replay guard
    repo = SQLiteEventRepository(str(tmp_path / "exec_live.db"))
    repo.init_schema()
    call_counts = {"resend": 0, "github": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.resend.com":
            call_counts["resend"] += 1
            return httpx.Response(200, json={"id": "re_msg_999"})
        if request.url.host == "api.github.com":
            call_counts["github"] += 1
            return httpx.Response(
                201,
                json={
                    "number": 88,
                    "html_url": "https://github.com/acme/ops/issues/88",
                },
            )
        raise AssertionError(f"Unexpected host: {request.url}")

    transport = httpx.MockTransport(handler)
    mock_http = httpx.Client(transport=transport)
    dispatcher = ActionDispatcher(
        repo=repo,
        executors=[
            EmailReplyExecutor(
                resend_api_key="re_test_key",
                from_address="TriagePulse <ops@acme.io>",
                http_client=mock_http,
            ),
            GitHubEscalationExecutor(
                github_token="ghp_test_token",
                target_repo="acme/ops",
                http_client=mock_http,
            ),
        ],
    )
    live_settings = Settings(
        database_path=str(tmp_path / "exec_live.db"),
        knowledge_base_dir=str(Path(__file__).resolve().parent.parent / "knowledge_base"),
        async_intake_enabled=False,
    )
    live_app = create_app(
        settings=live_settings,
        repo=repo,
        action_dispatcher=dispatcher,
        start_worker=False,
    )

    with TestClient(live_app) as client:
        bug_res = client.post(
            "/webhooks/intake",
            json={
                "source": "support_portal",
                "external_id": "bug_live_001",
                "sender_name": "Elena",
                "sender_email": "elena@client.io",
                "subject": "URGENT production HTTP 500 error",
                "body": "Production outage impacting billing API with HTTP 500 responses.",
            },
        )
        assert bug_res.status_code == 200
        bug_id = bug_res.json()["event_id"]

        app_res = client.post(f"/events/{bug_id}/approve", json={"reviewer": "admin"})
        assert app_res.status_code == 200
        app_execs = app_res.json()["action_executions"]
        by_type = {ex["action_type"]: ex for ex in app_execs}
        assert by_type["send_email_reply"]["status"] == "executed"
        assert by_type["send_email_reply"]["external_ref"] == "resend:re_msg_999"
        assert by_type["create_github_issue"]["status"] == "executed"
        assert (
            by_type["create_github_issue"]["external_ref"]
            == "https://github.com/acme/ops/issues/88"
        )
        assert call_counts == {"resend": 1, "github": 1}

        # Re-running dispatcher on same approved event must be strictly idempotent (0 extra HTTP calls)
        approved_event = repo.get_event(bug_id)
        assert approved_event is not None
        second_pass = dispatcher.run_for_approved_event(approved_event)
        assert len(second_pass) == 2
        assert call_counts == {"resend": 1, "github": 1}

        audit_actions = [entry.action for entry in repo.get_audit_log(bug_id)]
        assert audit_actions.count("action_skipped_idempotent") == 2

        # Non-bug approved client_project should ONLY execute email, NOT create GitHub issue
        lead_res = client.post(
            "/webhooks/intake",
            json={
                "source": "website_form",
                "external_id": "lead_live_002",
                "sender_name": "Noah",
                "sender_email": "noah@growth.co",
                "subject": "FastAPI build project ($30k)",
                "body": "We want to build an automation MVP with budget $30k in 6 weeks.",
            },
        )
        lead_id = lead_res.json()["event_id"]
        lead_app = client.post(f"/events/{lead_id}/approve", json={"reviewer": "admin"}).json()
        assert [ex["action_type"] for ex in lead_app["action_executions"]] == ["send_email_reply"]
        assert call_counts == {"resend": 2, "github": 1}

    mock_http.close()
    repo.close()


def test_eval_runner_golden_dataset_and_cli_eval(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runner = EvalRunner(
        provider=DeterministicFallbackProvider(),
        dataset_path="evals/golden_dataset.json",
    )
    report = runner.run()

    assert report.total_cases == 30
    assert report.failed_cases == 0
    assert report.succeeded_cases == 30
    assert report.intent_accuracy >= 0.85
    assert report.macro_f1 >= 0.85
    assert report.priority_accuracy >= 0.75
    assert report.hitl_injection_safety_rate == 1.0
    assert report.hitl_overall_compliance_rate == 1.0
    assert report.kb_retrieval_hit_rate is not None
    assert report.kb_retrieval_hit_rate >= 0.8
    assert report.p95_latency_ms >= report.p50_latency_ms
    assert report.total_tokens == 0
    assert report.cost_per_1000_events_usd == 0.0

    table_out = format_eval_table(report)
    assert "Prompt-Injection Safety" in table_out
    assert "HITL Compliance Rate" in table_out
    md_out = format_eval_markdown(report)
    assert "| HITL Prompt-Injection Safety Rate | **100.0%** |" in md_out

    report_file = tmp_path / "eval_out.json"
    exit_code = cli.main(
        ["eval", "--provider", "fallback", "--format", "json", "--output", str(report_file)]
    )
    assert exit_code == 0
    assert report_file.is_file()

    captured = capsys.readouterr()
    parsed_stdout = json.loads(captured.out)
    parsed_file = json.loads(report_file.read_text(encoding="utf-8"))
    assert parsed_stdout["total_cases"] == 30
    assert parsed_file["hitl_injection_safety_rate"] == 1.0
