"""App-isolated PostgreSQL repositories for the 7 core entities."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import secrets
from typing import Any, Optional, Sequence
import uuid

from sqlalchemy import desc, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from saas_agent.domain.exceptions import (
    AuthenticationError,
    ConflictError,
    InvalidStateTransitionError,
    PermissionDeniedError,
    ResourceNotFoundError,
)
from saas_agent.domain.models import (
    AdkSessionBindingModel,
    AdkSessionStatus,
    AgentAppBindingModel,
    AgentModel,
    AgentVersionModel,
    AppApiKeyModel,
    AppModel,
    AppStatus,
    AuditLogModel,
    ConversationModel,
    ConversationStatus,
    MemoryRecordModel,
    PlatformUserModel,
    PlatformUserRole,
    PlatformUserStatus,
    RefreshTokenModel,
    RunEventModel,
    RunModel,
    RunStatus,
    SandboxModel,
    SandboxStatus,
    ToolRegistrationModel,
    UsageRecordModel,
    UserModel,
    UserStatus,
    utcnow,
)


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


class PlatformUserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    @staticmethod
    def normalize_email(email: str) -> str:
        return email.strip().lower()

    async def create_platform_user(
        self,
        *,
        email: str,
        password_hash: str,
        display_name: str,
        role: str = PlatformUserRole.DEVELOPER.value,
        email_verified: bool = False,
        canonical_email: Optional[str] = None,
        register_ip: Optional[str] = None,
        verification_token_hash: Optional[str] = None,
        verification_expires_at: Optional[datetime] = None,
    ) -> PlatformUserModel:
        norm_email = self.normalize_email(email)
        existing = await self.find_by_email(norm_email)
        if existing is not None:
            raise ConflictError(f"Platform user with email '{norm_email}' already exists")
        user = PlatformUserModel(
            email=norm_email,
            password_hash=password_hash,
            display_name=display_name.strip(),
            role=role,
            status=PlatformUserStatus.ACTIVE.value,
            email_verified=email_verified,
            canonical_email=canonical_email or norm_email,
            register_ip=register_ip,
            email_verification_token_hash=verification_token_hash,
            email_verification_expires_at=verification_expires_at,
        )
        self._s.add(user)
        await self._s.flush()
        return user

    async def ensure_superadmin(
        self,
        *,
        email: str,
        password_hash: str,
        display_name: str,
        password_matches: bool = False,
    ) -> PlatformUserModel:
        """Idempotently create or promote the configured Platform Super Admin account."""
        norm_email = self.normalize_email(email)
        existing = await self.find_by_email(norm_email)
        if existing is None:
            return await self.create_platform_user(
                email=norm_email,
                password_hash=password_hash,
                display_name=display_name,
                role=PlatformUserRole.SUPERADMIN.value,
                email_verified=True,
            )
        changed = False
        if existing.role != PlatformUserRole.SUPERADMIN.value:
            existing.role = PlatformUserRole.SUPERADMIN.value
            changed = True
        if existing.status != PlatformUserStatus.ACTIVE.value:
            existing.status = PlatformUserStatus.ACTIVE.value
            changed = True
        if not existing.email_verified:
            existing.email_verified = True
            changed = True
        if not password_matches:
            existing.password_hash = password_hash
            changed = True
        if display_name.strip() and existing.display_name != display_name.strip():
            existing.display_name = display_name.strip()
            changed = True
        if changed:
            existing.updated_at = utcnow()
            await self._s.flush()
        return existing

    async def list_platform_users(
        self, *, limit: int = 200, offset: int = 0
    ) -> Sequence[PlatformUserModel]:
        res = await self._s.scalars(
            select(PlatformUserModel)
            .order_by(desc(PlatformUserModel.created_at))
            .limit(limit)
            .offset(offset)
        )
        return res.all()

    async def update_platform_user(
        self,
        platform_user_id: uuid.UUID,
        *,
        display_name: Optional[str] = None,
        role: Optional[str] = None,
        status: Optional[str] = None,
    ) -> PlatformUserModel:
        user = await self.get_by_id(platform_user_id)
        if display_name is not None:
            user.display_name = display_name.strip()
        if role is not None:
            user.role = role
        if status is not None:
            user.status = status
        user.updated_at = utcnow()
        await self._s.flush()
        return user

    async def find_by_email(self, email: str) -> Optional[PlatformUserModel]:
        return await self._s.scalar(
            select(PlatformUserModel).where(
                PlatformUserModel.email == self.normalize_email(email)
            )
        )

    async def find_by_id(
        self, platform_user_id: uuid.UUID
    ) -> Optional[PlatformUserModel]:
        return await self._s.get(PlatformUserModel, platform_user_id)

    async def get_by_id(self, platform_user_id: uuid.UUID) -> PlatformUserModel:
        user = await self.find_by_id(platform_user_id)
        if user is None:
            raise ResourceNotFoundError("PlatformUser", str(platform_user_id))
        return user

    async def verify_email_token(self, raw_token: str) -> PlatformUserModel:
        tok_hash = hash_api_key(raw_token)
        user = await self._s.scalar(
            select(PlatformUserModel).where(
                PlatformUserModel.email_verification_token_hash == tok_hash
            )
        )
        if user is None:
            raise AuthenticationError("Invalid email verification token")
        if (
            user.email_verification_expires_at is not None
            and user.email_verification_expires_at < utcnow()
        ):
            raise AuthenticationError("Email verification token has expired")
        user.email_verified = True
        user.email_verification_token_hash = None
        user.email_verification_expires_at = None
        user.updated_at = utcnow()
        await self._s.flush()
        return user

    async def set_password_reset_token(
        self,
        email: str,
        *,
        token_hash: str,
        expires_at: datetime,
    ) -> Optional[PlatformUserModel]:
        user = await self.find_by_email(email)
        if user is None:
            return None
        user.password_reset_token_hash = token_hash
        user.password_reset_expires_at = expires_at
        user.updated_at = utcnow()
        await self._s.flush()
        return user

    async def reset_password_by_token(
        self,
        *,
        raw_token: str,
        new_password_hash: str,
    ) -> PlatformUserModel:
        tok_hash = hash_api_key(raw_token)
        user = await self._s.scalar(
            select(PlatformUserModel).where(
                PlatformUserModel.password_reset_token_hash == tok_hash
            )
        )
        if user is None:
            raise AuthenticationError("Invalid password reset token")
        if (
            user.password_reset_expires_at is not None
            and user.password_reset_expires_at < utcnow()
        ):
            raise AuthenticationError("Password reset token has expired")
        user.password_hash = new_password_hash
        user.password_reset_token_hash = None
        user.password_reset_expires_at = None
        user.updated_at = utcnow()
        await self._s.flush()
        return user


class RefreshTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def issue_token(
        self,
        *,
        subject_type: str,
        expires_days: int,
        platform_user_id: Optional[uuid.UUID] = None,
        app_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
        scopes: Optional[list[str]] = None,
        family_id: Optional[uuid.UUID] = None,
    ) -> tuple[RefreshTokenModel, str]:
        prefix = "rt_plat_" if subject_type == "platform" else "rt_user_"
        raw_token = f"{prefix}{secrets.token_urlsafe(36)}"
        record = RefreshTokenModel(
            subject_type=subject_type,
            platform_user_id=platform_user_id,
            app_id=app_id,
            user_id=user_id,
            token_hash=hash_api_key(raw_token),
            family_id=family_id or uuid.uuid4(),
            scopes=list(scopes or []),
            expires_at=utcnow() + timedelta(days=expires_days),
        )
        self._s.add(record)
        await self._s.flush()
        return record, raw_token

    async def rotate_token(
        self,
        *,
        raw_token: str,
        expected_subject_type: str,
        expires_days: int,
    ) -> tuple[RefreshTokenModel, RefreshTokenModel, str]:
        """Validate, detect token reuse, revoke old token, and mint its successor."""
        tok_hash = hash_api_key(raw_token)
        existing = await self._s.scalar(
            select(RefreshTokenModel)
            .where(RefreshTokenModel.token_hash == tok_hash)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if existing is None or existing.subject_type != expected_subject_type:
            raise AuthenticationError("Invalid refresh token")
        now = utcnow()
        if existing.revoked_at is not None:
            # Reuse of a rotated/revoked refresh token compromises the family: revoke all
            # and commit immediately so the security revocation survives the error rollback.
            await self._s.execute(
                update(RefreshTokenModel)
                .where(
                    RefreshTokenModel.family_id == existing.family_id,
                    RefreshTokenModel.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            await self._s.commit()
            raise AuthenticationError("Refresh token has been revoked or reused")
        if existing.expires_at < now:
            raise AuthenticationError("Refresh token has expired")

        new_rec, new_raw = await self.issue_token(
            subject_type=existing.subject_type,
            expires_days=expires_days,
            platform_user_id=existing.platform_user_id,
            app_id=existing.app_id,
            user_id=existing.user_id,
            scopes=list(existing.scopes or []),
            family_id=existing.family_id,
        )
        existing.revoked_at = now
        existing.replaced_by_id = new_rec.id
        await self._s.flush()
        return existing, new_rec, new_raw

    async def revoke_token(
        self,
        raw_token: str,
        *,
        expected_subject_type: Optional[str] = None,
    ) -> None:
        tok_hash = hash_api_key(raw_token)
        stmt = select(RefreshTokenModel).where(RefreshTokenModel.token_hash == tok_hash)
        if expected_subject_type is not None:
            stmt = stmt.where(RefreshTokenModel.subject_type == expected_subject_type)
        rec = await self._s.scalar(stmt)
        if rec is not None and rec.revoked_at is None:
            rec.revoked_at = utcnow()
            await self._s.flush()

    async def revoke_all_for_platform_user(self, platform_user_id: uuid.UUID) -> None:
        await self._s.execute(
            update(RefreshTokenModel)
            .where(
                RefreshTokenModel.subject_type == "platform",
                RefreshTokenModel.platform_user_id == platform_user_id,
                RefreshTokenModel.revoked_at.is_(None),
            )
            .values(revoked_at=utcnow())
        )
        await self._s.flush()

    async def revoke_all_for_runtime_user(
        self, app_id: uuid.UUID, user_id: uuid.UUID
    ) -> None:
        await self._s.execute(
            update(RefreshTokenModel)
            .where(
                RefreshTokenModel.subject_type == "runtime",
                RefreshTokenModel.app_id == app_id,
                RefreshTokenModel.user_id == user_id,
                RefreshTokenModel.revoked_at.is_(None),
            )
            .values(revoked_at=utcnow())
        )
        await self._s.flush()


class AppRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create_app(
        self,
        *,
        slug: str,
        name: str,
        owner_user_id: Optional[uuid.UUID] = None,
        rpm_limit: int = 120,
        tpm_limit: int = 200000,
        max_concurrent_runs: int = 10,
        settings: Optional[dict[str, Any]] = None,
    ) -> AppModel:
        existing = await self._s.scalar(
            select(AppModel).where(AppModel.slug == slug)
        )
        if existing is not None:
            raise ConflictError(f"App with slug '{slug}' already exists")
        app = AppModel(
            slug=slug,
            name=name,
            owner_user_id=owner_user_id,
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            max_concurrent_runs=max_concurrent_runs,
            settings=settings or {},
        )
        self._s.add(app)
        await self._s.flush()
        return app

    async def list_apps_for_owner(
        self,
        owner_user_id: uuid.UUID,
        *,
        include_suspended: bool = True,
    ) -> Sequence[AppModel]:
        stmt = select(AppModel).where(
            AppModel.owner_user_id == owner_user_id,
            AppModel.status != AppStatus.DELETED.value,
        )
        if not include_suspended:
            stmt = stmt.where(AppModel.status == AppStatus.ACTIVE.value)
        res = await self._s.scalars(stmt.order_by(desc(AppModel.created_at)))
        return res.all()

    async def list_all_apps(
        self,
        *,
        include_suspended: bool = True,
    ) -> Sequence[AppModel]:
        """List all non-deleted Apps across all owners (superadmin view)."""
        stmt = select(AppModel).where(AppModel.status != AppStatus.DELETED.value)
        if not include_suspended:
            stmt = stmt.where(AppModel.status == AppStatus.ACTIVE.value)
        res = await self._s.scalars(stmt.order_by(desc(AppModel.created_at)))
        return res.all()

    async def get_non_deleted_app(self, app_id: uuid.UUID) -> AppModel:
        app = await self._s.scalar(
            select(AppModel).where(
                AppModel.id == app_id,
                AppModel.status != AppStatus.DELETED.value,
            )
        )
        if app is None:
            raise ResourceNotFoundError("App", str(app_id))
        return app

    async def get_owned_app(
        self, app_id: uuid.UUID, owner_user_id: uuid.UUID
    ) -> AppModel:
        app = await self._s.scalar(
            select(AppModel).where(
                AppModel.id == app_id,
                AppModel.owner_user_id == owner_user_id,
                AppModel.status != AppStatus.DELETED.value,
            )
        )
        if app is None:
            raise ResourceNotFoundError("App", str(app_id))
        return app

    async def _apply_app_updates(
        self,
        app: AppModel,
        *,
        name: Optional[str] = None,
        status: Optional[str] = None,
        rpm_limit: Optional[int] = None,
        tpm_limit: Optional[int] = None,
        max_concurrent_runs: Optional[int] = None,
        settings: Optional[dict[str, Any]] = None,
    ) -> AppModel:
        if name is not None:
            app.name = name
        if status is not None:
            app.status = status
        if rpm_limit is not None:
            app.rpm_limit = rpm_limit
        if tpm_limit is not None:
            app.tpm_limit = tpm_limit
        if max_concurrent_runs is not None:
            app.max_concurrent_runs = max_concurrent_runs
        if settings is not None:
            app.settings = settings
        app.updated_at = utcnow()
        await self._s.flush()
        return app

    async def update_owned_app(
        self,
        app_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        *,
        name: Optional[str] = None,
        status: Optional[str] = None,
        rpm_limit: Optional[int] = None,
        tpm_limit: Optional[int] = None,
        max_concurrent_runs: Optional[int] = None,
        settings: Optional[dict[str, Any]] = None,
    ) -> AppModel:
        app = await self.get_owned_app(app_id, owner_user_id)
        return await self._apply_app_updates(
            app,
            name=name,
            status=status,
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            max_concurrent_runs=max_concurrent_runs,
            settings=settings,
        )

    async def update_app_admin(
        self,
        app_id: uuid.UUID,
        *,
        name: Optional[str] = None,
        status: Optional[str] = None,
        rpm_limit: Optional[int] = None,
        tpm_limit: Optional[int] = None,
        max_concurrent_runs: Optional[int] = None,
        settings: Optional[dict[str, Any]] = None,
    ) -> AppModel:
        app = await self.get_non_deleted_app(app_id)
        return await self._apply_app_updates(
            app,
            name=name,
            status=status,
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            max_concurrent_runs=max_concurrent_runs,
            settings=settings,
        )

    async def delete_owned_app(
        self, app_id: uuid.UUID, owner_user_id: uuid.UUID
    ) -> AppModel:
        app = await self.get_owned_app(app_id, owner_user_id)
        app.status = AppStatus.DELETED.value
        app.updated_at = utcnow()
        await self._s.flush()
        return app

    async def delete_app_admin(self, app_id: uuid.UUID) -> AppModel:
        app = await self.get_non_deleted_app(app_id)
        app.status = AppStatus.DELETED.value
        app.updated_at = utcnow()
        await self._s.flush()
        return app

    async def get_app(self, app_id: uuid.UUID) -> AppModel:
        app = await self._s.get(AppModel, app_id)
        if app is None:
            raise ResourceNotFoundError("App", str(app_id))
        return app

    async def find_app(self, app_id: uuid.UUID) -> Optional[AppModel]:
        return await self._s.get(AppModel, app_id)

    async def find_app_by_slug(self, slug: str) -> Optional[AppModel]:
        return await self._s.scalar(
            select(AppModel).where(AppModel.slug == slug.strip())
        )

    async def find_user(
        self, app_id: uuid.UUID, user_id: uuid.UUID
    ) -> Optional[UserModel]:
        return await self._s.scalar(
            select(UserModel).where(
                UserModel.id == user_id,
                UserModel.app_id == app_id,
            )
        )

    async def find_user_by_external_sub(
        self, app_id: uuid.UUID, external_sub: str
    ) -> Optional[UserModel]:
        return await self._s.scalar(
            select(UserModel).where(
                UserModel.app_id == app_id,
                UserModel.external_sub == external_sub,
            )
        )

    async def get_or_create_user_by_external_sub(
        self,
        *,
        app_id: uuid.UUID,
        external_sub: str,
        display_name: Optional[str] = None,
        email: Optional[str] = None,
    ) -> UserModel:
        existing = await self.find_user_by_external_sub(app_id, external_sub)
        if existing is not None:
            return existing
        user = UserModel(
            app_id=app_id,
            external_sub=external_sub,
            display_name=display_name or external_sub,
            email=email,
        )
        self._s.add(user)
        await self._s.flush()
        return user

    async def list_users(
        self,
        app_id: uuid.UUID,
        *,
        status: Optional[str] = None,
        external_sub: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Sequence[UserModel]:
        stmt = select(UserModel).where(UserModel.app_id == app_id)
        if status is not None:
            stmt = stmt.where(UserModel.status == status)
        if external_sub is not None:
            stmt = stmt.where(UserModel.external_sub == external_sub)
        if q is not None and q.strip():
            pattern = f"%{q.strip()}%"
            stmt = stmt.where(
                or_(
                    UserModel.external_sub.ilike(pattern),
                    UserModel.display_name.ilike(pattern),
                    UserModel.email.ilike(pattern),
                )
            )
        result = await self._s.scalars(
            stmt.order_by(UserModel.created_at).offset(offset).limit(limit)
        )
        return result.all()

    async def update_user(
        self,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        display_name: Optional[str] = None,
        email: Optional[str] = None,
        clear_email: bool = False,
        status: Optional[str] = None,
    ) -> UserModel:
        user = await self.get_user(app_id, user_id)
        if display_name is not None:
            user.display_name = display_name
        if clear_email:
            user.email = None
        elif email is not None:
            user.email = email
        if status is not None:
            user.status = status
        user.updated_at = utcnow()
        await self._s.flush()
        return user

    async def get_user_usage_summary(
        self, app_id: uuid.UUID, user_id: uuid.UUID
    ) -> dict[str, int]:
        row = (
            await self._s.execute(
                select(
                    func.count(UsageRecordModel.id),
                    func.coalesce(func.sum(UsageRecordModel.prompt_tokens), 0),
                    func.coalesce(func.sum(UsageRecordModel.completion_tokens), 0),
                    func.coalesce(func.sum(UsageRecordModel.total_tokens), 0),
                    func.coalesce(func.sum(UsageRecordModel.cost_usd_micros), 0),
                ).where(
                    UsageRecordModel.app_id == app_id,
                    UsageRecordModel.user_id == user_id,
                )
            )
        ).one()
        return {
            "total_billed_runs": int(row[0]),
            "prompt_tokens": int(row[1]),
            "completion_tokens": int(row[2]),
            "total_tokens": int(row[3]),
            "cost_usd_micros": int(row[4]),
        }

    async def list_user_usage_records(
        self,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        limit: int = 50,
    ) -> Sequence[UsageRecordModel]:
        res = await self._s.scalars(
            select(UsageRecordModel)
            .where(
                UsageRecordModel.app_id == app_id,
                UsageRecordModel.user_id == user_id,
            )
            .order_by(desc(UsageRecordModel.created_at))
            .limit(limit)
        )
        return res.all()

    async def create_user(
        self,
        *,
        app_id: uuid.UUID,
        external_sub: str,
        display_name: str,
        email: Optional[str] = None,
    ) -> UserModel:
        existing = await self._s.scalar(
            select(UserModel).where(
                UserModel.app_id == app_id,
                UserModel.external_sub == external_sub,
            )
        )
        if existing is not None:
            raise ConflictError(
                f"User with external_sub '{external_sub}' already exists in app"
            )
        user = UserModel(
            app_id=app_id,
            external_sub=external_sub,
            display_name=display_name,
            email=email,
        )
        self._s.add(user)
        await self._s.flush()
        return user

    async def get_user(self, app_id: uuid.UUID, user_id: uuid.UUID) -> UserModel:
        user = await self._s.scalar(
            select(UserModel).where(
                UserModel.id == user_id,
                UserModel.app_id == app_id,
            )
        )
        if user is None:
            raise ResourceNotFoundError("User", str(user_id))
        return user

    async def create_api_key(
        self,
        *,
        app_id: uuid.UUID,
        name: str,
        scopes: Optional[list[str]] = None,
        default_user_id: Optional[uuid.UUID] = None,
        expires_at: Optional[datetime] = None,
    ) -> tuple[AppApiKeyModel, str]:
        raw_secret = f"sk-app-{secrets.token_urlsafe(32)}"
        prefix = raw_secret[:16]
        record = AppApiKeyModel(
            app_id=app_id,
            name=name,
            key_prefix=prefix,
            key_hash=hash_api_key(raw_secret),
            scopes=scopes or ["agents:read", "agents:write", "conversations:write", "runs:write"],
            default_user_id=default_user_id,
            is_active=True,
            expires_at=expires_at,
        )
        self._s.add(record)
        await self._s.flush()
        return record, raw_secret

    async def list_api_keys(self, app_id: uuid.UUID) -> Sequence[AppApiKeyModel]:
        result = await self._s.scalars(
            select(AppApiKeyModel)
            .where(AppApiKeyModel.app_id == app_id)
            .order_by(AppApiKeyModel.created_at)
        )
        return result.all()

    async def get_api_key(
        self, app_id: uuid.UUID, key_id: uuid.UUID
    ) -> AppApiKeyModel:
        record = await self._s.scalar(
            select(AppApiKeyModel).where(
                AppApiKeyModel.id == key_id,
                AppApiKeyModel.app_id == app_id,
            )
        )
        if record is None:
            raise ResourceNotFoundError("ApiKey", str(key_id))
        return record

    async def revoke_api_key(
        self, app_id: uuid.UUID, key_id: uuid.UUID
    ) -> AppApiKeyModel:
        """Deactivate a key. Idempotent: revoking a revoked key is a no-op."""
        record = await self.get_api_key(app_id, key_id)
        record.is_active = False
        await self._s.flush()
        return record

    async def rotate_api_key(
        self,
        app_id: uuid.UUID,
        key_id: uuid.UUID,
        *,
        expires_at: Optional[datetime] = None,
    ) -> tuple[AppApiKeyModel, str]:
        """Issue a new secret with the same name, scopes and identity, and revoke the old key."""
        old = await self.get_api_key(app_id, key_id)
        if not old.is_active:
            raise InvalidStateTransitionError("Cannot rotate a revoked API key")
        old.is_active = False
        new_record, raw_secret = await self.create_api_key(
            app_id=app_id,
            name=old.name,
            scopes=list(old.scopes or []),
            default_user_id=old.default_user_id,
            expires_at=expires_at,
        )
        return new_record, raw_secret

    async def verify_api_key(self, raw_key: str) -> Optional[AppApiKeyModel]:
        key_hash = hash_api_key(raw_key)
        record = await self._s.scalar(
            select(AppApiKeyModel).where(
                AppApiKeyModel.key_hash == key_hash,
                AppApiKeyModel.is_active.is_(True),
            )
        )
        if record is None:
            return None
        if record.expires_at and record.expires_at < utcnow():
            return None
        now = utcnow()
        if (
            record.last_used_at is None
            or (now - record.last_used_at) >= timedelta(minutes=5)
        ):
            record.last_used_at = now
            await self._s.flush()
        return record


class AuditLogRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def record_event(
        self,
        *,
        app_id: uuid.UUID,
        actor_user_id: Optional[uuid.UUID],
        action: str,
        resource_type: str,
        resource_id: str,
        details: Optional[dict[str, Any]] = None,
        ip_address: Optional[str] = None,
    ) -> AuditLogModel:
        entry = AuditLogModel(
            app_id=app_id,
            actor_user_id=actor_user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details or {},
            ip_address=ip_address,
        )
        self._s.add(entry)
        await self._s.flush()
        return entry

    async def list_audit_logs(
        self,
        app_id: uuid.UUID,
        *,
        action: Optional[str] = None,
        resource_type: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Sequence[AuditLogModel]:
        stmt = select(AuditLogModel).where(AuditLogModel.app_id == app_id)
        if action is not None:
            stmt = stmt.where(AuditLogModel.action == action)
        if resource_type is not None:
            stmt = stmt.where(AuditLogModel.resource_type == resource_type)
        res = await self._s.scalars(
            stmt.order_by(desc(AuditLogModel.created_at))
            .offset(offset)
            .limit(limit)
        )
        return res.all()


class AgentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    @staticmethod
    def _snapshot_from_agent(agent: AgentModel) -> dict[str, Any]:
        return {
            "slug": agent.slug,
            "name": agent.name,
            "description": agent.description,
            "template_type": agent.template_type,
            "system_instruction": agent.system_instruction,
            "model_provider": agent.model_provider,
            "model_name": agent.model_name,
            "temperature": agent.temperature,
            "enabled_tools": list(agent.enabled_tools or []),
            "mcp_servers": list(agent.mcp_servers or []),
            "skills": list(agent.skills or []),
            "plugins": list(agent.plugins or []),
            "memory_enabled": agent.memory_enabled,
            "config": dict(agent.config or {}),
        }

    async def create_agent(
        self,
        *,
        app_id: uuid.UUID,
        slug: str,
        name: str,
        description: Optional[str] = None,
        template_type: str = "llm_assistant",
        system_instruction: str = "You are a helpful AI assistant.",
        model_provider: str = "gemini",
        model_name: str = "gemini-2.5-flash",
        temperature: float = 0.2,
        enabled_tools: Optional[list[str]] = None,
        mcp_servers: Optional[list[dict[str, Any]]] = None,
        skills: Optional[list[dict[str, Any]]] = None,
        plugins: Optional[list[Any]] = None,
        memory_enabled: bool = True,
        publish_status: str = "published",
        config: Optional[dict[str, Any]] = None,
    ) -> AgentModel:
        existing = await self._s.scalar(
            select(AgentModel).where(
                AgentModel.app_id == app_id,
                AgentModel.slug == slug,
            )
        )
        if existing is not None:
            raise ConflictError(f"Agent with slug '{slug}' already exists in app")
        pub_status = (publish_status or "published").strip().lower()
        agent = AgentModel(
            app_id=app_id,
            slug=slug,
            name=name,
            description=description,
            template_type=template_type,
            system_instruction=system_instruction,
            model_provider=model_provider,
            model_name=model_name,
            temperature=temperature,
            enabled_tools=enabled_tools or [],
            mcp_servers=mcp_servers or [],
            skills=skills or [],
            plugins=plugins or [],
            memory_enabled=memory_enabled,
            version=1,
            publish_status=pub_status,
            published_version=1 if pub_status == "published" else None,
            config=config or {},
        )
        self._s.add(agent)
        await self._s.flush()
        self._s.add(
            AgentAppBindingModel(
                app_id=app_id,
                agent_id=agent.id,
                is_enabled=True,
            )
        )
        if pub_status == "published":
            self._s.add(
                AgentVersionModel(
                    app_id=app_id,
                    agent_id=agent.id,
                    version=1,
                    snapshot=self._snapshot_from_agent(agent),
                )
            )
        await self._s.flush()
        return agent

    async def get_agent(self, app_id: uuid.UUID, agent_id: uuid.UUID) -> AgentModel:
        agent = await self._s.scalar(
            select(AgentModel).where(
                AgentModel.id == agent_id,
                AgentModel.app_id == app_id,
                AgentModel.is_active.is_(True),
            )
        )
        if agent is None:
            raise ResourceNotFoundError("Agent", str(agent_id))
        return agent

    async def list_agents(self, app_id: uuid.UUID) -> Sequence[AgentModel]:
        res = await self._s.scalars(
            select(AgentModel)
            .where(AgentModel.app_id == app_id, AgentModel.is_active.is_(True))
            .order_by(desc(AgentModel.created_at))
        )
        return res.all()

    async def update_agent(
        self,
        app_id: uuid.UUID,
        agent_id: uuid.UUID,
        **updates: Any,
    ) -> AgentModel:
        agent = await self.get_agent(app_id, agent_id)
        for key, value in updates.items():
            if value is not None and hasattr(agent, key):
                setattr(agent, key, value)
        agent.version += 1
        agent.updated_at = utcnow()
        await self._s.flush()
        return agent

    async def delete_agent(self, app_id: uuid.UUID, agent_id: uuid.UUID) -> None:
        agent = await self.get_agent(app_id, agent_id)
        agent.is_active = False
        agent.publish_status = "archived"
        agent.updated_at = utcnow()
        await self._s.execute(
            update(AgentAppBindingModel)
            .where(
                AgentAppBindingModel.app_id == app_id,
                AgentAppBindingModel.agent_id == agent_id,
            )
            .values(is_enabled=False, updated_at=utcnow())
        )
        await self._s.flush()

    async def publish_agent(
        self,
        app_id: uuid.UUID,
        agent_id: uuid.UUID,
        *,
        actor_user_id: Optional[uuid.UUID] = None,
    ) -> AgentVersionModel:
        agent = await self.get_agent(app_id, agent_id)
        existing_ver = await self._s.scalar(
            select(AgentVersionModel).where(
                AgentVersionModel.app_id == app_id,
                AgentVersionModel.agent_id == agent.id,
                AgentVersionModel.version == agent.version,
            )
        )
        if existing_ver is None:
            existing_ver = AgentVersionModel(
                app_id=app_id,
                agent_id=agent.id,
                version=agent.version,
                snapshot=self._snapshot_from_agent(agent),
                published_by_user_id=actor_user_id,
            )
            self._s.add(existing_ver)
        agent.publish_status = "published"
        agent.published_version = agent.version
        agent.updated_at = utcnow()
        await self._s.flush()
        return existing_ver

    async def list_agent_versions(
        self, app_id: uuid.UUID, agent_id: uuid.UUID
    ) -> Sequence[AgentVersionModel]:
        await self.get_agent(app_id, agent_id)
        res = await self._s.scalars(
            select(AgentVersionModel)
            .where(
                AgentVersionModel.app_id == app_id,
                AgentVersionModel.agent_id == agent_id,
            )
            .order_by(desc(AgentVersionModel.version))
        )
        return res.all()

    async def bind_agent_to_app(
        self,
        *,
        target_app_id: uuid.UUID,
        agent_id: uuid.UUID,
        is_enabled: bool = True,
        allowed_tools_override: Optional[list[str]] = None,
        config_override: Optional[dict[str, Any]] = None,
    ) -> AgentAppBindingModel:
        binding = await self._s.scalar(
            select(AgentAppBindingModel).where(
                AgentAppBindingModel.app_id == target_app_id,
                AgentAppBindingModel.agent_id == agent_id,
            )
        )
        if binding is None:
            binding = AgentAppBindingModel(
                app_id=target_app_id,
                agent_id=agent_id,
                is_enabled=is_enabled,
                allowed_tools_override=allowed_tools_override,
                config_override=config_override or {},
            )
            self._s.add(binding)
        else:
            binding.is_enabled = is_enabled
            if allowed_tools_override is not None:
                binding.allowed_tools_override = allowed_tools_override
            if config_override is not None:
                binding.config_override = config_override
            binding.updated_at = utcnow()
        await self._s.flush()
        return binding

    async def unbind_agent_from_app(
        self, target_app_id: uuid.UUID, agent_id: uuid.UUID
    ) -> None:
        binding = await self._s.scalar(
            select(AgentAppBindingModel).where(
                AgentAppBindingModel.app_id == target_app_id,
                AgentAppBindingModel.agent_id == agent_id,
            )
        )
        if binding is None:
            raise ResourceNotFoundError("AgentAppBinding", str(agent_id))
        await self._s.delete(binding)
        await self._s.flush()

    async def list_bindings_for_app(
        self, app_id: uuid.UUID
    ) -> Sequence[AgentAppBindingModel]:
        res = await self._s.scalars(
            select(AgentAppBindingModel)
            .where(AgentAppBindingModel.app_id == app_id)
            .order_by(desc(AgentAppBindingModel.created_at))
        )
        return res.all()

    async def get_binding_for_app(
        self, app_id: uuid.UUID, agent_id: uuid.UUID
    ) -> Optional[AgentAppBindingModel]:
        return await self._s.scalar(
            select(AgentAppBindingModel).where(
                AgentAppBindingModel.app_id == app_id,
                AgentAppBindingModel.agent_id == agent_id,
            )
        )

    @staticmethod
    def apply_binding_overrides(
        agent: AgentModel, binding: Optional[AgentAppBindingModel]
    ) -> AgentModel:
        if binding is None:
            return agent
        if not binding.is_enabled:
            raise PermissionDeniedError(
                f"Agent '{agent.id}' binding is disabled for this app"
            )
        has_tools_override = binding.allowed_tools_override is not None
        has_cfg_override = bool(binding.config_override)
        if not has_tools_override and not has_cfg_override:
            return agent
        merged_cfg = {**dict(agent.config or {}), **dict(binding.config_override or {})}
        return AgentModel(
            id=agent.id,
            app_id=agent.app_id,
            slug=agent.slug,
            name=agent.name,
            description=agent.description,
            template_type=agent.template_type,
            system_instruction=agent.system_instruction,
            model_provider=agent.model_provider,
            model_name=agent.model_name,
            temperature=agent.temperature,
            enabled_tools=(
                list(binding.allowed_tools_override)
                if binding.allowed_tools_override is not None
                else list(agent.enabled_tools or [])
            ),
            mcp_servers=list(agent.mcp_servers or []),
            skills=list(agent.skills or []),
            plugins=list(agent.plugins or []),
            memory_enabled=agent.memory_enabled,
            version=agent.version,
            publish_status=agent.publish_status,
            published_version=agent.published_version,
            is_active=agent.is_active,
            config=merged_cfg,
            created_at=agent.created_at,
            updated_at=agent.updated_at,
        )

    @classmethod
    async def resolve_effective_agent(
        cls,
        db_manager: Any,
        *,
        app_id: uuid.UUID,
        agent_id: uuid.UUID,
        db_session: Optional[AsyncSession] = None,
    ) -> AgentModel:
        """Resolve an owned or bound active Agent for `app_id`, applying any binding overrides."""

        async def _lookup_in_app_session(sess: AsyncSession) -> tuple[Optional[AgentModel], Optional[AgentAppBindingModel]]:
            repo = cls(sess)
            binding = await repo.get_binding_for_app(app_id, agent_id)
            owned = await sess.scalar(
                select(AgentModel).where(
                    AgentModel.id == agent_id,
                    AgentModel.app_id == app_id,
                    AgentModel.is_active.is_(True),
                )
            )
            return owned, binding

        if db_session is not None:
            owned, binding = await _lookup_in_app_session(db_session)
        else:
            async with db_manager.session(app_id=app_id) as scoped_sess:
                owned, binding = await _lookup_in_app_session(scoped_sess)

        if owned is not None:
            return cls.apply_binding_overrides(owned, binding)
        if binding is None or not binding.is_enabled:
            raise ResourceNotFoundError("Agent", str(agent_id))

        # Binding exists and is enabled in `app_id`; load referenced cross-app agent safely.
        async with db_manager.session(system=True) as sys_session:
            bound_agent = await sys_session.scalar(
                select(AgentModel).where(
                    AgentModel.id == agent_id,
                    AgentModel.is_active.is_(True),
                )
            )
            if bound_agent is None:
                raise ResourceNotFoundError("Agent", str(agent_id))
            return cls.apply_binding_overrides(bound_agent, binding)

    @classmethod
    async def list_callable_published_agents(
        cls,
        db_manager: Any,
        *,
        app_id: uuid.UUID,
        exclude_agent_id: Optional[uuid.UUID] = None,
        query: Optional[str] = None,
        limit: int = 20,
    ) -> list[AgentModel]:
        """List active, published Agents owned by or enabled-bound to `app_id`."""
        async with db_manager.session(app_id=app_id) as db_session:
            owned_res = await db_session.scalars(
                select(AgentModel).where(
                    AgentModel.app_id == app_id,
                    AgentModel.is_active.is_(True),
                    AgentModel.publish_status == "published",
                )
            )
            owned_agents = list(owned_res.all())
            bindings_res = await db_session.scalars(
                select(AgentAppBindingModel).where(
                    AgentAppBindingModel.app_id == app_id,
                )
            )
            bindings_by_agent_id = {b.agent_id: b for b in bindings_res.all()}

        effective: list[AgentModel] = []
        seen_ids: set[uuid.UUID] = set()
        for agent in owned_agents:
            seen_ids.add(agent.id)
            if exclude_agent_id is not None and agent.id == exclude_agent_id:
                continue
            binding = bindings_by_agent_id.get(agent.id)
            if binding is not None and not binding.is_enabled:
                continue
            effective.append(cls.apply_binding_overrides(agent, binding))

        external_bindings = [
            b
            for aid, b in bindings_by_agent_id.items()
            if aid not in seen_ids
            and b.is_enabled
            and (exclude_agent_id is None or aid != exclude_agent_id)
        ]
        if external_bindings:
            ext_ids = [b.agent_id for b in external_bindings]
            async with db_manager.session(system=True) as sys_session:
                ext_res = await sys_session.scalars(
                    select(AgentModel).where(
                        AgentModel.id.in_(ext_ids),
                        AgentModel.is_active.is_(True),
                        AgentModel.publish_status == "published",
                    )
                )
                for ext_agent in ext_res.all():
                    binding = bindings_by_agent_id.get(ext_agent.id)
                    if binding is not None and binding.is_enabled:
                        effective.append(cls.apply_binding_overrides(ext_agent, binding))

        needle = (query or "").strip().lower()
        if needle:
            effective = [
                ag
                for ag in effective
                if needle in (ag.slug or "").lower()
                or needle in (ag.name or "").lower()
                or needle in (ag.description or "").lower()
            ]
        effective.sort(key=lambda a: (a.slug or "", str(a.id)))
        return effective[: max(1, min(int(limit), 100))]

    @classmethod
    async def resolve_effective_published_agent_by_slug(
        cls,
        db_manager: Any,
        *,
        app_id: uuid.UUID,
        slug: str,
    ) -> AgentModel:
        """Resolve an active, published Agent by `slug` within `app_id` (owned or enabled-bound)."""
        norm_slug = (slug or "").strip()
        if not norm_slug:
            raise ResourceNotFoundError("Agent", slug)
        async with db_manager.session(app_id=app_id) as db_session:
            repo = cls(db_session)
            owned = await db_session.scalar(
                select(AgentModel).where(
                    AgentModel.app_id == app_id,
                    AgentModel.slug == norm_slug,
                    AgentModel.is_active.is_(True),
                    AgentModel.publish_status == "published",
                )
            )
            if owned is not None:
                binding = await repo.get_binding_for_app(app_id, owned.id)
                if binding is not None and not binding.is_enabled:
                    raise PermissionDeniedError(
                        f"Agent '{norm_slug}' is disabled for this app"
                    )
                return cls.apply_binding_overrides(owned, binding)

            enabled_bindings = list(
                (
                    await db_session.scalars(
                        select(AgentAppBindingModel).where(
                            AgentAppBindingModel.app_id == app_id,
                            AgentAppBindingModel.is_enabled.is_(True),
                        )
                    )
                ).all()
            )
            if not enabled_bindings:
                raise ResourceNotFoundError("Agent", norm_slug)
            bindings_by_id = {b.agent_id: b for b in enabled_bindings}

        async with db_manager.session(system=True) as sys_session:
            bound_agent = await sys_session.scalar(
                select(AgentModel).where(
                    AgentModel.id.in_(list(bindings_by_id.keys())),
                    AgentModel.slug == norm_slug,
                    AgentModel.is_active.is_(True),
                    AgentModel.publish_status == "published",
                )
            )
            if bound_agent is None:
                raise ResourceNotFoundError("Agent", norm_slug)
            return cls.apply_binding_overrides(bound_agent, bindings_by_id.get(bound_agent.id))


class ConversationRepository:
    """Manages business Conversations and their decoupled AdkSessionBinding records."""

    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def _verify_agent_accessible(
        self, app_id: uuid.UUID, agent_id: uuid.UUID
    ) -> None:
        owned = await self._s.scalar(
            select(AgentModel).where(
                AgentModel.id == agent_id,
                AgentModel.app_id == app_id,
                AgentModel.is_active.is_(True),
            )
        )
        if owned is not None:
            binding = await self._s.scalar(
                select(AgentAppBindingModel).where(
                    AgentAppBindingModel.app_id == app_id,
                    AgentAppBindingModel.agent_id == agent_id,
                )
            )
            if binding is not None and not binding.is_enabled:
                raise PermissionDeniedError(
                    f"Agent '{agent_id}' is disabled for this app"
                )
            return
        binding = await self._s.scalar(
            select(AgentAppBindingModel).where(
                AgentAppBindingModel.app_id == app_id,
                AgentAppBindingModel.agent_id == agent_id,
                AgentAppBindingModel.is_enabled.is_(True),
            )
        )
        if binding is None:
            raise ResourceNotFoundError("Agent", str(agent_id))

    async def create_conversation(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        agent_id: uuid.UUID,
        title: str = "New Conversation",
        metadata_json: Optional[dict[str, Any]] = None,
        conversation_id: Optional[uuid.UUID] = None,
    ) -> ConversationModel:
        await self._verify_agent_accessible(app_id, agent_id)

        conv = ConversationModel(
            **(
                {"id": conversation_id}
                if conversation_id is not None
                else {}
            ),
            app_id=app_id,
            user_id=user_id,
            agent_id=agent_id,
            title=title,
            status=ConversationStatus.ACTIVE.value,
            active_adk_session_id=None,
            session_generation=0,
            metadata_json=metadata_json or {},
        )
        self._s.add(conv)
        await self._s.flush()
        return conv

    async def get_or_create_agui_conversation(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        agent_id: uuid.UUID,
        thread_id: str,
    ) -> ConversationModel:
        """Resolve an AG-UI `threadId` to an app/user/agent-scoped Conversation, creating one if absent."""
        await self._verify_agent_accessible(app_id, agent_id)

        parsed_uuid: Optional[uuid.UUID] = None
        try:
            parsed_uuid = uuid.UUID(thread_id)
        except (ValueError, TypeError, AttributeError):
            parsed_uuid = None

        if parsed_uuid is not None:
            existing_by_id = await self._s.scalar(
                select(ConversationModel).where(
                    ConversationModel.id == parsed_uuid,
                    ConversationModel.app_id == app_id,
                    ConversationModel.user_id == user_id,
                    ConversationModel.status != ConversationStatus.DELETED.value,
                )
            )
            if existing_by_id is not None:
                if existing_by_id.agent_id != agent_id:
                    raise ConflictError(
                        f"Thread '{thread_id}' is already bound to a different agent"
                    )
                return existing_by_id

        existing_by_thread = await self._s.scalar(
            select(ConversationModel).where(
                ConversationModel.app_id == app_id,
                ConversationModel.user_id == user_id,
                ConversationModel.agent_id == agent_id,
                ConversationModel.status != ConversationStatus.DELETED.value,
                ConversationModel.metadata_json["agui_thread_id"].astext == thread_id,
            )
        )
        if existing_by_thread is not None:
            return existing_by_thread

        can_use_parsed_id = False
        if parsed_uuid is not None:
            pk_taken = bool(
                await self._s.scalar(
                    text("SELECT saas_conversation_id_exists(:cid)"),
                    {"cid": parsed_uuid},
                )
            )
            can_use_parsed_id = not pk_taken

        return await self.create_conversation(
            app_id=app_id,
            user_id=user_id,
            agent_id=agent_id,
            title=f"AG-UI Thread {thread_id[:48]}",
            metadata_json={"agui_thread_id": thread_id},
            conversation_id=parsed_uuid if can_use_parsed_id else None,
        )

    async def get_conversation(
        self,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
    ) -> ConversationModel:
        stmt = select(ConversationModel).where(
            ConversationModel.id == conversation_id,
            ConversationModel.app_id == app_id,
            ConversationModel.status != ConversationStatus.DELETED.value,
        )
        if user_id is not None:
            stmt = stmt.where(ConversationModel.user_id == user_id)
        conv = await self._s.scalar(stmt)
        if conv is None:
            raise ResourceNotFoundError("Conversation", str(conversation_id))
        return conv

    async def list_conversations(
        self,
        app_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        limit: int = 50,
    ) -> Sequence[ConversationModel]:
        stmt = (
            select(ConversationModel)
            .where(
                ConversationModel.app_id == app_id,
                ConversationModel.status != ConversationStatus.DELETED.value,
            )
            .order_by(desc(ConversationModel.updated_at))
            .limit(limit)
        )
        if user_id is not None:
            stmt = stmt.where(ConversationModel.user_id == user_id)
        res = await self._s.scalars(stmt)
        return res.all()

    async def update_conversation(
        self,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
        *,
        user_id: Optional[uuid.UUID] = None,
        title: Optional[str] = None,
        status: Optional[str] = None,
        metadata_json: Optional[dict[str, Any]] = None,
    ) -> ConversationModel:
        conv = await self.get_conversation(app_id, conversation_id, user_id=user_id)
        if title is not None:
            conv.title = title
        if status is not None:
            conv.status = status
        if metadata_json is not None:
            conv.metadata_json = metadata_json
        conv.updated_at = utcnow()
        await self._s.flush()
        return conv

    async def soft_delete_conversation(
        self,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
        *,
        user_id: Optional[uuid.UUID] = None,
    ) -> None:
        conv = await self.get_conversation(app_id, conversation_id, user_id=user_id)
        conv.status = ConversationStatus.DELETED.value
        conv.updated_at = utcnow()
        await self._s.flush()

    async def touch_last_message_at(
        self,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
    ) -> None:
        now = utcnow()
        await self._s.execute(
            update(ConversationModel)
            .where(
                ConversationModel.id == conversation_id,
                ConversationModel.app_id == app_id,
            )
            .values(last_message_at=now, updated_at=now)
        )
        await self._s.flush()

    async def create_session_binding(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        agent_id: uuid.UUID,
        adk_app_name: str,
        adk_user_id: str,
        adk_session_id: str,
        rotate_existing: bool = True,
    ) -> AdkSessionBindingModel:
        conv = await self.get_conversation(app_id, conversation_id, user_id=user_id)
        if rotate_existing:
            await self._s.execute(
                update(AdkSessionBindingModel)
                .where(
                    AdkSessionBindingModel.app_id == app_id,
                    AdkSessionBindingModel.conversation_id == conversation_id,
                    AdkSessionBindingModel.status == AdkSessionStatus.ACTIVE.value,
                )
                .values(
                    status=AdkSessionStatus.ROTATED.value,
                    updated_at=utcnow(),
                )
            )
        next_gen = conv.session_generation + 1
        binding = AdkSessionBindingModel(
            app_id=app_id,
            user_id=user_id,
            conversation_id=conversation_id,
            agent_id=agent_id,
            adk_app_name=adk_app_name,
            adk_user_id=adk_user_id,
            adk_session_id=adk_session_id,
            generation=next_gen,
            status=AdkSessionStatus.ACTIVE.value,
        )
        self._s.add(binding)
        conv.active_adk_session_id = adk_session_id
        conv.session_generation = next_gen
        conv.updated_at = utcnow()
        await self._s.flush()
        return binding

    async def get_verified_session_binding(
        self,
        *,
        app_id: uuid.UUID,
        adk_session_id: str,
        user_id: Optional[uuid.UUID] = None,
    ) -> AdkSessionBindingModel:
        """Verify server-side app & user ownership of an ADK session ID."""
        binding = await self._s.scalar(
            select(AdkSessionBindingModel).where(
                AdkSessionBindingModel.adk_session_id == adk_session_id
            )
        )
        if binding is None:
            owner_app = await self._s.scalar(
                text("SELECT saas_check_session_binding_app(:sid)"),
                {"sid": adk_session_id},
            )
            if owner_app is not None and owner_app != app_id:
                raise PermissionDeniedError(
                    f"ADK session '{adk_session_id}' does not belong to app '{app_id}'"
                )
            raise ResourceNotFoundError("AdkSessionBinding", adk_session_id)
        if binding.app_id != app_id:
            raise PermissionDeniedError(
                f"ADK session '{adk_session_id}' does not belong to app '{app_id}'"
            )
        if user_id is not None and binding.user_id != user_id:
            raise PermissionDeniedError(
                f"ADK session '{adk_session_id}' does not belong to user '{user_id}'"
            )
        return binding

    async def list_session_bindings(
        self,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
    ) -> Sequence[AdkSessionBindingModel]:
        res = await self._s.scalars(
            select(AdkSessionBindingModel)
            .where(
                AdkSessionBindingModel.app_id == app_id,
                AdkSessionBindingModel.conversation_id == conversation_id,
            )
            .order_by(desc(AdkSessionBindingModel.generation))
        )
        return res.all()


class RunRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create_run(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        agent_id: uuid.UUID,
        adk_session_id: str,
        input_payload: dict[str, Any],
        auto_resume_on_crash: bool = False,
        run_id: Optional[uuid.UUID] = None,
        parent_run_id: Optional[uuid.UUID] = None,
        adk_invocation_id: Optional[str] = None,
        client_thread_id: Optional[str] = None,
        client_run_id: Optional[str] = None,
        client_parent_run_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        idempotency_fingerprint: Optional[str] = None,
    ) -> RunModel:
        run = RunModel(
            id=run_id or uuid.uuid4(),
            app_id=app_id,
            user_id=user_id,
            conversation_id=conversation_id,
            agent_id=agent_id,
            adk_session_id=adk_session_id,
            parent_run_id=parent_run_id,
            client_thread_id=client_thread_id,
            client_run_id=client_run_id,
            client_parent_run_id=client_parent_run_id,
            adk_invocation_id=adk_invocation_id,
            idempotency_key=idempotency_key,
            idempotency_fingerprint=idempotency_fingerprint,
            status=RunStatus.QUEUED.value,
            input_payload=input_payload,
            auto_resume_on_crash=auto_resume_on_crash,
            checkpoint_seq=0,
            last_event_seq=0,
        )
        self._s.add(run)
        await self._s.flush()
        return run

    async def find_by_idempotency_key(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        idempotency_key: str,
    ) -> Optional[RunModel]:
        return await self._s.scalar(
            select(RunModel).where(
                RunModel.app_id == app_id,
                RunModel.user_id == user_id,
                RunModel.idempotency_key == idempotency_key,
            )
        )

    async def find_latest_paused_run(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        interrupt_id: Optional[str] = None,
    ) -> Optional[RunModel]:
        res = await self._s.scalars(
            select(RunModel)
            .where(
                RunModel.app_id == app_id,
                RunModel.user_id == user_id,
                RunModel.conversation_id == conversation_id,
                RunModel.status == RunStatus.PAUSED.value,
                RunModel.resumed_by_run_id.is_(None),
            )
            .order_by(desc(RunModel.created_at))
        )
        paused_runs = list(res.all())
        if not paused_runs:
            return None
        if not interrupt_id:
            return paused_runs[0]
        for candidate in paused_runs:
            payload = candidate.interrupt_payload or {}
            items = payload.get("interrupts") if isinstance(payload, dict) else None
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and (
                        item.get("id") == interrupt_id
                        or item.get("toolCallId") == interrupt_id
                        or item.get("tool_call_id") == interrupt_id
                    ):
                        return candidate
        return paused_runs[0]

    async def set_adk_invocation_id(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        adk_invocation_id: str,
    ) -> None:
        await self._s.execute(
            update(RunModel)
            .where(RunModel.id == run_id, RunModel.app_id == app_id)
            .values(adk_invocation_id=adk_invocation_id, updated_at=utcnow())
        )
        await self._s.flush()

    async def get_run(
        self,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
    ) -> RunModel:
        stmt = select(RunModel).where(
            RunModel.id == run_id,
            RunModel.app_id == app_id,
        )
        if user_id is not None:
            stmt = stmt.where(RunModel.user_id == user_id)
        run = await self._s.scalar(stmt)
        if run is None:
            raise ResourceNotFoundError("Run", str(run_id))
        return run

    async def list_conversation_runs(
        self,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
    ) -> Sequence[RunModel]:
        res = await self._s.scalars(
            select(RunModel)
            .where(
                RunModel.app_id == app_id,
                RunModel.conversation_id == conversation_id,
            )
            .order_by(desc(RunModel.created_at))
        )
        return res.all()

    async def list_runs(
        self,
        app_id: uuid.UUID,
        *,
        user_id: Optional[uuid.UUID] = None,
        conversation_id: Optional[uuid.UUID] = None,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[RunModel]:
        stmt = select(RunModel).where(RunModel.app_id == app_id)
        if user_id is not None:
            stmt = stmt.where(RunModel.user_id == user_id)
        if conversation_id is not None:
            stmt = stmt.where(RunModel.conversation_id == conversation_id)
        if status is not None:
            stmt = stmt.where(RunModel.status == status)
        res = await self._s.scalars(
            stmt.order_by(desc(RunModel.created_at))
            .offset(offset)
            .limit(limit)
        )
        return res.all()

    async def claim_queued_run(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        worker_id: str,
        lease_ttl_seconds: int,
    ) -> Optional[RunModel]:
        """Atomically claim a queued, non-cancelled Run via `FOR UPDATE SKIP LOCKED`."""
        stmt = (
            select(RunModel)
            .where(
                RunModel.id == run_id,
                RunModel.app_id == app_id,
                RunModel.status == RunStatus.QUEUED.value,
                RunModel.cancel_requested_at.is_(None),
            )
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        run = await self._s.scalar(stmt)
        if run is None:
            return None
        now = utcnow()
        run.status = RunStatus.RUNNING.value
        run.worker_id = worker_id
        run.started_at = run.started_at or now
        run.lease_expires_at = now + timedelta(seconds=lease_ttl_seconds)
        run.updated_at = now
        await self._s.flush()
        return run

    async def mark_running(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        worker_id: str,
        lease_ttl_seconds: int,
    ) -> RunModel:
        stmt = (
            select(RunModel)
            .where(RunModel.id == run_id, RunModel.app_id == app_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        run = await self._s.scalar(stmt)
        if run is None:
            raise ResourceNotFoundError("Run", str(run_id))
        if (
            run.status not in (RunStatus.QUEUED.value, RunStatus.RUNNING.value)
            or run.cancel_requested_at is not None
        ):
            return run
        now = utcnow()
        run.status = RunStatus.RUNNING.value
        run.worker_id = worker_id
        run.started_at = run.started_at or now
        run.lease_expires_at = now + timedelta(seconds=lease_ttl_seconds)
        run.updated_at = now
        await self._s.flush()
        return run

    async def refresh_lease(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        worker_id: str,
        lease_ttl_seconds: int,
    ) -> bool:
        now = utcnow()
        res = await self._s.execute(
            update(RunModel)
            .where(
                RunModel.id == run_id,
                RunModel.app_id == app_id,
                RunModel.worker_id == worker_id,
                RunModel.status.in_([RunStatus.RUNNING.value, RunStatus.CANCELLING.value]),
            )
            .values(
                lease_expires_at=now + timedelta(seconds=lease_ttl_seconds),
                updated_at=now,
            )
        )
        await self._s.flush()
        return (res.rowcount or 0) > 0

    async def request_cancel_atomic(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
    ) -> tuple[RunModel, str, int]:
        """Atomically lock the Run row (`populate_existing=True`) and transition cancel state."""
        stmt = (
            select(RunModel)
            .where(RunModel.id == run_id, RunModel.app_id == app_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if user_id is not None:
            stmt = stmt.where(RunModel.user_id == user_id)
        run = await self._s.scalar(stmt)
        if run is None:
            raise ResourceNotFoundError("Run", str(run_id))
        prev_status = run.status
        prev_last_seq = run.last_event_seq
        now = utcnow()
        if run.status in (
            RunStatus.COMPLETED.value,
            RunStatus.FAILED.value,
            RunStatus.CANCELLED.value,
        ):
            return run, prev_status, prev_last_seq
        run.cancel_requested_at = run.cancel_requested_at or now
        if run.status in (RunStatus.QUEUED.value, RunStatus.PAUSED.value):
            run.status = RunStatus.CANCELLED.value
            run.finished_at = now
            run.lease_expires_at = None
            run.error_code = "RUN_CANCELLED"
            run.error_message = "Run cancelled by user"
        else:
            run.status = RunStatus.CANCELLING.value
        run.updated_at = now
        await self._s.flush()
        return run, prev_status, prev_last_seq

    async def request_cancel(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
    ) -> RunModel:
        run, _prev_status, _prev_last_seq = await self.request_cancel_atomic(
            app_id=app_id,
            run_id=run_id,
            user_id=user_id,
        )
        return run

    async def mark_paused(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        interrupt_payload: dict[str, Any],
        checkpoint_seq: int,
    ) -> RunModel:
        run = await self.get_run(app_id, run_id)
        now = utcnow()
        run.status = RunStatus.PAUSED.value
        run.interrupt_payload = interrupt_payload
        run.checkpoint_seq = max(run.checkpoint_seq, checkpoint_seq)
        run.last_event_seq = max(run.last_event_seq, checkpoint_seq)
        run.lease_expires_at = None
        run.updated_at = now
        await self._s.flush()
        return run

    async def mark_completed(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        last_seq: int,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> RunModel:
        run = await self.get_run(app_id, run_id)
        now = utcnow()
        run.status = RunStatus.COMPLETED.value
        run.checkpoint_seq = max(run.checkpoint_seq, last_seq)
        run.last_event_seq = max(run.last_event_seq, last_seq)
        run.prompt_tokens += prompt_tokens
        run.completion_tokens += completion_tokens
        run.total_tokens = run.prompt_tokens + run.completion_tokens
        run.finished_at = now
        run.lease_expires_at = None
        run.interrupt_payload = None
        run.updated_at = now
        await self._s.flush()
        return run

    async def mark_cancelled(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        last_seq: int,
        message: str = "Run cancelled by user",
    ) -> RunModel:
        run = await self.get_run(app_id, run_id)
        now = utcnow()
        run.status = RunStatus.CANCELLED.value
        run.checkpoint_seq = max(run.checkpoint_seq, last_seq)
        run.last_event_seq = max(run.last_event_seq, last_seq)
        run.error_code = "RUN_CANCELLED"
        run.error_message = message
        run.finished_at = now
        run.lease_expires_at = None
        run.updated_at = now
        await self._s.flush()
        return run

    async def mark_failed(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        error_code: str,
        error_message: str,
        last_seq: int,
    ) -> RunModel:
        run = await self.get_run(app_id, run_id)
        now = utcnow()
        run.status = RunStatus.FAILED.value
        run.error_code = error_code
        run.error_message = error_message
        run.last_event_seq = max(run.last_event_seq, last_seq)
        run.finished_at = now
        run.lease_expires_at = None
        run.updated_at = now
        await self._s.flush()
        return run

    async def append_outbox_event(
        self,
        *,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
        run_id: uuid.UUID,
        event_type: str,
        payload: dict[str, Any],
        is_checkpoint: bool = False,
        allow_on_cancelled: bool = False,
    ) -> RunEventModel:
        """Transactional Outbox write: allocate monotonic `seq` in PostgreSQL and insert unpublished event."""
        stmt = (
            select(RunModel)
            .where(RunModel.id == run_id, RunModel.app_id == app_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        run = await self._s.scalar(stmt)
        if run is None:
            raise ResourceNotFoundError("Run", str(run_id))
        if (
            not allow_on_cancelled
            and run.status in (RunStatus.COMPLETED.value, RunStatus.CANCELLED.value)
            and event_type != "RUN_ERROR"
        ):
            raise InvalidStateTransitionError(
                f"Cannot append '{event_type}' to Run '{run_id}' already in status '{run.status}'"
            )

        next_seq = run.last_event_seq + 1
        run.last_event_seq = next_seq
        if is_checkpoint:
            run.checkpoint_seq = max(run.checkpoint_seq, next_seq)
        run.updated_at = utcnow()

        evt = RunEventModel(
            app_id=app_id,
            conversation_id=conversation_id,
            run_id=run_id,
            seq=next_seq,
            outbox_published=False,
            outbox_published_at=None,
            redis_stream_id=None,
            event_type=event_type,
            payload=payload,
            is_checkpoint=is_checkpoint,
        )
        self._s.add(evt)
        await self._s.flush()
        return evt

    async def append_outbox_batch(
        self,
        *,
        app_id: uuid.UUID,
        conversation_id: uuid.UUID,
        run_id: uuid.UUID,
        items: Sequence[dict[str, Any]],
        allow_on_cancelled: bool = False,
    ) -> list[RunEventModel]:
        """Batch-insert Outbox events for a Run under a single `SELECT ... FOR UPDATE` lock."""
        if not items:
            return []
        stmt = (
            select(RunModel)
            .where(RunModel.id == run_id, RunModel.app_id == app_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        run = await self._s.scalar(stmt)
        if run is None:
            raise ResourceNotFoundError("Run", str(run_id))

        has_non_error = any(item["event_type"] != "RUN_ERROR" for item in items)
        if (
            not allow_on_cancelled
            and run.status in (RunStatus.COMPLETED.value, RunStatus.CANCELLED.value)
            and has_non_error
        ):
            raise InvalidStateTransitionError(
                f"Cannot append batch events to Run '{run_id}' already in status '{run.status}'"
            )

        base_seq = run.last_event_seq
        models: list[RunEventModel] = []
        max_seq = base_seq
        max_checkpoint = run.checkpoint_seq
        now = utcnow()
        for offset, item in enumerate(items, start=1):
            seq_val = int(item.get("seq") or (base_seq + offset))
            if seq_val <= base_seq:
                continue
            is_cp = bool(item.get("is_checkpoint", False))
            stream_id = item.get("redis_stream_id")
            published = bool(stream_id)
            max_seq = max(max_seq, seq_val)
            if is_cp:
                max_checkpoint = max(max_checkpoint, seq_val)
            models.append(
                RunEventModel(
                    app_id=app_id,
                    conversation_id=conversation_id,
                    run_id=run_id,
                    seq=seq_val,
                    outbox_published=published,
                    outbox_published_at=now if published else None,
                    redis_stream_id=str(stream_id) if stream_id else None,
                    event_type=str(item["event_type"]),
                    payload=item["payload"],
                    is_checkpoint=is_cp,
                )
            )
        if models:
            run.last_event_seq = max_seq
            run.checkpoint_seq = max_checkpoint
            run.updated_at = now
            self._s.add_all(models)
            await self._s.flush()
        return models

    async def list_unpublished_outbox_events(
        self,
        *,
        run_id: Optional[uuid.UUID] = None,
        limit: int = 200,
    ) -> Sequence[RunEventModel]:
        stmt = (
            select(RunEventModel)
            .where(RunEventModel.outbox_published.is_(False))
            .order_by(RunEventModel.run_id.asc(), RunEventModel.seq.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        if run_id is not None:
            stmt = stmt.where(RunEventModel.run_id == run_id)
        res = await self._s.scalars(stmt)
        return res.all()

    async def mark_outbox_event_published(
        self,
        *,
        event_id: int,
        redis_stream_id: str,
    ) -> None:
        await self._s.execute(
            update(RunEventModel)
            .where(RunEventModel.id == event_id)
            .values(
                outbox_published=True,
                outbox_published_at=utcnow(),
                redis_stream_id=redis_stream_id,
            )
        )
        await self._s.flush()

    async def list_events_after_seq(
        self,
        *,
        app_id: uuid.UUID,
        run_id: uuid.UUID,
        after_seq: int = 0,
    ) -> Sequence[RunEventModel]:
        res = await self._s.scalars(
            select(RunEventModel)
            .where(
                RunEventModel.app_id == app_id,
                RunEventModel.run_id == run_id,
                RunEventModel.seq > after_seq,
            )
            .order_by(RunEventModel.seq.asc())
        )
        return res.all()


class ToolRepository:
    """App-isolated registry for reusable Tools, Skills, OpenAPI specs, and MCP Servers."""

    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create_tool(
        self,
        *,
        app_id: uuid.UUID,
        slug: str,
        name: str,
        kind: str,
        description: Optional[str] = None,
        config: Optional[dict[str, Any]] = None,
        is_enabled: bool = True,
    ) -> ToolRegistrationModel:
        existing = await self._s.scalar(
            select(ToolRegistrationModel).where(
                ToolRegistrationModel.app_id == app_id,
                ToolRegistrationModel.slug == slug,
            )
        )
        if existing is not None:
            raise ConflictError(f"Tool with slug '{slug}' already exists in app")
        tool = ToolRegistrationModel(
            app_id=app_id,
            slug=slug,
            name=name,
            kind=kind,
            description=description,
            config=config or {},
            is_enabled=is_enabled,
        )
        self._s.add(tool)
        await self._s.flush()
        return tool

    async def get_tool(
        self, app_id: uuid.UUID, tool_id: uuid.UUID
    ) -> ToolRegistrationModel:
        tool = await self._s.scalar(
            select(ToolRegistrationModel).where(
                ToolRegistrationModel.id == tool_id,
                ToolRegistrationModel.app_id == app_id,
            )
        )
        if tool is None:
            raise ResourceNotFoundError("ToolRegistration", str(tool_id))
        return tool

    async def list_tools(
        self,
        app_id: uuid.UUID,
        *,
        kind: Optional[str] = None,
        is_enabled: Optional[bool] = None,
    ) -> Sequence[ToolRegistrationModel]:
        stmt = select(ToolRegistrationModel).where(
            ToolRegistrationModel.app_id == app_id
        )
        if kind is not None:
            stmt = stmt.where(ToolRegistrationModel.kind == kind)
        if is_enabled is not None:
            stmt = stmt.where(ToolRegistrationModel.is_enabled.is_(is_enabled))
        res = await self._s.scalars(stmt.order_by(desc(ToolRegistrationModel.created_at)))
        return res.all()

    async def list_tools_by_slugs(
        self, app_id: uuid.UUID, slugs: Sequence[str]
    ) -> Sequence[ToolRegistrationModel]:
        if not slugs:
            return []
        res = await self._s.scalars(
            select(ToolRegistrationModel).where(
                ToolRegistrationModel.app_id == app_id,
                ToolRegistrationModel.slug.in_(list(slugs)),
                ToolRegistrationModel.is_enabled.is_(True),
            )
        )
        return res.all()

    async def update_tool(
        self,
        app_id: uuid.UUID,
        tool_id: uuid.UUID,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        config: Optional[dict[str, Any]] = None,
        is_enabled: Optional[bool] = None,
    ) -> ToolRegistrationModel:
        tool = await self.get_tool(app_id, tool_id)
        if name is not None:
            tool.name = name
        if description is not None:
            tool.description = description
        if config is not None:
            tool.config = config
        if is_enabled is not None:
            tool.is_enabled = is_enabled
        tool.updated_at = utcnow()
        await self._s.flush()
        return tool

    async def delete_tool(self, app_id: uuid.UUID, tool_id: uuid.UUID) -> None:
        tool = await self.get_tool(app_id, tool_id)
        await self._s.delete(tool)
        await self._s.flush()


ACTIVE_SANDBOX_STATUSES: tuple[str, ...] = (
    SandboxStatus.CREATING.value,
    SandboxStatus.ACTIVE.value,
    SandboxStatus.RECOVERING.value,
)


class SandboxRepository:
    """App-, User-, and Session-isolated repository for persistent Sandboxes."""

    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get_sandbox(
        self,
        app_id: uuid.UUID,
        sandbox_id: uuid.UUID,
        *,
        user_id: Optional[uuid.UUID] = None,
    ) -> SandboxModel:
        row = await self._s.scalar(
            select(SandboxModel).where(
                SandboxModel.id == sandbox_id,
                SandboxModel.app_id == app_id,
            )
        )
        if row is None:
            raise ResourceNotFoundError("Sandbox", str(sandbox_id))
        if user_id is not None and row.user_id != user_id:
            raise PermissionDeniedError(
                f"Sandbox '{sandbox_id}' belongs to another user"
            )
        return row

    async def get_active_for_scope(
        self,
        app_id: uuid.UUID,
        *,
        user_id: uuid.UUID,
        adk_session_id: str,
        scope: str = "session",
        env_key: str = "default",
    ) -> Optional[SandboxModel]:
        stmt = select(SandboxModel).where(
            SandboxModel.app_id == app_id,
            SandboxModel.user_id == user_id,
            SandboxModel.scope == scope,
            SandboxModel.env_key == env_key,
            SandboxModel.status.in_(ACTIVE_SANDBOX_STATUSES),
        )
        if scope == "session":
            stmt = stmt.where(SandboxModel.adk_session_id == adk_session_id)
        return await self._s.scalar(stmt.order_by(desc(SandboxModel.created_at)))

    async def list_sandboxes(
        self,
        app_id: uuid.UUID,
        *,
        user_id: Optional[uuid.UUID] = None,
        conversation_id: Optional[uuid.UUID] = None,
        adk_session_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Sequence[SandboxModel]:
        stmt = select(SandboxModel).where(SandboxModel.app_id == app_id)
        if user_id is not None:
            stmt = stmt.where(SandboxModel.user_id == user_id)
        if conversation_id is not None:
            stmt = stmt.where(SandboxModel.conversation_id == conversation_id)
        if adk_session_id is not None:
            stmt = stmt.where(SandboxModel.adk_session_id == adk_session_id)
        if status is not None:
            stmt = stmt.where(SandboxModel.status == status)
        res = await self._s.scalars(
            stmt.order_by(desc(SandboxModel.updated_at)).limit(limit).offset(offset)
        )
        return res.all()

    async def count_active_sandboxes(
        self,
        app_id: uuid.UUID,
        *,
        user_id: Optional[uuid.UUID] = None,
    ) -> int:
        stmt = select(func.count(SandboxModel.id)).where(
            SandboxModel.app_id == app_id,
            SandboxModel.status.in_(ACTIVE_SANDBOX_STATUSES),
        )
        if user_id is not None:
            stmt = stmt.where(SandboxModel.user_id == user_id)
        return int((await self._s.scalar(stmt)) or 0)

    async def create_sandbox(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        conversation_id: Optional[uuid.UUID],
        agent_id: Optional[uuid.UUID],
        adk_session_id: str,
        scope: str,
        env_key: str,
        backend_type: str,
        external_sandbox_id: Optional[str],
        image: Optional[str],
        working_dir: str,
        status: str,
        ttl_seconds: int,
        expires_at: datetime,
        resource_limits: Optional[dict[str, Any]] = None,
        policy_snapshot: Optional[dict[str, Any]] = None,
        metadata_json: Optional[dict[str, Any]] = None,
        used_byok: bool = False,
    ) -> SandboxModel:
        now = utcnow()
        row = SandboxModel(
            app_id=app_id,
            user_id=user_id,
            conversation_id=conversation_id,
            agent_id=agent_id,
            adk_session_id=adk_session_id,
            scope=scope,
            env_key=env_key,
            backend_type=backend_type,
            external_sandbox_id=external_sandbox_id,
            image=image,
            working_dir=working_dir,
            status=status,
            ttl_seconds=ttl_seconds,
            expires_at=expires_at,
            last_active_at=now,
            resource_limits=resource_limits or {},
            policy_snapshot=policy_snapshot or {},
            metadata_json=metadata_json or {},
            used_byok=bool(used_byok),
        )
        self._s.add(row)
        await self._s.flush()
        return row

    async def update_sandbox(
        self,
        app_id: uuid.UUID,
        sandbox_id: uuid.UUID,
        *,
        status: Optional[str] = None,
        external_sandbox_id: Optional[str] = None,
        working_dir: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
        expires_at: Optional[datetime] = None,
        last_active_at: Optional[datetime] = None,
        increment_recovery: bool = False,
        last_error: Optional[str] = None,
        clear_error: bool = False,
        closed_at: Optional[datetime] = None,
        metadata_json: Optional[dict[str, Any]] = None,
    ) -> SandboxModel:
        row = await self.get_sandbox(app_id, sandbox_id)
        if status is not None:
            row.status = status
        if external_sandbox_id is not None:
            row.external_sandbox_id = external_sandbox_id
        if working_dir is not None:
            row.working_dir = working_dir
        if ttl_seconds is not None:
            row.ttl_seconds = ttl_seconds
        if expires_at is not None:
            row.expires_at = expires_at
        if last_active_at is not None:
            row.last_active_at = last_active_at
        if increment_recovery:
            row.recovery_count = int(row.recovery_count or 0) + 1
        if clear_error:
            row.last_error = None
        elif last_error is not None:
            row.last_error = last_error
        if closed_at is not None:
            row.closed_at = closed_at
        if metadata_json is not None:
            row.metadata_json = metadata_json
        row.updated_at = utcnow()
        await self._s.flush()
        return row

    async def list_expired_active_sandboxes(
        self, now: Optional[datetime] = None, *, limit: int = 100
    ) -> Sequence[SandboxModel]:
        cutoff = now or utcnow()
        stmt = (
            select(SandboxModel)
            .where(
                SandboxModel.status.in_(ACTIVE_SANDBOX_STATUSES),
                SandboxModel.expires_at < cutoff,
            )
            .order_by(SandboxModel.expires_at)
            .limit(limit)
        )
        res = await self._s.scalars(stmt)
        return res.all()
