"""
Unit tests for billing service, usage service, and pricing config.
These tests do not require a database connection.
"""

import time
import types
from typing import Any, Callable
from unittest.mock import MagicMock, call
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.database import arm_tenant_context
from tests.unit.conftest import _register_user


# ---------------------------------------------------------------------------
# Pricing config tests
# ---------------------------------------------------------------------------


class TestPricingConfig:
	def test_free_tier_episodes_limit(self):
		from src.utils.pricing import get_tier_limit
		assert get_tier_limit("free", "episodes_per_month") == 10

	def test_pro_tier_episodes_limit(self):
		from src.utils.pricing import get_tier_limit
		assert get_tier_limit("pro", "episodes_per_month") == 300

	def test_minutes_per_tier(self):
		from src.utils.pricing import PRICING_TIERS, get_tier_limit
		assert get_tier_limit("free", "minutes_per_month") == 20
		assert get_tier_limit("creator", "minutes_per_month") == 200
		assert get_tier_limit("pro", "minutes_per_month") == 500
		assert get_tier_limit("enterprise", "minutes_per_month") is None
		assert PRICING_TIERS["creator"]["price_monthly"] == 25
		assert PRICING_TIERS["pro"]["price_monthly"] == 49

	def test_enterprise_tier_episodes_unlimited(self):
		from src.utils.pricing import get_tier_limit, is_unlimited
		assert get_tier_limit("enterprise", "episodes_per_month") is None
		assert is_unlimited("enterprise", "episodes_per_month") is True

	def test_free_tier_storage_limit(self):
		from src.utils.pricing import get_tier_limit
		assert get_tier_limit("free", "storage_gb") == 1

	def test_pro_tier_storage_limit(self):
		from src.utils.pricing import get_tier_limit
		assert get_tier_limit("pro", "storage_gb") == 50

	def test_unknown_tier_defaults_to_free(self):
		from src.utils.pricing import get_tier_features
		features = get_tier_features("unknown_tier")
		free_features = get_tier_features("free")
		assert features == free_features

	def test_get_tier_features_returns_dict(self):
		from src.utils.pricing import get_tier_features
		features = get_tier_features("pro")
		assert isinstance(features, dict)
		assert "episodes_per_month" in features
		assert "storage_gb" in features

	def test_is_unlimited_free_tier(self):
		from src.utils.pricing import is_unlimited
		assert is_unlimited("free", "episodes_per_month") is False
		assert is_unlimited("free", "storage_gb") is False

	def test_overage_pricing_defined(self):
		from src.utils.pricing import OVERAGE_PRICING
		# Minutes are a hard cap, so storage is the only metered overage.
		assert "cost_per_episode_over_limit" not in OVERAGE_PRICING
		assert OVERAGE_PRICING["cost_per_gb_per_month"] == 0.50


class TestMinutePricing:
	def test_free_tier_has_standard_voices_only(self):
		from src.utils.pricing import is_tts_provider_allowed
		for provider in ("openai", "edge"):
			assert is_tts_provider_allowed("free", provider)
		assert not is_tts_provider_allowed("free", "elevenlabs")
		# "google" was never an engine provider (the old list's mismatch).
		assert not is_tts_provider_allowed("free", "google")

	def test_paid_tiers_include_elevenlabs(self):
		from src.utils.pricing import is_tts_provider_allowed
		for tier in ("creator", "pro", "enterprise"):
			assert is_tts_provider_allowed(tier, "elevenlabs")

	def test_unknown_tier_gets_free_voices(self):
		from src.utils.pricing import is_tts_provider_allowed
		assert not is_tts_provider_allowed("mystery", "elevenlabs")

	def test_estimate_from_word_count(self):
		from src.utils.pricing import estimated_billable_minutes
		# 2000 words at 150 wpm = 13.3 → 14 minutes; ElevenLabs counts 4x.
		assert estimated_billable_minutes(2000, "openai") == 14
		assert estimated_billable_minutes(2000, "elevenlabs") == 56
		assert estimated_billable_minutes(None, "edge") == 14  # engine default
		assert estimated_billable_minutes(100, "edge") == 1

	def test_estimate_follows_the_voice_speed(self):
		from src.utils.pricing import estimated_billable_minutes
		# The slowest allowed voice says 2000 words in 4x the time.
		assert estimated_billable_minutes(2000, "openai", 0.25) == 54
		assert estimated_billable_minutes(2000, "openai", 2.0) == 7
		# Out-of-range or unreadable speeds fall back to the nearest bound / 1.0.
		assert estimated_billable_minutes(2000, "openai", 0.01) == 54
		assert estimated_billable_minutes(2000, "openai", "fast") == 14
		assert estimated_billable_minutes(2000, "openai", "NaN") == 14
		assert estimated_billable_minutes(2000, "openai", float("inf")) == 14

	def test_billing_from_duration(self):
		from src.utils.pricing import billable_minutes_for_duration
		assert billable_minutes_for_duration(60.0, "openai") == 1
		assert billable_minutes_for_duration(61.0, "openai") == 2
		assert billable_minutes_for_duration(800.0, "elevenlabs") == 56
		# A zero-length file still counts as one started minute.
		assert billable_minutes_for_duration(0.0, "edge") == 1


# ---------------------------------------------------------------------------
# Current period dates
# ---------------------------------------------------------------------------


class TestCurrentPeriodDates:
	def test_period_start_is_first_of_month(self):
		from src.services.usage_service import _current_period_dates
		start, end = _current_period_dates()
		assert start.day == 1

	def test_period_end_is_first_of_next_month(self):
		from src.services.usage_service import _current_period_dates
		start, end = _current_period_dates()
		assert end.day == 1
		assert end > start

	def test_period_start_end_adjacent_months(self):
		from src.services.usage_service import _current_period_dates
		start, end = _current_period_dates()
		# end should be exactly one month after start
		if start.month == 12:
			assert end.month == 1
			assert end.year == start.year + 1
		else:
			assert end.month == start.month + 1
			assert end.year == start.year


# ---------------------------------------------------------------------------
# Stripe enabled check
# ---------------------------------------------------------------------------


class TestStripeEnabled:
	def test_stripe_disabled_without_key(self, monkeypatch):
		"""When no STRIPE_SECRET_KEY is set, _stripe_enabled should be False."""
		import src.services.billing_service as bs
		monkeypatch.setattr(bs, "_get_stripe_key", lambda: None)
		assert bs._stripe_enabled() is False

	def test_stripe_disabled_when_stripe_not_installed(self, monkeypatch):
		"""When stripe module is unavailable, _stripe_enabled should be False."""
		import src.services.billing_service as bs
		monkeypatch.setattr(bs, "_STRIPE_AVAILABLE", False)
		monkeypatch.setattr(bs, "_get_stripe_key", lambda: "fake-stripe-key")
		assert bs._stripe_enabled() is False


# ---------------------------------------------------------------------------
# Stripe status mapping
# ---------------------------------------------------------------------------


class TestStripeStatusMapping:
	def test_active_status(self):
		from src.services.billing_service import _map_stripe_status
		from src.models.billing_subscription import SubscriptionStatus
		assert _map_stripe_status("active") == SubscriptionStatus.ACTIVE

	def test_past_due_status(self):
		from src.services.billing_service import _map_stripe_status
		from src.models.billing_subscription import SubscriptionStatus
		assert _map_stripe_status("past_due") == SubscriptionStatus.PAST_DUE

	def test_canceled_status(self):
		from src.services.billing_service import _map_stripe_status
		from src.models.billing_subscription import SubscriptionStatus
		assert _map_stripe_status("canceled") == SubscriptionStatus.CANCELED

	def test_unknown_status_defaults_to_active(self):
		from src.services.billing_service import _map_stripe_status
		from src.models.billing_subscription import SubscriptionStatus
		assert _map_stripe_status("some_unknown_status") == SubscriptionStatus.ACTIVE


# ---------------------------------------------------------------------------
# Billing schemas validation
# ---------------------------------------------------------------------------


class TestBillingSchemas:
	def test_checkout_request_valid_pro(self):
		from src.schemas.billing import CheckoutRequest
		req = CheckoutRequest(tier="pro")
		assert req.tier == "pro"

	def test_checkout_request_valid_enterprise(self):
		from src.schemas.billing import CheckoutRequest
		req = CheckoutRequest(tier="enterprise")
		assert req.tier == "enterprise"

	def test_checkout_request_invalid_tier(self):
		from pydantic import ValidationError
		from src.schemas.billing import CheckoutRequest
		with pytest.raises(ValidationError):
			CheckoutRequest(tier="free")

	def test_checkout_request_unknown_tier(self):
		from pydantic import ValidationError
		from src.schemas.billing import CheckoutRequest
		with pytest.raises(ValidationError):
			CheckoutRequest(tier="gold")

	def test_subscription_update_cancel_action(self):
		from src.schemas.billing import SubscriptionUpdateRequest
		req = SubscriptionUpdateRequest(action="cancel")
		assert req.action == "cancel"
		assert req.at_period_end is True  # default

	def test_subscription_update_upgrade_action(self):
		from src.schemas.billing import SubscriptionUpdateRequest
		req = SubscriptionUpdateRequest(action="upgrade", tier="pro")
		assert req.action == "upgrade"
		assert req.tier == "pro"

	def test_subscription_update_invalid_action(self):
		from pydantic import ValidationError
		from src.schemas.billing import SubscriptionUpdateRequest
		with pytest.raises(ValidationError):
			SubscriptionUpdateRequest(action="invalid_action")


# ---------------------------------------------------------------------------
# Webhook signature enforcement (issue #216)
# ---------------------------------------------------------------------------


def _enable_stripe(
	monkeypatch: pytest.MonkeyPatch, construct_event: Callable[..., object]
) -> "tuple[Any, type[Exception]]":
	"""Enable Stripe in billing_service with a fake stripe module.

	Returns (module, SignatureVerificationError) so callers can raise the same
	error class the verifier catches.
	"""
	import src.services.billing_service as bs

	class _SigError(Exception):
		pass

	def _retrieve(subscription_id):
		# Stripe's current state: by default, what the event itself says.
		event = bs._as_dict(getattr(construct_event, "return_value", None)) or {}
		return (event.get("data") or {}).get("object") or {}

	fake = types.SimpleNamespace()
	fake.Webhook = types.SimpleNamespace(construct_event=construct_event)
	fake.error = types.SimpleNamespace(SignatureVerificationError=_SigError)
	fake.Subscription = types.SimpleNamespace(retrieve=MagicMock(side_effect=_retrieve))
	monkeypatch.setattr(bs, "_STRIPE_AVAILABLE", True)
	monkeypatch.setattr(bs, "_stripe_module", fake)
	monkeypatch.setattr(bs, "_get_stripe_key", lambda: "fake-stripe-key")
	return bs, _SigError


class TestProcessWebhookSignature:
	"""When Stripe is enabled, unsigned/unverified payloads must be rejected."""

	@pytest.mark.asyncio
	async def test_missing_signature_header_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
		"""Enabled + secret configured + no Stripe-Signature header -> 400."""
		bs, _ = _enable_stripe(monkeypatch, MagicMock())
		with pytest.raises(HTTPException) as exc:
			await bs.process_webhook(MagicMock(), b"{}", None, "whsec_test")
		assert exc.value.status_code == 400

	@pytest.mark.asyncio
	async def test_missing_secret_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
		"""Enabled but no webhook secret configured -> 400; never parse unsigned."""
		bs, _ = _enable_stripe(monkeypatch, MagicMock())
		with pytest.raises(HTTPException) as exc:
			await bs.process_webhook(MagicMock(), b"{}", "sig", None)
		assert exc.value.status_code == 400

	@pytest.mark.asyncio
	async def test_invalid_signature_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
		"""Configured secret + invalid signature -> 400."""
		bs, SigError = _enable_stripe(monkeypatch, MagicMock())
		bs._stripe_module.Webhook.construct_event = MagicMock(
			side_effect=SigError("bad signature")
		)
		with pytest.raises(HTTPException) as exc:
			await bs.process_webhook(MagicMock(), b"{}", "sig", "whsec_test")
		assert exc.value.status_code == 400

	@pytest.mark.asyncio
	async def test_valid_signature_processed(self, monkeypatch: pytest.MonkeyPatch) -> None:
		"""Configured secret + valid signature -> event processed (verified path)."""
		event = {"type": "invoice.paid", "data": {"object": {}}}
		construct_event = MagicMock(return_value=event)
		bs, _ = _enable_stripe(monkeypatch, construct_event)
		result = await bs.process_webhook(MagicMock(), b"{}", "sig", "whsec_test")
		assert result["status"] == "processed"
		assert result["event_type"] == "invoice.paid"
		# The verified path was taken: signature was actually checked.
		construct_event.assert_called_once_with(b"{}", "sig", "whsec_test")

	@pytest.mark.asyncio
	async def test_disabled_stripe_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
		"""Stripe disabled -> ignored, no parsing (existing behavior preserved)."""
		import src.services.billing_service as bs
		monkeypatch.setattr(bs, "_get_stripe_key", lambda: None)
		result = await bs.process_webhook(MagicMock(), b"{}", None, None)
		assert result["status"] == "ignored"


class TestStripeSettings:
	"""Issue #216 AC1: secret + webhook secret must be real Settings fields."""

	def test_settings_expose_stripe_fields(self) -> None:
		from src.config import settings
		assert hasattr(settings, "STRIPE_SECRET_KEY")
		assert hasattr(settings, "STRIPE_WEBHOOK_SECRET")


# ---------------------------------------------------------------------------
# _get_stripe_key (real body, not monkeypatched)
# ---------------------------------------------------------------------------


class TestGetStripeKeyReal:
	def test_returns_none_when_unconfigured(self, monkeypatch: pytest.MonkeyPatch) -> None:
		from src.config import settings
		from src.services.billing_service import _get_stripe_key
		monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", None, raising=False)
		assert _get_stripe_key() is None

	def test_returns_configured_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
		from src.config import settings
		from src.services.billing_service import _get_stripe_key
		monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "fake-stripe-key", raising=False)
		assert _get_stripe_key() == "fake-stripe-key"


