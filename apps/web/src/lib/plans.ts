/**
 * Plan catalog shared by the public pricing page and the in-app plan page.
 *
 * The numbers come from the API's GET /billing/plans, which reads the same
 * table billing enforces (apps/api/src/utils/pricing.py), so neither page can
 * drift from what a plan actually allows. Nothing here hard-codes a price.
 */

export interface Plan {
  id: string
  name: string
  price_monthly: number
  minutes_per_month: number
  premium_voices: boolean
  storage_gb: number
}

export interface PlansResponse {
  plans: Plan[]
  premium_minute_multiplier: number
}

/** The subset of GET /billing/subscription the plan page reads. */
export interface BillingOverview {
  subscription: {
    tier: string
    status: string
    renewal_date: string | null
    auto_renew: boolean
    stripe_subscription_id: string | null
  }
  usage: {
    minutes_used: number
    minutes_reserved: number
    minutes_limit: number | null
  }
  features: {
    tts_providers?: string[] | "all"
  }
}

export const PREMIUM_VOICE_PROVIDERS = ["elevenlabs"]

export function formatMonthlyPrice(plan: Plan): string {
  return plan.price_monthly === 0 ? "Free" : `$${plan.price_monthly}/month`
}

/** Feature lines for a plan card, worded the same on both pages. */
export function planFeatures(plan: Plan, multiplier: number): string[] {
  return [
    `${plan.minutes_per_month} audio minutes a month`,
    plan.premium_voices
      ? `Standard and premium ElevenLabs voices (a premium minute counts as ${multiplier})`
      : "Standard voices",
    `${plan.storage_gb} GB of storage`,
  ]
}

/** True when the plan behind this overview may generate with the provider. */
export function providerAllowed(overview: BillingOverview | null, provider: string): boolean {
  // Before the plan has loaded, allow the pick: the server refuses a voice the
  // plan lacks when generation starts, so this is guidance, not enforcement.
  if (!overview) return true
  const allowed = overview.features?.tts_providers
  if (allowed === undefined || allowed === "all") return true
  return allowed.includes(provider)
}

/**
 * True when the account holds a Stripe subscription the API still counts as
 * live (any status but canceled). It mirrors the API's own test, so the page
 * never sends someone with an unpaid or paused subscription to Checkout,
 * which the API refuses with 409; a plan change there gets the API's
 * "settle the unpaid invoice" answer instead.
 */
export function hasLiveSubscription(overview: BillingOverview): boolean {
  return overview.subscription.stripe_subscription_id !== null && overview.subscription.status !== "canceled"
}

/** True once a checkout has taken effect: a paid plan on a subscription in good standing. */
export function paidPlanActive(overview: BillingOverview): boolean {
  return hasLiveSubscription(overview) && overview.subscription.status === "active" && overview.subscription.tier !== "free"
}

/** A plan id carried in a URL (?plan=pro), or null when it isn't one. */
export function chosenPlanId(value: string | null): string | null {
  return value !== null && /^[a-z]{1,32}$/.test(value) ? value : null
}

// Stripe statuses the API treats as a paid period (its _PAID_STATUSES).
const PAID_STATUSES = ["active", "trialing"]

export type PlanAction =
  | { kind: "current" }
  | { kind: "keep"; tier: string }
  | { kind: "checkout"; tier: string }
  | { kind: "change"; tier: string; action: "upgrade" | "downgrade" }
  | { kind: "cancel" }
  | { kind: "end" }
  | { kind: "stop" }

/**
 * What choosing `target` does for someone on `overview`'s plan, mirroring the
 * API: a first paid plan goes through Stripe Checkout; a change between paid
 * plans is a PATCH; moving to Free cancels at the end of the period, and
 * choosing the current paid plan again before then keeps it. An account
 * already moved to Free while Stripe still holds its unpaid subscription can
 * end that subscription now, since it grants nothing. One on Free whose
 * subscription Stripe shows as active first stops it renewing, then can try
 * to end it now, which the API allows only if it turns out unpaid.
 */
export function planAction(overview: BillingOverview, plans: Plan[], target: Plan): PlanAction {
  const current = overview.subscription.tier
  const live = hasLiveSubscription(overview)
  if (current === target.id) {
    if (target.price_monthly === 0 && live) {
      if (!PAID_STATUSES.includes(overview.subscription.status)) return { kind: "end" }
      // Once renewal is off, ending it now is still offered: Stripe also
      // shows "active" for a subscription whose unpaid invoice was voided
      // and whose cancel then failed, and the API refuses (409) to end one
      // that is really paid.
      return overview.subscription.auto_renew ? { kind: "stop" } : { kind: "end" }
    }
    const switchingToFree = live && !overview.subscription.auto_renew && target.price_monthly > 0
    return switchingToFree ? { kind: "keep", tier: target.id } : { kind: "current" }
  }
  if (target.price_monthly === 0) return { kind: "cancel" }
  if (!live) return { kind: "checkout", tier: target.id }
  const currentPrice = plans.find((p) => p.id === current)?.price_monthly ?? 0
  return {
    kind: "change",
    tier: target.id,
    action: target.price_monthly > currentPrice ? "upgrade" : "downgrade",
  }
}
