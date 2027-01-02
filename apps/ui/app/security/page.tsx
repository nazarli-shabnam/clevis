"use client"

import { useEffect, useRef, useState } from "react"
import { Time } from "@/components/time"
import Link from "next/link"
import { useRouter, useSearchParams } from "next/navigation"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { PageHeader } from "@/components/page-header"
import { ScanChangesCard, scanChangesKey } from "@/components/scan-changes-card"
import { scoreChangeFrom, scoreChangeText, type ScoreChange } from "@/lib/score-change"
import { scoreWithoutWaivers } from "@/lib/score-waivers"
import { checkPointGain, checksToReachTarget, scoreFromChecks } from "@/lib/score-gain"
import { ScanExplorer } from "@/components/scan-explorer"
import { EmptyStateNoAccount } from "@/components/empty-state"
import { CheckCard } from "@/components/check-card"
import { MemberWaiversCard } from "@/components/member-waivers-card"
import { BulkFixPanel } from "@/components/bulk-fix-panel"
import { ComplianceMatrix } from "@/components/compliance-matrix"
import { Skeleton } from "@/components/ui/skeleton"
import { Input } from "@/components/ui/input"
import { Button } from "@/components/ui/button"
import { SectionError } from "@/components/section-error"
import { ScoringExclusionsNote } from "@/components/scoring-exclusions-note"
import { StaleScanBanner } from "@/components/stale-scan-banner"
import { ScheduledScanFailureBanner } from "@/components/scheduled-scan-failure-banner"
import { TargetScoreBanner } from "@/components/target-score-banner"
import { Warning, Key, ShieldWarning, DownloadSimple } from "@phosphor-icons/react"
import { api, describeProgress, type JobProgress } from "@/lib/api/client"
import { toCsv } from "@/lib/csv"
import { downloadTextFile } from "@/lib/download"
import { useActiveScope } from "@/lib/active-scope"
import { useAuth } from "@/lib/auth-context"
import { hasOrgLogin } from "@/lib/token-resolve"
import { useSavedToken } from "@/lib/use-saved-token"
import { invalidateScanData, invalidateTokens } from "@/lib/query-invalidation"
import { DonutChart } from "@/components/charts/donut-chart"
import { AreaTimeChart } from "@/components/charts/area-time-chart"
import { BarGroupChart } from "@/components/charts/bar-group-chart"
import { CHART_COLORS } from "@/lib/charts/theme"
import { isOrgMemberOnly } from "@/lib/members-href"
import { useLookupOwner } from "@/lib/use-lookup-owner"
import type { CheckResult, InstallationMeta, MyOrgMembership, SecurityMatrixResponse } from "@/lib/api/types"

const TABS = [
  { id: "all", label: "All" },
  { id: "fail", label: "Failed" },
  { id: "severity", label: "By Severity" },
] as const

type TabId = (typeof TABS)[number]["id"]

const TREND_RANGES = [
  { id: "30d", label: "30 days" },
  { id: "90d", label: "90 days" },
  { id: "1y", label: "1 year" },
] as const

function ScoreGauge({ score, failed, total, change, waivers }: { score: number | null; failed: number; total: number; change?: ScoreChange | null; waivers?: { without: number; adds: number } | null }) {
  const r = 38
  const circumference = 2 * Math.PI * r
  const progress = ((score ?? 0) / 100) * circumference
  // Gauge-specific tokens preserve exact dark-theme hex values while reusing globals.css light-theme AA overrides.
  const color =
    score === null
      ? "var(--muted-foreground)"
      : score >= 80
        ? "var(--score-good)"
        : score >= 50
          ? "var(--score-mid)"
          : "var(--score-low)"

  return (
    <div className="flex items-center gap-5 px-4 py-4 border-b border-border">
      <div className="relative shrink-0">
        <svg width="96" height="96" className="-rotate-90" role="img" aria-label={score === null ? "Security score: not available" : `Security score: ${score} out of 100`}>
          <circle cx="48" cy="48" r={r} fill="none" stroke="var(--border)" strokeWidth="7" />
          <circle
            cx="48" cy="48" r={r} fill="none"
            stroke={color} strokeWidth="7"
            strokeDasharray={`${progress} ${circumference}`}
            strokeLinecap="round"
            style={{ transition: "stroke-dasharray 0.6s ease" }}
          />
        </svg>
        <div className="absolute inset-0 flex items-center justify-center">
          <span className="text-xl font-bold tabular-nums" style={{ color }}>{score ?? "n/a"}</span>
        </div>
      </div>
      <div>
        <p className="text-sm font-semibold text-foreground">Security Score</p>
        {change && (
          <p className={`text-xs mt-0.5 ${"points" in change && change.points > 0 ? "text-accent" : "points" in change && change.points < 0 ? "text-destructive" : "text-muted-foreground"}`}>
            {"points" in change ? scoreChangeText(change) : change.note}
          </p>
        )}
        {waivers && (
          <p className="text-xs mt-0.5 text-muted-foreground">
            Without waivers: {waivers.without} (waivers add +{waivers.adds})
          </p>
        )}
        <div className="flex items-center gap-2 mt-2">
          {total === 0 && <span className="stat-chip">No checks were scored</span>}
          <span className="stat-chip">{total - failed} passed</span>
          {failed > 0 && <span className="stat-chip text-red-400 border-red-500/30">{failed} failed</span>}
        </div>
      </div>
    </div>
  )
}

