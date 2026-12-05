import type { Metadata } from "next"
import Link from "next/link"
import { LegalLinks } from "@/components/legal/LegalPage"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card"
import { formatMonthlyPrice, planFeatures, type PlansResponse } from "@/lib/plans"

export const metadata: Metadata = {
  title: "Pricing | Podcast Studio Hub",
  description: "Plans for Podcast Studio Hub, priced by the minutes of audio you generate.",
}

// Rendered per request: the plans come from the API, which is not running when
// `next build` prerenders, and a prerendered "unavailable" page must not be
// what visitors see after a deploy.
export const dynamic = "force-dynamic"

function apiBaseUrl(): string {
  return process.env.API_URL ?? process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000"
}

async function loadPlans(): Promise<PlansResponse | null> {
  try {
    const response = await fetch(`${apiBaseUrl()}/billing/plans`, { cache: "no-store" })
    if (!response.ok) return null
    return (await response.json()) as PlansResponse
  } catch {
    return null
  }
}

export default async function PricingPage() {
  const catalog = await loadPlans()

  return (
    <main id="main-content" className="min-h-screen bg-background">
      <div className="max-w-5xl mx-auto px-4 sm:px-6 lg:px-8 py-12">
        <header className="flex items-center justify-between mb-12">
          <Link href="/" className="text-2xl font-bold text-primary">
            Podcast Studio Hub
          </Link>
          <Link href="/login" className="text-sm font-medium text-muted-foreground hover:text-foreground">
            Sign in
          </Link>
        </header>

        <div className="text-center mb-10">
          <h1 className="text-3xl font-bold text-foreground mb-3">Pricing</h1>
          <p className="text-muted-foreground">
            Plans are priced by the minutes of finished audio you generate each month.
          </p>
        </div>

        {catalog ? (
          <>
            <div className="grid gap-6 md:grid-cols-3">
              {catalog.plans.map((plan) => (
                <Card key={plan.id} className="flex flex-col">
                  <CardHeader>
                    <CardTitle>{plan.name}</CardTitle>
                    <CardDescription className="text-2xl font-semibold text-foreground">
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
                    <Button asChild className="w-full" variant={plan.price_monthly === 0 ? "outline" : "default"}>
                      {/* A paid pick rides along through signup and sign-in to the plan page. */}
                      <Link href={plan.price_monthly === 0 ? "/signup" : `/signup?plan=${plan.id}`}>
                        {plan.price_monthly === 0 ? "Start free" : `Get ${plan.name}`}
                      </Link>
                    </Button>
                  </CardFooter>
                </Card>
              ))}
            </div>
            <p className="mt-8 text-center text-sm text-muted-foreground">
              Minutes reset on the 1st of each month and do not roll over. Paid plans are billed monthly and can
              be canceled any time; a canceled plan stays active until the end of the billing period you paid for.
            </p>
          </>
        ) : (
          <p role="status" className="text-center text-muted-foreground">
            Pricing could not be loaded right now. Please try again in a moment.
          </p>
        )}
        <LegalLinks className="mt-12" />
      </div>
    </main>
  )
}
