"""Sprint 4 verification: Landing page, /app routing, Neon repository factory, sandbox autoseed, Docker & Render."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from app import db_postgres
from app.config import Settings
from app.db import SQLiteEventRepository, create_repository
from app.main import create_app

ROOT_DIR = Path(__file__).resolve().parent.parent
KB_DIR = ROOT_DIR / "knowledge_base"


def _sprint4_settings(tmp_path: Path, **overrides) -> Settings:
    kwargs = dict(
        database_path=str(tmp_path / "sprint4.db"),
        knowledge_base_dir=str(KB_DIR),
        llm_provider="fallback",
        async_intake_enabled=True,
        sandbox_autoseed=False,
        rate_limit_enabled=False,
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


def test_landing_page_app_route_and_strict_csp(tmp_path: Path) -> None:
    app = create_app(settings=_sprint4_settings(tmp_path), start_worker=False)

    with TestClient(app) as client:
        # 1. Public product landing page at /
        land_res = client.get("/")
        assert land_res.status_code == 200
        assert "text/html" in land_res.headers["content-type"]
        assert land_res.headers["x-frame-options"] == "DENY"
        assert land_res.headers["x-content-type-options"] == "nosniff"
        csp = land_res.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "style-src 'self'" in csp
        assert "'unsafe-inline'" not in csp

        html = land_res.text
        assert "One inbox for every inquiry." in html
        assert 'href="/app"' in html
        assert "Explore the demo" in html
        assert 'href="/app?action=create-workspace"' in html
        assert "Create a workspace" in html
        assert "Connect an inbox or form" in html
        assert "Add your answers" in html
        assert "Review before sending" in html
        assert "Start in Standard mode without AI or connect your own AI account" in html
        assert "contact button" in html and "Gmail" in html and "GitHub" in html
        icon = re.search(r'<link rel="icon"[^>]+href="(/ui/favicon\.svg\?v=[\w-]+)"', html)
        assert icon
        icon_url = icon.group(1)
        assert f'src="{icon_url}"' in html
        # Zero inline <style> or inline <script> blocks
        assert "<style" not in html.lower()
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.IGNORECASE)

        # Static favicon and landing script
        fav_res = client.get(icon_url)
        assert fav_res.status_code == 200
        assert "image/svg+xml" in fav_res.headers["content-type"]

        ljs_res = client.get("/ui/landing.js")
        assert ljs_res.status_code == 200
        assert "application/javascript" in ljs_res.headers["content-type"]

        # 2. Main multi-tenant inbox dashboard moved to /app with strict CSP
        app_res = client.get("/app")
        assert app_res.status_code == 200
        app_csp = app_res.headers["content-security-policy"]
        assert "default-src 'self'" in app_csp
        assert "'unsafe-inline'" not in app_csp
        assert 'id="sandboxBanner"' in app_res.text
        assert 'id="workspaceIndicatorBtn"' in app_res.text
        assert f'href="{icon_url}"' in app_res.text
        assert f'src="{icon_url}"' in app_res.text
        assert 'id="createWorkspaceModal"' in app_res.text
        assert 'id="switchWorkspaceModal"' in app_res.text

        # 3. Scoped widget preview endpoint safely validates workspace_id
        demo_default = client.get("/widget/demo")
        assert demo_default.status_code == 200
        assert 'data-endpoint="/webhooks/intake"' in demo_default.text

        demo_ws = client.get("/widget/demo?workspace_id=acme_ws_123")
        assert demo_ws.status_code == 200
        assert 'data-endpoint="/w/acme_ws_123/intake"' in demo_ws.text

        demo_bad = client.get("/widget/demo?workspace_id=bad<script>")
        assert demo_bad.status_code == 422


def test_create_repository_routing_and_postgres_helpers(tmp_path: Path, monkeypatch) -> None:
    # 1. Helper unit checks (SSL mode & FTS token sanitization)
    assert (
        db_postgres.ensure_postgres_sslmode("postgres://u:p@ep-test-pooler.ap-southeast-1.aws.neon.tech/neondb")
        == "postgres://u:p@ep-test-pooler.ap-southeast-1.aws.neon.tech/neondb?sslmode=require"
    )
    assert (
        db_postgres.ensure_postgres_sslmode("postgresql://u:p@localhost:5432/db")
        == "postgresql://u:p@localhost:5432/db"
    )
    assert (
        db_postgres.ensure_postgres_sslmode("postgresql://u:p@host/db?sslmode=verify-full")
        == "postgresql://u:p@host/db?sslmode=verify-full"
    )
    tokens = db_postgres.build_safe_pg_tsquery_tokens('pricing OR "urgent*" AND C++!')
    assert "pricing" in tokens
    assert "urgent" in tokens
    assert all(tok.isalnum() for tok in tokens)

    # 2. SQLite routing via path and via Settings when DATABASE_URL is unset
    local_repo = create_repository(str(tmp_path / "via_path.db"))
    try:
        assert isinstance(local_repo, SQLiteEventRepository)
    finally:
        local_repo.close()

    settings_sqlite = create_repository(Settings(database_path=str(tmp_path / "via_settings.db")))
    try:
        assert isinstance(settings_sqlite, SQLiteEventRepository)
    finally:
        settings_sqlite.close()

    # 3. Postgres routing (mocking __init__ so test runs completely offline)
    captured: list[tuple[str, str | None]] = []

    def fake_pg_init(self, dsn: str, unpooled_dsn: str | None = None, **_kwargs) -> None:
        captured.append((dsn, unpooled_dsn))

    monkeypatch.setattr(db_postgres.PostgresEventRepository, "__init__", fake_pg_init)

    pg_from_str = create_repository("postgresql://user:pw@ep-demo-pooler.aws.neon.tech/siftpane")
    assert isinstance(pg_from_str, db_postgres.PostgresEventRepository)
    assert captured[-1] == ("postgresql://user:pw@ep-demo-pooler.aws.neon.tech/siftpane", None)

    pg_from_settings = create_repository(
        Settings(
            database_path=str(tmp_path / "ignored.db"),
            database_url="postgres://user:pw@pooler.neon.tech/db",
            database_url_unpooled="postgresql://user:pw@direct.neon.tech/db",
        )
    )
    assert isinstance(pg_from_settings, db_postgres.PostgresEventRepository)
    assert captured[-1] == (
        "postgres://user:pw@pooler.neon.tech/db",
        "postgresql://user:pw@direct.neon.tech/db",
    )


def test_sandbox_autoseed_idempotent_across_restarts(tmp_path: Path) -> None:
    db_file = str(tmp_path / "sandbox.db")

    # Disabled when sandbox_autoseed=False
    app_no_seed = create_app(
        settings=_sprint4_settings(tmp_path, database_path=db_file, sandbox_autoseed=False),
        start_worker=False,
    )
    with TestClient(app_no_seed) as client:
        assert client.get("/events").json()["total"] == 0

    # First startup with sandbox_autoseed=True populates 4 realistic inquiries
    app_boot_1 = create_app(
        settings=_sprint4_settings(tmp_path, database_path=db_file, sandbox_autoseed=True),
        start_worker=False,
    )
    with TestClient(app_boot_1) as client:
        res = client.get("/events")
        assert res.status_code == 200
        payload = res.json()
        assert payload["total"] == 4
        statuses = {ev["status"] for ev in payload["items"]}
        intents = {ev["intent"] for ev in payload["items"]}
        assert "needs_approval" in statuses
        assert "processed" in statuses
        assert "spam" in intents

    # Second startup on same DB adds zero duplicates
    app_boot_2 = create_app(
        settings=_sprint4_settings(tmp_path, database_path=db_file, sandbox_autoseed=True),
        start_worker=False,
    )
    with TestClient(app_boot_2) as client:
        assert client.get("/events").json()["total"] == 4


def test_docker_and_render_blueprint_contract() -> None:
    dockerfile_path = ROOT_DIR / "Dockerfile"
    dockerignore_path = ROOT_DIR / ".dockerignore"
    render_yaml_path = ROOT_DIR / "render.yaml"

    assert dockerfile_path.is_file()
    assert dockerignore_path.is_file()
    assert render_yaml_path.is_file()

    dockerfile = dockerfile_path.read_text(encoding="utf-8")
    assert "FROM python:3.13-slim" in dockerfile
    assert "USER appuser" in dockerfile
    assert "uvicorn app.main:app" in dockerfile
    assert "--proxy-headers" in dockerfile
    assert "--forwarded-allow-ips" in dockerfile
    assert "--timeout-keep-alive 75" in dockerfile

    dockerignore = dockerignore_path.read_text(encoding="utf-8")
    for pattern in (".env", "*.db", "tests/", ".git/", "__pycache__/"):
        assert pattern in dockerignore

    render_yaml = render_yaml_path.read_text(encoding="utf-8")
    for expected in (
        "type: web",
        "runtime: docker",
        "plan: free",
        "region: singapore",
        "healthCheckPath: /livez",
        "WORKER_CONCURRENCY",
        "WORKER_IDLE_POLL_SECONDS",
        "SANDBOX_AUTOSEED",
        "PUBLIC_SANDBOX_READONLY",
        "PUBLIC_WORKSPACE_SIGNUP",
        "DATABASE_URL",
        "ADMIN_API_KEY",
        "ENCRYPTION_KEY",
        "RESEND_API_KEY",
        "sync: false",
    ):
        assert expected in render_yaml


def test_public_sandbox_readonly_and_workspace_signup_flags(tmp_path: Path) -> None:
    admin_key = "adm_prod_secret_9876"

    # 1. Default strict mode: ADMIN_API_KEY set and both public flags false -> 401 on default & /workspaces
    app_strict = create_app(
        settings=_sprint4_settings(
            tmp_path,
            database_path=str(tmp_path / "strict.db"),
            admin_api_key=admin_key,
            sandbox_autoseed=True,
            public_sandbox_readonly=False,
            public_workspace_signup=False,
        ),
        start_worker=False,
    )
    with TestClient(app_strict) as client:
        assert client.get("/events").status_code == 401
        assert client.get("/metrics").status_code == 401
        assert client.get("/settings/runtime").status_code == 401
        assert client.post("/workspaces", json={"name": "Blocked Tenant"}).status_code == 401
        assert client.get("/events", headers={"X-API-Key": admin_key}).status_code == 200

    # 2. PUBLIC_SANDBOX_READONLY=true -> GETs on 'default' return 200, writes return 403 unless ADMIN_API_KEY sent
    app_ro = create_app(
        settings=_sprint4_settings(
            tmp_path,
            database_path=str(tmp_path / "readonly.db"),
            admin_api_key=admin_key,
            sandbox_autoseed=True,
            public_sandbox_readonly=True,
            public_workspace_signup=False,
        ),
        start_worker=False,
    )
    with TestClient(app_ro) as client:
        events_res = client.get("/events")
        assert events_res.status_code == 200
        items = events_res.json()["items"]
        assert len(items) == 4
        pending_id = next(it["event_id"] for it in items if it["status"] == "needs_approval")

        assert client.get(f"/events/{pending_id}").status_code == 200
        assert client.get("/metrics").status_code == 200
        assert client.get("/knowledge-base").status_code == 200
        assert client.get("/knowledge-base/docs").status_code == 200
        assert client.get("/dlq").status_code == 200
        assert client.get("/feedback-examples").status_code == 200
        rt_res = client.get("/settings/runtime")
        assert rt_res.status_code == 200
        assert rt_res.json()["api_key_masked"] == ""

        # Non-default workspace & wrong API key still get 401
        assert client.get("/events", headers={"X-Workspace-Id": "ws_private_99"}).status_code == 401
        assert client.get("/events", headers={"X-API-Key": "wrong_key"}).status_code == 401

        # Unauthenticated mutations on 'default' return 403 with inviting message
        expected_msg = (
            "Public sandbox is read-only. Create a free Private Workspace "
            "to test approvals, KB edits, and BYOK."
        )
        for bad_res in (
            client.post(f"/events/{pending_id}/approve", json={}),
            client.post(f"/events/{pending_id}/reject", json={"reason": "test"}),
            client.put("/settings/runtime", json={"llm_provider": "fallback"}),
            client.post("/knowledge-base/docs", json={"filename": "hack.md", "content": "# No"}),
            client.post("/dlq/requeue-all"),
        ):
            assert bad_res.status_code == 403
            assert bad_res.json()["detail"] == expected_msg

        # Admin writes operate on host data. Anonymous examples have no host record.
        admin = {"X-API-Key": admin_key}
        assert client.get("/events", headers=admin).json()["total"] == 0
        assert client.get(f"/events/{pending_id}", headers=admin).status_code == 404
        host = client.post(
            "/webhooks/intake?sync=true", headers=admin,
            json={"source": "website_form", "body": "Please send a quote for our project."},
        )
        assert host.status_code == 200
        host_id = host.json()["event_id"]
        ok_approve = client.post(
            f"/events/{host_id}/approve",
            headers={"X-API-Key": admin_key},
            json={"reviewer": "admin"},
        )
        assert ok_approve.status_code == 200
        assert ok_approve.json()["event"]["status"] == "approved"
        assert client.get(f"/events/{host_id}").status_code == 404
        assert client.get(f"/events/{pending_id}").json()["event"]["status"] == "needs_approval"

        ok_rt = client.put(
            "/settings/runtime",
            headers={"X-API-Key": admin_key},
            json={"llm_provider": "fallback"},
        )
        assert ok_rt.status_code == 200

        # Still blocked when PUBLIC_WORKSPACE_SIGNUP=false
        assert client.post("/workspaces", json={"name": "Still Blocked"}).status_code == 401

    # 3. PUBLIC_WORKSPACE_SIGNUP=true allows unauthenticated workspace creation even when ADMIN_API_KEY is set
    app_signup = create_app(
        settings=_sprint4_settings(
            tmp_path,
            database_path=str(tmp_path / "signup.db"),
            admin_api_key=admin_key,
            sandbox_autoseed=True,
            public_sandbox_readonly=True,
            public_workspace_signup=True,
        ),
        start_worker=False,
    )
    with TestClient(app_signup) as client:
        ws_res = client.post("/workspaces", json={"name": "Public Signup Corp"})
        assert ws_res.status_code == 201
        assert ws_res.headers["cache-control"] == "no-store"
        ws_data = ws_res.json()
        assert ws_data["workspace_id"].startswith("ws_")
        assert ws_data["api_key"].startswith("sp_live_")

        ws_headers = {"X-API-Key": ws_data["api_key"], "X-Workspace-Id": ws_data["workspace_id"]}
        intake = client.post(
            f"/w/{ws_data['workspace_id']}/intake?sync=true", headers=ws_headers,
            json={
                "source": "embed_widget",
                "external_id": "self_serve_1",
                "sender_name": "Alex",
                "sender_email": "alex@acme.io",
                "subject": "Enterprise Onboarding ($18k, 4 weeks)",
                "body": "Need custom FastAPI workflow with $18,000 budget in 4 weeks.",
            },
        )
        assert intake.status_code == 200
        ev_id = intake.json()["event_id"]

        ws_approve = client.post(f"/events/{ev_id}/approve", headers=ws_headers, json={"reviewer": "owner"})
        assert ws_approve.status_code == 200
        assert ws_approve.json()["event"]["status"] == "approved"

        # Workspace key cannot touch 'default'
        assert (
            client.get(
                "/events",
                headers={"X-API-Key": ws_data["api_key"], "X-Workspace-Id": "default"},
            ).status_code
            == 403
        )

    # Verify UI helper handles read-only 403 message explicitly
    app_js = (ROOT_DIR / "app" / "ui" / "app.js").read_text(encoding="utf-8")
    assert "Public sandbox is read-only" in app_js


def test_stateless_db_backed_kb_docs_survive_disk_wipe_and_stay_isolated(tmp_path: Path) -> None:
    db_file = str(tmp_path / "stateless_kb.db")
    kb_boot1 = tmp_path / "kb_boot1"
    shutil.copytree(KB_DIR, kb_boot1)

    app_1 = create_app(
        settings=_sprint4_settings(
            tmp_path,
            database_path=db_file,
            knowledge_base_dir=str(kb_boot1),
            async_intake_enabled=False,
        ),
        start_worker=False,
    )
    with TestClient(app_1) as c1:
        # 1. 'default' seeds 3 bundled docs into kb_docs on startup
        def_docs_1 = c1.get("/knowledge-base/docs")
        assert def_docs_1.status_code == 200
        assert def_docs_1.json()["total"] == 3

        # 2. Edit a 'default' doc via DB API (must not alter file on disk or create _workspaces dir)
        orig_disk_faq = (kb_boot1 / "onboarding_faq.md").read_text(encoding="utf-8")
        put_def = c1.put(
            "/knowledge-base/docs/onboarding_faq.md",
            json={"content": orig_disk_faq + "\n\n## Render Stateless Rule\nAlways persist KB docs in DB.\n"},
        )
        assert put_def.status_code == 200

        # 3. Create WS-A and WS-B, upload pricing doc strictly inside WS-A
        ws_a = c1.post("/workspaces", json={"name": "Stateless Tenant A"}).json()
        ws_b = c1.post("/workspaces", json={"name": "Stateless Tenant B"}).json()
        h_a = {"X-API-Key": ws_a["api_key"], "X-Workspace-Id": ws_a["workspace_id"]}
        h_b = {"X-API-Key": ws_b["api_key"], "X-Workspace-Id": ws_b["workspace_id"]}

        up_a = c1.post(
            "/knowledge-base/docs",
            headers=h_a,
            json={
                "filename": "ws_a_pricing.md",
                "content": "# Enterprise Pricing Tier\nCustom FastAPI pipeline tier starts at $25,000.\n",
            },
        )
        assert up_a.status_code == 201
        assert [d["filename"] for d in c1.get("/knowledge-base/docs", headers=h_a).json()["items"]] == [
            "ws_a_pricing.md"
        ]
        assert c1.get("/knowledge-base/docs", headers=h_b).json()["total"] == 0
        assert "ws_a_pricing.md" not in [
            d["filename"] for d in c1.get("/knowledge-base/docs").json()["items"]
        ]

        # Ensure tenant KB docs were NOT written to container disk
        assert not (kb_boot1 / "_workspaces").exists()
        assert (kb_boot1 / "onboarding_faq.md").read_text(encoding="utf-8") == orig_disk_faq

    # Simulate container restart with wiped ephemeral disk + empty kb_dir
    shutil.rmtree(kb_boot1)
    empty_kb_dir = tmp_path / "kb_boot2_ephemeral_gone"

    app_2 = create_app(
        settings=_sprint4_settings(
            tmp_path,
            database_path=db_file,
            knowledge_base_dir=str(empty_kb_dir),
            async_intake_enabled=False,
        ),
        start_worker=False,
    )
    with TestClient(app_2) as c2:
        # DB-edited 'default' doc & chunks survive restart + reindex without drift
        faq_after = c2.get("/knowledge-base/docs/onboarding_faq.md")
        assert faq_after.status_code == 200
        assert "Always persist KB docs in DB." in faq_after.json()["content"]
        reidx_def = c2.post("/knowledge-base/reindex")
        assert reidx_def.status_code == 200
        assert reidx_def.json()["removed"] == 0

        # WS-A doc survives container restart, reindexes cleanly, and gets cited on new inquiry
        assert [d["filename"] for d in c2.get("/knowledge-base/docs", headers=h_a).json()["items"]] == [
            "ws_a_pricing.md"
        ]
        doc_a = c2.get("/knowledge-base/docs/ws_a_pricing.md", headers=h_a)
        assert doc_a.status_code == 200
        assert "$25,000" in doc_a.json()["content"]

        reidx_a = c2.post("/knowledge-base/reindex", headers=h_a)
        assert reidx_a.status_code == 200
        assert reidx_a.json()["total_chunks"] >= 1
        assert reidx_a.json()["removed"] == 0

        lead_a = c2.post(
            f"/w/{ws_a['workspace_id']}/intake?sync=true", headers=h_a,
            json={
                "source": "embed_widget",
                "external_id": "stateless_lead_1",
                "sender_name": "Priya",
                "sender_email": "priya@corp.io",
                "subject": "Enterprise Pricing Tier ($25,000)",
                "body": "Share details on Custom FastAPI Enterprise Pricing Tier.",
            },
        )
        assert lead_a.status_code == 200
        citations = lead_a.json()["event"]["context_used"]["kb_citations"]
        assert any("ws_a_pricing.md" in cite for cite in citations)

        # WS-B still sees 0 KB docs
        assert c2.get("/knowledge-base/docs", headers=h_b).json()["total"] == 0

    # Upgrade migration case: pre-existing kb_chunks without kb_docs still seeds 'default' kb_docs on boot
    upgrade_db = str(tmp_path / "legacy_chunks.db")
    repo = SQLiteEventRepository(upgrade_db)
    try:
        repo.sync_kb_chunks(
            workspace_id="default",
            desired_rows=[("pricing_and_packages.md", "Tiers", "Legacy chunk", "h1")],
            source_files=["pricing_and_packages.md"],
        )
        assert len(repo.list_kb_docs("default")) == 0
    finally:
        repo.close()

    app_upgrade = create_app(
        settings=_sprint4_settings(
            tmp_path,
            database_path=upgrade_db,
            knowledge_base_dir=str(KB_DIR),
            async_intake_enabled=False,
        ),
        start_worker=False,
    )
    with TestClient(app_upgrade) as c_upg:
        docs_res = c_upg.get("/knowledge-base/docs")
        assert docs_res.status_code == 200
        assert docs_res.json()["total"] == 3


def test_livez_health_resilience_and_worker_event_wakeup(tmp_path: Path, monkeypatch) -> None:
    import time

    # 1. Worker with long 60s idle poll still wakes immediately on intake via notify_new_work()
    app = create_app(
        settings=_sprint4_settings(
            tmp_path,
            database_path=str(tmp_path / "wakeup.db"),
            async_intake_enabled=True,
            worker_concurrency=1,
            worker_poll_interval_ms=250,
            worker_idle_poll_seconds=60.0,
        ),
        start_worker=True,
    )
    with TestClient(app) as client:
        assert client.get("/livez").json() == {"status": "ok", "app": "SiftPane"}

        queued = client.post(
            "/webhooks/intake",
            json={
                "source": "embed_widget",
                "external_id": "wake_fast_1",
                "sender_name": "Sam",
                "sender_email": "sam@fastcorp.io",
                "subject": "Urgent API integration ($20k, 4 weeks)",
                "body": "Looking to launch custom API onboarding in 4 weeks with $20,000 budget.",
            },
        )
        assert queued.status_code == 202
        ev_id = queued.json()["event_id"]

        deadline = time.monotonic() + 3.0
        final_status = "queued"
        while time.monotonic() < deadline:
            res = client.get(f"/events/{ev_id}")
            final_status = res.json()["event"]["status"]
            if final_status == "needs_approval":
                break
            time.sleep(0.05)
        assert final_status == "needs_approval"

        # 2. Simulate transient DB exception: /livez stays 200 ok, /health degrades cleanly (no 500)
        def _boom() -> dict[str, str]:
            raise RuntimeError("secret-dsn-should-not-leak")

        monkeypatch.setattr(app.state.repo, "health_check", _boom)
        livez_res = client.get("/livez")
        assert livez_res.status_code == 200
        assert livez_res.json()["status"] == "ok"

        health_res = client.get("/health")
        assert health_res.status_code == 200
        h_data = health_res.json()
        assert h_data["status"] == "degraded"
        assert h_data["database"] == {"status": "error", "detail": "RuntimeError"}
        assert "secret-dsn-should-not-leak" not in health_res.text

    # 3. Verify Postgres init_schema() skips DDL completely when _schema_already_ready() returns True
    pg_stub = db_postgres.PostgresEventRepository.__new__(db_postgres.PostgresEventRepository)
    pg_stub._dsn = "postgresql://stub/db?sslmode=require"
    pg_stub._migration_dsn = pg_stub._dsn
    monkeypatch.setattr(pg_stub, "_schema_already_ready", lambda: True)
    called_connect = False

    def _forbid_connect(*_args, **_kwargs):
        nonlocal called_connect
        called_connect = True
        raise AssertionError("psycopg.connect should not run when schema is ready")

    monkeypatch.setattr(db_postgres.psycopg, "connect", _forbid_connect)
    pg_stub.init_schema()
    assert called_connect is False
