"""Cross-connection scheduling, intake, reviewer, and provider recovery tests."""

import os
import secrets
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import SQLiteEventRepository
from app.executors import ActionDispatcher, EmailReplyExecutor
from app.gmail_poller import GmailImapPoller
from app.main import create_app
from app.models import IntakeEventRequest
from app.notifier import ActionNotifier
from app.operations import ClaimLost
from app.pipeline import TriagePipeline
from app.rag import KnowledgeBaseIndex, _MAX_CHUNK_CHARS, chunk_markdown_document
from app.ratelimit import DatabaseRateLimiter, RateLimitRule
from app.security import hash_api_key
from app.triage import DeterministicFallbackProvider, Triager
from tests.test_gmail_poller import _FakeImapClient


def inquiry(key="one"):
    return IntakeEventRequest(
        source="website_form",
        external_id=key,
        sender_email="lead@example.com",
        body="Please quote a new site for our $12,000 budget.",
    )


def make_pipeline(repo, dispatcher=None):
    return TriagePipeline(
        repo=repo,
        triager=Triager(DeterministicFallbackProvider()),
        notifier=ActionNotifier(),
        action_dispatcher=dispatcher,
    )


DATABASES = ["sqlite"] + (["postgres"] if os.getenv("SIFTPANE_TEST_POSTGRES_URL") else [])


