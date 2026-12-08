"""Billing service: Stripe integration and subscription management"""

import logging
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlparse
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..database import arm_tenant_context, set_tenant_context
from ..models.billing_subscription import BillingSubscription, SubscriptionStatus, SubscriptionTier
from ..utils.pricing import PAID_SELF_SERVE_TIERS, PRICING_TIERS
from ..utils.datetime_utils import utcnow

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Stripe import — optional dependency; fall back to mock mode if not installed
# ---------------------------------------------------------------------------
try:
	import stripe as _stripe_module
	_STRIPE_AVAILABLE = True
except ImportError:
	_stripe_module = None  # type: ignore[assignment]
	_STRIPE_AVAILABLE = False


def _get_stripe_key() -> Optional[str]:
	"""Return the configured Stripe secret key, or None."""
	try:
		from ..config import settings  # type: ignore[import]
		return getattr(settings, "STRIPE_SECRET_KEY", None)
	except Exception:  # noqa: BLE001 — a settings-import failure must read as 'Stripe not configured', which disables billing rather than running it with a half-resolved key
		return None


def _stripe_enabled() -> bool:
	"""Return True when Stripe is available and a secret key is configured."""
	return _STRIPE_AVAILABLE and bool(_get_stripe_key())


# ---------------------------------------------------------------------------
# Subscription helpers
# ---------------------------------------------------------------------------


async def get_or_create_subscription(db: AsyncSession, user_id: UUID, tenant_id: UUID) -> BillingSubscription:
	"""Return the user's subscription record, creating a free-tier one if absent."""
	result = await db.execute(
		select(BillingSubscription).where(BillingSubscription.user_id == user_id)
	)
	sub = result.scalar_one_or_none()
	if sub is None:
		# Two requests (the Plan page and voice settings in separate tabs) can
		# both find no row; the one that inserts second keeps the first's row
		# instead of failing on the unique user_id.
		await db.execute(
			pg_insert(BillingSubscription)
			.values(
				user_id=user_id,
				tenant_id=tenant_id,
				tier=SubscriptionTier.FREE,
				status=SubscriptionStatus.ACTIVE,
			)
			.on_conflict_do_nothing(index_elements=[BillingSubscription.user_id])
		)
		await db.commit()
		sub = (
			await db.execute(select(BillingSubscription).where(BillingSubscription.user_id == user_id))
		).scalar_one()
	return sub


async def get_subscription(db: AsyncSession, user_id: UUID) -> Optional[BillingSubscription]:
	"""Return subscription for a user, or None."""
	result = await db.execute(
		select(BillingSubscription).where(BillingSubscription.user_id == user_id)
	)
	return result.scalar_one_or_none()


# ---------------------------------------------------------------------------
# Stripe prices <-> plans
# ---------------------------------------------------------------------------
#
# What a plan costs lives in Stripe: checkout charges the configured recurring
# Price, and webhooks map the subscription's Price back to a plan. Nothing in
# this module builds an amount, so changing a price is a Stripe change plus a
# settings change, never a code change.


def _settings():
	from ..config import settings  # type: ignore[import]
	return settings


def price_id_for_tier(tier: str) -> Optional[str]:
	"""Return the Stripe Price id configured for a self-serve plan, or None."""
	settings = _settings()
	return {
		"creator": settings.STRIPE_PRICE_CREATOR_MONTHLY,
		"pro": settings.STRIPE_PRICE_PRO_MONTHLY,
	}.get(tier) or None


def tier_for_price_id(price_id: Optional[str]) -> Optional[str]:
	"""Return the plan a Stripe Price id is configured for, or None."""
	if not price_id:
		return None
	for tier in PAID_SELF_SERVE_TIERS:
		if price_id_for_tier(tier) == price_id:
			return tier
	return None


def _plan_name(tier: str) -> str:
	return PRICING_TIERS.get(tier, {}).get("name", tier.title())


# Price ids already checked against the catalog, so a busy checkout doesn't
# read the same Price from Stripe on every request. A Price's amount and
# interval can't change once created, so a confirmed match stays true.
_CONFIRMED_PRICE_IDS: set[tuple[str, str]] = set()


def _price_matches_catalog(tier: str, price_id: str) -> bool:
	"""True when the Stripe Price bills what the plan pages advertise.

	The pages show ``PRICING_TIERS``; Stripe bills the configured Price. A
	mismatch (a wrong env value, a Price for another amount or interval) would
	charge customers something other than what they were shown.
	"""
	# Remembered per plan: one Price matching one plan says nothing about another.
	if (tier, price_id) in _CONFIRMED_PRICE_IDS:
		return True
	# Callers may check the Price before they set the key for their own calls,
	# and on a fresh worker nothing else has set the SDK's global key yet.
	_stripe_module.api_key = _get_stripe_key()  # type: ignore[union-attr]
	price = _as_dict(_stripe_module.Price.retrieve(price_id))  # type: ignore[union-attr]
	expected_cents = int(round(float(PRICING_TIERS[tier]["price_monthly"]) * 100))
	recurring = price.get("recurring") or {}
	matches = (
		price.get("active", True)
		and price.get("unit_amount") == expected_cents
		and (price.get("currency") or "").lower() == "usd"
		and recurring.get("interval") == "month"
		and recurring.get("interval_count", 1) == 1
		# A metered Price can't be sold as one flat seat (Checkout refuses
		# quantity 1 for it), so only a licensed, per-unit Price matches.
		and recurring.get("usage_type", "licensed") == "licensed"
		and price.get("billing_scheme", "per_unit") == "per_unit"
		# A quantity transform (say, divide by 2) bills quantity 1 as something else.
		and not price.get("transform_quantity")
	)
	if matches:
		_CONFIRMED_PRICE_IDS.add((tier, price_id))
	else:
		logger.error(
			"Stripe Price %s for the %s plan doesn't match the catalog ($%s/month): "
			"amount=%s currency=%s recurring=%s scheme=%s active=%s",
			price_id,
			tier,
			PRICING_TIERS[tier]["price_monthly"],
			price.get("unit_amount"),
			price.get("currency"),
			recurring,
			price.get("billing_scheme"),
			price.get("active"),
		)
	return bool(matches)


def _require_price_id(tier: str) -> str:
	unavailable = HTTPException(
		status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
		detail=f"The {_plan_name(tier)} plan is not available for purchase yet.",
	)
	price_id = price_id_for_tier(tier)
	if not price_id:
		logger.error("No Stripe price configured for the %s plan (STRIPE_PRICE_%s_MONTHLY)", tier, tier.upper())
		raise unavailable
	try:
		matches = _price_matches_catalog(tier, price_id)
	except _stripe_error_class() as exc:
		logger.warning("Could not read Stripe Price %s: %s", price_id, exc)
		raise HTTPException(
			status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
			detail="Billing couldn't be reached just now. Try again in a moment.",
		) from exc
	if not matches:
		raise unavailable
	return price_id


def _as_dict(obj: Any) -> Any:
	"""Return a plain dict for a Stripe object (stripe>=13 objects are not dicts)."""
	to_dict = getattr(obj, "to_dict", None)
	return to_dict() if callable(to_dict) else obj


def _frontend_url(path: str) -> str:
	return f"{_settings().FRONTEND_URL.rstrip('/')}{path}"


def _checked_return_url(return_url: Optional[str]) -> Optional[str]:
	"""Allow a checkout return URL only on our own frontend's origin.

	Stripe sends the paying user to it afterwards, so an arbitrary URL would
	turn checkout into an open redirect.
	"""
	if not return_url:
		return None
	allowed = urlparse(_settings().FRONTEND_URL)
	try:
		given = urlparse(return_url)
	except ValueError:  # e.g. an unbalanced IPv6 bracket
		given = None
	if given is None or (given.scheme, given.netloc) != (allowed.scheme, allowed.netloc):
		raise HTTPException(
			status_code=status.HTTP_400_BAD_REQUEST,
			detail="return_url must be on this site.",
		)
	return return_url


def _has_live_stripe_subscription(sub: BillingSubscription) -> bool:
	return bool(sub.stripe_subscription_id) and sub.status != SubscriptionStatus.CANCELED


