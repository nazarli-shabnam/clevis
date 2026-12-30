import type { CheckResult } from "@/lib/api/types"

/** Whether a check counts toward the score, as the API stamps it: a waived or unscored check is stored with
 * `scored: false`. Scans stored before the stamp existed mean "counts unless informational". */
function counts(check: CheckResult): boolean {
  return check.scored ?? !check.informational
}

function failing(check: CheckResult): boolean {
  return check.status === "fail" || check.status === "error"
}

/** Counts the way the API's `tally` does (`100 - ceil(failed * 100 / scored)`), so the UI never promises points
 * the server will not award; 1 of 6 failed is 83. */
function penalty(failed: number, scored: number): number {
  return Math.ceil((failed * 100) / scored)
}

/** The points the score gains when `check` stops failing: removing one failed check from the numerator.
 *
 * Null when the check cannot move the score, so its card shows nothing: it is not failing, it is waived or
 * not counted (informational with hygiene scoring off), or there is no score to raise. A failing check that is
 * not worth a point on its own (0) still counts toward `checksToReachTarget`. */
export function checkPointGain(check: CheckResult, checks: CheckResult[]): number | null {
  if (!counts(check) || !failing(check)) return null
  const scored = checks.filter(counts).length
  const failed = checks.filter((c) => counts(c) && failing(c)).length
  if (scored === 0 || failed === 0) return null
  return penalty(failed, scored) - penalty(failed - 1, scored)
}

/** How many failing checks must be fixed for the score to reach `target`: the largest remaining failure count
 * whose penalty still fits `100 - target`. Null when there is no score, nothing is failing, or the target is
 * already reached, so the banner has no number to show. */
export function checksToReachTarget(checks: CheckResult[], target: number): number | null {
  const scored = checks.filter(counts).length
  const failed = checks.filter((c) => counts(c) && failing(c)).length
  if (scored === 0 || failed === 0) return null
  const allowed = 100 - target
  if (allowed < 0) return null
  // ceil(remaining * 100 / scored) <= allowed  <=>  remaining <= allowed * scored / 100
  const remaining = Math.min(failed, Math.floor((allowed * scored) / 100))
  const fixes = failed - remaining
  return fixes > 0 ? fixes : null
}
