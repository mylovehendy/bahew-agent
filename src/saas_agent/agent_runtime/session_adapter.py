"""App-Scoped ADK Session Adapter wrapping ADK's DatabaseSessionService.

Why this exists:
ADK's internal `sessions`, `events`, `app_states`, and `user_states` tables
(in `google.adk.sessions.schemas.v1`) do NOT have an `app_id` column and
manage their own SQLAlchemy connection pool without setting PostgreSQL RLS session
variables.

This adapter enforces multi-app isolation at two levels:
1. Authoritative server-side ownership checks against `adk_session_bindings`
   in PostgreSQL before any ADK session operation is allowed.
2. Structural key namespacing:
   - `adk_app_name = f"app_{app_id.hex}_a_{agent_id.hex}"`
   - `adk_user_id  = f"app_{app_id.hex}_u_{user_id.hex}"`
   Even inside ADK's `sessions`, `app_states`, and `user_states` tables, keys
   from different apps can never collide.
"""

from __future__ import annotations

from typing import Any, Optional
import uuid

from ag_ui_adk.session_manager import (
    APP_NAME_STATE_KEY,
    THREAD_ID_STATE_KEY,
    USER_ID_STATE_KEY,
)
from google.adk.errors.already_exists_error import AlreadyExistsError
from google.adk.events.event import Event as ADKEvent
from google.adk.sessions.base_session_service import (
    BaseSessionService,
    GetSessionConfig,
    ListSessionsResponse,
)
from google.adk.sessions.database_session_service import DatabaseSessionService
from google.adk.sessions.session import Session as ADKSession
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from saas_agent.config import Settings, get_settings
from saas_agent.domain.exceptions import PermissionDeniedError
from saas_agent.domain.models import AdkSessionBindingModel
from saas_agent.domain.repositories import ConversationRepository
from saas_agent.infra.database import (
    DEFAULT_DISCONNECT_RETRY_BASE_DELAY,
    resilient_engine_kwargs,
    retry_on_disconnect,
)


def format_adk_app_name(app_id: uuid.UUID, agent_id: uuid.UUID) -> str:
    """Format app-scoped ADK app_name conforming to `google.adk.apps.validate_app_name`.

    ADK's `App` requires `^[a-zA-Z][a-zA-Z0-9_-]*\\Z` (letters, digits, underscores, hyphens).
    Using hex UUIDs prevents any collision while satisfying `App` validation.
    """
    return f"app_{app_id.hex}_a_{agent_id.hex}"


def format_adk_user_id(app_id: uuid.UUID, user_id: uuid.UUID) -> str:
    return f"app_{app_id.hex}_u_{user_id.hex}"


