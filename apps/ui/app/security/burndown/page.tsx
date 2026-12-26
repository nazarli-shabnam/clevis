"use client"

import { useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useSearchParams } from "next/navigation"
import { useQuery } from "@tanstack/react-query"
import { PageHeader } from "@/components/page-header"
import { SectionError } from "@/components/section-error"
import { Skeleton } from "@/components/ui/skeleton"
import { AreaTimeChart } from "@/components/charts/area-time-chart"
import { api } from "@/lib/api/client"
import { useActiveScope } from "@/lib/active-scope"
import { toCsv } from "@/lib/csv"
import { downloadTextFile } from "@/lib/download"
import { githubWebUrl } from "@/lib/github-web"
import {
  BURNDOWN_WINDOWS,
  DEFAULT_BURNDOWN_VIEW,
  burndownRepoHref,
  burndownViewFromParams,
  burndownViewToParams,
  visibleBurndownRepos,
  type BurndownView,
} from "@/lib/burndown-view"
import type { DependabotBurndown } from "@/lib/api/types"

const days = (value: number | null) => (value == null ? "—" : `${value}d`)
// GitHub's URL segment per alert kind; the numbers are per kind, so the wrong segment opens another alert or a 404.
const ALERT_PATH: Record<DependabotBurndown["repos"][number]["oldest_alert_kind"], string> = {
  dependabot: "dependabot",
  code_scanning: "code-scanning",
}

const BURNDOWN_KIND_LABELS: Record<BurndownView["kind"], string> = {
  dependabot: "Dependabot",
  code_scanning: "Code scanning",
  all: "Dependabot and code scanning",
}