def _charged_monthly_amount(stripe_sub: Any, price_id: str) -> Optional[Decimal]:
	"""The amount Stripe will charge for ``price_id`` on this subscription, if
	its answer says; the configured Price, not our catalog, is what is billed."""
	if not isinstance(stripe_sub, dict):
		return None
	for item in (stripe_sub.get("items") or {}).get("data") or []:
		price = item.get("price") or {}
		if price.get("id") == price_id and price.get("unit_amount") is not None:
			return Decimal(price["unit_amount"]) / 100
	return None


def _stripe_error_class() -> tuple:
	"""The SDK's base error, for ``except``; an empty tuple matches nothing."""
	error = getattr(getattr(_stripe_module, "error", None), "StripeError", None)
	return (error,) if isinstance(error, type) else ()


# Stripe subscription statuses that can never become active again.
_STRIPE_ENDED_STATUSES = ("canceled", "incomplete_expired")


def _list_all_pages(list_page: Any, **filters: Any) -> list[dict[str, Any]]:
	"""Every object a Stripe ``list`` call matches, across all pages."""
	objects: list[dict[str, Any]] = []
	starting_after: Optional[str] = None
	while True:
		page_args: Dict[str, Any] = {"limit": 100, **filters}
		if starting_after:
			page_args["starting_after"] = starting_after
		page = _as_dict(list_page(**page_args))
		data = [_as_dict(item) for item in page.get("data") or []]
		objects.extend(data)
		if not page.get("has_more") or not data or not data[-1].get("id"):
			return objects
		starting_after = data[-1]["id"]


def _customer_has_live_stripe_subscription(customer_id: str) -> bool:
	# Every page: a customer with many ended subscriptions can have the live
	# one past the first hundred.
	subscriptions = _list_all_pages(
		_stripe_module.Subscription.list, customer=customer_id, status="all"  # type: ignore[union-attr]
	)
	return any(item.get("status") not in _STRIPE_ENDED_STATUSES for item in subscriptions)


def _expire_open_checkout_sessions(customer_id: str) -> None:
	sessions = _list_all_pages(
		_stripe_module.checkout.Session.list, customer=customer_id, status="open"  # type: ignore[union-attr]
	)
	for session in sessions:
		try:
			_stripe_module.checkout.Session.expire(session["id"])  # type: ignore[union-attr]
		except _stripe_error_class() as exc:
			# Fine only if the session is no longer payable: completed since it
			# was listed (the live-subscription check that follows catches its
			# subscription) or expired. A still-open one, or an error reading it
			# back, stops the checkout rather than leave two payable sessions.
			current = _as_dict(_stripe_module.checkout.Session.retrieve(session["id"]))  # type: ignore[union-attr]
			if current.get("status") == "open":
				raise HTTPException(
					status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
					detail="Your earlier checkout couldn't be closed just now. Try again in a moment.",
				) from exc
			logger.info("Checkout session %s could not be expired: %s", session["id"], exc)


def _tier_rank(tier: Any) -> float:
	"""A plan's monthly price, to tell an upgrade from a downgrade."""
	key = getattr(tier, "value", tier)  # a SubscriptionTier or its stored string
	return float(PRICING_TIERS.get(key, {}).get("price_monthly") or 0)


# ---------------------------------------------------------------------------
# Checkout
# ---------------------------------------------------------------------------


async def create_checkout_session(
	db: AsyncSession,
	user_id: UUID,
	tenant_id: UUID,
	tier: str,
	return_url: Optional[str] = None,
	email: Optional[str] = None,
) -> Dict[str, str]:
	"""Create a Stripe Checkout session (or mock URL when Stripe not configured)."""
	if tier == "enterprise":
		raise HTTPException(
			status_code=status.HTTP_400_BAD_REQUEST,
			detail="Enterprise tier requires custom pricing; contact sales.",
		)
	if tier not in PAID_SELF_SERVE_TIERS:
		raise HTTPException(
			status_code=status.HTTP_400_BAD_REQUEST,
			detail=f"Invalid tier for checkout: {tier}",
		)
	return_url = _checked_return_url(return_url)

	sub = await get_or_create_subscription(db, user_id, tenant_id)

	if not _stripe_enabled():
		# In production a mock URL would send paying users to a dead link, so
		# signal billing is disabled instead. The mock URL is dev/test only (issue #298).
		if _settings().is_production:
			raise HTTPException(
				status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
				detail="Billing is not configured; upgrades are currently unavailable.",
			)
		mock_url = f"https://checkout.stripe.com/mock?tier={tier}&user={user_id}"
		logger.info("Stripe not configured; returning mock checkout URL")
		return {"checkout_url": mock_url}

	# Real Stripe mode
	if not getattr(_settings(), "STRIPE_WEBHOOK_SECRET", None):
		# Without it every subscription webhook is refused, so a customer
		# would be charged and never given the plan.
		logger.error("Checkout refused: STRIPE_WEBHOOK_SECRET is not configured")
		raise HTTPException(
			status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
			detail="Billing is not configured; upgrades are currently unavailable.",
		)
	price_id = _require_price_id(tier)
	if _has_live_stripe_subscription(sub):
		# A second checkout would start a second, separately billed subscription.
		raise HTTPException(
			status_code=status.HTTP_409_CONFLICT,
			detail="You already have a paid plan; change it instead of checking out again.",
		)
	_stripe_module.api_key = _get_stripe_key()  # type: ignore[union-attr]

	# Lock the row so two first checkouts at once can't each create a Stripe
	# customer: the second waits, then sees the first one's customer id.
	sub = (
		await db.execute(
			select(BillingSubscription)
			.where(BillingSubscription.id == sub.id)
			.with_for_update()
			.execution_options(populate_existing=True)
		)
	).scalar_one()
	customer_id = sub.stripe_customer_id
	if not customer_id:
		customer_args: Dict[str, Any] = {"metadata": {"user_id": str(user_id)}}
		if email:
			customer_args["email"] = email
		customer = _stripe_module.Customer.create(  # type: ignore[union-attr]
			# Belt and braces: Stripe returns the same customer for a retried key.
			idempotency_key=f"customer-for-user-{user_id}",
			**customer_args,
		)
		sub.stripe_customer_id = customer.id
		# Flushed, not committed: the row lock is held until the session exists,
		# so a concurrent checkout can't list open sessions in between. If the
		# session fails the id rolls back; the idempotency key returns the same
		# customer on the retry.
		await db.flush()
		customer_id = customer.id

	# Two open checkout sessions could both be paid before the first webhook
	# lands, starting two separately billed subscriptions; only the newest
	# session stays payable. They are closed first, so none can be paid after
	# the check below.
	_expire_open_checkout_sessions(customer_id)
	# Our record lags Stripe until the subscription webhook lands, so a
	# checkout just completed (before or during the expiry above) is checked
	# for in Stripe itself.
	if _customer_has_live_stripe_subscription(customer_id):
		raise HTTPException(
			status_code=status.HTTP_409_CONFLICT,
			detail="You already have a paid plan; change it instead of checking out again.",
		)

	metadata = {"user_id": str(user_id), "tier": tier}
	try:
		session = _stripe_module.checkout.Session.create(  # type: ignore[union-attr]
			customer=customer_id,
			mode="subscription",
			line_items=[{"price": price_id, "quantity": 1}],
			success_url=return_url or _frontend_url("/billing?checkout=success"),
			cancel_url=return_url or _frontend_url("/billing?checkout=canceled"),
			client_reference_id=str(user_id),
			metadata=metadata,
			subscription_data={"metadata": metadata},
		)
	except _stripe_error_class() as exc:
		# An archived Price, a Stripe outage: ours to fix, not a server crash.
		logger.error("Stripe refused a %s checkout session for user %s: %s", tier, user_id, exc)
		raise HTTPException(
			status_code=status.HTTP_502_BAD_GATEWAY,
			detail="Checkout couldn't be started just now. Try again in a moment.",
		) from exc
	await db.commit()  # saves a new customer id and releases the row lock
	return {"checkout_url": session.url}