@pytest.mark.parametrize("database", DATABASES)
def test_shared_limits_fair_claims_and_stale_lease(database, tmp_path):
    # CI uses an empty, disposable PostgreSQL service. Never use the application's DATABASE_URL.
    if database == "postgres":
        from app.db_postgres import PostgresEventRepository

        def connect():
            return PostgresEventRepository(os.environ["SIFTPANE_TEST_POSTGRES_URL"])
    else:

        def connect():
            return SQLiteEventRepository(str(tmp_path / "shared.db"))

    a, b = connect(), connect()
    try:
        # Two freshly started replicas must agree on the initial KB contents.
        kb_dir = tmp_path / "starter"
        kb_dir.mkdir()
        (kb_dir / "pricing.md").write_text(
            "## Pricing\nFirst\n## Pricing\nSecond", encoding="utf-8"
        )
        with ThreadPoolExecutor(2) as pool:
            boot = [pool.submit(KnowledgeBaseIndex(kb_dir, repo).ensure_indexed) for repo in (a, b)]
            for future in boot:
                future.result()
        assert a.count_kb_chunks("default") == b.count_kb_chunks("default") == 2

        prefix = secrets.token_hex(8)
        limits = [DatabaseRateLimiter(a), DatabaseRateLimiter(b)]

        def attempt(i):
            return limits[i % 2].check_and_record("intake", prefix, RateLimitRule(7, 60), 100)

        with ThreadPoolExecutor(10) as pool:
            results = list(pool.map(attempt, range(30)))
        assert results.count((True, 0)) == 7
        assert results.count((False, 60)) == 23
        assert limits[1].check_and_record("intake", prefix, RateLimitRule(7, 60), 160) == (True, 0)
        pipeline = make_pipeline(a)
        for suffix in ("a", "b"):
            ws = prefix + suffix
            a.create_workspace(ws, ws, hash_api_key(ws))
            for index in range(4 if suffix == "a" else 1):
                pipeline.ingest_event(inquiry(str(index)), workspace_id=ws)

        def claim(i):
            return (a, b)[i % 2].claim_next_queued_job("same-name", 30, workspace_limit=1)[0]

        with ThreadPoolExecutor(8) as pool:
            jobs = [job for job in pool.map(claim, range(10)) if job]
        assert sorted(job.workspace_id for job in jobs) == [prefix + "a", prefix + "b"]
        stale = next(j for j in jobs if j.workspace_id.endswith("b"))
        with a.transaction() as run:
            run(
                "UPDATE events SET lease_expires_at='2000-01-01' WHERE event_id=?",
                (stale.event_id,),
            )
        replacement, recovered = b.claim_next_queued_job("same-name", 30, workspace_limit=1)
        assert recovered and replacement.event_id == stale.event_id
        assert stale.worker_id != replacement.worker_id
        result = pipeline.triager.triage(inquiry())

        def finish(job):
            return b.mark_triaged(
                job.event_id,
                result.decision,
                result.target_status,
                1,
                result.provider,
                claim_token=job.worker_id,
            )

        ready = finish(replacement)
        approved = a.mark_approved(
            ready.event_id,
            "reviewer",
            None,
            None,
            workspace_id=ws,
            review_version=ready.review_version,
            plan=lambda execute, event: pipeline.delivery.plan(execute, event, None),
        )
        assert approved.status == "approved"
        with pytest.raises(ClaimLost):
            finish(stale)
        with pytest.raises(ClaimLost):
            a.mark_failed(stale.event_id, "late", 1, "stale", claim_token=stale.worker_id)
        assert b.get_event(stale.event_id, workspace_id=ws).status == "approved"
        assert b.list_action_executions(stale.event_id, workspace_id=ws)[0].status == "dry_run"
        page = a.inbox_page(prefix + "a", None, None, "", None, 2)
        tail = b.inbox_page(prefix + "a", None, None, "", page["next_cursor"], 2)
        assert len({r["event_id"] for r in page["items"] + tail["items"]}) == 4
        assert not tail["next_cursor"]
        assert a.review_metrics(ws)["delivery_by_status"] == {"dry_run": 1}
        # Queued deliveries share a limit across processes and rotate workspaces.
        with httpx.Client(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"id": "accepted"}))
        ) as client:

            def create_delivery(repo):
                ex = EmailReplyExecutor(http_client=client, resend_api_key="fake")
                p = make_pipeline(repo, ActionDispatcher(repo, [ex]))
                p.delivery.limiter = DatabaseRateLimiter(repo)
                p.delivery.per_minute = 1
                return p

            left, right = create_delivery(a), create_delivery(b)
            for i, tenant in enumerate([prefix + "a", prefix + "a", prefix + "b"]):
                message = left.ingest_event(
                    inquiry("mail" + str(i)), workspace_id=tenant, async_mode=False
                ).event
                a.mark_approved(
                    message.event_id,
                    "reviewer",
                    None,
                    None,
                    workspace_id=tenant,
                    plan=lambda run, event: left.delivery.plan(run, event, None),
                )

            def deliver(i):
                return (left, right)[i % 2].delivery.process_one()

            with ThreadPoolExecutor(4) as pool:
                list(pool.map(deliver, range(8)))
            assert a.review_metrics(prefix + "a")["delivery_by_status"] == {
                "executed": 1,
                "pending": 1,
            }
            assert b.review_metrics(prefix + "b")["delivery_by_status"] == {
                "executed": 1,
                "dry_run": 1,
            }
    finally:
        a.close()
        b.close()


