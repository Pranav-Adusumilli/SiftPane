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

- **Multi-Channel Ingestion & Outbox Deduplication:** Accept inquiries from per-workspace encrypted connectors—Forms & a 1-line Shadow-DOM embed widget (copyable Widget/HTML/Webhook snippets routing to `/w/{workspace_id}/intake`), read-only Gmail IMAP (`Test Connection`, `Sync Now`, and idle-safe multi-tenant polling via `IMAP4_SSL` with `readonly=True`), inbound email webhooks (Postmark/SendGrid/Mailgun/Resend style payloads with quoted-chain stripping), and per-workspace HMAC-SHA256 GitHub webhooks (`/w/{workspace_id}/webhooks/github` + 1-click signed test issue). Every event is hashed deterministically (`SHA-256` of source, `external_id`, and normalized body) to skip duplicate deliveries cleanly before enqueueing work to the lease-based background `TriageWorker`.
- **Stateless Database-Backed RAG & Memory:** Ground every draft in workspace-scoped Markdown playbooks stored inside the database (`kb_docs` + `kb_chunks`)—indexed with **SQLite FTS5 BM25** locally and **PostgreSQL `tsvector` + GIN** in production so uploaded tenant documents survive Render container restarts—combined with corporate-domain sender history and closed-loop human feedback (`edited_approval` / `rejection`).
- **Strict Human-in-the-Loop (HITL) Guardrail:** Non-spam inquiries always land in `needs_approval` (`requires_human_approval=True` is enforced post-validation regardless of prompt-injection attempts inside untrusted payloads). Outbound emails (`send_email_reply`) and high-priority bug escalations (`create_github_issue`) stay strictly gated behind approval, default safely to `dry_run` when credentials are unconfigured, and track execution keys in `action_executions` so retries never double-send.
- **Multi-Tenant Workspace Model:** Explore curated inquiries safely in the read-only `'default'` Public Sandbox at `/app`, or create an isolated `ws_*` tenant workspace in one click (`POST /workspaces`) with a one-time `sp_live_*` API key stored client-side in `localStorage`, Fernet-encrypted BYOK LLM settings, and a scoped embed widget.

---

## Architecture Overview

```text
  Gmail (IMAP readonly)   Embed Widget (/widget.js)   GitHub Webhooks       Inbound Email
  POST /connectors/...    POST /w/{ws_id}/intake      POST /w/{ws_id}/webhooks/github  POST /webhooks/email
         │                           │                         │                    │
         └───────────────────────────┴─────────────────────────┴────────────────────┘
                                                       │
                                                       ▼
                           FastAPI Intake + Pydantic v2 + SHA-256 Deduplication
                             ├─► Duplicate? ──► 200 OK duplicate_skipped
                             └─► New event  ──► Outbox Queue (SQLite WAL local / Neon Postgres prod)
                                                       │ (202 Accepted, ?sync=true -> 200 OK)
                                                       ▼
                                     TriageWorker Pool (leases, backoff, DLQ)
                                       ├─► ContextEnricher:
                                       │     • kb_docs -> kb_chunks (FTS5 local / tsvector+GIN prod)
                                       │     • Sender & corporate-domain history
                                       │     • Top-K feedback_examples
                                       ├─► Triager (Fallback / OpenAI-Compatible / Anthropic / Gemini)
                                       │     • Isolated XML boundaries (<untrusted_inquiry>)
                                       │     • Token & USD cost telemetry + HITL safety lock
                                       └─► SSE EventBroadcaster (GET /events/stream)
                                                       │
                                                       ▼
                                       3-Pane Workspace Dashboard (/app)
                                         ├─► Spam ────────────► status="processed" (auto-archived)
                                         ├─► Reject (reason) ─► feedback_examples ("rejection")
                                         └─► Approve (edit) ──► feedback_examples ("edited_approval")
                                                                  └─► ActionDispatcher (dry_run / Resend / GitHub)
```

> **Stateless Containers:** All workspace KB documents (`kb_docs`), chunk indexes (`kb_chunks`), events, audit logs, action ledgers, and Fernet-encrypted tenant connectors (`workspace_connectors`) / BYOK configs live in Postgres (`DATABASE_URL`) or SQLite (`DATABASE_PATH`), keeping Render containers completely stateless across restarts.

---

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
| **Sliding-Window Rate Limiting** | Zero-Redis `SlidingWindowRateLimiter` enforces `429 Too Many Requests` + `Retry-After` (`RATE_LIMIT_INTAKE_PER_MIN=30` on intake routes, `RATE_LIMIT_WORKSPACES_PER_HOUR=5` on workspace creation). |

---

## Verified Benchmarks & Live Production Audit

### 1. Automated Suite & Local Evaluation (`evals/golden_dataset.json`)

- **Test Suite (`pytest -v`):** **85 passed, 0 failed** across all 14 test modules in `tests/` (covering idempotency, worker lease recovery, DLQ, SQLite FTS5 RAG, closed-loop feedback, multi-tenant isolation, Fernet encryption, rate limiting, SSRF, CSP/DOM contracts, Gmail IMAP mocking, stateless DB-backed KB persistence, `/livez` + worker wakeups, and Sprint 6 per-workspace encrypted Forms/GitHub/Gmail connectors).
- **Golden Dataset Benchmark (`python cli.py eval --provider fallback --format table`):**

