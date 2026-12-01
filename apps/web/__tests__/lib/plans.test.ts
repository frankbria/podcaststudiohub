import {
  chosenPlanId,
  formatMonthlyPrice,
  hasLiveSubscription,
  paidPlanActive,
  planAction, planFeatures,
  providerAllowed,
  type BillingOverview,
  type Plan,
} from "@/lib/plans"

const plans: Plan[] = [
  { id: "free", name: "Free", price_monthly: 0, minutes_per_month: 20, premium_voices: false, storage_gb: 1 },
  { id: "creator", name: "Creator", price_monthly: 25, minutes_per_month: 200, premium_voices: true, storage_gb: 10 },
  { id: "pro", name: "Pro", price_monthly: 49, minutes_per_month: 500, premium_voices: true, storage_gb: 50 },
]
const [free, creator, pro] = plans

function overview(
  tier: string,
  subscriptionId: string | null,
  providers?: string[] | "all",
  extra: { status?: string; auto_renew?: boolean } = {}
): BillingOverview {
  return {
    subscription: {
      tier,
      status: extra.status ?? "active",
      renewal_date: null,
      auto_renew: extra.auto_renew ?? true,
      stripe_subscription_id: subscriptionId,
    },
    usage: { minutes_used: 0, minutes_reserved: 0, minutes_limit: 20 },
    features: providers === undefined ? {} : { tts_providers: providers },
  }
}

describe("plan wording", () => {
  it("shows Free for a zero price and a monthly price otherwise", () => {
    expect(formatMonthlyPrice(free)).toBe("Free")
    expect(formatMonthlyPrice(creator)).toBe("$25/month")
  })

  it("names minutes, voices and storage from the catalog", () => {
    expect(planFeatures(free, 4)).toEqual(["20 audio minutes a month", "Standard voices", "1 GB of storage"])
    expect(planFeatures(pro, 4)[1]).toBe("Standard and premium ElevenLabs voices (a premium minute counts as 4)")
  })
})

describe("planAction", () => {
  it("sends a Free user to checkout for a paid plan", () => {
    expect(planAction(overview("free", null), plans, creator)).toEqual({ kind: "checkout", tier: "creator" })
  })

  it("marks the current plan", () => {
    expect(planAction(overview("pro", "sub_1"), plans, pro)).toEqual({ kind: "current" })
  })

  it("changes between paid plans in place, by price direction", () => {
    expect(planAction(overview("creator", "sub_1"), plans, pro)).toEqual({ kind: "change", tier: "pro", action: "upgrade" })
    expect(planAction(overview("pro", "sub_1"), plans, creator)).toEqual({
      kind: "change",
      tier: "creator",
      action: "downgrade",
    })
  })

  it("treats moving a paid plan to Free as a cancel", () => {
    expect(planAction(overview("pro", "sub_1"), plans, free)).toEqual({ kind: "cancel" })
  })

  it("uses checkout when a paid tier has no Stripe subscription", () => {
    expect(planAction(overview("creator", null), plans, pro)).toEqual({ kind: "checkout", tier: "pro" })
  })
})

describe("planAction around Stripe's own state", () => {
  it("changes an unpaid subscription in place rather than sending it to checkout", () => {
    // The API refuses a second checkout (409) while any subscription but a
    // canceled one exists; a change gets its "settle the invoice" answer.
    const unpaid = overview("free", "sub_1", undefined, { status: "past_due" })
    expect(hasLiveSubscription(unpaid)).toBe(true)
    expect(planAction(unpaid, plans, pro)).toEqual({ kind: "change", tier: "pro", action: "upgrade" })
  })

  it("sends a canceled subscription back through checkout", () => {
    const ended = overview("free", "sub_1", undefined, { status: "canceled" })
    expect(hasLiveSubscription(ended)).toBe(false)
    expect(planAction(ended, plans, creator)).toEqual({ kind: "checkout", tier: "creator" })
  })

  it("offers to keep a paid plan that is scheduled to switch to Free", () => {
    const leaving = overview("pro", "sub_1", undefined, { auto_renew: false })
    expect(planAction(leaving, plans, pro)).toEqual({ kind: "keep", tier: "pro" })
  })
})

describe("an unpaid subscription already moved to Free", () => {
  it("can be ended now from the Free card", () => {
    const unpaid = overview("free", "sub_1", undefined, { status: "past_due" })
    expect(planAction(unpaid, plans, free)).toEqual({ kind: "end" })
  })

  it("stops renewing first when Stripe shows the subscription active", () => {
    expect(planAction(overview("free", "sub_1"), plans, free)).toEqual({ kind: "stop" })
    expect(planAction(overview("free", "sub_1", undefined, { status: "trialing" }), plans, free)).toEqual({ kind: "stop" })
  })

  it("can still end an active one whose renewal is off, as a voided invoice leaves it", () => {
    // Stripe can show "active" after the unpaid invoice was voided and the
    // cancel failed; the API refuses to end one that is really paid.
    expect(planAction(overview("free", "sub_1", undefined, { auto_renew: false }), plans, free)).toEqual({ kind: "end" })
  })

  it("is not a paid plan in force", () => {
    expect(paidPlanActive(overview("free", "sub_1", undefined, { status: "past_due" }))).toBe(false)
    expect(paidPlanActive(overview("pro", "sub_1", undefined, { status: "past_due" }))).toBe(false)
    expect(paidPlanActive(overview("pro", "sub_1"))).toBe(true)
    expect(paidPlanActive(overview("pro", null))).toBe(false)
  })
})

describe("chosenPlanId", () => {
  it("accepts a plan id and rejects anything else", () => {
    expect(chosenPlanId("pro")).toBe("pro")
    expect(chosenPlanId(null)).toBeNull()
    expect(chosenPlanId("//evil.example")).toBeNull()
    expect(chosenPlanId("Pro")).toBeNull()
  })
})

describe("providerAllowed", () => {
  it("allows everything before the plan loads", () => {
    expect(providerAllowed(null, "elevenlabs")).toBe(true)
  })

  it("follows the plan's voice list", () => {
    expect(providerAllowed(overview("free", null, ["openai", "edge"]), "elevenlabs")).toBe(false)
    expect(providerAllowed(overview("pro", "sub_1", ["openai", "elevenlabs"]), "elevenlabs")).toBe(true)
    expect(providerAllowed(overview("pro", "sub_1", "all"), "elevenlabs")).toBe(true)
  })
})
