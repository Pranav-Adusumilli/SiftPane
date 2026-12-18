# SLA & Support Policy

## Bug Severity Levels & Response SLAs

### P0 — Critical Production Outage
- **Definition:** Complete service unavailability, HTTP 5xx errors affecting all users or checkout/webhook pipelines, security incidents, or active data loss.
- **Initial Response SLA:** Within **15 minutes** (24/7 escalation).
- **Mitigation Target:** Within **4 hours**.
- **Escalation Rule:** Immediately page the on-call systems engineer and attach a high-priority incident commander.

### P1 — High-Impact Degradation
- **Definition:** Core feature degraded or failing intermittently for a subset of customers, with a temporary workaround available.
- **Initial Response SLA:** Within **2 business hours**.
- **Resolution Target:** Same business day or next release window.

### P2 — Normal / Minor Issue
- **Definition:** Non-blocking UI glitch, cosmetic formatting issue, or documentation clarification.
- **Initial Response SLA:** Within **1 business day**.

## Support Diagnostic Checklist
When replying to bug reports, always acknowledge severity cleanly without guaranteeing an unverified root cause, and ask the reporter for:
1. Relevant `event_id`, request ID, or trace ID.
2. Exact UTC timestamps and HTTP status codes observed.
3. Environment/region affected (e.g., `eu-west-1`, production vs. staging).

## Escalation & Approval Guardrail
- Never promise unapproved refunds, credits, or SLA penalties in automated draft replies; route all external support replies through human approval first.
