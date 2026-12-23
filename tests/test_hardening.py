"""Tests for idle operation, cross-workspace HTTP state and safe provider backoff."""

import asyncio
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import SQLiteEventRepository
from app.executors import ActionDispatcher, EmailReplyExecutor
from app.main import create_app
from app.models import to_utc_iso, utc_now
from app.ratelimit import DatabaseRateLimiter, RateLimitRule
from app.triage import LLMProviderError, build_llm_provider, tenant_http_client
from app.worker import TriageWorker
from tests.test_reliability import inquiry, make_pipeline


@pytest.fixture
def repo(tmp_path):
    database = SQLiteEventRepository(str(tmp_path / "jobs.sqlite"))
    try:
        yield database
    finally:
        database.close()


def test_idle_pool_shares_one_read_and_recovers_local_wake(repo, monkeypatch):
    p = make_pipeline(repo)
    worker = TriageWorker(repo, p.triager, concurrency=6, idle_poll_seconds=30)
    p.on_work_queued = worker.notify_new_work
    calls = []
    read = repo.queue_deadlines

    def inspect():
        calls.append("read")
        return read()

    monkeypatch.setattr(repo, "queue_deadlines", inspect)
    queries = []
    repo._conn.set_trace_callback(queries.append)

    async def exercise():
        await worker.start(p.delivery)
        try:
            for _ in range(50):
                if calls:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            assert calls == ["read"]
            assert len(queries) == 1 and "delivery_jobs" in queries[0]
            job = p.ingest_event(inquiry())
            for _ in range(80):
                if repo.get_event(job.event_id).status == "needs_approval":
                    return
                await asyncio.sleep(0.01)
            pytest.fail("Local work waited for the periodic monitor")
        finally:
            await asyncio.wait_for(p.delivery.stop(), 1)
            await asyncio.wait_for(worker.stop(), 1)

    asyncio.run(exercise())


def test_restart_honors_lease_and_retry_deadlines(repo):
    p = make_pipeline(repo)
    worker = TriageWorker(repo, p.triager, concurrency=2, idle_poll_seconds=30)
    a = p.ingest_event(inquiry("abandoned"))
    repo.claim_next_queued_job("old", 10)
    b = p.ingest_event(inquiry("retry"))
    now = utc_now()
    lease = to_utc_iso(now + timedelta(seconds=0.15))
    retry = to_utc_iso(now + timedelta(seconds=0.3))
    with repo.transaction() as run:
        run("UPDATE events SET lease_expires_at=? WHERE event_id=?", (lease, a.event_id))
        run("UPDATE events SET next_retry_at=? WHERE event_id=?", (retry, b.event_id))
    assert repo.queue_deadlines() == (lease, None)

    async def exercise():
        await worker.start()
        try:
            for _ in range(80):
                if all(repo.get_event(job.event_id).status == "needs_approval" for job in (a, b)):
                    assert to_utc_iso(utc_now()) >= retry
                    return
                await asyncio.sleep(0.01)
            pytest.fail("Persisted deadlines missed after restart")
        finally:
            await worker.stop()

    asyncio.run(exercise())


def test_final_model_throttle_keeps_other_tenants_running(repo, monkeypatch, caplog):
    p = make_pipeline(repo)
    p.max_attempts = 1
    p.ingest_event(inquiry("final"))
    p.ingest_event(inquiry("later"))
    repo.create_workspace("other", "Other", "other-hash")
    worker = TriageWorker(repo, p.triager)

    def limit(*args, **kwargs):
        raise LLMProviderError("private provider response", status_code=429, retry_after_seconds=90)

    with monkeypatch.context() as m:
        m.setattr(p.triager, "triage", limit)
        assert worker.process_one_job().status == "dead_letter"
    assert "private provider response" not in caplog.text
    assert worker.process_one_job() is None
    assert repo.queue_deadlines()[0] > to_utc_iso(utc_now() + timedelta(seconds=85))
    p.ingest_event(inquiry("other"), workspace_id="other")
    assert worker.process_one_job().workspace_id == "other"


