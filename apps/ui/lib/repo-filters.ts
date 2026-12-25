import type { CsvColumn } from "@/lib/csv"
import type { RepoSecurityResponse, RepoSecurityRow, RepoSummary } from "@/lib/api/types"

export type VisibilityFilter = "all" | "public" | "private"
export type StatusFilter = "all" | "active" | "archived"
export type ProtectionFilter = "all" | "protected" | "unprotected"
/** Default-branch protection per repo name, as fetched on demand (never inferred). */
export type ProtectionMap = ReadonlyMap<string, RepoSecurityResponse["branch_protection"]>

/** A repository's security score from the Security matrix (0-100), joined by name once the matrix was loaded on request. */
export interface RepoScore {
  score: number
  /** Dimensions the token could not evaluate; they are left out of the score. */
  unknown: string[]
}
export type ScoreMap = ReadonlyMap<string, RepoScore>

/** How many repositories "Worst 10" keeps. */
export const WORST_COUNT = 10

/** The matrix rows keyed by repository name (a row may name it "owner/repo"). */
export function scoresFromMatrix(rows: readonly RepoSecurityRow[]): ScoreMap {
  return new Map(rows.map((r) => [r.repo.split("/").pop() as string, { score: r.score, unknown: r.unknown_dimensions }]))
}

/** The `n` lowest-scoring of `repos` (ties by name); repositories with no score are not candidates. */
export function worstRepos(repos: readonly RepoSummary[], scores: ScoreMap, n: number = WORST_COUNT): RepoSummary[] {
  return repos
    .filter((r) => scores.has(r.name))
    .sort((a, b) => scores.get(a.name)!.score - scores.get(b.name)!.score || a.name.localeCompare(b.name))
    .slice(0, n)
}

export interface RepoFilters {
  /** "" = any language */
  language: string
  /** CODEOWNERS handle or team, or "" for any owner. */
  owner: string
  visibility: VisibilityFilter
  status: StatusFilter
  /** Only repos with no push in the last STALE_DAYS days (or never pushed). */
  stale: boolean
  /** Only meaningful once protection has been checked; repos not checked (or "unknown") never match. */
  protection: ProtectionFilter
}

export const NO_REPO_FILTERS: RepoFilters = { language: "", owner: "", visibility: "all", status: "all", stale: false, protection: "all" }

export const STALE_DAYS = 90

const DAY_MS = 24 * 60 * 60 * 1000

export function hasActiveRepoFilters(filters: RepoFilters): boolean {
  return (
    filters.language !== "" || filters.owner !== "" || filters.visibility !== "all" ||
    filters.status !== "all" || filters.stale || filters.protection !== "all"
  )
}

/** Distinct, alphabetised languages present in `repos` (repos without a language are skipped). */
export function repoLanguages(repos: readonly RepoSummary[]): string[] {
  return [...new Set(repos.flatMap((r) => (r.language ? [r.language] : [])))].sort((a, b) => a.localeCompare(b))
}

export function isStale(repo: RepoSummary, now: number): boolean {
  if (!repo.pushed_at) return true // never pushed
  const pushed = Date.parse(repo.pushed_at)
  if (Number.isNaN(pushed)) return false // unparsable: don't claim it's stale
  return now - pushed > STALE_DAYS * DAY_MS
}

/** Applies every active filter; all conditions must hold. */
export function filterRepos(
  repos: readonly RepoSummary[],
  filters: RepoFilters,
  now: number = Date.now(),
  protection: ProtectionMap = new Map(),
  owners?: Readonly<Record<string, readonly string[]>>,
): RepoSummary[] {
  return repos.filter((r) => {
    if (filters.owner && !owners?.[r.name]?.includes(filters.owner)) return false
    if (filters.language && r.language !== filters.language) return false
    if (filters.visibility === "private" && !r.private) return false
    if (filters.visibility === "public" && r.private) return false
    // `archived` is absent from older API responses, which then read as "not archived".
    if (filters.status === "archived" && !r.archived) return false
    if (filters.status === "active" && r.archived) return false
    if (filters.stale && !isStale(r, now)) return false
    if (filters.protection !== "all" && protection.get(r.name) !== filters.protection) return false
    return true
  })
}

