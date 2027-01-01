import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const listMock = vi.fn()
const createMock = vi.fn()
const approveMock = vi.fn()
const denyMock = vi.fn()
const checksMock = vi.fn()
const waiversCreateMock = vi.fn()
const withdrawMock = vi.fn()
const catalog = [
  { id: "repository_default_branch_protection_enabled", title: "Default branch has protection rules", org_wide_only: false },
]

let searchParams = new URLSearchParams()
vi.mock("next/navigation", () => ({ useSearchParams: () => searchParams }))

vi.mock("@/hooks/use-me", () => ({
  useMe: () => ({ data: { id: 1, email: "member@acme.com" } }),
}))
vi.mock("@/lib/api/client", () => ({
  api: {
    waivers: { checks: (...a: unknown[]) => checksMock(...a), create: (...a: unknown[]) => waiversCreateMock(...a) },
    waiverRequests: {
      list: (...a: unknown[]) => listMock(...a),
      create: (...a: unknown[]) => createMock(...a),
      approve: (...a: unknown[]) => approveMock(...a),
      deny: (...a: unknown[]) => denyMock(...a),
      withdraw: (...a: unknown[]) => withdrawMock(...a),
    },
  },
}))

import { WaiverRequestsCard } from "@/components/waiver-requests-card"
import { WaiverForm, waiverExpiryBounds, waiverExpiryIso } from "@/components/waiver-form"

const request = (over: Record<string, unknown> = {}) => ({
  id: 1,
  check_id: "repository_default_branch_protection_enabled",
  repos: ["legacy"],
  reason: "migrating off",
  requested_expires_at: new Date(Date.now() + 10 * 86_400_000).toISOString(),
  requested_by: "dev@e.com",
  requested_by_user_id: 2,
  status: "pending",
  decided_by: null,
  decided_at: null,
  decision_note: null,
  waiver_id: null,
  created_at: new Date().toISOString(),
  ...over,
})

function wrap(node: React.ReactNode) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(<QueryClientProvider client={queryClient}>{node}</QueryClientProvider>)
}

beforeEach(() => {
  searchParams = new URLSearchParams()
  for (const m of [listMock, createMock, approveMock, denyMock, checksMock, waiversCreateMock, withdrawMock]) m.mockReset()
  checksMock.mockResolvedValue(catalog)
})
afterEach(cleanup)

describe("waiver expiry bounds across daylight saving time", () => {
  beforeEach(() => {
    vi.stubEnv("TZ", "America/Los_Angeles")
    vi.useFakeTimers({ toFake: ["Date"] })
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllEnvs()
  })

  it.each([
    ["2027-03-13T23:30:00", "2027-03-14"],
    ["2027-11-07T00:30:00", "2027-11-08"],
  ])("starts on the next local day from %s", (now, tomorrow) => {
    vi.setSystemTime(new Date(now))
    expect(waiverExpiryBounds().min).toBe(tomorrow)
  })

  it("does not skip the 23-hour day when the limit falls just after it", () => {
    const limit = new Date("2027-03-15T00:30:00").getTime()
    vi.setSystemTime(limit - 90 * 86_400_000)
    expect(waiverExpiryBounds().max).toBe("2027-03-14")
  })

  it("keeps the last selectable end of day inside the 90-day limit on a 25-hour day", () => {
    vi.setSystemTime(new Date("2027-08-10T00:30:00"))
    const { max } = waiverExpiryBounds()
    const limit = Date.now() + 90 * 86_400_000
    expect(max).toBe("2027-11-06")
    expect(Date.parse(waiverExpiryIso(max))).toBeLessThanOrEqual(limit)
    expect(Date.parse(waiverExpiryIso("2027-11-07"))).toBeGreaterThan(limit)
  })
})

