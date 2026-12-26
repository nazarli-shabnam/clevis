"use client"

import { useQuery } from "@tanstack/react-query"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { SectionError } from "@/components/section-error"
import { api } from "@/lib/api/client"
import type { InstanceStatusRow } from "@/lib/api/types"

const DOCS_BASE = "https://github.com/nazarli-shabnam/clevis/blob/main/"
const TONE: Record<InstanceStatusRow["status"], string> = {
  ok: "bg-success",
  warn: "bg-yellow-400",
  error: "bg-destructive",
  info: "bg-muted-foreground",
}
const TONE_LABEL: Record<InstanceStatusRow["status"], string> = { ok: "OK", warn: "Warning", error: "Problem", info: "Note" }

/** Workspace-admin view of whether the stack is healthy: database, queue, worker, failed jobs, webhooks, Redis,
 * SMTP and GitHub. A row that is not green links to the troubleshooting notes. */
export function InstanceStatusCard() {
  const query = useQuery({ queryKey: ["instance-status"], queryFn: () => api.instanceStatus.get(), refetchInterval: 30_000 })
  return (
    <div className="card mt-4">
      <div className="px-4 py-3 border-b border-border flex items-center justify-between">
        <span className="section-title">System status</span>
        <Button size="sm" variant="outline" disabled={query.isFetching} onClick={() => query.refetch()}>
          {query.isFetching ? "Checking…" : "Refresh"}
        </Button>
      </div>
      {query.isLoading && <Skeleton className="m-4 h-24" />}
      {query.isError && <SectionError message={`Couldn't load the status: ${query.error.message}`} onRetry={() => query.refetch()} />}
      {query.data && (
        <>
          <ul className="divide-y divide-border">
            {query.data.rows.map((r) => (
              <li key={r.id} className="flex flex-wrap items-start gap-3 px-4 py-2.5 text-xs">
                <span className={`mt-1 size-2 shrink-0 rounded-full ${TONE[r.status]}`} aria-label={TONE_LABEL[r.status]} role="img" />
                <span className="w-44 shrink-0 font-medium">{r.label}</span>
                <span className="flex-1 text-muted-foreground">{r.detail}</span>
                {r.status !== "ok" && (
                  <a href={`${DOCS_BASE}${r.doc}`} target="_blank" rel="noreferrer" className="shrink-0 text-primary underline">
                    Troubleshooting
                  </a>
                )}
              </li>
            ))}
          </ul>
          {query.data.recent_failures.length > 0 && (
            <div className="border-t border-border px-4 py-3 text-xs">
              <p className="mb-1 font-medium">Latest failed jobs</p>
              <ul className="space-y-0.5 font-mono text-muted-foreground">
                {query.data.recent_failures.map((f, i) => (
                  <li key={i}>{f}</li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}
    </div>
  )
}
