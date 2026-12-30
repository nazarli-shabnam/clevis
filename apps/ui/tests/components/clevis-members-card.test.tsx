import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const listMock = vi.fn()
const setRoleMock = vi.fn()
const removeMock = vi.fn()
const exportMock = vi.fn()
const downloadMock = vi.fn()

vi.mock("@/lib/download", () => ({ downloadBlob: (...a: unknown[]) => downloadMock(...a) }))

vi.mock("@/lib/auth-context", () => ({ useAuth: () => ({ user: { id: 99 } }) }))

vi.mock("@/lib/api/client", () => ({
  api: {
    orgMemberships: {
      list: (...a: unknown[]) => listMock(...a),
      setRole: (...a: unknown[]) => setRoleMock(...a),
      remove: (...a: unknown[]) => removeMock(...a),
      exportCsv: (...a: unknown[]) => exportMock(...a),
    },
  },
}))

import { ClevisMembersCard } from "@/components/clevis-members-card"

const member = (over: Record<string, unknown> = {}) => ({
  user_id: 1,
  email: "gh@example.com",
  name: null,
  github_login: "gh-user",
  role: "admin",
  source: "github",
  editable: false,
  ...over,
})
const contractor = (over: Record<string, unknown> = {}) =>
  member({ user_id: 2, email: "contractor@example.com", github_login: null, role: "member", source: "invite", editable: true, ...over })

function renderCard() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return {
    queryClient,
    ...render(
      <QueryClientProvider client={queryClient}>
        <ClevisMembersCard orgLogin="acme" />
      </QueryClientProvider>,
    ),
  }
}

beforeEach(() => {
  listMock.mockReset()
  setRoleMock.mockReset()
  removeMock.mockReset()
  exportMock.mockReset()
  downloadMock.mockReset()
})
afterEach(cleanup)