def test_forms_named_reviewer_and_private_delivery(tmp_path):
    repo = SQLiteEventRepository(str(tmp_path / "local.db"))
    ws = "ws_0123456789abcdef"
    repo.create_workspace(ws, "Customer", hash_api_key("owner"))
    owner = {"X-API-Key": "owner", "X-Workspace-Id": ws}
    settings = Settings(
        llm_provider="fallback",
        admin_api_key="admin",
        actions_dry_run=False,
        resend_api_key="dummy",
        knowledge_base_dir=str(tmp_path / "kb"),
    )
    app = create_app(settings, repo=repo, start_worker=False)
    path = f"/w/{ws}/intake"
    with TestClient(app) as client:
        form = inquiry().model_dump()
        assert client.post(path + "?sync=true", json=form).status_code == 401
        assert client.post(path + "?force_reprocess=true", json=form).status_code == 401
        receipts = [client.post(path, json=form) for _ in range(10)]
        assert all(
            r.status_code == 202 and set(r.json()) == {"event_id", "status"} for r in receipts
        )
        assert len({r.json()["event_id"] for r in receipts}) == 1
        assert client.post(path, json={**form, "sender_name": "someone else"}).status_code == 409
        assert client.post(path, json={**form, "body": "different body"}).status_code == 409
        form.pop("external_id")
        assert len({client.post(path, json=form).json()["event_id"] for _ in range(2)}) == 2
        assert repo.inbox_counts(ws)["total_events"] == 3
        event = app.state.worker.process_one_job()
        url = "/events/" + event.event_id
        key = client.post("/team", headers=owner, json={"name": "Ana"}).json()["key"]
        headers = {**owner, "X-API-Key": key}
        for auth in (owner, headers):
            assert client.get("/inbox/counts", headers=auth).json()["workspace_name"] == "Customer"
            wrong_workspace = {**auth, "X-Workspace-Id": "ws_fedcba9876543210"}
            assert client.get("/inbox/counts", headers=wrong_workspace).status_code == 403
        assert client.get("/team", headers=headers).status_code == 403
        assert (
            client.get("/inbox", headers={**headers, "X-Workspace-Id": "default"}).status_code
            == 403
        )
        assert client.get(url, headers=headers).json()["action_options"][0]["mode"] == "simulation"
        version = event.review_version
        assert client.post(
            url + "/queue", headers=headers, json={"command": "claim", "review_version": version}
        ).is_success
        assert (
            client.post(
                url + "/approve", headers=headers, json={"review_version": version}
            ).status_code
            == 409
        )
        detail = client.get(url, headers=headers).json()
        assert detail["queue"]["owner"] == "reviewer/Ana"
        sent = client.post(
            url + "/approve",
            headers=headers,
            json={
                "reviewer": "spoof",
                "review_version": detail["event"]["review_version"],
                "actions": ["send_email_reply"],
            },
        )
        assert sent.json()["event"]["approved_by"] == "reviewer/Ana"
        assert sent.json()["action_executions"][0]["status"] == "dry_run"
        assert client.delete("/team/Ana", headers=owner).is_success
        assert client.get(url, headers=headers).status_code == 401
        assert (
            client.post(
                path + "?force_reprocess=true", json=inquiry().model_dump(), headers=owner
            ).status_code
            == 409
        )
    repo.close()


def test_durable_delivery_retry_after_restart(tmp_path):
    path = str(tmp_path / "outbox.db")
    calls = []

    def accept(request):
        calls.append(request.headers["Idempotency-Key"])
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return httpx.Response(200, json={"id": "receipt-1"})

    with httpx.Client(transport=httpx.MockTransport(accept)) as client:

        def startup():
            repo = SQLiteEventRepository(path)
            ex = EmailReplyExecutor(http_client=client, resend_api_key="fake")
            return make_pipeline(repo, ActionDispatcher(repo, [ex]))

        p = startup()
        event = p.ingest_event(inquiry(), async_mode=False).event

        def plan(execute, approved):
            p.delivery.plan(execute, approved, None)

        def fail(execute, approved):
            plan(execute, approved)
            raise RuntimeError("interrupted transaction")

        with pytest.raises(RuntimeError):
            p.repo.mark_approved(event.event_id, "a", None, None, plan=fail)
        assert p.repo.get_event(event.event_id).status == "needs_approval"
        assert not p.repo.list_action_executions(event.event_id)
        p.repo.mark_approved(event.event_id, "a", None, None, plan=plan)
        assert not calls
        p.repo.close()
        p = startup()
        assert p.delivery.process_one()
        assert not p.delivery.process_one()
        with p.repo.transaction() as run:
            run("UPDATE delivery_jobs SET available_at='2000-01-01'")
        # Advancing only the job clock must not bypass the workspace cooldown.
        assert not p.delivery.process_one()
        with p.repo.transaction() as run:
            run("UPDATE delivery_pauses SET resume_at='2000-01-01'")
        assert p.delivery.process_one()
        assert calls == [event.event_id + ":send_email_reply"] * 2
        assert p.repo.list_action_executions(event.event_id)[0].external_ref == "resend:receipt-1"
        assert not p.delivery.process_one()
        p.repo.close()


