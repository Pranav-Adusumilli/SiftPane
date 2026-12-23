"""Idempotent Public Live Sandbox auto-seeder for first-boot demo workspaces."""

from __future__ import annotations

import logging

from app.context import ContextEnricher
from app.db import EventRepository, SQLiteEventRepository
from app.events_bus import EventBroadcaster
from app.notifier import ActionNotifier
from app.rag import KnowledgeBaseIndex
from app.triage import DeterministicFallbackProvider, Triager
from app.models import IntakeEventRequest
from app.pipeline import TriagePipeline

logger = logging.getLogger("triagepulse.sandbox")

_SANDBOX_SAMPLE_INQUIRIES: tuple[IntakeEventRequest, ...] = (
    IntakeEventRequest(
        source="embed_widget",
        external_id="sandbox_lead_01",
        sender_name="Elena Rostova",
        sender_email="elena@northstar.invalid",
        subject="Help welcoming new customers",
        body=(
            "Hi, can you build a form to collect documents and email each new customer a welcome guide? "
            "Our budget is $30,000 and we hope to launch in 5 weeks. When can we talk?"
        ),
        metadata={"sandbox_demo": True},
    ),
    IntakeEventRequest(
        source="github_issue",
        external_id="sandbox:northstar/checkout-api#412",
        sender_name="Jordan Park",
        sender_email=None,
        subject="Checkout is down for customers in Europe",
        body=(
            "Since 08:30 UTC, our checkout returns an HTTP 500 error on every order in Europe. "
            "This is a production outage. Please help us restore service urgently."
        ),
        metadata={"sandbox_demo": True, "severity": "p0"},
    ),
    IntakeEventRequest(
        source="inbound_email",
        external_id="sandbox_support_03",
        sender_name="Liam Chen",
        sender_email="liam@harbor.invalid",
        subject="Before our first call",
        body=(
            "Hello! How do we get started? Could you sign a mutual NDA before we share "
            "our plans with your team next month?"
        ),
        metadata={"sandbox_demo": True},
    ),
    IntakeEventRequest(
        source="website_form",
        external_id="sandbox_spam_04",
        sender_name="SEO Boost Pro",
        sender_email="deals@rankfast.invalid",
        subject="Guaranteed #1 Google Ranking + 400% Crypto ROI!",
        body=(
            "Buy 50,000 guaranteed high-DA backlinks overnight and join our automated crypto "
            "trading signals bot! Click https://spam.invalid/1 https://spam.invalid/2 "
            "https://spam.invalid/3 unsubscribe."
        ),
        metadata={"sandbox_demo": True},
    ),
)


CURATED_SANDBOX_EXTERNAL_IDS: frozenset[str] = frozenset(
    item.external_id for item in _SANDBOX_SAMPLE_INQUIRIES if item.external_id
)


class PublicDemo:
    """Anonymous reads use only built-in examples, even when an admin edits the host inbox."""

    def __init__(self, seed: bool):
        self.repo = SQLiteEventRepository(":memory:")
        self.kb = KnowledgeBaseIndex(repo=self.repo)
        self.stream = EventBroadcaster()
        self.pipeline = TriagePipeline(
            repo=self.repo, triager=Triager(DeterministicFallbackProvider()),
            notifier=ActionNotifier(), context_enricher=ContextEnricher(self.repo, self.kb),
        )
        if seed:
            # Never import host files, mail, sender history or credentials into a demo.
            self.kb.create_doc("getting_started.md", (
                "# Getting started\n\nWe start with a 20-minute discovery call to discuss the "
                "project, budget and timeline. We send a proposal within two business days."
            ))
            self.kb.create_doc("working_together.md", (
                "# Working together\n\nWe can sign a mutual NDA before discussing sensitive "
                "project details. Ask the client to send their agreement for review."
            ))
            seed_sandbox_if_empty(self.pipeline, self.repo)

    def close(self):
        self.stream.shutdown()
        self.pipeline.close()
        self.repo.close()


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


def reset_default_sandbox(pipeline: TriagePipeline, repo: EventRepository) -> dict[str, int]:
    """
    Prune non-curated events from 'default' and ensure all curated sandbox seed items exist.

    Never touches private ws_* workspaces. Returns pruned, seeded, and total_events counts.
    """
    pruned = repo.prune_non_seed_events("default", set(CURATED_SANDBOX_EXTERNAL_IDS))
    existing_items, _ = repo.list_events(limit=50, workspace_id="default", include_processing=True)
    existing_ext_ids = {item.external_id for item in existing_items if item.external_id}

    seeded = 0
    for sample in _SANDBOX_SAMPLE_INQUIRIES:
        if sample.external_id and sample.external_id in existing_ext_ids:
            continue
        try:
            res = pipeline.ingest_event(sample, async_mode=False, workspace_id="default")
            if res.outcome in {"triaged", "queued"}:
                seeded += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Sandbox reset failed seeding %s: %s", sample.external_id, exc)

    _, total_after = repo.list_events(limit=1, workspace_id="default", include_processing=True)
    if pruned or seeded:
        logger.info(
            "Sandbox reset reconciled default workspace (pruned=%d, seeded=%d, total=%d).",
            pruned,
            seeded,
            total_after,
        )
    return {"pruned": pruned, "seeded": seeded, "total_events": total_after}
