"""Sprint 6A verification: per-workspace connectors DB layer, encryption, CRUD API & isolation."""

from __future__ import annotations

import inspect
import json
import sqlite3
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import db_postgres
from app.config import Settings
from app.db import SQLiteEventRepository
from app.main import create_app
from app.security import SecretCipher

ROOT_DIR = Path(__file__).resolve().parent.parent
KB_DIR = ROOT_DIR / "knowledge_base"


def _sprint6_settings(tmp_path: Path, **overrides) -> Settings:
    kwargs = dict(
        database_path=str(tmp_path / "sprint6.db"),
        knowledge_base_dir=str(KB_DIR),
        llm_provider="fallback",
        async_intake_enabled=False,
        sandbox_autoseed=False,
        rate_limit_enabled=False,
        encryption_key=Fernet.generate_key().decode("ascii"),
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


def test_connector_secrets_encrypted_at_rest_and_app_password_stripped(tmp_path: Path) -> None:
    fernet_key = Fernet.generate_key().decode("ascii")
    db_file = tmp_path / "enc_connectors.db"
    app = create_app(
        settings=_sprint6_settings(tmp_path, database_path=str(db_file), encryption_key=fernet_key),
        start_worker=False,
    )
    gh_secret = "ghsec_super_secret_8899"
    gmail_pw_spaced = "abcd efgh ijkl mnop"
    gmail_pw_clean = "abcdefghijklmnop"

    with TestClient(app) as client:
        ws = client.post("/workspaces", json={"name": "Connector Enc Corp"}).json()
        headers = {"X-API-Key": ws["api_key"], "X-Workspace-Id": ws["workspace_id"]}

        res_gh = client.put(
            "/connectors/github",
            headers=headers,
            json={"enabled": True, "repo_filter": "  acme/core-api  ", "webhook_secret": gh_secret},
        )
        assert res_gh.status_code == 200
        assert res_gh.json()["config"]["repo_filter"] == "acme/core-api"
        assert res_gh.json()["last_status"] == "configured"

        res_gm = client.put(
            "/connectors/gmail",
            headers=headers,
            json={
                "enabled": True,
                "user": "ops@acme.io",
                "app_password": gmail_pw_spaced,
                "folder": "Support",
                "unread_only": False,
                "default_limit": 25,
            },
        )
        assert res_gm.status_code == 200
        assert res_gm.json()["last_status"] == "configured"

    # Inspect SQLite rows directly to guarantee Fernet encryption and whitespace stripping
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    try:
        rows = {
            r["connector_type"]: r
            for r in conn.execute(
                "SELECT * FROM workspace_connectors WHERE workspace_id = ?",
                (ws["workspace_id"],),
            ).fetchall()
        }
    finally:
        conn.close()

    assert set(rows.keys()) == {"github", "gmail"}
    cipher = SecretCipher(fernet_key)

    gh_row = rows["github"]
    assert gh_secret not in gh_row["encrypted_secrets"]
    assert gh_secret not in gh_row["config_json"]
    assert cipher.decrypt_json(gh_row["encrypted_secrets"]) == {"webhook_secret": gh_secret}

    gm_row = rows["gmail"]
    assert gmail_pw_spaced not in gm_row["encrypted_secrets"]
    assert gmail_pw_clean not in gm_row["encrypted_secrets"]
    assert gmail_pw_clean not in gm_row["config_json"]
    assert cipher.decrypt_json(gm_row["encrypted_secrets"]) == {"app_password": gmail_pw_clean}
    assert json.loads(gm_row["config_json"]) == {
        "default_limit": 25,
        "folder": "Support",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "unread_only": False,
        "user": "ops@acme.io",
    }


def test_connector_secret_preservation_and_clearing(tmp_path: Path) -> None:
    fernet_key = Fernet.generate_key().decode("ascii")
    db_file = tmp_path / "preserve.db"
    app = create_app(
        settings=_sprint6_settings(tmp_path, database_path=str(db_file), encryption_key=fernet_key),
        start_worker=False,
    )

    with TestClient(app) as client:
        ws = client.post("/workspaces", json={"name": "Preserve Corp"}).json()
        headers = {"X-API-Key": ws["api_key"], "X-Workspace-Id": ws["workspace_id"]}

        # Initial save for both GitHub and Gmail
        client.put(
            "/connectors/github",
            headers=headers,
            json={"enabled": True, "repo_filter": "acme/backend", "webhook_secret": "gh_keep_9876"},
        )
        client.put(
            "/connectors/gmail",
            headers=headers,
            json={
                "enabled": True,
                "user": "inbox@acme.io",
                "app_password": "aaaa bbbb cccc dddd",
                "folder": "INBOX",
            },
        )

        # Partial update on GitHub (disable without resending secret or repo_filter)
        gh_disable = client.put("/connectors/github", headers=headers, json={"enabled": False})
        assert gh_disable.status_code == 200
        gh_body = gh_disable.json()
        assert gh_body["enabled"] is False
        assert gh_body["configured"] is True
        assert gh_body["has_webhook_secret"] is True
        assert gh_body["webhook_secret_masked"] == "••••9876"
        assert gh_body["config"]["repo_filter"] == "acme/backend"
        assert gh_body["last_status"] == "disabled"

        # Re-enable with empty string secret -> still preserves stored secret
        gh_reenable = client.put(
            "/connectors/github",
            headers=headers,
            json={"enabled": True, "webhook_secret": ""},
        )
        assert gh_reenable.status_code == 200
        assert gh_reenable.json()["has_webhook_secret"] is True
        assert gh_reenable.json()["last_status"] == "configured"

        # Explicit clear_webhook_secret=True wipes stored secret
        gh_cleared = client.put(
            "/connectors/github",
            headers=headers,
            json={"enabled": True, "clear_webhook_secret": True},
        )
        assert gh_cleared.status_code == 200
        assert gh_cleared.json()["has_webhook_secret"] is False
        assert gh_cleared.json()["webhook_secret_masked"] == ""
        assert gh_cleared.json()["configured"] is False
        assert gh_cleared.json()["last_status"] == "unconfigured"

        # Partial update on Gmail (change folder & toggle enabled without resending app_password)
        gm_folder = client.put(
            "/connectors/gmail",
            headers=headers,
            json={"enabled": True, "folder": "SalesLeads", "app_password": ""},
        )
        assert gm_folder.status_code == 200
        assert gm_folder.json()["config"]["user"] == "inbox@acme.io"
        assert gm_folder.json()["config"]["folder"] == "SalesLeads"
        assert gm_folder.json()["has_app_password"] is True
        assert gm_folder.json()["app_password_masked"] == "••••dddd"

        gm_disable = client.put("/connectors/gmail", headers=headers, json={"enabled": False})
        assert gm_disable.status_code == 200
        assert gm_disable.json()["enabled"] is False
        assert gm_disable.json()["has_app_password"] is True
        assert gm_disable.json()["last_status"] == "disabled"

        # Explicit clear_app_password=True wipes stored secret
        gm_cleared = client.put(
            "/connectors/gmail",
            headers=headers,
            json={"enabled": True, "user": "inbox@acme.io", "clear_app_password": True},
        )
        assert gm_cleared.status_code == 200
        assert gm_cleared.json()["has_app_password"] is False
        assert gm_cleared.json()["app_password_masked"] == ""
        assert gm_cleared.json()["configured"] is False
        assert gm_cleared.json()["last_status"] == "unconfigured"

    conn = sqlite3.connect(str(db_file))
    try:
        rows = conn.execute(
            "SELECT connector_type, encrypted_secrets FROM workspace_connectors WHERE workspace_id = ?",
            (ws["workspace_id"],),
        ).fetchall()
        assert dict(rows) == {"github": "", "gmail": ""}
    finally:
        conn.close()


def test_connector_responses_never_leak_raw_secrets(tmp_path: Path) -> None:
    host_gh_sec = "host_gh_secret_7722"
    host_gm_pw = "host_gmail_pw_3344"
    tenant_gh_sec = "whsec_never_leak_tok_9911"
    tenant_gm_pw_spaced = "zzzz xxxx yyyy 4488"
    tenant_gm_pw_clean = "zzzzxxxxyyyy4488"

    app = create_app(
        settings=_sprint6_settings(
            tmp_path,
            github_webhook_secret=host_gh_sec,
            gmail_imap_user="host-admin@gmail.com",
            gmail_imap_app_password=host_gm_pw,
        ),
        start_worker=False,
    )

    with TestClient(app) as client:
        # Check 'default' workspace redaction first
        def_res = client.get("/connectors")
        assert def_res.status_code == 200
        assert host_gh_sec not in def_res.text
        assert host_gm_pw not in def_res.text
        def_items = {it["connector_type"]: it for it in def_res.json()["items"]}
        assert def_items["forms"]["webhook_url"] == "/webhooks/intake"
        assert def_items["github"]["webhook_url"] == "/webhooks/github"
        assert def_items["github"]["webhook_secret_masked"] == "••••7722"
        assert def_items["gmail"]["app_password_masked"] == "••••3344"

        # Tenant workspace
        ws = client.post("/workspaces", json={"name": "Redact Tenant"}).json()
        headers = {"X-API-Key": ws["api_key"], "X-Workspace-Id": ws["workspace_id"]}

        put_gh = client.put(
            "/connectors/github",
            headers=headers,
            json={"enabled": True, "webhook_secret": tenant_gh_sec},
        )
        put_gm = client.put(
            "/connectors/gmail",
            headers=headers,
            json={"enabled": True, "user": "team@tenant.io", "app_password": tenant_gm_pw_spaced},
        )
        get_ws = client.get("/connectors", headers=headers)

        for response in (put_gh, put_gm, get_ws):
            assert response.status_code == 200
            for forbidden in (
                host_gh_sec,
                host_gm_pw,
                tenant_gh_sec,
                tenant_gm_pw_spaced,
                tenant_gm_pw_clean,
            ):
                assert forbidden not in response.text

        items = {it["connector_type"]: it for it in get_ws.json()["items"]}
        assert items["forms"]["webhook_url"] == f"/w/{ws['workspace_id']}/intake"
        assert items["github"]["webhook_url"] == f"/w/{ws['workspace_id']}/webhooks/github"
        assert items["github"]["has_webhook_secret"] is True
        assert items["github"]["webhook_secret_masked"] == "••••9911"
        assert items["gmail"]["webhook_url"] is None
        assert items["gmail"]["has_app_password"] is True
        assert items["gmail"]["app_password_masked"] == "••••4488"


def test_connector_multi_tenant_isolation_and_delete(tmp_path: Path) -> None:
    app = create_app(
        settings=_sprint6_settings(
            tmp_path,
            github_webhook_secret="host_only_gh_9999",
            gmail_imap_user="host_only@gmail.com",
            gmail_imap_app_password="host_only_pw_1111",
        ),
        start_worker=False,
    )

    with TestClient(app) as client:
        ws_a = client.post("/workspaces", json={"name": "Alpha WS"}).json()
        ws_b = client.post("/workspaces", json={"name": "Beta WS"}).json()
        h_a = {"X-API-Key": ws_a["api_key"], "X-Workspace-Id": ws_a["workspace_id"]}
        h_b = {"X-API-Key": ws_b["api_key"], "X-Workspace-Id": ws_b["workspace_id"]}

        # Unconfigured tenant workspaces MUST NOT inherit or see host env vars
        items_a_empty = {it["connector_type"]: it for it in client.get("/connectors", headers=h_a).json()["items"]}
        assert items_a_empty["github"]["configured"] is False
        assert items_a_empty["github"]["last_status"] == "unconfigured"
        assert items_a_empty["gmail"]["configured"] is False
        assert items_a_empty["gmail"]["config"]["user"] == ""

        # Configure connectors in Alpha only
        assert (
            client.put(
                "/connectors/github",
                headers=h_a,
                json={"enabled": True, "repo_filter": "alpha/repo", "webhook_secret": "alpha_gh_sec_1234"},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/connectors/gmail",
                headers=h_a,
                json={"enabled": True, "user": "alpha@company.io", "app_password": "alpha pw 1234 5678"},
            ).status_code
            == 200
        )

        # Configure separate GitHub connector in Beta
        assert (
            client.put(
                "/connectors/github",
                headers=h_b,
                json={"enabled": True, "repo_filter": "beta/repo", "webhook_secret": "beta_gh_sec_5678"},
            ).status_code
            == 200
        )

        # Alpha and Beta remain completely isolated
        items_b = {it["connector_type"]: it for it in client.get("/connectors", headers=h_b).json()["items"]}
        assert items_b["github"]["config"]["repo_filter"] == "beta/repo"
        assert items_b["github"]["webhook_secret_masked"] == "••••5678"
        assert items_b["gmail"]["configured"] is False
        assert items_b["gmail"]["config"]["user"] == ""

        # 'default' unaffected by Alpha's config
        def_items = {it["connector_type"]: it for it in client.get("/connectors").json()["items"]}
        assert def_items["gmail"]["config"]["user"] == "host_only@gmail.com"
        assert def_items["github"]["webhook_secret_masked"] == "••••9999"

        # Cross-tenant access with Beta's key + Alpha's X-Workspace-Id MUST return 403
        spoof_headers = {"X-API-Key": ws_b["api_key"], "X-Workspace-Id": ws_a["workspace_id"]}
        assert client.get("/connectors", headers=spoof_headers).status_code == 403
        assert (
            client.put("/connectors/github", headers=spoof_headers, json={"enabled": False}).status_code
            == 403
        )
        assert (
            client.put("/connectors/gmail", headers=spoof_headers, json={"enabled": False}).status_code
            == 403
        )
        assert client.delete("/connectors/github", headers=spoof_headers).status_code == 403

        # Missing API key for Alpha fails cleanly with 401
        assert client.get("/connectors", headers={"X-Workspace-Id": ws_a["workspace_id"]}).status_code == 401

        # Unsupported delete types return 400
        assert client.delete("/connectors/forms", headers=h_a).status_code == 400
        assert client.delete("/connectors/slack", headers=h_a).status_code == 400

        # Delete Alpha's GitHub connector; Beta remains untouched
        del1 = client.delete("/connectors/github", headers=h_a)
        assert del1.status_code == 200
        assert del1.json() == {"deleted": True, "connector_type": "github"}

        del2 = client.delete("/connectors/github", headers=h_a)
        assert del2.status_code == 200
        assert del2.json() == {"deleted": False, "connector_type": "github"}

        items_a_after = {it["connector_type"]: it for it in client.get("/connectors", headers=h_a).json()["items"]}
        assert items_a_after["github"]["configured"] is False
        assert items_a_after["gmail"]["configured"] is True

        items_b_after = {it["connector_type"]: it for it in client.get("/connectors", headers=h_b).json()["items"]}
        assert items_b_after["github"]["configured"] is True


def test_connector_public_sandbox_readonly_guards(tmp_path: Path) -> None:
    admin_key = "adm_sprint6_key_9876"

    # Strict mode when public_sandbox_readonly=False -> 401 unauthenticated
    app_strict = create_app(
        settings=_sprint6_settings(
            tmp_path,
            database_path=str(tmp_path / "strict_conn.db"),
            admin_api_key=admin_key,
            public_sandbox_readonly=False,
        ),
        start_worker=False,
    )
    with TestClient(app_strict) as client:
        assert client.get("/connectors").status_code == 401
        assert client.get("/connectors", headers={"X-API-Key": admin_key}).status_code == 200

    # Read-only sandbox mode -> GET /connectors returns 200; writes return 403 without admin key
    app_ro = create_app(
        settings=_sprint6_settings(
            tmp_path,
            database_path=str(tmp_path / "ro_conn.db"),
            admin_api_key=admin_key,
            public_sandbox_readonly=True,
        ),
        start_worker=False,
    )
    with TestClient(app_ro) as client:
        get_res = client.get("/connectors")
        assert get_res.status_code == 200
        assert len(get_res.json()["items"]) == 3

        for res in (
            client.put("/connectors/github", json={"enabled": True, "webhook_secret": "hack_1234"}),
            client.put(
                "/connectors/gmail",
                json={"enabled": True, "user": "hack@gmail.com", "app_password": "hackpw"},
            ),
            client.delete("/connectors/github"),
            client.delete("/connectors/gmail"),
        ):
            assert res.status_code == 403

        # Admin API key still works for mutations on 'default'
        ok_put = client.put(
            "/connectors/github",
            headers={"X-API-Key": admin_key},
            json={"enabled": True, "webhook_secret": "admin_gh_sec_4321"},
        )
        assert ok_put.status_code == 200
        assert ok_put.json()["webhook_secret_masked"] == "••••4321"

        ok_del = client.delete("/connectors/github", headers={"X-API-Key": admin_key})
        assert ok_del.status_code == 200
        assert ok_del.json()["deleted"] is True


def test_gmail_connector_ssrf_and_input_validation(tmp_path: Path) -> None:
    app = create_app(settings=_sprint6_settings(tmp_path), start_worker=False)

    with TestClient(app) as client:
        ws = client.post("/workspaces", json={"name": "SSRF Guard WS"}).json()
        headers = {"X-API-Key": ws["api_key"], "X-Workspace-Id": ws["workspace_id"]}

        for bad_host in (
            "127.0.0.1",
            "169.254.169.254",
            "localhost",
            "::1",
            "[::1]",
            "10.0.0.1",
            "192.168.1.50",
            "mail.internal",
            "metadata.google.internal",
            "metadata",
            "",
        ):
            res = client.put(
                "/connectors/gmail",
                headers=headers,
                json={
                    "enabled": True,
                    "user": "valid@gmail.com",
                    "app_password": "abcd efgh ijkl mnop",
                    "imap_host": bad_host,
                },
            )
            assert res.status_code == 400, f"Expected 400 for bad host {bad_host!r}, got {res.status_code}"

        # Disabled state still rejects SSRF host
        res_disabled_ssrf = client.put(
            "/connectors/gmail",
            headers=headers,
            json={"enabled": False, "imap_host": "127.0.0.1"},
        )
        assert res_disabled_ssrf.status_code == 400

        # Invalid email rejected when enabled=True
        for bad_email in ("", "not-an-email", "missing@domain"):
            res_email = client.put(
                "/connectors/gmail",
                headers=headers,
                json={
                    "enabled": True,
                    "user": bad_email,
                    "app_password": "abcd efgh ijkl mnop",
                    "imap_host": "imap.gmail.com",
                },
            )
            assert res_email.status_code == 400

        # Invalid port and limit bounds rejected with 422
        assert (
            client.put(
                "/connectors/gmail",
                headers=headers,
                json={"enabled": False, "imap_port": 0},
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/connectors/gmail",
                headers=headers,
                json={"enabled": False, "imap_port": 70000},
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/connectors/gmail",
                headers=headers,
                json={"enabled": False, "default_limit": 51},
            ).status_code
            == 422
        )


def test_workspace_connectors_repo_lifecycle_and_postgres_parity(tmp_path: Path) -> None:
    repo = SQLiteEventRepository(str(tmp_path / "repo_conn.db"))
    try:
        repo.create_workspace("ws_repo_1", "Repo WS 1", "hash_1")
        repo.create_workspace("ws_repo_2", "Repo WS 2", "hash_2")

        rec1 = repo.upsert_workspace_connector(
            workspace_id="ws_repo_1",
            connector_type="gmail",
            enabled=True,
            config_json='{"user":"a@b.com"}',
            encrypted_secrets="enc_blob_1",
            last_status="configured",
            last_error="",
        )
        assert rec1.enabled is True
        assert rec1.last_sync_at is None
        assert rec1.last_status == "configured"

        # Update sync state with timestamp
        repo.update_connector_sync_state(
            workspace_id="ws_repo_1",
            connector_type="gmail",
            last_status="ok",
            last_error="",
            last_sync_at="2026-12-21T10:00:00.000000+00:00",
        )
        fetched = repo.get_workspace_connector("ws_repo_1", "gmail")
        assert fetched is not None
        assert fetched.last_sync_at == "2026-12-21T10:00:00.000000+00:00"
        assert fetched.last_status == "ok"

        # Error update with last_sync_at=None keeps previous last_sync_at intact
        repo.update_connector_sync_state(
            workspace_id="ws_repo_1",
            connector_type="gmail",
            last_status="error",
            last_error="IMAP timeout",
            last_sync_at=None,
        )
        fetched2 = repo.get_workspace_connector("ws_repo_1", "gmail")
        assert fetched2 is not None
        assert fetched2.last_sync_at == "2026-12-21T10:00:00.000000+00:00"
        assert fetched2.last_status == "error"
        assert fetched2.last_error == "IMAP timeout"

        # Disabled connector does not show in list_enabled_connectors
        repo.upsert_workspace_connector(
            workspace_id="ws_repo_2",
            connector_type="gmail",
            enabled=False,
            config_json="{}",
            encrypted_secrets="",
            last_status="disabled",
            last_error="",
        )
        enabled_gmail = repo.list_enabled_connectors("gmail")
        assert [r.workspace_id for r in enabled_gmail] == ["ws_repo_1"]

        assert len(repo.list_workspace_connectors("ws_repo_1")) == 1
        assert repo.delete_workspace_connector("ws_repo_1", "gmail") is True
        assert repo.delete_workspace_connector("ws_repo_1", "gmail") is False
        assert repo.get_workspace_connector("ws_repo_1", "gmail") is None
    finally:
        repo.close()

    # Postgres parity checks (offline static/source + signature checks)
    pg_src = (ROOT_DIR / "app" / "db_postgres.py").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS workspace_connectors" in pg_src
    assert "idx_workspace_connectors_type_enabled" in pg_src
    assert "to_regclass('public.workspace_connectors') IS NOT NULL" in pg_src

    required_methods = (
        "get_workspace_connector",
        "list_workspace_connectors",
        "upsert_workspace_connector",
        "update_connector_sync_state",
        "delete_workspace_connector",
        "list_enabled_connectors",
    )
    for name in required_methods:
        sqlite_fn = getattr(SQLiteEventRepository, name)
        pg_fn = getattr(db_postgres.PostgresEventRepository, name)
        assert callable(pg_fn)
        assert list(inspect.signature(sqlite_fn).parameters.keys()) == list(
            inspect.signature(pg_fn).parameters.keys()
        )