def test_final_delivery_throttle_also_covers_new_approvals(repo):
    calls = []

    def limit(request):
        calls.append(request.headers["Idempotency-Key"])
        return httpx.Response(429, headers={"Retry-After": "90"})

    with httpx.Client(transport=httpx.MockTransport(limit)) as client:
        ex = EmailReplyExecutor(http_client=client, resend_api_key="test")
        p = make_pipeline(repo, ActionDispatcher(repo, [ex]))

        def approve(key):
            job = p.ingest_event(inquiry(key), async_mode=False)
            repo.mark_approved(
                job.event_id,
                "owner",
                None,
                None,
                plan=lambda run, event: p.delivery.plan(run, event, None),
            )

        approve("first")
        with repo.transaction() as run:
            run("UPDATE delivery_jobs SET attempts=3")
        assert p.delivery.process_one()
        assert repo.review_metrics("default")["delivery_by_status"] == {"failed": 1}
        approve("next")
        assert not p.delivery.process_one()
        assert len(calls) == 1
        assert repo.queue_deadlines()[1] > to_utc_iso(utc_now() + timedelta(seconds=85))


def test_tenant_pool_drops_cookies_and_uses_per_call_credentials():
    seen = []

    def respond(request):
        seen.append((request.headers["authorization"], request.headers.get("cookie")))
        return httpx.Response(
            200,
            headers={"Set-Cookie": "session=private; Path=/"},
            json={"choices": [{"message": {"content": "{}"}}]},
        )

    with tenant_http_client(transport=httpx.MockTransport(respond)) as client:
        for key in ("one", "two"):
            provider = build_llm_provider(
                Settings(llm_provider="openai_compatible", llm_api_key=key), http_client=client
            )
            assert provider.complete_json("system", "prompt") == "{}"
            provider.close()
            assert not client.is_closed
    assert seen == [("Bearer one", None), ("Bearer two", None)]


def test_body_limit_includes_streamed_requests_and_preserves_raw_bytes(repo, tmp_path):
    settings = Settings(knowledge_base_dir=str(tmp_path / "kb"), llm_provider="fallback")
    app = create_app(settings, repo=repo, start_worker=False)

    async def chunks():
        yield b" " * 1_000_000
        yield b" " * 1_000_001
        pytest.fail("Read beyond the first oversized chunk")

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as c:
            for path in (
                "/webhooks/intake",
                "/webhooks/email",
                "/w/default/intake",
                "/w/default/webhooks/github",
            ):
                response = await c.post(
                    path, content=chunks(), headers={"content-type": "application/json"}
                )
                assert response.status_code == 413, response.text
                assert response.headers["x-request-id"]
            raw = inquiry().model_dump_json().encode()
            accepted = await c.post(
                "/w/default/intake",
                content=raw.ljust(2_000_000),
                headers={"content-type": "application/json"},
            )
            assert accepted.status_code == 202
            assert (
                await c.post("/w/default/intake", content=raw.ljust(2_000_001))
            ).status_code == 413
            assert repo.inbox_counts("default")["total_events"] == 1

    with TestClient(app):
        asyncio.run(exercise())


def test_rate_window_cleanup_is_bounded(repo, monkeypatch):
    with repo.transaction() as run:
        for i in range(600):
            run("INSERT INTO rate_windows VALUES (?, '[]', 1)", (str(i),))
    monkeypatch.setattr("app.ratelimit.secrets.randbelow", lambda _: 0)
    limiter = DatabaseRateLimiter(repo)
    assert limiter.check_and_record("intake", "active", RateLimitRule(1, 60), 100) == (True, 0)
    with repo.transaction(write=False) as run:
        assert run("SELECT COUNT(*) FROM rate_windows WHERE expires<100").fetchone()[0] == 88
    assert limiter.check_and_record("intake", "active", RateLimitRule(1, 60), 110) == (False, 50)


