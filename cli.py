"""Runnable CLI for seeding, idempotency verification, DLQ management, retries, and metrics."""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator

import httpx

from app.config import Settings
from app.context import ContextEnricher
from app.db import SQLiteEventRepository, create_repository
from app.evals import EvalRunner, format_eval_markdown, format_eval_table
from app.executors import ActionDispatcher
from app.gmail_poller import GmailImapPoller, GmailSyncError
from app.models import IntakeEventRequest, RetryFailedRequest
from app.notifier import ActionNotifier
from app.pipeline import TriagePipeline
from app.rag import KnowledgeBaseIndex
from app.triage import LLMProvider, Triager, build_llm_provider

SAMPLE_EVENTS: list[dict[str, object]] = [
    {
        "source": "website_form",
        "external_id": "demo_lead_001",
        "sender_name": "Elena Rostova",
        "sender_email": "elena@northstar.io",
        "subject": "AI Lead Triage & CRM Sync Pipeline MVP",
        "body": (
            "Hi team, we want to build an automated lead qualification and CRM sync pipeline "
            "using Python and FastAPI. Our target budget is $25,000 - $35,000 and we need an MVP "
            "launched within 6 weeks. Let's schedule a technical discovery call."
        ),
        "metadata": {"utm_source": "linkedin", "company_size": "45"},
    },
    {
        "source": "support_portal",
        "external_id": "demo_bug_002",
        "sender_name": "Marcus Vance",
        "sender_email": "marcus@finscale.io",
        "subject": "URGENT: Production webhook deliveries failing with HTTP 500",
        "body": (
            "Production outage alert: our checkout webhook endpoint has been returning HTTP 500 "
            "errors and timeouts since 08:40 UTC. All EU customer events are blocked—please "
            "investigate ASAP."
        ),
        "metadata": {"severity": "P0", "region": "eu-west-1"},
    },
    {
        "source": "email",
        "external_id": "demo_partner_003",
        "sender_name": "Sophia Alverez",
        "sender_email": "sophia@cloudsync.dev",
        "subject": "Q2 Integration & Co-Marketing Partnership",
        "body": (
            "Hello! I head strategic partnerships at CloudSync. We'd love to explore an API "
            "integration partner listing and co-marketing webinar in Q2."
        ),
        "metadata": {"channel": "inbound_bd"},
    },
    {
        "source": "website_form",
        "external_id": "demo_spam_004",
        "sender_name": "SEO Rocket",
        "sender_email": "deals@backlink-blast.invalid",
        "subject": "Rank #1 on Google with 50k guaranteed backlinks",
        "body": (
            "I noticed your website is not ranking on Google! Buy 50,000 guaranteed backlinks "
            "and join our crypto signals trading bot for 500% ROI today! "
            "https://example.invalid/1 https://example.invalid/2 https://example.invalid/3 "
            "Click unsubscribe here."
        ),
        "metadata": {"ip_reputation": "low"},
    },
    {
        "source": "email",
        "external_id": "demo_other_005",
        "sender_name": "Jordan Patel",
        "sender_email": "jordan@techpress.org",
        "subject": "Architecture interview & media kit request",
        "body": (
            "Hi there, we're profiling resilient event-driven Python pipelines in next month's "
            "engineering digest. Do you have an updated architecture summary or press contact?"
        ),
        "metadata": {"publication": "TechPress"},
    },
]


class _BrokenMockProvider(LLMProvider):
    """Used by `simulate-failure` to inject a realistic schema/JSON failure."""

    @property
    def provider_name(self) -> str:
        return "simulated_malformed_llm"

    def complete_json(self, system_prompt: str, user_prompt: str) -> str:
        del system_prompt, user_prompt
        return '{"intent": "invalid_intent", "confidence": 4.2, "summary": "broken output"}'


@contextmanager
def _local_pipeline(db_path: str | None) -> Iterator[TriagePipeline]:
    settings = Settings.from_env()
    resolved_db = db_path or settings.database_path
    repo = create_repository(resolved_db)
    try:
        kb_index: KnowledgeBaseIndex | None = None
        if isinstance(repo, SQLiteEventRepository):
            kb_index = KnowledgeBaseIndex(kb_dir=settings.knowledge_base_dir, repo=repo)
            kb_index.ensure_indexed()
        enricher = ContextEnricher(
            repo=repo,
            kb_index=kb_index,
            rag_top_k=settings.rag_top_k,
            feedback_top_k=settings.feedback_top_k,
        )
        triager = Triager(build_llm_provider(settings))
        notifier = ActionNotifier.from_settings(settings)
        dispatcher = ActionDispatcher.from_settings(repo, settings)
        pipeline = TriagePipeline(
            repo=repo,
            triager=triager,
            notifier=notifier,
            max_attempts=settings.max_retry_attempts,
            context_enricher=enricher,
            action_dispatcher=dispatcher,
        )
        try:
            yield pipeline
        finally:
            pipeline.close()
    finally:
        repo.close()


