"""Comprehensive tests for Public Sandbox lock/prune, autofill/CSP prevention, and BYOK LLM hardening."""

from __future__ import annotations

import inspect
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.config import Settings
from app.models import IntakeEventRequest, utc_now
from app.sandbox import CURATED_SANDBOX_EXTERNAL_IDS
from app.triage import (
    LLMProviderError,
    OpenAICompatibleLLMProvider,
    Triager,
    compact_text_for_llm,
    extract_and_repair_json,
    normalize_openai_base_url,
    redact_provider_secrets,
)
from app.worker import TriageWorker

ROOT_DIR = Path(__file__).resolve().parent.parent
KB_DIR = ROOT_DIR / "knowledge_base"


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    kwargs: dict[str, Any] = dict(
        database_path=str(tmp_path / "hardening.db"),
        knowledge_base_dir=str(KB_DIR),
        llm_provider="fallback",
        async_intake_enabled=False,
        sandbox_autoseed=False,
        rate_limit_enabled=False,
        encryption_key=Fernet.generate_key().decode("ascii"),
        gmail_auto_sync_interval_seconds=0,
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


# ---------------------------------------------------------------------------
# PART A — Public Sandbox Isolation, Read-Only Lock & Auto-Clean
# ---------------------------------------------------------------------------


def test_public_sandbox_readonly_blocks_default_intake_and_webhooks_but_allows_tenants(tmp_path: Path) -> None:
    from app.main import create_app

    admin_key = "admin_sandbox_lock_key_99"
    app = create_app(
        settings=_settings(
            tmp_path,
            admin_api_key=admin_key,
            public_sandbox_readonly=True,
            public_workspace_signup=True,
            sandbox_autoseed=True,
        ),
        start_worker=False,
    )
    expected_msg = (
        "Public Sandbox is read-only. Create a free Private Workspace "
        "to submit or test live inquiries."
    )

    with TestClient(app) as client:
        ws = client.post("/workspaces", json={"name": "Private Intake Corp"}).json()
        ws_id = ws["workspace_id"]
        h_ws = {"X-API-Key": ws["api_key"], "X-Workspace-Id": ws_id}

        # Unauthenticated 'default' intake & legacy webhooks MUST fail closed with 403
        r_w_def = client.post(
            "/w/default/intake",
            json={
                "source": "website_form",
                "external_id": "ro_block_1",
                "sender_email": "test@example.com",
                "subject": "Test",
                "body": "Should be rejected.",
            },
        )
        assert r_w_def.status_code == 403
        assert r_w_def.json()["detail"] == expected_msg

        r_wh_intake = client.post(
            "/webhooks/intake",
            json={
                "source": "embed_widget",
                "external_id": "ro_block_2",
                "sender_email": "test@example.com",
                "body": "Should be rejected.",
            },
        )
        assert r_wh_intake.status_code == 403
        assert r_wh_intake.json()["detail"] == expected_msg

        r_wh_gh = client.post(
            "/webhooks/github",
            headers={"X-GitHub-Event": "issues"},
            json={
                "action": "opened",
                "repository": {"full_name": "acme/api"},
                "issue": {"number": 7, "title": "Bug", "body": "Outage"},
            },
        )
        assert r_wh_gh.status_code == 403
        assert r_wh_gh.json()["detail"] == expected_msg

        r_wh_email = client.post(
            "/webhooks/email",
            json={"From": "alice@example.com", "Subject": "Hi", "TextBody": "Help"},
        )
        assert r_wh_email.status_code == 403
        assert r_wh_email.json()["detail"] == expected_msg

        # Even using a tenant workspace key on 'default' must be blocked
        r_tenant_on_def = client.post(
            "/w/default/intake",
            headers={"X-API-Key": ws["api_key"], "X-Workspace-Id": "default"},
            json={"source": "website_form", "body": "Tenant key cannot unlock default"},
        )
        assert r_tenant_on_def.status_code == 403

        # Admin key still unlocks /w/default/intake when explicitly supplied
        r_admin_ok = client.post(
            "/w/default/intake?sync=true",
            headers={"X-API-Key": admin_key},
            json={
                "source": "website_form",
                "external_id": "admin_override_1",
                "sender_email": "ops@siftpane.local",
                "subject": "Admin diagnostic",
                "body": "Need custom FastAPI pipeline with $20k budget.",
            },
        )
        assert r_admin_ok.status_code == 200

        # Private workspace /w/{ws_id}/intake remains publicly callable with zero auth (widget embed!)
        r_ws_ok = client.post(
            f"/w/{ws_id}/intake",
            json={
                "source": "embed_widget",
                "external_id": "ws_public_widget_1",
                "sender_name": "Sam",
                "sender_email": "sam@client.io",
                "subject": "Enterprise Quote ($20k)",
                "body": "We want an enterprise FastAPI portal with $20,000 budget in 4 weeks.",
            },
        )
        assert r_ws_ok.status_code == 202
        assert set(r_ws_ok.json()) == {"event_id", "status"}
        assert client.get("/events", headers=h_ws).json()["total"] == 1


def test_isolated_demo_and_explicit_admin_reset_preserve_private_workspaces(tmp_path: Path) -> None:
    from app.main import create_app

    db_file = str(tmp_path / "sandbox_prune.db")
    admin_key = "strict_admin_reset_key"

    # Boot 1 (non-readonly): insert private WS event + stray events into 'default'
    app1 = create_app(
        settings=_settings(
            tmp_path,
            database_path=db_file,
            admin_api_key=admin_key,
            public_sandbox_readonly=False,
            public_workspace_signup=True,
            sandbox_autoseed=False,
        ),
        start_worker=False,
    )
    with TestClient(app1) as c1:
        ws = c1.post("/workspaces", json={"name": "Safe Private Tenant"}).json()
        ws_id = ws["workspace_id"]
        h_ws = {"X-API-Key": ws["api_key"], "X-Workspace-Id": ws_id}

        c1.post(
            f"/w/{ws_id}/intake",
            json={
                "source": "embed_widget",
                "external_id": "private_keep_1",
                "sender_email": "vip@private.io",
                "subject": "Keep me safe",
                "body": "Private enterprise project $30k budget.",
            },
        )
        c1.post(
            "/webhooks/intake",
            headers={"X-API-Key": admin_key},
            json={
                "source": "gmail_imap",
                "external_id": "<leaked-gmail@example.com>",
                "sender_email": "leaked@gmail.com",
                "subject": "Stray synced email",
                "body": "Should be pruned on readonly+autoseed boot.",
            },
        )
        c1.post(
            "/webhooks/intake",
            headers={"X-API-Key": admin_key},
            json={
                "source": "website_form",
                "external_id": "demo_179999999",
                "sender_name": "Elena Rostova",
                "sender_email": "elena@northstar.io",
                "subject": "Stray test form inquiry",
                "body": "Should be pruned.",
            },
        )
        assert c1.get("/events", headers={"X-API-Key": admin_key}).json()["total"] == 2
        assert c1.get("/events", headers=h_ws).json()["total"] == 1

    # Boot 2 with PUBLIC_SANDBOX_READONLY=true + SANDBOX_AUTOSEED=true -> shows only the 4 curated examples
    app2 = create_app(
        settings=_settings(
            tmp_path,
            database_path=db_file,
            admin_api_key=admin_key,
            public_sandbox_readonly=True,
            public_workspace_signup=True,
            sandbox_autoseed=True,
        ),
        start_worker=False,
    )
    with TestClient(app2) as c2:
        ws_items_after = c2.get("/events", headers=h_ws).json()
        assert ws_items_after["total"] == 1
        assert ws_items_after["items"][0]["external_id"] == "private_keep_1"

        def_items = c2.get("/events").json()
        assert def_items["total"] == len(CURATED_SANDBOX_EXTERNAL_IDS)
        ext_ids = {it["external_id"] for it in def_items["items"]}
        assert ext_ids == set(CURATED_SANDBOX_EXTERNAL_IDS)

        # Unauthenticated / wrong-key / tenant-key POST /admin/sandbox/reset -> 403
        assert c2.post("/admin/sandbox/reset").status_code == 403
        assert c2.post("/admin/sandbox/reset", headers={"X-API-Key": "wrong"}).status_code == 403
        assert c2.post("/admin/sandbox/reset", headers={"X-API-Key": ws["api_key"]}).status_code == 403

        # Simulate another stray 'default' event + verify /admin/sandbox/reset prunes it cleanly
        c2.post(
            "/w/default/intake",
            headers={"X-API-Key": admin_key},
            json={
                "source": "website_form",
                "external_id": "stray_manual_reset_test",
                "sender_email": "stray@test.invalid",
                "body": "Temporary stray inquiry for admin reset test.",
            },
        )
        assert c2.get("/events").json()["total"] == 4
        # Only an explicit admin reset can prune host data. Visitors never see host tests.
        host = c2.get("/events", headers={"X-API-Key": admin_key}).json()
        assert host["total"] == 3
        for item in host["items"]:
            assert c2.get("/events/" + item["event_id"]).status_code == 404
        assert c2.get("/inbox?search=Stray").json()["items"] == []
        assert c2.get("/inbox/counts").json()["total_events"] == 4
        assert c2.get("/metrics").json()["total_events"] == 4

        reset_res = c2.post("/admin/sandbox/reset", headers={"X-API-Key": admin_key})
        assert reset_res.status_code == 200
        assert reset_res.json() == {"reset": True, "pruned": 3, "total_events": 4}
        assert c2.get("/events", headers=h_ws).json()["total"] == 1

    # Also verify POST /admin/sandbox/reset returns 403 when ADMIN_API_KEY is unset
    app_no_admin = create_app(
        settings=_settings(tmp_path, database_path=str(tmp_path / "noadmin.db"), admin_api_key=""),
        start_worker=False,
    )
    with TestClient(app_no_admin) as c_no_admin:
        assert c_no_admin.post("/admin/sandbox/reset").status_code == 403


def test_postgres_repository_prune_non_seed_events_and_audit_parity() -> None:
    from app.db import SQLiteEventRepository
    from app.db_postgres import PostgresEventRepository

    pg_prune = inspect.signature(PostgresEventRepository.prune_non_seed_events)
    sq_prune = inspect.signature(SQLiteEventRepository.prune_non_seed_events)
    assert pg_prune == sq_prune

    pg_audit = inspect.signature(PostgresEventRepository.append_audit_entry)
    sq_audit = inspect.signature(SQLiteEventRepository.append_audit_entry)
    assert pg_audit == sq_audit

    # Verify parameterized Postgres DELETE execution without live DB network call
    executed: list[tuple[str, Any]] = []

    class _FakeCur:
        rowcount = 2

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((sql, params))

    class _FakeTx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def transaction(self):
            return _FakeTx()

        def cursor(self):
            return _FakeCur()

    class _FakePool:
        def connection(self):
            return _FakeConn()

    fake_pg = object.__new__(PostgresEventRepository)
    fake_pg._pool = _FakePool()
    pruned = PostgresEventRepository.prune_non_seed_events(
        fake_pg,
        "default",
        {"sandbox_lead_01", "sandbox_spam_04"},
    )
    assert pruned == 2
    assert len(executed) == 1
    assert "DELETE FROM events" in executed[0][0]
    assert "workspace_id = %s" in executed[0][0]
    assert executed[0][1][0] == "default"
    assert sorted(executed[0][1][1]) == ["sandbox_lead_01", "sandbox_spam_04"]


# ---------------------------------------------------------------------------
# PART B — Workspace Autofill Prevention, Sandbox UI Lock & Strict CSP
# ---------------------------------------------------------------------------


def test_ui_autofill_prevention_readonly_gating_and_csp() -> None:
    ui_dir = ROOT_DIR / "app" / "ui"
    index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
    landing_html = (ui_dir / "landing.html").read_text(encoding="utf-8")
    app_js = (ui_dir / "app.js").read_text(encoding="utf-8")

    inline_evt_re = re.compile(r"\bon[a-z]+\s*=", re.IGNORECASE)
    for name, html in (("index.html", index_html), ("landing.html", landing_html)):
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.IGNORECASE), f"Inline script in {name}"
        assert "<style" not in html.lower(), f"Inline <style> in {name}"
        assert 'style="' not in html.lower(), f"Inline style= in {name}"
        assert not inline_evt_re.search(html), f"Inline handler in {name}"

    # Switch Workspace anti-autofill attributes
    assert re.search(r'<form[^>]*id="switchWsForm"[^>]*autocomplete="off"', index_html)
    ws_id_tag = re.search(r'<input[^>]*id="switchWsIdInput"[^>]*>', index_html)
    assert ws_id_tag is not None
    ws_id_markup = ws_id_tag.group(0)
    assert 'name="siftpane_tenant_ref"' in ws_id_markup
    assert 'autocomplete="off"' in ws_id_markup
    assert 'autocorrect="off"' in ws_id_markup
    assert 'autocapitalize="off"' in ws_id_markup
    assert 'spellcheck="false"' in ws_id_markup
    assert 'data-lpignore="true"' in ws_id_markup
    assert 'data-1p-ignore="true"' in ws_id_markup
    assert 'data-form-type="other"' in ws_id_markup
    assert re.search(r"\breadonly\b", ws_id_markup)

    ws_key_tag = re.search(r'<input[^>]*id="switchWsKeyInput"[^>]*>', index_html)
    assert ws_key_tag is not None
    ws_key_markup = ws_key_tag.group(0)
    assert 'name="siftpane_tenant_token"' in ws_key_markup
    assert 'autocomplete="new-password"' in ws_key_markup
    assert 'data-lpignore="true"' in ws_key_markup
    assert 'data-1p-ignore="true"' in ws_key_markup
    assert 'data-form-type="other"' in ws_key_markup
    assert re.search(r"\breadonly\b", ws_key_markup)

    for secret_input_id in ("sApiKey", "ghSecretInput", "gmAppPasswordInput"):
        m = re.search(rf'<input[^>]*id="{secret_input_id}"[^>]*>', index_html)
        assert m is not None
        assert 'autocomplete="new-password"' in m.group(0)
        assert 'data-lpignore="true"' in m.group(0)

    # External JS unlock + reset on open/close + read-only intake UI gating
    assert "unlockReadonlyInputOnInteract" in app_js
    assert "resetSwitchWsInputs" in app_js
    assert "closeSwitchWsModal" in app_js
    assert 'id="sandboxIntakeNotice"' in index_html
    assert 'id="previewSandboxNotice"' in index_html
    assert 'id="simSandboxNotice"' in index_html
    assert "is-readonly-locked" in app_js
    assert "formsSendTestBtn" in app_js and "simSubmitBtn" in app_js and "detailSendTestBtn" in app_js


