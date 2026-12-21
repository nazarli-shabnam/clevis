"use client"

import { useQuery } from "@tanstack/react-query"
import { api } from "@/lib/api/client"
import { SectionError } from "@/components/section-error"
import { Time } from "@/components/time"
import type { MyJobOut } from "@/lib/api/types"

const JOB_LABEL: Record<string, string> = {
  "github.clear_actions_cache": "Cache clear",
  "api.analytics_overview": "Security scan",
  "api.remediate_bulk": "Bulk fix",
  "api.branch_protection_bulk": "Bulk branch protection",
  "api.dependabot_triage": "Dependabot triage",
}

const STATUS_LABEL: Record<MyJobOut["status"], string> = {
  queued: "Queued",
  processing: "Running",
  running: "Running",
  done: "Done",
  failed: "Failed",
}

/** The signed-in member's own scans, bulk fixes and cache clears of the last 7 days, so how one ended is still
 * there after a reload or after leaving the page that started it. Any org member can see their own. */
export function MyRecentJobsCard({ org }: { org: string }) {
  const query = useQuery({
    queryKey: ["jobs.mine", org],
    queryFn: () => api.jobs.mine(org),
    // A job that is still going finishes while the card is open.
    refetchInterval: (q) => (q.state.data?.some((j) => j.status === "queued" || j.status === "running" || j.status === "processing") ? 10_000 : false),
    retry: false,
  })
  const jobs = query.data ?? []

  return (
    <div className="card lg:col-span-2" id="my-recent-jobs">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-label">My recent jobs</span>
        <span className="text-[0.6875rem] text-muted-foreground/70 ml-2">last 7 days, started by you</span>
      </div>
      {query.isError && !query.data ? (
        <SectionError
          message={query.error instanceof Error ? query.error.message : "Failed to load your recent jobs."}
          onRetry={() => query.refetch()}
          retrying={query.isFetching}
          error={query.error}
        />
      ) : query.isLoading ? (
        <p className="p-4 text-sm text-muted-foreground">Loading…</p>
      ) : jobs.length === 0 ? (
        <p className="p-4 text-sm text-muted-foreground">You haven&apos;t started any scans, fixes or cache clears in the last 7 days.</p>
      ) : (
        <ul className="divide-y divide-border">
          {jobs.map((j) => (
            <li key={j.id} className="px-4 py-2.5 text-sm">
              <div className="flex items-center justify-between gap-3">
                <span className="min-w-0 break-all">
                  <span className="text-foreground/80">{JOB_LABEL[j.job_type] ?? j.job_type}</span>
                  {j.target && <span className="text-muted-foreground"> · {j.target}</span>}
                </span>
                <span className="flex items-center gap-3 shrink-0 text-xs">
                  <span className={j.status === "failed" ? "text-destructive" : "text-muted-foreground"}>{STATUS_LABEL[j.status]}</span>
                  <span className="text-muted-foreground"><Time iso={j.updated_at} /></span>
                </span>
              </div>
              {j.error && <p className="mt-1 text-xs text-destructive break-words">{j.error}</p>}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
