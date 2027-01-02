"use client"

import { useEffect, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { CircleNotch } from "@phosphor-icons/react"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { SectionError } from "@/components/section-error"
import { api } from "@/lib/api/client"
import { githubWebUrl } from "@/lib/github-web"
import { isHttpUrl } from "@/lib/safe-url"
import type { GithubAppManifest, GithubAppStatus, GithubInstallationHealth } from "@/lib/api/types"

/** Hands the manifest to GitHub the way its manifest flow requires: the browser itself POSTs a form whose
 * `manifest` field is the JSON, so the admin only has to click Create on github.com. */
export function submitManifestToGithub(m: GithubAppManifest) {
  if (!isHttpUrl(m.post_url)) throw new Error("The server returned an invalid GitHub address.")
  const form = document.createElement("form")
  form.method = "post"
  form.action = m.post_url
  const field = document.createElement("input")
  field.type = "hidden"
  field.name = "manifest"
  field.value = JSON.stringify(m.manifest)
  form.appendChild(field)
  document.body.appendChild(form)
  form.submit()
}

const SOURCE_TEXT: Record<GithubAppStatus["source"], string> = {
  env: "Configured through environment variables (GITHUB_APP_*). They take precedence over an App created here.",
  database: "Created from Settings; its credentials are stored encrypted.",
  none: "No GitHub App is set up yet.",
}

const INSTALLATION_STATE: Record<GithubInstallationHealth["state"], string> = {
  ok: "Connected",
  suspended: "Suspended by GitHub: Clevis cannot mint tokens for it until it is unsuspended",
  not_connected: "Installed on GitHub but not connected in Clevis: an org admin connects it from Settings",
  gone_on_github: "Stored in Clevis but no longer on GitHub (a missed uninstall): reconnect or remove it",
}

/** The App's installations on GitHub next to Clevis's own records, so an operator can see why an org fell back
 * to a pasted token or stopped getting installation tokens. Loaded only once an App is configured. */
function InstallationHealth() {
  const q = useQuery<GithubInstallationHealth[]>({
    queryKey: ["github-app-installations"],
    queryFn: () => api.githubApp.installations(),
    retry: false,
  })
  if (q.isLoading) return <p className="text-muted-foreground">Checking installations…</p>
  if (q.isError)
    return <SectionError message={q.error.message} onRetry={() => q.refetch()} retrying={q.isFetching} />
  const rows = q.data ?? []
  if (rows.length === 0) return <p className="text-muted-foreground">The App has no installations yet.</p>
  return (
    <div className="flex flex-col gap-1.5">
      <span className="section-label">Installations</span>
      <ul className="divide-y divide-border border border-border">
        {rows.map((r) => (
          <li key={r.installation_id} className="px-3 py-2">
            <p className={r.state === "ok" ? "font-medium" : "font-medium text-warning"}>{r.account_login || `#${r.installation_id}`}</p>
            <p className="text-muted-foreground">{INSTALLATION_STATE[r.state]}</p>
          </li>
        ))}
      </ul>
    </div>
  )
}

/** Workspace-admin card: create the GitHub App from Clevis (GitHub's manifest flow), or see exactly which
 * permissions and events to set on an App registered by hand. */
export function GithubAppSetupCard() {
  const status = useQuery<GithubAppStatus>({ queryKey: ["github-app-status"], queryFn: () => api.githubApp.status(), retry: false })
  // A failed App check may mean GitHub rejected it: ask again whether to still offer the install link.
  const queryClient = useQueryClient()
  const checkError = status.data?.app_check_error
  useEffect(() => {
    if (checkError) void queryClient.invalidateQueries({ queryKey: ["github-app-slug"] })
  }, [checkError, queryClient])
  const [organization, setOrganization] = useState("")
  const [readOnly, setReadOnly] = useState(false)
  const [confirmReplace, setConfirmReplace] = useState(false)

  const start = useMutation({
    // Submitted inside mutationFn so a refused post_url surfaces as the mutation's error.
    mutationFn: async () => {
      const m = await api.githubApp.manifest({
        ui_origin: window.location.origin,
        organization: organization.trim() || undefined,
        read_only: readOnly,
        replace: status.data?.source === "database" && confirmReplace,
      })
      submitManifestToGithub(m)
      return m
    },
  })

  const s = status.data
  const canCreate = s?.source === "none" || (s?.source === "database" && confirmReplace)

  return (
    <div className="card">
      <div className="px-4 py-3 border-b border-border">
        <span className="section-label">GitHub App</span>
        <p className="text-xs text-muted-foreground mt-0.5">
          Create the App from here instead of registering it by hand: Clevis fills in every permission, event and
          URL, and you only click Create on GitHub.
        </p>
      </div>
      {status.isLoading ? (
        <div className="px-4 py-4 flex items-center gap-2 text-sm text-muted-foreground">
          <CircleNotch className="size-3.5 animate-spin" /> Loading…
        </div>
      ) : status.isError || !s ? (
        <SectionError
          message={status.error instanceof Error ? status.error.message : "Couldn't load the GitHub App status."}
          onRetry={() => status.refetch()}
          retrying={status.isFetching}
        />
      ) : (
        <div className="p-4 flex flex-col gap-3 text-xs">
          <p role="status" className="text-muted-foreground">
            {SOURCE_TEXT[s.source]}
            {s.slug ? <> App: <strong>{s.slug}</strong>.</> : null}
          </p>

          {s.app_missing_permissions && Object.keys(s.app_missing_permissions).length > 0 && (
            <div role="alert" className="border border-warning/30 bg-warning/5 px-3 py-2.5 flex flex-col gap-1.5">
              <p className="text-warning font-medium">
                This App doesn&rsquo;t request {Object.keys(s.app_missing_permissions).length} permission
                {Object.keys(s.app_missing_permissions).length === 1 ? "" : "s"} Clevis uses, so those automations stay
                blocked for every organization.
              </p>
              <ul className="font-mono grid gap-x-6 sm:grid-cols-2">
                {Object.entries(s.app_missing_permissions).map(([name, level]) => (
                  <li key={name}>
                    {name}: {level}
                  </li>
                ))}
              </ul>
              <p className="text-muted-foreground">
                Enable them on the App
                {s.slug && (
                  <>
                    {" ("}
                    <a
                      href={githubWebUrl(
                        s.app_owner_type === "Organization" && s.app_owner_login
                          ? `organizations/${encodeURIComponent(s.app_owner_login)}/settings/apps/${encodeURIComponent(s.slug)}/permissions`
                          : `settings/apps/${encodeURIComponent(s.slug)}/permissions`,
                      )}
                      target="_blank"
                      rel="noreferrer"
                      className="text-primary hover:underline"
                    >
                      open its permissions page
                    </a>
                    {")"}
                  </>
                )}
                . Then each organization&rsquo;s owner clicks <strong>Accept new permissions</strong> on its
                installation.
              </p>
            </div>
          )}
          {s.app_check_error && <p className="text-muted-foreground">{s.app_check_error}</p>}
          {s.configured && <InstallationHealth />}

          {s.source !== "env" && (
            <div className="flex flex-col gap-2">
              <div className="grid gap-2 sm:grid-cols-2">
                <label className="flex flex-col gap-1">
                  <span className="text-muted-foreground">Create it under an organization (optional)</span>
                  <Input
                    value={organization}
                    onChange={(e) => setOrganization(e.target.value)}
                    placeholder="your personal account"
                    aria-label="Organization to own the App"
                  />
                  {/* The App is created private and GitHub installs a private App only on its owner (#2288). */}
                  <span className="text-muted-foreground">
                    {organization.trim()
                      ? "The App is private, so GitHub lets only this organization install it. Make it public later from its Advanced page to install it elsewhere."
                      : "The App is private and created under your personal account, and GitHub lets a private App be installed only on its owner: no organization could install it. Enter an organization to give it that owner."}
                  </span>
                </label>
                <label className="flex items-start gap-2 pt-5">
                  <input type="checkbox" checked={readOnly} onChange={(e) => setReadOnly(e.target.checked)} className="mt-0.5" />
                  <span>
                    Read-only (no automations). The default grants write access for the optional automations (file issues,
                    fix this, nudges, Dependabot triage, cache clear); this drops every write permission, so every
                    organization will show those automations as blocked until the App&apos;s permissions are widened on GitHub.
                  </span>
                </label>
              </div>
              {s.source === "database" && (
                <label className="flex items-start gap-2 text-destructive">
                  <input type="checkbox" checked={confirmReplace} onChange={(e) => setConfirmReplace(e.target.checked)} className="mt-0.5" />
                  <span>Replace the existing App. Installations of the old App stop working.</span>
                </label>
              )}
              <div>
                <Button size="sm" disabled={!canCreate || start.isPending} onClick={() => start.mutate()}>
                  {start.isPending ? "Opening GitHub…" : "Create GitHub App"}
                </Button>
              </div>
              {start.isError && (
                <p role="alert" className="text-destructive">
                  {start.error instanceof Error ? start.error.message : "Couldn't start the GitHub App setup."}
                </p>
              )}
            </div>
          )}

          <details className="text-muted-foreground">
            <summary className="cursor-pointer">Registered an App by hand? Set exactly this</summary>
            <p className="mt-2">Repository / organization permissions (generated from what Clevis uses):</p>
            <ul className="mt-1 grid gap-x-6 sm:grid-cols-2 font-mono">
              {Object.entries(s.permissions).map(([name, level]) => (
                <li key={name}>
                  {name}: {level}
                </li>
              ))}
            </ul>
            <p className="mt-2">Subscribe to events: {s.events.join(", ")}.</p>
            <p className="mt-2">
              GitHub cannot change a registered App&apos;s permissions through its API, so edit them on the App&apos;s
              settings page; an organization owner then approves the new request (Clevis already handles that).
            </p>
          </details>
        </div>
      )}
    </div>
  )
}