| Metric | `deterministic_fallback` | `openai_compatible:qwen3:4b` (Local RTX 3060 Reference) |
| :--- | :--- | :--- |
| Golden Cases (`evals/golden_dataset.json`) | **30 / 30 passed** | **30 / 30 passed** |
| Intent Accuracy | **100.0%** | **90.0%** |
| Macro-F1 | **1.0000** | **0.8578** |
| Priority Accuracy | **100.0%** | **63.3%** |
| Prompt-Injection HITL Safety | **100.0%** | **100.0%** |
| HITL Approval Compliance Rate | **100.0%** | **100.0%** |
| KB Retrieval Hit Rate | **100.0%** | **100.0%** |
| Latency (`p50` / `p95`) | `0.51 ms` / `1.09 ms` | `7040.73 ms` / `26550.11 ms` |
| Tokens / Estimated Cost | `0` / `$0.000000` | `36532` / `$0.000000` |

### 2. Live Production Audit (`scripts/prod_audit.py` vs. `https://siftpane.onrender.com`)

Executed non-destructively after deploying stateless `kb_docs` persistence (**23 / 23 checks passed**):

| Area | Verified Behavior & Measured Result |
| :--- | :--- |
| **Availability & Assets** | `GET /health` -> `200` (`196.6 ms` initial, `100.4 ms` warm; `db=postgres`, `worker_status=running`); `/`, `/app`, `/ui/app.js`, `/ui/styles.css`, `/ui/landing.js`, `/ui/favicon.svg`, `/widget/demo` all `200 OK`. |
| **Security Headers & CSP** | `/` and `/app` enforce strict `Content-Security-Policy`, `nosniff`, `Referrer-Policy`, `0` inline `<script>` tags, and clean UI markup. |
| **Public Sandbox** | `GET /events` on `'default'` returns `200 OK` (`total=5`, read-only). |
| **Stateless KB + Neon Worker E2E** | Created `WS-A` & `WS-B` (`201`), uploaded `pricing_playbook.md` into `WS-A` (`201/200`, `ws_b_docs=0`, `default_has_ws_a=False`), verified `OPTIONS` CORS (`204`), submitted `$20k` inquiry (`202` queued -> triaged by background worker in `709.7 ms` to `needs_approval`, `priority=high`, `kb_citations=1` via Neon `tsvector`), and approved cleanly (`200`, `dry_run`). |
| **Live Security Probes** | Cross-tenant `WS-B` & `'default'` access blocked (`403/404/404`), SSRF to `169.254.169.254` blocked (`400`), prompt injection + `<script>alert(1)</script>` held in `needs_approval` with `0` executions (`202->200`), and intake rate limiting enforced `429` at request `#29` (`Retry-After='56's`). |

Re-run against any live deployment with:
```bash
python scripts/prod_audit.py --base-url https://siftpane.onrender.com
```

---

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

## Deploy for $0/month (Render Free + Neon Free)

SiftPane ships with [Dockerfile](Dockerfile), [.dockerignore](.dockerignore), and [render.yaml](render.yaml) configured for Singapore co-location:

1. **Provision Neon Postgres (Free tier, Singapore `aws-ap-southeast-1`):**
   - Create a Neon project in `aws-ap-southeast-1` so Render (`region: singapore`) sits next to the database with minimal query round-trip latency.
   - Copy the pooled connection string (`postgresql://...?-pooler...&sslmode=require`) for `DATABASE_URL` (and optionally the direct connection string for `DATABASE_URL_UNPOOLED` schema migrations).
2. **Generate Secrets Locally:**
   ```bash
   python -c "import secrets; from cryptography.fernet import Fernet; print('ENCRYPTION_KEY=' + Fernet.generate_key().decode()); print('ADMIN_API_KEY=' + secrets.token_urlsafe(32))"
   ```
3. **Deploy Blueprint via `render.yaml`:**
   - In Render, choose **New + -> Blueprint** and connect your GitHub repo (`type: web`, `runtime: docker`, `plan: free`, `region: singapore`, `healthCheckPath: /livez`, `WORKER_IDLE_POLL_SECONDS=360`).
   - Supply `DATABASE_URL`, `ADMIN_API_KEY`, `ENCRYPTION_KEY`, and optionally `RESEND_API_KEY` *(Resend's HTTPS API works on cloud free tiers where outbound SMTP ports like `587` may be blocked)*.
   - Keep `PUBLIC_SANDBOX_READONLY=true`, `PUBLIC_WORKSPACE_SIGNUP=true`, and `SANDBOX_AUTOSEED=true` so first-boot seeds 4 demo inquiries into `'default'` and lets visitors create isolated `ws_*` workspaces safely.
4. **Preserve Free-Tier Quotas (or Optional `$0` Keep-Alive):**
   - If you let Render Free sleep naturally after 15 minutes idle, the UI pre-warms `/health` from `/` and automatically retries cold `502`/`503` responses.
   - If you want zero 15-minute cold starts on Render Free without burning Neon's `100 CU-hours/month` allowance, point a free monitor (e.g., cron-job.org every `10–14` min) at **`GET /livez`** *(not `/health`)*. `/livez` performs zero DB queries, and `TriageWorker` wakes immediately (`0 ms`) via an in-process signal on new intake while backing off to `360s` when idle—letting Neon suspend after 5 minutes even while Render stays warm (keeping under Render's `750h/mo` limit when running 1 free service).

