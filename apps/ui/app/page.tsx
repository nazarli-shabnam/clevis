"use client"

import { useEffect, useState } from "react"
import { Time } from "@/components/time"
import Link from "next/link"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { PageHeader } from "@/components/page-header"
import { SinceLastVisitCard } from "@/components/since-last-visit-card"
import { StatCard } from "@/components/stat-card"
import { StaleScanBanner } from "@/components/stale-scan-banner"
import { TargetScoreBanner } from "@/components/target-score-banner"
import { EventActivityList } from "@/components/event-activity-list"
import { ActivityByRepoCard } from "@/components/activity-by-repo-card"
import { AreaTimeChart } from "@/components/charts/area-time-chart"
import { scanChangesKey } from "@/components/scan-changes-card"
import { scanLabels } from "@/lib/scan-labels"
import { scoreChangeFrom, type ScoreChange } from "@/lib/score-change"
import { BarGroupChart } from "@/components/charts/bar-group-chart"
import { ArrowRight, Warning } from "@phosphor-icons/react"
import { api } from "@/lib/api/client"
import { useActiveScope } from "@/lib/active-scope"
import { isOrgMemberOnly, membersHref } from "@/lib/members-href"
import { useAuth } from "@/lib/auth-context"
import { CHART_COLORS } from "@/lib/charts/theme"
import { formatBytes, relativeTime } from "@/lib/format"
import { CompareCard } from "@/components/compare-card"
import { SectionError } from "@/components/section-error"
import { EmptyStateNoAccount } from "@/components/empty-state"
import { FirstRunChecklist } from "@/components/first-run-checklist"
import { useNonMemberOrg } from "@/lib/use-scope-membership"
import type { MyOrgMembership, MyViewIssueSummary, MyViewPRSummary } from "@/lib/api/types"

const MY_VIEW_TABS = [
  { id: "prs", label: "My PRs" },
  { id: "reviews", label: "Review Queue" },
  { id: "issues", label: "Assigned Issues" },
] as const

type MyViewTabId = (typeof MY_VIEW_TABS)[number]["id"]

function MyViewRow({ item }: { item: MyViewPRSummary | MyViewIssueSummary }) {
  return (
    <a
      href={item.html_url}
      target="_blank"
      rel="noreferrer"
      className="flex items-center justify-between px-3 py-2 text-sm hover:bg-elevated transition-colors"
    >
      <span className="flex flex-col min-w-0">
        <span className="text-foreground/90 truncate">{item.title}</span>
        <span className="text-[0.6875rem] text-muted-foreground font-mono">
          {item.repository} #{item.number}
        </span>
      </span>
      <span className="text-[0.6875rem] text-muted-foreground whitespace-nowrap shrink-0 ml-3">
        <Time iso={item.updated_at} />
      </span>
    </a>
  )
}

const quickActions = [
  { label: "Run Security Scan",  href: "/security" },
  { label: "Manage Caches",      href: "/repos" },
  // "/collaborators" is a sentinel resolved to the scope's org members page at render time.
  { label: "View Collaborators", href: "/collaborators" },
]

function LiveStatCard({ label, href, loading, configured, value, trend, change }: {
  label: string
  href: string
  loading: boolean
  configured: boolean
  value: number | undefined
  trend?: number[]
  change?: ScoreChange | null
}) {
  if (!configured) {
    return (
      <Link href={href} className="card px-4 py-4 block hover:bg-elevated transition-colors">
        <p className="telemetry-label mb-2 block">
          {label}
        </p>
        <p className="text-lg font-semibold text-foreground leading-none">
          Configure →
        </p>
      </Link>
    )
  }

  return <StatCard label={label} value={loading ? "…" : (value ?? "—")} trend={trend} change={change} />
}