# ---------------------------------------------------------------------------
# get_subscription (plain lookup, not the get-or-create variant)
# ---------------------------------------------------------------------------


class TestGetSubscriptionPlain:
	@pytest.mark.asyncio
	async def test_returns_none_when_absent(self, test_db) -> None:
		from uuid import uuid4
		from src.services.billing_service import get_subscription
		assert await get_subscription(test_db, uuid4()) is None

	@pytest.mark.asyncio
	async def test_returns_existing_subscription(self, test_db, client) -> None:
		from src.services.billing_service import get_or_create_subscription, get_subscription
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		created = await get_or_create_subscription(test_db, user_id, tenant_id)
		fetched = await get_subscription(test_db, user_id)
		assert fetched is not None
		assert fetched.id == created.id


# ---------------------------------------------------------------------------
# create_checkout_session — invalid tier and real-Stripe branches
# ---------------------------------------------------------------------------


class TestCreateCheckoutInvalidTier:
	@pytest.mark.asyncio
	async def test_invalid_tier_raises_400(self, test_db) -> None:
		from uuid import uuid4
		from src.services.billing_service import create_checkout_session
		with pytest.raises(HTTPException) as exc:
			await create_checkout_session(test_db, uuid4(), uuid4(), "invalid_tier")
		assert exc.value.status_code == 400


def _catalog_price(price_id: str) -> dict:
	"""A Stripe Price that bills what the catalog advertises for the test price ids."""
	from src.utils.pricing import PRICING_TIERS

	tier = {"price_creator_test": "creator", "price_pro_test": "pro"}.get(price_id, "pro")
	return {
		"id": price_id,
		"active": True,
		"unit_amount": int(PRICING_TIERS[tier]["price_monthly"] * 100),
		"currency": "usd",
		"recurring": {"interval": "month", "interval_count": 1},
	}


def _enable_fake_stripe_sdk(monkeypatch: pytest.MonkeyPatch):
	"""Enable billing_service's real-Stripe code path with a fake stripe SDK.

	The real `stripe` package isn't installed in this environment, so the
	Customer/Session creation calls are faked to exercise create_checkout_session's
	Stripe-enabled branch (lines otherwise unreachable in mock mode).
	"""
	import src.services.billing_service as bs
	from src.config import settings

	class FakeStripeError(Exception):
		pass

	fake_customer = types.SimpleNamespace(id="cus_fake123")
	fake_session = types.SimpleNamespace(url="https://checkout.stripe.com/session/test")
	fake = types.SimpleNamespace(
		api_key=None,
		error=types.SimpleNamespace(StripeError=FakeStripeError),
		Customer=types.SimpleNamespace(create=MagicMock(return_value=fake_customer)),
		checkout=types.SimpleNamespace(
			Session=types.SimpleNamespace(
				create=MagicMock(return_value=fake_session),
				list=MagicMock(return_value={"data": []}),
				expire=MagicMock(),
				retrieve=MagicMock(return_value={"status": "complete"}),
			)
		),
		Subscription=types.SimpleNamespace(
			modify=MagicMock(),
			cancel=MagicMock(),
			retrieve=MagicMock(return_value={"items": {"data": [{"id": "si_1"}]}}),
			list=MagicMock(return_value={"data": []}),
		),
		Price=types.SimpleNamespace(retrieve=MagicMock(side_effect=_catalog_price)),
		Invoice=types.SimpleNamespace(
			list=MagicMock(return_value={"data": []}),
			void_invoice=MagicMock(),
			retrieve=MagicMock(return_value={"status": "void"}),
			modify=MagicMock(),
		),
	)
	monkeypatch.setattr(bs, "_STRIPE_AVAILABLE", True)
	monkeypatch.setattr(bs, "_stripe_module", fake)
	monkeypatch.setattr(bs, "_get_stripe_key", lambda: "fake-stripe-key")
	monkeypatch.setattr(bs, "_CONFIRMED_PRICE_IDS", set())
	monkeypatch.setattr(settings, "STRIPE_PRICE_CREATOR_MONTHLY", "price_creator_test", raising=False)
	monkeypatch.setattr(settings, "STRIPE_PRICE_PRO_MONTHLY", "price_pro_test", raising=False)
	monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_test", raising=False)
	return bs


