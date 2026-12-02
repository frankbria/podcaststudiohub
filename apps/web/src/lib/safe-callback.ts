/**
 * The middleware sends a signed-out visit to a protected page to /login with
 * ?callbackUrl=<path+query>, so sign-in can return there (for example to the
 * plan page). Only a same-site path is honoured: one "/" then no second "/",
 * no backslash, and no whitespace or control character. Browsers read
 * "//host" and "/\host" as another site, and drop tabs and newlines from a URL
 * (so "/<tab>/host" becomes "//host"); any of those would make sign-in an open
 * redirect.
 */
const SAME_SITE_PATH = /^\/(?![/\\])[^\\\s\u0000-\u001f\u007f]*$/

export function safeCallbackPath(value: string | null): string | null {
  return value !== null && SAME_SITE_PATH.test(value) ? value : null
}