# ---------------------------------------------------------------------------
# Subscription management
# ---------------------------------------------------------------------------


async def update_subscription_tier(
	db: AsyncSession,
	user_id: UUID,
	tenant_id: UUID,
	new_tier: str,
) -> BillingSubscription:
	"""Set a subscription's plan locally, with no payment.

	Used by webhooks (after Stripe has taken payment) and, through
	change_subscription_tier, by dev and test setups without Stripe.
	"""
	if new_tier not in PRICING_TIERS:
		raise HTTPException(
			status_code=status.HTTP_400_BAD_REQUEST,
			detail=f"Unknown tier: {new_tier}",
		)

	sub = await get_or_create_subscription(db, user_id, tenant_id)

	tier_config = PRICING_TIERS[new_tier]
	price = tier_config.get("price_monthly")
	sub.tier = new_tier
	sub.price_monthly = Decimal(str(price)) if price is not None else None
	sub.status = SubscriptionStatus.ACTIVE
	sub.updated_at = utcnow()

	await db.commit()
	await db.refresh(sub)
	return sub


def _plan_changed_elsewhere() -> HTTPException:
	"""The answer when the plan or subscription a page acted on is no longer the current one."""
	return HTTPException(
		status_code=status.HTTP_409_CONFLICT,
		detail="Your plan changed since this page loaded, so nothing was changed. Reload the page to see it.",
	)


def _set_cancel_at_period_end(subscription_id: str | None, cancel: bool) -> None:
	"""Schedule or undo a subscription's end; a Stripe failure is a 503, not a crash."""
	try:
		_stripe_module.Subscription.modify(  # type: ignore[union-attr]
			subscription_id, cancel_at_period_end=cancel
		)
	except _stripe_error_class() as exc:
		logger.error("Stripe refused cancel_at_period_end=%s on %s: %s", cancel, subscription_id, exc)
		raise HTTPException(
			status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
			detail=_BILLING_UNREACHABLE,
		) from exc


async def change_subscription_tier(
	db: AsyncSession,
	user_id: UUID,
	tenant_id: UUID,
	new_tier: str,
	keep_only: bool = False,
	expected_subscription_id: Optional[str] = None,
	check_subscription: bool = False,
) -> BillingSubscription:
	"""Upgrade or downgrade a plan on the user's request.

	``keep_only`` is the plan page's "Keep <plan>": it only undoes a scheduled
	switch to Free and refuses when ``new_tier`` is no longer the plan billed,
	so a page left open while the plan changed elsewhere can't start a charge.
	With ``check_subscription``, the request is also refused when the
	account's Stripe subscription is no longer ``expected_subscription_id``
	(the one the page showed), so a stale "Keep" can't undo a replacement
	subscription's scheduled end.

	With Stripe on, a paid plan is only ever granted by Stripe: a user with no
	subscription goes through checkout, an existing subscription has its Price
	swapped (prorated), and moving to Free cancels at the period's end. Without
	Stripe, production refuses and dev/test set the plan directly.
	"""
	if new_tier not in PRICING_TIERS:
		raise HTTPException(
			status_code=status.HTTP_400_BAD_REQUEST,
			detail=f"Unknown tier: {new_tier}",
		)

	if not _stripe_enabled():
		if _settings().is_production:
			raise HTTPException(
				status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
				detail="Billing is not configured; plan changes are currently unavailable.",
			)
		if keep_only or check_subscription:
			current = await get_or_create_subscription(db, user_id, tenant_id)
			if keep_only and getattr(current.tier, "value", current.tier) != new_tier:
				raise _plan_changed_elsewhere()
			if check_subscription and expected_subscription_id != current.stripe_subscription_id:
				raise _plan_changed_elsewhere()
		return await update_subscription_tier(db, user_id, tenant_id, new_tier)

	if new_tier == "enterprise":
		raise HTTPException(
			status_code=status.HTTP_400_BAD_REQUEST,
			detail="Enterprise tier requires custom pricing; contact sales.",
		)

	sub = await get_or_create_subscription(db, user_id, tenant_id)
	# One plan change at a time per user: the read of Stripe's current plan
	# and the update it decides must not interleave with another request's.
	sub = (
		await db.execute(
			select(BillingSubscription)
			.where(BillingSubscription.id == sub.id)
			.with_for_update()
			.execution_options(populate_existing=True)
		)
	).scalar_one()
	if check_subscription and expected_subscription_id != sub.stripe_subscription_id:
		raise _plan_changed_elsewhere()
	if not _has_live_stripe_subscription(sub):
		if keep_only:
			raise _plan_changed_elsewhere()
		if new_tier == "free":
			return sub
		raise HTTPException(
			status_code=status.HTTP_409_CONFLICT,
			detail="Start a paid plan through checkout.",
		)

	_stripe_module.api_key = _get_stripe_key()  # type: ignore[union-attr]
	if new_tier == "free":
		if keep_only:
			raise _plan_changed_elsewhere()
		_set_cancel_at_period_end(sub.stripe_subscription_id, True)
		sub.auto_renew = False
	else:
		try:
			stripe_sub = _as_dict(
				_stripe_module.Subscription.retrieve(sub.stripe_subscription_id)  # type: ignore[union-attr]
			)
			# A void latest invoice only matters when nothing has paid for the
			# current period: an adjustment invoice voided on a paid-up
			# subscription doesn't make it unpaid.
			latest_voided = _latest_invoice_voided(stripe_sub) and not _period_paid(stripe_sub)
		except _stripe_error_class() as exc:
			logger.warning("Reading subscription for user %s failed in Stripe: %s", user_id, exc)
			raise HTTPException(
				status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
				detail=_BILLING_UNREACHABLE,
			) from exc
		if stripe_sub.get("status", "active") not in _PLAN_GRANTING_STATUSES:
			# Unpaid or ended in Stripe: a change would carry no immediate charge
			# on the same-price path, so it must not restore a paid plan.
			raise HTTPException(
				status_code=status.HTTP_402_PAYMENT_REQUIRED,
				detail="Your subscription has an unpaid invoice. Settle it before changing plans.",
			)
		if latest_voided:
			# Voiding a past-due invoice (ending an unpaid subscription whose
			# cancel then failed) can turn it "active" with nothing paid; a
			# downgrade from that plan would grant a paid one for nothing, and
			# keeping it would undo its scheduled end.
			raise HTTPException(
				status_code=status.HTTP_409_CONFLICT,
				detail=(
					"This subscription was never paid. End it from the plan page, "
					"then choose a plan to start a new one."
				),
			)
		item = stripe_sub["items"]["data"][0]
		item_id = item["id"]
		# Stripe's current plan, not our record, which lags it until the
		# webhook lands: a change it already made must not turn an upgrade
		# into an unpaid "downgrade".
		billed_tier = tier_for_price_id((item.get("price") or {}).get("id"))
		current_tier = billed_tier or sub.tier
		if keep_only and billed_tier is None:
			# The subscription is on a Price this catalog doesn't know, so which
			# plan would be kept can't be told from our (possibly stale) record.
			raise HTTPException(
				status_code=status.HTTP_409_CONFLICT,
				detail=(
					"Your subscription is on a price this page doesn't recognize, so nothing was "
					"changed. Contact support to keep it."
				),
			)
		if billed_tier is not None and new_tier == billed_tier:
			# Keeping the plan already billed (undoing a scheduled switch to
			# Free) only clears the cancellation: the subscription keeps its
			# own Price, so the plan's current purchase Price doesn't matter.
			# Only a Price this catalog maps counts: our record can be stale.
			_set_cancel_at_period_end(sub.stripe_subscription_id, False)
			sub.auto_renew = True
			sub.updated_at = utcnow()
			await db.commit()
			await db.refresh(sub)
			return sub
		if keep_only:
			raise _plan_changed_elsewhere()
		price_id = _require_price_id(new_tier)
		change: Dict[str, Any] = {
			"items": [{"id": item_id, "price": price_id}],
			"cancel_at_period_end": False,
			"metadata": {"user_id": str(user_id), "tier": new_tier},
		}
		if _tier_rank(new_tier) > _tier_rank(current_tier):
			# Invoice and charge the prorated difference now, and leave the
			# subscription unchanged if that payment fails, so a higher plan is
			# never granted before it is paid for.
			change["proration_behavior"] = "always_invoice"
			change["payment_behavior"] = "error_if_incomplete"
		else:
			# A downgrade's unused time becomes a credit on the next invoice, so
			# it is only offered on time that has been paid for: with a bill
			# still owed, the credit would be for time the customer never paid.
			try:
				owes = _owes_an_invoice(stripe_sub)
			except _stripe_error_class() as exc:
				logger.warning("Reading invoices for user %s failed in Stripe: %s", user_id, exc)
				raise HTTPException(
					status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
					detail=_BILLING_UNREACHABLE,
				) from exc
			if owes:
				raise HTTPException(
					status_code=status.HTTP_402_PAYMENT_REQUIRED,
					detail="Your subscription has an unpaid invoice. Settle it before changing plans.",
				)
			change["proration_behavior"] = "create_prorations"
		try:
			updated = _as_dict(
				_stripe_module.Subscription.modify(sub.stripe_subscription_id, **change)  # type: ignore[union-attr]
			)
		except _stripe_error_class() as exc:
			logger.warning("Plan change to %s for user %s refused by Stripe: %s", new_tier, user_id, exc)
			raise HTTPException(
				status_code=status.HTTP_402_PAYMENT_REQUIRED,
				detail=(
					f"The payment for the {_plan_name(new_tier)} plan didn't go through, so your "
					"plan hasn't changed. Check your card and try again."
				),
			) from exc
		if isinstance(updated, dict) and updated.get("status", "active") not in _PLAN_GRANTING_STATUSES:
			# Stripe took the change but the subscription isn't in good standing;
			# the webhook applies whatever Stripe settles on.
			logger.warning(
				"Plan change to %s for user %s left subscription %s %s",
				new_tier, user_id, sub.stripe_subscription_id, updated.get("status"),
			)
			raise HTTPException(
				status_code=status.HTTP_402_PAYMENT_REQUIRED,
				detail="Your subscription has an unpaid invoice. Settle it before changing plans.",
			)
		# Stripe confirms with customer.subscription.updated; reflect the
		# change now so the user isn't left on the old plan meanwhile.
		sub.tier = new_tier
		charged = _charged_monthly_amount(updated, price_id)
		sub.price_monthly = (
			charged if charged is not None else Decimal(str(PRICING_TIERS[new_tier]["price_monthly"]))
		)
		sub.auto_renew = True

	sub.updated_at = utcnow()
	await db.commit()
	await db.refresh(sub)
	return sub