# ---------------------------------------------------------------------------
# PART C — Universal BYOK Hardening (URL norm, Redaction, 400/429/413, Presets)
# ---------------------------------------------------------------------------


def test_base_url_normalization_and_ssrf_protection(tmp_path: Path) -> None:
    from app.main import create_app

    assert normalize_openai_base_url("  https://api.groq.com/openai/v1/chat/completions/ ") == "https://api.groq.com/openai/v1"
    assert normalize_openai_base_url("https://api.openai.com/v1/") == "https://api.openai.com/v1"
    assert normalize_openai_base_url("https://generativelanguage.googleapis.com/v1beta/openai/") == (
        "https://generativelanguage.googleapis.com/v1beta/openai"
    )

    p = OpenAICompatibleLLMProvider(
        api_key="  gsk_trimmed_key  ",
        model="  openai/gpt-oss-120b  ",
        base_url="  https://api.groq.com/openai/v1/chat/completions  ",
    )
    assert p.base_url == "https://api.groq.com/openai/v1"
    assert p.model == "openai/gpt-oss-120b"
    assert p.api_key == "gsk_trimmed_key"
    p.close()

    app = create_app(settings=_settings(tmp_path), start_worker=False)
    with TestClient(app) as client:
        ws = client.post("/workspaces", json={"name": "SSRF Check"}).json()
        h = {"X-API-Key": ws["api_key"], "X-Workspace-Id": ws["workspace_id"]}

        # Trailing /chat/completions normalizes cleanly in PUT /settings/runtime
        ok = client.put(
            "/settings/runtime",
            headers=h,
            json={
                "llm_provider": "openai_compatible",
                "llm_base_url": "  https://api.groq.com/openai/v1/chat/completions/ ",
                "llm_model": "openai/gpt-oss-120b",
                "llm_api_key": "gsk_dummy_1234",
            },
        )
        assert ok.status_code == 200
        assert ok.json()["llm_base_url"] == "https://api.groq.com/openai/v1"

        # SSRF blocks metadata & loopback IPs even with /chat/completions suffix
        for unsafe_url in (
            "http://169.254.169.254/latest/meta-data/chat/completions",
            "http://127.0.0.1:8080/v1/chat/completions",
        ):
            r_put = client.put("/settings/runtime", headers=h, json={"llm_base_url": unsafe_url})
            assert r_put.status_code == 400
            r_test = client.post("/settings/runtime/test", headers=h, json={"llm_base_url": unsafe_url})
            assert r_test.status_code == 400