const SEVERITY_ORDER: Record<string, number> = { high: 0, medium: 1, low: 2 }

// An errored check counts against the score like a failure, so it sorts right after the failures.
const STATUS_ORDER: Record<CheckResult["status"], number> = { fail: 0, error: 1, pass: 2, not_applicable: 3 }

function sortChecks(checks: CheckResult[]): CheckResult[] {
  // Fixing any counted failing check is worth the same points, so this mainly lifts the ones that would move
  // the score above the waived and unscored ones, which show no points at all (#2381).
  const gain = new Map(checks.map((c) => [c.id, checkPointGain(c, checks)]))
  return [...checks].sort((a, b) => {
    if (a.status !== b.status) return STATUS_ORDER[a.status] - STATUS_ORDER[b.status]
    const gainA = gain.get(a.id) ?? -1
    const gainB = gain.get(b.id) ?? -1
    if (gainA !== gainB) return gainB - gainA
    // Within same status: high → medium → low
    return (SEVERITY_ORDER[a.severity] ?? 9) - (SEVERITY_ORDER[b.severity] ?? 9)
  })
}

// Export names from the check, since its waiver can cover the entire organization.
function scanHistoryRepos(value: unknown) {
  if (!value || typeof value !== "object") return { repos: "", partial: false }
  const stored = "repos" in value && Array.isArray(value.repos) ? value.repos : []
  const names = stored.filter((name): name is string => typeof name === "string")
  const count = "affected_repo_count" in value ? value.affected_repo_count : undefined
  // New scans count distinct repositories before capping the list. Older scans only have the names.
  const partial = typeof count === "number" && Number.isSafeInteger(count) && count >= 0
    ? count !== new Set(names.map((name) => name.toLowerCase())).size
    : stored.length >= 25
  return { repos: names.join("; "), partial }
}

