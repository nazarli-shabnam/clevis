import { describe, it, expect, vi, beforeEach, afterEach } from "vitest"
import {
  relativeTime,
  dueTime,
  exactTime,
  formatBytes,
  jobTypeLabel,
  classifyStaleness,
  stalenessColor,
} from "@/lib/format"

const NOW = new Date("2026-05-26T12:00:00Z").getTime()

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(NOW)
})

afterEach(() => {
  vi.useRealTimers()
})

describe("relativeTime", () => {
  it("returns 'just now' for < 60s", () => {
    const iso = new Date(NOW - 30_000).toISOString()
    expect(relativeTime(iso)).toBe("just now")
  })

  it("returns 'just now' for future timestamps", () => {
    const iso = new Date(NOW + 5_000).toISOString()
    expect(relativeTime(iso)).toBe("just now")
  })

  it("returns minutes", () => {
    const iso = new Date(NOW - 3 * 60_000).toISOString()
    expect(relativeTime(iso)).toBe("3 minutes ago")
  })

  it("singular minute", () => {
    const iso = new Date(NOW - 60_000).toISOString()
    expect(relativeTime(iso)).toBe("1 minute ago")
  })

  it("returns hours", () => {
    const iso = new Date(NOW - 5 * 3600_000).toISOString()
    expect(relativeTime(iso)).toBe("5 hours ago")
  })

  it("returns days", () => {
    const iso = new Date(NOW - 3 * 86400_000).toISOString()
    expect(relativeTime(iso)).toBe("3 days ago")
  })

  it("returns months", () => {
    const iso = new Date(NOW - 40 * 86400_000).toISOString()
    expect(relativeTime(iso)).toBe("1 month ago")
  })

  it("returns years", () => {
    const iso = new Date(NOW - 400 * 86400_000).toISOString()
    expect(relativeTime(iso)).toBe("1 year ago")
  })

  it("handles invalid ISO gracefully", () => {
    expect(relativeTime("not-a-date")).toBe("unknown")
  })
})

describe("dueTime", () => {
  const at = (ms: number) => new Date(NOW + ms).toISOString()

  it("reads past dates like relativeTime", () => {
    expect(dueTime(at(-3 * 86400_000))).toBe("3 days ago")
  })

  it("does not call a date that is due right now overdue", () => {
    expect(dueTime(at(0))).toBe("just now")
  })

  it("covers each future unit, singular and plural", () => {
    expect(dueTime(at(30_000))).toBe("in under a minute")
    expect(dueTime(at(60_000))).toBe("in 1 minute")
    expect(dueTime(at(5 * 60_000))).toBe("in 5 minutes")
    expect(dueTime(at(3600_000))).toBe("in 1 hour")
    expect(dueTime(at(5 * 3600_000))).toBe("in 5 hours")
    expect(dueTime(at(86400_000 + 1000))).toBe("tomorrow")
    expect(dueTime(at(3 * 86400_000 + 1000))).toBe("in 3 days")
    expect(dueTime(at(40 * 86400_000))).toBe("in 1 month")
    expect(dueTime(at(90 * 86400_000))).toBe("in 3 months")
    expect(dueTime(at(400 * 86400_000))).toBe("in 1 year")
    expect(dueTime(at(800 * 86400_000))).toBe("in 2 years")
  })

  it("handles an invalid date", () => {
    expect(dueTime("not-a-date")).toBe("unknown")
  })
})

describe("exactTime", () => {
  it("contains the date parts for a known timestamp", () => {
    const result = exactTime(new Date(NOW).toISOString())
    expect(result).toContain("2026")
    expect(result).toContain("May")
    expect(result).toContain("26")
    expect(result).toContain("UTC")
  })

  it("formats time in 24-hour notation (no AM/PM)", () => {
    // 14:33 UTC — with hour12: false this must not produce "PM"
    const result = exactTime("2026-05-24T14:33:00Z")
    expect(result).not.toMatch(/AM|PM/)
    expect(result).toContain("14:33")
  })

  it("returns the original string for an invalid date", () => {
    expect(exactTime("not-a-date")).toBe("not-a-date")
  })
})

describe("formatBytes", () => {
  it("0 bytes", () => expect(formatBytes(0)).toBe("0 B"))
  it("bytes",   () => expect(formatBytes(512)).toBe("512 B"))
  it("KB",      () => expect(formatBytes(1536)).toBe("1.5 KB"))
  it("MB",      () => expect(formatBytes(2.5 * 1024 * 1024)).toBe("2.5 MB"))
  it("GB",      () => expect(formatBytes(1.1 * 1024 ** 3)).toBe("1.1 GB"))
  it("exact powers of 1024", () => {
    expect(formatBytes(1024)).toBe("1.0 KB")
    expect(formatBytes(1024 ** 2)).toBe("1.0 MB")
    expect(formatBytes(1024 ** 3)).toBe("1.0 GB")
  })
  it("promotes unit when rounding reaches 1024", () => {
    expect(formatBytes(1024 ** 2 - 1)).toBe("1.0 MB")
    expect(formatBytes(1024 ** 3 - 1)).toBe("1.0 GB")
  })
})

describe("jobTypeLabel", () => {
  it("maps known slug", () => {
    expect(jobTypeLabel("github.clear_actions_cache")).toBe("Clear Actions Cache")
  })

  it("title-cases unknown slug", () => {
    expect(jobTypeLabel("foo.do_something_cool")).toBe("Do Something Cool")
  })

  it("handles no dots", () => {
    expect(jobTypeLabel("mytask")).toBe("Mytask")
  })
})

describe("classifyStaleness", () => {
  it("fresh < 7 days", () => {
    const iso = new Date(NOW - 3 * 86400_000).toISOString()
    expect(classifyStaleness(iso)).toBe("fresh")
  })

  it("stale 7–30 days", () => {
    const iso = new Date(NOW - 15 * 86400_000).toISOString()
    expect(classifyStaleness(iso)).toBe("stale")
  })

  it("old > 30 days", () => {
    const iso = new Date(NOW - 60 * 86400_000).toISOString()
    expect(classifyStaleness(iso)).toBe("old")
  })

  it("returns 'old' for invalid timestamps", () => {
    expect(classifyStaleness("not-a-date")).toBe("old")
    expect(classifyStaleness("")).toBe("old")
  })
})

describe("stalenessColor", () => {
  it("has all three keys with text + dot", () => {
    for (const key of ["fresh", "stale", "old"] as const) {
      expect(stalenessColor[key].text).toBeTruthy()
      expect(stalenessColor[key].dot).toBeTruthy()
    }
  })
})
