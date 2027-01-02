"use client"

import { Suspense, useEffect, useMemo, useRef, useState } from "react"
import { Time } from "@/components/time"
import Link from "next/link"
import { useSearchParams } from "next/navigation"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { PageHeader } from "@/components/page-header"
import { EmptyStateNoAccount } from "@/components/empty-state"
import { Input } from "@/components/ui/input"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { Warning, Key, CircleNotch, Lock, PushPin, Star, GitPullRequest, ArrowSquareOut, DownloadSimple } from "@phosphor-icons/react"
import { api } from "@/lib/api/client"
import { useActiveScope } from "@/lib/active-scope"
import { useAuth } from "@/lib/auth-context"
import { hasOrgLogin } from "@/lib/token-resolve"
import { useSavedToken } from "@/lib/use-saved-token"
import { invalidateTokens } from "@/lib/query-invalidation"
import { toCsv } from "@/lib/csv"
import { downloadTextFile } from "@/lib/download"
import { MiniSparkline } from "@/components/charts/mini-sparkline"
import { useInView } from "@/lib/use-in-view"
import { useLookupOwner } from "@/lib/use-lookup-owner"
import {
  NO_REPO_FILTERS,
  STALE_DAYS,
  filterRepos,
  hasActiveRepoFilters,
  repoCsvColumns,
  repoLanguages,
  repoViewFromParams,
  repoViewToParams,
  scoresFromMatrix,
  worstRepos,
  WORST_COUNT,
  type ProtectionMap,
  type RepoScore,
  type RepoSort,
  type RepoFilters,
  type ScoreMap,
} from "@/lib/repo-filters"
import { isPinned, pinnedFirst, readPinnedRepos, togglePinnedRepo } from "@/lib/pinned-repos"
import type { InstallationMeta, RepoSecurityResponse, RepoSummary } from "@/lib/api/types"

type SortKey = RepoSort

const PROTECTION_BATCH_SIZE = 10

function sortRepos(repos: RepoSummary[], sort: SortKey, scores: ScoreMap): RepoSummary[] {
  const sorted = [...repos]
  // Lowest score first; a repository with no score (not in the scanned part of the org) goes last.
  if (sort === "score")
    sorted.sort((a, b) => (scores.get(a.name)?.score ?? Infinity) - (scores.get(b.name)?.score ?? Infinity) || a.name.localeCompare(b.name))
  else if (sort === "stars") sorted.sort((a, b) => b.stargazers_count - a.stargazers_count)
  else if (sort === "name") sorted.sort((a, b) => a.name.localeCompare(b.name))
  else sorted.sort((a, b) => (b.pushed_at ?? "").localeCompare(a.pushed_at ?? ""))
  return sorted
}

function CellLoadError() {
  return (
    <span className="inline-flex items-center gap-1 text-destructive text-[0.6875rem]" title="Failed to load">
      <Warning className="size-3" /> failed to load
    </span>
  )
}

// The activity and release cells read different fields of one stats response; React Query dedupes the fetch.
function useRepoStats(org: string, repo: string, token: string, enabled: boolean) {
  return useQuery({
    queryKey: ["repo-stats", org, repo, token],
    queryFn: () => api.repos.stats(org, repo, token),
    enabled,
  })
}

function RepoActivityCell({ org, repo, token }: { org: string; repo: string; token: string }) {
  const [ref, inView] = useInView<HTMLDivElement>()
  const { data, isLoading, isError } = useRepoStats(org, repo, token, inView)

  const weeks = (data?.commit_activity ?? []).slice(-8).map((w) => w.total)
  const isEstimated = data?.commit_activity_source === "aggregate"
  return (
    <div ref={ref} className="flex items-center gap-1.5">
      {!inView || isLoading ? (
        <Skeleton className="h-8 w-24" />
      ) : isError ? (
        <CellLoadError />
      ) : (
        <>
          {weeks.length === 0 || weeks.every((n) => n === 0) ? (
            <span className="text-muted-foreground text-[0.6875rem] whitespace-nowrap">— no recent activity</span>
          ) : (
            <MiniSparkline data={weeks} height={28} />
          )}
          {isEstimated && (
            <span
              className="text-[0.625rem] text-muted-foreground/70 shrink-0"
              title="Estimated from stored push events, not exact commit counts."
            >
              (est.)
            </span>
          )}
        </>
      )}
    </div>
  )
}

