"""PostgreSQL + Fernet-encrypted App-Isolated ADK `BaseCredentialService`."""

from __future__ import annotations

from typing import Optional
import uuid

from google.adk.agents.callback_context import CallbackContext
from google.adk.auth.auth_credential import AuthCredential
from google.adk.auth.auth_tool import AuthConfig
from google.adk.auth.credential_service.base_credential_service import (
    BaseCredentialService,
)
from google.adk.auth.oauth2_credential_util import (
    _credential_without_client_secret,
    _with_configured_client_secret,
)
from sqlalchemy import delete, select
from typing_extensions import override

from saas_agent.agent_runtime.artifact_service import _parse_adk_scope
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.exceptions import PermissionDeniedError
from saas_agent.domain.models import AdkToolCredentialModel, utcnow
from saas_agent.infra.database import DatabaseManager


class PostgresCredentialService(BaseCredentialService):
    """Persistent, encrypted multi-app implementation of ADK `BaseCredentialService`."""

    def __init__(
        self,
        db_manager: DatabaseManager,
        credential_vault: CredentialVault,
    ) -> None:
        self._db = db_manager
        self._vault = credential_vault

    @staticmethod
    def _extract_scope(callback_context: CallbackContext) -> tuple[uuid.UUID, uuid.UUID]:
        inv_ctx = getattr(callback_context, "_invocation_context", None)
        app_name = str(getattr(inv_ctx, "app_name", "") or "")
        user_id = str(getattr(inv_ctx, "user_id", "") or "")
        if not user_id:
            # Fall back to session state metadata if invocation context is mocked
            state = getattr(callback_context, "state", {}) or {}
            a_str = state.get("app_id")
            app_str = str(state.get("_ag_ui_app_name") or app_name)
            uid_str = str(state.get("_ag_ui_user_id") or "")
            if uid_str:
                return _parse_adk_scope(app_str, uid_str)
            if a_str:
                raise PermissionDeniedError("ADK user_id is required for credential isolation")
        return _parse_adk_scope(app_name, user_id)

    @override
    async def load_credential(
        self,
        auth_config: AuthConfig,
        callback_context: CallbackContext,
    ) -> Optional[AuthCredential]:
        cred_key = auth_config.credential_key
        if not cred_key:
            return None
        app_id, user_id = self._extract_scope(callback_context)

        async with self._db.session(app_id=app_id) as db_session:
            row = await db_session.scalar(
                select(AdkToolCredentialModel).where(
                    AdkToolCredentialModel.app_id == app_id,
                    AdkToolCredentialModel.user_id == user_id,
                    AdkToolCredentialModel.credential_key == cred_key,
                )
            )
            if row is None:
                return None

        raw_json = self._vault.decrypt_secret(row.encrypted_credential)
        stored = AuthCredential.model_validate_json(raw_json)
        return _with_configured_client_secret(
            credential=stored,
            raw_credential=auth_config.raw_auth_credential,
        )

    @override
    async def save_credential(
        self,
        auth_config: AuthConfig,
        callback_context: CallbackContext,
    ) -> None:
        cred_key = auth_config.credential_key
        if not cred_key:
            return
        app_id, user_id = self._extract_scope(callback_context)

        exchanged = auth_config.exchanged_auth_credential
        if exchanged is None:
            async with self._db.session(app_id=app_id) as db_session:
                await db_session.execute(
                    delete(AdkToolCredentialModel).where(
                        AdkToolCredentialModel.app_id == app_id,
                        AdkToolCredentialModel.user_id == user_id,
                        AdkToolCredentialModel.credential_key == cred_key,
                    )
                )
            return

        sanitized_cred = _credential_without_client_secret(exchanged)
        if sanitized_cred is None:
            return
        encrypted = self._vault.encrypt_secret(
            sanitized_cred.model_dump_json(by_alias=True, exclude_none=True)
        )

        async with self._db.session(app_id=app_id) as db_session:
            existing = await db_session.scalar(
                select(AdkToolCredentialModel).where(
                    AdkToolCredentialModel.app_id == app_id,
                    AdkToolCredentialModel.user_id == user_id,
                    AdkToolCredentialModel.credential_key == cred_key,
                )
            )
            if existing is not None:
                existing.encrypted_credential = encrypted
                existing.updated_at = utcnow()
            else:
                db_session.add(
                    AdkToolCredentialModel(
                        app_id=app_id,
                        user_id=user_id,
                        credential_key=cred_key,
                        encrypted_credential=encrypted,
                    )
                )
            await db_session.flush()