def _send_intake(
    payload: dict[str, object],
    api_url: str | None,
    pipeline: TriagePipeline | None,
    force_reprocess: bool = False,
    sync_mode: bool = True,
) -> dict[str, object]:
    if api_url:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                f"{api_url.rstrip('/')}/webhooks/intake",
                params={
                    "force_reprocess": str(force_reprocess).lower(),
                    "sync": str(sync_mode).lower(),
                },
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()
    assert pipeline is not None
    result = pipeline.ingest_event(
        IntakeEventRequest.model_validate(payload),
        force_reprocess=force_reprocess,
        async_mode=not sync_mode,
    )
    return result.model_dump()


def cmd_seed(args: argparse.Namespace) -> int:
    def _run(pipeline: TriagePipeline | None) -> None:
        print("Seeding sample & edge-case inquiry events...")
        for raw in SAMPLE_EVENTS:
            res = _send_intake(raw, args.api_url, pipeline, sync_mode=not args.async_intake)
            ev = res["event"]
            print(
                f"  - [{res['outcome']}] status={res['status']} "
                f"intent={ev.get('intent')} priority={ev.get('priority')} "
                f"id={res['event_id'][:12]}..."
            )

        if args.include_duplicate:
            dup_payload = dict(SAMPLE_EVENTS[0])
            dup_payload["body"] = f"  {SAMPLE_EVENTS[0]['body']} \r\n "
            res = _send_intake(
                dup_payload,
                args.api_url,
                pipeline,
                sync_mode=not args.async_intake,
            )
            print(
                f"  - [{res['outcome']}] whitespace-variant duplicate skipped "
                f"(duplicate_count={res['event']['duplicate_count']})"
            )

    if args.api_url:
        _run(None)
    else:
        with _local_pipeline(args.db) as pipeline:
            _run(pipeline)
    return 0


def cmd_test_idempotency(args: argparse.Namespace) -> int:
    probe = {
        "source": "cli_idempotency_probe",
        "external_id": "idem_check_001",
        "sender_name": "Ada Lovelace",
        "sender_email": "ada@analyticalengine.org",
        "subject": "Idempotency verification project",
        "body": "Looking to automate intake webhooks with budget $12,000 in 4 weeks.",
        "metadata": {"probe": True},
    }
    variant = dict(probe)
    variant["body"] = "  Looking to automate   intake webhooks\r\nwith budget $12,000 in 4 weeks.  "

    def _run(pipeline: TriagePipeline | None) -> int:
        first = _send_intake(probe, args.api_url, pipeline, sync_mode=True)
        second = _send_intake(probe, args.api_url, pipeline, sync_mode=True)
        third = _send_intake(variant, args.api_url, pipeline, sync_mode=True)

        print("Idempotency test results:")
        print(f"  1st delivery : outcome={first['outcome']} status={first['status']} id={first['event_id'][:16]}...")
        print(
            f"  2nd (exact)  : outcome={second['outcome']} duplicate={second['duplicate']} "
            f"dup_count={second['event']['duplicate_count']}"
        )
        print(
            f"  3rd (norm'd) : outcome={third['outcome']} duplicate={third['duplicate']} "
            f"dup_count={third['event']['duplicate_count']}"
        )
        if second["outcome"] != "duplicate_skipped" or third["outcome"] != "duplicate_skipped":
            print("ERROR: Expected duplicate deliveries to return 'duplicate_skipped'", file=sys.stderr)
            return 1
        print("PASS: Exact and whitespace-normalized duplicates skipped cleanly.")
        return 0

    if args.api_url:
        return _run(None)
    with _local_pipeline(args.db) as pipeline:
        return _run(pipeline)


