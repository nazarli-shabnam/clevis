"use client"

// URL: /repos/<owner~name>; param holds owner and repo joined with "~".

import { useEffect, useRef, useState } from "react"
import { Time } from "@/components/time"
import { RepoCheckHistoryCard } from "@/components/repo-check-history"
import { useParams } from "next/navigation"
import Link from "next/link"
import { useQuery } from "@tanstack/react-query"
import { PageHeader } from "@/components/page-header"
import { FlowMetricsCard } from "@/components/flow-metrics-card"
import { Skeleton } from "@/components/ui/skeleton"
import { SectionError } from "@/components/section-error"
import { GitPullRequest, ArrowSquareOut, Star, GitFork, Eye, ShieldCheck, ShieldWarning, Shield } from "@phosphor-icons/react"
import { api } from "@/lib/api/client"
import type { CheckWaiver, RepoSecurityRow } from "@/lib/api/types"
import { githubWebUrl } from "@/lib/github-web"
import { setActiveScope } from "@/lib/active-scope"
import { OrgScopePrompt } from "@/components/scope-deep-link"
import { parseOwnerRepo } from "@/lib/repo-segment"
import { AreaTimeChart } from "@/components/charts/area-time-chart"
import { BarGroupChart } from "@/components/charts/bar-group-chart"
import { HeatmapCalendar } from "@/components/charts/heatmap-calendar"
import { HumanOnlyToggle } from "@/components/human-only-toggle"
import { CHART_COLORS } from "@/lib/charts/theme"
import { CachePanel } from "@/components/repo/cache-panel"
import { cn } from "@/lib/utils"

const HEATMAP_SCALE = [CHART_COLORS.grid, "#1e3a8a", "#1d4ed8", "#3b82f6", "#60a5fa"]

type Tab = "overview" | "cache" | "security"

const TABS: { id: Tab; label: string }[] = [
  { id: "overview", label: "Overview" },
  { id: "cache", label: "Actions Cache" },
  { id: "security", label: "Security" },
]

function tabButtonId(id: Tab) { return `repo-tab-${id}` }
function tabPanelId(id: Tab) { return `repo-tabpanel-${id}` }

type Tone = "good" | "bad" | "unknown"

const TONE_STYLES: Record<Tone, { Icon: typeof ShieldCheck; color: string }> = {
  good: { Icon: ShieldCheck, color: "text-green-400" },
  bad: { Icon: ShieldWarning, color: "text-red-400" },
  unknown: { Icon: Shield, color: "text-muted-foreground" },
}

// The active waiver (if any) covering this repo for a check; a repo-scoped waiver names bare repo
// names and the server compares them case-insensitively.
function activeWaiver(waivers: CheckWaiver[] | undefined, checkId: string, repo: string): CheckWaiver | undefined {
  const name = repo.toLowerCase()
  return waivers?.find(
    (w) => w.active && w.check_id === checkId && (w.repos === null || w.repos.some((r) => r.toLowerCase() === name)),
  )
}

function SecurityStatusRow({
  label,
  tone,
  goodLabel,
  badLabel,
  waiver,
  link,
}: {
  label: string
  tone: Tone
  goodLabel: string
  badLabel: string
  waiver?: CheckWaiver
  link?: { href: string; text: string; external?: boolean; onClick?: () => void }
}) {
  const { Icon, color } = TONE_STYLES[tone]
  const text = tone === "good" ? goodLabel : tone === "bad" ? badLabel : "Unknown"
  return (
    <div className="flex items-center gap-2 text-xs">
      <Icon className={`size-4 shrink-0 ${color}`} />
      <span className="text-foreground">{label}</span>
      {link && (link.external ? (
        <a
          href={link.href}
          target="_blank"
          rel="noreferrer"
          className="text-muted-foreground hover:text-foreground underline underline-offset-2"
        >
          {link.text}
        </a>
      ) : (
        <Link
          href={link.href}
          onClick={link.onClick}
          className="text-muted-foreground hover:text-foreground underline underline-offset-2"
        >
          {link.text}
        </Link>
      ))}
      {waiver && tone === "bad" && (
        <span
          className="rounded bg-muted px-1.5 py-0.5 text-[0.6875rem] text-muted-foreground"
          title={`${waiver.reason} (owner: ${waiver.owner})`}
        >
          Waived until {new Date(waiver.expires_at).toLocaleDateString()}
        </span>
      )}
      <span className={`ml-auto font-medium ${color}`}>{text}</span>
    </div>
  )
}

