from __future__ import annotations

from pathlib import Path
from typing import Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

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
    ingest_ip_rate_limit_per_min: int = 1200
    api_rate_limit_per_min: int = 300
    api_ip_rate_limit_per_min: int = 600
    llm_rate_limit_per_hour: int = 30
    llm_ip_rate_limit_per_hour: int = 60
    auth_fail_ip_rate_limit_per_min: int = 60
    max_projects_per_user: int = 5
    rate_limit_redis_prefix: str = "agentreplay:rl:v1"
    rate_limit_failure_policy: str = "fail_closed"
    rate_limit_redis_timeout_s: float = 1.0
    trusted_proxies: str = ""
    llm_daily_spend_cap_usd: float = 10.0
    llm_daily_unpriced_call_cap: int = 20
    llm_unpriced_model_policy: str = "cap_calls"
    llm_spend_reserve_output_tokens: int = 128
    llm_spend_reserve_usd: Optional[float] = None
    plan_quotas_json: Optional[str] = None
    model_prices_json: Optional[str] = None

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

    @field_validator("rate_limit_failure_policy")
    @classmethod
    def _validate_failure_policy(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in ("fail_closed", "fail_open"):
            raise ValueError("rate_limit_failure_policy must be 'fail_closed' or 'fail_open'")
        return normalized

    @field_validator("llm_unpriced_model_policy")
    @classmethod
    def _validate_unpriced_model_policy(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in ("cap_calls", "block"):
            raise ValueError("llm_unpriced_model_policy must be 'cap_calls' or 'block'")
        return normalized

    @property
    def trusted_proxy_list(self) -> list[str]:
        return [proxy.strip() for proxy in self.trusted_proxies.split(",") if proxy.strip()]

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
