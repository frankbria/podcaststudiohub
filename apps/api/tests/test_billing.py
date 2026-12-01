"""
Integration tests for the /billing endpoints.
"""

import pytest
from uuid import uuid4

from httpx import AsyncClient


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def register_and_login(client, email=None):
	"""Register a new user and return auth headers."""
	if email is None:
		email = f"test_{uuid4()}@example.com"
	response = await client.post("/auth/register", json={
		"email": email,
		"password": "SecurePass123!",
		"full_name": "Test User",
	})
	assert response.status_code == 201, response.text
	token = response.json()["access_token"]
	return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Authentication guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_subscription_requires_auth(client):
	response = await client.get("/billing/subscription")
	assert response.status_code == 401


@pytest.mark.asyncio
async def test_create_checkout_requires_auth(client):
	response = await client.post("/billing/checkout", json={"tier": "pro"})
	assert response.status_code == 401


@pytest.mark.asyncio
async def test_update_subscription_requires_auth(client):
	response = await client.patch("/billing/subscription", json={"action": "cancel"})
	assert response.status_code == 401


@pytest.mark.asyncio
async def test_get_usage_requires_auth(client):
	response = await client.get("/billing/usage")
	assert response.status_code == 401


# ---------------------------------------------------------------------------
# GET /billing/plans — public catalog
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plans_are_public_and_match_the_launch_pricing(client):
	"""The pricing page reads this without a sign-in; it must show what billing enforces."""
	response = await client.get("/billing/plans")
	assert response.status_code == 200, response.text
	body = response.json()
	assert body["premium_minute_multiplier"] == 4
	plans = {p["id"]: p for p in body["plans"]}
	assert [p["id"] for p in body["plans"]] == ["free", "creator", "pro"]
	assert (plans["free"]["price_monthly"], plans["free"]["minutes_per_month"]) == (0, 20)
	assert (plans["creator"]["price_monthly"], plans["creator"]["minutes_per_month"]) == (25, 200)
	assert (plans["pro"]["price_monthly"], plans["pro"]["minutes_per_month"]) == (49, 500)
	assert plans["free"]["premium_voices"] is False
	assert plans["creator"]["premium_voices"] is True
	assert plans["pro"]["premium_voices"] is True


# ---------------------------------------------------------------------------
# GET /billing/subscription — overview
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_subscription_new_user_defaults_to_free(client):
	"""New users should get a free-tier subscription auto-created."""
	headers = await register_and_login(client)
	response = await client.get("/billing/subscription", headers=headers)
	assert response.status_code == 200
	data = response.json()
	assert data["subscription"]["tier"] == "free"
	assert data["subscription"]["status"] == "active"
	assert "usage" in data
	assert "features" in data
	assert "overage" in data


@pytest.mark.asyncio
async def test_get_subscription_usage_starts_at_zero(client):
	"""New user has no episodes; api_calls reflect boundary metering (#297).

	Since wiring up usage metering, every authenticated request is counted — so
	this very `GET /billing/subscription` increments api_calls. episodes_created
	stays 0 because no episode has been created.
	"""
	headers = await register_and_login(client)
	response = await client.get("/billing/subscription", headers=headers)
	assert response.status_code == 200
	data = response.json()
	assert data["usage"]["episodes_created"] == 0
	assert data["usage"]["api_calls"] >= 1


@pytest.mark.asyncio
async def test_get_subscription_free_tier_features(client):
	"""Free tier: 20 plan minutes, 10 draft episodes, standard voices only."""
	headers = await register_and_login(client)
	response = await client.get("/billing/subscription", headers=headers)
	assert response.status_code == 200
	data = response.json()
	assert data["usage"]["minutes_limit"] == 20
	assert data["usage"]["minutes_used"] == 0
	assert data["usage"]["episodes_limit"] == 10
	assert "elevenlabs" not in data["features"]["tts_providers"]
	assert data["usage"]["storage_limit_bytes"] == 1 * 1024 ** 3


# ---------------------------------------------------------------------------
# POST /billing/checkout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_checkout_creates_session_for_pro(client):
	"""Should return a checkout URL for pro tier."""
	headers = await register_and_login(client)
	response = await client.post("/billing/checkout", headers=headers, json={"tier": "pro"})
	assert response.status_code == 201
	data = response.json()
	assert "checkout_url" in data
	assert "pro" in data["checkout_url"] or "stripe.com" in data["checkout_url"]


@pytest.mark.asyncio
async def test_checkout_returns_503_in_production_without_stripe(client, monkeypatch):
	"""In production with Stripe unconfigured, checkout must fail closed, not
	return a dead mock URL (issue #298)."""
	from src.config import settings

	monkeypatch.setattr(settings, "ENVIRONMENT", "production")
	headers = await register_and_login(client)
	response = await client.post("/billing/checkout", headers=headers, json={"tier": "pro"})
	assert response.status_code == 503
	assert "mock" not in response.text


