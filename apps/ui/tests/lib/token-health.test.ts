import { describe, expect, it } from "vitest"
import { tokenHealth } from "@/lib/token-health"
import type { SavedTokenMeta } from "@/lib/api/types"

const NOW = Date.parse("2026-12-08T00:00:00Z")
const base: SavedTokenMeta = { org: "acme", label: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" }
const inDays = (n: number) => new Date(NOW + n * 86_400_000).toISOString()

describe("tokenHealth", () => {
  it("is 'not checked yet' before the first probe", () => {
    expect(tokenHealth(base, NOW)).toMatchObject({ label: "Not checked yet", tone: "muted" })
  })
  it("shows a working token", () => {
    expect(tokenHealth({ ...base, health_status: "ok", expires_at: inDays(90) }, NOW)).toMatchObject({ label: "Working", tone: "ok" })
  })
  it("warns when expiry is within two weeks", () => {
    expect(tokenHealth({ ...base, health_status: "ok", expires_at: inDays(3) }, NOW)).toMatchObject({ label: "Expires in 3 days", tone: "bad" })
  })
  it("flags a rejected or expired token", () => {
    expect(tokenHealth({ ...base, health_status: "invalid", health_error: "bad" }, NOW)).toMatchObject({ label: "Not working", tone: "bad", detail: "bad" })
    expect(tokenHealth({ ...base, health_status: "ok", expires_at: inDays(-1) }, NOW).label).toBe("Expired")
  })
  it("keeps the expiry countdown when a later probe is inconclusive", () => {
    expect(tokenHealth({ ...base, health_status: "unknown", expires_at: inDays(3) }, NOW).label).toBe("Expires in 3 days")
  })
  it("does not call an inconclusive probe a failure", () => {
    expect(tokenHealth({ ...base, health_status: "unknown" }, NOW)).toMatchObject({ label: "Couldn't check", tone: "muted" })
  })
})
