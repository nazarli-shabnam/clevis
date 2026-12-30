import { act, cleanup, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { AppSuspendedBanner } from "@/components/app-suspended-banner"

const { mine, listForOrg } = vi.hoisted(() => ({ mine: vi.fn(), listForOrg: vi.fn() }))
vi.mock("@/lib/api/client", () => ({ api: { orgs: { mine }, installations: { listForOrg } } }))
vi.mock("@/lib/active-scope", () => ({ useActiveScope: () => ({ scope: { kind: "org", login: "acme" } }) }))

const renderBanner = (client = new QueryClient()) =>
  render(
    <QueryClientProvider client={client}>
      <AppSuspendedBanner />
    </QueryClientProvider>
  )

describe("AppSuspendedBanner (#2088)", () => {
  afterEach(cleanup)
  beforeEach(() => {
    mine.mockReset().mockResolvedValue([{ org_login: "Acme", role: "admin" }])
    listForOrg.mockReset().mockResolvedValue([{ suspended_at: "2026-12-01T00:00:00Z" }])
  })

  it("warns an admin while the installation is suspended", async () => {
    renderBanner()
    expect(await screen.findByRole("alert")).toHaveTextContent("suspended for acme")
  })

  it("shows nothing when it is not suspended", async () => {
    listForOrg.mockResolvedValue([{ suspended_at: null }])
    renderBanner()
    await waitFor(() => expect(listForOrg).toHaveBeenCalled())
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
  })

  it("does not ask for a member who is not an admin", async () => {
    mine.mockResolvedValue([{ org_login: "acme", role: "member" }])
    const client = new QueryClient()
    renderBanner(client)
    await waitFor(() => expect(client.getQueryCache().findAll({ predicate: (q) => q.state.status === "success" })).toHaveLength(1))
    await act(() => new Promise((resolve) => setTimeout(resolve, 0))) // let the role reach the component
    expect(listForOrg).not.toHaveBeenCalled()
  })
})
