"""Database-backed sliding-window rate limiter."""

from __future__ import annotations

import hashlib
import json
import math
import secrets
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime

from fastapi import Request

from app.models import utc_now


@dataclass(frozen=True)
class RateLimitRule:
    """Defines maximum allowed requests over a sliding time window."""

    max_requests: int
    window_seconds: int


class DatabaseRateLimiter:
    """Serialize a bounded window per hashed client/scope across worker processes."""

    def __init__(self, repo):
        self.repo = repo

    def check_and_record(self, bucket, client_id, rule, now=None, *, execute=None):
        key = hashlib.sha256(f"{bucket}/{client_id}".encode()).hexdigest()
        with nullcontext(execute) if execute else self.repo.transaction() as run:
            if bucket == "workspace-model":
                paused = run(
                    "SELECT resume_at FROM provider_pauses WHERE workspace_id=?", (client_id,)
                ).fetchone()
                if paused:
                    remaining = (
                        datetime.fromisoformat(paused["resume_at"]) - utc_now()
                    ).total_seconds()
                    if remaining > 0:
                        return False, math.ceil(remaining)
            # Lock and read the window in one statement, even if an expiry sweep
            # removes the previous row just before the insert.
            clock = ",EXTRACT(EPOCH FROM clock_timestamp()) AS ts" if self.repo.postgres else ""
            row = run(
                """INSERT INTO rate_windows(bucket,hits,expires) VALUES (?, '[]', 0)
                       ON CONFLICT(bucket) DO UPDATE SET bucket=excluded.bucket
                       RETURNING hits"""
                + clock,
                (key,),
            ).fetchone()
            if now is None:
                now = float(row["ts"]) if self.repo.postgres else time.time()
            hits = [t for t in json.loads(row["hits"]) if t > now - rule.window_seconds]
            if len(hits) >= rule.max_requests:
                return False, max(1, math.ceil(hits[0] + rule.window_seconds - now))
            hits.append(now)
            run(
                "UPDATE rate_windows SET hits=?, expires=? WHERE bucket=?",
                (json.dumps(hits), now + rule.window_seconds, key),
            )
            if secrets.randbelow(256) == 0:
                # Bound cleanup work and skip buckets being charged on other replicas.
                lock = " FOR UPDATE SKIP LOCKED" if self.repo.postgres else ""
                run(
                    """DELETE FROM rate_windows WHERE expires < ? AND bucket IN
                       (SELECT bucket FROM rate_windows WHERE expires < ?
                        ORDER BY expires LIMIT 512"""
                    + lock
                    + ")",
                    (now, now),
                )
            return True, 0


def extract_client_ip(request: Request) -> str:
    """Return direct client host IP without trusting spoofable forwarding headers."""
    if request.client and request.client.host:
        return str(request.client.host).strip() or "unknown"
    return "unknown"
