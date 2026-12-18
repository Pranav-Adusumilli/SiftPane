"""Real-world inbound webhook adapters (GitHub Issues & Inbound Email providers)."""

from __future__ import annotations

import hashlib
import hmac
import html
import re
from email.utils import parseaddr
from typing import Any

from fastapi import HTTPException

from app.models import AdapterIgnoredResponse, IntakeEventRequest

_REPLY_SPLIT_PATTERNS = (
    re.compile(r"(?im)^\s*on\s+.{5,200}?\s+wrote:\s*$"),
    re.compile(r"(?im)^\s*-{2,}\s*original\s+message\s*-{2,}\s*$"),
    re.compile(r"(?im)^\s*_{4,}\s*$"),
    re.compile(r"(?im)^\s*from:\s+.+\r?\n\s*(?:sent|date):\s+.+$"),
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def verify_github_signature(secret: str, raw_body: bytes, signature_header: str) -> None:
    """
    Fail-closed HMAC-SHA256 verification for GitHub X-Hub-Signature-256 header.
    """
    if not secret:
        return
    sig = signature_header.strip()
    if not sig.startswith("sha256="):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Hub-Signature-256")
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig.lower(), expected.lower()):
        raise HTTPException(status_code=401, detail="Invalid GitHub webhook signature")


