"""Sprint 4 verification: Landing page, /app routing, Neon repository factory, sandbox autoseed, Docker & Render."""

from __future__ import annotations

import re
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
        assert "Human-in-the-loop AI triage for Gmail, website forms, and GitHub" in html
        assert 'href="/app"' in html
        assert "Try Live Sandbox" in html
        assert 'href="/app?action=create-workspace"' in html
        assert "Create Private Workspace" in html
        assert "1. Ingest" in html
        assert "2. AI Drafts with Your Docs" in html
        assert "3. Human Approves &amp; Teaches" in html
        assert "Strict HITL Guardrail" in html
        assert "Fernet-Encrypted BYOK Keys" in html
        assert "1-Line Embeddable Widget" in html
        # Zero inline <style> or inline <script> blocks
        assert "<style" not in html.lower()
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.IGNORECASE)

        # Static favicon and landing script
        fav_res = client.get("/ui/favicon.svg")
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

    dockerignore = dockerignore_path.read_text(encoding="utf-8")
    for pattern in (".env", "*.db", "tests/", ".git/", "__pycache__/"):
        assert pattern in dockerignore

    render_yaml = render_yaml_path.read_text(encoding="utf-8")
    for expected in (
        "type: web",
        "runtime: docker",
        "plan: free",
        "region: singapore",
        "healthCheckPath: /health",
        "SANDBOX_AUTOSEED",
        "DATABASE_URL",
        "ADMIN_API_KEY",
        "ENCRYPTION_KEY",
        "RESEND_API_KEY",
        "sync: false",
    ):
        assert expected in render_yaml
