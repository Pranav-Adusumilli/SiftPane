"""Read-only Gmail IMAP inbox poller using Python standard-library imaplib + email."""

from __future__ import annotations

import email
import hashlib
import imaplib
import ipaddress
import logging
import secrets
from datetime import timedelta
import re
from email.header import decode_header
from email.message import Message
from email.utils import parseaddr
from typing import Any, Callable

from app.adapters import _html_to_plain, strip_quoted_reply_chains
from app.config import Settings
from app.models import GmailSyncSummary, GmailTestResponse, IntakeEventRequest, utc_now, to_utc_iso
from app.pipeline import TriagePipeline

logger = logging.getLogger("triagepulse.gmail_poller")

_CONTROL_CHAR_RE = re.compile(r"[\r\n\x00]")
_HOST_CONTROL_RE = re.compile(r"[\s\r\n\x00/\\]")
_EMAIL_LIKE_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_BLOCKED_IMAP_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "metadata", "metadata.google.internal"})
_MAX_IMPORTED_BODY_CHARS = 19_500


class GmailSyncError(Exception):
    """Base error raised during Gmail IMAP synchronization."""


class GmailNotConfiguredError(GmailSyncError):
    """Raised when GMAIL_IMAP_USER or GMAIL_IMAP_APP_PASSWORD is missing."""


class GmailAuthError(GmailSyncError):
    """Raised when IMAP login fails (secrets strictly redacted)."""


class GmailUnsafeHostError(GmailSyncError):
    """Raised when GMAIL_IMAP_HOST fails SSRF / hostname validation."""


def redact_secret(text: str, *secrets: str) -> str:
    """Scrub secrets (and whitespace-stripped Google App Password variants) from logs/errors."""
    sanitized = str(text)
    for secret in secrets:
        raw = (secret or "").strip()
        if not raw:
            continue
        sanitized = sanitized.replace(raw, "[REDACTED]")
        compact = raw.replace(" ", "")
        if compact:
            sanitized = sanitized.replace(compact, "[REDACTED]")
    return sanitized[:600]