class GuardedSessionServiceProxy(BaseSessionService):
    """Per-run proxy around `DatabaseSessionService` that locks all calls to one verified app session."""

    def __init__(
        self,
        delegate: DatabaseSessionService,
        *,
        app_id: uuid.UUID,
        expected_app_name: str,
        expected_user_id: str,
        allowed_session_id: str,
        retry_base_delay: float = DEFAULT_DISCONNECT_RETRY_BASE_DELAY,
    ) -> None:
        self._delegate = delegate
        self._app_id = app_id
        self._expected_app_name = expected_app_name
        self._expected_user_id = expected_user_id
        self._allowed_session_id = allowed_session_id
        self._retry_base_delay = retry_base_delay

    def _verify_scope(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: Optional[str] = None,
    ) -> None:
        if app_name != self._expected_app_name:
            raise PermissionDeniedError(
                f"Cross-app app_name access denied: '{app_name}' != '{self._expected_app_name}'"
            )
        if user_id != self._expected_user_id:
            raise PermissionDeniedError(
                f"Cross-user access denied: '{user_id}' != '{self._expected_user_id}'"
            )
        if session_id is not None and session_id != self._allowed_session_id:
            raise PermissionDeniedError(
                f"Cross-session access denied: '{session_id}' != '{self._allowed_session_id}'"
            )

    async def create_session(
        self,
        *,
        app_name: str,
        user_id: str,
        state: Optional[dict[str, Any]] = None,
        session_id: Optional[str] = None,
    ) -> ADKSession:
        target_sid = session_id or self._allowed_session_id
        self._verify_scope(app_name=app_name, user_id=user_id, session_id=target_sid)

        async def _op() -> ADKSession:
            existing = await self._delegate.get_session(
                app_name=app_name, user_id=user_id, session_id=target_sid
            )
            if existing is not None:
                return existing
            try:
                return await self._delegate.create_session(
                    app_name=app_name,
                    user_id=user_id,
                    state=state or {},
                    session_id=target_sid,
                )
            except AlreadyExistsError:
                refetched = await self._delegate.get_session(
                    app_name=app_name, user_id=user_id, session_id=target_sid
                )
                if refetched is not None:
                    return refetched
                raise

        return await retry_on_disconnect(_op, base_delay=self._retry_base_delay)

    async def get_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
        config: Optional[GetSessionConfig] = None,
    ) -> Optional[ADKSession]:
        self._verify_scope(app_name=app_name, user_id=user_id, session_id=session_id)
        return await retry_on_disconnect(
            lambda: self._delegate.get_session(
                app_name=app_name,
                user_id=user_id,
                session_id=session_id,
                config=config,
            ),
            base_delay=self._retry_base_delay,
        )

    async def list_sessions(
        self, *, app_name: str, user_id: Optional[str] = None
    ) -> ListSessionsResponse:
        if user_id is None:
            raise PermissionDeniedError("Listing all user sessions across an app is prohibited")
        self._verify_scope(app_name=app_name, user_id=user_id)
        resp = await retry_on_disconnect(
            lambda: self._delegate.list_sessions(app_name=app_name, user_id=user_id),
            base_delay=self._retry_base_delay,
        )
        filtered = [s for s in resp.sessions if s.id == self._allowed_session_id]
        return ListSessionsResponse(sessions=filtered)

    async def delete_session(
        self, *, app_name: str, user_id: str, session_id: str
    ) -> None:
        self._verify_scope(app_name=app_name, user_id=user_id, session_id=session_id)
        await retry_on_disconnect(
            lambda: self._delegate.delete_session(
                app_name=app_name, user_id=user_id, session_id=session_id
            ),
            base_delay=self._retry_base_delay,
        )

    async def append_event(
        self, session: ADKSession, event: ADKEvent
    ) -> ADKEvent:
        self._verify_scope(
            app_name=session.app_name,
            user_id=session.user_id,
            session_id=session.id,
        )
        # Non-idempotent write: do NOT wrap in retry_on_disconnect.
        return await self._delegate.append_event(session=session, event=event)

    async def append_events(
        self, session: ADKSession, events: list[ADKEvent]
    ) -> list[ADKEvent]:
        self._verify_scope(
            app_name=session.app_name,
            user_id=session.user_id,
            session_id=session.id,
        )
        # Non-idempotent write: do NOT wrap in retry_on_disconnect.
        return await self._delegate.append_events(session=session, events=events)

    async def get_user_state(
        self,
        *,
        app_name: str,
        user_id: str,
    ) -> dict[str, Any]:
        self._verify_scope(app_name=app_name, user_id=user_id)
        return await retry_on_disconnect(
            lambda: self._delegate.get_user_state(
                app_name=app_name,
                user_id=user_id,
            ),
            base_delay=self._retry_base_delay,
        )

    async def flush(self) -> None:
        await retry_on_disconnect(
            lambda: self._delegate.flush(),
            base_delay=self._retry_base_delay,
        )

    async def flush_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
    ) -> None:
        self._verify_scope(
            app_name=app_name,
            user_id=user_id,
            session_id=session_id,
        )
        await retry_on_disconnect(
            lambda: self._delegate.flush_session(
                app_name=app_name,
                user_id=user_id,
                session_id=session_id,
            ),
            base_delay=self._retry_base_delay,
        )