def test_verified_snapshot_and_restore_include_wal_and_pending_jobs(tmp_path):
    from scripts.sqlite_snapshot import snapshot

    source = tmp_path / "live.db"
    archive = tmp_path / "verified.sqlite"
    restored = tmp_path / "restore.db"
    repo = SQLiteEventRepository(str(source))
    try:
        p = make_pipeline(repo)
        repo.create_workspace("one", "first", "hash")
        repo.update_workspace_llm_config("one", "opaque-config")
        queued = p.ingest_event(inquiry("queued"), workspace_id="one")
        approved = p.ingest_event(inquiry("reviewed"), async_mode=False)
        repo.mark_approved(
            approved.event_id,
            "owner",
            None,
            None,
            plan=lambda run, event: p.delivery.plan(run, event, None),
        )
        assert (tmp_path / "live.db-wal").exists()
        counts = snapshot(source, archive)
        assert counts["events"] == 2
        assert counts["action_executions"] == 1
        p.ingest_event(inquiry("new"))
        with pytest.raises(FileExistsError):
            snapshot(archive, source)
        assert repo.inbox_counts("default")["total_events"] == 2
    finally:
        repo.close()
    assert snapshot(archive, restored) == counts
    recovery = SQLiteEventRepository(str(restored))
    try:
        assert recovery.get_workspace("one").encrypted_llm_config == "opaque-config"
        assert recovery.get_event(queued.event_id, workspace_id="one").status == "queued"
        assert recovery.get_event(queued.event_id) is None
        assert recovery.get_event(approved.event_id).status == "approved"
        assert recovery.list_action_executions(approved.event_id)[0].status == "dry_run"
    finally:
        recovery.close()
    with pytest.raises(FileNotFoundError):
        snapshot(tmp_path / "missing", tmp_path / "empty")
    assert not (tmp_path / "empty").exists()


def test_revoking_key_closes_open_reviewer_stream_before_next_event(repo, tmp_path):
    from app.security import hash_api_key
    from app.team import reviewer_is_active

    app = create_app(
        Settings(admin_api_key="owner", knowledge_base_dir=str(tmp_path / "kb")),
        repo=repo,
        start_worker=False,
    )
    headers = {"X-API-Key": "owner"}
    with TestClient(app) as client:

        def issue():
            return client.post("/team", headers=headers, json={"name": "Reviewer"}).json()["key"]

        reviewer = issue()
        bus = app.state.broadcaster

        async def exercise():
            stream = bus.sse_stream(
                can_read=lambda: reviewer_is_active(repo, "default", hash_api_key(reviewer))
            )
            assert "connected" in await anext(stream)
            bus.publish("event_updated", event_id="first", status="queued")
            assert "first" in await asyncio.wait_for(anext(stream), 1)
            assert client.delete("/team/Reviewer", headers=headers).is_success
            assert issue() != reviewer
            # No further inbox activity should be required to wake a revoked stream.
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(anext(stream), 1)
            assert bus.subscriber_count == 0

        asyncio.run(exercise())


def test_public_demo_hides_host_settings_even_without_admin(repo, tmp_path):
    app = create_app(
        Settings(
            llm_provider="fallback",
            llm_api_key="private-suffix",
            llm_base_url="https://private.example.org/v1",
            public_sandbox_readonly=True,
            github_target_repo="org/secret",
            gmail_imap_user="private@example.org",
            knowledge_base_dir=str(tmp_path / "kb"),
        ),
        repo=repo,
        start_worker=False,
    )
    with TestClient(app) as client:
        runtime = client.get("/settings/runtime")
        connectors = client.get("/connectors")
        assert runtime.is_success and connectors.is_success
        assert not runtime.json()["api_key_configured"]
        assert "private" not in runtime.text + connectors.text
        assert "org/secret" not in connectors.text
        assert connectors.json()["sandbox_readonly"]
        assert client.put("/settings/runtime", json={"llm_model": "modified"}).status_code == 403


def test_idle_read_backoff_stops_at_the_configured_cap(repo, monkeypatch):
    worker = TriageWorker(repo, make_pipeline(repo).triager, idle_poll_seconds=30)
    intervals = []

    async def timeout(waiter, timeout):
        waiter.close()
        intervals.append(timeout)
        if len(intervals) == 7:
            worker._running = False
        raise asyncio.TimeoutError

    async def exercise():
        worker._running = True
        worker._rescan = asyncio.Event()
        monkeypatch.setattr(asyncio, "wait_for", timeout)
        await worker._monitor_queues(None)

    asyncio.run(exercise())
    assert intervals == [1, 2, 4, 8, 16, 30, 30]