# Invoices that are about to be owed (draft, finalized within the hour), owed
# (open), or written off unpaid (uncollectible: the subscription can stay
# active). Listed in that lifecycle order on purpose: an invoice only moves
# forward through it, so one that changes state between two listings is
# still seen in the later one (a draft finalized after the draft listing is
# open by the time open invoices are listed).
_OWED_INVOICE_STATUSES = ("draft", "open", "uncollectible")


def _owes_an_invoice(stripe_sub: dict[str, Any]) -> bool:
	"""Whether the subscription has a bill with money still due on it.

	``past_due`` says so outright; otherwise any open, draft or uncollectible
	invoice with money left on it counts (a renewal not yet attempted is still
	``active``, and so can be a subscription whose bill was written off). A
	read failure propagates.
	"""
	if stripe_sub.get("status") == "past_due":
		return True
	subscription_id = stripe_sub.get("id")
	if not subscription_id:
		return False
	return any(
		_amount_left(invoice) > 0
		for invoice_status in _OWED_INVOICE_STATUSES
		for invoice in _list_invoices(subscription_id, status=invoice_status)
	)


def _amount_left(invoice: dict[str, Any]) -> int:
	"""What is still unpaid on an invoice (``amount_remaining``, else ``amount_due``)."""
	remaining = invoice.get("amount_remaining")
	if remaining is None:
		remaining = invoice.get("amount_due")
	return remaining or 0


def _latest_invoice_of(stripe_sub: dict[str, Any]) -> tuple[str | None, str | None]:
	"""The id and status of a subscription's latest invoice (expanded or bare id)."""
	latest = stripe_sub.get("latest_invoice")
	if isinstance(latest, dict):
		return latest.get("id"), latest.get("status")
	if isinstance(latest, str):
		return latest, None
	return None, None


def _paid_since_loaded(stripe_sub: dict[str, Any]) -> bool:
	"""Whether the subscription the page showed as unpaid has been paid since.

	A paused subscription is never paid. Otherwise a paid latest invoice is a
	payment, and a paying status is one too, unless the
	latest invoice is void: voiding a past-due subscription's invoice can turn
	it active in Stripe, so a retry after an earlier attempt voided the invoice
	and then failed to cancel must not read that as a payment.
	"""
	_, latest_status = _latest_invoice_of(stripe_sub)
	if stripe_sub.get("status") == "paused":
		# A trial that ended without a payment method pauses with its paid $0
		# trial invoice as the latest; nothing is being paid for.
		return False
	if latest_status == "paid":
		return True
	return stripe_sub.get("status") in _PAID_STATUSES and latest_status != "void"


# How far before our own clock a payment still counts as landing during this
# request: the gap between Stripe's clock and ours, and no more, so a payment
# from an earlier billing period a few minutes back isn't mistaken for one.
# Payments made while the request runs are caught exactly by comparing reads.
_RECENT_PAYMENT_SECONDS = 60


def _paid_invoice_ids(invoices: List[Dict[str, Any]]) -> Set[str]:
	"""Ids of the invoices that took money."""
	return {
		invoice["id"]
		for invoice in invoices
		if invoice.get("id")
		and invoice.get("status") == "paid"
		and (invoice.get("amount_paid") or 0) > 0
	}


def _paid_recently(invoice: Dict[str, Any], checked_at: int) -> bool:
	"""Whether an invoice took money shortly before ``checked_at`` or after it."""
	if invoice.get("status") != "paid" or not (invoice.get("amount_paid") or 0) > 0:
		return False
	paid_at = (invoice.get("status_transitions") or {}).get("paid_at")
	return isinstance(paid_at, (int, float)) and paid_at >= checked_at - _RECENT_PAYMENT_SECONDS


def _void_or_refuse_if_paid(invoice_id: str) -> bool:
	"""Void an invoice, refusing with 409 if a payment beat us to it.

	Voiding only succeeds on an unpaid invoice, so it settles the race with a
	payment retry: once the invoice is void it can't be charged, and if the
	charge landed first the void fails and we learn it was paid. Returns True
	when the invoice turned out to be a draft and was held instead (to be
	released if the cancel fails), False when it is void.
	"""
	try:
		_stripe_module.Invoice.void_invoice(invoice_id)  # type: ignore[union-attr]
	except _stripe_error_class():
		current = _as_dict(_stripe_module.Invoice.retrieve(invoice_id))  # type: ignore[union-attr]
		if current.get("status") == "paid":
			raise HTTPException(
				status_code=status.HTTP_409_CONFLICT,
				detail=_PAID_SINCE_LOADED,
			)
		if current.get("status") == "draft":
			return _hold_draft_invoice(invoice_id)
		if current.get("status") != "void":
			raise
	return False


def _resume_collection(invoice_id: str) -> None:
	"""Best effort: turn an invoice's automatic collection back on."""
	try:
		_stripe_module.Invoice.modify(invoice_id, auto_advance=True)  # type: ignore[union-attr]
	except _stripe_error_class() as exc:
		logger.error(
			"Could not turn collection back on for invoice %s after a failed cancel; "
			"turn it on in Stripe: %s",
			invoice_id, exc,
		)


