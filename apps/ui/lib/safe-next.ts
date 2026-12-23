// Only accept unambiguous same-site relative paths: reject protocol-relative ("//..."),
// backslash variants (some browsers normalize "/\..." to "//..."), and control characters
// that could let URL parsing reinterpret this as an external navigation target. Dot segments are
// resolved first, so "/..//evil.com" (which normalises to "//evil.com") is rejected as well.
export function safeNextPath(next: string | null): string {
  if (!next || !next.startsWith("/") || next.startsWith("//")) return "/"
  if (next.includes("\\") || /[\x00-\x1f\x7f]/.test(next)) return "/"
  const base = "http://clevis.invalid"
  const resolved = new URL(next, base)
  if (resolved.origin !== base || resolved.pathname.startsWith("//")) return "/"
  return next
}

// `path` with the (already sanitised) post-login destination attached; "/" is the default so it is omitted.
export function withNext(path: string, next: string): string {
  return next !== "/" ? `${path}?next=${encodeURIComponent(next)}` : path
}

// The login URL for a session that just died (a 401): the same `?next=` as withNext plus `reason=expired`, which
// the login page turns into an explanation instead of leaving the user guessing why they were sent there.
export function expiredLoginUrl(next: string): string {
  const base = withNext("/login", next)
  return `${base}${base.includes("?") ? "&" : "?"}reason=expired`
}

// The page the user is on right now, as a sanitised "?next=" target for the login page.
export function currentLocationNext(): string {
  return safeNextPath(`${window.location.pathname}${window.location.search}${window.location.hash}`)
}

// The invitation token when the post-login destination is an invite page ("/invite/<token>"), else null: an
// invitee reaching the login or register page carries it, and it lets them sign up while sign-ups are closed.
export function inviteTokenFromNext(next: string): string | null {
  const match = /^\/invite\/([A-Za-z0-9_-]+)\/?(?:[?#].*)?$/.exec(next)
  return match ? match[1] : null
}