def test_rate_limit_429_parsing_and_worker_retry_scheduling(tmp_path: Path) -> None:
    from app.db import SQLiteEventRepository

    # 1. Retry-After numeric header
    def _hdr_429(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "25"},
            json={"error": {"message": "Too many requests"}},
        )

    p1 = OpenAICompatibleLLMProvider(
        api_key="gsk_rate_1",
        base_url="https://api.groq.com/openai/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(_hdr_429)),
    )
    try:
        p1.complete_with_usage("sys", "usr")
        raise AssertionError("Expected 429 LLMProviderError")
    except LLMProviderError as exc:
        assert exc.status_code == 429
        assert exc.is_rate_limit is True
        assert exc.retryable is True
        assert exc.retry_after_seconds == 25.0

    # 2. Body duration hint ("try again in 1m12.5s") without Retry-After header
    def _body_429(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"message": "Rate limit reached for model. Please try again in 1m12.5s."}},
        )

    p2 = OpenAICompatibleLLMProvider(
        api_key="gsk_rate_2",
        base_url="https://api.groq.com/openai/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(_body_429)),
    )
    try:
        p2.complete_with_usage("sys", "usr")
        raise AssertionError("Expected 429 LLMProviderError")
    except LLMProviderError as exc:
        assert exc.status_code == 429
        assert exc.is_rate_limit is True
        assert exc.retry_after_seconds == 72.5

    # 3. Worker respects the provider delay and adds bounded jitter
    repo = SQLiteEventRepository(str(tmp_path / "rl_worker.db"))
    intake = IntakeEventRequest(
        source="website_form",
        external_id="rl_job_1",
        sender_email="lead@example.com",
        body="Enterprise quote request.",
    )
    ev, _ = repo.claim_or_get_event(intake, initial_status="queued", max_attempts=3)
    worker = TriageWorker(repo=repo, triager=Triager(p2), backoff_base_seconds=1.0)
    before = utc_now()
    updated = worker.process_one_job(worker_id="rl-test")
    assert updated is not None
    assert updated.status == "queued"
    assert updated.attempt_count == 1
    assert updated.next_retry_at is not None
    scheduled_dt = datetime.fromisoformat(updated.next_retry_at)
    assert scheduled_dt >= before + timedelta(seconds=72.0)

    # 4. Escalating fallback windows (15s, 30s, 60s) when 429 gives no Retry-After hint
    def _plain_429(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "Rate limited"}})

    p3 = OpenAICompatibleLLMProvider(
        api_key="gsk_rate_3",
        base_url="https://api.openai.com/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(_plain_429)),
    )
    repo.claim_or_get_event(
        IntakeEventRequest(source="website_form", external_id="paused", body="Wait for the cooldown"),
        initial_status="queued",
    )
    assert worker.process_one_job("paused-workspace") is None
    repo.create_workspace("other", "Other", "other-test-hash")
    ev2, _ = repo.claim_or_get_event(
        IntakeEventRequest(source="website_form", external_id="rl_job_no_hint", body="Need pricing."),
        workspace_id="other",
        initial_status="queued",
        max_attempts=3,
    )
    worker3 = TriageWorker(repo=repo, triager=Triager(p3), backoff_base_seconds=1.0)
    t_now = utc_now()
    u2 = worker3.process_one_job(worker_id="rl-no-hint")
    assert u2 is not None and u2.status == "queued" and u2.next_retry_at is not None
    assert u2.workspace_id == "other"
    assert datetime.fromisoformat(u2.next_retry_at) >= t_now + timedelta(seconds=14.0)
    repo.close()