export default function DependabotBurndownPage() {
  const { scope } = useActiveScope()
  const org = scope?.kind === "org" ? scope.login : ""

  // Window, severity, sort and repo live in the URL so a view can be shared and notifications can deep-link.
  // Read after mount (no hydration mismatch) and again whenever the search params change, so a notification link
  // clicked while this page is already open moves the view too (Next keeps the page mounted). The view is mirrored
  // back with replaceState (no history entries); a query this page wrote itself is skipped (`lastWritten`), so the
  // lagging params update that follows our own replaceState can't overwrite newer state.
  const [view, setView] = useState<BurndownView>(DEFAULT_BURNDOWN_VIEW)
  const [restored, setRestored] = useState(false)
  const lastWritten = useRef<string | null>(null)
  const urlQuery = useSearchParams()?.toString() ?? ""
  useEffect(() => {
    if (window.location.search.slice(1) === lastWritten.current) return
    setView(burndownViewFromParams(new URLSearchParams(window.location.search)))
    setRestored(true)
  }, [urlQuery])
  useEffect(() => {
    if (!restored) return
    const qs = burndownViewToParams(view).toString()
    lastWritten.current = qs
    window.history.replaceState(null, "", `${window.location.pathname}${qs ? `?${qs}` : ""}`)
  }, [restored, view])
  const update = (patch: Partial<BurndownView>) => setView((v) => ({ ...v, ...patch }))

  const query = useQuery<DependabotBurndown>({
    queryKey: ["dependabot-burndown", org, view.days, view.kind],
    queryFn: () => api.security.dependabotBurndown(org, view.days, view.kind),
    enabled: !!org && restored,
    retry: false,
  })
  const data = query.data
  const repos = visibleBurndownRepos(data?.repos ?? [], view)

  const chart = (data?.trend ?? []).map((p) => ({ week: p.date.slice(5), value: p.critical + p.high }))
  // The repositories table exactly as filtered and sorted above, for handing SLA performance to an auditor.
  const exportCsv = () => {
    const csv = toCsv(repos, [
      { header: "repository", value: (r) => r.repo },
      { header: "open_critical", value: (r) => r.open.critical ?? 0 },
      { header: "open_high", value: (r) => r.open.high ?? 0 },
      { header: "sla_breaches", value: (r) => r.breaches },
      { header: "oldest_age_days", value: (r) => r.oldest_age_days },
      { header: "oldest_alert_number", value: (r) => r.oldest_alert_number },
    ])
    const stamp = new Date().toISOString().slice(0, 10)
    downloadTextFile(`clevis-${view.kind.replace("_", "-")}-burndown-${org}-${view.days}d-${stamp}.csv`, csv, "text/csv")
  }
  const alertNoun = BURNDOWN_KIND_LABELS[view.kind]
  const totalBreaches = (data?.severities ?? []).reduce((sum, s) => sum + s.breaches, 0)

  return (
    <>
      <PageHeader
        title={view.kind === "dependabot" ? "Dependabot burn-down" : `${alertNoun} burn-down`}
        description="How long critical and high alerts stay open, against your SLA."
        actions={
          <Link href="/security" className="text-xs text-primary hover:underline">
            Back to Health &amp; Security
          </Link>
        }
      />

      {org && (
        <div className="flex flex-wrap items-center gap-x-6 gap-y-2 mb-4 text-xs" role="group" aria-label="Burn-down controls">
          <label className="flex items-center gap-2 text-muted-foreground">
            Window
            <select
              value={view.days}
              onChange={(e) => update({ days: Number(e.target.value) })}
              className="bg-background border border-border px-2 py-1 text-foreground"
            >
              {BURNDOWN_WINDOWS.map((d) => (
                <option key={d} value={d}>
                  {d} days
                </option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-2 text-muted-foreground">
            Alerts
            <select
              value={view.kind}
              onChange={(e) => update({ kind: e.target.value as BurndownView["kind"] })}
              className="bg-background border border-border px-2 py-1 text-foreground"
            >
              <option value="dependabot">Dependabot</option>
              <option value="code_scanning">Code scanning</option>
              <option value="all">Both</option>
            </select>
          </label>
          <label className="flex items-center gap-2 text-muted-foreground">
            Severity
            <select
              value={view.severity}
              onChange={(e) => update({ severity: e.target.value as BurndownView["severity"] })}
              className="bg-background border border-border px-2 py-1 text-foreground"
            >
              <option value="all">Critical + high</option>
              <option value="critical">Critical</option>
              <option value="high">High</option>
            </select>
          </label>
          <label className="flex items-center gap-2 text-muted-foreground">
            Sort
            <select
              value={view.sort}
              onChange={(e) => update({ sort: e.target.value as BurndownView["sort"] })}
              className="bg-background border border-border px-2 py-1 text-foreground"
            >
              <option value="age">Oldest alert</option>
              <option value="breaches">Most SLA breaches</option>
            </select>
          </label>
          {view.repo && (
            <button onClick={() => update({ repo: "" })} className="stat-chip hover:bg-elevated" title="Show all repositories">
              {view.repo} ✕
            </button>
          )}
        </div>
      )}

      {!org && <p className="text-sm text-muted-foreground">Select an organization in the sidebar first.</p>}
      {query.isLoading && <Skeleton className="h-40 w-full" />}
      {query.isError && <SectionError message={query.error.message} onRetry={() => query.refetch()} retrying={query.isFetching} />}

      {data && (
        <div className="flex flex-col gap-5">
          <div className="card">
            <div className="px-4 py-3 border-b border-border flex items-center justify-between">
              <span className="section-label">Open alerts by severity</span>
              <span className={`stat-chip ${totalBreaches > 0 ? "text-destructive" : ""}`}>
                {totalBreaches} SLA breach{totalBreaches === 1 ? "" : "es"}
              </span>
            </div>
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead>
                  <tr className="border-b border-border text-muted-foreground">
                    <th className="font-medium px-4 py-2 text-left">Severity</th>
                    <th className="font-medium px-4 py-2 text-right">Open</th>
                    <th className="font-medium px-4 py-2 text-right">Median age</th>
                    <th className="font-medium px-4 py-2 text-right">Oldest</th>
                    <th className="font-medium px-4 py-2 text-right">SLA</th>
                    <th className="font-medium px-4 py-2 text-right">Breaches</th>
                    <th className="font-medium px-4 py-2 text-right">Breach within {data.forecast_days}d</th>
                    <th className="font-medium px-4 py-2 text-right" title={`Mean open-to-fixed time of alerts fixed in the last ${data.window_days} days`}>
                      Mean time to fix
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border">
                  {data.severities.map((s) => (
                    <tr key={s.severity}>
                      <td className="px-4 py-2.5 capitalize">{s.severity}</td>
                      <td className="px-4 py-2.5 text-right font-mono">{s.open}</td>
                      <td className="px-4 py-2.5 text-right font-mono">{days(s.median_age_days)}</td>
                      <td className="px-4 py-2.5 text-right font-mono">{days(s.oldest_age_days)}</td>
                      <td className="px-4 py-2.5 text-right font-mono">{days(s.sla_days)}</td>
                      {/* "Both" with differing windows has no single SLA to show, yet each alert is still judged against its
                          own kind's window: keep a count, and dash only a severity nothing is measured for. */}
                      <td className={`px-4 py-2.5 text-right font-mono ${s.breaches > 0 ? "text-destructive" : ""}`}>
                        {s.sla_days == null && s.breaches === 0 ? "—" : s.breaches}
                      </td>
                      <td className={`px-4 py-2.5 text-right font-mono ${s.at_risk > 0 ? "text-yellow-400" : ""}`}>
                        {s.sla_days == null && s.at_risk === 0 ? "—" : s.at_risk}
                      </td>
                      <td className="px-4 py-2.5 text-right font-mono" title={`${s.fixed_count} fixed`}>{days(s.mttr_days)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <div className="card">
            <div className="px-4 py-3 border-b border-border">
              <span className="section-label">Open critical + high, last {data.window_days} days</span>
            </div>
            <div className="p-4">
              <AreaTimeChart data={chart} label="Open critical + high" height={200} />
            </div>
          </div>

          <div className="card">
            <div className="px-4 py-3 border-b border-border flex items-center justify-between">
              <span className="section-label">Repositories</span>
              {repos.length > 0 && (
                <button type="button" onClick={exportCsv} className="text-xs text-primary hover:underline">
                  Download CSV
                </button>
              )}
            </div>
            {data.repos_total > data.repos.length && (
              <p className="px-4 py-2 text-xs text-muted-foreground border-b border-border">
                The {data.repos.length} repositories with the most breaches were returned, of {data.repos_total}; filters apply to those. The totals above include all of them.
              </p>
            )}
            {data.repos.length === 0 ? (
              <p className="px-4 py-4 text-sm text-muted-foreground">No open {alertNoun} alerts.</p>
            ) : repos.length === 0 ? (
              <p className="px-4 py-4 text-sm text-muted-foreground">No repositories match these filters.</p>
            ) : (
              <ul className="divide-y divide-border">
                {repos.map((r) => (
                  <li key={r.repo} className="px-4 py-2.5 flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-xs">
                    <span className="flex flex-wrap items-center gap-x-3 gap-y-1 min-w-0">
                      {burndownRepoHref(r.repo) ? (
                        <Link href={burndownRepoHref(r.repo)!} className="font-mono text-primary hover:underline break-all">
                          {r.repo}
                        </Link>
                      ) : (
                        <span className="font-mono break-all">{r.repo}</span>
                      )}
                      <a
                        href={githubWebUrl(`${r.repo}/security/${ALERT_PATH[r.oldest_alert_kind]}/${r.oldest_alert_number}`)}
                        target="_blank"
                        rel="noreferrer"
                        className="text-muted-foreground hover:text-foreground whitespace-nowrap"
                        aria-label={`Open the oldest alert of ${r.repo} on GitHub`}
                      >
                        oldest alert ↗
                      </a>
                    </span>
                    <span className="text-muted-foreground">
                      {r.open.critical} critical · {r.open.high} high · oldest {days(r.oldest_age_days)}
                      {r.breaches > 0 && <span className="text-destructive"> · {r.breaches} breaching SLA</span>}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <p className="text-xs text-muted-foreground">
            Based on alerts received by webhook since the GitHub App was connected (open alerts are also read from GitHub when the App is installed and again about monthly, but alerts that were already closed before that are not).
            Closed alerts use their last update as the close date. SLA days are set in Settings &rarr; Instance Configuration.
          </p>
        </div>
      )}
    </>
  )
}
