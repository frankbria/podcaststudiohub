"""Pydantic schemas for billing and subscription endpoints"""

from datetime import datetime, date
from decimal import Decimal
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Subscription schemas
# ---------------------------------------------------------------------------


class SubscriptionResponse(BaseModel):
	"""Current subscription details"""

	tier: str
	status: str
	price_monthly: Optional[Decimal]
	currency: str
	billing_cycle_start: Optional[datetime]
	billing_cycle_end: Optional[datetime]
	renewal_date: Optional[datetime]
	auto_renew: bool
	stripe_customer_id: Optional[str]
	stripe_subscription_id: Optional[str]

	model_config = {"from_attributes": True}


class UsageSummary(BaseModel):
	"""Usage summary for the current billing period"""

	minutes_used: int
	minutes_reserved: int
	minutes_limit: Optional[int]
	episodes_created: int
	episodes_limit: Optional[int]
	storage_bytes: int
	storage_limit_bytes: Optional[int]
	api_calls: int
	api_calls_limit: Optional[int]


class OverageInfo(BaseModel):
	"""Overage charge information"""

	charges: Decimal
	estimated_next_bill: Optional[Decimal]


class BillingOverviewResponse(BaseModel):
	"""Full billing overview: subscription + usage + features"""

	subscription: SubscriptionResponse
	usage: UsageSummary
	features: Dict[str, Any]
	overage: OverageInfo


# ---------------------------------------------------------------------------
# Public plan catalog
# ---------------------------------------------------------------------------


class PlanInfo(BaseModel):
	"""One self-serve plan as the pricing page shows it."""

	id: str
	name: str
	price_monthly: int
	minutes_per_month: int
	premium_voices: bool
	storage_gb: int


class PlansResponse(BaseModel):
	"""The plans anyone can sign up for, cheapest first."""

	plans: List[PlanInfo]
	# A premium-voice audio minute draws this many minutes of allowance.
	premium_minute_multiplier: int


# ---------------------------------------------------------------------------
# Checkout schemas
# ---------------------------------------------------------------------------


class CheckoutRequest(BaseModel):
	"""Request to create a Stripe checkout session"""

	tier: str = Field(..., pattern="^(creator|pro|enterprise)$")
	return_url: Optional[str] = None


class CheckoutResponse(BaseModel):
	"""Stripe checkout session response"""

	checkout_url: str


# ---------------------------------------------------------------------------
# Subscription update schemas
# ---------------------------------------------------------------------------


class SubscriptionUpdateRequest(BaseModel):
	"""Request to upgrade, downgrade, keep, or cancel a subscription"""

	# "keep" undoes a scheduled switch to Free and never changes the plan.
	action: str = Field(..., pattern="^(upgrade|downgrade|keep|cancel)$")
	tier: Optional[str] = Field(None, pattern="^(free|creator|pro|enterprise)$")
	at_period_end: bool = True
	# Cancel only while Stripe still shows the subscription unpaid.
	only_if_unpaid: bool = False
	# The Stripe subscription the page showed; a cancel or keep is refused when the
	# account's subscription has since been replaced by another.
	subscription_id: Optional[str] = Field(None, max_length=255)


# ---------------------------------------------------------------------------
# Usage detail schemas
# ---------------------------------------------------------------------------


class UsageMetric(BaseModel):
	"""Single usage metric with limit and percentage"""

	count: int
	limit: Optional[int]
	percent: Optional[float]


class StorageMetric(BaseModel):
	"""Storage usage metric"""

	bytes: int
	limit_bytes: Optional[int]
	gb: float
	limit_gb: Optional[float]
	percent: Optional[float]


class OverageLineItem(BaseModel):
	"""A single overage charge line item"""

	description: str
	quantity: float
	unit_cost: Decimal
	total: Decimal


class OverageCharges(BaseModel):
	"""Overage charges breakdown"""

	total: Decimal
	line_items: List[OverageLineItem]


class UsagePeriod(BaseModel):
	"""Usage period start/end dates"""

	start: date
	end: date


class UsageDetailResponse(BaseModel):
	"""Detailed usage breakdown for a billing period"""

	period: UsagePeriod
	usage: Dict[str, Any]
	overage_charges: OverageCharges
