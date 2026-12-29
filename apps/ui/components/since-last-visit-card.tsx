"use client"

import Link from "next/link"
import { useNotifications } from "@/lib/use-notifications"
import type { NotificationItem } from "@/lib/api/types"

const NOUN: Record<NotificationItem["kind"], [string, string]> = {
  critical_alert: ["new critical alert", "new critical alerts"],
  score_drop: ["score drop", "score drops"],
  job_failed: ["failed job", "failed jobs"],
  permission_drift: ["permission notice", "permission notices"],
  waiver_expired: ["expired waiver", "expired waivers"],
  waiver_expiring: ["expiring waiver", "expiring waivers"],
  waiver_request: ["waiver request", "waiver requests"],
  below_target: ["below-target notice", "below-target notices"],
  sla_breach: ["SLA breach", "SLA breaches"],
  api_token_expiring: ["expiring API token", "expiring API tokens"],
  saved_token_health: ["saved-token warning", "saved-token warnings"],
  automation_failed: ["failed automation", "failed automations"],
  repo_made_public: ["repository made public", "repositories made public"],
  app_access: ["GitHub App notice", "GitHub App notices"],
  destination_paused: ["paused destination", "paused destinations"],
}

/** Overview summary of what changed since the user last marked notifications read. Renders nothing when
 * there is nothing unread (or the feed is unavailable), so it only takes space when it has news. */
export function SinceLastVisitCard() {
  const { items, unread } = useNotifications()
  if (unread === 0) return null

  const listed = items.filter((n) => !n.read)
  const counts = new Map<NotificationItem["kind"], number>()
  for (const n of listed) counts.set(n.kind, (counts.get(n.kind) ?? 0) + 1)
  const parts = [...counts.entries()].map(([kind, n]) => {
    const labels = NOUN[kind] ?? ["notification", "notifications"]
    return `${n} ${labels[n === 1 ? 0 : 1]}`
  })
  // The feed is one page, while `unread` counts past it: say how many are not listed instead of dropping them.
  const more = unread - listed.length
  const summary =
    parts.length === 0 ? `${unread} unread notification${unread === 1 ? "" : "s"}` : `${parts.join(", ")}${more > 0 ? ` and ${more} more` : ""}`

  return (
    <div className="card mb-6 px-4 py-3 flex items-center justify-between gap-3 text-sm">
      <span>
        <span className="font-medium">Since you last checked:</span>{" "}
        <span className="text-muted-foreground">{summary}</span>
      </span>
      <Link href={listed[0]?.href ?? "/security"} className="text-xs text-primary hover:underline shrink-0">
        Review
      </Link>
    </div>
  )
}
