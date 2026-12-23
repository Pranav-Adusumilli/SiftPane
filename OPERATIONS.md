# Operating SiftPane

## Capacity and limits

Run the API and both background queues in one service. For horizontal scaling, place equivalent replicas behind the ingress and point them at the same PostgreSQL database. Each replica starts its own workers. The process-local event stream reduces refresh latency. The dashboard catches up on reconnect and when a hidden tab becomes visible. While visible it checks the inbox and dead-letter views every 30 seconds and other views about every two minutes.

A new intake or approval wakes its local queue immediately. One monitor per process checks both queues for work submitted elsewhere, scheduled retries and expired leases. With an empty database it waits 1, 2, 4, 8, 16 and then 30 seconds between checks. Lower the cap to 5 seconds if idle replicas need to pick up remote work sooner. This polling can keep a hosted database awake. Mailbox sync and health checks have separate schedules. Use `/livez` for routine liveness checks.

| Setting | Render example | Scope |
| --- | ---: | --- |
| `WORKER_CONCURRENCY` | 2 | Triage tasks per process |
| `WORKER_IDLE_POLL_SECONDS` | 30 | Maximum idle scan interval. Zero uses `WORKER_POLL_INTERVAL_MS` |
| `WORKSPACE_CONCURRENCY` | 1 | Active background triage leases per workspace, shared by all processes |
| `RATE_LIMIT_INTAKE_PER_MIN` | 30 | Intake attempts per client IP |
| `WORKSPACE_INTAKE_PER_MIN` | 120 | Form and webhook attempts per workspace |
| `RATE_LIMIT_WORKSPACES_PER_HOUR` | 5 | Signup attempts per client IP |
| `WORKSPACE_OPERATIONS_PER_MIN` | 12 | Expensive operations per workspace such as probes, sync, replay and evaluation |
| `WORKSPACE_MODEL_PER_MIN` | 60 | Outgoing LLM HTTP requests per workspace, including adaptive and compact retries |
| `WORKSPACE_DELIVERY_PER_MIN` | 30 | Outbound action attempts per workspace. Simulations are local. |

Treat these as starting values. Set the model and delivery budgets below the actual provider quotas. One provider credential shared across workspaces still has a single upstream quota. The database pool currently allows five connections per process. Leave room for migrations and administrative work. Increase worker concurrency only while queues age and provider errors and database waits remain low. For a single busy customer, increase the workspace cap deliberately. Inline diagnostic requests and manual operations have separate budgets and do not use the background scheduling cap.

Ready workspaces with fewer running jobs go first. Ties rotate by last claim. Each attempt gets a fresh token and can only write while its lease is valid. An upstream 429 pauses the affected workspace's corresponding queue, including new jobs after the last retry. Delivery and model cooldowns are independent. Local budget exhaustion defers the job without spending a provider retry. HTTP admission failures return 429, `Retry-After` in seconds and `X-RateLimit-Scope`. Back off and preserve the same submission ID on retries.

Keep Uvicorn's `FORWARDED_ALLOW_IPS` at the image's loopback default. Set `TRUSTED_PROXY_CIDRS` to the ingress networks that may supply `X-Forwarded-For` to the application. The limiter follows that chain from right to left. The Render configuration assumes only managed proxies can reach the service from the listed private ranges. Enable `TRUST_EDGE_IP_HEADERS` only where the ingress overwrites or removes visitor-supplied `CF-Connecting-IP` and `True-Client-IP`. Otherwise leave it off. Configure request size and connection limits at the ingress as well.

## Intake and review

1. Submit a website form to `POST /w/{workspace_id}/intake`. Anonymous submissions accept `website_form`, `embed_widget` and `google_forms`. Supply a unique `external_id` for each submission. The 202 receipt contains only `event_id` and `status`. A reused ID with changed form fields returns 409. Omitting the ID creates an independent inquiry. Public callers cannot request synchronous processing or forced replay.
2. Authenticate workspace operations with `X-API-Key` and `X-Workspace-Id`. The owner can issue reviewer keys in Settings. A reviewer can read inbox data and analytics, manage the queue and approve or reject. Revoke keys in Settings. Open reviewer streams check the key before sending the next event. Revoke and reissue lost reviewer credentials. Owner recovery requires administrative access to the deployment.
3. Read `GET /inbox?status=needs_approval&limit=50`. Pass the returned `next_cursor` as `before` for the next page. Waiting, resolved and actively snoozed messages remain accessible in All Events. The status counts on `/metrics` include those messages. Use `/inbox/counts` for the active queue count.
4. Read `GET /events/{event_id}` and check the evidence, version, sender, recipient and action modes. In production include the displayed `event.review_version` when approving or rejecting. For live delivery also include the top-level `action_version` and explicit `actions`. An empty list approves without sending. A 409 or 428 requires a fresh preview. Approved events cannot be replayed.
5. Check `action_executions` on the approved event. `pending` and `in_progress` mean the job is still open. `dry_run` means nothing was sent. `executed` means the provider accepted the request or the owner recorded a confirmed receipt. Inbox delivery and bounces require separate provider evidence. For `uncertain`, check the provider and record its reference and outcome as owner. Reconciliation never sends a message. The legacy `notification_status` tracks approval logging.

Example approval body for a reviewed email

```json
{
  "review_version": "<event.review_version>",
  "action_version": "<action_version>",
  "draft_reply": "Thank you for your inquiry. Which dates would work for a call?",
  "actions": ["send_email_reply"]
}
```

