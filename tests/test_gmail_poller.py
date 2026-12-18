"""Sprint 4 tests: read-only Gmail IMAP poller, secret redaction, SMTP gate, CI & CLI."""

from __future__ import annotations

import email
import imaplib
import smtplib
from email.header import Header
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import cli
from app.config import Settings
from app.db import SQLiteEventRepository
from app.executors import ActionDispatcher
from app.gmail_poller import (
    GmailAuthError,
    GmailImapPoller,
    GmailNotConfiguredError,
    GmailUnsafeHostError,
    parse_raw_email_bytes,
)
from app.main import create_app
from app.models import ApproveRequest
from app.notifier import ActionNotifier
from app.pipeline import TriagePipeline
from app.triage import DeterministicFallbackProvider, Triager


class _CountingFallback(DeterministicFallbackProvider):
    def __init__(self) -> None:
        self.calls = 0

    def complete_with_usage(self, system_prompt: str, user_prompt: str):  # type: ignore[override]
        self.calls += 1
        return super().complete_with_usage(system_prompt, user_prompt)


class _FakeImapClient:
    """In-memory mock mimicking imaplib.IMAP4_SSL behavior."""

    def __init__(
        self,
        messages: dict[bytes, bytes],
        *,
        fail_login_exc: Exception | None = None,
    ) -> None:
        self.messages = messages
        self.fail_login_exc = fail_login_exc
        self.login_args: tuple[str, str] | None = None
        self.select_calls: list[tuple[str, bool]] = []
        self.search_calls: list[tuple[Any, ...]] = []
        self.fetch_calls: list[tuple[bytes, str]] = []
        self.logout_called = False

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.login_args = (user, password)
        if self.fail_login_exc is not None:
            raise self.fail_login_exc
        return "OK", [b"Logged in"]

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.select_calls.append((mailbox, readonly))
        return "OK", [str(len(self.messages)).encode("ascii")]

    def search(self, charset: Any, *criteria: str) -> tuple[str, list[bytes]]:
        self.search_calls.append((charset, *criteria))
        ids = b" ".join(self.messages.keys())
        return "OK", [ids]

    def fetch(self, msg_num: bytes, parts: str) -> tuple[str, list[Any]]:
        self.fetch_calls.append((msg_num, parts))
        raw = self.messages[msg_num]
        return "OK", [(b"1 (BODY[] {" + str(len(raw)).encode("ascii") + b"})", raw), b")"]

    def logout(self) -> tuple[str, list[bytes]]:
        self.logout_called = True
        return "BYE", [b"Logged out"]


def _build_multipart_email() -> bytes:
    outer = MIMEMultipart("mixed")
    outer["From"] = f"{Header('Zoé Martin', 'utf-8').encode()} <zoe@northstar.io>"
    outer["Subject"] = Header("Urgent: FastAPI MVP & Retainer Quote", "utf-8").encode()
    outer["Message-ID"] = "<multi-001@northstar.io>"
    outer["Date"] = "Thu, 17 Dec 2026 12:00:00 +0000"

    alt = MIMEMultipart("alternative")
    plain_text = (
        "Hi team, our budget is $30k and we want to launch within 6 weeks.\n\n"
        "On Wed, Dec 16, 2026 at 09:00 AM TriagePulse <hello@triagepulse.dev> wrote:\n"
        "> Share your requirements whenever ready."
    )
    alt.attach(MIMEText(plain_text, "plain", "utf-8"))
    alt.attach(MIMEText("<p>HTML fallback should be ignored when plain exists.</p>", "html", "utf-8"))
    outer.attach(alt)

    att = MIMEApplication(b"%PDF-1.4 dummy", _subtype="pdf")
    att.add_header("Content-Disposition", "attachment", filename="spec.pdf")
    outer.attach(att)
    return outer.as_bytes()


def _build_html_only_email() -> bytes:
    msg = MIMEText(
        "<html><body><h1>P0 Outage</h1><p>API returns HTTP 500 &amp; timeouts across EU.</p></body></html>",
        "html",
        "utf-8",
    )
    msg["From"] = "oncall@finscale.io"
    msg["Subject"] = Header("Production 500 — Urgent!", "utf-8").encode()
    msg["Message-ID"] = "<html-002@finscale.io>"
    return msg.as_bytes()