@pytest.mark.asyncio
async def test_checkout_rejects_free_tier(client):
	"""Free tier is not valid for checkout (it's the default)."""
	headers = await register_and_login(client)
	response = await client.post("/billing/checkout", headers=headers, json={"tier": "free"})
	assert response.status_code == 422  # validation error from pydantic pattern


@pytest.mark.asyncio
async def test_checkout_rejects_unknown_tier(client):
	"""Unknown tiers should fail validation."""
	headers = await register_and_login(client)
	response = await client.post("/billing/checkout", headers=headers, json={"tier": "gold"})
	assert response.status_code == 422


# ---------------------------------------------------------------------------
# PATCH /billing/subscription — upgrade/downgrade/cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upgrade_subscription_to_pro(client):
	"""Should upgrade user to pro tier."""
	headers = await register_and_login(client)
	response = await client.patch(
		"/billing/subscription",
		headers=headers,
		json={"action": "upgrade", "tier": "pro"},
	)
	assert response.status_code == 200
	data = response.json()
	assert data["tier"] == "pro"
	assert data["status"] == "active"


@pytest.mark.asyncio
async def test_downgrade_subscription_to_free(client):
	"""Should downgrade back to free tier."""
	headers = await register_and_login(client)
	# First upgrade
	await client.patch(
		"/billing/subscription",
		headers=headers,
		json={"action": "upgrade", "tier": "pro"},
	)
	# Then downgrade
	response = await client.patch(
		"/billing/subscription",
		headers=headers,
		json={"action": "downgrade", "tier": "free"},
	)
	assert response.status_code == 200
	data = response.json()
	assert data["tier"] == "free"


@pytest.mark.asyncio
async def test_keep_only_keeps_the_plan_already_held(client):
	"""keep never changes the plan: it refuses a plan other than the current one."""
	headers = await register_and_login(client)
	await client.patch("/billing/subscription", headers=headers, json={"action": "upgrade", "tier": "creator"})

	refused = await client.patch("/billing/subscription", headers=headers, json={"action": "keep", "tier": "pro"})
	assert refused.status_code == 409

	kept = await client.patch("/billing/subscription", headers=headers, json={"action": "keep", "tier": "creator"})
	assert kept.status_code == 200
	assert kept.json()["tier"] == "creator"


@pytest.mark.asyncio
async def test_cancel_subscription_at_period_end(client):
	"""Cancel at period end should set auto_renew=False."""
	headers = await register_and_login(client)
	response = await client.patch(
		"/billing/subscription",
		headers=headers,
		json={"action": "cancel", "at_period_end": True},
	)
	assert response.status_code == 200
	data = response.json()
	assert data["auto_renew"] is False


@pytest.mark.asyncio
async def test_cancel_naming_another_subscription_is_refused(client):
	"""A page that showed a different Stripe subscription can't cancel this one."""
	headers = await register_and_login(client)
	response = await client.patch(
		"/billing/subscription",
		headers=headers,
		json={"action": "cancel", "at_period_end": True, "subscription_id": "sub_from_an_old_page"},
	)
	assert response.status_code == 409
	overview = await client.get("/billing/subscription", headers=headers)
	assert overview.json()["subscription"]["auto_renew"] is True


@pytest.mark.asyncio
async def test_cancel_naming_no_subscription_goes_ahead_when_there_is_none(client):
	"""A page that showed no Stripe subscription can cancel while there still is none."""
	headers = await register_and_login(client)
	response = await client.patch(
		"/billing/subscription",
		headers=headers,
		json={"action": "cancel", "at_period_end": True, "subscription_id": None},
	)
	assert response.status_code == 200
	assert response.json()["auto_renew"] is False


@pytest.mark.asyncio
async def test_cancel_subscription_immediately(client):
	"""Immediate cancel should set status to canceled."""
	headers = await register_and_login(client)
	response = await client.patch(
		"/billing/subscription",
		headers=headers,
		json={"action": "cancel", "at_period_end": False},
	)
	assert response.status_code == 200
	data = response.json()
	assert data["status"] == "canceled"


@pytest.mark.asyncio
async def test_upgrade_without_tier_returns_error(client):
	"""Upgrade action requires tier field."""
	headers = await register_and_login(client)
	response = await client.patch(
		"/billing/subscription",
		headers=headers,
		json={"action": "upgrade"},
	)
	assert response.status_code == 400


@pytest.mark.asyncio
async def test_unknown_action_returns_error(client):
	"""Unknown action should return 400."""
	headers = await register_and_login(client)
	response = await client.patch(
		"/billing/subscription",
		headers=headers,
		json={"action": "freeze"},
	)
	assert response.status_code == 422