def _hold_draft_invoice(invoice_id: str) -> bool:
	"""Keep a draft invoice from finalizing and being charged.

	Stripe voids only finalized invoices, and a subscription's draft can't be
	deleted, so turning off its automatic advance is what stops it from being
	finalized and collected while the subscription is cancelled. The draft may
	have been finalized meanwhile: Stripe still takes the update then, so the
	status it returns decides. A paid invoice refuses with 409, and an open one
	is voided like any other. Returns True when the invoice is left held as a
	draft, which a failed cancel then releases with ``_release_held_draft``.
	"""
	held = _as_dict(
		_stripe_module.Invoice.modify(invoice_id, auto_advance=False)  # type: ignore[union-attr]
	)
	held_status = held.get("status")
	if held_status == "paid":
		raise HTTPException(
			status_code=status.HTTP_409_CONFLICT,
			detail=_PAID_SINCE_LOADED,
		)
	if held_status == "draft":
		return True
	if held_status == "open":
		# Finalized just before the hold, which still took: the invoice now
		# has automatic collection off. If voiding it fails short of a
		# payment, turn collection back on here, since the caller only
		# records it for release once this returns.
		try:
			return _void_or_refuse_if_paid(invoice_id)
		except HTTPException as refused:
			if refused.status_code != status.HTTP_409_CONFLICT:
				_resume_collection(invoice_id)
			raise
		except _stripe_error_class():
			_resume_collection(invoice_id)
			raise
	if held_status != "void":
		# Unknown or missing: read it rather than cancel on a guess.
		current = _as_dict(_stripe_module.Invoice.retrieve(invoice_id))  # type: ignore[union-attr]
		if current.get("status") == "paid":
			raise HTTPException(
				status_code=status.HTTP_409_CONFLICT,
				detail=_PAID_SINCE_LOADED,
			)
		if current.get("status") == "open":
			return _void_or_refuse_if_paid(invoice_id)
		if current.get("status") == "draft":
			return True
		if current.get("status") != "void":
			raise HTTPException(
				status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
				detail=_BILLING_UNREACHABLE,
			)
	return False


def _after_failed_unpaid_cancel(
	subscription_id: str, user_id: UUID, paused_ids: list[str], stop_renewal: bool
) -> None:
	"""Leave a subscription whose unpaid cancel failed in the safest state.

	Invoices this click stopped from collecting collect again, so a live
	subscription is billed as before. When the latest invoice is void, which
	can't be undone, the subscription is at least kept from renewing into a
	new charge (``stop_renewal``); a retry of the button still ends it now.
	"""
	for invoice_id in paused_ids:
		_release_held_draft(invoice_id, user_id)
	if stop_renewal:
		_stop_renewal_after_failed_cancel(subscription_id, user_id)


def _list_invoices(subscription_id: str, **filters: Any) -> list[dict[str, Any]]:
	"""Every invoice of a subscription matching ``filters``, across all pages."""
	return _list_all_pages(
		_stripe_module.Invoice.list, subscription=subscription_id, **filters  # type: ignore[union-attr]
	)


def _pause_collection(invoice_id: str) -> bool:
	"""Stop Stripe collecting an open invoice, reversibly, for a pending cancel.

	Returns True when it was stopped (``_release_held_draft`` turns it back
	on), False when the invoice turned out void already. A payment that beat
	the update refuses with 409, as a failed void does.
	"""
	paused = _as_dict(
		_stripe_module.Invoice.modify(invoice_id, auto_advance=False)  # type: ignore[union-attr]
	)
	paused_status = paused.get("status")
	if paused_status == "paid":
		raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_PAID_SINCE_LOADED)
	return paused_status != "void"


def _release_held_draft(invoice_id: str, user_id: UUID) -> None:
	"""Best effort: let an invoice held for a cancel that then failed collect again.

	The subscription stays live, so its invoice should be collected as usual.
	Only invoices this click held are released; one already on manual hold
	is never touched.
	"""
	try:
		_stripe_module.Invoice.modify(invoice_id, auto_advance=True)  # type: ignore[union-attr]
	except _stripe_error_class() as exc:
		logger.error(
			"Cancel of unpaid subscription for user %s failed and its held invoice %s "
			"could not be released; turn its automatic collection back on in Stripe: %s",
			user_id, invoice_id, exc,
		)


# Finalized invoice statuses a customer can still pay on the hosted invoice page.
_PAYABLE_BY_HAND = ("open", "uncollectible")


def _report_unvoided_leftover(
	invoice_id: str, subscription_id: str, user_id: UUID, exc: Exception
) -> None:
	"""Log a leftover invoice that couldn't be voided, saying whether it was paid.

	A void refused because the customer paid in the meantime is a payment for
	an ended subscription, not an invoice still waiting to be voided.
	"""
	try:
		current = _as_dict(_stripe_module.Invoice.retrieve(invoice_id))  # type: ignore[union-attr]
	except _stripe_error_class():
		current = {}
	if current.get("status") == "paid":
		logger.error(
			"Invoice %s of subscription %s for user %s was paid while the unpaid subscription "
			"was being ended; refund it or restore the plan in Stripe",
			invoice_id, subscription_id, user_id,
		)
		return
	logger.error(
		"Voiding leftover invoice %s for user %s failed; it can still be paid by hand, "
		"so void it in Stripe: %s",
		invoice_id, user_id, exc,
	)


def _void_leftover_invoices(subscription_id: str, user_id: UUID, paid_before: Set[str]) -> None:
	"""After the cancel, void older invoices the ended subscription still lists as open.

	Best effort, with one retry. Cancelling already stops Stripe from
	collecting them, so one that can't be voided is logged as an error for a
	person to void (it can still be paid by hand), never a reason to undo or
	fail a cancel that has happened.

	Stripe has no cancel-if-unpaid, and nothing stops a customer paying an
	invoice by hand on its hosted page, so a payment can still land in the one
	request between the last check and the cancel. ``paid_before`` is what the
	last check saw paid; an invoice paid since then is logged as an error for
	a person to settle in Stripe (refund it, or restore the plan).
	"""
	invoices: Optional[List[Dict[str, Any]]] = None
	for attempt in range(2):
		try:
			invoices = _list_invoices(subscription_id)
			break
		except _stripe_error_class() as exc:
			if attempt:
				# Open invoices can still be paid by hand after the cancel.
				logger.error(
					"Could not list invoices of ended subscription %s for user %s; void any "
					"still open in Stripe: %s",
					subscription_id, user_id, exc,
				)
				return
	if invoices is None:
		return
	for invoice_id in sorted(_paid_invoice_ids(invoices) - paid_before):
		logger.error(
			"Invoice %s of subscription %s for user %s was paid while the unpaid subscription "
			"was being ended; refund it or restore the plan in Stripe",
			invoice_id, subscription_id, user_id,
		)
	for invoice in invoices:
		# Uncollectible invoices too: Stripe stops chasing them, but they can
		# still be paid by hand on their invoice page.
		if invoice.get("status") not in _PAYABLE_BY_HAND or not invoice.get("id"):
			continue
		for attempt in range(2):
			try:
				_stripe_module.Invoice.void_invoice(invoice["id"])  # type: ignore[union-attr]
				break
			except _stripe_error_class() as exc:
				if attempt:
					_report_unvoided_leftover(invoice["id"], subscription_id, user_id, exc)


def _cancel_now(subscription_id: str, retry: bool) -> None:
	"""Cancel a Stripe subscription immediately.

	With ``retry`` a failed call is tried once more in place: ending an unpaid
	subscription has already voided its latest invoice, and leaving it there
	could let Stripe mark the subscription active again.
	"""
	attempts = 2 if retry else 1
	for attempt in range(attempts):
		try:
			_stripe_module.Subscription.cancel(subscription_id)  # type: ignore[union-attr]
			return
		except _stripe_error_class():
			# Voiding an incomplete subscription's first invoice ends it in
			# Stripe on its own, and a cancel whose reply was lost has ended
			# it too; anything else is a real failure.
			current = _as_dict(
				_stripe_module.Subscription.retrieve(subscription_id)  # type: ignore[union-attr]
			)
			if current.get("status") in _STRIPE_ENDED_STATUSES:
				return
			if attempt == attempts - 1:
				raise