describe("WaiverRequestsCard", () => {
  it("renders nothing while no request is waiting", async () => {
    listMock.mockResolvedValue([])
    const { container } = wrap(<WaiverRequestsCard orgLogin="acme" />)
    await waitFor(() => expect(listMock).toHaveBeenCalledWith("acme", "pending"))
    expect(container).toBeEmptyDOMElement()
  })

  it("says so, with a retry, when the list cannot be loaded instead of looking like an empty queue", async () => {
    listMock.mockRejectedValueOnce(new Error("Server unavailable"))
    wrap(<WaiverRequestsCard orgLogin="acme" />)

    expect(await screen.findByRole("alert")).toHaveTextContent(/couldn.t load the waiver requests: server unavailable/i)

    listMock.mockResolvedValue([request()])
    fireEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText(/asked to waive/i)).toBeInTheDocument()
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
  })

  it("lists pending requests and approves one", async () => {
    listMock.mockResolvedValue([request()])
    approveMock.mockResolvedValue(request({ status: "approved" }))
    wrap(<WaiverRequestsCard orgLogin="acme" isAdmin />)

    await screen.findByText(/dev@e.com asked to waive/)
    expect(screen.getByText("1 waiting")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: /Approve the request to waive/ }))

    await waitFor(() => expect(approveMock).toHaveBeenCalledWith("acme", 1))
  })

  it("requires a valid replacement date only on the expired row and sends local end of day", async () => {
    vi.useFakeTimers({ toFake: ["Date"] })
    try {
      vi.setSystemTime(new Date(2027, 0, 10, 12))
      const expired = new Date(Date.now() - 1000).toISOString()
      listMock.mockResolvedValue([request({ requested_expires_at: expired }), request({ id: 2 })])
      approveMock.mockResolvedValue(request({ status: "approved" }))
      wrap(<WaiverRequestsCard orgLogin="acme" isAdmin />)

      const [expiredApprove, currentApprove] = await screen.findAllByRole("button", { name: /Approve the request/ })
      expect(currentApprove).toBeEnabled()
      expect(expiredApprove).toBeDisabled()
      const date = screen.getByLabelText(/New expiry/i)
      expect(date).toHaveAttribute("min", "2027-01-11")
      expect(date).toHaveAttribute("max", "2027-04-09")
      for (const value of ["2027-01-10", "2027-04-10", ""]) {
        fireEvent.change(date, { target: { value } })
        expect(expiredApprove).toBeDisabled()
      }
      fireEvent.change(date, { target: { value: "2027-01-11" } })
      fireEvent.click(expiredApprove)
      await waitFor(() => expect(approveMock).toHaveBeenCalledWith("acme", 1, {
        expires_at: new Date(2027, 0, 11, 23, 59, 59).toISOString(),
      }))
    } finally {
      vi.useRealTimers()
    }
  })

  it("asks for a replacement when the request expires while the card is open", async () => {
    vi.useFakeTimers()
    try {
      listMock.mockResolvedValue([request({ requested_expires_at: new Date(Date.now() + 60_000).toISOString() })])
      wrap(<WaiverRequestsCard orgLogin="acme" isAdmin />)
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      const approve = screen.getByRole("button", { name: /Approve the request/ })
      expect(approve).toBeEnabled()
      expect(screen.queryByLabelText(/New expiry/i)).not.toBeInTheDocument()
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
      expect(approve).toBeDisabled()
      expect(screen.getByLabelText(/New expiry/i)).toBeRequired()
    } finally {
      vi.useRealTimers()
    }
  })

  it("keeps replacement dates separate and allows denial without a new expiry", async () => {
    const expired = new Date(Date.now() - 1000).toISOString()
    listMock.mockResolvedValue([request({ requested_expires_at: expired }), request({ id: 2, requested_expires_at: expired })])
    denyMock.mockResolvedValue(request({ id: 2, status: "denied" }))
    wrap(<WaiverRequestsCard orgLogin="acme" isAdmin />)

    const [first] = await screen.findAllByLabelText(/New expiry/i)
    fireEvent.change(first, { target: { value: first.getAttribute("max") } })
    const [firstApprove, secondApprove] = screen.getAllByRole("button", { name: /Approve the request/ })
    expect(firstApprove).toBeEnabled()
    expect(secondApprove).toBeDisabled()
    fireEvent.click(screen.getAllByRole("button", { name: /Deny the request/ })[1])
    await waitFor(() => expect(denyMock).toHaveBeenCalledWith("acme", 2))
    expect(approveMock).not.toHaveBeenCalled()
  })

  it("denies a request", async () => {
    listMock.mockResolvedValue([request()])
    denyMock.mockResolvedValue(request({ status: "denied" }))
    wrap(<WaiverRequestsCard orgLogin="acme" isAdmin />)

    fireEvent.click(await screen.findByRole("button", { name: /Deny the request to waive/ }))

    await waitFor(() => expect(denyMock).toHaveBeenCalledWith("acme", 1))
  })

  it("marks the request a notification linked to", async () => {
    searchParams = new URLSearchParams({ waiver_request: "2" })
    listMock.mockResolvedValue([request({ id: 1 }), request({ id: 2, requested_by: "other@e.com" })])
    wrap(<WaiverRequestsCard orgLogin="acme" />)

    await screen.findByText(/other@e.com asked to waive/)
    expect(document.getElementById("waiver-request-2")).toHaveAttribute("aria-current", "true")
    expect(document.getElementById("waiver-request-1")).not.toHaveAttribute("aria-current")
  })

  it("says whole organization for a request that is not limited to repositories", async () => {
    listMock.mockResolvedValue([request({ repos: null })])
    wrap(<WaiverRequestsCard orgLogin="acme" />)

    expect(await screen.findByText("whole organization")).toBeInTheDocument()
  })

  it("shows the server's error when withdrawing fails, even if the queue is empty afterward", async () => {
    listMock.mockResolvedValueOnce([request({ id: 10, status: "pending", requested_by_user_id: 1 })])
    listMock.mockResolvedValueOnce([])
    withdrawMock.mockRejectedValue(new Error("This request was already approved"))
    wrap(<WaiverRequestsCard orgLogin="acme" isAdmin />)

    fireEvent.click(await screen.findByRole("button", { name: /Withdraw/i }))

    await screen.findByText(/already approved/)
    await waitFor(() => expect(screen.queryByRole("button", { name: /Withdraw/i })).not.toBeInTheDocument())
  })
})

