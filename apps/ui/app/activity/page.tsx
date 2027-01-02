"use client"

import { Suspense, useEffect, useRef, useState } from "react"
import { Time } from "@/components/time"
import Link from "next/link"
import { useSearchParams } from "next/navigation"
import { useQuery } from "@tanstack/react-query"
import { PageHeader } from "@/components/page-header"
import { ActivityByRepoCard, DEFAULT_ACTIVITY_DAYS } from "@/components/activity-by-repo-card"
import { ActivityList } from "@/components/activity-list"
import { EventFeed } from "@/components/event-feed"
import { HeatmapCalendar } from "@/components/charts/heatmap-calendar"
import { MyRecentJobsCard } from "@/components/my-recent-jobs-card"
import { HumanOnlyToggle } from "@/components/human-only-toggle"
import { SectionError } from "@/components/section-error"
import { EmptyStateNoAccount } from "@/components/empty-state"
import { ArrowRight } from "@phosphor-icons/react"
import { CHART_COLORS } from "@/lib/charts/theme"
import { api } from "@/lib/api/client"
import { heatmapWeekStart, weekLabel, weekWindow } from "@/lib/heatmap-weeks"
import { activityWeekCodec } from "@/lib/list-views"
import { useUrlView } from "@/lib/use-url-view"
import { useActiveScope } from "@/lib/active-scope"
import { writeActivityLastSeen } from "@/lib/activity-last-seen"
import { useAuth } from "@/lib/auth-context"

const WINDOW_OPTIONS = [
  { days: 1, label: "24h" },
  { days: 7, label: "7d" },
  { days: 30, label: "30d" },
] as const

const EVENTS_REFRESH_SECONDS = 30
const JOBS_SHOWN = 20
const HEATMAP_COLOR_SCALE = [CHART_COLORS.grid, "#1d4ed8", "#3b82f6", "#60a5fa", "#93c5fd"]

const queryErrorMessage = (error: unknown, fallback: string) => (error instanceof Error ? error.message : fallback)

// A heatmap cell can show activity the week's list cannot (#2217); the API says why.
const WEEK_NOTE_MESSAGES: Record<string, string> = {
  before_retention: "— some of that week's events are no longer stored; only the heatmap count remains for them",
  bots_only: "— only bot activity that week, which this list hides",
  beyond_live_history: "— that week is older than the events GitHub returned",
  partial_live_history: "— GitHub only returned part of that week; earlier events may be missing",
  capped: "— showing the newest events that week; there are more",
}

/** Says what a GitHub feed could not cover: repositories it failed to read, and the 20-repo reading cap (#2519). */
function FeedScope({ reposFailed, truncated }: { reposFailed?: number; truncated?: boolean }) {
  const notes = [
    ...(reposFailed ? [`Couldn't read ${reposFailed} ${reposFailed === 1 ? "repository" : "repositories"}.`] : []),
    ...(truncated ? ["Covers the 20 most recently pushed repositories."] : []),
  ]
  if (notes.length === 0) return null
  return <p className="px-4 py-2 text-xs text-muted-foreground border-t border-border">{notes.join(" ")}</p>
}

