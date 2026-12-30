"use client"

import { useParams, useSearchParams } from "next/navigation"
import { useEffect, useState } from "react"
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { CircleNotch, DownloadSimple } from "@phosphor-icons/react"
import { PageHeader } from "@/components/page-header"
import { SectionError } from "@/components/section-error"
import { EmptyStateInline } from "@/components/empty-state"
import { Button } from "@/components/ui/button"
import { AuditFilterForm } from "@/components/audit-filter-form"
import { api } from "@/lib/api/client"
import { toCsv } from "@/lib/csv"
import { downloadBlob, downloadTextFile } from "@/lib/download"
import { orgRoleFor } from "@/lib/members-href"
import { jobAttemptLabel } from "@/lib/job-attempt"
import { jobTypeLabel } from "@/lib/format"
import { EMPTY_FORM, toAuditFilters, type FilterForm } from "@/lib/audit-filters"
import type { AuditLogOut, JobOut, MyOrgMembership, PausedSync } from "@/lib/api/types"

const PAGE_SIZE = 100
const JOBS_PAGE_SIZE = 50

const JOB_STATUS_COLOR: Record<JobOut["status"], string> = {
  queued: "text-muted-foreground",
  processing: "text-yellow-400",
  running: "text-yellow-400",
  done: "text-accent",
  failed: "text-destructive",
}