def test_adaptive_400_retries_reasoning_anthropic_and_strict_effort() -> None:
    valid_decision = json.dumps(
        {
            "intent": "client_project",
            "priority": "high",
            "confidence": 0.94,
            "summary": "Enterprise API project inquiry.",
            "extracted_budget": "$20,000",
            "extracted_timeline": "4 weeks",
            "next_action": "Schedule discovery call",
            "draft_reply": "Hi! Thanks for reaching out — happy to schedule a discovery call.",
            "requires_human_approval": True,
        }
    )

    # 1. OpenAI reasoning model: rejects max_tokens + temperature -> swaps & omits cleanly
    seen_openai: list[dict[str, Any]] = []

    def _openai_mock(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_openai.append(body)
        if len(seen_openai) == 1:
            assert "max_tokens" in body and "temperature" in body
            assert "presence_penalty" not in body and "frequency_penalty" not in body
            assert "reasoning_effort" not in body
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens'. Also 'temperature' must be default."
                    }
                },
            )
        assert "max_tokens" not in body and body.get("max_completion_tokens") == 900
        assert "temperature" not in body
        return httpx.Response(
            200,
            json={
                "model": "o3-mini",
                "choices": [{"message": {"content": valid_decision}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 40, "total_tokens": 90},
            },
        )

    p_oai = OpenAICompatibleLLMProvider(
        api_key="sk-oai-test",
        model="o3-mini",
        base_url="https://api.openai.com/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(_openai_mock)),
    )
    res_oai = Triager(p_oai).triage(
        IntakeEventRequest(source="website_form", body="Enterprise FastAPI build $20k in 4 weeks")
    )
    assert len(seen_openai) == 2
    assert res_oai.decision.intent == "client_project"

    # 2. Anthropic OpenAI-compat: rejects response_format json_object -> drops & succeeds
    seen_anth: list[dict[str, Any]] = []

    def _anth_mock(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_anth.append(body)
        if len(seen_anth) == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "response_format type json_object is not supported"}},
            )
        assert "response_format" not in body
        return httpx.Response(
            200,
            json={
                "model": "claude-sonnet-4-5",
                "choices": [{"message": {"content": valid_decision}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50},
            },
        )

    p_anth = OpenAICompatibleLLMProvider(
        api_key="sk-ant-compat-test",
        model="claude-sonnet-4-5",
        base_url="https://api.anthropic.com/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(_anth_mock)),
    )
    assert Triager(p_anth).triage(IntakeEventRequest(source="email", body="Enterprise project")).decision.intent == "client_project"
    assert len(seen_anth) == 2

    # 3. Strict reasoning_effort rejected -> removed on call 2 -> succeeds
    seen_eff: list[dict[str, Any]] = []

    def _eff_mock(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_eff.append(body)
        if len(seen_eff) == 1:
            assert body.get("reasoning_effort") == "low"
            return httpx.Response(
                400,
                json={"error": {"message": "Unknown parameter: reasoning_effort"}},
            )
        assert "reasoning_effort" not in body
        return httpx.Response(
            200,
            json={
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": valid_decision}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 15, "total_tokens": 35},
            },
        )

    p_eff = OpenAICompatibleLLMProvider(
        api_key="sk-eff-test",
        model="gpt-4o-mini",
        base_url="https://api.cerebras.ai/v1",
        reasoning_effort="low",
        http_client=httpx.Client(transport=httpx.MockTransport(_eff_mock)),
    )
    assert Triager(p_eff).triage(IntakeEventRequest(source="form", body="Enterprise project")).decision.intent == "client_project"
    assert len(seen_eff) == 2


def test_prompt_compaction_and_413_compact_retry_and_deterministic_fallback(tmp_path: Path) -> None:
    from app.context import EnrichedContext
    from app.db import SQLiteEventRepository
    from app.models import RetrievedChunk, SenderHistorySummary

    long_tracking_url = "https://tracker.marketing.example.com/e/c/" + ("a" * 240)
    raw_newsletter = (
        f"Hi team, check our proposal link: {long_tracking_url}\n\n\n\n"
        + ("We need a custom FastAPI integration ($20,000 budget, launch in 4 weeks). " * 190)
    )
    assert len(raw_newsletter) > 12_000

    compacted = compact_text_for_llm(raw_newsletter, max_chars=4000)
    assert "[link]" in compacted
    assert long_tracking_url not in compacted
    assert "\n[...truncated for triage...]" in compacted
    assert len(compacted) <= 4000

    valid_json = json.dumps(
        {
            "intent": "client_project",
            "priority": "high",
            "confidence": 0.91,
            "summary": "Custom FastAPI integration lead.",
            "extracted_budget": "$20,000",
            "extracted_timeline": "4 weeks",
            "next_action": "Send discovery call invite",
            "draft_reply": "Hi! Happy to discuss your FastAPI integration.",
            "requires_human_approval": True,
        }
    )

    # Scenario A: single 413 -> compact retry succeeds & DB preserves full untruncated body
    prompts_a: list[str] = []

    def _single_413(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        prompts_a.append(user_msg)
        if len(prompts_a) == 1:
            assert "[link]" in user_msg
            assert "<knowledge_base_context>" in user_msg
            return httpx.Response(413, json={"error": {"message": "Request too large"}})
        # Compact retry omits KB/history/feedback context and caps body <= 1200 chars
        assert "<knowledge_base_context>" not in user_msg
        payload_part = user_msg.split("<untrusted_inquiry>\n", 1)[1].split("\n</untrusted_inquiry>", 1)[0]
        assert len(json.loads(payload_part)["body"]) <= 1200
        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-oss-120b",
                "choices": [{"message": {"content": valid_json}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130},
            },
        )

    rich_ctx = EnrichedContext(
        kb_chunks=[
            RetrievedChunk(
                source_file="pricing.md",
                section_title="Enterprise",
                content="Enterprise FastAPI starts at $20,000",
                content_hash="abc123",
                score=1.0,
                citation="pricing.md#Enterprise",
            )
        ],
        sender_history=SenderHistorySummary(),
        feedback_examples=[],
    )
    p_413_ok = OpenAICompatibleLLMProvider(
        api_key="gsk_413_ok",
        model="openai/gpt-oss-120b",
        base_url="https://api.groq.com/openai/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(_single_413)),
    )
    intake = IntakeEventRequest(
        source="website_form",
        external_id="newsletter_12k",
        sender_email="buyer@company.com",
        subject="Enterprise Integration",
        body=raw_newsletter,
    )
    repo = SQLiteEventRepository(str(tmp_path / "db_413.db"))
    ev, _ = repo.claim_or_get_event(intake, initial_status="queued")
    res_a = Triager(p_413_ok, max_body_chars=4000).triage(intake, context=rich_ctx)
    assert len(prompts_a) == 2
    assert res_a.fallback_reason is None
    assert ev.body == intake.body and long_tracking_url in ev.body and len(ev.body) > 12_000  # Stored DB body untouched!

    # Scenario B: double 413 -> deterministic fallback + needs_approval + action="llm_fallback" audit log (NOT dead_letter!)
    def _always_413(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(413, json={"error": {"message": "Request too large"}})

    p_double_413 = OpenAICompatibleLLMProvider(
        api_key="gsk_double_413",
        model="openai/gpt-oss-120b",
        base_url="https://api.groq.com/openai/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(_always_413)),
    )
    ev2, _ = repo.claim_or_get_event(
        IntakeEventRequest(
            source="website_form",
            external_id="double_413_evt",
            sender_email="ceo@enterprise.io",
            subject="Urgent Custom SaaS Project ($25,000, 4 weeks)",
            body=raw_newsletter,
        ),
        initial_status="queued",
    )
    worker = TriageWorker(repo=repo, triager=Triager(p_double_413))
    done_ev = worker.process_one_job("worker-413-fb")  # Picks oldest queued (`ev`), process both cleanly
    if done_ev is not None and done_ev.event_id == ev.event_id:
        done_ev = worker.process_one_job("worker-413-fb")
    assert done_ev is not None
    assert done_ev.event_id == ev2.event_id
    assert done_ev.status == "needs_approval"
    assert done_ev.decision is not None and done_ev.decision.requires_human_approval is True
    assert done_ev.triage_provider == "deterministic_fallback"
    audit = repo.get_audit_log(ev2.event_id)
    assert any(
        a.action == "llm_fallback"
        and "413 payload/context limit" in str(a.details.get("reason", ""))
        for a in audit
    )
    repo.close()


def test_reasoning_json_repair_and_empty_content_diagnostics() -> None:
    messy = (
        "Here is my analysis:\n"
        "<think>Thinking about {\"nested\": true} briefly</think>\n"
        "```json\n"
        '{"intent": "support_bug", "priority": "high",}\n'
        "```\n"
        "Hope that helps!"
    )
    parsed = json.loads(extract_and_repair_json(messy))
    assert parsed == {"intent": "support_bug", "priority": "high"}

    prose_wrapped = 'Sure, result: {"intent": "other", "priority": "low"} Cheers!'
    assert json.loads(extract_and_repair_json(prose_wrapped)) == {"intent": "other", "priority": "low"}

    # Empty / null content from reasoning exhaustion raises actionable error
    for empty_val in ("   ", None):
        def _empty_mock(_req: httpx.Request, val=empty_val) -> httpx.Response:
            return httpx.Response(
                200,
                json={"model": "o3-mini", "choices": [{"message": {"content": val}}]},
            )

        p = OpenAICompatibleLLMProvider(
            api_key="sk-empty-test",
            model="o3-mini",
            http_client=httpx.Client(transport=httpx.MockTransport(_empty_mock)),
        )
        try:
            p.complete_with_usage("sys", "usr")
            raise AssertionError("Expected empty content LLMProviderError")
        except LLMProviderError as exc:
            msg = str(exc).lower()
            assert "empty content" in msg
            assert "reasoning effort" in msg


def test_error_diagnostics_and_comprehensive_secret_redaction(tmp_path: Path, monkeypatch) -> None:
    from app.db import SQLiteEventRepository
    from app.main import create_app

    leaked_tokens = (
        "gsk_testsecret123456",
        "sk-proj-secret456789",
        "sk-or-v1-secret999888",
        "AIzaSySecret78901234",
        "csk-secret000111222",
        "xai-secret555666777",
    )
    raw_msg = (
        "Bad auth Authorization: Bearer gsk_testsecret123456 with keys "
        + " ".join(leaked_tokens)
        + " https://api.example.com?api_key=shouldmask"
    )
    masked = redact_provider_secrets(raw_msg)
    for tok in leaked_tokens:
        assert tok not in masked
    assert "shouldmask" not in masked
    assert "[REDACTED]" in masked

    # 401 & 404 actionable diagnostics + redaction in worker error_msg & DLQ
    def _mock_401(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": {"message": f"Invalid key gsk_testsecret123456 and sk-proj-secret456789"}},
        )

    def _mock_404(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"error": {"message": "Model gpt-oss-120b not found (AIzaSySecret78901234)"}},
        )

    p401 = OpenAICompatibleLLMProvider(
        api_key="gsk_testsecret123456",
        base_url="https://api.groq.com/openai/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(_mock_401)),
    )
    try:
        p401.complete_with_usage("sys", "usr")
        raise AssertionError("Expected 401")
    except LLMProviderError as exc:
        s = str(exc)
        assert "401" in s
        assert "gsk_testsecret123456" not in s and "sk-proj-secret456789" not in s
        assert "Base URL" in s

    p404 = OpenAICompatibleLLMProvider(
        api_key="AIzaSySecret78901234",
        base_url="https://api.groq.com/openai/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(_mock_404)),
    )
    try:
        p404.complete_with_usage("sys", "usr")
        raise AssertionError("Expected 404")
    except LLMProviderError as exc:
        s = str(exc)
        assert "404" in s
        assert "AIzaSySecret78901234" not in s
        assert "/v1" in s

    # Worker stores masked error in DB DLQ & Test Connection masks key prefixes too
    repo = SQLiteEventRepository(str(tmp_path / "dlq_redact.db"))
    ev, _ = repo.claim_or_get_event(
        IntakeEventRequest(source="form", external_id="dlq_secret_test", body="Test message"),
        initial_status="queued",
    )
    w = TriageWorker(repo=repo, triager=Triager(p401))
    dlq_ev = w.process_one_job("worker-redact")
    assert dlq_ev is not None and dlq_ev.status == "dead_letter"
    assert "gsk_testsecret123456" not in (dlq_ev.error_msg or "")
    assert "sk-proj-secret456789" not in (dlq_ev.dlq_reason or "")
    repo.close()

    # FastAPI PUT/POST /settings/runtime/test redacts tokens in error banner responses without live HTTP
    import app.main as main_mod

    monkeypatch.setattr(main_mod, "build_llm_provider", lambda _s: p401)
    app = create_app(settings=_settings(tmp_path, admin_api_key="adm_k"), start_worker=False)
    with TestClient(app) as client:
        test_res = client.post(
            "/settings/runtime/test",
            headers={"X-API-Key": "adm_k"},
            json={
                "llm_provider": "openai_compatible",
                "llm_base_url": "https://api.groq.com/openai/v1",
                "llm_model": "openai/gpt-oss-120b",
                "llm_api_key": "gsk_testsecret123456",
            },
        )
        assert test_res.status_code == 200
        test_data = test_res.json()
        assert test_data["ok"] is False
        assert "401" in test_data["message"]
        assert "gsk_testsecret123456" not in test_res.text
        assert "sk-proj-secret456789" not in test_res.text


def test_multitenant_byok_clear_key_isolation_and_ui_presets(tmp_path: Path) -> None:
    from app.main import create_app

    app = create_app(
        settings=_settings(tmp_path, admin_api_key="host_admin_k"),
        start_worker=False,
    )
    with TestClient(app) as client:
        ws_a = client.post("/workspaces", headers={"X-API-Key": "host_admin_k"}, json={"name": "WS A"}).json()
        ws_b = client.post("/workspaces", headers={"X-API-Key": "host_admin_k"}, json={"name": "WS B"}).json()
        h_a = {"X-API-Key": ws_a["api_key"], "X-Workspace-Id": ws_a["workspace_id"]}
        h_b = {"X-API-Key": ws_b["api_key"], "X-Workspace-Id": ws_b["workspace_id"]}

        # Configure distinct keys on WS-A and WS-B
        client.put(
            "/settings/runtime",
            headers=h_a,
            json={
                "llm_provider": "openai_compatible",
                "llm_base_url": "https://api.groq.com/openai/v1",
                "llm_model": "openai/gpt-oss-120b",
                "llm_api_key": "gsk_tenant_alpha_1111",
            },
        )
        client.put(
            "/settings/runtime",
            headers=h_b,
            json={
                "llm_provider": "openai_compatible",
                "llm_base_url": "https://api.openai.com/v1",
                "llm_model": "gpt-4o-mini",
                "llm_api_key": "sk_tenant_bravo_2222",
            },
        )

        # Clear key ONLY on WS-A -> WS-B and default stay untouched
        cleared_a = client.put(
            "/settings/runtime",
            headers=h_a,
            json={"llm_provider": "fallback", "clear_api_key": True},
        )
        assert cleared_a.status_code == 200
        assert cleared_a.json()["api_key_configured"] is False

        check_b = client.get("/settings/runtime", headers=h_b).json()
        assert check_b["api_key_configured"] is True
        assert check_b["api_key_masked"] == "••••2222"
        assert check_b["llm_model"] == "gpt-4o-mini"

        check_def = client.get("/settings/runtime", headers={"X-API-Key": "host_admin_k"}).json()
        assert check_def["api_key_configured"] is False
        assert check_def["llm_provider"] == "fallback"

    # Verify UI BYOK preset dropdown, Reasoning Effort Auto (omit) default, & clear-key safety
    index_html = (ROOT_DIR / "app" / "ui" / "index.html").read_text(encoding="utf-8")
    app_js = (ROOT_DIR / "app" / "ui" / "app.js").read_text(encoding="utf-8")

    assert 'id="sPreset"' in index_html
    for opt in ("groq", "openai", "gemini_compat", "openrouter", "cerebras", "anthropic_compat", "custom"):
        assert f'value="{opt}"' in index_html
    assert '<option value="" selected>Provider default</option>' in index_html
    assert "BYOK_PRESETS" in app_js
    assert "https://api.groq.com/openai/v1" in app_js
    assert "https://generativelanguage.googleapis.com/v1beta/openai/" in app_js
    assert "https://openrouter.ai/api/v1" in app_js
    assert "https://api.cerebras.ai/v1" in app_js
    assert "https://api.anthropic.com/v1" in app_js
    assert '$("sClearKey").checked = false' in app_js
    assert '$("sApiKey").value.length > 0' in app_js
