import { useQuery } from "@tanstack/react-query"

import { api } from "@/lib/api/client"

const onOff = (v: boolean) => (v ? "on" : "off")

/** One line per org-settings section saying how it is set now, so a section can be judged without opening it.
 * Each query shares its key (and so its cached data and request) with the card that edits it; a value still
 * loading, disabled (the caller is not an admin and would only get 403s) or that failed to load is simply left out of its line, never shown as a guess. */
export function useOrgSectionSummaries(org: string, enabled = true): Record<string, string | null> {
  const useQ = <T>(key: string, fn: () => Promise<T>) => useQuery<T>({ queryKey: [key, org], queryFn: fn, retry: false, enabled }).data
  const tokens = useQ("api-tokens", () => api.apiTokens.list(org))
  const hygiene = useQ("hygiene-scoring", () => api.orgs.hygieneScoring(org))
  const exclusions = useQ("scoring-exclusions", () => api.orgs.scoringExclusions(org))
  const target = useQ("target-score", () => api.orgs.targetScore(org))
  const scans = useQ("scheduled-scans", () => api.orgs.scheduledScans(org))
  const badge = useQ("badge", () => api.orgs.badge(org))
  const digest = useQ("digest", () => api.orgs.digest(org))
  const destinations = useQ("notification-destinations", () => api.notificationDestinations.list(org))
  const automation = useQ("automation-schedules", () => api.orgs.automationSchedules(org))
  const waivers = useQ("waivers", () => api.waivers.list(org))

  const join = (parts: (string | null)[]) => {
    const kept = parts.filter((p): p is string => p !== null)
    return kept.length > 0 ? kept.join(" · ") : null
  }
  const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`

  return {
    access: tokens ? count(tokens.filter((t) => !t.revoked_at).length, "active API token") : null,
    scanning: join([
      hygiene ? `Hygiene checks ${onOff(hygiene.effective)}` : null,
      exclusions ? `${count(exclusions.patterns.length, "exclusion")}` : null,
      target ? (target.target === null ? "No target score" : `Target score ${target.target}`) : null,
      scans ? `Scheduled scans ${onOff(scans.effective)}` : null,
      badge ? `Badge ${onOff(badge.enabled)}` : null,
    ]),
    notifications: join([
      digest ? `Digest ${onOff(digest.effective)}` : null,
      destinations
        ? `${count(destinations.length, "destination")}${destinations.length > 0 ? ` (${destinations.filter((d) => d.enabled).length} enabled)` : ""}`
        : null,
    ]),
    automation: automation
      ? join([
          `PR nudges ${onOff(automation.pr_nudges.effective)}`,
          `Dependabot triage ${onOff(automation.dependabot_triage.effective)}`,
          `Stale cache clear ${onOff(automation.stale_cache_clear.effective)}`,
        ])
      : null,
    waivers: waivers ? count(waivers.filter((w) => w.active).length, "active waiver") : null,
    health: null,
  }
}
