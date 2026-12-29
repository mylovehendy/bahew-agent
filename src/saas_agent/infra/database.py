"""PostgreSQL SQLAlchemy 2.0 Async Engine, Session Management, and Row-Level Security (RLS)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import lru_cache
import logging
from typing import Any, Optional, TypeVar
import uuid

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from saas_agent.config import Settings, get_settings

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

DEFAULT_POOL_RECYCLE_SECONDS = 1800
DEFAULT_POOL_TIMEOUT_SECONDS = 30
DEFAULT_CONNECT_TIMEOUT_SECONDS = 10
DEFAULT_DISCONNECT_RETRY_ATTEMPTS = 3
DEFAULT_DISCONNECT_RETRY_BASE_DELAY = 0.25

_POSTGRES_SCHEMES = ("postgresql", "postgres")


def is_postgres_url(url: str | None) -> bool:
    """Return True only for PostgreSQL SQLAlchemy connection URLs."""
    if not url or "://" not in url:
        return False
    scheme = url.split("://", 1)[0].lower().split("+", 1)[0]
    return scheme in _POSTGRES_SCHEMES


@lru_cache(maxsize=1)
def _transient_disconnect_types() -> tuple[type[BaseException], ...]:
    base_types: tuple[type[BaseException], ...] = (
        ConnectionRefusedError,
        ConnectionResetError,
    )
    try:
        import asyncpg
    except ImportError:
        return base_types
    return (
        asyncpg.exceptions.ConnectionDoesNotExistError,
        asyncpg.exceptions.InterfaceError,
        asyncpg.exceptions.ConnectionFailureError,
        *base_types,
    )


def is_transient_disconnect(exc: BaseException) -> bool:
    """Return True only when `exc` represents a transient connection drop.

    QueuePool `TimeoutError` (backpressure), SQL/application errors, and
    domain/authorization exceptions deliberately return False.
    """
    if isinstance(exc, (DBAPIError, OperationalError, InterfaceError)):
        if getattr(exc, "connection_invalidated", False):
            return True
        orig = getattr(exc, "orig", None)
        if orig is not None and isinstance(orig, _transient_disconnect_types()):
            return True
    return isinstance(exc, _transient_disconnect_types())


def resilient_engine_kwargs(
    url: str | None,
    *,
    pool_size: int,
    max_overflow: int,
    pool_recycle: int = DEFAULT_POOL_RECYCLE_SECONDS,
    pool_timeout: int = DEFAULT_POOL_TIMEOUT_SECONDS,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Build SQLAlchemy async engine kwargs resilient to idle drops and failovers."""
    kwargs: dict[str, Any] = {
        "pool_pre_ping": True,
        "pool_recycle": pool_recycle,
    }
    if is_postgres_url(url):
        kwargs["pool_size"] = pool_size
        kwargs["max_overflow"] = max_overflow
        kwargs["pool_timeout"] = pool_timeout
        kwargs["connect_args"] = {"timeout": connect_timeout}
    return kwargs


async def retry_on_disconnect(
    op: Callable[[], Awaitable[_T]],
    *,
    attempts: int = DEFAULT_DISCONNECT_RETRY_ATTEMPTS,
    base_delay: float = DEFAULT_DISCONNECT_RETRY_BASE_DELAY,
) -> _T:
    """Retry `op()` on transient PostgreSQL disconnects; re-raise everything else."""
    max_attempts = max(1, int(attempts))
    last_exc: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return await op()
        except BaseException as exc:
            if not is_transient_disconnect(exc):
                raise
            last_exc = exc
            if attempt == max_attempts:
                break
            delay = max(0.0, float(base_delay)) * (2 ** (attempt - 1))
            logger.warning(
                "db: transient disconnect (attempt %d/%d), retrying in %.2fs: %r",
                attempt,
                max_attempts,
                delay,
                exc,
            )
            if delay > 0:
                await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc

RLS_APP_ROLE = "saas_app_rls"

APP_ID_RLS_TABLES: tuple[str, ...] = (
    "users",
    "app_api_keys",
    "agents",
    "agent_versions",
    "agent_app_bindings",
    "tool_registrations",
    "conversations",
    "adk_session_bindings",
    "runs",
    "run_events",
    "memories",
    "app_credentials",
    "usage_records",
    "audit_logs",
    "adk_artifacts",
    "adk_tool_credentials",
    "files",
    "knowledge_bases",
    "knowledge_documents",
    "knowledge_chunks",
    "webhooks",
    "webhook_deliveries",
    "subscriptions",
    "credit_wallets",
    "credit_ledger",
    "sandboxes",
    "user_credit_wallets",
    "user_credit_ledger",
    "media_generation_tasks",
    "agent_routines",
    "payment_orders",
)