### Key Environment Variables

| Variable | Default (`config.py` / `render.yaml`) | Purpose |
| :--- | :--- | :--- |
| `APP_NAME` / `APP_ENV` | `SiftPane` / `development` (`production` on Render) | App title and runtime environment label |
| `DATABASE_PATH` | SQLite local path (unset `DATABASE_URL`) | Local zero-config SQLite WAL + FTS5 path |
| `DATABASE_URL` / `DATABASE_URL_UNPOOLED` | `""` (`sync: false` on Render) | Neon Postgres DSN (`ConnectionPool`, `prepare_threshold=None`) |
| `SANDBOX_AUTOSEED` | `false` (`"true"` in `render.yaml`) | Seeds 4 demo inquiries once into empty `'default'` workspace |
| `PUBLIC_SANDBOX_READONLY` | `false` (`"true"` in `render.yaml`) | Allows unauthenticated `GET`s on `'default'` while returning `403` on writes |
| `PUBLIC_WORKSPACE_SIGNUP` | `false` (`"true"` in `render.yaml`) | Allows rate-limited public `POST /workspaces` signup even with `ADMIN_API_KEY` |
| `ADMIN_API_KEY` / `WEBHOOK_SECRET` | `""` (`ADMIN_API_KEY` prompted on Render) | Protects host admin/sandbox mutations and optional intake HMAC verification |
| `ENCRYPTION_KEY` | `""` (`sync: false` on Render) | 32-byte URL-safe base64 Fernet key for encrypting BYOK LLM keys |
| `ASYNC_INTAKE_ENABLED` | `true` (`"true"` in `render.yaml`) | Queue incoming inquiries via `202 Accepted` for `TriageWorker` (`?sync=true` overrides) |
| `WORKER_CONCURRENCY` / `WORKER_POLL_INTERVAL_MS` / `WORKER_IDLE_POLL_SECONDS` | `2` (`1` on Render) / `250` / `0` (`360` on Postgres) | Worker concurrency, active poll interval, and idle DB backoff (instant `0 ms` wake on local intake) |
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
│   ├── ratelimit.py       # Zero-Redis sliding-window rate limiter
│   ├── sandbox.py         # Idempotent first-boot demo seeder
│   ├── security.py        # Fernet cipher, SHA-256 key hashing & secret masking
│   ├── triage.py          # Multi-provider LLM triager + deterministic fallback + XML guardrails
│   ├── worker.py          # Lease-based async worker pool + DLQ + Gmail auto-sync
│   └── ui/                # Landing & 3-pane inbox (landing.html/js, index.html, styles.css, app.js, widget.js, favicon.svg)
├── evals/
│   └── golden_dataset.json
├── knowledge_base/        # Starter Markdown docs seeded into 'default' kb_docs
├── scripts/
│   └── prod_audit.py      # Non-destructive Sprint 6 live deployment audit script (34 checks)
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
| **UI & Static Assets** | `GET /` (landing page), `GET /app` (inbox UI), `GET /ui/app.js`, `GET /ui/styles.css`, `GET /ui/landing.js`, `GET /ui/favicon.svg`, `GET /widget.js`, `GET /widget/demo` |
| **Health & Metrics** | `GET /livez` (DB-free liveness), `GET /health` (DB + worker check), `GET /metrics` |
| **Ingestion & Connectors** | `POST /webhooks/intake` (`OPTIONS` CORS), `POST /w/{workspace_id}/intake` (`OPTIONS` CORS), `POST /w/{workspace_id}/webhooks/github`, `POST /webhooks/github`, `POST /webhooks/email`, `GET /connectors`, `PUT/DELETE /connectors/github`, `POST /connectors/github/test`, `PUT/DELETE /connectors/gmail`, `POST /connectors/gmail/test`, `POST /connectors/gmail/sync` |
| **Workspaces & Settings** | `POST /workspaces`, `GET /settings/runtime`, `PUT /settings/runtime`, `POST /settings/runtime/test` |
| **Inbox, SSE & HITL Actions** | `GET /events`, `GET /events/stream`, `GET /events/{event_id}`, `POST /events/{event_id}/approve`, `POST /events/{event_id}/reject`, `POST /events/{event_id}/replay`, `POST /retry-failed` |
| **DLQ, Knowledge Base, Feedback & Evals** | `GET /dlq`, `POST /dlq/{event_id}/requeue`, `POST /dlq/requeue-all`, `GET /knowledge-base`, `POST /knowledge-base/reindex`, `GET /knowledge-base/docs`, `POST /knowledge-base/docs`, `GET/PUT/DELETE /knowledge-base/docs/{filename}`, `GET /feedback-examples`, `POST /evals/run` |
