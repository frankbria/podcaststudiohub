"""Usage tracking service for billing enforcement"""

from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any, Dict, Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.billing_subscription import BillingSubscription
from ..models.billing_usage import BillingUsage
from ..models.episode import Episode
from ..utils.pricing import (
	OVERAGE_PRICING,
	PRICING_TIERS,
	get_tier_limit,
	is_tts_provider_allowed,
	is_unlimited,
)
from ..utils.datetime_utils import utcnow

# Statuses that release a hold: the run never produced billable audio. Any
# other status with reserved_minutes set still counts against the plan.
RELEASED_GENERATION_STATUSES = ("draft", "failed")

# Statuses reached after audio was made. The worker clears the hold when it
# bills, so a hold left on one of these means billing failed; it keeps counting
# for the period it happened in rather than handing out free minutes, and stops
# counting when the period rolls over so it cannot block the account forever.
FINISHED_GENERATION_STATUSES = ("complete", "distribution_failed")


def _current_period_dates() -> tuple[date, date]:
	"""Return the (start, end) of the current calendar month."""
	today = date.today()
	start = today.replace(day=1)
	# period_end is the first day of the next month (exclusive upper bound)
	if today.month == 12:
		end = today.replace(year=today.year + 1, month=1, day=1)
	else:
		end = today.replace(month=today.month + 1, day=1)
	return start, end


async def _get_or_create_usage(
	db: AsyncSession,
	user_id: UUID,
	tenant_id: UUID,
	period: Optional[tuple[date, date]] = None,
	for_update: bool = False,
) -> BillingUsage:
	"""Return usage record for the current period, creating one if needed.

	``period`` pins the month, for a caller that has already decided it, so a
	month rolling over mid-call cannot make the two statements disagree.
	``for_update`` locks the row.
	"""
	period_start, period_end = period or _current_period_dates()

	# Concurrency-safe first-touch insert: ON CONFLICT DO NOTHING means two
	# concurrent requests for the same (user_id, period_start) can never create
	# duplicate rows. Metric columns rely on their DB defaults.
	await db.execute(
		pg_insert(BillingUsage)
		.values(
			user_id=user_id,
			tenant_id=tenant_id,
			period_start=period_start,
			period_end=period_end,
		)
		.on_conflict_do_nothing(index_elements=["user_id", "period_start"])
	)

	# Re-select the guaranteed-present row (either ours or the concurrent winner's).
	query = select(BillingUsage).where(
		BillingUsage.user_id == user_id,
		BillingUsage.period_start == period_start,
	)
	if for_update:
		query = query.with_for_update()
	result = await db.execute(query)
	return result.scalar_one()


async def _get_user_tier(db: AsyncSession, user_id: UUID) -> str:
	"""Return the user's current subscription tier (defaults to 'free')."""
	result = await db.execute(
		select(BillingSubscription).where(BillingSubscription.user_id == user_id)
	)
	sub = result.scalar_one_or_none()
	if sub is None:
		return "free"
	return sub.tier


async def track_episode_creation(
	db: AsyncSession, user_id: UUID, tenant_id: UUID, count: int = 1
) -> None:
	"""Increment episode count for current billing period (by ``count``)."""
	if count <= 0:
		return
	await _get_or_create_usage(db, user_id, tenant_id)
	period_start, _ = _current_period_dates()
	# Atomic server-side increment avoids lost updates under concurrency.
	await db.execute(
		update(BillingUsage)
		.where(
			BillingUsage.user_id == user_id,
			BillingUsage.period_start == period_start,
		)
		.values(
			episodes_created=BillingUsage.episodes_created + count,
			updated_at=utcnow(),
		)
	)
	await db.commit()


async def track_api_call(db: AsyncSession, user_id: UUID, tenant_id: UUID) -> None:
	"""Track an API call for the current billing period."""
	await _get_or_create_usage(db, user_id, tenant_id)
	period_start, _ = _current_period_dates()
	# Atomic server-side increment avoids lost updates under concurrency.
	await db.execute(
		update(BillingUsage)
		.where(
			BillingUsage.user_id == user_id,
			BillingUsage.period_start == period_start,
		)
		.values(
			api_calls=BillingUsage.api_calls + 1,
			updated_at=utcnow(),
		)
	)
	await db.commit()