class _AppScopedSessionProxy(BaseSessionService):
    """Shared BaseSessionService proxy delegating to DatabaseSessionService with scope normalization."""

    def __init__(
        self,
        delegate: DatabaseSessionService,
        *,
        expected_app_name: str,
        retry_base_delay: float = DEFAULT_DISCONNECT_RETRY_BASE_DELAY,
    ) -> None:
        self._delegate = delegate
        self._expected_app_name = expected_app_name
        self._retry_base_delay = retry_base_delay

    def _normalize_scope(self, app_name: str, user_id: Optional[str]) -> str:
        raise NotImplementedError

    async def create_session(
        self,
        *,
        app_name: str,
        user_id: str,
        state: Optional[dict[str, Any]] = None,
        session_id: Optional[str] = None,
    ) -> ADKSession:
        scoped_uid = self._normalize_scope(app_name, user_id)
        return await retry_on_disconnect(
            lambda: self._delegate.create_session(
                app_name=app_name,
                user_id=scoped_uid,
                state=state or {},
                session_id=session_id,
            ),
            base_delay=self._retry_base_delay,
        )

    async def get_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
        config: Optional[GetSessionConfig] = None,
    ) -> Optional[ADKSession]:
        scoped_uid = self._normalize_scope(app_name, user_id)
        return await retry_on_disconnect(
            lambda: self._delegate.get_session(
                app_name=app_name,
                user_id=scoped_uid,
                session_id=session_id,
                config=config,
            ),
            base_delay=self._retry_base_delay,
        )

    async def list_sessions(
        self, *, app_name: str, user_id: Optional[str] = None
    ) -> ListSessionsResponse:
        scoped_uid = self._normalize_scope(app_name, user_id)
        return await retry_on_disconnect(
            lambda: self._delegate.list_sessions(app_name=app_name, user_id=scoped_uid),
            base_delay=self._retry_base_delay,
        )

    async def delete_session(
        self, *, app_name: str, user_id: str, session_id: str
    ) -> None:
        scoped_uid = self._normalize_scope(app_name, user_id)
        await retry_on_disconnect(
            lambda: self._delegate.delete_session(
                app_name=app_name,
                user_id=scoped_uid,
                session_id=session_id,
            ),
            base_delay=self._retry_base_delay,
        )

    async def append_event(
        self, session: ADKSession, event: ADKEvent
    ) -> ADKEvent:
        self._normalize_scope(session.app_name, session.user_id)
        # Non-idempotent write: do NOT wrap in retry_on_disconnect.
        return await self._delegate.append_event(session=session, event=event)

    async def append_events(
        self, session: ADKSession, events: list[ADKEvent]
    ) -> list[ADKEvent]:
        self._normalize_scope(session.app_name, session.user_id)
        # Non-idempotent write: do NOT wrap in retry_on_disconnect.
        return await self._delegate.append_events(session=session, events=events)

    async def get_user_state(
        self,
        *,
        app_name: str,
        user_id: str,
    ) -> dict[str, Any]:
        scoped_uid = self._normalize_scope(app_name, user_id)
        return await retry_on_disconnect(
            lambda: self._delegate.get_user_state(
                app_name=app_name,
                user_id=scoped_uid,
            ),
            base_delay=self._retry_base_delay,
        )

    async def flush(self) -> None:
        await retry_on_disconnect(
            lambda: self._delegate.flush(),
            base_delay=self._retry_base_delay,
        )

    async def flush_session(
        self,
        *,
        app_name: str,
        user_id: str,
        session_id: str,
    ) -> None:
        scoped_uid = self._normalize_scope(app_name, user_id)
        await retry_on_disconnect(
            lambda: self._delegate.flush_session(
                app_name=app_name,
                user_id=scoped_uid,
                session_id=session_id,
            ),
            base_delay=self._retry_base_delay,
        )