function MatrixRows({
  row,
  owner,
  repo,
  waivers,
  personalOwner,
}: {
  row: RepoSecurityRow
  owner: string
  repo: string
  waivers: CheckWaiver[] | undefined
  personalOwner: boolean
}) {
  const tone = (dimension: string, ok: boolean): Tone =>
    row.unknown_dimensions.includes(dimension) ? "unknown" : ok ? "good" : "bad"
  const scopeToOrg = () => setActiveScope({ kind: "org", login: owner })
  return (
    <>
      <SecurityStatusRow
        label="Dependabot alerts"
        tone={tone("dependabot", row.dependabot_critical_count === 0 && row.dependabot_high_count === 0)}
        goodLabel="No critical/high"
        badLabel={`${row.dependabot_critical_count} critical, ${row.dependabot_high_count} high`}
        waiver={activeWaiver(waivers, "repository_dependabot_alerts_clear", repo)}
        link={personalOwner ? undefined : { href: "/security/burndown", text: "Burndown", onClick: scopeToOrg }}
      />
      <SecurityStatusRow
        label="Code scanning alerts"
        tone={tone("code_scanning", row.code_scanning)}
        goodLabel="Clear"
        badLabel="Open alerts"
        waiver={activeWaiver(waivers, "repository_code_scanning_alerts_clear", repo)}
        link={{ href: githubWebUrl(`${owner}/${repo}/security/code-scanning`), text: "On GitHub", external: true }}
      />
      <SecurityStatusRow
        label="Force pushes to default branch"
        tone={tone("force_push", !row.force_push_allowed)}
        goodLabel="Blocked"
        badLabel="Allowed"
        waiver={activeWaiver(waivers, "repository_default_branch_no_force_push", repo)}
      />
    </>
  )
}

