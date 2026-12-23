# SiftPane

**Human-in-the-loop AI triage for Gmail, website forms, and GitHub**

[![CI](https://github.com/Pranav-Adusumilli/SiftPane/actions/workflows/ci.yml/badge.svg)](https://github.com/Pranav-Adusumilli/SiftPane/actions/workflows/ci.yml)
![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)
![Database](https://img.shields.io/badge/Storage-Neon%20Postgres%20%7C%20SQLite%20WAL-336791)

- **Live Landing Page:** https://siftpane.onrender.com
- **Live Public Sandbox:** https://siftpane.onrender.com/app *(read-only demo workspace)*
- **Create Private Workspace:** https://siftpane.onrender.com/app?action=create-workspace
- **Health Endpoint:** https://siftpane.onrender.com/health

> **Free-Tier Wake Note:** The public instance runs on Render Free + Neon Free and sleeps after periods of inactivity, so the first request after idle may take extra time to wake up.

---

## Why SiftPane?

SiftPane turns noisy incoming customer emails, embedded contact-form submissions, and GitHub issues into grounded, human-approved replies—without sacrificing determinism, tenant isolation, or cost control:

- Website forms, read-only Gmail IMAP, GitHub webhooks and normalized email messages feed a workspace inbox.
- Reviewers can check retrieved evidence, edit drafts, select actions, assign work and restore spam.
- Approvals record the human decision and any pending actions in one transaction. The delivery worker records the outcome for each action.

## Architecture overview

```text
Intake -> workspace queue -> triage worker -> versioned draft
                                                |
          action ledger + delivery jobs <- human review
                    |
         provider receipt or manual check
```

The API and workers use the same database. SQLite is suitable for local operation. For replicas, use a shared PostgreSQL database and the same encryption key. [Operations and API contracts](OPERATIONS.md) covers capacity, retry behavior, reviewer access, rollout and known limits.

## Security & Hardening Controls

| Control | Implementation Details |
| :--- | :--- |
| **Read-Only Public Sandbox (`PUBLIC_SANDBOX_READONLY`)** | When `true` alongside `ADMIN_API_KEY`, unauthenticated `GET`/`HEAD`/`OPTIONS` calls on `'default'` work cleanly for `/app` visitors while mutations (`POST`/`PUT`/`PATCH`/`DELETE`) return `403`. All non-default tenant headers still return `401` without a valid key. |
| **Self-Serve Signup (`PUBLIC_WORKSPACE_SIGNUP`)** | When `true`, visitors can call `POST /workspaces` (rate-limited at `5/hr` per IP) to receive an isolated `ws_*` tenant and one-time `sp_live_*` key. When `false`, `POST /workspaces` requires `ADMIN_API_KEY`. |
| **Tenant Isolation & Key Hashing** | `workspaces.api_key_hash` stores `SHA-256` hashes (plaintext `sp_live_*` keys are shown once at creation). All queries filter strictly by `workspace_id`; cross-workspace attempts return `403`/`404`. |
| **Encrypted BYOK Secrets (`ENCRYPTION_KEY`)** | Tenant LLM credentials (`SecretCipher` using `cryptography.fernet.Fernet`) are encrypted at rest before storage in `workspaces.encrypted_llm_config`; API responses return masked tails only. |
| **Strict CSP & Security Headers** | `/` and `/app` enforce `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, and `X-Frame-Options: DENY` (`SAMEORIGIN` for `/widget/demo`). |
| **SSRF Protection** | `_validate_runtime_base_url` blocks credentials in URLs, non-HTTP(S) schemes, internal/metadata hostnames (`localhost`, `.local`, `.internal`, `metadata.google.internal`), and private/loopback/link-local/reserved IPs (including `169.254.169.254`) except explicit local Ollama on `http://localhost:11434`. Webhook notifier URLs enforce equivalent SSRF validation. |
| **Prompt-Injection Isolation & HITL Lock** | Untrusted inputs are delimiter-escaped (`</untrusted_inquiry>`) inside XML boundaries (`<knowledge_base_context>`, `<sender_history>`, `<human_feedback_examples>`, `<untrusted_inquiry>`). Post-validation forces `requires_human_approval=True` for non-spam intents and normalizes `spam` to `priority="low"`. |
| **Scoped CORS & GitHub HMAC** | Wildcard CORS (`*`) is scoped strictly to `/webhooks/intake`, `/w/{workspace_id}/intake`, and `/widget.js`. `POST /webhooks/github` verifies `X-Hub-Signature-256` when `GITHUB_WEBHOOK_SECRET` is configured. |
| **Shared limits** | Database-backed sliding windows cover intake, signup, expensive operations, model requests and outbound actions. |

---

## Verification

Run the local suite and golden evaluation below. The report separates completed cases from cases matching the expected intent, priority, approval rule and applicable document retrieval. The built-in evaluation uses a fixed dataset. It does not establish accuracy for new customers or confirm any live connection.

`scripts/prod_audit.py` creates workspaces and documents, submits inquiries and approves a draft. Use only with a disposable target, test credentials and simulated actions.

## Quickstart (Local Zero-Config SQLite) & CLI Usage

### 1. Run Locally in Seconds (No External Keys Needed)
```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```
- **Landing Page:** `http://127.0.0.1:8000/`
- **Multi-Tenant Inbox Dashboard:** `http://127.0.0.1:8000/app`
- **Embeddable Widget Demo:** `http://127.0.0.1:8000/widget/demo`

*(Optional)* To connect a local Ollama model (`qwen3:4b`) instead of `deterministic_fallback`, copy `.env.example` to `.env` and set `LLM_PROVIDER=openai_compatible`, `LLM_BASE_URL=http://localhost:11434/v1`, `LLM_API_KEY=ollama`, `LLM_MODEL=qwen3:4b`, and `LLM_TIMEOUT_SECONDS=45`.

### 2. CLI Commands (`cli.py`)
```bash
python cli.py seed [--include-duplicate] [--async-intake]
python cli.py test-idempotency
python cli.py simulate-failure
python cli.py retry-failed [--force] [--include-reviewed] [--limit 100]
python cli.py dlq-list [--limit 50] [--offset 0]
python cli.py dlq-requeue [--event-id ID | --all]
python cli.py kb-reindex
python cli.py feedback-list [--type edited_approval|rejection] [--limit 50] [--offset 0]
python cli.py metrics [--json]
python cli.py gmail-sync [--limit 10] [--sync]
python cli.py eval [--provider fallback|gemini|openai_compatible|anthropic] [--format table|markdown|json] [--output PATH]
```

### 3. Tests
```bash
pytest -v
python cli.py eval --provider fallback --format table
```

---

## Deploying the service

Use the [Dockerfile](Dockerfile) with PostgreSQL and set `APP_ENV=production`, `DATABASE_URL`, `ADMIN_API_KEY` and a persistent `ENCRYPTION_KEY`. The [Render blueprint](render.yaml) is configured as a public demo with simulated outbound actions. Use a separate database for real customer traffic. Follow the [rollout checklist](OPERATIONS.md#rollout) before enabling live delivery.

### Key Environment Variables

| Variable | Default (`config.py` / `render.yaml`) | Purpose |
| :--- | :--- | :--- |
| `APP_NAME` / `APP_ENV` | `SiftPane` / `development` (`production` on Render) | App title and runtime environment label |
| `DATABASE_PATH` | SQLite local path (unset `DATABASE_URL`) | Local zero-config SQLite WAL + FTS5 path |
| `DATABASE_URL` / `DATABASE_URL_UNPOOLED` | `""` (`sync: false` on Render) | Neon Postgres DSN (`ConnectionPool`, `prepare_threshold=None`) |
| `SANDBOX_AUTOSEED` | `false` (`"true"` in `render.yaml`) | Loads examples into the isolated public demo. When public mode is off, seeds an empty default workspace instead. Startup preserves existing messages. |
| `PUBLIC_SANDBOX_READONLY` | `false` (`"true"` in `render.yaml`) | Shows anonymous visitors a separate in-memory demo. They cannot see stored inquiries or submit messages to the default workspace. Use a private workspace to test. |
| `PUBLIC_WORKSPACE_SIGNUP` | `false` (`"true"` in `render.yaml`) | Allows rate-limited public `POST /workspaces` signup even with `ADMIN_API_KEY` |
| `ADMIN_API_KEY` / `WEBHOOK_SECRET` | `""` (`ADMIN_API_KEY` prompted on Render) | Protects host admin/sandbox mutations and optional intake HMAC verification |
| `ENCRYPTION_KEY` | `""` (`sync: false` on Render) | 32-byte URL-safe base64 Fernet key for encrypting BYOK LLM keys |
| `ASYNC_INTAKE_ENABLED` | `true` (`"true"` in `render.yaml`) | Queue incoming inquiries via `202 Accepted` for `TriageWorker` (`?sync=true` overrides) |
| `WORKER_CONCURRENCY` / `WORKSPACE_CONCURRENCY` | 2 / 2 (2 / 1 in the blueprint) | Triage tasks per process and concurrent leased jobs per workspace across processes |
| `WORKER_POLL_INTERVAL_MS` / `WORKER_IDLE_POLL_SECONDS` | 250 / 30 | Immediate local wakeups and a shared queue check that backs off to 30 seconds when idle. Set the second value to 0 to use the millisecond interval |
| `JOB_LEASE_SECONDS` / `MAX_RETRY_ATTEMPTS` / `BACKOFF_BASE_SECONDS` | `30.0` / `3` / `1.0` | Worker lease timeout, max retries before `dead_letter`, and jittered backoff |
| `LLM_PROVIDER` / `LLM_MODEL` / `LLM_BASE_URL` | `auto` (`fallback` in `render.yaml`) / `gpt-4o-mini` | Active LLM mode (`fallback`, `openai_compatible`, `anthropic`, `gemini`) |
| `LLM_API_KEY` / `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` | `""` | Provider API keys for triage and `/metrics` USD telemetry |
| `KNOWLEDGE_BASE_DIR` / `RAG_TOP_K` / `FEEDBACK_TOP_K` | `knowledge_base` / `3` / `2` | Bundled default seed dir and RAG/feedback retrieval limits |
| `RESEND_API_KEY` / `EMAIL_FROM_ADDRESS` | `""` / `SiftPane <siftpane@siftpane.local>` | Optional Resend HTTPS outbound email dispatch (`ACTIONS_DRY_RUN` in `render.yaml`) |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` | `""` / `587` | Optional SMTP outbound reply fallback |
| `GMAIL_IMAP_*` / `GMAIL_AUTO_SEND_SMTP` / `GMAIL_AUTO_SYNC_INTERVAL_SECONDS` | `imap.gmail.com:993` / `false` / `0` (`45` when Gmail set) | Optional read-only Gmail IMAP sync & explicit SMTP send toggle |
| `GITHUB_WEBHOOK_SECRET` / `GITHUB_TOKEN` / `GITHUB_TARGET_REPO` | `""` | GitHub webhook verification and high-priority bug escalation |
| `RATE_LIMIT_ENABLED` / `RATE_LIMIT_INTAKE_PER_MIN` / `RATE_LIMIT_WORKSPACES_PER_HOUR` | `true` / `30` / `5` | Sliding-window rate-limit controls |

---

## Project Structure & API Overview

```text
.
├── app/
│   ├── adapters.py        # GitHub HMAC + Inbound Email normalization
│   ├── config.py          # Settings loader & LLM cost pricing map
│   ├── context.py         # Pre-triage RAG + sender/domain memory + feedback assembly
│   ├── db.py              # EventRepository interface + SQLite WAL/FTS5 repository
│   ├── db_postgres.py     # Neon Postgres ConnectionPool + tsvector/GIN repository
│   ├── evals.py           # 30-case golden evaluation runner & metric formatters
│   ├── events_bus.py      # Workspace-scoped SSE EventBroadcaster
│   ├── executors.py       # Approval-gated idempotent email & GitHub action executors
│   ├── gmail_poller.py    # Read-only IMAP4_SSL Gmail poller
│   ├── main.py            # FastAPI routes, workspace/admin auth, CSP/CORS, lifespan
│   ├── models.py          # Pydantic v2 request/response/decision contracts
│   ├── notifier.py        # SSRF-safe Slack/Discord/log notifications
│   ├── pipeline.py        # Idempotent triage orchestration & HITL lifecycle transitions
│   ├── rag.py             # DB-backed KnowledgeBaseIndex (kb_docs + kb_chunks)
│   ├── ratelimit.py       # Shared sliding-window rate limiter
│   ├── sandbox.py         # Idempotent first-boot demo seeder
│   ├── security.py        # Fernet cipher, SHA-256 key hashing & secret masking
│   ├── operations.py      # Shared scheduling, inbox queries and migration
│   ├── processing.py      # Versioned lease and triage execution
│   ├── delivery.py        # Transactional action planning and delivery
│   ├── team.py            # Reviewer credentials, queue actions and reconciliation
│   ├── triage.py          # Multi-provider LLM triager + deterministic fallback + XML guardrails
│   ├── worker.py          # Lease-based async worker pool + DLQ + Gmail auto-sync
│   └── ui/                # Landing & 3-pane inbox (landing.html/js, index.html, styles.css, app.js, widget.js, favicon.svg)
├── evals/
│   └── golden_dataset.json
├── knowledge_base/        # Starter Markdown docs seeded into 'default' kb_docs
├── scripts/
│   └── prod_audit.py      # State-changing audit for disposable deployments
├── tests/                 # Automated pytest suite (unit, security, E2E, stress, Sprint 6)
├── .github/workflows/ci.yml
├── cli.py
├── Dockerfile
├── render.yaml
├── requirements.txt
└── .env.example
```

### API Endpoints

| Group | Endpoints |
| :--- | :--- |
| **UI & Static Assets** | `GET /` (landing page), `GET /app` (inbox UI), `GET /ui/app.js`, `GET /ui/review.js`, `GET /ui/styles.css`, `GET /ui/landing.js`, `GET /ui/favicon.svg`, `GET /widget.js`, `GET /widget/demo` |
| **Health & Metrics** | `GET /livez` (DB-free liveness), `GET /health` (DB + worker check), `GET /metrics` |
| **Ingestion & Connectors** | `POST /webhooks/intake` (`OPTIONS` CORS), `POST /w/{workspace_id}/intake` (`OPTIONS` CORS), `POST /w/{workspace_id}/webhooks/github`, `POST /webhooks/github`, `POST /webhooks/email`, `GET /connectors`, `PUT/DELETE /connectors/resend`, `PUT/DELETE /connectors/github`, `POST /connectors/github/test`, `PUT/DELETE /connectors/gmail`, `POST /connectors/gmail/test`, `POST /connectors/gmail/sync` |
| **Workspaces & Settings** | `POST /workspaces`, `GET/POST /team`, `DELETE /team/{name}`, `GET /settings/runtime`, `PUT /settings/runtime`, `POST /settings/runtime/test` |
| **Inbox, SSE & HITL Actions** | `GET /inbox`, `GET /inbox/counts`, `GET /events`, `GET /events/stream`, `GET /events/{event_id}`, `POST /events/{event_id}/approve`, `POST /events/{event_id}/queue`, `POST /events/{event_id}/reconcile`, `POST /events/{event_id}/reject`, `POST /events/{event_id}/replay`, `POST /retry-failed` |
| **DLQ, Knowledge Base, Feedback & Evals** | `GET /dlq`, `POST /dlq/{event_id}/requeue`, `POST /dlq/requeue-all`, `GET /knowledge-base`, `POST /knowledge-base/reindex`, `GET /knowledge-base/docs`, `POST /knowledge-base/docs`, `GET/PUT/DELETE /knowledge-base/docs/{filename}`, `GET /feedback-examples`, `POST /evals/run` |
