"""Idempotent, approval-gated outbound action executors (Email reply & GitHub escalation)."""

from __future__ import annotations

import logging
import re
import smtplib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from email.message import EmailMessage

import httpx

from app.config import Settings
from app.db import EventRepository
from app.models import ActionExecutionRecord, ActionExecutionStatus, EventResponse
from app.notifier import ApprovalRequiredError

logger = logging.getLogger("triagepulse.executors")

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SECRET_QUERY_RE = re.compile(r"(?i)([?&](?:key|api_key|token|secret)=)[^&\s'\"]+")


def _sanitize_executor_error(exc: Exception) -> str:
    return _SECRET_QUERY_RE.sub(r"\1[REDACTED]", str(exc))[:1000]


@dataclass(frozen=True)
class ExecutorOutcome:
    """Single action execution result returned by an ActionExecutor."""

    status: ActionExecutionStatus
    external_ref: str | None = None
    error_msg: str | None = None


class ActionExecutor(ABC):
    """Interface for approval-gated outbound action executors."""

    @property
    @abstractmethod
    def action_type(self) -> str:
        """Stable action identifier used in deterministic execution keys."""

    @abstractmethod
    def should_run(self, event: EventResponse) -> bool:
        """Return True if this action applies to the approved event."""

    @abstractmethod
    def execute(self, event: EventResponse) -> ExecutorOutcome:
        """Execute outbound side effect (or dry-run) and return outcome."""

    def close(self) -> None:
        """Release any pooled network clients."""


class EmailReplyExecutor(ActionExecutor):
    """Sends the approved reply via Resend or SMTP, or records dry_run when unconfigured."""

    def __init__(
        self,
        resend_api_key: str = "",
        from_address: str = "SiftPane <siftpane@siftpane.local>",
        smtp_host: str = "",
        smtp_port: int = 587,
        smtp_username: str = "",
        smtp_password: str = "",
        timeout_seconds: float = 10.0,
        dry_run: bool = False,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.resend_api_key = resend_api_key.strip()
        self.from_address = from_address.strip() or "SiftPane <siftpane@siftpane.local>"
        self.smtp_host = smtp_host.strip()
        self.smtp_port = smtp_port
        self.smtp_username = smtp_username.strip()
        self.smtp_password = smtp_password.strip()
        self.timeout_seconds = timeout_seconds
        self.dry_run = bool(dry_run)
        self._owns_client = http_client is None
        self._client = http_client
        if self.resend_api_key and not self.dry_run and http_client is None:
            self._client = httpx.Client(timeout=timeout_seconds,
                                       limits=httpx.Limits(max_keepalive_connections=5, max_connections=15))

    @property
    def action_type(self) -> str:
        return "send_email_reply"

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()

    def should_run(self, event: EventResponse) -> bool:
        reply = (
            event.final_reply
            if event.final_reply is not None
            else (event.decision.draft_reply if event.decision else "")
        )
        return event.status == "approved" and event.intent != "spam" and bool(reply.strip())

    def _redact_secrets(self, text: str) -> str:
        sanitized = text
        for secret in (
            self.resend_api_key,
            self.smtp_password,
            self.smtp_password.replace(" ", ""),
        ):
            if secret:
                sanitized = sanitized.replace(secret, "[REDACTED]")
        return sanitized[:1000]

    def execute(self, event: EventResponse) -> ExecutorOutcome:
        reply_text = (
            event.final_reply
            if event.final_reply is not None
            else (event.decision.draft_reply if event.decision else "")
        )
        recipient = (event.sender_email or "").strip()
        subject_line = f"Re: {event.subject}" if event.subject else "Re: Your Inquiry"

        if self.dry_run:
            target_label = recipient or "no-recipient"
            return ExecutorOutcome(
                status="dry_run",
                external_ref=f"dry-run:email:{target_label}:{event.event_id[:12]}",
            )

        if self.resend_api_key and recipient:
            resp = self._client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {self.resend_api_key}",
                    "Content-Type": "application/json",
                    "Idempotency-Key": f"{event.event_id}:{self.action_type}",
                },
                json={
                    "from": self.from_address,
                    "to": [recipient],
                    "subject": subject_line,
                    "text": reply_text,
                },
                timeout=self.timeout_seconds,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data.get("id"), str) or not data["id"].strip():
                raise ValueError("No email receipt")
            msg_id = data["id"]
            return ExecutorOutcome(status="executed", external_ref=f"resend:{msg_id}")

        if self.smtp_host and recipient:
            msg = EmailMessage()
            msg["From"] = self.from_address
            msg["To"] = recipient
            msg["Subject"] = subject_line
            thread_id = str(event.metadata.get("message_id") or "")
            if re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", thread_id):
                msg["In-Reply-To"] = thread_id
                msg["References"] = thread_id
            msg.set_content(reply_text)
            try:
                with smtplib.SMTP(
                    self.smtp_host, self.smtp_port, timeout=self.timeout_seconds
                ) as smtp:
                    smtp.starttls()
                    if self.smtp_username and self.smtp_password:
                        smtp.login(self.smtp_username, self.smtp_password)
                    smtp.send_message(msg)
                return ExecutorOutcome(status="executed", external_ref=f"smtp:{event.event_id[:12]}")
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(self._redact_secrets(f"{type(exc).__name__}: {exc}")) from exc

        target_label = recipient or "no-recipient"
        return ExecutorOutcome(
            status="dry_run",
            external_ref=f"dry-run:email:{target_label}:{event.event_id[:12]}",
        )


