"""Application settings, read from environment variables (prefix CARELINE_)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CARELINE_", env_file=".env", extra="ignore")

    env: Literal["development", "test", "staging", "production"] = "development"
    service_name: str = "careline-api"

    # Storage
    database_url: str = "mysql+asyncmy://careline:careline@127.0.0.1:3306/careline"
    redis_url: str = "redis://127.0.0.1:6379/0"

    # Login bridge (tokens signed by Laravel)
    jwt_issuer: str = "dosevana"
    jwt_audience: str = "careline"
    jwt_algorithms: list[str] = ["RS256"]
    jwks_url: str | None = None  # Laravel publishes its public keys here
    jwt_public_key_pem: str | None = None  # alternative for dev and tests
    jwt_leeway_seconds: int = 10
    staff_requires_mfa: bool = True

    # Laravel internal API
    laravel_base_url: str = "http://127.0.0.1:8001"
    laravel_hmac_secret: str = "dev-only-change-me"
    laravel_timeout_seconds: float = 5.0
    # Secret Laravel uses to sign calls to /internal/*
    internal_hmac_secret: str = "dev-only-change-me-too"

    # Browser
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:5174", "http://localhost:8001"]
    widget_public_url: str = "http://localhost:5173"
    inbox_public_url: str = "http://localhost:5174"
    public_api_url: str = "http://localhost:8000"  # used for dev file links
    # Laravel user who gets urgent alerts outside office hours (plan.md section 5).
    oncall_notify_user_id: int | None = None

    # Realtime
    ws_ticket_ttl_seconds: int = 30
    ws_reauth_seconds: int = 300
    presence_ttl_seconds: int = 60

    # Guests
    guest_token_ttl_days: int = 30
    guest_resume_ttl_hours: int = 24
    turnstile_secret: str | None = None

    # Conversations
    max_message_length: int = 5000
    auto_close_hours: int = 48
    offline_alert_delay_seconds: float = 120
    agent_away_grace_seconds: int = 180

    # Office hours (support team)
    office_timezone: str = "America/New_York"
    office_days: list[int] = [0, 1, 2, 3, 4]  # Monday = 0
    office_open: str = "09:00"
    office_close: str = "17:00"

    # Files
    storage_backend: Literal["local", "s3"] = "local"
    local_storage_dir: str = "./var/uploads"
    s3_bucket: str | None = None
    s3_region: str | None = None
    file_url_ttl_seconds: int = 300
    file_signing_secret: str = "dev-only-file-secret"
    max_upload_bytes: int = 10 * 1024 * 1024
    allowed_mime_types: list[str] = ["image/png", "image/jpeg", "image/gif", "application/pdf"]
    clamd_host: str | None = None
    clamd_port: int = 3310
    # Only for local development: treat files as clean when no scanner is set up.
    dev_skip_scan: bool = False

    # Rate limits (per minute unless stated)
    rate_messages_per_minute: int = 30
    rate_guest_creates_per_hour: int = 5
    rate_tickets_per_minute: int = 30

    # AI
    ai_provider: Literal["fake", "openai"] = "fake"
    ai_baa_confirmed: bool = False  # must be true to use a real provider
    ai_model: str = "gpt-4.1-mini"
    ai_api_key: str | None = None
    ai_base_url: str = "https://api.openai.com/v1"
    ai_timeout_seconds: float = 20.0
    ai_debounce_seconds: float = 2.0
    ai_max_turns_per_conversation: int = 12
    ai_prompt_version: str = "2026-12-23.1"

    # Background jobs
    job_backend: Literal["inprocess", "celery"] = "inprocess"
    run_outbox_relay_in_process: bool = True
    outbox_poll_seconds: float = 0.5

    # Observability
    log_level: str = "INFO"
    otel_endpoint: str | None = None

    request_id_header: str = Field(default="X-Request-ID")

    @property
    def is_production(self) -> bool:
        return self.env == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