function AuditCard({ orgLogin }: { orgLogin: string }) {
  const [form, setForm] = useState<FilterForm>(EMPTY_FORM)
  // Filters apply on submit, not per keystroke: each change is a server query.
  const [applied, setApplied] = useState<FilterForm>(EMPTY_FORM)

  const query = useInfiniteQuery({
    queryKey: ["org-audit", orgLogin, applied],
    queryFn: ({ pageParam }) =>
      api.audit.listForOrg(orgLogin, { ...toAuditFilters(applied), before_id: pageParam, limit: PAGE_SIZE }),
    initialPageParam: undefined as number | undefined,
    // A full page means there may be older rows; the next page starts below the last id seen.
    getNextPageParam: (last) => (last.length === PAGE_SIZE ? last[last.length - 1].id : undefined),
  })
  const rows: AuditLogOut[] = query.data?.pages.flat() ?? []
  const filtered = JSON.stringify(applied) !== JSON.stringify(EMPTY_FORM)

  // The whole filtered range from the server (with each row's payload), not just the pages loaded here.
  const exportAll = useMutation({
    mutationFn: () => api.audit.exportForOrg(orgLogin, toAuditFilters(applied)),
    onSuccess: ({ blob, filename }) => downloadBlob(filename, blob),
  })

  function exportCsv() {
    const csv = toCsv(rows, [
      { header: "Time", value: (r) => r.created_at },
      { header: "Actor", value: (r) => r.actor },
      { header: "Action", value: (r) => r.action },
      { header: "Target", value: (r) => r.target },
    ])
    downloadTextFile(`clevis-activity-${orgLogin}-${new Date().toISOString().slice(0, 10)}.csv`, csv, "text/csv")
  }

  return (
    <div className="card">
      <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3">
        <span className="section-title">Audit log</span>
        <div className="flex items-center gap-2">
          <Button size="sm" variant="outline" onClick={exportCsv} disabled={rows.length === 0}>
            <DownloadSimple className="size-3.5" /> {query.hasNextPage ? `Export CSV (${rows.length} loaded)` : "Export CSV"}
          </Button>
          <Button size="sm" variant="outline" onClick={() => exportAll.mutate()} disabled={exportAll.isPending}>
            <DownloadSimple className="size-3.5" /> {exportAll.isPending ? "Preparing…" : "Export all matching"}
          </Button>
        </div>
      </div>
      {exportAll.isError && (
        <p role="alert" className="px-4 pt-3 text-xs text-destructive">Couldn&apos;t export: {exportAll.error.message}</p>
      )}
      {exportAll.isSuccess && (
        <p role="status" className={`px-4 pt-3 text-xs ${exportAll.data.truncated ? "text-amber-500" : "text-muted-foreground"}`}>
          {exportAll.data.truncated
            ? `Downloaded ${exportAll.data.filename}, but the export hit its row cap and is incomplete. Narrow the date range or filters to get the rest.`
            : `Downloaded ${exportAll.data.filename}: every matching event, with its payload. The export is recorded in the audit log.`}
        </p>
      )}

      <AuditFilterForm
        form={form}
        setForm={setForm}
        filtered={filtered}
        onApply={() => setApplied(form)}
        onClear={() => setApplied(EMPTY_FORM)}
      />

      {query.isLoading ? (
        <div className="px-4 py-6 flex items-center gap-2 text-sm text-muted-foreground">
          <CircleNotch className="size-3.5 animate-spin" /> Loading…
        </div>
      ) : query.isError && !query.data ? (
        <SectionError
          message={`Couldn't load the audit log: ${query.error.message}`}
          onRetry={() => query.refetch()}
          retrying={query.isFetching}
          error={query.error}
        />
      ) : rows.length === 0 ? (
        <EmptyStateInline noun="audit events" qualifier={filtered ? "matching these filters" : undefined} />
      ) : (
        <>
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-border">
                  <th className="text-left text-muted-foreground font-medium px-4 py-2">Time</th>
                  <th className="text-left text-muted-foreground font-medium px-4 py-2">Actor</th>
                  <th className="text-left text-muted-foreground font-medium px-4 py-2">Action</th>
                  <th className="text-left text-muted-foreground font-medium px-4 py-2">Target</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {rows.map((r) => (
                  <tr key={r.id} className="hover:bg-elevated transition-colors">
                    <td className="px-4 py-2 font-mono text-muted-foreground whitespace-nowrap">{new Date(r.created_at).toLocaleString()}</td>
                    <td className="px-4 py-2 font-mono text-foreground/80">{r.actor}</td>
                    <td className="px-4 py-2 font-mono text-primary">{r.action}</td>
                    <td className="px-4 py-2 text-muted-foreground max-w-[16rem] truncate" title={r.target}>{r.target}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="px-4 py-3 border-t border-border flex items-center justify-between gap-3">
            <span className="text-xs text-muted-foreground">{rows.length} loaded{query.hasNextPage ? " — older events available" : ""}</span>
            {query.hasNextPage && (
              <Button size="sm" variant="outline" disabled={query.isFetchingNextPage} onClick={() => query.fetchNextPage()}>
                {query.isFetchingNextPage ? "Loading…" : "Load more"}
              </Button>
            )}
          </div>
          {query.isError && (
            <p role="alert" className="px-4 pb-3 text-xs text-destructive">Couldn&apos;t load more: {query.error.message}</p>
          )}
        </>
      )}
    </div>
  )
}

/** Background syncs whose last job failed: the sweep leaves them alone until the failure ages out, so say so and
 * offer to run it now. Renders nothing when no sync is waiting. */
function SyncStatusCard({ orgLogin }: { orgLogin: string }) {
  const queryClient = useQueryClient()
  const status = useQuery<PausedSync[]>({ queryKey: ["org-sync-status", orgLogin], queryFn: () => api.jobs.syncStatus(orgLogin) })
  const retry = useMutation({
    mutationFn: (jobId: number) => api.jobs.retry(orgLogin, jobId),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["org-sync-status", orgLogin] })
      queryClient.invalidateQueries({ queryKey: ["org-jobs", orgLogin] })
    },
  })
  const paused = status.data ?? []
  // A failed load or a refused retry (someone else already queued it) must stay visible with nothing paused.
  if (paused.length === 0 && !status.isError && !retry.isError) return null

  return (
    <div className="card mt-4" role="region" aria-label="Paused background syncs">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-title">Background syncs waiting to retry</span>
      </div>
      {status.isError && (
        <SectionError
          message={`Couldn't load the sync status: ${status.error.message}`}
          onRetry={() => status.refetch()}
          retrying={status.isFetching}
          error={status.error}
        />
      )}
      <ul className="divide-y divide-border">
        {paused.map((p) => (
          <li key={p.job_id} className="px-4 py-3 flex flex-wrap items-center gap-3 text-xs">
            <div className="min-w-0 flex-1">
              <p className="font-medium text-foreground">
                {jobTypeLabel(p.job_type)} failed {new Date(p.failed_at).toLocaleString()}
              </p>
              <p className="text-muted-foreground">
                Automatic retry not before {new Date(p.next_automatic_retry_at).toLocaleString()}
                {p.error ? ` · ${p.error}` : ""}
              </p>
            </div>
            {p.can_retry && (
              <Button size="sm" variant="outline" disabled={retry.isPending} onClick={() => retry.mutate(p.job_id)}>
                Retry now
              </Button>
            )}
          </li>
        ))}
      </ul>
      {retry.isError && (
        <p role="alert" className="px-4 pb-3 text-xs text-destructive">
          {retry.error.message}
        </p>
      )}
    </div>
  )
}

