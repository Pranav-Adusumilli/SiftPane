"""Small transactional operations shared by SQLite and PostgreSQL."""

from __future__ import annotations

import json
import secrets
from contextlib import contextmanager
from datetime import timedelta

from app.models import (
    PriorInteractionSummary,
    SenderHistorySummary,
    to_utc_iso,
    utc_now,
    utc_now_iso,
)


class ClaimLost(Exception):
    """Another attempt owns the job, or a reviewer already decided it."""


# Additive migration. Kept in the same transaction as Postgres schema initialization.
OPERATIONS_DDL = """
CREATE TABLE IF NOT EXISTS workspace_schedule (
    workspace_id TEXT PRIMARY KEY, last_claim TEXT NOT NULL DEFAULT '', last_delivery TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS provider_pauses (
    workspace_id TEXT PRIMARY KEY, resume_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_pauses (
    workspace_id TEXT PRIMARY KEY, resume_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rate_windows (
    bucket TEXT PRIMARY KEY, hits TEXT NOT NULL, expires DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_window_expiry ON rate_windows(expires);
CREATE INDEX IF NOT EXISTS idx_queue_workspace ON events(workspace_id, created_at)
    WHERE status IN ('queued', 'processing');
CREATE INDEX IF NOT EXISTS idx_sender_ws ON events(workspace_id, lower(sender_email), created_at DESC);
CREATE TABLE IF NOT EXISTS mailbox_progress (
    workspace_id TEXT NOT NULL, mailbox TEXT NOT NULL, validity TEXT NOT NULL,
    last_uid BIGINT NOT NULL, PRIMARY KEY(workspace_id, mailbox)
);
CREATE TABLE IF NOT EXISTS sync_locks (
    workspace_id TEXT PRIMARY KEY, token TEXT NOT NULL, expires TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mailbox_failures (
    workspace_id TEXT NOT NULL, mailbox TEXT NOT NULL, validity TEXT NOT NULL, uid BIGINT NOT NULL,
    PRIMARY KEY(workspace_id, mailbox, validity, uid)
);
CREATE TABLE IF NOT EXISTS delivery_jobs (
    job_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, event_id TEXT NOT NULL
        REFERENCES events(event_id) ON DELETE CASCADE,
    action TEXT NOT NULL, destination TEXT NOT NULL, snapshot TEXT NOT NULL,
    status TEXT NOT NULL, token TEXT, available_at TEXT NOT NULL,
    created_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_delivery_due ON delivery_jobs(available_at)
    WHERE status IN ('pending','in_progress');
CREATE INDEX IF NOT EXISTS idx_delivery_workspace ON delivery_jobs(workspace_id,available_at)
    WHERE status IN ('pending','in_progress');
CREATE TABLE IF NOT EXISTS review_queue (
    event_id TEXT PRIMARY KEY REFERENCES events(event_id) ON DELETE CASCADE,
    owner TEXT, due_at TEXT, state TEXT NOT NULL DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS team_members (
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    name TEXT NOT NULL, key_hash TEXT UNIQUE NOT NULL, PRIMARY KEY(workspace_id, name)
);
CREATE TABLE IF NOT EXISTS siftpane_migrations (version INTEGER PRIMARY KEY);
INSERT INTO siftpane_migrations (version) VALUES (2) ON CONFLICT DO NOTHING;
"""


def inline_claim():
    return "inline-" + secrets.token_hex(16), to_utc_iso(utc_now() + timedelta(minutes=6))