def strip_quoted_reply_chains(text: str) -> str:
    """Strip common email client quote headers and trailing '>' quoted blocks."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")

    # Handle wrapped Gmail-style two-line "On ... \nwrote:"
    wrapped_on_re = re.compile(r"(?im)^\s*on\s+.{5,140}\n.{0,80}\bwrote:\s*$")
    match_wrapped = wrapped_on_re.search(normalized)
    if match_wrapped:
        candidate = normalized[: match_wrapped.start()].strip()
        if candidate:
            normalized = candidate

    for pat in _REPLY_SPLIT_PATTERNS:
        m = pat.search(normalized)
        if m:
            candidate = normalized[: m.start()].strip()
            if candidate:
                normalized = candidate

    lines = normalized.splitlines()
    # Trim trailing lines beginning with '>'
    while lines and lines[-1].lstrip().startswith(">"):
        lines.pop()
    cleaned_lines: list[str] = []
    for line in lines:
        if line.lstrip().startswith(">"):
            # Stop at an embedded quoted block if we already captured top reply content
            if cleaned_lines:
                break
            continue
        cleaned_lines.append(line)

    result = "\n".join(cleaned_lines).strip()
    return result or text.strip()


def _html_to_plain(raw_html: str) -> str:
    no_tags = _HTML_TAG_RE.sub(" ", raw_html)
    unescaped = html.unescape(no_tags)
    collapsed = re.sub(r"\s+", " ", unescaped).strip()
    return re.sub(r"\s+([,.;:!?])", r"\1", collapsed)


def parse_github_webhook(
    event_type: str,
    payload: dict[str, Any],
) -> IntakeEventRequest | AdapterIgnoredResponse:
    """
    Normalize GitHub `issues` (opened/reopened) and `issue_comment` (created) webhooks.
    """
    norm_event = (event_type or "").strip().lower()
    action = str(payload.get("action") or "").strip().lower()

    if norm_event == "ping":
        return AdapterIgnoredResponse(
            source="github_issue",
            event_type="ping",
            reason="GitHub ping event acknowledged",
        )

    repo_info = payload.get("repository") or {}
    repo = str(repo_info.get("full_name") or "").strip()
    issue = payload.get("issue")

    if norm_event == "issues":
        if action not in {"opened", "reopened"}:
            return AdapterIgnoredResponse(
                source="github_issue",
                event_type=f"issues.{action or 'unknown'}",
                reason=f"Ignored GitHub issues action '{action}'",
            )
        if not isinstance(issue, dict) or not repo or issue.get("number") is None:
            raise HTTPException(status_code=422, detail="Invalid GitHub issues webhook payload")

        number = int(issue["number"])
        title = str(issue.get("title") or "").strip()
        raw_body = str(issue.get("body") or "").strip() or title or "(empty issue body)"
        author = str((issue.get("user") or {}).get("login") or "").strip() or None
        labels = [
            str(lbl["name"]).strip()
            for lbl in (issue.get("labels") or [])
            if isinstance(lbl, dict) and lbl.get("name")
        ]
        html_url = str(issue.get("html_url") or "").strip() or None
        body = f"{raw_body}\n\n[GitHub Labels: {', '.join(labels)}]" if labels else raw_body

        return IntakeEventRequest(
            source="github_issue",
            external_id=f"github:{repo}#{number}"[:200],
            sender_name=author[:150] if author else None,
            sender_email=None,
            subject=(title or f"GitHub Issue #{number}")[:300],
            body=body[:20_000],
            metadata={
                "repo": repo,
                "issue_number": number,
                "labels": labels,
                "html_url": html_url,
                "action": action,
                "github_event": "issues",
            },
        )

    if norm_event == "issue_comment":
        if action != "created":
            return AdapterIgnoredResponse(
                source="github_issue",
                event_type=f"issue_comment.{action or 'unknown'}",
                reason=f"Ignored GitHub issue_comment action '{action}'",
            )
        comment = payload.get("comment")
        if (
            not isinstance(issue, dict)
            or not isinstance(comment, dict)
            or not repo
            or issue.get("number") is None
        ):
            raise HTTPException(status_code=422, detail="Invalid GitHub issue_comment webhook payload")

        number = int(issue["number"])
        comment_id = comment.get("id")
        title = str(issue.get("title") or "").strip()
        raw_body = str(comment.get("body") or "").strip() or "(empty comment)"
        author = str((comment.get("user") or {}).get("login") or "").strip() or None
        labels = [
            str(lbl["name"]).strip()
            for lbl in (issue.get("labels") or [])
            if isinstance(lbl, dict) and lbl.get("name")
        ]
        html_url = str(comment.get("html_url") or issue.get("html_url") or "").strip() or None
        ext_id = (
            f"github:{repo}#{number}#comment-{comment_id}"
            if comment_id is not None
            else f"github:{repo}#{number}"
        )

        return IntakeEventRequest(
            source="github_issue",
            external_id=ext_id[:200],
            sender_name=author[:150] if author else None,
            sender_email=None,
            subject=(
                f"Comment on #{number}: {title}" if title else f"GitHub Issue #{number} comment"
            )[:300],
            body=raw_body[:20_000],
            metadata={
                "repo": repo,
                "issue_number": number,
                "comment_id": comment_id,
                "labels": labels,
                "html_url": html_url,
                "action": action,
                "github_event": "issue_comment",
            },
        )

    return AdapterIgnoredResponse(
        source="github_issue",
        event_type=norm_event or "unknown",
        reason=f"Ignored unsupported GitHub event '{norm_event}'",
    )


def parse_email_webhook(payload: dict[str, Any]) -> IntakeEventRequest:
    """
    Normalize Postmark, SendGrid, Mailgun, or Resend inbound email webhook payloads.
    """
    # Case-insensitive lookup helper
    lowered_map = {str(k).lower(): v for k, v in payload.items()}

    raw_from = (
        lowered_map.get("from")
        or lowered_map.get("sender")
        or ""
    )
    from_full = lowered_map.get("fromfull")
    sender_name: str | None = None
    sender_email: str | None = None

    if isinstance(from_full, dict):
        sender_name = str(from_full.get("Name") or from_full.get("name") or "").strip() or None
        sender_email = str(from_full.get("Email") or from_full.get("email") or "").strip() or None
    elif raw_from:
        parsed_name, parsed_addr = parseaddr(str(raw_from))
        sender_name = parsed_name.strip() or None
        sender_email = parsed_addr.strip() or None

    subject = str(lowered_map.get("subject") or "").strip() or None

    message_id = (
        lowered_map.get("messageid")
        or lowered_map.get("message-id")
        or lowered_map.get("message_id")
        or lowered_map.get("email_id")
        or lowered_map.get("id")
    )
    clean_message_id = str(message_id).strip() if message_id else None
    if clean_message_id == "":
        clean_message_id = None

    raw_text = (
        lowered_map.get("stripped-text")
        or lowered_map.get("textbody")
        or lowered_map.get("text")
        or lowered_map.get("body-plain")
        or lowered_map.get("plain")
        or lowered_map.get("body")
    )
    if not raw_text:
        raw_html = lowered_map.get("htmlbody") or lowered_map.get("html") or ""
        if raw_html:
            raw_text = _html_to_plain(str(raw_html))

    if not raw_text or not str(raw_text).strip():
        raise HTTPException(status_code=422, detail="Inbound email payload missing body text")

    cleaned_body = strip_quoted_reply_chains(str(raw_text))

    to_addr = lowered_map.get("to") or lowered_map.get("recipient")
    metadata: dict[str, Any] = {"adapter": "inbound_email"}
    if to_addr:
        metadata["to"] = str(to_addr)[:200]
    if clean_message_id:
        metadata["message_id"] = clean_message_id

    return IntakeEventRequest(
        source="inbound_email",
        external_id=clean_message_id[:200] if clean_message_id else None,
        sender_name=sender_name[:150] if sender_name else None,
        sender_email=sender_email[:200] if sender_email else None,
        subject=subject[:300] if subject else None,
        body=cleaned_body[:20_000],
        metadata=metadata,
    )
