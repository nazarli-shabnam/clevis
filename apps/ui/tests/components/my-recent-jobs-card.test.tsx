import { cleanup, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, describe, expect, it, vi } from "vitest"

import { MyRecentJobsCard } from "@/components/my-recent-jobs-card"
import { api } from "@/lib/api/client"

function job(over: Record<string, unknown>) {
  return { id: 1, job_type: "api.analytics_overview", status: "done", target: "acme", error: null, created_at: "2026-12-01T00:00:00Z", updated_at: "2026-12-01T00:01:00Z", ...over }
}

function renderCard(response: Response | Promise<Response>) {
  const fetchMock = vi.fn(() => Promise.resolve(response))
  vi.stubGlobal("fetch", fetchMock)
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MyRecentJobsCard org="acme" />
    </QueryClientProvider>,
  )
  return fetchMock
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe("api.jobs.mine (#1418)", () => {
  it("reads the caller's own jobs for the org", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response("[]", { status: 200 })))
    vi.stubGlobal("fetch", fetchMock)
    await api.jobs.mine("a b")
    expect((fetchMock.mock.calls[0] as unknown as [string])[0]).toMatch(/\/orgs\/a%20b\/jobs\/mine$/)
  })
})

describe("MyRecentJobsCard (#1418)", () => {
  it("shows a loading line, then the empty message", async () => {
    renderCard(new Response("[]", { status: 200 }))
    expect(screen.getByText("Loading…")).toBeTruthy()
    expect(await screen.findByText(/haven't started any scans/)).toBeTruthy()
  })

  it("lists each job with a friendly label, its target, its outcome and a failure's error", async () => {
    renderCard(
      new Response(
        JSON.stringify([
          job({ id: 1 }),
          job({ id: 2, job_type: "api.remediate_bulk", status: "failed", target: null, error: "GitHub said no" }),
          job({ id: 3, job_type: "api.something_new", status: "running" }),
        ]),
        { status: 200 },
      ),
    )
    expect(await screen.findByText("Security scan")).toBeTruthy()
    expect(screen.getByText("Done")).toBeTruthy()
    expect(screen.getByText("Bulk fix")).toBeTruthy()
    expect(screen.getByText("Failed").className).toContain("text-destructive")
    expect(screen.getByText("GitHub said no")).toBeTruthy()
    expect(screen.getByText("api.something_new")).toBeTruthy()
    expect(screen.getByText("Running")).toBeTruthy()
  })

  it("shows the error when the list cannot be read", async () => {
    renderCard(new Response(JSON.stringify({ detail: "nope" }), { status: 500 }))
    await waitFor(() => expect(screen.getByRole("button", { name: /retry/i })).toBeTruthy())
  })
})
