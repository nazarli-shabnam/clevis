import type { QueryClient } from "@tanstack/react-query"

import { scanChangesKey } from "@/components/scan-changes-card"
import { notificationsKey } from "@/lib/use-notifications"

// A saved or removed token changes the saved-token list (Settings and the sidebar's scope picker share the
// ["tokens"] key) and, because saving a PAT also connects the org server-side, the user's org memberships.
export function invalidateTokens(queryClient: QueryClient) {
  queryClient.invalidateQueries({ queryKey: ["tokens"] })
  queryClient.invalidateQueries({ queryKey: ["my-orgs"] })
}

// Invalidation alone reuses a pending first load. Discard that pre-change
// response even if the card closed while the request was in flight.
export async function invalidateAdminOrganizations(queryClient: QueryClient) {
  const inventory = { queryKey: ["admin-organizations"] }
  await queryClient.cancelQueries(inventory)
  void queryClient.invalidateQueries(inventory)
}

// The workspace inventory shows installation presence alongside the personal,
// per-org and permission views. A disconnect can change more than one of them.
export function invalidateInstallations(queryClient: QueryClient) {
  for (const key of ["installations", "installations.org", "installations.permissions"]) {
    queryClient.invalidateQueries({ queryKey: [key] })
  }
  return invalidateAdminOrganizations(queryClient)
}

// Anything on the org settings page that changes which repositories an automation acts on: the schedules card itself,
// and the saved setting that the Dependabot triage card on the Automation page fills its form from.
export function invalidateAutomationRepos(queryClient: QueryClient, org: string) {
  return Promise.all([
    queryClient.invalidateQueries({ queryKey: ["automation-schedules", org] }),
    queryClient.invalidateQueries({ queryKey: ["dependabotTriage.setting"] }),
  ])
}

// Everything a finished scan makes stale for an org: the stored scan, its history, the "what changed" diff, the
// scan list, the cockpit (Overview's score card and the sidebar health dot read the cockpit's latest score,
// which otherwise lags by its 30 s refetch interval) and the notification feed (score-drop and below-target
// items are derived from the newest scan, so the bell would otherwise wait for its next refetch). One list for
// every place that runs a scan.
export function invalidateScanData(queryClient: QueryClient, owner: string) {
  for (const key of [
    "analytics.latest-scan",
    "analytics.history",
    "analytics.scans",
    "analytics.cockpit",
  ]) {
    queryClient.invalidateQueries({ queryKey: [key, owner] })
  }
  queryClient.invalidateQueries({ queryKey: scanChangesKey(owner) })
  // Keyed by the lower-cased login (GitHub logins are case-insensitive), like the banner's own query.
  queryClient.invalidateQueries({ queryKey: ["analytics.scheduled-scan-status", owner.toLowerCase()] })
  queryClient.invalidateQueries({ queryKey: notificationsKey(owner) })
}