class GitHubEscalationExecutor(ActionExecutor):
    """Opens a GitHub issue for approved high-priority support_bug events (or dry_run)."""

    def __init__(
        self,
        github_token: str = "",
        target_repo: str = "",
        timeout_seconds: float = 10.0,
        dry_run: bool = False,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.github_token = github_token.strip()
        cleaned_repo = target_repo.strip()
        if cleaned_repo and not _REPO_SLUG_RE.match(cleaned_repo):
            raise ValueError(f"Invalid GITHUB_TARGET_REPO format (expected owner/repo): {cleaned_repo!r}")
        self.target_repo = cleaned_repo
        self.timeout_seconds = timeout_seconds
        self.dry_run = bool(dry_run)
        self._owns_client = http_client is None
        self._client = http_client
        if self.github_token and self.target_repo and not self.dry_run and http_client is None:
            self._client = httpx.Client(timeout=timeout_seconds,
                                       limits=httpx.Limits(max_keepalive_connections=5, max_connections=15))

    @property
    def action_type(self) -> str:
        return "create_github_issue"

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()

    def should_run(self, event: EventResponse) -> bool:
        return (
            event.status == "approved"
            and event.intent == "support_bug"
            and event.priority == "high"
        )

    def _redact_secrets(self, text: str) -> str:
        return text.replace(self.github_token, "[REDACTED]") if self.github_token else text

    def execute(self, event: EventResponse) -> ExecutorOutcome:
        title = f"[SiftPane P0/High] {event.subject or event.body[:80]}"
        summary = event.decision.summary if event.decision else event.body[:200]
        next_action = event.decision.next_action if event.decision else "Investigate incident"
        issue_body = (
            f"### Automated Escalation from SiftPane\n"
            f"- **Event ID:** `{event.event_id}`\n"
            f"- **Source:** `{event.source}` (`{event.external_id or 'n/a'}`)\n"
            f"- **Approved By:** {event.approved_by} at {event.approved_at}\n"
            f"- **Summary:** {summary}\n"
            f"- **Next Action:** {next_action}\n\n"
            "Review the inquiry in SiftPane for additional details."
        )

        if not self.dry_run and self.github_token and self.target_repo:
            url = f"https://api.github.com/repos/{self.target_repo}/issues"
            resp = self._client.post(
                url,
                headers={
                    "Authorization": f"Bearer {self.github_token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                json={
                    "title": title[:250],
                    "body": issue_body,
                    "labels": ["siftpane", "high-priority", "bug"],
                },
                timeout=self.timeout_seconds,
            )
            resp.raise_for_status()
            data = resp.json()
            if not data.get("html_url") and not data.get("number"):
                raise ValueError("No issue receipt")
            html_url = str(data.get("html_url") or f"github:{self.target_repo}#{data.get('number')}")
            return ExecutorOutcome(status="executed", external_ref=html_url)

        return ExecutorOutcome(
            status="dry_run",
            external_ref=f"dry-run:github:{event.event_id[:12]}",
        )


class ActionDispatcher:
    """
    Coordinates idempotent, approval-gated outbound action executors via action_executions ledger.
    """

    def __init__(
        self,
        repo: EventRepository,
        executors: list[ActionExecutor] | None = None,
    ) -> None:
        self.repo = repo
        self.host_only = False
        self.executors: list[ActionExecutor] = (
            executors
            if executors is not None
            else [EmailReplyExecutor(), GitHubEscalationExecutor()]
        )

    @classmethod
    def from_settings(cls, repo: EventRepository, settings: Settings) -> ActionDispatcher:
        smtp_host = settings.smtp_host
        smtp_port = settings.smtp_port
        smtp_username = settings.smtp_username
        smtp_password = settings.smtp_password
        if (
            settings.gmail_auto_send_smtp
            and settings.gmail_imap_user
            and settings.gmail_imap_app_password
        ):
            if not smtp_host:
                smtp_host = "smtp.gmail.com"
                smtp_port = 587
            if not smtp_username:
                smtp_username = settings.gmail_imap_user
            if not smtp_password:
                smtp_password = settings.gmail_imap_app_password

        from_addr = settings.email_from_address
        if smtp_username and (
            not from_addr
            or from_addr.endswith(".local>")
            or from_addr == "SiftPane <siftpane@siftpane.local>"
        ):
            from_addr = smtp_username

        dispatcher = cls(
            repo=repo,
            executors=[
                EmailReplyExecutor(
                    resend_api_key=settings.resend_api_key,
                    from_address=from_addr,
                    smtp_host=smtp_host,
                    smtp_port=smtp_port,
                    smtp_username=smtp_username,
                    smtp_password=smtp_password,
                    timeout_seconds=settings.webhook_timeout_seconds,
                    dry_run=settings.actions_dry_run,
                ),
                GitHubEscalationExecutor(
                    github_token=settings.github_token,
                    target_repo=settings.github_target_repo,
                    timeout_seconds=settings.webhook_timeout_seconds,
                    dry_run=settings.actions_dry_run,
                ),
            ],
        )
        dispatcher.host_only = True
        return dispatcher

    def close(self) -> None:
        for ex in self.executors:
            ex.close()

    def run_for_approved_event(
        self,
        event: EventResponse,
        force: bool = False,
    ) -> list[ActionExecutionRecord]:
        """
        Execute all applicable outbound actions idempotently for an approved event.
        """
        if event.status != "approved":
            raise ApprovalRequiredError(
                f"Blocked outbound executor for event {event.event_id}: "
                f"status is '{event.status}', must be 'approved'"
            )
        if event.intent == "spam":
            raise ApprovalRequiredError(
                f"Blocked outbound executor for spam event {event.event_id}"
            )

        records: list[ActionExecutionRecord] = []
        for executor in self.executors:
            if not executor.should_run(event):
                continue

            execution_key = f"{event.event_id}:{executor.action_type}"
            existing, claimed = self.repo.claim_or_get_action_execution(
                execution_key=execution_key,
                event_id=event.event_id,
                action_type=executor.action_type,
                force=force,
                workspace_id=event.workspace_id,
            )
            if not claimed:
                if existing is not None:
                    records.append(existing)
                continue

            try:
                outcome = executor.execute(event)
                saved = self.repo.complete_action_execution(
                    execution_key=execution_key,
                    event_id=event.event_id,
                    action_type=executor.action_type,
                    status=outcome.status,
                    external_ref=outcome.external_ref,
                    error_msg=outcome.error_msg,
                )
            except Exception as exc:  # noqa: BLE001
                err_text = _sanitize_executor_error(exc)
                logger.warning(
                    "Outbound executor %s failed for %s: %s",
                    executor.action_type,
                    event.event_id,
                    type(exc).__name__,
                )
                saved = self.repo.complete_action_execution(
                    execution_key=execution_key,
                    event_id=event.event_id,
                    action_type=executor.action_type,
                    status="failed",
                    external_ref=None,
                    error_msg=err_text,
                )
            records.append(saved)

        return records
