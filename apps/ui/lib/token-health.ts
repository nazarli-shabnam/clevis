import type { SavedTokenMeta } from "@/lib/api/types"

export interface TokenHealth {
  label: string
  tone: "ok" | "bad" | "muted"
  /** Hover text: the probe's reason, scopes and expiry. */
  detail: string
}

const WARN_DAYS = 14
const day = 86_400_000

/** How a saved token's last GitHub probe reads in Settings. `now` is injectable for tests. */
export function tokenHealth(t: SavedTokenMeta, now: number = Date.now()): TokenHealth {
  const expires = t.expires_at ? new Date(t.expires_at).getTime() : null
  const parts = [t.health_error, t.scopes ? `Scopes: ${t.scopes}` : null, expires ? `Expires ${new Date(expires).toLocaleDateString()}` : null]
  const detail = parts.filter(Boolean).join(" · ")
  if (t.health_status === "invalid" || (expires !== null && expires <= now)) {
    return { label: expires !== null && expires <= now ? "Expired" : "Not working", tone: "bad", detail }
  }
  // A known upcoming expiry outlives an inconclusive later probe (the API keeps it), as in the notification feed.
  if (expires !== null && expires - now <= WARN_DAYS * day) {
    const days = Math.max(1, Math.ceil((expires - now) / day))
    return { label: `Expires in ${days} day${days === 1 ? "" : "s"}`, tone: "bad", detail }
  }
  if (t.health_status === "ok") return { label: "Working", tone: "ok", detail }
  if (t.health_status === "unknown") return { label: "Couldn't check", tone: "muted", detail }
  return { label: "Not checked yet", tone: "muted", detail }
}
