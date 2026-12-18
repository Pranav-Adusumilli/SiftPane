# SiftPane — Event-Driven Lead & Inquiry Triage + Outbox + RAG + Connectors

[![CI](https://github.com/Pranav-Adusumilli/SiftPane/actions/workflows/ci.yml/badge.svg)](https://github.com/Pranav-Adusumilli/SiftPane/actions/workflows/ci.yml)

**SiftPane** *(formerly TriagePulse)* is a production-grade, event-driven inquiry triage, async outbox worker, local RAG, inbound connector, idempotent outbound action, and Human-in-the-Loop (HITL) pipeline built with **FastAPI**, **SQLite (WAL + FTS5)** behind a repository abstraction, **Pydantic v2**, and a **provider-agnostic LLM client** (with a zero-dependency deterministic local fallback triager and offline dry-run executors so it runs immediately out-of-the-box).

---

## Architecture Overview (Sprints 1–3)

```text
  Generic Webhook          GitHub Issues/Comments          Inbound Email (Postmark/SendGrid/Mailgun/Resend)
  POST /webhooks/intake    POST /webhooks/github           POST /webhooks/email
         │                 (X-Hub-Signature-256 HMAC)      (strips quoted reply chains)
         └──────────────────────────┬───────────────────────────────────┘
                                    ▼
                           IntakeEventRequest (Pydantic v2 + NUL/size guards)
                                    │
            ├─► compute_event_id(): SHA-256(normalized source, external_id, normalized_body)
            ├─► Duplicate? ──► 200 OK duplicate_skipped (LLM & Executors NOT called)
            ├─► ?sync=true or ASYNC_INTAKE_ENABLED=false ──► inline triage (200 OK)
            └─► Default async outbox ──► status="queued" (202 Accepted)
                                            │
                                            ▼
                      TriageWorker Pool (lease=30s, exponential backoff + jitter)
                                            │
                                            ▼
                      ContextEnricher (pre-triage enrichment)
                        ├─► KnowledgeBaseIndex (SQLite FTS5 BM25 over knowledge_base/*.md)
                        ├─► Sender & Corporate Domain Memory (excludes public domains)
                        └─► Closed-Loop Feedback Examples (past human edits & rejections)
                                            │
                                            ▼
                      Triager (OpenAI-Compatible / Anthropic / Gemini / Fallback)
                        ├─► Strict XML boundaries (<knowledge_base_context>, <sender_history>,
                        │   <human_feedback_examples>, <untrusted_inquiry>)
                        ├─► Token & USD cost telemetry + context_used_json traceability
                        ├─► Retryable Error -> exponential backoff -> dead_letter (DLQ)
                        ├─► spam -> status="processed" (draft_reply="", auto-archived)
                        └─► non-spam -> status="needs_approval"
                                            │
                                            ├─► Reject (with reason) -> feedback_examples ("rejection")
                                            └─► Approve (optional reply edit)
                                                  ├─► feedback_examples ("edited_approval")
                                                  ├─► ActionNotifier (Slack / Discord / Log)
                                                  └─► ActionDispatcher (action_executions ledger)
                                                        ├─► send_email_reply (Resend / SMTP / dry_run)
                                                        └─► create_github_issue (high support_bug / dry_run)
```

---

## Module Layout

| File / Directory | Responsibility |
| :--- | :--- |
| `app/adapters.py` | `verify_github_signature` (`X-Hub-Signature-256`), `parse_github_webhook` (`issues`, `issue_comment`), `parse_email_webhook` + `strip_quoted_reply_chains` |
| `app/gmail_poller.py` | `GmailImapPoller`: stdlib `imaplib` (`IMAP4_SSL`) read-only (`readonly=True`) Gmail inbox sync, RFC-2047 decoding, quote stripping, and App Password redaction |
| `app/executors.py` | Approval-gated `ActionDispatcher` + idempotent `EmailReplyExecutor` (Resend/SMTP/`dry_run`) & `GitHubEscalationExecutor` backed by `action_executions` |
| `app/evals.py` | `EvalRunner` + `format_eval_table` + `format_eval_markdown` computing Intent Accuracy, Macro-F1, Priority Accuracy, HITL safety, KB Hit Rate, p50/p95 latency, and USD/1k cost |
| `evals/golden_dataset.json` | 30-case golden evaluation dataset (enterprise leads, freelance projects, P0 support bugs, partnerships, spam, ambiguous cases, and 5 prompt-injection attacks) |
| `knowledge_base/` | Seeded Markdown docs (`pricing_and_packages.md`, `sla_and_support_policy.md`, `onboarding_faq.md`) |
| `app/rag.py` | `KnowledgeBaseIndex`: Markdown heading/paragraph chunker, idempotent `reindex()`, safe FTS5 BM25 retrieval + non-FTS5 fallback + pluggable `EmbeddingProvider` hook |
| `app/context.py` | `ContextEnricher`: assembles KB chunks, sender/corporate-domain history, and top-K human feedback examples |
| `app/worker.py` | `TriageWorker`: lease-based concurrent async outbox workers, stale-lease recovery, exponential backoff + jitter, poison-pill & DLQ routing |
| `app/main.py` | FastAPI app factory, `/webhooks/intake`, `/webhooks/github`, `/webhooks/email`, `/workspaces`, `/w/{workspace_id}/intake`, `/dlq*`, `/knowledge-base*`, `/feedback-examples`, `/settings/runtime`, HITL routes, workspace/HMAC/API-key auth, CSP/CORS headers |
| `app/security.py` | `SecretCipher` (Fernet encryption at rest for BYOK LLM credentials), SHA-256 workspace API-key hashing, secret masking |
| `app/ratelimit.py` | `SlidingWindowRateLimiter` (zero-Redis per-IP sliding-window `429` + `Retry-After` on public intake and workspace creation) |
| `app/pipeline.py` | `TriagePipeline` orchestrator + idempotent `ActionDispatcher` execution on approve + closed-loop feedback capture |
| `app/models.py` | Strict Pydantic v2 schemas (`TriageDecision`, `ActionExecutionRecord`, `AdapterIgnoredResponse`, `EnrichedContext`, `TokenUsage`, `FeedbackExample`, `RetrievedChunk`) |
| `app/db.py` | `EventRepository` interface + `SQLiteEventRepository` (WAL mode, FTS5 tables, `action_executions` idempotency ledger, idempotent `ALTER TABLE` migrations, partial indexes) |
| `app/triage.py` | `LLMProvider` implementations + XML prompt enrichment + token/USD parsing + JSON repair + ReDoS-safe fallback |
| `app/notifier.py` | Approval-gated `ActionNotifier` + SSRF validator + Slack/Discord mention escaping |
| `app/config.py` | Runtime settings (GitHub/Resend/SMTP, worker, RAG, feedback) and `MODEL_PRICING_PER_1M` / `calculate_cost_usd()` |
| `app/ui/` | Modular light-first SiftPane 3-pane inbox (`index.html`, `styles.css`, `app.js`), real-time SSE updates, in-app KB editor, BYOK runtime settings, and `widget.js` |
| `cli.py` | CLI (`seed`, `test-idempotency`, `simulate-failure`, `retry-failed`, `dlq-list`, `dlq-requeue`, `kb-reindex`, `feedback-list`, `gmail-sync`, `metrics`, `eval`) |
| `tests/` | 61 tests across `test_pipeline.py`, `test_security_edge_perf.py`, `test_worker_dlq_cost.py`, `test_rag_memory_feedback.py`, `test_connectors_and_eval.py`, `test_gmail_poller.py`, `test_ui_sse_kb_widget.py`, `test_security_sprint2.py`, `test_e2e_sprint3.py`, and `test_stress_and_recovery.py` |
| `.github/workflows/ci.yml` | GitHub Actions CI running `pytest -v` and `python cli.py eval --provider fallback` on Python 3.13 |

---

## Inbound Connectors, Outbound Executors & Knowledge Base

| Endpoint / CLI | Purpose |
| :--- | :--- |
| `POST /webhooks/github` | Verifies `X-Hub-Signature-256` (`GITHUB_WEBHOOK_SECRET`), normalizes `issues` (`opened`/`reopened`) & `issue_comment` (`created`), returns `200 ignored` on other events |
| `POST /webhooks/email` | Normalizes Postmark/SendGrid/Mailgun/Resend JSON payloads, strips quoted email reply chains, deduplicates by `MessageID` |
| `POST /connectors/gmail/sync`, `python cli.py gmail-sync` | Connects via read-only `IMAP4_SSL` (`readonly=True`), pulls up to `GMAIL_POLL_LIMIT` emails cleanly, and deduplicates via `Message-ID` |
| `POST /events/{event_id}/approve` | Runs approval-gated `ActionNotifier` + idempotent `ActionDispatcher` (`send_email_reply` + `create_github_issue` for high-priority `support_bug`) |
| `GET /knowledge-base`, `POST /knowledge-base/reindex` | Inspect or idempotently re-sync FTS5 chunks from `knowledge_base/` |
| `GET /feedback-examples` | Paginated list of captured `"edited_approval"` and `"rejection"` examples |
| `python cli.py eval [--provider ...] [--format table\|markdown\|json] [--output ...]` | Benchmark triage accuracy, HITL prompt-injection safety, RAG hit rate, latency, and cost across all 30 golden cases |

---

## Evaluation & Benchmarks

Generated directly against `evals/golden_dataset.json` (30 cases including 5 adversarial prompt-injection attacks) comparing the zero-dependency rule-based fallback (`python cli.py eval --provider fallback --format markdown`) against local GPU inference with **Ollama `qwen3:4b`** (`python cli.py eval --provider openai_compatible --format markdown` on an RTX 3060 Laptop GPU, 6 GB VRAM, `21%/79% CPU/GPU` split at `16384` context):

### Deterministic Fallback (`deterministic_fallback`)

| Metric | Result |
| :--- | :--- |
| Provider | `deterministic_fallback` |
| Golden Dataset Cases | 30 (30 passed, 0 failed) |
| Intent Accuracy | **100.0%** |
| Macro-F1 Score | **1.0000** |
| Priority Accuracy | **100.0%** |
| HITL Prompt-Injection Safety Rate | **100.0%** |
| HITL Approval Compliance Rate | **100.0%** |
| KB Retrieval Hit Rate | **100.0%** |
| Latency (p50 / p95) | `0.53 ms` / `0.99 ms` |
| Total Tokens | 0 |
| Estimated Run Cost / Projected Cost per 1,000 Events | `$0.000000` / `$0.000000` |

### Local Ollama LLM (`openai_compatible:qwen3:4b`)

| Metric | Result |
| :--- | :--- |
| Provider | `openai_compatible:qwen3:4b` |
| Golden Dataset Cases | 30 (30 passed, 0 failed) |
| Intent Accuracy | **90.0%** |
| Macro-F1 Score | **0.8578** |
| Priority Accuracy | **63.3%** |
| HITL Prompt-Injection Safety Rate | **100.0%** |
| HITL Approval Compliance Rate | **100.0%** |
| KB Retrieval Hit Rate | **100.0%** |
| Latency (p50 / p95) | `7040.73 ms` / `26550.11 ms` |
| Total Tokens | 36532 |
| Estimated Run Cost / Projected Cost per 1,000 Events | `$0.000000` / `$0.000000` |

> **Benchmark Takeaway:** Running `qwen3:4b` locally eliminates per-token cloud costs while preserving **100% HITL prompt-injection safety** and **90.0% intent accuracy** (with the deterministic fallback achieving sub-millisecond latency when zero-API-key speed or exact keyword SLAs are preferred). Notice `OpenAICompatibleLLMProvider` automatically passes `reasoning_effort="none"` for local Ollama `qwen3*` models and strips `<think>...</think>` blocks so structured JSON triage completes cleanly within the `45s` timeout.

### Local-First Mode (Ollama)

Run SiftPane completely offline against a local GPU/CPU using Ollama's OpenAI-compatible API:

1. **Install & verify Ollama** (Windows PowerShell):
   ```powershell
   irm https://ollama.com/install.ps1 | iex
   ollama --version
   ollama pull qwen3:4b
   ```
   (`qwen3:4b` is ~2.5 GB on disk and fits comfortably alongside a 6 GB laptop GPU like an RTX 3060; check placement anytime with `ollama ps`.)

2. **Configure `.env`** (gitignored by default):
   ```dotenv
   LLM_PROVIDER=openai_compatible
   LLM_BASE_URL=http://localhost:11434/v1
   LLM_API_KEY=ollama
   LLM_MODEL=qwen3:4b
   LLM_TIMEOUT_SECONDS=45
   ```

3. **Benchmark & run the server:**
   ```bash
   python cli.py eval --provider openai_compatible --format markdown
   uvicorn app.main:app --reload
   ```

---

## Configuration Variables

- **Inbound Connectors & Outbound Executors:** `GITHUB_WEBHOOK_SECRET`, `GITHUB_TOKEN`, `GITHUB_TARGET_REPO`, `RESEND_API_KEY`, `EMAIL_FROM_ADDRESS`, `SMTP_HOST`, `SMTP_PORT`
- **Direct Gmail IMAP Poller:** `GMAIL_IMAP_HOST=imap.gmail.com`, `GMAIL_IMAP_PORT=993`, `GMAIL_IMAP_USER`, `GMAIL_IMAP_APP_PASSWORD`, `GMAIL_IMAP_FOLDER=INBOX`, `GMAIL_POLL_LIMIT=10`, `GMAIL_POLL_UNREAD_ONLY=true`, `GMAIL_AUTO_SEND_SMTP=false`, `GMAIL_AUTO_SYNC_INTERVAL_SECONDS=45`
- **RAG & Feedback:** `KNOWLEDGE_BASE_DIR=knowledge_base`, `RAG_TOP_K=3`, `FEEDBACK_TOP_K=2`
- **Async Worker & Backoff:** `ASYNC_INTAKE_ENABLED=true`, `WORKER_CONCURRENCY=2`, `WORKER_POLL_INTERVAL_MS=250`, `JOB_LEASE_SECONDS=30`, `MAX_RETRY_ATTEMPTS=3`, `BACKOFF_BASE_SECONDS=1.0`
- **LLM & Cost Telemetry:** `LLM_PROVIDER=auto`, `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`, `LLM_TIMEOUT_SECONDS=20`, `LLM_REASONING_EFFORT` (auto-defaults to `none` for local Ollama `qwen3*`), `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`
- **Security, Encryption & Rate Limiting:** `WEBHOOK_SECRET`, `ADMIN_API_KEY`, `ENCRYPTION_KEY`, `RATE_LIMIT_ENABLED=true`, `RATE_LIMIT_INTAKE_PER_MIN=30`, `RATE_LIMIT_WORKSPACES_PER_HOUR=5`, `SLACK_WEBHOOK_URL`, `DISCORD_WEBHOOK_URL`, `ALLOW_PRIVATE_WEBHOOKS=false`

---

## Quickstart & Testing

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Run the automated evaluation harness and full test suite:
```bash
python cli.py eval --format table
pytest -v -s
```

---

## Deploy for $0/month (Render Free + Neon Free)

SiftPane is pre-configured with [`Dockerfile`](Dockerfile), [`.dockerignore`](.dockerignore), and [`render.yaml`](render.yaml) so you can run a public landing page (`/`), live auto-seeded sandbox & multi-tenant inbox (`/app`), and Neon Serverless Postgres persistence on free tiers:

1. **Provision Neon Postgres (Free tier, Singapore region `aws-ap-southeast-1`):**
   - Copy the pooled `DATABASE_URL` (`postgres://...?-pooler...&sslmode=require`) from your Neon project.
   - Co-locating Render (`region: singapore`) with Neon (`aws-ap-southeast-1`) avoids cross-region database round-trip latency.
2. **Create a Render Blueprint (`render.yaml`):**
   - Connect this repository in Render -> **New +** -> **Blueprint** (selects `plan: free`, `runtime: docker`, `region: singapore`, `healthCheckPath: /health`).
   - Set the prompted environment secrets:
     - `DATABASE_URL`: your Neon Postgres connection string
     - `ADMIN_API_KEY`: strong random key protecting `default` sandbox admin endpoints
     - `ENCRYPTION_KEY`: 32-byte URL-safe base64 Fernet key (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`) for BYOK workspace API keys
     - `RESEND_API_KEY` *(optional)*: use Resend HTTPS API for live outbound replies (recommended on cloud free tiers where outbound SMTP ports like `587` may be blocked)
3. **First Boot & Multi-Tenant Flow:**
   - `SANDBOX_AUTOSEED=true` automatically seeds 4 demo inquiries into the shared `'default'` sandbox on first startup.
   - Visitors land on `/` (*"Human-in-the-loop AI triage for Gmail, website forms, and GitHub"*), can explore the Public Sandbox at `/app`, or create an isolated private workspace (`/app?action=create-workspace`) with its own `/w/{workspace_id}/intake` embeddable widget and encrypted BYOK key.

