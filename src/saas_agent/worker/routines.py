"""Unattended Scheduled Agent Tasks (`Routines`) with pure-stdlib Cron scheduling & RLS."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Optional, Sequence
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select

from saas_agent.billing.plan_guard import check_plan_feature_enabled
from saas_agent.config import Settings, get_settings
from saas_agent.domain.exceptions import DomainError, ResourceNotFoundError
from saas_agent.domain.models import (
    AgentModel,
    AgentRoutineModel,
    RoutineStatus,
    utcnow,
)
from saas_agent.domain.repositories import ConversationRepository
from saas_agent.infra.database import DatabaseManager

logger = logging.getLogger(__name__)


def _parse_cron_field(
    token: str,
    *,
    min_val: int,
    max_val: int,
    field_name: str,
    normalize_dow: bool = False,
) -> frozenset[int]:
    """Parse one standard 5-field cron component (`*`, `*/n`, `a-b`, `a-b/n`, comma lists)."""
    raw = token.strip()
    if not raw:
        raise DomainError(f"Empty cron field '{field_name}'")

    values: set[int] = set()
    for part in raw.split(","):
        piece = part.strip()
        if not piece:
            raise DomainError(f"Empty item in cron field '{field_name}': '{raw}'")
        step = 1
        if "/" in piece:
            base, step_str = piece.split("/", 1)
            if not step_str.isdigit():
                raise DomainError(
                    f"Invalid cron step '{step_str}' in field '{field_name}'"
                )
            step = int(step_str)
            if step <= 0:
                raise DomainError(f"Cron step must be positive in field '{field_name}'")
        else:
            base = piece

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            lo_str, hi_str = base.split("-", 1)
            if not (lo_str.isdigit() and hi_str.isdigit()):
                raise DomainError(
                    f"Invalid cron range '{base}' in field '{field_name}'"
                )
            start, end = int(lo_str), int(hi_str)
            if normalize_dow:
                if start == 7:
                    start = 0
                if end == 7:
                    end = 7  # keep range upper bound valid before mapping
            if start < min_val or end > (7 if normalize_dow else max_val) or start > end:
                raise DomainError(
                    f"Cron range '{base}' out of bounds ({min_val}-{max_val}) in field '{field_name}'"
                )
        else:
            if not base.isdigit():
                raise DomainError(
                    f"Invalid cron value '{base}' in field '{field_name}'"
                )
            num = int(base)
            if normalize_dow and num == 7:
                num = 0
            if num < min_val or num > max_val:
                raise DomainError(
                    f"Cron value {num} out of bounds ({min_val}-{max_val}) in field '{field_name}'"
                )
            start = end = num

        for val in range(start, end + 1, step):
            values.add(0 if (normalize_dow and val == 7) else val)

    if not values:
        raise DomainError(f"Cron field '{field_name}' matched no values")
    return frozenset(values)


@dataclass(frozen=True)
class CronSchedule:
    """Compiled 5-field standard cron expression."""

    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_wildcard: bool
    dow_wildcard: bool

    def matches_day(self, year: int, month: int, day: int) -> bool:
        if month not in self.months:
            return False
        dom_match = day in self.days_of_month
        # Python weekday(): Monday=0..Sunday=6 -> cron DOW: Sunday=0..Saturday=6
        cron_dow = (datetime(year, month, day).weekday() + 1) % 7
        dow_match = cron_dow in self.days_of_week
        if self.dom_wildcard and self.dow_wildcard:
            return True
        if self.dom_wildcard:
            return dow_match
        if self.dow_wildcard:
            return dom_match
        # POSIX/Vixie cron semantics: when both DOM and DOW are restricted, either matches.
        return dom_match or dow_match


def parse_cron_expression(expression: str) -> CronSchedule:
    """Parse and validate a standard 5-field cron expression."""
    cleaned = " ".join((expression or "").strip().split())
    parts = cleaned.split(" ")
    if len(parts) != 5:
        raise DomainError(
            f"Cron expression must have exactly 5 fields (minute hour dom month dow), got '{expression}'"
        )
    min_tok, hour_tok, dom_tok, mon_tok, dow_tok = parts
    return CronSchedule(
        expression=cleaned,
        minutes=_parse_cron_field(min_tok, min_val=0, max_val=59, field_name="minute"),
        hours=_parse_cron_field(hour_tok, min_val=0, max_val=23, field_name="hour"),
        days_of_month=_parse_cron_field(dom_tok, min_val=1, max_val=31, field_name="day_of_month"),
        months=_parse_cron_field(mon_tok, min_val=1, max_val=12, field_name="month"),
        days_of_week=_parse_cron_field(
            dow_tok, min_val=0, max_val=6, field_name="day_of_week", normalize_dow=True
        ),
        dom_wildcard=(dom_tok == "*"),
        dow_wildcard=(dow_tok == "*"),
    )


def _resolve_tz(tz_name: Optional[str]) -> Any:
    raw = (tz_name or "UTC").strip() or "UTC"
    if raw.upper() == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(raw)
    except ZoneInfoNotFoundError:
        logger.warning("Timezone '%s' not found on host; falling back to UTC", raw)
        return timezone.utc


def next_run_after(
    expression: str,
    after: datetime,
    tz_name: str = "UTC",
) -> datetime:
    """Compute the next UTC execution timestamp strictly after `after` for a 5-field cron expression."""
    schedule = parse_cron_expression(expression)
    tz = _resolve_tz(tz_name)
    base_utc = (
        after.replace(tzinfo=timezone.utc)
        if after.tzinfo is None
        else after.astimezone(timezone.utc)
    )
    local = base_utc.astimezone(tz).replace(second=0, microsecond=0) + timedelta(minutes=1)
    max_year = local.year + 4

    sorted_hours = sorted(schedule.hours)
    sorted_minutes = sorted(schedule.minutes)
    first_hour = sorted_hours[0]
    first_minute = sorted_minutes[0]

    while local.year <= max_year:
        if local.month not in schedule.months:
            if local.month == 12:
                local = local.replace(year=local.year + 1, month=1, day=1, hour=first_hour, minute=first_minute)
            else:
                local = local.replace(month=local.month + 1, day=1, hour=first_hour, minute=first_minute)
            continue

        if not schedule.matches_day(local.year, local.month, local.day):
            days_in_month = calendar.monthrange(local.year, local.month)[1]
            if local.day >= days_in_month:
                if local.month == 12:
                    local = local.replace(year=local.year + 1, month=1, day=1, hour=first_hour, minute=first_minute)
                else:
                    local = local.replace(month=local.month + 1, day=1, hour=first_hour, minute=first_minute)
            else:
                local = local.replace(day=local.day + 1, hour=first_hour, minute=first_minute)
            continue

        if local.hour not in schedule.hours:
            next_hours = [h for h in sorted_hours if h > local.hour]
            if next_hours:
                local = local.replace(hour=next_hours[0], minute=first_minute)
            else:
                local = (local + timedelta(days=1)).replace(hour=first_hour, minute=first_minute)
            continue

        if local.minute not in schedule.minutes:
            next_mins = [m for m in sorted_minutes if m > local.minute]
            if next_mins:
                local = local.replace(minute=next_mins[0])
            else:
                local = (local + timedelta(hours=1)).replace(minute=first_minute)
            continue

        return local.astimezone(timezone.utc)

    raise DomainError(f"Cron expression '{expression}' has no matching run within 4 years")


class RoutineRepository:
    """App-isolated CRUD and atomic multi-replica claiming for `agent_routines`."""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self._db = db_manager

    async def create_routine(
        self,
        *,
        app_id: uuid.UUID,
        user_id: uuid.UUID,
        agent_id: uuid.UUID,
        name: str,
        prompt: str,
        cron_expression: str,
        timezone_name: str = "UTC",
        description: Optional[str] = None,
        conversation_id: Optional[uuid.UUID] = None,
        allowed_secret_keys: Optional[Sequence[str]] = None,
        config: Optional[dict[str, Any]] = None,
        status: str = RoutineStatus.ACTIVE.value,
        now: Optional[datetime] = None,
    ) -> AgentRoutineModel:
        norm_schedule = parse_cron_expression(cron_expression)
        if not (name or "").strip():
            raise DomainError("Routine name must not be empty")
        if not (prompt or "").strip():
            raise DomainError("Routine prompt must not be empty")
        if status not in {s.value for s in RoutineStatus}:
            raise DomainError(f"Invalid routine status: '{status}'")

        ref_now = now or utcnow()
        next_at = (
            next_run_after(norm_schedule.expression, ref_now, tz_name=timezone_name)
            if status == RoutineStatus.ACTIVE.value
            else None
        )
        secret_keys = [str(k).strip() for k in (allowed_secret_keys or ()) if str(k).strip()]

        async with self._db.session(app_id=app_id) as db_session:
            agent = await db_session.scalar(
                select(AgentModel.id).where(
                    AgentModel.id == agent_id,
                    AgentModel.app_id == app_id,
                )
            )
            if agent is None:
                raise ResourceNotFoundError("Agent", str(agent_id))
            routine = AgentRoutineModel(
                app_id=app_id,
                user_id=user_id,
                agent_id=agent_id,
                conversation_id=conversation_id,
                name=name.strip()[:160],
                description=(description.strip() if description else None),
                prompt=prompt.strip(),
                cron_expression=norm_schedule.expression,
                timezone=(timezone_name or "UTC").strip()[:64] or "UTC",
                status=status,
                allowed_secret_keys=secret_keys,
                config_json=dict(config or {}),
                next_run_at=next_at,
            )
            db_session.add(routine)
            await db_session.flush()
            return routine

    async def get_routine(
        self,
        *,
        app_id: uuid.UUID,
        routine_id: uuid.UUID,
    ) -> AgentRoutineModel:
        async with self._db.session(app_id=app_id) as db_session:
            routine = await db_session.scalar(
                select(AgentRoutineModel).where(
                    AgentRoutineModel.id == routine_id,
                    AgentRoutineModel.app_id == app_id,
                )
            )
            if routine is None:
                raise ResourceNotFoundError("AgentRoutine", str(routine_id))
            return routine

    async def list_routines(
        self,
        *,
        app_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> list[AgentRoutineModel]:
        async with self._db.session(app_id=app_id) as db_session:
            stmt = select(AgentRoutineModel).where(AgentRoutineModel.app_id == app_id)
            if user_id is not None:
                stmt = stmt.where(AgentRoutineModel.user_id == user_id)
            if status is not None:
                stmt = stmt.where(AgentRoutineModel.status == status)
            stmt = stmt.order_by(AgentRoutineModel.created_at.desc()).limit(max(1, min(200, limit)))
            return list((await db_session.scalars(stmt)).all())

    async def update_routine(
        self,
        *,
        app_id: uuid.UUID,
        routine_id: uuid.UUID,
        name: Optional[str] = None,
        prompt: Optional[str] = None,
        cron_expression: Optional[str] = None,
        timezone_name: Optional[str] = None,
        status: Optional[str] = None,
        allowed_secret_keys: Optional[Sequence[str]] = None,
        config: Optional[dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> AgentRoutineModel:
        ref_now = now or utcnow()
        async with self._db.session(app_id=app_id) as db_session:
            routine = await db_session.scalar(
                select(AgentRoutineModel).where(
                    AgentRoutineModel.id == routine_id,
                    AgentRoutineModel.app_id == app_id,
                )
            )
            if routine is None:
                raise ResourceNotFoundError("AgentRoutine", str(routine_id))
            recompute_next = False
            if name is not None and name.strip():
                routine.name = name.strip()[:160]
            if prompt is not None and prompt.strip():
                routine.prompt = prompt.strip()
            if cron_expression is not None:
                norm_schedule = parse_cron_expression(cron_expression)
                routine.cron_expression = norm_schedule.expression
                recompute_next = True
            if timezone_name is not None:
                routine.timezone = timezone_name.strip()[:64] or "UTC"
                recompute_next = True
            if status is not None:
                if status not in {s.value for s in RoutineStatus}:
                    raise DomainError(f"Invalid routine status: '{status}'")
                routine.status = status
                recompute_next = True
            if allowed_secret_keys is not None:
                routine.allowed_secret_keys = [
                    str(k).strip() for k in allowed_secret_keys if str(k).strip()
                ]
            if config is not None:
                routine.config_json = dict(config)
            if recompute_next:
                routine.next_run_at = (
                    next_run_after(routine.cron_expression, ref_now, tz_name=routine.timezone)
                    if routine.status == RoutineStatus.ACTIVE.value
                    else None
                )
            routine.updated_at = ref_now
            await db_session.flush()
            return routine

    async def delete_routine(
        self,
        *,
        app_id: uuid.UUID,
        routine_id: uuid.UUID,
    ) -> None:
        async with self._db.session(app_id=app_id) as db_session:
            routine = await db_session.scalar(
                select(AgentRoutineModel).where(
                    AgentRoutineModel.id == routine_id,
                    AgentRoutineModel.app_id == app_id,
                )
            )
            if routine is None:
                raise ResourceNotFoundError("AgentRoutine", str(routine_id))
            await db_session.delete(routine)
            await db_session.flush()

    async def claim_due_routines(
        self,
        *,
        now: Optional[datetime] = None,
        limit: int = 20,
    ) -> list[AgentRoutineModel]:
        """Atomically claim due active routines using `FOR UPDATE SKIP LOCKED` and advance `next_run_at`."""
        ref_now = now or utcnow()
        claimed: list[AgentRoutineModel] = []
        async with self._db.session(system=True) as db_session:
            stmt = (
                select(AgentRoutineModel)
                .where(
                    AgentRoutineModel.status == RoutineStatus.ACTIVE.value,
                    AgentRoutineModel.next_run_at.is_not(None),
                    AgentRoutineModel.next_run_at <= ref_now,
                )
                .order_by(AgentRoutineModel.next_run_at.asc())
                .limit(max(1, min(100, int(limit))))
                .with_for_update(skip_locked=True)
            )
            due_rows = list((await db_session.scalars(stmt)).all())
            for row in due_rows:
                try:
                    row.next_run_at = next_run_after(
                        row.cron_expression, ref_now, tz_name=row.timezone
                    )
                except DomainError as exc:
                    row.status = RoutineStatus.DISABLED.value
                    row.next_run_at = None
                    row.last_status = "error"
                    row.last_error = f"Invalid cron schedule: {exc}"
                    row.updated_at = ref_now
                    continue
                row.last_run_at = ref_now
                row.updated_at = ref_now
                claimed.append(row)
            await db_session.flush()
        return claimed


class RoutineScheduler:
    """Executes due `agent_routines` through `RunExecutionCoordinator` with headless isolation."""

    def __init__(
        self,
        *,
        db_manager: DatabaseManager,
        coordinator: Any,
        settings: Optional[Settings] = None,
    ) -> None:
        self._db = db_manager
        self._coordinator = coordinator
        self._repo = RoutineRepository(db_manager)
        self._settings = settings or get_settings()

    @property
    def repository(self) -> RoutineRepository:
        return self._repo

    async def _launch_routine_run(
        self,
        routine: AgentRoutineModel,
    ) -> tuple[AgentRoutineModel, Any]:
        cfg = dict(routine.config_json or {})
        headless_meta: dict[str, Any] = {
            "headless": True,
            "routine_id": str(routine.id),
            "block_ask_verdicts": bool(cfg.get("headless_sandbox_block_ask", True)),
            "allowed_secret_keys": list(routine.allowed_secret_keys or ()),
        }
        async with self._db.session(app_id=routine.app_id) as db_session:
            await check_plan_feature_enabled(
                db_session, app_id=routine.app_id, feature_key="routines"
            )
            conv_repo = ConversationRepository(db_session)
            conv_id: Optional[uuid.UUID] = None
            if routine.conversation_id is not None and bool(cfg.get("reuse_conversation", False)):
                conv_id = routine.conversation_id
            if conv_id is None:
                conv = await conv_repo.create_conversation(
                    app_id=routine.app_id,
                    user_id=routine.user_id,
                    agent_id=routine.agent_id,
                    title=f"[Routine] {routine.name}"[:120],
                    metadata_json={"routine_id": str(routine.id), "headless": True},
                )
                conv_id = conv.id
        run = await self._coordinator.start_run(
            app_id=routine.app_id,
            user_id=routine.user_id,
            conversation_id=conv_id,
            user_message=routine.prompt,
            forwarded_props={
                "routine_id": str(routine.id),
                "trigger": "routine_schedule",
            },
            headless_isolation=headless_meta,
        )
        updated_routine = routine
        async with self._db.session(app_id=routine.app_id) as db_session:
            row = await db_session.scalar(
                select(AgentRoutineModel).where(
                    AgentRoutineModel.id == routine.id,
                    AgentRoutineModel.app_id == routine.app_id,
                )
            )
            if row is not None:
                row.last_run_id = run.id
                row.last_status = "triggered"
                row.last_error = None
                row.run_count = int(row.run_count or 0) + 1
                row.updated_at = utcnow()
                await db_session.flush()
                updated_routine = row
        return updated_routine, run

    async def trigger_routine_now(
        self,
        *,
        app_id: uuid.UUID,
        routine_id: uuid.UUID,
    ) -> tuple[AgentRoutineModel, Any]:
        """Manually fire an existing routine immediately without altering `next_run_at`."""
        routine = await self._repo.get_routine(app_id=app_id, routine_id=routine_id)
        return await self._launch_routine_run(routine)

    async def tick(
        self,
        *,
        now: Optional[datetime] = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Claim all due routines and launch each as an isolated headless Run."""
        due_routines = await self._repo.claim_due_routines(now=now, limit=limit)
        results: list[dict[str, Any]] = []
        for routine in due_routines:
            try:
                _, run = await self._launch_routine_run(routine)
                results.append(
                    {
                        "routine_id": str(routine.id),
                        "app_id": str(routine.app_id),
                        "run_id": str(run.id),
                        "status": "triggered",
                    }
                )
            except Exception as exc:
                logger.warning("Failed triggering routine %s: %s", routine.id, exc, exc_info=True)
                try:
                    async with self._db.session(app_id=routine.app_id) as db_session:
                        row = await db_session.scalar(
                            select(AgentRoutineModel).where(
                                AgentRoutineModel.id == routine.id,
                                AgentRoutineModel.app_id == routine.app_id,
                            )
                        )
                        if row is not None:
                            row.last_status = "error"
                            row.last_error = str(exc)[:1000]
                            row.updated_at = utcnow()
                            await db_session.flush()
                except Exception:
                    logger.warning("Failed persisting error status for routine %s", routine.id)
                results.append(
                    {
                        "routine_id": str(routine.id),
                        "app_id": str(routine.app_id),
                        "status": "error",
                        "error": str(exc),
                    }
                )
        return results