function JobsCard({ orgLogin }: { orgLogin: string }) {
  const queryClient = useQueryClient()
  const act = useMutation({
    mutationFn: ({ job, action }: { job: JobOut; action: "cancel" | "retry" }) =>
      action === "cancel" ? api.jobs.cancel(orgLogin, job.id) : api.jobs.retry(orgLogin, job.id),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["org-jobs", orgLogin] })
      queryClient.invalidateQueries({ queryKey: ["org-sync-status", orgLogin] })
    },
  })
  const query = useInfiniteQuery({
    queryKey: ["org-jobs", orgLogin],
    queryFn: ({ pageParam }) => api.jobs.listForOrg(orgLogin, { before_id: pageParam, limit: JOBS_PAGE_SIZE }),
    initialPageParam: undefined as number | undefined,
    getNextPageParam: (last) => (last.length === JOBS_PAGE_SIZE ? last[last.length - 1].id : undefined),
  })
  const jobs: JobOut[] = query.data?.pages.flat() ?? []
  // A notification links here with ?job=<id>: that row is marked and scrolled into view.
  const linkedJob = Number(useSearchParams()?.get("job")) || null
  const linkedJobLoaded = linkedJob !== null && jobs.some((j) => j.id === linkedJob)
  useEffect(() => {
    if (linkedJobLoaded) document.getElementById(`job-${linkedJob}`)?.scrollIntoView?.({ block: "center" })
  }, [linkedJob, linkedJobLoaded])

  return (
    <div className="card mt-4">
      <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3">
        <span className="section-title">Background jobs</span>
        <Button size="sm" variant="outline" onClick={() => query.refetch()} disabled={query.isFetching}>
          Refresh
        </Button>
      </div>
      {query.isLoading ? (
        <div className="px-4 py-6 flex items-center gap-2 text-sm text-muted-foreground">
          <CircleNotch className="size-3.5 animate-spin" /> Loading…
        </div>
      ) : query.isError && !query.data ? (
        <SectionError
          message={`Couldn't load jobs: ${query.error.message}`}
          onRetry={() => query.refetch()}
          retrying={query.isFetching}
        />
      ) : jobs.length === 0 ? (
        <EmptyStateInline noun="background jobs" />
      ) : (
        <>
          <div className="relative overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-border">
                  <th className="text-left text-muted-foreground font-medium px-4 py-2">Job</th>
                  <th className="text-left text-muted-foreground font-medium px-4 py-2">Type</th>
                  <th className="text-left text-muted-foreground font-medium px-4 py-2">Status</th>
                  <th className="text-left text-muted-foreground font-medium px-4 py-2">Result</th>
                  <th className="text-right text-muted-foreground font-medium px-4 py-2">Updated</th>
                  <th className="px-4 py-2"><span className="sr-only">Actions</span></th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {jobs.map((j) => (
                  <tr
                    key={j.id}
                    id={`job-${j.id}`}
                    aria-current={j.id === linkedJob ? "true" : undefined}
                    className={`hover:bg-elevated transition-colors ${j.id === linkedJob ? "bg-elevated outline outline-1 outline-primary" : ""}`}
                  >
                    <td className="px-4 py-2 font-mono text-muted-foreground">#{j.id}</td>
                    <td className="px-4 py-2 font-mono text-foreground/80">{j.job_type}</td>
                    <td className={`px-4 py-2 font-medium ${JOB_STATUS_COLOR[j.status]}`}>
                      {j.status}
                      {jobAttemptLabel(j) && <span className="block font-normal text-muted-foreground">{jobAttemptLabel(j)}</span>}
                    </td>
                    <td className="px-4 py-2 text-muted-foreground max-w-[18rem] truncate" title={j.result ?? undefined}>{j.result ?? "—"}</td>
                    <td className="px-4 py-2 text-right font-mono text-muted-foreground whitespace-nowrap">{new Date(j.updated_at).toLocaleString()}</td>
                    <td className="px-4 py-2 text-right whitespace-nowrap">
                      {j.can_cancel && (
                        <Button size="sm" variant="outline" aria-label={`Cancel job ${j.id}`} disabled={act.isPending} onClick={() => act.mutate({ job: j, action: "cancel" })}>
                          Cancel
                        </Button>
                      )}
                      {j.can_retry && (
                        <Button size="sm" variant="outline" aria-label={`Retry job ${j.id} now`} disabled={act.isPending} onClick={() => act.mutate({ job: j, action: "retry" })}>
                          Retry now
                        </Button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {act.isError && (
            <p role="alert" className="px-4 py-2 text-xs text-destructive border-t border-border">
              {act.error.message}
            </p>
          )}
          {linkedJob !== null && !jobs.some((j) => j.id === linkedJob) && (
            <p className="px-4 py-2 text-xs text-muted-foreground border-t border-border">
              Job #{linkedJob} isn&apos;t in the rows loaded so far{query.hasNextPage ? ": load more to find it." : "."}
            </p>
          )}
          {query.hasNextPage && (
            <div className="px-4 py-3 border-t border-border flex justify-center">
              <Button size="sm" variant="outline" disabled={query.isFetchingNextPage} onClick={() => query.fetchNextPage()}>
                {query.isFetchingNextPage ? "Loading…" : "Load more"}
              </Button>
            </div>
          )}
        </>
      )}
    </div>
  )
}

export default function OrgActivityPage() {
  const params = useParams<{ login: string }>()
  const orgLogin = params.login

  // Both lists are admin-only on the API; look up the caller's role so a plain member gets an
  // explanation, not two panels that can only 403. If the lookup itself fails, don't guess: show the
  // panels and let the API's verdict surface through their own error states.
  const membershipsQuery = useQuery<MyOrgMembership[]>({
    queryKey: ["my-orgs"],
    queryFn: () => api.orgs.mine(),
  })
  const role = membershipsQuery.data ? orgRoleFor(membershipsQuery.data, orgLogin) : undefined
  const notAdmin = role !== undefined && role !== "admin"

  return (
    <>
      <PageHeader title="Activity log" description={`Who did what in ${orgLogin}, and how its background jobs ran.`} />

      {membershipsQuery.isLoading ? (
        <div className="card px-4 py-6 flex items-center gap-2 text-sm text-muted-foreground">
          <CircleNotch className="size-3.5 animate-spin" /> Checking your access…
        </div>
      ) : notAdmin ? (
        <div className="card px-4 py-4">
          <span className="section-title">Activity log</span>
          <p className="text-xs text-muted-foreground mt-1">
            {role === "member"
              ? `The activity log for ${orgLogin} is limited to organization admins. You're a member, not an admin.`
              : `The activity log for ${orgLogin} needs an admin membership, and you don't have one for this organization.`}
          </p>
        </div>
      ) : (
        <>
          {/* keyed by org: a client-side org switch reuses this page, and org A's filters must not apply to org B */}
          <AuditCard key={`audit-${orgLogin}`} orgLogin={orgLogin} />
          <SyncStatusCard key={`sync-${orgLogin}`} orgLogin={orgLogin} />
          <JobsCard key={`jobs-${orgLogin}`} orgLogin={orgLogin} />
        </>
      )}
    </>
  )
}
