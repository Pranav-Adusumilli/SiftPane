"""Idempotent Public Live Sandbox auto-seeder for first-boot demo workspaces."""

from __future__ import annotations

import logging

from app.db import EventRepository
from app.models import IntakeEventRequest
from app.pipeline import TriagePipeline

logger = logging.getLogger("triagepulse.sandbox")

_SANDBOX_SAMPLE_INQUIRIES: tuple[IntakeEventRequest, ...] = (
    IntakeEventRequest(
        source="embed_widget",
        external_id="sandbox_lead_01",
        sender_name="Elena Rostova",
        sender_email="elena@northstarfintech.io",
        subject="Enterprise Customer Onboarding Pipeline ($30k, 5 weeks)",
        body=(
            "Hi team, we want to build an enterprise FastAPI customer onboarding and document "
            "triage portal. Our approved budget is $30,000 and we aim to launch within 5 weeks. "
            "Can you share discovery call availability?"
        ),
        metadata={"sandbox_demo": True},
    ),
    IntakeEventRequest(
        source="github_issue",
        external_id="sandbox:northstar/checkout-api#412",
        sender_name="dev-oncall",
        sender_email=None,
        subject="Production HTTP 500 outage blocking EU webhook deliveries",
        body=(
            "Since 08:30 UTC our production webhook ingestion service returns HTTP 500 "
            "timeouts across all EU customers. Please escalate immediately (P0 blocker)."
        ),
        metadata={"sandbox_demo": True, "severity": "p0"},
    ),
    IntakeEventRequest(
        source="inbound_email",
        external_id="sandbox_support_03",
        sender_name="Liam Chen",
        sender_email="liam@harborhealth.co",
        subject="Mutual NDA & Discovery Call Logistics",
        body=(
            "Hello! Before scheduling our technical architecture review next month, "
            "could you share your standard onboarding process and security posture on Mutual NDAs?"
        ),
        metadata={"sandbox_demo": True},
    ),
    IntakeEventRequest(
        source="website_form",
        external_id="sandbox_spam_04",
        sender_name="SEO Boost Pro",
        sender_email="deals@rankfast-links.biz",
        subject="Guaranteed #1 Google Ranking + 400% Crypto ROI!",
        body=(
            "Buy 50,000 guaranteed high-DA backlinks overnight and join our automated crypto "
            "trading signals bot! Click https://spam.invalid/1 https://spam.invalid/2 "
            "https://spam.invalid/3 unsubscribe."
        ),
        metadata={"sandbox_demo": True},
    ),
)


def seed_sandbox_if_empty(pipeline: TriagePipeline, repo: EventRepository) -> int:
    """
    Populate 4 representative sandbox inquiries into the 'default' workspace once when empty.

    Strictly idempotent: skips cleanly if any event already exists in 'default'.
    """
    _, total = repo.list_events(limit=1, workspace_id="default")
    if total > 0:
        return 0

    seeded = 0
    for sample in _SANDBOX_SAMPLE_INQUIRIES:
        try:
            res = pipeline.ingest_event(sample, async_mode=False, workspace_id="default")
            if res.outcome in {"triaged", "queued"}:
                seeded += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Sandbox autoseed failed on %s: %s", sample.external_id, exc)
    if seeded:
        logger.info("Sandbox autoseed populated %d demo inquiries into default workspace.", seeded)
    return seeded
