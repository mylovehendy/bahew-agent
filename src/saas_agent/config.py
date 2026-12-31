"""Central configuration for the Multi-App AI Agent Server.

Enforces PostgreSQL and Redis for both local development and production.
SQLite is explicitly prohibited.
"""

from __future__ import annotations

import base64
import hashlib
from functools import lru_cache
from typing import Any, Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

_PRODUCTION_ENVIRONMENTS = frozenset({"production", "prod"})
MIN_PRODUCTION_SECRET_LENGTH = 32
MIN_PRODUCTION_SUPERADMIN_PASSWORD_LENGTH = 12

# Built-in platform gateway settings are managed exclusively in PostgreSQL
# (`platform_gateway_settings`) via /admin/platform-gateways and must not be
# loaded from environment variables or `.env` files.
PLATFORM_GATEWAY_SETTING_KEYS: frozenset[str] = frozenset(
    {
        # LLM (17)
        "default_model_provider",
        "default_model_name",
        "default_reasoning_effort",
        "default_reasoning_summary",
        "openai_api_base",
        "openai_api_key",
        "openai_api_fallbacks",
        "google_api_base",
        "google_api_key",
        "google_api_fallbacks",
        "anthropic_api_base",
        "anthropic_api_key",
        "anthropic_api_fallbacks",
        "deepseek_api_base",
        "deepseek_api_key",
        "deepseek_api_fallbacks",
        "llm_gateway_cooldown_seconds",
        # Media (14)
        "image_gateway_base_url",
        "image_gateway_api_key",
        "image_gateway_fallbacks",
        "default_image_model",
        "image_request_timeout_seconds",
        "video_gateway_base_url",
        "video_gateway_api_key",
        "video_gateway_fallbacks",
        "default_video_model",
        "apimart_webhook_base_url",
        "apimart_webhook_secrets",
        "media_gateway_cooldown_seconds",
        "media_task_poll_interval_seconds",
        "media_task_timeout_seconds",
        # Embedding (4)
        "embedding_provider",
        "embedding_model",
        "embedding_api_base",
        "embedding_api_key",
        # Speech & Sandbox (4)
        "dashscope_api_base",
        "dashscope_api_key",
        "elevenlabs_api_key",
        "e2b_api_key",
        # Payment Gateways - DB-only (18)
        "billing_usd_cny_rate",
        "billing_order_expire_minutes",
        "alipay_enabled",
        "alipay_app_id",
        "alipay_gateway_url",
        "alipay_seller_id",
        "alipay_app_private_key",
        "alipay_public_key",
        "wechat_pay_enabled",
        "wechat_pay_app_id",
        "wechat_pay_mch_id",
        "wechat_pay_gateway_url",
        "wechat_pay_merchant_certificate_serial_no",
        "wechat_pay_merchant_private_key",
        "wechat_pay_api_v3_key",
        "wechat_pay_platform_certificate_serial_no",
        "wechat_pay_platform_public_key",
        "stripe_allow_cn_wallets",
    }
)

# Payment gateway keys that remain allowed from `.env` / init kwargs as baseline
# fallbacks for backwards compatibility, while DB rows override them at runtime.
PLATFORM_GATEWAY_ENV_FALLBACK_KEYS: frozenset[str] = frozenset(
    {
        "billing_checkout_base_url",
        "stripe_secret_key",
        "stripe_webhook_secret",
    }
)

PLATFORM_GATEWAY_MANAGED_KEYS: frozenset[str] = (
    PLATFORM_GATEWAY_SETTING_KEYS | PLATFORM_GATEWAY_ENV_FALLBACK_KEYS
)


class _ExcludeFieldsSettingsSource(PydanticBaseSettingsSource):
    """Wraps a settings source and hides excluded fields from env/dotenv/file loading."""

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        inner: PydanticBaseSettingsSource,
        excluded_fields: frozenset[str],
    ) -> None:
        super().__init__(settings_cls)
        self._inner = inner
        self._excluded_fields = excluded_fields

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        if field_name in self._excluded_fields:
            return None, field_name, False
        return self._inner.get_field_value(field, field_name)

    def __call__(self) -> dict[str, Any]:
        data = dict(self._inner())
        for key in self._excluded_fields:
            data.pop(key, None)
        return data

