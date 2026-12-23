"""Database-backed sliding-window rate limiter."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import math
import secrets
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache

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


@lru_cache(maxsize=16)
def proxy_networks(cidrs: str):
    return tuple(ipaddress.ip_network(net.strip()) for net in cidrs.split(",") if net.strip())


def _address(value: str):
    if "%" in value:  # Zone identifiers are local to an interface.
        return None
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def extract_client_ip(request: Request) -> str:
    """Resolve one canonical address, starting at the trusted end of the chain."""
    settings = request.app.state.settings
    networks = proxy_networks(settings.trusted_proxy_cidrs)
    peer = _address(request.client.host) if request.client else None
    request.state.proxy_trusted = bool(peer and any(peer in net for net in networks))
    request.state.proxy_hops = 0
    if not request.state.proxy_trusted:
        return str(peer) if peer else "unknown"

    if settings.trust_edge_ip_headers:
        for name in ("cf-connecting-ip", "true-client-ip"):
            values = request.headers.getlist(name)
            if len(values) == 1 and (address := _address(values[0])) is not None:
                request.state.proxy_hops = 1
                return str(address)

    candidate = peer
    for field in reversed(request.headers.getlist("x-forwarded-for")):
        for value in reversed(field.split(",")):
            address = _address(value)
            if address is None:
                continue
            request.state.proxy_hops += 1
            candidate = address
            if not any(address in net for net in networks):
                return str(address)
    return str(candidate)


_log_key = secrets.token_bytes(32)


def log_denial(request: Request, scope: str) -> None:
    # Correlate denials within this process without a reusable fingerprint.
    address = extract_client_ip(request)
    logging.getLogger(__name__).warning(json.dumps({
        "event": "rate_limited",
        "scope": scope,
        "ip_hash": hashlib.blake2s(address.encode(), key=_log_key, digest_size=8).hexdigest(),
        "proxy_trusted": request.state.proxy_trusted,
        "proxy_hops": request.state.proxy_hops,
    }))