class AppBoundMcpSessionService(_AppScopedSessionProxy):
    """Session service proxy for ADK `to_mcp_server` enforcing app-scoped app/user IDs.

    ADK's `to_mcp_server` always calls `runner.session_service` with `user_id="mcp_user"`.
    This proxy maps that synthetic ID to the authenticated `(app_id, user_id)` namespace
    and rejects any cross-app `app_name`.
    """

    def __init__(
        self,
        delegate: DatabaseSessionService,
        *,
        expected_app_name: str,
        expected_user_id: str,
        retry_base_delay: float = DEFAULT_DISCONNECT_RETRY_BASE_DELAY,
    ) -> None:
        super().__init__(
            delegate,
            expected_app_name=expected_app_name,
            retry_base_delay=retry_base_delay,
        )
        self._expected_user_id = expected_user_id

    def _normalize_scope(self, app_name: str, user_id: Optional[str]) -> str:
        if app_name != self._expected_app_name:
            raise PermissionDeniedError(
                f"Cross-app MCP app_name access denied: '{app_name}' != '{self._expected_app_name}'"
            )
        if user_id in (None, "", "mcp_user", self._expected_user_id):
            return self._expected_user_id
        raise PermissionDeniedError(
            f"Cross-user MCP access denied: '{user_id}' != '{self._expected_user_id}'"
        )


class AppBoundA2aSessionService(_AppScopedSessionProxy):
    """Session service proxy for ADK `to_a2a` enforcing app-scoped persistence & isolation."""

    def __init__(
        self,
        delegate: DatabaseSessionService,
        *,
        app_id: uuid.UUID,
        expected_app_name: str,
        expected_user_id: Optional[str] = None,
        retry_base_delay: float = DEFAULT_DISCONNECT_RETRY_BASE_DELAY,
    ) -> None:
        super().__init__(
            delegate,
            expected_app_name=expected_app_name,
            retry_base_delay=retry_base_delay,
        )
        self._app_id = app_id
        self._expected_user_id = expected_user_id

    def _normalize_scope(self, app_name: str, user_id: Optional[str]) -> str:
        if app_name != self._expected_app_name:
            raise PermissionDeniedError(
                f"Cross-app A2A app_name access denied: '{app_name}' != '{self._expected_app_name}'"
            )
        if self._expected_user_id is not None:
            if not user_id or user_id.startswith("A2A_USER_") or user_id == self._expected_user_id:
                return self._expected_user_id
            raise PermissionDeniedError(
                f"Cross-user A2A access denied: '{user_id}' != '{self._expected_user_id}'"
            )
        raw_uid = str(user_id or "anonymous").strip() or "anonymous"
        prefix = f"app_{self._app_id.hex}_u_"
        if raw_uid.startswith(prefix):
            suffix = raw_uid[len(prefix):]
            try:
                uuid.UUID(suffix)
                return raw_uid
            except ValueError:
                pass
        derived_uid = uuid.uuid5(self._app_id, f"a2a:{raw_uid}")
        return format_adk_user_id(self._app_id, derived_uid)