def test_synchronous_provider_throttle_is_shared_and_records_tenant_model(
    repo, monkeypatch, tmp_path
):
    calls = []

    def limit(request):
        calls.append(request.headers["authorization"])
        return httpx.Response(
            429, headers={"Retry-After": "90"}, json={"error": {"message": "token limit exceeded"}}
        )

    pooled = tenant_http_client(transport=httpx.MockTransport(limit))
    monkeypatch.setattr("app.main.tenant_http_client", lambda: pooled)
    repo.create_workspace("one", "first", "hash")
    app = create_app(
        Settings(llm_provider="fallback", knowledge_base_dir=str(tmp_path / "kb")),
        repo=repo,
        start_worker=False,
    )
    config = app.state.secret_cipher.encrypt_json(
        {"llm_provider": "openai_compatible", "llm_model": "tenant-model", "llm_api_key": "key"}
    )
    repo.update_workspace_llm_config("one", config)
    with TestClient(app):
        p = app.state.pipeline
        failed = p.ingest_event(inquiry("probe"), workspace_id="one", async_mode=False)
        assert failed.status == "failed"
        assert failed.event.triage_provider == "openai_compatible:tenant-model"
        assert repo.review_metrics("one")["provider_resume_at"] > to_utc_iso(
            utc_now() + timedelta(seconds=85)
        )
        p.ingest_event(inquiry("queued"), workspace_id="one")
        assert app.state.worker.process_one_job() is None
        assert calls == ["Bearer key"]
    assert pooled.is_closed


def test_inbox_counts_one_snapshot_for_empty_and_snoozed_inboxes(repo):
    statements = []
    repo._conn.set_trace_callback(statements.append)
    assert repo.inbox_counts("default")["by_status"] == {}
    assert len(statements) == 1
    job = make_pipeline(repo).ingest_event(inquiry(), async_mode=False)
    with repo.transaction() as run:
        run(
            "INSERT INTO review_queue (event_id,state,due_at) VALUES (?,'snoozed',?)",
            (job.event_id, to_utc_iso(utc_now() + timedelta(hours=1))),
        )
    statements.clear()
    counts = repo.inbox_counts("default")
    assert counts["approval_queue_count"] == 0
    assert counts["by_status"] == {"needs_approval": 1}
    assert len(statements) == 1


def test_abandoned_resend_attempt_is_metered_and_cannot_retry_forever(repo):
    calls = []

    def accept(request):
        calls.append(request)
        return httpx.Response(200, json={"id": "ok"})

    with httpx.Client(transport=httpx.MockTransport(accept)) as client:
        ex = EmailReplyExecutor(http_client=client, resend_api_key="test")
        p = make_pipeline(repo, ActionDispatcher(repo, [ex]))
        p.delivery.limiter = DatabaseRateLimiter(repo)
        p.delivery.per_minute = 1
        receipt = p.ingest_event(inquiry(), async_mode=False)
        repo.mark_approved(
            receipt.event_id,
            "owner",
            None,
            None,
            plan=lambda run, event: p.delivery.plan(run, event, None),
        )
        assert p.delivery.claim()
        with repo.transaction() as run:
            run("UPDATE delivery_jobs SET available_at='2001-01-01'")
        assert not p.delivery.process_one()
        with repo.transaction() as run:
            assert run("SELECT attempts FROM delivery_jobs").fetchone()[0] == 1
            run("UPDATE delivery_jobs SET attempts=4")
            run("UPDATE delivery_pauses SET resume_at='2001-01-01'")
        assert p.delivery.process_one()
        assert repo.list_action_executions(receipt.event_id)[0].status == "uncertain"
        assert not calls


def test_idle_monitor_wakes_persisted_delivery_without_intake(repo):
    calls = []

    def accept(request):
        calls.append(request.headers["Idempotency-Key"])
        return httpx.Response(200, json={"id": "ok"})

    with httpx.Client(transport=httpx.MockTransport(accept)) as client:
        ex = EmailReplyExecutor(http_client=client, resend_api_key="test")
        p = make_pipeline(repo, ActionDispatcher(repo, [ex]))
        receipt = p.ingest_event(inquiry(), async_mode=False)
        repo.mark_approved(
            receipt.event_id,
            "owner",
            None,
            None,
            plan=lambda run, event: p.delivery.plan(run, event, None),
        )
        with repo.transaction() as run:
            run(
                "UPDATE delivery_jobs SET available_at=?",
                (to_utc_iso(utc_now() + timedelta(seconds=0.15)),),
            )
        worker = TriageWorker(repo, p.triager, idle_poll_seconds=30)

        async def exercise():
            await worker.start(p.delivery)
            try:
                for _ in range(80):
                    if calls:
                        return
                    await asyncio.sleep(0.01)
                pytest.fail("Delivery missed its stored deadline")
            finally:
                await p.delivery.stop()
                await worker.stop()

        asyncio.run(exercise())
        assert calls == [receipt.event_id + ":send_email_reply"]
        assert repo.queue_deadlines() == (None, None)
