import { describe, expect, it } from "vitest"
import { scoreWithoutWaivers } from "@/lib/score-waivers"
import type { CheckResult } from "@/lib/api/types"

const stamp = { waiver_ids: [1], until: "2099-01-01T00:00:00+00:00", reason: "r", owner: "o", repos: null }
const check = (over: Partial<CheckResult>): CheckResult =>
  ({ id: "c", title: "C", severity: "high", remediation: "", status: "pass", value: {}, scored: true, ...over }) as CheckResult

describe("scoreWithoutWaivers", () => {
  it("counts a waived failing check again and reports the points the waiver adds", () => {
    const checks = [check({ id: "a", status: "fail", scored: false, waived: stamp }), check({ id: "b" })]
    expect(scoreWithoutWaivers(checks, 100)).toEqual({ without: 50, adds: 50 })
  })

  it("is null when nothing is waived or there is no score", () => {
    expect(scoreWithoutWaivers([check({ status: "fail" })], 0)).toBeNull()
    expect(scoreWithoutWaivers([check({ waived: stamp, status: "fail", scored: false })], null)).toBeNull()
  })

  it("leaves a waived hygiene check out when the scan did not score hygiene", () => {
    const checks = [
      check({ id: "a" }),
      check({ id: "h1", informational: true, scored: false, status: "pass" }),
      check({ id: "h2", informational: true, scored: false, status: "fail", waived: stamp }),
    ]
    expect(scoreWithoutWaivers(checks, 100)).toEqual({ without: 100, adds: 0 })
  })
})