def _stop_renewal_after_failed_cancel(subscription_id: str, user_id: UUID) -> None:
	"""Best effort: schedule a subscription's end when cancelling it now failed."""
	try:
		_stripe_module.Subscription.modify(  # type: ignore[union-attr]
			subscription_id, cancel_at_period_end=True
		)
		logger.error(
			"Cancel of unpaid subscription %s for user %s failed after its invoice was voided; "
			"set it to end at the period's close instead",
			subscription_id, user_id,
		)
	except _stripe_error_class() as exc:
		logger.error(
			"Cancel of unpaid subscription %s for user %s failed after its invoice was voided, "
			"and scheduling its end failed too; it needs cancelling in Stripe: %s",
			subscription_id, user_id, exc,
		)


_PAID_SINCE_LOADED = "Your payment has gone through. Reload this page to see your plan."
_BILLING_UNREACHABLE = "Billing couldn't be reached just now, so your plan hasn't changed. Try again in a moment."


async def cancel_subscription(
	db: AsyncSession,
	user_id: UUID,
	tenant_id: UUID,
	at_period_end: bool = True,
	only_if_unpaid: bool = False,
	expected_subscription_id: Optional[str] = None,
	check_subscription: bool = False,
) -> BillingSubscription:
	"""Cancel subscription, in Stripe first when there is a Stripe subscription.

	With ``check_subscription``, ``expected_subscription_id`` is the Stripe
	subscription the page showed (None when it showed none): when the
	account's subscription differs now, the cancel is refused, so a page left
	open can't end a plan bought since it loaded.

	``only_if_unpaid`` is the billing page's "end my unpaid subscription": it
	rechecks Stripe and refuses when the subscription has been paid since the
	page loaded, pauses older open invoices, checks once more for a payment,
	voids the latest invoice so a payment can't land mid-click and then be
	thrown away, cancels, and only then voids the older open invoices.
	"""
	if only_if_unpaid and at_period_end:
		# Ending an unpaid subscription voids what it owes, which can end it in
		# Stripe at once; it is only ever an immediate cancel.
		raise HTTPException(
			status_code=status.HTTP_400_BAD_REQUEST,
			detail="only_if_unpaid requires at_period_end to be false.",
		)
	sub = await get_or_create_subscription(db, user_id, tenant_id)
	# Lock the row before deciding anything from it, as plan changes and
	# webhooks do: a checkout webhook attaching a Stripe subscription then
	# either commits first (and this sees it live) or waits for this cancel,
	# so the Free fallback below can never overwrite a plan granted meanwhile.
	sub = (
		await db.execute(
			select(BillingSubscription)
			.where(BillingSubscription.id == sub.id)
			.with_for_update()
			.execution_options(populate_existing=True)
		)
	).scalar_one()
	if check_subscription and expected_subscription_id != sub.stripe_subscription_id:
		raise _plan_changed_elsewhere()
	live = _has_live_stripe_subscription(sub)

	if live and not _stripe_enabled():
		# The plan is held by Stripe, which can't be reached to end it; changing
		# it here alone would drop a paid plan while Stripe keeps billing.
		raise HTTPException(
			status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
			detail=_BILLING_UNREACHABLE,
		)

	if live:
		_stripe_module.api_key = _get_stripe_key()  # type: ignore[union-attr]
		# Invoices whose automatic collection this click turned off; turned
		# back on if the subscription ends up staying.
		paused_ids: list[str] = []
		latest_void = False
		# Invoices paid as of the last check before the cancel.
		paid_at_check: Set[str] = set()
		try:
			if only_if_unpaid:
				# Epoch seconds, as Stripe's timestamps are.
				checked_at = int(time.time())
				stripe_sub = _as_dict(
					_stripe_module.Subscription.retrieve(  # type: ignore[union-attr]
						sub.stripe_subscription_id, expand=["latest_invoice"]
					)
				)
				if _paid_since_loaded(stripe_sub) or (
					stripe_sub.get("status") != "paused" and _period_paid(stripe_sub)
				):
					# Whatever the latest invoice is, a period whose opening
					# invoice was paid is a paid plan: an adjustment voided or
					# gone past due after the renewal was paid doesn't make
					# the period unpaid.
					raise HTTPException(
						status_code=status.HTTP_409_CONFLICT,
						detail=_PAID_SINCE_LOADED,
					)
				# Every invoice is read whatever its status: one paid just now
				# (after the page loaded, or between the check above and this
				# read) has already left the open ones, and is a payment.
				latest_id, latest_status = _latest_invoice_of(stripe_sub)
				invoices = _list_invoices(sub.stripe_subscription_id)
				paid_before = _paid_invoice_ids(invoices)
				if any(_paid_recently(invoice, checked_at) for invoice in invoices):
					raise HTTPException(
						status_code=status.HTTP_409_CONFLICT,
						detail=_PAID_SINCE_LOADED,
					)
				latest = stripe_sub.get("latest_invoice")
				latest_already_held = isinstance(latest, dict) and latest.get("auto_advance") is False
				latest_void = latest_status == "void"
				# Set while the latest invoice's void (or hold, which voids a
				# draft finalized meanwhile) is in flight: a failure whose
				# outcome can't be read back may have voided it.
				latest_maybe_void = False
				# Older open invoices stop collecting, reversibly, before the
				# cancel: a payment that beats this is caught (the update
				# shows it paid and the cancel stops with 409), and if the
				# subscription stays they collect again as before. They are
				# voided only once the cancel has happened. The current
				# period's invoice is the one voided now, after the last
				# check for payments, so no refusal of this click ever
				# leaves an invoice written off.
				older_open = [
					invoice["id"]
					for invoice in invoices
					if invoice.get("status") == "open"
					and invoice.get("id")
					and invoice["id"] != latest_id
					and invoice.get("auto_advance") is not False
				]
				try:
					for invoice_id in older_open:
						# Recorded before the call: if Stripe applies the pause
						# but its answer is lost, a failed cancel still turns
						# collection back on (doing so on an invoice that was
						# never paused changes nothing).
						paused_ids.append(invoice_id)
						try:
							paused = _pause_collection(invoice_id)
						except HTTPException as refused:
							# Paid: nothing to turn back on.
							if refused.status_code == status.HTTP_409_CONFLICT:
								paused_ids.remove(invoice_id)
							raise
						if not paused:
							paused_ids.remove(invoice_id)
					# Nothing stops a customer paying an invoice by hand on
					# Stripe's invoice page (one on hold included), so the
					# invoices are read once more, before anything is written
					# off: a refusal here leaves every invoice as it was (the
					# paused ones are released). Any invoice paid now that
					# wasn't in the first read is a payment made meanwhile.
					paid_at_check = _paid_invoice_ids(_list_invoices(sub.stripe_subscription_id))
					if paid_at_check - paid_before:
						raise HTTPException(
							status_code=status.HTTP_409_CONFLICT,
							detail=_PAID_SINCE_LOADED,
						)
					# The current period's invoice is settled last. Holding a
					# draft that was finalized meanwhile voids it, and voiding
					# one that turns out a draft holds it; either way what
					# happened is recorded for a failed cancel to undo. Both
					# refuse with 409, before writing anything off, if the
					# invoice has been paid.
					held: Optional[bool] = None
					# A draft already on manual hold stays as it is.
					touches_latest = bool(latest_id) and (
						(latest_status == "draft" and not latest_already_held)
						or latest_status not in ("draft", "void", "paid")
					)
					if touches_latest and latest_id:
						# Recorded before the call, as above: a hold whose
						# answer is lost (a draft, or a void that finds a
						# draft) is still released if the cancel fails. A
						# manual hold is never recorded, so never released;
						# a paid or voided invoice is dropped again.
						record = not latest_already_held
						if record:
							paused_ids.append(latest_id)
						latest_maybe_void = True
						try:
							held = (
								_hold_draft_invoice(latest_id)
								if latest_status == "draft"
								else _void_or_refuse_if_paid(latest_id)
							)
						except HTTPException as refused:
							if record and refused.status_code == status.HTTP_409_CONFLICT:
								paused_ids.remove(latest_id)
							raise
						latest_maybe_void = False
						if held is False:
							latest_void = True
							if record:
								paused_ids.remove(latest_id)
				except HTTPException as refused:
					# 409: a payment landed, so the subscription stays as it
					# was. Otherwise the cancel can be retried.
					_after_failed_unpaid_cancel(
						sub.stripe_subscription_id, user_id, paused_ids,
						stop_renewal=refused.status_code != status.HTTP_409_CONFLICT
						and (latest_void or latest_maybe_void),
					)
					raise
				except _stripe_error_class():
					# A void whose answer was lost may have happened; renewal
					# is stopped then too, since a voided invoice can't be
					# undone and the customer asked for the plan to end.
					_after_failed_unpaid_cancel(
						sub.stripe_subscription_id, user_id, paused_ids,
						stop_renewal=latest_void or latest_maybe_void,
					)
					raise
			if at_period_end:
				_stripe_module.Subscription.modify(  # type: ignore[union-attr]
					sub.stripe_subscription_id, cancel_at_period_end=True
				)
			else:
				try:
					_cancel_now(sub.stripe_subscription_id, retry=only_if_unpaid)
				except _stripe_error_class():
					if only_if_unpaid:
						_after_failed_unpaid_cancel(
							sub.stripe_subscription_id, user_id, paused_ids, stop_renewal=latest_void,
						)
					raise
				if only_if_unpaid:
					_void_leftover_invoices(sub.stripe_subscription_id, user_id, paid_at_check)
		except _stripe_error_class() as exc:
			logger.warning("Cancelling subscription for user %s failed in Stripe: %s", user_id, exc)
			raise HTTPException(
				status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
				detail=_BILLING_UNREACHABLE,
			) from exc

	if at_period_end:
		sub.auto_renew = False
		if not live:
			# No Stripe subscription means no period-end event will ever arrive
			# to finish the switch, so a plan assigned without Stripe (dev/test)
			# moves to Free now instead of staying paid indefinitely.
			sub.tier = SubscriptionTier.FREE
			sub.price_monthly = None
	else:
		sub.status = SubscriptionStatus.CANCELED
		sub.canceled_at = utcnow()
		# A canceled plan grants nothing: drop to Free now rather than leave
		# the paid limits in force.
		sub.tier = SubscriptionTier.FREE
		sub.price_monthly = None

	sub.updated_at = utcnow()
	await db.commit()
	await db.refresh(sub)
	return sub


