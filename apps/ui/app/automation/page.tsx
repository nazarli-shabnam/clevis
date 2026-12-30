"use client"

import { useEffect, useRef, useState } from "react"
import { Time } from "@/components/time"
import Link from "next/link"
import { useSearchParams } from "next/navigation"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Input } from "@/components/ui/input"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { PageHeader } from "@/components/page-header"
import { Warning, Key, CircleNotch, Play, CheckCircle, XCircle, CircleDashed } from "@phosphor-icons/react"
import { api } from "@/lib/api/client"
import { useActiveScope } from "@/lib/active-scope"
import { useAuth } from "@/lib/auth-context"
import { hasOrgLogin } from "@/lib/token-resolve"
import { useSavedToken } from "@/lib/use-saved-token"
import { invalidateTokens } from "@/lib/query-invalidation"
import { BarGroupChart } from "@/components/charts/bar-group-chart"
import { BranchProtectionCard } from "@/components/automation/branch-protection-card"
import { DependabotTriageCard } from "@/components/automation/dependabot-triage-card"
import { CHART_COLORS } from "@/lib/charts/theme"
import { WorkflowLintCard } from "@/components/automation/workflow-lint-card"
import { PermissionDriftNotice } from "@/components/permission-drift-notice"
import { useLookupOwner } from "@/lib/use-lookup-owner"
import { orgRoleFor } from "@/lib/members-href"

// How long, and how often, runs are refetched after a dispatch.
const FOLLOW_RUNS_MS = 60_000
const FOLLOW_RUNS_INTERVAL_MS = 4_000
import type { InstallationMeta, MyOrgMembership, RunSummary, WorkflowSummary } from "@/lib/api/types"

function runDurationSeconds(run: RunSummary): number | null {
  return run.duration_ms == null ? null : Math.round(run.duration_ms / 1000)
}

function StatusIcon({ status, conclusion }: { status: string; conclusion: string | null }) {
  if (status !== "completed") {
    return <CircleDashed className="size-3.5 text-yellow-400 animate-pulse" />
  }
  if (conclusion === "success") return <CheckCircle className="size-3.5 text-green-400" />
  if (conclusion === "failure") return <XCircle className="size-3.5 text-red-400" />
  return <CircleDashed className="size-3.5 text-muted-foreground" />
}

const ADMIN_ONLY_DISPATCH = "Dispatching workflows requires an organization admin."

function RoleLookupStatus({ query }: { query: { isError: boolean; refetch: () => unknown } }) {
  if (!query.isError) return <p className="text-xs text-muted-foreground mt-1">Checking your access…</p>
  return (
    <p className="text-xs text-muted-foreground mt-1">
      Couldn&apos;t check your access.{" "}
      <button type="button" className="underline" onClick={() => void query.refetch()}>
        Retry
      </button>
    </p>
  )
}