def test_imap_cursor_failed_uid_restart_and_reset(tmp_path):
    path = str(tmp_path / "gmail.db")
    mailbox = {
        str(
            i
        ).encode(): f"Message-ID: <id{i}@example.com>\r\nFrom: a@example.com\r\n\r\nHi {i}".encode()
        for i in range(1, 26)
    }
    seen = []

    class Imap(_FakeImapClient):
        validity = b"12"

        def response(self, name):
            assert name == "UIDVALIDITY"
            return name, [self.validity]

        def uid(self, command, *args):
            if command == "SEARCH":
                return self.search(None, "ALL")
            assert command == "FETCH" and args[1] == "(BODY.PEEK[])"
            seen.append(args[0])
            if args[0] == b"5" and seen.count(b"5") == 1:
                return "NO", []
            return self.fetch(*args)

    def sync():
        repo = SQLiteEventRepository(path)
        try:
            poller = GmailImapPoller(
                make_pipeline(repo),
                user="test@example.com",
                app_password="dummy",
                imap_factory=lambda *_: Imap(mailbox),
            )
            return poller.sync_once(limit=10)
        finally:
            repo.close()

    assert [sync().queued_or_triaged for _ in range(4)] == [9, 10, 6, 0]
    assert seen.count(b"5") == 2 and len(seen) == 26
    Imap.validity = b"13"
    mailbox.clear()
    mailbox[b"1"] = b"Message-ID: <new@example.com>\r\nFrom: a@example.com\r\n\r\nNew"
    assert sync().queued_or_triaged == 1


def test_github_redelivery_and_reopen_keep_thread(tmp_path):
    repo = SQLiteEventRepository(str(tmp_path / "github.db"))
    app = create_app(
        Settings(llm_provider="fallback", knowledge_base_dir=str(tmp_path / "kb")),
        repo=repo,
        start_worker=False,
    )
    with TestClient(app) as client:

        def deliver(action, delivery):
            return client.post(
                "/webhooks/github",
                headers={"X-GitHub-Event": "issues", "X-GitHub-Delivery": delivery},
                json={
                    "action": action,
                    "repository": {"full_name": "a/b"},
                    "issue": {"number": 42, "title": "Bug", "body": "The API is down"},
                },
            ).json()

        first = deliver("opened", "1")
        assert deliver("opened", "1")["duplicate"]
        reopen = deliver("reopened", "2")
        assert first["event_id"] != reopen["event_id"]
        assert (
            client.get("/events/" + reopen["event_id"]).json()["thread"][0]["event_id"]
            == first["event_id"]
        )
    repo.close()


def test_unique_heading_and_hard_chunk_limit():
    body = "x" * (_MAX_CHUNK_CHARS * 2 + 5)
    chunks = chunk_markdown_document(
        "policy.md", "## Pricing\nOne\n## Pricing\nTwo\n## Long\n" + body
    )
    assert [c[1] for c in chunks[:2]] == ["One", "Two"]
    assert len({c[0] for c in chunks}) == len(chunks)
    assert max(len(c[1]) for c in chunks) <= _MAX_CHUNK_CHARS
    assert "".join(c[1] for c in chunks[2:]) == body


