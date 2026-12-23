"""Sprint 6B verification: per-workspace GitHub webhooks, signed test, Forms switcher, and UI CSP/palette."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from pathlib import Path

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

ROOT_DIR = Path(__file__).resolve().parent.parent
KB_DIR = ROOT_DIR / "knowledge_base"


def _sprint6b_settings(tmp_path: Path, **overrides) -> Settings:
    kwargs = dict(
        database_path=str(tmp_path / "sprint6b.db"),
        knowledge_base_dir=str(KB_DIR),
        llm_provider="fallback",
        async_intake_enabled=False,
        sandbox_autoseed=False,
        rate_limit_enabled=False,
        encryption_key=Fernet.generate_key().decode("ascii"),
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


def _sign_github(secret: str, payload: dict) -> tuple[bytes, str]:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, sig


def test_workspace_github_webhook_validation_and_signature_enforcement(tmp_path: Path) -> None:
    app = create_app(settings=_sprint6b_settings(tmp_path), start_worker=False)

    with TestClient(app) as client:
        ws_a = client.post("/workspaces", json={"name": "GitHub Guard A"}).json()
        h_a = {"X-API-Key": ws_a["api_key"], "X-Workspace-Id": ws_a["workspace_id"]}
        sample_issue = {
            "action": "opened",
            "repository": {"full_name": "acme/core-api"},
            "issue": {"number": 10, "title": "API bug", "body": "Checkout failing with 500"},
        }

        # 1. Unknown workspace -> 404
        res_404 = client.post(
            "/w/ws_missing_9999/webhooks/github",
            headers={"X-GitHub-Event": "issues"},
            json=sample_issue,
        )
        assert res_404.status_code == 404

        # 2. Unconfigured connector -> 400
        res_unconf = client.post(
            f"/w/{ws_a['workspace_id']}/webhooks/github",
            headers={"X-GitHub-Event": "issues"},
            json=sample_issue,
        )
        assert res_unconf.status_code == 400

        # 3. Configure with secret, then disable -> 400
        client.put(
            "/connectors/github",
            headers=h_a,
            json={"enabled": False, "webhook_secret": "sec_guard_1234"},
        )
        raw, sig = _sign_github("sec_guard_1234", sample_issue)
        res_disabled = client.post(
            f"/w/{ws_a['workspace_id']}/webhooks/github",
            headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": sig},
            content=raw,
        )
        assert res_disabled.status_code == 400

        # 4. Enabled but cleared secret -> 400
        client.put(
            "/connectors/github",
            headers=h_a,
            json={"enabled": True, "clear_webhook_secret": True},
        )
        res_nosec = client.post(
            f"/w/{ws_a['workspace_id']}/webhooks/github",
            headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": sig},
            content=raw,
        )
        assert res_nosec.status_code == 400

        # 5. Enabled with secret -> missing or invalid signature returns 401
        client.put(
            "/connectors/github",
            headers=h_a,
            json={"enabled": True, "webhook_secret": "sec_guard_1234"},
        )
        assert (
            client.post(
                f"/w/{ws_a['workspace_id']}/webhooks/github",
                headers={"X-GitHub-Event": "issues"},
                content=raw,
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/w/{ws_a['workspace_id']}/webhooks/github",
                headers={
                    "X-GitHub-Event": "issues",
                    "X-Hub-Signature-256": "sha256=" + "0" * 64,
                },
                content=raw,
            ).status_code
            == 401
        )


def test_workspace_github_webhook_ping_repo_filter_and_isolation(tmp_path: Path) -> None:
    app = create_app(
        settings=_sprint6b_settings(tmp_path, async_intake_enabled=False),
        start_worker=False,
    )
    secret_a = "ghsec_alpha_workspace_88"

    with TestClient(app) as client:
        ws_a = client.post("/workspaces", json={"name": "Alpha GH"}).json()
        ws_b = client.post("/workspaces", json={"name": "Beta GH"}).json()
        h_a = {"X-API-Key": ws_a["api_key"], "X-Workspace-Id": ws_a["workspace_id"]}
        h_b = {"X-API-Key": ws_b["api_key"], "X-Workspace-Id": ws_b["workspace_id"]}

        client.put(
            "/connectors/github",
            headers=h_a,
            json={"enabled": True, "repo_filter": "Acme/Target-Repo", "webhook_secret": secret_a},
        )

        # 1. Signed ping updates last_status="connected" and last_sync_at
        ping_raw, ping_sig = _sign_github(secret_a, {"zen": "Keep it logically awesome."})
        ping_res = client.post(
            f"/w/{ws_a['workspace_id']}/webhooks/github",
            headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": ping_sig},
            content=ping_raw,
        )
        assert ping_res.status_code == 200
        ping_json = ping_res.json()
        assert ping_json["ignored"] is True
        assert ping_json["reason"] == "GitHub webhook ping verified"

        gh_item_after_ping = next(
            it for it in client.get("/connectors", headers=h_a).json()["items"] if it["connector_type"] == "github"
        )
        assert gh_item_after_ping["last_status"] == "connected"
        assert gh_item_after_ping["last_sync_at"] is not None
        assert gh_item_after_ping["last_error"] == ""

        # 2. Mismatched repo ignored cleanly with zero ingested event
        mismatch_payload = {
            "action": "opened",
            "repository": {"full_name": "other-org/wrong-repo"},
            "issue": {"number": 55, "title": "Other repo bug", "body": "Not for ws_a"},
        }
        mis_raw, mis_sig = _sign_github(secret_a, mismatch_payload)
        mis_res = client.post(
            f"/w/{ws_a['workspace_id']}/webhooks/github",
            headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": mis_sig},
            content=mis_raw,
        )
        assert mis_res.status_code == 200
        assert mis_res.json()["ignored"] is True
        assert mis_res.json()["reason"] == "Repository did not match workspace filter"
        assert client.get("/events", headers=h_a).json()["total"] == 0

        # 3. Matching repo (case-insensitive) ingests strictly into ws_a
        match_payload = {
            "action": "opened",
            "repository": {"full_name": "acme/target-repo"},
            "issue": {
                "number": 101,
                "title": "Production checkout timeout 500 error",
                "body": "All EU checkouts returning HTTP 500 after deploy.",
                "user": {"login": "octo-dev"},
                "labels": [{"name": "bug"}, {"name": "urgent"}],
            },
        }
        ok_raw, ok_sig = _sign_github(secret_a, match_payload)
        ok_res = client.post(
            f"/w/{ws_a['workspace_id']}/webhooks/github",
            headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": ok_sig},
            content=ok_raw,
        )
        assert ok_res.status_code == 200
        ev_id = ok_res.json()["event_id"]

        ws_a_events = client.get("/events", headers=h_a).json()
        assert ws_a_events["total"] == 1
        assert ws_a_events["items"][0]["event_id"] == ev_id
        assert ws_a_events["items"][0]["workspace_id"] == ws_a["workspace_id"]
        assert ws_a_events["items"][0]["priority"] == "high"

        # Invisible in ws_b and 'default'
        assert client.get("/events", headers=h_b).json()["total"] == 0
        assert client.get("/events").json()["total"] == 0

        # Duplicate redelivery skips cleanly inside ws_a
        dup_res = client.post(
            f"/w/{ws_a['workspace_id']}/webhooks/github",
            headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": ok_sig},
            content=ok_raw,
        )
        assert dup_res.status_code == 200
        assert dup_res.json()["outcome"] == "duplicate_skipped"


def test_signed_github_test_endpoint_and_sandbox_protection(tmp_path: Path) -> None:
    admin_key = "adm_gh_test_key"
    app = create_app(
        settings=_sprint6b_settings(
            tmp_path,
            admin_api_key=admin_key,
            public_sandbox_readonly=True,
            public_workspace_signup=True,
        ),
        start_worker=False,
    )

    with TestClient(app) as client:
        # 1. Public sandbox rejects POST /connectors/github/test with 403
        ro_res = client.post("/connectors/github/test")
        assert ro_res.status_code == 403

        # 2. Private workspace without saved secret returns 400
        ws = client.post("/workspaces", json={"name": "Signed Test WS"}).json()
        h_ws = {"X-API-Key": ws["api_key"], "X-Workspace-Id": ws["workspace_id"]}
        missing_res = client.post("/connectors/github/test", headers=h_ws)
        assert missing_res.status_code == 400
        assert "Save a GitHub webhook secret first" in missing_res.json()["detail"]

        # 3. Save secret (blank repo_filter defaults to acme/siftpane-demo) and trigger two signed tests
        client.put(
            "/connectors/github",
            headers=h_ws,
            json={"enabled": True, "webhook_secret": "test_hmac_secret_123"},
        )
        t1 = client.post("/connectors/github/test", headers=h_ws)
        assert t1.status_code == 200
        d1 = t1.json()
        assert d1["ok"] is True
        assert d1["signature_verified"] is True
        assert d1["repo"] == "acme/siftpane-demo"
        assert d1["status"] == "needs_approval"

        t2 = client.post("/connectors/github/test", headers=h_ws)
        assert t2.status_code == 200
        assert t2.json()["event_id"] != d1["event_id"]

        ev_list = client.get("/events", headers=h_ws).json()
        assert ev_list["total"] == 2
        assert client.get("/events").json()["total"] == 0

        gh_status = next(
            it for it in client.get("/connectors", headers=h_ws).json()["items"] if it["connector_type"] == "github"
        )
        assert gh_status["last_status"] == "configured"
        assert gh_status["last_sync_at"] is None


def test_stage6b_ui_csp_blue_palette_and_widget_bindings(tmp_path: Path) -> None:
    ui_dir = ROOT_DIR / "app" / "ui"
    landing_html = (ui_dir / "landing.html").read_text(encoding="utf-8")
    index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
    styles_css = (ui_dir / "styles.css").read_text(encoding="utf-8")
    widget_js = (ui_dir / "widget.js").read_text(encoding="utf-8")
    app_js = (ui_dir / "app.js").read_text(encoding="utf-8")

    # Zero inline <script>, zero inline style="...", zero inline on*= event handlers in HTML
    inline_evt_re = re.compile(r"\bon[a-z]+\s*=", re.IGNORECASE)
    for name, html in (("landing.html", landing_html), ("index.html", index_html)):
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.IGNORECASE), f"Inline script in {name}"
        assert "<style" not in html.lower(), f"Inline <style> tag in {name}"
        assert 'style="' not in html.lower(), f"Inline style attribute in {name}"
        assert not inline_evt_re.search(html), f"Inline event handler in {name}"

    # Unified SaaS blue palette tokens & a.btn-cta styling
    assert "--cta: #2563eb;" in styles_css
    assert "--cta-hover: #1d4ed8;" in styles_css
    assert "#1b4332" not in styles_css.lower()
    assert "a.btn-cta" in styles_css
    widget_css = (ui_dir / "widget.css").read_text(encoding="utf-8")
    assert "/widget.css" in widget_js
    assert "--sp-primary: #2563eb" in widget_css
    assert "--sp-hover: #1d4ed8" in widget_css
    assert ".status-connected" in styles_css
    assert ".status-configured" in styles_css
    assert ".status-dry_run" in styles_css
    assert ".status-error" in styles_css

    # App JS widget preview selector, /w/{ws}/intake test inquiry, 3-tab Forms switcher, and GitHub UI
    assert ".widget-preview-frame" in app_js
    assert ".widget-iframe" not in app_js
    assert '"/w/" + encodeURIComponent(state.workspaceId || "default") + "/intake"' in app_js
    assert 'button.textContent = "Sending..."' in app_js or 'btn.textContent = "Sending..."' in app_js
    assert "Set up a shared secret" in index_html
    assert "Simulated actions never send email" in index_html
    assert 'isLiveEmail ? "Live" : "Simulation"' in app_js
    assert "event_created" in app_js and "event_updated" in app_js and "event_triaged" in app_js
    assert "queued_or_processing" in app_js
    assert 'apiJson("/connectors")' in app_js
    assert 'apiJson("/connectors/github/test"' in app_js
    assert "crypto.getRandomValues" in app_js
    assert 'data-forms-tab="widget"' in index_html
    assert 'data-forms-tab="html"' in index_html
    assert 'data-forms-tab="webhook"' in index_html
    assert 'id="githubConnectorForm"' in index_html
    assert 'id="connDotForms"' in index_html

    # Strict HTTP headers verified on live FastAPI test app
    app = create_app(settings=_sprint6b_settings(tmp_path), start_worker=False)
    with TestClient(app) as client:
        for path in ("/", "/app"):
            resp = client.get(path)
            assert resp.status_code == 200
            csp = resp.headers["content-security-policy"]
            assert "script-src 'self'" in csp
            assert "style-src 'self'" in csp
            assert "'unsafe-inline'" not in csp


def test_processing_status_counts_and_actions_dry_run_mode(tmp_path: Path) -> None:
    from app.models import IntakeEventRequest

    app = create_app(
        settings=_sprint6b_settings(
            tmp_path,
            async_intake_enabled=True,
            actions_dry_run=True,
            resend_api_key="re_live_configured_key",
            smtp_host="smtp.gmail.com",
            smtp_username="ops@gmail.com",
            smtp_password="secret_pw",
        ),
        start_worker=False,
    )

    with TestClient(app) as client:
        ws = client.post("/workspaces", json={"name": "Processing & DryRun WS"}).json()
        ws_id = ws["workspace_id"]
        h_ws = {"X-API-Key": ws["api_key"], "X-Workspace-Id": ws_id}

        # Directly claim a job into 'processing' status to simulate mid-flight worker triage
        intake = IntakeEventRequest(
            source="embed_widget",
            external_id="proc_test_1",
            sender_name="Jordan",
            sender_email="jordan@example.com",
            subject="Mid-flight processing check",
            body="Need enterprise quote for $25k portal.",
        )
        ev, claimed = app.state.repo.claim_or_get_event(
            intake,
            initial_status="processing",
            workspace_id=ws_id,
        )
        assert claimed is True
        assert ev.status == "processing"

        # Metrics must include 'processing' in total_events, processing_count, and queued_or_processing
        metrics = client.get("/metrics", headers=h_ws).json()
        assert metrics["total_events"] >= 1
        assert metrics["processing_count"] == 1
        assert metrics["queue_depth"] == 0
        assert metrics["queued_or_processing"] == 1

        # /events?status=queued&include_processing=true surfaces processing jobs for the UI Queued tab
        queued_ui = client.get("/events?status=queued&include_processing=true", headers=h_ws).json()
        assert queued_ui["total"] == 1
        assert queued_ui["items"][0]["event_id"] == ev.event_id
        assert queued_ui["items"][0]["status"] == "processing"

        # All-events listing also includes it
        all_ev = client.get("/events", headers=h_ws).json()
        assert all_ev["total"] == 1

        # Outbound Email reflects ACTIONS_DRY_RUN=true on both /health and /connectors (even with SMTP/Resend set)
        health = client.get("/health").json()
        assert health["actions_dry_run"] is True
        assert health["connectors"]["email"] is False

        conn_ws = client.get("/connectors", headers=h_ws).json()
        assert conn_ws["actions_dry_run"] is True
        assert conn_ws["outbound_email_live"] is False

        conn_def = client.get("/connectors").json()
        assert conn_def["actions_dry_run"] is True
        assert conn_def["outbound_email_live"] is False

        # Approving a triaged event when ACTIONS_DRY_RUN=true records dry_run instead of calling Resend/SMTP
        synced = client.post(
            f"/w/{ws_id}/intake?sync=true", headers=h_ws,
            json={
                "source": "embed_widget",
                "external_id": "dry_run_sync_2",
                "sender_email": "lead@acme.io",
                "subject": "Enterprise Quote",
                "body": "We want custom automation with $25k budget in 4 weeks.",
            },
        )
        assert synced.status_code == 200
        ev2_id = synced.json()["event_id"]
        approved = client.post(f"/events/{ev2_id}/approve", headers=h_ws, json={}).json()
        assert approved["action_executions"][0]["status"] == "dry_run"