function ActivityView() {
  const { scope } = useActiveScope()
  const scopeKind = scope?.kind
  const scopeLogin = scope?.login

  // The by-repo window lives in the URL (?days=) so a view can be shared. Read once after mount to avoid a
  // hydration mismatch, then mirrored with replaceState (no history entries). It is also re-read whenever the
  // search params change, so a same-route navigation (Back/Forward, a link to /activity) moves the selector too.
  const [days, setDays] = useState<number>(DEFAULT_ACTIVITY_DAYS)
  const [daysRestored, setDaysRestored] = useState(false)
  // The heatmap week being drilled into (?week=yyyy-mm-dd, the Sunday it starts): the feed then lists that week.
  const [week, setWeek] = useState("")
  useUrlView({ week }, activityWeekCodec, (v) => setWeek(v.week))
  const [humanOnly, setHumanOnly] = useState(false)
  const searchParams = useSearchParams()
  const daysParam = searchParams?.get("days") ?? null
  // The params update that follows our own replaceState lags behind state; skip a value we wrote ourselves.
  const lastWritten = useRef<string | null>(null)
  useEffect(() => {
    if ((daysParam ?? "") === lastWritten.current) return
    const fromUrl = Number(daysParam)
    setDays(WINDOW_OPTIONS.some((o) => o.days === fromUrl) ? fromUrl : DEFAULT_ACTIVITY_DAYS)
    setDaysRestored(true)
  }, [daysParam])
  useEffect(() => {
    if (!daysRestored) return
    const params = new URLSearchParams(window.location.search)
    if (days === DEFAULT_ACTIVITY_DAYS) params.delete("days")
    else params.set("days", String(days))
    const qs = params.toString()
    lastWritten.current = days === DEFAULT_ACTIVITY_DAYS ? "" : String(days)
    window.history.replaceState(null, "", `${window.location.pathname}${qs ? `?${qs}` : ""}`)
  }, [daysRestored, days])

  // Marks the active account's cockpit events as read so the sidebar's unread badge clears. Stamped again
  // on leaving (or switching account, which re-runs this effect), so events that arrived while the page
  // was open don't come back as unread, and on pagehide for a tab that is closed rather than navigated away.
  useEffect(() => {
    if (!scopeKind || !scopeLogin) return
    const stamp = () => writeActivityLastSeen(scopeKind, scopeLogin)
    stamp()
    window.addEventListener("pagehide", stamp)
    return () => {
      window.removeEventListener("pagehide", stamp)
      stamp()
    }
  }, [scopeKind, scopeLogin])

  // /jobs is workspace-admin only; don't poll a 403 for everyone else.
  const { user } = useAuth()
  const isWorkspaceAdmin = !!user?.is_workspace_admin
  const jobsQuery = useQuery({
    queryKey: ["jobs"],
    queryFn: api.jobs.list,
    refetchInterval: 15_000,
    enabled: isWorkspaceAdmin,
  })
  const jobs = jobsQuery.data ?? []

  const org = scope?.login ?? ""
  // Events, failed runs and releases are org endpoints; a personal account would 404.
  const isOrg = scope?.kind === "org"

  // The API resolves the installation token (or a workspace admin's saved PAT) server-side.
  const token = ""
  const hasOrg = org.trim().length > 0
  const queriesEnabled = hasOrg

  const eventsQuery = useQuery({
    queryKey: ["github.events", org, week],
    queryFn: () => (week ? api.github.events(org, token, 100, weekWindow(week)) : api.github.events(org, token)),
    enabled: queriesEnabled && isOrg,
    retry: false,
    refetchInterval: EVENTS_REFRESH_SECONDS * 1000,
  })

  // The week note goes under the list, separate from the empty/filter-empty
  // message, whether or not the week listed anything (#2217).
  const weekNoteMessage = week ? WEEK_NOTE_MESSAGES[eventsQuery.data?.window_note ?? ""] : undefined
  const weekNote = weekNoteMessage ? (
    <p className="px-4 py-2 text-xs text-muted-foreground">{weekNoteMessage}</p>
  ) : null

  // Heatmap comes from the personal cockpit endpoint (no org membership needed); the same
  // resolved token works for it and the org-scoped calls below.
  const cockpitQuery = useQuery({
    queryKey: ["analytics.cockpit", org],
    queryFn: () => api.analytics.cockpit(org, token),
    enabled: queriesEnabled,
    retry: false,
  })
  const humanHeatmap = cockpitQuery.data?.commit_heatmap_52w_human ?? []
  const heatmapWeeks =
    humanOnly && humanHeatmap.length > 0 ? humanHeatmap : (cockpitQuery.data?.commit_heatmap_52w ?? [])

  // Clicking a heatmap week lists that week's events (again to go back); the feed is at the top of the page.
  const selectWeek = (index: number) => {
    const total = cockpitQuery.data?.commit_heatmap_52w.length ?? 0
    const start = heatmapWeekStart(index, total)
    setWeek((current) => (current === start ? "" : start))
    document.getElementById("activity-feed")?.scrollIntoView({ block: "start", behavior: "smooth" })
  }

  const failedRunsQuery = useQuery({
    queryKey: ["github.failed-runs", org],
    queryFn: () => api.github.failedRuns(org, token),
    enabled: queriesEnabled && isOrg,
    retry: false,
  })

  const releaseTimelineQuery = useQuery({
    queryKey: ["github.release-timeline", org],
    queryFn: () => api.github.releaseTimeline(org, token),
    enabled: queriesEnabled && isOrg,
    retry: false,
  })

  return (
    <>
      <PageHeader
        title="Activity"
        description="Recent GitHub activity and background jobs."
        actions={
          <Link
            href="/pulls"
            className="inline-flex items-center gap-1 text-xs font-medium text-muted-foreground hover:text-foreground transition-colors"
          >
            Open pull requests
            <ArrowRight className="size-3.5" />
          </Link>
        }
      />

      <div className="grid gap-4 lg:grid-cols-3">
        <div id="activity-feed" className={`${isWorkspaceAdmin ? "lg:col-span-2" : "lg:col-span-3"} card`}>
          <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3">
            <span className="section-label">Activity Feed</span>
            {week && (
              <button
                type="button"
                onClick={() => setWeek("")}
                aria-label={`Show the latest events again instead of the week of ${weekLabel(week)}`}
                className="stat-chip hover:bg-elevated"
              >
                Week of {weekLabel(week)} ✕
              </button>
            )}
            {hasOrg && <span className="stat-chip">auto-refreshes every {EVENTS_REFRESH_SECONDS}s</span>}
          </div>
          {!hasOrg ? (
            <EmptyStateNoAccount bare />
          ) : !isOrg ? (
            <p className="p-4 text-sm text-muted-foreground">The activity feed is available for organizations.</p>
          ) : eventsQuery.isError && !eventsQuery.data ? (
            <SectionError
              message={queryErrorMessage(eventsQuery.error, "Failed to load events.")}
              onRetry={() => eventsQuery.refetch()}
              retrying={eventsQuery.isFetching}
            />
          ) : (
            <>
              <EventFeed
                events={eventsQuery.data?.events ?? []}
                isLoading={eventsQuery.isLoading}
                emptyMessage={week ? "— no events in that week" : undefined}
              />
              {weekNote}
            </>
          )}
        </div>

        {isWorkspaceAdmin && (
          <div className="lg:col-span-1 card">
            <div className="px-4 py-3 border-b border-border flex items-center justify-between">
              <span className="section-label">Jobs</span>
              <span className="stat-chip">auto-refreshes every 15s</span>
            </div>
            {jobsQuery.isError && !jobsQuery.data ? (
              <SectionError
                message={queryErrorMessage(jobsQuery.error, "Failed to load jobs.")}
                onRetry={() => jobsQuery.refetch()}
                retrying={jobsQuery.isFetching}
              />
            ) : (
              <ActivityList jobs={jobs} isLoading={jobsQuery.isLoading} limit={JOBS_SHOWN} />
            )}
          </div>
        )}
      </div>

      {hasOrg && (
        <div className="grid gap-4 lg:grid-cols-2 mt-4">
          <div className="card lg:col-span-2">
            <div className="px-4 py-3 border-b border-border flex items-center gap-2">
              <span className="section-label">Commit Heatmap (52w)</span>
              {cockpitQuery.data?.commit_activity_source === "aggregate" && (
                <span
                  className="text-[0.6875rem] text-muted-foreground/70"
                  title="Estimated from stored push events, not GitHub's exact commit count."
                >
                  (estimated)
                </span>
              )}
              {(cockpitQuery.data?.commit_heatmap_52w_human?.length ?? 0) > 0 && (
                <HumanOnlyToggle id="heatmap-human-only" checked={humanOnly} onChange={setHumanOnly} />
              )}
            </div>
            <div className="p-4">
              {cockpitQuery.isError && !cockpitQuery.data ? (
                <SectionError
                  message={queryErrorMessage(cockpitQuery.error, "Failed to load commit activity.")}
                  onRetry={() => cockpitQuery.refetch()}
                  retrying={cockpitQuery.isFetching}
                />
              ) : heatmapWeeks.some((n) => n > 0) ? (
                <HeatmapCalendar
                  data={heatmapWeeks}
                  colorScale={HEATMAP_COLOR_SCALE}
                  cellLabel={(i) => `Week of ${weekLabel(heatmapWeekStart(i, heatmapWeeks.length))}`}
                  selectedIndex={
                    week
                      ? heatmapWeeks.findIndex(
                          (_, i) => heatmapWeekStart(i, heatmapWeeks.length) === week,
                        )
                      : null
                  }
                  onSelect={isOrg ? selectWeek : undefined}
                />
              ) : (
                <p className="text-sm text-muted-foreground">
                  {humanOnly ? "No human commit activity in the last year" : "No commit activity in the last year"}
                </p>
              )}
            </div>
          </div>

          {isOrg && (<>
          <MyRecentJobsCard org={org} />
          <div className="lg:col-span-2">
            <div className="flex items-center justify-end gap-1.5 mb-2" role="group" aria-label="Activity window">
              {WINDOW_OPTIONS.map((o) => (
                <button
                  key={o.days}
                  onClick={() => setDays(o.days)}
                  aria-pressed={days === o.days}
                  className={`text-xs font-mono px-2 py-1 border transition-colors ${
                    days === o.days
                      ? "border-primary bg-primary/10 text-foreground"
                      : "border-border text-muted-foreground hover:bg-elevated"
                  }`}
                >
                  {o.label}
                </button>
              ))}
            </div>
            <ActivityByRepoCard org={org} days={days} />
          </div>
          <div className="card" id="ci-failures">
            <div className="px-4 py-3 border-b border-border">
              <span className="section-label">CI Failure Log</span>
            </div>
            {failedRunsQuery.isError && !failedRunsQuery.data ? (
              <SectionError
                message={queryErrorMessage(failedRunsQuery.error, "Failed to load CI failures.")}
                onRetry={() => failedRunsQuery.refetch()}
                retrying={failedRunsQuery.isFetching}
              />
            ) : (
              <>
                {(failedRunsQuery.data?.runs.length ?? 0) === 0 ? (
                  (failedRunsQuery.data?.repos_failed ?? 0) > 0 ? (
                    // Nothing was read, so "no repeated CI failures" would be an all-clear we cannot give.
                    <p className="p-4 text-sm text-muted-foreground">Nothing to show from the repositories that could be read.</p>
                  ) : (
                    <p className="p-4 text-sm text-muted-foreground">No repeated CI failures</p>
                  )
                ) : (
                  <div className="divide-y divide-border">
                    {failedRunsQuery.data!.runs.map((r) => (
                      <a
                        key={`${r.repo}-${r.run_id}`}
                        href={r.url}
                        target="_blank"
                        rel="noreferrer"
                        className="flex items-center justify-between px-4 py-2.5 text-sm hover:bg-elevated transition-colors"
                      >
                        <span className="flex flex-col min-w-0">
                          <span className="text-foreground/90 truncate">{r.repo} · {r.workflow_name}</span>
                          <span className="text-[0.6875rem] text-muted-foreground">{r.branch} · {r.actor}</span>
                        </span>
                        <span className="stat-chip text-red-400 border-red-500/30 shrink-0 ml-2">
                          ×{r.consecutive_failures}
                        </span>
                      </a>
                    ))}
                  </div>
                )}
                <FeedScope reposFailed={failedRunsQuery.data?.repos_failed} truncated={failedRunsQuery.data?.repos_truncated} />
              </>
            )}
          </div>

          <div className="card">
            <div className="px-4 py-3 border-b border-border">
              <span className="section-label">Release Timeline</span>
            </div>
            {releaseTimelineQuery.isError && !releaseTimelineQuery.data ? (
              <SectionError
                message={queryErrorMessage(releaseTimelineQuery.error, "Failed to load releases.")}
                onRetry={() => releaseTimelineQuery.refetch()}
                retrying={releaseTimelineQuery.isFetching}
              />
            ) : (
              <>
                {(releaseTimelineQuery.data?.releases.length ?? 0) === 0 ? (
                  (releaseTimelineQuery.data?.repos_failed ?? 0) > 0 ? (
                    <p className="p-4 text-sm text-muted-foreground">Nothing to show from the repositories that could be read.</p>
                  ) : (
                    <p className="p-4 text-sm text-muted-foreground">No releases in the last 90 days</p>
                  )
                ) : (
                  <div className="divide-y divide-border">
                    {releaseTimelineQuery.data!.releases.map((r) => (
                      <a
                        key={r.url}
                        href={r.url}
                        target="_blank"
                        rel="noreferrer"
                        className="flex items-center justify-between px-4 py-2.5 text-sm hover:bg-elevated transition-colors"
                      >
                        <span className="flex flex-col min-w-0">
                          <span className="text-foreground/90 truncate">
                            {r.repo} · {r.name}
                            {r.is_prerelease && <span className="stat-chip ml-1.5 align-middle">pre-release</span>}
                          </span>
                          <span className="text-[0.6875rem] text-muted-foreground truncate">{r.body_preview}</span>
                        </span>
                        <span className="text-[0.6875rem] text-muted-foreground whitespace-nowrap shrink-0 ml-2">
                          <Time iso={r.published_at} />
                        </span>
                      </a>
                    ))}
                  </div>
                )}
                <FeedScope reposFailed={releaseTimelineQuery.data?.repos_failed} truncated={releaseTimelineQuery.data?.repos_truncated} />
              </>
            )}
          </div>
          </>)}
        </div>
      )}
    </>
  )
}

// useSearchParams must sit under a Suspense boundary or static prerendering bails out.
export default function ActivityPage() {
  return (
    <Suspense fallback={null}>
      <ActivityView />
    </Suspense>
  )
}
