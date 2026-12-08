"use client"

import { useState } from "react"
import Link from "next/link"
import { LegalLinks } from "@/components/legal/LegalPage"
import { useRouter, useSearchParams } from "next/navigation"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { extractApiErrorDetail } from "@/lib/api-error"
import { chosenPlanId } from "@/lib/plans"

export default function SignupPage() {
  const router = useRouter()
  // A paid plan picked on the pricing page; it's carried on to sign-in.
  const plan = chosenPlanId(useSearchParams().get("plan"))
  const [email, setEmail] = useState("")
  const [password, setPassword] = useState("")
  const [fullName, setFullName] = useState("")
  const [error, setError] = useState("")
  const [loading, setLoading] = useState(false)

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setError("")
    setLoading(true)

    try {
      const response = await fetch(`${process.env.NEXT_PUBLIC_API_URL}/auth/register`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password, full_name: fullName.trim() }),
      })

      if (!response.ok) {
        const data = await response.json()
        setError(extractApiErrorDetail(data, "Registration failed"))
        setLoading(false)
        return
      }

      // Registration successful, reset loading then redirect to login
      setLoading(false)
      router.push(plan ? `/login?registered=true&plan=${plan}` : "/login?registered=true")
      return
    } catch {
      setError("An error occurred. Please try again.")
      setLoading(false)
    }
  }

  return (
    <main id="main-content" className="min-h-screen flex flex-col items-center justify-center bg-background">
      <Card className="w-full max-w-md">
        <CardHeader>
          <CardTitle>Create Account</CardTitle>
          <CardDescription>Sign up for Podcast Studio Hub</CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleSubmit} className="space-y-4">
            <div>
              <Label htmlFor="fullName" className="mb-1">
                Full Name
              </Label>
              <Input
                id="fullName"
                type="text"
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
                disabled={loading}
              />
            </div>
            <div>
              <Label htmlFor="email" className="mb-1">
                Email
              </Label>
              <Input
                id="email"
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                required
                disabled={loading}
                aria-invalid={error ? "true" : undefined}
                aria-describedby={error ? "signup-error" : undefined}
              />
            </div>
            <div>
              <Label htmlFor="password" className="mb-1">
                Password (min 8 characters)
              </Label>
              <Input
                id="password"
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                required
                minLength={8}
                disabled={loading}
                aria-invalid={error ? "true" : undefined}
                aria-describedby={error ? "signup-error" : undefined}
              />
            </div>
            {error && (
              <div id="signup-error" role="alert" aria-live="assertive" className="text-destructive text-sm">
                {error}
              </div>
            )}
            {/* New tab, so reading the terms does not wipe a half-filled form. */}
            <p className="text-xs text-muted-foreground">
              By creating an account you agree to our{" "}
              <Link href="/terms" target="_blank" rel="noopener noreferrer" className="text-primary hover:underline">
                Terms of Service
              </Link>{" "}
              and{" "}
              <Link href="/privacy" target="_blank" rel="noopener noreferrer" className="text-primary hover:underline">
                Privacy Policy
              </Link>
              .
            </p>
            <Button type="submit" className="w-full" disabled={loading}>
              {loading ? "Creating account..." : "Sign Up"}
            </Button>
            <div className="text-center text-sm text-muted-foreground">
              Already have an account?{" "}
              <Link href={plan ? `/login?plan=${plan}` : "/login"} className="text-primary hover:underline">
                Sign in
              </Link>
            </div>
            <div className="text-center text-sm">
              <Link href="/pricing" className="text-muted-foreground hover:underline">
                See plans and pricing
              </Link>
            </div>
          </form>
        </CardContent>
      </Card>
      <LegalLinks className="mt-6" />
    </main>
  )
}
