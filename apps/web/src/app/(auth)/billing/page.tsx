"use client"

import { Suspense, useCallback, useEffect, useRef, useState } from "react"
import { useSearchParams } from "next/navigation"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card"
import { Progress } from "@/components/ui/progress"
import { extractApiErrorDetail } from "@/lib/api-error"
import { showErrorToast, showSuccessToast, showWarningToast } from "@/lib/toast"
import {
  chosenPlanId,
  formatMonthlyPrice,
  hasLiveSubscription,
  paidPlanActive,
  planAction,
  planFeatures,
  type BillingOverview,
  type Plan,
  type PlanAction,
  type PlansResponse,
} from "@/lib/plans"

// Stripe sends the browser back before its webhook has set the plan, so the
// page re-reads the plan until it shows the subscription, for up to a minute.
const CHECKOUT_POLL_MS = 3000
const CHECKOUT_POLL_ATTEMPTS = 20

// Backend calls go through the same-origin /api/proxy handler, which injects
// the bearer token server-side from the httpOnly cookie (#212).
async function loadBilling(): Promise<{ overview: BillingOverview; catalog: PlansResponse } | null> {
  try {
    const [overviewRes, plansRes] = await Promise.all([
      fetch("/api/proxy/billing/subscription"),
      fetch("/api/proxy/billing/plans"),
    ])
    if (!overviewRes.ok || !plansRes.ok) return null
    return {
      overview: (await overviewRes.json()) as BillingOverview,
      catalog: (await plansRes.json()) as PlansResponse,
    }
  } catch {
    return null
  }
}

// The API sends UTC timestamps, sometimes without an offset; a bare one would
// otherwise be read as the browser's local time and can land on the wrong day.
const HAS_OFFSET = /(Z|[+-]\d{2}:?\d{2})$/i

function formatDate(iso: string | null): string | null {
  if (!iso) return null
  const instant = new Date(HAS_OFFSET.test(iso) || !iso.includes("T") ? iso : `${iso}Z`)
  return instant.toLocaleDateString(undefined, { year: "numeric", month: "long", day: "numeric" })
}

function actionLabel(action: PlanAction, plan: Plan): string {
  switch (action.kind) {
    case "current":
      return "Current plan"
    case "keep":
      return `Keep ${plan.name}`
    case "cancel":
      return "Switch to Free"
    case "end":
      return "Cancel unpaid subscription"
    case "stop":
      return "Stop renewal"
    case "change":
      return action.action === "upgrade" ? `Upgrade to ${plan.name}` : `Switch to ${plan.name}`
    case "checkout":
      return `Choose ${plan.name}`
  }
}

