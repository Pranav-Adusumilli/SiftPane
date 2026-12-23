"""Pluggable approval-gated side-effect dispatcher (structured logs + Slack/Discord webhooks)."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from app.config import Settings
from app.models import EventResponse, NotificationStatus, utc_now_iso

logger = logging.getLogger("triagepulse.notifier")

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata",
}
_SECRET_URL_PATH_REGEX = re.compile(r"(https?://[^/\s]+)[^\s'\"]*")


class ApprovalRequiredError(Exception):
    """Raised when an unapproved or spam event attempts to trigger external notifications."""


class UnsafeWebhookURLError(ValueError):
    """Raised when a configured outbound webhook URL fails SSRF safety checks."""


def validate_webhook_url(url: str, *, allow_private: bool = False) -> str:
    """
    Validate outbound notification webhook URLs to prevent SSRF and credential leaks.
    """
    parsed = urlparse(url.strip())
    if parsed.username or parsed.password:
        raise UnsafeWebhookURLError("Webhook URLs must not contain embedded userinfo credentials")
    if not parsed.netloc or not parsed.hostname:
        raise UnsafeWebhookURLError("Webhook URL must include a valid host")

    hostname = parsed.hostname.lower().rstrip(".")
    if not allow_private:
        if parsed.scheme != "https":
            raise UnsafeWebhookURLError("Outbound notification webhooks must use HTTPS")
        if hostname in _BLOCKED_HOSTNAMES or hostname.endswith((".local", ".internal")):
            raise UnsafeWebhookURLError(f"Blocked internal/metadata webhook host: {hostname}")
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError:
            ip = None
        if ip is not None and (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise UnsafeWebhookURLError(f"Blocked non-public webhook IP address: {hostname}")
    elif parsed.scheme not in {"http", "https"}:
        raise UnsafeWebhookURLError("Webhook URL scheme must be http or https")

    return url.strip()


def _sanitize_webhook_text(text: str) -> str:
    """Neutralize Slack/Discord mention triggers and broken code fences."""
    cleaned = text.replace("```", "`\u200b``")
    cleaned = cleaned.replace("<!channel>", "< !channel>").replace("<!here>", "< !here>")
    cleaned = cleaned.replace("<!everyone>", "< !everyone>")
    cleaned = cleaned.replace("@everyone", "@\u200beveryone").replace("@here", "@\u200bhere")
    return cleaned


def _redact_webhook_error(exc: Exception) -> str:
    """Redact full webhook path/token from httpx error text before persisting."""
    return _SECRET_URL_PATH_REGEX.sub(r"\1/[REDACTED]", str(exc))[:500]


@dataclass(frozen=True)
class NotificationOutcome:
    """Aggregated delivery result across configured side-effect channels."""

    status: NotificationStatus
    detail: str
    channels_attempted: list[str]
    channels_succeeded: list[str]


class NotificationChannel(ABC):
    """Interface for pluggable outbound notification/action channels."""

    @property
    @abstractmethod
    def channel_name(self) -> str:
        """Human-readable channel identifier."""

    @abstractmethod
    def dispatch(self, event: EventResponse, reply_text: str) -> str:
        """Execute side-effect delivery and return a short status message."""

    def close(self) -> None:
        """Release any pooled network connections."""


class StructuredLogChannel(NotificationChannel):
    """Always-on structured JSON audit log emitter for approved outbound actions."""

    @property
    def channel_name(self) -> str:
        return "structured_log"

    def dispatch(self, event: EventResponse, reply_text: str) -> str:
        payload = {
            "timestamp": utc_now_iso(),
            "event": "approved_action_dispatched",
            "event_id": event.event_id,
            "intent": event.intent,
            "priority": event.priority,

            "approved_at": event.approved_at,

        }
        logger.info(json.dumps(payload, ensure_ascii=False))
        return "Logged approved action payload"


class SlackWebhookChannel(NotificationChannel):
    """Posts approved event summary and final reply to a Slack Incoming Webhook."""

    def __init__(
        self,
        webhook_url: str,
        timeout_seconds: float = 8.0,
        http_client: httpx.Client | None = None,
        allow_private: bool = False,
    ) -> None:
        self.webhook_url = validate_webhook_url(webhook_url, allow_private=allow_private)
        self.timeout_seconds = timeout_seconds
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            timeout=timeout_seconds,
            limits=httpx.Limits(max_keepalive_connections=5, max_connections=15),
        )

    @property
    def channel_name(self) -> str:
        return "slack_webhook"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def dispatch(self, event: EventResponse, reply_text: str) -> str:
        summary = _sanitize_webhook_text(
            event.decision.summary if event.decision else event.subject or event.body[:120]
        )
        next_action = _sanitize_webhook_text(
            event.decision.next_action if event.decision else "Follow up"
        )
        safe_reply = _sanitize_webhook_text(reply_text[:1200])
        safe_reviewer = _sanitize_webhook_text(event.approved_by or "reviewer")
        payload = {
            "text": (
                f"*SiftPane Approved Action* (`{event.intent}` / `{event.priority}`)\n"
                f"*Event:* `{event.event_id[:12]}...` | *Source:* `{event.source}`\n"
                f"*Approved By:* {safe_reviewer} at {event.approved_at}\n"
                f"*Summary:* {summary}\n"
                f"*Next Action:* {next_action}\n"
                f"*Approved Reply:*\n```{safe_reply}```"
            )
        }
        try:
            resp = self._client.post(self.webhook_url, json=payload, timeout=self.timeout_seconds)
            resp.raise_for_status()
            return f"Slack webhook HTTP {resp.status_code}"
        except httpx.HTTPError as exc:
            raise RuntimeError(_redact_webhook_error(exc)) from exc


class DiscordWebhookChannel(NotificationChannel):
    """Posts approved event summary and final reply to a Discord Webhook."""

    def __init__(
        self,
        webhook_url: str,
        timeout_seconds: float = 8.0,
        http_client: httpx.Client | None = None,
        allow_private: bool = False,
    ) -> None:
        self.webhook_url = validate_webhook_url(webhook_url, allow_private=allow_private)
        self.timeout_seconds = timeout_seconds
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            timeout=timeout_seconds,
            limits=httpx.Limits(max_keepalive_connections=5, max_connections=15),
        )

    @property
    def channel_name(self) -> str:
        return "discord_webhook"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def dispatch(self, event: EventResponse, reply_text: str) -> str:
        summary = _sanitize_webhook_text(
            event.decision.summary if event.decision else event.subject or event.body[:120]
        )
        safe_reply = _sanitize_webhook_text((reply_text or "(empty)")[:1000])
        payload = {
            "content": f"**SiftPane Approved Action** (`{event.intent}` / `{event.priority}`)",
            "embeds": [
                {
                    "title": f"Event {event.event_id[:12]} ({event.source})",
                    "description": summary[:400],
                    "fields": [
                        {
                            "name": "Approved By",
                            "value": _sanitize_webhook_text(event.approved_by or "reviewer"),
                            "inline": True,
                        },
                        {
                            "name": "Sender",
                            "value": _sanitize_webhook_text(
                                event.sender_email or event.sender_name or "unknown"
                            ),
                            "inline": True,
                        },
                        {"name": "Approved Reply", "value": safe_reply, "inline": False},
                    ],
                }
            ],
        }
        try:
            resp = self._client.post(self.webhook_url, json=payload, timeout=self.timeout_seconds)
            resp.raise_for_status()
            return f"Discord webhook HTTP {resp.status_code}"
        except httpx.HTTPError as exc:
            raise RuntimeError(_redact_webhook_error(exc)) from exc


class ActionNotifier:
    """
    Approval-gated side-effect dispatcher.

    Refuses to dispatch external actions unless event.status == 'approved'.
    """

    def __init__(self, channels: list[NotificationChannel] | None = None) -> None:
        self.channels: list[NotificationChannel] = channels or [StructuredLogChannel()]

    def close(self) -> None:
        for ch in self.channels:
            ch.close()

    @classmethod
    def from_settings(cls, settings: Settings) -> ActionNotifier:
        channels: list[NotificationChannel] = [StructuredLogChannel()]
        if settings.actions_dry_run:
            return cls(channels)
        if settings.slack_webhook_url:
            channels.append(
                SlackWebhookChannel(
                    webhook_url=settings.slack_webhook_url,
                    timeout_seconds=settings.webhook_timeout_seconds,
                    allow_private=settings.allow_private_webhooks,
                )
            )
        if settings.discord_webhook_url:
            channels.append(
                DiscordWebhookChannel(
                    webhook_url=settings.discord_webhook_url,
                    timeout_seconds=settings.webhook_timeout_seconds,
                    allow_private=settings.allow_private_webhooks,
                )
            )
        return cls(channels=channels)

    def log_approval(self, event):
        logs = [ch for ch in self.channels if ch.channel_name == "structured_log"]
        if not logs:
            return NotificationOutcome("dispatched", "Notification queued", [], [])
        return ActionNotifier(logs).dispatch_approved(event)

    def dispatch_approved(self, event: EventResponse) -> NotificationOutcome:
        """Execute outbound notifications ONLY for human-approved non-spam events."""
        if event.status != "approved":
            raise ApprovalRequiredError(
                f"Blocked outbound notification for event {event.event_id}: "
                f"status is '{event.status}', must be 'approved'"
            )
        if event.intent == "spam":
            raise ApprovalRequiredError(
                f"Blocked outbound notification for spam event {event.event_id}"
            )

        reply_text = (
            event.final_reply
            if event.final_reply is not None
            else (event.decision.draft_reply if event.decision else "")
        )

        attempted: list[str] = []
        succeeded: list[str] = []
        details: list[str] = []
        errors: list[str] = []

        for channel in self.channels:
            attempted.append(channel.channel_name)
            try:
                msg = channel.dispatch(event, reply_text)
                succeeded.append(channel.channel_name)
                details.append(f"{channel.channel_name}: {msg}")
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Notification channel %s failed for event %s: %s",
                    channel.channel_name,
                    event.event_id,
                    type(exc).__name__,
                )
                errors.append(f"{channel.channel_name}: {exc}")

        if errors:
            return NotificationOutcome(
                status="failed",
                detail="; ".join(details + errors),
                channels_attempted=attempted,
                channels_succeeded=succeeded,
            )

        return NotificationOutcome(
            status="dispatched",
            detail="; ".join(details) if details else "No channels configured",
            channels_attempted=attempted,
            channels_succeeded=succeeded,
        )
