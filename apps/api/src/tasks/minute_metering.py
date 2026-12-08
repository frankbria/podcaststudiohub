"""Bill a finished generation's audio minutes (pricing review, 2026-11-30).

The API holds an estimate on the episode (``episodes.reserved_minutes``) when a
generation starts; this bills the real length once the audio exists. Clearing
the hold and adding to the period's ``minutes_used`` happen in one transaction,
and the hold is cleared only if it is still there, so a retried or redelivered
task bills an episode once.

The worker's database role bypasses RLS (migration 020), so no tenant context
is needed here.

A run that fails after it was billed (its upload or composition fails for
good) leaves the customer with nothing to play, so it is refunded:
``refund_billed_minutes`` takes back what the run billed, in the same
transaction that marks the episode failed.
"""

import logging
import uuid as uuid_module
from typing import Any, Optional

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.database import SyncSessionLocal
from src.models.billing_usage import BillingUsage
from src.models.episode import Episode
from src.services.usage_service import _current_period_dates
from src.utils.datetime_utils import utcnow
from src.utils.pricing import billable_minutes_for_duration

logger = logging.getLogger(__name__)


def bill_generation_minutes(
	episode_id: str, duration_seconds: float, provider: Optional[str],
	run_id: Optional[str] = None,
) -> int:
	"""Bill the episode's audio minutes once; return the minutes billed (0 if already)."""
	minutes = billable_minutes_for_duration(duration_seconds, provider)
	period_start, period_end = _current_period_dates()
	with SyncSessionLocal() as db:
		owner = db.execute(
			update(Episode)
			.where(
				Episode.id == uuid_module.UUID(episode_id),
				Episode.reserved_minutes.is_not(None),
			)
			.values(
				reserved_minutes=None,
				billed_minutes=minutes,
				billed_period_start=period_start,
				billed_run_id=run_id,
			)
			.returning(Episode.user_id, Episode.tenant_id)
		).first()
		if owner is None:
			# Billed by an earlier attempt, or started before minute metering.
			db.rollback()
			return 0
		db.execute(
			pg_insert(BillingUsage)
			.values(
				user_id=owner.user_id,
				tenant_id=owner.tenant_id,
				period_start=period_start,
				period_end=period_end,
				minutes_used=minutes,
			)
			.on_conflict_do_update(
				index_elements=["user_id", "period_start"],
				set_={
					"minutes_used": BillingUsage.minutes_used + minutes,
					"updated_at": utcnow(),
				},
			)
		)
		db.commit()
	logger.info(
		"Episode %s: billed %d allowance minutes (%.0fs of %s audio)",
		episode_id, minutes, duration_seconds, provider,
	)
	return minutes


def refund_billed_minutes(db: Any, episode_id: str, run_id: Optional[str]) -> int:
	"""Take back the minutes the episode's current run billed; return how many.

	For a run that ends ``failed`` after it was billed: the customer has no
	audio to show for it. Runs in the caller's transaction (the caller marks
	the episode failed and commits), so the refund and the failure land
	together. The episode row is locked and its record cleared, so a second
	failure write for the same run refunds nothing. Usage never goes below 0.

	Only the run that billed is refunded: ``run_id`` must match the task id
	recorded at billing, so a late or redelivered callback from an earlier run
	never refunds a newer one. No ``run_id`` refunds nothing.
	"""
	if not run_id:
		return 0
	billed = db.execute(
		select(Episode.user_id, Episode.billed_minutes, Episode.billed_period_start)
		.where(
			Episode.id == uuid_module.UUID(episode_id),
			Episode.billed_minutes.is_not(None),
			Episode.billed_run_id == run_id,
		)
		.with_for_update()
	).first()
	if billed is None:
		return 0
	db.execute(
		update(Episode)
		.where(Episode.id == uuid_module.UUID(episode_id))
		.values(billed_minutes=None, billed_period_start=None, billed_run_id=None)
		.execution_options(synchronize_session=False)
	)
	if billed.billed_minutes and billed.billed_period_start is not None:
		db.execute(
			update(BillingUsage)
			.where(
				BillingUsage.user_id == billed.user_id,
				BillingUsage.period_start == billed.billed_period_start,
			)
			.values(
				minutes_used=func.greatest(BillingUsage.minutes_used - billed.billed_minutes, 0),
				updated_at=utcnow(),
			)
			.execution_options(synchronize_session=False)
		)
	logger.info(
		"Episode %s: refunded %d allowance minutes; the run failed after billing",
		episode_id, billed.billed_minutes,
	)
	return int(billed.billed_minutes)
