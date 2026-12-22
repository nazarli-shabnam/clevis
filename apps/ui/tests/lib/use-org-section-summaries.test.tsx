import { renderHook, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { describe, expect, it, vi } from "vitest"

const { reply, ok, apiTokensList } = vi.hoisted(() => {
  const reply = { fail: false }
  return {
    reply,
    ok: <T,>(v: T) => () => (reply.fail ? Promise.reject(new Error("boom")) : Promise.resolve(v)),
    apiTokensList: vi.fn(),
  }
})

vi.mock("@/lib/api/client", () => ({
  api: {
    apiTokens: { list: (...a: unknown[]) => apiTokensList(...a) },
    orgs: {
      hygieneScoring: ok({ enabled: null, effective: true, instance_default: false }),
      scoringExclusions: ok({ patterns: ["a*", "b"] }),
      targetScore: ok({ target: 80 }),
      scheduledScans: ok({ enabled: null, effective: false, cadence: null, instance_cadence: "off" }),
      badge: ok({ enabled: true }),
      digest: ok({ effective: true }),
      automationSchedules: ok({
        pr_nudges: { effective: true },
        dependabot_triage: { effective: false },
        stale_cache_clear: { effective: false },
      }),
    },
    notificationDestinations: { list: ok([{ id: 1, enabled: true }, { id: 2, enabled: false }]) },
    waivers: { list: ok([{ id: 1, active: true }, { id: 2, active: false }]) },
  },
}))

import { useOrgSectionSummaries } from "@/lib/use-org-section-summaries"

function run(enabled = true) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return renderHook(() => useOrgSectionSummaries("acme", enabled), {
    wrapper: ({ children }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>,
  })
}

describe("useOrgSectionSummaries (#2052)", () => {
  it("describes how each section is set now", async () => {
    reply.fail = false
    apiTokensList.mockResolvedValue([{ id: 1, revoked_at: null }, { id: 2, revoked_at: "2026-01-01" }])
    const { result } = run()
    await waitFor(() => expect(result.current.waivers).toBe("1 active waiver"))
    expect(result.current).toEqual({
      access: "1 active API token",
      scanning: "Hygiene checks on · 2 exclusions · Target score 80 · Scheduled scans off · Badge on",
      notifications: "Digest on · 2 destinations (1 enabled)",
      automation: "PR nudges on · Dependabot triage off · Stale cache clear off",
      waivers: "1 active waiver",
      health: null,
    })
  })

  it("leaves a value out rather than guessing when it did not load", async () => {
    reply.fail = true
    apiTokensList.mockRejectedValue(new Error("boom"))
    const { result } = run()
    await new Promise((r) => setTimeout(r, 50))
    expect(result.current).toEqual({ access: null, scanning: null, notifications: null, automation: null, waivers: null, health: null })
  })

  it("asks for nothing while disabled", async () => {
    apiTokensList.mockClear()
    run(false)
    await new Promise((r) => setTimeout(r, 20))
    expect(apiTokensList).not.toHaveBeenCalled()
  })
})
