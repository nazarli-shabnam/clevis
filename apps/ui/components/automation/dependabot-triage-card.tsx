"use client"

import { useEffect, useRef, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { CircleNotch } from "@phosphor-icons/react"
import { Button } from "@/components/ui/button"
import { ConfirmDialog } from "@/components/ui/confirm-dialog"
import { SectionError } from "@/components/section-error"
import { api } from "@/lib/api/client"
import type { DependabotTriageResponse } from "@/lib/api/types"

// Dependabot auto-triage: highest-risk automation. Per-repo opt-in; only approve_and_merge
// merges, "Run for real" asks for confirmation in a dialog that names the repo and the mode, and only green patch-level dependabot[bot] bumps with
// no pending human review are acted on.

type Mode = "approve_only" | "approve_and_merge"

interface Props {
  org: string
  owner: string
  repo: string
  token: string
}

type DependabotTriageSetting = Awaited<ReturnType<typeof api.dependabotTriage.getRepo>>

interface FormValues {
  enabled: boolean
  mode: Mode
  mergeMethod: string
  blocked: string
  allowDevMinor: boolean
}

const toForm = (s: DependabotTriageSetting): FormValues => ({
  enabled: s.enabled,
  mode: s.mode,
  mergeMethod: s.merge_method || "squash",
  blocked: (s.blocked_packages ?? []).join(", "),
  allowDevMinor: s.allow_dev_minor ?? false,
})

const sameForm = (a: FormValues, b: FormValues) =>
  a.enabled === b.enabled &&
  a.mode === b.mode &&
  a.mergeMethod === b.mergeMethod &&
  a.blocked === b.blocked &&
  a.allowDevMinor === b.allowDevMinor

export function DependabotTriageCard({ org, owner, repo, token }: Props) {
  const [enabled, setEnabled] = useState(false)
  const [mode, setMode] = useState<Mode>("approve_only")
  const [mergeMethod, setMergeMethod] = useState("squash")
  const [blocked, setBlocked] = useState("")
  const [allowDevMinor, setAllowDevMinor] = useState(false)
  const [confirmRun, setConfirmRun] = useState(false)

  const ready = org.trim().length > 0 && owner.trim().length > 0 && repo.trim().length > 0
  const queryClient = useQueryClient()
  const settingKey = ["dependabotTriage.setting", org.trim(), owner.trim(), repo.trim()]

  // Hydrate the form from the persisted setting so opening the page can't silently
  // downgrade a repo that's already enabled.
  const current = useQuery({
    queryKey: settingKey,
    queryFn: () => api.dependabotTriage.getRepo(org.trim(), owner.trim(), repo.trim()),
    enabled: ready,
    retry: false,
  })
  useEffect(() => {
    setConfirmRun(false)
  }, [enabled, mode, mergeMethod, blocked, allowDevMinor, repo])

  // Lower-cased and sorted, as the API stores it, so an unchanged list does not read as an edit.
  const blockedList = [...new Set(blocked.toLowerCase().split(/[\s,]+/).filter(Boolean))].sort()

  // The API's limits (SettingRequest), checked here so a bad entry is named before saving.
  const badPattern = blockedList.find((p) => !/^[@a-z0-9._/:*?-]{1,214}$/.test(p))
  const blockedError =
    badPattern !== undefined
      ? `Not a package name or pattern: ${badPattern.slice(0, 60)}`
      : blockedList.length > 100
        ? "At most 100 blocked packages."
        : null

  // The first setting that loads for a repo fills the form. A later one (a refetch, or a change made on the
  // org settings page) fills it again only while the user has not edited it since it was
  // last filled or saved.
  const hydrated = useRef<{ repo: string; setting: DependabotTriageSetting; form: FormValues } | null>(null)
  const repoKey = `${org.trim()}/${owner.trim()}/${repo.trim()}`
  const form: FormValues = { enabled, mode, mergeMethod, blocked, allowDevMinor }

  const save = useMutation({
    mutationFn: (_submitted: { from: typeof hydrated.current; form: FormValues }) =>
      api.dependabotTriage.setRepo(org.trim(), owner.trim(), repo.trim(), {
        enabled,
        mode,
        merge_method: mergeMethod,
        blocked_packages: blockedList,
        allow_dev_minor: allowDevMinor,
      }),
    // The org settings page's schedule card counts the repos triage is enabled on.
    onSuccess: (_data, submitted) => {
      // Edits are now measured from what was saved, so one made while the save was running is kept. Not
      // when the form was filled anew since then, for another repo.
      if (submitted.from && hydrated.current === submitted.from) hydrated.current.form = submitted.form
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: settingKey }),
        queryClient.invalidateQueries({ queryKey: ["automation-schedules", org.trim()] }),
      ])
    },
  })

  // The saved setting could not be read and nothing has ever loaded (403 for a non-admin, 404 for an
  // org Clevis doesn't know, a network error). The form below would show invented defaults
  // (disabled / approve_only) as if they were the real setting, and Save would write them over it.
  const loadFailed = ready && current.isError && !current.data
  const loading = ready && current.isPending
  // The cached setting may be out of date while it is read again, and stays so when that fails. Save would
  // write it back over a change made elsewhere, so it waits for a fresh read.
  const refreshFailed = ready && current.isError && !!current.data
  const upToDate = current.isSuccess && current.fetchStatus === "idle"

  // A real run uses the *saved* setting server-side, so the run button reflects the saved
  // setting and is blocked while the form has unsaved changes.
  const saved = current.data
  const savePending = save.isPending
  const dirty =
    !!saved &&
    (enabled !== saved.enabled ||
      mode !== saved.mode ||
      (mode === "approve_and_merge" && mergeMethod !== (saved.merge_method || "squash")) ||
      allowDevMinor !== (saved.allow_dev_minor ?? false) ||
      blockedList.join() !== (saved.blocked_packages ?? []).join())

  useEffect(() => {
    if (!saved) return
    const last = hydrated.current?.repo === repoKey ? hydrated.current : null
    if (last?.setting === saved) return
    // While a save runs, the form keeps its values and its baseline. The read that follows the save brings the
    // newest setting, and a failed save lets this run again.
    if (last && savePending) return
    const form: FormValues = { enabled, mode, mergeMethod, blocked, allowDevMinor }
    const edited = !!last && !sameForm(form, last.form)
    if (edited && dirty) return
    const next = edited ? form : toForm(saved)
    hydrated.current = { repo: repoKey, setting: saved, form: next }
    setEnabled(next.enabled)
    setMode(next.mode)
    setMergeMethod(next.mergeMethod)
    setBlocked(next.blocked)
    setAllowDevMinor(next.allowDevMinor)
  }, [saved, repoKey, savePending, dirty, enabled, mode, mergeMethod, blocked, allowDevMinor])

  const run = useMutation({
    mutationFn: (dryRun: boolean) =>
      api.dependabotTriage.run(org.trim(), { repos: [`${owner.trim()}/${repo.trim()}`], dry_run: dryRun }, token),
  })

  const merges = saved?.mode === "approve_and_merge"
  const saveErr = save.error instanceof Error ? save.error.message : null
  const runErr = run.error instanceof Error ? run.error.message : null
  const decisions = (run.data as DependabotTriageResponse | undefined)?.decisions ?? []

  return (
    <div className="card">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-title">Dependabot auto-triage</span>
        <p className="text-xs text-muted-foreground mt-1">
          Off by default per repo. Only patch-level <code>dependabot[bot]</code> bumps (plus minor
          development-dependency bumps if you allow them) with every
          check green and no pending human review are acted on. <strong>approve_and_merge</strong> is
          the only mode that merges. Needs the App&rsquo;s Pull requests (+ Contents, to merge) write.
        </p>
      </div>

      {loadFailed ? (
        <SectionError
          message={`Couldn't load the saved setting: ${
            current.error instanceof Error ? current.error.message : "request failed"
          }`}
          onRetry={() => current.refetch()}
          retrying={current.isFetching}
        />
      ) : loading ? (
        <div className="px-4 py-6 flex items-center gap-2 text-sm text-muted-foreground">
          <CircleNotch className="size-3.5 animate-spin" /> Loading the saved setting…
        </div>
      ) : (
      <div className="p-4 flex flex-col gap-4">
        {refreshFailed && (
          <SectionError
            message={`Couldn't refresh the saved setting, so saving is off: ${
              current.error instanceof Error ? current.error.message : "request failed"
            }`}
            onRetry={() => current.refetch()}
            retrying={current.isFetching}
          />
        )}
        <div className="flex flex-wrap items-center gap-4 text-xs">
          <label className="flex items-center gap-1.5">
            <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
            Enabled for {repo || "this repo"}
          </label>
          <label className="flex items-center gap-1.5">
            Mode
            <select
              value={mode}
              onChange={(e) => setMode(e.target.value as Mode)}
              className="h-7 rounded-md border border-input bg-transparent px-2 text-xs"
            >
              <option value="approve_only">approve_only</option>
              <option value="approve_and_merge">approve_and_merge</option>
            </select>
          </label>
          {mode === "approve_and_merge" && (
            <label className="flex items-center gap-1.5">
              Merge
              <select
                value={mergeMethod}
                onChange={(e) => setMergeMethod(e.target.value)}
                className="h-7 rounded-md border border-input bg-transparent px-2 text-xs"
              >
                <option value="squash">squash</option>
                <option value="merge">merge</option>
                <option value="rebase">rebase</option>
              </select>
            </label>
          )}
          <Button size="sm" variant="outline" disabled={!ready || !upToDate || save.isPending || !!blockedError} onClick={() => save.mutate({ from: hydrated.current, form })}>
            {save.isPending ? "Saving…" : "Save settings"}
          </Button>
        </div>

        <div className="flex flex-col gap-2 text-xs">
          <label className="flex flex-col gap-1">
            Blocked packages (names or patterns, comma-separated)
            <input
              value={blocked}
              onChange={(e) => setBlocked(e.target.value)}
              placeholder="react, @types/*"
              aria-invalid={!!blockedError}
              className="h-7 max-w-md rounded-md border border-input bg-transparent px-2 text-xs"
            />
          </label>
          {blockedError && <p role="alert" className="text-xs text-red-500">{blockedError}</p>}
          <label className="flex items-center gap-1.5">
            <input type="checkbox" checked={allowDevMinor} onChange={(e) => setAllowDevMinor(e.target.checked)} />
            Also allow minor bumps of development dependencies
          </label>
        </div>

        {save.isSuccess && <p className="text-xs text-muted-foreground">Settings saved.</p>}
        {saveErr && <p role="alert" className="text-xs text-red-500">{saveErr}</p>}

        <div className="flex items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            disabled={!ready || run.isPending}
            onClick={() => run.mutate(true)}
          >
            {run.isPending ? "Running…" : "Dry run"}
          </Button>
          <Button
            size="sm"
            disabled={!ready || run.isPending || !saved?.enabled || dirty}
            onClick={() => setConfirmRun(true)}
          >
            {dirty
              ? "Save settings first"
              : saved?.mode === "approve_and_merge"
                ? "Approve & merge eligible PRs"
                : "Approve eligible PRs"}
          </Button>
        </div>

        <ConfirmDialog
          open={confirmRun}
          onOpenChange={setConfirmRun}
          variant="default"
          title={`${merges ? "Approve and merge" : "Approve"} eligible Dependabot PRs in ${owner.trim()}/${repo.trim()}?`}
          description={`Open ${saved?.allow_dev_minor ? "patch-level (and minor development-dependency)" : "patch-level"} dependabot[bot] PRs with every check green and no pending human review will be approved${
            merges ? ` and merged (${saved?.merge_method || "squash"})` : ""
          }. This writes to GitHub; a dry run shows which PRs qualify first.`}
          confirmLabel={merges ? "Approve & merge" : "Approve"}
          pending={run.isPending}
          onConfirm={() => run.mutate(false, { onSettled: () => setConfirmRun(false) })}
        />

        {runErr && <p role="alert" className="text-xs text-red-500">{runErr}</p>}

        {run.data && !runErr && (
          <div className="overflow-x-auto border border-border rounded-md">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-border">
                  <th className="text-left text-muted-foreground font-medium px-3 py-2">PR</th>
                  <th className="text-left text-muted-foreground font-medium px-3 py-2">Decision</th>
                  <th className="text-left text-muted-foreground font-medium px-3 py-2">Reason</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {decisions.length === 0 ? (
                  <tr>
                    <td colSpan={3} className="px-3 py-2 text-muted-foreground">
                      No open pull requests to triage.
                    </td>
                  </tr>
                ) : (
                  decisions.map((d, i) => (
                    <tr key={i}>
                      <td className="px-3 py-2 text-foreground/90">{d.number ? `#${d.number}` : d.repo}</td>
                      <td className="px-3 py-2 text-muted-foreground">{d.action}</td>
                      <td className="px-3 py-2 text-muted-foreground">{d.reason || "—"}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        )}
      </div>
      )}
    </div>
  )
}