/** CSV columns for the repository export. Protection is only known for repos that were checked, so an
 * unchecked repo reads "unknown" rather than being reported as protected or unprotected. */
export function repoCsvColumns(protection: ProtectionMap, now: number = Date.now(), scores?: ScoreMap): CsvColumn<RepoSummary>[] {
  const columns: CsvColumn<RepoSummary>[] = [
    { header: "Repository", value: (r) => r.full_name },
    { header: "Visibility", value: (r) => (r.private ? "private" : "public") },
    { header: "Archived", value: (r) => (r.archived ? "yes" : "no") },
    { header: "Language", value: (r) => r.language ?? "" },
    { header: "Stars", value: (r) => r.stargazers_count },
    { header: "Open issues and PRs", value: (r) => r.open_issues_count },
    { header: "Default branch", value: (r) => r.default_branch },
    { header: "Branch protection", value: (r) => protection.get(r.name) ?? "unknown" },
    { header: "Last push", value: (r) => r.pushed_at ?? "" },
    { header: `No push in ${STALE_DAYS}+ days`, value: (r) => (isStale(r, now) ? "yes" : "no") },
    { header: "URL", value: (r) => r.html_url },
  ]
  // Only once the matrix was loaded: an unscored repository is blank, never 0.
  if (scores && scores.size > 0) {
    columns.splice(8, 0, { header: "Security score", value: (r) => scores.get(r.name)?.score ?? "" })
  }
  return columns
}

/** "score" (lowest first) needs the matrix loaded on request, so it is never written to the URL. */
export type RepoSort = "pushed" | "stars" | "name" | "score"
export const DEFAULT_REPO_SORT: RepoSort = "pushed"

/** What the Repositories page keeps in the URL so a view can be bookmarked or shared. The protection filter
 * is deliberately left out: it only has meaning after an on-demand, per-repo GitHub check, which a link
 * can't carry. */
export interface RepoView {
  search: string
  sort: RepoSort
  filters: RepoFilters
}

/** The view as a query string, with defaults omitted so an unfiltered page keeps a clean URL. */
export function repoViewToParams(view: RepoView): URLSearchParams {
  const params = new URLSearchParams()
  const { filters } = view
  if (view.search) params.set("q", view.search)
  if (view.sort !== DEFAULT_REPO_SORT && view.sort !== "score") params.set("sort", view.sort)
  if (filters.language) params.set("lang", filters.language)
  if (filters.owner) params.set("owner", filters.owner)
  if (filters.visibility !== "all") params.set("visibility", filters.visibility)
  if (filters.status !== "all") params.set("status", filters.status)
  if (filters.stale) params.set("stale", "1")
  return params
}

/** Reads a view back from the query string; unknown or malformed values fall back to the defaults. */
export function repoViewFromParams(params: URLSearchParams): RepoView {
  const pick = <T extends string>(key: string, allowed: readonly T[], fallback: T): T => {
    const value = params.get(key)
    return allowed.includes(value as T) ? (value as T) : fallback
  }
  return {
    search: params.get("q") ?? "",
    sort: pick<RepoSort>("sort", ["pushed", "stars", "name"], DEFAULT_REPO_SORT),
    filters: {
      ...NO_REPO_FILTERS,
      language: params.get("lang") ?? "",
      owner: params.get("owner") ?? "",
      visibility: pick<VisibilityFilter>("visibility", ["public", "private"], "all"),
      status: pick<StatusFilter>("status", ["active", "archived"], "all"),
      stale: params.get("stale") === "1",
    },
  }
}