def test_tenant_resend_locked_destination_and_simulated_sample(tmp_path, monkeypatch):
    sent = []

    def fake_send(self, event):
        from app.executors import ExecutorOutcome

        sent.append((self.from_address, self.resend_api_key, event.sender_email))
        return ExecutorOutcome(status="executed", external_ref="resend:tenant")

    monkeypatch.setattr(EmailReplyExecutor, "execute", fake_send)
    repo = SQLiteEventRepository(str(tmp_path / "sender.db"))
    ws = "ws_0123456789abcdef"
    repo.create_workspace(ws, "Acme", hash_api_key("owner"))
    headers = {"X-API-Key": "owner", "X-Workspace-Id": ws}
    settings = Settings(
        llm_provider="fallback",
        admin_api_key="admin",
        actions_dry_run=False,
        encryption_key="test",
        resend_api_key="host",
        knowledge_base_dir=str(tmp_path / "kb"),
    )
    app = create_app(settings, repo=repo, start_worker=False)
    with TestClient(app) as client:

        def configure(key):
            result = client.put(
                "/connectors/resend",
                headers=headers,
                json={"from_address": "team@example.com", "api_key": key, "enabled": True},
            )
            assert result.json()["live"] and key not in result.text

        def submit(key, metadata):
            event = app.state.pipeline.ingest_event(
                inquiry(key).model_copy(update={"metadata": metadata}),
                workspace_id=ws,
                async_mode=False,
            ).event
            return "/events/" + event.event_id

        configure("tenant-before")
        url = submit("real", {})

        def approve(preview):
            return client.post(
                url + "/approve",
                headers=headers,
                json={
                    "review_version": preview["event"]["review_version"],
                    "action_version": preview["action_version"],
                    "actions": ["send_email_reply"],
                },
            )

        preview = client.get(url, headers=headers).json()
        assert preview["action_options"][0]["mode"] == "live"
        assert "tenant-before" not in str(preview)
        configure("tenant-after")
        assert approve(preview).status_code == 409
        assert not sent
        assert approve(client.get(url, headers=headers).json()).is_success
        assert sent == [("team@example.com", "tenant-after", "lead@example.com")]
        url = submit("sample", {"submitted_from": "ui_test_cta"})
        assert (
            approve(client.get(url, headers=headers).json()).json()["action_executions"][0][
                "status"
            ]
            == "dry_run"
        )
        assert len(sent) == 1
        assert client.delete("/connectors/resend", headers=headers).is_success
    repo.close()


def test_per_request_model_budget_and_no_retry_cost(tmp_path, monkeypatch):
    from app.triage import OpenAICompatibleLLMProvider

    calls = []

    def too_big(request):
        calls.append(request.url)
        return httpx.Response(413)

    with httpx.Client(transport=httpx.MockTransport(too_big)) as client:
        provider = OpenAICompatibleLLMProvider(api_key="test", http_client=client)
        monkeypatch.setattr("app.main.build_llm_provider", lambda config: provider)
        repo = SQLiteEventRepository(str(tmp_path / "limit.db"))
        app = create_app(
            Settings(workspace_model_per_min=1, knowledge_base_dir=str(tmp_path / "kb")),
            repo=repo,
            start_worker=False,
        )
        with TestClient(app):
            app.state.pipeline.ingest_event(inquiry("first"))
            app.state.pipeline.ingest_event(inquiry("second"))
            job = app.state.worker.process_one_job()
            assert job.status == "queued" and job.attempt_count == 0 and job.next_retry_at
            assert app.state.worker.process_one_job() is None
            assert len(calls) == 1
        repo.close()


def test_shared_workspace_http_limit(tmp_path):
    repo = SQLiteEventRepository(str(tmp_path / "limit.db"))
    app = create_app(
        Settings(workspace_intake_per_min=1, knowledge_base_dir=str(tmp_path / "kb")),
        repo=repo,
        start_worker=False,
    )
    with TestClient(app) as client:
        assert client.post("/w/default/intake", json=inquiry().model_dump()).status_code == 202
        denied = client.post("/w/default/intake", json=inquiry("second").model_dump())
        assert denied.status_code == 429 and 0 < int(denied.headers["Retry-After"]) <= 60
        assert denied.headers["X-RateLimit-Scope"] == "workspace-intake"
    repo.close()


def test_uncertain_receipt_reconciliation_does_not_resend(tmp_path):
    calls = []

    def missing_receipt(req):
        calls.append(req.url)
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(missing_receipt)) as transport:
        repo = SQLiteEventRepository(str(tmp_path / "uncertain.db"))
        ex = EmailReplyExecutor(http_client=transport, resend_api_key="dummy")
        app = create_app(
            Settings(llm_provider="fallback", knowledge_base_dir=str(tmp_path / "kb")),
            repo=repo,
            action_dispatcher=ActionDispatcher(repo, [ex]),
            start_worker=False,
        )
        with TestClient(app) as client:
            event = app.state.pipeline.ingest_event(inquiry(), async_mode=False).event
            url = "/events/" + event.event_id
            approved = client.post(url + "/approve", json={"review_version": event.review_version})
            assert approved.json()["action_executions"][0]["status"] == "uncertain"
            assert client.post(url + "/replay?force_reprocess=true").json()["status"] == "approved"
            result = {
                "action": "send_email_reply",
                "receipt": "receipt-from-provider",
                "accepted": True,
            }
            assert client.post(url + "/reconcile", json=result).json()["status"] == "executed"
            assert client.post(url + "/reconcile", json=result).status_code == 409
            assert len(calls) == 1
        repo.close()