# ---------------------------------------------------------------------------
# Webhook processing
# ---------------------------------------------------------------------------


async def process_webhook(
	db: AsyncSession,
	payload: bytes,
	sig_header: Optional[str],
	webhook_secret: Optional[str],
) -> Dict[str, Any]:
	"""Process a Stripe webhook event."""
	if not _stripe_enabled():
		logger.info("Stripe not configured; skipping webhook processing")
		return {"status": "ignored", "reason": "stripe_not_configured"}

	_stripe_module.api_key = _get_stripe_key()  # type: ignore[union-attr]

	# Signature verification is mandatory when billing is enabled. There is no
	# unsigned/unverified fallback: a missing secret or signature header is
	# rejected outright rather than parsed, closing the bypass in issue #216.
	if not webhook_secret:
		logger.error(
			"Stripe billing is enabled but STRIPE_WEBHOOK_SECRET is not configured; "
			"rejecting webhook instead of processing it unverified"
		)
		raise HTTPException(
			status_code=status.HTTP_400_BAD_REQUEST,
			detail="Webhook secret not configured",
		)
	if not sig_header:
		raise HTTPException(
			status_code=status.HTTP_400_BAD_REQUEST,
			detail="Missing webhook signature",
		)

	try:
		event = _stripe_module.Webhook.construct_event(  # type: ignore[union-attr]
			payload, sig_header, webhook_secret
		)
	except _stripe_module.error.SignatureVerificationError:  # type: ignore[union-attr]
		raise HTTPException(
			status_code=status.HTTP_400_BAD_REQUEST,
			detail="Invalid webhook signature",
		)

	event = _as_dict(event)
	event_type = event.get("type", "")
	data = event.get("data", {}).get("object", {})

	if event_type in ("customer.subscription.updated", "customer.subscription.created"):
		await _handle_subscription_updated(db, data, fetch_latest=True)
	elif event_type == "customer.subscription.deleted":
		await _handle_subscription_deleted(db, data)

	return {"status": "processed", "event_type": event_type}


def _latest_invoice_voided(subscription_obj: Dict[str, Any]) -> bool:
	"""True when the subscription's latest invoice was voided rather than paid.

	A read failure propagates, so the webhook fails and Stripe retries it.
	"""
	latest = subscription_obj.get("latest_invoice")
	if isinstance(latest, dict):
		return latest.get("status") == "void"
	if not isinstance(latest, str) or not latest:
		return False
	invoice = _as_dict(_stripe_module.Invoice.retrieve(latest))  # type: ignore[union-attr]
	return invoice.get("status") == "void"


# Invoices that pay for a billing period, as opposed to prorations and one-offs.
_PERIOD_BILLING_REASONS = ("subscription_create", "subscription_cycle")


def _period_paid(subscription_obj: Dict[str, Any]) -> bool:
	"""Whether a paid invoice covers the subscription's current billing period.

	Only the invoice that opens a period (on creation or renewal) counts, and
	only one made since the period began. Without a known period start this
	answers False. A read failure propagates.
	"""
	subscription_id = subscription_obj.get("id")
	items = (subscription_obj.get("items") or {}).get("data") or []
	item = items[0] if items else {}
	period_start = item.get("current_period_start") or subscription_obj.get("current_period_start")
	if not subscription_id or not period_start:
		return False
	reasons: tuple = _PERIOD_BILLING_REASONS
	anchor = subscription_obj.get("billing_cycle_anchor")
	started = subscription_obj.get("start_date") or subscription_obj.get("created")
	if (
		isinstance(anchor, (int, float))
		and isinstance(started, (int, float))
		and anchor >= period_start
		and anchor > started
	):
		# The billing cycle was reset during this period (in the Dashboard or
		# the API), after the subscription began: the update's invoice charged
		# for the new period. A first period's anchor is its start, not a reset.
		reasons = reasons + ("subscription_update",)
	return any(
		invoice.get("billing_reason") in reasons
		for invoice in _list_invoices(subscription_id, status="paid", created={"gte": int(period_start)})
	)


def _latest_subscription(subscription_obj: Dict[str, Any]) -> Dict[str, Any]:
	"""Stripe's current state of the subscription an event is about.

	Stripe does not guarantee delivery order, so an older event can arrive
	after a newer one (a Pro ``active`` after the downgrade to Creator). The
	event only says which subscription changed; what is applied is read fresh.
	A failure here propagates, so the webhook fails and Stripe retries it.
	"""
	subscription_id = subscription_obj.get("id")
	if not subscription_id:
		return subscription_obj
	return _as_dict(
		_stripe_module.Subscription.retrieve(subscription_id)  # type: ignore[union-attr]
	)


async def _bootstrap_webhook_tenant(db: AsyncSession, customer_id: Optional[str]) -> bool:
	"""Arm RLS tenant context for a Stripe webhook (no JWT -> no tenant context).

	Resolves stripe_customer_id -> tenant_id through the SECURITY DEFINER
	function from migration 014 (billing_subscriptions is FORCE-RLS'd, so a
	plain SELECT would see nothing), then ARMS app.tenant_id (survives any
	future mid-handler commit — one-shot SET LOCAL would silently drop the
	event after the first commit) so the existing ORM code operates on the
	right tenant's rows. Returns False when the customer matches no
	subscription.
	"""
	if not customer_id:
		return False
	result = await db.execute(
		text("SELECT billing_tenant_for_stripe_customer(:cid)"),
		{"cid": customer_id},
	)
	tenant_id = result.scalar_one_or_none()
	if tenant_id is None:
		return False
	arm_tenant_context(db, str(tenant_id))
	# Arming takes effect at the next transaction begin; set it for the
	# already-open transaction too.
	await set_tenant_context(db, str(tenant_id))
	return True