def test_parse_multipart_html_only_and_rfc2047_emails() -> None:
    parsed_multi = parse_raw_email_bytes(_build_multipart_email())
    assert parsed_multi.source == "gmail_imap"
    assert parsed_multi.external_id == "<multi-001@northstar.io>"
    assert parsed_multi.sender_name == "Zoé Martin"
    assert parsed_multi.sender_email == "zoe@northstar.io"
    assert parsed_multi.subject == "Urgent: FastAPI MVP & Retainer Quote"
    assert "$30k" in parsed_multi.body
    assert "Share your requirements" not in parsed_multi.body
    assert "HTML fallback" not in parsed_multi.body

    parsed_html = parse_raw_email_bytes(_build_html_only_email())
    assert parsed_html.source == "gmail_imap"
    assert parsed_html.external_id == "<html-002@finscale.io>"
    assert parsed_html.sender_email == "oncall@finscale.io"
    assert parsed_html.subject == "Production 500 — Urgent!"
    assert "P0 Outage" in parsed_html.body
    assert "<h1>" not in parsed_html.body
    assert "&" in parsed_html.body

    # Email without Message-ID generates deterministic synthetic external_id
    no_id_msg = MIMEText("Hello! Can you send a press kit?", "plain", "utf-8")
    no_id_msg["From"] = "press@techpress.org"
    no_id_msg["Subject"] = "Media kit"
    p1 = parse_raw_email_bytes(no_id_msg.as_bytes())
    p2 = parse_raw_email_bytes(no_id_msg.as_bytes())
    assert p1.external_id is not None and p1.external_id.startswith("gmail-synth-")
    assert p1.external_id == p2.external_id


def test_gmail_poller_readonly_mailbox_and_idempotent_resync(tmp_path: Path) -> None:
    repo = SQLiteEventRepository(str(tmp_path / "gmail.db"))
    repo.init_schema()
    llm = _CountingFallback()
    pipeline = TriagePipeline(
        repo=repo,
        triager=Triager(llm),
        notifier=ActionNotifier(),
    )

    mailbox_messages = {
        b"1": _build_multipart_email(),
        b"2": _build_html_only_email(),
    }
    clients: list[_FakeImapClient] = []

    def _factory(_host: str, _port: int) -> _FakeImapClient:
        c = _FakeImapClient(mailbox_messages)
        clients.append(c)
        return c

    poller = GmailImapPoller(
        pipeline=pipeline,
        user="owner@gmail.com",
        app_password="abcd efgh ijkl mnop",
        folder="INBOX",
        default_limit=10,
        unread_only=True,
        async_mode=False,
        imap_factory=_factory,
    )

    first = poller.sync_once()
    assert first.fetched == 2
    assert first.queued_or_triaged == 2
    assert first.duplicate_skipped == 0
    assert first.failed == 0
    assert llm.calls == 2

    # Verify strictly read-only mailbox selection, BODY.PEEK[], and clean logout
    assert len(clients) == 1
    assert clients[0].select_calls == [("INBOX", True)]
    assert clients[0].search_calls == [(None, "UNSEEN")]
    assert all(parts == "(BODY.PEEK[])" for _, parts in clients[0].fetch_calls)
    assert clients[0].logout_called is True

    # Re-syncing the same unread inbox must skip duplicates without re-running LLM
    second = poller.sync_once()
    assert second.fetched == 2
    assert second.queued_or_triaged == 0
    assert second.duplicate_skipped == 2
    assert second.failed == 0
    assert llm.calls == 2

    repo.close()


def test_gmail_poller_password_redaction_ssrf_and_api_endpoint(tmp_path: Path) -> None:
    secret_with_spaces = "abcd efgh ijkl mnop"
    secret_compact = "abcdefghijklmnop"

    # 1. Auth error redacts both raw and space-stripped App Password
    repo = SQLiteEventRepository(str(tmp_path / "gmail_sec.db"))
    repo.init_schema()
    pipeline = TriagePipeline(
        repo=repo,
        triager=Triager(DeterministicFallbackProvider()),
        notifier=ActionNotifier(),
    )

    bad_poller = GmailImapPoller(
        pipeline=pipeline,
        user="owner@gmail.com",
        app_password=secret_with_spaces,
        imap_factory=lambda _h, _p: _FakeImapClient(
            {},
            fail_login_exc=imaplib.IMAP4.error(
                f"Invalid credentials pass={secret_with_spaces} compact={secret_compact}"
            ),
        ),
    )
    with pytest.raises(GmailAuthError) as exc_info:
        bad_poller.sync_once()
    err_msg = str(exc_info.value)
    assert secret_with_spaces not in err_msg
    assert secret_compact not in err_msg
    assert "[REDACTED]" in err_msg

    # 2. SSRF guard rejects loopback / metadata IPs unless allow_private_hosts=True
    ssrf_poller = GmailImapPoller(
        pipeline=pipeline,
        imap_host="169.254.169.254",
        user="owner@gmail.com",
        app_password=secret_with_spaces,
    )
    with pytest.raises(GmailUnsafeHostError):
        ssrf_poller.sync_once()

    # 3. Missing config raises GmailNotConfiguredError -> HTTP 400 on endpoint
    unconfigured = GmailImapPoller(pipeline=pipeline, user="", app_password="")
    with pytest.raises(GmailNotConfiguredError):
        unconfigured.sync_once()
    repo.close()

    # 4. FastAPI endpoint tests: unconfigured (400), auth-error redaction (401), admin guard & UI button
    settings_unconf = Settings(
        database_path=str(tmp_path / "api_unconf.db"),
        knowledge_base_dir=str(Path(__file__).resolve().parent.parent / "knowledge_base"),
        admin_api_key="adm_secret_1",
        async_intake_enabled=False,
    )
    app_unconf = create_app(settings=settings_unconf, start_worker=False)
    with TestClient(app_unconf) as client:
        # Requires admin key when configured
        assert client.post("/connectors/gmail/sync").status_code == 401
        res_400 = client.post(
            "/connectors/gmail/sync",
            headers={"X-API-Key": "adm_secret_1"},
        )
        assert res_400.status_code == 400
        assert "GMAIL_IMAP_USER" in res_400.json()["detail"]

        # Dashboard renders Sync Gmail button cleanly
        ui_html = client.get("/app").text
        assert "Sync Gmail" in ui_html
        assert "syncGmailInbox" in ui_html

    # Auth error via injected failing poller returns 401 without leaking App Password
    app_auth_err = create_app(
        settings=Settings(
            database_path=str(tmp_path / "api_auth_err.db"),
            knowledge_base_dir=str(Path(__file__).resolve().parent.parent / "knowledge_base"),
            async_intake_enabled=False,
        ),
        start_worker=False,
    )
    app_auth_err.state.gmail_poller = GmailImapPoller(
        pipeline=app_auth_err.state.pipeline,
        user="owner@gmail.com",
        app_password=secret_with_spaces,
        imap_factory=lambda _h, _p: _FakeImapClient(
            {},
            fail_login_exc=imaplib.IMAP4.error(f"BAD [AUTHENTICATIONFAILED] {secret_compact}"),
        ),
    )
    with TestClient(app_auth_err) as client:
        r = client.post("/connectors/gmail/sync")
        assert r.status_code == 401
        assert secret_with_spaces not in r.text
        assert secret_compact not in r.text
        assert "[REDACTED]" in r.text


