"""Redis-backed multi-app sliding-window rate limiter (RPM & TPM) and concurrent Run quota guard."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from saas_agent.billing.plan_guard import check_monthly_run_limit
from saas_agent.billing.wallet_service import check_wallet_and_budget_for_run
from saas_agent.config import Settings
from saas_agent.domain.exceptions import QuotaExceededError
from saas_agent.domain.models import (
    AppModel,
    FileObjectModel,
    RunModel,
    RunStatus,
    UsageRecordModel,
    utcnow,
)
from saas_agent.infra.redis_client import RedisManager


_SLIDING_WINDOW_RPM_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
local ttl_ms = tonumber(ARGV[5])

redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - window_ms)
local count = redis.call('ZCARD', key)
if count >= limit then
    redis.call('PEXPIRE', key, ttl_ms)
    return -count
end
redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, ttl_ms)
return count + 1
"""


class AppRateLimiter:
    """Enforces per-app RPM, TPM, and max concurrent Run quotas via Redis and PostgreSQL."""

    def __init__(self, redis_manager: RedisManager) -> None:
        self._redis = redis_manager
        self._rpm_script = self._redis.client.register_script(_SLIDING_WINDOW_RPM_LUA)

    async def check_and_consume_window(
        self,
        *,
        key: str,
        limit: int,
        window_seconds: int = 60,
        error_message: str = "Rate limit exceeded",
    ) -> int:
        """Atomically enforce a trailing sliding-window quota in Redis."""
        if limit <= 0:
            return 0
        now_ms = int(time.time() * 1000)
        window_ms = max(1, int(window_seconds)) * 1000
        ttl_ms = window_ms + 10_000
        member = f"{now_ms}:{uuid.uuid4().hex}"
        result = int(
            await self._rpm_script(
                keys=[key],
                args=[now_ms, window_ms, int(limit), member, ttl_ms],
            )
        )
        if result <= 0:
            raise QuotaExceededError(error_message)
        return result

    async def check_and_consume_rpm(
        self,
        *,
        app_id: uuid.UUID,
        rpm_limit: int,
    ) -> int:
        """Atomically enforce a trailing 60-second sliding-window RPM quota in Redis."""
        return await self.check_and_consume_window(
            key=f"agui:ratelimit:rpm:{app_id}",
            limit=rpm_limit,
            window_seconds=60,
            error_message=f"App RPM limit ({rpm_limit} req/min) exceeded",
        )

    async def record_tokens_consumed(
        self,
        *,
        app_id: uuid.UUID,
        tokens: int,
    ) -> int:
        """Accumulate consumed tokens in the current 60-second Redis TPM window."""
        if tokens <= 0:
            return 0
        current_minute = int(time.time() // 60)
        key = f"agui:ratelimit:tpm:{app_id}:{current_minute}"
        total = int(await self._redis.client.incrby(key, int(tokens)))
        await self._redis.client.expire(key, 70)
        return total

    async def check_tpm(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        tpm_limit: int,
    ) -> int:
        """Verify app token usage over the trailing 60-second window against `tpm_limit`."""
        current_minute = int(time.time() // 60)
        key = f"agui:ratelimit:tpm:{app_id}:{current_minute}"
        raw_redis = await self._redis.client.get(key)
        redis_tokens = int(raw_redis) if raw_redis is not None else 0

        window_start = utcnow() - timedelta(seconds=60)
        db_tokens = int(
            await db_session.scalar(
                select(func.coalesce(func.sum(UsageRecordModel.total_tokens), 0)).where(
                    UsageRecordModel.app_id == app_id,
                    UsageRecordModel.created_at >= window_start,
                )
            )
            or 0
        )
        used_tokens = max(redis_tokens, db_tokens)
        if used_tokens >= tpm_limit:
            raise QuotaExceededError(
                f"App TPM limit ({tpm_limit} tokens/min) exceeded (current={used_tokens})"
            )
        return used_tokens

    async def check_and_consume_user_rpm(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        rpm_limit: int,
    ) -> int:
        """Atomically enforce a per-user trailing 60-second sliding-window RPM quota in Redis."""
        now_ms = int(time.time() * 1000)
        window_ms = 60_000
        ttl_ms = 70_000
        key = f"agui:ratelimit:rpm:user:{app_id}:{user_id}"
        member = f"{now_ms}:{uuid.uuid4().hex}"
        result = int(
            await self._rpm_script(
                keys=[key],
                args=[now_ms, window_ms, int(rpm_limit), member, ttl_ms],
            )
        )
        if result <= 0:
            current = abs(result)
            raise QuotaExceededError(
                f"User RPM limit ({rpm_limit} req/min) exceeded (current={current})"
            )
        return result

    async def verify_storage_quota(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        incoming_bytes: int,
        default_quota_bytes: int,
        lock_app: bool = True,
    ) -> int:
        """Verify app storage usage + incoming upload against configured storage quota."""
        app_stmt = select(AppModel).where(AppModel.id == app_id)
        if lock_app:
            app_stmt = app_stmt.with_for_update()
        app = await db_session.scalar(app_stmt)
        settings_dict = (app.settings or {}) if app is not None else {}
        raw_quota = settings_dict.get("storage_quota_bytes")
        quota_bytes = int(raw_quota) if raw_quota is not None else int(default_quota_bytes)
        if quota_bytes <= 0:
            return 0
        used_bytes = int(
            await db_session.scalar(
                select(func.coalesce(func.sum(FileObjectModel.size_bytes), 0)).where(
                    FileObjectModel.app_id == app_id
                )
            )
            or 0
        )
        if used_bytes + incoming_bytes > quota_bytes:
            raise QuotaExceededError(
                f"App storage quota ({quota_bytes} bytes) exceeded (used={used_bytes}, incoming={incoming_bytes})"
            )
        return used_bytes

    async def record_trial_tokens_consumed(
        self,
        *,
        owner_user_id: uuid.UUID,
        tokens: int,
    ) -> int:
        """Accumulate consumed tokens in the current UTC day for a trial developer across all apps."""
        if tokens <= 0:
            return 0
        day_str = datetime.now(timezone.utc).strftime("%Y%m%d")
        key = f"agui:ratelimit:trial_day_tok:{owner_user_id}:{day_str}"
        total = int(await self._redis.client.incrby(key, int(tokens)))
        await self._redis.client.expire(key, 172_800)
        return total

    async def verify_run_quotas(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        lock_app: bool = True,
        used_byok: bool = False,
        model_provider: Optional[str] = None,
        model_name: Optional[str] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        """Verify RPM, per-user RPM, TPM, monthly token quota, wallet/budget, and max concurrent Runs.

        Acquires row locks in canonical order (`apps` -> wallet) so concurrent
        requests for the same App cannot race past `max_concurrent_runs` or balance checks.
        When `used_byok=True`, wallet balance, trial model restrictions, and per-app
        monthly budget checks are bypassed while RPM/TPM/concurrency limits remain active.
        """
        app_stmt = select(AppModel).where(AppModel.id == app_id)
        if lock_app:
            app_stmt = app_stmt.with_for_update()
        app = await db_session.scalar(app_stmt)
        if app is None:
            return
        await self.check_and_consume_rpm(
            app_id=app_id,
            rpm_limit=app.rpm_limit,
        )
        settings_dict = app.settings or {}
        user_rpm = settings_dict.get("user_rpm_limit")
        if user_id is not None and user_rpm and int(user_rpm) > 0:
            await self.check_and_consume_user_rpm(
                app_id=app_id,
                user_id=user_id,
                rpm_limit=int(user_rpm),
            )
        await self.check_tpm(
            db_session,
            app_id=app_id,
            tpm_limit=app.tpm_limit,
        )
        monthly_limit = settings_dict.get("monthly_token_limit")
        if monthly_limit and int(monthly_limit) > 0:
            month_start = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            month_tokens = int(
                await db_session.scalar(
                    select(func.coalesce(func.sum(UsageRecordModel.total_tokens), 0)).where(
                        UsageRecordModel.app_id == app_id,
                        UsageRecordModel.created_at >= month_start,
                    )
                )
                or 0
            )
            if month_tokens >= int(monthly_limit):
                raise QuotaExceededError(
                    f"App monthly token limit ({int(monthly_limit)}) exceeded (used={month_tokens})"
                )

        await check_monthly_run_limit(db_session, app=app)

        wallet_ctx = await check_wallet_and_budget_for_run(
            db_session,
            app=app,
            settings=settings,
            used_byok=used_byok,
            model_provider=model_provider,
            model_name=model_name,
            lock=lock_app,
        )

        if not used_byok and wallet_ctx.is_trial_restricted and settings is not None:
            trial_scope_id = wallet_ctx.owner_user_id or app_id
            trial_rpm = int(settings.developer_trial_rpm_limit)
            if trial_rpm > 0:
                await self.check_and_consume_window(
                    key=f"agui:ratelimit:trial_rpm:{trial_scope_id}",
                    limit=trial_rpm,
                    window_seconds=60,
                    error_message=(
                        f"Trial developer RPM limit ({trial_rpm} req/min) exceeded. "
                        "Configure BYOK credentials or top up to unlock higher limits."
                    ),
                )
            trial_daily_tok = int(settings.developer_trial_daily_token_limit)
            if trial_daily_tok > 0:
                day_str = datetime.now(timezone.utc).strftime("%Y%m%d")
                raw_day = await self._redis.client.get(
                    f"agui:ratelimit:trial_day_tok:{trial_scope_id}:{day_str}"
                )
                redis_day_tokens = int(raw_day) if raw_day is not None else 0
                day_start = utcnow() - timedelta(hours=24)
                db_day_tokens = int(
                    await db_session.scalar(
                        select(func.coalesce(func.sum(UsageRecordModel.total_tokens), 0)).where(
                            UsageRecordModel.app_id == app_id,
                            UsageRecordModel.created_at >= day_start,
                        )
                    )
                    or 0
                )
                used_day = max(redis_day_tokens, db_day_tokens)
                if used_day >= trial_daily_tok:
                    raise QuotaExceededError(
                        f"Trial developer daily token limit ({trial_daily_tok} tokens/day) exceeded "
                        f"(used={used_day}). Configure BYOK credentials or top up to unlock higher limits."
                    )

        active_runs_count = await db_session.scalar(
            select(func.count(RunModel.id)).where(
                RunModel.app_id == app_id,
                RunModel.status.in_([RunStatus.QUEUED.value, RunStatus.RUNNING.value]),
            )
        )
        if (active_runs_count or 0) >= app.max_concurrent_runs:
            raise QuotaExceededError(
                f"App max concurrent runs limit ({app.max_concurrent_runs}) exceeded"
            )

    async def verify_live_session_quotas(
        self,
        db_session: AsyncSession,
        *,
        app_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        default_max_per_app: int = 10,
        default_max_per_user: int = 2,
    ) -> None:
        """Enforce per-app and per-user concurrent Live BIDI session ceilings."""
        app = await db_session.get(AppModel, app_id)
        settings_dict = (app.settings or {}) if app is not None else {}

        raw_app_limit = settings_dict.get("live_max_concurrent_per_app")
        app_limit = int(raw_app_limit) if raw_app_limit is not None else int(default_max_per_app)
        raw_user_limit = settings_dict.get("live_max_concurrent_per_user")
        user_limit = int(raw_user_limit) if raw_user_limit is not None else int(default_max_per_user)

        if app_limit > 0:
            active_app_live = int(
                await db_session.scalar(
                    select(func.count(RunModel.id)).where(
                        RunModel.app_id == app_id,
                        RunModel.status.in_([RunStatus.QUEUED.value, RunStatus.RUNNING.value]),
                        RunModel.input_payload["mode"].astext == "live_bidi",
                    )
                )
                or 0
            )
            if active_app_live >= app_limit:
                raise QuotaExceededError(
                    f"App max concurrent live sessions limit ({app_limit}) exceeded"
                )

        if user_id is not None and user_limit > 0:
            active_user_live = int(
                await db_session.scalar(
                    select(func.count(RunModel.id)).where(
                        RunModel.app_id == app_id,
                        RunModel.user_id == user_id,
                        RunModel.status.in_([RunStatus.QUEUED.value, RunStatus.RUNNING.value]),
                        RunModel.input_payload["mode"].astext == "live_bidi",
                    )
                )
                or 0
            )
            if active_user_live >= user_limit:
                raise QuotaExceededError(
                    f"User max concurrent live sessions limit ({user_limit}) exceeded"
                )