class TestCreateCheckoutStripeEnabled:
	@pytest.mark.asyncio
	async def test_creates_stripe_session_for_new_customer(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))

		result = await bs.create_checkout_session(test_db, user_id, tenant_id, "pro")

		assert result["checkout_url"] == "https://checkout.stripe.com/session/test"
		sub = await bs.get_subscription(test_db, user_id)
		assert sub.stripe_customer_id == "cus_fake123"

	@pytest.mark.asyncio
	async def test_reuses_existing_stripe_customer(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		sub = await bs.get_or_create_subscription(test_db, user_id, tenant_id)
		sub.stripe_customer_id = "cus_existing"
		await test_db.commit()

		result = await bs.create_checkout_session(test_db, user_id, tenant_id, "pro")

		assert result["checkout_url"] == "https://checkout.stripe.com/session/test"
		await test_db.refresh(sub)
		assert sub.stripe_customer_id == "cus_existing"

	@pytest.mark.asyncio
	async def test_enterprise_requires_custom_pricing(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		with pytest.raises(HTTPException) as exc:
			await bs.create_checkout_session(test_db, user_id, tenant_id, "enterprise")
		assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# update_subscription_tier — unknown tier branch
# ---------------------------------------------------------------------------


class TestUpdateSubscriptionTierUnknown:
	@pytest.mark.asyncio
	async def test_unknown_tier_raises_400(self, test_db) -> None:
		from uuid import uuid4
		from src.services.billing_service import update_subscription_tier
		with pytest.raises(HTTPException) as exc:
			await update_subscription_tier(test_db, uuid4(), uuid4(), "bogus_tier")
		assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# _handle_subscription_updated / _handle_subscription_deleted (direct calls)
# ---------------------------------------------------------------------------


class TestHandleSubscriptionUpdatedDirect:
	@pytest.mark.asyncio
	async def test_updates_matching_subscription(self, test_db, client) -> None:
		from src.models.billing_subscription import SubscriptionStatus
		from src.services.billing_service import (
			_handle_subscription_updated,
			get_or_create_subscription,
		)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		sub = await get_or_create_subscription(test_db, user_id, tenant_id)
		sub.stripe_customer_id = "cus_matched"
		await test_db.commit()

		await _handle_subscription_updated(
			test_db, {"id": "sub_123", "customer": "cus_matched", "status": "past_due"}
		)

		await test_db.refresh(sub)
		assert sub.stripe_subscription_id == "sub_123"
		assert sub.status == SubscriptionStatus.PAST_DUE

	@pytest.mark.asyncio
	async def test_no_matching_subscription_is_a_noop(self, test_db, client) -> None:
		from src.models.billing_subscription import SubscriptionStatus
		from src.services.billing_service import (
			_handle_subscription_updated,
			get_or_create_subscription,
		)
		# Seed an existing subscription in a state distinct from what a match
		# would produce, so a false match would be visible below.
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		sub = await get_or_create_subscription(test_db, user_id, tenant_id)
		sub.stripe_customer_id = "cus_unrelated"
		sub.status = SubscriptionStatus.PAST_DUE
		sub.stripe_subscription_id = "sub_preexisting"
		await test_db.commit()

		# Should return quietly; no subscription has this customer id.
		await _handle_subscription_updated(
			test_db, {"id": "sub_x", "customer": "cus_does_not_exist", "status": "active"}
		)

		await test_db.refresh(sub)
		assert sub.status == SubscriptionStatus.PAST_DUE
		assert sub.stripe_subscription_id == "sub_preexisting"


class TestHandleSubscriptionDeletedDirect:
	@pytest.mark.asyncio
	async def test_cancels_and_downgrades_matching_subscription(self, test_db, client) -> None:
		from src.models.billing_subscription import SubscriptionStatus, SubscriptionTier
		from src.services.billing_service import (
			_handle_subscription_deleted,
			get_or_create_subscription,
			update_subscription_tier,
		)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		sub = await get_or_create_subscription(test_db, user_id, tenant_id)
		await update_subscription_tier(test_db, user_id, tenant_id, "pro")
		sub.stripe_customer_id = "cus_deleted"
		await test_db.commit()

		await _handle_subscription_deleted(test_db, {"customer": "cus_deleted"})

		await test_db.refresh(sub)
		assert sub.status == SubscriptionStatus.CANCELED
		assert sub.tier == SubscriptionTier.FREE
		assert sub.canceled_at is not None

	@pytest.mark.asyncio
	async def test_no_matching_subscription_is_a_noop(self, test_db, client) -> None:
		from src.models.billing_subscription import SubscriptionStatus, SubscriptionTier
		from src.services.billing_service import (
			_handle_subscription_deleted,
			get_or_create_subscription,
			update_subscription_tier,
		)
		# Seed an existing paid subscription; a false match here would cancel
		# and downgrade it, which the assertions below would catch.
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		sub = await get_or_create_subscription(test_db, user_id, tenant_id)
		await update_subscription_tier(test_db, user_id, tenant_id, "pro")
		sub.stripe_customer_id = "cus_unrelated_2"
		await test_db.commit()

		await _handle_subscription_deleted(test_db, {"customer": "cus_does_not_exist_either"})

		await test_db.refresh(sub)
		assert sub.tier == SubscriptionTier.PRO
		assert sub.status == SubscriptionStatus.ACTIVE
		assert sub.canceled_at is None


# ---------------------------------------------------------------------------
# process_webhook — full dispatch to the subscription handlers (real db)
# ---------------------------------------------------------------------------


class TestProcessWebhookDispatchesToHandlers:
	@pytest.mark.asyncio
	async def test_subscription_updated_event_updates_db(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		construct_event = MagicMock(return_value={
			"type": "customer.subscription.updated",
			"data": {"object": {"id": "sub_new", "customer": "cus_dispatch", "status": "active"}},
		})
		bs, _ = _enable_stripe(monkeypatch, construct_event)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		sub = await bs.get_or_create_subscription(test_db, user_id, tenant_id)
		sub.stripe_customer_id = "cus_dispatch"
		await test_db.commit()

		result = await bs.process_webhook(test_db, b"{}", "sig", "whsec_test")

		assert result["event_type"] == "customer.subscription.updated"
		await test_db.refresh(sub)
		assert sub.stripe_subscription_id == "sub_new"

	@pytest.mark.asyncio
	async def test_subscription_deleted_event_updates_db(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		from src.models.billing_subscription import SubscriptionStatus
		construct_event = MagicMock(return_value={
			"type": "customer.subscription.deleted",
			"data": {"object": {"customer": "cus_dispatch2"}},
		})
		bs, _ = _enable_stripe(monkeypatch, construct_event)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		sub = await bs.get_or_create_subscription(test_db, user_id, tenant_id)
		sub.stripe_customer_id = "cus_dispatch2"
		await test_db.commit()

		result = await bs.process_webhook(test_db, b"{}", "sig", "whsec_test")

		assert result["event_type"] == "customer.subscription.deleted"
		await test_db.refresh(sub)
		assert sub.status == SubscriptionStatus.CANCELED


# ---------------------------------------------------------------------------
# Stripe prices: checkout charges the configured Price, webhooks map it back
# ---------------------------------------------------------------------------


async def _paid_user(test_db, client, bs, customer="cus_paid", subscription="sub_paid", tier="pro"):
	user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
	tenant_id = uuid4()
	arm_tenant_context(test_db, str(tenant_id))
	sub = await bs.get_or_create_subscription(test_db, user_id, tenant_id)
	if tier:
		await bs.update_subscription_tier(test_db, user_id, tenant_id, tier)
	sub.stripe_customer_id = customer
	sub.stripe_subscription_id = subscription
	await test_db.commit()
	return user_id, tenant_id, sub


class TestPriceMatchesCatalog:
	def test_a_price_that_bills_the_advertised_amount_is_used_and_remembered(
		self, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		assert bs._require_price_id("creator") == "price_creator_test"
		assert bs._require_price_id("creator") == "price_creator_test"
		bs._stripe_module.Price.retrieve.assert_called_once_with("price_creator_test")

	@pytest.mark.parametrize(
		"change",
		[
			{"unit_amount": 3000},
			{"currency": "eur"},
			{"recurring": {"interval": "year", "interval_count": 1}},
			{"recurring": {"interval": "month", "interval_count": 1, "usage_type": "metered"}},
			{"billing_scheme": "tiered"},
			{"transform_quantity": {"divide_by": 2, "round": "down"}},
			{"active": False},
		],
	)
	def test_a_price_that_bills_something_else_is_refused(self, monkeypatch: pytest.MonkeyPatch, change) -> None:
		# The pages say $25/month; a Price for another amount or interval must not be charged.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Price.retrieve.side_effect = lambda price_id: {**_catalog_price(price_id), **change}

		with pytest.raises(HTTPException) as exc:
			bs._require_price_id("creator")

		assert exc.value.status_code == 503

	def test_the_key_is_set_before_the_price_is_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
		# Checkout checks the Price before setting the key for its own calls; on
		# a fresh worker the SDK global is still empty.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.api_key = None
		seen: list[object] = []

		def retrieve(price_id: str) -> dict:
			seen.append(bs._stripe_module.api_key)
			return _catalog_price(price_id)

		bs._stripe_module.Price.retrieve.side_effect = retrieve

		bs._require_price_id("pro")

		assert seen == [bs._get_stripe_key()]
		assert seen[0]

	def test_a_match_for_one_plan_does_not_vouch_for_another(
		self, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# Both plans misconfigured to the $49 Pro Price: Pro passes, Creator ($25) must not.
		from src.config import settings
		bs = _enable_fake_stripe_sdk(monkeypatch)
		monkeypatch.setattr(settings, "STRIPE_PRICE_CREATOR_MONTHLY", "price_pro_test", raising=False)

		assert bs._require_price_id("pro") == "price_pro_test"
		with pytest.raises(HTTPException) as exc:
			bs._require_price_id("creator")

		assert exc.value.status_code == 503

	def test_a_stripe_error_reading_the_price_is_retryable(self, monkeypatch: pytest.MonkeyPatch) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Price.retrieve.side_effect = bs._stripe_module.error.StripeError("timeout")

		with pytest.raises(HTTPException) as exc:
			bs._require_price_id("pro")

		assert exc.value.status_code == 503


class TestPriceMapping:
	def test_price_and_tier_round_trip(self, monkeypatch: pytest.MonkeyPatch) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		assert bs.price_id_for_tier("creator") == "price_creator_test"
		assert bs.price_id_for_tier("pro") == "price_pro_test"
		assert bs.price_id_for_tier("enterprise") is None
		assert bs.tier_for_price_id("price_pro_test") == "pro"
		assert bs.tier_for_price_id("price_creator_test") == "creator"
		assert bs.tier_for_price_id("price_old_29") is None
		assert bs.tier_for_price_id(None) is None

	def test_unset_price_maps_to_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
		import src.services.billing_service as bs
		from src.config import settings
		monkeypatch.setattr(settings, "STRIPE_PRICE_CREATOR_MONTHLY", None, raising=False)
		assert bs.price_id_for_tier("creator") is None
		assert bs.tier_for_price_id("") is None


class TestCheckoutUsesStripePrice:
	@pytest.mark.asyncio
	async def test_charges_the_configured_price_with_the_users_email(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))

		await bs.create_checkout_session(test_db, user_id, tenant_id, "creator", email="a@example.com")

		bs._stripe_module.Customer.create.assert_called_once()
		customer_kwargs = bs._stripe_module.Customer.create.call_args.kwargs
		assert customer_kwargs["email"] == "a@example.com"
		# A retried or concurrent first checkout gets the same Stripe customer.
		assert customer_kwargs["idempotency_key"] == f"customer-for-user-{user_id}"
		kwargs = bs._stripe_module.checkout.Session.create.call_args.kwargs
		assert kwargs["line_items"] == [{"price": "price_creator_test", "quantity": 1}]
		assert kwargs["subscription_data"]["metadata"]["tier"] == "creator"
		assert kwargs["client_reference_id"] == str(user_id)
		assert kwargs["success_url"].startswith("http")
		assert "price_data" not in str(kwargs)

	@pytest.mark.asyncio
	async def test_unconfigured_price_is_503(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		from src.config import settings
		bs = _enable_fake_stripe_sdk(monkeypatch)
		monkeypatch.setattr(settings, "STRIPE_PRICE_CREATOR_MONTHLY", None, raising=False)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		with pytest.raises(HTTPException) as exc:
			await bs.create_checkout_session(test_db, user_id, tenant_id, "creator")
		assert exc.value.status_code == 503
		bs._stripe_module.checkout.Session.create.assert_not_called()

	@pytest.mark.asyncio
	async def test_second_checkout_with_a_live_subscription_is_409(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_twice", "sub_twice")
		with pytest.raises(HTTPException) as exc:
			await bs.create_checkout_session(test_db, user_id, tenant_id, "creator")
		assert exc.value.status_code == 409

	@pytest.mark.asyncio
	async def test_return_url_must_be_our_site(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		from src.config import settings
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		with pytest.raises(HTTPException) as exc:
			await bs.create_checkout_session(test_db, user_id, tenant_id, "pro", "https://evil.example/x")
		assert exc.value.status_code == 400

		with pytest.raises(HTTPException) as exc:
			await bs.create_checkout_session(test_db, user_id, tenant_id, "pro", "http://[::1")
		assert exc.value.status_code == 400

		ok = settings.FRONTEND_URL.rstrip("/") + "/done"
		await bs.create_checkout_session(test_db, user_id, tenant_id, "pro", ok)
		assert bs._stripe_module.checkout.Session.create.call_args.kwargs["success_url"] == ok


	@pytest.mark.asyncio
	async def test_open_checkout_sessions_are_expired_first(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""Two open sessions could both be paid before the first webhook lands,
		starting two subscriptions; only the newest stays payable."""
		bs = _enable_fake_stripe_sdk(monkeypatch)
		sessions = bs._stripe_module.checkout.Session
		sessions.list.return_value = {"data": [{"id": "cs_old_1"}, {"id": "cs_old_2"}]}
		order = MagicMock()
		order.attach_mock(sessions.expire, "expire")
		order.attach_mock(sessions.create, "create")
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))

		await bs.create_checkout_session(test_db, user_id, tenant_id, "pro")

		sessions.list.assert_called_once_with(customer="cus_fake123", status="open", limit=100)
		assert [c[0] for c in order.mock_calls] == ["expire", "expire", "create"]
		assert [c.args for c in sessions.expire.call_args_list] == [("cs_old_1",), ("cs_old_2",)]


	@pytest.mark.asyncio
	async def test_a_subscription_stripe_has_but_we_have_not_seen_is_409(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""A checkout just completed exists in Stripe before its webhook
		updates our record; a second checkout then must not start."""
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Subscription.list.return_value = {
			"data": [{"id": "sub_old", "status": "canceled"}, {"id": "sub_new", "status": "active"}]
		}
		_, _, sub = await _paid_user(test_db, client, bs, "cus_lag", None, tier=None)
		user_id, tenant_id = sub.user_id, sub.tenant_id

		with pytest.raises(HTTPException) as exc:
			await bs.create_checkout_session(test_db, user_id, tenant_id, "pro")

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.list.assert_called_once_with(
			customer="cus_lag", status="all", limit=100
		)
		bs._stripe_module.checkout.Session.create.assert_not_called()


class TestChangeSubscriptionTier:
	@pytest.mark.asyncio
	async def test_without_stripe_dev_sets_the_plan(self, test_db, client) -> None:
		import src.services.billing_service as bs
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator")
		assert sub.tier == "creator"

	@pytest.mark.asyncio
	async def test_without_stripe_production_refuses(
		self, test_db, monkeypatch: pytest.MonkeyPatch
	) -> None:
		import src.services.billing_service as bs
		from src.config import settings
		monkeypatch.setattr(settings, "ENVIRONMENT", "production")
		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, uuid4(), uuid4(), "pro")
		assert exc.value.status_code == 503

	@pytest.mark.asyncio
	async def test_unknown_tier_is_400(self, test_db) -> None:
		import src.services.billing_service as bs
		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, uuid4(), uuid4(), "gold")
		assert exc.value.status_code == 400

	@pytest.mark.asyncio
	async def test_with_stripe_a_free_user_must_check_out(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro")
		assert exc.value.status_code == 409
		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "free")
		assert sub.tier == "free"
		bs._stripe_module.Subscription.modify.assert_not_called()

	@pytest.mark.asyncio
	async def test_with_stripe_enterprise_is_sales_only(
		self, test_db, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, uuid4(), uuid4(), "enterprise")
		assert exc.value.status_code == 400

	@pytest.mark.asyncio
	async def test_with_stripe_an_upgrade_is_charged_before_it_is_granted(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_swap", "sub_swap", "creator")

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro")

		bs._stripe_module.Subscription.modify.assert_called_once()
		args, kwargs = bs._stripe_module.Subscription.modify.call_args
		assert args == ("sub_swap",)
		assert kwargs["items"] == [{"id": "si_1", "price": "price_pro_test"}]
		# Invoice the difference now; Stripe leaves the subscription unchanged
		# if that payment fails.
		assert kwargs["proration_behavior"] == "always_invoice"
		assert kwargs["payment_behavior"] == "error_if_incomplete"
		assert sub.tier == "pro"

	@pytest.mark.asyncio
	async def test_with_stripe_a_declined_upgrade_is_402_and_keeps_the_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, sub = await _paid_user(test_db, client, bs, "cus_decl", "sub_decl", "creator")
		bs._stripe_module.Subscription.modify.side_effect = bs._stripe_module.error.StripeError("card_declined")

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro")

		assert exc.value.status_code == 402
		await test_db.refresh(sub)
		assert sub.tier == "creator"

	@pytest.mark.asyncio
	async def test_with_stripe_a_downgrade_credits_the_next_invoice(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_dg", "sub_dg", "pro")

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator")

		kwargs = bs._stripe_module.Subscription.modify.call_args.kwargs
		assert kwargs["proration_behavior"] == "create_prorations"
		assert "payment_behavior" not in kwargs
		assert sub.tier == "creator"

	@pytest.mark.asyncio
	async def test_with_stripe_a_past_due_downgrade_is_refused_without_credit(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""Billing gap (Dec 2026): a downgrade's proration credit would pay back
		time the customer never paid for."""
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, sub = await _paid_user(test_db, client, bs, "cus_pd", "sub_pd", "pro")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"id": "sub_pd", "status": "past_due", "items": {"data": [{"id": "si_1"}]},
		}

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator")

		assert exc.value.status_code == 402
		assert "unpaid invoice" in exc.value.detail
		bs._stripe_module.Subscription.modify.assert_not_called()
		await test_db.refresh(sub)
		assert sub.tier == "pro"

	@pytest.mark.asyncio
	@pytest.mark.parametrize("owed_status", ["open", "draft", "uncollectible"])
	async def test_with_stripe_a_downgrade_with_a_bill_owed_is_refused(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch, owed_status: str
	) -> None:
		"""A renewal not yet attempted leaves the subscription "active"."""
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_ow", "sub_ow", "pro")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"id": "sub_ow", "status": "active", "items": {"data": [{"id": "si_1"}]},
		}

		def invoices(**filters):
			if filters.get("status") == owed_status:
				return {"data": [{"id": "in_owed", "amount_due": 4900}]}
			return {"data": []}

		bs._stripe_module.Invoice.list.side_effect = invoices

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator")

		assert exc.value.status_code == 402
		bs._stripe_module.Subscription.modify.assert_not_called()

	@pytest.mark.asyncio
	async def test_with_stripe_a_paid_up_downgrade_still_gets_its_credit(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""An invoice with nothing due (a $0 draft) is not a bill owed."""
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_pu", "sub_pu", "pro")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"id": "sub_pu", "status": "active", "items": {"data": [{"id": "si_1"}]},
		}
		bs._stripe_module.Invoice.list.side_effect = lambda **filters: (
			{"data": [{"id": "in_zero", "amount_due": 0}]}
			if filters.get("status") == "draft"
			# Written off but since paid in full out of band: nothing left.
			else {"data": [{"id": "in_paid", "amount_due": 4900, "amount_remaining": 0}]}
			if filters.get("status") == "uncollectible"
			else {"data": []}
		)

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator")

		assert bs._stripe_module.Subscription.modify.call_args.kwargs["proration_behavior"] == (
			"create_prorations"
		)
		assert sub.tier == "creator"
		# Listed in lifecycle order, so an invoice that is finalized (or
		# written off) between two listings is still seen in the later one.
		listed = [c.kwargs.get("status") for c in bs._stripe_module.Invoice.list.call_args_list]
		assert listed == ["draft", "open", "uncollectible"]

	@pytest.mark.asyncio
	async def test_with_stripe_a_downgrade_is_503_when_invoices_cannot_be_read(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_ir", "sub_ir", "pro")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"id": "sub_ir", "status": "active", "items": {"data": [{"id": "si_1"}]},
		}
		bs._stripe_module.Invoice.list.side_effect = bs._stripe_module.error.StripeError("timeout")

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator")

		assert exc.value.status_code == 503
		bs._stripe_module.Subscription.modify.assert_not_called()

	@pytest.mark.asyncio
	async def test_with_stripe_moving_to_free_cancels_at_period_end(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_down", "sub_down")

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "free")

		bs._stripe_module.Subscription.modify.assert_called_once_with("sub_down", cancel_at_period_end=True)
		assert sub.auto_renew is False
		assert sub.tier == "pro"  # paid through the period; the webhook ends it

	@pytest.mark.asyncio
	async def test_choosing_the_same_plan_again_keeps_it_after_a_scheduled_switch_to_free(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# The plan page's "Keep Pro" button relies on this (PR #748).
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_keep", "sub_keep", "pro")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "active",
			"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test"}}]},
		}
		await bs.change_subscription_tier(test_db, user_id, tenant_id, "free")
		bs._stripe_module.Subscription.modify.reset_mock()

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro")

		# Only the scheduled cancellation is cleared; the Price and billing stay.
		bs._stripe_module.Subscription.modify.assert_called_once_with("sub_keep", cancel_at_period_end=False)
		bs._stripe_module.Price.retrieve.assert_not_called()
		assert sub.auto_renew is True
		assert sub.tier == "pro"

	@pytest.mark.asyncio
	async def test_keeping_a_plan_does_not_need_its_purchase_price(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# The Pro Price was archived after the subscriber scheduled the switch.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_keep2", "sub_keep2", "pro")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "active",
			"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test"}}]},
		}
		await bs.change_subscription_tier(test_db, user_id, tenant_id, "free")
		bs._stripe_module.Price.retrieve.side_effect = lambda price_id: {**_catalog_price(price_id), "active": False}

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro")

		assert sub.auto_renew is True
		assert sub.tier == "pro"


class TestPr748RoundTwelveGuards:
	"""Third-party review, round 12 (PR #748)."""

	@pytest.mark.parametrize("tier", ["creator", "pro"])
	@pytest.mark.asyncio
	async def test_no_plan_change_on_a_subscription_made_active_by_a_void(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch, tier: str
	) -> None:
		# Ending an unpaid Pro voided its invoice (Stripe now says "active"), then the cancel failed.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r12", "sub_r12", "free")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "active",
			"latest_invoice": "in_voided",
			"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test"}}]},
		}

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, tier, keep_only=tier == "pro")

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.modify.assert_not_called()

	@pytest.mark.asyncio
	async def test_a_draft_latest_invoice_is_held_not_voided(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r12b", "sub_r12b")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "unpaid",
			"latest_invoice": {"id": "in_draft", "status": "draft"},
		}
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_draft", "status": "draft"}

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		bs._stripe_module.Invoice.modify.assert_called_once_with("in_draft", auto_advance=False)
		bs._stripe_module.Invoice.void_invoice.assert_not_called()
		bs._stripe_module.Subscription.cancel.assert_called_once_with("sub_r12b")
		assert sub.status == "canceled"

	@pytest.mark.asyncio
	async def test_a_draft_found_when_its_void_is_refused_is_held(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# Only the invoice's id was given, so its draft status shows up when the void fails.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r12c", "sub_r12c")
		bs._stripe_module.Subscription.retrieve.return_value = {"status": "unpaid", "latest_invoice": "in_draft"}
		bs._stripe_module.Invoice.void_invoice.side_effect = bs._stripe_module.error.StripeError("draft")
		bs._stripe_module.Invoice.retrieve.return_value = {"status": "draft"}
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_draft", "status": "draft"}

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		bs._stripe_module.Invoice.modify.assert_called_once_with("in_draft", auto_advance=False)
		bs._stripe_module.Subscription.cancel.assert_called_once_with("sub_r12c")
		assert sub.status == "canceled"


class TestPr748RoundThirteenGuards:
	"""Third-party review, round 13 (PR #748)."""

	@pytest.mark.asyncio
	async def test_a_draft_paid_before_it_was_held_keeps_the_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r13", "sub_r13")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "unpaid",
			"latest_invoice": {"id": "in_draft", "status": "draft"},
		}
		# Stripe finalized and collected it between the read and the update.
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_draft", "status": "paid"}

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.cancel.assert_not_called()

	@pytest.mark.asyncio
	async def test_a_draft_finalized_before_it_was_held_is_voided(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r13b", "sub_r13b")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "unpaid",
			"latest_invoice": {"id": "in_draft", "status": "draft"},
		}
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_draft", "status": "open"}

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		bs._stripe_module.Invoice.void_invoice.assert_called_once_with("in_draft")
		bs._stripe_module.Subscription.cancel.assert_called_once_with("sub_r13b")
		assert sub.status == "canceled"

	@pytest.mark.asyncio
	async def test_keep_refuses_a_price_the_catalog_does_not_know(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# Our record says Creator; Stripe bills a Price we don't map.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r13c", "sub_r13c", "creator")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "active",
			"items": {"data": [{"id": "si_1", "price": {"id": "price_unknown"}}]},
		}

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator", keep_only=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.modify.assert_not_called()

	@pytest.mark.asyncio
	async def test_a_failed_invoice_read_during_a_plan_change_is_a_503(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r13d", "sub_r13d", "pro")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "active",
			"latest_invoice": "in_bare",
			"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test"}}]},
		}
		bs._stripe_module.Invoice.retrieve.side_effect = bs._stripe_module.error.StripeError("timeout")

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator")

		assert exc.value.status_code == 503
		bs._stripe_module.Subscription.modify.assert_not_called()