function BillingContent() {
  const searchParams = useSearchParams()
  const [data, setData] = useState<{ overview: BillingOverview; catalog: PlansResponse } | null>(null)
  const [loading, setLoading] = useState(true)
  const [busyPlan, setBusyPlan] = useState<string | null>(null)

  // Reads can overlap (the first load, checkout polling, a refresh after a
  // plan change) and finish out of order. A successful read is shown only if
  // no later-started one has been shown already, so a slow early read can't
  // put back an older plan; a failed read never replaces a plan on screen.
  // A read counts as shown only when its caller shows it (show() returns
  // true), so one a cancelled effect discards can't hide a later failure.
  const startedReads = useRef(0)
  const shownRead = useRef(0)
  const loadLatest = useCallback(async () => {
    const read = ++startedReads.current
    const result = await loadBilling()
    const show = () => {
      if (result === null || read <= shownRead.current) return false
      shownRead.current = read
      return true
    }
    return { result, show }
  }, [])

  // A failure is worth saying only while nothing has been shown yet.
  const showFailure = useCallback(() => {
    if (shownRead.current > 0) return
    showErrorToast("Failed to load your plan")
    setLoading(false)
  }, [])

  const refresh = useCallback(async () => {
    const { result, show } = await loadLatest()
    if (!result) {
      // The plan already on screen stays; only the failure is reported.
      showErrorToast("Failed to load your plan")
      setLoading(false)
      return
    }
    if (!show()) return
    setData(result)
    setLoading(false)
  }, [loadLatest])

  useEffect(() => {
    let cancelled = false
    void loadLatest().then(({ result, show }) => {
      if (cancelled) return
      if (!result) return showFailure()
      if (!show()) return
      setData(result)
      setLoading(false)
    })
    return () => {
      cancelled = true
    }
  }, [loadLatest, showFailure])

  // Stripe sends the browser back here; the plan itself changes when Stripe's
  // webhook arrives, which can lag the redirect, so keep re-reading until the
  // subscription shows.
  const checkout = searchParams.get("checkout")
  useEffect(() => {
    if (checkout === "canceled") {
      showErrorToast("Checkout canceled. Your plan has not changed.")
      return
    }
    if (checkout !== "success") return
    showSuccessToast("Payment received. Your plan will update in a moment.")
    let cancelled = false
    let attempts = 0
    let timer: ReturnType<typeof setTimeout> | undefined
    const poll = async () => {
      attempts += 1
      const { result, show } = await loadLatest()
      if (cancelled) return
      if (result) {
        if (show()) {
          setData(result)
          setLoading(false)
        }
        // A subscription id alone isn't enough: an incomplete one arrives
        // before the payment settles and the paid plan is applied.
        if (paidPlanActive(result.overview)) return
      }
      if (attempts >= CHECKOUT_POLL_ATTEMPTS) {
        showWarningToast("Your plan hasn't updated yet. Reload this page in a minute to see it.")
        setLoading(false)
        return
      }
      timer = setTimeout(() => void poll(), CHECKOUT_POLL_MS)
    }
    timer = setTimeout(() => void poll(), CHECKOUT_POLL_MS)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [checkout, loadLatest])

  // A plan picked on the public pricing page before signing up.
  const picked = chosenPlanId(searchParams.get("plan"))

  const choose = async (plan: Plan, action: PlanAction) => {
    if (action.kind === "current") return
    // Without a Stripe subscription there is no billing period to wait out.
    const switchesLater = data !== null && hasLiveSubscription(data.overview)
    if (
      action.kind === "cancel" &&
      !window.confirm(switchesLater ? "Switch to Free at the end of your current billing period?" : "Switch to Free now?")
    )
      return
    if (
      action.kind === "end" &&
      !window.confirm("Cancel your unpaid subscription now? You'll stay on Free and won't be charged again.")
    )
      return
    if (
      action.kind === "stop" &&
      !window.confirm("Stop your subscription renewing? It ends at the end of the current billing period, and you won't be charged again.")
    )
      return
    setBusyPlan(plan.id)
    try {
      if (action.kind === "checkout") {
        const response = await fetch("/api/proxy/billing/checkout", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ tier: action.tier }),
        })
        const body = await response.json()
        if (!response.ok) {
          showErrorToast(extractApiErrorDetail(body, "Could not start checkout"))
          return
        }
        window.location.assign((body as { checkout_url: string }).checkout_url)
        return
      }
      // Choosing the current plan again undoes a scheduled switch to Free:
      // "keep" clears the cancellation, charges nothing, and is refused if
      // the plan changed elsewhere since this page loaded.
      // An unpaid subscription on Free ends now: it grants nothing to run out.
      // A paid one on Free stops renewing and ends with its period.
      // Every plan change names the subscription this page shows (null for none),
      // so it is refused if the account's subscription changed since the page loaded.
      const subscriptionRef = { subscription_id: data?.overview.subscription.stripe_subscription_id ?? null }
      const payload =
        action.kind === "end"
          ? { action: "cancel", at_period_end: false, only_if_unpaid: true, ...subscriptionRef }
          : action.kind === "cancel" || action.kind === "stop"
          ? { action: "cancel", at_period_end: true, ...subscriptionRef }
          : action.kind === "keep"
            ? { action: "keep", tier: action.tier, ...subscriptionRef }
            : { action: action.action, tier: action.tier, ...subscriptionRef }
      const response = await fetch("/api/proxy/billing/subscription", {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      })
      const body = await response.json()
      if (!response.ok) {
        showErrorToast(extractApiErrorDetail(body, "Could not change your plan"))
        return
      }
      showSuccessToast(
        action.kind === "end"
          ? "Your unpaid subscription is canceled."
          : action.kind === "stop"
          ? "Your subscription won't renew."
          : action.kind === "cancel"
          ? (body as { tier?: string }).tier === "free"
            ? "You're now on Free."
            : "Your plan will switch to Free at the end of this billing period."
          : action.kind === "keep"
            ? `You'll stay on ${plan.name}.`
            : `You're now on ${plan.name}.`
      )
      await refresh()
    } catch {
      showErrorToast("Could not change your plan: network error")
    } finally {
      setBusyPlan(null)
    }
  }

  if (loading) {
    return (
      <main id="main-content" className="max-w-5xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
        <p role="status" className="text-muted-foreground">Loading your plan…</p>
      </main>
    )
  }

  if (!data) {
    return (
      <main id="main-content" className="max-w-5xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
        <p role="status" className="text-muted-foreground">Your plan could not be loaded. Please try again.</p>
      </main>
    )
  }

  const { overview, catalog } = data
  const currentPlan = catalog.plans.find((p) => p.id === overview.subscription.tier)
  const { minutes_used, minutes_reserved, minutes_limit } = overview.usage
  const percent = minutes_limit ? Math.min(100, Math.round(((minutes_used + minutes_reserved) / minutes_limit) * 100)) : 0
  const endsOn = !overview.subscription.auto_renew ? formatDate(overview.subscription.renewal_date) : null
  const renewsOn = overview.subscription.auto_renew ? formatDate(overview.subscription.renewal_date) : null
  const pickedPlan = catalog.plans.find((p) => p.id === picked && p.id !== overview.subscription.tier)

  return (
    <main id="main-content" className="max-w-5xl mx-auto px-4 sm:px-6 lg:px-8 py-8 space-y-8">
      <div>
        <h1 className="text-2xl font-bold text-foreground">Plan and usage</h1>
        <p className="text-muted-foreground">
          You&apos;re on {currentPlan?.name ?? overview.subscription.tier}
          {renewsOn && overview.subscription.tier !== "free" ? `, renewing on ${renewsOn}` : ""}
          {endsOn && overview.subscription.tier !== "free" ? `, switching to Free on ${endsOn}` : ""}.
        </p>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Minutes this month</CardTitle>
          <CardDescription>
            {minutes_limit === null
              ? `${minutes_used} minutes used`
              : `${minutes_used} of ${minutes_limit} minutes used`}
            {minutes_reserved > 0 ? `, ${minutes_reserved} held for episodes being generated` : ""}
          </CardDescription>
        </CardHeader>
        {minutes_limit !== null && (
          <CardContent>
            <Progress value={percent} aria-label="Minutes used this month" />
            <p className="mt-2 text-sm text-muted-foreground">
              Minutes reset on the 1st of each month. A premium-voice minute counts as{" "}
              {catalog.premium_minute_multiplier}.
            </p>
          </CardContent>
        )}
      </Card>

      {pickedPlan && (
        <p role="status" className="text-sm text-foreground">
          You picked {pickedPlan.name}. Choose it below to continue.
        </p>
      )}

      <div className="grid gap-6 md:grid-cols-3">
        {catalog.plans.map((plan) => {
          const action = planAction(overview, catalog.plans, plan)
          const pendingFree = action.kind === "cancel" && endsOn !== null
          return (
            <Card
              key={plan.id}
              className={`flex flex-col${pickedPlan?.id === plan.id ? " ring-2 ring-primary" : ""}`}
            >
              <CardHeader>
                <CardTitle>{plan.name}</CardTitle>
                <CardDescription className="text-xl font-semibold text-foreground">
                  {formatMonthlyPrice(plan)}
                </CardDescription>
              </CardHeader>
              <CardContent className="flex-1">
                <ul className="space-y-2 text-sm text-muted-foreground">
                  {planFeatures(plan, catalog.premium_minute_multiplier).map((feature) => (
                    <li key={feature}>{feature}</li>
                  ))}
                </ul>
              </CardContent>
              <CardFooter>
                <Button
                  className="w-full"
                  variant={action.kind === "current" || action.kind === "cancel" || action.kind === "end" || action.kind === "stop" ? "outline" : "default"}
                  disabled={action.kind === "current" || pendingFree || busyPlan !== null}
                  onClick={() => void choose(plan, action)}
                >
                  {busyPlan === plan.id
                    ? "Working…"
                    : pendingFree
                      ? `Starts ${endsOn}`
                      : actionLabel(action, plan)}
                </Button>
              </CardFooter>
            </Card>
          )
        })}
      </div>
    </main>
  )
}

// useSearchParams needs a Suspense boundary so the rest of the page can render
// before the query string is known.
export default function BillingPage() {
  return (
    <Suspense fallback={null}>
      <BillingContent />
    </Suspense>
  )
}