def cmd_simulate_failure(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    repo = create_repository(args.db or settings.database_path)
    try:
        broken_pipeline = TriagePipeline(
            repo=repo,
            triager=Triager(_BrokenMockProvider()),
            notifier=ActionNotifier.from_settings(settings),
        )
        payload = IntakeEventRequest(
            source="cli_failure_sim",
            external_id="sim_fail_001",
            sender_name="Devon Brooks",
            sender_email="devon@acme.co",
            subject="Custom ERP integration project ($18k)",
            body="We need help building a FastAPI ERP sync service within 5 weeks, budget $18k.",
        )
        res = broken_pipeline.ingest_event(payload, force_reprocess=True, async_mode=False)
        print(
            f"Simulated failure recorded: id={res.event_id} status={res.status} "
            f"error={res.event.error_msg}"
        )
    finally:
        repo.close()
    return 0


def cmd_retry_failed(args: argparse.Namespace) -> int:
    req = RetryFailedRequest(
        force_reprocess=args.force,
        include_reviewed=args.include_reviewed,
        limit=args.limit,
    )
    if args.api_url:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(
                f"{args.api_url.rstrip('/')}/retry-failed",
                json=req.model_dump(),
            )
            resp.raise_for_status()
            data = resp.json()
    else:
        with _local_pipeline(args.db) as pipeline:
            data = pipeline.retry_failed(req).model_dump()

    print(
        f"Retry summary: retried={data['retried_count']} "
        f"succeeded={data['succeeded_count']} failed={data['failed_count']} "
        f"skipped={data['skipped_count']}"
    )
    for item in data["results"]:
        print(
            f"  - {item['event_id'][:14]}... -> {item['outcome']} "
            f"(status={item['status']}, latency={item.get('latency_ms')} ms)"
        )
    return 0


def cmd_dlq_list(args: argparse.Namespace) -> int:
    if args.api_url:
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(
                f"{args.api_url.rstrip('/')}/dlq",
                params={"limit": args.limit, "offset": args.offset},
            )
            resp.raise_for_status()
            data = resp.json()
    else:
        with _local_pipeline(args.db) as pipeline:
            data = pipeline.list_dlq(limit=args.limit, offset=args.offset).model_dump()

    items = data.get("items", [])
    print(f"Dead-Letter Queue ({data.get('total', len(items))} total):")
    if not items:
        print("  (empty)")
        return 0
    for ev in items:
        print(
            f"  - {ev['event_id']} | attempts={ev['attempt_count']}/{ev['max_attempts']} | "
            f"reason={ev.get('dlq_reason')} | last_error={ev.get('error_msg')}"
        )
    return 0


def cmd_dlq_requeue(args: argparse.Namespace) -> int:
    if not args.all and not args.event_id:
        print("ERROR: Specify either --event-id <ID> or --all", file=sys.stderr)
        return 2

    if args.api_url:
        with httpx.Client(timeout=15.0) as client:
            if args.all:
                resp = client.post(f"{args.api_url.rstrip('/')}/dlq/requeue-all")
                resp.raise_for_status()
                data = resp.json()
                print(f"Requeued {data['requeued_count']} DLQ event(s).")
            else:
                resp = client.post(f"{args.api_url.rstrip('/')}/dlq/{args.event_id}/requeue")
                resp.raise_for_status()
                data = resp.json()
                print(f"Requeued event {data['event_id']} -> status={data['status']}")
        return 0

    with _local_pipeline(args.db) as pipeline:
        if args.all:
            res = pipeline.requeue_all_dlq(actor="cli")
            print(f"Requeued {res.requeued_count} DLQ event(s).")
        else:
            res = pipeline.requeue_dlq_event(args.event_id, actor="cli")
            print(f"Requeued event {res.event_id} -> status={res.status}")
    return 0


def cmd_kb_reindex(args: argparse.Namespace) -> int:
    if args.api_url:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(f"{args.api_url.rstrip('/')}/knowledge-base/reindex")
            resp.raise_for_status()
            data = resp.json()
    else:
        settings = Settings.from_env()
        repo = create_repository(args.db or settings.database_path)
        try:
            assert isinstance(repo, SQLiteEventRepository)
            kb = KnowledgeBaseIndex(kb_dir=settings.knowledge_base_dir, repo=repo)
            data = kb.reindex().model_dump()
        finally:
            repo.close()

    print(
        f"KB reindex complete: total_chunks={data['total_chunks']} "
        f"(+{data['added']} added, ~{data['updated']} updated, -{data['removed']} removed, "
        f"={data['unchanged']} unchanged)"
    )
    print(f"Source files: {', '.join(data['source_files']) or '(none)'}")
    return 0


def cmd_feedback_list(args: argparse.Namespace) -> int:
    if args.api_url:
        with httpx.Client(timeout=10.0) as client:
            params: dict[str, object] = {"limit": args.limit, "offset": args.offset}
            if args.type:
                params["feedback_type"] = args.type
            resp = client.get(f"{args.api_url.rstrip('/')}/feedback-examples", params=params)
            resp.raise_for_status()
            data = resp.json()
    else:
        with _local_pipeline(args.db) as pipeline:
            data = pipeline.list_feedback_examples(
                feedback_type=args.type,
                limit=args.limit,
                offset=args.offset,
            ).model_dump()

    items = data.get("items", [])
    print(f"Feedback Examples ({data.get('total', len(items))} total):")
    if not items:
        print("  (none yet)")
        return 0
    for f in items:
        print(
            f"  - #{f['id']} [{f['feedback_type']}] intent={f.get('intent')} "
            f"reviewer={f['reviewer']} notes={f.get('review_notes')}"
        )
    return 0


def cmd_metrics(args: argparse.Namespace) -> int:
    if args.api_url:
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(f"{args.api_url.rstrip('/')}/metrics")
            resp.raise_for_status()
            m = resp.json()
    else:
        with _local_pipeline(args.db) as pipeline:
            m = pipeline.get_metrics().model_dump()

    if args.json:
        print(json.dumps(m, indent=2))
        return 0

    w = m.get("worker_status", {})
    print("=== SiftPane Observability & Cost Metrics ===")
    print(f"Active Triage Provider : {m['active_triage_provider']}")
    print(f"Worker Status          : {w.get('status', 'unknown')} (concurrency={w.get('concurrency', 0)})")
    print(f"Unique Events          : {m['total_events']}")
    print(f"Total Deliveries       : {m['total_deliveries_received']}")
    print(f"Queue Depth / Active   : {m['queue_depth']} queued / {m['processing_count']} processing")
    print(f"Dead-Letter Queue      : {m['dlq_count']}")
    print(f"Duplicates Skipped     : {m['duplicate_skip_count']}")
    print(f"Needs Approval Queue   : {m['approval_queue_count']}")
    print(f"Failure Count / Rate   : {m['failure_count']} ({m['failure_rate'] * 100:.2f}%)")
    print(f"Avg / P95 Latency      : {m['avg_latency_ms']} ms / {m['p95_latency_ms']} ms")
    print(f"Total Tokens           : {m['total_tokens']}")
    print(f"Estimated Cost (USD)   : ${m['total_cost_usd']:.6f} (avg ${m['avg_cost_per_event_usd']:.6f}/event)")
    print(f"KB Chunks Indexed      : {m.get('kb_chunk_count', 0)}")
    print(f"Feedback Examples      : {m.get('feedback_examples_count', 0)}")
    print(f"Repeat Sender Events   : {m.get('repeat_sender_events_count', 0)}")
    print("By Status:")
    for k, v in m["by_status"].items():
        print(f"  {k:<16} {v}")
    print("By Intent:")
    for k, v in m["by_intent"].items():
        print(f"  {k:<16} {v}")
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    if args.provider:
        settings = replace(settings, llm_provider=args.provider)

    provider = build_llm_provider(settings)
    runner = EvalRunner(provider=provider, settings=settings)
    report = runner.run()

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        stream = sys.stderr if args.format == "json" else sys.stdout
        print(f"Saved evaluation report to {out_path}", file=stream)

    if args.format == "json":
        print(report.model_dump_json(indent=2))
    elif args.format == "markdown":
        print(format_eval_markdown(report))
    else:
        print(format_eval_table(report))
    return 0


def cmd_gmail_sync(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    if args.api_url:
        headers: dict[str, str] = {}
        if settings.admin_api_key:
            headers["X-API-Key"] = settings.admin_api_key
        params: dict[str, str] = {"sync": str(bool(args.sync)).lower()}
        if args.limit is not None:
            params["limit"] = str(args.limit)
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(
                f"{args.api_url.rstrip('/')}/connectors/gmail/sync",
                params=params,
                headers=headers,
            )
            if resp.status_code >= 400:
                print(f"Gmail sync failed ({resp.status_code}): {resp.text}", file=sys.stderr)
                return 1
            data = resp.json()
    else:
        with _local_pipeline(args.db) as pipeline:
            poller = GmailImapPoller.from_settings(pipeline=pipeline, settings=settings)
            try:
                summary = poller.sync_once(
                    limit=args.limit,
                    async_mode=False if args.sync else None,
                )
            except GmailSyncError as exc:
                print(f"Gmail sync error: {exc}", file=sys.stderr)
                return 1
            data = summary.model_dump()

    print("=== Gmail IMAP Sync Summary ===")
    print(f"Fetched            : {data['fetched']}")
    print(f"Queued / Triaged   : {data['queued_or_triaged']}")
    print(f"Duplicates Skipped : {data['duplicate_skipped']}")
    print(f"Failed             : {data['failed']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli.py",
        description="SiftPane CLI for seeding, idempotency verification, DLQ, retries, and metrics.",
    )
    parser.add_argument("--db", default=None, help="Override SQLite database path")
    parser.add_argument(
        "--api-url",
        default=None,
        help="Optional running FastAPI server base URL (e.g. http://127.0.0.1:8000)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser("seed", help="Seed sample inquiries and edge cases")
    p_seed.add_argument(
        "--include-duplicate",
        action="store_true",
        help="Also send a whitespace-normalized duplicate to test deduplication",
    )
    p_seed.add_argument(
        "--async-intake",
        action="store_true",
        help="Enqueue via async outbox (status=queued) instead of synchronous triage",
    )
    p_seed.set_defaults(func=cmd_seed)

    p_idem = sub.add_parser("test-idempotency", help="Verify SHA-256 deduplication behavior")
    p_idem.set_defaults(func=cmd_test_idempotency)

    p_fail = sub.add_parser(
        "simulate-failure",
        help="Record a failed schema-validation event for testing retry-failed",
    )
    p_fail.set_defaults(func=cmd_simulate_failure)

    p_retry = sub.add_parser("retry-failed", help="Re-run failed events safely")
    p_retry.add_argument("--force", action="store_true", help="Pass force_reprocess=true")
    p_retry.add_argument(
        "--include-reviewed",
        action="store_true",
        help="With --force, replay all events including reviewed ones",
    )
    p_retry.add_argument("--limit", type=int, default=100, help="Max events to retry")
    p_retry.set_defaults(func=cmd_retry_failed)

    p_dlq_list = sub.add_parser("dlq-list", help="List dead_letter events")
    p_dlq_list.add_argument("--limit", type=int, default=50, help="Max DLQ items to show")
    p_dlq_list.add_argument("--offset", type=int, default=0, help="Pagination offset")
    p_dlq_list.set_defaults(func=cmd_dlq_list)

    p_dlq_requeue = sub.add_parser("dlq-requeue", help="Requeue dead_letter event(s) back to queued")
    p_dlq_requeue.add_argument("--event-id", default=None, help="Specific dead_letter event_id")
    p_dlq_requeue.add_argument("--all", action="store_true", help="Requeue all dead_letter events")
    p_dlq_requeue.set_defaults(func=cmd_dlq_requeue)

    p_kb_reindex = sub.add_parser("kb-reindex", help="Re-index Markdown files in knowledge_base/")
    p_kb_reindex.set_defaults(func=cmd_kb_reindex)

    p_fb_list = sub.add_parser("feedback-list", help="List captured human feedback examples")
    p_fb_list.add_argument(
        "--type",
        choices=["edited_approval", "rejection"],
        default=None,
        help="Filter by feedback_type",
    )
    p_fb_list.add_argument("--limit", type=int, default=50, help="Max items to show")
    p_fb_list.add_argument("--offset", type=int, default=0, help="Pagination offset")
    p_fb_list.set_defaults(func=cmd_feedback_list)

    p_metrics = sub.add_parser("metrics", help="Print pipeline summary & cost telemetry metrics")
    p_metrics.add_argument("--json", action="store_true", help="Output raw JSON")
    p_metrics.set_defaults(func=cmd_metrics)

    p_eval = sub.add_parser(
        "eval",
        help="Run automated LLM & RAG evaluation harness against evals/golden_dataset.json",
    )
    p_eval.add_argument(
        "--provider",
        choices=["fallback", "gemini", "openai_compatible", "anthropic"],
        default=None,
        help="Override LLM provider for evaluation (defaults to LLM_PROVIDER / fallback)",
    )
    p_eval.add_argument(
        "--format",
        choices=["table", "markdown", "json"],
        default="table",
        help="Output format (default: table)",
    )
    p_eval.add_argument(
        "--output",
        default=None,
        help="Optional path to save full JSON evaluation report (e.g. evals/latest_report.json)",
    )
    p_eval.set_defaults(func=cmd_eval)

    p_gmail = sub.add_parser(
        "gmail-sync",
        help="Pull unread/recent emails from Gmail via read-only IMAP into SiftPane",
    )
    p_gmail.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Max recent messages to fetch per sync (defaults to GMAIL_POLL_LIMIT)",
    )
    p_gmail.add_argument(
        "--sync",
        action="store_true",
        help="Run triage inline instead of queueing asynchronously",
    )
    p_gmail.set_defaults(func=cmd_gmail_sync)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
