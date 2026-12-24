"use client"

import { useEffect, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Button } from "@/components/ui/button"
import { ConfirmDialog } from "@/components/ui/confirm-dialog"
import { Input } from "@/components/ui/input"
import { api } from "@/lib/api/client"
import type {
  BranchProtectionBulkResponse,
  BranchProtectionPreset,
  RepoSummary,
} from "@/lib/api/types"

// Bulk branch-protection apply. Org-admin only; needs `Administration: write`. Apply is
// always preceded by a dry-run diff and asks for confirmation in a dialog that names the repos.

interface Props {
  org: string
  token: string
  repos: RepoSummary[]
  /** Repo names to start selected (e.g. handed over from the Repositories page). */
  initialSelected?: readonly string[]
}

/** "a, b, c and 4 more" so a dialog names the targets without growing with a large selection. */
function repoSummary(names: string[]): string {
  const shown = names.slice(0, 5).join(", ")
  return names.length > 5 ? `${shown} and ${names.length - 5} more` : shown
}

export function BranchProtectionCard({ org, token, repos, initialSelected = [] }: Props) {
  const [selected, setSelected] = useState<Set<string>>(new Set(initialSelected))
  const [reviewCount, setReviewCount] = useState(1)
  const [enforceAdmins, setEnforceAdmins] = useState(false)
  const [blockForcePush, setBlockForcePush] = useState(true)
  const [blockDeletion, setBlockDeletion] = useState(true)
  const [savePreset, setSavePreset] = useState(false)
  const queryClient = useQueryClient()

  // Start from the preset last saved for this org, once per org.
  const saved = useQuery({
    queryKey: ["branchProtection.savedPreset", org.trim()],
    queryFn: () => api.branchProtection.savedPreset(org.trim()),
    enabled: org.trim().length > 0,
    retry: false,
  })
  const [hydratedOrg, setHydratedOrg] = useState<string | null>(null)
  useEffect(() => {
    const p = saved.data?.preset
    if (!p || hydratedOrg === org.trim()) return
    setHydratedOrg(org.trim())
    if (typeof p.required_approving_review_count === "number") setReviewCount(p.required_approving_review_count)
    if (typeof p.enforce_admins === "boolean") setEnforceAdmins(p.enforce_admins)
    if (typeof p.allow_force_pushes === "boolean") setBlockForcePush(!p.allow_force_pushes)
    if (typeof p.allow_deletions === "boolean") setBlockDeletion(!p.allow_deletions)
  }, [saved.data, org, hydratedOrg])
  const [confirmApply, setConfirmApply] = useState(false)

  // Selected repos that no longer exist in the list (owner switched) shouldn't linger.
  useEffect(() => {
    // The list loads after mount; pruning against it while empty would drop an initial selection.
    if (repos.length === 0) return
    const names = new Set(repos.map((r) => r.name))
    setSelected((prev) => new Set([...prev].filter((n) => names.has(n))))
  }, [repos])

  const preset = (): BranchProtectionPreset => ({
    required_pull_request_reviews: { required_approving_review_count: reviewCount },
    enforce_admins: enforceAdmins,
    allow_force_pushes: !blockForcePush,
    allow_deletions: !blockDeletion,
    required_status_checks: null,
    restrictions: null,
  })

  const repoList = () => [...selected]

  const preview = useMutation({
    mutationFn: () =>
      api.branchProtection.bulk(org, { repos: repoList(), preset: preset(), dry_run: true, token }),
  })

  // The selection+knobs the current preview was run for. Cleared after a successful apply so the same
  // preview can't authorise a second bulk write (double click, second visit): re-preview first.
  const [previewedSig, setPreviewedSig] = useState<string | null>(null)

  const apply = useMutation({
    mutationFn: () =>
      api.branchProtection.bulk(org, {
        repos: repoList(),
        preset: preset(),
        dry_run: false,
        save_preset: savePreset,
        token,
      }),
    // The saved preset changed on the server; a stale cached copy would re-hydrate the form with old values
    // the next time the card mounts.
    onSuccess: () => {
      setPreviewedSig(null)
      if (savePreset) queryClient.invalidateQueries({ queryKey: ["branchProtection.savedPreset", org.trim()] })
    },
  })

  // Apply is blocked until selection/knobs match the preview, so a bulk rewrite can't hit
  // repos the admin never saw a diff for.
  const previewSig = `${org.trim()}|` + [...selected].sort().join(",") + `|${reviewCount}|${enforceAdmins}|${blockForcePush}|${blockDeletion}`
  const previewStale = !preview.isSuccess || previewedSig !== previewSig

  const errText = (e: unknown) => (e instanceof Error ? e.message : null)
  let message: string | null = errText(apply.error) ?? errText(preview.error)
  if (!message && apply.data) {
    const results = (apply.data as BranchProtectionBulkResponse).results ?? []
    const applied = results.filter((r) => r.applied).length
    const unchanged = results.filter((r) => r.unchanged).length
    const failed = results.filter((r) => !r.applied && !r.unchanged)
    const kept = unchanged > 0 ? ` ${unchanged} already matched.` : ""
    message =
      failed.length === 0
        ? `Applied branch protection to ${applied} repositor${applied === 1 ? "y" : "ies"}.${kept}`
        : `Applied to ${applied}; ${failed.length} failed: ${failed.map((r) => (r.error ? `${r.repo} (${r.error})` : r.repo)).join("; ")}.${kept}`
  }

  const diffs = apply.data ? [] : preview.data?.diffs ?? []
  const changing = diffs.filter((d) => d.would_change && !d.error)
  const canSubmit = selected.size > 0 && org.trim().length > 0 && !preview.isPending && !apply.isPending

  return (
    <div className="card">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-title">Branch protection</span>
        <p className="text-xs text-muted-foreground mt-1">
          Apply a protection preset to each selected repo&rsquo;s default branch. Preview the diff
          first. Needs the GitHub App&rsquo;s <code>Administration: write</code> permission.
        </p>
      </div>

      <div className="p-4 flex flex-col gap-4">
        {repos.length === 0 ? (
          <p className="text-sm text-muted-foreground">Enter an organization above to list its repositories.</p>
        ) : (
          <>
            <fieldset className="flex flex-col gap-1.5 max-h-48 overflow-y-auto border border-border rounded-md p-2">
              <legend className="sr-only">Repositories</legend>
              {repos.map((r) => (
                <label key={r.name} className="flex items-center gap-2 text-xs">
                  <input
                    type="checkbox"
                    checked={selected.has(r.name)}
                    onChange={(e) => {
                      setSelected((prev) => {
                        const next = new Set(prev)
                        if (e.target.checked) next.add(r.name)
                        else next.delete(r.name)
                        return next
                      })
                    }}
                  />
                  {r.name}
                </label>
              ))}
            </fieldset>

            <div className="flex flex-wrap items-center gap-4 text-xs">
              <label className="flex items-center gap-1.5">
                Required approvals
                <Input
                  type="number"
                  min={0}
                  max={6}
                  value={reviewCount}
                  onChange={(e) => setReviewCount(Math.max(0, Math.min(6, Number(e.target.value) || 0)))}
                  className="h-7 w-16"
                />
                <span className="text-muted-foreground">0 = no new pull-request requirement</span>
              </label>
              <label className="flex items-center gap-1.5">
                <input type="checkbox" checked={blockForcePush} onChange={(e) => setBlockForcePush(e.target.checked)} />
                Block force-pushes
              </label>
              <label className="flex items-center gap-1.5">
                <input type="checkbox" checked={blockDeletion} onChange={(e) => setBlockDeletion(e.target.checked)} />
                Block deletion
              </label>
              <label className="flex items-center gap-1.5">
                <input type="checkbox" checked={enforceAdmins} onChange={(e) => setEnforceAdmins(e.target.checked)} />
                Enforce on admins
              </label>
              <label className="flex items-center gap-1.5">
                <input type="checkbox" checked={savePreset} onChange={(e) => setSavePreset(e.target.checked)} />
                Save preset per repo
              </label>
            </div>

            <div className="flex items-center gap-2">
              <Button
                size="sm"
                variant="outline"
                disabled={!canSubmit}
                onClick={() => {
                  apply.reset()
                  setConfirmApply(false) // a new diff must be inspected before Apply opens the dialog again
                  setPreviewedSig(previewSig)
                  preview.mutate()
                }}
              >
                {preview.isPending ? "Previewing…" : `Preview changes (${selected.size})`}
              </Button>
              <Button
                size="sm"
                disabled={!canSubmit || previewStale}
                onClick={() => setConfirmApply(true)}
              >
                {apply.isPending ? "Applying…" : `Apply to ${selected.size} repo${selected.size === 1 ? "" : "s"}`}
              </Button>
            </div>

            <ConfirmDialog
              open={confirmApply && canSubmit && !previewStale}
              onOpenChange={setConfirmApply}
              variant="default"
              title={`Apply branch protection to ${selected.size} repo${selected.size === 1 ? "" : "s"}?`}
              description={`Rewrites the default-branch protection of ${repoSummary([...selected])}: ${
                reviewCount === 0
                  ? "0 required approvals (no new pull-request requirement)"
                  : `${reviewCount} required approval${reviewCount === 1 ? "" : "s"}`
              }, force-pushes ${blockForcePush ? "blocked" : "allowed"}, deletion ${blockDeletion ? "blocked" : "allowed"}, ${
                enforceAdmins ? "enforced on admins" : "not enforced on admins"
              }. This writes to GitHub.`}
              confirmLabel="Apply protection"
              pending={apply.isPending}
              onConfirm={() => {
                if (!canSubmit || previewStale) return setConfirmApply(false) // the preset hydrated after the preview
                apply.mutate(undefined, { onSettled: () => setConfirmApply(false) })
              }}
            />

            {message && <p role={apply.isError || preview.isError ? "alert" : "status"} className="text-xs text-muted-foreground">{message}</p>}

            {diffs.length > 0 && (
              <div className="overflow-x-auto border border-border rounded-md">
                <table className="w-full text-xs">
                  <thead>
                    <tr className="border-b border-border">
                      <th className="text-left text-muted-foreground font-medium px-3 py-2">Repo</th>
                      <th className="text-left text-muted-foreground font-medium px-3 py-2">Branch</th>
                      <th className="text-left text-muted-foreground font-medium px-3 py-2">Change</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border">
                    {diffs.map((d) => (
                      <tr key={d.repo}>
                        <td className="px-3 py-2 text-foreground/90">{d.repo}</td>
                        <td className="px-3 py-2 text-muted-foreground">{d.branch || "—"}</td>
                        <td className="px-3 py-2 text-muted-foreground">
                          {d.error
                            ? `Error: ${d.error}`
                            : d.would_change
                              ? Object.keys(d.changes).join(", ")
                              : "No change"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {preview.isSuccess && !apply.data && (
              <p className="text-xs text-muted-foreground">
                {diffs.some((d) => d.error)
                  ? `Preview incomplete: ${diffs.filter((d) => d.error).length} of ${diffs.length} selected repos could not be checked${changing.length ? `; ${changing.length} would change` : ""}.`
                  : changing.length === 0
                    ? "Every selected repo already matches this preset."
                    : `${changing.length} of ${diffs.length} selected repos would change.`}
              </p>
            )}
          </>
        )}
      </div>
    </div>
  )
}
