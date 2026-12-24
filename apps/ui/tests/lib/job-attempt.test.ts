import { describe, expect, it } from "vitest"

import { jobAttemptLabel } from "@/lib/job-attempt"

const job = (over: Record<string, unknown>) => ({ status: "failed", retry_count: 0, max_retries: 5, next_attempt_at: null, ...over }) as Parameters<typeof jobAttemptLabel>[0]

describe("jobAttemptLabel", () => {
  it("caps a failed job's retries at the maximum, since the worker bumps the count past it when giving up", () => {
    expect(jobAttemptLabel(job({ retry_count: 6 }))).toBe("gave up after 5 retries")
    expect(jobAttemptLabel(job({ retry_count: 1 }))).toBe("gave up after 1 retry")
  })

  it("says nothing before the first retry", () => {
    expect(jobAttemptLabel(job({ retry_count: 0 }))).toBeNull()
  })
})