class TestPr748RoundFourteenGuards:
	"""Third-party review, round 14 (PR #748)."""

	@staticmethod
	def _voided_but_renewed(bs, cycle_invoices) -> None:
		bs._stripe_module.Subscription.retrieve.return_value = {
			"id": "sub_r14",
			"status": "active",
			"latest_invoice": "in_adjustment",
			"items": {"data": [{"id": "si_1", "price": {"id": "price_creator_test"}, "current_period_start": 1764547200}]},
		}
		bs._stripe_module.Invoice.list.return_value = {"data": cycle_invoices}

	@pytest.mark.asyncio
	async def test_a_paid_up_plan_can_be_kept_after_a_later_invoice_was_voided(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r14a", "sub_r14", "creator")
		self._voided_but_renewed(bs, [{"id": "in_cycle", "status": "paid", "billing_reason": "subscription_cycle"}])

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator", keep_only=True)

		assert sub.auto_renew is True
		bs._stripe_module.Subscription.modify.assert_called_once_with("sub_r14", cancel_at_period_end=False)
		bs._stripe_module.Invoice.list.assert_called_once_with(
			subscription="sub_r14", status="paid", created={"gte": 1764547200}, limit=100
		)

	@pytest.mark.asyncio
	async def test_a_paid_proration_alone_does_not_pay_for_the_period(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r14b", "sub_r14", "creator")
		self._voided_but_renewed(bs, [{"id": "in_prorate", "status": "paid", "billing_reason": "subscription_update"}])

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator", keep_only=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.modify.assert_not_called()

	@pytest.mark.asyncio
	async def test_reading_the_periods_invoices_failing_changes_nothing(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r14c", "sub_r14", "creator")
		self._voided_but_renewed(bs, [])
		bs._stripe_module.Invoice.list.side_effect = bs._stripe_module.error.StripeError("down")

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator", keep_only=True)

		assert exc.value.status_code == 503
		bs._stripe_module.Subscription.modify.assert_not_called()

	@pytest.mark.parametrize("at_period_end", [True, False])
	@pytest.mark.asyncio
	async def test_a_cancel_for_a_replaced_subscription_is_refused(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch, at_period_end: bool
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, sub = await _paid_user(test_db, client, bs, "cus_r14d", "sub_new_pro", "pro")

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(
				test_db, user_id, tenant_id, at_period_end=at_period_end,
				only_if_unpaid=not at_period_end, expected_subscription_id="sub_old_creator",
				check_subscription=True,
			)

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.modify.assert_not_called()
		bs._stripe_module.Subscription.cancel.assert_not_called()
		await test_db.refresh(sub)
		assert sub.auto_renew is True
		assert sub.tier == "pro"

	@pytest.mark.asyncio
	async def test_a_cancel_naming_the_current_subscription_goes_ahead(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r14e", "sub_r14e", "pro")

		sub = await bs.cancel_subscription(
			test_db, user_id, tenant_id, at_period_end=True, expected_subscription_id="sub_r14e",
			check_subscription=True,
		)

		assert sub.auto_renew is False
		bs._stripe_module.Subscription.modify.assert_called_once_with("sub_r14e", cancel_at_period_end=True)


class TestPr748RoundFifteenGuards:
	"""Third-party review, round 15 (PR #748)."""

	_PERIOD = 1764547200

	def _renewed_then_adjustment_voided(self, bs, status: str = "active") -> dict:
		bs._stripe_module.Invoice.list.return_value = {
			"data": [{"id": "in_cycle", "status": "paid", "billing_reason": "subscription_cycle"}]
		}
		return {
			"id": "sub_r15",
			"status": status,
			"latest_invoice": {"id": "in_adjustment", "status": "void"},
			"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test", "unit_amount": 4900}, "current_period_start": self._PERIOD}]},
		}

	@pytest.mark.asyncio
	async def test_ending_an_unpaid_plan_refuses_once_the_period_was_paid(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# The page showed it unpaid; the renewal was paid, then an adjustment voided.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, sub = await _paid_user(test_db, client, bs, "cus_r15a", "sub_r15", "free")
		bs._stripe_module.Subscription.retrieve.return_value = self._renewed_then_adjustment_voided(bs)

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.cancel.assert_not_called()
		bs._stripe_module.Invoice.void_invoice.assert_not_called()

	@pytest.mark.asyncio
	async def test_a_paused_subscription_with_a_paid_first_invoice_still_ends(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r15b", "sub_r15", "free")
		bs._stripe_module.Subscription.retrieve.return_value = self._renewed_then_adjustment_voided(bs, "paused")

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		bs._stripe_module.Subscription.cancel.assert_called_once_with("sub_r15")
		assert sub.status == "canceled"

	@pytest.mark.asyncio
	async def test_the_webhook_grants_a_paid_period_despite_a_voided_adjustment(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, _, _ = await _paid_user(test_db, client, bs, "cus_r15c", "sub_r15", tier=None)
		obj = self._renewed_then_adjustment_voided(bs)
		obj["customer"] = "cus_r15c"

		await bs._handle_subscription_updated(test_db, obj)

		sub = await bs.get_subscription(test_db, user_id)
		assert sub.tier == "pro"

	@pytest.mark.asyncio
	async def test_a_page_that_showed_no_subscription_cannot_cancel_a_new_one(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, sub = await _paid_user(test_db, client, bs, "cus_r15d", "sub_bought_since", "pro")

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(
				test_db, user_id, tenant_id, at_period_end=True,
				expected_subscription_id=None, check_subscription=True,
			)

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.modify.assert_not_called()
		await test_db.refresh(sub)
		assert sub.auto_renew is True


class TestPr748RoundSixteenGuards:
	"""Third-party review, round 16 (PR #748)."""

	@pytest.mark.asyncio
	async def test_the_webhook_drops_a_held_plan_whose_period_was_voided_unpaid(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# Pro went past due, its renewal invoice was voided and the cancel failed:
		# Stripe says active on Pro, and nothing paid for this period.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, _, _ = await _paid_user(test_db, client, bs, "cus_r16a", "sub_r16", tier="pro")
		bs._stripe_module.Invoice.retrieve.return_value = {"status": "void"}

		await bs._handle_subscription_updated(
			test_db,
			{
				"id": "sub_r16",
				"customer": "cus_r16a",
				"status": "active",
				"latest_invoice": "in_renewal",
				"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test", "unit_amount": 4900}, "current_period_start": 1764547200}]},
			},
		)

		sub = await bs.get_subscription(test_db, user_id)
		assert sub.tier == "free"

	@pytest.mark.asyncio
	async def test_keep_from_a_page_that_showed_another_subscription_is_refused(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, sub = await _paid_user(test_db, client, bs, "cus_r16b", "sub_replacement", "pro")
		sub.auto_renew = False
		await test_db.commit()
		# The replacement is on Pro too, so only the subscription id tells them apart.
		bs._stripe_module.Subscription.retrieve.return_value = {
			"id": "sub_replacement",
			"status": "active",
			"latest_invoice": {"id": "in_paid", "status": "paid"},
			"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test"}}]},
		}

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(
				test_db, user_id, tenant_id, "pro", keep_only=True,
				expected_subscription_id="sub_original", check_subscription=True,
			)

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.modify.assert_not_called()
		await test_db.refresh(sub)
		assert sub.auto_renew is False

	@pytest.mark.asyncio
	async def test_a_held_draft_is_released_when_the_cancel_fails(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r16c", "sub_r16c", "free")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_draft", "status": "draft"},
		}
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_draft", "status": "draft"}
		bs._stripe_module.Subscription.cancel.side_effect = bs._stripe_module.error.StripeError("down")

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 503
		assert bs._stripe_module.Invoice.modify.call_args_list[-1] == call("in_draft", auto_advance=True)
		# Nothing was voided, so the subscription is left to renew as before.
		bs._stripe_module.Subscription.modify.assert_not_called()


class TestPr748RoundSeventeenGuards:
	"""Third-party review, round 17 (PR #748)."""

	@pytest.mark.asyncio
	async def test_an_older_invoice_paid_mid_cancel_keeps_the_plan_and_the_draft(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# The newest renewal is a draft; an older open renewal invoice is
		# charged before the click lands. The cancel must not go ahead.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r17a", "sub_r17a")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_draft", "status": "draft"},
		}
		bs._stripe_module.Invoice.list.return_value = {"data": [{"id": "in_older", "status": "open"}]}
		# Pausing its collection shows it already paid.
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_older", "status": "paid"}

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(
				test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True
			)

		assert exc.value.status_code == 409
		# Older invoices go first, so the draft was never touched.
		bs._stripe_module.Invoice.modify.assert_called_once_with("in_older", auto_advance=False)
		bs._stripe_module.Invoice.void_invoice.assert_not_called()
		bs._stripe_module.Subscription.cancel.assert_not_called()
	@pytest.mark.asyncio
	async def test_open_invoices_are_read_across_pages(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r17b", "sub_r17b")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		bs._stripe_module.Invoice.list.side_effect = [
			{"data": [{"id": "in_latest", "status": "open"}, {"id": "in_b", "status": "open"}], "has_more": True},
			{"data": [{"id": "in_a", "status": "open"}], "has_more": False},
			{"data": []},  # the check just before the cancel
			{"data": []},  # leftovers after it
		]
		bs._stripe_module.Invoice.modify.side_effect = lambda invoice_id, **kw: {"id": invoice_id, "status": "open"}

		await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		# Invoices on the second page stop collecting too.
		assert bs._stripe_module.Invoice.modify.call_args_list == [
			call("in_b", auto_advance=False), call("in_a", auto_advance=False),
		]
		assert bs._stripe_module.Invoice.list.call_args_list[1] == call(
			subscription="sub_r17b", limit=100, starting_after="in_b"
		)
	@pytest.mark.asyncio
	async def test_a_period_invoice_on_a_later_page_still_pays_for_the_period(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r17c", "sub_r17c", "creator")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"id": "sub_r17c",
			"status": "active",
			"latest_invoice": "in_adjustment",
			"items": {"data": [{"id": "si_1", "price": {"id": "price_creator_test"}, "current_period_start": 1764547200}]},
		}
		# Many paid adjustments push the renewal invoice past the first page.
		bs._stripe_module.Invoice.list.side_effect = [
			{"data": [{"id": f"in_adj{i}", "billing_reason": "subscription_update"} for i in range(100)], "has_more": True},
			{"data": [{"id": "in_cycle", "billing_reason": "subscription_cycle"}], "has_more": False},
		]

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator", keep_only=True)

		assert sub.auto_renew is True
		assert bs._stripe_module.Invoice.list.call_args_list[1].kwargs["starting_after"] == "in_adj99"