def _from_unix(value: Any) -> Optional[datetime]:
	if not value:
		return None
	return datetime.fromtimestamp(int(value), tz=timezone.utc).replace(tzinfo=None)


# Stripe statuses under which the subscribed plan is in force. "past_due"
# keeps it while Stripe retries the card; "incomplete" (first payment not yet
# made) grants nothing yet.
_PLAN_GRANTING_STATUSES = ("active", "trialing", "past_due")
# Paid up in Stripe; past_due still grants a plan but is owed money.
_PAID_STATUSES = ("active", "trialing")
# "paused" drops to Free too: a paused subscription is not being paid for, and
# resuming sends an active event whose Price restores the plan.
_PLAN_ENDING_STATUSES = ("canceled", "incomplete_expired", "unpaid", "paused")


def _stripe_subscription_has_ended(subscription_id: Optional[str]) -> bool:
	"""True when Stripe says this subscription has ended for good.

	Lets a replacement subscription be applied when its event arrives before
	the old one's deletion event. A live or unclear status (a missing one)
	keeps the old subscription in charge. A subscription Stripe has no record
	of can't bill, so it counts as ended. Any other read failure propagates,
	so the webhook fails and Stripe retries it, rather than the event being
	acknowledged and a paid replacement dropped for good.
	"""
	if not subscription_id:
		return False
	try:
		current = _as_dict(_stripe_module.Subscription.retrieve(subscription_id))  # type: ignore[union-attr]
	except _stripe_error_class() as exc:
		if getattr(exc, "code", None) == "resource_missing":
			logger.warning("Subscription %s is unknown to Stripe; treating it as ended", subscription_id)
			return True
		raise
	return isinstance(current, dict) and current.get("status") in _STRIPE_ENDED_STATUSES


def _is_other_subscription(sub: BillingSubscription, stripe_sub_id: Optional[str]) -> bool:
	"""True when the event is about a subscription other than the live one we track."""
	return (
		_has_live_stripe_subscription(sub)
		and stripe_sub_id is not None
		and sub.stripe_subscription_id != stripe_sub_id
	)


async def _handle_subscription_updated(
	db: AsyncSession, subscription_obj: Dict[str, Any], fetch_latest: bool = False
) -> None:
	"""Update local subscription from Stripe data, including which plan it is.

	With ``fetch_latest`` (webhooks), the event only names the subscription:
	its current state is read from Stripe after the local row is locked, so
	concurrent deliveries apply one after the other, each the latest state.
	"""
	customer_id = subscription_obj.get("customer")

	if not await _bootstrap_webhook_tenant(db, customer_id):
		return

	result = await db.execute(
		select(BillingSubscription)
		.where(BillingSubscription.stripe_customer_id == customer_id)
		.with_for_update()
		.execution_options(populate_existing=True)
	)
	sub = result.scalar_one_or_none()
	if sub is None:
		return
	if fetch_latest:
		subscription_obj = _latest_subscription(subscription_obj)
	stripe_sub_id = subscription_obj.get("id")
	stripe_status = subscription_obj.get("status", "active")
	if (
		sub.stripe_subscription_id == stripe_sub_id
		and sub.status == SubscriptionStatus.CANCELED
		and stripe_status not in _STRIPE_ENDED_STATUSES
	):
		# A Stripe subscription that has ended never resumes, so this is an
		# older event delivered late; applying it would restore the plan.
		logger.info(
			"Ignoring a late %s event for ended subscription %s", stripe_status, stripe_sub_id
		)
		return
	if _is_other_subscription(sub, stripe_sub_id) and not (
		stripe_status in _PLAN_GRANTING_STATUSES
		and _stripe_subscription_has_ended(sub.stripe_subscription_id)
	):
		if stripe_status in _PLAN_GRANTING_STATUSES:
			logger.error(
				"Customer %s has a second paid subscription %s while %s is live; "
				"it is not applied here. Refund or cancel it in Stripe.",
				customer_id,
				stripe_sub_id,
				sub.stripe_subscription_id,
			)
		return

	items = (subscription_obj.get("items") or {}).get("data") or []
	item = items[0] if items else {}
	price = item.get("price") or {}
	tier = tier_for_price_id(price.get("id"))

	if stripe_status in _PLAN_ENDING_STATUSES:
		sub.tier = SubscriptionTier.FREE
		sub.price_monthly = None
	elif stripe_status in _PLAN_GRANTING_STATUSES:
		if (
			tier is not None
			and _latest_invoice_voided(subscription_obj)
			and not _period_paid(subscription_obj)
		):
			# Voiding a past-due subscription's invoice can turn it active in
			# Stripe without any payment (ending an unpaid subscription voids
			# before it cancels, and the cancel can fail). Nothing paid for this
			# period, so no paid plan is in force, whatever the plan held here.
			logger.warning(
				"Stripe subscription %s is %s on a voided invoice with the period unpaid; "
				"not granting the %s plan",
				stripe_sub_id,
				stripe_status,
				tier,
			)
			sub.tier = SubscriptionTier.FREE
			sub.price_monthly = None
		elif tier is not None:
			sub.tier = tier
			amount = price.get("unit_amount")
			if amount is not None:
				sub.price_monthly = Decimal(amount) / 100
		elif price.get("id"):
			logger.warning(
				"Stripe subscription %s uses price %s, which no plan is configured for; "
				"leaving the plan unchanged",
				stripe_sub_id,
				price.get("id"),
			)

	# Since Stripe API 2025-03-31 the billing period is on the item.
	period_start = item.get("current_period_start") or subscription_obj.get("current_period_start")
	period_end = item.get("current_period_end") or subscription_obj.get("current_period_end")
	if period_start:
		sub.billing_cycle_start = _from_unix(period_start)
	if period_end:
		sub.billing_cycle_end = _from_unix(period_end)
		sub.renewal_date = _from_unix(period_end)
	if "cancel_at_period_end" in subscription_obj:
		sub.auto_renew = not subscription_obj["cancel_at_period_end"]

	sub.stripe_subscription_id = stripe_sub_id
	sub.status = _map_stripe_status(stripe_status)
	sub.updated_at = utcnow()
	await db.commit()


async def _handle_subscription_deleted(db: AsyncSession, subscription_obj: Dict[str, Any]) -> None:
	"""Mark subscription as canceled."""
	customer_id = subscription_obj.get("customer")

	if not await _bootstrap_webhook_tenant(db, customer_id):
		return

	# Locked and re-read, like the update handler, so a replacement applied
	# concurrently is seen here before this decides the deletion is ours.
	result = await db.execute(
		select(BillingSubscription)
		.where(BillingSubscription.stripe_customer_id == customer_id)
		.with_for_update()
		.execution_options(populate_existing=True)
	)
	sub = result.scalar_one_or_none()
	if sub is None:
		return
	if sub.stripe_subscription_id and sub.stripe_subscription_id != subscription_obj.get("id"):
		# Another of the customer's subscriptions ended; the plan rides on this one.
		logger.info(
			"Ignoring deletion of subscription %s; customer %s is on %s",
			subscription_obj.get("id"),
			customer_id,
			sub.stripe_subscription_id,
		)
		return

	sub.status = SubscriptionStatus.CANCELED
	sub.canceled_at = utcnow()
	sub.tier = SubscriptionTier.FREE
	sub.price_monthly = None
	sub.updated_at = utcnow()
	await db.commit()


def _map_stripe_status(stripe_status: str) -> str:
	"""Map Stripe subscription status to local status."""
	mapping = {
		"active": SubscriptionStatus.ACTIVE,
		"trialing": SubscriptionStatus.ACTIVE,
		"past_due": SubscriptionStatus.PAST_DUE,
		"incomplete": SubscriptionStatus.PAST_DUE,
		"unpaid": SubscriptionStatus.PAST_DUE,
		"canceled": SubscriptionStatus.CANCELED,
		"incomplete_expired": SubscriptionStatus.CANCELED,
		"paused": SubscriptionStatus.PAUSED,
	}
	return mapping.get(stripe_status, SubscriptionStatus.ACTIVE)
