"""Phase A tests: 3-column UI static assets, CSP/CORS, SSE stream, KB CRUD, BYOK settings, and widget."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.events_bus import EventBroadcaster
from app.main import create_app
from app.models import IntakeEventRequest
from app.triage import DeterministicFallbackProvider, LLMProviderError, Triager


def _phase_a_settings(tmp_path: Path, **overrides: object) -> Settings:
    kb_dir = tmp_path / "kb"
    src_kb = Path(__file__).resolve().parent.parent / "knowledge_base"
    if src_kb.is_dir() and not kb_dir.exists():
        shutil.copytree(src_kb, kb_dir)

    kwargs: dict[str, object] = {
        "database_path": str(tmp_path / "phase_a.db"),
        "knowledge_base_dir": str(kb_dir),
        "llm_provider": "fallback",
        "async_intake_enabled": True,
        "worker_concurrency": 1,
        "worker_poll_interval_ms": 25,
        "max_retry_attempts": 2,
        "backoff_base_seconds": 0.0,
    }
    kwargs.update(overrides)
    return Settings(**kwargs)  # type: ignore[arg-type]


def test_static_ui_assets_widget_csp_and_scoped_cors(tmp_path: Path) -> None:
    app = create_app(settings=_phase_a_settings(tmp_path), start_worker=False)

    with TestClient(app) as client:
        # 1. Modular HTML, CSS, JS assets
        html_res = client.get("/app")
        assert html_res.status_code == 200
        assert "text/html" in html_res.headers["content-type"]
        assert html_res.headers["x-frame-options"] == "DENY"
        assert html_res.headers["x-content-type-options"] == "nosniff"
        csp = html_res.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "'unsafe-inline'" not in csp
        assert "SiftPane" in html_res.text
        assert 'data-preset="github"' in html_res.text
        assert 'data-preset="email"' in html_res.text
        assert 'id="detailContainer"' in html_res.text
        assert "Delivery results" in client.get("/ui/app.js").text
        assert "Sync Gmail" in html_res.text
        assert "syncGmailInbox" in html_res.text

        css_res = client.get("/ui/styles.css")
        assert css_res.status_code == 200
        assert "text/css" in css_res.headers["content-type"]
        assert "--sidebar-bg: #f7f8fa" in css_res.text
        assert "--cta: #2563eb" in css_res.text
        assert '[data-theme="dark"]' in css_res.text

        js_res = client.get("/ui/app.js")
        assert js_res.status_code == 200
        assert "application/javascript" in js_res.headers["content-type"]
        assert 'EventSource("/events/stream")' in js_res.text

        # 2. Embeddable widget script + live demo sandbox + /health + /evals/run
        widget_res = client.get("/widget.js")
        assert widget_res.status_code == 200
        assert "application/javascript" in widget_res.headers["content-type"]
        assert widget_res.headers["access-control-allow-origin"] == "*"
        assert "attachShadow" in widget_res.text
        assert "siftpane-widget-host" in widget_res.text
        assert "#2563eb" in client.get("/widget.css").text

        demo_res = client.get("/widget/demo")
        assert demo_res.status_code == 200
        assert "text/html" in demo_res.headers["content-type"]
        assert demo_res.headers["x-frame-options"] == "SAMEORIGIN"
        assert "SiftPane" in demo_res.text
        assert '/widget.js' in demo_res.text

        health_res = client.get("/health")
        assert health_res.status_code == 200
        assert health_res.json()["app"] == "SiftPane"
        assert set(health_res.json()["connectors"].keys()) == {"gmail", "github", "email"}

        eval_res = client.post("/evals/run")
        assert eval_res.status_code == 200
        assert eval_res.json()["total_cases"] == 30

        # 3. Scoped CORS: enabled for widget intake, absent on admin/data endpoints
        pre = client.options("/webhooks/intake")
        assert pre.status_code == 204
        assert pre.headers["access-control-allow-origin"] == "*"

        intake = client.post(
            "/webhooks/intake",
            json={
                "source": "embed_widget",
                "external_id": "wid_1",
                "sender_email": "lead@acme.io",
                "body": "Need custom FastAPI pipeline ($20k budget).",
            },
        )
        assert intake.status_code == 202
        assert intake.headers["access-control-allow-origin"] == "*"

        events_res = client.get("/events")
        assert events_res.status_code == 200
        assert "access-control-allow-origin" not in events_res.headers


def test_knowledge_base_doc_crud_path_traversal_and_auto_reindex(tmp_path: Path) -> None:
    admin_key = "kb_admin_key_99"
    app = create_app(
        settings=_phase_a_settings(tmp_path, admin_api_key=admin_key),
        start_worker=False,
    )
    headers = {"X-API-Key": admin_key}

    with TestClient(app) as client:
        # Protected by ADMIN_API_KEY
        assert client.get("/knowledge-base/docs").status_code == 401

        listed = client.get("/knowledge-base/docs", headers=headers)
        assert listed.status_code == 200
        assert listed.json()["total"] == 3
        initial_chunks = client.get("/knowledge-base", headers=headers).json()["chunk_count"]

        # Create new doc -> automatically triggers reindex
        created = client.post(
            "/knowledge-base/docs",
            headers=headers,
            json={
                "filename": "custom_security_policy.md",
                "content": "# Security Compliance\nWe support SOC2 Type II and mutual NDA onboarding.\n",
            },
        )
        assert created.status_code == 201
        assert created.json()["doc"]["filename"] == "custom_security_policy.md"
        assert created.json()["reindex"]["added"] >= 1
        assert created.json()["reindex"]["total_chunks"] == initial_chunks + created.json()["reindex"]["added"]

        # Duplicate POST returns 409; GET returns saved content
        dup = client.post(
            "/knowledge-base/docs",
            headers=headers,
            json={"filename": "custom_security_policy.md", "content": "# Dup"},
        )
        assert dup.status_code == 409

        fetched = client.get("/knowledge-base/docs/custom_security_policy.md", headers=headers)
        assert fetched.status_code == 200
        assert "SOC2 Type II" in fetched.json()["content"]

        # PUT updates file and reindexes updated chunk
        updated = client.put(
            "/knowledge-base/docs/custom_security_policy.md",
            headers=headers,
            json={"content": "# Security Compliance\nWe support HIPAA and SOC2 Type II BAA.\n"},
        )
        assert updated.status_code == 200
        assert updated.json()["reindex"]["updated"] >= 1

        # Reject path traversal & invalid filenames across POST/GET/PUT/DELETE
        assert (
            client.post(
                "/knowledge-base/docs",
                headers=headers,
                json={"filename": "../secret.md", "content": "# bad"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/knowledge-base/docs",
                headers=headers,
                json={"filename": "bad.txt", "content": "# bad"},
            ).status_code
            == 400
        )
        assert client.get("/knowledge-base/docs/..%2Fsecret.md", headers=headers).status_code == 400
        assert (
            client.put(
                "/knowledge-base/docs/subdir/evil.md",
                headers=headers,
                json={"content": "# bad"},
            ).status_code
            == 400
        )
        assert client.delete("/knowledge-base/docs/..%2Fpricing_and_packages.md", headers=headers).status_code == 400
        assert client.get("/knowledge-base/docs/pricing_and_packages.md", headers=headers).status_code == 200

        # Delete removes file and reindexes cleanly
        deleted = client.delete("/knowledge-base/docs/custom_security_policy.md", headers=headers)
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] == "custom_security_policy.md"
        assert deleted.json()["reindex"]["removed"] >= 1
        assert client.get("/knowledge-base/docs/custom_security_policy.md", headers=headers).status_code == 404


def test_runtime_byok_settings_masking_swapping_and_test_connection(tmp_path: Path) -> None:
    admin_key = "byok_admin_key"
    app = create_app(
        settings=_phase_a_settings(tmp_path, admin_api_key=admin_key),
        start_worker=False,
    )
    headers = {"X-API-Key": admin_key}

    with TestClient(app) as client:
        assert client.get("/settings/runtime").status_code == 401

        cur = client.get("/settings/runtime", headers=headers)
        assert cur.status_code == 200
        assert cur.json()["llm_provider"] == "fallback"
        assert cur.json()["api_key_configured"] is False
        assert cur.json()["api_key_masked"] == ""

        # Block metadata IP SSRF in llm_base_url
        bad_url = client.put(
            "/settings/runtime",
            headers=headers,
            json={
                "llm_provider": "openai_compatible",
                "llm_base_url": "http://169.254.169.254/v1",
                "llm_api_key": "sk-test-1234",
            },
        )
        assert bad_url.status_code == 400

        # Update to OpenAI-compatible with secret key -> must be masked, never echoed plain
        raw_secret = "sk-live-supersecret-9876"
        upd = client.put(
            "/settings/runtime",
            headers=headers,
            json={
                "llm_provider": "openai_compatible",
                "llm_base_url": "http://localhost:11434/v1",
                "llm_model": "qwen3:4b",
                "llm_timeout_seconds": 45,
                "llm_reasoning_effort": "none",
                "llm_api_key": raw_secret,
            },
        )
        assert upd.status_code == 200
        assert raw_secret not in upd.text
        body = upd.json()
        assert body["api_key_configured"] is True
        assert body["api_key_masked"] == "••••9876"
        assert body["active_triage_provider"] == "openai_compatible:qwen3:4b"
        assert app.state.pipeline.triager.provider_name == "openai_compatible:qwen3:4b"
        assert app.state.worker.triager.provider_name == "openai_compatible:qwen3:4b"

        # Subsequent GET preserves masked secret
        after_get = client.get("/settings/runtime", headers=headers)
        assert after_get.status_code == 200
        assert raw_secret not in after_get.text
        assert after_get.json()["api_key_masked"] == "••••9876"

        # Clear secret and switch back to fallback + run Test Connection probe
        cleared = client.put(
            "/settings/runtime",
            headers=headers,
            json={"llm_provider": "fallback", "clear_api_key": True},
        )
        assert cleared.status_code == 200
        assert cleared.json()["api_key_configured"] is False
        assert cleared.json()["active_triage_provider"] == "deterministic_fallback"

        probe = client.post("/settings/runtime/test", headers=headers, json={})
        assert probe.status_code == 200
        probe_data = probe.json()
        assert probe_data["ok"] is True
        assert probe_data["provider"] == "deterministic_fallback"


def test_sse_broadcaster_and_realtime_stream_events(tmp_path: Path) -> None:
    broadcaster = EventBroadcaster(heartbeat_seconds=0.1)
    app = create_app(
        settings=_phase_a_settings(tmp_path, async_intake_enabled=True),
        broadcaster=broadcaster,
        start_worker=False,
    )

    with TestClient(app) as client:
        # 1. Intake -> event_queued
        r1 = client.post(
            "/webhooks/intake",
            json={
                "source": "embed_widget",
                "external_id": "sse_1",
                "sender_email": "lead@acme.io",
                "body": "Looking for AI triage automation MVP ($25k, 6 weeks).",
            },
        )
        assert r1.status_code == 202
        ev1 = r1.json()["event_id"]

        # 2. Worker processes job -> event_triaged
        processed = app.state.worker.process_one_job("w-sse")
        assert processed is not None and processed.status == "needs_approval"

        # 3. Approve -> event_approved
        client.post(f"/events/{ev1}/approve", json={"reviewer": "lead"})

        # 4. Second event rejected -> event_rejected
        r2 = client.post(
            "/webhooks/intake?sync=true",
            json={
                "source": "website_form",
                "external_id": "sse_2",
                "body": "Partnership inquiry for co-marketing.",
            },
        )
        ev2 = r2.json()["event_id"]
        client.post(f"/events/{ev2}/reject", json={"reviewer": "lead", "reason": "No fit"})

        # 5. Failing worker -> event_dlq
        class _FailProvider(DeterministicFallbackProvider):
            def complete_with_usage(self, system_prompt: str, user_prompt: str):  # type: ignore[override]
                raise LLMProviderError("simulated failure", retryable=False)

        app.state.worker.triager = Triager(_FailProvider())
        r3 = client.post(
            "/webhooks/intake",
            json={"source": "website_form", "external_id": "sse_dlq", "body": "Help needed"},
        )
        ev3 = r3.json()["event_id"]
        dlq_res = app.state.worker.process_one_job("w-sse")
        assert dlq_res is not None and dlq_res.status == "dead_letter"

        emitted_types = [(e["type"], e["event_id"]) for e in broadcaster.recent_events]
        assert ("event_queued", ev1) in emitted_types
        assert ("event_triaged", ev1) in emitted_types
        assert ("event_approved", ev1) in emitted_types
        assert ("event_triaged", ev2) in emitted_types
        assert ("event_rejected", ev2) in emitted_types
        assert ("event_queued", ev3) in emitted_types
        assert ("event_dlq", ev3) in emitted_types

    # 6. End-to-end HTTP SSE streaming over ASGI transport
    async def _check_sse_stream() -> tuple[int, str, str]:
        connected = asyncio.Event()
        queued = asyncio.Event()

        class ObservedStream(EventBroadcaster):
            async def sse_stream(self, **kwargs):
                async for frame in super().sse_stream(**kwargs):
                    yield frame
                    if ": connected" in frame:
                        connected.set()
                    if "event: event_queued" in frame:
                        queued.set()

        http_broadcaster = ObservedStream(heartbeat_seconds=0.05)
        stream_app = create_app(
            settings=_phase_a_settings(tmp_path / "sse_http", async_intake_enabled=True),
            broadcaster=http_broadcaster,
            start_worker=False,
        )

        async def _drive_and_close() -> None:
            await asyncio.wait_for(connected.wait(), 1)
            stream_app.state.pipeline.ingest_event(
                IntakeEventRequest(
                    source="embed_widget",
                    external_id="live_sse_1",
                    body="Real-time widget submission ($18k project).",
                ),
                async_mode=True,
            )
            await asyncio.wait_for(queued.wait(), 1)
            http_broadcaster.shutdown()

        driver = asyncio.create_task(_drive_and_close())
        transport = httpx.ASGITransport(app=stream_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as aclient:
            resp = await asyncio.wait_for(aclient.get("/events/stream"), timeout=3.0)
        await driver
        stream_app.state.repo.close()
        return resp.status_code, resp.headers["content-type"], resp.text

    status_code, content_type, body_text = asyncio.run(_check_sse_stream())
    assert status_code == 200
    assert "text/event-stream" in content_type
    assert ": connected" in body_text
    assert "event: event_queued" in body_text
    assert '"status": "queued"' in body_text
