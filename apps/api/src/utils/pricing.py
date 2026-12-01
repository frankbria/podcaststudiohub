"""Pricing tier configuration for the billing system.

Plans are metered in **audio minutes** (pricing review, 2026-11-30): what an
episode costs us scales with its length and its voice, not with the number of
episodes. A standard-voice minute costs about $0.022 all-in (script + Gemini or
OpenAI speech); an ElevenLabs minute costs about $0.087, roughly four times as
much, so a premium-voice minute draws ``PREMIUM_MINUTE_MULTIPLIER`` minutes of
allowance.

``tts_providers`` uses the engine's provider names (``src/engine/tts/factory.py``)
and is enforced when generation starts (``usage_service.check_tts_provider``).
"""

import math
from typing import Any, Dict, Optional, Union

# Every voice backend the engine has, split by what a minute of it costs us.
STANDARD_TTS_PROVIDERS = ["openai", "gemini", "gemini_multi", "edge"]
PREMIUM_TTS_PROVIDERS = ["elevenlabs"]
ALL_TTS_PROVIDERS = STANDARD_TTS_PROVIDERS + PREMIUM_TTS_PROVIDERS

# A premium-voice minute counts as this many minutes of allowance.
PREMIUM_MINUTE_MULTIPLIER = 4

# Speaking rate used to estimate an episode's length from its script target
# (ConversationConfig.word_count) before anything is generated.
WORDS_PER_MINUTE = 150

# The engine's default script target when an episode has no template.
DEFAULT_WORD_COUNT = 2000

PRICING_TIERS: Dict[str, Dict[str, Any]] = {
	"free": {
		"name": "Free",
		"price_monthly": 0,
		"features": {
			"minutes_per_month": 20,
			# Episodes cost nothing until generated; this only bounds drafts.
			"episodes_per_month": 10,
			"storage_gb": 1,
			"api_calls_per_month": 3000,
			"concurrent_generations": 1,
			"tts_providers": STANDARD_TTS_PROVIDERS,
			"distribution_targets": 1,
			"team_members": 1,
		},
	},
	"creator": {
		"name": "Creator",
		"price_monthly": 25,
		"features": {
			"minutes_per_month": 200,
			"episodes_per_month": 100,
			"storage_gb": 10,
			"api_calls_per_month": 100000,
			"concurrent_generations": 2,
			"tts_providers": ALL_TTS_PROVIDERS,
			"distribution_targets": 3,
			"team_members": 1,
		},
	},
	"pro": {
		"name": "Pro",
		"price_monthly": 49,
		"features": {
			"minutes_per_month": 500,
			"episodes_per_month": 300,
			"storage_gb": 50,
			"api_calls_per_month": 300000,
			"concurrent_generations": 5,
			"tts_providers": ALL_TTS_PROVIDERS,
			"distribution_targets": 5,
			"team_members": 3,
		},
	},
	"enterprise": {
		"name": "Enterprise",
		"price_monthly": None,  # Custom pricing
		"features": {
			"minutes_per_month": None,  # unlimited
			"episodes_per_month": None,  # unlimited
			"storage_gb": None,  # unlimited
			"api_calls_per_month": None,  # unlimited
			"concurrent_generations": 50,
			"tts_providers": "all",
			"distribution_targets": None,  # unlimited
			"team_members": None,  # unlimited
		},
	},
}

# Tiers bought through Stripe Checkout. Each needs a STRIPE_PRICE_<TIER>_MONTHLY
# price id in settings; Enterprise is sold by hand.
PAID_SELF_SERVE_TIERS = ("creator", "pro")

# Plans listed on the public pricing page, cheapest first.
PUBLIC_TIERS = ("free",) + PAID_SELF_SERVE_TIERS