def test_gmail_auto_send_smtp_gate_and_cli_gmail_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_pw = "zxcv bnmq werty uiop"
    repo = SQLiteEventRepository(str(tmp_path / "smtp_gate.db"))
    repo.init_schema()

    # 1. Default gmail_auto_send_smtp=False keeps outbound replies in dry_run
    safe_settings = Settings(
        database_path=str(tmp_path / "smtp_gate.db"),
        gmail_imap_user="owner@gmail.com",
        gmail_imap_app_password=app_pw,
        gmail_auto_send_smtp=False,
        async_intake_enabled=False,
    )
    safe_dispatcher = ActionDispatcher.from_settings(repo, safe_settings)
    safe_pipeline = TriagePipeline(
        repo=repo,
        triager=Triager(DeterministicFallbackProvider()),
        notifier=ActionNotifier(),
        action_dispatcher=safe_dispatcher,
    )
    ing = safe_pipeline.ingest_event(
        parse_raw_email_bytes(_build_multipart_email()),
        async_mode=False,
    )
    approved_detail = safe_pipeline.approve_event(
        ing.event_id,
        payload=ApproveRequest(reviewer="admin"),
    )
    assert len(approved_detail.action_executions) == 1
    assert approved_detail.action_executions[0].status == "dry_run"

    # 2. gmail_auto_send_smtp=True wires smtp.gmail.com and redacts SMTP password on error
    live_settings = Settings(
        database_path=str(str(tmp_path / "smtp_gate.db")),
        gmail_imap_user="owner@gmail.com",
        gmail_imap_app_password=app_pw,
        gmail_auto_send_smtp=True,
    )

    class _FailingSMTP:
        def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
            self.host = host
            self.port = port

        def __enter__(self) -> _FailingSMTP:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def starttls(self) -> None:
            return None

        def login(self, user: str, password: str) -> None:
            raise smtplib.SMTPAuthenticationError(535, f"Rejected password={password}".encode("utf-8"))

    monkeypatch.setattr(smtplib, "SMTP", _FailingSMTP)
    live_dispatcher = ActionDispatcher.from_settings(repo, live_settings)
    email_exec = live_dispatcher.executors[0]
    with pytest.raises(RuntimeError) as smtp_exc:
        email_exec.execute(approved_detail.event)
    assert app_pw not in str(smtp_exc.value)
    assert "[REDACTED]" in str(smtp_exc.value)
    repo.close()

    # 3. CLI `gmail-sync --limit 5` offline test
    fake_client = _FakeImapClient({b"1": _build_html_only_email()})
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda _h, _p, timeout=15.0: fake_client)
    monkeypatch.setenv("GMAIL_IMAP_USER", "owner@gmail.com")
    monkeypatch.setenv("GMAIL_IMAP_APP_PASSWORD", app_pw)
    monkeypatch.setenv("LLM_PROVIDER", "fallback")
    monkeypatch.setenv("ASYNC_INTAKE_ENABLED", "false")

    exit_code = cli.main(
        ["--db", str(tmp_path / "cli_gmail.db"), "gmail-sync", "--limit", "5", "--sync"]
    )
    assert exit_code == 0
    assert fake_client.select_calls == [("INBOX", True)]
