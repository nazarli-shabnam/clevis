"use client"

import Link from "next/link"
import { Warning, X } from "@phosphor-icons/react"
import { Time } from "@/components/time"
import { useNotifications } from "@/lib/use-notifications"
import type { AtRiskRepo, NotificationItem, NotificationKind } from "@/lib/api/types"

/** Lower sorts first. Public visibility changes share the top priority with critical alerts. */
const KIND_RANK: Record<NotificationKind, number> = {
  repo_made_public: 0,
  app_access: 0,
  critical_alert: 0,
  sla_breach: 1,
  waiver_expired: 2,
  score_drop: 3,
  below_target: 4,
  job_failed: 5,
  automation_failed: 6,
  waiver_expiring: 7,
  api_token_expiring: 8,
  saved_token_health: 9,
  permission_drift: 10,
  waiver_request: 11,
  destination_paused: 12,
}
const CRITICAL_KINDS = new Set<NotificationKind>(["app_access", "repo_made_public", "critical_alert", "sla_breach", "waiver_expired"])
const SHOWN_FEED_ITEMS = 5

type Entry =
  | { type: "repo"; critical: boolean; rank: number; repo: AtRiskRepo }
  | { type: "item"; critical: boolean; rank: number; item: NotificationItem }

/** One prioritised list of what needs doing: at-risk repos from the cockpit and the caller's unread notification items
 * (alerts, SLA breaches, expiring waivers and tokens, ...), critical first. A notification can be dismissed here, which
 * marks it read for the bell too. Renders nothing when both are empty. */
export function NeedsAttentionCard({ atRiskRepos }: { atRiskRepos: AtRiskRepo[] }) {
  const { items, dismiss } = useNotifications()
  const unread = items
    .filter((n) => !n.read && n.kind in KIND_RANK)
    .sort((a, b) => KIND_RANK[a.kind] - KIND_RANK[b.kind] || b.at.localeCompare(a.at))
  const entries: Entry[] = [
    ...atRiskRepos.map((repo): Entry => ({ type: "repo", critical: repo.severity === "critical", rank: 3, repo })),
    ...unread
      .slice(0, SHOWN_FEED_ITEMS)
      .map((item): Entry => ({ type: "item", critical: CRITICAL_KINDS.has(item.kind), rank: KIND_RANK[item.kind], item })),
  ].sort((a, b) => Number(b.critical) - Number(a.critical) || a.rank - b.rank)
  if (entries.length === 0) return null

  return (
    <div className="card mb-6">
      <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3">
        <span className="section-label">Needs Attention</span>
        {unread.length > SHOWN_FEED_ITEMS && (
          <Link href="/notifications" className="text-xs text-primary hover:underline">
            {unread.length - SHOWN_FEED_ITEMS} more in notifications
          </Link>
        )}
      </div>
      <div className="divide-y divide-border">
        {entries.map((e) =>
          e.type === "repo" ? (
            <div key={`repo:${e.repo.repo}`} className={`px-4 py-3 border-l-2 ${e.critical ? "border-red-500" : "border-yellow-500"}`}>
              <div className="flex items-center gap-2">
                <Warning className={`size-3.5 shrink-0 ${e.critical ? "text-red-400" : "text-yellow-400"}`} />
                <span className="text-sm font-mono text-foreground/90">{e.repo.repo}</span>
              </div>
              <ul className="mt-1 ml-5 text-xs text-muted-foreground list-disc">
                {e.repo.reasons.map((reason) => <li key={reason}>{reason}</li>)}
              </ul>
            </div>
          ) : (
            <div
              key={`item:${e.item.id}`}
              className={`flex items-start justify-between gap-3 px-4 py-3 border-l-2 ${e.critical ? "border-red-500" : "border-yellow-500"}`}
            >
              <Link href={e.item.href} className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <Warning className={`size-3.5 shrink-0 ${e.critical ? "text-red-400" : "text-yellow-400"}`} />
                  <span className="text-sm text-foreground/90">{e.item.title}</span>
                </div>
                <p className="mt-1 ml-5 text-xs text-muted-foreground">
                  {e.item.detail} · <Time iso={e.item.at} />
                </p>
              </Link>
              <button
                type="button"
                aria-label={`Dismiss: ${e.item.title}`}
                disabled={dismiss.isPending}
                onClick={() => dismiss.mutate(e.item.id)}
                className="shrink-0 rounded p-1 text-muted-foreground hover:text-foreground hover:bg-elevated"
              >
                <X className="size-3.5" />
              </button>
            </div>
          ),
        )}
      </div>
    </div>
  )
}
