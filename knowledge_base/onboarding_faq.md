# Client Onboarding FAQ

## Discovery Call Process
- **Step 1 — Initial Triage:** We review your target workflow, timeline, and budget range within 1 business day.
- **Step 2 — 20-Minute Discovery Call:** A focused technical conversation with our lead engineer to confirm constraints, integrations, and security requirements.
- **Step 3 — Milestone Proposal:** Within 48 hours of the discovery call, we deliver a clear scope breakdown, fixed-milestone schedule, and cost estimate.

## Core Technology Stack
- **Backend & APIs:** Python 3.11+, FastAPI, Pydantic v2, PostgreSQL (or SQLite WAL for lightweight single-node deployments), Redis/outbox workers.
- **Frontend:** Clean, responsive TypeScript/React/Next.js interfaces or zero-build operational dashboards.
- **AI & Reliability:** Provider-agnostic LLM connectors (OpenAI, Anthropic, Gemini, local vLLM/Ollama) with strict schema guardrails, retries, and dead-letter queues.

## NDA, Privacy & Security Posture
- **Mutual NDA:** We gladly sign a Mutual NDA prior to reviewing proprietary codebases, API schemas, or sample customer records.
- **Data Privacy:** Customer inquiry data is isolated per client environment and is **never** used to train external foundation models.
- **Transport & Secrets:** All production integrations require HTTPS/TLS, HMAC webhook verification, and least-privilege secret management.