function RepoReleaseCell({ org, repo, token }: { org: string; repo: string; token: string }) {
  const [ref, inView] = useInView<HTMLDivElement>()
  const { data, isLoading, isError } = useRepoStats(org, repo, token, inView)

  const release = data?.latest_release
  return (
    <div ref={ref}>
      {!inView || isLoading ? (
        <Skeleton className="h-3 w-16 ml-auto" />
      ) : isError ? (
        <CellLoadError />
      ) : !release ? (
        <span className="text-muted-foreground text-[0.6875rem]">—</span>
      ) : (
        <span className="text-[0.6875rem] text-muted-foreground whitespace-nowrap">
          {release.tag_name}
          {release.published_at && <> · <Time iso={release.published_at} /></>}
        </span>
      )}
    </div>
  )
}

function RepoPullsCell({ org, repo, token }: { org: string; repo: string; token: string }) {
  const [ref, inView] = useInView<HTMLDivElement>()
  const { data, isLoading, isError } = useQuery({
    queryKey: ["repo-pulls", org, repo, token],
    queryFn: () => api.repos.pulls(org, repo, token),
    enabled: inView,
  })

  return (
    <div ref={ref}>
      {!inView || isLoading ? (
        <Skeleton className="h-4 w-10 ml-auto" />
      ) : isError ? (
        <CellLoadError />
      ) : (
        <span className="inline-flex items-center gap-1 text-muted-foreground tabular-nums">
          <GitPullRequest className="size-3.5" />
          {data?.total ?? 0}
        </span>
      )}
    </div>
  )
}

function scoreTone(score: number): string {
  return score >= 80 ? "text-success" : score >= 50 ? "text-yellow-400" : "text-destructive"
}

function RepoRow({
  org,
  repo,
  token,
  selected,
  onToggle,
  pinned,
  onTogglePin,
  protection,
  owners,
  score,
  showScore,
}: {
  org: string
  repo: RepoSummary
  token: string
  selected: boolean
  onToggle: () => void
  pinned: boolean
  onTogglePin: () => void
  protection?: RepoSecurityResponse["branch_protection"]
  owners?: string[]
  score?: RepoScore
  /** The matrix was loaded, so the Score cell exists for every row ("—" when this repo was not scored). */
  showScore: boolean
}) {
  return (
    <tr className="hover:bg-muted/40 transition-colors">
      <td className="pl-4 py-2.5 w-6">
        <input type="checkbox" aria-label={`Select ${repo.name}`} checked={selected} onChange={onToggle} />
      </td>
      <td className="px-4 py-2.5 max-w-[16rem]">
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            aria-pressed={pinned}
            aria-label={`${pinned ? "Unpin" : "Pin"} ${repo.name}`}
            title={pinned ? "Unpin repository" : "Pin repository"}
            onClick={onTogglePin}
            className={`shrink-0 transition-colors ${pinned ? "text-primary" : "text-muted-foreground/50 hover:text-foreground"}`}
          >
            <PushPin className="size-3.5" weight={pinned ? "fill" : "regular"} />
          </button>
          {repo.private && <Lock className="size-3 text-muted-foreground shrink-0" />}
          <Link
            href={`/repos/${encodeURIComponent(org)}~${encodeURIComponent(repo.name)}`}
            className="font-mono text-foreground/90 hover:text-primary transition-colors truncate"
          >
            {repo.name}
          </Link>
          {repo.archived && <span className="stat-chip shrink-0">archived</span>}
          {protection === "unprotected" && <span className="stat-chip shrink-0">unprotected</span>}
          <a
            href={repo.html_url}
            target="_blank"
            rel="noreferrer"
            title="Open on GitHub"
            className="text-muted-foreground hover:text-foreground transition-colors shrink-0"
          >
            <ArrowSquareOut className="size-3" />
          </a>
        </div>
        {repo.description && (
          <p className="text-[0.6875rem] text-muted-foreground truncate mt-0.5">{repo.description}</p>
        )}
      </td>
      <td className="hidden xl:table-cell px-4 py-2.5 text-muted-foreground">{repo.language ?? "—"}</td>
      <td className="hidden lg:table-cell px-4 py-2.5 text-muted-foreground max-w-[12rem] truncate" title={owners?.join(", ")}>
        {owners && owners.length > 0 ? owners.join(", ") : "—"}
      </td>
      <td className="px-4 py-2.5 text-right text-muted-foreground tabular-nums">
        <span className="inline-flex items-center gap-1">
          <Star className="size-3.5" />
          {repo.stargazers_count}
        </span>
      </td>
      <td className="px-4 py-2.5 text-right">
        <RepoPullsCell org={org} repo={repo.name} token={token} />
      </td>
      <td className="px-4 py-2.5 w-32">
        <RepoActivityCell org={org} repo={repo.name} token={token} />
      </td>
      <td className="px-4 py-2.5 text-right">
        <RepoReleaseCell org={org} repo={repo.name} token={token} />
      </td>
      <td className="px-4 py-2.5 text-right text-muted-foreground whitespace-nowrap">
        {repo.pushed_at ? <Time iso={repo.pushed_at} /> : "—"}
      </td>
      {showScore && (
        <td className="px-4 py-2.5 text-right whitespace-nowrap">
          {score ? (
            <span
              className={`font-mono ${scoreTone(score.score)}`}
              title={score.unknown.length > 0 ? `Not evaluated (left out of the score): ${score.unknown.join(", ")}` : undefined}
            >
              {score.score}
              {score.unknown.length > 0 && "*"}
            </span>
          ) : (
            <span className="text-muted-foreground" title="Not part of the scored repositories">—</span>
          )}
        </td>
      )}
      <td className="px-4 py-2.5 text-right whitespace-nowrap">
        <Link
          href={`/repos/${encodeURIComponent(org)}~${encodeURIComponent(repo.name)}/cache`}
          className="text-xs text-muted-foreground hover:text-foreground transition-colors"
        >
          Cache →
        </Link>
      </td>
    </tr>
  )
}