# Secret values that have been published in this repository (code defaults,
# docker-compose fallbacks, .env.example). They must never be used in production.
KNOWN_INSECURE_SECRETS = frozenset(
    {
        "prod-grade-multi-tenant-jwt-secret-key-change-in-prod-2026",
        "saas-agent-master-encryption-secret-2026",
        "prod-docker-multi-tenant-jwt-secret-key-2026",
        "prod-docker-master-byok-encryption-key-2026",
        "change-me-generate-at-least-32-random-chars-jwt",
        "change-me-generate-at-least-32-random-chars-master",
        "change-me",
    }
)


def _split_secret_ring(raw: str) -> list[str]:
    """Split a comma-separated secret ring into stripped non-empty entries (primary first)."""
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


class Settings(BaseSettings):
    """Application settings loaded from environment variables or .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="SAAS_AGENT_",
        case_sensitive=False,
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Keep init kwargs intact while blocking env/.env/file sources for DB-managed gateways."""
        return (
            init_settings,
            _ExcludeFieldsSettingsSource(settings_cls, env_settings, PLATFORM_GATEWAY_SETTING_KEYS),
            _ExcludeFieldsSettingsSource(settings_cls, dotenv_settings, PLATFORM_GATEWAY_SETTING_KEYS),
            _ExcludeFieldsSettingsSource(
                settings_cls, file_secret_settings, PLATFORM_GATEWAY_SETTING_KEYS
            ),
        )

    app_name: str = "Multi-App AI Agent Server"
    environment: str = "development"
    debug: bool = False
    host: str = "0.0.0.0"
    port: int = 8080
    cors_allow_origins: list[str] = Field(default_factory=list)

    # PostgreSQL is mandatory in both dev and production (No SQLite allowed).
    database_url: str = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/saasagent"
    db_pool_size: int = 20
    db_max_overflow: int = 10
    adk_db_pool_size: int = 10
    adk_db_max_overflow: int = 5
    db_echo: bool = False

    # Redis is mandatory in both dev and production.
    redis_url: str = "redis://127.0.0.1:6379/0"
    redis_stream_ttl_seconds: int = 86400  # 24 hours retention in Redis Streams
    redis_stream_maxlen: int = 10000

    # Worker, Run Lease & P2 Quota Configuration
    worker_id: str = "worker-primary-01"
    enable_background_workers: bool = True
    schema_init_mode: str = "auto"  # auto | alembic_only
    run_lease_ttl_seconds: int = 15
    run_heartbeat_interval_seconds: int = 5
    recovery_sweep_interval_seconds: int = 10
    default_run_execution_timeout_seconds: int = 300
    default_storage_quota_bytes: int = 100 * 1024 * 1024  # 100 MiB per app

    # Authentication & Cryptography
    jwt_secret_key: str = "prod-grade-multi-tenant-jwt-secret-key-change-in-prod-2026"
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 1440
    platform_jwt_access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 30
    email_verification_expire_minutes: int = 1440
    password_reset_expire_minutes: int = 30
    oidc_jwks_url: Optional[str] = None
    oidc_audience: Optional[str] = None
    oidc_issuer: Optional[str] = None
    oidc_jwks_cache_seconds: int = 300
    ws_ticket_ttl_seconds: int = 60

    # Platform Email Delivery (noop | smtp | webhook)
    email_backend: str = "noop"
    email_from_address: str = "noreply@saasagent.local"
    smtp_host: Optional[str] = None
    smtp_port: int = 587
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_use_tls: bool = True
    email_webhook_url: Optional[str] = None

    # Billing & Stripe Checkout / Webhook Verification
    billing_require_verified_payment: bool = False
    stripe_secret_key: Optional[str] = None
    stripe_webhook_secret: Optional[str] = None
    stripe_webhook_tolerance_seconds: int = 300
    billing_checkout_base_url: str = "http://localhost:8080"
    stripe_allow_cn_wallets: bool = False

    # DB-managed Payment Gateway Settings (Alipay RSA2 + WeChat Pay v3 + FX)
    billing_usd_cny_rate: float = 7.2
    billing_order_expire_minutes: int = 30
    alipay_enabled: bool = False
    alipay_app_id: Optional[str] = None
    alipay_gateway_url: str = "https://openapi.alipay.com/gateway.do"
    alipay_seller_id: Optional[str] = None
    alipay_app_private_key: Optional[str] = None
    alipay_public_key: Optional[str] = None
    wechat_pay_enabled: bool = False
    wechat_pay_app_id: Optional[str] = None
    wechat_pay_mch_id: Optional[str] = None
    wechat_pay_gateway_url: str = "https://api.mch.weixin.qq.com"
    wechat_pay_merchant_certificate_serial_no: Optional[str] = None
    wechat_pay_merchant_private_key: Optional[str] = None
    wechat_pay_api_v3_key: Optional[str] = None
    wechat_pay_platform_certificate_serial_no: Optional[str] = None
    wechat_pay_platform_public_key: Optional[str] = None

    # Developer Shared Wallet Trial Credits & Registration Anti-Abuse
    developer_trial_credits_micros: int = 1_000_000  # $1.00 shared trial credit per developer
    developer_trial_expire_days: int = 30
    developer_trial_rpm_limit: int = 10
    developer_trial_daily_token_limit: int = 200_000
    developer_trial_allowed_model_patterns: list[str] = Field(
        default_factory=lambda: [
            "*flash*",
            "*mini*",
            "*haiku*",
            "*lite*",
            "*nano*",
            "*small*",
            "*turbo*",
            "deepseek-chat",
            "gemma*",
            "mock*",
        ]
    )
    developer_trial_block_platform_media: bool = True
    registration_block_disposable_emails: bool = True
    registration_trial_max_per_ip: int = 3
    turnstile_secret_key: Optional[str] = None
    turnstile_site_key: Optional[str] = None

    # Master key for app BYOK AES-GCM / Fernet encryption
    master_encryption_key: str = "saas-agent-master-encryption-secret-2026"
    # Optional dedicated secret for ADK ToolCallIntegrityPlugin HMAC signatures;
    # defaults to a domain-separated SHA-256 key derived from master_encryption_key.
    tool_integrity_hmac_key: Optional[str] = None

    # Platform operator credential for platform-level endpoints (e.g. POST /v1/apps).
    # Unset (default) disables those endpoints entirely.
    platform_admin_api_key: Optional[str] = None
    # Optional bootstrapped Platform Super Admin account (role='superadmin') synced on startup.
    platform_superadmin_email: Optional[str] = None
    platform_superadmin_password: Optional[str] = None
    platform_superadmin_display_name: str = "Platform Super Admin"

    # Default Platform LLM API Keys & Base URLs
    google_api_key: Optional[str] = None
    google_api_base: Optional[str] = None
    google_api_fallbacks: list[dict[str, Any]] = Field(default_factory=list)
    openai_api_key: Optional[str] = None
    openai_api_base: Optional[str] = None
    openai_api_fallbacks: list[dict[str, Any]] = Field(default_factory=list)
    anthropic_api_key: Optional[str] = None
    anthropic_api_base: Optional[str] = None
    anthropic_api_fallbacks: list[dict[str, Any]] = Field(default_factory=list)
    deepseek_api_key: Optional[str] = None
    deepseek_api_base: Optional[str] = None
    deepseek_api_fallbacks: list[dict[str, Any]] = Field(default_factory=list)
    llm_gateway_cooldown_seconds: int = 60
    default_model_provider: str = "gemini"
    default_model_name: str = "gemini-2.5-flash"
    # Monotonic runtime counter bumped whenever DB-managed platform gateway settings reload.
    platform_gateway_config_version: int = 0
    allow_mock_model_fallback: Optional[bool] = None
    default_reasoning_effort: Optional[str] = "low"
    default_reasoning_summary: Optional[str] = "concise"
    model_waiting_heartbeat_seconds: float = 2.0
    llm_stream_max_retries: int = 2
    llm_stream_retry_initial_delay_seconds: float = 0.8
    llm_stream_retry_max_delay_seconds: float = 4.0

    # Native ADK Skills, Plugins, MCP, CodeExecutor & App Configs
    skills_dir: Optional[str] = None
    allow_stdio_mcp_servers: bool = False
    allow_private_mcp_urls: bool = False
    allow_private_webhook_urls: bool = False
    allow_skill_script_execution: bool = False
    skill_code_executor: str = "none"  # none | unsafe_local | built_in | container
    allow_bash_tool: bool = False
    allow_local_environment: bool = False
    allow_container_code_executor: bool = False
    e2b_api_key: Optional[str] = None
    sandbox_default_backend: str = "e2b"
    sandbox_default_image: str = "base"
    sandbox_default_ttl_seconds: int = 600
    sandbox_max_ttl_seconds: int = 3600
    sandbox_default_command_timeout_seconds: int = 60
    sandbox_max_command_timeout_seconds: int = 300
    sandbox_max_active_per_app: int = 20
    sandbox_max_active_per_user: int = 5
    sandbox_reaper_interval_seconds: int = 30
    sandbox_max_output_chars: int = 30_000
    sandbox_max_file_bytes: int = 10 * 1024 * 1024
    sandbox_local_root: Optional[str] = None
    sandbox_allow_network: bool = True
    sandbox_allow_pip_install: bool = True
    sandbox_blocked_command_patterns: list[str] = Field(default_factory=list)
    sandbox_default_cpu_count: Optional[int] = None
    sandbox_default_memory_mb: Optional[int] = None
    sandbox_e2b_cost_micros_per_minute: int = 1000
    default_plugins: list[str] = Field(default_factory=list)
    default_events_compaction: Optional[dict[str, Any]] = None
    default_context_cache: Optional[dict[str, Any]] = None
    default_max_llm_calls: int = 50
    hard_max_llm_calls: int = 200
    default_get_session_recent_events: Optional[int] = None
    agent_blueprint_cache_size: int = 128
    allowed_scoped_state_keys: list[str] = Field(default_factory=list)

    # A2UI (Agent-to-UI) Protocol & Dynamic Catalog Defaults
    a2ui_default_protocol_version: str = "1.0"
    a2ui_default_inference_format: str = "direct_json"  # direct_json | express
    a2ui_allow_custom_catalog_paths: bool = False
    a2ui_catalog_root: Optional[str] = None

    # Media Generation Gateways (Image + Video LRO) & User Credits
    image_gateway_base_url: Optional[str] = None
    image_gateway_api_key: Optional[str] = None
    image_gateway_fallbacks: list[dict[str, Any]] = Field(default_factory=list)
    default_image_model: str = "gpt-image-2"
    image_request_timeout_seconds: float = 120.0
    video_gateway_base_url: Optional[str] = None
    video_gateway_api_key: Optional[str] = None
    video_gateway_fallbacks: list[dict[str, Any]] = Field(default_factory=list)
    default_video_model: str = "MiniMax-H3-Lite"
    apimart_webhook_base_url: Optional[str] = None
    apimart_webhook_secrets: list[str] = Field(default_factory=list)
    media_gateway_cooldown_seconds: int = 60
    media_task_poll_interval_seconds: float = 8.0
    media_task_timeout_seconds: int = 900
    media_signed_url_ttl_seconds: int = 3600
    credit_usd_micros_rate: int = 1000
    default_user_signup_credits: int = 0

    # Live BIDI Streaming Limits & Optional Speech Provider Keys
    live_max_concurrent_per_app: int = 10
    live_max_concurrent_per_user: int = 2
    live_default_idle_timeout_seconds: float = 300.0
    live_max_idle_timeout_seconds: float = 1800.0
    live_max_session_duration_seconds: float = 3600.0
    live_max_input_queue_size: int = 256
    live_max_binary_frame_bytes: int = 512 * 1024
    live_default_session_resumption: bool = True
    elevenlabs_api_key: Optional[str] = None
    dashscope_api_key: Optional[str] = None
    dashscope_api_base: Optional[str] = None

    # Dynamic Multi-Agent Delegation Limits (spawn_subagent & call_registered_agent)
    delegation_enabled: bool = True
    delegation_default_max_depth: int = 3
    delegation_hard_max_depth: int = 8
    delegation_default_max_concurrency: int = 4
    delegation_hard_max_concurrency: int = 16
    delegation_default_max_total_per_run: int = 16
    delegation_hard_max_total_per_run: int = 64
    delegation_default_timeout_seconds: float = 60.0
    delegation_hard_max_timeout_seconds: float = 300.0
    delegation_default_subagent_max_tokens: int = 20000
    delegation_default_max_tokens_per_run: int = 100000
    delegation_default_max_llm_calls_per_subagent: int = 12
    delegation_default_reasoning_effort: Optional[str] = "low"

    # File & Artifact Object Storage Backend (postgres default for full backward compatibility)
    artifact_storage_backend: str = "postgres"  # postgres | filesystem | s3 | gcs
    artifact_filesystem_root: Optional[str] = None
    artifact_s3_bucket: Optional[str] = None
    artifact_s3_prefix: str = "artifacts"
    artifact_s3_endpoint_url: Optional[str] = None
    artifact_gcs_bucket: Optional[str] = None
    max_upload_bytes: int = 10 * 1024 * 1024  # 10 MiB per file upload

    # Memory Engine Backend, Embedding & Async Extraction
    memory_backend: str = "postgres"  # postgres | in_memory | vertex_rag | vertex_memory_bank
    memory_search_top_k: int = 8
    memory_agent_scope: str = "shared"  # shared | agent_boost | agent_strict
    vertex_rag_corpus: Optional[str] = None
    vertex_memory_bank_project: Optional[str] = None
    vertex_memory_bank_location: Optional[str] = None
    vertex_agent_engine_id: Optional[str] = None
    embedding_provider: str = "local"  # local | gemini | openai | openai_compatible | litellm
    embedding_model: Optional[str] = None
    embedding_api_key: Optional[str] = None
    embedding_api_base: Optional[str] = None
    memory_extraction_mode: str = "llm"  # rule | llm
    memory_auto_consolidate: bool = True
    memory_async_background: bool = True
    kb_search_default_top_k: int = 8
    kb_expand_neighbor_chunks: bool = True
    kb_enable_multimodal_ocr: bool = True

    # Native ADK OpenTelemetry, Metrics & Tracing Configuration
    otel_enabled: bool = True
    otel_capture_content: str = "NO_CONTENT"  # NO_CONTENT | SPAN_ONLY | EVENT_ONLY | SPAN_AND_EVENT
    otel_experimental_telemetry: bool = False
    otel_semconv_stability: Optional[str] = None  # stable | experimental
    otel_experimental_features: list[str] = Field(default_factory=list)
    metrics_auth_token: Optional[str] = None

    @field_validator("default_events_compaction", "default_context_cache", mode="before")
    @classmethod
    def normalize_optional_json_dict(cls, value: Any) -> Any:
        """Normalize empty env strings to None for optional JSON dict settings."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("platform_superadmin_email", "platform_superadmin_password", mode="before")
    @classmethod
    def normalize_optional_superadmin_str(cls, value: Any) -> Any:
        """Normalize empty env strings to None so blank env entries disable superadmin bootstrap."""
        if value == "":
            return None
        return value

    @field_validator("apimart_webhook_secrets", mode="before")
    @classmethod
    def normalize_webhook_secrets(cls, value: Any) -> list[str]:
        """Accept either a JSON list or a comma-separated string of webhook signing secrets."""
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                import json

                parsed = json.loads(stripped)
                return [str(item).strip() for item in parsed if str(item).strip()]
            return [part.strip() for part in stripped.split(",") if part.strip()]
        if isinstance(value, (list, tuple, set)):
            return [str(item).strip() for item in value if str(item).strip()]
        return [str(value).strip()] if str(value).strip() else []

    @field_validator("default_events_compaction")
    @classmethod
    def validate_default_events_compaction(
        cls, value: Optional[dict[str, Any]]
    ) -> Optional[dict[str, Any]]:
        """Validate server-wide default_events_compaction eagerly at startup."""
        if value is None or (isinstance(value, dict) and not value):
            return None
        from saas_agent.agent_runtime.agent_spec import EventsCompactionSpec

        EventsCompactionSpec.model_validate(value)
        return value

    @field_validator("database_url")
    @classmethod
    def validate_postgres_url(cls, value: str) -> str:
        """Strictly forbid SQLite and enforce PostgreSQL."""
        lowered = value.lower().strip()
        if "sqlite" in lowered:
            raise ValueError(
                "SQLite is strictly prohibited. Use PostgreSQL (postgresql+asyncpg://...)."
            )
        if not (
            lowered.startswith("postgresql+asyncpg://")
            or lowered.startswith("postgresql://")
            or lowered.startswith("postgres://")
        ):
            raise ValueError(
                f"DATABASE_URL must be a PostgreSQL URL, got: {value}"
            )
        if lowered.startswith("postgres://"):
            value = "postgresql+asyncpg://" + value[len("postgres://") :]
        elif lowered.startswith("postgresql://"):
            value = "postgresql+asyncpg://" + value[len("postgresql://") :]
        return value

    @property
    def is_production(self) -> bool:
        return self.environment.strip().lower() in _PRODUCTION_ENVIRONMENTS

    @model_validator(mode="after")
    def validate_secrets(self) -> "Settings":
        """Refuse empty secrets everywhere, weak secrets in production, and mock LLM fallback in production."""
        if self.allow_mock_model_fallback is None:
            self.allow_mock_model_fallback = not self.is_production
        elif self.is_production and self.allow_mock_model_fallback:
            raise ValueError(
                "SAAS_AGENT_ALLOW_MOCK_MODEL_FALLBACK must be false in production"
            )

        secrets_to_check = {
            "jwt_secret_key": self.jwt_secret_key,
            "master_encryption_key": self.master_encryption_key,
        }
        for name, value in secrets_to_check.items():
            ring = _split_secret_ring(value)
            if not ring:
                raise ValueError(f"SAAS_AGENT_{name.upper()} must not be empty")
            if not self.is_production:
                continue
            for item in ring:
                if item in KNOWN_INSECURE_SECRETS:
                    raise ValueError(
                        f"SAAS_AGENT_{name.upper()} uses a published default value; "
                        "set a unique random secret for production"
                    )
                if len(item) < MIN_PRODUCTION_SECRET_LENGTH:
                    raise ValueError(
                        f"SAAS_AGENT_{name.upper()} must be at least "
                        f"{MIN_PRODUCTION_SECRET_LENGTH} characters in production"
                    )
        if self.platform_admin_api_key is not None:
            pa_val = self.platform_admin_api_key
            if not pa_val or not pa_val.strip():
                raise ValueError("SAAS_AGENT_PLATFORM_ADMIN_API_KEY must not be empty")
            if self.is_production:
                if pa_val in KNOWN_INSECURE_SECRETS:
                    raise ValueError(
                        "SAAS_AGENT_PLATFORM_ADMIN_API_KEY uses a published default value; "
                        "set a unique random secret for production"
                    )
                if len(pa_val) < MIN_PRODUCTION_SECRET_LENGTH:
                    raise ValueError(
                        "SAAS_AGENT_PLATFORM_ADMIN_API_KEY must be at least "
                        f"{MIN_PRODUCTION_SECRET_LENGTH} characters in production"
                    )
        if self.platform_superadmin_password is not None:
            pw = self.platform_superadmin_password
            if not pw or not pw.strip():
                raise ValueError("SAAS_AGENT_PLATFORM_SUPERADMIN_PASSWORD must not be empty")
            if self.is_production:
                if pw in KNOWN_INSECURE_SECRETS:
                    raise ValueError(
                        "SAAS_AGENT_PLATFORM_SUPERADMIN_PASSWORD uses a published default value; "
                        "set a unique strong password for production"
                    )
                if len(pw) < MIN_PRODUCTION_SUPERADMIN_PASSWORD_LENGTH:
                    raise ValueError(
                        "SAAS_AGENT_PLATFORM_SUPERADMIN_PASSWORD must be at least "
                        f"{MIN_PRODUCTION_SUPERADMIN_PASSWORD_LENGTH} characters in production"
                    )
        return self

    def master_encryption_keys(self) -> list[str]:
        """Return ordered master encryption keys (primary first) supporting zero-downtime rotation."""
        return _split_secret_ring(self.master_encryption_key)

    def derived_fernet_keys(self) -> list[bytes]:
        """Derive urlsafe base64 Fernet keys for every secret in `master_encryption_key`."""
        return [
            base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
            for secret in self.master_encryption_keys()
        ]

    def derived_fernet_key(self) -> bytes:
        """Derive the primary 32-byte urlsafe base64 Fernet key from master_encryption_key."""
        return self.derived_fernet_keys()[0]

    def jwt_verification_keys(self) -> list[str]:
        """Return ordered JWT verification keys (primary signing key first)."""
        return _split_secret_ring(self.jwt_secret_key)

    def jwt_signing_key(self) -> str:
        """Return the primary JWT signing key."""
        return self.jwt_verification_keys()[0]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings singleton."""
    return Settings()