HYBRID_APP_ID_RLS_TABLES: tuple[str, ...] = (
    "media_models",
    "media_pricing_rules",
    "media_gateway_bindings",
    "payment_events",
)

PLATFORM_SYSTEM_RLS_TABLES: tuple[str, ...] = (
    "platform_gateway_settings",
)

DEVELOPER_WALLET_RLS_TABLES: tuple[str, ...] = (
    "developer_credit_wallets",
    "developer_credit_ledger",
    "developer_subscriptions",
)

ALL_RLS_TABLES: tuple[str, ...] = (
    "apps",
    *APP_ID_RLS_TABLES,
    *HYBRID_APP_ID_RLS_TABLES,
    *PLATFORM_SYSTEM_RLS_TABLES,
    *DEVELOPER_WALLET_RLS_TABLES,
)


def build_rls_setup_sql() -> list[str]:
    """Return idempotent PostgreSQL DDL statements enabling Row-Level Security on all business tables."""
    statements: list[str] = [
        f"""
        DO $$
        DECLARE
            v_role RECORD;
        BEGIN
            SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolinherit, rolbypassrls
              INTO v_role
              FROM pg_roles
             WHERE rolname = '{RLS_APP_ROLE}';
            IF NOT FOUND THEN
                CREATE ROLE {RLS_APP_ROLE} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
            ELSIF (
                v_role.rolcanlogin
                OR v_role.rolsuper
                OR v_role.rolcreatedb
                OR v_role.rolcreaterole
                OR v_role.rolinherit
                OR v_role.rolbypassrls
            ) THEN
                ALTER ROLE {RLS_APP_ROLE} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
            END IF;
        END
        $$
        """,
        f"GRANT USAGE ON SCHEMA public TO {RLS_APP_ROLE}",
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {RLS_APP_ROLE}",
        f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {RLS_APP_ROLE}",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {RLS_APP_ROLE}",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {RLS_APP_ROLE}",
        """
        CREATE OR REPLACE FUNCTION saas_check_session_binding_app(p_session_id VARCHAR)
        RETURNS UUID
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public
        AS $$
            SELECT app_id FROM adk_session_bindings WHERE adk_session_id = p_session_id LIMIT 1;
        $$
        """,
        """
        CREATE OR REPLACE FUNCTION saas_conversation_id_exists(p_conv_id UUID)
        RETURNS BOOLEAN
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public
        AS $$
            SELECT EXISTS(SELECT 1 FROM conversations WHERE id = p_conv_id);
        $$
        """,
        f"GRANT EXECUTE ON FUNCTION saas_check_session_binding_app(VARCHAR) TO {RLS_APP_ROLE}",
        f"GRANT EXECUTE ON FUNCTION saas_conversation_id_exists(UUID) TO {RLS_APP_ROLE}",
        "ALTER TABLE apps ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE apps FORCE ROW LEVEL SECURITY",
        "DROP POLICY IF EXISTS app_isolation_policy ON apps",
        """
        CREATE POLICY app_isolation_policy ON apps
            FOR ALL
            USING (
                COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                OR id = NULLIF(current_setting('app.current_app_id', true), '')::uuid
            )
            WITH CHECK (
                COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                OR id = NULLIF(current_setting('app.current_app_id', true), '')::uuid
            )
        """,
    ]
    for table in APP_ID_RLS_TABLES:
        statements.append(
            f"""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_name = '{table}'
                ) THEN
                    ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
                    ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
                    DROP POLICY IF EXISTS app_isolation_policy ON {table};
                    CREATE POLICY app_isolation_policy ON {table}
                        FOR ALL
                        USING (
                            COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                            OR app_id = NULLIF(current_setting('app.current_app_id', true), '')::uuid
                        )
                        WITH CHECK (
                            COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                            OR app_id = NULLIF(current_setting('app.current_app_id', true), '')::uuid
                        );
                END IF;
            END
            $$
            """
        )
    for table in HYBRID_APP_ID_RLS_TABLES:
        statements.append(
            f"""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_name = '{table}'
                ) THEN
                    ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
                    ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
                    DROP POLICY IF EXISTS app_isolation_policy ON {table};
                    DROP POLICY IF EXISTS hybrid_select_policy ON {table};
                    DROP POLICY IF EXISTS hybrid_insert_policy ON {table};
                    DROP POLICY IF EXISTS hybrid_update_policy ON {table};
                    DROP POLICY IF EXISTS hybrid_delete_policy ON {table};
                    CREATE POLICY hybrid_select_policy ON {table}
                        FOR SELECT
                        USING (
                            COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                            OR app_id IS NULL
                            OR app_id = NULLIF(current_setting('app.current_app_id', true), '')::uuid
                        );
                    CREATE POLICY hybrid_insert_policy ON {table}
                        FOR INSERT
                        WITH CHECK (
                            COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                            OR app_id = NULLIF(current_setting('app.current_app_id', true), '')::uuid
                        );
                    CREATE POLICY hybrid_update_policy ON {table}
                        FOR UPDATE
                        USING (
                            COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                            OR app_id = NULLIF(current_setting('app.current_app_id', true), '')::uuid
                        )
                        WITH CHECK (
                            COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                            OR app_id = NULLIF(current_setting('app.current_app_id', true), '')::uuid
                        );
                    CREATE POLICY hybrid_delete_policy ON {table}
                        FOR DELETE
                        USING (
                            COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                            OR app_id = NULLIF(current_setting('app.current_app_id', true), '')::uuid
                        );
                END IF;
            END
            $$
            """
        )
    for table in PLATFORM_SYSTEM_RLS_TABLES:
        statements.append(
            f"""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_name = '{table}'
                ) THEN
                    ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
                    ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
                    DROP POLICY IF EXISTS system_only_policy ON {table};
                    CREATE POLICY system_only_policy ON {table}
                        FOR ALL
                        USING (
                            COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                        )
                        WITH CHECK (
                            COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                        );
                END IF;
            END
            $$
            """
        )
    for table in DEVELOPER_WALLET_RLS_TABLES:
        statements.append(
            f"""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_name = '{table}'
                ) THEN
                    ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
                    ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
                    DROP POLICY IF EXISTS developer_wallet_isolation_policy ON {table};
                    CREATE POLICY developer_wallet_isolation_policy ON {table}
                        FOR ALL
                        USING (
                            COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                            OR platform_user_id IN (
                                SELECT owner_user_id FROM apps
                                WHERE id = NULLIF(current_setting('app.current_app_id', true), '')::uuid
                                  AND owner_user_id IS NOT NULL
                            )
                        )
                        WITH CHECK (
                            COALESCE(current_setting('app.rls_bypass', true), '') = '1'
                            OR platform_user_id IN (
                                SELECT owner_user_id FROM apps
                                WHERE id = NULLIF(current_setting('app.current_app_id', true), '')::uuid
                                  AND owner_user_id IS NOT NULL
                            )
                        );
                END IF;
            END
            $$
            """
        )
    return statements


