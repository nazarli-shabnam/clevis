"use client"

import { useQuery } from "@tanstack/react-query"
import { CircleNotch } from "@phosphor-icons/react"
import { Button } from "@/components/ui/button"
import { SectionError } from "@/components/section-error"
import { api } from "@/lib/api/client"
import type { DiagnosticCheck } from "@/lib/api/types"

const STATUS: Record<DiagnosticCheck["status"], { label: string; dot: string; text: string }> = {
  ok: { label: "OK", dot: "bg-green-500", text: "text-green-400" },
  warn: { label: "Attention", dot: "bg-amber-400", text: "text-amber-400" },
  fail: { label: "Problem", dot: "bg-destructive", text: "text-destructive" },
  unknown: { label: "Unknown", dot: "bg-muted-foreground", text: "text-muted-foreground" },
}

/** Workspace-admin instance health: RLS posture, migration head, worker and event-stream health, secrets and the
 * GitHub App's events and permissions, each with a status and a one-line fix. Read live on each load. */
export function DiagnosticsCard() {
  const query = useQuery<DiagnosticCheck[]>({ queryKey: ["admin-diagnostics"], queryFn: () => api.diagnostics.get(), retry: false })
  const checks = query.data ?? []

  return (
    <div className="card">
      <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3">
        <span className="section-title">Diagnostics</span>
        <Button size="sm" variant="outline" onClick={() => query.refetch()} disabled={query.isFetching}>
          {query.isFetching ? "Checking…" : "Re-check"}
        </Button>
      </div>
      {query.isLoading ? (
        <div className="px-4 py-6 flex items-center gap-2 text-sm text-muted-foreground">
          <CircleNotch className="size-3.5 animate-spin" /> Checking the instance…
        </div>
      ) : query.isError && !query.data ? (
        <SectionError message={`Couldn't load diagnostics: ${query.error.message}`} onRetry={() => query.refetch()} retrying={query.isFetching} />
      ) : (
        <ul className="divide-y divide-border">
          {checks.map((c) => {
            const s = STATUS[c.status]
            return (
              <li key={c.id} className="px-4 py-3 text-xs">
                <div className="flex items-center gap-2">
                  <span className={`size-2 rounded-full ${s.dot}`} aria-hidden />
                  <span className="font-medium text-foreground">{c.title}</span>
                  <span className={`${s.text}`}>{s.label}</span>
                </div>
                <p className="mt-1 text-muted-foreground">{c.summary}</p>
                {c.status !== "ok" && c.hint && <p className="mt-1 text-foreground/80">Fix: {c.hint}</p>}
                {c.details && c.details.length > 0 && (
                  <ul className="mt-1 list-disc pl-4 text-muted-foreground">
                    {c.details.map((d) => (
                      <li key={d}>{d}</li>
                    ))}
                  </ul>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}
