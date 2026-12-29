"""Runtime token session storage and single-flight refresh rotation coordinator."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import inspect
import time
from typing import Any, Optional, Protocol


@dataclass(frozen=True)
class TokenSession:
    """Represents a runtime access/refresh token pair for an App user or service."""

    access_token: str
    refresh_token: Optional[str] = None
    token_type: str = "bearer"
    expires_in: Optional[int] = None
    expires_at_epoch_seconds: Optional[int] = None
    user_id: Optional[str] = None
    app_id: Optional[str] = None
    scopes: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TokenSession:
        raw_scopes = data.get("scopes")
        scopes = [str(s) for s in raw_scopes] if isinstance(raw_scopes, list) else []
        exp_in = data.get("expires_in")
        exp_at = data.get("expires_at_epoch_seconds")
        return cls(
            access_token=str(data["access_token"]),
            refresh_token=str(data["refresh_token"]) if data.get("refresh_token") else None,
            token_type=str(data.get("token_type") or "bearer"),
            expires_in=int(exp_in) if isinstance(exp_in, (int, float)) else None,
            expires_at_epoch_seconds=int(exp_at) if isinstance(exp_at, (int, float)) else None,
            user_id=str(data["user_id"]) if data.get("user_id") else None,
            app_id=str(data["app_id"]) if data.get("app_id") else None,
            scopes=scopes,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "token_type": self.token_type,
            "expires_in": self.expires_in,
            "expires_at_epoch_seconds": self.expires_at_epoch_seconds,
            "user_id": self.user_id,
            "app_id": self.app_id,
            "scopes": list(self.scopes),
        }


def is_token_session_expiring_soon(
    session: TokenSession,
    now_epoch_seconds: Optional[int] = None,
    leeway_seconds: int = 60,
) -> bool:
    """Return True if `session` expires within `leeway_seconds`."""
    exp = session.expires_at_epoch_seconds
    if exp is None:
        return False
    now = int(time.time()) if now_epoch_seconds is None else now_epoch_seconds
    return now + leeway_seconds >= exp


class TokenStore(Protocol):
    """Storage interface for runtime token sessions (sync or async implementations)."""

    def get_session(self) -> Optional[TokenSession] | Awaitable[Optional[TokenSession]]: ...
    def save_session(self, session: TokenSession) -> None | Awaitable[None]: ...
    def clear(self) -> None | Awaitable[None]: ...


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class InMemoryTokenStore:
    """Default in-memory `TokenStore`."""

    def __init__(self, initial: Optional[TokenSession] = None) -> None:
        self._current: Optional[TokenSession] = initial

    def get_session(self) -> Optional[TokenSession]:
        return self._current

    def save_session(self, session: TokenSession) -> None:
        self._current = session

    def clear(self) -> None:
        self._current = None


@dataclass(frozen=True)
class RuntimeAuthOptions:
    """Optional headers and leeway for OIDC JWT and delegated App API Key calls."""

    app_id: Optional[str] = None
    app_slug: Optional[str] = None
    user_id: Optional[str] = None
    user_sub: Optional[str] = None
    refresh_leeway_seconds: int = 60


class AuthCoordinator:
    """Coordinates runtime JWT access and single-flight refresh rotation.

    Serializes concurrent refreshes behind an `asyncio.Lock` and checks whether another
    in-flight call already rotated the token so `POST /v1/auth/refresh` never triggers
    refresh-token reuse family revocation.
    """

    def __init__(
        self,
        token_store: TokenStore,
        refresher: Callable[[str], Awaitable[TokenSession]],
        options: Optional[RuntimeAuthOptions] = None,
        clock_epoch_seconds: Optional[Callable[[], int]] = None,
    ) -> None:
        self._token_store = token_store
        self._refresher = refresher
        self._options = options or RuntimeAuthOptions()
        self._clock = clock_epoch_seconds or (lambda: int(time.time()))
        self._lock = asyncio.Lock()

    def _normalize_session(self, session: TokenSession) -> TokenSession:
        if (
            session.expires_at_epoch_seconds is None
            and session.expires_in is not None
            and session.expires_in > 0
        ):
            return TokenSession(
                access_token=session.access_token,
                refresh_token=session.refresh_token,
                token_type=session.token_type,
                expires_in=session.expires_in,
                expires_at_epoch_seconds=self._clock() + session.expires_in,
                user_id=session.user_id,
                app_id=session.app_id,
                scopes=list(session.scopes),
            )
        return session

    async def current_access_token(self) -> Optional[str]:
        session: Optional[TokenSession] = await _maybe_await(self._token_store.get_session())
        if session is None:
            return None
        if not is_token_session_expiring_soon(
            session,
            now_epoch_seconds=self._clock(),
            leeway_seconds=self._options.refresh_leeway_seconds,
        ):
            return session.access_token
        if not session.refresh_token:
            return session.access_token
        return await self._refresh_single_flight(session.access_token, session.refresh_token)

    async def refresh_after_unauthorized(
        self, failed_access_token: Optional[str]
    ) -> Optional[str]:
        session: Optional[TokenSession] = await _maybe_await(self._token_store.get_session())
        if session is None or not session.refresh_token:
            return None
        return await self._refresh_single_flight(failed_access_token, session.refresh_token)

    async def _refresh_single_flight(
        self,
        expected_current_access_token: Optional[str],
        explicit_refresh_token: str,
    ) -> Optional[str]:
        async with self._lock:
            latest: Optional[TokenSession] = await _maybe_await(self._token_store.get_session())
            if latest is None:
                return None
            if (
                expected_current_access_token is not None
                and latest.access_token != expected_current_access_token
                and not is_token_session_expiring_soon(
                    latest,
                    now_epoch_seconds=self._clock(),
                    leeway_seconds=self._options.refresh_leeway_seconds,
                )
            ):
                return latest.access_token
            refresh_to_use = latest.refresh_token or explicit_refresh_token
            rotated = await self._refresher(refresh_to_use)
            normalized = self._normalize_session(rotated)
            await _maybe_await(self._token_store.save_session(normalized))
            return normalized.access_token

    async def set_session(self, session: TokenSession) -> None:
        normalized = self._normalize_session(session)
        await _maybe_await(self._token_store.save_session(normalized))

    async def get_session(self) -> Optional[TokenSession]:
        return await _maybe_await(self._token_store.get_session())

    async def clear_session(self) -> None:
        await _maybe_await(self._token_store.clear())