class DatabaseManager:
    """Manages PostgreSQL AsyncEngine and app-scoped AsyncSession creation."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self._settings = settings or get_settings()
        self._engine: Optional[AsyncEngine] = None
        self._session_factory: Optional[async_sessionmaker[AsyncSession]] = None

    @property
    def engine(self) -> AsyncEngine:
        if self._engine is None:
            engine_kwargs = resilient_engine_kwargs(
                self._settings.database_url,
                pool_size=self._settings.db_pool_size,
                max_overflow=self._settings.db_max_overflow,
            )
            self._engine = create_async_engine(
                self._settings.database_url,
                echo=self._settings.db_echo,
                **engine_kwargs,
            )
            self._session_factory = async_sessionmaker(
                bind=self._engine,
                class_=AsyncSession,
                expire_on_commit=False,
                autoflush=False,
            )
        return self._engine

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        _ = self.engine
        assert self._session_factory is not None
        return self._session_factory

    @asynccontextmanager
    async def session(
        self,
        app_id: Optional[uuid.UUID | str] = None,
        *,
        system: bool = False,
    ) -> AsyncGenerator[AsyncSession, None]:
        """Provide a transactional PostgreSQL session enforced by Row-Level Security.

        - When `app_id` is supplied, sets `app.current_app_id` and switches
          the transaction role to `saas_app_rls` (`NOSUPERUSER NOBYPASSRLS`) so
          PostgreSQL RLS policies strictly isolate reads and writes to that app.
        - When `system=True`, sets `app.rls_bypass = '1'` for platform-level operations
          (app bootstrap, API key hash lookup, outbox relay, orphan lease sweep).
        - Calling `session()` with neither `app_id` nor `system=True` runs under
          `saas_app_rls` with an empty app context, failing closed on all RLS tables.
        """
        async with self.session_factory() as db_session:
            try:
                aid_str = str(app_id) if app_id is not None else ""
                bypass_str = "1" if system else "0"
                await db_session.execute(text(f"SET LOCAL ROLE {RLS_APP_ROLE}"))
                await db_session.execute(
                    text(
                        "SELECT set_config('app.rls_bypass', :bypass, true), "
                        "set_config('app.current_app_id', :aid, true)"
                    ),
                    {"bypass": bypass_str, "aid": aid_str},
                )
                yield db_session
                await db_session.commit()
            except Exception:
                await db_session.rollback()
                raise

    async def check_health(self) -> bool:
        """Verify PostgreSQL connectivity."""
        async with self.engine.connect() as conn:
            result = await conn.execute(text("SELECT 1"))
            return result.scalar() == 1

    async def close(self) -> None:
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None
            self._session_factory = None
