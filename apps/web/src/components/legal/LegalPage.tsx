import Link from "next/link"
import type { ReactNode } from "react"
import { LEGAL } from "@/lib/legal"

/** Shared frame for the Terms and Privacy pages: header, title, date, prose. */
export function LegalPage({ title, children }: { title: string; children: ReactNode }) {
  return (
    <main id="main-content" className="min-h-screen bg-background">
      <div className="max-w-3xl mx-auto px-4 sm:px-6 lg:px-8 py-12">
        <header className="flex items-center justify-between mb-10">
          <Link href="/" className="text-2xl font-bold text-primary">
            {LEGAL.product}
          </Link>
          <Link href="/pricing" className="text-sm font-medium text-muted-foreground hover:text-foreground">
            Pricing
          </Link>
        </header>

        <article className="space-y-6 text-sm leading-6 text-muted-foreground [&_h2]:mt-10 [&_h2]:mb-3 [&_h2]:text-lg [&_h2]:font-semibold [&_h2]:text-foreground [&_ul]:list-disc [&_ul]:pl-6 [&_ul]:space-y-1 [&_strong]:text-foreground">
          <div>
            <h1 className="text-3xl font-bold text-foreground mb-2">{title}</h1>
            <p>Last updated: {LEGAL.lastUpdated}</p>
          </div>
          {children}
        </article>

        <LegalLinks className="mt-12" />
      </div>
    </main>
  )
}

/** "Terms · Privacy" links for page footers (signup, login, pricing, legal pages). */
export function LegalLinks({ className = "" }: { className?: string }) {
  return (
    <nav aria-label="Legal" className={`text-center text-xs text-muted-foreground ${className}`}>
      <Link href="/terms" className="hover:underline">
        Terms of Service
      </Link>
      <span aria-hidden="true"> · </span>
      <Link href="/privacy" className="hover:underline">
        Privacy Policy
      </Link>
    </nav>
  )
}

/** A mailto link to the contact address. */
export function ContactEmail() {
  return (
    <a href={`mailto:${LEGAL.contactEmail}`} className="text-primary hover:underline">
      {LEGAL.contactEmail}
    </a>
  )
}
