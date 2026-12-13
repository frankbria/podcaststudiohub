/**
 * The business facts the Terms of Service and Privacy Policy pages quote.
 *
 * They live in one place so a change of contact address, governing law or
 * minimum age is a one-line edit here, and both pages (plus their tests) stay
 * in agreement. Bump LEGAL_LAST_UPDATED whenever the wording of either page
 * changes in substance.
 */
export const LEGAL = {
  /** The legal entity that operates the service (as registered with Stripe). */
  company: "Noatak Enterprises LLC",
  /** The public product name. */
  product: "Podcast Studio Hub",
  /** The site the terms apply to. */
  site: "podcaststudiohub.me",
  /** Where users send legal, privacy, billing and deletion requests. */
  contactEmail: "support@podcaststudiohub.me",
  /** The US state whose law governs the terms and whose courts hear disputes. */
  governingState: "Arizona",
  /** Users must be at least this old to create an account. */
  minimumAge: 18,
  /** Shown at the top of both pages, as written. */
  lastUpdated: "December 5, 2026",
} as const
