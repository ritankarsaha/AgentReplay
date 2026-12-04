from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Celery's own default; kept explicit so settings, producer and worker agree.
DEFAULT_QUEUE_NAME = "celery"
DEFAULT_DATABASE_URL = "postgresql+asyncpg://agentreplay:agentreplay@localhost:5432/agentreplay"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-4-6"
# Free NIM endpoint, same one `examples/resume_bot.py`/`examples/langgraph_demo.py`
# use as an Anthropic stand-in when no real key is available (PROGRESS.md
# Blockers) — the classifier (chunk 3.6) supports the same swap, since
# CLAUDE.md's NIM cost-cutting track explicitly scopes itself to "the
# CLASSIFIER ONLY (3.6)".
DEFAULT_NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_NIM_MODEL = "meta/llama-3.1-70b-instruct"
DEFAULT_ASSERTION_SPEC_NIM_MODEL = "meta/llama-3.1-8b-instruct"
DEFAULT_META_BASE_URL = "https://api.meta.ai/v1"
DEFAULT_META_MODEL = "muse-spark-1.3"

# Resolve relative to this file (ingest/app/config.py -> ingest/.env) so
# Settings() works regardless of the process's current working directory.
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class Settings(BaseSettings):
    """Ingest API configuration, loaded from env vars / `ingest/.env`.

    All env vars are prefixed `AGENTREPLAY_INGEST_`, e.g.
    `AGENTREPLAY_INGEST_DATABASE_URL`. Other env vars (e.g. the root `.env`'s
    `SUPABASE_*` keys) are ignored rather than rejected.
    """

    model_config = SettingsConfigDict(
        env_prefix="AGENTREPLAY_INGEST_", env_file=ENV_FILE, extra="ignore"
    )

    database_url: str = DEFAULT_DATABASE_URL
    environment: str = "development"

    # SQL echo is useful for local debugging, never in prod.
    sql_echo: bool = False

    database_ssl_mode: str = "require"

    cors_origins: str = "http://localhost:3000"

    # Shared secret the Next.js viewer (server-side only) presents to act on
    # behalf of a signed-in user: it authenticates as this token plus
    # `X-Viewer-Email` (verified by Auth.js) and optionally `X-Project-Id`.
    # Unset = viewer delegation disabled (project API keys still work).
    viewer_service_token: Optional[str] = None

    # Public-use guard rails (see app/security.py: in-process limiter).
    max_request_bytes: int = 5_000_000
    max_spans_per_batch: int = 1000
    ingest_rate_limit_per_min: int = 600
    llm_rate_limit_per_hour: int = 30
    max_projects_per_user: int = 5

    # Celery + classifier (chunk 3.6, CLAUDE.md §3.6). `redis_url` doubles as
    # both Celery broker and result backend — one moving part, not two.
    redis_url: str = DEFAULT_REDIS_URL

    # "sonnet" (default, matches CLAUDE.md §3.6's "Sonnet + MAST taxonomy"),
    # "meta" (Muse Spark, CLAUDE1.md), or "nim" (CLAUDE.md §5 NIM cost-cutting track, scoped to the classifier
    # only). Swappable purely via config — no code change, per that track's
    # own `CLASSIFIER_BACKEND=sonnet|nim` flag (N.2).
    classifier_backend: str = "sonnet"
    anthropic_api_key: Optional[str] = None
    anthropic_model: str = DEFAULT_ANTHROPIC_MODEL
    nim_api_key: Optional[str] = None
    nim_base_url: str = DEFAULT_NIM_BASE_URL
    nim_model: str = DEFAULT_NIM_MODEL

    # `assertion_spec_meta_api_key` falls back to `meta_api_key` when unset.
    meta_api_key: Optional[str] = None
    meta_base_url: str = DEFAULT_META_BASE_URL
    meta_model: str = DEFAULT_META_MODEL

    meta_credit_budget_usd: float = 150.0

    assertion_spec_backend: str = "anthropic"
    assertion_spec_nim_api_key: Optional[str] = None
    assertion_spec_nim_model: str = DEFAULT_ASSERTION_SPEC_NIM_MODEL
    assertion_spec_meta_api_key: Optional[str] = None

    # --- Observability (docs/observability.md is the contract) --------------
    # Bearer token for `GET /metrics`. Unset/empty = the endpoint does not
    # exist (404), so a default deploy never exposes metrics by accident.
    metrics_token: Optional[str] = None

    # "json" (one allowlisted-field object per line; production) or "text"
    # (human-readable; local dev). Never changes WHICH fields are logged.
    log_format: Literal["json", "text"] = "json"
    log_level: str = "INFO"

    # Celery queue the classifier tasks are routed to; also the Redis list the
    # queue-depth gauge measures. Wired into `celery_app` so the two can't drift.
    queue_name: str = DEFAULT_QUEUE_NAME

    # Per-dependency budget for `/readyz` (DB `SELECT 1`, Redis `PING`). Must
    # stay under the Fly http check's 5s timeout, hence the upper bound.
    readiness_timeout_s: float = Field(default=2.0, gt=0, le=4.0)

    # How long a sampled queue depth is reused, so scrapes can't hammer Redis.
    queue_depth_cache_s: float = Field(default=5.0, ge=0, le=60.0)

    @field_validator("metrics_token", mode="before")
    @classmethod
    def _blank_token_is_unset(cls, value: object) -> object:
        # `.env.example` ships `METRICS_TOKEN=` (empty string); treat that and
        # whitespace as "not configured" instead of an empty bearer secret.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalise_log_level(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        level = value.strip().upper()
        if level not in {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}:
            raise ValueError(f"log_level must be one of CRITICAL/ERROR/WARNING/INFO/DEBUG, got {value!r}")
        return level

    @property
    def metrics_enabled(self) -> bool:
        return self.metrics_token is not None

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def classifier_configured(self) -> bool:
        """Whether enough config exists to actually call a model.

        `routers/spans.py` checks this before enqueueing a classification
        task — a missing key is a normal, expected local-dev state (no
        `ANTHROPIC_API_KEY` available yet, see PROGRESS.md Blockers), not an
        error worth crashing ingestion over.
        """
        if self.classifier_backend == "nim":
            return bool(self.nim_api_key)
        if self.classifier_backend == "meta":
            return bool(self.meta_api_key)
        return bool(self.anthropic_api_key)

    @property
    def assertion_spec_configured(self) -> bool:
        """Whether enough config exists to actually generate an assertion spec."""
        if self.assertion_spec_backend == "nim":
            return bool(self.assertion_spec_nim_api_key)
        if self.assertion_spec_backend == "meta":
            return bool(self.assertion_spec_meta_api_key or self.meta_api_key)
        return bool(self.anthropic_api_key)


def get_settings() -> Settings:
    return Settings()
