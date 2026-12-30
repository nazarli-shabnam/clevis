import type { CheckResult } from "@/lib/api/types"

/** What a stored scan's score would be with no waivers, and the points they add; null when no check is waived.
 * Mirrors the API (`waivers.score_without_waivers`): a waived check was failing, so it counts again, and the score is
 * `100 - ceil(failed * 100 / scored)` (null with nothing scored). A waived informational check counts again only
 * when the scan scored hygiene checks, as recorded on the waiver or an unwaived peer. */
export function scoreWithoutWaivers(checks: CheckResult[], score: number | null): { without: number; adds: number } | null {
  if (score === null || !checks.some((c) => c.waived)) return null
  let hygieneScored = false
  for (const c of checks) {
    if (!c.informational || c.status === "not_applicable") continue
    const policy = c.waived ? c.waived.scored_before_waiver : c.scored
    if (typeof policy === "boolean") {
      hygieneScored = policy
      break
    }
  }
  let scored = 0
  let failed = 0
  for (const c of checks) {
    const counts = c.waived
      ? c.status !== "not_applicable" && (hygieneScored || !c.informational)
      : (c.scored ?? !c.informational)
    if (!counts) continue
    scored += 1
    if (c.status === "fail" || c.status === "error") failed += 1
  }
  if (scored === 0) return null
  const without = 100 - Math.ceil((failed * 100) / scored)
  return { without, adds: Math.max(0, score - without) }
}