# ---------------------------------------------------------------------------
# GET /billing/usage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_usage_returns_period_and_metrics(client):
	"""Usage endpoint should return period and metric breakdown."""
	headers = await register_and_login(client)
	response = await client.get("/billing/usage", headers=headers)
	assert response.status_code == 200
	data = response.json()
	assert "period" in data
	assert "start" in data["period"]
	assert "end" in data["period"]
	assert "usage" in data
	assert "episodes" in data["usage"]
	assert "storage" in data["usage"]
	assert "api_calls" in data["usage"]
	assert "overage_charges" in data


@pytest.mark.asyncio
async def test_get_usage_episodes_count_is_zero_initially(client):
	headers = await register_and_login(client)
	response = await client.get("/billing/usage", headers=headers)
	assert response.status_code == 200
	data = response.json()
	assert data["usage"]["episodes"]["count"] == 0
	assert data["usage"]["episodes"]["limit"] == 10  # free tier draft limit
	assert data["usage"]["minutes"] == {"count": 0, "reserved": 0, "limit": 20, "percent": 0.0}


@pytest.mark.asyncio
async def test_get_usage_free_tier_percentages(client):
	"""Free tier usage should show percent as 0.0 when no usage."""
	headers = await register_and_login(client)
	response = await client.get("/billing/usage", headers=headers)
	assert response.status_code == 200
	data = response.json()
	assert data["usage"]["episodes"]["percent"] == 0.0


# ---------------------------------------------------------------------------
# POST /billing/webhooks/stripe — public endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stripe_webhook_no_auth_required(client):
	"""Webhook endpoint should not require auth."""
	import json
	payload = json.dumps({
		"type": "customer.subscription.updated",
		"data": {"object": {"id": "sub_test", "customer": "cus_test", "status": "active"}},
	}).encode()
	response = await client.post(
		"/billing/webhooks/stripe",
		content=payload,
		headers={"Content-Type": "application/json"},
	)
	# Should not return 401; returns 200 with ignored/processed status
	assert response.status_code == 200


@pytest.mark.asyncio
async def test_stripe_webhook_returns_status(client):
	"""Webhook should return a status field in response."""
	import json
	payload = json.dumps({
		"type": "customer.subscription.deleted",
		"data": {"object": {"customer": "cus_nonexistent"}},
	}).encode()
	response = await client.post(
		"/billing/webhooks/stripe",
		content=payload,
		headers={"Content-Type": "application/json"},
	)
	assert response.status_code == 200
	data = response.json()
	assert "status" in data


# ---------------------------------------------------------------------------
# Unit tests for pricing config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pricing_config_free_tier():
	"""Free tier: 20 plan minutes and 10 draft episodes a month."""
	from src.utils.pricing import get_tier_limit, is_unlimited
	assert get_tier_limit("free", "minutes_per_month") == 20
	assert get_tier_limit("free", "episodes_per_month") == 10
	assert is_unlimited("free", "episodes_per_month") is False


@pytest.mark.asyncio
async def test_pricing_config_enterprise_unlimited():
	"""Enterprise tier should have unlimited episodes."""
	from src.utils.pricing import get_tier_limit, is_unlimited
	assert get_tier_limit("enterprise", "episodes_per_month") is None
	assert is_unlimited("enterprise", "episodes_per_month") is True


@pytest.mark.asyncio
async def test_pricing_config_pro_tier():
	"""Pro tier: 500 plan minutes a month."""
	from src.utils.pricing import get_tier_limit
	assert get_tier_limit("pro", "minutes_per_month") == 500
	assert get_tier_limit("pro", "episodes_per_month") == 300
	assert get_tier_limit("pro", "storage_gb") == 50


@pytest.mark.asyncio
async def test_stripe_webhook_rejects_missing_signature_when_enabled(
	client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
	"""Issue #216: with billing enabled + secret configured, a request without a
	Stripe-Signature header is rejected with 400 — never parsed unsigned."""
	import types
	import src.services.billing_service as bs
	from src.config import settings

	# Enable billing with a fake stripe module (the real one isn't installed).
	fake = types.SimpleNamespace(
		api_key=None,
		Webhook=types.SimpleNamespace(construct_event=lambda *a, **k: {}),
		error=types.SimpleNamespace(SignatureVerificationError=type("E", (Exception,), {})),
	)
	monkeypatch.setattr(bs, "_STRIPE_AVAILABLE", True)
	monkeypatch.setattr(bs, "_stripe_module", fake)
	monkeypatch.setattr(bs, "_get_stripe_key", lambda: "sk_test_fake")
	monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_test", raising=False)

	import json
	payload = json.dumps({"type": "customer.subscription.updated", "data": {"object": {}}}).encode()
	response = await client.post(
		"/billing/webhooks/stripe",
		content=payload,
		headers={"Content-Type": "application/json"},  # no stripe-signature header
	)
	assert response.status_code == 400