def test_multipart_intake_with_forwarded_email_headers(tmp_path):
    app = create_app(
        Settings(
            database_path=str(tmp_path / "multipart.db"),
            webhook_secret="local",
            knowledge_base_dir=str(tmp_path / "kb"),
        ),
        start_worker=False,
    )
    with TestClient(app) as client:
        fields = {
            "headers": (
                None,
                "Message-ID: <child@example.com>\r\nReferences: <root@example.com>\r\n",
            ),
            "from": (None, "Customer <a@example.com>"),
            "text": (None, "I need a quote"),
            "attachment1": ("report.txt", b"private file"),
        }
        assert client.post("/webhooks/email", files=fields).status_code == 401
        res = client.post("/webhooks/email", files=fields, headers={"X-Webhook-Secret": "local"})
        assert res.status_code == 202
        event = res.json()["event"]
        assert event["metadata"]["thread_id"] == "<root@example.com>"
        assert event["external_id"] == "<child@example.com>"
        assert "private file" not in res.text


def test_production_requires_config_and_review_revision(tmp_path):
    with pytest.raises(ValueError, match="Production requires"):
        create_app(Settings(app_env="production"), start_worker=False)
    repo = SQLiteEventRepository(str(tmp_path / "revision.db"))
    # Inject the disposable repository after validating the configuration. No network calls.
    settings = Settings(
        app_env="production",
        database_url="postgresql://localhost/siftpane_test",
        admin_api_key="admin",
        encryption_key="key",
        llm_provider="fallback",
        knowledge_base_dir=str(tmp_path / "kb"),
        actions_dry_run=True,
    )
    app = create_app(settings, repo=repo, start_worker=False)
    with TestClient(app) as client:
        assert client.post("/webhooks/intake", json=inquiry().model_dump()).status_code == 503
        assert client.post("/webhooks/github", json={}).status_code == 503
        event = app.state.pipeline.ingest_event(inquiry(), async_mode=False).event
        url = "/events/" + event.event_id
        auth = {"X-API-Key": "admin"}
        assert client.post(url + "/approve", headers=auth, json={}).status_code == 428
        assert client.post(url + "/reject", headers=auth, json={}).status_code == 428
        assert (
            client.post(
                url + "/approve",
                headers=auth,
                json={"review_version": event.review_version, "actions": []},
            ).json()["action_executions"]
            == []
        )
    repo.close()


def test_crashed_smtp_is_not_repeated(tmp_path, monkeypatch):
    calls = []
    repo = SQLiteEventRepository(str(tmp_path / "recovery.db"))
    ex = EmailReplyExecutor(smtp_host="smtp.example.com")
    monkeypatch.setattr(ex, "execute", lambda event: calls.append(event.event_id))
    p = make_pipeline(repo, ActionDispatcher(repo, [ex]))
    event = p.ingest_event(inquiry(), async_mode=False).event
    repo.mark_approved(
        event.event_id,
        "owner",
        None,
        None,
        plan=lambda run, event: p.delivery.plan(run, event, None),
    )
    assert p.delivery.claim()["action"] == "send_email_reply"
    assert p.delivery.claim() is None
    with repo.transaction() as run:
        run("UPDATE delivery_jobs SET available_at='2001-01-01'")
    assert p.delivery.process_one()
    assert repo.list_action_executions(event.event_id)[0].status == "uncertain"
    assert not calls
    repo.close()
