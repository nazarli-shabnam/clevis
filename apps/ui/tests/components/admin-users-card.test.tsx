import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const listMock = vi.fn()
const revokeMock = vi.fn()
const disableMock = vi.fn()
const enableMock = vi.fn()
const removeMock = vi.fn()

vi.mock("@/lib/api/client", () => ({
  api: {
    adminUsers: {
      list: (...a: unknown[]) => listMock(...a),
      revokeSessions: (...a: unknown[]) => revokeMock(...a),
      disable: (...a: unknown[]) => disableMock(...a),
      enable: (...a: unknown[]) => enableMock(...a),
      remove: (...a: unknown[]) => removeMock(...a),
    },
  },
}))

import { AdminUsersCard } from "@/components/admin-users-card"

const user = (id: number, over: Record<string, unknown> = {}) => ({
  id, email: `u${id}@x.com`, name: null, created_at: "2026-12-01T00:00:00Z", email_verified: true, github_login: null,
  is_workspace_admin: false, disabled: false, last_seen_at: "2026-12-02T00:00:00Z", ...over,
})

function renderCard() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <AdminUsersCard />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  ;[listMock, revokeMock, disableMock, enableMock, removeMock].forEach((m) => m.mockReset())
  ;[revokeMock, disableMock, enableMock, removeMock].forEach((m) => m.mockResolvedValue({ ok: true }))
})
afterEach(cleanup)

describe("AdminUsersCard (#1510)", () => {
  it("shows each account's state and offers only the actions that apply", async () => {
    listMock.mockResolvedValue([
      user(1, { is_workspace_admin: true }),
      user(2, { email_verified: false, github_login: "octo" }),
      user(3, { disabled: true }),
    ])
    renderCard()

    expect(await screen.findByText("u2@x.com")).toBeInTheDocument()
    expect(screen.getByText(/Unverified · GitHub @octo/)).toBeInTheDocument()
    expect(screen.getByText("Disabled")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Disable u1@x.com" })).toBeNull() // an admin cannot be disabled
    expect(screen.getByRole("button", { name: "Delete u2@x.com" })).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Delete u3@x.com" })).toBeNull() // verified: not deletable
    expect(screen.getByRole("button", { name: "Enable u3@x.com" })).toBeInTheDocument()
  })

  it("asks for confirmation, then calls the action and refreshes the list", async () => {
    listMock.mockResolvedValue([user(2, { email_verified: false })])
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Delete u2@x.com" }))
    expect(removeMock).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }))

    await waitFor(() => expect(removeMock).toHaveBeenCalledWith(2))
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(2))
  })

  it("shows the server's refusal and keeps the confirmation open", async () => {
    listMock.mockResolvedValue([user(2)])
    disableMock.mockRejectedValue(new Error("A workspace admin account cannot be disabled or deleted here"))
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Disable u2@x.com" }))
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }))

    expect(await screen.findByRole("alert")).toHaveTextContent("cannot be disabled")
  })

  it("searches by email and pages with the last id seen", async () => {
    listMock.mockResolvedValueOnce(Array.from({ length: 50 }, (_, i) => user(100 - i)))
    listMock.mockResolvedValueOnce([user(5)])
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Show more" }))
    await waitFor(() => expect(listMock).toHaveBeenLastCalledWith("", 51))

    fireEvent.change(screen.getByLabelText("Search users by email"), { target: { value: "u5" } })
    await waitFor(() => expect(listMock).toHaveBeenLastCalledWith("u5", undefined))
  })

  it("signs a user out and enables a disabled one after confirming, and Cancel closes the confirmation", async () => {
    listMock.mockResolvedValue([user(2), user(3, { disabled: true })])
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Sign out u2@x.com everywhere" }))
    expect(screen.getByRole("alertdialog")).toHaveTextContent("Sign u2@x.com out of every device?")
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }))
    expect(screen.queryByRole("alertdialog")).toBeNull()

    fireEvent.click(screen.getByRole("button", { name: "Sign out u2@x.com everywhere" }))
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }))
    await waitFor(() => expect(revokeMock).toHaveBeenCalledWith(2))

    fireEvent.click(await screen.findByRole("button", { name: "Enable u3@x.com" }))
    expect(screen.getByRole("alertdialog")).toHaveTextContent("Enable u3@x.com?")
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }))
    await waitFor(() => expect(enableMock).toHaveBeenCalledWith(3))
  })

  it("says so when no account matches, and offers a retry when the list fails", async () => {
    listMock.mockResolvedValueOnce([])
    renderCard()
    expect(await screen.findByText("No accounts match.")).toBeInTheDocument()
    cleanup()

    listMock.mockReset()
    listMock.mockRejectedValueOnce(new Error("boom")).mockResolvedValueOnce([user(9)])
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: /retry/i }))
    expect(await screen.findByText("u9@x.com")).toBeInTheDocument()
  })

  it("describes the disable confirmation", async () => {
    listMock.mockResolvedValue([user(2)])
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: "Disable u2@x.com" }))
    expect(screen.getByRole("alertdialog")).toHaveTextContent("cannot sign in until you enable the account again")
  })
})
