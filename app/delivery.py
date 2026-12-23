"""Durable action plans and bounded delivery retries. No network I/O under DB locks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
from datetime import datetime, timedelta

import httpx

from app.db import InvalidStateTransitionError
from app.executors import EmailReplyExecutor
from app.models import EventResponse, to_utc_iso, utc_now, utc_now_iso
from app.ratelimit import RateLimitRule
from app.triage import _parse_retry_after_seconds

log = logging.getLogger(__name__)


class DeliveryQueue:
    def __init__(self, repo, dispatcher, notifier):
        self.repo = repo
        self.dispatcher = dispatcher
        self.notifier = notifier
        self.wake = None
        self.task = None
        self.stopping = False
        self._deadline_changed = False
        self.on_update = None

        self.cipher = None
        self.limiter = None
        self.per_minute = 30
        self.allow_tenant_mail = False
        self.strict_review = False

    def _private_sender(self, ws, write):
        # The approval path must use its current transaction, even on a single-connection pool.
        if not self.allow_tenant_mail:
            return None
        if write is None:
            with self.repo.transaction(write=False) as run:
                return self._private_sender(ws, run)
        row = write(
            """SELECT config_json,encrypted_secrets,updated_at,enabled
                     FROM workspace_connectors WHERE workspace_id=? AND connector_type='resend'""",
            (ws,),
        ).fetchone()
        if not row or not row["enabled"] or not row["encrypted_secrets"]:
            return None
        return {
            "from": json.loads(row["config_json"])["from_address"],
            "credential": row["encrypted_secrets"],
            "version": row["updated_at"],
        }

    def _routes(self, event, write=None):
        one_address = re.fullmatch(
            r"[^\s,;<>@]+@[^\s,;<>@]+\.[^\s,;<>@]+", event.sender_email or ""
        )
        sample = event.metadata.get("submitted_from") in (
            "ui_test_cta",
            "ui_simulator",
            "github_test",
        )
        for ex in self.dispatcher.executors:
            if not ex.should_run(event):
                continue
            if sample:
                yield ex.action_type, "simulation", None
                continue
            if event.workspace_id != "default" and self.dispatcher.host_only:
                sender = (
                    self._private_sender(event.workspace_id, write)
                    if one_address and ex.action_type == "send_email_reply"
                    else None
                )
                if sender:
                    yield (
                        ex.action_type,
                        f"resend:{sender['version']}:{sender['from']}:{event.sender_email}",
                        sender,
                    )
                else:
                    yield ex.action_type, "simulation", None
                continue
            if ex.action_type == "send_email_reply":
                if ex.dry_run or not one_address or not (ex.resend_api_key or ex.smtp_host):
                    yield ex.action_type, "simulation", None
                    continue
                transport = "resend" if ex.resend_api_key else f"smtp:{ex.smtp_host}:{ex.smtp_port}"
                yield ex.action_type, f"{transport}:{ex.from_address}:{event.sender_email}", ex
            elif ex.action_type == "create_github_issue":
                if ex.dry_run or not (ex.github_token and ex.target_repo):
                    yield ex.action_type, "simulation", None
                else:
                    yield ex.action_type, "github:" + ex.target_repo, ex
        if sample:
            return
        for channel in self.notifier.channels:
            if channel.channel_name == "structured_log":
                continue
            if event.workspace_id != "default":
                continue
            endpoint = getattr(channel, "webhook_url", channel.channel_name)
            yield (
                "notify_" + channel.channel_name,
                hashlib.sha256(endpoint.encode()).hexdigest(),
                channel,
            )

    @staticmethod
    def revision(routes):
        return hashlib.sha256(
            json.dumps([(name, target) for name, target, _ in routes]).encode()
        ).hexdigest()

    def preview(self, event):
        if event.status != "needs_approval":
            return [], None
        preview = event.model_copy(update={"status": "approved"})
        options = []
        routes = list(self._routes(preview))
        for action, target, executor in routes:
            if action.startswith("notify_"):
                label = executor.channel_name
            elif action == "send_email_reply":
                sender = (
                    executor["from"]
                    if isinstance(executor, dict)
                    else executor.from_address
                    if executor
                    else "Simulation"
                )
                label = sender + " → " + (event.sender_email or "No recipient")
            else:
                label = executor.target_repo if executor else "No live repository"
            options.append(
                {
                    "action": action,
                    "destination": label,
                    "mode": "simulation" if target == "simulation" else "live",
                }
            )
        return options, self.revision(routes)

    def plan(self, execute, event, selected, action_version=None):
        """Called on the connection that commits the review."""
        if event.status != "approved" or event.intent == "spam":
            raise ValueError("Invalid action plan")
        now = utc_now_iso()
        snapshot = event.model_dump_json(exclude={"review_version", "context_used", "review_notes"})

        def write(sql, params):
            return execute(sql.replace("?", "%s") if self.repo.postgres else sql, params)

        routes = list(self._routes(event, write))
        if action_version and action_version != self.revision(routes):
            raise InvalidStateTransitionError(
                "Delivery settings changed. Check the new destinations."
            )
        if selected and set(selected) - {name for name, _, _ in routes}:
            raise InvalidStateTransitionError("A selected action is unavailable. Review the reply.")
        for action, target, _ in routes:
            if selected is not None and action not in selected:
                continue
            key = f"{event.event_id}:{action}"
            dry = target == "simulation"
            if not dry and (
                self.strict_review or event.workspace_id != "default" and self.dispatcher.host_only
            ):
                if not action_version or selected is None:
                    raise InvalidStateTransitionError(
                        "Preview and select the live actions before approval"
                    )
            status = "dry_run" if dry else "pending"
            ref = f"dry-run:{action}:{event.event_id[:12]}" if dry else None
            inserted = write(
                """INSERT INTO action_executions
                   (execution_key,workspace_id,event_id,action_type,status,external_ref,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(execution_key) DO NOTHING""",
                (key, event.workspace_id, event.event_id, action, status, ref, now, now),
            )
            if not inserted.rowcount:
                continue
            if dry:
                write(
                    """INSERT INTO event_audit_log(event_id,action,actor,details_json,created_at)
                       VALUES (?,?,?,?,?)""",
                    (event.event_id, "action_dry_run", "executor:" + action, "{}", now),
                )
            else:
                write(
                    """INSERT INTO delivery_jobs
                     (job_id,workspace_id,event_id,action,destination,snapshot,status,available_at,created_at)
                     VALUES (?,?,?,?,?,?,'pending',?,?)""",
                    (key, event.workspace_id, event.event_id, action, target, snapshot, now, now),
                )

    @staticmethod
    def _can_attempt(job, now):
        # An abandoned claim may have sent its request. Only Resend has a stable
        # idempotency key and a bounded window in which we can safely repeat it.
        if job["status"] == "in_progress" and not job["destination"].startswith("resend:"):
            return False
        if job["attempts"] >= 4:
            return False
        return not job["attempts"] or now - datetime.fromisoformat(job["created_at"]) < timedelta(
            hours=23
        )

    def claim(self, event_id=None):
        with self.repo.transaction() as run:
            now = utc_now()
            lock = " FOR UPDATE OF d,w SKIP LOCKED" if self.repo.postgres else ""
            row = run(
                """SELECT d.* FROM delivery_jobs d
                   JOIN workspaces w ON d.workspace_id=w.workspace_id
                   LEFT JOIN workspace_schedule s ON s.workspace_id=d.workspace_id
                   LEFT JOIN delivery_pauses p ON p.workspace_id=d.workspace_id
                   WHERE d.status IN ('pending','in_progress') AND d.available_at<=?
                   AND (p.resume_at IS NULL OR p.resume_at<=?)
                   AND NOT EXISTS (SELECT 1 FROM delivery_jobs busy WHERE busy.workspace_id=d.workspace_id
                                   AND busy.status='in_progress' AND busy.available_at>?)"""
                + (" AND d.event_id=?" if event_id else "")
                + " ORDER BY COALESCE(s.last_delivery,''),d.available_at,d.job_id LIMIT 1"
                + lock,
                (to_utc_iso(now),) * 3 + ((event_id,) if event_id else ()),
            ).fetchone()
            if row is None:
                return None
            job = dict(row)
            ws = job["workspace_id"]
            if self.limiter and self._can_attempt(job, now):
                allowed, wait = self.limiter.check_and_record(
                    "workspace-delivery", ws, RateLimitRule(self.per_minute, 60), execute=run
                )
                if not allowed:
                    self.defer_pending(run, ws, to_utc_iso(now + timedelta(seconds=wait)))
                    return None
            run(
                """INSERT INTO workspace_schedule(workspace_id,last_delivery) VALUES (?,?)
                   ON CONFLICT(workspace_id) DO UPDATE SET last_delivery=excluded.last_delivery""",
                (ws, to_utc_iso(now)),
            )
            job["token"] = secrets.token_hex(16)
            run(
                """UPDATE delivery_jobs SET status='in_progress',token=?,attempts=attempts+1,
                   available_at=? WHERE job_id=?""",
                (job["token"], to_utc_iso(now + timedelta(minutes=2)), job["job_id"]),
            )
            run(
                "UPDATE action_executions SET status='in_progress',updated_at=? WHERE execution_key=?",
                (to_utc_iso(now), job["job_id"]),
            )
            return job

    def defer_pending(self, run, ws, until):
        self._deadline_changed = True
        run(
            """INSERT INTO delivery_pauses(workspace_id,resume_at) VALUES (?,?)
               ON CONFLICT(workspace_id) DO UPDATE SET resume_at=excluded.resume_at
               WHERE delivery_pauses.resume_at < excluded.resume_at""",
            (ws, until),
        )

    def perform(self, job):
        if not self._can_attempt(job, utc_now()):
            return "uncertain", None, "Check the provider before retrying.", 0
        event = EventResponse.model_validate_json(job["snapshot"])
        action = job["action"]
        target = job["destination"]
        executor = next(
            (ex for name, dest, ex in self._routes(event) if name == action and dest == target),
            None,
        )
        if executor is None:
            return "failed", None, "Destination changed. Review the action.", 0
        resend = target.startswith("resend:")
        try:
            if action.startswith("notify_"):
                return "executed", executor.dispatch(event, event.final_reply or ""), None, 0
            if isinstance(executor, dict):
                key = self.cipher.decrypt_str(executor["credential"])
                mailer = EmailReplyExecutor(resend_api_key=key, from_address=executor["from"])
                try:
                    outcome = mailer.execute(event)
                finally:
                    mailer.close()
            else:
                outcome = executor.execute(event)
            return outcome.status, outcome.external_ref, outcome.error_msg, 0
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code == 429 or (resend and (code == 408 or code >= 500) and job["attempts"] < 3):
                wait = min(86400, _parse_retry_after_seconds(exc.response.headers, "") or 0)
                retry = resend and job["attempts"] < 3
                # A final 429 must also pause later jobs. Never replay an ambiguous write.
                delay = max(wait, 5 * 2 ** min(job["attempts"], 3))
                return "pending" if retry else "failed", None, f"HTTP {code}", delay
            return (
                ("uncertain" if code >= 500 or code == 408 else "failed"),
                None,
                f"HTTP {code}",
                0,
            )
        except httpx.TransportError:
            if resend and job["attempts"] < 3:
                return "pending", None, "Transient connection error", 5 * 2 ** job["attempts"]
        except Exception:
            log.warning("Delivery outcome unknown for %s", job["job_id"])
        return "uncertain", None, "Check provider receipt before repeating.", 0

    def process_one(self, event_id=None):
        job = self.claim(event_id)
        if not job:
            return False
        status, ref, error, delay = self.perform(job)
        now = utc_now()
        with self.repo.transaction() as run:
            saved = run(
                """UPDATE delivery_jobs SET status=?,available_at=?,token=NULL,
                      snapshot=CASE WHEN ?='executed' THEN '{}' ELSE snapshot END
                      WHERE job_id=? AND token=?""",
                (
                    status,
                    to_utc_iso(now + timedelta(seconds=delay)),
                    status,
                    job["job_id"],
                    job["token"],
                ),
            )
            if not saved.rowcount:
                return True
            run(
                """UPDATE action_executions SET status=?,external_ref=?,error_msg=?,updated_at=?
                   WHERE execution_key=?""",
                (status, ref, error, to_utc_iso(now), job["job_id"]),
            )
            if error == "HTTP 429" and delay:
                self.defer_pending(
                    run, job["workspace_id"], to_utc_iso(now + timedelta(seconds=delay))
                )
            details = json.dumps(
                {"external_ref": ref, "error": error, "attempt": job["attempts"] + 1}
            )
            run(
                """INSERT INTO event_audit_log(event_id,action,actor,details_json,created_at)
                   VALUES (?,?,?,?,?)""",
                (
                    job["event_id"],
                    "action_" + status,
                    "executor:" + job["action"],
                    details,
                    to_utc_iso(now),
                ),
            )
        if self.on_update:
            self.on_update(job)
        return True

    def start(self, rescan):
        self.rescan = rescan
        self.loop = asyncio.get_running_loop()
        self.wake = asyncio.Event()
        self.stopping = False
        self.task = self.loop.create_task(self._run())

    def notify(self, event_id):
        if self.task:
            self.loop.call_soon_threadsafe(self.wake.set)
        else:
            # Explicit synchronous operation (CLI, injected test transports).
            while self.process_one(event_id):
                pass

    async def _run(self):
        while not self.stopping:
            await self.wake.wait()
            while not self.stopping:
                self.wake.clear()
                try:
                    if not await asyncio.to_thread(self.process_one):
                        break
                    self._deadline_changed = True
                except Exception as exc:
                    log.warning("Delivery queue unavailable (%s)", type(exc).__name__)
                    break
            # Read the earliest deadline once after draining a batch, including
            # any throttle imposed on a claim that didn't make an HTTP request.
            if self._deadline_changed:
                self._deadline_changed = False
                self.rescan.set()

    async def stop(self):
        if self.task:
            self.stopping = True
            self.wake.set()
            await self.task
            self.task = None
