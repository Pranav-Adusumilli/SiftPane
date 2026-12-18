"""Sprint 3 concurrency, burst load, DLQ recovery, SSE disconnect, and frontend contract tests."""

from __future__ import annotations

import asyncio
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import SQLiteEventRepository
from app.events_bus import EventBroadcaster
from app.main import create_app
from app.triage import DeterministicFallbackProvider, LLMProvider, LLMProviderError, Triager


class _FlakyTimeoutProvider(LLMProvider):
    """Simulates transient 5xx/timeout errors across attempts before failing to DLQ."""

    def __init__(self) -> None:
        self.calls = 0

    @property
    def provider_name(self) -> str:
        return "flaky_mock"

    def complete_json(self, system_prompt: str, user_prompt: str) -> str:
        del system_prompt, user_prompt
        self.calls += 1
        raise LLMProviderError("HTTP 503 Upstream Timeout", retryable=True)


def test_concurrent_burst_load_3_workspaces_no_sqlite_locks_and_sse_isolation(tmp_path: Path) -> None:
    db_file = tmp_path / "burst.db"
    broadcaster = EventBroadcaster(heartbeat_seconds=0.2)
    settings = Settings(
        database_path=str(db_file),
        async_intake_enabled=True,
        worker_concurrency=2,
        worker_poll_interval_ms=20,
        rate_limit_enabled=False,
        llm_provider="fallback",
    )
    app = create_app(settings=settings, broadcaster=broadcaster, start_worker=True)

    with TestClient(app) as client:
        workspaces = []
        for idx in range(3):
            r = client.post("/workspaces", json={"name": f"Burst WS {idx}"})
            assert r.status_code == 201
            workspaces.append(r.json())

        def submit_one(i: int) -> tuple[str, int, str]:
            ws = workspaces[i % 3]
            resp = client.post(
                ws["intake_path"],
                json={
                    "source": "embed_widget",
                    "external_id": f"burst_{i}",
                    "sender_name": f"Lead {i}",
                    "sender_email": f"lead{i}@burstcorp{i % 3}.io",
                    "subject": f"Burst inquiry #{i}",
                    "body": f"Custom portal project #{i}, budget $18,000, launch in 5 weeks.",
                },
            )
            return ws["workspace_id"], resp.status_code, resp.json()["event_id"]

        with ThreadPoolExecutor(max_workers=10) as pool:
            submitted = list(pool.map(submit_one, range(25)))

        assert len(submitted) == 25
        assert all(code == 202 for _, code, _ in submitted)

        # Wait cleanly for active background workers to drain all 25 queued jobs
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            pending_total = 0
            for ws in workspaces:
                m = client.get("/metrics", headers={"X-API-Key": ws["api_key"]}).json()
                pending_total += m["queue_depth"] + m["processing_count"]
            if pending_total == 0:
                break
            time.sleep(0.05)

        total_completed = 0
        for ws in workspaces:
            hdr = {"X-API-Key": ws["api_key"]}
            m = client.get("/metrics", headers=hdr).json()
            assert m["queue_depth"] == 0
            assert m["processing_count"] == 0
            assert m["failure_count"] == 0
            assert m["dlq_count"] == 0
            ev_list = client.get("/events?limit=100", headers=hdr).json()
            assert ev_list["total"] == m["total_events"]
            assert all(item["workspace_id"] == ws["workspace_id"] for item in ev_list["items"])
            assert all(item["status"] == "needs_approval" for item in ev_list["items"])
            total_completed += m["total_events"]

        assert total_completed == 25

        # Verify broadcaster tagged every queued/triaged event cleanly to its workspace
        triaged_events = [
            e for e in broadcaster.recent_events if e.get("type") == "event_triaged"
        ]
        assert len(triaged_events) == 25
        ws_ids = {ws["workspace_id"] for ws in workspaces}
        assert all(e["workspace_id"] in ws_ids for e in triaged_events)