describe("ClevisMembersCard", () => {
  it("labels an editable token-sourced membership", async () => {
    listMock.mockResolvedValue([contractor({ source: "pat" })])
    renderCard()
    expect(await screen.findByText("Connected with a token", { ignore: "option" })).toBeInTheDocument()
  })

  it("exports the access review CSV and saves it under the server's file name", async () => {
    listMock.mockResolvedValue([member()])
    const blob = new Blob(["a,b"])
    exportMock.mockResolvedValue({ blob, filename: "clevis-members-acme.csv", truncated: false })
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: /Export CSV/ }))

    await waitFor(() => expect(downloadMock).toHaveBeenCalledWith("clevis-members-acme.csv", blob))
    expect(exportMock).toHaveBeenCalledWith("acme")
  })

  it("says so when the export fails", async () => {
    listMock.mockResolvedValue([member()])
    exportMock.mockRejectedValue(new Error("Too many requests"))
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: /Export CSV/ }))

    expect(await screen.findByRole("alert")).toHaveTextContent("Too many requests")
    expect(downloadMock).not.toHaveBeenCalled()
  })

  it("disables the button while preparing, and names an unknown failure", async () => {
    listMock.mockResolvedValue([member()])
    exportMock.mockReturnValueOnce(new Promise(() => {}))
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: /Export CSV/ }))
    expect(await screen.findByRole("button", { name: /Preparing/ })).toBeDisabled()
    cleanup()

    exportMock.mockReset()
    exportMock.mockRejectedValue("nope")
    renderCard()
    fireEvent.click(await screen.findByRole("button", { name: /Export CSV/ }))
    expect(await screen.findByRole("alert")).toHaveTextContent("unknown error")
  })

  it("shows GitHub-managed members read-only and invited ones with a role picker and Remove", async () => {
    listMock.mockResolvedValue([member(), contractor()])
    renderCard()

    expect(await screen.findByText("gh@example.com", { exact: false })).toBeInTheDocument()
    expect(screen.getAllByText("Managed by GitHub").length).toBeGreaterThan(1) // row label plus filter option
    expect(screen.getByText("@gh-user")).toBeInTheDocument()
    expect(screen.queryByLabelText("Role of gh@example.com")).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Remove gh@example.com" })).not.toBeInTheDocument()

    expect(screen.getAllByText("Invited").length).toBeGreaterThan(1)
    expect(screen.getByLabelText("Role of contractor@example.com")).toHaveValue("member")
    expect(screen.getByRole("button", { name: "Remove contractor@example.com" })).toBeInTheDocument()
  })

  it("changes an invited member's role once confirmed", async () => {
    listMock.mockResolvedValue([contractor()])
    setRoleMock.mockResolvedValue(contractor({ role: "admin" }))
    renderCard()

    fireEvent.change(await screen.findByLabelText("Role of contractor@example.com"), { target: { value: "admin" } })
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Change role" }))

    await waitFor(() => expect(setRoleMock).toHaveBeenCalledWith("acme", 2, "admin"))
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThan(1)) // refreshed
  })

  it("does not send a role change until confirmed, and cancelling restores the previous role", async () => {
    listMock.mockResolvedValue([contractor()])
    renderCard()

    const select = await screen.findByLabelText("Role of contractor@example.com")
    fireEvent.change(select, { target: { value: "admin" } })
    expect(setRoleMock).not.toHaveBeenCalled()

    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Cancel" }))
    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument())
    expect(select).toHaveValue("member")
    expect(setRoleMock).not.toHaveBeenCalled()
  })

  it("refreshes the caller's own org role after a role change or removal (#1120)", async () => {
    listMock.mockResolvedValue([contractor()])
    setRoleMock.mockResolvedValue(contractor({ role: "admin" }))
    removeMock.mockResolvedValue(undefined)
    const { queryClient } = renderCard()
    const invalidate = vi.spyOn(queryClient, "invalidateQueries")

    fireEvent.change(await screen.findByLabelText("Role of contractor@example.com"), { target: { value: "admin" } })
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Change role" }))
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["my-orgs"] }))

    invalidate.mockClear()
    fireEvent.click(await screen.findByRole("button", { name: "Remove contractor@example.com" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Remove" }))
    await waitFor(() => expect(removeMock).toHaveBeenCalled())
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["my-orgs"] }))
  })

  it("shows why a role change was refused, e.g. the last admin", async () => {
    listMock.mockResolvedValue([contractor({ role: "admin" })])
    setRoleMock.mockRejectedValue(new Error("An organization needs at least one admin"))
    renderCard()

    fireEvent.change(await screen.findByLabelText("Role of contractor@example.com"), { target: { value: "member" } })
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Change role" }))

    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't change the role: An organization needs at least one admin")
  })

  it("removes a member only after confirming", async () => {
    listMock.mockResolvedValue([contractor()])
    removeMock.mockResolvedValue(undefined)
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Remove contractor@example.com" }))
    expect(removeMock).not.toHaveBeenCalled()

    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Remove" }))

    await waitFor(() => expect(removeMock).toHaveBeenCalledWith("acme", 2))
    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument())
  })

  it("cancelling the confirmation removes nothing", async () => {
    listMock.mockResolvedValue([contractor()])
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Remove contractor@example.com" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Cancel" }))

    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument())
    expect(removeMock).not.toHaveBeenCalled()
  })

  it("shows why a removal failed", async () => {
    listMock.mockResolvedValue([contractor()])
    removeMock.mockRejectedValue(new Error("An organization needs at least one admin"))
    renderCard()

    fireEvent.click(await screen.findByRole("button", { name: "Remove contractor@example.com" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Remove" }))

    expect(await screen.findByText(/Couldn't remove the member: An organization needs at least one admin/)).toBeInTheDocument()
  })

  it("shows a load error with a retry", async () => {
    listMock.mockRejectedValueOnce(new Error("nope")).mockResolvedValue([member()])
    renderCard()

    expect(await screen.findByText(/Couldn't load members: nope/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: /retry/i }))
    expect((await screen.findAllByText("Managed by GitHub")).length).toBeGreaterThan(1)
  })
  it("searches and filters the access list, with a clear empty message (#2321)", async () => {
    listMock.mockResolvedValue([member({ name: "Grace Hopper" }), contractor()])
    renderCard()
    const search = await screen.findByLabelText("Search Clevis access")
    expect(screen.getByText("2 of 2")).toBeInTheDocument()

    fireEvent.change(search, { target: { value: "hopper" } })
    expect(screen.getByText("@gh-user")).toBeInTheDocument()
    expect(screen.queryByText("contractor@example.com", { exact: false })).not.toBeInTheDocument()

    fireEvent.change(search, { target: { value: "" } })
    fireEvent.change(screen.getByLabelText("Filter by role"), { target: { value: "member" } })
    expect(screen.getByText("contractor@example.com", { exact: false })).toBeInTheDocument()
    expect(screen.queryByText("@gh-user")).not.toBeInTheDocument()

    fireEvent.change(screen.getByLabelText("Filter by role"), { target: { value: "all" } })
    fireEvent.change(screen.getByLabelText("Filter by source"), { target: { value: "github" } })
    expect(screen.getByText("@gh-user")).toBeInTheDocument()
    expect(screen.queryByText("contractor@example.com", { exact: false })).not.toBeInTheDocument()

    fireEvent.change(search, { target: { value: "nobody" } })
    expect(screen.getByText("No members match your search.")).toBeInTheDocument()
    expect(screen.getByText("0 of 2")).toBeInTheDocument()
  })
})