function ReposView() {
  // Saved tokens are workspace-admin only on the API; for anyone else the button could only 403.
  const canSaveToken = !!useAuth().user?.is_workspace_admin
  const queryClient = useQueryClient()
  const [owner, setOwner] = useState("")
  const [token, setToken] = useState("")
  const [search, setSearch] = useState("")
  const [sort, setSort] = useState<SortKey>("pushed")
  const [filters, setFilters] = useState<RepoFilters>(NO_REPO_FILTERS)

  // Search, sort and filters live in the query string so a view survives a refresh and can be shared. Read
  // after mount (not during render) to avoid a hydration mismatch, then mirrored back with replaceState (no
  // history entries). The query string is re-read whenever the search params change, so Back/Forward or a link
  // to /repos moves the view too; a query this page wrote itself is skipped (`lastWritten`), so the lagging
  // params update that follows our own replaceState can't overwrite newer state.
  const [urlRestored, setUrlRestored] = useState(false)
  const lastWritten = useRef<string | null>(null)
  const urlQuery = useSearchParams()?.toString() ?? ""
  useEffect(() => {
    if (window.location.search.slice(1) === lastWritten.current) return
    const view = repoViewFromParams(new URLSearchParams(window.location.search))
    setSearch(view.search)
    setSort(view.sort)
    setFilters((f) => ({ ...view.filters, protection: f.protection }))
    setUrlRestored(true)
  }, [urlQuery])
  useEffect(() => {
    if (!urlRestored) return
    const qs = repoViewToParams({ search, sort, filters }).toString()
    lastWritten.current = qs
    window.history.replaceState(null, "", `${window.location.pathname}${qs ? `?${qs}` : ""}`)
  }, [urlRestored, search, sort, filters])
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set())
  const [protection, setProtection] = useState<ProtectionMap>(new Map())
  // Security scores from the Security matrix, loaded on request (it reads GitHub for every repository).
  const [scores, setScores] = useState<ScoreMap>(new Map())
  const [scoredCounts, setScoredCounts] = useState<{ scanned: number; total: number } | null>(null)
  const [worstOnly, setWorstOnly] = useState(false)
  const [protectionProgress, setProtectionProgress] = useState<{ done: number; total: number } | null>(null)

  const { scope } = useActiveScope()
  const scopeOrgLogin = scope?.kind === "org" ? scope.login : ""
  // Repo listing is org-only (/orgs/{org}/repos) — pre-fill from an org scope, and
  // clear (not just skip) when switching to personal so a stale org doesn't linger.
  useEffect(() => {
    setOwner(scopeOrgLogin)
  }, [scopeOrgLogin])

  // Deferred a tick so this doesn't flash before useActiveScope's first localStorage read resolves.
  const [scopeChecked, setScopeChecked] = useState(false)
  useEffect(() => {
    setScopeChecked(true)
  }, [])

  // The owner box drives token resolution and the installation lookup; follow it only once typing
  // pauses, so each keystroke doesn't fire a request per query.
  const lookupOwner = useLookupOwner(owner)

  const { data: installs = [], isFetched: installsFetched } = useQuery<InstallationMeta[]>({
    queryKey: ["installations"],
    queryFn: () => api.installations.list(),
  })
  // Org installs need the org-scoped endpoint (list() is personal-only). 403/404 is treated as
  // "not installed": this is only a soft signal to hide the token field.
  const orgInstallsQuery = useQuery<InstallationMeta[]>({
    queryKey: ["installations.org", lookupOwner],
    queryFn: () => api.installations.listForOrg(lookupOwner),
    enabled: lookupOwner.length > 0,
    retry: false,
  })
  const hasInstallationForOwner =
    installs.some((i) => i.account_login === lookupOwner) || (orgInstallsQuery.data?.length ?? 0) > 0

  // A saved token is used by the API when the field is empty; an installation takes precedence over it.
  const hasSavedToken = useSavedToken(owner)
  const tokenSaved = hasSavedToken && !hasInstallationForOwner && !token

  // A typed token belongs to the owner it was typed for.
  useEffect(() => {
    setToken("")
  }, [owner])

  const saveTokenMutation = useMutation({
    mutationFn: async () => {
      await api.tokens.upsert(owner.trim(), token.trim())
      return token
    },
    onSuccess: (saved) => {
      // Keeps a token typed while this one was saving.
      setToken((current) => (current === saved ? "" : current))
      invalidateTokens(queryClient)
    },
  })

  // Frozen when "Load repositories" fires so later owner/token edits don't retarget rendered rows.
  // Passed as mutate()'s per-call onSuccess: hook-level callbacks re-bind each render and would
  // see the edited values if the user types while the request is in flight.
  const [loadedOrg, setLoadedOrg] = useState("")
  const [loadedToken, setLoadedToken] = useState("")
  // Pins belong to the loaded org and live in local storage, so they survive a reload.
  const [pinned, setPinned] = useState<ReadonlySet<string>>(new Set())
  useEffect(() => {
    const sync = () => setPinned(readPinnedRepos(loadedOrg))
    sync()
    // Another tab may pin or unpin; a stale button here would do the opposite of what it says.
    window.addEventListener("storage", sync)
    return () => window.removeEventListener("storage", sync)
  }, [loadedOrg])

  const listMutation = useMutation({
    mutationFn: (requestedToken: string) => api.repos.list(owner.trim(), requestedToken),
  })

  // `tokenOverride` lets a caller pin the token instead of reading the (possibly not yet settled) state.
  function loadRepos(tokenOverride?: string) {
    const requestedOrg = owner.trim()
    const requestedToken = tokenOverride ?? token
    listMutation.mutate(requestedToken, {
      onSuccess: (data) => {
        setLoadedOrg(requestedOrg)
        setLoadedToken(requestedToken)
        // Both describe a specific org's repos, so they must not outlive a reload.
        setSelected(new Set())
        setProtection(new Map())
        scoreMutation.reset()
        setScores(new Map())
        setScoredCounts(null)
        setWorstOnly(false)
        setSort((current) => (current === "score" ? "pushed" : current))
        // The protection select is disabled without results, so a leftover choice would hide every repo.
        // Personal accounts have no org owner map. Drop a carried filter only on a switch,
        // so the first load of an owner-scoped link still requires an explicit choice.
        const switchedToUser = data.account_type === "User" && loadedOrg !== "" && loadedOrg.toLowerCase() !== requestedOrg.toLowerCase()
        setFilters((f) => ({ ...f, protection: "all", owner: switchedToUser ? "" : f.owner }))
      },
    })
  }

  // Load the active org's repositories without a click once something can authorise the request
  // (a connected GitHub App installation or a saved token). Only for the active scope's org, never
  // for a name being typed, and at most once per org so edits can't re-trigger it; the button
  // remains for refreshing or loading another org.
  const autoLoadedFor = useRef("")
  // Don't decide before both installation lookups have answered.
  const installsSettled = installsFetched && (orgInstallsQuery.isFetched || orgInstallsQuery.isError)
  useEffect(() => {
    const org = owner.trim()
    if (!org || org !== scopeOrgLogin || autoLoadedFor.current === org) return
    // The installation answer is for lookupOwner: wait until it has caught up with the box.
    if (lookupOwner !== org) return
    if (!installsSettled || !(hasInstallationForOwner || tokenSaved)) return
    // isPending is a dependency so an org switched to mid-request is loaded as soon as that finishes.
    if (listMutation.isPending) return
    autoLoadedFor.current = org
    // Send no token: the API picks the installation's, or the saved one.
    loadRepos("")
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [owner, lookupOwner, scopeOrgLogin, installsSettled, hasInstallationForOwner, tokenSaved, listMutation.isPending])

  const allRepos = useMemo(() => listMutation.data?.repos ?? [], [listMutation.data])
  const languages = useMemo(() => repoLanguages(allRepos), [allRepos])
  // Forget a language missing from the next org so it can't silently re-apply later.
  useEffect(() => {
    if (filters.language && listMutation.data && !languages.includes(filters.language)) {
      setFilters((f) => ({ ...f, language: "" }))
    }
  }, [languages, filters.language, listMutation.data])
  // Only organizations participate in the CODEOWNERS sweep.
  const personalAccount = listMutation.data?.account_type === "User"
  const ownersQuery = useQuery({
    queryKey: ["repo-owners", loadedOrg],
    queryFn: () => api.repos.owners(loadedOrg),
    enabled: loadedOrg !== "" && !!listMutation.data && !personalAccount,
    retry: false,
    structuralSharing: false, // sharing can put a "__proto__" repo's new owners on the prototype, which the null-prototype copy below drops
  })
  const ownerData = personalAccount ? undefined : ownersQuery.data
  const ownerMap = useMemo(() => Object.assign(Object.create(null) as Record<string, string[]>, ownerData), [ownerData]) // no prototype: a repo named "constructor" must not find an inherited member
  const ownerNames = useMemo(() => [...new Set(Object.values(ownerMap).flat())].sort(), [ownerMap])
  // The sweep excludes archived repos. Every active repo needs an entry, even if empty.
  const ownerUnavailable = filters.owner !== "" && !ownerNames.includes(filters.owner)
  useEffect(() => {
    if (!ownerUnavailable || personalAccount || !ownersQuery.isSuccess || ownersQuery.isFetching) return
    if (listMutation.data?.total === allRepos.length && allRepos.every((r) => r.archived || r.name in ownerMap)) {
      setFilters((f) => ({ ...f, owner: "" }))
    }
  }, [ownerUnavailable, personalAccount, ownersQuery.isSuccess, ownersQuery.isFetching, listMutation.data, allRepos, ownerMap])
  // Keep unresolved owners in the filter so exports and Automation cannot widen the selection.
  const effectiveFilters: RepoFilters = {
    ...filters,
    language: languages.includes(filters.language) ? filters.language : "",
  }
  const searchMatches = allRepos.filter((r) => r.name.toLowerCase().includes(search.toLowerCase()))
  const filteredRepos = filterRepos(searchMatches, effectiveFilters, Date.now(), protection, ownerMap)
  const scoresLoaded = scoredCounts !== null
  // "Worst 10" keeps the lowest-scoring of whatever the other filters leave.
  const repos = pinnedFirst(sortRepos(worstOnly && scoresLoaded ? worstRepos(filteredRepos, scores) : filteredRepos, sort, scores), pinned, (r) => r.name)
  const filtersActive = hasActiveRepoFilters(effectiveFilters)

  // Protection is one GitHub call per repo, so it is fetched only on request, for the repos the
  // other filters currently leave, in batches of PROTECTION_BATCH_SIZE.
  const checkingProtection = protectionProgress !== null
  const loadedOrgRef = useRef(loadedOrg)
  loadedOrgRef.current = loadedOrg
  async function checkProtection() {
    const org = loadedOrg
    const targets = filterRepos(searchMatches, { ...effectiveFilters, protection: "all" }, Date.now(), protection, ownerMap)
      .map((r) => r.name)
      .filter((name) => (protection.get(name) ?? "unknown") === "unknown")
    setProtectionProgress({ done: 0, total: targets.length })
    const found = new Map(protection)
    for (let i = 0; i < targets.length; i += PROTECTION_BATCH_SIZE) {
      const batch = targets.slice(i, i + PROTECTION_BATCH_SIZE)
      const results = await Promise.all(
        batch.map((name) =>
          api.repos.security(org, name, loadedToken).then(
            (r) => r.branch_protection,
            () => "unknown" as const,
          ),
        ),
      )
      // A reload for another org mid-check must not receive this org's results.
      if (loadedOrgRef.current !== org) break
      batch.forEach((name, j) => found.set(name, results[j]))
      setProtection(new Map(found))
      setProtectionProgress({ done: Math.min(i + PROTECTION_BATCH_SIZE, targets.length), total: targets.length })
    }
    setProtectionProgress(null)
  }
  const protectionChecked = protection.size > 0

  // One matrix call scores every repository (up to the matrix's cap). A load for another org that finishes after
  // a switch must not leave its scores on this one's rows.
  const scoreMutation = useMutation({
    mutationFn: (org: string) => api.security.matrix(org, loadedToken),
    onSuccess: (data, org) => {
      if (loadedOrgRef.current !== org) return
      setScores(scoresFromMatrix(data.repos))
      setScoredCounts({ scanned: data.repos_scanned, total: data.repos_total })
    },
  })

  // Exports exactly the rows on screen (every active filter and the chosen sort applied).
  function exportRepos() {
    const stamp = new Date().toISOString().slice(0, 10)
    const name = (loadedOrg || "repositories").replace(/[^A-Za-z0-9._-]+/g, "-")
    downloadTextFile(`clevis-repos-${name}-${stamp}.csv`, toCsv(repos, repoCsvColumns(protection, Date.now(), scores)), "text/csv")
  }

  const toggleRepo = (name: string) =>
    setSelected((prev) => {
      const next = new Set(prev)
      if (!next.delete(name)) next.add(name)
      return next
    })
  // Only the rows on screen count: a selection made before a search or filter hid some rows must not leak into
  // the chip or the Automation link.
  const visibleSelected = repos.filter((r) => selected.has(r.name)).map((r) => r.name)
  const allVisibleSelected = repos.length > 0 && repos.every((r) => selected.has(r.name))
  const toggleAllVisible = () =>
    setSelected((prev) => {
      const next = new Set(prev)
      repos.forEach((r) => (allVisibleSelected ? next.delete(r.name) : next.add(r.name)))
      return next
    })

  return (
    <>
      <PageHeader
        title="Repositories"
        description="Browse an organization's repositories — activity, open PRs, and cache access."
      />

      {scopeChecked && !scope && (
        <EmptyStateNoAccount message="No account selected — pick an organization from the profile menu to prefill the search below, or just type one in directly." />
      )}

      <div className="grid grid-cols-1 gap-4">
        <div className="card">
          <div className="px-4 py-3 border-b border-border">
            <span className="section-title">Organization</span>
          </div>
          <div className="p-4 flex flex-col gap-3 md:flex-row md:flex-wrap md:items-end">
            <div className="md:w-64 md:shrink-0">
              <label htmlFor="repos-owner" className="text-xs font-medium text-foreground block mb-1.5">Organization</label>
              <Input
                id="repos-owner"
                placeholder="e.g. octocat"
                value={owner}
                onChange={(e) => setOwner(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && owner.trim() && !listMutation.isPending && loadRepos()}
              />
            </div>
            {!hasInstallationForOwner && (
            <div className="md:min-w-64 md:flex-1">
              <div className="mb-1.5 flex items-center gap-1.5">
                <label htmlFor="repos-token" className="text-xs font-medium text-foreground">GitHub Token</label>
                <span id="repos-token-hint" className="text-[0.6875rem] text-muted-foreground font-normal">
                  optional if the GitHub App is connected — a token with read:org connects the org only if you administer it on GitHub
                </span>
                {tokenSaved && (
                  <span className="inline-flex items-center gap-1 text-[0.6875rem] text-primary">
                    <Key className="size-3" />saved
                  </span>
                )}
              </div>
              <Input
                id="repos-token"
                aria-describedby="repos-token-hint"
                placeholder="ghp_... (leave blank to use the connected GitHub App)"
                type="password"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                className="font-mono"
                onKeyDown={(e) => e.key === "Enter" && owner.trim() && !listMutation.isPending && loadRepos()}
              />
            </div>
            )}
            <Button
              onClick={() => loadRepos()}
              disabled={listMutation.isPending || !owner.trim()}
              className="md:shrink-0"
            >
              {listMutation.isPending ? (
                <><CircleNotch className="size-3.5 animate-spin" />Loading…</>
              ) : (
                "Load repositories"
              )}
            </Button>
            {canSaveToken && !tokenSaved && token && owner && (
              <Button
                variant="outline"
                onClick={() => saveTokenMutation.mutate()}
                disabled={saveTokenMutation.isPending}
              >
                <Key className="size-3.5" />
                {saveTokenMutation.isPending ? "Saving…" : "Save token for this org"}
              </Button>
            )}
            {listMutation.isError && (
              <div className="flex items-start gap-2 text-xs text-destructive md:basis-full">
                <Warning className="size-3.5 mt-0.5 shrink-0" />
                {listMutation.error.message}
              </div>
            )}
          </div>
        </div>

        {(listMutation.data || listMutation.isPending) && (
          <div className="card">
            <div className="px-4 py-3 border-b border-border flex flex-wrap items-center justify-between gap-3">
              <span className="section-title">Repositories</span>
              <div className="flex flex-wrap items-center gap-2">
                {listMutation.data && (
                  <>
                    <Input
                      aria-label="Filter repositories by name"
                      placeholder="Filter by name…"
                      value={search}
                      onChange={(e) => setSearch(e.target.value)}
                      className="h-7 w-40 text-xs"
                    />
                    <select
                      aria-label="Sort repositories"
                      value={sort}
                      onChange={(e) => setSort(e.target.value as SortKey)}
                      className="text-xs card text-muted-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
                    >
                      <option value="pushed">Sort: Pushed</option>
                      <option value="stars">Sort: Stars</option>
                      <option value="name">Sort: Name</option>
                      {scoresLoaded && <option value="score">Sort: Score (lowest first)</option>}
                    </select>
                    <span className="stat-chip">{repos.length} of {listMutation.data.total}</span>
                    <Button size="sm" variant="outline" disabled={repos.length === 0} onClick={exportRepos}>
                      <DownloadSimple className="size-3.5" /> Export CSV
                    </Button>
                  </>
                )}
              </div>
            </div>

            {listMutation.data && (
              <div className="px-4 py-2 border-b border-border flex flex-wrap items-center gap-2 text-xs">
                <select
                  aria-label="Filter by language"
                  value={effectiveFilters.language}
                  onChange={(e) => setFilters((f) => ({ ...f, language: e.target.value }))}
                  className="card text-muted-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
                >
                  <option value="">Any language</option>
                  {languages.map((l) => (
                    <option key={l} value={l}>{l}</option>
                  ))}
                </select>
                {(ownerNames.length > 0 || ownerUnavailable) && (
                  <select
                    aria-label="Filter by owner"
                    value={effectiveFilters.owner}
                    onChange={(e) => setFilters((f) => ({ ...f, owner: e.target.value }))}
                    className="card text-muted-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
                  >
                    <option value="">Any owner</option>
                    {ownerUnavailable && <option value={filters.owner}>{filters.owner} (unverified)</option>}
                    {ownerNames.map((o) => (
                      <option key={o} value={o}>{o}</option>
                    ))}
                  </select>
                )}
                <select
                  aria-label="Filter by visibility"
                  value={effectiveFilters.visibility}
                  onChange={(e) => setFilters((f) => ({ ...f, visibility: e.target.value as RepoFilters["visibility"] }))}
                  className="card text-muted-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
                >
                  <option value="all">Public and private</option>
                  <option value="public">Public only</option>
                  <option value="private">Private only</option>
                </select>
                <select
                  aria-label="Filter by status"
                  value={effectiveFilters.status}
                  onChange={(e) => setFilters((f) => ({ ...f, status: e.target.value as RepoFilters["status"] }))}
                  className="card text-muted-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
                >
                  <option value="all">Active and archived</option>
                  <option value="active">Active only</option>
                  <option value="archived">Archived only</option>
                </select>
                <select
                  aria-label="Filter by branch protection"
                  value={effectiveFilters.protection}
                  disabled={!protectionChecked}
                  title={protectionChecked ? undefined : "Check protection first"}
                  onChange={(e) => setFilters((f) => ({ ...f, protection: e.target.value as RepoFilters["protection"] }))}
                  className="card text-muted-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring disabled:opacity-50"
                >
                  <option value="all">Any protection</option>
                  <option value="unprotected">Unprotected only</option>
                  <option value="protected">Protected only</option>
                </select>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={checkingProtection || ownerUnavailable}
                  title={!ownerUnavailable ? undefined : personalAccount ? "Owner filtering isn't available for personal accounts. Clear filters to check protection." : "Waiting for a matching owner. Clear filters to check all owners."}
                  onClick={checkProtection}
                >
                  {protectionProgress
                    ? `Checking ${protectionProgress.done}/${protectionProgress.total}…`
                    : "Check protection"}
                </Button>
                <Button size="sm" variant="outline" disabled={scoreMutation.isPending} onClick={() => scoreMutation.mutate(loadedOrg)}>
                  {scoreMutation.isPending ? "Scoring…" : scoresLoaded ? "Reload scores" : "Load security scores"}
                </Button>
                {scoresLoaded && (
                  <label className="inline-flex items-center gap-1.5 text-muted-foreground">
                    <input type="checkbox" checked={worstOnly} onChange={(e) => setWorstOnly(e.target.checked)} />
                    Worst {WORST_COUNT} by score
                  </label>
                )}
                {scoredCounts && scoredCounts.scanned < scoredCounts.total && (
                  <span className="text-muted-foreground">Scored {scoredCounts.scanned} of {scoredCounts.total} repositories</span>
                )}
                {scoreMutation.isError && (
                  <span role="alert" className="text-destructive">Couldn&apos;t load scores: {scoreMutation.error.message}</span>
                )}
                <label className="inline-flex items-center gap-1.5 text-muted-foreground">
                  <input
                    type="checkbox"
                    checked={effectiveFilters.stale}
                    onChange={(e) => setFilters((f) => ({ ...f, stale: e.target.checked }))}
                  />
                  No push in {STALE_DAYS}+ days
                </label>
                {visibleSelected.length > 0 && (
                  <>
                    <span className="stat-chip">{visibleSelected.length} selected</span>
                    {loadedOrg === scopeOrgLogin && (
                      <Link
                        href={`/automation?owner=${encodeURIComponent(loadedOrg)}&repos=${visibleSelected.map(encodeURIComponent).join(",")}`}
                        className="text-primary underline"
                      >
                        Open in Automation
                      </Link>
                    )}
                  </>
                )}
                {filtersActive && (
                  <button
                    type="button"
                    className="text-muted-foreground underline hover:text-foreground"
                    onClick={() => setFilters(NO_REPO_FILTERS)}
                  >
                    Clear filters
                  </button>
                )}
              </div>
            )}

            {listMutation.isPending ? (
              <div className="overflow-x-auto">
                <table className="w-full text-xs">
                  <tbody className="divide-y divide-border">
                    {Array.from({ length: 5 }).map((_, i) => (
                      <tr key={i}>
                        <td className="pl-4 py-3 w-6" />
                        <td className="px-4 py-3"><Skeleton className="h-3 w-32" /></td>
                        <td className="hidden xl:table-cell px-4 py-3"><Skeleton className="h-3 w-16" /></td>
                        <td className="px-4 py-3"><Skeleton className="h-3 w-10 ml-auto" /></td>
                        <td className="px-4 py-3"><Skeleton className="h-3 w-10 ml-auto" /></td>
                        <td className="px-4 py-3"><Skeleton className="h-6 w-24" /></td>
                        <td className="px-4 py-3"><Skeleton className="h-3 w-16 ml-auto" /></td>
                        <td className="px-4 py-3"><Skeleton className="h-3 w-16 ml-auto" /></td>
                        <td className="px-4 py-3"><Skeleton className="h-3 w-10 ml-auto" /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : repos.length === 0 ? (
              <div className="px-4 py-8">
                <p className="text-sm text-muted-foreground">
                  {ownerUnavailable
                    ? personalAccount
                      ? "Owner filtering isn't available for personal accounts. Clear the owner filter to see repositories."
                      : "Owner data is incomplete. Clear the owner filter to see other repositories."
                    : <>No repositories match{search || filtersActive ? " your filters" : ""}</>}
                </p>
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-xs">
                  <thead>
                    <tr className="border-b border-border">
                      <th className="pl-4 py-2 w-6">
                        <input
                          type="checkbox"
                          aria-label="Select all visible repositories"
                          checked={allVisibleSelected}
                          onChange={toggleAllVisible}
                        />
                      </th>
                      <th className="text-left text-muted-foreground font-medium px-4 py-2">Repository</th>
                      <th className="hidden xl:table-cell text-left text-muted-foreground font-medium px-4 py-2">Language</th>
                      <th className="hidden lg:table-cell text-left text-muted-foreground font-medium px-4 py-2">Owner</th>
                      <th className="text-right text-muted-foreground font-medium px-4 py-2">Stars</th>
                      <th className="text-right text-muted-foreground font-medium px-4 py-2">Open PRs</th>
                      <th className="text-left text-muted-foreground font-medium px-4 py-2">Activity (8w)</th>
                      <th className="text-right text-muted-foreground font-medium px-4 py-2">Release</th>
                      <th className="text-right text-muted-foreground font-medium px-4 py-2">Pushed</th>
                      {scoresLoaded && <th className="text-right text-muted-foreground font-medium px-4 py-2">Score</th>}
                      <th className="px-4 py-2" />
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border">
                    {repos.map((r) => (
                      <RepoRow
                        key={r.full_name}
                        org={loadedOrg}
                        repo={r}
                        token={loadedToken}
                        selected={selected.has(r.name)}
                        onToggle={() => toggleRepo(r.name)}
                        pinned={isPinned(pinned, r.name)}
                        onTogglePin={() => setPinned(togglePinnedRepo(loadedOrg, r.name))}
                        protection={protection.get(r.name)}
                        owners={ownerMap[r.name]}
                        score={scores.get(r.name)}
                        showScore={scoresLoaded}
                      />
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}
      </div>
    </>
  )
}

// useSearchParams must sit under a Suspense boundary or static prerendering bails out.
export default function ReposPage() {
  return (
    <Suspense fallback={null}>
      <ReposView />
    </Suspense>
  )
}
