import { cleanup, render, screen, within } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const listMock = vi.fn()
const waiversMock = vi.fn()

vi.mock("@/lib/api/client", () => ({
  api: {
    waivers: {
      checks: () => Promise.resolve([{ id: "c1", title: "Branch protection", org_wide_only: false }]),
      list: () => waiversMock(),
    },
    waiverRequests: { list: (...a: unknown[]) => listMock(...a) },
  },
}))

import { MemberWaiversCard } from "@/components/member-waivers-card"

const inDays = (n: number) => new Date(Date.now() + n * 86_400_000).toISOString()

const request = (over: Record<string, unknown>) => ({
  id: 1,
  check_id: "c1",
  repos: ["legacy"],
  reason: "r",
  requested_expires_at: inDays(10),
  requested_by: "dev@e.com",
  status: "pending",
  decided_by: null,
  decided_at: null,
  decision_note: null,
  waiver_id: null,
  created_at: inDays(0),
  ...over,
})

function mount() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(
    <QueryClientProvider client={queryClient}>
      <MemberWaiversCard orgLogin="acme" />
    </QueryClientProvider>,
  )
  return { ...view, queryClient }
}

beforeEach(() => {
  listMock.mockReset()
  waiversMock.mockReset()
})
afterEach(cleanup)

describe("MemberWaiversCard", () => {
  it("shows each request's status and decider, and active waivers, with no actions", async () => {
    listMock.mockResolvedValue([
      request({ id: 1 }),
      request({ id: 2, status: "denied", decided_by: "boss@e.com", decision_note: "fix it" }),
      request({ id: 3, status: "approved", decided_by: "boss@e.com", waiver_id: 7 }),
      request({ id: 4, status: "approved", decided_by: "boss@e.com", waiver_id: null }),
      request({ id: 5, status: "approved", decided_by: "boss@e.com", waiver_id: 99 }),
      request({ id: 6, status: "approved", decided_by: "boss@e.com", waiver_id: 9 }),
    ])
    const expires = inDays(5)
    waiversMock.mockResolvedValue([
      { id: 9, check_id: "c1", repos: null, reason: "kept", owner: "team", expires_at: inDays(5), active: false, revoked_at: inDays(-1) },
      { id: 7, check_id: "c1", repos: null, reason: "accepted", owner: "team", expires_at: expires, active: true },
      { id: 8, check_id: "c1", repos: null, reason: "old one", owner: "team", expires_at: inDays(-5), active: false },
    ])
    mount()

    const rows = within(await screen.findByRole("list", { name: "Your waiver requests" })).getAllByRole("listitem")
    expect(rows[0].textContent).toContain("pending · requested expiry")
    expect(rows[1].textContent).toContain("denied by boss@e.com: fix it")
    expect(rows[2].textContent).toContain("approved by boss@e.com · expires")
    expect(rows[2].querySelector("time")?.getAttribute("datetime")).toBe(expires)
    expect(rows[3].textContent).toContain("waiver since revoked")
    expect(rows[5].textContent).toContain("waiver since revoked")
    expect(rows[4].textContent).toContain("approved by boss@e.com")
    expect(rows[4].textContent).not.toContain("revoked")
    const active = screen.getByRole("list", { name: "Active waivers" })
    expect(within(active).getAllByRole("listitem")).toHaveLength(1)
    expect(active.textContent).toContain("accepted")
    expect(screen.queryByRole("button")).toBeNull()
    expect(listMock).toHaveBeenCalledWith("acme")
  })

  it("renders nothing when there is nothing to show", async () => {
    listMock.mockResolvedValue([])
    waiversMock.mockResolvedValue([])
    const { container, queryClient } = mount()
    await vi.waitFor(() => expect(queryClient.getQueryCache().findAll({ predicate: (q) => q.state.status === "success" })).toHaveLength(3))
    expect(container.textContent).toBe("")
  })

  it("says when the lists could not be loaded", async () => {
    listMock.mockRejectedValue(new Error("boom"))
    waiversMock.mockResolvedValue([])
    mount()
    expect((await screen.findByRole("alert")).textContent).toContain("boom")
  })

  it("keeps the rows and says so when a refresh fails", async () => {
    listMock.mockResolvedValue([request({ id: 1 })])
    waiversMock.mockResolvedValue([])
    const { queryClient } = mount()
    await screen.findByRole("list", { name: "Your waiver requests" })
    listMock.mockRejectedValue(new Error("stale"))
    await queryClient.refetchQueries({ queryKey: ["waiver-requests"] })
    expect((await screen.findByRole("alert")).textContent).toContain("stale")
    expect(screen.getByRole("list", { name: "Your waiver requests" })).toBeTruthy()
  })
})
