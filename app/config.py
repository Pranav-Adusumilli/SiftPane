"""Configuration management, worker settings, and model token pricing map."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

# USD per 1,000,000 tokens (input / output) for common models.
# Unknown models and deterministic_fallback safely resolve to $0.0.
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    # OpenAI
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "o3-mini": (1.10, 4.40),
    # Google Gemini
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.0-flash": (0.10, 0.40),
    # Anthropic
    "claude-3-5-haiku-latest": (0.80, 4.00),
    "claude-3-5-haiku": (0.80, 4.00),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-3-5-sonnet-latest": (3.00, 15.00),
    "claude-3-5-sonnet": (3.00, 15.00),
    "claude-3-7-sonnet": (3.00, 15.00),
    "claude-sonnet-4": (3.00, 15.00),
}


def calculate_cost_usd(
    model_used: str | None,
    prompt_tokens: int,
    completion_tokens: int,
) -> float:
    """Compute estimated USD cost from model name and token counts (0.0 if unknown/fallback)."""
    if not model_used or prompt_tokens < 0 or completion_tokens < 0:
        return 0.0
    normalized = model_used.strip().lower()
    if normalized in {"", "deterministic_fallback"}:
        return 0.0
    # Strip optional provider prefix like "openai_compatible:gpt-4o-mini"
    if ":" in normalized:
        _, _, normalized = normalized.partition(":")

    rates = MODEL_PRICING_PER_1M.get(normalized)
    if rates is None:
        # Longest prefix match (e.g., "gpt-4o-mini-2024-07-18" -> "gpt-4o-mini")
        matching = [
            (len(prefix), pair)
            for prefix, pair in MODEL_PRICING_PER_1M.items()
            if normalized.startswith(prefix)
        ]
        if not matching:
            return 0.0
        rates = max(matching, key=lambda item: item[0])[1]

    in_rate, out_rate = rates
    cost = (prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0
    return round(cost, 8)


def _load_dotenv_if_present(dotenv_path: Path | None = None) -> None:
    """Load key=value pairs from .env without overriding existing environment variables."""
    target = dotenv_path or Path(".env")
    if not target.is_file():
        return

    parsed: dict[str, str] = {}
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and (
            (value.startswith('"') and value.endswith('"'))
            or (value.startswith("'") and value.endswith("'"))
        ):
            value = value[1:-1]
        # Later lines in .env override earlier lines in the same file,
        # while existing process env vars always win via setdefault below.
        parsed[key] = value

    for key, value in parsed.items():
        os.environ.setdefault(key, value)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    """Application runtime configuration."""

    app_name: str = "SiftPane"
    app_env: str = "development"
    database_path: str = "data/triagepulse.db"
    database_url: str = ""
    database_url_unpooled: str = ""
    sandbox_autoseed: bool = False
    log_level: str = "INFO"

    # Async outbox & lease-based background worker settings
    async_intake_enabled: bool = True
    worker_concurrency: int = 2
    workspace_concurrency: int = 2
    workspace_intake_per_min: int = 120
    workspace_operations_per_min: int = 12
    workspace_model_per_min: int = 60
    workspace_delivery_per_min: int = 30
    worker_poll_interval_ms: int = 250
    worker_idle_poll_seconds: float = 30.0
    job_lease_seconds: float = 30.0
    max_retry_attempts: int = 3
    backoff_base_seconds: float = 1.0

    # Local RAG Knowledge Base & Closed-Loop Feedback settings
    knowledge_base_dir: str = "knowledge_base"
    rag_top_k: int = 3
    feedback_top_k: int = 2

    # LLM settings
    llm_provider: str = "auto"
    llm_api_key: str = ""
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 20.0
    llm_reasoning_effort: str = ""
    llm_max_body_chars: int = 4000
    llm_min_request_interval_seconds: float = 0.0
    anthropic_api_key: str = ""
    gemini_api_key: str = ""

    # Notification webhooks (strictly gated by human approval)
    slack_webhook_url: str = ""
    discord_webhook_url: str = ""
    webhook_timeout_seconds: float = 8.0
    allow_private_webhooks: bool = False

    # Optional endpoint security (empty = open for local demos)
    webhook_secret: str = ""
    admin_api_key: str = ""
    encryption_key: str = ""
    public_sandbox_readonly: bool = False
    public_workspace_signup: bool = False

    # Sliding-window rate limiting (zero-Redis)
    rate_limit_enabled: bool = True
    trusted_proxy_cidrs: str = "127.0.0.1/32,::1/128"
    trust_edge_ip_headers: bool = False
    rate_limit_intake_per_min: int = 30
    rate_limit_workspaces_per_hour: int = 5

    # Inbound connectors & Idempotent Outbound Executors (Sprint 3)
    github_webhook_secret: str = ""
    github_token: str = ""
    github_target_repo: str = ""
    resend_api_key: str = ""
    email_from_address: str = "SiftPane <siftpane@siftpane.local>"
    actions_dry_run: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""

    # Direct Gmail IMAP Poller (optional, read-only inbox sync + explicit SMTP gate)
    gmail_imap_host: str = "imap.gmail.com"
    gmail_imap_port: int = 993
    gmail_imap_user: str = ""
    gmail_imap_app_password: str = ""
    gmail_imap_folder: str = "INBOX"
    gmail_poll_limit: int = 10
    gmail_poll_unread_only: bool = True
    gmail_auto_send_smtp: bool = False
    gmail_auto_sync_interval_seconds: int = 0

    @classmethod
    def from_env(cls, dotenv_path: Path | None = None) -> Settings:
        """Construct Settings from environment variables and optional .env file."""
        in_pytest = "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ
        preexisting_db_url = os.getenv("DATABASE_URL")
        preexisting_db_unpooled = os.getenv("DATABASE_URL_UNPOOLED")
        _load_dotenv_if_present(dotenv_path)

        # Keep pytest offline on SQLite even when local .env contains a live Neon DATABASE_URL,
        # unless a test explicitly sets DATABASE_URL in process env before calling from_env().
        resolved_db_url = (
            (preexisting_db_url or "").strip()
            if in_pytest
            else os.getenv("DATABASE_URL", "").strip()
        )
        resolved_db_unpooled = (
            (preexisting_db_unpooled or "").strip()
            if in_pytest
            else os.getenv("DATABASE_URL_UNPOOLED", "").strip()
        )

        gmail_user = os.getenv("GMAIL_IMAP_USER", "").strip()
        raw_gmail_interval = os.getenv("GMAIL_AUTO_SYNC_INTERVAL_SECONDS")
        if raw_gmail_interval is not None and raw_gmail_interval.strip() != "":
            gmail_auto_sync_interval = max(0, int(raw_gmail_interval.strip()))
        else:
            gmail_auto_sync_interval = 45 if (gmail_user and not in_pytest) else 0
        raw_idle_poll = os.getenv("WORKER_IDLE_POLL_SECONDS")
        if raw_idle_poll is not None and raw_idle_poll.strip() != "":
            worker_idle_poll = max(0.0, float(raw_idle_poll.strip()))
        else:
            worker_idle_poll = 30.0
        return cls(
            app_name=os.getenv("APP_NAME", "SiftPane"),
            app_env=os.getenv("APP_ENV", "development"),
            database_path=os.getenv("DATABASE_PATH", "data/triagepulse.db"),
            database_url=resolved_db_url,
            database_url_unpooled=resolved_db_unpooled,
            sandbox_autoseed=_env_bool("SANDBOX_AUTOSEED", False),
            log_level=os.getenv("LOG_LEVEL", "INFO"),
            async_intake_enabled=_env_bool("ASYNC_INTAKE_ENABLED", True),
            worker_concurrency=max(1, min(32, int(os.getenv("WORKER_CONCURRENCY", "2")))),
            workspace_concurrency=max(1, int(os.getenv("WORKSPACE_CONCURRENCY", "2"))),
            workspace_intake_per_min=max(1, int(os.getenv("WORKSPACE_INTAKE_PER_MIN", "120"))),
            workspace_operations_per_min=max(1, int(os.getenv("WORKSPACE_OPERATIONS_PER_MIN", "12"))),
            workspace_model_per_min=max(1, int(os.getenv("WORKSPACE_MODEL_PER_MIN", "60"))),
            workspace_delivery_per_min=max(1, int(os.getenv("WORKSPACE_DELIVERY_PER_MIN", "30"))),
            worker_poll_interval_ms=max(20, int(os.getenv("WORKER_POLL_INTERVAL_MS", "250"))),
            worker_idle_poll_seconds=worker_idle_poll,
            job_lease_seconds=max(1.0, float(os.getenv("JOB_LEASE_SECONDS", "30"))),
            max_retry_attempts=max(1, int(os.getenv("MAX_RETRY_ATTEMPTS", "3"))),
            backoff_base_seconds=max(0.0, float(os.getenv("BACKOFF_BASE_SECONDS", "1.0"))),
            knowledge_base_dir=os.getenv("KNOWLEDGE_BASE_DIR", "knowledge_base").strip(),
            rag_top_k=max(1, int(os.getenv("RAG_TOP_K", "3"))),
            feedback_top_k=max(0, int(os.getenv("FEEDBACK_TOP_K", "2"))),
            llm_provider=os.getenv("LLM_PROVIDER", "auto").strip().lower(),
            llm_api_key=(
                os.getenv("LLM_API_KEY", "").strip()
                or os.getenv("OPENAI_API_KEY", "").strip()
            ),
            llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/"),
            llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini").strip(),
            llm_timeout_seconds=float(os.getenv("LLM_TIMEOUT_SECONDS", "20")),
            llm_reasoning_effort=os.getenv("LLM_REASONING_EFFORT", "").strip().lower(),
            llm_max_body_chars=max(400, int(os.getenv("LLM_MAX_BODY_CHARS", "4000"))),
            llm_min_request_interval_seconds=max(
                0.0, float(os.getenv("LLM_MIN_REQUEST_INTERVAL_SECONDS", "0.0"))
            ),
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            slack_webhook_url=os.getenv("SLACK_WEBHOOK_URL", "").strip(),
            discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
            webhook_timeout_seconds=float(os.getenv("WEBHOOK_TIMEOUT_SECONDS", "8")),
            allow_private_webhooks=_env_bool("ALLOW_PRIVATE_WEBHOOKS", False),
            webhook_secret=os.getenv("WEBHOOK_SECRET", "").strip(),
            admin_api_key=os.getenv("ADMIN_API_KEY", "").strip(),
            encryption_key=os.getenv("ENCRYPTION_KEY", "").strip(),
            public_sandbox_readonly=_env_bool("PUBLIC_SANDBOX_READONLY", False),
            public_workspace_signup=_env_bool("PUBLIC_WORKSPACE_SIGNUP", False),
            rate_limit_enabled=_env_bool("RATE_LIMIT_ENABLED", True),
            trusted_proxy_cidrs=os.getenv("TRUSTED_PROXY_CIDRS", cls.trusted_proxy_cidrs),
            trust_edge_ip_headers=_env_bool("TRUST_EDGE_IP_HEADERS", False),
            rate_limit_intake_per_min=max(1, int(os.getenv("RATE_LIMIT_INTAKE_PER_MIN", "30"))),
            rate_limit_workspaces_per_hour=max(
                1, int(os.getenv("RATE_LIMIT_WORKSPACES_PER_HOUR", "5"))
            ),
            github_webhook_secret=os.getenv("GITHUB_WEBHOOK_SECRET", "").strip(),
            github_token=os.getenv("GITHUB_TOKEN", "").strip(),
            github_target_repo=os.getenv("GITHUB_TARGET_REPO", "").strip(),
            resend_api_key=os.getenv("RESEND_API_KEY", "").strip(),
            actions_dry_run=_env_bool("ACTIONS_DRY_RUN", False),
            email_from_address=(
                os.getenv("EMAIL_FROM_ADDRESS", "").strip()
                or os.getenv("SMTP_FROM_EMAIL", "").strip()
                or "SiftPane <siftpane@siftpane.local>"
            ),
            smtp_host=os.getenv("SMTP_HOST", "").strip(),
            smtp_port=int(os.getenv("SMTP_PORT", "587")),
            smtp_username=(
                os.getenv("SMTP_USERNAME", "").strip()
                or os.getenv("SMTP_USER", "").strip()
            ),
            smtp_password=(
                os.getenv("SMTP_PASSWORD", "").strip()
                or os.getenv("SMTP_PASS", "").strip()
            ),
            gmail_imap_host=(
                os.getenv("GMAIL_IMAP_HOST", "imap.gmail.com").strip() or "imap.gmail.com"
            ),
            gmail_imap_port=int(os.getenv("GMAIL_IMAP_PORT", "993")),
            gmail_imap_user=gmail_user,
            gmail_imap_app_password=os.getenv("GMAIL_IMAP_APP_PASSWORD", "").strip(),
            gmail_imap_folder=os.getenv("GMAIL_IMAP_FOLDER", "INBOX").strip() or "INBOX",
            gmail_poll_limit=max(1, int(os.getenv("GMAIL_POLL_LIMIT", "10"))),
            gmail_poll_unread_only=_env_bool("GMAIL_POLL_UNREAD_ONLY", True),
            gmail_auto_send_smtp=_env_bool("GMAIL_AUTO_SEND_SMTP", False),
            gmail_auto_sync_interval_seconds=gmail_auto_sync_interval,
        )
