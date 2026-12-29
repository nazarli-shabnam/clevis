"use client"

import { useQuery } from "@tanstack/react-query"
import { api } from "@/lib/api/client"
import { useActiveScope } from "@/lib/active-scope"
import type { InstallationMeta, MyOrgMembership } from "@/lib/api/types"

/** Tells an admin of the active org that GitHub has suspended the App, which otherwise only shows as work silently
 * not happening. Clears once the unsuspend webhook (or a permissions re-check) records it. */
export function AppSuspendedBanner() {
  const { scope } = useActiveScope()
  const org = scope?.kind === "org" ? scope.login : ""
  const mine = useQuery<MyOrgMembership[]>({ queryKey: ["my-orgs"], queryFn: () => api.orgs.mine(), retry: false, enabled: org !== "" })
  const admin = mine.data?.some((m) => m.org_login.toLowerCase() === org.toLowerCase() && m.role === "admin") ?? false
  const installs = useQuery<InstallationMeta[]>({
    // The key the other org pages use, so a re-check or disconnect refreshes the banner too.
    queryKey: ["installations.org", org],
    queryFn: () => api.installations.listForOrg(org),
    retry: false,
    enabled: admin,
    // Suspension happens on GitHub, so an open session has to ask again.
    refetchInterval: 5 * 60 * 1000,
  })
  if (!admin || !installs.data?.some((i) => i.suspended_at)) return null
  return (
    <p role="alert" className="card mb-4 px-4 py-3 text-sm text-destructive">
      The Clevis GitHub App is suspended for {org}. Scans, automations and backfills that need it have stopped. A GitHub
      organization owner can unsuspend it under the organization&apos;s installed GitHub Apps.
    </p>
  )
}