export default function AutomationPage() {
  // Saved tokens are workspace-admin only on the API; for anyone else the button could only 403.
  const canSaveToken = !!useAuth().user?.is_workspace_admin
  const queryClient = useQueryClient()
  const [owner, setOwner] = useState("")
  const [repo, setRepo] = useState("")
  const [token, setToken] = useState("")

  const [selectedWorkflow, setSelectedWorkflow] = useState<WorkflowSummary | null>(null)
  const [ref, setRef] = useState("main")
  // True once the user has typed a ref themselves, so picking another repo never overwrites it.
  const [refEdited, setRefEdited] = useState(false)
  const [dispatchArmed, setDispatchArmed] = useState(false)
  const [dispatchAllArmed, setDispatchAllArmed] = useState(false)
  // Run history fetched after the repo was loaded (Refresh, or following a dispatch); it replaces the list
  // loaded with the repo until another repo is loaded.
  const [liveRuns, setLiveRuns] = useState<RunSummary[] | null>(null)
  // After a dispatch, runs are refetched until a run that wasn't there before appears, or this time passes.
  const [followUntil, setFollowUntil] = useState<number | null>(null)
  const knownRunIds = useRef<Set<number>>(new Set())
  // What a dispatch of the selected workflow has to fill in. Empty for a workflow without inputs, so the card
  // stays exactly as it was; a file the API cannot read is a note, and dispatch then behaves as before (#2537).
  const dispatchInputsQuery = useQuery({
    queryKey: ["workflow-inputs", owner.trim(), repo.trim(), selectedWorkflow?.id, ref.trim()],
    queryFn: () => api.automation.inputs(owner.trim(), repo.trim(), selectedWorkflow!.id, ref.trim(), token),
    enabled: !!selectedWorkflow && !!owner.trim() && !!repo.trim() && !!ref.trim(),
  })
  const dispatchInputs = dispatchInputsQuery.data?.inputs ?? []
  const [inputValues, setInputValues] = useState<Record<string, string>>({})
  // Reset only when the form itself changes (another workflow, ref or edited inputs): a refetch of the same form
  // must keep what the user typed, and a changed form drops the armed confirmation typed for the old one.
  const inputSignature = JSON.stringify(dispatchInputs)
  useEffect(() => {
    const next: Record<string, string> = {}
    for (const field of dispatchInputs) if (field.default != null) next[field.name] = field.default
    setInputValues(next)
    setDispatchArmed(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inputSignature])
  const missingInput = dispatchInputs.some((field) => field.required && !(inputValues[field.name] ?? "").trim())

  const { scope } = useActiveScope()
  // Repos picked on the Repositories page arrive as ?owner=x&repos=a,b; they only apply to that owner.
  const params = useSearchParams()
  const preselected =
    params.get("owner")?.toLowerCase() === owner.trim().toLowerCase()
      ? (params.get("repos")?.split(",").filter(Boolean) ?? [])
      : []
  const scopeLogin = scope?.login ?? ""
  useEffect(() => {
    if (scopeLogin) setOwner(scopeLogin)
  }, [scopeLogin])

  // Dependabot auto-triage reads and writes admin-only endpoints. Gate it on the caller's role; if
  // the membership lookup itself fails, don't guess -- the card surfaces its own error.
  const membershipsQuery = useQuery<MyOrgMembership[]>({
    queryKey: ["my-orgs"],
    queryFn: () => api.orgs.mine(),
  })
  const triageRole = membershipsQuery.data ? orgRoleFor(membershipsQuery.data, owner.trim()) : undefined
  // Workflow dispatch, bulk branch protection and the lint fix PR are org-admin writes on the API (403 for
  // a plain member), so members get a read-only view. Unknown owners stay enabled: the API decides.
  const memberOnly = triageRole === "member"
  // Until the lookup resolves (loading or failed) the role is unknown: keep the admin-only writes off
  // rather than offering them to a member. A successful lookup with no membership stays "unknown owner".
  const roleUnresolved = owner.trim().length > 0 && !membershipsQuery.data
  const writesBlocked = memberOnly || roleUnresolved

  // The owner box drives token resolution, the installation lookup and the repo list; follow it
  // only once typing pauses, so each keystroke doesn't fire three requests.
  const lookupOwner = useLookupOwner(owner)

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
  }, [owner.trim()]) // eslint-disable-line react-hooks/exhaustive-deps


  const reposListQuery = useQuery({
    // The token stays out of the key: it is a live password field, so keying on it would fire a
    // request (and cache an entry) per keystroke. Saving a token refetches this instead.
    queryKey: ["repos.list", lookupOwner],
    queryFn: () => api.repos.list(lookupOwner, token),
    enabled: hasOrgLogin(lookupOwner),
    retry: false,
  })
  const repoOptions = reposListQuery.data?.repos ?? []


  const saveTokenMutation = useMutation({
    mutationFn: async () => {
      await api.tokens.upsert(owner.trim(), token.trim())
      return token
    },
    onSuccess: (saved) => {
      // Keeps a token typed while this one was saving.
      setToken((current) => (current === saved ? "" : current))
      invalidateTokens(queryClient)
      queryClient.invalidateQueries({ queryKey: ["repos.list", lookupOwner] })
    },
  })

  // Bumped when a response must no longer be applied: a newer refresh started, or another repo was loaded.
  const refreshSeq = useRef(0)
  const refreshRuns = useMutation({
    mutationFn: async () => {
      const seq = ++refreshSeq.current
      return { seq, data: await api.automation.runs(owner.trim(), repo.trim(), token) }
    },
    onSuccess: ({ seq, data }) => {
      if (seq !== refreshSeq.current) return
      setLiveRuns(data.runs)
      // The dispatched run has appeared: stop following.
      if (data.runs.some((r) => !knownRunIds.current.has(r.id))) setFollowUntil(null)
    },
  })

  // Start following runs after a dispatch: GitHub creates the run a moment later.
  const followRuns = () => {
    knownRunIds.current = new Set((liveRuns ?? loadMutation.data?.runs.runs ?? []).map((r) => r.id))
    setFollowUntil(Date.now() + FOLLOW_RUNS_MS)
  }

  const dispatchMutation = useMutation({
    mutationFn: () => {
      if (!selectedWorkflow) throw new Error("No workflow selected")
      return api.automation.dispatch(owner.trim(), repo.trim(), selectedWorkflow.id, {
        token,
        ref: ref.trim(),
        ...(dispatchInputs.length ? { inputs: inputValues } : {}),
      })
    },
    onSuccess: () => {
      setDispatchArmed(false)
      followRuns()
    },
  })

  const dispatchAllMutation = useMutation({
    mutationFn: () => api.automation.dispatchAll(owner.trim(), repo.trim(), { token, ref: ref.trim() }),
    onSuccess: () => {
      setDispatchAllArmed(false)
      followRuns()
    },
  })

  // A dry run: which active workflows would run without inputs. Dispatches nothing.
  const previewAllMutation = useMutation({
    mutationFn: () => api.automation.dispatchAll(owner.trim(), repo.trim(), { token, ref: ref.trim(), dry_run: true }),
  })

  const loadMutation = useMutation({
    mutationFn: async () => {
      const [workflows, runs] = await Promise.all([
        api.automation.workflows(owner.trim(), repo.trim(), token),
        api.automation.runs(owner.trim(), repo.trim(), token),
      ])
      return { workflows, runs }
    },
    onSuccess: () => {
      refreshSeq.current++
      setSelectedWorkflow(null)
      setDispatchArmed(false)
      setDispatchAllArmed(false)
      setLiveRuns(null)
      setFollowUntil(null)
      // Drop any prior repo's bulk-dispatch summary so it doesn't render under the
      // newly loaded workflow list.
      dispatchMutation.reset()
      dispatchAllMutation.reset()
      previewAllMutation.reset()
    },
  })

  useEffect(() => {
    if (followUntil === null) return
    const timer = setInterval(() => {
      if (Date.now() >= followUntil) setFollowUntil(null)
      else refreshRuns.mutate()
    }, FOLLOW_RUNS_INTERVAL_MS)
    return () => clearInterval(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [followUntil])

  // Everything derived from the previously loaded repo: its workflows, the selected workflow id,
  // dispatch results and armed confirmations. Left in place, a new repo would be paired with the
  // old repo's workflow id on dispatch.
  const resetLoadedRepoState = () => {
    refreshSeq.current++
    setLiveRuns(null)
    setFollowUntil(null)
    loadMutation.reset()
    dispatchMutation.reset()
    dispatchAllMutation.reset()
    previewAllMutation.reset()
    setSelectedWorkflow(null)
    setDispatchArmed(false)
    setDispatchAllArmed(false)
  }

  // Clear a previously entered/selected repo when the owner changes, so a stale repo name from
  // the old owner isn't submitted against the new one's dropdown options. The ref goes back to the
  // default too: it was the old owner's default branch (or something typed for their repo).
  useEffect(() => {
    setRepo("")
    setRef("main")
    setRefEdited(false)
    resetLoadedRepoState()
    // Keyed on the trimmed owner: requests use it, so stray whitespace must not wipe loaded state.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [owner.trim()])

  // One handler for every ref input: editing the ref invalidates any pending
  // confirmation, whichever button armed it.
  const handleRefChange = (value: string) => {
    setRef(value)
    setRefEdited(true)
    setDispatchArmed(false)
    setDispatchAllArmed(false)
    previewAllMutation.reset() // a preview answers for the ref it checked, not the one typed since
  }

  // Picking a repo prefills the ref with its default branch (still editable): a hardcoded
  // "main" makes GitHub reject the dispatch with a 422 on repos whose default is e.g. "master".
  // A ref the user typed is kept.
  const handleRepoChange = (name: string) => {
    if (name !== repo) resetLoadedRepoState()
    setRepo(name)
    const defaultBranch = repoOptions.find((r) => r.name === name)?.default_branch
    if (defaultBranch && !refEdited) setRef(defaultBranch)
  }

  // Auto-disarm if not confirmed within a few seconds (same as the Actions Cache "Clear" button).
  useEffect(() => {
    if (!dispatchArmed) return
    const timer = setTimeout(() => setDispatchArmed(false), 4000)
    return () => clearTimeout(timer)
  }, [dispatchArmed])

  useEffect(() => {
    if (!dispatchAllArmed) return
    const timer = setTimeout(() => setDispatchAllArmed(false), 4000)
    return () => clearTimeout(timer)
  }, [dispatchAllArmed])

  // Installs covering this owner, so a blocked automation can be attributed to a missing App permission.
  const ownerInstalls: InstallationMeta[] = [
    ...installs.filter((i) => i.account_login === owner.trim()),
    ...(orgInstallsQuery.data ?? []),
  ]
  const driftInstalls = ownerInstalls.filter(
    (i) => (i.blocked_features?.length ?? 0) > 0 || i.permissions_synced_at === null,
  )

  const isLoading = loadMutation.isPending
  const workflows = loadMutation.data?.workflows.workflows ?? []
  const runs = liveRuns ?? loadMutation.data?.runs.runs ?? []

  const durationChartData = runs
    .filter((r) => r.duration_ms != null)
    .slice(0, 10)
    .reverse()
    .map((r) => ({ name: r.head_branch || `#${r.id}`, seconds: runDurationSeconds(r) ?? 0 }))

  return (
    <>
      <PageHeader
        title="Automation"
        description="Trigger GitHub Actions workflows and review run history — dispatch is audit-logged and requires org admin."
        actions={
          <Link href="/automation/permissions" className="text-xs text-primary hover:underline">
            Check permissions
          </Link>
        }
      />

      {driftInstalls.length > 0 && (
        <div className="mb-4 flex flex-col gap-2">
          {driftInstalls.map((i) => (
            <PermissionDriftNotice key={i.id} install={i} canManage={i.account_type !== "Organization" || !writesBlocked} />
          ))}
        </div>
      )}

      <div className="grid gap-4 lg:grid-cols-3">
        <div className="card">
          <div className="px-4 py-3 border-b border-border">
            <span className="section-title">Repository</span>
          </div>
          <div className="p-4 flex flex-col gap-3">
            <div>
              <label htmlFor="automation-owner" className="text-xs font-medium text-foreground block mb-1.5">Organization / Owner</label>
              <Input
                id="automation-owner"
                placeholder="e.g. octocat"
                value={owner}
                onChange={(e) => setOwner(e.target.value)}
                autoComplete="off"
                data-1p-ignore
                data-lpignore="true"
              />
            </div>
            <div>
              <label htmlFor="repository" className="text-xs font-medium text-foreground block mb-1.5">Repository</label>
              <select
                id="repository"
                value={repo}
                onChange={(e) => handleRepoChange(e.target.value)}
                disabled={!owner.trim() || reposListQuery.isLoading}
                className="h-8 w-full min-w-0 rounded-md border border-input bg-transparent px-2.5 py-1 text-sm outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:pointer-events-none disabled:opacity-50 dark:bg-input/30"
              >
                <option value="" disabled>
                  {!owner.trim()
                    ? "Enter an owner first"
                    : reposListQuery.isLoading
                      ? "Loading repositories…"
                      : reposListQuery.isError
                        ? "Failed to load repositories"
                        : repoOptions.length === 0
                          ? "No repositories found"
                          : "Select a repository"}
                </option>
                {repoOptions.map((r) => (
                  <option key={r.name} value={r.name}>{r.name}</option>
                ))}
              </select>
            </div>
            {!hasInstallationForOwner && (
              <div>
                <div className="mb-1.5 flex items-center gap-1.5">
                  <label htmlFor="automation-token" className="text-xs font-medium text-foreground">GitHub Token</label>
                  <span id="automation-token-hint" className="text-[0.6875rem] text-muted-foreground font-normal">
                    optional if the GitHub App is connected for this org
                  </span>
                  {tokenSaved && (
                    <span className="inline-flex items-center gap-1 text-[0.6875rem] text-primary">
                      <Key className="size-3" />saved
                    </span>
                  )}
                </div>
                <Input
                  id="automation-token"
                  aria-describedby="automation-token-hint"
                  placeholder="ghp_... (leave blank to use the connected GitHub App)"
                  type="password"
                  value={token}
                  onChange={(e) => setToken(e.target.value)}
                  className="font-mono"
                  autoComplete="new-password"
                  data-1p-ignore
                  data-lpignore="true"
                />
              </div>
            )}
            {canSaveToken && !tokenSaved && token && owner && (
              <Button variant="outline" onClick={() => saveTokenMutation.mutate()} disabled={saveTokenMutation.isPending}>
                <Key className="size-3.5" />
                {saveTokenMutation.isPending ? "Saving…" : "Save token for this org"}
              </Button>
            )}
            {saveTokenMutation.isError && (
              <p className="text-xs text-destructive flex items-center gap-1.5">
                <Warning className="size-3 shrink-0" />
                {saveTokenMutation.error.message}
              </p>
            )}
            <Button onClick={() => loadMutation.mutate()} disabled={isLoading || !owner.trim() || !repo.trim()} className="mt-1">
              {isLoading ? <><CircleNotch className="size-3.5 animate-spin" />Loading…</> : "Load workflows"}
            </Button>
            {loadMutation.isError && (
              <p className="text-xs text-destructive flex items-center gap-1.5">
                <Warning className="size-3 shrink-0" />
                {loadMutation.error.message}
              </p>
            )}

            {selectedWorkflow && (
              <div className="mt-2 pt-3 border-t border-border flex flex-col gap-2.5">
                <p className="text-xs font-medium text-foreground">Dispatch &ldquo;{selectedWorkflow.name}&rdquo;</p>
                <div>
                  <label htmlFor="automation-ref" className="text-xs font-medium text-foreground block mb-1.5">Ref (branch/tag)</label>
                  <Input id="automation-ref" value={ref} onChange={(e) => handleRefChange(e.target.value)} />
                </div>
                {dispatchInputs.length > 0 && (
                  <div className="flex flex-col gap-2">
                    {dispatchInputs.map((field) => (
                      <div key={field.name}>
                        <label
                          htmlFor={`dispatch-input-${field.name}`}
                          className="text-xs font-medium text-foreground block mb-1"
                        >
                          {field.name}
                          {field.required && <span className="text-destructive"> *</span>}
                        </label>
                        {field.description && (
                          <p className="text-[0.6875rem] text-muted-foreground mb-1">{field.description}</p>
                        )}
                        {field.type === "choice" || field.type === "boolean" ? (
                          <select
                            id={`dispatch-input-${field.name}`}
                            className="w-full bg-card border border-border rounded-md px-2 py-1.5 text-xs"
                            value={inputValues[field.name] ?? ""}
                            onChange={(e) => {
                              const value = e.currentTarget.value
                              setInputValues((prev) => ({ ...prev, [field.name]: value }))
                            }}
                          >
                            <option value="">Select…</option>
                            {(field.type === "boolean" ? ["true", "false"] : field.options).map((option) => (
                              <option key={option} value={option}>{option}</option>
                            ))}
                          </select>
                        ) : (
                          <Input
                            id={`dispatch-input-${field.name}`}
                            value={inputValues[field.name] ?? ""}
                            onChange={(e) => {
                              const value = e.currentTarget.value
                              setInputValues((prev) => ({ ...prev, [field.name]: value }))
                            }}
                          />
                        )}
                      </div>
                    ))}
                  </div>
                )}
                {dispatchInputsQuery.data?.note && (
                  <p className="text-xs text-muted-foreground">{dispatchInputsQuery.data.note}</p>
                )}
                {dispatchInputsQuery.isLoading && (
                  <p className="text-xs text-muted-foreground">Loading the workflow&apos;s inputs…</p>
                )}
                {dispatchInputsQuery.isError && (
                  <p className="text-xs text-destructive flex items-center gap-1.5">
                    <Warning className="size-3 shrink-0" />
                    Inputs could not be loaded ({dispatchInputsQuery.error.message}); dispatch still works without them.
                    <button type="button" className="font-medium underline" onClick={() => dispatchInputsQuery.refetch()}>
                      Retry
                    </button>
                  </p>
                )}
                {missingInput && (
                  <p className="text-xs text-yellow-400/80">Fill the required inputs before dispatching.</p>
                )}
                <Button
                  onClick={() => {
                    if (dispatchArmed) {
                      setDispatchArmed(false)
                      dispatchMutation.mutate()
                    } else {
                      setDispatchArmed(true)
                    }
                  }}
                  disabled={
                    dispatchMutation.isPending || !ref.trim() || writesBlocked || missingInput || dispatchInputsQuery.isLoading
                  }
                >
                  <Play className="size-3.5" />
                  {dispatchArmed ? "Confirm dispatch" : "Dispatch workflow"}
                </Button>
                {memberOnly && <p className="text-xs text-muted-foreground">{ADMIN_ONLY_DISPATCH}</p>}
                {dispatchArmed && (
                  <p className="text-xs text-yellow-400/80 flex items-center gap-1.5">
                    <Warning className="size-3 shrink-0" />
                    Click again to trigger this workflow run on GitHub.
                  </p>
                )}
                {dispatchMutation.isError && (
                  <p className="text-xs text-destructive flex items-center gap-1.5">
                    <Warning className="size-3 shrink-0" />
                    {dispatchMutation.error.message}
                  </p>
                )}
                {dispatchMutation.isSuccess && (
                  <p className="text-xs text-green-400">Workflow dispatched — check run history shortly.</p>
                )}
              </div>
            )}
          </div>
        </div>

        {(loadMutation.data || isLoading) && (
          <div className="card lg:col-span-2">
            <>
              <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3">
                <span className="section-title">Workflows</span>
                <div className="flex items-center gap-2">
                  {workflows.length > 0 && <span className="stat-chip">{workflows.length} total</span>}
                  {workflows.length > 1 && !writesBlocked && (
                    <>
                      <Input
                        aria-label="Ref for bulk dispatch"
                        value={ref}
                        onChange={(e) => handleRefChange(e.target.value)}
                        className="h-6 w-24 text-[0.6875rem]"
                      />
                      <Button
                        variant="outline"
                        className="h-6 px-2 text-[0.6875rem]"
                        disabled={previewAllMutation.isPending || !ref.trim()}
                        onClick={() => previewAllMutation.mutate()}
                      >
                        {previewAllMutation.isPending ? "Checking…" : "Preview"}
                      </Button>
                      <Button
                        variant="outline"
                        className="h-6 px-2 text-[0.6875rem]"
                        disabled={dispatchAllMutation.isPending || !ref.trim()}
                        onClick={() => {
                          if (dispatchAllArmed) {
                            setDispatchAllArmed(false)
                            dispatchAllMutation.mutate()
                          } else {
                            setDispatchAllArmed(true)
                          }
                        }}
                      >
                        <Play className="size-3" />
                        {dispatchAllArmed ? "Confirm — dispatch all" : "Dispatch all"}
                      </Button>
                    </>
                  )}
                </div>
              </div>
              {dispatchAllArmed && (
                <p className="px-4 py-2 text-xs text-yellow-400/80 flex items-center gap-1.5 border-b border-border">
                  <Warning className="size-3 shrink-0" />
                  Click again to trigger a run on every active workflow ({workflows.length}) on {ref.trim()}.
                </p>
              )}
              {isLoading ? (
                <div className="p-4 flex flex-col gap-2">
                  {Array.from({ length: 3 }).map((_, i) => <Skeleton key={i} className="h-8 w-full" />)}
                </div>
              ) : workflows.length === 0 ? (
                <div className="px-4 py-8">
                  <p className="text-sm text-muted-foreground">No workflows found in this repository.</p>
                </div>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-xs">
                    <thead>
                      <tr className="border-b border-border">
                        <th className="text-left text-muted-foreground font-medium px-4 py-2">Workflow</th>
                        <th className="text-left text-muted-foreground font-medium px-4 py-2">State</th>
                        <th className="text-left text-muted-foreground font-medium px-4 py-2">Last run</th>
                        <th className="px-4 py-2" />
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-border">
                      {workflows.map((w) => (
                        <tr key={w.id} className="hover:bg-muted/40 transition-colors">
                          <td className="px-4 py-2.5 font-mono text-foreground/90">{w.name}</td>
                          <td className="px-4 py-2.5 text-muted-foreground">{w.state}</td>
                          <td className="px-4 py-2.5">
                            {w.last_run_status ? (
                              <span className="inline-flex items-center gap-1.5">
                                <StatusIcon status={w.last_run_status} conclusion={w.last_run_conclusion} />
                                <span className="text-muted-foreground">
                                  {w.last_run_at ? <Time iso={w.last_run_at} /> : w.last_run_status}
                                </span>
                              </span>
                            ) : (
                              <span className="text-muted-foreground">—</span>
                            )}
                          </td>
                          <td className="px-4 py-2.5 text-right">
                            <Button
                              variant="outline"
                              className="h-6 px-2 text-[0.6875rem]"
                              onClick={() => { setSelectedWorkflow(w); setDispatchArmed(false); dispatchMutation.reset(); dispatchAllMutation.reset() }}
                            >
                              <Play className="size-3" />
                              Dispatch
                            </Button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}

              {previewAllMutation.isError && (
                <p role="alert" className="px-4 py-3 text-xs text-destructive flex items-center gap-1.5 border-t border-border">
                  <Warning className="size-3 shrink-0" />
                  {previewAllMutation.error.message}
                </p>
              )}
              {previewAllMutation.data && (
                <div className="px-4 py-3 border-t border-border flex flex-col gap-1.5 text-xs">
                  <p>
                    <span className="text-green-400">{previewAllMutation.data.would_dispatch_count} would run</span>
                    <span className="text-muted-foreground"> · {previewAllMutation.data.skipped_count} skipped</span>
                    <span className={previewAllMutation.data.failed_count > 0 ? "text-destructive" : "text-muted-foreground"}>
                      {" · "}{previewAllMutation.data.failed_count} could not be checked
                    </span>
                    <span className="text-muted-foreground"> (nothing was dispatched)</span>
                  </p>
                  <ul className="list-disc pl-6 text-muted-foreground">
                    {previewAllMutation.data.results.map((r) => (
                      <li key={r.workflow_id}>
                        {r.name}: {r.status === "would_dispatch" ? "would run" : r.message}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {dispatchAllMutation.isError && (
                <p className="px-4 py-3 text-xs text-destructive flex items-center gap-1.5 border-t border-border">
                  <Warning className="size-3 shrink-0" />
                  {dispatchAllMutation.error.message}
                </p>
              )}
              {dispatchAllMutation.data && (
                <div className="px-4 py-3 border-t border-border flex flex-col gap-1.5 text-xs">
                  <p>
                    <span className="text-green-400">{dispatchAllMutation.data.dispatched_count} dispatched</span>
                    <span className="text-muted-foreground"> · {dispatchAllMutation.data.skipped_count} skipped</span>
                    <span className={dispatchAllMutation.data.failed_count > 0 ? "text-destructive" : "text-muted-foreground"}>
                      {" · "}{dispatchAllMutation.data.failed_count} failed
                    </span>
                  </p>
                  {(dispatchAllMutation.data.failed_count > 0 || dispatchAllMutation.data.skipped_count > 0) && (
                    <ul className="text-muted-foreground list-disc pl-6">
                      {dispatchAllMutation.data.results
                        .filter((r) => r.status === "failed" || r.status === "skipped")
                        .map((r) => (
                          <li key={r.workflow_id} className={r.status === "failed" ? "text-destructive" : undefined}>
                            {r.name}: {r.message}
                          </li>
                        ))}
                    </ul>
                  )}
                </div>
              )}

              {durationChartData.length > 0 && (
                <div className="p-4 border-t border-border">
                  <p className="section-label mb-3">Run duration (seconds, recent runs)</p>
                  <BarGroupChart
                    data={durationChartData}
                    bars={[{ key: "seconds", color: CHART_COLORS.primary }]}
                    height={180}
                  />
                </div>
              )}

              {(loadMutation.isSuccess || runs.length > 0 || followUntil !== null) && (
                <div className="border-t border-border overflow-x-auto">
                  <div className="px-4 py-3 border-b border-border flex items-center justify-between gap-3">
                    <span className="section-title">Run history</span>
                    <span className="flex items-center gap-3">
                      {followUntil !== null && (
                        <span className="text-xs text-muted-foreground" role="status">Watching for the new run…</span>
                      )}
                      <Button size="sm" variant="outline" onClick={() => refreshRuns.mutate()} disabled={refreshRuns.isPending}>
                        {refreshRuns.isPending ? "Refreshing…" : "Refresh"}
                      </Button>
                    </span>
                  </div>
                  {refreshRuns.isError && (
                    <p className="px-4 py-2 text-xs text-destructive flex items-center gap-1.5" role="alert">
                      <Warning className="size-3 shrink-0" />
                      {refreshRuns.error.message}
                    </p>
                  )}
                  {runs.length === 0 && <p className="px-4 py-3 text-xs text-muted-foreground">No runs yet.</p>}
                  <table className="w-full text-xs">
                    <thead>
                      <tr className="border-b border-border">
                        <th className="text-left text-muted-foreground font-medium px-4 py-2">Run</th>
                        <th className="text-left text-muted-foreground font-medium px-4 py-2">Branch</th>
                        <th className="text-left text-muted-foreground font-medium px-4 py-2">Status</th>
                        <th className="text-right text-muted-foreground font-medium px-4 py-2">Created</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-border">
                      {runs.map((r) => (
                        <tr key={r.id} className="hover:bg-muted/40 transition-colors">
                          <td className="px-4 py-2.5 font-mono text-foreground/80">
                            {r.html_url && /^https?:\/\//.test(r.html_url) ? (
                              <a href={r.html_url} target="_blank" rel="noreferrer" className="hover:text-primary hover:underline">
                                {r.name ?? `#${r.id}`}
                              </a>
                            ) : (
                              (r.name ?? `#${r.id}`)
                            )}
                          </td>
                          <td className="px-4 py-2.5 text-muted-foreground">{r.head_branch}</td>
                          <td className="px-4 py-2.5">
                            <span className="inline-flex items-center gap-1.5">
                              <StatusIcon status={r.status} conclusion={r.conclusion} />
                              <span className="text-muted-foreground">{r.conclusion ?? r.status}</span>
                            </span>
                          </td>
                          <td className="px-4 py-2.5 text-right text-muted-foreground whitespace-nowrap">
                            <Time iso={r.created_at} />
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </>
          </div>
        )}
      </div>

      {/* key each card by its target identity so switching owner/repo remounts it with
          fresh selection / preview / mutation state instead of showing the old target's. */}
      <div className="mt-4">
        {roleUnresolved ? (
          <div className="card px-4 py-4">
            <span className="section-title">Bulk branch protection</span>
            <RoleLookupStatus query={membershipsQuery} />
          </div>
        ) : memberOnly ? (
          <div className="card px-4 py-4">
            <span className="section-title">Bulk branch protection</span>
            <p className="text-xs text-muted-foreground mt-1">
              Bulk branch protection requires an organization admin, and you only have member access to {owner.trim()}.
            </p>
          </div>
        ) : (
          <BranchProtectionCard key={owner.trim()} org={owner.trim()} token={token} repos={repoOptions} initialSelected={preselected} />
        )}
      </div>

      <div className="mt-4">
        <WorkflowLintCard key={`${owner.trim()}|${repo.trim()}`} owner={owner} repo={repo} token={token} canOpenFixPr={!writesBlocked} />
      </div>

      <div className="mt-4">
        {roleUnresolved ? (
          // Hold the card until the role is known: mounting it first would fire the admin-only
          // read for a plain member and flash a 403 before the note replaces it.
          <div className="card px-4 py-4">
            <span className="section-title">Dependabot auto-triage</span>
            <RoleLookupStatus query={membershipsQuery} />
          </div>
        ) : owner.trim().length > 0 && triageRole !== undefined && triageRole !== "admin" ? (
          <div className="card px-4 py-4">
            <span className="section-title">Dependabot auto-triage</span>
            <p className="text-xs text-muted-foreground mt-1">
              {triageRole === "member"
                ? `Dependabot auto-triage is available to organization admins. You're a member of ${owner.trim()}, not an admin.`
                : `Dependabot auto-triage needs an organization connected to Clevis where you're an admin, and ${owner.trim()} isn't one.`}
            </p>
          </div>
        ) : (
          <DependabotTriageCard
            key={`${owner.trim()}|${owner.trim()}|${repo.trim()}`}
            org={owner.trim()}
            owner={owner.trim()}
            repo={repo.trim()}
            token={token}
          />
        )}
      </div>
    </>
  )
}