async def check_episode_quota(db: AsyncSession, user_id: UUID, count: int = 1) -> bool:
	"""Return True if ``count`` more episodes fit within this period's limit."""
	from ..config import settings
	if not settings.BILLING_ENFORCEMENT_ENABLED:
		return True
	tier = await _get_user_tier(db, user_id)
	if is_unlimited(tier, "episodes_per_month"):
		return True

	limit = get_tier_limit(tier, "episodes_per_month")
	period_start, _ = _current_period_dates()

	result = await db.execute(
		select(BillingUsage).where(
			BillingUsage.user_id == user_id,
			BillingUsage.period_start == period_start,
		)
	)
	usage = result.scalar_one_or_none()
	current = usage.episodes_created if usage else 0
	return current + count <= limit


async def check_episode_limit(db: AsyncSession, user_id: UUID) -> bool:
	"""Return True if user can create another episode this period."""
	return await check_episode_quota(db, user_id, 1)


async def check_api_limit(db: AsyncSession, user_id: UUID) -> bool:
	"""Return True if user is within API call limits this period."""
	from ..config import settings
	if not settings.BILLING_ENFORCEMENT_ENABLED:
		return True
	tier = await _get_user_tier(db, user_id)
	if is_unlimited(tier, "api_calls_per_month"):
		return True

	limit = get_tier_limit(tier, "api_calls_per_month")
	period_start, _ = _current_period_dates()

	result = await db.execute(
		select(BillingUsage).where(
			BillingUsage.user_id == user_id,
			BillingUsage.period_start == period_start,
		)
	)
	usage = result.scalar_one_or_none()
	current = usage.api_calls if usage else 0
	return current < limit


async def get_usage_summary(db: AsyncSession, user_id: UUID, tenant_id: UUID) -> Dict[str, Any]:
	"""Return usage summary for the current billing period."""
	tier = await _get_user_tier(db, user_id)
	usage = await _get_or_create_usage(db, user_id, tenant_id)

	episodes_limit = get_tier_limit(tier, "episodes_per_month")
	storage_limit_gb = get_tier_limit(tier, "storage_gb")
	storage_limit_bytes = int(storage_limit_gb * 1024 ** 3) if storage_limit_gb is not None else None
	api_limit = get_tier_limit(tier, "api_calls_per_month")

	return {
		"minutes_used": usage.minutes_used,
		"minutes_reserved": await _minutes_in_flight(db, user_id),
		"minutes_limit": get_tier_limit(tier, "minutes_per_month"),
		"episodes_created": usage.episodes_created,
		"episodes_limit": episodes_limit,
		"storage_bytes": usage.storage_bytes,
		"storage_limit_bytes": storage_limit_bytes,
		"api_calls": usage.api_calls,
		"api_calls_limit": api_limit,
	}


async def calculate_overage_cost(
	db: AsyncSession,
	user_id: UUID,
	period_start: date,
	period_end: date,
) -> Decimal:
	"""Calculate overage charges for a specific period."""
	tier = await _get_user_tier(db, user_id)

	result = await db.execute(
		select(BillingUsage).where(
			BillingUsage.user_id == user_id,
			BillingUsage.period_start == period_start,
		)
	)
	usage = result.scalar_one_or_none()
	if usage is None:
		return Decimal("0")

	# Minutes are a hard cap (generation is refused past it), so storage is the
	# only metered overage.
	total = Decimal("0")
	storage_limit_gb = get_tier_limit(tier, "storage_gb")
	if storage_limit_gb is not None:
		used_gb = usage.storage_bytes / (1024 ** 3)
		if used_gb > storage_limit_gb:
			overage_gb = used_gb - storage_limit_gb
			total += Decimal(str(OVERAGE_PRICING["cost_per_gb_per_month"])) * Decimal(str(round(overage_gb, 4)))

	return total


# ---------------------------------------------------------------------------
# Audio-minute metering (pricing review, 2026-11-30)
# ---------------------------------------------------------------------------


def _plan_name(tier: str) -> str:
	return PRICING_TIERS.get(tier, PRICING_TIERS["free"])["name"]


async def check_tts_provider(db: AsyncSession, user_id: UUID, provider: str) -> None:
	"""Raise 403 when the user's plan does not include this voice provider.

	Enforced regardless of BILLING_ENFORCEMENT_ENABLED: the kill-switch relaxes
	quotas for test users, but premium voices cost real money per minute.
	"""
	tier = await _get_user_tier(db, user_id)
	if not is_tts_provider_allowed(tier, provider):
		raise HTTPException(
			status_code=status.HTTP_403_FORBIDDEN,
			detail=(
				f"The {_plan_name(tier)} plan does not include {provider} voices. "
				"Choose a standard voice or upgrade to Creator or Pro."
			),
		)


def _period_start_at(period_start: date) -> datetime:
	return datetime.combine(period_start, time.min, tzinfo=timezone.utc)