export default function OverviewPage() {
  const { scope } = useActiveScope()
  const { user } = useAuth()
  const org = scope?.login ?? ""

  // Resolves members links to an org the user admins; same ["my-orgs"] key as the sidebar so the
  // request dedupes. Holds at /settings while loading rather than resolving off an empty [].
  const { data: memberships = [], isLoading: membershipsLoading, isSuccess: membershipsLoaded } = useQuery<MyOrgMembership[]>({
    queryKey: ["my-orgs"],
    queryFn: () => api.orgs.mine(),
  })
  const membersUrl = membershipsLoading ? "/settings" : membersHref(memberships, scope)
  // A saved-token scope with no membership: the checklist's installations read is member-only and would 403.
  const nonMemberOrg = useNonMemberOrg()
  const [orgChecked, setOrgChecked] = useState(false)
  useEffect(() => {
    setOrgChecked(true)
  }, [])

  // No token is sent: the API resolves the org's GitHub App installation, or a workspace admin's saved PAT,
  // server-side, so the secret never reaches the browser.
  const cockpitQuery = useQuery({
    queryKey: ["analytics.cockpit", org],
    queryFn: () => api.analytics.cockpit(org),
    enabled: org.trim().length > 0,
    retry: false,
    refetchInterval: 30_000,
  })
  const cockpit = cockpitQuery.data
  const queryClient = useQueryClient()
  // When the score was produced (org scopes only: the stored-scan route is org-gated). The same key and fetch as
  // the Security page, so the two share one cache entry and a finished scan refreshes both.
  const latestScanQuery = useQuery({
    queryKey: ["analytics.latest-scan", org],
    queryFn: () => api.analytics.latestScan(org),
    enabled: scope?.kind === "org" && org.trim().length > 0,
    retry: false,
    refetchInterval: 30_000,
  })
  const scannedAt = latestScanQuery.data?.scanned_at
  // The two latest scans compared (org scopes only), for "+3 vs last scan" on the score card. The same key and fetch
  // as the Security page's "changed since the last scan" card.
  const scanChangesQuery = useQuery({
    queryKey: scanChangesKey(org),
    queryFn: () => api.analytics.changes(org),
    enabled: scope?.kind === "org" && org.trim().length > 0,
    retry: false,
  })
  // The org's target score, for the banner and the trend line (the same key and fetch as the Security page). Only
  // members of the org can read it, so for any other scope it is simply absent.
  const targetQuery = useQuery({
    queryKey: ["target-score", org],
    queryFn: () => api.orgs.targetScore(org),
    enabled: scope?.kind === "org" && org.trim().length > 0 && memberships.some((m) => m.org_login.toLowerCase() === org.toLowerCase()),
    retry: false,
  })
  const target = targetQuery.data?.target ?? undefined
  // "Configure →" means there is no data source. The cockpit loading or having loaded proves there is one
  // (App installation or saved PAT); only a failed (or never-started) cockpit leaves the cards unconfigured.
  // Keyed on the data, not isSuccess: a failed background refetch keeps the previous data but flips the status
  // to "error", and one blip on the 30 s poll must not turn every card into "Configure →".
  const configured = cockpitQuery.isLoading || cockpit !== undefined

  // Best-effort: needs an App permission not requested by default, so retry: false and the card
  // renders only on success. Keyed by user because the QueryClient outlives logout/login, so keying
  // on org alone would let a member inherit an admin's cached billing data (CWE-200).
  const isOrgScope = scope?.kind === "org"
  const actionsUsageQuery = useQuery({
    queryKey: ["analytics.actions-usage", org, user?.id ?? "anon"],
    queryFn: () => api.analytics.actionsUsage(org),
    enabled: isOrgScope && org.trim().length > 0,
    retry: false,
  })
  const usage = actionsUsageQuery.data
  // Org-scoped only: the history is stored per org tenant. Best effort, so the chart simply stays hidden on error.
  const cacheHistoryQuery = useQuery({
    queryKey: ["analytics.cache-history", org, user?.id ?? "anon"],
    queryFn: () => api.analytics.cacheHistory(org, 30),
    enabled: isOrgScope && org.trim().length > 0,
    retry: false,
  })
  // The cockpit read records today's point, so the history read that started alongside it may predate that write.
  const cockpitUpdatedAt = cockpitQuery.dataUpdatedAt
  useEffect(() => {
    if (cockpitUpdatedAt > 0) queryClient.invalidateQueries({ queryKey: ["analytics.cache-history", org] })
  }, [cockpitUpdatedAt, org, queryClient])
  const cacheHistoryData = (cacheHistoryQuery.data ?? []).map((p) => ({ week: p.day.slice(5), value: Math.round(p.total_bytes / 1e6) }))

  const [myViewTab, setMyViewTab] = useState<MyViewTabId>("prs")
  const myViewQuery = useQuery({
    queryKey: ["analytics.my-view", org],
    queryFn: () => api.analytics.myView(org),
    enabled: org.trim().length > 0,
    retry: false,
  })
  const myView = myViewQuery.data

  const commitActivityData = (cockpit?.commit_activity_4w ?? []).map((value, i) => ({
    week: `W${i + 1}`,
    value,
  }))
  const scoreTrendLabels = scanLabels(cockpit?.score_trend.length ?? 0, cockpit?.score_trend_dates)
  const scoreTrendData = (cockpit?.score_trend ?? []).map((value, i) => ({
    week: scoreTrendLabels[i],
    value,
  }))
  const prMergeRateData = (cockpit?.pr_merge_rate_4w ?? []).map((b) => ({
    name: b.week,
    opened: b.opened,
    merged: b.merged,
  }))
  const cycleTimeData = (cockpit?.pr_cycle_time_8w ?? []).map((b, i) => ({
    week: `W${i + 1}`,
    value: b.avg_days,
  }))
  const releaseCadenceData = (cockpit?.release_cadence_4w ?? []).map((count, i) => ({
    name: `W${i + 1}`,
    releases: count,
  }))
  const atRiskRepos = cockpit?.at_risk_repos ?? []
  const milestones = cockpit?.milestones ?? []
  const myViewItems: (MyViewPRSummary | MyViewIssueSummary)[] =
    myViewTab === "prs" ? myView?.my_open_prs ?? [] : myViewTab === "reviews" ? myView?.review_requests ?? [] : myView?.assigned_issues ?? []

  const orgQueryError = cockpitQuery.error ?? myViewQuery.error
  // A query that failed with data already on screen is a failed refresh: keep the data, show only a hint.
  const orgQueryIsError = (cockpitQuery.isError && cockpit === undefined) || (myViewQuery.isError && myView === undefined)
  const refreshFailed = !orgQueryIsError && (cockpitQuery.isError || myViewQuery.isError)
  const orgQueryIsFetching = cockpitQuery.isFetching || myViewQuery.isFetching
  const orgQueryErrorMessage =
    orgQueryError instanceof Error ? orgQueryError.message : "Failed to load data for this organization."

  return (
    <>
      <PageHeader title="Overview" description="Your GitHub organization at a glance." />

      {orgChecked && !org && <EmptyStateNoAccount />}

      {org && <SinceLastVisitCard />}

      {org && orgQueryIsError && (
        <div className="card mb-6">
          <SectionError
            message={orgQueryErrorMessage}
            onRetry={() => { cockpitQuery.refetch(); myViewQuery.refetch() }}
            retrying={orgQueryIsFetching}
          />
        </div>
      )}

      {org && refreshFailed && (
        <p className="mb-4 text-xs text-muted-foreground" role="status">
          Couldn&apos;t refresh just now; showing the last data loaded. It retries automatically.
        </p>
      )}

      {org && !orgQueryIsError && cockpit?.degraded && (
        <div className="card mb-6 px-4 py-3 flex items-center gap-2 text-sm text-warning">
          <Warning size={16} weight="fill" />
          <span>Some data below may be incomplete — a GitHub call failed while loading this page.</span>
        </div>
      )}

      {org && !orgQueryIsError && cockpit?.aggregate_repo_limit != null && (
        <p className="mb-4 text-xs text-muted-foreground" role="status">
          Cache size, milestones, releases and (when read live from GitHub) commit activity cover the first{" "}
          {cockpit.aggregate_repo_limit} of {cockpit.repo_count} repositories.
        </p>
      )}

      {/* Role-dependent steps: hold the checklist back until membership is known (and skip it if the lookup failed). */}
      {org && (scope?.kind !== "org" || membershipsLoaded) && nonMemberOrg === null && (
        <FirstRunChecklist
          scope={scope}
          userId={user?.id ?? null}
          hasScan={cockpit !== undefined ? cockpit.latest_score != null : null}
          scanFailed={cockpitQuery.isError && cockpit === undefined}
          // Unknown (null) until the lookup succeeds: a failed one must not offer "Connect an organization".
          hasOrg={membershipsLoaded ? memberships.length > 0 : null}
          hasAutomationRun={cockpit?.has_automation_run ?? null}
          canInvite={scope?.kind === "org" && memberships.some((m) => m.org_login === scope.login && m.role === "admin")}
          isOrgMember={scope?.kind === "org" && isOrgMemberOnly(memberships, scope.login)}
          membersUrl={membersUrl}
        />
      )}

      <div className="grid grid-cols-2 lg:grid-cols-4 gap-px mb-6 border border-border bg-border">
        <LiveStatCard
          label="Repositories"
          href="/repos"
          loading={cockpitQuery.isLoading}
          configured={configured}
          value={cockpit?.repo_count}
        />
        <LiveStatCard
          label="Open PRs"
          href="/pulls"
          loading={cockpitQuery.isLoading}
          configured={configured}
          value={cockpit?.open_pr_count}
        />
        <LiveStatCard
          label="Security Score"
          href="/security"
          loading={cockpitQuery.isLoading}
          configured={configured}
          value={cockpit?.latest_score ?? undefined}
          trend={cockpit?.score_trend}
          change={scoreChangeFrom(scanChangesQuery.data, cockpit?.latest_score)}
        />
        <LiveStatCard
          label="Team Members"
          href={membersUrl}
          loading={cockpitQuery.isLoading}
          configured={configured}
          value={cockpit?.member_count ?? undefined}
        />
      </div>

      <TargetScoreBanner score={cockpit?.latest_score ?? null} target={target} />
      <StaleScanBanner scannedAt={scannedAt} staleAfterDays={latestScanQuery.data?.stale_after_days} scanHref="/security" />

      {org && (scannedAt || cockpitQuery.dataUpdatedAt > 0) && (
        <p className="-mt-4 mb-6 text-xs text-muted-foreground">
          {scannedAt ? `Security score from a scan ${relativeTime(scannedAt)}. ` : ""}
          {cockpitQuery.dataUpdatedAt > 0 ? `Numbers refreshed ${relativeTime(new Date(cockpitQuery.dataUpdatedAt).toISOString())}.` : ""}
        </p>
      )}

      {(cockpitQuery.isLoading || cockpit) && (
        // auto-fit collapses the empty track when the success-rate card is hidden, so one card fills the row.
        <div className="grid grid-cols-[repeat(auto-fit,minmax(11rem,1fr))] gap-px mb-6 border border-border bg-border">
          <Link href="/caches" className="block hover:bg-elevated transition-colors">
            <StatCard
              label="Actions cache in use"
              value={cockpit ? formatBytes(cockpit.total_cache_size_bytes) : "…"}
            />
          </Link>
          {cockpit?.cache_job_success_rate != null && (
            <Link href="/caches" className="block hover:bg-elevated transition-colors">
              <StatCard label="Cache clears succeeded" value={`${Math.round(cockpit.cache_job_success_rate * 100)}%`} />
            </Link>
          )}
        </div>
      )}

      {cockpit && org && <CompareCard login={org} cockpit={cockpit} memberships={memberships} />}

      <div className="grid gap-4 lg:grid-cols-2 mb-6">
        <div className="card">
          <div className="px-4 py-3 border-b border-border flex items-center gap-2">
            <span className="section-label">Commit Activity (4w)</span>
            {cockpit?.commit_activity_source === "aggregate" && (
              <span
                className="text-[0.6875rem] text-muted-foreground/70"
                title="Estimated from stored push events, not GitHub's exact commit count."
              >
                (estimated)
              </span>
            )}
          </div>
          <div className="p-4">
            {commitActivityData.length > 0 ? (
              <AreaTimeChart data={commitActivityData} label="Commits" color={CHART_COLORS.primary} height={200} />
            ) : (
              <p className="text-sm text-muted-foreground">No commit activity yet</p>
            )}
          </div>
        </div>

        {cacheHistoryQuery.isSuccess && cacheHistoryData.length > 1 && (
          <div className="card">
            <div className="px-4 py-3 border-b border-border">
              <span className="section-label">Actions Cache Size (30d)</span>
            </div>
            <div className="p-4">
              <AreaTimeChart data={cacheHistoryData} label="MB" color={CHART_COLORS.series[3]} height={200} />
            </div>
          </div>
        )}

        {actionsUsageQuery.isSuccess && usage && usage.total_minutes_used > 0 && (
          <div className="card">
            <div className="px-4 py-3 border-b border-border">
              <span className="section-label">Actions Usage (this month)</span>
            </div>
            <div className="p-4 flex flex-col gap-2">
              {(() => {
                const used = usage.total_minutes_used || 0
                const included = usage.included_minutes_used || 0
                const paid = usage.paid_minutes_used || 0
                // GitHub reports consumption, not the monthly allowance, so the bar splits usage into
                // included vs billed rather than showing a "% of quota".
                const paidPct = used > 0 ? Math.min(100, Math.round((paid / used) * 100)) : 0
                return (
                  <>
                    <div className="flex items-baseline justify-between text-sm">
                      <span className="tabular-nums font-medium text-foreground">
                        {Math.round(used).toLocaleString()} min
                      </span>
                      <span className="text-xs text-muted-foreground tabular-nums">used this month</span>
                    </div>
                    {used > 0 && (
                      <div className="h-1.5 bg-muted rounded-full overflow-hidden">
                        <div
                          className={`h-full rounded-full ${paidPct >= 20 ? "bg-yellow-400" : "bg-green-400"}`}
                          style={{ width: `${100 - paidPct}%` }}
                        />
                      </div>
                    )}
                    <p className="text-xs text-muted-foreground tabular-nums">
                      {Math.round(included).toLocaleString()} included
                      {paid > 0 && ` · ${Math.round(paid).toLocaleString()} billable`}
                    </p>
                    {Object.keys(usage.minutes_used_breakdown).length > 0 && (
                      <ul className="mt-1 flex flex-col gap-0.5 text-xs text-muted-foreground">
                        {Object.entries(usage.minutes_used_breakdown).map(([sku, mins]) => (
                          <li key={sku} className="flex justify-between tabular-nums">
                            <span>{sku}</span>
                            <span>{Math.round(mins).toLocaleString()}</span>
                          </li>
                        ))}
                      </ul>
                    )}
                  </>
                )
              })()}
            </div>
          </div>
        )}

        <div className="card">
          <div className="px-4 py-3 border-b border-border">
            <span className="section-label">Security Score</span>
          </div>
          <div className="p-4">
            {scoreTrendData.length > 1 ? (
              <AreaTimeChart data={scoreTrendData} label="Score" color={CHART_COLORS.series[1]} height={200} target={target} />
            ) : (
              <p className="text-sm text-muted-foreground">Run more scans to see a trend</p>
            )}
          </div>
        </div>

        <div className="card">
          <div className="px-4 py-3 border-b border-border">
            <span className="section-label">PR Merge Rate (4w)</span>
          </div>
          <div className="p-4">
            {prMergeRateData.length > 0 ? (
              <BarGroupChart
                data={prMergeRateData}
                bars={[
                  { key: "opened", color: CHART_COLORS.primary },
                  { key: "merged", color: CHART_COLORS.series[1] },
                ]}
                height={200}
              />
            ) : (
              <p className="text-sm text-muted-foreground">No pull request activity yet</p>
            )}
          </div>
        </div>

        <div className="card flex flex-col">
          <div className="px-4 py-3 border-b border-border flex items-center gap-2">
            <span className="section-label">Recent Highlights</span>
            {cockpit?.recent_events_stale && (
              <span
                className="text-[0.6875rem] text-warning"
                title="Activity ingestion hasn't synced recently — this list may be out of date."
              >
                (stale)
              </span>
            )}
            {cockpit?.activity_history_incomplete && (
              <span className="text-[0.6875rem] text-warning">
                (history may be incomplete: {cockpit.activity_history_incomplete})
              </span>
            )}
          </div>
          <EventActivityList
            events={cockpit?.recent_events ?? []}
            isLoading={cockpitQuery.isLoading}
            limit={5}
          />
          <Link
            href="/activity"
            className="group mt-auto flex items-center justify-center gap-1 border-t border-border px-4 py-2.5 text-xs font-medium text-muted-foreground hover:text-foreground transition-colors"
          >
            View full activity feed
            <ArrowRight className="size-3.5 shrink-0 transition-transform group-hover:translate-x-0.5" />
          </Link>
        </div>
      </div>

      {/* Webhook-backed, token-free; hidden for orgs without webhook data, which keep the cards above. */}
      {isOrgScope && (
        <div className="mb-6">
          <ActivityByRepoCard org={org} quiet />
        </div>
      )}

      {atRiskRepos.length > 0 && (
        <div className="card mb-6">
          <div className="px-4 py-3 border-b border-border">
            <span className="section-label">Needs Attention</span>
          </div>
          <div className="divide-y divide-border">
            {atRiskRepos.map((r) => (
              <div
                key={r.repo}
                className={`px-4 py-3 border-l-2 ${r.severity === "critical" ? "border-red-500" : "border-yellow-500"}`}
              >
                <div className="flex items-center gap-2">
                  <Warning className={`size-3.5 shrink-0 ${r.severity === "critical" ? "text-red-400" : "text-yellow-400"}`} />
                  <span className="text-sm font-mono text-foreground/90">{r.repo}</span>
                </div>
                <ul className="mt-1 ml-5 text-xs text-muted-foreground list-disc">
                  {r.reasons.map((reason) => <li key={reason}>{reason}</li>)}
                </ul>
              </div>
            ))}
          </div>
        </div>
      )}

      <div className="grid gap-4 lg:grid-cols-2 mb-6">
        <div className="card">
          <div className="px-4 py-3 border-b border-border">
            <span className="section-label">Milestone Burndown</span>
          </div>
          {milestones.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">No open milestones</p>
          ) : (
            <div className="divide-y divide-border">
              {milestones.map((m) => (
                <div key={`${m.repo}-${m.title}`} className="px-4 py-3">
                  <div className="flex items-center justify-between gap-2 mb-1.5">
                    <span className="text-sm text-foreground/90 truncate">
                      <span className="font-mono text-muted-foreground">{m.repo}</span> · {m.title}
                    </span>
                    <span
                      className={`stat-chip shrink-0 ${
                        m.state === "overdue"
                          ? "text-red-400 border-red-500/30"
                          : m.state === "at_risk"
                            ? "text-yellow-400 border-yellow-500/30"
                            : ""
                      }`}
                    >
                      {m.state.replace("_", " ")}
                    </span>
                  </div>
                  <div className="h-1.5 rounded-full bg-elevated overflow-hidden">
                    <div
                      className="h-full bg-primary"
                      style={{ width: `${Math.min(100, m.progress_pct)}%` }}
                    />
                  </div>
                  <p className="text-[0.6875rem] text-muted-foreground mt-1">
                    {m.closed_issues}/{m.open_issues + m.closed_issues} closed
                    {m.due_on && <> · due <Time iso={m.due_on} due /></>}
                  </p>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="card">
          <div className="px-4 py-3 border-b border-border flex items-center gap-1.5">
            {MY_VIEW_TABS.map((t) => (
              <button
                key={t.id}
                onClick={() => setMyViewTab(t.id)}
                aria-pressed={myViewTab === t.id}
                className={`text-xs font-medium px-2.5 py-1 rounded-md border transition-colors ${
                  myViewTab === t.id
                    ? "border-border bg-elevated text-foreground"
                    : "border-transparent text-muted-foreground hover:bg-elevated"
                }`}
              >
                {t.label}
              </button>
            ))}
          </div>
          {myViewQuery.isLoading ? (
            <p className="p-4 text-sm text-muted-foreground">Loading…</p>
          ) : myView?.identity_unresolved ? (
            <p className="p-4 text-sm text-muted-foreground">
              Clevis can’t tell who you are on GitHub for this account — sign in with GitHub
              (or add a personal access token) to see this.
            </p>
          ) : myViewItems.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">Nothing here right now</p>
          ) : (
            <div className="divide-y divide-border">
              {myViewItems.map((item) => <MyViewRow key={`${item.repository}-${item.number}`} item={item} />)}
            </div>
          )}
        </div>
      </div>

      <div className="grid gap-4 lg:grid-cols-2 mb-6">
        <div className="card">
          <div className="px-4 py-3 border-b border-border">
            <span className="section-label">Release Cadence (4w)</span>
          </div>
          <div className="p-4">
            {releaseCadenceData.some((d) => d.releases > 0) ? (
              <BarGroupChart
                data={releaseCadenceData}
                bars={[{ key: "releases", color: CHART_COLORS.series[1] }]}
                height={160}
              />
            ) : (
              <p className="text-sm text-muted-foreground">No releases in the last 4 weeks</p>
            )}
          </div>
        </div>

        <div className="card">
          <div className="px-4 py-3 border-b border-border">
            <span className="section-label">PR Cycle Time (8w, avg days)</span>
            {cockpit?.pr_cycle_time_8w?.some((w) => w.partial) && (
              <p className="text-[0.6875rem] text-muted-foreground mt-1">
                Busy weeks average a sample of 30 merged PRs.
              </p>
            )}
          </div>
          <div className="p-4">
            {cycleTimeData.some((d) => d.value > 0) ? (
              <AreaTimeChart data={cycleTimeData} label="days" color={CHART_COLORS.series[2]} height={160} />
            ) : (
              <p className="text-sm text-muted-foreground">No merged pull requests yet</p>
            )}
          </div>
        </div>
      </div>

      <div className="card mb-6">
        <div className="px-4 py-3 border-b border-border">
          <span className="section-label">Quick Actions</span>
        </div>
        <div className="p-2">
          {quickActions.map((action) => {
            const href = action.href === "/collaborators" ? membersUrl : action.href
            return (
            <Link
              key={href}
              href={href}
              className="flex items-center justify-between px-3 py-2.5 text-sm text-muted-foreground hover:text-foreground hover:bg-elevated transition-colors group"
            >
              {action.label}
              <ArrowRight className="size-3.5 shrink-0 opacity-0 group-hover:opacity-100 transition-opacity" />
            </Link>
            )
          })}
        </div>
      </div>
    </>
  )
}
