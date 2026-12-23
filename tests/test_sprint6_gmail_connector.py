"""Sprint 6C verification: per-workspace Gmail IMAP test, sync, worker backoff, and UI CSP."""

from __future__ import annotations

import asyncio
import imaplib
import re
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

ROOT_DIR = Path(__file__).resolve().parent.parent
KB_DIR = ROOT_DIR / "knowledge_base"


def _sprint6c_settings(tmp_path: Path, **overrides: Any) -> Settings:
    kwargs: dict[str, Any] = dict(
        database_path=str(tmp_path / "sprint6c.db"),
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


def _make_email_bytes(
    *,
    sender: str = "Alice Buyer <alice@acme-corp.com>",
    subject: str = "Enterprise automation proposal",
    message_id: str = "<msg-001@acme-corp.com>",
    body: str = "Hi team, we have a $20,000 budget and need this live in 4 weeks.",
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "ops@example.com"
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg.set_content(body)
    return msg.as_bytes()


class _FakeTenantImap:
    """Thread-safe fake IMAP4_SSL client keyed by login email for multi-tenant tests."""

    def __init__(self, mailboxes: dict[str, dict[str, Any]], records: list[dict[str, Any]] | None = None) -> None:
        self._mailboxes = mailboxes
        self._records = records if records is not None else []
        self._active_user: str | None = None
        self.logged_out = False

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self._records.append({"op": "login", "user": user, "password": password})
        cfg = self._mailboxes.get(user)
        if cfg is None or cfg.get("fail_auth") or password != cfg.get("password"):
            raise imaplib.IMAP4.error(f"[AUTHENTICATIONFAILED] Invalid credentials for {user}: {password}")
        self._active_user = user
        return "OK", [b"Logged in"]

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self._records.append({"op": "select", "user": self._active_user, "mailbox": mailbox, "readonly": readonly})
        if not readonly:
            raise AssertionError("GmailImapPoller MUST open IMAP folders in readonly=True mode")
        cfg = self._mailboxes[self._active_user or ""]
        count = len(cfg.get("messages", []))
        return "OK", [str(count).encode("ascii")]

    def search(self, charset: Any, *criteria: str) -> tuple[str, list[bytes]]:
        crit = criteria[0] if criteria else "ALL"
        cfg = self._mailboxes[self._active_user or ""]
        msgs = cfg.get("messages", [])
        if crit == "UNSEEN":
            ids = [str(idx + 1).encode("ascii") for idx, m in enumerate(msgs) if m.get("unseen", True)]
        else:
            ids = [str(idx + 1).encode("ascii") for idx in range(len(msgs))]
        return "OK", [b" ".join(ids)]

    def fetch(self, msg_num: bytes, parts: str) -> tuple[str, list[Any]]:
        idx = int(msg_num.decode("ascii")) - 1
        cfg = self._mailboxes[self._active_user or ""]
        raw = cfg["messages"][idx]["raw"]
        return "OK", [(b"1 (BODY[] {100})", raw), b")"]

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_out = True
        return "BYE", [b"LOGOUT"]


def test_gmail_test_connection_unconfigured_auth_error_ssrf_and_success(tmp_path: Path) -> None:
    secret_pw = "abcd efgh ijkl mnop"
    normalized_pw = "abcdefghijklmnop"
    records: list[dict[str, Any]] = []
    mailboxes = {
        "alice.team@gmail.com": {
            "password": normalized_pw,
            "messages": [
                {"unseen": True, "raw": _make_email_bytes(message_id="<m1@acme.com>")},
                {"unseen": False, "raw": _make_email_bytes(message_id="<m2@acme.com>")},
            ],
        },
        "bad.auth@gmail.com": {
            "password": "expected-different-password",
            "fail_auth": True,
            "messages": [],
        },
    }

    app = create_app(settings=_sprint6c_settings(tmp_path), start_worker=False)
    app.state.gmail_imap_factory = lambda host, port: _FakeTenantImap(mailboxes, records)

    with TestClient(app) as client:
        ws_a = client.post("/workspaces", json={"name": "Gmail Test WS"}).json()
        h_a = {"X-API-Key": ws_a["api_key"], "X-Workspace-Id": ws_a["workspace_id"]}

        # 1. Unconfigured workspace fails cleanly with 400
        r_unconf = client.post("/connectors/gmail/test", headers=h_a)
        assert r_unconf.status_code == 400
        assert "app password" in r_unconf.json()["detail"].lower()

        # 2. SSRF protection blocks loopback/private IMAP hosts when testing/saving
        r_ssrf = client.put(
            "/connectors/gmail",
            headers=h_a,
            json={
                "enabled": True,
                "user": "alice.team@gmail.com",
                "app_password": secret_pw,
                "imap_host": "127.0.0.1",
            },
        )
        assert r_ssrf.status_code in (400, 422)

        r_meta = client.put(
            "/connectors/gmail",
            headers=h_a,
            json={
                "enabled": True,
                "user": "alice.team@gmail.com",
                "app_password": secret_pw,
                "imap_host": "169.254.169.254",
            },
        )
        assert r_meta.status_code in (400, 422)

        # 3. Bad credentials fail with 400, guidance text, error DB state, and ZERO password leakage
        bad_pw = "supersecretapppw99"
        save_bad = client.put(
            "/connectors/gmail",
            headers=h_a,
            json={
                "enabled": True,
                "user": "bad.auth@gmail.com",
                "app_password": bad_pw,
                "imap_host": "imap.gmail.com",
            },
        )
        assert save_bad.status_code == 200
        test_bad = client.post("/connectors/gmail/test", headers=h_a)
        assert test_bad.status_code == 400
        detail_bad = test_bad.json()["detail"]
        assert bad_pw not in detail_bad
        assert "2-Step Verification" in detail_bad
        assert "16-character Google App Password" in detail_bad

        conn_bad = next(
            it for it in client.get("/connectors", headers=h_a).json()["items"] if it["connector_type"] == "gmail"
        )
        assert conn_bad["last_status"] == "error"
        assert bad_pw not in conn_bad["last_error"]

        # 4. Valid credentials succeed, open INBOX readonly=True, and update status='connected'
        save_ok = client.put(
            "/connectors/gmail",
            headers=h_a,
            json={
                "enabled": True,
                "user": "alice.team@gmail.com",
                "app_password": secret_pw,
                "imap_host": "imap.gmail.com",
                "imap_port": 993,
                "folder": "INBOX",
                "unread_only": True,
                "default_limit": 10,
            },
        )
        assert save_ok.status_code == 200

        test_ok = client.post("/connectors/gmail/test", headers=h_a)
        assert test_ok.status_code == 200
        payload = test_ok.json()
        assert payload["ok"] is True
        assert payload["host"] == "imap.gmail.com"
        assert payload["folder"] == "INBOX"
        assert payload["unread_count"] == 1
        assert payload["total_count"] == 2
        assert any(r["op"] == "select" and r["readonly"] is True for r in records)

        conn_ok = next(
            it for it in client.get("/connectors", headers=h_a).json()["items"] if it["connector_type"] == "gmail"
        )
        assert conn_ok["last_status"] == "connected"
        assert conn_ok["last_error"] == ""
        assert conn_ok["last_sync_at"] is not None
        assert normalized_pw not in str(conn_ok)


def test_gmail_sync_workspace_isolation_dedup_and_sync_state(tmp_path: Path) -> None:
    pw_a = "aaaa bbbb cccc dddd"
    mailboxes = {
        "ws-a@gmail.com": {
            "password": "aaaabbbbccccdddd",
            "messages": [
                {
                    "unseen": True,
                    "raw": _make_email_bytes(
                        sender="Lead One <lead1@enterprise.io>",
                        subject="Urgent enterprise workflow quote",
                        message_id="<ws-a-msg-1@enterprise.io>",
                        body="Budget is $25,000 and we want onboarding in 3 weeks.",
                    ),
                }
            ],
        }
    }

    app = create_app(settings=_sprint6c_settings(tmp_path), start_worker=False)
    app.state.gmail_imap_factory = lambda host, port: _FakeTenantImap(mailboxes)

    with TestClient(app) as client:
        ws_a = client.post("/workspaces", json={"name": "Gmail Sync A"}).json()
        ws_b = client.post("/workspaces", json={"name": "Gmail Sync B"}).json()
        h_a = {"X-API-Key": ws_a["api_key"], "X-Workspace-Id": ws_a["workspace_id"]}
        h_b = {"X-API-Key": ws_b["api_key"], "X-Workspace-Id": ws_b["workspace_id"]}

        # Unconfigured workspace B cannot hijack workspace A or host fallback
        unconf_b = client.post("/connectors/gmail/sync", headers=h_b)
        assert unconf_b.status_code == 400

        client.put(
            "/connectors/gmail",
            headers=h_a,
            json={
                "enabled": True,
                "user": "ws-a@gmail.com",
                "app_password": pw_a,
                "imap_host": "imap.gmail.com",
                "unread_only": True,
                "default_limit": 5,
            },
        )

        # First sync ingests into WS A only
        sync1 = client.post("/connectors/gmail/sync?sync=true", headers=h_a)
        assert sync1.status_code == 200
        d1 = sync1.json()
        assert d1 == {"fetched": 1, "queued_or_triaged": 1, "duplicate_skipped": 0, "failed": 0}

        events_a = client.get("/events", headers=h_a).json()
        events_b = client.get("/events", headers=h_b).json()
        events_default = client.get("/events").json()
        assert events_a["total"] == 1
        assert events_a["items"][0]["source"] == "gmail_imap"
        assert events_a["items"][0]["subject"] == "Urgent enterprise workflow quote"
        assert events_b["total"] == 0
        assert events_default["total"] == 0

        # Second sync deduplicates cleanly without creating duplicate events
        sync2 = client.post("/connectors/gmail/sync?sync=true", headers=h_a)
        assert sync2.status_code == 200
        d2 = sync2.json()
        assert d2 == {"fetched": 1, "queued_or_triaged": 0, "duplicate_skipped": 1, "failed": 0}
        assert client.get("/events", headers=h_a).json()["total"] == 1

        # Connector status reflects connected sync state
        gm_item = next(
            it for it in client.get("/connectors", headers=h_a).json()["items"] if it["connector_type"] == "gmail"
        )
        assert gm_item["last_status"] == "connected"
        assert gm_item["last_sync_at"] is not None


def test_gmail_readonly_sandbox_blocks_default_writes_but_allows_admin_and_tenants(tmp_path: Path) -> None:
    mailboxes = {
        "tenant@gmail.com": {
            "password": "tenantpassword16",
            "messages": [{"unseen": True, "raw": _make_email_bytes(message_id="<ro-1@example.com>")}],
        },
        "default.env@gmail.com": {
            "password": "defaultenvpass16",
            "messages": [{"unseen": True, "raw": _make_email_bytes(message_id="<def-1@example.com>")}],
        },
    }

    settings = _sprint6c_settings(
        tmp_path,
        admin_api_key="admin_secret_test_key",
        public_sandbox_readonly=True,
        public_workspace_signup=True,
        gmail_imap_user="default.env@gmail.com",
        gmail_imap_app_password="defaultenvpass16",
    )
    app = create_app(settings=settings, start_worker=False)
    app.state.gmail_imap_factory = lambda host, port: _FakeTenantImap(mailboxes)

    with TestClient(app) as client:
        # Unauthenticated mutations on 'default' must return 403 in PUBLIC_SANDBOX_READONLY mode
        r_test_403 = client.post("/connectors/gmail/test")
        assert r_test_403.status_code == 403
        r_sync_403 = client.post("/connectors/gmail/sync")
        assert r_sync_403.status_code == 403

        # Admin key unlocks 'default' host env fallback cleanly
        r_test_admin = client.post("/connectors/gmail/test", headers={"X-API-Key": "admin_secret_test_key"})
        assert r_test_admin.status_code == 200
        assert r_test_admin.json()["total_count"] == 1

        # Self-serve private workspace can test & sync its own Gmail connector independently
        ws = client.post("/workspaces", json={"name": "Private Tenant"}).json()
        h_ws = {"X-API-Key": ws["api_key"], "X-Workspace-Id": ws["workspace_id"]}
        client.put(
            "/connectors/gmail",
            headers=h_ws,
            json={"enabled": True, "user": "tenant@gmail.com", "app_password": "tenantpassword16"},
        )
        t_ws = client.post("/connectors/gmail/test", headers=h_ws)
        assert t_ws.status_code == 200
        s_ws = client.post("/connectors/gmail/sync?sync=true", headers=h_ws)
        assert s_ws.status_code == 200
        assert s_ws.json()["queued_or_triaged"] == 1


def test_worker_multi_tenant_gmail_sync_isolation_backoff_and_idle_safety(tmp_path: Path) -> None:
    bad_secret = "failingsecret1234"
    mailboxes = {
        "failing@gmail.com": {"password": "different-password", "fail_auth": True, "messages": []},
        "healthy@gmail.com": {
            "password": "healthypassword1",
            "messages": [
                {
                    "unseen": True,
                    "raw": _make_email_bytes(
                        sender="Sam <sam@clientco.io>",
                        subject="Worker auto-sync check",
                        message_id="<worker-sync-1@clientco.io>",
                    ),
                }
            ],
        },
    }

    # 1. Idle-zero safety:
    # (a) interval=0 spawns no gmail sync task on worker.start()
    app_zero = create_app(
        settings=_sprint6c_settings(tmp_path / "zero", gmail_auto_sync_interval_seconds=0),
        start_worker=False,
    )
    with TestClient(app_zero):
        async def _verify_no_gmail_task() -> bool:
            w = app_zero.state.worker
            await w.start()
            has_task = any(t.get_name() == "siftpane-gmail-sync" for t in w._tasks)
            await w.stop()
            return has_task

        assert asyncio.run(_verify_no_gmail_task()) is False

    # (b) interval>0 with zero enabled workspaces caches idle hint=False after check & toggles on PUT/DELETE
    app_idle = create_app(
        settings=_sprint6c_settings(tmp_path / "idle", gmail_auto_sync_interval_seconds=60),
        start_worker=False,
    )
    with TestClient(app_idle) as client_idle:
        worker_idle = app_idle.state.worker
        assert worker_idle.run_gmail_sync_once() == 0
        assert worker_idle._has_enabled_gmail_hint is False

        ws_idle = client_idle.post("/workspaces", json={"name": "Idle Toggle WS"}).json()
        h_idle = {"X-API-Key": ws_idle["api_key"], "X-Workspace-Id": ws_idle["workspace_id"]}
        client_idle.put(
            "/connectors/gmail",
            headers=h_idle,
            json={"enabled": True, "user": "healthy@gmail.com", "app_password": "healthypassword1"},
        )
        assert worker_idle._has_enabled_gmail_hint is True
        client_idle.delete("/connectors/gmail", headers=h_idle)
        assert worker_idle._has_enabled_gmail_hint is None
        assert worker_idle.run_gmail_sync_once() == 0
        assert worker_idle._has_enabled_gmail_hint is False

    # 2. Multi-tenant isolation & 3-failure backoff test
    app = create_app(
        settings=_sprint6c_settings(tmp_path / "multi", async_intake_enabled=True, gmail_auto_sync_interval_seconds=0),
        start_worker=False,
    )
    records: list[dict[str, Any]] = []
    app.state.gmail_imap_factory = lambda host, port: _FakeTenantImap(mailboxes, records)

    with TestClient(app) as client:
        ws_fail = client.post("/workspaces", json={"name": "Worker Fail WS"}).json()
        ws_ok = client.post("/workspaces", json={"name": "Worker Ok WS"}).json()
        h_fail = {"X-API-Key": ws_fail["api_key"], "X-Workspace-Id": ws_fail["workspace_id"]}
        h_ok = {"X-API-Key": ws_ok["api_key"], "X-Workspace-Id": ws_ok["workspace_id"]}

        client.put(
            "/connectors/gmail",
            headers=h_fail,
            json={"enabled": True, "user": "failing@gmail.com", "app_password": bad_secret},
        )
        client.put(
            "/connectors/gmail",
            headers=h_ok,
            json={"enabled": True, "user": "healthy@gmail.com", "app_password": "healthypassword1"},
        )

        worker = app.state.worker

        # Run 1: failing WS records redacted error, healthy WS syncs 1 email without interference
        processed = worker.run_all_workspace_gmail_syncs()
        assert processed == 1
        assert client.get("/events", headers=h_ok).json()["total"] == 1
        assert client.get("/events", headers=h_fail).json()["total"] == 0
        assert {r["user"] for r in records if r["op"] == "login"} == {"failing@gmail.com", "healthy@gmail.com"}

        fail_item = next(
            it for it in client.get("/connectors", headers=h_fail).json()["items"] if it["connector_type"] == "gmail"
        )
        assert fail_item["last_status"] == "error"
        assert bad_secret not in fail_item["last_error"]
        ok_item = next(
            it for it in client.get("/connectors", headers=h_ok).json()["items"] if it["connector_type"] == "gmail"
        )
        assert ok_item["last_status"] == "connected"
        assert ok_item["last_sync_at"] is not None

        # Runs 2 & 3 hit the 3-failure backoff limit; Run 4 must skip failing@gmail.com completely
        assert worker.run_all_workspace_gmail_syncs() == 0
        assert worker.run_all_workspace_gmail_syncs() == 0
        records.clear()
        processed_4 = worker.run_all_workspace_gmail_syncs()
        assert processed_4 == 0
        login_users_run4 = [r["user"] for r in records if r["op"] == "login"]
        assert "failing@gmail.com" not in login_users_run4
        assert "healthy@gmail.com" in login_users_run4

        # Saving updated Gmail credentials resets worker backoff so ws_fail is tried again
        client.put(
            "/connectors/gmail",
            headers=h_fail,
            json={"enabled": True, "user": "failing@gmail.com", "app_password": "stillwrongpassword"},
        )
        records.clear()
        worker.run_all_workspace_gmail_syncs()
        login_users_after_reset = [r["user"] for r in records if r["op"] == "login"]
        assert "failing@gmail.com" in login_users_after_reset


def test_stage6c_gmail_ui_csp_and_dom_bindings(tmp_path: Path) -> None:
    ui_dir = ROOT_DIR / "app" / "ui"
    index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
    app_js = (ui_dir / "app.js").read_text(encoding="utf-8")

    # Strict CSP static audit: zero inline script, style, or on*= attributes
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", index_html, re.IGNORECASE)
    assert "<style" not in index_html.lower()
    assert 'style="' not in index_html.lower()
    assert not re.compile(r"\bon[a-z]+\s*=", re.IGNORECASE).search(index_html)

    required_gmail_ids = [
        "gmailConnectorForm",
        "gmEnabledInput",
        "gmUserInput",
        "gmAppPasswordInput",
        "gmClearPasswordInput",
        "gmImapHostInput",
        "gmImapPortInput",
        "gmFolderInput",
        "gmLimitInput",
        "gmUnreadOnlyInput",
        "gmSaveBtn",
        "gmTestBtn",
        "gmSyncBtn",
        "gmResetBtn",
        "gmStatusPill",
        "gmCardDot",
        "gmCardStatusText",
        "gmLastSyncText",
        "gmErrorBanner",
        "gmPasswordHint",
        "gmTestResultBanner",
        "syncGmailBtn",
    ]
    for dom_id in required_gmail_ids:
        assert f'id="{dom_id}"' in index_html, f"Missing Gmail DOM element id={dom_id} in index.html"
        assert dom_id in app_js, f"Missing Gmail DOM binding for {dom_id} in app.js"

    assert 'apiJson("/connectors/gmail/test"' in app_js
    assert 'apiJson("/connectors/gmail/sync"' in app_js
    assert 'apiJson("/connectors/gmail"' in app_js

    # Verify live /app CSP response header remains intact
    app = create_app(settings=_sprint6c_settings(tmp_path), start_worker=False)
    with TestClient(app) as client:
        resp = client.get("/app")
        assert resp.status_code == 200
        csp = resp.headers["content-security-policy"]
        assert "script-src 'self'" in csp
        assert "style-src 'self'" in csp
        assert "'unsafe-inline'" not in csp