class TestPr748RoundEighteenGuards:
	"""Third-party review, rounds 18 and 19 (PR #748)."""

	@pytest.mark.asyncio
	async def test_an_invoice_paid_just_before_the_list_refuses_the_cancel(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# An older invoice was collected after the status check, so it no
		# longer shows as open; its fresh payment still stops the cancel.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r18a", "sub_r18a")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_draft", "status": "draft"},
		}
		just_now = int(time.time())
		bs._stripe_module.Invoice.list.return_value = {
			"data": [
				{"id": "in_draft", "status": "draft"},
				{"id": "in_older", "status": "paid", "amount_paid": 2500, "status_transitions": {"paid_at": just_now}},
			]
		}

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Invoice.modify.assert_not_called()
		bs._stripe_module.Invoice.void_invoice.assert_not_called()
		bs._stripe_module.Subscription.cancel.assert_not_called()

	@pytest.mark.asyncio
	async def test_old_payments_and_free_invoices_do_not_block_the_cancel(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r18b", "sub_r18b")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		now = int(time.time())
		bs._stripe_module.Invoice.list.side_effect = [
			{
				"data": [
					{"id": "in_latest", "status": "open"},
					{"id": "in_zero", "status": "paid", "amount_paid": 0, "status_transitions": {"paid_at": now}},
					{"id": "in_last_month", "status": "paid", "amount_paid": 2500, "status_transitions": {"paid_at": now - 30 * 86400}},
				]
			},
			{"data": []},
			{"data": []},
		]

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert sub.status == "canceled"
		bs._stripe_module.Invoice.void_invoice.assert_called_once_with("in_latest")

	@pytest.mark.asyncio
	async def test_a_payment_on_the_current_invoice_writes_nothing_off(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# The current invoice is paid just before its void: the cancel is
		# refused, and the older invoice is paused, not voided, so it
		# collects again as before.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r18c", "sub_r18c")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		bs._stripe_module.Invoice.list.return_value = {
			"data": [{"id": "in_latest", "status": "open"}, {"id": "in_older", "status": "open"}]
		}
		bs._stripe_module.Invoice.modify.side_effect = lambda invoice_id, **kw: {"id": invoice_id, "status": "open"}

		bs._stripe_module.Invoice.void_invoice.side_effect = bs._stripe_module.error.StripeError("not open")
		bs._stripe_module.Invoice.retrieve.return_value = {"status": "paid"}

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Invoice.void_invoice.assert_called_once_with("in_latest")
		bs._stripe_module.Subscription.cancel.assert_not_called()
		assert bs._stripe_module.Invoice.modify.call_args_list == [
			call("in_older", auto_advance=False), call("in_older", auto_advance=True),
		]
		bs._stripe_module.Subscription.modify.assert_not_called()

	@pytest.mark.asyncio
	async def test_an_invoice_already_on_manual_hold_is_left_as_it_was(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# Neither the draft nor the older invoice was collecting on its own,
		# so a failed cancel must not switch collection on for either.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r19b", "sub_r19b")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_draft", "status": "draft", "auto_advance": False},
		}
		bs._stripe_module.Invoice.list.return_value = {
			"data": [
				{"id": "in_draft", "status": "draft", "auto_advance": False},
				{"id": "in_older", "status": "open", "auto_advance": False},
			]
		}
		bs._stripe_module.Subscription.cancel.side_effect = bs._stripe_module.error.StripeError("timeout")

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 503
		bs._stripe_module.Invoice.modify.assert_not_called()

	@pytest.mark.asyncio
	async def test_the_payment_window_is_measured_in_epoch_seconds(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# A server running in a zone west of UTC must still see a payment made
		# a moment ago as recent.
		monkeypatch.setenv("TZ", "America/New_York")
		time.tzset()
		try:
			bs = _enable_fake_stripe_sdk(monkeypatch)
			user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r19c", "sub_r19c")
			bs._stripe_module.Subscription.retrieve.return_value = {
				"status": "past_due",
				"latest_invoice": {"id": "in_latest", "status": "open"},
			}
			bs._stripe_module.Invoice.list.return_value = {
				"data": [
					{"id": "in_latest", "status": "open"},
					{"id": "in_older", "status": "paid", "amount_paid": 2500,
					 "status_transitions": {"paid_at": int(time.time()) - 60}},
				]
			}

			with pytest.raises(HTTPException) as exc:
				await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

			assert exc.value.status_code == 409
			bs._stripe_module.Subscription.cancel.assert_not_called()
		finally:
			monkeypatch.delenv("TZ")
			time.tzset()


class TestPr748RoundTwentyGuards:
	"""Third-party review, round 20 (PR #748)."""

	@pytest.mark.asyncio
	async def test_a_manual_payment_just_before_the_cancel_refuses_it(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# The customer pays an older invoice by hand after the first read;
		# the read just before the cancel sees it.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r20a", "sub_r20a")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		bs._stripe_module.Invoice.list.side_effect = [
			{"data": [{"id": "in_latest", "status": "open"}, {"id": "in_older", "status": "open", "auto_advance": False}]},
			{
				"data": [
					{"id": "in_latest", "status": "void"},
					{"id": "in_older", "status": "paid", "amount_paid": 2500,
					 "status_transitions": {"paid_at": int(time.time())}},
				]
			},
		]

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.cancel.assert_not_called()

	@pytest.mark.asyncio
	async def test_a_draft_finalized_and_voided_before_a_failed_cancel_stops_renewal(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r20b", "sub_r20b")
		bs._stripe_module.Subscription.retrieve.side_effect = [
			{"status": "past_due", "latest_invoice": {"id": "in_draft", "status": "draft"}},
			{"status": "past_due"},
			{"status": "past_due"},
		]
		bs._stripe_module.Invoice.list.return_value = {"data": []}
		# It was finalized before the hold, so the hold voids it.
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_draft", "status": "open"}
		bs._stripe_module.Subscription.cancel.side_effect = bs._stripe_module.error.StripeError("timeout")

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 503
		bs._stripe_module.Invoice.void_invoice.assert_called_once_with("in_draft")
		bs._stripe_module.Subscription.modify.assert_called_once_with("sub_r20b", cancel_at_period_end=True)

	@pytest.mark.asyncio
	async def test_a_bare_latest_that_turns_out_a_draft_is_released_when_the_cancel_fails(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r20c", "sub_r20c")
		bs._stripe_module.Subscription.retrieve.side_effect = [
			{"status": "past_due", "latest_invoice": "in_bare"},
			{"status": "past_due"},
			{"status": "past_due"},
		]
		bs._stripe_module.Invoice.list.return_value = {"data": []}
		bs._stripe_module.Invoice.void_invoice.side_effect = bs._stripe_module.error.StripeError("draft")
		bs._stripe_module.Invoice.retrieve.return_value = {"status": "draft"}
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_bare", "status": "draft"}
		bs._stripe_module.Subscription.cancel.side_effect = bs._stripe_module.error.StripeError("timeout")

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 503
		assert bs._stripe_module.Invoice.modify.call_args_list == [
			call("in_bare", auto_advance=False), call("in_bare", auto_advance=True),
		]
		# Nothing was written off, so renewal is left as it was.
		bs._stripe_module.Subscription.modify.assert_not_called()


class TestPr748RoundTwentyOneGuards:
	"""Third-party review, round 21 (PR #748)."""

	@pytest.mark.asyncio
	async def test_a_payment_caught_before_the_cancel_leaves_every_invoice_as_it_was(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# The customer pays the older invoice by hand mid-click: the cancel is
		# refused before the latest invoice is written off, and the older
		# one collects again.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r21a", "sub_r21a")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		bs._stripe_module.Invoice.list.side_effect = [
			{"data": [{"id": "in_latest", "status": "open"}, {"id": "in_older", "status": "open"}]},
			{
				"data": [
					{"id": "in_latest", "status": "open"},
					{"id": "in_older", "status": "paid", "amount_paid": 2500,
					 "status_transitions": {"paid_at": int(time.time())}},
				]
			},
		]
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_older", "status": "open"}

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Invoice.void_invoice.assert_not_called()
		bs._stripe_module.Subscription.cancel.assert_not_called()
		assert bs._stripe_module.Invoice.modify.call_args_list == [
			call("in_older", auto_advance=False), call("in_older", auto_advance=True),
		]

	@pytest.mark.asyncio
	async def test_a_payment_from_an_earlier_period_minutes_ago_does_not_refuse(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# Last period's invoice was paid three minutes ago; the current one
		# is still unpaid, so ending the subscription goes ahead.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r21b", "sub_r21b")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		earlier = {
			"id": "in_earlier", "status": "paid", "amount_paid": 2500,
			"status_transitions": {"paid_at": int(time.time()) - 180},
		}
		bs._stripe_module.Invoice.list.side_effect = [
			{"data": [{"id": "in_latest", "status": "open"}, earlier]},
			{"data": [{"id": "in_latest", "status": "open"}, earlier]},
			{"data": []},
		]

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert sub.tier == "free"
		bs._stripe_module.Invoice.void_invoice.assert_called_once_with("in_latest")
		bs._stripe_module.Subscription.cancel.assert_called_once()


class TestPr748RoundTwentyTwoGuards:
	"""Third-party review, round 22 (PR #748)."""

	@pytest.mark.asyncio
	async def test_a_payment_landing_during_the_cancel_is_flagged_for_a_person(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
	) -> None:
		# Stripe has no cancel-if-unpaid: a payment made by hand after the last
		# check can't be stopped, so it is logged for someone to settle.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r22a", "sub_r22a")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		bs._stripe_module.Invoice.list.side_effect = [
			{"data": [{"id": "in_latest", "status": "open"}, {"id": "in_older", "status": "open"}]},
			{"data": [{"id": "in_latest", "status": "open"}, {"id": "in_older", "status": "open"}]},
			{
				"data": [
					{"id": "in_latest", "status": "void"},
					{"id": "in_older", "status": "paid", "amount_paid": 2500},
				]
			},
		]
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_older", "status": "open"}

		with caplog.at_level("ERROR"):
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		bs._stripe_module.Subscription.cancel.assert_called_once()
		assert any("in_older" in r.getMessage() and r.levelname == "ERROR" for r in caplog.records)
		# The paid invoice isn't voided; only the latest was, before the cancel.
		bs._stripe_module.Invoice.void_invoice.assert_called_once_with("in_latest")


class TestPr748RoundTwentyThreeGuards:
	"""Third-party review, round 23 (PR #748)."""

	def test_a_billing_cycle_reset_this_period_counts_as_paying_for_it(
		self, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Invoice.list.return_value = {
			"data": [{"id": "in_reset", "status": "paid", "billing_reason": "subscription_update"}]
		}
		reset = {
			"id": "sub_r23", "current_period_start": 1_800_000_000,
			"billing_cycle_anchor": 1_800_000_000, "start_date": 1_700_000_000,
		}
		assert bs._period_paid(reset) is True
		# Without a reset, a paid update invoice is a proration, not the period.
		not_reset = {
			"id": "sub_r23", "current_period_start": 1_800_000_000,
			"billing_cycle_anchor": 1_700_000_000, "start_date": 1_700_000_000,
		}
		assert bs._period_paid(not_reset) is False

	@pytest.mark.asyncio
	async def test_a_second_tab_creating_the_row_first_is_not_an_error(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		import src.services.billing_service as bs
		user_id = await _register_user(client, email_prefix="billing_r23_", full_name="Billing Race User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		first = await bs.get_or_create_subscription(test_db, user_id, tenant_id)
		first_id = first.id

		# This request's read ran before the other tab's insert committed.
		real_execute = test_db.execute
		calls = {"n": 0}

		class _NoRow:
			def scalar_one_or_none(self):
				return None

		async def execute(statement, *args, **kwargs):
			calls["n"] += 1
			if calls["n"] == 1:
				return _NoRow()
			return await real_execute(statement, *args, **kwargs)

		monkeypatch.setattr(test_db, "execute", execute)

		sub = await bs.get_or_create_subscription(test_db, user_id, tenant_id)

		assert sub.id == first_id


class TestPr748RoundTwentyFourGuards:
	"""Third-party review, round 24 (PR #748)."""

	@pytest.mark.asyncio
	async def test_a_draft_finalized_under_the_hold_collects_again_when_its_void_fails(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r24a", "sub_r24a")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_draft", "status": "draft"},
		}
		bs._stripe_module.Invoice.list.return_value = {"data": []}
		# Finalized just before the hold; the void then fails and it reads open.
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_draft", "status": "open"}
		bs._stripe_module.Invoice.void_invoice.side_effect = bs._stripe_module.error.StripeError("busy")
		bs._stripe_module.Invoice.retrieve.return_value = {"status": "open"}

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 503
		bs._stripe_module.Subscription.cancel.assert_not_called()
		assert bs._stripe_module.Invoice.modify.call_args_list[-1] == call("in_draft", auto_advance=True)


class TestPr748RoundTwentyFiveGuards:
	"""Third-party review, round 25 (PR #748)."""

	def test_a_first_period_anchor_is_not_a_reset(self, monkeypatch: pytest.MonkeyPatch) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Invoice.list.return_value = {
			"data": [{"id": "in_prorate", "status": "paid", "billing_reason": "subscription_update"}]
		}
		first_period = {
			"id": "sub_r25", "current_period_start": 1_800_000_000,
			"billing_cycle_anchor": 1_800_000_000, "start_date": 1_800_000_000,
		}
		assert bs._period_paid(first_period) is False

	@pytest.mark.asyncio
	async def test_a_pause_whose_answer_is_lost_is_still_released(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r25b", "sub_r25b")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		bs._stripe_module.Invoice.list.return_value = {
			"data": [{"id": "in_latest", "status": "open"}, {"id": "in_older", "status": "open"}]
		}
		# Stripe applied the pause but the answer timed out.
		bs._stripe_module.Invoice.modify.side_effect = [
			bs._stripe_module.error.StripeError("timeout"),
			{"id": "in_older", "status": "open"},
		]

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 503
		bs._stripe_module.Subscription.cancel.assert_not_called()
		assert bs._stripe_module.Invoice.modify.call_args_list == [
			call("in_older", auto_advance=False), call("in_older", auto_advance=True),
		]


class TestPr748RoundTwentyEightGuards:
	"""Third-party review, round 28 (PR #748)."""

	@pytest.mark.asyncio
	async def test_a_void_whose_answer_was_lost_still_stops_renewal(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r28a", "sub_r28a")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		bs._stripe_module.Invoice.list.return_value = {"data": [{"id": "in_latest", "status": "open"}]}
		lost = bs._stripe_module.error.StripeError("timeout")
		bs._stripe_module.Invoice.void_invoice.side_effect = lost
		bs._stripe_module.Invoice.retrieve.side_effect = lost

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 503
		bs._stripe_module.Subscription.cancel.assert_not_called()
		bs._stripe_module.Subscription.modify.assert_called_once_with("sub_r28a", cancel_at_period_end=True)

	@pytest.mark.asyncio
	async def test_a_leftover_paid_before_its_void_is_reported_as_a_payment(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r28b", "sub_r28b")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		both_open = {"data": [{"id": "in_latest", "status": "open"}, {"id": "in_older", "status": "open"}]}
		bs._stripe_module.Invoice.list.side_effect = [
			both_open,
			both_open,
			{"data": [{"id": "in_latest", "status": "void"}, {"id": "in_older", "status": "open"}]},
		]
		bs._stripe_module.Invoice.modify.return_value = {"id": "in_older", "status": "open"}

		def _void(invoice_id):
			if invoice_id == "in_older":
				raise bs._stripe_module.error.StripeError("invoice is paid")

		bs._stripe_module.Invoice.void_invoice.side_effect = _void
		bs._stripe_module.Invoice.retrieve.side_effect = lambda invoice_id: {
			"id": invoice_id, "status": "paid" if invoice_id == "in_older" else "void",
		}

		with caplog.at_level("ERROR"):
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		bs._stripe_module.Subscription.cancel.assert_called_once()
		assert any(
			"in_older" in r.getMessage() and "was paid" in r.getMessage() for r in caplog.records
		)

	@pytest.mark.asyncio
	async def test_an_older_uncollectible_invoice_is_voided_after_the_cancel(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r28c", "sub_r28c")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		before = {"data": [{"id": "in_latest", "status": "open"}, {"id": "in_unc", "status": "uncollectible"}]}
		bs._stripe_module.Invoice.list.side_effect = [
			before,
			before,
			{"data": [{"id": "in_latest", "status": "void"}, {"id": "in_unc", "status": "uncollectible"}]},
		]

		await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		bs._stripe_module.Subscription.cancel.assert_called_once()
		voided = [c.args[0] for c in bs._stripe_module.Invoice.void_invoice.call_args_list]
		assert voided == ["in_latest", "in_unc"]


class TestPr748RoundTwentySevenGuards:
	"""Third-party review, round 27 (PR #748)."""

	@staticmethod
	def _replacement(customer):
		return {
			"id": "sub_new",
			"customer": customer,
			"status": "active",
			"cancel_at_period_end": False,
			"items": {"data": [{
				"id": "si_new",
				"price": {"id": "price_creator_test", "unit_amount": 2500},
				"current_period_start": 1_796_000_000,
				"current_period_end": 1_798_592_000,
			}]},
		}

	@pytest.mark.asyncio
	async def test_a_failed_lookup_of_the_old_subscription_fails_the_webhook(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""Acknowledging would drop the paid replacement for good; failing lets Stripe retry."""
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_r27a", "sub_old", tier="pro")
		bs._stripe_module.Subscription.retrieve.side_effect = bs._stripe_module.error.StripeError("timeout")

		with pytest.raises(bs._stripe_module.error.StripeError):
			await bs._handle_subscription_updated(test_db, self._replacement("cus_r27a"))

		await test_db.refresh(sub)
		assert sub.stripe_subscription_id == "sub_old"

	@pytest.mark.asyncio
	async def test_an_old_subscription_unknown_to_stripe_lets_the_replacement_apply(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_r27b", "sub_old", tier="pro")
		missing = bs._stripe_module.error.StripeError("No such subscription")
		missing.code = "resource_missing"
		bs._stripe_module.Subscription.retrieve.side_effect = missing

		await bs._handle_subscription_updated(test_db, self._replacement("cus_r27b"))

		await test_db.refresh(sub)
		assert sub.stripe_subscription_id == "sub_new"
		assert sub.tier == "creator"

	@pytest.mark.asyncio
	async def test_a_live_subscription_past_the_first_page_blocks_checkout(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Subscription.list.side_effect = lambda **kw: (
			{"data": [{"id": "sub_live", "status": "active"}], "has_more": False}
			if kw.get("starting_after") == "sub_old_100"
			else {"data": [{"id": "sub_old_100", "status": "canceled"}], "has_more": True}
		)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_r27c", None, tier=None)

		with pytest.raises(HTTPException) as exc:
			await bs.create_checkout_session(test_db, sub.user_id, sub.tenant_id, "pro")

		assert exc.value.status_code == 409
		bs._stripe_module.checkout.Session.create.assert_not_called()

	@pytest.mark.asyncio
	async def test_open_checkout_sessions_past_the_first_page_are_expired(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.checkout.Session.list.side_effect = lambda **kw: (
			{"data": [{"id": "cs_2"}], "has_more": False}
			if kw.get("starting_after") == "cs_1"
			else {"data": [{"id": "cs_1"}], "has_more": True}
		)

		bs._expire_open_checkout_sessions("cus_r27d")

		expired = [c.args[0] for c in bs._stripe_module.checkout.Session.expire.call_args_list]
		assert expired == ["cs_1", "cs_2"]


class TestPr748RoundTwentySixGuards:
	"""Third-party review, round 26 (PR #748)."""

	@pytest.mark.asyncio
	async def test_a_paid_renewal_with_an_adjustment_past_due_is_not_ended(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r26a", "sub_r26a")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"id": "sub_r26a",
			"status": "past_due",
			"current_period_start": 1_800_000_000,
			"latest_invoice": {"id": "in_adjust", "status": "open"},
		}
		bs._stripe_module.Invoice.list.return_value = {
			"data": [{"id": "in_renewal", "status": "paid", "billing_reason": "subscription_cycle"}]
		}

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Invoice.void_invoice.assert_not_called()
		bs._stripe_module.Subscription.cancel.assert_not_called()

	@pytest.mark.asyncio
	async def test_a_hold_found_by_the_void_whose_answer_is_lost_is_released(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_r26b", "sub_r26b")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": "in_bare",
		}
		bs._stripe_module.Invoice.list.return_value = {"data": []}
		bs._stripe_module.Invoice.void_invoice.side_effect = bs._stripe_module.error.StripeError("draft")
		bs._stripe_module.Invoice.retrieve.return_value = {"status": "draft"}
		# The hold is applied, but its answer is lost.
		bs._stripe_module.Invoice.modify.side_effect = [
			bs._stripe_module.error.StripeError("timeout"),
			{"id": "in_bare", "status": "draft"},
		]

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 503
		assert bs._stripe_module.Invoice.modify.call_args_list[-1] == call("in_bare", auto_advance=True)

	def test_a_leftover_void_that_fails_once_is_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Invoice.list.return_value = {"data": [{"id": "in_older", "status": "open"}]}
		bs._stripe_module.Invoice.void_invoice.side_effect = [bs._stripe_module.error.StripeError("busy"), {}]

		bs._void_leftover_invoices("sub_r26c", uuid4(), set())

		assert bs._stripe_module.Invoice.void_invoice.call_count == 2


class TestRoundTenGuards:
	"""Third-party review, round 10 (PR #748)."""

	@pytest.mark.asyncio
	async def test_keep_refuses_when_the_plan_changed_elsewhere(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# The page showed "Keep Pro", but the subscription moved to Creator in another tab.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_k10", "sub_k10", "pro")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "active",
			"items": {"data": [{"id": "si_1", "price": {"id": "price_creator_test"}}]},
		}

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro", keep_only=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.modify.assert_not_called()

	@pytest.mark.asyncio
	async def test_keep_still_clears_a_scheduled_switch_on_the_same_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_k10b", "sub_k10b", "pro")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "active",
			"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test"}}]},
		}

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro", keep_only=True)

		bs._stripe_module.Subscription.modify.assert_called_once_with("sub_k10b", cancel_at_period_end=False)
		assert sub.auto_renew is True

	@pytest.mark.parametrize("tier", ["free", "pro"])
	@pytest.mark.asyncio
	async def test_keep_refuses_without_a_live_subscription_or_for_free(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch, tier: str
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		subscription = "sub_k10c" if tier == "free" else None
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_k10c", subscription, "pro")

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, tier, keep_only=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.modify.assert_not_called()

	@pytest.mark.asyncio
	async def test_keep_without_stripe_refuses_a_different_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		import src.services.billing_service as bs
		monkeypatch.setattr(bs, "_stripe_enabled", lambda: False)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		await bs.update_subscription_tier(test_db, user_id, tenant_id, "creator")

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro", keep_only=True)
		assert exc.value.status_code == 409

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator", keep_only=True)
		assert sub.tier == "creator"

	@pytest.mark.parametrize("tier", ["free", "pro"])
	@pytest.mark.asyncio
	async def test_a_stripe_failure_scheduling_or_keeping_is_a_503(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch, tier: str
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_k10d", "sub_k10d", "pro")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "active",
			"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test"}}]},
		}
		bs._stripe_module.Subscription.modify.side_effect = bs._stripe_module.error.StripeError("timeout")

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, tier)

		assert exc.value.status_code == 503


class TestRoundFourGuards:
	"""Third-party review, round 4 (PR #746)."""

	@pytest.mark.asyncio
	async def test_a_plan_change_records_the_price_stripe_charges(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""The configured Price, not our catalog, is what the customer pays."""
		from decimal import Decimal
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Subscription.modify.return_value = {
			"items": {"data": [{"price": {"id": "price_pro_test", "unit_amount": 5900}}]}
		}
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_amt", "sub_amt", "creator")

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro")

		assert sub.price_monthly == Decimal("59")

	@pytest.mark.asyncio
	async def test_a_plan_change_without_a_stripe_amount_uses_the_catalog(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		from decimal import Decimal
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Subscription.modify.return_value = {"items": {"data": []}}
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_cat", "sub_cat", "creator")

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro")

		assert sub.price_monthly == Decimal("49")

	@pytest.mark.asyncio
	async def test_a_failed_checkout_does_not_keep_a_half_made_customer(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""The new customer id is saved with the session, not before it, so
		the row stays locked across the whole checkout."""
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.checkout.Session.create.side_effect = RuntimeError("stripe down")
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		await bs.get_or_create_subscription(test_db, user_id, tenant_id)
		await test_db.commit()
		commits = []
		real_commit = test_db.commit

		async def _commit():
			commits.append("commit")
			await real_commit()

		monkeypatch.setattr(test_db, "commit", _commit)

		with pytest.raises(RuntimeError):
			await bs.create_checkout_session(test_db, user_id, tenant_id, "pro")

		# Nothing committed: the request's rollback drops the customer id, and
		# the idempotency key hands back the same customer on the next try.
		assert commits == []

	@pytest.mark.asyncio
	async def test_a_webhook_locks_the_row_before_reading_stripe(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""Two deliveries for one customer apply one after the other, each
		with the state Stripe has once it holds the lock."""
		construct_event = MagicMock(return_value={
			"type": "customer.subscription.updated",
			"data": {"object": {"id": "sub_lock", "customer": "cus_lock", "status": "active"}},
		})
		bs, _ = _enable_stripe(monkeypatch, construct_event)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		sub = await bs.get_or_create_subscription(test_db, user_id, tenant_id)
		sub.stripe_customer_id = "cus_lock"
		await test_db.commit()

		order = []
		real_execute = test_db.execute

		async def _execute(statement, *args, **kwargs):
			if "FOR UPDATE" in str(statement) and "billing_subscriptions" in str(statement):
				order.append("lock")
			return await real_execute(statement, *args, **kwargs)

		monkeypatch.setattr(test_db, "execute", _execute)
		retrieve = bs._stripe_module.Subscription.retrieve
		inner = retrieve.side_effect
		retrieve.side_effect = lambda sid: order.append("retrieve") or inner(sid)

		await bs.process_webhook(test_db, b"{}", "sig", "whsec_test")

		assert order[:2] == ["lock", "retrieve"]


class TestRoundFiveGuards:
	"""Third-party review, round 5 (PR #746)."""

	@pytest.mark.asyncio
	async def test_an_upgrade_is_judged_from_stripes_plan_not_ours(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""Stripe already moved the user to Creator; our record still says
		Pro. Asking for Pro again is an upgrade and is charged first."""
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Subscription.retrieve.return_value = {
			"items": {"data": [{"id": "si_1", "price": {"id": "price_creator_test"}}]}
		}
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_lagup", "sub_lagup", "pro")

		await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro")

		kwargs = bs._stripe_module.Subscription.modify.call_args.kwargs
		assert kwargs["proration_behavior"] == "always_invoice"
		assert kwargs["payment_behavior"] == "error_if_incomplete"

	@pytest.mark.asyncio
	async def test_open_sessions_close_before_the_live_subscription_check(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""A session paid while we look would otherwise slip past both checks."""
		bs = _enable_fake_stripe_sdk(monkeypatch)
		stripe = bs._stripe_module
		stripe.checkout.Session.list.return_value = {"data": [{"id": "cs_old"}]}
		order = MagicMock()
		order.attach_mock(stripe.checkout.Session.expire, "expire")
		order.attach_mock(stripe.Subscription.list, "subscriptions")
		order.attach_mock(stripe.checkout.Session.create, "create")
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))

		await bs.create_checkout_session(test_db, user_id, tenant_id, "pro")

		assert [c[0] for c in order.mock_calls] == ["expire", "subscriptions", "create"]

	@pytest.mark.asyncio
	async def test_a_session_paid_during_expiry_is_caught_as_a_live_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		stripe = bs._stripe_module
		stripe.checkout.Session.list.return_value = {"data": [{"id": "cs_paid"}]}
		stripe.checkout.Session.expire.side_effect = stripe.error.StripeError("session is complete")
		stripe.Subscription.list.return_value = {"data": [{"id": "sub_just_paid", "status": "active"}]}
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))

		with pytest.raises(HTTPException) as exc:
			await bs.create_checkout_session(test_db, user_id, tenant_id, "pro")

		assert exc.value.status_code == 409
		stripe.checkout.Session.create.assert_not_called()


class TestRoundSixGuards:
	"""Third-party review, round 6 (PR #746)."""

	@pytest.mark.asyncio
	async def test_an_unpaid_subscription_cannot_change_plans(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "unpaid",
			"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test"}}]},
		}
		user_id, tenant_id, sub = await _paid_user(test_db, client, bs, "cus_unpaid", "sub_unpaid", "creator")

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro")

		assert exc.value.status_code == 402
		bs._stripe_module.Subscription.modify.assert_not_called()
		await test_db.refresh(sub)
		assert sub.tier == "creator"

	@pytest.mark.asyncio
	async def test_a_change_stripe_leaves_unpaid_is_not_granted(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Subscription.modify.return_value = {"status": "unpaid", "items": {"data": []}}
		user_id, tenant_id, sub = await _paid_user(test_db, client, bs, "cus_after", "sub_after", "pro")

		with pytest.raises(HTTPException) as exc:
			await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator")

		assert exc.value.status_code == 402
		await test_db.refresh(sub)
		assert sub.tier == "pro"

	@pytest.mark.asyncio
	async def test_a_session_that_stays_open_after_a_failed_expiry_stops_checkout(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""A transient error must not leave the old session payable beside a new one."""
		bs = _enable_fake_stripe_sdk(monkeypatch)
		stripe = bs._stripe_module
		stripe.checkout.Session.list.return_value = {"data": [{"id": "cs_still_open"}]}
		stripe.checkout.Session.expire.side_effect = stripe.error.StripeError("api_connection_error")
		stripe.checkout.Session.retrieve.return_value = {"status": "open"}
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))

		with pytest.raises(HTTPException) as exc:
			await bs.create_checkout_session(test_db, user_id, tenant_id, "pro")

		assert exc.value.status_code == 503
		stripe.checkout.Session.create.assert_not_called()


class TestRoundSevenGuards:
	"""Third-party review, round 7 (PR #746)."""

	@pytest.mark.asyncio
	async def test_a_plan_change_locks_the_subscription_row(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_lockpc", "sub_lockpc", "creator")
		order = []
		real_execute = test_db.execute

		async def _execute(statement, *args, **kwargs):
			if "FOR UPDATE" in str(statement) and "billing_subscriptions" in str(statement):
				order.append("lock")
			return await real_execute(statement, *args, **kwargs)

		monkeypatch.setattr(test_db, "execute", _execute)
		retrieve = bs._stripe_module.Subscription.retrieve
		retrieve.side_effect = lambda sid: order.append("retrieve") or retrieve.return_value

		await bs.change_subscription_tier(test_db, user_id, tenant_id, "pro")

		assert order[:2] == ["lock", "retrieve"]

	@pytest.mark.asyncio
	async def test_a_zero_dollar_price_is_recorded_as_zero(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		from decimal import Decimal
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.Subscription.modify.return_value = {
			"items": {"data": [{"price": {"id": "price_creator_test", "unit_amount": 0}}]}
		}
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_zero", "sub_zero", "pro")

		sub = await bs.change_subscription_tier(test_db, user_id, tenant_id, "creator")

		assert sub.price_monthly == Decimal("0")


class TestRoundElevenGuards:
	"""Third-party review, round 11 (PR #746)."""

	@pytest.mark.asyncio
	async def test_a_paused_subscription_drops_to_free_and_resuming_restores_it(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_pause", "sub_pause", tier="pro")
		obj = TestWebhookMapsPriceToPlan._sub_obj("cus_pause", "price_pro_test", status="paused")
		obj["id"] = "sub_pause"

		await bs._handle_subscription_updated(test_db, obj)
		await test_db.refresh(sub)
		assert sub.tier == "free"

		obj["status"] = "active"
		await bs._handle_subscription_updated(test_db, obj)
		await test_db.refresh(sub)
		assert sub.tier == "pro"

	@pytest.mark.asyncio
	async def test_a_refused_checkout_session_is_502(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		bs._stripe_module.checkout.Session.create.side_effect = bs._stripe_module.error.StripeError(
			"No such price"
		)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))

		with pytest.raises(HTTPException) as exc:
			await bs.create_checkout_session(test_db, user_id, tenant_id, "pro")

		assert exc.value.status_code == 502


class TestRoundTwelveGuards:
	"""Third-party review, round 12 (PR #746)."""

	@pytest.mark.asyncio
	async def test_checkout_needs_the_webhook_secret(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""Without it no subscription webhook lands, so payment would grant nothing."""
		from src.config import settings
		bs = _enable_fake_stripe_sdk(monkeypatch)
		monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", None, raising=False)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))

		with pytest.raises(HTTPException) as exc:
			await bs.create_checkout_session(test_db, user_id, tenant_id, "pro")

		assert exc.value.status_code == 503
		bs._stripe_module.Customer.create.assert_not_called()


class TestCancelCallsStripe:
	@pytest.mark.asyncio
	async def test_at_period_end(self, test_db, client, monkeypatch: pytest.MonkeyPatch) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c1", "sub_c1")
		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=True)
		bs._stripe_module.Subscription.modify.assert_called_once_with("sub_c1", cancel_at_period_end=True)
		assert sub.auto_renew is False

	@pytest.mark.asyncio
	async def test_immediately(self, test_db, client, monkeypatch: pytest.MonkeyPatch) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c2", "sub_c2")
		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False)
		bs._stripe_module.Subscription.cancel.assert_called_once_with("sub_c2")
		assert sub.status == "canceled"
		assert sub.tier == "free"

	@pytest.mark.asyncio
	async def test_ending_an_unpaid_subscription_refuses_once_it_is_paid(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# The page showed the subscription unpaid; the payment landed before the click.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c3", "sub_c3")
		bs._stripe_module.Subscription.retrieve.return_value = {"status": "active"}

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Subscription.cancel.assert_not_called()

	@pytest.mark.asyncio
	async def test_ending_an_unpaid_subscription_voids_what_it_owes_then_cancels(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# Older open invoices stop collecting and the latest is voided before
		# the cancel; the older ones are voided only after it.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c4", "sub_c4")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		bs._stripe_module.Invoice.list.side_effect = [
			{"data": [{"id": "in_latest", "status": "open"}, {"id": "in_older", "status": "open"}]},
			{"data": [{"id": "in_latest", "status": "void"}, {"id": "in_older", "status": "open"}]},
			{"data": [{"id": "in_older", "status": "open"}]},
		]
		order: list[str] = []

		def modify(invoice_id: str, **kw: Any) -> dict:
			order.append(f"pause {invoice_id}")
			return {"id": invoice_id, "status": "open"}

		bs._stripe_module.Invoice.modify.side_effect = modify
		bs._stripe_module.Invoice.void_invoice.side_effect = lambda invoice_id: order.append(f"void {invoice_id}")
		bs._stripe_module.Subscription.cancel.side_effect = lambda sub_id: order.append(f"cancel {sub_id}")

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert order == ["pause in_older", "void in_latest", "cancel sub_c4", "void in_older"]
		assert sub.status == "canceled"
		assert sub.tier == "free"
	@pytest.mark.asyncio
	async def test_a_payment_that_lands_mid_cancel_keeps_the_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# Stripe's retry charges the card after the status check: the void then
		# fails because the invoice is paid, and nothing else is touched.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c5", "sub_c5")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_paid", "status": "open"},
		}
		bs._stripe_module.Invoice.list.return_value = {"data": [{"id": "in_older"}]}
		bs._stripe_module.Invoice.void_invoice.side_effect = bs._stripe_module.error.StripeError("not open")
		bs._stripe_module.Invoice.retrieve.return_value = {"status": "paid"}

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Invoice.void_invoice.assert_called_once_with("in_paid")
		bs._stripe_module.Subscription.cancel.assert_not_called()

	@pytest.mark.asyncio
	async def test_an_older_invoice_that_cannot_be_voided_does_not_undo_the_cancel(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# It was already stopped from collecting before the cancel, so a
		# failed void afterwards leaves it open and uncollected.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c11", "sub_c11")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_latest", "status": "open"},
		}
		bs._stripe_module.Invoice.list.return_value = {"data": [{"id": "in_older", "status": "open"}]}
		bs._stripe_module.Invoice.modify.side_effect = lambda invoice_id, **kw: {"id": invoice_id, "status": "open"}

		def void(invoice_id: str) -> None:
			if invoice_id == "in_older":
				raise bs._stripe_module.error.StripeError("timeout")

		bs._stripe_module.Invoice.void_invoice.side_effect = void

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		bs._stripe_module.Invoice.modify.assert_called_once_with("in_older", auto_advance=False)
		bs._stripe_module.Subscription.cancel.assert_called_once_with("sub_c11")
		assert sub.status == "canceled"
	@pytest.mark.asyncio
	async def test_a_retry_after_the_invoice_was_voided_still_cancels(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# An earlier attempt voided the latest invoice and then failed to cancel;
		# Stripe may now show the subscription active, which is not a payment.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c12", "sub_c12")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "active",
			"latest_invoice": {"id": "in_voided", "status": "void"},
		}

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		bs._stripe_module.Invoice.void_invoice.assert_not_called()
		bs._stripe_module.Subscription.cancel.assert_called_once_with("sub_c12")
		assert sub.status == "canceled"

	@pytest.mark.asyncio
	async def test_a_paid_latest_invoice_is_a_payment_whatever_the_status(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c13", "sub_c13")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_done", "status": "paid"},
		}

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Invoice.void_invoice.assert_not_called()

	@pytest.mark.asyncio
	async def test_a_cancel_that_fails_once_after_the_void_is_retried(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c14", "sub_c14")
		bs._stripe_module.Subscription.retrieve.side_effect = [
			{"status": "past_due", "latest_invoice": {"id": "in_latest", "status": "open"}},
			{"status": "past_due"},
		]
		bs._stripe_module.Subscription.cancel.side_effect = [bs._stripe_module.error.StripeError("timeout"), None]

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert bs._stripe_module.Subscription.cancel.call_count == 2
		assert sub.status == "canceled"

	@pytest.mark.asyncio
	async def test_a_cancel_that_keeps_failing_is_a_retryable_error(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c15", "sub_c15")
		bs._stripe_module.Subscription.retrieve.side_effect = [
			{"status": "past_due", "latest_invoice": {"id": "in_latest", "status": "open"}},
			{"status": "past_due"},
			{"status": "past_due"},
		]
		bs._stripe_module.Invoice.list.return_value = {"data": [{"id": "in_older", "status": "open"}]}
		bs._stripe_module.Invoice.modify.side_effect = lambda invoice_id, **kw: {"id": invoice_id, "status": "open"}

		bs._stripe_module.Subscription.cancel.side_effect = bs._stripe_module.error.StripeError("timeout")

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 503
		assert bs._stripe_module.Subscription.cancel.call_count == 2
		# Only the latest invoice was voided; the older one collects again.
		bs._stripe_module.Invoice.void_invoice.assert_called_once_with("in_latest")
		assert bs._stripe_module.Invoice.modify.call_args_list == [
			call("in_older", auto_advance=False), call("in_older", auto_advance=True),
		]
		# The voided invoice can't come back, so renewal is stopped instead.
		bs._stripe_module.Subscription.modify.assert_called_once_with("sub_c15", cancel_at_period_end=True)
	@pytest.mark.asyncio
	async def test_a_failed_fallback_after_a_failed_cancel_still_answers_503(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c16", "sub_c16")
		bs._stripe_module.Subscription.retrieve.side_effect = [
			{"status": "past_due", "latest_invoice": {"id": "in_latest", "status": "open"}},
			{"status": "past_due"},
			{"status": "past_due"},
		]
		bs._stripe_module.Subscription.cancel.side_effect = bs._stripe_module.error.StripeError("timeout")
		bs._stripe_module.Subscription.modify.side_effect = bs._stripe_module.error.StripeError("timeout")

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 503
		bs._stripe_module.Subscription.modify.assert_called_once_with("sub_c16", cancel_at_period_end=True)

	@pytest.mark.asyncio
	async def test_a_payment_that_lands_before_the_invoice_listing_keeps_the_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# The retry succeeds after the status check, so the invoice is no longer
		# listed as open; it is still voided by id, which fails because it's paid.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c9", "sub_c9")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "past_due",
			"latest_invoice": {"id": "in_late", "status": "open"},
		}
		bs._stripe_module.Invoice.list.return_value = {"data": []}
		bs._stripe_module.Invoice.void_invoice.side_effect = bs._stripe_module.error.StripeError("not open")
		bs._stripe_module.Invoice.retrieve.return_value = {"status": "paid"}

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 409
		bs._stripe_module.Invoice.void_invoice.assert_called_once_with("in_late")
		bs._stripe_module.Subscription.cancel.assert_not_called()

	@pytest.mark.asyncio
	async def test_ending_an_unpaid_subscription_is_only_an_immediate_cancel(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c10", "sub_c10")

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=True, only_if_unpaid=True)

		assert exc.value.status_code == 400
		bs._stripe_module.Invoice.void_invoice.assert_not_called()
		bs._stripe_module.Subscription.modify.assert_not_called()

	@pytest.mark.asyncio
	async def test_an_incomplete_subscription_ended_by_the_void_still_cancels_here(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c6", "sub_c6")
		bs._stripe_module.Subscription.retrieve.side_effect = [
			{"status": "incomplete", "latest_invoice": {"id": "in_first", "status": "open"}},
			{"status": "incomplete_expired"},
		]
		bs._stripe_module.Subscription.cancel.side_effect = bs._stripe_module.error.StripeError("already ended")

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		bs._stripe_module.Invoice.void_invoice.assert_called_once_with("in_first")
		assert sub.status == "canceled"
		assert sub.tier == "free"

	@pytest.mark.asyncio
	async def test_a_stripe_outage_during_the_check_is_a_retryable_error(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c7", "sub_c7")
		bs._stripe_module.Subscription.retrieve.side_effect = bs._stripe_module.error.StripeError("timeout")

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		assert exc.value.status_code == 503
		bs._stripe_module.Subscription.cancel.assert_not_called()


class TestRoundSevenCancelGuards:
	"""Third-party review, round 7 (PR #748)."""

	@pytest.mark.asyncio
	async def test_a_cancel_locks_the_subscription_row_before_reading_it(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# A checkout webhook attaching a subscription must not be overwritten by
		# the Free fallback of a cancel that read the row before it.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_lockc", "sub_lockc")
		locks = []
		real_execute = test_db.execute

		async def _execute(statement, *args, **kwargs):
			if "FOR UPDATE" in str(statement) and "billing_subscriptions" in str(statement):
				locks.append(statement)
			return await real_execute(statement, *args, **kwargs)

		monkeypatch.setattr(test_db, "execute", _execute)

		await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=True)

		assert len(locks) == 1

	@pytest.mark.asyncio
	async def test_a_paused_subscription_can_be_ended(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# A trial that ended without a card pauses; its latest invoice is the paid $0 trial one.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_pause", "sub_pause")
		bs._stripe_module.Subscription.retrieve.return_value = {
			"status": "paused",
			"latest_invoice": {"id": "in_trial", "status": "paid"},
		}

		sub = await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=False, only_if_unpaid=True)

		bs._stripe_module.Invoice.void_invoice.assert_not_called()
		bs._stripe_module.Subscription.cancel.assert_called_once_with("sub_pause")
		assert sub.status == "canceled"


class TestRoundNineGuards:
	"""Third-party review, round 9 (PR #748)."""

	@pytest.mark.asyncio
	async def test_a_subscription_made_active_by_a_void_grants_no_paid_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# Ending an unpaid subscription voided its invoice, Stripe turned it
		# active, and the cancel failed: the webhook must not grant Pro unpaid.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_v1", "sub_v1", tier=None)
		bs._stripe_module.Invoice.retrieve.return_value = {"status": "void"}

		await bs._handle_subscription_updated(
			test_db,
			{
				"id": "sub_v1",
				"customer": "cus_v1",
				"status": "active",
				"latest_invoice": "in_voided",
				"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test", "unit_amount": 4900}}]},
			},
		)

		sub = await bs.get_subscription(test_db, user_id)
		assert sub.tier == "free"

	@pytest.mark.asyncio
	async def test_a_paid_latest_invoice_grants_the_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_v2", "sub_v2", tier=None)
		bs._stripe_module.Invoice.retrieve.return_value = {"status": "paid"}

		await bs._handle_subscription_updated(
			test_db,
			{
				"id": "sub_v2",
				"customer": "cus_v2",
				"status": "active",
				"latest_invoice": "in_paid",
				"items": {"data": [{"id": "si_1", "price": {"id": "price_pro_test", "unit_amount": 4900}}]},
			},
		)

		sub = await bs.get_subscription(test_db, user_id)
		assert sub.tier == "pro"


class TestCancelWithoutStripe:
	@pytest.mark.asyncio
	async def test_switching_to_free_takes_effect_now(self, test_db, client, monkeypatch: pytest.MonkeyPatch) -> None:
		# No Stripe subscription, so no period-end event would ever finish the switch.
		import src.services.billing_service as bs_module

		monkeypatch.setattr(bs_module, "_stripe_enabled", lambda: False)
		user_id = await _register_user(client, email_prefix="billing_unit_", full_name="Billing Unit Test User")
		tenant_id = uuid4()
		arm_tenant_context(test_db, str(tenant_id))
		await bs_module.update_subscription_tier(test_db, user_id, tenant_id, "pro")

		sub = await bs_module.cancel_subscription(test_db, user_id, tenant_id, at_period_end=True)

		assert sub.tier == "free"
		assert sub.price_monthly is None
		assert sub.auto_renew is False

	@pytest.mark.asyncio
	async def test_a_stripe_plan_is_not_dropped_while_stripe_is_unreachable(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		# A deploy missing the Stripe key must not end a paid plan Stripe still bills.
		bs = _enable_fake_stripe_sdk(monkeypatch)
		user_id, tenant_id, _ = await _paid_user(test_db, client, bs, "cus_c8", "sub_c8")
		monkeypatch.setattr(bs, "_stripe_enabled", lambda: False)

		with pytest.raises(HTTPException) as exc:
			await bs.cancel_subscription(test_db, user_id, tenant_id, at_period_end=True)

		assert exc.value.status_code == 503
		sub = await bs.get_or_create_subscription(test_db, user_id, tenant_id)
		assert sub.tier == "pro"


class TestWebhookMapsPriceToPlan:
	@staticmethod
	def _sub_obj(customer, price, status="active", unit_amount=4900, **extra):
		return {
			"id": "sub_hook",
			"customer": customer,
			"status": status,
			"cancel_at_period_end": False,
			"items": {"data": [{
				"id": "si_hook",
				"price": {"id": price, "unit_amount": unit_amount},
				"current_period_start": 1_796_000_000,
				"current_period_end": 1_798_592_000,
			}]},
			**extra,
		}

	@pytest.mark.asyncio
	async def test_active_subscription_grants_its_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_h1", None, tier=None)

		await bs._handle_subscription_updated(test_db, self._sub_obj("cus_h1", "price_pro_test"))

		await test_db.refresh(sub)
		assert sub.tier == "pro"
		assert str(sub.price_monthly) == "49.00"
		assert sub.stripe_subscription_id == "sub_hook"
		assert sub.billing_cycle_end is not None and sub.renewal_date == sub.billing_cycle_end
		assert sub.auto_renew is True

	@pytest.mark.asyncio
	async def test_incomplete_first_payment_grants_nothing(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_h2", None, tier=None)

		await bs._handle_subscription_updated(
			test_db, self._sub_obj("cus_h2", "price_pro_test", status="incomplete")
		)

		await test_db.refresh(sub)
		assert sub.tier == "free"
		assert sub.status == "past_due"

	@pytest.mark.asyncio
	async def test_ended_subscription_drops_to_free(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_h3", "sub_hook")

		await bs._handle_subscription_updated(
			test_db, self._sub_obj("cus_h3", "price_pro_test", status="unpaid")
		)

		await test_db.refresh(sub)
		assert sub.tier == "free"
		assert sub.price_monthly is None

	@pytest.mark.asyncio
	async def test_unknown_price_leaves_the_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_h4", "sub_hook", tier="creator")

		await bs._handle_subscription_updated(
			test_db, self._sub_obj("cus_h4", "price_old_29", cancel_at_period_end=True)
		)

		await test_db.refresh(sub)
		assert sub.tier == "creator"
		assert sub.auto_renew is False

	@pytest.mark.asyncio
	async def test_period_falls_back_to_the_subscription_fields(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_h5", None, tier=None)
		obj = {
			"id": "sub_old_api", "customer": "cus_h5", "status": "trialing",
			"current_period_start": 1_796_000_000, "current_period_end": 1_798_592_000,
			"items": {"data": [{"price": {"id": "price_creator_test", "unit_amount": 2500}}]},
		}

		await bs._handle_subscription_updated(test_db, obj)

		await test_db.refresh(sub)
		assert sub.tier == "creator"
		assert sub.status == "active"
		assert sub.billing_cycle_start is not None

	@pytest.mark.asyncio
	async def test_a_second_subscription_does_not_replace_the_live_one(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch, caplog
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_h7", "sub_first", tier="pro")
		obj = self._sub_obj("cus_h7", "price_creator_test", unit_amount=2500)
		obj["id"] = "sub_second"

		await bs._handle_subscription_updated(test_db, obj)

		await test_db.refresh(sub)
		assert sub.stripe_subscription_id == "sub_first"
		assert sub.tier == "pro"
		assert "second paid subscription sub_second" in caplog.text

	@pytest.mark.asyncio
	async def test_a_replacement_is_applied_when_stripe_says_the_old_one_ended(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""The replacement's event can beat the old subscription's deletion event."""
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_repl", "sub_old", tier="pro")
		bs._stripe_module.Subscription.retrieve.side_effect = (
			lambda sid: {"id": sid, "status": "canceled"} if sid == "sub_old" else {}
		)
		obj = self._sub_obj("cus_repl", "price_creator_test", unit_amount=2500)
		obj["id"] = "sub_new"

		await bs._handle_subscription_updated(test_db, obj)
		await bs._handle_subscription_deleted(test_db, {"id": "sub_old", "customer": "cus_repl"})

		await test_db.refresh(sub)
		assert sub.stripe_subscription_id == "sub_new"
		assert sub.tier == "creator"

	@pytest.mark.asyncio
	async def test_a_deletion_reads_the_row_under_lock(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_dlock", "sub_dlock", tier="pro")
		locked = []
		real_execute = test_db.execute

		async def _execute(statement, *args, **kwargs):
			if "FOR UPDATE" in str(statement) and "billing_subscriptions" in str(statement):
				locked.append(statement)
			return await real_execute(statement, *args, **kwargs)

		monkeypatch.setattr(test_db, "execute", _execute)

		await bs._handle_subscription_deleted(test_db, {"id": "sub_dlock", "customer": "cus_dlock"})

		assert locked
		await test_db.refresh(sub)
		assert sub.tier == "free"

	@pytest.mark.asyncio
	async def test_another_subscription_ending_leaves_the_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_h8", "sub_live", tier="pro")

		await bs._handle_subscription_deleted(test_db, {"id": "sub_stray", "customer": "cus_h8"})
		obj = self._sub_obj("cus_h8", "price_pro_test", status="canceled")
		obj["id"] = "sub_stray"
		await bs._handle_subscription_updated(test_db, obj)

		await test_db.refresh(sub)
		assert sub.tier == "pro"
		assert sub.status == "active"

		await bs._handle_subscription_deleted(test_db, {"id": "sub_live", "customer": "cus_h8"})
		await test_db.refresh(sub)
		assert sub.tier == "free"
		assert sub.status == "canceled"

	@pytest.mark.asyncio
	async def test_a_late_active_event_does_not_restore_an_ended_plan(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_late", "sub_hook", tier="pro")
		await bs._handle_subscription_deleted(test_db, {"id": "sub_hook", "customer": "cus_late"})

		await bs._handle_subscription_updated(test_db, self._sub_obj("cus_late", "price_pro_test"))

		await test_db.refresh(sub)
		assert sub.tier == "free"
		assert sub.status == "canceled"

	@pytest.mark.asyncio
	async def test_after_a_plan_ends_a_new_subscription_is_taken_up(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		bs = _enable_fake_stripe_sdk(monkeypatch)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_h9", "sub_old", tier="pro")
		await bs._handle_subscription_deleted(test_db, {"id": "sub_old", "customer": "cus_h9"})
		obj = self._sub_obj("cus_h9", "price_creator_test", unit_amount=2500)
		obj["id"] = "sub_new"

		await bs._handle_subscription_updated(test_db, obj)

		await test_db.refresh(sub)
		assert sub.stripe_subscription_id == "sub_new"
		assert sub.tier == "creator"

	@pytest.mark.asyncio
	async def test_webhook_applies_stripes_current_state_not_the_event(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""A late Pro event after a downgrade to Creator must not restore Pro:
		the subscription is read fresh from Stripe."""
		stale = {
			"type": "customer.subscription.updated",
			"data": {"object": self._sub_obj("cus_fresh", "price_pro_test")},
		}
		bs, _ = _enable_stripe(monkeypatch, MagicMock(return_value=stale))
		from src.config import settings
		monkeypatch.setattr(settings, "STRIPE_PRICE_CREATOR_MONTHLY", "price_creator_test", raising=False)
		monkeypatch.setattr(settings, "STRIPE_PRICE_PRO_MONTHLY", "price_pro_test", raising=False)
		bs._stripe_module.Subscription.retrieve = MagicMock(
			return_value=self._sub_obj("cus_fresh", "price_creator_test", unit_amount=2500)
		)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_fresh", "sub_hook", tier="creator")

		await bs.process_webhook(test_db, b"{}", "sig", "whsec_test")

		bs._stripe_module.Subscription.retrieve.assert_called_once_with("sub_hook")
		await test_db.refresh(sub)
		assert sub.tier == "creator"

	@pytest.mark.asyncio
	async def test_webhook_accepts_real_stripe_event_objects(
		self, test_db, client, monkeypatch: pytest.MonkeyPatch
	) -> None:
		"""stripe>=13 events are StripeObjects, not dicts; the handler must
		convert before reading them."""
		from stripe import StripeObject
		event = StripeObject.construct_from({
			"type": "customer.subscription.created",
			"data": {"object": self._sub_obj("cus_h6", "price_creator_test", unit_amount=2500)},
		}, "sk_test")
		bs, _ = _enable_stripe(monkeypatch, MagicMock(return_value=event))
		from src.config import settings
		monkeypatch.setattr(settings, "STRIPE_PRICE_CREATOR_MONTHLY", "price_creator_test", raising=False)
		_, _, sub = await _paid_user(test_db, client, bs, "cus_h6", None, tier=None)

		result = await bs.process_webhook(test_db, b"{}", "sig", "whsec_test")

		assert result["event_type"] == "customer.subscription.created"
		await test_db.refresh(sub)
		assert sub.tier == "creator"