## Connector boundaries

- The deployment flag `ACTIONS_DRY_RUN=true` disables live outbound actions. Built-in dashboard samples simulate delivery. Host Resend, SMTP, GitHub, Slack and Discord destinations belong to the default workspace. A private workspace owner may configure its own verified Resend sender and encrypted API key under Connections → Outgoing email. Saving the key alone does not verify it. Sender changes invalidate the old preview. Resend retries preserve the action idempotency key and stop within 23 hours. Ambiguous SMTP, GitHub and notification writes require inspection.
- Set `GMAIL_AUTO_SYNC_INTERVAL_SECONDS` explicitly for workspace polling. Zero means manual sync. The blueprint uses 60 seconds. When there are no enabled mailboxes, discovery backs off to at least five minutes. A local configuration change restarts the normal interval. IMAP reads use UIDVALIDITY and UID checkpoints per account, folder and unread mode. Failed UIDs are retried separately. Check reported partial failures before assuming the mailbox is current.
- GitHub intake uses a per-workspace signature secret, optional repository filter, delivery ID and separate issue thread. The synthetic test validates a local sample. Verify the real webhook using GitHub's delivery history. Private workspaces do not use the host's escalation token.
- In production `POST /webhooks/intake` and `POST /webhooks/email` require `WEBHOOK_SECRET` and an authenticated relay. Supply `X-Webhook-Secret` or `X-Webhook-Signature` with `sha256=` plus the HMAC-SHA256 of the raw body. Email accepts body-bearing JSON, URL-encoded or multipart form fields. Attachments are ignored. Declare and enforce a 2 MB ingress limit. A metadata-only email event needs a relay to verify the provider signature and fetch content. The endpoint does not implement every provider's native authentication scheme.
- Host GitHub webhooks require `GITHUB_WEBHOOK_SECRET` in production. Public sandbox mode blocks host writes. Use a private workspace or dedicated non-demo deployment.

## Recovery checks

Keep backups outside the repository in private, encrypted storage. They include message content and encrypted credentials. Keep the encryption key in a separate location. Preserve any file-backed knowledge base separately.

For local SQLite, use a fresh filename for each snapshot and restore. These commands use the SQLite online backup API and include committed WAL entries. They verify integrity and foreign keys and refuse to overwrite a file. Replace the example paths with your own.

```sh
python scripts/sqlite_snapshot.py data/triagepulse.db /private/backup-001.sqlite
python scripts/sqlite_snapshot.py /private/backup-001.sqlite /isolated/drill-001.sqlite
```

Compare the reported workspace, event, audit and execution counts. Keep workers, external integrations and auto-seeding off during inspection. Before resuming an older backup, compare pending jobs against provider receipts to avoid repeating deliveries made after the snapshot.

For PostgreSQL, use the host's backup facility or a matching PostgreSQL client with environment-based access. Use a direct database connection. The example assumes local PostgreSQL service definitions `source` and `isolated_restore`, with the latter pointing to a **new, empty database** on an isolated server. Choose an unused dump filename. Keep credentials out of shell history.

```sh
pg_dump --dbname=service=source --format=custom --no-owner --file=/private/backup-001.dump
pg_restore --dbname=service=isolated_restore --single-transaction --exit-on-error --no-owner --no-acl /private/backup-001.dump
```

The CI restore drill uses only the disposable PostgreSQL test service. It compares row counts and migration versions after a dump and restore. It does not create production backups or configure retention.

## Rollout

1. Back up the database and persistent encryption key separately. Verify a restore to an isolated database. Keep live credentials and delivery disabled in the restore environment.
2. Stop old workers before switching the database to the new code. Start one instance for the additive migration and inspect `siftpane_migrations` for version 2. Legacy worker attempts do not implement token-guarded writes. Avoid mixed versions. When rolling back, drain pending deliveries first and preserve the ledger.
3. Use `APP_ENV=production` with PostgreSQL, a strong `ADMIN_API_KEY` and persistent `ENCRYPTION_KEY`. For real host traffic set `PUBLIC_SANDBOX_READONLY=false` and `SANDBOX_AUTOSEED=false`. For public demos enable both flags. Visitors read an isolated set of examples. Startup preserves host records. The explicit admin sandbox reset still deletes non-demo events in the default workspace.
4. With dry runs enabled, submit one form twice, confirm a single inquiry, approve it and verify a simulated action. Test a second workspace and revoke a reviewer. Check `/health`, `/inbox/counts` and authenticated `/metrics` for queue age, pauses and action outcomes.
5. Before enabling sending, test each chosen provider with a dedicated staging account and controlled recipient. Check acceptance and final delivery separately. Never point the audit script at a customer database for routine smoke checks.

## Reproducible checks

```bash
python -m pip install -r requirements.txt
python -m pytest -q tests
python cli.py eval --provider fallback --format table
npm install --no-save --no-package-lock playwright-core@1.62.1
npx playwright-core install --only-shell chromium
node tests/browser/review.cjs
python tests/browser/workspace.py
```

For cross-connection PostgreSQL coverage, set `SIFTPANE_TEST_POSTGRES_URL` to a new disposable database. The tests create data and run queue consumers. CI provisions its own PostgreSQL service. The review test uses local fixtures. The workspace test launches a disposable SQLite server and two browser sessions. Provider tests use mock transports.