export default function SecurityPage() {
  const router = useRouter()
  const searchParams = useSearchParams()
  const queryClient = useQueryClient()
  // Saved tokens are workspace-admin only on the API; for anyone else the button could only 403.
  const canSaveToken = !!useAuth().user?.is_workspace_admin

  const [owner, setOwner] = useState("")
  const [token, setToken] = useState("")
  const [exportSince, setExportSince] = useState("")
  const [exportUntil, setExportUntil] = useState("")

  const tab = (searchParams.get("tab") ?? "all") as TabId
  const severityFilter = (searchParams.get("severity") ?? "all") as "all" | "high" | "medium" | "low"
  // The score trend's window, kept in the URL (?trend=30d|90d|1y). Without it the chart shows the last 10 scans.
  const trendParam = searchParams.get("trend")
  const trendRange = trendParam === "30d" || trendParam === "90d" || trendParam === "1y" ? trendParam : null
  const statusFilter = tab === "fail" ? "fail" : "all"

  // Which stored scan is open (and the one it is compared with) lives in the URL, so "see the scan from
  // Nov 3" can be shared in a review: ?scan=<id>[&compare=<id>].
  const idParam = (key: string) => {
    const n = Number(searchParams.get(key))
    return Number.isInteger(n) && n > 0 ? n : null
  }
  const scanId = idParam("scan")
  const compareId = scanId === null ? null : idParam("compare")
  function selectScans(scan: number | null, compare: number | null) {
    const params = new URLSearchParams(searchParams.toString())
    // The owner travels with the scan id: a recipient's active scope may be a different org.
    if (scan === null) {
      params.delete("scan")
      params.delete("owner")
    } else {
      params.set("scan", String(scan))
      params.set("owner", lookupOwner)
      appliedOwner.current = `${scan}|${lookupOwner}`
    }
    if (scan === null || compare === null) params.delete("compare")
    else params.set("compare", String(compare))
    router.replace(`?${params.toString()}`, { scroll: false })
    document.getElementById("scan-history")?.scrollIntoView?.({ behavior: "smooth", block: "nearest" })
  }

  function setFilter(key: "tab" | "severity" | "trend", value: string) {
    const params = new URLSearchParams(searchParams.toString())
    if (value === "all") params.delete(key)
    else params.set(key, value)
    router.replace(`?${params.toString()}`, { scroll: false })
  }

  const { scope } = useActiveScope()
  const scopeOrgLogin = scope?.kind === "org" ? scope.login : ""
  // "Fix this" / "File as issue" need org admin; hide them from plain members (the API 403s).
  const { data: memberships = [] } = useQuery<MyOrgMembership[]>({
    queryKey: ["my-orgs"],
    queryFn: () => api.orgs.mine(),
  })
  // Security scanning is org-only (the backend 422s for a personal account); clear rather than
  // skip on personal so a stale org doesn't linger.
  useEffect(() => {
    setOwner(scopeOrgLogin)
  }, [scopeOrgLogin])

  // Deferred a tick so this doesn't flash before useActiveScope's first localStorage read resolves.
  const [scopeChecked, setScopeChecked] = useState(false)
  useEffect(() => {
    setScopeChecked(true)
  }, [])
  // A shared ?scan= link names its org (?owner=); it wins over the active scope, on first load (after the
  // scope effect above has filled the box) and again whenever client-side navigation changes the linked
  // owner. Unrelated URL changes leave a manual owner edit alone.
  // The link's identity is the scan id plus its owner, so moving to another scan of the same org also
  // re-applies the owner after a manual edit.
  const urlScan = searchParams.get("scan")
  const urlOwner = urlScan ? searchParams.get("owner") : null
  const urlLink = urlOwner ? `${urlScan}|${urlOwner}` : null
  const appliedOwner = useRef<string | null>(null)
  useEffect(() => {
    if (!scopeChecked) return
    if (urlOwner && urlLink !== appliedOwner.current) setOwner(urlOwner)
    appliedOwner.current = urlLink
  }, [scopeChecked, urlOwner, urlLink])

  // The owner box drives token resolution, the installation lookup and the history query; follow it
  // only once typing pauses, so each keystroke doesn't fire a request per query.
  const lookupOwner = useLookupOwner(owner)
  // A member of the org who is not an admin sees their waiver requests and the active waivers here: the cards that
  // show them on the org settings page are admin-only.
  const memberWaiverOrg = memberships.find(
    (m) => m.role !== "admin" && m.org_login.toLowerCase() === lookupOwner.trim().toLowerCase(),
  )?.org_login

  const { data: installs = [] } = useQuery<InstallationMeta[]>({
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

  // Static table; a failed load just leaves the matrix without its controls column.
  const controlsQuery = useQuery({
    queryKey: ["compliance.controls"],
    queryFn: () => api.compliance.controls(),
    staleTime: Infinity,
    retry: false,
  })

  // The org's target score, for the banner and the trend line. Only members of the org can read it, so a login
  // the caller is not in (or a failed read) simply has none.
  const targetQuery = useQuery({
    queryKey: ["target-score", lookupOwner],
    queryFn: () => api.orgs.targetScore(lookupOwner),
    enabled: hasOrgLogin(lookupOwner) && memberships.some((m) => m.org_login.toLowerCase() === lookupOwner.toLowerCase()),
    retry: false,
  })
  const target = targetQuery.data?.target ?? undefined

  // The two latest scans compared, for "+3 vs last scan" under the score. Shared with the "changed since the last
  // scan" card (same key), and only used while the gauge shows the scan the comparison ends at.
  const changesQuery = useQuery({
    queryKey: scanChangesKey(scopeOrgLogin),
    queryFn: () => api.analytics.changes(scopeOrgLogin),
    enabled: scopeOrgLogin !== "" && owner.toLowerCase() === scopeOrgLogin.toLowerCase(),
    retry: false,
  })

  const historyQuery = useQuery({
    queryKey: ["analytics.history", lookupOwner],
    queryFn: () => api.analytics.history(lookupOwner),
    enabled: hasOrgLogin(lookupOwner),
  })

  // A chosen window loads its own bucketed history (one point per day); the default keeps using the list above.
  const trendQuery = useQuery({
    queryKey: ["analytics.history", lookupOwner, trendRange],
    queryFn: () => api.analytics.history(lookupOwner, trendRange ?? undefined),
    enabled: hasOrgLogin(lookupOwner) && trendRange !== null,
  })

  // The org's newest stored scan, shown until a fresh scan replaces it. A 403/404 (not a Clevis org of the
  // caller's, or never scanned) just means there is nothing stored to show.
  const storedScanQuery = useQuery({
    queryKey: ["analytics.latest-scan", lookupOwner],
    queryFn: () => api.analytics.latestScan(lookupOwner),
    enabled: hasOrgLogin(lookupOwner),
    retry: false,
  })

  const [scanProgress, setScanProgress] = useState<JobProgress | null>(null)
  const scan = useMutation({
    mutationFn: (forOwner: string) => {
      setScanProgress(null)
      return api.analytics.overview(forOwner, token, setScanProgress)
    },
    onSuccess: (_data, forOwner) => {
      invalidateScanData(queryClient, forOwner)
    },
  })

  // One CSV row per check per scan; scans without per-check detail still contribute a summary row.
  const exportCsv = useMutation({
    mutationFn: () => api.analytics.exportHistory(owner.trim(), exportSince || undefined, exportUntil || undefined),
    onSuccess: (res) => {
      const flat = res.entries.flatMap((scanRow) => {
        const checks = scanRow.checks ?? []
        return (checks.length ? checks : [null]).map((check) => ({
          scanRow, check, ...scanHistoryRepos(check?.value),
        }))
      })
      const csv = toCsv(flat, [
        { header: "scanned_at", value: ({ scanRow }) => scanRow.created_at },
        { header: "owner", value: ({ scanRow }) => scanRow.owner },
        { header: "score", value: ({ scanRow }) => scanRow.score ?? "" },
        { header: "total_checks", value: ({ scanRow }) => scanRow.total_checks },
        { header: "failed_checks", value: ({ scanRow }) => scanRow.failed_checks },
        { header: "check_id", value: ({ check }) => check?.id ?? "" },
        { header: "check_title", value: ({ check }) => check?.title ?? "" },
        { header: "severity", value: ({ check }) => check?.severity ?? "" },
        { header: "status", value: ({ check }) => check?.status ?? "" },
        { header: "scored", value: ({ check }) => check?.scored ?? "" },
        { header: "waived", value: ({ check }) => check ? !!check.waived : "" },
        { header: "waived_until", value: ({ check }) => check?.waived?.until ?? "" },
        { header: "waived_reason", value: ({ check }) => check?.waived?.reason ?? "" },
        { header: "repos", value: ({ repos }) => repos },
        { header: "repos_may_be_partial", value: ({ check, partial }) => check ? partial : "" },
        { header: "excluded_repos", value: ({ scanRow }) => (scanRow.excluded_repos ?? []).join("; ") },
      ])
      const stamp = new Date().toISOString().slice(0, 10)
      downloadTextFile(`clevis-scan-history-${owner.trim()}-${stamp}.csv`, csv, "text/csv")
    },
  })

  const [selectedRepo, setSelectedRepo] = useState("")
  // Repos the matrix filter handed to the bulk fixer; the panel ticks those that fail its chosen check.
  const [bulkPreselect, setBulkPreselect] = useState<string[]>([])
  // mutate() clears a mutation's data while it runs, so the bulk fixer reads the last finished matrix: its
  // per-repo results must stay up while the re-scan that follows an apply is pending.
  const [lastMatrix, setLastMatrix] = useState<SecurityMatrixResponse | undefined>()
  // A scan for the previous owner can still finish after the box changed; its result must not be stored
  // (the bulk fixer would then act on that owner's repos under the new name). Same-owner rescans still land.
  const currentOwner = useRef(owner)
  currentOwner.current = owner
  const matrixMutation = useMutation({
    mutationFn: (forOwner: string) => api.security.matrix(forOwner, token),
    onSuccess: (data, forOwner) => {
      if (forOwner !== currentOwner.current) return
      setSelectedRepo(linked ? linkedRepo : (data.repos[0]?.repo ?? ""))
      setLastMatrix(data)
      // A linked repo's alerts may have been asked for before the token was typed: ask again with this one.
      void queryClient.invalidateQueries({ queryKey: ["security.secret-scanning"] })
    },
  })
  const bulkMatrix = matrixMutation.data ?? lastMatrix

  // The render right after an owner change still holds the previous owner's results until the reset
  // effect below runs; these keep them off the screen for that render instead of relying on the effect.
  const scanIsForOwner = scan.variables === owner
  // What the results area shows: a scan run here wins; until then, the org's stored one (only while it is
  // for the owner in the box, since the query follows the debounced lookup owner).
  const storedScan = storedScanQuery.data && lookupOwner === owner.trim() ? storedScanQuery.data : undefined
  const shown = scanIsForOwner && scan.data ? scan.data : storedScan
  const shownScannedAt = scanIsForOwner && scan.data ? null : (storedScan?.scanned_at ?? null)
  // What the stale-scan banner ages from: a scan run here has no stored timestamp yet, but it started just now,
  // and the banner must still warn if this result stays open for days.
  const bannerScannedAt = scanIsForOwner && scan.data ? new Date(scan.submittedAt).toISOString() : shownScannedAt
  const shownOwner = shown?.owner ?? ""
  const scoreChange = shown && shownOwner.toLowerCase() === scopeOrgLogin.toLowerCase() ? scoreChangeFrom(changesQuery.data, shown.score) : null
  const matrixIsForOwner = matrixMutation.variables === owner

  // Results belong to the owner they were scanned for: drop them (and the repo picked from them)
  // when the owner changes, or the old org's data stays up under the new name and keeps querying.
  useEffect(() => {
    scan.reset()
    matrixMutation.reset()
    setLastMatrix(undefined)
    setSelectedRepo("")
    setBulkPreselect([])
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [owner])

  // ?secrets=owner/repo (a notification) shows that repo's alerts without running the matrix, for the org in the box.
  const [linkedOwner = "", linkedRepo = ""] = (searchParams.get("secrets") ?? "").split("/")
  const linked = !!linkedRepo && linkedOwner.toLowerCase() === owner.toLowerCase()
  // The selected repo belongs to the owner that was scanned, not whatever is in the input now.
  const scannedOwner = matrixMutation.data?.owner ?? (linked ? linkedOwner : "")
  const secretsRepo = matrixMutation.data ? selectedRepo : linked ? linkedRepo : ""
  // A link followed while the matrix is already up picks that repo there.
  useEffect(() => {
    if (linked) setSelectedRepo(linkedRepo)
  }, [linked, linkedRepo])
  const secretScanning = useQuery({
    queryKey: ["security.secret-scanning", scannedOwner, secretsRepo],
    queryFn: () => api.security.secretScanning(scannedOwner, secretsRepo, token),
    enabled: !!secretsRepo && !!scannedOwner && !isOrgMemberOnly(memberships, scannedOwner),
  })
  // The alerts are admin-only on the API, as they are on GitHub.
  const secretsHidden = isOrgMemberOnly(memberships, scannedOwner)

  // A failed history fetch must not look like "never scanned": the trend sections would otherwise
  // just vanish (or say "run more scans") with no way to tell the two apart or retry.
  const historyFailed = historyQuery.isError && !historyQuery.data
  const historyError = historyFailed ? (
    <SectionError
      message={`Couldn't load scan history: ${historyQuery.error?.message}`}
      onRetry={() => historyQuery.refetch()}
      retrying={historyQuery.isFetching}
    />
  ) : null

  const trendRows = trendRange === null ? (historyQuery.data ?? []).slice(0, 10) : (trendQuery.data ?? [])
  const trendData = [...trendRows]
    .reverse()
    .flatMap((h) =>
      h.score === null
        ? []
        : [
            {
              id: h.id,
              week: new Date(h.created_at).toLocaleDateString(undefined, { month: "short", day: "numeric" }),
              value: h.score,
            },
          ]
    )

  // Passing checks per scan over the last N scans: an approximation of remediation progress,
  // since this endpoint doesn't expose the full checks_json breakdown.
  const remediationTrendData = (historyQuery.data ?? [])
    .slice(0, 10)
    .reverse()
    .flatMap((h) =>
      // A scan that scored nothing assessed nothing: a "0 passing" point would read as a collapse.
      h.score === null
        ? []
        : [
            {
              week: new Date(h.created_at).toLocaleDateString(undefined, { month: "short", day: "numeric" }),
              value: h.total_checks - h.failed_checks,
            },
          ]
    )

  const vulnByRepoData = (matrixMutation.data?.repos ?? []).map((r) => ({
    name: r.repo,
    critical: r.dependabot_critical_count,
    high: r.dependabot_high_count,
  }))

  function runScan() {
    scan.mutate(owner)
    matrixMutation.mutate(owner)
  }

  const filteredChecks = shown
    ? sortChecks(
        shown.checks.filter((c) => {
          // "Failed" matches the gauge: an errored check also counts against the score.
          if (statusFilter === "fail" && c.status !== "fail" && c.status !== "error") return false
          if (tab === "severity" && severityFilter !== "all" && c.severity !== severityFilter) return false
          return true
        }),
      )
    : []

  const allChecks = shown?.checks ?? []
  // A stored scan keeps the score its own rounding wrote; when it no longer matches the checks, the card points
  // would not add up on the displayed score (older scans floored the penalty), so they are left out.
  const scoreMatchesChecks = shown !== undefined && scoreFromChecks(shown.checks) === shown.score
  const pointsById = new Map<string, number | null>(
    shown && scoreMatchesChecks ? shown.checks.map((c) => [c.id, checkPointGain(c, shown.checks)]) : [],
  )
  const statusBreakdown = [
    { name: "Passed", value: allChecks.filter((c) => c.status === "pass").length, color: "#34d399" },
    { name: "Failed · high", value: allChecks.filter((c) => c.status === "fail" && c.severity === "high").length, color: "#f87171" },
    { name: "Failed · med/low", value: allChecks.filter((c) => c.status === "fail" && c.severity !== "high").length, color: "#fbbf24" },
    // Errored checks count against the score and the "Failed" filter, so the donut total must include them.
    { name: "Errored", value: allChecks.filter((c) => c.status === "error").length, color: "#a78bfa" },
  ].filter((d) => d.value > 0)

  const secretsCard = (
    <div className="card">
      <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3">
        <span className="flex items-center gap-2">
          <span className="section-title">Secret Scanning Alerts</span>
          {!matrixMutation.data && secretsRepo && <span className="text-xs text-muted-foreground">{secretsRepo}</span>}
          {secretScanning.data?.source === "aggregate" && (
            <span
              className="text-[0.6875rem] text-muted-foreground/70"
              title="From ingested webhook events, not a live GitHub call."
            >
              (estimated)
            </span>
          )}
        </span>
        {matrixMutation.data && matrixMutation.data.repos.length > 0 && (
          <select
            aria-label="Repository"
            value={selectedRepo}
            onChange={(e) => setSelectedRepo(e.target.value)}
            className="text-xs card text-muted-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
          >
            {/* A linked repo past the matrix's cap is still the one shown below. */}
            {selectedRepo && !matrixMutation.data.repos.some((r) => r.repo === selectedRepo) && (
              <option value={selectedRepo}>{selectedRepo}</option>
            )}
            {matrixMutation.data.repos.map((r) => <option key={r.repo} value={r.repo}>{r.repo}</option>)}
          </select>
        )}
      </div>
      <p className="px-4 pt-3 text-[0.6875rem] text-muted-foreground flex items-center gap-1.5">
        <ShieldWarning className="size-3 shrink-0" />
        Secret values are never shown here — metadata only.
      </p>
      {secretScanning.data?.truncated && (
        <p className="px-4 pt-2 text-[0.6875rem] text-muted-foreground">
          Showing the newest {secretScanning.data.alerts.length} alerts; this repo has more.
        </p>
      )}
      {secretsHidden ? (
        <p className="p-4 text-sm text-muted-foreground">Only organization admins can see secret scanning alerts.</p>
      ) : secretScanning.isLoading ? (
        <div className="p-4"><Skeleton className="h-16 w-full" /></div>
      ) : secretScanning.isError ? (
        <p className="p-4 text-sm text-destructive">{secretScanning.error.message}</p>
      ) : (secretScanning.data?.alerts.length ?? 0) === 0 ? (
        <p className="p-4 text-sm text-muted-foreground">No secret scanning alerts for this repo</p>
      ) : (
        <div className="divide-y divide-border">
          {secretScanning.data!.alerts.map((a) => {
            const row = (
              <>
                <span className="flex flex-col">
                  <span className="text-foreground/90">{a.secret_type_display}</span>
                  <span className="text-[0.6875rem] text-muted-foreground">#{a.number}</span>
                </span>
                <span
                  className={`stat-chip ${a.state === "open" ? "text-red-400 border-red-500/30" : ""}`}
                >
                  {a.state}
                </span>
              </>
            )
            const rowClassName = "flex items-center justify-between px-4 py-2.5 text-sm hover:bg-elevated transition-colors"
            return a.url ? (
              <a key={a.number} href={a.url} target="_blank" rel="noreferrer" className={rowClassName}>
                {row}
              </a>
            ) : (
              <div key={a.number} className={rowClassName}>
                {row}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )

  return (
    <>
      <PageHeader
        title="Health & Security"
        description="Run security checks against a GitHub organization."
        actions={
          <Link href="/security/burndown" className="text-xs text-primary hover:underline">
            Dependabot burn-down
          </Link>
        }
      />

      {scopeChecked && !scope && (
        <EmptyStateNoAccount message="No account selected — pick an organization from the profile menu to prefill the scan below, or just type one in directly." />
      )}

      <div className="grid gap-4 lg:grid-cols-3">
        <div className="card">
          <div className="px-4 py-3 border-b border-border">
            <span className="section-title">Scan configuration</span>
          </div>
          <div className="p-4 flex flex-col gap-3">
            <div>
              <label htmlFor="security-owner" className="text-xs font-medium text-foreground block mb-1.5">Organization</label>
              <Input
                id="security-owner"
                placeholder="e.g. octocat"
                value={owner}
                onChange={(e) => setOwner(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && owner && !scan.isPending && runScan()}
                autoComplete="off"
                data-1p-ignore
                data-lpignore="true"
              />
            </div>
            {!hasInstallationForOwner && (
              <div>
                <div className="mb-1.5 flex items-center gap-1.5">
                  <label htmlFor="security-token" className="text-xs font-medium text-foreground">GitHub Token</label>
                  <span id="security-token-hint" className="text-[0.6875rem] text-muted-foreground font-normal">
                    optional if the GitHub App is connected for this org
                  </span>
                  {tokenSaved && (
                    <span className="inline-flex items-center gap-1 text-[0.6875rem] text-primary">
                      <Key className="size-3" />saved
                    </span>
                  )}
                </div>
                <Input
                  id="security-token"
                  aria-describedby="security-token-hint"
                  placeholder="ghp_... (leave blank to use the connected GitHub App)"
                  type="password"
                  value={token}
                  onChange={(e) => setToken(e.target.value)}
                  className="font-mono"
                  onKeyDown={(e) => e.key === "Enter" && owner && !scan.isPending && runScan()}
                  autoComplete="new-password"
                  data-1p-ignore
                  data-lpignore="true"
                />
              </div>
            )}
            <Button
              onClick={() => runScan()}
              disabled={scan.isPending || !owner}
              className="mt-1"
            >
              {scan.isPending
                ? scanProgress
                  ? `Scanning, ${describeProgress(scanProgress)}…`
                  : "Scanning…"
                : storedScan
                  ? "Rescan"
                  : "Run scan"}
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
            {saveTokenMutation.isError && (
              <div data-testid="save-token-error" className="flex items-start gap-2 text-xs text-destructive">
                <Warning className="size-3.5 mt-0.5 shrink-0" />
                {saveTokenMutation.error.message}
              </div>
            )}
            {scan.isError && scanIsForOwner && (
              <div data-testid="scan-error" className="flex items-start gap-2 text-xs text-destructive">
                <Warning className="size-3.5 mt-0.5 shrink-0" />
                {scan.error.message}
              </div>
            )}
            {historyError}
            {(historyQuery.data?.length ?? 0) > 0 && (
              <div className="flex flex-col gap-1.5">
                <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  <input
                    type="date"
                    aria-label="Export from date"
                    value={exportSince}
                    max={exportUntil || undefined}
                    onChange={(e) => setExportSince(e.target.value)}
                    className="card px-1.5 py-1 text-xs focus:outline-none focus:ring-1 focus:ring-ring"
                  />
                  <span>–</span>
                  <input
                    type="date"
                    aria-label="Export to date"
                    value={exportUntil}
                    min={exportSince || undefined}
                    onChange={(e) => setExportUntil(e.target.value)}
                    className="card px-1.5 py-1 text-xs focus:outline-none focus:ring-1 focus:ring-ring"
                  />
                </div>
                <Button
                  variant="outline"
                  onClick={() => exportCsv.mutate()}
                  disabled={exportCsv.isPending}
                >
                  <DownloadSimple className="size-3.5" />
                  {exportCsv.isPending ? "Exporting…" : "Export history (CSV)"}
                </Button>
              </div>
            )}
            {exportCsv.isError && (
              <div className="flex items-start gap-2 text-xs text-destructive">
                <Warning className="size-3.5 mt-0.5 shrink-0" />
                {exportCsv.error.message}
              </div>
            )}
            {exportCsv.data?.truncated && (
              <div className="flex items-start gap-2 text-xs text-amber-500">
                <Warning className="size-3.5 mt-0.5 shrink-0" />
                Export capped at {exportCsv.data.row_count} scans — narrow the date range for a complete
                period.
              </div>
            )}
          </div>
        </div>

        {scopeOrgLogin !== "" && owner.toLowerCase() === scopeOrgLogin.toLowerCase() && <ScanChangesCard org={scopeOrgLogin} />}
        {((historyQuery.data?.length ?? 0) > 0 || scanId !== null) && hasOrgLogin(lookupOwner) && (
          <ScanExplorer owner={lookupOwner} scanId={scanId} compareId={compareId} onChange={selectScans} />
        )}

        {(shown || (scanIsForOwner && scan.isPending)) && (
          <div className="card lg:col-span-2">
            {shown && (
              <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3">
                <span className="section-title">Results — {shown.owner}</span>
                {shownScannedAt && (
                  <span className="text-xs text-muted-foreground" title={new Date(shownScannedAt).toLocaleString()}>
                    {scan.isPending ? "Rescanning… " : ""}Last scanned <Time iso={shownScannedAt} />
                  </span>
                )}
              </div>
            )}

            {shown && memberships.some((m) => m.org_login.toLowerCase() === shown.owner.toLowerCase()) && (
              <div className="px-4 pt-3">
                {shown.owner.toLowerCase() === lookupOwner.toLowerCase() && (
                  <TargetScoreBanner
                    score={shown.score}
                    target={target}
                    fixesNeeded={
                      target === undefined || !scoreMatchesChecks ? null : checksToReachTarget(shown.checks, target)
                    }
                  />
                )}
                {shown.owner.toLowerCase() === lookupOwner.toLowerCase() && (
                  <StaleScanBanner
                    scannedAt={bannerScannedAt}
                    staleAfterDays={storedScan?.stale_after_days}
                    onScanNow={() => runScan()}
                    scanning={scan.isPending}
                  />
                )}
                {shown.owner.toLowerCase() === lookupOwner.toLowerCase() &&
                  memberships.some((m) => m.role === "admin" && m.org_login.toLowerCase() === shown.owner.toLowerCase()) && (
                    <ScheduledScanFailureBanner orgLogin={shown.owner} onScanNow={() => runScan()} scanning={scan.isPending} />
                  )}
                <ScoringExclusionsNote orgLogin={shown.owner} matched={"excluded_repos" in shown ? shown.excluded_repos : undefined} />
              </div>
            )}

            {shown && (
              <div className="grid sm:grid-cols-2 border-b border-border">
                <ScoreGauge
                  score={shown.score}
                  failed={shown.failed_checks}
                  total={shown.total_checks}
                  change={scoreChange}
                  waivers={scoreWithoutWaivers(shown.checks, shown.score)}
                />
                {statusBreakdown.length > 0 && (
                  <div className="px-4 py-4 sm:border-l border-border">
                    <DonutChart data={statusBreakdown} label="checks" height={180} />
                  </div>
                )}
              </div>
            )}

            {(trendData.length > 1 || trendRange !== null) && (
              <div className="px-4 py-4 border-b border-border">
                <div className="flex items-center justify-between gap-3 mb-2">
                  <span className="text-xs font-medium text-muted-foreground">
                    {trendRange === null
                      ? `Score trend (last ${trendData.length} scans)`
                      : `Score trend (${TREND_RANGES.find((r) => r.id === trendRange)?.label.toLowerCase()}, last scan of each day)`}{" "}
                    — click a point to see that scan
                  </span>
                  <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
                    Range
                    <select
                      aria-label="Score trend range"
                      value={trendRange ?? "scans"}
                      onChange={(e) => setFilter("trend", e.target.value === "scans" ? "all" : e.target.value)}
                      className="h-7 rounded-md border border-input bg-transparent px-2 text-xs text-foreground"
                    >
                      <option value="scans">Last 10 scans</option>
                      {TREND_RANGES.map((r) => (
                        <option key={r.id} value={r.id}>{r.label}</option>
                      ))}
                    </select>
                  </label>
                </div>
                {trendData.length > 1 ? (
                  <AreaTimeChart
                    data={trendData}
                    label="score"
                    height={140}
                    onPointClick={(i) => selectScans(trendData[i].id, null)}
                    target={target}
                  />
                ) : (
                  <p className="text-xs text-muted-foreground">
                    {trendQuery.isLoading ? "Loading…" : "Not enough scans in this range to draw a trend."}
                  </p>
                )}
              </div>
            )}

            {shown && (
              <div className="px-4 py-2.5 border-b border-border flex items-center gap-3 flex-wrap">
                <div className="flex items-center gap-1.5">
                  {TABS.map((t) => {
                    const active = tab === t.id
                    return (
                      <button
                        key={t.id}
                        onClick={() => setFilter("tab", t.id)}
                        aria-pressed={active}
                        className={`text-xs font-medium px-2.5 py-1 rounded-md border transition-colors ${
                          active
                            ? "border-border bg-elevated text-foreground"
                            : "border-transparent text-muted-foreground hover:bg-elevated"
                        }`}
                      >
                        {t.label}
                      </button>
                    )
                  })}
                </div>
                {tab === "severity" && (
                  <select
                    aria-label="Filter by severity"
                    value={severityFilter}
                    onChange={(e) => setFilter("severity", e.target.value)}
                    className="text-xs card text-muted-foreground px-2 py-1 focus:outline-none focus:ring-1 focus:ring-ring"
                  >
                    <option value="all">All severities</option>
                    <option value="high">High</option>
                    <option value="medium">Medium</option>
                    <option value="low">Low</option>
                  </select>
                )}
                <span className="text-xs text-muted-foreground ml-auto">
                  {filteredChecks.length} of {shown.checks.length}
                </span>
              </div>
            )}

            <div className="p-4 grid gap-3 sm:grid-cols-2">
              {scan.isPending && !shown ? (
                Array.from({ length: 3 }).map((_, i) => (
                  <div
                    key={i}
                    className="bg-card border border-border/40 rounded-md p-3.5 flex items-start gap-3 animate-pulse"
                  >
                    <Skeleton className="size-4 shrink-0 mt-0.5 rounded-full" />
                    <div className="flex-1 space-y-2">
                      <Skeleton className="h-3 w-3/4" />
                      <Skeleton className="h-2.5 w-full" />
                      <Skeleton className="h-2.5 w-1/2" />
                    </div>
                  </div>
                ))
              ) : filteredChecks.length === 0 ? (
                <p className="text-sm text-muted-foreground sm:col-span-2">
                  No checks match the current filter
                </p>
              ) : (
                filteredChecks.map((c: CheckResult) => (
                  <CheckCard
                    key={c.id}
                    check={c}
                    points={pointsById.get(c.id) ?? null}
                    owner={isOrgMemberOnly(memberships, shownOwner) ? undefined : shownOwner}
                    // Waivers are an org-admin action on a connected Clevis org (the API 403/404s otherwise).
                    waiveOrg={
                      memberships.find((m) => m.role === "admin" && m.org_login.toLowerCase() === shownOwner.toLowerCase())
                        ?.org_login
                    }
                    // A member of a connected org who is not an admin can ask an admin for the waiver instead.
                    requestWaiverOrg={
                      memberships.find((m) => m.role !== "admin" && m.org_login.toLowerCase() === shownOwner.toLowerCase())
                        ?.org_login
                    }
                    token={token}
                    onRemediated={() => runScan()}
                  />
                ))
              )}
            </div>
          </div>
        )}
      </div>

      {memberWaiverOrg && <MemberWaiversCard orgLogin={memberWaiverOrg} />}
      {linked && !(matrixIsForOwner && (matrixMutation.data || matrixMutation.isPending || matrixMutation.error)) && (
        <div className="mt-6">{secretsCard}</div>
      )}

      {matrixIsForOwner && (matrixMutation.data || matrixMutation.isPending || matrixMutation.error) && (
        <div className="grid gap-4 lg:grid-cols-2 mt-6">
          <div className="card">
            <div className="px-4 py-3 border-b border-border flex items-center justify-between">
              <span className="flex items-center gap-2">
                <span className="section-title">Compliance Matrix</span>
                {matrixMutation.data?.repos.some((r) => r.alerts_source === "aggregate") && (
                  <span
                    className="text-[0.6875rem] text-muted-foreground/70"
                    title="Dependabot/code-scanning columns are from ingested webhook events, not a live GitHub call."
                  >
                    (estimated)
                  </span>
                )}
              </span>
              {matrixMutation.data && (
                <span className="stat-chip">{matrixMutation.data.summary.fully_compliant_count} fully compliant</span>
              )}
            </div>
            {matrixMutation.data && matrixMutation.data.repos_scanned < matrixMutation.data.repos_total && (
              <p className="px-4 py-2 text-xs text-yellow-400/80 border-b border-border flex items-center gap-1.5">
                <Warning className="size-3 shrink-0" />
                Showing {matrixMutation.data.repos_scanned} of {matrixMutation.data.repos_total} repositories. The
                rest were not scanned, so these totals do not cover them.
              </p>
            )}
            {matrixMutation.isPending ? (
              <div className="p-4"><Skeleton className="h-32 w-full" /></div>
            ) : matrixMutation.error ? (
              <p className="p-4 text-sm text-destructive">Compliance matrix unavailable: {matrixMutation.error.message}</p>
            ) : (
              <ComplianceMatrix
                owner={matrixMutation.data?.owner ?? ""}
                repos={matrixMutation.data?.repos ?? []}
                selectedRepo={selectedRepo}
                onSelectRepo={setSelectedRepo}
                controls={controlsQuery.data}
                onUseInBulkFix={
                  matrixMutation.data && !isOrgMemberOnly(memberships, matrixMutation.data.owner)
                    ? (names, viaKeyboard) => {
                        setBulkPreselect(names)
                        const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches
                        document.getElementById("bulk-fix")?.scrollIntoView?.({ behavior: reduceMotion || viaKeyboard ? "auto" : "smooth", block: "start" })
                      }
                    : undefined
                }
              />
            )}
          </div>

          <div className="card">
            <div className="px-4 py-3 border-b border-border">
              <span className="section-title">Vulnerabilities by Repo</span>
            </div>
            <div className="p-4">
              {vulnByRepoData.some((d) => d.critical + d.high > 0) ? (
                <BarGroupChart
                  data={vulnByRepoData}
                  bars={[
                    { key: "critical", color: "#f87171" },
                    { key: "high", color: CHART_COLORS.series[5] },
                  ]}
                  height={200}
                />
              ) : (
                <p className="text-sm text-muted-foreground">No open critical/high Dependabot alerts</p>
              )}
            </div>
          </div>

          {secretsCard}

          <div className="card">
            <div className="px-4 py-3 border-b border-border">
              <span className="section-title">Remediation Trend</span>
            </div>
            <div className="p-4">
              {historyFailed ? (
                historyError
              ) : remediationTrendData.length > 1 ? (
                <AreaTimeChart data={remediationTrendData} label="checks passing" color={CHART_COLORS.series[1]} height={180} />
              ) : (
                <p className="text-sm text-muted-foreground">Run more scans to see a trend</p>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Same gating as "Fix this": plain members would only get a 403 from the API. */}
      {bulkMatrix && !isOrgMemberOnly(memberships, bulkMatrix.owner) && (
        <BulkFixPanel owner={bulkMatrix.owner} repos={bulkMatrix.repos} token={token || undefined} preselected={bulkPreselect} onApplied={() => runScan()} />
      )}
    </>
  )
}