export default function RepoDetailPage() {
  const params = useParams<{ repo: string }>()
  const parsed = parseOwnerRepo(params.repo || "")
  const owner = parsed?.owner ?? ""
  const repo = parsed?.repo ?? ""
  // The org-wide report, burn-down and alerts pages are org-only, so a personal account is never switched into an
  // org scope to reach them (and is not offered the links). The owner's own type decides, not the active scope;
  // until memberships load it is treated as personal so the links never appear for the wrong kind of owner.
  const { data: memberships } = useQuery({ queryKey: ["my-orgs"], queryFn: () => api.orgs.mine() })
  const personalOwner = !memberships?.some((m) => m.org_login.toLowerCase() === owner.toLowerCase())

  const [tab, setTab] = useState<Tab>("overview")
  const [humanOnly, setHumanOnly] = useState(false)
  // The API resolves the installation token server-side (falling back to a saved token for a workspace
  // admin), so the page never fetches or holds a PAT; "" is what the sibling pages pass too.
  const token = ""

  const tabRefs = useRef<Record<Tab, HTMLButtonElement | null>>({ overview: null, cache: null, security: null })

  // Keeps the tab in the URL (?tab=security) so it survives a reload and can be shared; Overview is the default
  // and stays out of it. replaceState (supported by the Next router) so tab changes don't pile up history entries.
  function selectTab(id: Tab) {
    setTab(id)
    const url = new URL(window.location.href)
    if (id === "overview") url.searchParams.delete("tab")
    else url.searchParams.set("tab", id)
    window.history.replaceState(window.history.state, "", url)
  }

  function focusTab(id: Tab) {
    selectTab(id)
    tabRefs.current[id]?.focus()
  }

  // WAI-ARIA tabs pattern: arrow keys move focus + selection between tabs
  // (roving tabindex — only the active tab is in the normal Tab order).
  function handleTabKeyDown(e: React.KeyboardEvent<HTMLButtonElement>, index: number) {
    let nextIndex: number | null = null
    if (e.key === "ArrowRight") nextIndex = (index + 1) % TABS.length
    else if (e.key === "ArrowLeft") nextIndex = (index - 1 + TABS.length) % TABS.length
    else if (e.key === "Home") nextIndex = 0
    else if (e.key === "End") nextIndex = TABS.length - 1
    if (nextIndex !== null) {
      e.preventDefault()
      focusTab(TABS[nextIndex].id)
    }
  }

  useEffect(() => {
    // /repos/<repo>?tab=security opens that tab (the burn-down page links here). Read after mount to match
    // the server render, so the page shows Overview for a moment first.
    const wanted = new URLSearchParams(window.location.search).get("tab")
    setTab(TABS.find((t) => t.id === wanted)?.id ?? "overview")
  }, [params.repo])

  const statsQuery = useQuery({
    queryKey: ["repo-detail-stats", owner, repo, token],
    queryFn: () => api.repos.stats(owner, repo, token),
    enabled: !!owner && !!repo,
  })

  const pullsQuery = useQuery({
    queryKey: ["repo-detail-pulls", owner, repo, token],
    queryFn: () => api.repos.pulls(owner, repo, token),
    enabled: !!owner && !!repo,
  })

  // Gated on the Security tab being opened, so the Overview/Cache tabs never fire it.
  const securityQuery = useQuery({
    queryKey: ["repo-detail-security", owner, repo, token],
    queryFn: () => api.repos.security(owner, repo, token),
    enabled: tab === "security" && !!owner && !!repo,
  })

  // The org matrix's cell for this repo (Dependabot, code scanning, force push), fetched for just this repo.
  const securityRowQuery = useQuery({
    queryKey: ["repo-detail-security-row", owner, repo, token],
    queryFn: () => api.security.repoRow(owner, repo, token),
    enabled: tab === "security" && !!owner && !!repo,
  })

  // Waivers are org-scoped; a personal account has none, and a failed lookup just means no badge.
  const waiversQuery = useQuery({
    queryKey: ["repo-detail-waivers", owner],
    queryFn: () => api.waivers.list(owner),
    enabled: tab === "security" && !!owner,
    retry: false,
  })

  if (!parsed) {
    return (
      <>
        <PageHeader title="Repository" description="Invalid repository route." />
        <div className="card px-4 py-6 text-sm text-muted-foreground">
          Expected URL format: <span className="font-mono">/repos/owner~repo</span>
        </div>
      </>
    )
  }

  const commitActivity = statsQuery.data?.commit_activity ?? []
  const isEstimatedActivity = statsQuery.data?.commit_activity_source === "aggregate"
  const areaData = commitActivity.map((w) => ({
    week: new Date(w.week * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" }),
    value: w.total,
  }))
  const hasHumanData = commitActivity.some((w) => w.human_total !== undefined)
  const heatmapData = commitActivity.map((w) => (humanOnly && hasHumanData ? (w.human_total ?? 0) : w.total))
  const topContributors = [...(statsQuery.data?.contributors ?? [])]
    .sort((a, b) => b.total - a.total)
    .slice(0, 8)
    .map((c) => ({ name: c.author?.login ?? "unknown", commits: c.total }))

  return (
    <>
      <PageHeader
        title={repo}
        description={`${owner}/${repo}`}
        actions={
          <span className="inline-flex items-center gap-1.5 stat-chip">
            <GitPullRequest className="size-3.5" />
            {pullsQuery.isError ? (
              // A failed request must not read as "0 open PRs" (a healthy-looking repo).
              <>
                <span title={pullsQuery.error.message}>PRs unavailable</span>
                <button
                  type="button"
                  className="underline underline-offset-2 hover:text-foreground"
                  onClick={() => pullsQuery.refetch()}
                  disabled={pullsQuery.isFetching}
                >
                  Retry
                </button>
              </>
            ) : (
              <>{pullsQuery.isLoading ? "…" : (pullsQuery.data?.total ?? 0)} open PRs</>
            )}
          </span>
        }
      />

      <OrgScopePrompt owner={owner} />

      <div className="flex items-center gap-1 border-b border-border mb-4" role="tablist">
        {TABS.map((t, i) => (
          <button
            key={t.id}
            ref={(el) => { tabRefs.current[t.id] = el }}
            role="tab"
            id={tabButtonId(t.id)}
            aria-controls={tabPanelId(t.id)}
            aria-selected={tab === t.id}
            tabIndex={tab === t.id ? 0 : -1}
            onClick={() => selectTab(t.id)}
            onKeyDown={(e) => handleTabKeyDown(e, i)}
            className={`px-3 py-2 text-xs font-medium border-b-2 -mb-px transition-colors ${
              tab === t.id
                ? "border-primary text-foreground"
                : "border-transparent text-muted-foreground hover:text-foreground"
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      <div
        className={cn("grid gap-4 lg:grid-cols-2", tab !== "overview" && "hidden")}
        role="tabpanel"
        id={tabPanelId("overview")}
        aria-labelledby={tabButtonId("overview")}
        tabIndex={0}
      >
        <div className="card lg:col-span-2">
          <div className="px-4 py-3 border-b border-border">
            <span className="section-label">Repository</span>
          </div>
          <div className="p-4">
            {statsQuery.isLoading ? (
              <Skeleton className="h-6 w-full" />
            ) : (
              <div className="flex flex-wrap items-center gap-x-5 gap-y-2 text-xs">
                <span className="inline-flex items-center gap-1.5 text-muted-foreground">
                  <Star className="size-3.5" />
                  {statsQuery.data?.stargazers_count ?? 0} stars
                </span>
                <span className="inline-flex items-center gap-1.5 text-muted-foreground">
                  <GitFork className="size-3.5" />
                  {statsQuery.data?.forks_count ?? 0} forks
                </span>
                <span className="inline-flex items-center gap-1.5 text-muted-foreground">
                  <Eye className="size-3.5" />
                  {statsQuery.data?.watchers_count ?? 0} watchers
                </span>
                <span className="text-muted-foreground">
                  {statsQuery.data?.open_issues_count ?? 0} open issues
                </span>
                <span className="text-muted-foreground">
                  Default branch <span className="font-mono">{statsQuery.data?.default_branch ?? "—"}</span>
                </span>
                <span className="text-muted-foreground">
                  Latest release{" "}
                  {statsQuery.data?.latest_release ? (
                    <span className="font-mono">{statsQuery.data.latest_release.tag_name}</span>
                  ) : (
                    "—"
                  )}
                </span>
              </div>
            )}
          </div>
        </div>

        {(pullsQuery.data?.pulls.length ?? 0) > 0 && (
          <div className="card lg:col-span-2">
            <div className="px-4 py-3 border-b border-border">
              <span className="section-label">Open pull requests</span>
            </div>
            <ul className="divide-y divide-border/60">
              {pullsQuery.data?.pulls.map((p) => (
                <li key={p.number} className="px-4 py-2 flex items-center justify-between gap-3 text-xs">
                  <a
                    href={p.html_url}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-1.5 min-w-0 text-foreground/90 hover:text-primary transition-colors"
                  >
                    <GitPullRequest className="size-3.5 shrink-0" />
                    <span className="truncate">#{p.number} {p.title}</span>
                  </a>
                  <span className="shrink-0 text-muted-foreground whitespace-nowrap">
                    {p.user ?? "unknown"} · <Time iso={p.created_at} />
                  </span>
                </li>
              ))}
            </ul>
          </div>
        )}

        <div className="card lg:col-span-2">
          <div className="px-4 py-3 border-b border-border flex items-center gap-2">
            <span className="section-label">Commit activity — 52 weeks</span>
            {isEstimatedActivity && (
              <span
                className="text-[0.6875rem] text-muted-foreground/70"
                title="Estimated from stored push events, not GitHub's exact commit count."
              >
                (estimated)
              </span>
            )}
          </div>
          <div className="p-4">
            {statsQuery.isLoading ? (
              <Skeleton className="h-60 w-full" />
            ) : areaData.length === 0 ? (
              <p className="text-sm text-muted-foreground font-mono py-8 text-center">
                — no commit activity available yet
              </p>
            ) : (
              <AreaTimeChart data={areaData} label="commits" height={240} />
            )}
          </div>
        </div>

        <div className="card">
          <div className="px-4 py-3 border-b border-border flex items-center gap-2">
            <span className="section-label">Activity calendar</span>
            {isEstimatedActivity && (
              <span
                className="text-[0.6875rem] text-muted-foreground/70"
                title="Estimated from stored push events, not GitHub's exact commit count."
              >
                (estimated)
              </span>
            )}
            {hasHumanData && <HumanOnlyToggle id="repo-heatmap-human-only" checked={humanOnly} onChange={setHumanOnly} />}
          </div>
          <div className="p-4">
            {statsQuery.isLoading ? (
              <Skeleton className="h-24 w-full" />
            ) : heatmapData.length === 0 ? (
              <p className="text-sm text-muted-foreground">No data yet</p>
            ) : (
              <HeatmapCalendar data={heatmapData} colorScale={HEATMAP_SCALE} />
            )}
          </div>
        </div>

        <div className="card">
          <div className="px-4 py-3 border-b border-border">
            <span className="section-label">Top contributors</span>
          </div>
          <div className="p-4">
            {statsQuery.isLoading ? (
              <Skeleton className="h-24 w-full" />
            ) : topContributors.length === 0 ? (
              <p className="text-sm text-muted-foreground">No contributor data yet</p>
            ) : (
              <BarGroupChart
                data={topContributors}
                bars={[{ key: "commits", color: CHART_COLORS.primary }]}
                height={180}
              />
            )}
          </div>
        </div>

        <FlowMetricsCard
          key={`${owner}/${repo}`}
          org={owner}
          owner={owner}
          repo={repo}
          token={token}
        />

        {statsQuery.isError && (
          <p className="text-xs text-destructive lg:col-span-2">{statsQuery.error.message}</p>
        )}
        {statsQuery.data?.stats_ready === false && (
          <p role="status" className="text-xs text-muted-foreground lg:col-span-2">
            GitHub is still computing these statistics. Check back in a minute.{" "}
            <button
              type="button"
              className="underline underline-offset-2 hover:text-foreground"
              onClick={() => statsQuery.refetch()}
              disabled={statsQuery.isFetching}
            >
              Retry
            </button>
          </p>
        )}
      </div>

      <div
        className={cn(tab !== "cache" && "hidden")}
        role="tabpanel"
        id={tabPanelId("cache")}
        aria-labelledby={tabButtonId("cache")}
        tabIndex={0}
      >
        <CachePanel owner={owner} repo={repo} active={tab === "cache"} />
      </div>

      <div
        className={cn("card", tab !== "security" && "hidden")}
        role="tabpanel"
        id={tabPanelId("security")}
        aria-labelledby={tabButtonId("security")}
        tabIndex={0}
      >
        <div className="px-4 py-3 border-b border-border flex items-center justify-between">
          <span className="section-label">Repository security status</span>
          {!personalOwner && (
            <Link
              href="/security"
              onClick={() => setActiveScope({ kind: "org", login: owner })}
              className="text-xs text-muted-foreground hover:text-foreground transition-colors inline-flex items-center gap-1"
            >
              Org-wide report <ArrowSquareOut className="size-3" />
            </Link>
          )}
        </div>
        <div className="p-4">
          <p className="text-xs text-muted-foreground mb-3">
            Security checks for <span className="font-mono">{owner}/{repo}</span> specifically.
          </p>
          {securityQuery.isLoading ? (
            <Skeleton className="h-16 w-full" />
          ) : securityQuery.isError ? (
            <SectionError
              message={securityQuery.error.message}
              onRetry={() => securityQuery.refetch()}
              retrying={securityQuery.isFetching}
            />
          ) : securityQuery.data ? (
            <div className="flex flex-col gap-2">
              <SecurityStatusRow
                label="Default branch protection"
                tone={
                  securityQuery.data.branch_protection === "protected"
                    ? "good"
                    : securityQuery.data.branch_protection === "unprotected"
                      ? "bad"
                      : "unknown"
                }
                goodLabel="Protected"
                badLabel="Unprotected"
                waiver={activeWaiver(waiversQuery.data, "repository_default_branch_protection_enabled", repo)}
              />
              <SecurityStatusRow
                label="Secret scanning"
                tone={
                  securityQuery.data.secret_scanning === "enabled"
                    ? "good"
                    : securityQuery.data.secret_scanning === "disabled"
                      ? "bad"
                      : "unknown"
                }
                goodLabel="Enabled"
                badLabel="Disabled"
                waiver={activeWaiver(waiversQuery.data, "repository_secret_scanning_enabled", repo)}
                link={
                  personalOwner
                    ? undefined
                    : { href: "/security", text: "Alerts", onClick: () => setActiveScope({ kind: "org", login: owner }) }
                }
              />
            </div>
          ) : null}
          {/* Independent of the status query above: either can fail without hiding the other. */}
          {securityRowQuery.isLoading ? (
            <Skeleton className="mt-2 h-16 w-full" />
          ) : securityRowQuery.isError ? (
            <div className="mt-2">
              <SectionError
                message={securityRowQuery.error.message}
                onRetry={() => securityRowQuery.refetch()}
                retrying={securityRowQuery.isFetching}
              />
            </div>
          ) : securityRowQuery.data ? (
            <div className="mt-2 flex flex-col gap-2">
              <MatrixRows row={securityRowQuery.data} owner={owner} repo={repo} waivers={waiversQuery.data} personalOwner={personalOwner} />
            </div>
          ) : null}
          <RepoCheckHistoryCard owner={owner} repo={repo} enabled={tab === "security"} />
        </div>
      </div>
    </>
  )
}