class AppScopedSessionAdapter:
    """Manages the lifecycle and app isolation of ADK DatabaseSessionService sessions."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        *,
        db_engine: Optional[AsyncEngine] = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._db_engine = db_engine
        self._adk_db_service: Optional[DatabaseSessionService] = None

    @property
    def adk_db_service(self) -> DatabaseSessionService:
        if self._adk_db_service is None:
            if self._db_engine is not None:
                self._adk_db_service = DatabaseSessionService(db_engine=self._db_engine)
            else:
                engine_kwargs = resilient_engine_kwargs(
                    self._settings.database_url,
                    pool_size=max(1, int(self._settings.adk_db_pool_size)),
                    max_overflow=max(0, int(self._settings.adk_db_max_overflow)),
                )
                self._adk_db_service = DatabaseSessionService(
                    db_url=self._settings.database_url,
                    **engine_kwargs,
                )
        return self._adk_db_service

    async def prepare_tables(self) -> None:
        """Eagerly initialize ADK DatabaseSessionService PostgreSQL tables."""
        prepare_fn = getattr(self.adk_db_service, "prepare_tables", None)
        if not callable(prepare_fn):
            prepare_fn = getattr(self.adk_db_service, "_prepare_tables", None)
        if callable(prepare_fn):
            res = prepare_fn()
            if hasattr(res, "__await__"):
                await res

    async def ensure_session_for_conversation(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        agent_id: uuid.UUID,
        force_rotate: bool = False,
    ) -> AdkSessionBindingModel:
        """Resolve or create an app-isolated ADK Session for a business Conversation."""
        conv_repo = ConversationRepository(db_session)
        conv = await conv_repo.get_conversation(
            app_id=app_id,
            conversation_id=conversation_id,
            user_id=user_id,
        )

        adk_app_name = format_adk_app_name(app_id, agent_id)
        adk_user_id = format_adk_user_id(app_id, user_id)

        if conv.active_adk_session_id and not force_rotate:
            binding = await conv_repo.get_verified_session_binding(
                app_id=app_id,
                adk_session_id=conv.active_adk_session_id,
                user_id=user_id,
            )
            # Ensure underlying ADK DatabaseSessionService row exists (metadata-only read)
            adk_sess = await retry_on_disconnect(
                lambda: self.adk_db_service.get_session(
                    app_name=binding.adk_app_name,
                    user_id=binding.adk_user_id,
                    session_id=binding.adk_session_id,
                    config=GetSessionConfig(num_recent_events=0),
                )
            )
            if adk_sess is None:
                async def _create_or_refetch() -> ADKSession:
                    try:
                        return await self.adk_db_service.create_session(
                            app_name=binding.adk_app_name,
                            user_id=binding.adk_user_id,
                            session_id=binding.adk_session_id,
                            state={
                                "app_id": str(app_id),
                                "conversation_id": str(conversation_id),
                                THREAD_ID_STATE_KEY: binding.adk_session_id,
                                APP_NAME_STATE_KEY: binding.adk_app_name,
                                USER_ID_STATE_KEY: binding.adk_user_id,
                            },
                        )
                    except AlreadyExistsError:
                        existing = await self.adk_db_service.get_session(
                            app_name=binding.adk_app_name,
                            user_id=binding.adk_user_id,
                            session_id=binding.adk_session_id,
                            config=GetSessionConfig(num_recent_events=0),
                        )
                        if existing is not None:
                            return existing
                        raise

                await retry_on_disconnect(_create_or_refetch)
            return binding

        # Create a new ADK session (either initial or rotated)
        new_adk_session_id = f"adksess_{uuid.uuid4().hex}"
        binding = await conv_repo.create_session_binding(
            app_id=app_id,
            user_id=user_id,
            conversation_id=conversation_id,
            agent_id=agent_id,
            adk_app_name=adk_app_name,
            adk_user_id=adk_user_id,
            adk_session_id=new_adk_session_id,
            rotate_existing=True,
        )
        await retry_on_disconnect(
            lambda: self.adk_db_service.create_session(
                app_name=adk_app_name,
                user_id=adk_user_id,
                session_id=new_adk_session_id,
                state={
                    "app_id": str(app_id),
                    "conversation_id": str(conversation_id),
                    THREAD_ID_STATE_KEY: new_adk_session_id,
                    APP_NAME_STATE_KEY: adk_app_name,
                    USER_ID_STATE_KEY: adk_user_id,
                },
            )
        )
        return binding

    async def get_verified_adk_session(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        adk_session_id: str,
        user_id: Optional[uuid.UUID] = None,
    ) -> tuple[AdkSessionBindingModel, Optional[ADKSession]]:
        """Verify app/user ownership first, then fetch the ADK Session from PostgreSQL."""
        conv_repo = ConversationRepository(db_session)
        binding = await conv_repo.get_verified_session_binding(
            app_id=app_id,
            adk_session_id=adk_session_id,
            user_id=user_id,
        )
        adk_session = await retry_on_disconnect(
            lambda: self.adk_db_service.get_session(
                app_name=binding.adk_app_name,
                user_id=binding.adk_user_id,
                session_id=binding.adk_session_id,
            )
        )
        return binding, adk_session

    def build_guarded_proxy(
        self,
        binding: AdkSessionBindingModel,
    ) -> GuardedSessionServiceProxy:
        """Build a strict per-session proxy for ADK Runner / ADKAgent execution."""
        return GuardedSessionServiceProxy(
            self.adk_db_service,
            app_id=binding.app_id,
            expected_app_name=binding.adk_app_name,
            expected_user_id=binding.adk_user_id,
            allowed_session_id=binding.adk_session_id,
        )

    async def close(self) -> None:
        if self._adk_db_service is not None:
            await self._adk_db_service.close()
            self._adk_db_service = None