class Operations:
    postgres = False

    @contextmanager
    def transaction(self, *, write=True):
        if self.postgres:
            with self._pool.connection() as conn, conn.transaction():
                yield lambda sql, params=(): conn.execute(sql.replace("?", "%s"), params)
        else:
            with self._lock, self._conn:
                if write:
                    self._conn.execute("BEGIN IMMEDIATE")
                yield self._conn.execute

    @staticmethod
    def same_submission(intake, existing):
        if intake.metadata.get("adapter") != "workspace_form":
            return True
        return all(
            getattr(intake, field) == getattr(existing, field)
            for field in ("body", "subject", "sender_name", "sender_email")
        )

    def sender_summary(self, email, exclude, limit, workspace, public_domains):
        if not email or "@" not in email:
            return SenderHistorySummary()
        email = email.strip().lower()
        domain = email.partition("@")[2]
        corporate = domain and domain not in public_domains
        domain_expr = (
            "split_part(lower(sender_email), '@', 2)"
            if self.postgres
            else "lower(substr(sender_email, instr(sender_email, '@') + 1))"
        )
        match = domain_expr if corporate else "lower(sender_email)"
        where = f"WHERE workspace_id=? AND event_id<>? AND {match}=?"
        params = (workspace, exclude or "", domain if corporate else email)
        order = "seq" if self.postgres else "rowid"
        with self.transaction(write=False) as run:
            totals = run(
                f"""SELECT intent,COUNT(*) AS n, MAX(created_at) AS latest,
                           SUM(CASE WHEN lower(sender_email)=? THEN 1 ELSE 0 END) AS exact
                           FROM events {where} GROUP BY intent ORDER BY latest DESC""",
                (email, *params),
            ).fetchall()
            if not totals:
                return SenderHistorySummary(corporate_domain=domain if corporate else None)
            rows = run(
                f"""SELECT event_id,status,intent,priority,created_at,
                           substr(coalesce(subject, body),1,160) AS preview,triage_decision_json
                           FROM events {where} ORDER BY created_at DESC,{order} DESC LIMIT ?""",
                (*params, max(0, limit)),
            ).fetchall()
        n = sum(r["n"] for r in totals)
        exact = sum(r["exact"] for r in totals)
        recent = []
        for row in rows:
            try:
                summary = json.loads(row["triage_decision_json"] or "{}").get("summary")
            except (ValueError, AttributeError):
                summary = None
            recent.append(
                PriorInteractionSummary(
                    event_id=row["event_id"],
                    status=row["status"],
                    intent=row["intent"],
                    priority=row["priority"],
                    created_at=row["created_at"],
                    summary=(summary or row["preview"])[:240],
                )
            )
        return SenderHistorySummary(
            prior_event_count=n,
            is_repeat_sender=True,
            matched_by="email"
            if exact == n
            else ("email_and_domain" if exact else "corporate_domain"),
            corporate_domain=domain if corporate else None,
            last_seen_at=totals[0]["latest"],
            previous_intents=[r["intent"] for r in totals if r["intent"]],
            recent_interactions=recent,
        )

    def review_context(self, event):
        thread_key = event.metadata.get("thread_id")
        thread = []
        with self.transaction(write=False) as run:
            queue = run(
                "SELECT owner,due_at,state FROM review_queue WHERE event_id=?", (event.event_id,)
            ).fetchone()
            if isinstance(thread_key, str) and thread_key:
                expr = (
                    "raw_metadata_json::jsonb->>'thread_id'"
                    if self.postgres
                    else "json_extract(raw_metadata_json,'$.thread_id')"
                )
                thread = run(
                    f"""SELECT event_id,subject,created_at,status,substr(body,1,240) AS preview
                              FROM events WHERE workspace_id=? AND source=? AND event_id<>?
                              AND {expr}=? ORDER BY created_at DESC LIMIT 10""",
                    (event.workspace_id, event.source, event.event_id, thread_key),
                ).fetchall()
        return dict(queue or {}), [dict(item) for item in thread]

    def review_metrics(self, ws):
        """Aggregate only for analytics, off the inbox refresh path."""
        duration = (
            "EXTRACT(EPOCH FROM (approved_at::timestamptz-created_at::timestamptz))"
            if self.postgres
            else "86400*(julianday(approved_at)-julianday(created_at))"
        )
        with self.transaction(write=False) as run:
            stats = run(
                f"""SELECT MIN(CASE WHEN status IN ('queued','processing','needs_approval')
                            THEN created_at END) AS oldest, AVG({duration}) AS elapsed
                            FROM events WHERE workspace_id=?""",
                (ws,),
            ).fetchone()
            deliveries = run(
                """SELECT status, COUNT(*) AS n FROM action_executions
                              WHERE workspace_id=? GROUP BY status""",
                (ws,),
            ).fetchall()
            edited = run(
                """SELECT COUNT(*) AS n FROM feedback_examples
                         WHERE workspace_id=? AND feedback_type='edited_approval'""",
                (ws,),
            ).fetchone()
            pause = run(
                "SELECT resume_at FROM provider_pauses WHERE workspace_id=? AND resume_at>?",
                (ws, utc_now_iso()),
            ).fetchone()
        return {
            "oldest_waiting_at": stats["oldest"],
            "edited_approvals": edited["n"],
            "avg_approval_seconds": round(float(stats["elapsed"]), 2)
            if stats["elapsed"] is not None
            else None,
            "delivery_by_status": {r["status"]: r["n"] for r in deliveries},
            "provider_resume_at": pause["resume_at"] if pause else None,
        }

    def inbox_counts(self, ws):
        # One snapshot and one DB round trip, including workspaces with no inquiries.
        with self.transaction(write=False) as run:
            rows = run(
                """WITH statuses AS (
                       SELECT status, COUNT(*) AS n FROM events
                       WHERE workspace_id=? GROUP BY status
                   ), totals AS (
                       SELECT (SELECT COUNT(*) FROM kb_chunks WHERE workspace_id=?) AS kb,
                              (SELECT COUNT(*) FROM review_queue r JOIN events e
                               ON e.event_id=r.event_id WHERE e.workspace_id=?
                               AND e.status='needs_approval'
                               AND (r.state IN ('waiting','resolved')
                                    OR (r.state='snoozed' AND r.due_at>?))) AS hidden
                   )
                   SELECT s.status,s.n,t.kb,t.hidden FROM totals t LEFT JOIN statuses s ON TRUE""",
                (ws, ws, ws, utc_now_iso()),
            ).fetchall()
        counts = {r["status"]: r["n"] for r in rows if r["status"] is not None}
        kb, hidden = rows[0]["kb"], rows[0]["hidden"]
        return dict(
            by_status=counts,
            total_events=sum(counts.values()),
            kb_chunk_count=kb,
            approval_queue_count=counts.get("needs_approval", 0) - hidden,
            dlq_count=counts.get("dead_letter", 0),
        )

    def inbox_page(self, ws, status, intent, search, before, limit):
        seq = "seq" if self.postgres else "rowid"
        sql = """SELECT e.event_id,e.source,e.sender_name,e.sender_email,e.subject,
                   substr(e.body,1,90) AS body,e.status,e.intent,e.priority,e.created_at,e.updated_at,
                   r.owner,r.due_at,r.state AS review_state
                 FROM events e LEFT JOIN review_queue r ON r.event_id=e.event_id WHERE e.workspace_id=?"""
        args = [ws]
        if status == "queued":
            sql += " AND e.status IN ('processing','queued')"
        elif status:
            sql += " AND e.status=?"
            args.append(status)
        if status == "needs_approval":
            sql += " AND (r.state IS NULL OR r.state='open' OR (r.state='snoozed' AND r.due_at<=?))"
            args.append(utc_now_iso())
        if intent:
            sql += " AND e.intent=?"
            args.append(intent)
        if search:
            fields = (
                "subject",
                "body",
                "sender_name",
                "sender_email",
                "source",
                "external_id",
                "event_id",
            )
            sql += (
                " AND ("
                + " OR ".join(f"lower(e.{field}) LIKE lower(?) ESCAPE '!'" for field in fields)
                + ")"
            )
            term = search.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            args.extend(["%" + term + "%"] * len(fields))
        if before:
            sql += f" AND (e.created_at,e.{seq}) < (SELECT created_at,{seq} FROM events WHERE workspace_id=? AND event_id=?)"
            args.extend([ws, before])
        sql += f" ORDER BY e.created_at DESC,e.{seq} DESC LIMIT ?"
        with self.transaction(write=False) as run:
            rows = run(sql, (*args, limit + 1)).fetchall()
        return {
            "items": [dict(r) for r in rows[:limit]],
            "next_cursor": rows[limit - 1]["event_id"] if len(rows) > limit else None,
        }

    def renew_claim(self, event_id, token, seconds):
        now = utc_now()
        with self.transaction() as run:
            return (
                run(
                    """UPDATE events SET lease_expires_at = ?
                   WHERE event_id = ? AND status = 'processing' AND worker_id = ?
                   AND lease_expires_at > ?""",
                    (
                        to_utc_iso(now + timedelta(seconds=seconds)),
                        event_id,
                        token,
                        to_utc_iso(now),
                    ),
                ).rowcount
                == 1
            )

    def pause_provider(self, ws, resume_at):
        with self.transaction() as run:
            run(
                """INSERT INTO provider_pauses(workspace_id,resume_at) VALUES (?,?)
                   ON CONFLICT(workspace_id) DO UPDATE SET resume_at=excluded.resume_at
                   WHERE provider_pauses.resume_at < excluded.resume_at""",
                (ws, resume_at),
            )

    def queue_deadlines(self):
        """One read for all idle consumers. Empty queues return NULL, ready jobs an empty
        string or past timestamp. Include future retries and leases after a restart.
        """
        with self.transaction(write=False) as run:
            row = run(
                """WITH triage AS (
                       SELECT workspace_id, CASE WHEN status='queued'
                            THEN COALESCE(next_retry_at,'') ELSE lease_expires_at END AS due
                       FROM events WHERE status IN ('queued','processing')
                   )
                   SELECT
                     (SELECT MIN(CASE WHEN p.resume_at>t.due THEN p.resume_at ELSE t.due END)
                      FROM triage t LEFT JOIN provider_pauses p ON p.workspace_id=t.workspace_id
                     ) AS triage_due,
                     (SELECT MIN(CASE WHEN p.resume_at>d.available_at
                                      THEN p.resume_at ELSE d.available_at END)
                      FROM delivery_jobs d LEFT JOIN delivery_pauses p ON p.workspace_id=d.workspace_id
                      WHERE d.status IN ('pending','in_progress')
                     ) AS delivery_due"""
            ).fetchone()
        return row["triage_due"], row["delivery_due"]

    def claim_next_queued_job(self, worker_id, lease_seconds, workspace_limit=0):
        """Pick the least busy ready workspace, rotating ties. Serialize only its claim."""
        lock = " FOR UPDATE OF w SKIP LOCKED" if self.postgres else ""
        order = "seq" if self.postgres else "rowid"
        with self.transaction() as run:
            now = utc_now_iso()
            chosen = run(
                """WITH counts AS (
                     SELECT workspace_id,
                       SUM(CASE WHEN status='processing' AND lease_expires_at > ? THEN 1 ELSE 0 END) AS active
                     FROM events WHERE status IN ('queued','processing')
                     GROUP BY workspace_id
                     HAVING SUM(CASE WHEN (status='queued' AND (next_retry_at IS NULL OR next_retry_at <= ?))
                              OR (status='processing' AND lease_expires_at <= ?) THEN 1 ELSE 0 END)>0
                   )
                   SELECT w.workspace_id FROM workspaces w
                   JOIN counts c ON c.workspace_id=w.workspace_id
                   LEFT JOIN workspace_schedule s ON s.workspace_id=w.workspace_id
                   LEFT JOIN provider_pauses p ON p.workspace_id=w.workspace_id
                   WHERE (p.resume_at IS NULL OR p.resume_at <= ?) AND (? = 0 OR c.active < ?)
                   ORDER BY c.active, COALESCE(s.last_claim, ''), w.workspace_id LIMIT 1"""
                + lock,
                (now, now, now, now, workspace_limit, workspace_limit),
            ).fetchone()
            if chosen is None:
                return None, False
            ws = chosen["workspace_id"]
            # The snapshot used to pick the workspace may predate a concurrent commit.
            if self.postgres and workspace_limit:
                active = run(
                    """SELECT COUNT(*) AS n FROM events WHERE workspace_id=? AND status='processing'
                       AND lease_expires_at > ?""",
                    (ws, now),
                ).fetchone()["n"]
                if active >= workspace_limit:
                    return None, False
            job = run(
                """SELECT event_id, status, worker_id, lease_expires_at FROM events
                   WHERE workspace_id=? AND ((status='queued' AND (next_retry_at IS NULL OR next_retry_at<=?))
                      OR (status='processing' AND lease_expires_at<=?))
                   ORDER BY CASE WHEN status='processing' THEN 0 ELSE 1 END, created_at, """
                + order
                + " LIMIT 1"
                + (" FOR UPDATE SKIP LOCKED" if self.postgres else ""),
                (ws, now, now),
            ).fetchone()
            if not job:
                return None, False
            token = worker_id + "-" + secrets.token_hex(16)
            until = to_utc_iso(utc_now() + timedelta(seconds=lease_seconds))
            row = run(
                """UPDATE events SET status='processing', worker_id=?, lease_expires_at=?,
                   next_retry_at=NULL, updated_at=? WHERE event_id=? RETURNING *""",
                (token, until, now, job["event_id"]),
            ).fetchone()
            run(
                """INSERT INTO workspace_schedule(workspace_id,last_claim) VALUES (?,?)
                   ON CONFLICT(workspace_id) DO UPDATE SET last_claim=excluded.last_claim""",
                (ws, now),
            )
            recovered = job["status"] == "processing"
            details = {
                "previous_worker_id": job["worker_id"],
                "expired_lease_at": job["lease_expires_at"],
                "lease_expires_at": until,
            }
            run(
                """INSERT INTO event_audit_log(event_id, action, actor, details_json, created_at)
                   VALUES (?,?,?,?,?)""",
                (
                    job["event_id"],
                    "lease_recovered" if recovered else "lease_acquired",
                    "worker:" + worker_id,
                    json.dumps(details),
                    now,
                ),
            )
            return self._row_to_event(row), recovered
