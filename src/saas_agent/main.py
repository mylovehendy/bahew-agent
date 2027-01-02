"""Main FastAPI Application Factory for the Multi-App AI Agent Server."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from google.adk.errors._invocation_not_found_error import InvocationNotFoundError
from google.adk.errors._session_persistence_error import SessionPersistenceError
from google.adk.errors._stale_session_error import StaleSessionError
from google.adk.errors.already_exists_error import AlreadyExistsError
from google.adk.errors.input_validation_error import InputValidationError
from google.adk.errors.not_found_error import NotFoundError
from google.adk.errors.session_not_found_error import SessionNotFoundError

from saas_agent.agent_runtime.artifact_service import create_artifact_service, create_blob_store
from saas_agent.agent_runtime.credential_service import PostgresCredentialService
from saas_agent.agent_runtime.runner_adapter import ADKRunnerAdapter
from saas_agent.agent_runtime.session_adapter import AppScopedSessionAdapter
from saas_agent.api_gateway.cors import DynamicCorsManager, DynamicCorsMiddleware
from saas_agent.api_gateway.rate_limit import AppRateLimiter
from saas_agent.api_gateway.routers import (
    admin_ui,
    agents,
    agui,
    apps,
    billing,
    blueprints,
    conversations,
    credentials,
    dashboard,
    files,
    knowledge,
    landing,
    media,
    memories,
    models,
    platform_auth,
    platform_cors,
    platform_gateways,
    routines,
    runs,
    sandboxes,
    tools,
    usage,
    users,
    webhooks,
    ws,
)
from saas_agent.config import Settings, get_settings
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.exceptions import (
    AuthenticationError,
    ConflictError,
    DomainError,
    InvalidStateTransitionError,
    PaymentRequiredError,
    PermissionDeniedError,
    QuotaExceededError,
    ResourceNotFoundError,
    UpstreamServiceError,
)
from saas_agent.domain.models import BusinessBase
from saas_agent.event_engine.event_store import EventEngine
from saas_agent.event_engine.webhooks import WebhookDispatcher
from saas_agent.infra.database import DatabaseManager, build_rls_setup_sql
from saas_agent.infra.email import create_email_sender
from saas_agent.infra.observability import ObservabilityMiddleware, configure_structured_logging
from saas_agent.infra.platform_gateway_config import PlatformGatewayConfigService
from saas_agent.infra.redis_client import RedisManager
from saas_agent.infra.retention import DataRetentionService
from saas_agent.memory_engine.knowledge_service import KnowledgeService
from saas_agent.memory_engine.postgres_memory_service import PostgresMemoryService
from saas_agent.media_engine.service import MediaGenerationService
from saas_agent.sandbox.manager import SandboxManager
from saas_agent.worker.executor import RunExecutionCoordinator
from saas_agent.worker.recovery import WorkerRecoveryManager
from saas_agent.worker.routines import RoutineScheduler


from sqlalchemy import text

async def init_database_schemas(db_manager: DatabaseManager) -> None:
    """Create and migrate business PostgreSQL tables and Row-Level Security policies idempotently."""
    async with db_manager.engine.begin() as conn:
        await conn.run_sync(BusinessBase.metadata.create_all)
        for ddl in (
            "ALTER TABLE apps ADD COLUMN IF NOT EXISTS owner_user_id UUID REFERENCES platform_users(id) ON DELETE SET NULL",
            "CREATE INDEX IF NOT EXISTS ix_apps_owner_user_id ON apps (owner_user_id)",
            "ALTER TABLE platform_users ADD COLUMN IF NOT EXISTS role VARCHAR(32) NOT NULL DEFAULT 'developer'",
            "ALTER TABLE agents ADD COLUMN IF NOT EXISTS plugins JSONB NOT NULL DEFAULT '[]'::jsonb",
            "ALTER TABLE agents ADD COLUMN IF NOT EXISTS publish_status VARCHAR(32) NOT NULL DEFAULT 'published'",
            "ALTER TABLE agents ADD COLUMN IF NOT EXISTS published_version INTEGER",
            "ALTER TABLE runs ADD COLUMN IF NOT EXISTS parent_run_id UUID REFERENCES runs(id) ON DELETE SET NULL",
            "ALTER TABLE runs ADD COLUMN IF NOT EXISTS resumed_by_run_id UUID",
            "ALTER TABLE runs ADD COLUMN IF NOT EXISTS client_thread_id VARCHAR(255)",
            "ALTER TABLE runs ADD COLUMN IF NOT EXISTS client_run_id VARCHAR(255)",
            "ALTER TABLE runs ADD COLUMN IF NOT EXISTS client_parent_run_id VARCHAR(255)",
            "ALTER TABLE runs ADD COLUMN IF NOT EXISTS adk_invocation_id VARCHAR(128)",
            "ALTER TABLE runs ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(255)",
            "ALTER TABLE runs ADD COLUMN IF NOT EXISTS idempotency_fingerprint VARCHAR(64)",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_runs_app_user_idempotency_key ON runs (app_id, user_id, idempotency_key) WHERE idempotency_key IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_runs_app_created ON runs (app_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_runs_queued_created ON runs (created_at) WHERE status = 'queued'",
            "CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_pending_retry ON webhook_deliveries (next_retry_at, created_at) WHERE status = 'pending'",
            "CREATE INDEX IF NOT EXISTS idx_usage_records_app_created ON usage_records (app_id, created_at)",
            "ALTER TABLE run_events ADD COLUMN IF NOT EXISTS outbox_published BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE run_events ADD COLUMN IF NOT EXISTS outbox_published_at TIMESTAMPTZ",
            "ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now()",
            "CREATE INDEX IF NOT EXISTS idx_audit_logs_app_created ON audit_logs (app_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_memories_content_fts ON memories USING GIN (to_tsvector('simple', content))",
            "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_content_fts ON knowledge_chunks USING GIN (to_tsvector('simple', content))",
            "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_metadata_gin ON knowledge_chunks USING GIN (metadata_json jsonb_path_ops)",
            "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_doc_idx ON knowledge_chunks (app_id, document_id, chunk_index)",
            "ALTER TABLE knowledge_bases ADD COLUMN IF NOT EXISTS embedding_provider VARCHAR(64)",
            "ALTER TABLE knowledge_bases ADD COLUMN IF NOT EXISTS embedding_model VARCHAR(200)",
            "ALTER TABLE knowledge_documents ADD COLUMN IF NOT EXISTS owner_user_id UUID",
            "ALTER TABLE knowledge_documents ADD COLUMN IF NOT EXISTS visibility VARCHAR(32) NOT NULL DEFAULT 'app'",
            "CREATE INDEX IF NOT EXISTS idx_knowledge_docs_owner ON knowledge_documents (app_id, owner_user_id)",
            "DROP INDEX IF EXISTS public.uq_media_gateway_bindings_global",
            "DROP INDEX IF EXISTS public.uq_media_gateway_bindings_app",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_gateway_bindings_global_v2 ON public.media_gateway_bindings (model_key, gateway_provider, upstream_model_name, COALESCE(api_base, ''), COALESCE(credential_provider, '')) WHERE app_id IS NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_media_gateway_bindings_app_v2 ON public.media_gateway_bindings (app_id, model_key, gateway_provider, upstream_model_name, COALESCE(api_base, ''), COALESCE(credential_provider, '')) WHERE app_id IS NOT NULL",
            "ALTER TABLE public.app_credentials ADD COLUMN IF NOT EXISTS name VARCHAR(80)",
            "ALTER TABLE public.app_credentials ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 100",
            "ALTER TABLE public.app_credentials ADD COLUMN IF NOT EXISTS model_map JSONB NOT NULL DEFAULT '{}'::jsonb",
            "ALTER TABLE public.app_credentials DROP CONSTRAINT IF EXISTS uq_app_credentials_provider",
            "DROP INDEX IF EXISTS public.uq_app_credentials_provider",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_app_credentials_provider_v2 ON public.app_credentials (app_id, provider, COALESCE(api_base, ''), COALESCE(name, ''))",
            "CREATE INDEX IF NOT EXISTS idx_app_credentials_app_provider_priority ON public.app_credentials (app_id, provider, priority, created_at)",
            "ALTER TABLE agents ALTER COLUMN memory_enabled SET DEFAULT TRUE",
            "ALTER TABLE platform_users ADD COLUMN IF NOT EXISTS canonical_email VARCHAR(255)",
            "ALTER TABLE platform_users ADD COLUMN IF NOT EXISTS trial_credit_claimed_at TIMESTAMPTZ",
            "ALTER TABLE platform_users ADD COLUMN IF NOT EXISTS register_ip VARCHAR(64)",
            "CREATE INDEX IF NOT EXISTS ix_platform_users_canonical_email ON platform_users (canonical_email)",
            "CREATE INDEX IF NOT EXISTS ix_platform_users_register_ip ON platform_users (register_ip)",
            "ALTER TABLE plans ADD COLUMN IF NOT EXISTS max_apps INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE plans ADD COLUMN IF NOT EXISTS monthly_run_limit INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE plans ADD COLUMN IF NOT EXISTS retention_days INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE plans ADD COLUMN IF NOT EXISTS sandbox_minutes_monthly INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE sandboxes ADD COLUMN IF NOT EXISTS used_byok BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE sandboxes ADD COLUMN IF NOT EXISTS metered_seconds INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE sandboxes ADD COLUMN IF NOT EXISTS cost_usd_micros BIGINT NOT NULL DEFAULT 0",
            "ALTER TABLE sandboxes ADD COLUMN IF NOT EXISTS billed_at TIMESTAMPTZ",
            "CREATE INDEX IF NOT EXISTS idx_sandboxes_app_created ON sandboxes (app_id, created_at)",
            *build_rls_setup_sql(),
        ):
            await conn.execute(text(ddl))
        has_trgm = (
            await conn.execute(
                text("SELECT 1 FROM pg_available_extensions WHERE name = 'pg_trgm'")
            )
        ).scalar()
        if has_trgm:
            for trgm_ddl in (
                "CREATE EXTENSION IF NOT EXISTS pg_trgm",
                "CREATE INDEX IF NOT EXISTS idx_memories_content_trgm ON memories USING GIN (content gin_trgm_ops)",
                "CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_content_trgm ON knowledge_chunks USING GIN (content gin_trgm_ops)",
            ):
                await conn.execute(text(trgm_ddl))
        has_vector = (
            await conn.execute(
                text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
            )
        ).scalar()
        if has_vector:
            for vec_ddl in (
                "CREATE EXTENSION IF NOT EXISTS vector",
                "ALTER TABLE memories ADD COLUMN IF NOT EXISTS embedding_vec vector",
                "ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS embedding_vec vector",
            ):
                await conn.execute(text(vec_ddl))
            has_hnsw = (
                await conn.execute(text("SELECT 1 FROM pg_am WHERE amname = 'hnsw'"))
            ).scalar()
            if has_hnsw:
                for dim in (64, 768, 1024, 1536):
                    await conn.execute(
                        text(
                            f"""
                            DO $$
                            BEGIN
                                CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_hnsw_{dim}
                                ON knowledge_chunks
                                USING hnsw (((embedding_vec::vector({dim}))) vector_cosine_ops)
                                WHERE embedding_vec IS NOT NULL AND vector_dims(embedding_vec) = {dim};
                            EXCEPTION WHEN OTHERS THEN
                                NULL;
                            END
                            $$
                            """
                        )
                    )
                has_halfvec = (
                    await conn.execute(text("SELECT 1 FROM pg_type WHERE typname = 'halfvec'"))
                ).scalar()
                if has_halfvec:
                    await conn.execute(
                        text(
                            """
                            DO $$
                            BEGIN
                                CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_hnsw_3072_half
                                ON knowledge_chunks
                                USING hnsw (((embedding_vec::halfvec(3072))) halfvec_cosine_ops)
                                WHERE embedding_vec IS NOT NULL AND vector_dims(embedding_vec) = 3072;
                            EXCEPTION WHEN OTHERS THEN
                                NULL;
                            END
                            $$
                            """
                        )
                    )


async def ensure_platform_superadmin(
    db_manager: DatabaseManager,
    settings: Settings,
) -> None:
    """Sync the configured Platform Super Admin account into `platform_users` on startup."""
    email = (settings.platform_superadmin_email or "").strip()
    password = settings.platform_superadmin_password
    if not email or not password:
        return

    from saas_agent.api_gateway.auth import hash_password, verify_password
    from saas_agent.domain.repositories import PlatformUserRepository

    async with db_manager.session(system=True) as db_session:
        repo = PlatformUserRepository(db_session)
        existing = await repo.find_by_email(email)
        pw_matches = bool(
            existing is not None and verify_password(password, existing.password_hash)
        )
        await repo.ensure_superadmin(
            email=email,
            password_hash=existing.password_hash if pw_matches and existing else hash_password(password),
            display_name=settings.platform_superadmin_display_name or "Platform Super Admin",
            password_matches=pw_matches,
        )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    settings: Settings = app.state.settings
    db_manager = DatabaseManager(settings)
    redis_manager = RedisManager(settings)
    email_sender = create_email_sender(settings)
    session_adapter = AppScopedSessionAdapter(settings, db_engine=db_manager.engine)
    credential_vault = CredentialVault(settings)
    embedding_service = PostgresMemoryService(
        db_manager,
        settings=settings,
        credential_vault=credential_vault,
        redis_manager=redis_manager,
        session_adapter=session_adapter,
    )
    if (settings.memory_backend or "postgres").strip().lower() == "postgres":
        memory_service = embedding_service
    else:
        from saas_agent.memory_engine.postgres_memory_service import create_memory_service

        memory_service = create_memory_service(
            db_manager,
            settings=settings,
            credential_vault=credential_vault,
            redis_manager=redis_manager,
            session_adapter=session_adapter,
        )
    knowledge_service = KnowledgeService(
        db_manager,
        embedding_service,
        settings=settings,
    )
    webhook_dispatcher = WebhookDispatcher(
        db_manager,
        credential_vault,
        settings=settings,
    )
    artifact_service = create_artifact_service(db_manager, settings)
    file_blob_store = create_blob_store(settings)
    credential_service = PostgresCredentialService(db_manager, credential_vault)
    rate_limiter = AppRateLimiter(redis_manager)
    event_engine = EventEngine(db_manager, redis_manager, settings)
    sandbox_manager = SandboxManager(
        db_manager=db_manager,
        redis_manager=redis_manager,
        settings=settings,
        credential_vault=credential_vault,
    )
    media_service = MediaGenerationService(
        db_manager=db_manager,
        artifact_service=artifact_service,
        session_adapter=session_adapter,
        credential_service=credential_service,
        credential_vault=credential_vault,
        redis_manager=redis_manager,
        settings=settings,
    )
    runner_adapter = ADKRunnerAdapter(
        session_adapter=session_adapter,
        memory_service=memory_service,
        artifact_service=artifact_service,
        credential_service=credential_service,
        knowledge_service=knowledge_service,
        media_service=media_service,
        db_manager=db_manager,
        settings=settings,
    )
    coordinator = RunExecutionCoordinator(
        db_manager=db_manager,
        redis_manager=redis_manager,
        session_adapter=session_adapter,
        runner_adapter=runner_adapter,
        event_engine=event_engine,
        rate_limiter=rate_limiter,
        credential_vault=credential_vault,
        memory_service=memory_service,
        knowledge_service=knowledge_service,
        webhook_dispatcher=webhook_dispatcher,
        sandbox_manager=sandbox_manager,
        settings=settings,
    )
    media_service.attach_coordinator(coordinator)
    routine_scheduler = RoutineScheduler(
        db_manager=db_manager,
        coordinator=coordinator,
        settings=settings,
    )
    platform_gateway_config = PlatformGatewayConfigService(
        db_manager=db_manager,
        credential_vault=credential_vault,
        settings=settings,
        redis_manager=redis_manager,
        runner_adapter=runner_adapter,
    )
    retention_service = DataRetentionService(db_manager)
    recovery_manager = WorkerRecoveryManager(
        db_manager=db_manager,
        redis_manager=redis_manager,
        event_engine=event_engine,
        coordinator=coordinator,
        knowledge_service=knowledge_service,
        media_service=media_service,
        routine_scheduler=routine_scheduler,
        webhook_dispatcher=webhook_dispatcher,
        memory_service=memory_service,
        retention_service=retention_service,
        settings=settings,
    )

    from saas_agent.agent_runtime.llm_gateway_health import (
        LlmGatewayHealthTracker,
        register_llm_health_tracker,
        unregister_llm_health_tracker,
    )

    llm_gateway_health = LlmGatewayHealthTracker(
        redis_manager=redis_manager,
        settings=settings,
    )
    register_llm_health_tracker(settings, llm_gateway_health)

    app.state.db_manager = db_manager
    app.state.redis_manager = redis_manager
    app.state.llm_gateway_health = llm_gateway_health
    app.state.email_sender = email_sender
    app.state.session_adapter = session_adapter
    app.state.memory_service = memory_service
    app.state.knowledge_service = knowledge_service
    app.state.media_service = media_service
    app.state.webhook_dispatcher = webhook_dispatcher
    app.state.artifact_service = artifact_service
    app.state.file_blob_store = file_blob_store
    app.state.credential_service = credential_service
    app.state.credential_vault = credential_vault
    app.state.platform_gateway_config = platform_gateway_config
    app.state.rate_limiter = rate_limiter
    app.state.event_engine = event_engine
    app.state.sandbox_manager = sandbox_manager
    app.state.runner_adapter = runner_adapter
    app.state.coordinator = coordinator
    app.state.routine_scheduler = routine_scheduler
    app.state.retention_service = retention_service
    app.state.recovery_manager = recovery_manager

    cors_manager: DynamicCorsManager = app.state.cors_manager
    cors_manager.bind_runtime(db_manager=db_manager, redis_manager=redis_manager)

    try:
        if settings.otel_enabled:
            from saas_agent.agent_runtime.plugins import install_otel_app_hooks

            install_otel_app_hooks()
        schema_mode = (settings.schema_init_mode or "auto").strip().lower()
        if schema_mode == "auto":
            await init_database_schemas(db_manager)
            await session_adapter.prepare_tables()
        elif schema_mode != "alembic_only":
            raise DomainError(f"Unsupported SAAS_AGENT_SCHEMA_INIT_MODE: '{settings.schema_init_mode}'")

        await ensure_platform_superadmin(db_manager, settings)
        await cors_manager.reload_from_db()
        cors_manager.start_reload_listener()
        await platform_gateway_config.load_and_apply()
        platform_gateway_config.start_reload_listener()

        runner_adapter.start_cache_invalidation_listener(redis_manager)
        if settings.enable_background_workers:
            await recovery_manager.sweep_expired_runs()
            recovery_manager.start_periodic_sweep()
            coordinator.start_run_queue_consumer()
            event_engine.start_background_relay()
            if hasattr(memory_service, "start_background_worker"):
                memory_service.start_background_worker()
            sandbox_manager.start_reaper()
        yield
    finally:
        unregister_llm_health_tracker(settings)
        await recovery_manager.stop()
        await cors_manager.stop_reload_listener()
        await platform_gateway_config.stop_reload_listener()
        await coordinator.shutdown()
        await webhook_dispatcher.shutdown()
        await knowledge_service.shutdown()
        if hasattr(memory_service, "stop_background_worker"):
            await memory_service.stop_background_worker()
        await event_engine.stop_background_relay()
        await sandbox_manager.shutdown()
        await runner_adapter.close()
        await session_adapter.close()
        await redis_manager.close()
        await db_manager.close()


def configure_adk_feature_defaults() -> None:
    """Enable safe ADK runtime feature defaults unless explicitly overridden or disabled."""
    from google.adk.features import FeatureName, override_feature_enabled
    from google.adk.features._feature_registry import _FEATURE_OVERRIDES
    from google.adk.utils.env_utils import is_env_enabled

    if (
        FeatureName.FUNCTION_TOOL_ARG_VALIDATION not in _FEATURE_OVERRIDES
        and not is_env_enabled("ADK_DISABLE_FUNCTION_TOOL_ARG_VALIDATION")
    ):
        override_feature_enabled(FeatureName.FUNCTION_TOOL_ARG_VALIDATION, True)


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    cfg = settings or get_settings()
    configure_structured_logging(cfg)
    configure_adk_feature_defaults()
    app = FastAPI(
        title=cfg.app_name,
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = cfg

    app.add_middleware(ObservabilityMiddleware, otel_enabled=cfg.otel_enabled)

    cors_manager = DynamicCorsManager(settings=cfg)
    app.state.cors_manager = cors_manager
    app.add_middleware(DynamicCorsMiddleware, cors_manager=cors_manager)

    @app.exception_handler(ResourceNotFoundError)
    async def _handle_not_found(_req: Request, exc: ResourceNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(PermissionDeniedError)
    async def _handle_forbidden(_req: Request, exc: PermissionDeniedError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(AuthenticationError)
    async def _handle_unauth(_req: Request, exc: AuthenticationError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(ConflictError)
    async def _handle_conflict(_req: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(InvalidStateTransitionError)
    async def _handle_invalid_state(
        _req: Request, exc: InvalidStateTransitionError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(QuotaExceededError)
    async def _handle_quota(_req: Request, exc: QuotaExceededError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(PaymentRequiredError)
    async def _handle_payment_required(_req: Request, exc: PaymentRequiredError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(UpstreamServiceError)
    async def _handle_upstream_service_error(
        _req: Request, exc: UpstreamServiceError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(AlreadyExistsError)
    @app.exception_handler(StaleSessionError)
    async def _handle_adk_session_conflict(_req: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": {"code": "ADK_SESSION_CONFLICT", "message": str(exc)}},
        )

    @app.exception_handler(NotFoundError)
    @app.exception_handler(SessionNotFoundError)
    @app.exception_handler(InvocationNotFoundError)
    async def _handle_adk_not_found(_req: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": {"code": "ADK_RESOURCE_NOT_FOUND", "message": str(exc)}},
        )

    @app.exception_handler(InputValidationError)
    async def _handle_adk_input_validation(_req: Request, exc: InputValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "ADK_INPUT_VALIDATION_ERROR", "message": str(exc)}},
        )

    @app.exception_handler(SessionPersistenceError)
    async def _handle_adk_persistence_error(_req: Request, exc: SessionPersistenceError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": {"code": "ADK_SESSION_PERSISTENCE_ERROR", "message": str(exc)}},
        )

    @app.exception_handler(DomainError)
    async def _handle_domain(_req: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(RuntimeError)
    async def _handle_wrapped_domain_runtime_error(
        _req: Request, exc: RuntimeError
    ) -> JSONResponse:
        cur: Optional[BaseException] = getattr(exc, "__cause__", None)
        seen: set[int] = set()
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            if isinstance(cur, ResourceNotFoundError):
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"error": {"code": cur.code, "message": cur.message}},
                )
            if isinstance(cur, PermissionDeniedError):
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"error": {"code": cur.code, "message": cur.message}},
                )
            if isinstance(cur, AuthenticationError):
                return JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    content={"error": {"code": cur.code, "message": cur.message}},
                )
            if isinstance(cur, (ConflictError, InvalidStateTransitionError)):
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"error": {"code": cur.code, "message": cur.message}},
                )
            if isinstance(cur, QuotaExceededError):
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    content={"error": {"code": cur.code, "message": cur.message}},
                )
            if isinstance(cur, PaymentRequiredError):
                return JSONResponse(
                    status_code=status.HTTP_402_PAYMENT_REQUIRED,
                    content={"error": {"code": cur.code, "message": cur.message}},
                )
            if isinstance(cur, UpstreamServiceError):
                return JSONResponse(
                    status_code=cur.status_code,
                    content={"error": {"code": cur.code, "message": cur.message}},
                )
            if isinstance(cur, (AlreadyExistsError, StaleSessionError)):
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"error": {"code": "ADK_SESSION_CONFLICT", "message": str(cur)}},
                )
            if isinstance(cur, (NotFoundError, SessionNotFoundError, InvocationNotFoundError)):
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"error": {"code": "ADK_RESOURCE_NOT_FOUND", "message": str(cur)}},
                )
            if isinstance(cur, InputValidationError):
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={"error": {"code": "ADK_INPUT_VALIDATION_ERROR", "message": str(cur)}},
                )
            if isinstance(cur, SessionPersistenceError):
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={"error": {"code": "ADK_SESSION_PERSISTENCE_ERROR", "message": str(cur)}},
                )
            if isinstance(cur, DomainError):
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={"error": {"code": cur.code, "message": cur.message}},
                )
            cur = getattr(cur, "__cause__", None)
        raise exc

    @app.get("/healthz", tags=["health"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", tags=["health"])
    async def readyz(request: Request) -> JSONResponse:
        db_ok = await request.app.state.db_manager.check_health()
        redis_ok = await request.app.state.redis_manager.check_health()
        if db_ok and redis_ok:
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"status": "ready", "postgresql": True, "redis": True},
            )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "degraded", "postgresql": db_ok, "redis": redis_ok},
        )

    app.include_router(landing.router)
    app.include_router(admin_ui.router)
    app.include_router(platform_auth.router)
    app.include_router(platform_auth.admin_router)
    app.include_router(platform_gateways.router)
    app.include_router(platform_cors.router)
    app.include_router(apps.router)
    app.include_router(blueprints.router)
    app.include_router(users.router)
    app.include_router(users.auth_router)
    app.include_router(agents.router)
    app.include_router(tools.router)
    app.include_router(sandboxes.router)
    app.include_router(agui.router)
    app.include_router(conversations.router)
    app.include_router(routines.router)
    app.include_router(routines.trigger_router)
    app.include_router(runs.router)
    app.include_router(memories.router)
    app.include_router(knowledge.router)
    app.include_router(files.router)
    app.include_router(media.router)
    app.include_router(models.router)
    app.include_router(credentials.router)
    app.include_router(credentials.user_router)
    app.include_router(webhooks.router)
    app.include_router(usage.router)
    app.include_router(billing.router)
    app.include_router(dashboard.router)
    app.include_router(ws.router)

    return app


app = create_app()