def public_plans() -> list[Dict[str, Any]]:
	"""The plan catalog the pricing page and the in-app plan page show.

	Read from ``PRICING_TIERS`` so the pages can never drift from what the
	backend enforces. Only limits the backend enforces are listed: minutes,
	voices and storage. Concurrency, seats and distribution targets are not
	enforced yet, so they are not advertised.
	"""
	plans = []
	for tier in PUBLIC_TIERS:
		config = PRICING_TIERS[tier]
		features = config["features"]
		providers = features["tts_providers"]
		plans.append(
			{
				"id": tier,
				"name": config["name"],
				"price_monthly": config["price_monthly"],
				"minutes_per_month": features["minutes_per_month"],
				"premium_voices": providers == "all"
				or any(p in providers for p in PREMIUM_TTS_PROVIDERS),
				"storage_gb": features["storage_gb"],
			}
		)
	return plans


# Minutes are a hard cap (generation is refused past it), so the only metered
# overage is storage.
OVERAGE_PRICING: Dict[str, float] = {
	"cost_per_gb_per_month": 0.50,
}


def get_tier_features(tier: str) -> Dict[str, Any]:
	"""Return feature limits for a given tier."""
	tier_config = PRICING_TIERS.get(tier, PRICING_TIERS["free"])
	return tier_config["features"]


def get_tier_limit(tier: str, resource: str) -> Union[int, None]:
	"""Return the limit for a resource in a tier. None = unlimited."""
	features = get_tier_features(tier)
	return features.get(resource)


def is_unlimited(tier: str, resource: str) -> bool:
	"""Return True if the resource is unlimited for the tier."""
	return get_tier_limit(tier, resource) is None


def is_tts_provider_allowed(tier: str, provider: str) -> bool:
	"""Return True when the tier may generate with this voice provider."""
	allowed = get_tier_features(tier).get("tts_providers", STANDARD_TTS_PROVIDERS)
	return allowed == "all" or provider in allowed


def minute_multiplier(provider: Optional[str]) -> int:
	"""Allowance minutes drawn per audio minute with this voice provider."""
	return PREMIUM_MINUTE_MULTIPLIER if provider in PREMIUM_TTS_PROVIDERS else 1


# Voice speed bounds accepted for a TTS configuration (schemas.tts_configuration).
MIN_VOICE_SPEED = 0.25
MAX_VOICE_SPEED = 4.0


# Backends that apply a configured ``speed`` (engine.tts.openai); the others
# ignore the key, so it must not change their estimate.
SPEED_AWARE_TTS_PROVIDERS = ("openai",)


def voice_speed(provider: Optional[str], config: Any) -> Optional[Any]:
	"""The speaking-rate multiplier a voice configuration applies, if any."""
	if provider not in SPEED_AWARE_TTS_PROVIDERS or not isinstance(config, dict):
		return None
	return config.get("speed")


def estimated_billable_minutes(
	word_count: Optional[int], provider: Optional[str], speed: Optional[float] = None
) -> int:
	"""Allowance minutes to hold for an episode before it is generated.

	``speed`` is the voice's speaking-rate multiplier where the configuration
	sets one: at 0.5 the same script takes twice as long to say.
	"""
	words = word_count if word_count and word_count > 0 else DEFAULT_WORD_COUNT
	try:
		rate = float(speed) if speed is not None else 1.0
	except (TypeError, ValueError):
		rate = 1.0
	if not math.isfinite(rate):  # float() accepts "nan" and "inf"
		rate = 1.0
	rate = min(max(rate, MIN_VOICE_SPEED), MAX_VOICE_SPEED)
	audio_minutes = math.ceil(words / (WORDS_PER_MINUTE * rate))
	return max(1, audio_minutes) * minute_multiplier(provider)


def billable_minutes_for_duration(duration_seconds: float, provider: Optional[str]) -> int:
	"""Allowance minutes for a finished episode: started minutes × the multiplier."""
	audio_minutes = max(1, math.ceil(max(0.0, float(duration_seconds)) / 60))
	return audio_minutes * minute_multiplier(provider)