def _validate_imap_host(
    host: str,
    port: int,
    allow_private: bool = False,
) -> tuple[str, int]:
    cleaned_host = (host or "").strip()
    if not cleaned_host or _HOST_CONTROL_RE.search(cleaned_host):
        raise GmailUnsafeHostError(f"Invalid IMAP host: {host!r}")
    if port < 1 or port > 65535:
        raise GmailUnsafeHostError(f"Invalid IMAP port: {port}")

    if not allow_private:
        lower_host = cleaned_host.lower().rstrip(".")
        if (
            lower_host in _BLOCKED_IMAP_HOSTNAMES
            or lower_host.endswith((".local", ".localhost", ".internal"))
        ):
            raise GmailUnsafeHostError(f"Blocked private/local IMAP host: {cleaned_host!r}")
        stripped_ip = lower_host.strip("[]")
        try:
            ip_obj = ipaddress.ip_address(stripped_ip)
        except ValueError:
            ip_obj = None
        if ip_obj is not None and (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise GmailUnsafeHostError(f"Blocked private/reserved IMAP IP: {cleaned_host!r}")

    return cleaned_host, port


def _decode_mime_header(value: Any) -> str:
    """Safely decode RFC-2047 MIME headers even when charsets are missing or malformed."""
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""

    parts: list[str] = []
    try:
        chunks = decode_header(raw)
    except Exception:  # noqa: BLE001
        return raw

    for chunk, charset in chunks:
        if isinstance(chunk, bytes):
            decoded = None
            for enc in (charset, "utf-8", "latin-1"):
                if not enc:
                    continue
                try:
                    decoded = chunk.decode(enc, errors="replace")
                    break
                except LookupError:
                    continue
            parts.append(decoded if decoded is not None else chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    joined = "".join(parts).replace("\x00", "")
    return re.sub(r"[\r\n]+", " ", joined).strip()


def _decode_part_bytes(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw_text = part.get_payload()
        return raw_text if isinstance(raw_text, str) else ""
    if not isinstance(payload, (bytes, bytearray)):
        return str(payload)

    charset = part.get_content_charset()
    for enc in (charset, "utf-8", "latin-1"):
        if not enc:
            continue
        try:
            return bytes(payload).decode(enc, errors="replace")
        except LookupError:
            continue
    return bytes(payload).decode("utf-8", errors="replace")


def _extract_email_body(msg: Message) -> str:
    plain_chunks: list[str] = []
    html_chunks: list[str] = []

    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.is_multipart():
            continue
        disposition = (part.get_content_disposition() or "").lower()
        if disposition == "attachment":
            continue
        ctype = (part.get_content_type() or "text/plain").lower()
        if ctype == "text/plain":
            text = _decode_part_bytes(part).strip()
            if text:
                plain_chunks.append(text)
        elif ctype == "text/html":
            html_raw = _decode_part_bytes(part).strip()
            if html_raw:
                html_chunks.append(_html_to_plain(html_raw))

    if plain_chunks:
        return "\n\n".join(plain_chunks)
    if html_chunks:
        return "\n\n".join(c for c in html_chunks if c)
    return ""


def parse_raw_email_bytes(raw_bytes: bytes, folder: str = "INBOX") -> IntakeEventRequest:
    """Parse raw RFC-5322 / MIME email bytes into a strict IntakeEventRequest."""
    msg = email.message_from_bytes(raw_bytes)

    from_decoded = _decode_mime_header(msg.get("From", ""))
    parsed_name, parsed_addr = parseaddr(from_decoded)
    clean_name = parsed_name.strip()[:150] or None
    clean_addr_candidate = parsed_addr.strip()[:200]
    clean_email = clean_addr_candidate if _EMAIL_LIKE_RE.match(clean_addr_candidate) else None

    subject_raw = _decode_mime_header(msg.get("Subject", ""))
    subject = subject_raw[:300] if subject_raw else "(no subject)"

    raw_body = _extract_email_body(msg).replace("\x00", "")
    cleaned_body = strip_quoted_reply_chains(raw_body) if raw_body.strip() else ""
    if not cleaned_body.strip():
        cleaned_body = subject
    if len(cleaned_body) > _MAX_IMPORTED_BODY_CHARS:
        cleaned_body = cleaned_body[: _MAX_IMPORTED_BODY_CHARS - 16] + "\n...[truncated]"

    msg_id = _decode_mime_header(msg.get("Message-ID", "")).strip()
    if msg_id:
        external_id = msg_id[:200]
    else:
        date_val = str(msg.get("Date") or "").strip()
        synth_src = f"{clean_email or ''}|{subject}|{date_val}|{cleaned_body[:400]}"
        external_id = "gmail-synth-" + hashlib.sha256(synth_src.encode("utf-8")).hexdigest()[:24]

    metadata: dict[str, Any] = {
        "adapter": "gmail_imap",
        "folder": folder,
    }
    if msg_id:
        metadata["message_id"] = msg_id[:200]
    references = str(msg.get("References") or msg.get("In-Reply-To") or msg_id).split()
    if references:
        metadata["thread_id"] = references[0][:200]
    date_header = str(msg.get("Date") or "").strip()
    if date_header:
        metadata["date"] = date_header[:120]

    return IntakeEventRequest(
        source="gmail_imap",
        external_id=external_id,
        sender_name=clean_name,
        sender_email=clean_email,
        subject=subject,
        body=cleaned_body,
        metadata=metadata,
    )


def _extract_raw_message_bytes(fetch_data: Any) -> bytes | None:
    if not isinstance(fetch_data, list):
        return None
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


class GmailImapPoller:
    """Read-only Gmail IMAP inbox connector that feeds TriagePipeline safely."""

    def __init__(
        self,
        pipeline: TriagePipeline,
        imap_host: str = "imap.gmail.com",
        imap_port: int = 993,
        user: str = "",
        app_password: str = "",
        folder: str = "INBOX",
        default_limit: int = 10,
        unread_only: bool = True,
        async_mode: bool = True,
        timeout_seconds: float = 15.0,
        allow_private_hosts: bool = False,
        imap_factory: Callable[[str, int], Any] | None = None,
        workspace_id: str = "default",
    ) -> None:
        self.pipeline = pipeline
        self.imap_host = imap_host.strip() or "imap.gmail.com"
        self.imap_port = imap_port
        self.user = user.strip()
        self.app_password = app_password.strip()
        self.folder = folder.strip() or "INBOX"
        self.default_limit = max(1, int(default_limit))
        self.unread_only = bool(unread_only)
        self.async_mode = bool(async_mode)
        self.timeout_seconds = timeout_seconds
        self.allow_private_hosts = allow_private_hosts
        self.workspace_id = (workspace_id or "default").strip() or "default"
        self._imap_factory = imap_factory or (
            lambda host, port: imaplib.IMAP4_SSL(host, port, timeout=self.timeout_seconds)
        )

    @classmethod
    def from_settings(
        cls,
        pipeline: TriagePipeline,
        settings: Settings,
        imap_factory: Callable[[str, int], Any] | None = None,
        workspace_id: str = "default",
    ) -> GmailImapPoller:
        return cls(
            pipeline=pipeline,
            imap_host=settings.gmail_imap_host,
            imap_port=settings.gmail_imap_port,
            user=settings.gmail_imap_user,
            app_password=settings.gmail_imap_app_password,
            folder=settings.gmail_imap_folder,
            default_limit=settings.gmail_poll_limit,
            unread_only=settings.gmail_poll_unread_only,
            async_mode=settings.async_intake_enabled,
            allow_private_hosts=settings.allow_private_webhooks,
            imap_factory=imap_factory,
            workspace_id=workspace_id,
        )

    @staticmethod
    def _quote_mailbox(folder: str) -> str:
        if _CONTROL_CHAR_RE.search(folder):
            raise GmailSyncError("Invalid characters in IMAP folder name")
        if " " in folder and not (folder.startswith('"') and folder.endswith('"')):
            escaped = folder.replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'
        return folder

    @staticmethod
    def _parse_id_tokens(search_data: Any) -> list[Any]:
        raw_ids = search_data[0] if search_data else b""
        if isinstance(raw_ids, str):
            return raw_ids.split()
        if isinstance(raw_ids, (bytes, bytearray)):
            return bytes(raw_ids).split()
        return []

    def _connect_and_login_readonly(self) -> tuple[Any, str, int, str]:
        """Validate config, open SSL IMAP connection, authenticate, and select mailbox read-only."""
        if not self.user or not self.app_password:
            raise GmailNotConfiguredError(
                "Gmail IMAP is not configured: set GMAIL_IMAP_USER and GMAIL_IMAP_APP_PASSWORD."
            )

        host, port = _validate_imap_host(
            self.imap_host,
            self.imap_port,
            allow_private=self.allow_private_hosts,
        )
        mailbox = self._quote_mailbox(self.folder)

        try:
            client = self._imap_factory(host, port)
        except TimeoutError as exc:
            msg = redact_secret(
                f"Timed out connecting to IMAP server {host}:{port}. Check host, port, and network access.",
                self.app_password,
            )
            raise GmailSyncError(msg) from exc
        except Exception as exc:  # noqa: BLE001
            msg = redact_secret(
                f"Failed to connect to IMAP server {host}:{port}: {exc}",
                self.app_password,
            )
            raise GmailSyncError(msg) from exc

        try:
            try:
                login_status, login_data = client.login(self.user, self.app_password)
                if str(login_status).upper() != "OK":
                    detail = redact_secret(str(login_data), self.app_password)
                    raise GmailAuthError(
                        redact_secret(
                            f"Gmail IMAP authentication failed for {self.user}. "
                            "Confirm Google 2-Step Verification is enabled and use a 16-character "
                            f"Google App Password ({detail}).",
                            self.app_password,
                        )
                    )
            except GmailAuthError:
                raise
            except imaplib.IMAP4.error as exc:
                detail = redact_secret(str(exc), self.app_password)
                raise GmailAuthError(
                    redact_secret(
                        f"Gmail IMAP authentication failed for {self.user}. "
                        "Confirm Google 2-Step Verification is enabled and use a 16-character "
                        f"Google App Password ({detail}).",
                        self.app_password,
                    )
                ) from exc
            except TimeoutError as exc:
                raise GmailSyncError(
                    redact_secret(
                        f"Timed out during Gmail IMAP login to {host}:{port}.",
                        self.app_password,
                    )
                ) from exc
            except Exception as exc:  # noqa: BLE001
                raise GmailSyncError(
                    redact_secret(f"Gmail IMAP login error: {exc}", self.app_password)
                ) from exc

            try:
                sel_status, sel_data = client.select(mailbox, readonly=True)
                if str(sel_status).upper() != "OK":
                    raise GmailSyncError(
                        redact_secret(
                            f"Failed to open IMAP folder {mailbox} read-only: {sel_data}",
                            self.app_password,
                        )
                    )
            except GmailSyncError:
                raise
            except TimeoutError as exc:
                raise GmailSyncError(
                    redact_secret(
                        f"Timed out opening IMAP folder {mailbox}.",
                        self.app_password,
                    )
                ) from exc
            except Exception as exc:  # noqa: BLE001
                raise GmailSyncError(
                    redact_secret(f"Gmail IMAP folder error: {exc}", self.app_password)
                ) from exc
        except Exception:
            try:
                client.logout()
            except Exception:  # noqa: BLE001
                pass
            raise

        return client, host, port, mailbox

    def test_connection(self) -> GmailTestResponse:
        """Test read-only IMAP login and count UNSEEN/ALL messages without modifying flags."""
        client, host, _port, _mailbox = self._connect_and_login_readonly()
        try:
            try:
                all_status, all_data = client.search(None, "ALL")
                if str(all_status).upper() != "OK":
                    raise GmailSyncError(
                        redact_secret(f"IMAP search failed (ALL): {all_data}", self.app_password)
                    )
                unseen_status, unseen_data = client.search(None, "UNSEEN")
                if str(unseen_status).upper() != "OK":
                    raise GmailSyncError(
                        redact_secret(
                            f"IMAP search failed (UNSEEN): {unseen_data}",
                            self.app_password,
                        )
                    )
            except GmailSyncError:
                raise
            except TimeoutError as exc:
                raise GmailSyncError(
                    redact_secret(
                        f"Timed out counting messages in folder {self.folder}.",
                        self.app_password,
                    )
                ) from exc
            except Exception as exc:  # noqa: BLE001
                raise GmailSyncError(
                    redact_secret(f"Gmail IMAP search error: {exc}", self.app_password)
                ) from exc

            total_count = len(self._parse_id_tokens(all_data))
            unread_count = len(self._parse_id_tokens(unseen_data))
            return GmailTestResponse(
                ok=True,
                host=host,
                folder=self.folder,
                unread_count=unread_count,
                total_count=total_count,
                message=(
                    f"Connected to {host} ({self.folder}): "
                    f"{unread_count} unread, {total_count} total messages."
                ),
            )
        finally:
            try:
                client.logout()
            except Exception:  # noqa: BLE001
                pass

    def sync_once(
        self,
        limit: int | None = None,
        async_mode: bool | None = None,
    ) -> GmailSyncSummary:
        """Lease the mailbox across scheduled and manual polls."""
        token = secrets.token_hex(16)
        now = utc_now()
        repo = self.pipeline.repo
        with repo.transaction() as run:
            locked = run("""INSERT INTO sync_locks(workspace_id,token,expires) VALUES (?,?,?)
                         ON CONFLICT(workspace_id) DO UPDATE SET token=excluded.token,expires=excluded.expires
                         WHERE sync_locks.expires <= ?""",
                         (self.workspace_id,token,to_utc_iso(now+timedelta(minutes=5)),to_utc_iso(now)))
            if not locked.rowcount:
                raise GmailSyncError("A mailbox sync is already running")
        try:
            return self._sync_batch(limit, async_mode, token)
        finally:
            with repo.transaction() as run:
                run("DELETE FROM sync_locks WHERE workspace_id=? AND token=?", (self.workspace_id,token))

    def _sync_batch(self, limit, async_mode, token):
        effective_limit = min(100, max(1, int(limit if limit is not None else self.default_limit)))
        use_async = self.async_mode if async_mode is None else async_mode
        client, host, port, folder = self._connect_and_login_readonly()
        mailbox = hashlib.sha256(repr((host,port,self.user.lower(),folder,self.unread_only)).encode()).hexdigest()
        use_uid = callable(getattr(client, "uid", None))
        repo = self.pipeline.repo
        cursor = 0
        retry = []

        fetched = 0
        queued_or_triaged = 0
        duplicate_skipped = 0
        failed = 0

        try:
            try:
                criteria = "UNSEEN" if self.unread_only else "ALL"
                if use_uid:
                    value = client.response("UIDVALIDITY")[1][0]
                    if not value or not int(value):
                        raise GmailSyncError("IMAP server returned no UIDVALIDITY")
                    validity = str(int(value))
                    key = (self.workspace_id, mailbox, validity)
                    with repo.transaction(write=False) as run:
                        saved = run("""SELECT last_uid FROM mailbox_progress
                                       WHERE workspace_id=? AND mailbox=? AND validity=?""", key).fetchone()
                        cursor = saved["last_uid"] if saved else 0
                        retry = [row["uid"] for row in run("""SELECT uid FROM mailbox_failures
                                 WHERE workspace_id=? AND mailbox=? AND validity=? ORDER BY uid LIMIT ?""",
                                 (*key,max(1,effective_limit//2))).fetchall()]
                    search_status, search_data = client.uid("SEARCH", None, criteria, "UID", f"{cursor+1}:*")
                else:
                    # Sequence-only transports cannot safely persist sequence numbers.
                    search_status, search_data = client.search(None, criteria)
                if str(search_status).upper() != "OK":
                    raise GmailSyncError(
                        redact_secret(
                            f"IMAP search failed ({criteria}): {search_data}",
                            self.app_password,
                        )
                    )
            except GmailSyncError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise GmailSyncError(
                    redact_secret(f"Gmail IMAP folder/search error: {exc}", self.app_password)
                ) from exc

            id_tokens = self._parse_id_tokens(search_data)
            if use_uid:
                new_ids = sorted({int(x) for x in id_tokens if int(x) > cursor})
                # Even a batch of one must advance past a permanently broken UID.
                pending = new_ids + retry if effective_limit == 1 else retry + new_ids
                id_tokens = [str(x).encode() for x in pending]
            if not id_tokens:
                return GmailSyncSummary(
                    fetched=0,
                    queued_or_triaged=0,
                    duplicate_skipped=0,
                    failed=0,
                )

            target_ids = id_tokens[:effective_limit] if use_uid else id_tokens[-effective_limit:]
            fetched = len(target_ids)

            for msg_num in target_ids:
                before = failed
                try:
                    fetch_status, fetch_data = (client.uid("FETCH", msg_num, "(BODY.PEEK[])")
                                                if use_uid else client.fetch(msg_num, "(BODY.PEEK[])"))
                    if str(fetch_status).upper() != "OK":
                        failed += 1
                        continue
                    raw_email = _extract_raw_message_bytes(fetch_data)
                    if not raw_email:
                        failed += 1
                        continue

                    intake = parse_raw_email_bytes(raw_email, folder=self.folder)
                    res = self.pipeline.ingest_event(
                        intake,
                        async_mode=use_async,
                        workspace_id=self.workspace_id,
                    )
                    if res.outcome == "duplicate_skipped":
                        duplicate_skipped += 1
                    elif res.outcome == "failed":
                        failed += 1
                    else:
                        queued_or_triaged += 1
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    logger.warning(
                        "Failed to process Gmail message %r: %s",
                        msg_num,
                        type(exc).__name__,
                    )
                finally:
                    if use_uid:
                        uid = int(msg_num)
                        with repo.transaction() as run:
                            locked = run("""UPDATE sync_locks SET expires=? WHERE workspace_id=? AND token=?""",
                                         (to_utc_iso(utc_now()+timedelta(minutes=5)),self.workspace_id,token))
                            if not locked.rowcount:
                                raise GmailSyncError("Mailbox lease changed. Retry this sync.")
                            if failed > before:
                                run("""INSERT INTO mailbox_failures(workspace_id,mailbox,validity,uid)
                                       VALUES (?,?,?,?) ON CONFLICT DO NOTHING""",(*key,uid))
                            else:
                                run("""DELETE FROM mailbox_failures WHERE workspace_id=? AND mailbox=?
                                       AND validity=? AND uid=?""",(*key,uid))
                            if uid > cursor:
                                run("""INSERT INTO mailbox_progress(workspace_id,mailbox,validity,last_uid)
                                       VALUES (?,?,?,?) ON CONFLICT(workspace_id,mailbox)
                                       DO UPDATE SET validity=excluded.validity,last_uid=excluded.last_uid""",
                                    (*key,uid))
        finally:
            try:
                client.logout()
            except Exception:  # noqa: BLE001
                pass

        return GmailSyncSummary(
            fetched=fetched,
            queued_or_triaged=queued_or_triaged,
            duplicate_skipped=duplicate_skipped,
            failed=failed,
        )