def _is_unbilled_hold(episode: Episode, period_start: date) -> bool:
	"""A hold left on a finished run this period: its billing write failed, so
	the hold is the only record of that audio."""
	started = episode.task_started_at
	return (
		bool(episode.reserved_minutes)
		and episode.generation_status in FINISHED_GENERATION_STATUSES
		and started is not None
		and started.astimezone(timezone.utc) >= _period_start_at(period_start)
	)


async def _minutes_in_flight(
	db: AsyncSession, user_id: UUID, exclude_episode_id=None, period_start: Optional[date] = None
) -> int:
	"""Minutes held by this user's generations that are still running."""
	if period_start is None:
		period_start, _ = _current_period_dates()
	period_start_at = _period_start_at(period_start)
	query = select(func.coalesce(func.sum(Episode.reserved_minutes), 0)).where(
		Episode.user_id == user_id,
		Episode.reserved_minutes.is_not(None),
		Episode.generation_status.not_in(RELEASED_GENERATION_STATUSES),
		or_(
			Episode.generation_status.not_in(FINISHED_GENERATION_STATUSES),
			# Stamped at dispatch, when the hold was taken (tz-aware column).
			Episode.task_started_at >= period_start_at,
		),
	)
	if exclude_episode_id is not None:
		query = query.where(Episode.id != exclude_episode_id)
	return int((await db.execute(query)).scalar_one())


async def reserve_generation_minutes(
	db: AsyncSession, user_id: UUID, tenant_id: UUID, episode: Episode, minutes: int
) -> int:
	"""Hold ``minutes`` for a generation about to start, or raise 402.

	Locks the user's usage row for the current period, so two generations
	started at once are checked one after the other and cannot both fit into
	the last of the allowance. The caller commits (with the episode's queued
	status) and so releases the lock. The hold lives on the episode; the worker
	bills the real length and clears it (``tasks.minute_metering``).

	Regenerating an episode whose last run was never billed first records that
	run's hold as usage, so overwriting the hold cannot erase it. Returns the
	minutes so recorded (0 when there were none).
	"""
	period = _current_period_dates()
	period_start = period[0]
	usage = await _get_or_create_usage(db, user_id, tenant_id, period, for_update=True)

	folded = 0
	if _is_unbilled_hold(episode, period_start):
		folded = int(episode.reserved_minutes)
		usage.minutes_used = (usage.minutes_used or 0) + folded
		episode.reserved_minutes = None

	from ..config import settings
	tier = await _get_user_tier(db, user_id)
	limit = get_tier_limit(tier, "minutes_per_month")
	if settings.BILLING_ENFORCEMENT_ENABLED and limit is not None:
		held = await _minutes_in_flight(
			db, user_id, exclude_episode_id=episode.id, period_start=period_start
		)
		remaining = limit - usage.minutes_used - held
		if minutes > remaining:
			raise HTTPException(
				status_code=status.HTTP_402_PAYMENT_REQUIRED,
				detail=(
					f"This episode needs about {minutes} minutes of your plan's allowance, "
					f"and {max(remaining, 0)} of the {_plan_name(tier)} plan's {limit} "
					"minutes are left this month. Shorten the episode, choose a "
					"standard voice, or upgrade your plan."
				),
			)
	episode.reserved_minutes = minutes
	# A new run: what the last run billed is settled (kept if it finished,
	# refunded if it failed), so a failure of this run refunds only its own.
	episode.billed_minutes = None
	episode.billed_period_start = None
	episode.billed_run_id = None
	return folded


async def record_hold_before_delete(db: AsyncSession, episode: Episode) -> int:
	"""Record an episode's outstanding hold as usage before the row is deleted.

	The hold is the only record of a run that is still going (the worker bills
	by episode id, so a deleted row is never billed) or of a finished run this
	period whose billing write failed. Without this, deleting the episode
	would give those minutes back. The caller holds the episode row locked and
	commits. Returns the minutes recorded.
	"""
	minutes = episode.reserved_minutes
	if not minutes or episode.generation_status in RELEASED_GENERATION_STATUSES:
		return 0
	if episode.generation_status == "queued":
		# No worker has started it: the worker marks the episode generating
		# before loading its inputs, and a deleted episode's inputs can't load,
		# so no audio will be made.
		return 0
	period = _current_period_dates()
	if (
		episode.generation_status in FINISHED_GENERATION_STATUSES
		and not _is_unbilled_hold(episode, period[0])
	):
		return 0  # an earlier period's hold, already outside this month's count
	usage = await _get_or_create_usage(
		db, episode.user_id, episode.tenant_id, period, for_update=True
	)
	usage.minutes_used = (usage.minutes_used or 0) + int(minutes)
	episode.reserved_minutes = None
	return int(minutes)