describe("WaiverForm as a request", () => {
  it("has no owner field and sends a request instead of a waiver", async () => {
    createMock.mockResolvedValue(request())
    const onSaved = vi.fn()
    wrap(<WaiverForm orgLogin="acme" fixedCheckId="repository_default_branch_protection_enabled" compact asRequest onSaved={onSaved} />)

    expect(screen.queryByLabelText("Owner")).not.toBeInTheDocument()
    fireEvent.change(await screen.findByLabelText("Reason"), { target: { value: "migrating off" } })
    fireEvent.change(screen.getByLabelText(/Repositories/), { target: { value: "legacy" } })
    fireEvent.click(screen.getByRole("button", { name: "Send request" }))

    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(waiversCreateMock).not.toHaveBeenCalled()
    expect(createMock).toHaveBeenCalledWith(
      "acme",
      expect.objectContaining({ check_id: "repository_default_branch_protection_enabled", repos: ["legacy"], reason: "migrating off" }),
    )
    expect(createMock.mock.calls[0][1]).not.toHaveProperty("owner")
  })

  it("shows why a request could not be sent", async () => {
    createMock.mockRejectedValue(new Error("You already have 5 requests waiting for an admin"))
    wrap(<WaiverForm orgLogin="acme" fixedCheckId="repository_default_branch_protection_enabled" compact asRequest />)

    fireEvent.change(await screen.findByLabelText("Reason"), { target: { value: "x" } })
    fireEvent.click(screen.getByRole("button", { name: "Send request" }))

    await screen.findByText(/send the request: You already have 5 requests/)
  })

  it("shows Sending… while the request is in flight", async () => {
    createMock.mockReturnValue(new Promise(() => {}))
    wrap(<WaiverForm orgLogin="acme" fixedCheckId="repository_default_branch_protection_enabled" compact asRequest />)

    fireEvent.change(await screen.findByLabelText("Reason"), { target: { value: "x" } })
    fireEvent.click(screen.getByRole("button", { name: "Send request" }))

    expect(await screen.findByRole("button", { name: "Sending…" })).toBeDisabled()
  })
})

describe("WaiverForm as a waiver", () => {
  it("shows Adding… while the waiver is being saved", async () => {
    waiversCreateMock.mockReturnValue(new Promise(() => {}))
    wrap(<WaiverForm orgLogin="acme" fixedCheckId="repository_default_branch_protection_enabled" compact />)

    fireEvent.change(await screen.findByLabelText("Reason"), { target: { value: "x" } })
    fireEvent.change(screen.getByLabelText("Owner"), { target: { value: "me" } })
    fireEvent.click(screen.getByRole("button", { name: "Add waiver" }))

    expect(await screen.findByRole("button", { name: "Adding…" })).toBeDisabled()
  })
})

describe("WaiverRequestsCard withdraw", () => {
  it("shows Withdraw only for the requester's own pending request (by user id), hides admin actions for members, and calls withdraw", async () => {
    const mine = request({ id: 10, status: "pending", requested_by: "old-email@acme.com", requested_by_user_id: 1, requested_expires_at: "2020-01-01T00:00:00Z" })
    const someoneElses = request({ id: 11, status: "pending", requested_by: "member@acme.com", requested_by_user_id: 2 })
    const decided = request({ id: 12, status: "denied", requested_by: "member@acme.com", requested_by_user_id: 1 })

    listMock.mockResolvedValue([mine, someoneElses, decided])
    withdrawMock.mockResolvedValue(undefined)

    wrap(<WaiverRequestsCard orgLogin="acme" isAdmin={false} />)

    const withdrawButtons = await screen.findAllByRole("button", { name: /Withdraw/i })
    expect(withdrawButtons).toHaveLength(1)
    expect(screen.queryByLabelText(/New expiry/i)).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /Approve/i })).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /Deny/i })).not.toBeInTheDocument()

    fireEvent.click(withdrawButtons[0])

    await waitFor(() => expect(withdrawMock).toHaveBeenCalledWith("acme", 10))
  })
})