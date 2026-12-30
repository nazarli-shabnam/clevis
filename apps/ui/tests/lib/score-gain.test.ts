import { describe, expect, it } from "vitest"
import { checkPointGain, checksToReachTarget } from "@/lib/score-gain"
import type { CheckResult } from "@/lib/api/types"

const stamp = { waiver_ids: [1], until: "2099-01-01T00:00:00+00:00", reason: "r", owner: "o", repos: null }
const check = (over: Partial<CheckResult>): CheckResult =>
  ({ id: "c", title: "C", severity: "high", remediation: "", status: "pass", value: {}, scored: true, ...over }) as CheckResult

describe("checkPointGain", () => {
  it("mirrors the server: fixing 1 of 6 failed checks is worth the 17 points up to 83", () => {
    const checks = [
      check({ id: "bad", status: "fail" }),
      ...["a", "b", "c", "d", "e"].map((id) => check({ id })),
    ]
    // 100 - ceil(1 * 100 / 6) = 83, so the card can promise 100 - 83 = 17.
    expect(checkPointGain(checks[0], checks)).toBe(17)
  })

  it("counts an errored check like a failure, since it also counts against the score", () => {
    const checks = [check({ id: "broken", status: "error" }), check({ id: "ok" })]
    expect(checkPointGain(checks[0], checks)).toBe(50)
  })

  it("is null for a check that cannot move the score", () => {
    const waived = [check({ id: "w", status: "fail", scored: false, waived: stamp }), check({ id: "ok" })]
    expect(checkPointGain(waived[0], waived)).toBeNull()

    const unscored = [check({ id: "h", status: "fail", informational: true, scored: false }), check({ id: "ok" })]
    expect(checkPointGain(unscored[0], unscored)).toBeNull()

    const passing = [check({ id: "ok" }), check({ id: "ok2" })]
    expect(checkPointGain(passing[0], passing)).toBeNull()
  })

  it("is null when nothing was scored", () => {
    const checks = [check({ status: "fail", scored: false })]
    expect(checkPointGain(checks[0], checks)).toBeNull()
    expect(checksToReachTarget(checks, 90)).toBeNull()
  })
})

describe("checksToReachTarget", () => {
  it("is the number of failing checks left to fix, from the same penalty", () => {
    const oneOf = [check({ id: "bad", status: "fail" }), ...["a", "b", "c", "d", "e"].map((id) => check({ id }))]
    expect(checksToReachTarget(oneOf, 90)).toBe(1)
    // 83 already meets a target of 83, so there is nothing left to do.
    expect(checksToReachTarget(oneOf, 83)).toBeNull()

    // 5 of 20 failed is 75; 100 - ceil(15 * 3) = 85 after fixing 2, 100 - ceil(15 * 2) = 90 after 3.
    const fiveOf = [
      ...["a", "b", "c", "d", "e"].map((id) => check({ id, status: "fail" })),
      ...Array.from({ length: 15 }, (_, i) => check({ id: `ok${i}` })),
    ]
    expect(checksToReachTarget(fiveOf, 85)).toBe(2)
    expect(checksToReachTarget(fiveOf, 90)).toBe(3)
  })

  it("ignores waived and unscored failures", () => {
    const checks = [
      check({ id: "w", status: "fail", scored: false, waived: stamp }),
      check({ id: "h", status: "fail", informational: true, scored: false }),
      check({ id: "ok" }),
    ]
    expect(checksToReachTarget(checks, 100)).toBeNull()
  })
})
