"use client"

import { Suspense, useCallback, useEffect, useState } from "react"
import { useSearchParams } from "next/navigation"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card"
import { Progress } from "@/components/ui/progress"
import { extractApiErrorDetail } from "@/lib/api-error"
import { showErrorToast, showSuccessToast } from "@/lib/toast"
import {
  formatMonthlyPrice,
  planAction,
  planFeatures,
  type BillingOverview,
  type Plan,
  type PlanAction,
  type PlansResponse,
} from "@/lib/plans"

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

function formatDate(iso: string | null): string | null {
  if (!iso) return null
  return new Date(iso).toLocaleDateString(undefined, { year: "numeric", month: "long", day: "numeric" })
}

function actionLabel(action: PlanAction, plan: Plan): string {
  switch (action.kind) {
    case "current":
      return "Current plan"
    case "cancel":
      return "Switch to Free"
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

  const refresh = useCallback(async () => {
    const result = await loadBilling()
    if (!result) showErrorToast("Failed to load your plan")
    setData(result)
    setLoading(false)
  }, [])

  useEffect(() => {
    let cancelled = false
    void loadBilling().then((result) => {
      if (cancelled) return
      if (!result) showErrorToast("Failed to load your plan")
      setData(result)
      setLoading(false)
    })
    return () => {
      cancelled = true
    }
  }, [])

  // Stripe sends the browser back here; the plan itself changes when Stripe's
  // webhook arrives, which can lag the redirect by a few seconds.
  const checkout = searchParams.get("checkout")
  useEffect(() => {
    if (checkout === "success") {
      showSuccessToast("Payment received. Your plan will update in a moment.")
      const timer = setTimeout(() => void refresh(), 4000)
      return () => clearTimeout(timer)
    }
    if (checkout === "canceled") showErrorToast("Checkout canceled. Your plan has not changed.")
  }, [checkout, refresh])

  const choose = async (plan: Plan, action: PlanAction) => {
    if (action.kind === "current") return
    if (action.kind === "cancel" && !window.confirm("Switch to Free at the end of your current billing period?")) return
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
      const payload =
        action.kind === "cancel"
          ? { action: "cancel", at_period_end: true }
          : { action: action.action, tier: action.tier }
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
        action.kind === "cancel"
          ? "Your plan will switch to Free at the end of this billing period."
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

      <div className="grid gap-6 md:grid-cols-3">
        {catalog.plans.map((plan) => {
          const action = planAction(overview, catalog.plans, plan)
          const pendingFree = action.kind === "cancel" && endsOn !== null
          return (
            <Card key={plan.id} className="flex flex-col">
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
                  variant={action.kind === "current" || action.kind === "cancel" ? "outline" : "default"}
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