def test_dlq_retry_exhaustion_recovery_without_duplicate_actions(tmp_path: Path) -> None:
    db_file = tmp_path / "dlq_recovery.db"
    flaky = _FlakyTimeoutProvider()
    settings = Settings(
        database_path=str(db_file),
        async_intake_enabled=True,
        max_retry_attempts=2,
        backoff_base_seconds=0.0,
        rate_limit_enabled=False,
    )
    app = create_app(settings=settings, triager=Triager(flaky), start_worker=False)

    with TestClient(app) as client:
        r = client.post(
            "/webhooks/intake",
            json={
                "source": "website_form",
                "external_id": "dlq_recover_1",
                "sender_name": "Claire",
                "sender_email": "claire@scaleops.io",
                "subject": "Custom Automation Build",
                "body": "Need custom FastAPI automation platform, budget $24,000.",
            },
        )
        assert r.status_code == 202
        event_id = r.json()["event_id"]

        # Attempt 1 -> scheduled retry (queued, attempt_count=1)
        j1 = app.state.worker.process_one_job("w-dlq-1")
        assert j1 is not None and j1.status == "queued" and j1.attempt_count == 1

        # Attempt 2 -> exhausts max_attempts=2 -> dead_letter
        j2 = app.state.worker.process_one_job("w-dlq-2")
        assert j2 is not None and j2.status == "dead_letter"
        assert "Exhausted max_attempts" in (j2.dlq_reason or "")
        assert flaky.calls == 2

        # Swap to healthy provider & requeue via API
        app.state.worker.triager = Triager(DeterministicFallbackProvider())
        req_res = client.post(f"/dlq/{event_id}/requeue")
        assert req_res.status_code == 200
        assert req_res.json()["status"] == "queued"

        # Worker processes requeued item -> needs_approval
        j3 = app.state.worker.process_one_job("w-dlq-3")
        assert j3 is not None and j3.status == "needs_approval"

        # Approve once -> action executes exactly once
        app_res = client.post(f"/events/{event_id}/approve", json={"reviewer": "ops"})
        assert app_res.status_code == 200
        execs = app_res.json()["action_executions"]
        assert len(execs) == 1
        assert execs[0]["action_type"] == "send_email_reply"
        assert app.state.repo.get_metrics("deterministic_fallback").dlq_count == 0


def test_sse_abrupt_disconnect_pruning_and_reconnect_safety() -> None:
    broadcaster = EventBroadcaster(max_queue_size=16, heartbeat_seconds=0.05)

    async def _run() -> None:
        received_survivor: list[dict[str, object]] = []

        async def _survivor(sub_id: int) -> None:
            async with broadcaster.subscribe() as queue:
                while len(received_survivor) < 3 or sub_id == -1:
                    item = await asyncio.wait_for(queue.get(), timeout=2.0)
                    if item is None:
                        break
                    if sub_id == 0:
                        received_survivor.append(item)
                    if item.get("event_id") == "evt_final":
                        break

        async def _drop_soon() -> None:
            async with broadcaster.subscribe() as queue:
                await asyncio.sleep(0.02)
                # Abrupt exit / cancellation before any event read
                del queue

        survivor_tasks = [asyncio.create_task(_survivor(i)) for i in range(3)]
        dropper_tasks = [asyncio.create_task(_drop_soon()) for _ in range(3)]

        # Wait until all 6 subscribers are registered
        for _ in range(40):
            if broadcaster.subscriber_count == 6:
                break
            await asyncio.sleep(0.005)

        # Also inject a stale closed-loop subscriber directly to verify dead-loop pruning
        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        stale_q: asyncio.Queue[dict[str, object] | None] = asyncio.Queue()
        with broadcaster._lock:
            broadcaster._subscribers.add((closed_loop, stale_q))

        await asyncio.gather(*dropper_tasks)
        await asyncio.sleep(0.02)

        # Publishing prunes closed_loop immediately without raising & delivers to the 3 live queues
        broadcaster.publish("event_queued", event_id="evt_1", status="queued", workspace_id="default")
        broadcaster.publish("event_triaged", event_id="evt_2", status="needs_approval", workspace_id="default")
        broadcaster.publish("event_approved", event_id="evt_final", status="approved", workspace_id="default")

        await asyncio.gather(*survivor_tasks)
        assert len(received_survivor) == 3
        assert broadcaster.subscriber_count == 0

        # Reconnect fresh subscriber cleanly after churn
        reconnected_frames: list[str] = []
        gen = broadcaster.sse_stream(workspace_id="ws_reconn")
        first = await anext(gen)
        assert ": connected" in first
        broadcaster.publish("event_triaged", event_id="evt_reconn", status="needs_approval", workspace_id="ws_reconn")
        frame = await anext(gen)
        reconnected_frames.append(frame)
        assert "evt_reconn" in frame
        await gen.aclose()
        assert broadcaster.subscriber_count == 0

    asyncio.run(_run())


