"use client"

import { useQuery } from "@tanstack/react-query"
import { ArrowSquareOut, ShieldWarning } from "@phosphor-icons/react"
import { api } from "@/lib/api/client"
import { SectionError } from "@/components/section-error"
import { Skeleton } from "@/components/ui/skeleton"
import type { OrgSecretAlertsResponse } from "@/lib/api/types"

/** Every open leaked secret in the org, oldest first, from the ingested alert rows. Admin only, as GitHub
 * restricts the alert list. Metadata only, never the secret value; repos whose alerts were never read in full
 * are named, so a short list is not mistaken for a clean org. */
export function OrgSecretAlertsCard({ orgLogin }: { orgLogin: string }) {
  const query = useQuery<OrgSecretAlertsResponse>({
    queryKey: ["security.org-secret-alerts", orgLogin],
    queryFn: () => api.security.orgSecretAlerts(orgLogin),
    retry: false,
  })
  const alerts = query.data?.alerts ?? []
  const unsynced = query.data?.unsynced_repos ?? []
  const total = query.data?.total ?? 0

  return (
    <div className="card mt-6">
      <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3">
        <span className="section-title">Open secrets — {orgLogin}</span>
        {query.data && <span className="stat-chip">{total} open</span>}
      </div>
      <p className="px-4 pt-3 text-[0.6875rem] text-muted-foreground flex items-center gap-1.5">
        <ShieldWarning className="size-3 shrink-0" />
        Oldest first, metadata only — the secret values are never shown here.
      </p>
      {query.isError ? (
        <SectionError message={query.error.message} onRetry={() => query.refetch()} retrying={query.isFetching} />
      ) : query.isLoading ? (
        <div className="p-4"><Skeleton className="h-16 w-full" /></div>
      ) : (
        <>
          {alerts.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">No open secret-scanning alerts in the synced repositories.</p>
          ) : (
            <ul className="divide-y divide-border mt-3">
              {alerts.map((a) => (
                <li key={`${a.repo}#${a.number}`}>
                  <a
                    href={a.url}
                    target="_blank"
                    rel="noreferrer"
                    className="flex items-center justify-between gap-3 px-4 py-2.5 text-sm hover:bg-elevated transition-colors"
                  >
                    <span className="flex min-w-0 flex-col">
                      <span className="text-foreground/90">{a.secret_type_display || a.secret_type}</span>
                      <span className="text-[0.6875rem] text-muted-foreground">
                        {a.repo} #{a.number} · {a.age_days === 1 ? "1 day" : `${a.age_days} days`} old
                      </span>
                    </span>
                    <ArrowSquareOut className="size-3.5 shrink-0 text-muted-foreground" />
                  </a>
                </li>
              ))}
            </ul>
          )}
          {total > alerts.length && (
            <p className="px-4 py-2 text-[0.6875rem] text-muted-foreground">
              Showing the oldest {alerts.length} of {total} open alerts.
            </p>
          )}
          {unsynced.length > 0 && (
            <p className="px-4 py-3 border-t border-border text-[0.6875rem] text-muted-foreground">
              Not read in full yet: {unsynced.join(", ")}. Their secret alerts are unknown, not clean.
            </p>
          )}
        </>
      )}
    </div>
  )
}
