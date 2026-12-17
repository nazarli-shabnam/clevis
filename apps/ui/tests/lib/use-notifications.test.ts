import { describe, expect, it } from "vitest"
import { fullFeedRefetchInterval } from "@/lib/use-notifications"

describe("fullFeedRefetchInterval", () => {
  it("polls while the first page is the only one loaded", () => {
    expect(fullFeedRefetchInterval(0)).toBe(60_000)
    expect(fullFeedRefetchInterval(1)).toBe(60_000)
  })

  it("stops once more pages are loaded, so a minute does not cost one request per page", () => {
    expect(fullFeedRefetchInterval(2)).toBe(false)
    expect(fullFeedRefetchInterval(7)).toBe(false)
  })
})