def test_kb_crud_and_reindex_under_concurrent_triage_load(tmp_path: Path) -> None:
    db_file = tmp_path / "kb_load.db"
    kb_dir = tmp_path / "kb"
    kb_dir.mkdir(parents=True, exist_ok=True)
    (kb_dir / "base.md").write_text("# Base Services\nStandard FastAPI delivery.", encoding="utf-8")

    app = create_app(
        settings=Settings(
            database_path=str(db_file),
            knowledge_base_dir=str(kb_dir),
            async_intake_enabled=False,
            rate_limit_enabled=False,
        ),
        start_worker=False,
    )

    with TestClient(app) as client:
        # 1. Create doc -> visible immediately
        c_res = client.post(
            "/knowledge-base/docs",
            json={
                "filename": "concierge_tier.md",
                "content": "# Ultra Concierge Pack\nDedicated senior architect for $95,000.",
            },
        )
        assert c_res.status_code == 201

        def _triage_worker(idx: int) -> tuple[int, list[str]]:
            r = client.post(
                "/webhooks/intake",
                json={
                    "source": "website_form",
                    "external_id": f"kbload_{idx}",
                    "subject": "Ultra Concierge Pack quote",
                    "body": f"Tell us about Ultra Concierge Pack pricing ({idx}).",
                },
            )
            return r.status_code, r.json()["event"]["context_used"]["kb_citations"]

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_triage_worker, i) for i in range(6)]
            # Update the KB document while triage calls are running
            u_res = client.put(
                "/knowledge-base/docs/concierge_tier.md",
                json={
                    "content": "# Platinum Concierge Launch\nPlatinum Concierge Launch tier starts at $120,000."
                },
            )
            assert u_res.status_code == 200
            results = [f.result() for f in futs]

        assert all(code == 200 for code, _ in results)

        # New inquiry after update reflects updated section title
        after_update = client.post(
            "/webhooks/intake",
            json={
                "source": "website_form",
                "external_id": "kbload_after_upd",
                "subject": "Platinum Concierge Launch",
                "body": "Interested in Platinum Concierge Launch tier details.",
            },
        )
        assert after_update.status_code == 200
        upd_cites = after_update.json()["event"]["context_used"]["kb_citations"]
        assert "concierge_tier.md#Platinum Concierge Launch" in upd_cites

        # Delete doc -> subsequent inquiry no longer cites deleted doc
        del_res = client.delete("/knowledge-base/docs/concierge_tier.md")
        assert del_res.status_code == 200
        after_del = client.post(
            "/webhooks/intake",
            json={
                "source": "website_form",
                "external_id": "kbload_after_del",
                "subject": "Platinum Concierge Launch",
                "body": "Following up on Platinum Concierge Launch details.",
            },
        )
        assert after_del.status_code == 200
        del_cites = after_del.json()["event"]["context_used"]["kb_citations"]
        assert not any("concierge_tier.md" in c for c in del_cites)


def test_frontend_dom_contract_csp_and_zero_legacy_brand(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parent.parent
    html_text = (root / "app" / "ui" / "index.html").read_text(encoding="utf-8")
    js_text = (root / "app" / "ui" / "app.js").read_text(encoding="utf-8")

    # 1. Verify every $("...") DOM ID referenced in app.js exists in index.html or JS template HTML
    referenced_ids = set(re.findall(r'\$\("([A-Za-z0-9_-]+)"\)', js_text))
    html_ids = set(re.findall(r'id="([A-Za-z0-9_-]+)"', html_text))
    dynamic_js_ids = set(re.findall(r'id=\\?"([A-Za-z0-9_-]+)\\?"', js_text))
    missing_ids = sorted(referenced_ids - (html_ids | dynamic_js_ids))
    assert missing_ids == [], f"Missing DOM IDs referenced in app.js: {missing_ids}"

    # Verify zero inline <script> blocks in index.html
    inline_scripts = re.findall(r"<script(?![^>]*src=)[^>]*>", html_text, flags=re.IGNORECASE)
    assert inline_scripts == []

    # 2. Verify zero mixed-case "TriagePulse" brand strings anywhere in app/ or knowledge_base/
    offenders: list[str] = []
    for folder in (root / "app", root / "knowledge_base"):
        for fpath in folder.rglob("*"):
            if fpath.is_file() and fpath.suffix in {".py", ".html", ".css", ".js", ".md"}:
                content = fpath.read_text(encoding="utf-8", errors="ignore")
                if "TriagePulse" in content:
                    offenders.append(str(fpath.relative_to(root)))
    assert offenders == [], f"Found legacy 'TriagePulse' strings in: {offenders}"

    # 3. Verify live HTTP asset status codes + strict CSP
    app = create_app(
        settings=Settings(database_path=str(tmp_path / "static_check.db"), async_intake_enabled=False),
        start_worker=False,
    )
    with TestClient(app) as client:
        for path in ("/", "/ui/styles.css", "/ui/app.js", "/widget.js", "/widget/demo"):
            resp = client.get(path)
            assert resp.status_code == 200, f"Unexpected status {resp.status_code} for {path}"
        csp = client.get("/").headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "style-src 'self'" in csp
